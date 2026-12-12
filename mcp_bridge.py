"""MCP (stdio) bridge to a remote-lab server. Standard library only, so it runs anywhere.

Env:
  REMOTE_LAB_URL    default http://127.0.0.1:8765
  REMOTE_LAB_TOKEN  required (printed by the server; also in ~/.remote-lab/token on the host)

All coordinates the agent passes are in the pixel space of the most recent screenshot.
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

URL = os.environ.get("REMOTE_LAB_URL", "http://127.0.0.1:8765").rstrip("/")
TOKEN = os.environ.get("REMOTE_LAB_TOKEN", "")
if not TOKEN:
    _tf = os.path.join(os.path.expanduser("~"), ".remote-lab", "token")
    if os.path.exists(_tf):
        TOKEN = open(_tf, encoding="utf-8").read().strip()
MAX_WIDTH = int(os.environ.get("REMOTE_LAB_MAX_WIDTH", "1280"))
# Wake-on-LAN must go through a device that stays on (the target itself is off), so it can differ.
WOL_URL = os.environ.get("REMOTE_LAB_WOL_URL", URL).rstrip("/")
WOL_TOKEN = os.environ.get("REMOTE_LAB_WOL_TOKEN", TOKEN)


class RemoteError(Exception):
    pass


def _req(method: str, path: str, body=None, query: dict | None = None, base: str | None = None,
         token: str | None = None):
    url = (base or URL) + path + ("?" + urllib.parse.urlencode(query) if query else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token or TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read(), r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            msg = json.loads(raw).get("error", raw.decode(errors="replace"))
        except ValueError:
            msg = raw.decode(errors="replace")
        if e.code == 423:  # a person is using the PC or pressed the emergency stop
            raise RemoteError(f"NOT DONE, {msg}") from None
        raise RemoteError(f"HTTP {e.code}: {msg}") from None
    except urllib.error.URLError as e:
        raise RemoteError(f"cannot reach {base or URL}: {e.reason}") from None


def _json(method, path, body=None, query=None):
    raw, _ = _req(method, path, body, query)
    return json.loads(raw)


def screenshot(monitor: int = 1, max_width: int | None = None, hwnd: int | None = None) -> list:
    q = {"monitor": monitor, "max_width": max_width or MAX_WIDTH, "format": "jpeg", "quality": 75}
    if hwnd:
        q["hwnd"] = hwnd
    raw, headers = _req("GET", "/screenshot", query=q)
    t = json.loads(headers["X-Transform"])
    st = json.loads(headers["X-State"])
    fg = st.get("foreground") or {}
    note = (f"Screenshot {t['width']}x{t['height']} (screen {t['src_width']}x{t['src_height']}, "
            f"{'window ' + str(hwnd) if hwnd else 'monitor ' + str(monitor)}). Cursor at {st['cursor']['image']} (red ring). "
            f"Foreground: {fg.get('title')!r} [{fg.get('process')}]. "
            f"Agent state: {(st.get('agent') or {}).get('state', '?')}. "
            "Use this image's pixel coordinates for actions.")
    return [{"type": "image", "data": base64.b64encode(raw).decode(), "mimeType": "image/jpeg"},
            {"type": "text", "text": note}]


def _act(action: dict, shot: bool, guard=None) -> list:
    body = {"actions": [action], "space": "image"}
    if guard:
        body["require_foreground"] = guard
    res = _json("POST", "/action", body)
    fg = res.get("foreground") or {}
    out = [{"type": "text", "text": f"ok: {action['type']}. Foreground: {fg.get('title')!r}."}]
    if shot:
        _json("POST", "/action", {"type": "wait", "ms": 300})
        out = screenshot() + out
    return out


_SHOT = {"type": "boolean", "description": "Return a fresh screenshot after the action (default false)."}
_XY = {"x": {"type": "number"}, "y": {"type": "number"},
       "window": {"type": "string", "description": "Safety guard: only act if the foreground window title "
                  "contains this text (or process name equals it, e.g. 'Notepad.exe'). Otherwise abort."}}
_GUARD = {"window": _XY["window"]}

TOOLS = [
    {"name": "screenshot",
     "description": "Capture the remote Windows screen. Always do this before acting; coordinates for "
                    "all other tools refer to the latest screenshot's pixels.",
     "inputSchema": {"type": "object", "properties": {
         "monitor": {"type": "integer", "description": "1 = primary (default), 2.. others, 0 = all"},
         "max_width": {"type": "integer", "description": f"Downscale width (default {MAX_WIDTH})"},
         "hwnd": {"type": "integer", "description": "Capture just this window's rectangle (from list_windows). "
                                                  "It only shows what is visible, so focus the window first."}}}},
    {"name": "click", "description": "Click at a point in the latest screenshot.",
     "inputSchema": {"type": "object", "required": ["x", "y"], "properties": {
         **_XY, "button": {"type": "string", "enum": ["left", "right", "middle"]},
         "count": {"type": "integer", "description": "2 for double click"}, "screenshot": _SHOT}}},
    {"name": "move_mouse", "description": "Move the cursor (hover).",
     "inputSchema": {"type": "object", "required": ["x", "y"], "properties": {**_XY, "screenshot": _SHOT}}},
    {"name": "drag", "description": "Drag with the left button from (x,y) to (to_x,to_y).",
     "inputSchema": {"type": "object", "required": ["x", "y", "to_x", "to_y"], "properties": {
         **_XY, "to_x": {"type": "number"}, "to_y": {"type": "number"}, "screenshot": _SHOT}}},
    {"name": "scroll", "description": "Scroll the mouse wheel, optionally after moving to (x,y).",
     "inputSchema": {"type": "object", "required": ["direction"], "properties": {
         **_XY, "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
         "amount": {"type": "integer", "description": "wheel notches, default 3"}, "screenshot": _SHOT}}},
    {"name": "type_text", "description": "Type Unicode text (Korean OK) into the focused control. "
                                         "\\n presses Enter.",
     "inputSchema": {"type": "object", "required": ["text"], "properties": {
         "text": {"type": "string"}, **_GUARD, "screenshot": _SHOT}}},
    {"name": "press_key", "description": "Press a key or chord, e.g. enter, esc, tab, ctrl+c, ctrl+shift+t, "
                                         "alt+f4, win+r, hangul, f5, pagedown.",
     "inputSchema": {"type": "object", "required": ["key"], "properties": {
         "key": {"type": "string"}, "repeat": {"type": "integer"}, **_GUARD, "screenshot": _SHOT}}},
    {"name": "list_windows", "description": "List visible top-level windows (title, process, rect, hwnd).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "focus_window", "description": "Bring a window to the foreground by hwnd or by title "
                                            "substring / process name (e.g. 'notepad.exe').",
     "inputSchema": {"type": "object", "properties": {
         "hwnd": {"type": "integer"}, "title": {"type": "string"}, "screenshot": _SHOT}}},
    {"name": "ui_tree",
     "description": "Read a window's accessibility tree: buttons, text boxes, tabs, menus, checkboxes with "
                    "their names, values and states, each tagged with a ref like e12. Prefer this over "
                    "guessing coordinates from screenshots. Refs reset on every ui_tree call. Defaults to the "
                    "foreground window. Some apps (e.g. Electron apps, games) expose little; fall back to "
                    "screenshot + click then.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string", "description": "Title substring or process name (e.g. 'Notepad.exe')"},
         "hwnd": {"type": "integer"},
         "query": {"type": "string", "description": "Only list elements whose name/value contains this"},
         "all": {"type": "boolean", "description": "Include non-interactive containers (default false)"},
         "max_nodes": {"type": "integer", "description": "default 300"}}}},
    {"name": "ui_action",
     "description": "Act on an element from the latest ui_tree by ref. invoke/set_value/toggle/expand/collapse/"
                    "select/scroll_into_view/read_text work through the accessibility API: no mouse or "
                    "keyboard, and the window does not need to be in front. click/double_click/right_click "
                    "move the real mouse to the element's center (refused if another window covers it). "
                    "read_text returns a document's or field's full text. set_value replaces a field's text.",
     "inputSchema": {"type": "object", "required": ["ref", "action"], "properties": {
         "ref": {"type": "string"},
         "action": {"type": "string", "enum": ["invoke", "click", "double_click", "right_click", "set_value",
                                               "toggle", "expand", "collapse", "select", "focus",
                                               "scroll_into_view", "read_text", "info"]},
         "value": {"type": "string", "description": "Text for set_value"},
         "screenshot": _SHOT}}},
    {"name": "wake_pc",
     "description": "Power on a sleeping or shut-down PC with Wake-on-LAN, through an always-on relay in the "
                    "same LAN. Without arguments, lists the saved targets.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Saved target name"},
         "mac": {"type": "string", "description": "MAC address, if not saved"},
         "wait": {"type": "boolean", "description": "Wait (up to 3 min) until the PC answers again"}}}},
    {"name": "wait", "description": "Wait for the UI to settle (ms, max 10000).",
     "inputSchema": {"type": "object", "properties": {"ms": {"type": "integer"}, "screenshot": _SHOT}}},
]


def _fmt_node(n: dict) -> str:
    flags = []
    if n.get("focused"):
        flags.append("focused")
    if not n.get("enabled", True):
        flags.append("disabled")
    for k in ("toggle_state", "expand_state"):
        if k in n:
            flags.append(n[k])
    if n.get("selected"):
        flags.append("selected")
    if n.get("readonly"):
        flags.append("readonly")
    acts = [p for p in n["patterns"] if p not in ("scroll_into_view", "text")]
    name = n["name"].replace("\n", " ")
    line = f"{'  ' * n['depth']}[{n['ref']}] {n['role']} \"{name[:80]}\""
    if n.get("value"):
        val = n["value"][:80].replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        line += f" value=\"{val}\""
    if flags:
        line += " (" + ", ".join(flags) + ")"
    if acts:
        line += " {" + ",".join(acts) + "}"
    return line


def ui_tree(a: dict) -> list:
    q = {k: a[k] for k in ("hwnd", "query", "max_nodes") if a.get(k) is not None}
    if a.get("window"):
        q["title"] = a["window"]
    if a.get("all"):
        q["all"] = 1
    res = _json("GET", "/tree", query=q)
    head = (f"Window {res['window']['title']!r} (hwnd {res['hwnd']}), {len(res['nodes'])} elements"
            + (" [truncated: narrow with query]" if res["truncated"] else "")
            + ". Act with ui_action(ref, action).")
    return [{"type": "text", "text": head + "\n" + "\n".join(_fmt_node(n) for n in res["nodes"])}]


def ui_action(a: dict) -> list:
    body = {"ref": a["ref"], "action": a["action"]}
    if a.get("value") is not None:
        body["value"] = a["value"]
    res = _json("POST", "/element", body)
    el = res.get("element") or {}
    text = f"ok: {a['action']} on {el.get('role')} {el.get('name', '')!r}"
    if "text" in res:
        text += "\n--- text ---\n" + res["text"]
    elif a["action"] == "info":
        text += "\n" + json.dumps(el, ensure_ascii=False)
    out = [{"type": "text", "text": text}]
    if a.get("screenshot"):
        _json("POST", "/action", {"type": "wait", "ms": 300})
        out = screenshot() + out
    return out


def call_tool(name: str, a: dict) -> list:
    shot = bool(a.get("screenshot"))
    guard = a.get("window")
    pick = lambda *ks: {k: a[k] for k in ks if a.get(k) is not None}  # noqa: E731
    if name == "screenshot":
        return screenshot(int(a.get("monitor", 1)), a.get("max_width"), a.get("hwnd"))
    if name == "click":
        return _act({"type": "click", **pick("x", "y", "button", "count")}, shot, guard)
    if name == "move_mouse":
        return _act({"type": "move", **pick("x", "y")}, shot, guard)
    if name == "drag":
        return _act({"type": "drag", **pick("x", "y", "to_x", "to_y")}, shot, guard)
    if name == "scroll":
        return _act({"type": "scroll", **pick("x", "y", "direction", "amount")}, shot, guard)
    if name == "type_text":
        return _act({"type": "type", "text": a["text"]}, shot, guard)
    if name == "press_key":
        return _act({"type": "key", **pick("key", "repeat")}, shot, guard)
    if name == "wait":
        return _act({"type": "wait", "ms": int(a.get("ms", 500))}, shot)
    if name == "wake_pc":
        if not a.get("name") and not a.get("mac"):
            raw, _ = _req("GET", "/wol/targets", base=WOL_URL, token=WOL_TOKEN)
            return [{"type": "text", "text": "Saved WOL targets: " + raw.decode("utf-8")}]
        body = {k: a[k] for k in ("name", "mac") if a.get(k)}
        if a.get("wait"):
            body.update(wait=True, timeout=180)
        raw, _ = _req("POST", "/wol", body, base=WOL_URL, token=WOL_TOKEN)
        r = json.loads(raw)
        text = f"Magic packet sent to {r['mac']} via {', '.join(r['sent_via'])}."
        if "up" in r:
            text += (f" PC is up after {r['waited_s']}s ({r['checked']})." if r["up"]
                     else f" PC did not answer within {r['waited_s']}s on {r['checked']}.")
        return [{"type": "text", "text": text}]
    if name == "ui_tree":
        return ui_tree(a)
    if name == "ui_action":
        return ui_action(a)
    if name == "list_windows":
        ws = _json("GET", "/windows")["windows"]
        lines = [f"{w['hwnd']}\t{w['process']}\t{'*' if w['foreground'] else ' '}"
                 f"{'(min) ' if w['minimized'] else ''}{w['title']}" for w in ws]
        return [{"type": "text", "text": "hwnd\tprocess\ttitle (* = foreground)\n" + "\n".join(lines)}]
    if name == "focus_window":
        res = _json("POST", "/focus", pick("hwnd", "title"))
        out = [{"type": "text", "text": f"focus {'ok' if res['ok'] else 'FAILED'}: {res['window']['title']!r}"}]
        return (screenshot() + out) if shot else out
    raise RemoteError(f"unknown tool {name!r}")


def handle(msg: dict) -> dict | None:
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None  # notification
    if method == "initialize":
        result = {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "remote-lab", "version": "0.1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params", {})
        try:
            result = {"content": call_tool(p.get("name"), p.get("arguments") or {})}
        except (RemoteError, KeyError, ValueError) as e:
            result = {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            resp = handle(json.loads(line))
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(e)}}
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
