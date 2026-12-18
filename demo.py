"""Локальный демостенд. Все деньги, ключи и данные вымышлены."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread

ROOT = Path(__file__).parent


@contextmanager
def demo_server(build):
    class Demo(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, code, payload, kind="application/json"):
            data = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/":
                self.send(200, (ROOT / "demo.html").read_text(encoding="utf-8").replace(
                    "__BUILD__", build), "text/html")
            elif self.path == "/v1/models":
                self.send(200, {"object": "list", "data": [{"id": "demo", "object": "model"}]})
            else:
                self.send(404, {"error": {"code": "not_found"}})

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            if self.path == "/billing/simulate":
                start = 100
                if data["event"] == "redeem":
                    self.send(200, {"before": start, "balance": start + 50})
                elif data["event"] == "success":
                    tokens = data.get("tokens")
                    currency = data.get("currency", "RUB")
                    if type(tokens) is not int or not 1 <= tokens <= 20 or currency not in ("RUB", "POINT"):
                        self.send(422, {"error": {"code": "invalid_input"}})
                        return
                    cost = tokens * 2
                    multiplier = 2 if build == "buggy" else 1
                    self.send(200, {"before": start, "cost": cost, "balance": start - cost * multiplier, "currency": currency})
                else:
                    self.send(200, {"before": start, "balance": start})
                return
            if self.path != "/v1/chat/completions":
                self.send(404, {"error": {"code": "not_found"}})
                return
            model = data.get("model")
            if model == "limited":
                self.send(429, {"error": {"code": "rate_limit_exceeded"}})
            elif model != "demo":
                self.send(400, {"error": {"code": "model_not_found"}})
            elif data.get("stream"):
                items = [
                    {"choices": [{"delta": {"content": "При"}}]},
                    {"choices": [{"delta": {"content": "вет"}, "finish_reason": "stop"}]},
                ]
                body = "".join("data: " + json.dumps(item, ensure_ascii=False) + "\n\n" for item in items)
                self.send(200, body + "data: [DONE]\n\n", "text/event-stream")
            else:
                self.send(200, {"choices": [{"message": {"content": "Привет"}, "finish_reason": "stop"}]})

    with ThreadingHTTPServer(("127.0.0.1", 0), Demo) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()
