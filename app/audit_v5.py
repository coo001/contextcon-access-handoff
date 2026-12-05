"""Build the audit from stored decision and writer conversations."""
import hashlib
import json
from collections import Counter
from html import escape
from urllib.error import URLError

from meko import MekoError, utc_now


def h(value):
    return escape(str(value))


def detail(label, body):
    return f"<details><summary>{h(label)}</summary>{body}</details>"


def pretty(record):
    return f"<pre>{h(json.dumps(record, indent=2, ensure_ascii=False))}</pre>"


def get_trace(meko, run, conversation_id, role):
    reply = meko.tool("conversation_get", agent_id=role, conversation_id=conversation_id, include_messages=True)
    if (reply["run_id"] != run or reply["id"] != conversation_id or reply["agent_id"] != role
            or not reply["messages"] or len(reply["messages"]) != reply["message_count"]):
        raise ValueError("Meko returned a missing or mismatched conversation")
    return reply


def trace_body(reply, native):
    if not reply or "messages" not in reply:
        return '<p class="missing">Missing Meko trace.</p>'
    parts = []
    for turn in reply["messages"]:
        usage = turn["metadata"].get("llm_usage")
        if usage:
            parts.append(f"<p><strong>{h(usage['model'])}</strong> · {usage['total_tokens']} tokens "
                         f"({usage['input_tokens']} input, {usage['output_tokens']} output) · {usage['latency_ms']} ms<br>"
                         f"{h(turn['reasoning'])}</p><pre>{h(turn['output'])}</pre>")
        else:
            parts.append(f"<p>{h(turn['output'])} <span class=\"muted\">{h(turn['reasoning'] or '')}</span></p>")
    spans = [call for turn in native.get("data", {}).get("conversation", {}).get("thread", [])
             for call in turn.get("calls", [])]
    if spans:
        calls = " · ".join(f"{h(call['tool'])} ({h(call.get('duration_ms', call.get('ms', '—')))} ms)"
                           for call in spans)
        parts.append(f"<p class=\"muted\">{calls}</p>")
    return f"<section class='turn-group'><h3>{h(reply['title'].rsplit(' · ', 1)[0])}</h3>" + "".join(parts) + (
        f"<p class=\"muted\">Meko conversation <code>{h(reply['id'])}</code></p></section>")


def source_card(evidence):
    entries = []
    for item in evidence.values():
        for report in item if isinstance(item, list) else [item]:
            if isinstance(report, dict) and "text" in report:
                entries.append(f"<li><strong>{h(report['id'])} · {h(report['at'])}</strong> "
                               f"{h(report['text'])} <span class=\"muted\">{h(report.get('signed_by') or 'Unsigned')}</span></li>")
    for key in ("approval", "available_approval"):
        if approval := evidence.get(key):
            entries.append(f"<li><strong>{h(approval['id'])} · {h(approval['at'])}</strong> "
                           f"{h(approval['by'])} approved {h(approval['route'])} for {h(approval['inspection_id'])}.</li>")
            break
    if "verified_duplicate_of" in evidence:
        entries.append(f"<li>Earlier decision <a href=\"#{h(evidence['verified_duplicate_of'])}\">{h(evidence['verified_duplicate_of'])}</a></li>")
    return f"<ul>{''.join(entries)}</ul>"


def generate_audit(meko, out, venue, run, decisions, controls, documents, counts, events, teacher_id):
    generated = utc_now()
    conversations = {}
    native = {}
    operations = []
    tokens = Counter()
    model_turns = 0

    def read(cid, role, expected):
        nonlocal model_turns
        entry = {"conversation_id": cid, "role": role, "required_turn": expected}
        try:
            reply = get_trace(meko, run["id"], cid, role)
            if not any(turn["metadata"].get("kind") == expected for turn in reply["messages"]):
                raise ValueError(f"Missing {expected} turn")
        except (MekoError, KeyError, TypeError, ValueError) as err:
            entry.update(status="missing", error=str(err))
            conversations[cid] = {"error": str(err)}
            operations.append(entry)
            return None
        conversations[cid] = reply
        entry.update(status="read", messages=reply["message_count"])
        operations.append(entry)
        for turn in reply["messages"]:
            usage = turn["metadata"].get("llm_usage")
            if usage:
                model_turns += 1
                for key in ("input_tokens", "output_tokens", "total_tokens"):
                    tokens[key] += usage[key]
        try:
            native[cid] = meko.local_trace(cid)
        except (URLError, TimeoutError, ValueError) as err:
            native[cid] = {"error": str(err)}
        return reply

    def checked(row):
        reply = read(row["conversation_id"], "route-review", "decision")
        if reply is None:
            return None, None
        message = next(turn for turn in reply["messages"] if turn["metadata"].get("kind") == "decision")
        record = message["metadata"]["record"]
        keys = ("decision_id", "scenario", "outcome", "route", "route_version", "approval", "memory_id", "knowledge_id", "evidence")
        if any(record[key] != row[key] for key in keys) or row["decided_at"] != record["decided_at"] + ":00":
            operations[-1].update(status="missing", error="Meko decision disagrees with YSQL")
            return None, None
        return record, message["reasoning"]

    controls_by_decision = {}
    for row in controls:
        record, reason = checked(row)
        controls_by_decision.setdefault(row["decision_id"], []).append((row, record, reason))
    try:
        conversations[teacher_id] = get_trace(meko, run["id"], teacher_id, "learning-review")
        operations.append({"conversation_id": teacher_id, "role": "learning-review", "status": "read",
                           "messages": conversations[teacher_id]["message_count"]})
        try:
            native[teacher_id] = meko.local_trace(teacher_id)
        except (URLError, TimeoutError, ValueError) as err:
            native[teacher_id] = {"error": str(err)}
    except (MekoError, KeyError, TypeError, ValueError) as err:
        operations.append({"conversation_id": teacher_id, "role": "learning-review", "status": "missing", "error": str(err)})

    cards = []
    for row in decisions:
        decision = row["decision_id"]
        record, reason = checked(row)
        heading = (f'<h2>{h(decision)} <span class="route">{h(row["route"])}</span></h2>'
                   f'<span class="status {row["outcome"].lower()}">{h(row["outcome"])}</span>')
        if not record:
            cards.append(f'<article id="{h(decision)}">{heading}<p class="missing">Missing Meko decision trace.</p></article>')
            continue
        evidence = record["evidence"]
        approval = record["approval"]
        if row["outcome"] == "REJECTED":
            if prior := evidence.get("verified_duplicate_of"):
                reason = f"This intake repeats {evidence['report']['id']}, already recorded under {prior}."
            elif restoration := evidence.get("verified_restoration"):
                reason = (f"Facilities report {restoration['id']} superseded the earlier outage notice "
                          f"{evidence['report']['id']}. A route reopening requires separate approval.")
        narrative = f'<p class="explanation">{h(reason)} <span class="muted">Decision at {h(record["decided_at"])}.</span></p>'
        if approval:
            narrative += f'<p>Approved by <strong>{h(approval["by"])}</strong> at {h(approval["at"])} · {h(approval["id"])}.</p>'
        if evidence.get("outage"):
            outage, inspection = evidence["outage"], evidence["inspection"]
            state = "ready after both v2 drafts were verified" if row["outcome"] == "APPROVED" else "pending"
            narrative = (
                f'<ol class="timeline"><li><time>{h(outage["at"])}</time> <strong>West route held</strong>'
                f'<span>{h(outage["id"])} · Facilities reports the lift outage.</span></li>'
                f'<li><time>{h(inspection["at"])}</time> <strong>East route inspected</strong>'
                f'<span>{h(inspection["id"])} · Facilities signs the step-free check.</span></li>'
                f'<li><time>{h(record["decided_at"])}</time> <strong>East {h(row["outcome"].lower())}</strong>'
                f'<span>Publication {h(state)}.</span></li></ol>' + narrative)
        learning = evidence.get("learning")
        if learning and evidence["request"] and evidence["reply"] and approval:
            narrative += (f'<p>L-3 authorized the request <strong>{h(evidence["request"]["id"])}</strong> to Facilities. '
                          f'The signed reply {h(evidence["reply"]["id"])} and separate approval {h(approval["id"])} '
                          f'cleared the route after a second model review.</p>')
        comparisons = ""
        related = controls_by_decision.get(decision, [])
        if related:
            labels = {"before-learning": "Before shared lesson", "without-model": "Model off · same F-20 and L-3",
                      "without-signed-reply": "Signed reply omitted", "without-approval": "Venue approval omitted",
                      "unsafe-model-proposal": "Intentional unsafe proposal", "handoff": "Model on · same F-20 and L-3"}
            rows = []
            if decision == "D-10":
                order = ("without-model", "before-learning", "without-signed-reply", "without-approval")
                ordered = sorted(related, key=lambda item: order.index(item[0]["scenario"]))
                displayed = [(row, record, reason), *ordered]
            else:
                displayed = related
            for control_row, control, control_reason in displayed:
                if not control:
                    continue
                cid = control_row["conversation_id"]
                thread = native.get(cid, {}).get("data", {}).get("conversation", {}).get("thread", [])
                count = sum(turn["total_tokens"] for turn in thread)
                facts = control["evidence"]
                action = facts.get("followup", facts.get("review", {})).get("action", "—")
                rows.append(f'<tr><th scope="row">{h(labels[control["scenario"]])}</th>'
                            f'<td>{h(action.replace("_", " "))}</td><td>{h(control["outcome"])}</td>'
                            f'<td>{count}</td></tr>')
            comparisons = ('<div class="comparison"><table><thead><tr><th>Run condition</th><th>First action</th>'
                           '<th>Final state</th><th>Model tokens</th></tr></thead>'
                           f'<tbody>{"".join(rows)}</tbody></table></div>')
            if decision == "D-10":
                comparisons += ('<p class="muted">Both model settings received unsigned F-20 and the same promoted L-3. '
                                'Token counts are client-reported in the Meko OSS trace.</p>')
        doc_links = []
        writers = []
        drafts = []
        for doc in (doc for doc in documents if doc["decision_id"] == decision):
            cid, kind = doc["conversation_id"], doc["kind"]
            reply = read(cid, kind, "document")
            metadata = next((turn["metadata"] for turn in reply["messages"]
                             if turn["metadata"].get("kind") == "document"), {}) if reply else {}
            draft_turn = next((turn for turn in reply["messages"] if turn["message_id"] == metadata.get("draft_message_id")
                               and turn["metadata"].get("kind") == "model_draft"), None) if reply else None
            paragraph = json.loads(draft_turn["output"])["body"] if draft_turn else None
            if reply and (metadata.get("sha256") != doc["sha256"] or metadata.get("approval_memory_id") != record["memory_id"]
                          or metadata.get("artifact_id") != doc["artifact_id"] or not paragraph
                          or hashlib.sha256(paragraph.encode()).hexdigest() != metadata.get("draft_sha256")
                          or doc["body"].split("\n\n")[2] != paragraph):
                operations[-1].update(status="missing", error="Draft or artifact trace disagrees with YSQL")
                reply = None
            if reply:
                drafts.append((kind, paragraph, doc["sha256"]))
            label = kind.replace("-", " ").capitalize()
            filename = f"{decision}-{kind}.md"
            doc_links.append(f'<li><a href="{h(filename)}">{h(label)}</a> · v{doc["route_version"]} '
                             f'<span class="muted">· {h(doc["sha256"][:12])}…</span></li>')
            writers.append((reply, metadata))
        recovery = ""
        if decision == "D-07" and row["outcome"] == "APPROVED":
            trace = conversations[row["conversation_id"]]["messages"]
            saved = next((turn for turn in trace if turn["metadata"].get("kind") == "checkpoint"), None)
            resumed = events[2]
            if saved and all(reply and meta.get("search_hits") for reply, meta in writers):
                checkpoint = saved["metadata"]["checkpoint"]
                stale = all(any(checkpoint["west_v1_memory_id"] in attempt["ids"]
                                for attempt in meta["search_hits"]) for _, meta in writers)
                narrative += (f'<p><strong>How the documents changed.</strong> The guest-notice and staff-briefing writers each opened a '
                              f'new session and found East approval <code>{h(record["memory_id"][:8])}</code>. '
                              + ('Both searches also found West v1, which the version check rejected.' if stale else
                                 'The version check accepted only the signed East v2 approval.')
                              + '</p>')
                narrative += (f'<p><strong>Checkpoint recovery.</strong> The first process stopped with one document and East pending. '
                              f'A new process read Meko checkpoint <code>{h(saved["message_id"][:8])}</code>, wrote the staff briefing '
                              f'and made East {h(resumed["east"])}. A second resume kept the same two document hashes.</p>')
                recovery_labels = {"injected_failure": "First process exits", "checkpoint_read": "Meko checkpoint read",
                                   "resumed": "Staff draft verified", "already_complete": "Same document hashes"}
                recovery_rows = "".join(
                    f'<tr><th scope="row">{h(recovery_labels[event["event"]])}</th><td>{h(event["pid"])}</td>'
                    f'<td>{h(event.get("document_count", event.get("prior_document_count")))}</td>'
                    f'<td>{h(event.get("east", "—"))}</td></tr>' for event in events)
                recovery = detail("Checkpoint and recovery log",
                                  f'<table><thead><tr><th>Event</th><th>Process ID</th><th>Drafts</th>'
                                  f'<th>East state</th></tr></thead><tbody>{recovery_rows}</tbody></table>'
                                  f'<p><a href="resume.jsonl">Open the original event log</a></p>')
            else:
                narrative += '<p class="missing">Missing checkpoint or writer search trace.</p>'
                operations.append({"conversation_id": row["conversation_id"], "status": "missing", "error": "D-07 handoff trace incomplete"})
        outputs = f"<ul class=\"outputs\">{''.join(doc_links)}</ul>" if doc_links else ""
        sessions = trace_body(conversations[row["conversation_id"]], native.get(row["conversation_id"], {}))
        sessions += "".join(trace_body(reply, native.get(reply["id"], {}) if reply else {}) for reply, _ in writers)
        for control_row, _, _ in related:
            cid = control_row["conversation_id"]
            sessions += trace_body(conversations.get(cid), native.get(cid, {}))
        if learning:
            sessions += trace_body(conversations.get(teacher_id), native.get(teacher_id, {}))
        draft_view = "".join(
            f'<section class="draft"><h3>{h(kind.replace("-", " ").capitalize())}</h3>'
            f'<p>{h(paragraph)}</p><span class="muted">SHA-256 {h(digest[:16])}…</span></section>'
            for kind, paragraph, digest in drafts
        )
        cards.append(f'<article id="{h(decision)}">{heading}{narrative}{outputs}'
                     f'{comparisons}{recovery}{detail("Model-written drafts", f"<div class=drafts>{draft_view}</div>") if drafts else ""}'
                     f'{detail("Source reports and decision evidence", source_card(evidence) + detail("Raw evidence JSON", pretty(evidence)))}'
                     f'{detail("Meko turns and model usage", sessions)}'
                     f'<p class="muted"><a href="{h(meko.url.removesuffix("/mcp"))}/datapacks/{h(meko.datapack)}'
                     f'/conversations/{h(row["conversation_id"])}">Open in local Meko</a></p></article>')

    missing = [item for item in operations if item["status"] == "missing"]
    receipt = {"generated_at": generated, "decision_count": len(decisions), "model_turns": model_turns,
               "token_usage": dict(tokens), "missing": missing, "conversation_reads": len(operations)}
    def write_json(filename, value):
        (out / filename).write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    write_json("audit-generation.json", {**receipt, "run": run["id"], "operations": operations})
    write_json("meko-conversations.json", conversations)
    write_json("meko-traces.json", native)
    visible = "".join(f'<a href="#{h(row["decision_id"])}">{h(row["decision_id"])}</a>' for row in decisions)
    recap = " · ".join(f"{counts[name]} {name.lower()}" for name in ("APPROVED", "HELD", "REJECTED"))
    cover = f'<p class="meta">{h(venue)} · Synthetic venue shift · {h(run["id"])}</p>'
    intro = f'<p>{len(decisions)} decisions · {h(recap)} · {len(missing)} missing traces</p>'
    summary = f'<nav aria-label="Decisions">{visible}</nav>'
    ordered_cards = [cards[6], *cards[:6], *cards[7:]]
    source = f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Access Handoff · Shift audit</title>
<style>
:root {{font: 16px/1.55 system-ui,sans-serif;color:#152c32;background:#edf3f2}}
body {{margin:0}} main {{max-width:850px;margin:auto;padding:28px 20px}}
header {{margin-bottom:22px;border-bottom:2px solid #b8d2cd;padding-bottom:16px}}
.timeline {{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;padding:0;list-style:none}}
.timeline li,.draft {{background:#edf5f3;padding:10px 12px;border-radius:6px}}
.timeline span,.timeline time {{display:block;font-size:.88rem}}
.timeline span {{color:#3e5d5b}}
.timeline time {{color:#006359;font-weight:800}}
.drafts {{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;padding-top:10px}}
.draft h3 {{margin:0;font-size:1rem}} .turn-group {{padding:3px 0;border-bottom:1px solid #d8e4e2}}
.comparison {{overflow:auto;margin-top:14px}}
table {{width:100%;border-collapse:collapse;font-size:.94rem}}
th,td {{text-align:left;padding:7px 8px;border-bottom:1px solid #d8e4e2}}
thead {{background:#e1efed}}
@media(max-width:560px) {{.timeline,.drafts {{grid-template-columns:1fr}}}}
 h1 {{font-size:clamp(1.8rem,5vw,2.75rem);line-height:1.15;margin:.2em 0}}
h2 {{font-size:1.45rem;display:inline;margin:0 .6rem 0 0}} p {{margin:.7rem 0}}
.meta,.muted {{color:#486165}} .route {{font-weight:500}}
article {{background:white;border:1px solid #bfcecd;border-radius:12px;margin:0 0 12px;padding:18px;scroll-margin-top:12px}}
article:target {{outline:2px solid #16776e}}
.status {{padding:2px 8px;border-radius:4px;font-size:.78rem;font-weight:700;display:inline-block}}
.approved {{background:#d7eee3;color:#145139}} .held {{background:#fff0ce;color:#624400}}
.rejected,.missing {{background:#f7ded9;color:#7b2620}}
nav {{display:flex;flex-wrap:wrap;gap:.4rem .9rem}} a {{color:#075d58}}
details {{border-top:1px solid #d8e4e2;margin-top:10px;padding-top:8px}}
summary {{cursor:pointer;font-weight:650}} pre {{white-space:pre-wrap;overflow-wrap:anywhere;padding:10px;background:#edf3f2}}
code {{overflow-wrap:anywhere}} ul {{padding-left:21px}}
footer {{font-size:.92rem;padding:10px 0}}
</style>
<main><header>{cover}<h1>Access Handoff · Shift audit</h1>{intro}{summary}</header>
{''.join(ordered_cards)}
<footer>Generated {h(generated)} from Meko conversations referenced by YugabyteDB. Reports, signatures, approvals and the Facilities mailbox are simulated.
<a href="audit-generation.json">Generation log</a> · <a href="meko-conversations.json">Meko conversations</a> ·
<a href="meko-traces.json">Meko tool spans</a></footer></main></html>
"""
    (out / "audit.html").write_text(source, encoding="utf-8")
    return receipt
