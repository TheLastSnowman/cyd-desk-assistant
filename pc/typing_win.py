"""Windows typing helper for the desk assistant.

Types text into the focused window using KEYEVENTF_UNICODE synthetic
keystrokes via user32.SendInput.  Never presses Enter or sends any other
virtual key — only Unicode character down/up pairs are emitted.

All Win32 calls are injectable so that tests can run on any platform
without requiring a real Windows environment.
"""

import ctypes
import ctypes.wintypes as wt
import sys

KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_KEYUP = 0x0002

# ---------------------------------------------------------------------------
# Load user32 only on Windows; None elsewhere so imports never fail.
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.GetForegroundWindow.restype = wt.HWND
else:
    _user32 = None

# ---------------------------------------------------------------------------
# Win32 structures (real layout) for SendInput
# ---------------------------------------------------------------------------

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wt.DWORD),
        ("wParamL", wt.WORD),
        ("wParamH", wt.WORD),
    ]


class _INPUTunion(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wt.DWORD),
        ("union", _INPUTunion),
    ]

# ---------------------------------------------------------------------------
# Default send_input using the real user32.SendInput
# ---------------------------------------------------------------------------

if _user32 is not None:
    _user32.SendInput.argtypes = [
        wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int,
    ]
    _user32.SendInput.restype = wt.UINT

def _default_send_input(count, events):
    """Call user32.SendInput; returns 0 on mismatch or failure."""
    if count != len(events):
        return 0
    try:
        arr = (INPUT * len(events))(*events)
        return _user32.SendInput(count, arr, ctypes.sizeof(INPUT))
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# UTF-16 helper
# ---------------------------------------------------------------------------

def _utf16_units(ch):
    """Return the UTF-16 code unit(s) for a single character.

    Characters in the BMP (<= U+FFFF) yield one element; characters above
    U+FFFF are returned as their surrogate pair (two elements).
    """
    cp = ord(ch)
    if cp <= 0xFFFF:
        return [cp]
    # Encode as surrogate pair
    cp -= 0x10000
    high = 0xD800 + (cp >> 10)
    low = 0xDC00 + (cp & 0x3FF)
    return [high, low]


# ---------------------------------------------------------------------------
# type_text
# ---------------------------------------------------------------------------

# Gap between characters. Sent as one burst, Windows 11 Notepad lost or garbled the
# end of the text in 3 of 6 tries (always partway into the second sentence); one
# character per SendInput call, 10 ms apart, was right 4 of 4.
CHAR_GAP_S = 0.01


def _key_events(ch):
    """The INPUT events for one character: key down and up per UTF-16 code unit."""
    events = []
    for unit in _utf16_units(ch):
        for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
            ev = INPUT()
            ev.type = 1  # INPUT_KEYBOARD
            ev.union.ki.wVk = 0
            ev.union.ki.wScan = unit
            ev.union.ki.dwFlags = flags
            ev.union.ki.time = 0
            ev.union.ki.dwExtraInfo = 0
            events.append(ev)
    return events


def _foreground_hwnd():
    return _user32.GetForegroundWindow() if _user32 is not None else 0


def type_text(text, send_input=None, focused=None, gap=None, sleep=None):
    """Type *text* into the focused window using Unicode keystrokes, one character
    at a time.

    Newline sequences (\\r\\n, \\r, \\n) are replaced with a single space so
    that no Enter key is ever pressed.  Stops, returning False, if the focused
    window changes partway (so the rest never lands in whatever was clicked next).
    Returns True only if every character was accepted by SendInput; False
    otherwise (including on non-Windows when no *send_input* callable is supplied).

    focused: returns the focused window's handle (default GetForegroundWindow).
    gap, sleep: the pause between characters and how to wait it (for tests).
    """
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    if not text:
        return False

    if send_input is None:
        if _user32 is None:
            return False
        send_input = _default_send_input
    if focused is None:
        focused = _foreground_hwnd
    if gap is None:
        gap = CHAR_GAP_S
    if sleep is None:
        import time
        sleep = time.sleep

    target = focused()
    for i, ch in enumerate(text):
        if i and focused() != target:
            return False
        events = _key_events(ch)
        if send_input(len(events), events) != len(events):
            return False
        if gap:
            sleep(gap)
    return True


# ---------------------------------------------------------------------------
# foreground() — get the foreground window info
# ---------------------------------------------------------------------------

def foreground():
    """Return (hwnd, title, pid) of the foreground window.

    Returns (0, "", 0) when there is no foreground window (e.g. locked PC)
    or when running on a non-Windows platform.
    """
    if _user32 is None:
        return (0, "", 0)

    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return (0, "", 0)

        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            title = ""
        else:
            buf = ctypes.create_unicode_buffer(length + 1)
            _user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value

        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return (hwnd, title, pid.value)
    except Exception:
        return (0, "", 0)


# ---------------------------------------------------------------------------
# is_elevated(pid) — check if a process is running elevated
# ---------------------------------------------------------------------------

def is_elevated(pid):
    """Return True if the process with *pid* is running with elevation.

    Returns False on non-Windows or on any failure (access denied, etc.).
    """
    if sys.platform != "win32":
        return False

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        TOKEN_QUERY = 0x0008
        TokenElevation = 20

        class TOKEN_ELEVATION(ctypes.Structure):
            _fields_ = [("TokenIsElevated", wt.DWORD)]

        kernel32.OpenProcess.restype = wt.HANDLE
        # Open the process
        h_process = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not h_process:
            return False

        token = wt.HANDLE()
        try:
            ok = advapi32.OpenProcessToken(h_process, TOKEN_QUERY, ctypes.byref(token))
            if not ok:
                return False

            try:
                elevation = TOKEN_ELEVATION()
                return_length = wt.DWORD()
                ok = advapi32.GetTokenInformation(
                    token,
                    TokenElevation,
                    ctypes.byref(elevation),
                    ctypes.sizeof(elevation),
                    ctypes.byref(return_length),
                )
                if not ok:
                    return False
                return bool(elevation.TokenIsElevated)
            finally:
                kernel32.CloseHandle(token)
        finally:
            kernel32.CloseHandle(h_process)
    except Exception:
        return False
