"""Agent presence: an "agent at work" banner, automatic pause when a person uses the PC, and an
emergency stop hotkey (Ctrl+Alt+F12).

How a person is told apart from the agent: Windows marks every event made with SendInput as
"injected" (LLMHF_INJECTED / LLKHF_INJECTED). Low-level hooks see that flag, so only physical
mouse/keyboard input counts as human. Only timestamps are kept, never which keys were pressed.

The hooks run only while the agent is active. Before that, GetLastInputInfo plus the time of
our own last injected event tells whether a person was busy just now.

Everything Win32 (banner windows, hooks, hotkey, timer) lives on one thread with its own
message loop. Other threads only read and write plain attributes or post thread messages.
"""
import ctypes
import threading
import time
from ctypes import wintypes

from . import inputs

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [("hdc", wintypes.HDC), ("fErase", wintypes.BOOL), ("rcPaint", wintypes.RECT),
                ("fRestore", wintypes.BOOL), ("fIncUpdate", wintypes.BOOL), ("rgbReserved", ctypes.c_byte * 32)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def _sig(fn, argtypes, restype=None):
    fn.argtypes = argtypes
    if restype is not None:
        fn.restype = restype


_sig(user32.SetWindowsHookExW, (ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD), ctypes.c_void_p)
_sig(user32.CallNextHookEx, (ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM), LRESULT)
_sig(user32.UnhookWindowsHookEx, (ctypes.c_void_p,), wintypes.BOOL)
_sig(user32.DefWindowProcW, (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM), LRESULT)
_sig(user32.RegisterClassW, (ctypes.POINTER(WNDCLASSW),), wintypes.ATOM)
_sig(user32.CreateWindowExW, (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                              ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                              wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID), wintypes.HWND)
_sig(user32.GetMessageW, (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT), wintypes.BOOL)
_sig(user32.TranslateMessage, (ctypes.POINTER(wintypes.MSG),))
_sig(user32.DispatchMessageW, (ctypes.POINTER(wintypes.MSG),), LRESULT)
_sig(user32.PostThreadMessageW, (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM), wintypes.BOOL)
_sig(user32.SetTimer, (wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p), ctypes.c_size_t)
_sig(user32.RegisterHotKey, (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT), wintypes.BOOL)
_sig(user32.BeginPaint, (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)), wintypes.HDC)
_sig(user32.EndPaint, (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)), wintypes.BOOL)
_sig(user32.GetClientRect, (wintypes.HWND, ctypes.POINTER(wintypes.RECT)), wintypes.BOOL)
_sig(user32.FillRect, (wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH), ctypes.c_int)
_sig(user32.DrawTextW, (wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT),
                        wintypes.UINT), ctypes.c_int)
_sig(user32.InvalidateRect, (wintypes.HWND, ctypes.c_void_p, wintypes.BOOL), wintypes.BOOL)
_sig(user32.ShowWindow, (wintypes.HWND, ctypes.c_int), wintypes.BOOL)
_sig(user32.SetWindowPos, (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                           ctypes.c_int, wintypes.UINT), wintypes.BOOL)
_sig(user32.SetLayeredWindowAttributes, (wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD),
     wintypes.BOOL)
_sig(user32.SetWindowDisplayAffinity, (wintypes.HWND, wintypes.DWORD), wintypes.BOOL)
_sig(user32.GetLastInputInfo, (ctypes.POINTER(LASTINPUTINFO),), wintypes.BOOL)
_sig(user32.GetAsyncKeyState, (ctypes.c_int,), ctypes.c_short)
_sig(gdi32.CreateSolidBrush, (wintypes.COLORREF,), wintypes.HBRUSH)
_sig(gdi32.DeleteObject, (wintypes.HGDIOBJ,), wintypes.BOOL)
_sig(gdi32.SelectObject, (wintypes.HDC, wintypes.HGDIOBJ), wintypes.HGDIOBJ)
_sig(gdi32.SetBkMode, (wintypes.HDC, ctypes.c_int), ctypes.c_int)
_sig(gdi32.SetTextColor, (wintypes.HDC, wintypes.COLORREF), wintypes.COLORREF)
_sig(gdi32.CreateFontW, (ctypes.c_int,) * 5 + (wintypes.DWORD,) * 8 + (wintypes.LPCWSTR,), wintypes.HFONT)
_sig(kernel32.GetModuleHandleW, (wintypes.LPCWSTR,), wintypes.HMODULE)
_sig(kernel32.GetTickCount, (), wintypes.DWORD)

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_PAINT, WM_TIMER, WM_HOTKEY, WM_MOUSEMOVE = 0x000F, 0x0113, 0x0312, 0x0200
WM_KEYDOWN, WM_SYSKEYDOWN, WM_NCHITTEST, WM_MOUSEACTIVATE = 0x0100, 0x0104, 0x0084, 0x0021
WM_APP_WAKE = 0x8001
WS_POPUP = 0x80000000
WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW = 0x8, 0x20, 0x80
WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x80000, 0x08000000
LLMHF_INJECTED, LLMHF_LOWER_IL_INJECTED, LLKHF_INJECTED = 0x1, 0x2, 0x10
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x1, 0x2, 0x4000
VK_F12 = 0x7B
HOTKEY_ID = 0x5252
WDA_EXCLUDEFROMCAPTURE = 0x11

MOUSE_JITTER_PX = 12  # a resting hand nudges the mouse a few pixels; that is not "using the PC"

BANNER = {  # state -> (BGR colorref, text)
    "active": (0x00EB6325, "●  에이전트가 이 PC를 조작하는 중  ·  마우스나 키보드를 쓰면 자동으로 멈춥니다  ·  긴급 정지 Ctrl+Alt+F12"),
    "paused": (0x000677D9, "❚❚  일시정지: 사람의 입력을 감지했습니다  ·  {resume}초 동안 입력이 없으면 에이전트가 이어서 작업합니다"),
    "stopped": (0x002626DC, "■  에이전트 정지됨  ·  다시 허용하려면 Ctrl+Alt+F12"),
}


class Paused(Exception):
    def __init__(self, state: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.state = state
        self.retry_after = retry_after


class Presence:
    def __init__(self):
        self.overlay = True
        self.yield_to_human = True
        self.resume_after = 10.0
        self.idle_after = 20.0
        self.active = False
        self.hard_stop = False
        self.last_agent = 0.0
        self.action_started = 0.0
        self.last_human = 0.0
        self.human_events = 0
        self.injected_events = 0
        self.hotkey_ok = False
        self._f12_injected = None  # set by the keyboard hook: was the last F12 press synthetic?
        self._lock = threading.Lock()
        self._tid = None
        self._hooks: list = []
        self._windows: list = []  # [{hwnd, font}]
        self._shown_state = None
        self._anchor = None
        self._anchor_t = 0.0
        self._keep = []  # ctypes callbacks must stay referenced
        inputs.abort_check = self.should_abort

    # ------------------------------------------------------------ public (any thread)

    def start(self, overlay: bool = True, yield_to_human: bool = True, resume_after: float = 10.0,
              idle_after: float = 20.0) -> None:
        self.overlay, self.yield_to_human = overlay, yield_to_human
        self.resume_after, self.idle_after = resume_after, idle_after
        ready = threading.Event()
        threading.Thread(target=self._run, args=(ready,), name="presence", daemon=True).start()
        ready.wait(5)

    def human_age(self) -> float | None:
        """Seconds since the last human input we know of, or None if none was seen."""
        now = time.monotonic()
        ages = []
        if self.last_human:
            ages.append(now - self.last_human)
        if not self._hooks:  # hooks off: fall back to the system idle timer
            lii = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO))
            if user32.GetLastInputInfo(ctypes.byref(lii)):
                since_ours = ctypes.c_int32((lii.dwTime - inputs.last_injected_tick) & 0xFFFFFFFF).value
                if inputs.last_injected_tick == 0 or since_ours > 150:
                    ages.append(((kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF) / 1000)
        return min(ages) if ages else None

    def before_input(self) -> None:
        """Call before every agent action that changes the UI. Raises Paused when it must not run."""
        with self._lock:
            if self.hard_stop:
                raise Paused("stopped", "stopped: the person at this PC pressed the emergency stop "
                                        "(Ctrl+Alt+F12). Do not retry until they allow it again.")
            if self.yield_to_human:
                age = self.human_age()
                if age is not None and age < self.resume_after:
                    wait = round(self.resume_after - age, 1)
                    # Show the person that an agent is waiting for them (paused banner).
                    self.last_agent = time.monotonic()
                    if not self.active:
                        self.active = True
                        self._wake()
                    raise Paused("paused", f"paused: a person is using this PC (input {age:.1f}s ago). "
                                           f"Resumes after {self.resume_after:g}s without human input; "
                                           f"wait ~{wait}s and retry. Do not fight for control.", wait)
            now = time.monotonic()
            self.last_agent = self.action_started = now
            was_active, self.active = self.active, True
        if not was_active:
            self._wake()

    def should_abort(self) -> bool:
        return self.hard_stop or (self.yield_to_human and self.last_human > self.action_started > 0)

    def set_stop(self, stop: bool) -> None:
        with self._lock:
            self.hard_stop = stop
            if not stop:
                self.last_human = 0.0  # an explicit "go ahead" from the person
        self._wake()

    def state(self) -> str:
        if self.hard_stop:
            return "stopped"
        if not self.active:
            return "idle"
        age = self.human_age()
        if self.yield_to_human and age is not None and age < self.resume_after:
            return "paused"
        return "active"

    def status(self) -> dict:
        age = self.human_age()
        return {"state": self.state(), "human_input_age_s": None if age is None else round(age, 1),
                "resume_after_s": self.resume_after, "idle_after_s": self.idle_after,
                "yield_to_human": self.yield_to_human, "overlay": self.overlay and bool(self._windows),
                "hooks": bool(self._hooks), "stop_hotkey": "ctrl+alt+f12" if self.hotkey_ok else None,
                "human_events": self.human_events, "injected_events": self.injected_events}

    def _wake(self) -> None:
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_APP_WAKE, 0, 0)

    # ------------------------------------------------------------ presence thread

    def _run(self, ready: threading.Event) -> None:
        self._tid = kernel32.GetCurrentThreadId()
        try:
            if self.overlay:
                self._create_windows()
            self.hotkey_ok = bool(user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT,
                                                        VK_F12))
            user32.SetTimer(None, 0, 250, None)
        finally:
            ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if not msg.hWnd:
                if msg.message in (WM_TIMER, WM_APP_WAKE):
                    self._tick()
                    continue
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                    if self._hooks and self._f12_injected is not None:
                        injected = self._f12_injected  # exact: the hook saw the key's injected flag
                    else:  # hooks off (agent idle): best effort, only knows this server's own input
                        injected = ((kernel32.GetTickCount() - inputs.last_injected_tick) & 0xFFFFFFFF) < 500
                    self._f12_injected = None
                    if not injected:
                        self.set_stop(not self.hard_stop)
                    elif not self.hard_stop:
                        self.set_stop(True)  # stopping is always safe; only a person may lift a stop
                    continue
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _tick(self) -> None:
        now = time.monotonic()
        with self._lock:
            if self.active and not self.hard_stop and now - self.last_agent > self.idle_after:
                self.active = False
        want_hooks = self.active
        if want_hooks and not self._hooks:
            self._install_hooks()
        elif not want_hooks and self._hooks:
            self._remove_hooks()
        st = self.state()
        self._show(None if st == "idle" else st)

    # -- hooks

    def _install_hooks(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        mp, kp = HOOKPROC(self._mouse_proc), HOOKPROC(self._key_proc)
        self._keep += [mp, kp]
        for kind, proc in ((WH_MOUSE_LL, mp), (WH_KEYBOARD_LL, kp)):
            h = user32.SetWindowsHookExW(kind, proc, hinst, 0)
            if h:
                self._hooks.append(h)
        self._anchor = None

    def _remove_hooks(self) -> None:
        for h in self._hooks:
            user32.UnhookWindowsHookEx(h)
        self._hooks = []
        self._keep = [k for k in self._keep if not isinstance(k, HOOKPROC)]

    def _human(self) -> None:
        self.last_human = time.monotonic()
        self.human_events += 1

    def _mouse_proc(self, n_code, w_param, l_param):
        if n_code == 0:
            s = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
            if s.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED):
                self.injected_events += 1
            elif w_param == WM_MOUSEMOVE:
                now = time.monotonic()
                if self._anchor is None or now - self._anchor_t > 0.5:
                    self._anchor = (s.x, s.y)
                elif abs(s.x - self._anchor[0]) + abs(s.y - self._anchor[1]) >= MOUSE_JITTER_PX:
                    self._human()
                    self._anchor = (s.x, s.y)
                self._anchor_t = now
            else:
                self._human()  # clicks and wheel always count
        return user32.CallNextHookEx(None, n_code, w_param, l_param)

    def _key_proc(self, n_code, w_param, l_param):
        if n_code == 0:
            s = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            injected = bool(s.flags & LLKHF_INJECTED)
            if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN) and s.vkCode == VK_F12:
                self._f12_injected = injected
            if injected:
                self.injected_events += 1
            elif w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                self._human()
        return user32.CallNextHookEx(None, n_code, w_param, l_param)

    # -- banner windows

    def _create_windows(self) -> None:
        from . import capture

        hinst = kernel32.GetModuleHandleW(None)
        proc = WNDPROC(self._wndproc)
        self._keep.append(proc)
        wc = WNDCLASSW(lpfnWndProc=proc, hInstance=hinst, lpszClassName="RemoteLabAgentBanner")
        user32.RegisterClassW(ctypes.byref(wc))
        for m in capture.monitors()[1:]:
            scale = max(1.0, m["height"] / 1080)
            w = min(m["width"] - 40, int(1150 * scale))
            h = int(40 * scale)
            x = m["left"] + (m["width"] - w) // 2
            y = m["top"] + int(6 * scale)
            hwnd = user32.CreateWindowExW(
                WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
                "RemoteLabAgentBanner", "remote-lab agent banner", WS_POPUP, x, y, w, h,
                None, None, hinst, None)
            if not hwnd:
                continue
            user32.SetLayeredWindowAttributes(hwnd, 0, 235, 2)  # LWA_ALPHA
            # Keep the banner out of every screen capture, including the agent's own screenshots.
            user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
            font = gdi32.CreateFontW(-int(17 * scale), 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Malgun Gothic")
            self._windows.append({"hwnd": hwnd, "font": font})

    def _show(self, st: str | None) -> None:
        if st == self._shown_state or not self._windows:
            return
        self._shown_state = st
        for w in self._windows:
            if st is None:
                user32.ShowWindow(w["hwnd"], 0)  # SW_HIDE
            else:
                user32.InvalidateRect(w["hwnd"], None, True)
                # SW_SHOWNOACTIVATE + topmost without activation: never steals focus.
                user32.SetWindowPos(w["hwnd"], wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040)

    def _wndproc(self, hwnd, msg, w_param, l_param):
        if msg == WM_NCHITTEST:
            return -1  # HTTRANSPARENT: clicks fall through to the window below
        if msg == WM_MOUSEACTIVATE:
            return 3  # MA_NOACTIVATE
        if msg == WM_PAINT:
            self._paint(hwnd)
            return 0
        return user32.DefWindowProcW(hwnd, msg, w_param, l_param)

    def _paint(self, hwnd) -> None:
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        try:
            color, text = BANNER.get(self._shown_state or "active")
            text = text.format(resume=f"{self.resume_after:g}")
            rc = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rc))
            brush = gdi32.CreateSolidBrush(color)
            user32.FillRect(hdc, ctypes.byref(rc), brush)
            gdi32.DeleteObject(brush)
            gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
            gdi32.SetTextColor(hdc, 0x00FFFFFF)
            font = next((w["font"] for w in self._windows if w["hwnd"] == hwnd), None)
            old = gdi32.SelectObject(hdc, font) if font else None
            user32.DrawTextW(hdc, text, -1, ctypes.byref(rc), 0x1 | 0x4 | 0x20 | 0x800)  # center, vcenter, single, noprefix
            if old:
                gdi32.SelectObject(hdc, old)
        finally:
            user32.EndPaint(hwnd, ctypes.byref(ps))


presence = Presence()
