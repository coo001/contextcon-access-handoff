"""Minimal Streamable HTTP transport for Meko's MCP tools."""
import json
import time
from collections import Counter
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class MekoError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def without_bytes(value):
    if isinstance(value, dict):
        return {key: without_bytes(item) for key, item in value.items() if key != "content_base64"}
    if isinstance(value, list):
        return [without_bytes(item) for item in value]
    return value


class Meko:
    def __init__(self, url, token, log):
        self.url = url
        self.log = log
        self.opens = build_opener(NoRedirect())
        self.headers = {"Authorization": f"Bearer {token}", "User-Agent": "access-handoff-spike/1.0"}
        self.calls = Counter()
        self.request_id = 0
        self.datapack = None
        hello = self.rpc("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "access-handoff-spike", "version": "1.0"},
        })
        self.server = hello["serverInfo"]
        self.headers["MCP-Protocol-Version"] = hello["protocolVersion"]
        self.rpc("notifications/initialized", {}, notification=True)

    def rpc(self, method, params, notification=False):
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            self.request_id += 1
            request["id"] = self.request_id
        headers = self.headers | {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        try:
            with self.opens.open(Request(self.url, json.dumps(request).encode(), headers), timeout=20) as response:
                session_id = response.headers.get("Mcp-Session-Id")
                if session_id:
                    self.headers["Mcp-Session-Id"] = session_id
                if notification:
                    return None
                if response.headers.get_content_type() == "text/event-stream":
                    for line in response:
                        if line.startswith(b"data:"):
                            payload = json.loads(line[5:])
                            if payload.get("id") == request["id"]:
                                break
                    else:
                        raise MekoError(f"{method}: response stream ended")
                else:
                    payload = json.load(response)
        except HTTPError as err:
            raise MekoError(f"{method}: HTTP {err.code}") from None
        except (URLError, TimeoutError) as err:
            raise MekoError(f"{method}: {err}") from None
        if "error" in payload:
            raise MekoError(f"{method}: {payload['error'].get('message', 'MCP error')}")
        return payload["result"]

    def tool(self, name, /, **arguments):
        if self.datapack:
            arguments.setdefault("datapack_id", self.datapack)
        start = time.monotonic()
        sent_at = utc_now()
        self.calls[name] += 1
        entry = {"tool": name, "sent_at": sent_at, "arguments": without_bytes(arguments)}
        try:
            reply = self.rpc("tools/call", {"name": name, "arguments": arguments})
            raw = reply.get("structuredContent")
            if raw is None:
                raw = next(part["text"] for part in reply.get("content", []) if part["type"] == "text")
            if isinstance(raw, dict) and set(raw) == {"result"}:
                raw = raw["result"]
            result = json.loads(raw) if isinstance(raw, str) else raw
            if reply.get("isError") or (isinstance(result, dict) and (result.get("error") or result.get("success") is False)):
                raise MekoError(f"{name}: {result}")
            entry["response"] = without_bytes(result)
            return result
        except (MekoError, ValueError, StopIteration) as err:
            entry["error"] = str(err)
            raise MekoError(f"{name}: {err}") from None
        finally:
            entry["received_at"] = utc_now()
            entry["client_ms"] = round((time.monotonic() - start) * 1000, 1)
            self.log.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self.log.flush()

    def local_trace(self, conversation):
        request = Request(f"{self.url.removesuffix('/mcp')}/api/v1/datapacks/{self.datapack}/conversations/{conversation}",
                          headers={key: self.headers[key] for key in ("Authorization", "User-Agent")})
        with self.opens.open(request, timeout=10) as response:
            return without_bytes(json.load(response))


class Session:
    def __init__(self, meko, run, role, title, *, associate_run=False):
        self.meko = meko
        self.role = role
        self.id = meko.tool("conversation_create", agent_id=role, session_id=f"{run}:{title}",
                            **({"run_id": run} if associate_run else {}),
                            title=f"{title} · {run}")["id"]

    def call(self, tool, **arguments):
        return self.meko.tool(tool, agent_id=self.role, conversation_id=self.id, **arguments)

    def turn(self, input_text, output, reason, *, metadata=None, seed=None):
        extra = {}
        if metadata is not None:
            extra["metadata"] = json.dumps(metadata, ensure_ascii=False)
        if seed is not None:
            extra["seed"] = seed
        return self.call("conversation_add_message", input=input_text, output=output, reasoning=reason, **extra)

    def remember(self, label, record):
        text = f"{label}\n{json.dumps(record, ensure_ascii=False, sort_keys=True)}"
        return self.call("memory_add", text=text)["results"][0]["id"]
