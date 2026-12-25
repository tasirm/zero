"""Token-protected local Wi-Fi Phone Remote Control server (#9).
Off by default; binds to 0.0.0.0 only when explicitly enabled."""

from __future__ import annotations

import hmac
import json
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse


def _local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


_MOBILE_HTML = """<!doctype html>
<html><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Zero Remote</title>
<style>
body{margin:0;padding:18px;background:#08090C;color:#F4F6FB;font-family:-apple-system,Segoe UI,sans-serif;}
.card{background:#101218;border:1px solid #252936;border-radius:14px;padding:14px;margin-bottom:14px;}
h1{font-size:20px;margin:0 0 6px 0;color:#38BDF8;} .sub{color:#8F97AD;font-size:13px;}
input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #252936;background:#171A23;color:#fff;font-size:15px;margin-bottom:10px;}
button{padding:12px 14px;border-radius:10px;border:none;font-size:14px;font-weight:700;color:#08090C;background:#38BDF8;cursor:pointer;}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:8px;}
.stop{background:#F43F5E;color:#fff;width:100%;font-size:16px;padding:14px;}
.ok{color:#34D399;font-size:13px;min-height:18px;margin-top:8px;}
.sig{text-align:center;color:#64748B;font-size:11px;margin-top:14px;}
</style></head><body>
<div class="card"><h1>Zero Remote</h1><div class="sub" id="st">Zero Desktop AI · Connected to your PC</div></div>
<div class="card">
  <input id="cmd" placeholder="Zero, what should we do?">
  <button style="width:100%" onclick="send(document.getElementById('cmd').value)">Send Command</button>
  <div class="ok" id="msg"></div>
</div>
<div class="card">
  <div class="grid">
    <button onclick="send('open microsoft edge')">Open Edge</button>
    <button onclick="send('open notepad')">Open Notepad</button>
    <button onclick="send('pause video')">Play / Pause</button>
    <button onclick="send('mute')">Mute Audio</button>
    <button onclick="send('volume up')">Volume +</button>
    <button onclick="send('volume down')">Volume −</button>
    <button onclick="send('next tab')">Next Tab</button>
    <button onclick="send('take a screenshot')">Screenshot</button>
  </div>
</div>
<button class="stop" onclick="stopAll()">⛔ EMERGENCY STOP</button>
<div class="sig">Zero · Crafted by Tasir</div>
<script>
const tok = new URLSearchParams(location.search).get('t') || '';
async function send(t){
  if(!t || !t.trim()) return;
  const r = await fetch('/api/task?t='+encodeURIComponent(tok),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t})});
  const d = await r.json();
  document.getElementById('msg').textContent = d.ok ? 'Sent: '+t : 'Error: '+(d.error||'denied');
  if(d.ok) document.getElementById('cmd').value = '';
}
async function stopAll(){
  await fetch('/api/stop?t='+encodeURIComponent(tok),{method:'POST'});
  document.getElementById('msg').textContent = 'Stopped!';
}
</script></body></html>"""


class PhoneRemoteServer:
    """Lightweight LAN HTTP remote server with random per-start bearer token."""

    def __init__(
        self,
        on_task: Callable[[str], None],
        on_stop: Callable[[], None],
        port: int = 8778,
    ) -> None:
        self.on_task = on_task
        self.on_stop = on_stop
        self.port = port
        self.token = ""
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def is_running(self) -> bool:
        return self._server is not None

    @property
    def url(self) -> str:
        if not self._server or not self.token:
            return ""
        return f"http://{_local_ip()}:{self.port}/?t={self.token}"

    def start(self) -> tuple[bool, str]:
        if self._server is not None:
            return True, self.url
        self.token = secrets.token_urlsafe(18)
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _auth_ok(self) -> bool:
                qs = parse_qs(urlparse(self.path).query)
                presented = (qs.get("t") or [""])[0]
                return bool(presented) and hmac.compare_digest(presented, parent.token)

            def _json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if not self._auth_ok():
                    self.send_response(403)
                    self.end_headers()
                    return
                body = _MOBILE_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if not self._auth_ok():
                    self._json(403, {"ok": False, "error": "unauthorized"})
                    return
                path = urlparse(self.path).path
                if path == "/api/stop":
                    parent.on_stop()
                    self._json(200, {"ok": True})
                    return
                if path == "/api/task":
                    try:
                        n = int(self.headers.get("Content-Length", "0"))
                        data = json.loads(self.rfile.read(min(n, 4096)).decode("utf-8"))
                        txt = str(data.get("text", "")).strip()
                        if txt:
                            parent.on_task(txt)
                            self._json(200, {"ok": True})
                            return
                    except Exception:
                        pass
                    self._json(400, {"ok": False, "error": "invalid command"})
                    return
                self._json(404, {"ok": False, "error": "not found"})

        try:
            self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
            self._thread = threading.Thread(target=self._server.serve_forever, name="FreefallRemote", daemon=True)
            self._thread.start()
            return True, self.url
        except Exception as exc:
            self._server = None
            return False, f"Remote server error: {exc}"

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        self.token = ""
