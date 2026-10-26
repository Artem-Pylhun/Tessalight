"""Windows System Tray minimization and global summon hotkey for Tessella."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import sys
import threading
import time
from typing import Any

# Win32 Constants
WM_USER = 0x0400
WM_TRAY = WM_USER + 21
WM_COMMAND = 0x0111
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_HOTKEY = 0x0312

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002

SW_HIDE = 0
SW_RESTORE = 9

HOTKEY_ID = 8780

MENU_OPEN = 1001
MENU_MINIMIZE = 1002
MENU_EXIT = 1003
WM_NCDESTROY = 0x0082
GWLP_WNDPROC = -4

_GLOBAL_TRAY_REFS: list[Any] = []


WM_QUIT = 0x0012

class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t,
    wintypes.HWND,
    ctypes.c_uint,
    wintypes.WPARAM,
    wintypes.LPARAM,
)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("style", ctypes.c_uint),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HCURSOR),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


if sys.platform == "win32":
    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32

    user32.DefWindowProcW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, ctypes.c_uint, ctypes.c_uint]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = wintypes.LPARAM
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadIconW.restype = wintypes.HICON
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    user32.RegisterClassExW.argtypes = [ctypes.c_void_p]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, ctypes.c_uint, ctypes.c_uint, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [wintypes.HMENU, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND


def find_tessella_hwnds() -> list[int]:
    """Locate all top-level windows belonging to Tessella UI (strictly excluding tray helper windows)."""
    if sys.platform != "win32":
        return []

    user32 = ctypes.windll.user32
    results: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def enum_windows_proc(hwnd: int, lparam: int) -> bool:
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            # Match only real Tessella UI windows, strictly exclude internal tray helper windows
            if "Tessella" in title and "tray_worker" not in title and "Tray" not in title:
                results.append(hwnd)
        return True

    user32.EnumWindows(enum_windows_proc, 0)
    return results


def focus_tessella_window() -> bool:
    """Activate and restore the Tessella desktop window into the foreground."""
    if sys.platform != "win32":
        return False

    hwnds = find_tessella_hwnds()
    if not hwnds:
        return False

    user32 = ctypes.windll.user32
    for hwnd in hwnds:
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
    return True


def hide_tessella_window() -> bool:
    """Minimize/hide Tessella windows to system tray."""
    if sys.platform != "win32":
        return False

    hwnds = find_tessella_hwnds()
    if not hwnds:
        return False

    user32 = ctypes.windll.user32
    for hwnd in hwnds:
        user32.ShowWindow(hwnd, SW_HIDE)
    return True


def toggle_tessella_window() -> bool:
    """Toggle Tessella between foreground and hidden/minimized."""
    if sys.platform != "win32":
        return False

    hwnds = find_tessella_hwnds()
    if not hwnds:
        return False

    user32 = ctypes.windll.user32
    fg = user32.GetForegroundWindow()
    if fg in hwnds:
        return hide_tessella_window()
    return focus_tessella_window()


class WindowsTrayCompanion:
    """Background Windows system tray companion icon and global summon hotkey (Ctrl+Alt+T)."""

    def __init__(
        self,
        *,
        on_open: Callable[[], None] | None = None,
        on_minimize: Callable[[], None] | None = None,
        on_toggle: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
        tooltip: str = "Tessella Project Companion (Ctrl+Alt+T)",
    ) -> None:
        self._on_open = on_open or focus_tessella_window
        self._on_minimize = on_minimize or hide_tessella_window
        self._on_toggle = on_toggle or toggle_tessella_window
        self._on_exit = on_exit
        self._tooltip = tooltip
        self._thread: threading.Thread | None = None
        self._hwnd: int | None = None
        self._running = False
        self._nid: NOTIFYICONDATAW | None = None

    def start(self, *, run_loop: bool = True) -> None:
        """Start the background tray thread."""
        if sys.platform != "win32" or self._running:
            return

        self._running = True
        if run_loop:
            self._thread = threading.Thread(
                target=self._run_message_loop,
                daemon=True,
                name="tessella-tray-companion",
            )
            self._thread.start()

    def stop(self) -> None:
        """Cleanly remove the tray icon and stop the message loop."""
        self._running = False
        if sys.platform == "win32":
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            if self._nid:
                try:
                    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
                except Exception:
                    pass
                self._nid = None
            if self._hwnd:
                try:
                    user32.UnregisterHotKey(self._hwnd, HOTKEY_ID)
                except Exception:
                    pass
            thread_id = getattr(self, "_win_thread_id", None)
            if thread_id:
                user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _show_menu(self, hwnd: int) -> None:
        user32 = ctypes.windll.user32
        point = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(point))

        hmenu = user32.CreatePopupMenu()
        user32.AppendMenuW(hmenu, 0, MENU_OPEN, "Open Tessella (Ctrl+Alt+T)")
        user32.AppendMenuW(hmenu, 0, MENU_MINIMIZE, "Minimize to Tray")
        user32.AppendMenuW(hmenu, 0x0800, 0, "")  # MF_SEPARATOR
        user32.AppendMenuW(hmenu, 0, MENU_EXIT, "Exit Tessella")

        user32.SetForegroundWindow(hwnd)
        user32.TrackPopupMenu(hmenu, 0, point.x, point.y, 0, hwnd, 0)
        user32.DestroyMenu(hmenu)

    def _run_message_loop(self) -> None:
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32
        self._win_thread_id = kernel32.GetCurrentThreadId()

        hinstance = kernel32.GetModuleHandleW(None)
        class_name = f"TessellaTray_{id(self)}_{time.monotonic_ns()}"

        WNDPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t,
            wintypes.HWND,
            ctypes.c_uint,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )

        def wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_HOTKEY:
                if wparam == HOTKEY_ID:
                    if self._on_toggle:
                        self._on_toggle()
                    elif self._on_open:
                        self._on_open()
                return 0
            if msg == WM_TRAY:
                if lparam in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    if self._on_toggle:
                        self._on_toggle()
                    elif self._on_open:
                        self._on_open()
                elif lparam == WM_RBUTTONUP:
                    self._show_menu(hwnd)
                return 0
            if msg == WM_COMMAND:
                cmd_id = wparam & 0xFFFF
                if cmd_id == MENU_OPEN and self._on_open:
                    self._on_open()
                elif cmd_id == MENU_MINIMIZE and self._on_minimize:
                    self._on_minimize()
                elif cmd_id == MENU_EXIT:
                    self.stop()
                    if self._on_exit:
                        self._on_exit()
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg in (WM_DESTROY, WM_NCDESTROY):
                user32.PostQuitMessage(0)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wnd_proc = WNDPROC(wnd_proc)
        _GLOBAL_TRAY_REFS.append(self._wnd_proc)

        wndclass = WNDCLASSEXW()
        wndclass.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wndclass.lpfnWndProc = self._wnd_proc
        wndclass.hInstance = hinstance
        wndclass.lpszClassName = class_name

        user32.RegisterClassExW.argtypes = [ctypes.c_void_p]
        user32.RegisterClassExW.restype = wintypes.ATOM
        user32.RegisterClassExW(ctypes.byref(wndclass))

        hwnd = user32.CreateWindowExW(
            0,
            class_name,
            "__tessella_tray_worker_internal__",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            hinstance,
            None,
        )
        self._hwnd = hwnd

        # Register Global Hotkey Ctrl+Alt+T
        # 'T' key virtual key code is 0x54
        user32.RegisterHotKey(hwnd, HOTKEY_ID, MOD_CONTROL | MOD_ALT, 0x54)

        # Create Tray Icon
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = user32.LoadIconW(0, ctypes.cast(32512, wintypes.LPCWSTR))
        nid.szTip = self._tooltip[:127]
        self._nid = nid

        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

        # Win32 Message Loop
        msg = wintypes.MSG()
        while self._running:
            ret = user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
            if ret <= 0 or msg.message == WM_QUIT:
                break
            msg_hwnd = getattr(msg, "hWnd", getattr(msg, "hwnd", 0))
            if msg_hwnd:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))

        if self._hwnd:
            user32.DestroyWindow(self._hwnd)
            self._hwnd = None
        user32.UnregisterClassW(class_name, hinstance)
