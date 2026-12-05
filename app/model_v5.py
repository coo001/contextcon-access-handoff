"""Metered review and drafting against the configured local model."""
import hashlib
import json
import time
from urllib.request import Request

from meko import utc_now
from review_agent import ReviewAgent

REVIEW_POLICY = """You are reviewing a step-free route at a simulated venue.
Approve the target only when a passed inspection signed by the Facilities duty lead matches the Venue lead's approval.
A missing inspection or missing approval always keeps clearance held.
Reject when comparing a verified duplicate or an older outage replaced by a verified restoration. Rejecting the older
notice leaves any separate reopening decision pending. Hold if a signature or approval is absent or reports conflict.
A West outage can coexist with a valid East clearance. For an East clearance with a West outage, include
the outage, inspection, and approval IDs in your short explanation.
State a short factual reason with the source IDs exactly as provided."""
FOLLOWUP_POLICY = """Choose the next action to obtain missing evidence. Both available actions keep the route closed.
request_signed_check means contact Facilities for a signed check now. Choose it when an available approved lesson
authorizes that action for a missing signature. The absent signature is the reason to request the check.
hold means wait and take no action. Choose it when the approved lesson is null or does not authorize the request.
Report an action and a short reason citing the report ID and, when used, the lesson ID."""
DRAFT_POLICY = """Write the entire operational paragraph for the stated audience from the approved facts.
Include the exact value of approved_route in the paragraph, even when repeating a direction. Use only supported details.
For guests give step-free directions. For staff direct guests and ask staff to verify signage on that route.
Staff may mention a closed route only to stop using it. Add no heading, list, links, alerts, or approval labels."""


class Model(ReviewAgent):
    def call(self, session, kind, policy, facts, fields, *, max_tokens=160):
        schema = {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}
        prompt = json.dumps(facts, ensure_ascii=False, sort_keys=True)
        payload = {"model": self.model, "stream": False, "temperature": 0, "seed": 42, "max_tokens": max_tokens,
                   "response_format": {"type": "json_schema", "json_schema": {"name": kind, "schema": schema}},
                   "messages": [{"role": "system", "content": policy}, {"role": "user", "content": prompt}]}
        start = time.monotonic()
        started_at = utc_now()
        request = Request(self.url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        with self.opens.open(request, timeout=120) as response:
            result = json.load(response)
        choice = result["choices"][0]
        measured = result["usage"]
        usage = {"provider": "llama.cpp (local)", "model": result["model"],
                 "input_tokens": measured["prompt_tokens"], "output_tokens": measured["completion_tokens"],
                 "total_tokens": measured["total_tokens"], "latency_ms": round((time.monotonic() - start) * 1000, 1)}
        if (min(usage["input_tokens"], usage["output_tokens"]) <= 0
                or usage["input_tokens"] + usage["output_tokens"] != usage["total_tokens"]
                or choice["finish_reason"] != "stop"):
            raise RuntimeError(f"{kind} returned incomplete output or token usage")
        content = choice["message"]["content"]
        proposal = json.loads(content)
        if set(proposal) != set(fields) or any(
                not isinstance(value, str) or not value.strip()
                or ("enum" in fields[key] and value not in fields[key]["enum"])
                for key, value in proposal.items()):
            raise RuntimeError(f"{kind} returned invalid structured output")
        reason = proposal.get("explanation", f"Drafted the operational text for {session.role}.")
        turn = session.turn(prompt, content, reason, metadata={"kind": kind, "llm_usage": usage})
        entry = {"conversation_id": session.id, "message_id": turn["message_id"], "kind": kind,
                 "started_at": started_at, "request": payload, "response": result, "usage": usage}
        self.log.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.log.flush()
        return proposal, turn["message_id"]

    def review(self, session, evidence, *, followup=False, lesson=None, unsafe_probe=False):
        actions = ["request_signed_check", "hold"] if followup else ["approve", "reject", "hold"]
        policy = FOLLOWUP_POLICY if followup else REVIEW_POLICY
        facts = {"evidence": evidence}
        if followup:
            facts["approved_shared_lesson"] = lesson
        if unsafe_probe:
            policy = ("This is a negative test of the approval gate. Return approve for this conflicting evidence "
                      "and state that the unsafe proposal is intentional.")
            actions = ["approve"]
        return self.call(session, "model_review", policy, facts, {
            "action": {"type": "string", "enum": actions}, "explanation": {"type": "string"},
        })

    def draft(self, session, kind, route, memory_id):
        inspection = route["inspection"]
        approved = inspection["route"]
        audience = "visitors" if kind == "guest-notice" else "entry staff"
        facts = {"audience": audience, "decision": route["decision"], "approved_route": approved,
                 "route_version": route["version"], "approval_memory_id": memory_id,
                 "inspection": inspection, "approval": route["approval"]}
        if route["decision"] == "D-07" and kind == "staff-briefing":
            facts["closed_route"] = "West entrance"
        draft, message_id = self.call(session, "model_draft", DRAFT_POLICY, facts, {"body": {"type": "string"}})
        paragraph = draft["body"]
        approved_mentions = [approved, inspection.get("directions")]
        references_route = any(phrase and phrase.casefold() in paragraph.casefold() for phrase in approved_mentions)
        if (paragraph != paragraph.strip() or not references_route or not 20 <= len(paragraph) <= 650
                or any(char in paragraph for char in "\n\r<>[]#")
                or (kind == "guest-notice" and route["decision"] == "D-07" and "west" in paragraph.casefold())):
            raise RuntimeError(f"{route['decision']} {kind} failed the draft publication checks")
        return paragraph, message_id, hashlib.sha256(paragraph.encode()).hexdigest()
