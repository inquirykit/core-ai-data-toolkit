"""
A stand-in OpenAI-compatible model server for tests/test_model_server.py.

    python fake_model_server.py --port 1234 [--fail] [--key K | --basic USER:PASS] [--toolkit [BACKEND]] [--model F]

It answers /v1/chat/completions with "echo: <last user text>" (streamed
word by word when asked; a call of the first tool when given tools, and a
JSON object when given a response_format), /v1/embeddings, /v1/rerank,
/v1/images/generations and /v1/audio/transcriptions, and supports vLLM's /sleep and /wake_up and
Ollama's unload (/api/generate with keep_alive 0). A chat's top_k shows in
the reply. A user message "crash" makes it exit mid-request; --fail makes it
exit at once; a request for a model named missing... is a 404, as Ollama answers
one it has not pulled (for missing-staggered..., the n-th n tenths of a second
late), a completion with one named chat-only... a 404, as OpenAI answers a chat
model's, and a chat with one named base... a 400, as vLLM answers
a model with no chat template, and one named status-NNN... answers NNN with Retry-After 7; "posts" in the model list counts the POSTs
answered; --key K makes it answer 401 to a request without K as its bearer
token, --basic USER:PASS to one without them as basic auth; --toolkit makes it answer as another toolkit does: its model list says it
owns the models, and each reply says which of its backends answered (BACKEND,
or none: a model of its own).
"""

import argparse
import base64
import email
import email.policy
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"asleep": False, "requests": 0, "posts": 0, "missing": 0, "unloaded": []}
# With --key or --basic, every request needs it: as a bearer token, or as basic auth.
WANTED = {"auth": None}
# With --toolkit, the backend its replies say answered (None: a model of its own); absent, it is no toolkit.
TOOLKIT = {}
TOOLKIT_PATHS = ("/v1/chat/completions", "/v1/completions", "/v1/embeddings", "/v1/rerank", "/v1/audio/transcriptions")


def as_toolkit(path, body):
    """``body`` as another toolkit would send it: a reply with its ``toolkit`` field, a model list it owns."""
    if not TOOLKIT or not isinstance(body, dict):
        return body
    if path == "/v1/models":
        return {**body, "data": [{**m, "owned_by": "ai-toolkit"} for m in body["data"]]}
    if path in TOOLKIT_PATHS and ("choices" in body or "data" in body or "results" in body or "text" in body):
        return {**body, "toolkit": {"processing_ms": 1.0, "cold_start": False, "backend": TOOLKIT["backend"]}}
    return body


def last_user_text(messages):
    content = [m for m in messages if m["role"] == "user"][-1]["content"]
    if isinstance(content, str):
        return content
    kinds = [p["type"] for p in content if p["type"] != "text"]
    text = " ".join(p["text"] for p in content if p["type"] == "text")
    return f"{text} [{', '.join(kinds)}]" if kinds else text


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, status, body, headers=()):
        data = json.dumps(as_toolkit(self.path, body) if status == 200 else body).encode()
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _refused(self):
        if WANTED["auth"] is None or self.headers.get("Authorization") == WANTED["auth"]:
            return False
        self._json(401, {"error": "wrong key"})
        return True

    def do_GET(self):
        if self._refused():
            return
        if self.path == "/v1/models":
            return self._json(200, {"data": [{"id": "fake"}], "pid": os.getpid(), **STATE})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self._refused():
            return
        STATE["posts"] += 1
        if self.path == "/v1/audio/transcriptions":
            return self._transcribe(raw)
        body = json.loads(raw or b"{}")
        if str(body.get("model", "")).startswith("missing"):
            # As Ollama answers a model it has not pulled.
            STATE["missing"] += 1
            if body["model"].startswith("missing-staggered"):
                time.sleep(0.1 * STATE["missing"])
            return self._json(404, {"error": f"model '{body['model']}' not found"})
        if str(body.get("model", "")).startswith("status-"):
            return self._json(int(body["model"][7:10]), {"error": "as asked"}, [("Retry-After", "7")])
        if self.path.startswith("/sleep"):
            STATE["asleep"] = True
            return self._json(200, {})
        if self.path == "/wake_up":
            STATE["asleep"] = False
            return self._json(200, {})
        if self.path == "/api/generate" and body.get("keep_alive") == 0:
            STATE["unloaded"].append(body["model"])
            return self._json(200, {"done": True})
        if self.path == "/v1/embeddings":
            return self._json(200, {
                "data": [{"index": i, "embedding": [float(len(t)), 1.0]} for i, t in reversed(list(enumerate(body["input"])))],
                "usage": {"prompt_tokens": 3},
            })
        if self.path == "/v1/images/generations":
            # PNG's first bytes, then JPEG's.
            made = [{"b64_json": b} for b in ("iVBORw0KGgo=", "/9j/4AAQSkY=")][: body["n"]]
            return self._json(200, {"data": made if body["response_format"] == "b64_json" else []})
        if self.path == "/v1/rerank":
            # Longer documents score higher; answered in request order, so the client must sort.
            results = [{"index": i, "relevance_score": float(len(d))} for i, d in enumerate(body["documents"])]
            if body.get("top_n"):
                results = sorted(results, key=lambda r: -r["relevance_score"])[: body["top_n"]]
            return self._json(200, {"results": results, "usage": {"total_tokens": 5}})
        if self.path == "/v1/completions":
            if body["model"].startswith("chat-only"):
                return self._json(404, {"error": "This is a chat model and not supported in the v1/completions endpoint"})
            return self._complete(body)
        if self.path != "/v1/chat/completions":
            return self._json(404, {"error": "not found"})
        if body["model"].startswith("base"):
            return self._json(400, {"error": "this model has no chat template"})
        if STATE["asleep"]:
            return self._json(503, {"error": "asleep"})
        STATE["requests"] += 1
        text = last_user_text(body["messages"])
        if text == "crash":
            os._exit(3)
        if text == "bad":
            return self._json(400, {"error": "bad request"})
        reply = f"echo: {text} (model={body['model']}, max_tokens={body.get('max_tokens')})"
        if "top_k" in body:
            reply += f" top_k={body['top_k']}"
        if body.get("tools"):
            name = body["tools"][0]["function"]["name"]
            call = {"id": "call_fake", "type": "function", "function": {"name": name, "arguments": json.dumps({"q": text})}}
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            if not body.get("stream"):
                return self._json(200, {"choices": [{"message": message, "finish_reason": "tool_calls"}]})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            # Arguments arrive in fragments, as vLLM sends them.
            head = {"index": 0, "id": "call_fake", "type": "function", "function": {"name": name, "arguments": ""}}
            for fragment in (head, {"index": 0, "function": {"arguments": call["function"]["arguments"]}}):
                self.wfile.write(f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [fragment]}}]})}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        if body.get("response_format"):
            reply = json.dumps({"echo": text, "format": body["response_format"]["type"]})
        usage = {"prompt_tokens": 3, "completion_tokens": len(reply.split(" ")), "total_tokens": 3 + len(reply.split(" "))}
        if not body.get("stream"):
            return self._json(200, {"choices": [{"message": {"role": "assistant", "content": reply}}], "usage": usage})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for word in reply.split(" "):
            chunk = {"choices": [{"delta": {"content": word + " "}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        if (body.get("stream_options") or {}).get("include_usage"):
            # As vLLM does: a last chunk with no choices and the usage (and, from a toolkit, its toolkit field).
            self.wfile.write(f"data: {json.dumps(as_toolkit(self.path, {'choices': [], 'usage': usage}))}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def _complete(self, body):
        """/v1/completions, vLLM style: tokens carry their own spaces, so joining them gives the text.

        A text prompt's tokens are its words; a token-ID prompt's are 't<id>'. The
        completion is " echo:" and the first prompt token, with made-up log probabilities.
        """
        import re

        prompt = body.get("prompt", "")
        if isinstance(prompt, list):
            prompt_tokens = [f"t{i}" if n == 0 else f" t{i}" for n, i in enumerate(prompt)]
        else:
            prompt_tokens = re.findall(r"\s*\S+", prompt)
        new = ([" echo:"] + [" " + prompt_tokens[0].strip()] if prompt_tokens else [" echo:"])[: body.get("max_tokens", 16)]
        tokens = (prompt_tokens if body.get("echo") else []) + new
        choice = {"index": 0, "text": "".join(tokens), "finish_reason": "stop", "logprobs": None}
        if body.get("logprobs") is not None:
            logprobs = [None if (body.get("echo") and i == 0) else -0.5 * (i + 1) for i in range(len(tokens))]
            top = [None if lp is None else {tok: lp, "other": lp - 1} for tok, lp in zip(tokens, logprobs)]
            offsets, at = [], 0
            for tok in tokens:
                offsets.append(at)
                at += len(tok)
            choice["logprobs"] = {"tokens": tokens, "token_logprobs": logprobs, "top_logprobs": top, "text_offset": offsets}
        usage = {"prompt_tokens": len(prompt_tokens), "completion_tokens": len(new), "total_tokens": len(prompt_tokens) + len(new)}
        self._json(200, {"choices": [choice], "usage": usage})

    def _transcribe(self, raw):
        # Multipart form: parse it with the email package (cgi is gone).
        message = email.message_from_bytes(
            f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + raw, policy=email.policy.HTTP)
        fields = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
        audio = fields["file"].get_content()
        text = f"{len(audio)} bytes of {fields['file'].get_filename()} for {fields['model'].get_content()}"
        language = fields["language"].get_content() if "language" in fields else None
        reply = {"text": f" {text} ", "language": language}
        if fields["response_format"].get_content() == "verbose_json":
            # OpenAI's verbose_json names the language it heard (english), not its code.
            reply.update(duration=1.5, language=language or "english",
                         segments=[{"id": 0, "start": 0.0, "end": 1.5, "text": f" {text} "}])
        self._json(200, reply)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--fail", action="store_true")
    parser.add_argument("--key")
    parser.add_argument("--basic")
    parser.add_argument("--toolkit", nargs="?", const="")
    parser.add_argument("--model", help="The weights a real server would load; ignored")
    args = parser.parse_args()
    if args.fail:
        sys.exit(7)
    if args.key:
        WANTED["auth"] = f"Bearer {args.key}"
    if args.basic:
        WANTED["auth"] = "Basic " + base64.b64encode(args.basic.encode()).decode()
    if args.toolkit is not None:
        TOOLKIT["backend"] = args.toolkit or None
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
