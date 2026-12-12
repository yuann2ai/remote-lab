"""Make the process per-monitor DPI aware so every coordinate is in physical pixels.

Must run before any capture or input call; importing this module does it.
"""
import ctypes

_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)


def enable() -> None:
    try:
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(_PER_MONITOR_AWARE_V2):
            return
    except AttributeError:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        ctypes.windll.user32.SetProcessDPIAware()


enable()
