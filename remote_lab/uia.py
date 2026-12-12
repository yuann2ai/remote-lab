"""Accessibility tree via Windows UI Automation (UIA).

Agents get a compact list of on-screen controls with short refs ("e12") and act on them by ref:
invoke a button, set a text box's value, toggle a checkbox, read a document's text. Pattern-based
actions (invoke, set_value, toggle, ...) need neither the mouse nor keyboard focus, so they keep
working while a person is using the same PC.

All UIA calls run on one dedicated MTA thread; COM objects never cross threads.
"""
import itertools
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

_uia = None
_mod = None


def _init() -> None:
    global _uia, _mod
    import sys

    # comtypes initializes COM on the importing thread when first imported; ask it for MTA.
    sys.coinit_flags = 0  # COINIT_MULTITHREADED
    import comtypes
    import comtypes.client

    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    except OSError:
        pass  # already initialized on this thread by the comtypes import
    _mod = comtypes.client.GetModule("UIAutomationCore.dll")
    _uia = comtypes.client.CreateObject(_mod.CUIAutomation, interface=_mod.IUIAutomation)


_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="uia", initializer=_init)


class StaleRef(Exception):
    pass


def run(fn, *args, timeout: float = 30, **kwargs):
    try:
        return _executor.submit(fn, *args, **kwargs).result(timeout=timeout)
    except FutureTimeout:
        raise TimeoutError("UI Automation call timed out (the target app may be hung)") from None


# ---------------------------------------------------------------- constants

ROLES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox", 50004: "Edit",
    50005: "Hyperlink", 50006: "Image", 50007: "ListItem", 50008: "List", 50009: "Menu",
    50010: "MenuBar", 50011: "MenuItem", 50012: "ProgressBar", 50013: "RadioButton",
    50014: "ScrollBar", 50015: "Slider", 50016: "Spinner", 50017: "StatusBar", 50018: "Tab",
    50019: "TabItem", 50020: "Text", 50021: "ToolBar", 50022: "ToolTip", 50023: "Tree",
    50024: "TreeItem", 50025: "Custom", 50026: "Group", 50027: "Thumb", 50028: "DataGrid",
    50029: "DataItem", 50030: "Document", 50031: "SplitButton", 50032: "Window", 50033: "Pane",
    50034: "Header", 50035: "HeaderItem", 50036: "Table", 50037: "TitleBar", 50038: "Separator",
    50039: "SemanticZoom", 50040: "AppBar",
}
INTERACTIVE_ROLES = {
    "Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "ListItem", "MenuItem", "RadioButton",
    "Slider", "Spinner", "TabItem", "TreeItem", "SplitButton", "DataItem", "HeaderItem", "Document",
}

P_NAME, P_TYPE, P_RECT, P_AID, P_CLASS = 30005, 30003, 30001, 30011, 30012
P_ENABLED, P_FOCUS, P_FOCUSABLE, P_OFFSCREEN = 30010, 30008, 30009, 30022
P_HAS_INVOKE, P_HAS_VALUE, P_HAS_TOGGLE, P_HAS_EXPAND = 30031, 30043, 30041, 30028
P_HAS_SELITEM, P_HAS_SCROLLITEM, P_HAS_TEXT = 30036, 30035, 30040
P_VALUE, P_VALUE_RO, P_TOGGLE_STATE, P_EXPAND_STATE, P_SELECTED = 30045, 30046, 30086, 30070, 30079

PATTERN_FLAGS = [("invoke", P_HAS_INVOKE), ("value", P_HAS_VALUE), ("toggle", P_HAS_TOGGLE),
                 ("expand", P_HAS_EXPAND), ("select", P_HAS_SELITEM), ("scroll_into_view", P_HAS_SCROLLITEM),
                 ("text", P_HAS_TEXT)]
CACHED_PROPS = [P_NAME, P_TYPE, P_RECT, P_AID, P_CLASS, P_ENABLED, P_FOCUS, P_FOCUSABLE, P_OFFSCREEN,
                P_VALUE, P_VALUE_RO, P_TOGGLE_STATE, P_EXPAND_STATE, P_SELECTED] + [p for _, p in PATTERN_FLAGS]

PAT_INVOKE, PAT_SELITEM, PAT_VALUE, PAT_EXPAND, PAT_TEXT, PAT_TOGGLE, PAT_SCROLLITEM = (
    10000, 10010, 10002, 10005, 10014, 10015, 10017)
UIA_E_ELEMENTNOTAVAILABLE = -2147220991  # 0x80040201

TOGGLE_STATES = {0: "off", 1: "on", 2: "mixed"}
EXPAND_STATES = {0: "collapsed", 1: "expanded", 2: "partial"}

# ---------------------------------------------------------------- snapshot (UIA thread only)

_snap: dict = {"id": 0, "hwnd": None, "refs": {}}
_snap_ids = itertools.count(1)


def _prim(v):
    return v if isinstance(v, (str, int, float, bool)) else None


def _describe(el, cached: bool = True) -> dict:
    if cached:
        g, r, name, ct = el.GetCachedPropertyValue, el.CachedBoundingRectangle, el.CachedName, el.CachedControlType
    else:
        g, r, name, ct = el.GetCurrentPropertyValue, el.CurrentBoundingRectangle, el.CurrentName, el.CurrentControlType
    info = {
        "role": ROLES.get(ct, str(ct)),
        "name": name or "",
        "rect": {"left": r.left, "top": r.top, "width": r.right - r.left, "height": r.bottom - r.top},
        "enabled": bool(_prim(g(P_ENABLED))),
        "focused": bool(_prim(g(P_FOCUS))),
        "offscreen": bool(_prim(g(P_OFFSCREEN))),
        "patterns": [n for n, p in PATTERN_FLAGS if _prim(g(p))],
    }
    if aid := _prim(g(P_AID)):
        info["automation_id"] = aid
    if "value" in info["patterns"]:
        v = _prim(g(P_VALUE))
        if v:
            info["value"] = v if len(v) <= 300 else v[:300] + "…"
        if _prim(g(P_VALUE_RO)):
            info["readonly"] = True
    if "toggle" in info["patterns"]:
        info["toggle_state"] = TOGGLE_STATES.get(_prim(g(P_TOGGLE_STATE)), "?")
    if "expand" in info["patterns"]:
        st = _prim(g(P_EXPAND_STATE))
        if st in EXPAND_STATES:
            info["expand_state"] = EXPAND_STATES[st]
    if "select" in info["patterns"] and _prim(g(P_SELECTED)):
        info["selected"] = True
    return info


def _interesting(info: dict) -> bool:
    if info["role"] in INTERACTIVE_ROLES:
        return True
    if set(info["patterns"]) - {"text", "scroll_into_view"}:
        return True
    if info["role"] in ("Text", "Window", "Header", "StatusBar") and info["name"]:
        return True
    return False


def _com_guard(fn):
    import _ctypes

    def wrapped(*a, **kw):
        try:
            return fn(*a, **kw)
        except _ctypes.COMError as e:
            if e.hresult == UIA_E_ELEMENTNOTAVAILABLE:
                raise StaleRef("element no longer exists; call /tree again") from None
            raise ValueError(f"UI Automation error: {e.text or e}") from None
    return wrapped


@_com_guard
def _tree(hwnd: int, max_depth: int, max_nodes: int, interactive_only: bool,
          include_offscreen: bool, query: str | None) -> dict:
    root = _uia.ElementFromHandle(hwnd)
    cr = _uia.CreateCacheRequest()
    for pid in CACHED_PROPS:
        cr.AddProperty(pid)
    root = root.BuildUpdatedCache(cr)
    walker = _uia.ControlViewWalker
    q = query.lower() if query else None

    refs: dict = {}
    nodes: list = []
    counter = itertools.count(1)
    state = {"truncated": False, "visited": 0}

    def visit(el, shown_depth: int, real_depth: int) -> None:
        if len(nodes) >= max_nodes or state["visited"] >= max_nodes * 20:
            state["truncated"] = True
            return
        state["visited"] += 1
        try:
            info = _describe(el)
        except Exception:  # noqa: BLE001  element vanished mid-walk
            return
        if real_depth > 0 and info["offscreen"] and not include_offscreen:
            return
        show = real_depth == 0 or not interactive_only or _interesting(info)
        if q is not None and real_depth > 0:
            show = q in info["name"].lower() or q in info.get("automation_id", "").lower() \
                or q in str(info.get("value", "")).lower()
        if show:
            ref = f"e{next(counter)}"
            refs[ref] = el
            info["ref"] = ref
            info["depth"] = 0 if q is not None else shown_depth
            nodes.append(info)
        if real_depth >= max_depth:
            return
        try:
            child = walker.GetFirstChildElementBuildCache(el, cr)
        except Exception:  # noqa: BLE001
            return
        while child:
            visit(child, shown_depth + (1 if show else 0), real_depth + 1)
            if state["truncated"]:
                return
            try:
                child = walker.GetNextSiblingElementBuildCache(child, cr)
            except Exception:  # noqa: BLE001
                return

    visit(root, 0, 0)
    sid = next(_snap_ids)
    _snap.update(id=sid, hwnd=hwnd, refs=refs)
    return {"snapshot": sid, "hwnd": hwnd, "nodes": nodes, "truncated": state["truncated"]}


def tree(hwnd: int, max_depth: int = 40, max_nodes: int = 300, interactive_only: bool = True,
         include_offscreen: bool = False, query: str | None = None) -> dict:
    return run(_tree, hwnd, max_depth, max_nodes, interactive_only, include_offscreen, query, timeout=60)


# ---------------------------------------------------------------- element actions (UIA thread)

def _el(ref: str):
    el = _snap["refs"].get(ref)
    if el is None:
        raise StaleRef(f"unknown ref {ref!r}; call /tree again (refs reset on every tree call)")
    return el


def _pattern(el, pid: int, iface_name: str, label: str):
    unk = el.GetCurrentPattern(pid)
    if not unk:
        raise ValueError(f"element does not support {label}")
    return unk.QueryInterface(getattr(_mod, iface_name))


@_com_guard
def _element_info(ref: str) -> dict:
    el = _el(ref)
    info = _describe(el, cached=False)
    info["ref"] = ref
    info["snapshot_hwnd"] = _snap["hwnd"]
    info["pid"] = el.CurrentProcessId
    r = info["rect"]
    info["center"] = [r["left"] + r["width"] // 2, r["top"] + r["height"] // 2]
    return info


def element_info(ref: str) -> dict:
    return run(_element_info, ref)


@_com_guard
def _do(ref: str, action: str, value=None) -> dict:
    el = _el(ref)
    if action == "invoke":
        _pattern(el, PAT_INVOKE, "IUIAutomationInvokePattern", "invoke").Invoke()
    elif action == "set_value":
        if not isinstance(value, str):
            raise ValueError('set_value needs a string "value"')
        _pattern(el, PAT_VALUE, "IUIAutomationValuePattern", "set_value").SetValue(value)
    elif action == "toggle":
        _pattern(el, PAT_TOGGLE, "IUIAutomationTogglePattern", "toggle").Toggle()
    elif action in ("expand", "collapse"):
        p = _pattern(el, PAT_EXPAND, "IUIAutomationExpandCollapsePattern", action)
        p.Expand() if action == "expand" else p.Collapse()
    elif action == "select":
        _pattern(el, PAT_SELITEM, "IUIAutomationSelectionItemPattern", "select").Select()
    elif action == "scroll_into_view":
        _pattern(el, PAT_SCROLLITEM, "IUIAutomationScrollItemPattern", "scroll_into_view").ScrollIntoView()
    elif action == "focus":
        el.SetFocus()
    elif action == "read_text":
        return {"text": _read_text(el, int(value) if value else 20000)}
    else:
        raise ValueError(f"unknown element action {action!r}")
    return {}


def _read_text(el, limit: int) -> str:
    unk = el.GetCurrentPattern(PAT_TEXT)
    if unk:
        tp = unk.QueryInterface(_mod.IUIAutomationTextPattern)
        return tp.DocumentRange.GetText(limit)
    unk = el.GetCurrentPattern(PAT_VALUE)
    if unk:
        return unk.QueryInterface(_mod.IUIAutomationValuePattern).CurrentValue[:limit]
    return (el.CurrentName or "")[:limit]


def do(ref: str, action: str, value=None) -> dict:
    return run(_do, ref, action, value)

