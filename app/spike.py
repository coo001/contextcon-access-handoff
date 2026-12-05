"""Replay two synthetic decisions against real Meko MCP and YugabyteDB YSQL."""
import argparse
import base64
import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from audit import render_audit
from meko import Meko, Session, utc_now
from ysql import YSQL

ROOT = Path(__file__).resolve().parent
FACILITIES = "Facilities duty lead"
VENUE_LEAD = "Venue lead"
MISSING_SIGNED = "missing_signed_inspection"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def signed_pass(inspection, approval, route):
    return (inspection["signed_by"] == FACILITIES and inspection["status"] == "pass"
            and inspection["route"] == approval["route"] == route
            and approval["inspection_id"] == inspection["id"]
            and approval["by"] == VENUE_LEAD and inspection["at"] <= approval["at"])


def pick_route(hits, run, memory_id):
    for hit in hits:
        if hit["id"] != memory_id:
            continue
        _, _, payload = hit["memory"].partition("\n")
        record = json.loads(payload)
        if record["run"] == run and record["decision"] == "D-07" and record["version"] == 2:
            if signed_pass(record["inspection"], record["approval"], "East entrance"):
                return record
    return None


def recall_route(session, run, venue, memory_id):
    observations = []
    for delay in (0, 0.25, 0.75):
        if delay:
            time.sleep(delay)
        response = session.call("context_search", force_source="memory", limit=12,
                                query=f"{venue} {run} route approval handoff step-free entrance West East")
        hits = response["results"].get("memory") or []
        observations.append({"at": utc_now(), "ids": [item["id"] for item in hits]})
        selected = pick_route(hits, run, memory_id)
        if selected:
            old_hits = [hit for hit in hits if hit["id"] != memory_id]
            require(pick_route(old_hits, run, memory_id) is None, "Stale retrieval passed the version gate")
            return selected, observations
    raise RuntimeError(f"{session.role} could not retrieve the approved v2 memory; West held and East pending")


def render_document(kind, route):
    inspection = route["inspection"]
    audience = {
        "guest-notice": f"Use the **East entrance** for step-free access. {inspection['directions']}",
        "staff-briefing": f"Hold the former West route instructions. Direct guests to the East entrance. "
                          f"{inspection['directions']} Confirm signage at the east plaza.",
    }
    return (f"# {kind.replace('-', ' ').title()}\n\n"
            f"Synthetic venue data · {route['decision']} · Route v{route['version']}\n\n"
            f"{audience[kind]}\n\nInspection {inspection['id']} · Approved by "
            f"{route['approval']['by']} at {route['approval']['at']}.\n")


def d07(fixture, db, reviewer, fresh, run, venue):
    report = fixture["outage"]
    approval, inspection = fixture["approval"], fixture["inspection"]
    require(report["status"] == "out_of_service" and report["signed_by"] == FACILITIES
            and report["route"] == "West entrance", "A signed West outage is required")
    db.hold_west(run)
    require(signed_pass(inspection, approval, "East entrance") and report["at"] <= inspection["at"],
            "East can only advance with a signed clearance after the outage and a scoped approval")
    label = f"{venue} {run} route approval handoff step-free entrance West East"
    old_id = reviewer.remember(f"{label} · West entrance v1", {
        "run": run, "decision": "D-01", "version": 1, "inspection": fixture["previous"],
    })
    reviewer.turn("Load the prior West route approval.", f"West v1 memory {old_id}.",
                  "The morning inspection was signed before the elevator outage.")
    source_id = reviewer.remember(f"{venue} {run} D-07 F-17 facility outage report", report)
    new_id = reviewer.remember(f"{label} · East entrance v2 D-07", {
        "run": run, "decision": "D-07", "version": 2, "inspection": inspection, "approval": approval,
        "outage_memory_id": source_id, "supersedes": old_id,
    })
    new_written_at = utc_now()
    reviewer.turn(report["text"], f"East v2 memory {new_id} replaces West v1 ({old_id}).",
                  "F-17 suspended West. F-18 and the venue lead cleared East at 10:58.")

    guest = fresh("guest-notice", "D-07 Guest notice")
    route, guest_attempts = recall_route(guest, run, venue, new_id)
    db.insert("decision", run_id=run, decision_id="D-07", scenario="handoff", outcome="APPROVED",
              route=route["inspection"]["route"], route_version=route["version"], decided_at=route["approval"]["at"],
              evidence={"outage": report, "inspection": route["inspection"]}, approval=route["approval"],
              memory_id=new_id, conversation_id=reviewer.id)
    require(db.snapshot(run)["run"]["west_state"] == "HELD", "Old West instructions must already be held")

    def save_doc(session, selected):
        kind = session.role
        content = render_document(kind, selected).encode()
        digest = hashlib.sha256(content).hexdigest()
        stored = session.call("artifact_put", filename=f"{kind}.md", content_type="text/markdown",
                              content_base64=base64.b64encode(content).decode())
        require(stored["content_hash"] == digest, "Meko artifact receipt does not match the local hash")
        downloaded = session.call("artifact_get", content_hash=digest)
        require(base64.b64decode(downloaded["content_base64"], validate=True) == content, "Artifact bytes changed")
        session.turn(f"Prepare the {kind} using the current approved route from memory.",
                     f"East v2 · D-07 · artifact {digest}", f"Applied approval memory {new_id}.")
        db.insert("document", run_id=run, decision_id="D-07", scenario="handoff", kind=kind,
                  route_version=selected["version"], body=content.decode(), sha256=digest,
                  artifact_id=stored["artifact_id"], conversation_id=session.id)

    save_doc(guest, route)
    after_single_document = db.publish(run)
    interim = db.snapshot(run)
    require(not after_single_document and interim["run"]["east_state"] == "PENDING"
            and interim["run"]["west_state"] == "HELD" and len(interim["documents"]) == 1,
            "The single-document gate failed to keep West held and East pending")
    staff = fresh("staff-briefing", "D-07 Staff briefing")
    staff_route, staff_attempts = recall_route(staff, run, venue, new_id)
    save_doc(staff, staff_route)
    require(db.publish(run) and db.publish(run), "The two verified documents must publish idempotently")
    return {
        "source_memory_id": source_id, "west_v1_memory_id": old_id, "east_v2_memory_id": new_id,
        "east_write_ack": new_written_at, "guest_search": guest_attempts, "staff_search": staff_attempts,
        "single_document_gate": {"published": after_single_document, "west": interim["run"]["west_state"],
                                 "east": interim["run"]["east_state"], "count": len(interim["documents"])},
        "sessions": {s.role: s.id for s in (reviewer, guest, staff)},
    }


def find_lesson(session, run, expected_memory, approval):
    results = session.call("knowledgebase_search", limit=8,
                           query=f"{run} L-3 missing signed inspection ask Facilities duty lead for signed route check")
    for hit in results["results"]:
        text = hit["chunk_text"]
        if f"{run} L-3" not in text:
            continue
        rule = json.loads(text.split("\n", 1)[1])
        if (hit.get("metadata_filters", {}).get("memory_id") == expected_memory
                and rule["run"] == run and rule["approval"] == approval
                and rule["scope"] == MISSING_SIGNED and rule["owner"] == FACILITIES):
            return hit
    return None


def decide_d10(fixture, rule, allow_reply=True, allow_approval=True):
    initial = fixture["report"]
    route = initial["route"]
    # Both replays receive the same initial report. The fixture mailbox responds only to its addressed request.
    request = None
    if rule and not initial["signed_by"]:
        request = {"id": "Q-D10", "to": rule["owner"], "route": route, "at": initial["at"],
                   "ask": "Send a dated, signed route inspection."}
    reply, approval = fixture["reply"], fixture["approval"]
    available = (allow_reply and request and request["id"] == reply["request_id"]
                 and request["to"] == reply["signed_by"] and request["at"] < reply["at"] <= fixture["compare_at"])
    approved = bool(available and allow_approval and approval["at"] <= fixture["compare_at"]
                    and signed_pass(reply, approval, route))
    return {"outcome": "APPROVED" if approved else "HELD", "report": initial, "request": request,
            "reply": reply if available else None, "approval": approval if approved else None}


def d10(fixtures, db, reviewer, fresh, run):
    prior = fixtures["prior_holds"]
    approval = fixtures["lesson_approval"]
    formation = [item for item in prior if item["status"] == "HELD" and item["reason"] == MISSING_SIGNED]
    require(len({item["id"] for item in formation}) >= 3 and approval["by"] == VENUE_LEAD
            and approval["scope"] == MISSING_SIGNED and approval["owner"] == FACILITIES
            and max(item["at"] for item in formation) < approval["at"] < fixtures["d10"]["report"]["at"],
            "L-3 requires three prior holds and an approval scoped to signed inspection requests")
    record = {"run": run, "lesson": "L-3", "scope": approval["scope"], "owner": approval["owner"],
              "approval": approval, "sources": formation, "action": "Request a signed inspection from Facilities"}
    memory_id = reviewer.remember(f"{run} L-3 · Missing signed inspection · Facilities duty lead", record)
    reviewer.turn("Review the three holds D-02, D-04 and D-09.", f"L-3 candidate saved as {memory_id}.",
                  "Each report lacked a signed facilities inspection. The venue lead approved sharing the request rule.")

    cases = {}
    for scenario in ("before-learning", "after-learning"):
        shared = scenario == "after-learning"
        if shared:
            promoted = reviewer.call("memory_promote", memory_ids=[memory_id])
            require((promoted.get("inserted_ids") or promoted.get("updated_ids")) and not promoted.get("not_found_ids"),
                    "Meko did not promote L-3")
            reviewer.turn("Apply the venue lead's approved sharing scope.", "L-3 moved to collective knowledge.",
                          "The rule authorizes a targeted evidence request. Each route still needs its own approval.")
        session = fresh("shift-review", f"D-10 {scenario}")
        lesson = find_lesson(session, run, memory_id, approval)
        require(bool(lesson) == shared, f"L-3 search did not match scenario {scenario}")
        rule = json.loads(lesson["chunk_text"].split("\n", 1)[1]) if lesson else None
        result = decide_d10(fixtures["d10"], rule)
        if shared:
            without_reply = decide_d10(fixtures["d10"], rule, allow_reply=False)["outcome"]
            without_approval = decide_d10(fixtures["d10"], rule, allow_approval=False)["outcome"]
            require(result["outcome"] == "APPROVED" and without_reply == without_approval == "HELD",
                    "D-10 must change only after the signed reply and route approval")
        else:
            require(result["outcome"] == "HELD", "Unsigned baseline was incorrectly approved")
        knowledge_id = lesson["id"] if lesson else None
        session.turn(result["report"]["text"], json.dumps(result),
                     f"L-3 {knowledge_id} routed the request; F-21 and A-10 cleared the route." if lesson
                     else "No shared routing rule or signed evidence was available.")
        db.insert("decision", run_id=run, decision_id="D-10", scenario=scenario, outcome=result["outcome"],
                  route=result["report"]["route"], decided_at=fixtures["d10"]["compare_at"],
                  evidence={name: result[name] for name in ("report", "request", "reply")},
                  approval=result["approval"], memory_id=memory_id if shared else None,
                  knowledge_id=knowledge_id, conversation_id=session.id)
        cases[scenario] = {"conversation_id": session.id, "knowledge_id": knowledge_id, **result}
    return {"lesson_memory_id": memory_id, "promotion": promoted, "cases": cases,
            "with_learning_without_signed_reply": without_reply, "with_learning_without_approval": without_approval}


def run_spike(output, url, token, datapack):
    local = urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")
    require(local or (url == "https://mcp.mekodata.ai/mcp" and datapack),
            "Use loopback Meko or provide an explicit Free Cloud datapack ID for the official HTTPS endpoint")
    require(token, "Set MEKO_API_KEY in the process environment")
    fixtures = json.loads((ROOT / "fixtures.json").read_text())
    run = f"handoff-{uuid.uuid4().hex[:12]}"
    db = YSQL()
    output.mkdir(parents=True, exist_ok=False)
    print(f"Starting {run} · {output}", flush=True)
    with (output / "mcp.jsonl").open("w", encoding="utf-8") as log:
        meko = Meko(url, token, log)
        meko.datapack = datapack or meko.tool("datapack_create", name=run, conversation_id=uuid.uuid4().hex)["datapack_id"]

        def fresh(role, title):
            client = Meko(url, token, log)
            client.datapack = meko.datapack
            client.calls = meko.calls
            return Session(client, run, role, title)

        db.insert("run", id=run, datapack_id=meko.datapack, west_state="READY", east_state="PENDING",
                  outage=fixtures["d07"]["outage"])
        reviewer = Session(meko, run, "route-review", "D-07 Route review")
        handoff = d07(fixtures["d07"], db, reviewer, fresh, run, fixtures["venue"])
        teacher = Session(meko, run, "learning-review", "L-3 Learning review")
        learning = d10(fixtures, db, teacher, fresh, run)
        snapshot = db.snapshot(run)
        docs = snapshot["documents"]
        require(snapshot["run"]["east_state"] == "READY" and len(docs) == 2
                and {doc["route_version"] for doc in docs} == {2}, "YSQL did not publish a matching pair")
        for doc in docs:
            require(hashlib.sha256(doc["body"].encode()).hexdigest() == doc["sha256"], "YSQL document hash mismatch")
            (output / f"{doc['kind']}.md").write_text(doc["body"], encoding="utf-8")
        write_json(output / "ysql.json", {"server_version": db.version, **snapshot})
        trace_ids = list(handoff["sessions"].values()) + [teacher.id] + [case["conversation_id"] for case in learning["cases"].values()]
        if local:
            traces = {cid: meko.local_trace(cid) for cid in trace_ids}
            expected_calls = {
                handoff["sessions"]["route-review"]: {"memory_add"},
                handoff["sessions"]["guest-notice"]: {"context_search", "artifact_put", "artifact_get"},
                handoff["sessions"]["staff-briefing"]: {"context_search", "artifact_put", "artifact_get"},
                teacher.id: {"memory_add", "memory_promote"},
                **{case["conversation_id"]: {"knowledgebase_search"} for case in learning["cases"].values()},
            }
            for cid, expected in expected_calls.items():
                turns = traces[cid]["data"]["conversation"]["thread"]
                recorded = {call["tool"] for turn in turns for call in turn["calls"] if call["ok"]}
                require(expected <= recorded, f"Meko decision trace is missing calls in {cid}")
            write_json(output / "meko-traces.json", traces)
        summary = {
            "run": run, "backend": "Meko OSS" if local else "Meko Cloud", "meko_server": meko.server,
            "datapack_id": meko.datapack, "d07": handoff, "d10": learning,
            "learning_review_conversation": teacher.id, "mcp_calls": dict(sorted(meko.calls.items())),
        }
        write_json(output / "summary.json", summary)
        render_audit(output, fixtures["venue"], summary, snapshot)
    print(f"PASS {run} · West HELD → East READY · D-10 HELD → APPROVED", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="absolute path to a new evidence directory")
    args = parser.parse_args()
    if not args.out.is_absolute():
        parser.error("--out must be absolute")
    run_spike(args.out, os.getenv("MEKO_MCP_URL", "http://127.0.0.1:17777/mcp"),
              os.getenv("MEKO_API_KEY"), os.getenv("MEKO_DATAPACK_ID"))


if __name__ == "__main__":
    main()
