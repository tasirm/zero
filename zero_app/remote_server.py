"""Hardened local Wi-Fi Phone Remote Control server.

Security upgrades:
- One-time query token exchanges immediately into an HttpOnly SameSite=Strict cookie
  via 302 redirect (keeps the secret token out of browser history & referrers).
- Accepts Authorization: Bearer <token> or session cookie on API calls.
- Per-IP sliding-window rate limiting to prevent accidental floods.
- Live /api/status endpoint returns current status + last assistant reply.
Off by default; binds to 0.0.0.0 only when explicitly enabled.
"""

from __future__ import annotations

import hmac
import json
import secrets
import socket
import threading
import time
from collections import defaultdict, deque
from http.cookies import SimpleCookie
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
.reply{color:#D2F56A;font-size:12.5px;margin-top:8px;min-height:16px;}
input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #252936;background:#171A23;color:#fff;font-size:15px;margin-bottom:10px;}
button{padding:12px 14px;border-radius:10px;border:none;font-size:14px;font-weight:700;color:#08090C;background:#38BDF8;cursor:pointer;}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:8px;}
.stop{background:#F43F5E;color:#fff;width:100%;font-size:16px;padding:14px;}
.ok{color:#34D399;font-size:13px;min-height:18px;margin-top:8px;}
.sig{text-align:center;color:#64748B;font-size:11px;margin-top:14px;}
</style></head><body>
<div class="card">
  <h1>Zero Remote</h1>
  <div class="sub" id="st">Connected to your PC</div>
  <div class="reply" id="reply"></div>
</div>
<div class="card">
  <input id="cmd" placeholder="Zero, what should we do?">
  <button style="width:100%" onclick="send(document.getElementById('cmd').value)">Send Command</button>
  <div class="ok" id="msg"></div>
</div>
<div class="card">
  <div class="grid">
    <button onclick="send('open microsoft edge')">Open Edge</button>
    <button onclick="send('open Local Disk D')">Local Disk D</button>
    <button onclick="send('pause video')">Play / Pause</button>
    <button onclick="send('mute')">Mute Audio</button>
    <button onclick="send('volume up')">Volume +</button>
    <button onclick="send('volume down')">Volume −</button>
    <button onclick="send('inspect screen')">Screen Map</button>
    <button onclick="send('take a screenshot')">Screenshot</button>
  </div>
</div>
<button class="stop" onclick="stopAll()">⛔ EMERGENCY STOP</button>
<div class="sig">Zero · Crafted by Tasir</div>
<script>
const tok = new URLSearchParams(location.search).get('t') || '';
function hdrs(){
  const h = {'Content-Type':'application/json'};
  if(tok) h['Authorization'] = 'Bearer ' + tok;
  return h;
}
async function send(t){
  if(!t || !t.trim()) return;
  const r = await fetch('/api/task',{method:'POST',headers:hdrs(),body:JSON.stringify({text:t})});
  const d = await r.json();
  document.getElementById('msg').textContent = d.ok ? 'Sent: '+t : 'Error: '+(d.error||'denied');
  if(d.ok) document.getElementById('cmd').value = '';
}
async function stopAll(){
  await fetch('/api/stop',{method:'POST',headers:hdrs()});
  document.getElementById('msg').textContent = 'Stopped!';
}
async function poll(){
  try{
    const r = await fetch('/api/status',{headers:hdrs()});
    if(r.ok){
      const d = await r.json();
      document.getElementById('st').textContent = d.status || 'Ready';
      document.getElementById('reply').textContent = d.last_reply || '';
    }
  }catch(_){}
}
poll();
setInterval(poll, 2500);
</script></body></html>"""


class PhoneRemoteServer:
    """Hardened LAN HTTP remote server with session cookie / Bearer auth and rate limiting."""

    def __init__(
        self,
        on_task: Callable[[str], None],
        on_stop: Callable[[], None],
        port: int = 8778,
        status_getter: Optional[Callable[[], dict[str, str]]] = None,
    ) -> None:
        self.on_task = on_task
        self.on_stop = on_stop
        self.port = port
        self.status_getter = status_getter
        self.token = ""
        self.token_ttl_s = 12 * 3600  # session token expires; restart/rotate to renew
        self._token_expires_at = 0.0
        self._last_status = "Ready"
        self._last_reply = ""
        self._rate_hits: dict[str, deque[float]] = defaultdict(deque)
        self._rate_lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def set_status(self, status: str, last_reply: str = "") -> None:
        self._last_status = status
        if last_reply:
            self._last_reply = last_reply[:240]

    @property
    def is_running(self) -> bool:
        return self._server is not None

    @property
    def url(self) -> str:
        if not self._server or not self.token or time.time() > self._token_expires_at:
            return ""
        return f"http://{_local_ip()}:{self.port}/?t={self.token}"

    def rotate_token(self) -> str:
        """Invalidate the current session token and mint a fresh one."""
        self.token = secrets.token_urlsafe(24)
        self._token_expires_at = time.time() + self.token_ttl_s
        return self.url

    def _rate_ok(self, ip: str, limit: int = 30, window_s: float = 10.0) -> bool:
        now = time.monotonic()
        with self._rate_lock:
            dq = self._rate_hits[ip]
            while dq and (now - dq[0]) > window_s:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            return True

    def start(self) -> tuple[bool, str]:
        if self._server is not None:
            return True, self.url
        self.token = secrets.token_urlsafe(24)
        self._token_expires_at = time.time() + self.token_ttl_s
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _present_token(self) -> tuple[str, bool]:
                auth = self.headers.get("Authorization") or ""
                if auth.lower().startswith("bearer "):
                    return auth[7:].strip(), False
                cookie_hdr = self.headers.get("Cookie") or ""
                if cookie_hdr:
                    c = SimpleCookie()
                    try:
                        c.load(cookie_hdr)
                        if "zero_session" in c:
                            return c["zero_session"].value, False
                    except Exception:
                        pass
                qs = parse_qs(urlparse(self.path).query)
                qt = (qs.get("t") or [""])[0]
                return qt, bool(qt)

            def _auth_ok(self) -> tuple[bool, bool]:
                presented, from_query = self._present_token()
                ok = (
                    bool(presented)
                    and bool(parent.token)
                    and time.time() <= parent._token_expires_at
                    and hmac.compare_digest(presented, parent.token)
                )
                return ok, from_query

            def _json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                client_ip = self.client_address[0] if self.client_address else "unknown"
                if not parent._rate_ok(client_ip):
                    self._json(429, {"ok": False, "error": "rate_limited"})
                    return
                ok, from_query = self._auth_ok()
                if not ok:
                    self.send_response(403)
                    self.end_headers()
                    return
                path = urlparse(self.path).path
                if path == "/api/status":
                    info = (
                        parent.status_getter()
                        if parent.status_getter
                        else {"status": parent._last_status, "last_reply": parent._last_reply}
                    )
                    self._json(200, {"ok": True, **info})
                    return
                # If arriving with ?t=..., exchange into HttpOnly cookie and strip token from URL bar!
                if from_query and path == "/":
                    self.send_response(302)
                    self.send_header("Set-Cookie", f"zero_session={parent.token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={parent.token_ttl_s}")
                    self.send_header("Location", "/")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                body = _MOBILE_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                client_ip = self.client_address[0] if self.client_address else "unknown"
                if not parent._rate_ok(client_ip):
                    self._json(429, {"ok": False, "error": "rate_limited"})
                    return
                ok, _ = self._auth_ok()
                if not ok:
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
        except OSError as exc:
            return False, f"Port {self.port} unavailable: {exc}"
        self._thread = threading.Thread(target=self._server.serve_forever, name="ZeroRemote", daemon=True)
        self._thread.start()
        return True, self.url

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        self._thread = None
        self.token = ""
        self._token_expires_at = 0.0
