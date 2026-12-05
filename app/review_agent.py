"""Evidence review with a llama.cpp model on this machine."""
import json
import os
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from meko import NoRedirect, utc_now

DECISION_POLICY = """Review the venue route evidence, then choose one action:
reject a duplicate if the evidence has verified_duplicate_of.
reject a stale outage if the evidence has verified_restoration.
approve only if a passed inspection is signed by Facilities duty lead and a Venue lead approval references that inspection and route.
hold for all other cases, including missing signatures or conflicting reports.
Explain the specific cause in one short sentence with the available evidence IDs."""
FOLLOWUP_POLICY = """A signed Facilities inspection is mandatory before clearing the route.
Your task is to choose the next step for an unsigned report. An available approved shared rule authorizes a request.
Choose request_signed_check only if the input includes an approved shared rule authorizing this request.
Otherwise choose hold and say the report needs a signed inspection and there is no approved rule to send the request.
Write one short factual sentence."""

class ReviewAgent:
    def __init__(self, log):
        url = urlsplit(os.environ.get("HANDOFF_LLM_URL", "http://127.0.0.1:11438"))
        if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost", "::1")
                or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError("HANDOFF_LLM_URL must be a loopback HTTP origin")
        self.url = f"http://{url.netloc}/v1/chat/completions"
        self.model = os.environ.get("HANDOFF_MODEL", "qwen2.5:7b")
        self.opens = build_opener(ProxyHandler({}), NoRedirect())
        self.log = log

    def review(self, session, evidence, *, followup=False, lesson=None):
        actions = ("hold", "request_signed_check") if followup else ("approve", "reject", "hold")
        schema = {"type": "object", "properties": {"action": {"enum": actions}, "explanation": {"type": "string"}},
                  "required": ["action", "explanation"], "additionalProperties": False}
        policy = FOLLOWUP_POLICY if followup else DECISION_POLICY
        prompt = "Evidence: " + json.dumps(evidence, ensure_ascii=False)
        if followup:
            prompt += "\nShared lesson: " + (json.dumps(lesson, ensure_ascii=False) if lesson else "NO SHARED LESSON")
        payload = {"model": self.model, "stream": False, "temperature": 0, "seed": 42, "max_tokens": 120,
                   "response_format": {"type": "json_schema", "json_schema": {"name": "route_review", "schema": schema}},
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
                 "latency_ms": round((time.monotonic() - start) * 1000, 1)}
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
        if (min(usage["input_tokens"], usage["output_tokens"]) <= 0 or usage["total_tokens"] != measured["total_tokens"]
                or choice["finish_reason"] != "stop"):
            raise RuntimeError("The local model did not return complete token usage")
        content = choice["message"]["content"]
        entry = {"conversation_id": session.id, "started_at": started_at, "request": payload,
                 "response": result, "usage": usage}
        self.log.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.log.flush()
        proposal = json.loads(content)
        if proposal.get("action") not in actions or not proposal.get("explanation", "").strip():
            raise RuntimeError("The local model returned an invalid review")
        session.turn(prompt, content, proposal["explanation"], metadata={"kind": "model_review", "llm_usage": usage})
        return proposal["action"]
