"""HTTP API exposing this Windows machine's screen and input to agents.

Endpoints (all need `Authorization: Bearer <token>` or `?token=<token>`):
  GET  /health                     liveness (no auth)
  GET  /info                       monitors, cursor, foreground window, last screenshot transform
  GET  /screenshot                 image bytes; query: monitor, x,y,w,h, max_width, format, quality, cursor
  GET  /windows                    visible top-level windows
  POST /focus                      {"hwnd": int} or {"title": "substring or process.exe"}
  POST /action                     one action object, or {"actions": [...], "space": "image"|"screen"}
  GET  /tree                       accessibility tree; query: hwnd or title (default foreground), query, all, offscreen
  POST /element                    {"ref": "e12", "action": "invoke|click|set_value|toggle|expand|collapse|select|focus|read_text|scroll_into_view|info", "value": ...}
  POST /wol                        Wake-on-LAN: {"name": saved} or {"mac": ..}, "wait": true; also GET /wol/targets,
                                   POST /wol/targets {"name","mac","host"}, GET /wol/check (can THIS PC be woken?)
  GET  /files                      list the shared folder (?path=sub/dir) or stat a file
  GET  /files/download             ?path=... -> raw bytes
  PUT  /files/upload               ?path=...&overwrite=1, raw body = file bytes
  POST /files/mkdir|delete|move    {"path"} / {"path"} / {"from","to","overwrite"}
                                   (all file paths are relative to the shared folder, see files.py)
  GET  /control                    agent presence: idle | active | paused (a person is using the PC) | stopped
  POST /control                    {"action": "stop" | "resume"}  (for the person, not the agent)
  GET  /view                       live viewer page for humans watching the agent
"""
from . import dpi  # noqa: F401  (must come first: sets DPI awareness)

import argparse
import ipaddress
import json
import socket
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import auth, capture, files, inputs, uia, windows, wol
from .presence import Paused, presence

MAX_BODY = 1 << 20
_input_lock = threading.Lock()


# ---------------------------------------------------------------- actions

def _point(a: dict, xk: str, yk: str, space: str) -> tuple[int, int] | None:
    if a.get(xk) is None or a.get(yk) is None:
        return None
    x, y = float(a[xk]), float(a[yk])
    if space == "image":
        return capture.image_to_screen(x, y)
    if space == "screen":
        return round(x), round(y)
    raise ValueError('space must be "image" or "screen"')


def run_action(a: dict, default_space: str) -> dict:
    if not isinstance(a, dict) or "type" not in a:
        raise ValueError('each action needs a "type"')
    t = a["type"]
    space = a.get("space", default_space)
    p = _point(a, "x", "y", space)
    btn = a.get("button", "left")

    if t == "move":
        if p is None:
            raise ValueError("move needs x and y")
        inputs.move(*p)
    elif t in ("click", "double_click", "right_click", "middle_click"):
        count = {"double_click": 2}.get(t, int(a.get("count", 1)))
        btn = {"right_click": "right", "middle_click": "middle"}.get(t, btn)
        inputs.click(*(p or (None, None)), button=btn, count=count)
    elif t in ("mouse_down", "mouse_up"):
        if p is not None:
            inputs.move(*p)
        inputs.button(btn, down=(t == "mouse_down"))
    elif t == "drag":
        q = _point(a, "to_x", "to_y", space)
        if p is None or q is None:
            raise ValueError("drag needs x, y, to_x, to_y")
        inputs.drag(*p, *q, button=btn, duration_ms=int(a.get("duration_ms", 300)))
    elif t == "scroll":
        if p is not None:
            inputs.move(*p)
            time.sleep(0.02)
        inputs.scroll(a.get("direction", "down"), int(a.get("amount", 3)))
    elif t == "key":
        key = a.get("key") or a.get("keys")
        if not key:
            raise ValueError('key needs "key", e.g. "enter" or "ctrl+s"')
        if set(inputs.parse_combo(key)) >= {0x11, 0x12, 0x7B}:
            raise ValueError("ctrl+alt+f12 is the person's emergency stop; agents may not press it")
        inputs.press(key, repeat=int(a.get("repeat", 1)))
    elif t == "type":
        text = a.get("text")
        if not isinstance(text, str):
            raise ValueError('type needs "text"')
        inputs.type_text(text, interval_ms=int(a.get("interval_ms", 5)))
    elif t == "focus":
        hwnd = a.get("hwnd")
        if hwnd is None:
            w = windows.find(a.get("title") or "")
            if not a.get("title") or w is None:
                raise ValueError(f"focus: no window matching {a.get('title')!r}")
            hwnd = w["hwnd"]
        if not windows.focus(int(hwnd)):
            raise ValueError(f"focus: Windows refused to bring {hwnd} to the foreground")
        time.sleep(0.15)
        return {"type": t, "window": windows.info(int(hwnd))}
    elif t == "wait":
        time.sleep(min(max(int(a.get("ms", 500)), 0), 10_000) / 1000)
    else:
        raise ValueError(f"unknown action type {t!r}")

    result = {"type": t}
    if p is not None:
        result["screen_xy"] = list(p)
    return result


def state() -> dict:
    cx, cy = inputs.cursor_pos()
    fg = windows.foreground()
    return {
        "cursor": {"screen": [cx, cy], "image": capture.screen_to_image(cx, cy)},
        "foreground": windows.info(fg) if fg else None,
        "agent": presence.status(),
    }


# ---------------------------------------------------------------- http

VIEW_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>remote-lab view</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{margin:0;background:#111;color:#ccc;font:13px system-ui}#s{padding:6px 10px}
img{display:block;max-width:100%;margin:auto}</style></head><body>
<div id="s">remote-lab · read-only view</div>
<div style="padding:0 10px 6px"><button onclick="ctl('stop')">에이전트 정지</button> <button onclick="ctl('resume')">재개 허용</button> <span id="a"></span></div><img id="i">
<script>
const tok=new URLSearchParams(location.search).get('token')||'';
const img=document.getElementById('i'),s=document.getElementById('s'),ag=document.getElementById('a');
async function ctl(a){await fetch('/control?token='+encodeURIComponent(tok),{method:'POST',body:JSON.stringify({action:a})})}
async function tick(){try{const r=await fetch('/screenshot?max_width=1600&quality=70&token='+encodeURIComponent(tok));
if(!r.ok){s.textContent='error '+r.status;return setTimeout(tick,2000)}
const b=await r.blob(),u=URL.createObjectURL(b),old=img.src;img.src=u;if(old)URL.revokeObjectURL(old);
try{ag.textContent='에이전트: '+JSON.parse(r.headers.get('X-State')).agent.state}catch(e){}
s.textContent='remote-lab · '+new Date().toLocaleTimeString()}catch(e){s.textContent=String(e)}setTimeout(tick,400)}
tick();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "remote-lab/0.1"
    token: str = ""

    def log_message(self, fmt, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}", flush=True)

    # -- helpers
    def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _authed(self, query: dict) -> bool:
        header = self.headers.get("Authorization", "")
        given = header[7:] if header.startswith("Bearer ") else (query.get("token") or [""])[0]
        if auth.check(given, self.token):
            return True
        self._json(401, {"ok": False, "error": "unauthorized"})
        return False

    def _body(self) -> dict | list:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _dispatch(self, method: str):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        path = url.path.rstrip("/") or "/"
        if path == "/health":
            return self._json(200, {"ok": True})
        if not self._authed(q):
            return
        try:
            route = (method, path)
            if route == ("GET", "/info"):
                return self._json(200, {"ok": True, "monitors": capture.monitors(),
                                        "virtual_screen": inputs.virtual_screen(),
                                        "last_screenshot": capture.last_transform(), **state()})
            if route == ("GET", "/screenshot"):
                return self._screenshot(q)
            if route == ("GET", "/windows"):
                return self._json(200, {"ok": True, "windows": windows.list_windows()})
            if route == ("POST", "/focus"):
                return self._focus(self._body())
            if route == ("POST", "/action"):
                return self._action(self._body())
            if path.startswith("/wol"):
                return self._json(*wol.handle_http(method, path, q, self._body))
            if path == "/files" or path.startswith("/files/"):
                res = files.handle_http(method, path, q, self, self._write_allowed)
                return None if res is None else self._json(*res)
            if route == ("GET", "/tree"):
                return self._tree(q)
            if route == ("POST", "/element"):
                return self._element(self._body())
            if route == ("GET", "/control"):
                return self._json(200, {"ok": True, **presence.status()})
            if route == ("POST", "/control"):
                return self._control(self._body())
            if route == ("GET", "/view"):
                return self._send(200, VIEW_HTML.encode(), "text/html; charset=utf-8")
            return self._json(404, {"ok": False, "error": f"no route {method} {path}"})
        except (Paused, inputs.Interrupted) as e:
            return self._json(423, self._paused_body(e))
        except FileNotFoundError as e:
            return self._json(404, {"ok": False, "error": str(e)})
        except FileExistsError as e:
            return self._json(409, {"ok": False, "error": str(e), "exists": True})
        except PermissionError as e:
            return self._json(403, {"ok": False, "error": str(e)})
        except uia.StaleRef as e:
            return self._json(410, {"ok": False, "error": str(e), "stale": True})
        except TimeoutError as e:
            return self._json(504, {"ok": False, "error": str(e)})
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
            return self._json(400, {"ok": False, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    @staticmethod
    def _write_allowed():
        """File writes are not input, so a person merely using the PC does not block them,
        but the emergency stop does."""
        if presence.state() == "stopped":
            raise Paused("stopped", "the person pressed the emergency stop; file changes are refused")

    @staticmethod
    def _paused_body(e: Exception) -> dict:
        st = getattr(e, "state", "paused")
        body = {"ok": False, "paused": True, "agent_state": st, "error": str(e), **state()}
        if getattr(e, "retry_after", None) is not None:
            body["retry_after_s"] = e.retry_after
        return body

    def _control(self, body: dict):
        """For the person (viewer page or curl): stop the agent or allow it again."""
        act = body.get("action")
        if act not in ("stop", "resume"):
            raise ValueError('action must be "stop" or "resume"')
        presence.set_stop(act == "stop")
        self._json(200, {"ok": True, **presence.status()})

    # -- routes
    def _screenshot(self, q: dict):
        g = lambda k, d=None: (q.get(k) or [d])[0]  # noqa: E731
        region = None
        if g("hwnd") is not None:
            region = windows.info(int(g("hwnd")))["rect"]
        elif g("x") is not None:
            region = {"left": g("x"), "top": g("y"), "width": g("w"), "height": g("h")}
        data, mime, t = capture.grab(
            monitor=int(g("monitor", 1)), region=region, max_width=int(g("max_width", 1280)),
            fmt=g("format", "jpeg"), quality=int(g("quality", 75)), cursor=g("cursor", "1") != "0",
        )
        headers = {"X-Transform": json.dumps(t), "X-State": json.dumps(state(), ensure_ascii=True)}
        self._send(200, data, mime, headers)

    def _tree(self, q: dict):
        g = lambda k, d=None: (q.get(k) or [d])[0]  # noqa: E731
        if g("hwnd"):
            hwnd = int(g("hwnd"))
        elif g("title"):
            w = windows.find(g("title"))
            if w is None:
                return self._json(404, {"ok": False, "error": f"no window matching {g('title')!r}"})
            hwnd = w["hwnd"]
        else:
            hwnd = windows.foreground()
            if not hwnd:
                raise ValueError("no foreground window; pass hwnd or title")
        res = uia.tree(int(hwnd), max_depth=int(g("max_depth", 40)), max_nodes=int(g("max_nodes", 300)),
                       interactive_only=g("all", "0") != "1", include_offscreen=g("offscreen", "0") == "1",
                       query=g("query"))
        self._json(200, {"ok": True, "window": windows.info(int(hwnd)), **res})

    def _element(self, body: dict):
        ref, action = body.get("ref"), body.get("action")
        if not ref or not action:
            raise ValueError('element needs "ref" and "action"')
        if action not in ("info", "read_text"):
            presence.before_input()
        if action not in ("click", "double_click", "right_click", "info"):
            out = uia.do(ref, action, body.get("value"))
            return self._json(200, {"ok": True, "action": action, **out,
                                    "element": uia.element_info(ref)})
        info = uia.element_info(ref)
        if action == "info":
            return self._json(200, {"ok": True, "element": info})
        if info["offscreen"] or info["rect"]["width"] <= 0:
            raise ValueError("element is off screen; try scroll_into_view first")
        x, y = info["center"]
        owner = windows.owner_at(x, y)
        if owner is None or owner["pid"] != info["pid"]:
            return self._json(409, {"ok": False, "element": info, "covered_by": owner,
                                    "error": "another window covers this element; focus the target window first"})
        guard = body.get("require_foreground")
        with _input_lock:
            if guard and not windows.foreground_matches(guard):
                return self._json(409, {"ok": False, "error": f"foreground window does not match {guard!r}",
                                        **state()})
            inputs.click(x, y, button="right" if action == "right_click" else "left",
                         count=2 if action == "double_click" else 1)
        self._json(200, {"ok": True, "action": action, "screen_xy": [x, y], "element": info})

    def _focus(self, body: dict):
        hwnd = body.get("hwnd")
        if hwnd is None:
            title = body.get("title")
            if not title:
                raise ValueError('focus needs "hwnd" or "title"')
            w = windows.find(title)
            if w is None:
                return self._json(404, {"ok": False, "error": f"no window matching {title!r}"})
            hwnd = w["hwnd"]
        with _input_lock:
            presence.before_input()
            ok = windows.focus(int(hwnd))
        self._json(200, {"ok": ok, "window": windows.info(int(hwnd))})

    def _action(self, body):
        guard = None
        if isinstance(body, list):
            actions, space = body, "screen"
        elif "actions" in body:
            actions, space, guard = body["actions"], body.get("space", "screen"), body.get("require_foreground")
        else:
            actions, space, guard = [body], body.get("space", "screen"), body.get("require_foreground")
        results = []
        with _input_lock:
            for i, a in enumerate(actions):
                try:
                    g = a.get("require_foreground", guard) if isinstance(a, dict) else guard
                    if g and a.get("type") not in ("wait", "focus") and not windows.foreground_matches(g):
                        return self._json(409, {
                            "ok": False, "failed_index": i, "results": results,
                            "error": f"foreground window does not match {g!r}; aborted before sending input",
                            **state()})
                    if isinstance(a, dict) and a.get("type") != "wait":
                        presence.before_input()
                    results.append(run_action(a, space))
                except (Paused, inputs.Interrupted) as e:
                    return self._json(423, {**self._paused_body(e), "failed_index": i, "results": results})
                except Exception as e:
                    return self._json(400 if isinstance(e, ValueError) else 500, {
                        "ok": False, "error": str(e), "failed_index": i, "results": results, **state()})
        self._json(200, {"ok": True, "results": results, **state()})


class _Server(ThreadingHTTPServer):
    """No SO_REUSEADDR: on Windows it lets a second process bind the same port and receive some of the
    requests (tokens included). SO_EXCLUSIVEADDRUSE makes the port ours alone."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main():
    ap = argparse.ArgumentParser(description="Agent-facing remote screen API")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address; use your Tailscale IP to reach it from other machines")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", help="auth token (default: $REMOTE_LAB_TOKEN or ~/.remote-lab/token)")
    ap.add_argument("--no-overlay", action="store_true", help="do not show the 'agent at work' banner")
    ap.add_argument("--no-yield", action="store_true",
                    help="do not pause when a person uses the mouse/keyboard (not recommended)")
    ap.add_argument("--resume-after", type=float, default=10.0,
                    help="seconds without human input before the agent may continue (default 10)")
    ap.add_argument("--idle-after", type=float, default=20.0,
                    help="seconds without agent actions before the banner hides (default 20)")
    ap.add_argument("--files-root", help="shared folder for file transfer (default ~/remote-lab-files)")
    ap.add_argument("--max-upload-mb", type=int, default=2048, help="largest accepted upload (default 2048)")
    args = ap.parse_args()
    files.configure(args.files_root, args.max_upload_mb)
    presence.start(overlay=not args.no_overlay, yield_to_human=not args.no_yield,
                   resume_after=args.resume_after, idle_after=args.idle_after)

    Handler.token = auth.load_token(args.token)
    try:
        loopback = ipaddress.ip_address(args.host).is_loopback
    except ValueError:
        loopback = args.host == "localhost"
    srv = _Server((args.host, args.port), Handler)
    print(f"remote-lab listening on http://{args.host}:{args.port}")
    print(f"token: {Handler.token}")
    print(f"shared folder: {files.ROOT}")
    print(f"viewer: http://{args.host}:{args.port}/view?token={Handler.token}")
    if not loopback:
        print("WARNING: bound to a non-loopback address. Anyone with the token controls this PC; "
              "prefer a private network such as Tailscale and never expose this port to the internet.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
