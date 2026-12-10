"""
签放台 Web 服务（仅 Python 标准库 + 可选 numpy 加速）。

启动：
  python -m app.server            # 默认 0.0.0.0:8000 与 8080
环境变量：
  STATION_PORTS   逗号分隔端口（默认 "8000,8080"）
  STATION_HOST    监听地址（默认 0.0.0.0）
  STATION_STATE   状态文件路径
  STATION_BACKEND auto|numpy|pure
"""

from __future__ import annotations

import json
import os
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .station import Station, StationError

WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_BODY = 2 * 1024 * 1024

STATION: Station | None = None

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/favicon.ico": (None, "image/x-icon"),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "TubeSignoff/1.0"
    protocol_version = "HTTP/1.1"

    # 静默默认访问日志之外的精简日志
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---------- 基础响应 ----------

    def _send_json(self, obj: dict, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, rel: str, ctype: str):
        path = WEB_DIR / rel
        try:
            data = path.read_bytes()
        except OSError:
            self._send_json({"ok": False, "error": {"code": "not_found",
                                                    "message": rel}}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > MAX_BODY:
            raise StationError("body_too_large", "请求体超过 2MiB", 413)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise StationError("bad_json", "请求体不是合法 JSON", 400)
        if not isinstance(data, dict):
            raise StationError("bad_json", "JSON 顶层必须是对象", 400)
        return data

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---------- GET ----------

    def do_GET(self):
        try:
            path = urlparse(self.path).path
            if path in STATIC_FILES:
                rel, ctype = STATIC_FILES[path]
                if rel is None:
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_static(rel, ctype)
                return
            if path in ("/api/health", "/health", "/healthz", "/api/healthz"):
                st = STATION.public_state()
                self._send_json({"ok": True, "status": "healthy",
                                 "service": "tube-signoff-station",
                                 "grid": st["grid"], "backend": st["backend"],
                                 "p": st["p"], "L": st["L"],
                                 "verdict": st["verdict"],
                                 "uptime_s": st["uptime_s"]})
                return
            if path in ("/api/state", "/api/status", "/status"):
                self._send_json(STATION.public_state())
                return
            if path == "/api/field":
                self._send_json({"ok": True, **STATION.field()})
                return
            if path == "/api/config":
                st = STATION.public_state()
                self._send_json({"ok": True, "config": st["config"],
                                 "grids": st["grids"]})
                return
            self._send_json({"ok": False, "error": {"code": "not_found",
                                                    "message": f"未知路径 {path}"}}, 404)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._send_json({"ok": False, "error": {"code": "internal",
                                                    "message": str(exc)}}, 500)

    # ---------- POST ----------

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            data = self._read_json()
            if path == "/api/reset":
                self._send_json(STATION.reset())
                return
            if path in ("/api/grid", "/api/set-grid", "/api/grid-set"):
                self._send_json(STATION.set_grid(data.get("grid")))
                return
            if path in ("/api/pump", "/api/evacuate", "/api/draw", "/api/抽排"):
                self._send_json(STATION.pump(data.get("S"), data.get("tau"),
                                             dt=float(data.get("dt", 0.01))))
                return
            if path in ("/api/check", "/api/leak", "/api/leak-check",
                        "/api/leakcheck", "/api/check-leak", "/api/检漏"):
                self._send_json(STATION.check(data.get("p_end"),
                                              dt=float(data.get("dt", 0.01))))
                return
            if path in ("/api/plan", "/api/pm", "/api/sign", "/api/seal-plan",
                        "/api/tau", "/api/签放"):
                self._send_json(STATION.plan(data.get("pm"),
                                             dt=float(data.get("dt", 0.05))))
                return
            if path == "/api/calibration":
                self._send_json({"ok": True, **STATION.calibration()})
                return
            self._send_json({"ok": False, "error": {"code": "not_found",
                                                    "message": f"未知路径 {path}"}}, 404)
        except StationError as exc:
            body = {"ok": False, "error": {"code": exc.code, "message": exc.message}}
            if exc.payload:
                body.update(exc.payload)
            self._send_json(body, exc.status)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._send_json({"ok": False, "error": {"code": "internal",
                                                    "message": f"{type(exc).__name__}: {exc}"}},
                            500)


def serve_port(host: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    t = threading.Thread(target=httpd.serve_forever, name=f"http-{port}", daemon=True)
    t.start()
    sys.stderr.write(f"[station] listening on http://{host}:{port}\n")
    return httpd


def main():
    global STATION
    host = os.environ.get("STATION_HOST", "0.0.0.0")
    ports_env = os.environ.get("STATION_PORTS", "8000,8080")
    ports = [int(p) for p in ports_env.split(",") if p.strip()]
    backend = os.environ.get("STATION_BACKEND", "auto")
    state_path = os.environ.get("STATION_STATE") or None
    STATION = Station(state_path=state_path, backend=backend)
    sys.stderr.write(f"[station] backend={STATION.backend_name} grid={STATION.grid} "
                     f"state={STATION.state_path}\n")
    servers = []
    for port in ports:
        try:
            servers.append(serve_port(host, port))
        except OSError as exc:
            sys.stderr.write(f"[station] port {port} unavailable: {exc}\n")
    if not servers:
        raise SystemExit("no port could be bound")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        for s in servers:
            s.shutdown()


if __name__ == "__main__":
    main()
