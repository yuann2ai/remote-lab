"""Mouse and keyboard injection via Win32 SendInput. Coordinates are physical screen pixels."""
import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32")
kernel32.GetTickCount.restype = wintypes.DWORD


class Interrupted(Exception):
    """Raised mid-action (long typing, drags) when a person takes over the PC."""


# Set by presence.py: returns True when the current agent action must stop now.
abort_check = lambda: False  # noqa: E731
# GetTickCount() of the last event we injected, so idle detection can tell our input from a person's.
last_injected_tick = 0


def _check_abort() -> None:
    if abort_check():
        raise Interrupted("stopped mid-action: a person started using this PC")

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
user32.MapVirtualKeyW.restype = wintypes.UINT

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
WHEEL_DELTA = 120

_BUTTONS = {  # name -> (down flag, up flag)
    "left": (0x0002, 0x0004),
    "right": (0x0008, 0x0010),
    "middle": (0x0020, 0x0040),
}

VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12, "pause": 0x13,
    "capslock": 0x14, "hangul": 0x15, "hanyeong": 0x15, "hanja": 0x19,
    "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "insert": 0x2D, "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "windows": 0x5B, "cmd": 0x5B, "meta": 0x5B, "super": 0x5B,
    "apps": 0x5D, "menu": 0x5D,
    "numlock": 0x90, "scrolllock": 0x91,
    ";": 0xBA, "=": 0xBB, "plus": 0xBB, ",": 0xBC, "-": 0xBD, "minus": 0xBD,
    ".": 0xBE, "/": 0xBF, "`": 0xC0, "[": 0xDB, "\\": 0xDC, "]": 0xDD, "'": 0xDE,
}
VK.update({chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)})
VK.update({str(d): 0x30 + d for d in range(10)})
VK.update({f"f{i}": 0x6F + i for i in range(1, 25)})
VK.update({f"num{d}": 0x60 + d for d in range(10)})

_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E,
             0x5B, 0x5C, 0x5D, 0x6F, 0x90, 0xA3, 0xA5}


def _send(inputs: list) -> None:
    if not inputs:
        return
    arr = (INPUT * len(inputs))(*inputs)
    global last_injected_tick
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    last_injected_tick = kernel32.GetTickCount()
    if sent != len(inputs):
        err = ctypes.get_last_error()
        raise OSError(
            f"SendInput injected {sent}/{len(inputs)} events (error {err}). "
            "If the foreground app runs as administrator, run this server as administrator too."
        )


def _mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    return INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx, dy, ctypes.c_ulong(data & 0xFFFFFFFF).value, flags, 0, 0))


def _key(vk: int, up: bool) -> INPUT:
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in _EXTENDED:
        flags |= KEYEVENTF_EXTENDEDKEY
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(vk, user32.MapVirtualKeyW(vk, 0), flags, 0, 0))


def _unicode(unit: int, up: bool) -> INPUT:
    flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0)
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(0, unit, flags, 0, 0))


def virtual_screen() -> dict:
    gm = user32.GetSystemMetrics
    return {"left": gm(76), "top": gm(77), "width": gm(78), "height": gm(79)}


def cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def move(x: int, y: int) -> None:
    vs = virtual_screen()
    nx = round((x - vs["left"]) * 65535 / max(vs["width"] - 1, 1))
    ny = round((y - vs["top"]) * 65535 / max(vs["height"] - 1, 1))
    _send([_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)])


def _button_flags(button: str) -> tuple[int, int]:
    try:
        return _BUTTONS[button]
    except KeyError:
        raise ValueError(f"unknown button {button!r}; use left, right or middle") from None


def button(button: str = "left", down: bool = True) -> None:
    d, u = _button_flags(button)
    _send([_mouse(d if down else u)])


def click(x: int | None = None, y: int | None = None, button: str = "left", count: int = 1) -> None:
    d, u = _button_flags(button)
    if x is not None and y is not None:
        move(x, y)
        time.sleep(0.02)
    for i in range(max(1, min(int(count), 3))):
        _send([_mouse(d), _mouse(u)])
        if i + 1 < count:
            time.sleep(0.05)


def drag(x1: int, y1: int, x2: int, y2: int, button: str = "left", duration_ms: int = 300) -> None:
    d, u = _button_flags(button)
    move(x1, y1)
    time.sleep(0.03)
    _send([_mouse(d)])
    steps = max(2, int(duration_ms / 15))
    for i in range(1, steps + 1):
        if abort_check():
            _send([_mouse(u)])  # never leave the button held down
            raise Interrupted("drag stopped: a person started using this PC")
        t = i / steps
        move(round(x1 + (x2 - x1) * t), round(y1 + (y2 - y1) * t))
        time.sleep(duration_ms / 1000 / steps)
    time.sleep(0.03)
    _send([_mouse(u)])


def scroll(direction: str = "down", amount: int = 3) -> None:
    direction = direction.lower()
    amount = max(1, int(amount))
    if direction in ("up", "down"):
        delta = WHEEL_DELTA * amount * (1 if direction == "up" else -1)
        _send([_mouse(MOUSEEVENTF_WHEEL, data=delta)])
    elif direction in ("left", "right"):
        delta = WHEEL_DELTA * amount * (1 if direction == "right" else -1)
        _send([_mouse(MOUSEEVENTF_HWHEEL, data=delta)])
    else:
        raise ValueError("direction must be up, down, left or right")


def parse_combo(combo: str) -> list[int]:
    combo = combo.strip().lower()
    if combo == "+":
        return [VK["plus"]]
    parts = [p.strip() for p in combo.split("+")]
    vks = []
    for p in parts:
        if p not in VK:
            raise ValueError(f"unknown key {p!r} in {combo!r}")
        vks.append(VK[p])
    return vks


def press(combo: str, repeat: int = 1) -> None:
    """Press a key or chord such as 'enter', 'ctrl+c', 'ctrl+shift+esc', 'alt+f4'."""
    vks = parse_combo(combo)
    seq = [_key(vk, False) for vk in vks] + [_key(vk, True) for vk in reversed(vks)]
    for i in range(max(1, min(int(repeat), 100))):
        _send(seq)
        if i + 1 < repeat:
            time.sleep(0.02)


def nudge() -> None:
    """Send a keystroke no application handles (VK 0x88 is unassigned)."""
    _send([_key(0x88, False), _key(0x88, True)])


def type_text(text: str, interval_ms: int = 5) -> None:
    """Type arbitrary Unicode text (Korean included) independent of keyboard layout or IME state."""
    for ch in text:
        _check_abort()
        if ch == "\n":
            seq = [_key(0x0D, False), _key(0x0D, True)]
        elif ch == "\t":
            seq = [_key(0x09, False), _key(0x09, True)]
        elif ch == "\r":
            continue
        else:
            units = ch.encode("utf-16-le")
            codes = [int.from_bytes(units[i:i + 2], "little") for i in range(0, len(units), 2)]
            seq = [_unicode(c, False) for c in codes] + [_unicode(c, True) for c in codes]
        _send(seq)
        if interval_ms:
            time.sleep(interval_ms / 1000)
