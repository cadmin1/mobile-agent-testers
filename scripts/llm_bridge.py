#!/usr/bin/env python3
# Anthropic Messages API -> OpenAI chat/completions bridge.
# The API key is read ONLY from the LLM_API_KEY environment variable.
# No request headers, keys, prompts or responses are ever logged.
import os, json, uuid, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("UPSTREAM_URL", "").rstrip("/")
KEY = os.environ.get("LLM_API_KEY", "")
MODEL_FALLBACK = os.environ.get("MODEL", "")
PORT = int(os.environ.get("BRIDGE_PORT", "8790"))

def text_blocks(v):
    if isinstance(v, str): return v
    if isinstance(v, list):
        return "\n".join(b.get("text", "") for b in v if isinstance(b, dict))
    return ""

def convert_in(body):
    out = []
    sys = body.get("system")
    if sys:
        s = text_blocks(sys)
        if s: out.append({"role": "system", "content": s})
    for m in body.get("messages", []):
        role, c = m.get("role"), m.get("content")
        if isinstance(c, str):
            out.append({"role": role, "content": c}); continue
        if not isinstance(c, list):
            out.append({"role": role, "content": str(c)}); continue
        parts, calls, tool_id, tool_text = [], [], None, []
        for b in c:
            if not isinstance(b, dict): continue
            t = b.get("type")
            if t == "text":
                parts.append({"type": "text", "text": b.get("text", "")})
            elif t == "image":
                src = b.get("source") or {}
                if src.get("type") == "base64":
                    parts.append({"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (src.get("media_type", "image/png"), src.get("data", ""))}})
                elif src.get("type") == "url":
                    parts.append({"type": "image_url", "image_url": {"url": src.get("url", "")}})
            elif t == "tool_use":
                calls.append({"id": b.get("id") or ("call_" + uuid.uuid4().hex[:12]), "type": "function",
                              "function": {"name": b.get("name", ""), "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False)}})
            elif t == "tool_result":
                tool_id = b.get("tool_use_id"); tool_text.append(text_blocks(b.get("content")))
        if calls:
            out.append({"role": "assistant", "content": None, "tool_calls": calls})
        elif role == "tool" or tool_id:
            out.append({"role": "tool", "tool_call_id": tool_id or "", "content": "\n".join(tool_text)})
        elif parts and all(x.get("type") == "text" for x in parts):
            out.append({"role": role, "content": "\n".join(x["text"] for x in parts)})
        else:
            out.append({"role": role, "content": parts})
    return out

def convert_tools(tools):
    res = []
    for t in tools or []:
        if not isinstance(t, dict): continue
        name = t.get("name") or (t.get("function") or {}).get("name")
        if not name: continue
        schema = t.get("input_schema") or (t.get("function") or {}).get("parameters") or {"type": "object", "properties": {}}
        res.append({"type": "function", "function": {"name": name, "description": t.get("description", ""), "parameters": schema}})
    return res

def upstream_body(body):
    d = {"model": body.get("model") or MODEL_FALLBACK, "messages": convert_in(body),
         "max_tokens": body.get("max_tokens", 4096), "stream": bool(body.get("stream", True))}
    tools = convert_tools(body.get("tools"))
    if tools: d["tools"] = tools
    if body.get("temperature") is not None: d["temperature"] = body["temperature"]
    return d

def sse(obj, event=None):
    s = ("event: " + event + "\n") if event else ""
    return (s + "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")

def msg_start(model, tokens):
    return sse({"type": "message_start", "message": {"id": "msg_" + uuid.uuid4().hex, "type": "message",
        "role": "assistant", "model": model, "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": tokens, "output_tokens": 0}}}, "message_start")

def block_start(idx, block): return sse({"type": "content_block_start", "index": idx, "content_block": block}, "content_block_start")
def block_delta(idx, delta): return sse({"type": "content_block_delta", "index": idx, "delta": delta}, "content_block_delta")
def block_stop(idx): return sse({"type": "content_block_stop", "index": idx}, "content_block_stop")
def msg_delta(stop, out_tokens):
    return sse({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": out_tokens}}, "message_delta")
def msg_stop(): return sse({"type": "message_stop"}, "message_stop")

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args): pass
    def _err(self, code, msg):
        b = json.dumps({"type": "error", "error": {"type": "api_error", "message": msg}}).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/v1/messages", "/v1/messages/count_tokens"):
            self._err(404, "not found"); return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            self._err(400, "bad json"); return
        if path.endswith("count_tokens"):
            b = json.dumps({"input_tokens": max(1, len(json.dumps(body)) // 4)}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        payload = upstream_body(body)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(UPSTREAM + "/chat/completions", data=data,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + KEY}, method="POST")
        model = payload["model"]
        try: resp = urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e: self._err(e.code, "upstream error"); return
        except Exception: self._err(502, "upstream unavailable"); return
        if not payload["stream"]:
            try:
                o = json.loads(resp.read()); ch = o["choices"][0]; m = ch.get("message") or {}
                content = []
                if m.get("content"): content.append({"type": "text", "text": m["content"]})
                for tc in m.get("tool_calls") or []:
                    try: inp = json.loads((tc.get("function") or {}).get("arguments") or "{}")
                    except Exception: inp = {}
                    content.append({"type": "tool_use", "id": tc.get("id") or ("toolu_" + uuid.uuid4().hex[:12]),
                                    "name": (tc.get("function") or {}).get("name", ""), "input": inp})
                out = {"id": "msg_" + uuid.uuid4().hex, "type": "message", "role": "assistant", "model": model,
                       "content": content, "stop_reason": "tool_use" if ch.get("finish_reason") == "tool_calls" else "end_turn",
                       "stop_sequence": None, "usage": {"input_tokens": max(1, len(json.dumps(body)) // 4),
                       "output_tokens": (o.get("usage") or {}).get("completion_tokens", 0)}}
                b = json.dumps(out, ensure_ascii=False).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            except Exception: self._err(502, "upstream response error")
            return
        self.send_response(200); self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache"); self.send_header("Connection", "close"); self.end_headers()
        in_tok = max(1, len(json.dumps(body)) // 4)
        try:
            self.wfile.write(msg_start(model, in_tok))
            next_idx = 0; text_idx = None; tool_idx = {}; out_tok = 0
            for raw in resp:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"): continue
                ps = line[5:].strip()
                if ps == "[DONE]": break
                try: chunk = json.loads(ps)
                except Exception: continue
                ch = (chunk.get("choices") or [{}])[0]; d = ch.get("delta") or {}
                if d.get("content"):
                    if text_idx is None:
                        text_idx = next_idx; next_idx += 1
                        self.wfile.write(block_start(text_idx, {"type": "text", "text": ""}))
                    self.wfile.write(block_delta(text_idx, {"type": "text_delta", "text": d["content"]}))
                for tc in d.get("tool_calls") or []:
                    i = tc.get("index", 0); fn = tc.get("function") or {}
                    if i not in tool_idx:
                        tool_idx[i] = next_idx; next_idx += 1
                        self.wfile.write(block_start(tool_idx[i], {"type": "tool_use",
                            "id": tc.get("id") or ("toolu_" + uuid.uuid4().hex[:12]), "name": fn.get("name", ""), "input": {}}))
                    if fn.get("arguments"):
                        self.wfile.write(block_delta(tool_idx[i], {"type": "input_json_delta", "partial_json": fn["arguments"]}))
                if chunk.get("usage"): out_tok = (chunk["usage"] or {}).get("completion_tokens", out_tok)
            seen = sorted(set(list(tool_idx.values()) + ([text_idx] if text_idx is not None else [])))
            for idx in seen: self.wfile.write(block_stop(idx))
            self.wfile.write(msg_delta("tool_use" if tool_idx else "end_turn", out_tok))
            self.wfile.write(msg_stop()); self.wfile.flush()
        except Exception: pass

if __name__ == "__main__":
    if not UPSTREAM or not KEY: raise SystemExit("UPSTREAM_URL and LLM_API_KEY are required")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
