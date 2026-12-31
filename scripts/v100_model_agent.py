#!/usr/bin/env python3
"""Optional lightweight V100 Model Switcher Agent (stdlib-only).

Run this on your V100 GPU server alongside an SSH reverse tunnel to odyssey:
  ssh -NT -R 127.0.0.1:8000:127.0.0.1:8000 -R 127.0.0.1:8001:127.0.0.1:8001 odyssey

Example models.json:
{
  "VoltaXceed-Dense-32B": [
    "python3", "-m", "vllm.entrypoints.openai.api_server",
    "--model", "/models/VoltaXceed-Dense-32B",
    "--served-model-name", "VoltaXceed-Dense-32B",
    "--host", "127.0.0.1", "--port", "8000", "--dtype", "float16"
  ],
  "Qwen3-32B-FP16": [
    "/usr/local/bin/llama-server", "-m", "/models/Qwen3-32B-Q8_0.gguf",
    "--alias", "Qwen3-32B-FP16", "--host", "127.0.0.1", "--port", "8000", "-ngl", "99"
  ]
}

Then in gptapikeyrice Settings -> 공급자 키 -> 로컬 AI 서버:
  - Base URL: http://127.0.0.1:8000/v1
  - 신호 전송 방식: HTTP 제어 API 호출
  - 로드 제어 URL: http://127.0.0.1:8001/load
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time


class V100ModelManager:
    def __init__(self, models_map: dict[str, list[str]], stop_grace: float = 10.0):
        self.models_map = models_map
        self.stop_grace = stop_grace
        self.lock = threading.RLock()
        self.current_model: str | None = None
        self.proc: subprocess.Popen | None = None
        self.started_at: float = 0.0

    def _stop_locked(self):
        proc = self.proc
        self.proc = None
        self.current_model = None
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            proc.terminate()
        deadline = time.monotonic() + self.stop_grace
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.2)
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait(timeout=5)

    def load(self, model: str) -> dict:
        with self.lock:
            if model not in self.models_map:
                raise KeyError(f"Unknown model: {model}. Configured: {sorted(self.models_map)}")
            if self.current_model == model and self.proc is not None and self.proc.poll() is None:
                return {"ok": True, "status": "already_running", "model": model}
            self._stop_locked()
            argv = self.models_map[model]
            self.proc = subprocess.Popen(argv, start_new_session=True)
            self.current_model = model
            self.started_at = time.monotonic()
            return {"ok": True, "status": "loading", "model": model, "pid": self.proc.pid}

    def unload(self) -> dict:
        with self.lock:
            prev = self.current_model
            self._stop_locked()
            return {"ok": True, "status": "unloaded", "previous_model": prev}

    def status(self) -> dict:
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            if not running:
                self.current_model = None
            return {
                "ok": True,
                "running": running,
                "current_model": self.current_model,
                "configured_models": sorted(self.models_map.keys()),
                "uptime_seconds": round(time.monotonic() - self.started_at, 1) if running else 0.0,
            }


def main():
    parser = argparse.ArgumentParser(description="On-demand V100 model switcher HTTP control agent")
    parser.add_argument("--config", required=True, help="Path to JSON file mapping model_id -> argv list")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8001, help="Bind port (default: 8001)")
    parser.add_argument("--token", default="", help="Optional Bearer token matching gptapikeyrice local API key")
    args = parser.parse_args()

    raw = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not all(isinstance(v, list) and v for v in raw.values()):
        raise SystemExit("Config must be a JSON object mapping model_id -> non-empty argv array")
    manager = V100ModelManager(raw)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            print(f"[v100-agent] {self.address_string()} {fmt % a}", flush=True)

        def _auth_ok(self) -> bool:
            if not args.token:
                return True
            return self.headers.get("Authorization") == f"Bearer {args.token}"

        def _reply(self, code: int, body: dict):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self._auth_ok():
                return self._reply(401, {"error": "Unauthorized"})
            if self.path.rstrip("/") in ("", "/status", "/health"):
                return self._reply(200, manager.status())
            return self._reply(404, {"error": "Not found"})

        def do_POST(self):
            if not self._auth_ok():
                return self._reply(401, {"error": "Unauthorized"})
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            action = body.get("action") or ("unload" if self.path.rstrip("/") == "/unload" else "load")
            if action == "unload":
                return self._reply(200, manager.unload())
            if action == "load":
                model = str(body.get("model") or "").strip()
                if not model:
                    return self._reply(400, {"error": "model is required"})
                try:
                    return self._reply(202, manager.load(model))
                except KeyError as exc:
                    return self._reply(404, {"error": str(exc)})
            return self._reply(400, {"error": f"Unknown action: {action}"})

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[v100-agent] Listening on http://{args.host}:{args.port} ({len(raw)} models configured)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager.unload()
        httpd.server_close()


if __name__ == "__main__":
    main()
