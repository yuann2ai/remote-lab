"""Top-level window listing and focusing."""
import ctypes
import os
from ctypes import wintypes

from . import inputs

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = (WNDENUMPROC, wintypes.LPARAM)
for _name in ("IsWindowVisible", "IsIconic", "GetWindowTextLengthW", "SetForegroundWindow",
              "IsWindow", "BringWindowToTop"):
    getattr(user32, _name).argtypes = (wintypes.HWND,)
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetForegroundWindow.restype = wintypes.HWND
dwmapi.DwmGetWindowAttribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD))
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
SW_RESTORE = 9


def _title(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _process_name(pid: int) -> str:
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(h)


def _rect(hwnd) -> dict:
    r = wintypes.RECT()
    if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        user32.GetWindowRect(hwnd, ctypes.byref(r))
    return {"left": r.left, "top": r.top, "width": r.right - r.left, "height": r.bottom - r.top}


def foreground() -> int | None:
    return user32.GetForegroundWindow() or None


def list_windows() -> list[dict]:
    out: list[dict] = []
    fg = foreground()

    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        title = _title(hwnd)
        if not title:
            return True
        cloaked = wintypes.DWORD(0)
        dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        if cloaked.value:
            return True
        if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        out.append({
            "hwnd": int(hwnd),
            "title": title,
            "process": _process_name(pid.value),
            "pid": pid.value,
            "rect": _rect(hwnd),
            "minimized": bool(user32.IsIconic(hwnd)),
            "foreground": hwnd == fg,
        })
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def find(title: str) -> dict | None:
    t = title.lower()
    for w in list_windows():
        if t in w["title"].lower() or t == w["process"].lower():
            return w
    return None


user32.WindowFromPoint.argtypes = (wintypes.POINT,)
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
user32.GetAncestor.restype = wintypes.HWND


def owner_at(x: int, y: int) -> dict | None:
    """Top-level window (and its process id) that would receive a click at screen point (x, y)."""
    hwnd = user32.WindowFromPoint(wintypes.POINT(x, y))
    if not hwnd:
        return None
    root = user32.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    return {"hwnd": int(root), "pid": pid.value, "title": _title(root)}


def foreground_matches(spec) -> bool:
    """spec: hwnd (int) or a title substring / exact process name (case-insensitive)."""
    fg = foreground()
    if not fg:
        return False
    if isinstance(spec, int) or (isinstance(spec, str) and spec.isdigit()):
        return int(fg) == int(spec)
    w = info(fg)
    s = str(spec).lower()
    return s in w["title"].lower() or s == w["process"].lower()


def focus(hwnd: int) -> bool:
    if not user32.IsWindow(hwnd):
        raise ValueError(f"no window with hwnd {hwnd}")
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    if user32.SetForegroundWindow(hwnd) and foreground() == hwnd:
        return True
    # Windows refuses focus changes from background processes unless they just received input.
    # Tapping an unassigned virtual key satisfies that rule without side effects (an Alt tap
    # would show menu access-key hints or open menus in the target app).
    inputs.nudge()
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    return foreground() == hwnd


def info(hwnd: int) -> dict:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return {"hwnd": int(hwnd), "title": _title(hwnd), "process": _process_name(pid.value),
            "rect": _rect(hwnd)}
