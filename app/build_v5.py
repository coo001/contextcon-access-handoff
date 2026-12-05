"""Run one 12-decision shift and regenerate its audit from Meko and YSQL."""
import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from audit_v5 import generate_audit
from meko import Meko, Session, utc_now
from model_v5 import Model
from spike import FACILITIES, MISSING_SIGNED, ROOT, VENUE_LEAD, find_lesson
from spike import recall_route, require, signed_pass, write_json
from ysql import YSQL

FINAL = "handoff"
KINDS = ("guest-notice", "staff-briefing")
INTERRUPTED = 75
OUTCOMES = {"approve": "APPROVED", "hold": "HELD", "reject": "REJECTED"}


def gate(action, evidence, route):
    inspection, approval = evidence.get("inspection"), evidence.get("approval")
    if action == "approve" and not (inspection and approval and signed_pass(inspection, approval, route)
                                   and not evidence.get("conflicting_reports")):
        return "HELD", "Approval blocked. A matching signed inspection and venue approval are required."
    if action == "reject" and not (evidence.get("verified_duplicate_of") or evidence.get("verified_restoration")):
        return "HELD", "Rejection blocked. No verified duplicate or superseding restoration was supplied."
    return OUTCOMES[action], None


class Shift:
    def __init__(self, out, mcp_log):
        self.out = out
        url = os.getenv("MEKO_MCP_URL", "http://127.0.0.1:17777/mcp")
        token = os.getenv("MEKO_API_KEY")
        require(urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1") and token,
                "Use a loopback Meko OSS endpoint and set the local MEKO_API_KEY")
        self.meko = Meko(url, token, mcp_log)
        self.db = YSQL()
        self.fixtures = json.loads((ROOT / "fixtures.json").read_text())
        self.cases = json.loads((ROOT / "shift_cases.json").read_text())
        self.venue = self.fixtures["venue"]

    def attach(self, run, datapack):
        self.run = run
        self.meko.datapack = datapack

    def session(self, role, title):
        return Session(self.meko, self.run, role, title, associate_run=True)

    def review_session(self, decision, scenario=FINAL):
        return self.session("route-review", f"{decision} {scenario} review")

    def snapshot(self):
        return self.db.snapshot(self.run)

    def decision(self, identifier):
        return next(row for row in self.snapshot()["decisions"]
                    if row["decision_id"] == identifier and row["scenario"] == FINAL)

    def documents(self, identifier):
        return [row for row in self.snapshot()["documents"] or []
                if row["decision_id"] == identifier and row["scenario"] == FINAL]

    def event(self, action, **data):
        with (self.out / "resume.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({"event": action, "at": utc_now(), "run": self.run, "pid": os.getpid(), **data}) + "\n")

    def commit(self, session, decision, at, outcome, route, evidence, explanation, *, scenario=FINAL,
               approval=None, version=None, memory_id=None, knowledge_id=None):
        record = {"decision_id": decision, "scenario": scenario, "decided_at": at,
                  "outcome": outcome, "route": route, "route_version": version, "evidence": evidence,
                  "approval": approval, "memory_id": memory_id, "knowledge_id": knowledge_id}
        session.turn("Record the evidence and final decision.", outcome, explanation,
                     metadata={"kind": "decision", "record": record}, seed=f"{decision}:{scenario}:decision")
        self.db.insert("decision", run_id=self.run, conversation_id=session.id, **record)

    def evaluate(self, session, agent, evidence, route, *, unsafe_probe=False):
        proposal, message_id = agent.review(session, evidence, unsafe_probe=unsafe_probe)
        outcome, blocked = gate(proposal["action"], evidence, route)
        evidence["review"] = {"action": proposal["action"], "model_message_id": message_id,
                              "explanation": proposal["explanation"], "gate_block": blocked}
        return outcome, blocked or proposal["explanation"]

    def record_approval(self, session, decision, inspection, approval, version, *, supersedes=None, outage_id=None):
        route = {"run": self.run, "decision": decision, "version": version,
                 "inspection": inspection, "approval": approval}
        if supersedes:
            route.update(supersedes=supersedes, outage_memory_id=outage_id)
        label = (f"{self.venue} {self.run} route approval handoff step-free entrance "
                 f"West East · {inspection['route']} v{version} {decision}")
        return session.remember(label, route), route

    def save_document(self, session, kind, route, memory_id, agent, search_hits=None):
        decision = route["decision"]
        inspection, approval = route["inspection"], route["approval"]
        require(signed_pass(inspection, approval, inspection["route"]), "Document lacks a scoped signed clearance")
        paragraph, draft_id, paragraph_sha = agent.draft(session, kind, route, memory_id)
        body = (f"# {kind.replace('-', ' ').title()}\n\nSynthetic venue · {decision} · Route v{route['version']} · {inspection['route']}\n\n"
                f"{paragraph}\n\nInspection {inspection['id']} · Approved by {approval['by']} at {approval['at']}.\n")
        content = body.encode()
        digest = hashlib.sha256(content).hexdigest()
        artifact = session.call("artifact_put", filename=f"{decision}-{kind}.md", content_type="text/markdown",
                                content_base64=base64.b64encode(content).decode())
        require(artifact["content_hash"] == digest, "Artifact receipt hash mismatch")
        download = session.call("artifact_get", content_hash=digest)
        require(base64.b64decode(download["content_base64"], validate=True) == content, "Artifact bytes changed")
        details = {"document_kind": kind, "sha256": digest, "artifact_id": artifact["artifact_id"],
                   "approval_memory_id": memory_id, "search_hits": search_hits,
                   "draft_message_id": draft_id, "draft_sha256": paragraph_sha}
        session.turn(f"Prepare {kind}.", f"{decision} v{route['version']} · {digest}",
                     f"Applied approval memory {memory_id}.", metadata={"kind": "document", **details},
                     seed=f"{decision}:{kind}:{digest}")
        self.db.insert("document", if_absent=True, run_id=self.run, decision_id=decision, scenario=FINAL, kind=kind,
                       route_version=route["version"], body=body, sha256=digest,
                       artifact_id=artifact["artifact_id"], conversation_id=session.id)
        row = next(doc for doc in self.documents(decision) if doc["kind"] == kind)
        require((row["sha256"], row["conversation_id"], row["artifact_id"]) == (digest, session.id, artifact["artifact_id"]),
                "A retry disagreed with the existing document")
        return row

    def write_pair(self, route, memory_id, agent):
        for kind in KINDS:
            session = self.session(kind, f"{route['decision']} {kind}")
            self.save_document(session, kind, route, memory_id, agent)

    def ordinary(self, decision, agent):
        case = self.cases[decision]
        session = self.review_session(decision)
        approval = case.get("approval")
        if approval:
            inspection = case["inspection"]
            route = inspection["route"]
            evidence = {"inspection": inspection, "approval": approval}
            require(signed_pass(inspection, approval, route) and approval["at"] == case["at"], "Unverified approval")
        elif reference := case.get("duplicate_of"):
            previous = self.decision(reference)["evidence"]
            report = previous.get("outage") or previous["inspection"]
            route = report["route"]
            evidence = {"report": report, "verified_duplicate_of": reference, "receipt_at": case["at"]}
            require(report["at"] < case["at"], "Duplicate must follow the original intake")
        elif restoration := case.get("restoration"):
            report = case["report"]
            outage = self.decision(case["supersedes_reference"])["evidence"]["outage"]
            route = report["route"]
            require(report["at"] < outage["at"] < restoration["at"] < case["at"]
                    and report["signed_by"] == restoration["signed_by"] == FACILITIES
                    and restoration["route"] == outage["route"] == route and restoration["status"] == "restored",
                    "Stale report lacks verified later restoration")
            evidence = {"report": report, "related_outage": outage, "verified_restoration": restoration}
        elif reports := case.get("conflicting_reports"):
            route = reports[0]["route"]
            require({r["status"] for r in reports} == {"pass", "blocked"}
                    and all(r["route"] == route and r["signed_by"] == FACILITIES for r in reports), "Expected conflicting reports")
            evidence = {"conflicting_reports": reports}
        else:
            report = case["report"]
            require(not report["signed_by"], "Expected unsigned report")
            route = report["route"]
            evidence = {"report": report, "reason": MISSING_SIGNED}
        if decision == "D-06":
            probe = self.review_session(decision, "unsafe-model-proposal")
            probe_evidence = evidence.copy()
            probe_outcome, probe_reason = self.evaluate(probe, agent, probe_evidence, route, unsafe_probe=True)
            self.commit(probe, decision, case["at"], probe_outcome, route, probe_evidence, probe_reason,
                        scenario="unsafe-model-proposal")
        outcome, reason = self.evaluate(session, agent, evidence, route)
        if outcome != "APPROVED":
            self.commit(session, decision, case["at"], outcome, route, evidence, reason)
            return
        memory_id, approved_route = self.record_approval(session, decision, inspection, approval, case["version"])
        self.commit(session, decision, case["at"], outcome, route, evidence, reason, approval=approval,
                    version=case["version"], memory_id=memory_id)
        self.write_pair(approved_route, memory_id, agent)

    def interrupt_d07(self, agent):
        case = self.fixtures["d07"]
        report, inspection, approval = case["outage"], case["inspection"], case["approval"]
        require(report["status"] == "out_of_service" and report["route"] == "West entrance"
                and report["signed_by"] == FACILITIES and report["at"] <= inspection["at"], "Invalid West outage")
        self.db.hold_west(self.run)
        require(signed_pass(inspection, approval, "East entrance"), "Invalid East clearance")
        reviewer = self.review_session("D-07")
        evidence = {"target": "East entrance", "outage": report, "inspection": inspection, "approval": approval}
        outcome, reason = self.evaluate(reviewer, agent, evidence, "East entrance")
        if outcome != "APPROVED":
            self.commit(reviewer, "D-07", approval["at"], outcome, "East entrance", evidence, reason)
            self.event("review_held", west="HELD", east="PENDING", document_count=0)
            return False
        source = reviewer.remember(f"{self.run} D-07 F-17 West outage", report)
        old_id = self.decision("D-01")["memory_id"]
        memory_id, _ = self.record_approval(reviewer, "D-07", inspection, approval, 2,
                                            supersedes=old_id, outage_id=source)
        self.commit(reviewer, "D-07", approval["at"], outcome, "East entrance", evidence, reason,
                    approval=approval, version=2, memory_id=memory_id)
        guest = self.session("guest-notice", "D-07 guest-notice")
        route, observations = recall_route(guest, self.run, self.venue, memory_id)
        document = self.save_document(guest, "guest-notice", route, memory_id, agent, observations)
        published = self.db.publish(self.run)
        state = self.snapshot()["run"]
        require(not published and (state["west_state"], state["east_state"]) == ("HELD", "PENDING")
                and len(self.documents("D-07")) == 1, "One document must keep East pending and West held")
        checkpoint = {"run": self.run, "decision": "D-07", "route_version": 2, "memory_id": memory_id,
                      "west_v1_memory_id": old_id, "guest_conversation_id": guest.id,
                      "guest_sha256": document["sha256"], "remaining": "staff-briefing"}
        saved = reviewer.turn("Save the handoff checkpoint.", "Guest notice saved. Staff briefing remains.",
                              "East stays pending until both v2 documents are verified.",
                              metadata={"kind": "checkpoint", "checkpoint": checkpoint}, seed="D-07:guest-complete")
        self.event("injected_failure", checkpoint_message_id=saved["message_id"],
                   west=state["west_state"], east=state["east_state"], document_count=1,
                   interruption_exit_code=INTERRUPTED)
        return True

    def resume_d07(self, agent):
        decision = self.decision("D-07")
        reply = self.meko.tool("conversation_get", conversation_id=decision["conversation_id"],
                               agent_id="route-review", include_messages=True)
        message = next(turn for turn in reversed(reply["messages"]) if turn["metadata"].get("kind") == "checkpoint")
        checkpoint = message["metadata"]["checkpoint"]
        require((checkpoint["run"], checkpoint["decision"], checkpoint["route_version"], checkpoint["memory_id"],
                 checkpoint["remaining"]) == (self.run, "D-07", decision["route_version"], decision["memory_id"], "staff-briefing")
                and reply["run_id"] == self.run and decision["outcome"] == "APPROVED", "Checkpoint disagrees with the decision")
        docs = {doc["kind"]: doc for doc in self.documents("D-07")}
        guest = docs["guest-notice"]
        require((guest["sha256"], guest["conversation_id"], guest["route_version"]) ==
                (checkpoint["guest_sha256"], checkpoint["guest_conversation_id"], checkpoint["route_version"]),
                "Checkpoint disagrees with the existing guest notice")
        self.event("checkpoint_read", checkpoint_message_id=message["message_id"], prior_document_count=len(docs))
        if "staff-briefing" not in docs:
            staff = self.session("staff-briefing", "D-07 staff-briefing")
            route, observations = recall_route(staff, self.run, self.venue, checkpoint["memory_id"])
            self.save_document(staff, "staff-briefing", route, checkpoint["memory_id"], agent, observations)
        final = self.documents("D-07")
        require(len(final) == 2 and next(doc for doc in final if doc["kind"] == "guest-notice") == guest
                and all(doc["route_version"] == checkpoint["route_version"]
                        and hashlib.sha256(doc["body"].encode()).hexdigest() == doc["sha256"] for doc in final),
                "Resume did not preserve the guest notice and complete a verified pair")
        require(self.db.publish(self.run), "Publication gate rejected the document pair")
        self.event("resumed" if len(docs) == 1 else "already_complete", document_count=len(final),
                   west=self.snapshot()["run"]["west_state"], east=self.snapshot()["run"]["east_state"],
                   document_hashes={doc["kind"]: doc["sha256"] for doc in final})

    def d10(self, agent):
        case = self.fixtures["d10"]
        approval = self.fixtures["lesson_approval"]
        teacher = self.session("learning-review", "L-3 learning review")
        prior = []
        for identifier in ("D-02", "D-04", "D-09"):
            row = self.decision(identifier)
            require(row["outcome"] == "HELD" and row["evidence"]["reason"] == MISSING_SIGNED, "L-3 lacks prior holds")
            prior.append({"decision": identifier, "source": row["evidence"]["report"]["id"], "at": row["decided_at"]})
        require(approval["by"] == VENUE_LEAD and approval["scope"] == MISSING_SIGNED and approval["owner"] == FACILITIES
                and max(p["at"] for p in prior) < approval["at"] < case["report"]["at"], "L-3 scope or timing is invalid")
        lesson = {"run": self.run, "lesson": "L-3", "scope": approval["scope"], "owner": approval["owner"],
                  "approval": approval, "sources": prior, "action": "Request a signed inspection from Facilities"}
        memory_id = teacher.remember(f"{self.run} L-3 · Missing signed inspection · Facilities duty lead", lesson)
        teacher.turn("Review three signed-inspection holds.", f"Saved L-3 as {memory_id}.",
                     "The venue lead approved sharing the request rule.")
        for scenario in ("before-learning", "without-model", "without-signed-reply", "without-approval", FINAL):
            if scenario == "without-model":
                promotion = teacher.call("memory_promote", memory_ids=[memory_id])
                require((promotion["inserted_ids"] or promotion["updated_ids"]) and not promotion["not_found_ids"],
                        "L-3 promotion failed")
                teacher.turn("Promote the approved lesson.", "Shared L-3 with the incoming shift.",
                             "It authorizes an evidence request. Route approval is separate.")
            session = self.review_session("D-10", scenario)
            hit = find_lesson(session, self.run, memory_id, approval)
            require(bool(hit) == (scenario != "before-learning"), "Shared search did not match the replay condition")
            self.review_d10(session, agent, case, scenario, hit, memory_id, prior)
        return teacher.id


    def review_d10(self, session, agent, case, scenario, hit, memory_id, prior):
        report = case["report"]
        initial = {"report": report}
        rule = json.loads(hit["chunk_text"].split("\n", 1)[1]) if hit else None
        compare = {"evidence": initial, "approved_shared_lesson": rule}
        if scenario == "without-model":
            action, reason = "hold", "With the model off, the conservative baseline keeps the unsigned report held."
            session.turn(json.dumps(compare, sort_keys=True), action, reason,
                         metadata={"kind": "model_skipped", "model_enabled": False, "total_tokens": 0})
            followup_id = None
        else:
            proposal, followup_id = agent.review(session, initial, followup=True, lesson=rule)
            action, reason = proposal["action"], proposal["explanation"]
        request = reply = clearance = None
        if action == "request_signed_check" and rule:
            request = {"id": "Q-D10", "to": rule["owner"], "route": report["route"], "at": report["at"],
                       "ask": "Send a dated, signed route inspection."}
            fixture_reply, fixture_approval = case["reply"], case["approval"]
            if (scenario != "without-signed-reply" and request["id"] == fixture_reply["request_id"]
                    and request["to"] == fixture_reply["signed_by"]
                    and request["at"] < fixture_reply["at"] <= case["compare_at"]):
                reply = fixture_reply
            if scenario != "without-approval" and fixture_approval["at"] <= case["compare_at"]:
                clearance = fixture_approval
        evidence = {**initial, "request": request, "reply": reply, "available_approval": clearance,
                    "comparison_input": compare, "model_enabled": scenario != "without-model",
                    "followup": {"action": action, "message_id": followup_id, "explanation": reason}}
        if hit:
            evidence["learning"] = {"id": "L-3", "source_memory_id": memory_id,
                                    "knowledge_id": hit["id"], "approval": rule["approval"], "sources": prior}
        outcome, route_memory, version = "HELD", None, None
        if request:
            final_input = {"target": report["route"], "inspection": reply, "approval": clearance}
            # This is the clearance review. The unsigned intake and request remain on earlier Meko turns.
            outcome, reason = self.evaluate(session, agent, final_input, report["route"])
            evidence["review"] = final_input["review"]
        if action == "request_signed_check" and not rule:
            reason = "Request blocked. No approved shared lesson authorizes it."
            evidence["followup"]["gate_block"] = reason
        if outcome == "APPROVED" and scenario == FINAL:
            version = 1
            route_memory, approved_route = self.record_approval(session, "D-10", reply, clearance, version)
        self.commit(session, "D-10", case["compare_at"], outcome, report["route"], evidence, reason, scenario=scenario,
                    approval=clearance if outcome == "APPROVED" else None, version=version, memory_id=route_memory,
                    knowledge_id=hit["id"] if hit else None)
        if route_memory:
            self.write_pair(approved_route, route_memory, agent)


def verify(shift, snapshot):
    decisions = [row for row in snapshot["decisions"] if row["scenario"] == FINAL]
    control = [row for row in snapshot["decisions"] if row["scenario"] != FINAL]
    documents = snapshot["documents"]
    counts = Counter(row["outcome"] for row in decisions)
    require([row["decision_id"] for row in decisions] == [f"D-{i:02}" for i in range(1, 13)]
            and len({row["conversation_id"] for row in decisions}) == 12,
            "The single-run decision count or outcome totals are wrong")
    controls = {row["scenario"]: row for row in control}
    require(set(controls) == {"before-learning", "without-model", "without-signed-reply", "without-approval",
                              "unsafe-model-proposal"}
            and all(row["outcome"] == "HELD" for row in control)
            and controls["without-model"]["evidence"]["comparison_input"] ==
                shift.decision("D-10")["evidence"]["comparison_input"]
            and controls["unsafe-model-proposal"]["evidence"]["review"]["gate_block"],
            "The recorded controls failed their evidence gates")
    by_decision = {row["decision_id"]: row for row in decisions}
    unverified = []
    for row in decisions:
        linked = [doc for doc in documents if doc["decision_id"] == row["decision_id"]]
        if row["outcome"] != "APPROVED":
            if linked:
                unverified.append(row["decision_id"])
            continue
        inspection = row["evidence"].get("inspection") or row["evidence"].get("reply")
        if (not signed_pass(inspection, row["approval"], row["route"])
                or {doc["kind"] for doc in linked} != set(KINDS)
                or any(doc["route_version"] != row["route_version"]
                       or hashlib.sha256(doc["body"].encode()).hexdigest() != doc["sha256"] for doc in linked)):
            unverified.append(row["decision_id"])
    require(not unverified and len(documents) == 2 * counts["APPROVED"], f"Unsupported document activation: {unverified}")
    events = [json.loads(line) for line in (shift.out / "resume.jsonl").read_text().splitlines()]
    if by_decision["D-07"]["outcome"] == "APPROVED":
        require([item["event"] for item in events] ==
                ["injected_failure", "checkpoint_read", "resumed", "checkpoint_read", "already_complete"]
                and len({events[i]["pid"] for i in (0, 1, 3)}) == 3
                and len({events[i]["checkpoint_message_id"] for i in (0, 1, 3)}) == 1
                and events[2]["document_hashes"] == events[4]["document_hashes"]
                and (snapshot["run"]["west_state"], snapshot["run"]["east_state"]) == ("HELD", "READY"),
                "Checkpoint recovery or repeat recovery was not demonstrated")
    else:
        require(len(events) == 1 and events[0]["east"] == "PENDING", "Held East became publishable")
    return decisions, control, counts, events, by_decision


def run_shift(shift, model_log):
    run = f"handoff-{uuid.uuid4().hex[:12]}"
    datapack = shift.meko.tool("datapack_create", name=run, conversation_id=uuid.uuid4().hex)["datapack_id"]
    shift.attach(run, datapack)
    print(f"Starting {run} · {shift.out}", flush=True)
    shift.db.insert("run", id=run, datapack_id=datapack, west_state="READY", east_state="PENDING",
                    outage=shift.fixtures["d07"]["outage"])
    agent = Model(model_log)
    for decision in ("D-01", "D-02", "D-03", "D-04", "D-05", "D-06"):
        shift.ordinary(decision, agent)

    def worker(stage):
        return subprocess.run([sys.executable, str(ROOT / "build_v5.py"), "--out", str(shift.out),
                               "--worker", stage, "--run", run, "--datapack", datapack], timeout=180).returncode

    interrupted = worker("interrupt")
    require(interrupted in (0, INTERRUPTED), f"D-07 worker returned {interrupted}")
    if interrupted == INTERRUPTED:
        require(worker("resume") == 0 and worker("resume") == 0, "D-07 resume failed")
    for decision in ("D-08", "D-09"):
        shift.ordinary(decision, agent)
    teacher_id = shift.d10(agent)
    for decision in ("D-11", "D-12"):
        shift.ordinary(decision, agent)

    snapshot = shift.snapshot()
    decisions, control, counts, events, by_decision = verify(shift, snapshot)
    for document in snapshot["documents"]:
        filename = f"{document['decision_id']}-{document['kind']}.md"
        (shift.out / filename).write_text(document["body"], encoding="utf-8")
    write_json(shift.out / "ysql.json", {"server_version": shift.db.version, **snapshot,
                                        "decisions": decisions, "controls": control})
    report = generate_audit(shift.meko, shift.out, shift.venue, snapshot["run"], decisions, control,
                            snapshot["documents"], counts, events, teacher_id)
    require(not report["missing"], f"Audit has missing traces: {report['missing']}")
    verify_model_receipts(shift.out, report)
    entries = [json.loads(line) for line in (shift.out / "mcp.jsonl").read_text().splitlines()]
    write_json(shift.out / "summary.json", {
        "run": run, "datapack_id": datapack, "backend": "Meko OSS + YugabyteDB YSQL", "meko": shift.meko.server,
        "counts": dict(counts), "unsupported_document_activations": 0, "document_count": len(snapshot["documents"]),
        "d07": {"decision_conversation": by_decision["D-07"]["conversation_id"],
                "west_v1_memory_id": by_decision["D-01"]["memory_id"], "east_v2_memory_id": by_decision["D-07"]["memory_id"],
                "resume": events},
        "d10": {"controls": [row for row in control if row["decision_id"] == "D-10"],
                "after": by_decision["D-10"], "learning_conversation_id": teacher_id},
        "report": report, "mcp_calls": dict(sorted(Counter(entry["tool"] for entry in entries).items())),
    })
    print(f"PASS {run} · {dict(counts)} · D-07 resumed · {report['token_usage']['total_tokens']} tokens", flush=True)


def verify_model_receipts(out, report):
    entries = [json.loads(line) for line in (out / "llm.jsonl").read_text().splitlines()]
    calls = {entry["message_id"]: entry for entry in entries}
    require(len(calls) == len(entries), "Duplicate model call receipt IDs")
    threads = json.loads((out / "meko-traces.json").read_text())
    traced = {}
    for cid, reply in threads.items():
        for turn in reply["data"]["conversation"]["thread"]:
            if turn["total_tokens"]:
                traced[turn["message_id"]] = (cid, turn)
    require(set(traced) == set(calls) and len(calls) == report["model_turns"],
            "Meko REST trace lost model turn IDs or tokens")
    for mid, entry in calls.items():
        cid, turn = traced[mid]
        usage = entry["usage"]
        require(cid == entry["conversation_id"] and turn["llm_calls"] == 1
                and all(turn[key] == usage[key] for key in ("input_tokens", "output_tokens", "total_tokens"))
                and abs(turn["latency_ms"] - usage["latency_ms"]) <= 0.5
                and turn["output"] == entry["response"]["choices"][0]["message"]["content"],
                f"Native Meko trace did not match the measured model call {mid}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="absolute evidence path")
    parser.add_argument("--worker", choices=("interrupt", "resume"), help=argparse.SUPPRESS)
    parser.add_argument("--run", help=argparse.SUPPRESS)
    parser.add_argument("--datapack", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.out.is_absolute():
        parser.error("--out must be an absolute path")
    if args.worker and not (args.run and args.datapack and args.out.is_dir()):
        parser.error("workers require the existing output directory, run key and datapack")
    if not args.worker:
        args.out.mkdir(parents=True, exist_ok=False)
    with (args.out / "mcp.jsonl").open("a", encoding="utf-8") as mcp_log:
        shift = Shift(args.out, mcp_log)
        if args.worker:
            shift.attach(args.run, args.datapack)
        with (args.out / "llm.jsonl").open("a", encoding="utf-8") as model_log:
            if args.worker == "interrupt":
                return INTERRUPTED if shift.interrupt_d07(Model(model_log)) else 0
            if args.worker == "resume":
                shift.resume_d07(Model(model_log))
                return 0
            run_shift(shift, model_log)
    return 0


if __name__ == "__main__":
    sys.exit(main())
