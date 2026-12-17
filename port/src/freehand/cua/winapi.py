"""Win32 primitives for the native Computer Use backend (standard library only, Windows only).

Windows handles are plain integers in JSON-friendly dicts; this module keeps no session state. Screen capture uses
PrintWindow with a GDI fallback and materializes PNG bytes with zlib; input uses posted window messages for
background windows and SendInput for the foreground window.
"""
from __future__ import annotations

import ctypes
import os
import struct
import time
import zlib
from ctypes import wintypes as wt
from typing import Any

IS_WINDOWS = os.name == "nt"
user32 = ctypes.WinDLL("user32", use_last_error=True) if IS_WINDOWS else None
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if IS_WINDOWS else None
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True) if IS_WINDOWS else None
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True) if IS_WINDOWS else None
shell32 = ctypes.WinDLL("shell32", use_last_error=True) if IS_WINDOWS else None
shcore = ctypes.WinDLL("shcore", use_last_error=True) if IS_WINDOWS else None

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t
HWND = wt.HWND
UINT = wt.UINT
BOOL = wt.BOOL
DWORD = wt.DWORD
HANDLE = wt.HANDLE

GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SW_HIDE, SW_SHOWNORMAL, SW_RESTORE, SW_SHOW, SW_MAXIMIZE, SW_MINIMIZE = 0, 1, 9, 5, 3, 6
HWND_TOP = 0
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
BI_RGB = 0
PW_CLIENTONLY = 1
PW_RENDERFULLCONTENT = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GA_ROOT = 2
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79

WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x0100, 0x0101, 0x0102
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK = 0x0201, 0x0202, 0x0203
WM_RBUTTONDOWN, WM_RBUTTONUP, WM_RBUTTONDBLCLK = 0x0204, 0x0205, 0x0206
WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MBUTTONDBLCLK = 0x0207, 0x0208, 0x0209
WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x020A, 0x020E
MK_LBUTTON, MK_RBUTTON, MK_SHIFT, MK_CONTROL, MK_MBUTTON = 0x0001, 0x0002, 0x0004, 0x0008, 0x0010

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0001, 0x0002, 0x0004
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
DESKTOP_SWITCHDESKTOP = 0x0100


class POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", DWORD), ("biSizeImage", DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", DWORD),
                ("biClrImportant", DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", DWORD * 3)]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", DWORD), ("flags", DWORD), ("hwndActive", HWND), ("hwndFocus", HWND),
                ("hwndCapture", HWND), ("hwndMenuOwner", HWND), ("hwndMoveSize", HWND),
                ("hwndCaret", HWND), ("rcCaret", RECT)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", DWORD), ("dwFlags", DWORD),
                ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", DWORD), ("time", DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", DWORD), ("u", INPUTUNION)]


if IS_WINDOWS:
    def _sig(lib: Any, name: str, restype: Any, *argtypes: Any) -> Any:
        fn = getattr(lib, name)
        fn.restype = restype
        fn.argtypes = list(argtypes)
        return fn

    _sig(user32, "EnumWindows", BOOL, ctypes.WINFUNCTYPE(BOOL, HWND, wt.LPARAM), wt.LPARAM)
    _sig(user32, "IsWindow", BOOL, HWND)
    _sig(user32, "IsWindowVisible", BOOL, HWND)
    _sig(user32, "IsWindowEnabled", BOOL, HWND)
    _sig(user32, "IsIconic", BOOL, HWND)
    _sig(user32, "GetWindowTextLengthW", ctypes.c_int, HWND)
    _sig(user32, "GetWindowTextW", ctypes.c_int, HWND, wt.LPWSTR, ctypes.c_int)
    _sig(user32, "GetClassNameW", ctypes.c_int, HWND, wt.LPWSTR, ctypes.c_int)
    _sig(user32, "GetWindowThreadProcessId", DWORD, HWND, ctypes.POINTER(DWORD))
    _sig(user32, "GetWindowLongPtrW", ctypes.c_ssize_t, HWND, ctypes.c_int)
    _sig(user32, "GetWindowRect", BOOL, HWND, ctypes.POINTER(RECT))
    _sig(user32, "GetClientRect", BOOL, HWND, ctypes.POINTER(RECT))
    _sig(user32, "ScreenToClient", BOOL, HWND, ctypes.POINTER(POINT))
    _sig(user32, "ClientToScreen", BOOL, HWND, ctypes.POINTER(POINT))
    _sig(user32, "GetForegroundWindow", HWND)
    _sig(user32, "SetForegroundWindow", BOOL, HWND)
    _sig(user32, "BringWindowToTop", BOOL, HWND)
    _sig(user32, "ShowWindow", BOOL, HWND, ctypes.c_int)
    _sig(user32, "ShowWindowAsync", BOOL, HWND, ctypes.c_int)
    _sig(user32, "IsZoomed", BOOL, HWND)
    _sig(user32, "IsWindowUnicode", BOOL, HWND)
    _sig(user32, "SetWindowPos", BOOL, HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, UINT)
    _sig(user32, "PostMessageW", BOOL, HWND, UINT, wt.WPARAM, wt.LPARAM)
    _sig(user32, "SendMessageTimeoutW", LRESULT, HWND, UINT, wt.WPARAM, wt.LPARAM, UINT, UINT,
         ctypes.POINTER(ULONG_PTR))
    _sig(user32, "PrintWindow", BOOL, HWND, wt.HDC, UINT)
    _sig(user32, "GetWindowDC", wt.HDC, HWND)
    _sig(user32, "GetDC", wt.HDC, HWND)
    _sig(user32, "ReleaseDC", ctypes.c_int, HWND, wt.HDC)
    _sig(user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
    _sig(user32, "GetCursorPos", BOOL, ctypes.POINTER(POINT))
    _sig(user32, "SetCursorPos", BOOL, ctypes.c_int, ctypes.c_int)
    _sig(user32, "SendInput", UINT, UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    _sig(user32, "MapVirtualKeyW", UINT, UINT, UINT)
    _sig(user32, "VkKeyScanW", ctypes.c_short, wt.WCHAR)
    _sig(user32, "GetKeyState", ctypes.c_short, ctypes.c_int)
    _sig(user32, "AttachThreadInput", BOOL, DWORD, DWORD, BOOL)
    _sig(user32, "AllowSetForegroundWindow", BOOL, DWORD)
    _sig(user32, "GetGUIThreadInfo", BOOL, DWORD, ctypes.POINTER(GUITHREADINFO))
    _sig(user32, "OpenInputDesktop", HANDLE, DWORD, BOOL, DWORD)
    _sig(user32, "CloseDesktop", BOOL, HANDLE)
    _sig(user32, "OpenClipboard", BOOL, HWND)
    _sig(user32, "EmptyClipboard", BOOL)
    _sig(user32, "CloseClipboard", BOOL)
    _sig(user32, "SetClipboardData", HANDLE, UINT, HANDLE)
    _sig(user32, "GetClipboardData", HANDLE, UINT)
    _sig(user32, "IsClipboardFormatAvailable", BOOL, UINT)
    _sig(kernel32, "OpenProcess", HANDLE, DWORD, BOOL, DWORD)
    _sig(kernel32, "CloseHandle", BOOL, HANDLE)
    _sig(kernel32, "QueryFullProcessImageNameW", BOOL, HANDLE, DWORD, wt.LPWSTR, ctypes.POINTER(DWORD))
    _sig(kernel32, "GlobalAlloc", wt.HGLOBAL, UINT, ctypes.c_size_t)
    _sig(kernel32, "GlobalLock", ctypes.c_void_p, wt.HGLOBAL)
    _sig(kernel32, "GlobalUnlock", BOOL, wt.HGLOBAL)
    _sig(kernel32, "GlobalFree", wt.HGLOBAL, wt.HGLOBAL)
    _sig(gdi32, "CreateCompatibleDC", wt.HDC, wt.HDC)
    _sig(gdi32, "CreateCompatibleBitmap", wt.HBITMAP, wt.HDC, ctypes.c_int, ctypes.c_int)
    _sig(gdi32, "CreateDIBSection", wt.HBITMAP, wt.HDC, ctypes.POINTER(BITMAPINFO), UINT,
         ctypes.POINTER(ctypes.c_void_p), HANDLE, DWORD)
    _sig(gdi32, "SelectObject", wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
    _sig(gdi32, "DeleteObject", BOOL, wt.HGDIOBJ)
    _sig(gdi32, "DeleteDC", BOOL, wt.HDC)
    _sig(gdi32, "BitBlt", BOOL, wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HDC,
         ctypes.c_int, ctypes.c_int, DWORD)
    _sig(gdi32, "GetDIBits", ctypes.c_int, wt.HDC, wt.HBITMAP, UINT, UINT, ctypes.c_void_p,
         ctypes.POINTER(BITMAPINFO), UINT)
    _sig(dwmapi, "DwmGetWindowAttribute", ctypes.c_long, HWND, DWORD, ctypes.c_void_p, DWORD)
    _sig(shell32, "ShellExecuteW", HANDLE, HWND, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR,
         ctypes.c_int)


def configure_dpi() -> None:
    """Make UIA bounds, window rectangles and screenshots share physical screen pixels."""
    if not IS_WINDOWS:
        return
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except (AttributeError, OSError):
        pass
    try:
        shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass


def is_windows() -> bool:
    return IS_WINDOWS


def process_exe(pid: int) -> str | None:
    if not IS_WINDOWS or not pid:
        return None
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        return buf.value if ok else None
    finally:
        kernel32.CloseHandle(handle)


def window_text(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    user32.GetWindowTextW(hwnd, buf, length + 2)
    return buf.value


def class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def raw_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return 0, 0, 0, 0
    return rect.left, rect.top, max(0, rect.right - rect.left), max(0, rect.bottom - rect.top)


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Visible frame bounds when DWM reports them, else the classic window rectangle."""
    rect = RECT()
    if IS_WINDOWS and dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect),
                                                    ctypes.sizeof(rect)) == 0:
        w, h = max(0, rect.right - rect.left), max(0, rect.bottom - rect.top)
        if w and h:
            return rect.left, rect.top, w, h
    return raw_window_rect(hwnd)


def is_cloaked(hwnd: int) -> bool:
    try:
        value = ctypes.c_int(0)
        if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)) == 0:
            return bool(value.value)
    except OSError:
        pass
    return False


def window_on_screen(hwnd: int, rect: tuple[int, int, int, int] | None = None) -> bool:
    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or is_cloaked(hwnd):
        return False
    x, y, w, h = rect or window_rect(hwnd)
    if w <= 0 or h <= 0:
        return False
    vx, vy = user32.GetSystemMetrics(SM_XVIRTUALSCREEN), user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    vw, vh = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN), user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    return x < vx + vw and x + w > vx and y < vy + vh and y + h > vy and x > -30000 and y > -30000


def list_top_windows() -> list[dict[str, Any]]:
    if not IS_WINDOWS:
        return []
    found: list[dict[str, Any]] = []

    @ctypes.WINFUNCTYPE(BOOL, HWND, wt.LPARAM)
    def callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindow(hwnd):
            return True
        if not (user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd)):
            return True
        exstyle = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        title = window_text(hwnd)
        if not title:
            return True
        if exstyle & WS_EX_TOOLWINDOW and not exstyle & WS_EX_APPWINDOW:
            return True
        pid = DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = process_exe(pid.value)
        if not exe:
            return True
        rect = window_rect(hwnd)
        found.append({"hwnd": int(hwnd), "pid": int(pid.value), "exe": exe, "title": title,
                      "class": class_name(hwnd), "rect": rect, "visible": bool(user32.IsWindowVisible(hwnd)),
                      "iconic": bool(user32.IsIconic(hwnd)), "on_screen": window_on_screen(hwnd, rect)})
        return True

    user32.EnumWindows(callback, 0)
    return found


def is_session_locked() -> bool:
    if not IS_WINDOWS:
        return False
    handle = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
    if handle:
        user32.CloseDesktop(handle)
        return False
    return True


def launch_executable(path: str) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        rc = shell32.ShellExecuteW(None, "open", path, None, None, SW_SHOWNORMAL)
        return int(rc) > 32
    except OSError:
        return False


def foreground_window() -> int:
    return int(user32.GetForegroundWindow() or 0) if IS_WINDOWS else 0


def cursor_pos() -> tuple[int, int] | None:
    """The system pointer position in screen pixels, or None when it cannot be read."""
    if not IS_WINDOWS:
        return None
    point = POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        return None
    return point.x, point.y


def activate_window(hwnd: int) -> dict[str, Any]:
    if not IS_WINDOWS or not user32.IsWindow(hwnd):
        raise RuntimeError("WINDOW_NOT_FOUND: The window is no longer available")
    before = foreground_window()
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    target_thread = user32.GetWindowThreadProcessId(hwnd, None)
    current_tid = kernel32.GetCurrentThreadId()
    foreground_thread = user32.GetWindowThreadProcessId(before, None) if before else 0
    attached: list[tuple[int, int]] = []
    for other in {foreground_thread, target_thread}:
        if other and other != current_tid and user32.AttachThreadInput(current_tid, other, True):
            attached.append((current_tid, other))
    try:
        user32.AllowSetForegroundWindow(0xFFFFFFFF)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004)
    finally:
        for a, b in attached:
            user32.AttachThreadInput(a, b, False)
    time.sleep(0.08)
    after = foreground_window()
    return {"dispatched": True, "foregroundChanged": (after == int(hwnd)) if before != int(hwnd) else False}


def show_window(hwnd: int) -> dict[str, Any]:
    if not IS_WINDOWS or not user32.IsWindow(hwnd):
        raise RuntimeError("WINDOW_NOT_FOUND: The window is no longer available")
    before = foreground_window()
    user32.ShowWindow(hwnd, SW_RESTORE if user32.IsIconic(hwnd) else SW_SHOW)
    after = foreground_window()
    return {"dispatched": True, "windowId": str(int(hwnd)),
            "foregroundChanged": (after == int(hwnd)) if before != int(hwnd) else False}


def window_visible(hwnd: int) -> bool:
    return bool(IS_WINDOWS and user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd))


def focused_child(hwnd: int) -> int:
    if not IS_WINDOWS:
        return hwnd
    pid = DWORD(0)
    tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not tid:
        return hwnd
    info = GUITHREADINFO()
    info.cbSize = ctypes.sizeof(GUITHREADINFO)
    if user32.GetGUIThreadInfo(tid, ctypes.byref(info)) and info.hwndFocus:
        focus = int(info.hwndFocus)
        focus_pid = DWORD(0)
        user32.GetWindowThreadProcessId(focus, ctypes.byref(focus_pid))
        if focus_pid.value == pid.value:
            return focus
    return hwnd


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def encode_png_bgra(raw: bytes, width: int, height: int) -> bytes:
    """Turn a top-down 32-bit BGRA DIB buffer into an opaque RGB PNG without external packages."""
    stride = width * 4
    rgb = bytearray(width * height * 3)
    for y in range(height):
        row = raw[y * stride:(y + 1) * stride]
        out = bytearray(width * 3)
        out[0::3] = row[2::4]
        out[1::3] = row[1::4]
        out[2::3] = row[0::4]
        rgb[y * width * 3:(y + 1) * width * 3] = out
    scan = b"".join(b"\x00" + bytes(rgb[y * width * 3:(y + 1) * width * 3]) for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(scan, 6))
            + _png_chunk(b"IEND", b""))


def _bgra_dib(width: int, height: int) -> tuple[int, int, Any, Any]:
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width
    bmi.bmiHeader.biHeight = -height
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    screen = user32.GetDC(None)
    memdc = gdi32.CreateCompatibleDC(screen)
    bits = ctypes.c_void_p()
    bitmap = gdi32.CreateDIBSection(memdc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
    old = gdi32.SelectObject(memdc, bitmap)
    return screen, memdc, old, (bitmap, bits)


def _read_bits(bits: ctypes.c_void_p, width: int, height: int) -> bytes:
    return ctypes.string_at(bits, width * height * 4) if bits else b""


def capture_window(hwnd: int) -> dict[str, Any]:
    """Capture one window as PNG. PrintWindow first (works off-screen/occluded), screen BitBlt as fallback."""
    if not IS_WINDOWS:
        raise RuntimeError("UNSUPPORTED: Screen capture requires Windows")
    if not user32.IsWindow(hwnd):
        raise RuntimeError("WINDOW_NOT_FOUND: The window is no longer available")
    if user32.IsIconic(hwnd):
        raise RuntimeError("WINDOW_CHANGED: The window is minimized; restore it with window.show() and capture again")
    x, y, width, height = window_rect(hwnd)
    if width <= 0 or height <= 0 or width > 16384 or height > 16384:
        raise RuntimeError("WINDOW_CHANGED: The window has no capturable size; restore it and try again")
    screen, memdc, old, (bitmap, bits) = _bgra_dib(width, height)
    raw = b""
    method = ""
    try:
        for flag, name in ((PW_RENDERFULLCONTENT, "PrintWindow"), (0, "PrintWindowBasic")):
            if user32.PrintWindow(hwnd, memdc, flag):
                raw = _read_bits(bits, width, height)
                if raw and any(raw):
                    method = name
                    break
        if not method:
            client_dc = user32.GetDC(None)
            try:
                if gdi32.BitBlt(memdc, 0, 0, width, height, client_dc, x, y, SRCCOPY):
                    raw = _read_bits(bits, width, height)
                    if raw and any(raw):
                        method = "BitBlt"
            finally:
                user32.ReleaseDC(None, client_dc)
    finally:
        gdi32.SelectObject(memdc, old)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memdc)
        user32.ReleaseDC(None, screen)
    if not method or not raw:
        raise RuntimeError("WINDOW_CHANGED: The window could not be captured; restore or uncover it and capture again")
    png = encode_png_bgra(raw, width, height)
    return {"png": png, "width": width, "height": height, "method": method}


MODIFIER_VKS = {"ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "windows": 0x5B}
EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0x90, 0x91,
                0xA3, 0xA5}
NAMED_KEYS = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "escape": 0x1B, "esc": 0x1B, "space": 0x20, "backspace": 0x08,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21,
    "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "printscreen": 0x2C, "pause": 0x13, "capslock": 0x14, "numlock": 0x90, "scrolllock": 0x91,
    "menu": 0x5D, "apps": 0x5D, "multiply": 0x6A, "add": 0x6B, "subtract": 0x6D, "decimal": 0x6E,
    "divide": 0x6F, "plus": 0xBB, "minus": 0xBD, "comma": 0xBC, "period": 0xBE, "slash": 0xBF,
    "backslash": 0xDC, "semicolon": 0xBA, "quote": 0xDE, "bracketleft": 0xDB, "bracketright": 0xDD,
    "backquote": 0xC0, "equal": 0xBB,
}
for _i in range(1, 25):
    NAMED_KEYS[f"f{_i}"] = 0x6F + _i


class InputError(ValueError):
    pass


def parse_key(key: str) -> tuple[int, list[str]]:
    """Return (virtual key, extra modifiers needed for this character)."""
    if not isinstance(key, str) or not key:
        raise InputError("INVALID_ARGUMENT: key must be a non-empty string")
    lowered = key.lower()
    if lowered in NAMED_KEYS:
        return NAMED_KEYS[lowered], []
    if len(key) == 1:
        if key.isascii() and key.isalnum():
            return ord(key.upper()), []
        scan = user32.VkKeyScanW(key)
        if scan != -1:
            vk = scan & 0xFF
            extra: list[str] = []
            if scan & 0x0100:
                extra.append("shift")
            if scan & 0x0200:
                extra.append("ctrl")
            if scan & 0x0400:
                extra.append("alt")
            return vk, extra
    if len(key) > 1 and key[0].lower() == "f" and key[1:].isdigit():
        number = int(key[1:])
        if 1 <= number <= 24:
            return 0x6F + number, []
    raise InputError(f"INVALID_ARGUMENT: unknown key name {key!r}")


def _normalize_mods(modifiers: Any) -> list[str]:
    if modifiers is None:
        return []
    if not isinstance(modifiers, list):
        raise InputError("INVALID_ARGUMENT: modifiers must be an array")
    out: list[str] = []
    for item in modifiers:
        name = str(item).lower()
        if name not in MODIFIER_VKS:
            raise InputError(f"INVALID_ARGUMENT: unknown modifier {item!r}")
        canonical = {"control": "ctrl", "windows": "win"}.get(name, name)
        if canonical not in out:
            out.append(canonical)
    return out


def _key_input(vk: int, up: bool) -> INPUT:
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki = KEYBDINPUT(wVk=vk, wScan=user32.MapVirtualKeyW(vk, 0), dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _unicode_input(unit: int, up: bool) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0)
    inp.u.ki = KEYBDINPUT(wVk=0, wScan=unit, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _send_inputs(items: list[INPUT]) -> None:
    if not items:
        return
    array = (INPUT * len(items))(*items)
    sent = user32.SendInput(len(items), array, ctypes.sizeof(INPUT))
    if sent != len(items):
        raise RuntimeError("SYSTEM_INPUT_FAILED: Windows rejected the simulated input")


def foreground_key(vk: int, modifiers: list[str], extra: list[str] | None = None) -> None:
    mods = _normalize_mods(list(modifiers) + list(extra or []))
    items = [_key_input(MODIFIER_VKS[m], False) for m in mods]
    items.append(_key_input(vk, False))
    items.append(_key_input(vk, True))
    items.extend(_key_input(MODIFIER_VKS[m], True) for m in reversed(mods))
    _send_inputs(items)


def foreground_key_event(vk: int, direction: str) -> None:
    _send_inputs([_key_input(vk, direction == "up")])


def foreground_text(text: str) -> None:
    encoded = text.encode("utf-16-le")
    units = [int.from_bytes(encoded[i:i + 2], "little") for i in range(0, len(encoded), 2)]
    items: list[INPUT] = []
    for unit in units:
        if unit == 0x0A:
            items.extend([_key_input(0x0D, False), _key_input(0x0D, True)])
            continue
        items.append(_unicode_input(unit, False))
        items.append(_unicode_input(unit, True))
    _send_inputs(items)


def foreground_mouse_click(screen_x: int, screen_y: int, button: str, count: int, modifiers: list[str]) -> None:
    mods = _normalize_mods(modifiers)
    vk_down = {"left": MOUSEEVENTF_LEFTDOWN, "right": MOUSEEVENTF_RIGHTDOWN, "middle": MOUSEEVENTF_MIDDLEDOWN}
    vk_up = {"left": MOUSEEVENTF_LEFTUP, "right": MOUSEEVENTF_RIGHTUP, "middle": MOUSEEVENTF_MIDDLEUP}
    if button not in vk_down:
        raise InputError(f"INVALID_ARGUMENT: unknown mouse button {button!r}")
    user32.SetCursorPos(int(screen_x), int(screen_y))
    _send_inputs([_key_input(MODIFIER_VKS[m], False) for m in mods])
    for _ in range(max(1, count)):
        user32.mouse_event(vk_down[button], 0, 0, 0, 0)
        time.sleep(0.02)
        user32.mouse_event(vk_up[button], 0, 0, 0, 0)
        time.sleep(0.03)
    _send_inputs([_key_input(MODIFIER_VKS[m], True) for m in reversed(mods)])


def foreground_mouse_move(screen_x: int, screen_y: int) -> None:
    user32.SetCursorPos(int(screen_x), int(screen_y))


def foreground_wheel(screen_x: int, screen_y: int, delta_x: int, delta_y: int) -> None:
    user32.SetCursorPos(int(screen_x), int(screen_y))
    if delta_y:
        user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, ctypes.c_uint32(int(delta_y) * 120).value, 0)
    if delta_x:
        user32.mouse_event(MOUSEEVENTF_HWHEEL, 0, 0, ctypes.c_uint32(-int(delta_x) * 120).value, 0)


def foreground_mouse_button(button: str, down: bool) -> None:
    flags = {"left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
             "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
             "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)}
    if button not in flags:
        raise InputError(f"INVALID_ARGUMENT: unknown mouse button {button!r}")
    user32.mouse_event(flags[button][0 if down else 1], 0, 0, 0, 0)


def _lparam_xy(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _mouse_wparam(modifiers: list[str]) -> int:
    mods = _normalize_mods(modifiers)
    w = 0
    if "shift" in mods:
        w |= MK_SHIFT
    if "ctrl" in mods:
        w |= MK_CONTROL
    return w


def client_to_screen(hwnd: int, x: int, y: int) -> tuple[int, int]:
    point = POINT(int(x), int(y))
    if not user32.ClientToScreen(hwnd, ctypes.byref(point)):
        raise RuntimeError("WINDOW_NOT_FOUND: Could not map the window coordinates")
    return point.x, point.y


def screen_to_client(hwnd: int, x: int, y: int) -> tuple[int, int]:
    point = POINT(int(x), int(y))
    if not user32.ScreenToClient(hwnd, ctypes.byref(point)):
        raise RuntimeError("WINDOW_NOT_FOUND: Could not map the screen coordinates")
    return point.x, point.y


if IS_WINDOWS:
    _sig(user32, "GetParent", HWND, HWND)
    _sig(user32, "GetAncestor", HWND, HWND, UINT)
    _sig(user32, "WindowFromPoint", HWND, POINT)
    _sig(user32, "ChildWindowFromPointEx", HWND, HWND, POINT, UINT)
    _sig(user32, "SetProcessDpiAwarenessContext", BOOL, ctypes.c_void_p)
    _sig(kernel32, "GetCurrentThreadId", DWORD)


def child_at_screen_point(hwnd: int, screen_x: int, screen_y: int) -> tuple[int, int, int]:
    """The deepest child window of *hwnd* under a screen point (independent of occlusion), in its client coords."""
    current = int(hwnd)
    for _ in range(32):
        local = POINT(int(screen_x), int(screen_y))
        user32.ScreenToClient(current, ctypes.byref(local))
        child = user32.ChildWindowFromPointEx(current, local, 0x0001 | 0x0004)
        if not child or int(child) == current:
            break
        current = int(child)
    local = POINT(int(screen_x), int(screen_y))
    user32.ScreenToClient(current, ctypes.byref(local))
    return current, local.x, local.y


def child_at_client_point(hwnd: int, client_x: int, client_y: int) -> tuple[int, int, int]:
    screen_x, screen_y = client_to_screen(hwnd, client_x, client_y)
    return child_at_screen_point(hwnd, screen_x, screen_y)

def _post_key_raw(target: int, vk: int, up: bool) -> None:
    scan = int(user32.MapVirtualKeyW(vk, 0))
    lparam = 1 | ((scan & 0xFF) << 16)
    if up:
        lparam |= (1 << 30) | (1 << 31)
    user32.PostMessageW(target, WM_KEYUP if up else WM_KEYDOWN, vk, lparam)


def post_key(hwnd: int, vk: int, direction: str, modifiers: list[str] | None = None,
             target: int | None = None) -> None:
    target = int(target) if target else focused_child(hwnd)
    mods = _normalize_mods(modifiers)
    if direction == "down":
        for m in mods:
            _post_key_raw(target, MODIFIER_VKS[m], False)
        _post_key_raw(target, vk, False)
    else:
        _post_key_raw(target, vk, True)
        for m in reversed(mods):
            _post_key_raw(target, MODIFIER_VKS[m], True)


def post_text(hwnd: int, text: str, target: int | None = None) -> None:
    target = int(target) if target else focused_child(hwnd)
    encoded = text.encode("utf-16-le")
    for i in range(0, len(encoded), 2):
        unit = int.from_bytes(encoded[i:i + 2], "little")
        if unit == 0x0A:
            unit = 0x0D
        if not user32.PostMessageW(target, WM_CHAR, unit, 1):
            raise RuntimeError("WINDOW_NOT_FOUND: Could not send text to the window")


def post_click(hwnd: int, client_x: int, client_y: int, button: str, count: int, modifiers: list[str],
               target_point: tuple[int, int, int] | None = None) -> None:
    target, tx, ty = target_point or child_at_client_point(hwnd, client_x, client_y)
    pairs = {"left": (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK),
             "right": (WM_RBUTTONDOWN, WM_RBUTTONUP, WM_RBUTTONDBLCLK),
             "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MBUTTONDBLCLK)}
    if button not in pairs:
        raise InputError(f"INVALID_ARGUMENT: unknown mouse button {button!r}")
    down, up, dbl = pairs[button]
    lparam = _lparam_xy(tx, ty)
    wparam = _mouse_wparam(modifiers)
    user32.PostMessageW(target, WM_MOUSEMOVE, wparam, lparam)
    if count >= 2:
        user32.PostMessageW(target, down, wparam, lparam)
        user32.PostMessageW(target, up, wparam, lparam)
        user32.PostMessageW(target, dbl, wparam, lparam)
        user32.PostMessageW(target, up, wparam, lparam)
    else:
        user32.PostMessageW(target, down, wparam, lparam)
        user32.PostMessageW(target, up, wparam, lparam)


def set_clipboard_text(text: str) -> None:
    if not IS_WINDOWS:
        raise RuntimeError("UNSUPPORTED: Clipboard requires Windows")
    data = (text + "\x00").encode("utf-16-le")
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.01)
    else:
        raise RuntimeError("CLIPBOARD_BUSY: Another program is holding the clipboard")
    handle = None
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            raise RuntimeError("CLIPBOARD_FAILED: Could not allocate clipboard memory")
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise RuntimeError("CLIPBOARD_FAILED: Could not lock clipboard memory")
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            raise RuntimeError("CLIPBOARD_FAILED: Windows rejected the clipboard data")
        handle = None                     # the system owns the memory now
    finally:
        if handle:
            kernel32.GlobalFree(handle)
        user32.CloseClipboard()


def get_clipboard_text() -> str:
    if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return ""
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.01)
    else:
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return ""
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def post_wheel(hwnd: int, client_x: int, client_y: int, delta_x: int, delta_y: int,
               target: int | None = None) -> None:
    screen_x, screen_y = client_to_screen(hwnd, client_x, client_y)
    lparam = _lparam_xy(screen_x, screen_y)
    to = int(target) if target else hwnd
    if delta_y:
        user32.PostMessageW(to, WM_MOUSEWHEEL, _signed_word(int(delta_y) * 120) << 16, lparam)
    if delta_x:
        user32.PostMessageW(to, WM_MOUSEHWHEEL, _signed_word(-int(delta_x) * 120) << 16, lparam)


def _signed_word(value: int) -> int:
    return int(value) & 0xFFFF


def post_mouse_move(hwnd: int, client_x: int, client_y: int, target_point: tuple[int, int, int] | None = None) -> None:
    target, tx, ty = target_point or child_at_client_point(hwnd, client_x, client_y)
    user32.PostMessageW(target, WM_MOUSEMOVE, 0, _lparam_xy(tx, ty))


def post_mouse_button_at(hwnd: int, client_x: int, client_y: int, button: str, down: bool,
                         target_point: tuple[int, int, int] | None = None) -> None:
    target, tx, ty = target_point or child_at_client_point(hwnd, client_x, client_y)
    msg = {"left": (WM_LBUTTONDOWN, WM_LBUTTONUP), "right": (WM_RBUTTONDOWN, WM_RBUTTONUP),
           "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP)}
    if button not in msg:
        raise InputError(f"INVALID_ARGUMENT: unknown mouse button {button!r}")
    wparam = {"left": MK_LBUTTON, "right": MK_RBUTTON, "middle": MK_MBUTTON}[button] if down else 0
    user32.PostMessageW(target, msg[button][0 if down else 1], wparam, _lparam_xy(tx, ty))


def window_client_point(hwnd: int, rect: tuple[int, int, int, int], x: float, y: float) -> tuple[int, int]:
    """A screenshot pixel in window coordinates to the window's client coordinates."""
    screen_x = rect[0] + int(round(x))
    screen_y = rect[1] + int(round(y))
    return screen_to_client(hwnd, screen_x, screen_y)


def relative_point(width: int, height: int, x: int, y: int) -> tuple[float, float]:
    if not (0 <= x <= 999 and 0 <= y <= 999):
        raise InputError("INVALID_ARGUMENT: relative coordinates must be integers from 0 to 999")
    return x / 999.0 * max(width - 1, 0), y / 999.0 * max(height - 1, 0)
