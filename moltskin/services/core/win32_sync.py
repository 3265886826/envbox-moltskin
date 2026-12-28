"""Windows whole-window master->follower input sync (AdsPower-style).

The CDP synchronizer in window_manager only sees page content: clicks on
the tab strip (+ new tab, tab close/switch), toolbar buttons, the
profile / three-dot menus and context-menu items live in Chrome's own
UI, outside any page, so they never synced. This engine ports the old
EnvBox approach: low-level mouse/keyboard hooks capture everything the
user does on the master window (main window + its menu popups) and
replay it to follower windows with PostMessage, coordinates scaled by
window size. That covers tabs, toolbar, address bar, menus, wheel,
drag, hover (submenu expansion) and keyboard shortcuts.

IME composition keys (VK_PROCESSKEY) are never forwarded, so pinyin /
candidate selection does not leak to followers; committed text in page
inputs is synced by the CDP fill path in window_manager.

v1.0.23 post-mortem (why followers did not react at all):
1. Most ctypes functions had no argtypes/restype. On 64-bit Windows the
   default ``c_int`` restype truncated ``GetModuleHandleW``'s HMODULE,
   so ``SetWindowsHookExW`` received a garbage ``hMod`` and the hooks
   most likely never installed. Every user32/kernel32 function used
   here now gets a full signature (HWND/HANDLE/HMODULE = ``c_void_p``)
   via :func:`_configure_dlls`, and the DLLs are loaded with
   ``use_last_error=True`` so failures carry a real ``GetLastError``.
2. ``engine.active`` only looked at ``master_pid``: a failed hook still
   reported active, so window_manager suppressed its CDP click/scroll
   fallback and the whole line was dead with no diagnostics. ``start``
   now waits for the hook thread to confirm installation; on failure
   ``hook_ok``/``active`` are False, ``error`` names the Win32 error,
   and the CDP fallback in window_manager takes over again.
3. ``_master_hwnd`` started at 0 and was only refreshed when the first
   event was replayed, so the first real click's root window compared
   ``!= 0`` and was misclassified as a menu popup (replayed into a
   non-existent follower popup, i.e. dropped). The master HWND is now
   resolved before the hooks install, refreshed periodically even when
   idle, and menu detection additionally requires a popup window class.

v1.0.26: callbacks only enqueue raw events (heavy hit-testing in the
callback risks LowLevelHooksTimeout silent hook removal), a 5s watchdog
reinstalls hooks, page-content clicks/wheel go through CDP (Win32 only
handles Chrome UI above the page + menus + keyboard), and the posted
WM_MOUSEACTIVATE/WM_ACTIVATE/WM_SETFOCUS "activation" messages were
removed -- the old EnvBox engine never sent them and they can flip
Chrome's focus state away from the view that should receive input.
Counters in status() show captured/queued/filtered/posted so a
screenshot of the sync status line localizes any remaining failure.

v1.0.27 menu-item clicks (profile / three-dot / context menu): the
master menu closes on mouse-up, so by the time the queued click was
hit-tested on the replay thread the popup was already gone, the point
hit the master main window inside the page area, and the click was
dropped as ``page_via_cdp`` while the follower menu stayed open.
Fixes: (1) the last-seen master menu rect is cached (hover moves +
periodic poll) and a click whose capture time falls inside that rect
is still routed to the follower menu; (2) popup detection no longer
depends on the ``Chrome_WidgetWin_N`` suffix -- any owned / WS_POPUP
top-level window of the browser pid that is not the main window counts
(profile bubble included); (3) follower menu clicks are verified
(popup closed or submenu opened) and retried with escalating delivery
(SendMessageTimeout -> PostMessage+activation -> real SendInput click
with cursor/focus restore) instead of fire-and-forget PostMessage.
"""

from __future__ import annotations

from collections import Counter
import queue
import random
import re
import sys
import threading
import time
from typing import Any, Callable

# --- pure helpers (unit-tested on any platform) -------------------------

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x020A, 0x020E
WM_XBUTTONDOWN, WM_XBUTTONUP = 0x020B, 0x020C
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_CHAR = 0x0102
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
WM_CONTEXTMENU = 0x007B
WM_MOUSEACTIVATE = 0x0021
WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
WA_ACTIVE = 1
HTCLIENT = 1

BUTTON_MSGS = {
    WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP,
    WM_MBUTTONDOWN, WM_MBUTTONUP, WM_XBUTTONDOWN, WM_XBUTTONUP,
}
BUTTON_DOWN_MSGS = {WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN, WM_XBUTTONDOWN}
VK_PROCESSKEY = 0xE5

# MK_* wParam flags for mouse messages.
_MK_BY_MSG = {
    WM_LBUTTONDOWN: 0x0001, WM_LBUTTONUP: 0x0000,
    WM_RBUTTONDOWN: 0x0002, WM_RBUTTONUP: 0x0000,
    WM_MBUTTONDOWN: 0x0010, WM_MBUTTONUP: 0x0000,
}
_MK_BUTTON_BITS = 0x0001 | 0x0002 | 0x0010 | 0x0020 | 0x0040


def scale_coord(v: int, master_size: int, slave_size: int) -> int:
    if master_size <= 0:
        return int(v)
    return round(v * slave_size / master_size)


def pack_xy(x: int, y: int) -> int:
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def wheel_wparam(delta: int, mk_flags: int) -> int:
    return ((delta & 0xFFFF) << 16) | (mk_flags & 0xFFFF)


def mk_for_msg(msg: int, mk_flags: int, xbutton: int = 0) -> int:
    """wParam for a mouse message.

    GetAsyncKeyState inside the low-level hook does not reliably include
    the button that is going down yet, so force the MK_* bit from the
    message itself (drag moves keep whatever the hook sampled). XBUTTON
    messages carry XBUTTON1/2 in the high word.
    """
    mk = int(mk_flags) & 0xFFFF
    if msg in _MK_BY_MSG:
        bit = {WM_LBUTTONDOWN: 0x0001, WM_LBUTTONUP: 0x0001,
               WM_RBUTTONDOWN: 0x0002, WM_RBUTTONUP: 0x0002,
               WM_MBUTTONDOWN: 0x0010, WM_MBUTTONUP: 0x0010}[msg]
        if msg in BUTTON_DOWN_MSGS:
            mk |= bit
        else:
            mk &= ~bit
    if msg in (WM_XBUTTONDOWN, WM_XBUTTONUP):
        if msg == WM_XBUTTONDOWN:
            mk |= 0x0020 if xbutton == 1 else 0x0040
        return ((int(xbutton) & 0xFFFF) << 16) | mk
    return mk


def key_lparam(scan: int, extended: bool, down: bool) -> int:
    lp = 1 | ((scan & 0xFF) << 16)
    if extended:
        lp |= 1 << 24
    if not down:
        lp |= (1 << 30) | (1 << 31)
    return lp


def char_for(vk: int, shift: bool, caps: bool) -> str | None:
    if 0x41 <= vk <= 0x5A:
        c = chr(ord("a") + vk - 0x41)
        return c.upper() if shift ^ caps else c
    if 0x30 <= vk <= 0x39:
        return ")!@#$%^&*("[vk - 0x30] if shift else chr(ord("0") + vk - 0x30)
    table = {
        0x20: " ", 0xBD: "_" if shift else "-", 0xBB: "+" if shift else "=",
        0xBC: "<" if shift else ",", 0xBE: ">" if shift else ".",
        0xBF: "?" if shift else "/", 0xBA: ":" if shift else ";",
        0xDE: '"' if shift else "'", 0xDB: "{" if shift else "[",
        0xDD: "}" if shift else "]", 0xDC: "|" if shift else "\\",
        0xC0: "~" if shift else "`",
        0x6A: "*", 0x6B: "+", 0x6D: "-", 0x6E: ".", 0x6F: "/",
        0x0D: "\r", 0x08: "\b", 0x09: "\t", 0x1B: "\x1b",
    }
    if 0x60 <= vk <= 0x69:
        return chr(ord("0") + vk - 0x60)
    return table.get(vk)


def window_score(visible: bool, iconic: bool, toolwindow: bool, owned: bool,
                 main_class: bool, w: int, h: int, has_title: bool) -> int | None:
    """Main-window candidate score; minimized windows still match."""
    if toolwindow or owned or w < 200 or h < 150:
        return None
    if visible and not iconic:
        base = 3_000_000_000
    elif iconic:
        base = 2_000_000_000
    elif has_title:
        base = 1_000_000_000
    else:
        return None
    return base + (500_000_000 if main_class else 0) + min(w * h, 100_000_000)


def is_popup_class(cls: str) -> bool:
    """Chrome menu/popup window classes (main window is Chrome_WidgetWin_1)."""
    cls = cls or ""
    return cls == "#32768" or (cls.startswith("Chrome_WidgetWin_") and not cls.endswith("_1"))


WS_POPUP = 0x80000000
WS_CHILD = 0x40000000


def is_menu_window(cls: str, style: int, owned: bool, is_main: bool) -> bool:
    """Menu/bubble popup detection that does not trust the class suffix.

    Chromium menus and bubbles (profile, three-dot, context menu,
    bookmark/app menus) are owned WS_POPUP top-level windows; their
    class is Chrome_WidgetWin_<n> where <n> is not guaranteed != 1 for
    every bubble type. A second browser window is WS_OVERLAPPED and
    unowned, so style+ownership separates popups from windows.
    """
    if is_main:
        return False
    cls = cls or ""
    if cls == "#32768":
        return True
    if not cls.startswith("Chrome_WidgetWin_"):
        return False
    style = int(style or 0) & 0xFFFFFFFF
    if style & WS_CHILD:
        return False
    return bool(style & WS_POPUP) or bool(owned) or is_popup_class(cls)


def point_in_rect(x: int, y: int, rect: tuple[int, int, int, int] | None) -> bool:
    if not rect:
        return False
    left, top, w, h = rect
    return left <= x < left + w and top <= y < top + h


def cached_menu_rect(cache: tuple[tuple[int, int, int, int], float] | None,
                     x: int, y: int, event_ts: float,
                     max_age: float = 1.5) -> tuple[int, int, int, int] | None:
    """Menu rect from cache when the live popup already closed.

    The master menu closes on mouse-up; a queued click hit-tested after
    that must still route to the follower menu if the click was captured
    while/just after the menu was seen at that point.
    """
    if not cache:
        return None
    rect, seen_ts = cache
    if event_ts - seen_ts > max_age:
        return None
    return rect if point_in_rect(x, y, rect) else None


def classify_client_point(client_y: int, page_top_offset: int) -> str:
    """'chrome_ui' (tabs/toolbar/bookmarks) vs 'page' content area."""
    if page_top_offset and client_y > page_top_offset + 2:
        return "page"
    return "chrome_ui"


def page_relative(client_x: int, client_y: int, client_w: int, client_h: int,
                  page_top_offset: int) -> tuple[float, float]:
    """Relative coords inside the page viewport (0..1, clamped)."""
    page_h = max(1, client_h - max(0, page_top_offset))
    rx = client_x / max(1, client_w)
    ry = (client_y - max(0, page_top_offset)) / page_h
    return (min(1.0, max(0.0, rx)), min(1.0, max(0.0, ry)))


def delay_seconds(option: Any, *, kind: str = "click", rng: Any = None) -> float:
    """Random small delay for delay_click / delay_input options.

    Accepts the shapes the frontend may send: ``False``/``None``/0 = off,
    ``True`` = built-in random range, a number > 5 = milliseconds,
    a number in (0, 5] = seconds (jittered +/-30%). Capped at 2s so a
    bad value can never stall the replay queue.
    """
    if not option:
        return 0.0
    rand = rng or random
    if option is True:
        lo, hi = (0.03, 0.18) if kind == "click" else (0.02, 0.12)
        return rand.uniform(lo, hi)
    try:
        value = float(option)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return 0.0
    seconds = value / 1000.0 if value > 5 else value
    seconds = min(seconds, 2.0)
    return min(2.0, seconds * rand.uniform(0.7, 1.3))


def choose_text(
    lines: list[str],
    *,
    mode: str = "",
    index: int = 0,
    designated_index: int | None = None,
    rng: Any = None,
) -> str:
    """Pick the text for window ``index`` under a text_mode.

    - ``sequential`` (default for paste_unique): line ``index`` (wraps).
    - ``random``: a random line per window.
    - ``designated``: ``designated_index`` is a 0-based line index sent
      by the frontend and applied to *every* window (wraps modulo the
      line count); when it is None each window falls back to its own
      sequential line, i.e. window i gets line i.
    """
    clean = [str(s) for s in (lines or []) if str(s).strip()]
    if not clean:
        return ""
    mode = (mode or "").strip().lower()
    if mode == "random":
        return (rng or random).choice(clean)
    if mode == "designated" and designated_index is not None:
        return clean[int(designated_index) % len(clean)]
    return clean[int(index) % len(clean)]


def random_number_text(number_min: Any, number_max: Any, rng: Any = None) -> str:
    lo = int(number_min) if number_min is not None else 0
    hi = int(number_max) if number_max is not None else 999999
    if hi < lo:
        lo, hi = hi, lo
    return str((rng or random).randint(lo, hi))


def normalize_url(raw: str) -> str:
    url = str(raw or "").strip()
    if not url:
        return ""
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url) or url.startswith(
        ("about:", "chrome://", "data:", "file:")
    ):
        return url
    host = url.split("/", 1)[0]
    if host.startswith(("localhost", "127.0.0.1")):
        return "http://" + url
    return "https://" + url


def parse_urls(urls: Any, fallback_url: str = "") -> list[str]:
    """Accept a list, a multi-line string, or a single url field."""
    items: list[str] = []
    if isinstance(urls, (list, tuple)):
        for item in urls:
            items.extend(str(item).splitlines())
    elif isinstance(urls, str):
        items.extend(urls.splitlines())
    if not any(s.strip() for s in items) and fallback_url:
        items = [fallback_url]
    out = []
    for item in items:
        url = normalize_url(item)
        if url:
            out.append(url)
    return out


def is_blank_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return u in ("", "about:blank", "chrome://newtab/", "chrome://newtab",
                 "chrome://new-tab-page/", "chrome://new-tab-page")


def missing_urls(source_urls: list[str], existing_urls: list[str]) -> list[str]:
    """Multiset difference: source tabs not yet open (duplicates kept)."""
    have = Counter(existing_urls)
    missing = []
    for url in source_urls:
        if have.get(url, 0) > 0:
            have[url] -= 1
        else:
            missing.append(url)
    return missing


# --- ctypes signatures ---------------------------------------------------
#
# Every function gets argtypes + restype. HWND/HANDLE/HMODULE/HHOOK are
# pointer-sized (c_void_p); leaving the default c_int restype truncates
# them on 64-bit Windows, which is what killed v1.0.23.

def _configure_dlls(user32: Any, kernel32: Any, hookproc_type: Any = None,
                    enumproc_type: Any = None) -> None:
    import ctypes
    from ctypes import wintypes

    vp = ctypes.c_void_p
    hookproc_type = hookproc_type or vp
    enumproc_type = enumproc_type or vp
    sigs_u: dict[str, tuple[list, Any]] = {
        "SetWindowsHookExW": ([ctypes.c_int, hookproc_type, vp, ctypes.c_uint], vp),
        "UnhookWindowsHookEx": ([vp], ctypes.c_bool),
        "CallNextHookEx": ([vp, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t],
                           ctypes.c_ssize_t),
        "GetMessageW": ([ctypes.POINTER(wintypes.MSG), vp, ctypes.c_uint, ctypes.c_uint],
                        ctypes.c_int),
        "TranslateMessage": ([ctypes.POINTER(wintypes.MSG)], ctypes.c_bool),
        "DispatchMessageW": ([ctypes.POINTER(wintypes.MSG)], ctypes.c_ssize_t),
        "PostMessageW": ([vp, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t],
                         ctypes.c_bool),
        "SendMessageW": ([vp, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t],
                         ctypes.c_ssize_t),
        "SendMessageTimeoutW": (
            [vp, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t, ctypes.c_uint,
             ctypes.c_uint, ctypes.POINTER(ctypes.c_size_t)], ctypes.c_ssize_t),
        "PostThreadMessageW": ([ctypes.c_uint, ctypes.c_uint, ctypes.c_size_t,
                                ctypes.c_ssize_t], ctypes.c_bool),
        "GetForegroundWindow": ([], vp),
        "WindowFromPoint": ([wintypes.POINT], vp),
        "GetAncestor": ([vp, ctypes.c_uint], vp),
        "GetWindowThreadProcessId": ([vp, ctypes.POINTER(ctypes.c_ulong)], ctypes.c_uint),
        "GetAsyncKeyState": ([ctypes.c_int], ctypes.c_short),
        "GetKeyState": ([ctypes.c_int], ctypes.c_short),
        "GetWindowRect": ([vp, ctypes.POINTER(wintypes.RECT)], ctypes.c_bool),
        "GetClientRect": ([vp, ctypes.POINTER(wintypes.RECT)], ctypes.c_bool),
        "ScreenToClient": ([vp, ctypes.POINTER(wintypes.POINT)], ctypes.c_bool),
        "ClientToScreen": ([vp, ctypes.POINTER(wintypes.POINT)], ctypes.c_bool),
        "EnumWindows": ([enumproc_type, ctypes.c_ssize_t], ctypes.c_bool),
        "GetClassNameW": ([vp, ctypes.c_wchar_p, ctypes.c_int], ctypes.c_int),
        "GetWindowTextW": ([vp, ctypes.c_wchar_p, ctypes.c_int], ctypes.c_int),
        "IsWindow": ([vp], ctypes.c_bool),
        "IsWindowVisible": ([vp], ctypes.c_bool),
        "IsIconic": ([vp], ctypes.c_bool),
        "GetWindow": ([vp, ctypes.c_uint], vp),
        "GetWindowLongPtrW": ([vp, ctypes.c_int], ctypes.c_ssize_t),
        "RegisterHotKey": ([vp, ctypes.c_int, ctypes.c_uint, ctypes.c_uint], ctypes.c_bool),
        "UnregisterHotKey": ([vp, ctypes.c_int], ctypes.c_bool),
        "SetForegroundWindow": ([vp], ctypes.c_bool),
        "BringWindowToTop": ([vp], ctypes.c_bool),
        "ShowWindow": ([vp, ctypes.c_int], ctypes.c_bool),
        "SetTimer": ([vp, ctypes.c_size_t, ctypes.c_uint, vp], ctypes.c_size_t),
        "KillTimer": ([vp, ctypes.c_size_t], ctypes.c_bool),
        "GetCursorPos": ([ctypes.POINTER(wintypes.POINT)], ctypes.c_bool),
        "SetCursorPos": ([ctypes.c_int, ctypes.c_int], ctypes.c_bool),
        "SendInput": ([ctypes.c_uint, vp, ctypes.c_int], ctypes.c_uint),
        "AttachThreadInput": ([ctypes.c_uint, ctypes.c_uint, ctypes.c_bool],
                              ctypes.c_bool),
        "GetSystemMetrics": ([ctypes.c_int], ctypes.c_int),
        "OpenClipboard": ([vp], ctypes.c_bool),
        "CloseClipboard": ([], ctypes.c_bool),
        "GetClipboardData": ([ctypes.c_uint], vp),
        "IsClipboardFormatAvailable": ([ctypes.c_uint], ctypes.c_bool),
    }
    # WINDOWPLACEMENT is defined in the engine section; resolve lazily so
    # this helper stays importable/testable with fake DLL objects.
    sigs_u["GetWindowPlacement"] = ([vp, ctypes.POINTER(_WINDOWPLACEMENT)], ctypes.c_bool)
    for name, (argtypes, restype) in sigs_u.items():
        fn = getattr(user32, name)
        fn.argtypes = argtypes
        fn.restype = restype
    sigs_k: dict[str, tuple[list, Any]] = {
        "GetModuleHandleW": ([ctypes.c_wchar_p], vp),
        "GetCurrentThreadId": ([], ctypes.c_uint),
        "GetLastError": ([], ctypes.c_uint),
        "GlobalLock": ([vp], vp),
        "GlobalUnlock": ([vp], ctypes.c_bool),
        "GlobalSize": ([vp], ctypes.c_size_t),
    }
    for name, (argtypes, restype) in sigs_k.items():
        fn = getattr(kernel32, name)
        fn.argtypes = argtypes
        fn.restype = restype


_DLL_CACHE: tuple | None = None


def _load_dlls():
    """Load user32/kernel32 with use_last_error + full signatures.

    Cached: the HOOKPROC/ENUMPROC ctypes types must be identical objects
    to the ones in argtypes, and re-creating WinDLL wrappers on every
    window refresh would churn signature objects for no benefit.
    """
    global _DLL_CACHE
    if _DLL_CACHE is not None:
        return _DLL_CACHE
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    hookproc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                  ctypes.c_size_t, ctypes.c_ssize_t)
    enumproc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_ssize_t)
    _configure_dlls(user32, kernel32, hookproc, enumproc)
    _DLL_CACHE = (user32, kernel32, ctypes, wintypes, hookproc, enumproc)
    return _DLL_CACHE


def _last_error(kernel32: Any = None) -> int:
    import ctypes
    err = int(ctypes.get_last_error() or 0)
    if not err and kernel32 is not None:
        try:
            err = int(kernel32.GetLastError() or 0)
        except Exception:  # noqa: BLE001
            err = 0
    return err


def read_clipboard_text() -> str:
    """Read CF_UNICODETEXT from the local Windows clipboard.

    Raises RuntimeError with a human-readable reason (non-Windows,
    clipboard busy, no text format, empty) so broadcast can report it
    per window instead of crashing.
    """
    if sys.platform != "win32":
        raise RuntimeError("剪贴板仿真输入仅支持 Windows（当前系统无法读取本机剪贴板）")
    user32, kernel32, ctypes, _wintypes, _hp, _ep = _load_dlls()
    cf_unicodetext = 13
    if not user32.IsClipboardFormatAvailable(cf_unicodetext):
        raise RuntimeError("本机剪贴板里没有文本（请先复制一段文字）")
    opened = False
    for _ in range(5):  # clipboard may be briefly held by another app
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        raise RuntimeError(f"打开剪贴板失败（GetLastError={_last_error(kernel32)}，可能被其他程序占用）")
    try:
        handle = user32.GetClipboardData(cf_unicodetext)
        if not handle:
            raise RuntimeError(f"读取剪贴板失败（GetLastError={_last_error(kernel32)}）")
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            raise RuntimeError(f"锁定剪贴板数据失败（GetLastError={_last_error(kernel32)}）")
        try:
            text = ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
    if not text:
        raise RuntimeError("本机剪贴板文本为空")
    return text


# --- global hotkeys -------------------------------------------------------
#
# Ctrl+Alt+S toggle sync, Ctrl+Alt+R restart sync, Ctrl+Alt+Z arrange,
# Ctrl+Alt+F random-number input, Ctrl+Alt+G same-text input (AdsPower
# bindings). Registration can fail when AdsPower (or anything else)
# already owns a combo: that is recorded per hotkey, never fatal.

MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x0001, 0x0002, 0x4000
HOTKEY_DEFS: list[dict[str, Any]] = [
    {"id": 0xEB01, "name": "toggle_sync", "combo": "Ctrl+Alt+S", "vk": 0x53},
    {"id": 0xEB02, "name": "restart_sync", "combo": "Ctrl+Alt+R", "vk": 0x52},
    {"id": 0xEB03, "name": "arrange", "combo": "Ctrl+Alt+Z", "vk": 0x5A},
    {"id": 0xEB04, "name": "random_number", "combo": "Ctrl+Alt+F", "vk": 0x46},
    {"id": 0xEB05, "name": "paste_same", "combo": "Ctrl+Alt+G", "vk": 0x47},
]


class HotkeyManager:
    """RegisterHotKey message loop; dispatches names to a handler."""

    def __init__(self) -> None:
        self._handler: Callable[[str], None] | None = None
        self._thread: threading.Thread | None = None
        self._tid = 0
        self._ready = threading.Event()
        self._registered: dict[str, bool] = {}
        self._errors: dict[str, str] = {}
        self.last_action: str | None = None
        self.last_error: str | None = None
        self._last_attempt = 0.0

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, Any]:
        return {
            "supported": sys.platform == "win32",
            "running": self.running,
            "bindings": [
                {
                    "name": d["name"],
                    "combo": d["combo"],
                    "registered": bool(self._registered.get(d["name"])),
                    "error": self._errors.get(d["name"]),
                }
                for d in HOTKEY_DEFS
            ],
            "registered": [d["combo"] for d in HOTKEY_DEFS if self._registered.get(d["name"])],
            "failed": {d["combo"]: self._errors[d["name"]]
                       for d in HOTKEY_DEFS if d["name"] in self._errors},
            "last_action": self.last_action,
            "last_error": self.last_error,
        }

    def start(self, handler: Callable[[str], None]) -> dict[str, Any]:
        self._handler = handler
        if sys.platform != "win32":
            self.last_error = "全局热键仅支持 Windows"
            return self.status()
        if self.running:
            return self.status()
        # Throttle retries (status polling calls ensure_hotkeys): if a
        # combo is owned by AdsPower it will keep failing; do not spawn
        # a thread per poll.
        now = time.monotonic()
        if self._last_attempt and now - self._last_attempt < 30.0 and self._errors \
                and not any(self._registered.values()):
            return self.status()
        self._last_attempt = now
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="envbox-hotkeys")
        self._thread.start()
        self._ready.wait(timeout=2.0)
        return self.status()

    def stop(self) -> None:
        if sys.platform == "win32" and self._tid:
            try:
                user32, _k, _c, _w, _hp, _ep = _load_dlls()
                user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        self._thread = None
        self._registered = {}

    def _dispatch(self, name: str) -> None:
        self.last_action = name
        handler = self._handler
        if handler is None:
            self.last_error = "热键已触发但没有处理函数"
            return
        def run() -> None:
            try:
                handler(name)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"热键 {name} 执行失败：{exc}"
        # Never block the message loop: arrange/broadcast can take seconds.
        threading.Thread(target=run, daemon=True, name=f"envbox-hotkey-{name}").start()

    def _loop(self) -> None:
        try:
            user32, kernel32, ctypes, wintypes, _hp, _ep = _load_dlls()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"热键线程启动失败：{exc}"
            self._ready.set()
            return
        self._tid = int(kernel32.GetCurrentThreadId())
        self._registered = {}
        self._errors = {}
        for d in HOTKEY_DEFS:
            ok = bool(user32.RegisterHotKey(
                None, d["id"], MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, d["vk"]))
            self._registered[d["name"]] = ok
            if not ok:
                err = _last_error(kernel32)
                hint = "（已被其他程序占用，如 AdsPower）" if err == 1409 else ""
                self._errors[d["name"]] = f"RegisterHotKey 失败 GetLastError={err}{hint}"
        if self._errors and not any(self._registered.values()):
            self.last_error = "全部全局热键注册失败：" + "；".join(self._errors.values())
            self._ready.set()
            self._tid = 0
            return
        self._ready.set()
        by_id = {d["id"]: d["name"] for d in HOTKEY_DEFS}
        msg = wintypes.MSG()
        while True:
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r <= 0:
                break
            if msg.message == WM_HOTKEY and int(msg.wParam) in by_id:
                self._dispatch(by_id[int(msg.wParam)])
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        for d in HOTKEY_DEFS:
            if self._registered.get(d["name"]):
                user32.UnregisterHotKey(None, d["id"])
        self._registered = {}
        self._tid = 0


hotkeys = HotkeyManager()


# --- Windows engine ------------------------------------------------------

import ctypes as _ctypes  # noqa: E402
from ctypes import wintypes as _wintypes  # noqa: E402


class _WINDOWPLACEMENT(_ctypes.Structure):
    _fields_ = [("length", _ctypes.c_uint), ("flags", _ctypes.c_uint),
                ("showCmd", _ctypes.c_uint), ("ptMin", _wintypes.POINT),
                ("ptMax", _wintypes.POINT), ("rcNormal", _wintypes.RECT)]


class Win32SyncEngine:
    """Hook master input, replay to follower HWNDs. Windows only."""

    def __init__(self) -> None:
        self._queue: queue.Queue = queue.Queue(maxsize=8192)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._generation = 0
        self.master_pid = 0
        self.follower_pids: list[int] = []
        self.replicated = 0
        self.error: str | None = None
        self.hook_ok = False
        self.delay_click: Any = False
        self.delay_input: Any = False
        self.sync_clicks = True
        self.sync_scroll = True
        self.sync_keyboard = True
        self._hook_tid = 0
        self._master_hwnd = 0
        self._follower_hwnds: dict[int, Any] = {}
        self._ready = threading.Event()
        self._activated_at: dict[int, float] = {}
        self._last_down: tuple[int, int, int, float] | None = None
        # Diagnostics (shown in sync status line for screenshot定位):
        # captured = hook saw it; queued = passed callback throttle;
        # filtered = replay dropped it (not master / page-area via CDP);
        # posted/post_failed = PostMessageW result to follower HWNDs.
        self.counters: dict[str, int] = {}
        self.last_event_at: float = 0.0
        self.last_replay_at: float = 0.0
        self.last_drop_reason: str = ""
        self.hook_reinstalls: int = 0
        self.page_top_offset: int = 0
        self.viewport_height: int = 0
        # Page-area delivery: callable(follower_pid, event_dict) -> bool.
        # Set by window_manager (persistent CDP Input.dispatchMouseEvent);
        # when None, page clicks fall back to PostMessage on the main HWND.
        self.page_handler: Callable[[int, dict[str, Any]], bool] | None = None
        # Keyboard delivery: callable(follower_pid, event_dict) -> bool,
        # CDP Input.dispatchKeyEvent (all keys incl. F1-F12, Ctrl+C/V).
        self.key_handler: Callable[[int, dict[str, Any]], bool] | None = None
        # Page-area mouse/wheel belong to the original JS-capture CDP
        # sync; Win32 only replays Chrome UI + menus + keys.
        self.delegate_page_to_capture: bool = False  # v1.0.30: page mouse/wheel direct CDP (NTP has no JS capture)
        # Last-seen master menu rect + monotonic ts (menu closes on
        # mouse-up before the queued click is hit-tested).
        self._menu_cache: tuple[tuple[int, int, int, int], float] | None = None
        self._master_foreground_cached: bool = False
        self._log_path: Any = None

    # -- lifecycle --
    def start(self, master_pid: int, follower_pids: list[int], *,
              delay_click: Any = False, delay_input: Any = False,
              sync_clicks: bool = True, sync_scroll: bool = True,
              sync_keyboard: bool = True, timeout: float = 2.5) -> bool:
        """Start hooks and wait until installation is confirmed.

        Returns True only when both low-level hooks installed. On any
        failure ``hook_ok``/``active`` stay False and ``error`` explains
        why, so callers fall back to CDP sync instead of going dark.
        """
        if sys.platform != "win32":
            self.hook_ok = False
            self.error = "Win32 全窗口同步仅支持 Windows"
            return False
        if not master_pid or not follower_pids:
            self.hook_ok = False
            self.error = "未找到主控/被控窗口进程 PID，无法安装 Win32 同步钩子"
            return False
        self.stop()
        self._generation += 1
        gen = self._generation
        self.master_pid = int(master_pid)
        self.follower_pids = [int(p) for p in follower_pids if p]
        self.delay_click = delay_click
        self.delay_input = delay_input
        self.sync_clicks = bool(sync_clicks)
        self.sync_scroll = bool(sync_scroll)
        self.sync_keyboard = bool(sync_keyboard)
        self._stop = threading.Event()
        self._ready = threading.Event()
        self.replicated = 0
        self.error = None
        self.hook_ok = False
        self._master_hwnd = 0
        self._follower_hwnds = {}
        self._activated_at = {}
        self._last_down = None
        self.counters = {}
        self.last_event_at = 0.0
        self.last_replay_at = 0.0
        self.last_drop_reason = ""
        self.hook_reinstalls = 0
        self._menu_cache = None
        while True:  # drain stale events from a previous session
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        hook_th = threading.Thread(target=self._hook_thread, args=(gen,),
                                   daemon=True, name="envbox-sync-hook")
        hook_th.start()
        self._threads = [hook_th]
        if not self._ready.wait(timeout=timeout):
            self.error = f"同步钩子安装超时（{timeout:.1f}s 未确认），已回退 CDP 同步"
            self.hook_ok = False
            # Invalidate generation so a late hook-thread confirmation
            # cannot flip hook_ok/active back on with no replay thread.
            self._generation += 1
            self._shutdown_threads()
            self.hook_ok = False
            return False
        if not self.hook_ok:
            # error already set by the hook thread (with GetLastError).
            self._generation += 1
            self._shutdown_threads()
            self.hook_ok = False
            return False
        replay_th = threading.Thread(target=self._replay_loop, args=(gen,),
                                     daemon=True, name="envbox-sync-replay")
        replay_th.start()
        self._threads.append(replay_th)
        return True

    def _shutdown_threads(self) -> None:
        self._stop.set()
        if sys.platform == "win32" and self._hook_tid:
            try:
                user32, _k, _c, _w, _hp, _ep = _load_dlls()
                user32.PostThreadMessageW(self._hook_tid, WM_QUIT, 0, 0)
            except Exception:  # noqa: BLE001
                pass
        for th in self._threads:
            if th is not threading.current_thread() and th.is_alive():
                th.join(timeout=1.0)
        self._threads = []

    def stop(self) -> None:
        self._generation += 1
        self._shutdown_threads()
        self.hook_ok = False
        self.master_pid = 0
        self.follower_pids = []
        self._master_hwnd = 0
        self._follower_hwnds = {}

    @property
    def active(self) -> bool:
        return bool(self.master_pid) and self.hook_ok and not self._stop.is_set()

    def status(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "hook_ok": bool(self.hook_ok),
            "error": self.error,
            "master_pid": self.master_pid,
            "follower_pids": list(self.follower_pids),
            "master_hwnd_found": bool(self._master_hwnd),
            "follower_hwnds_found": sum(1 for h in self._follower_hwnds.values() if h),
            "follower_hwnds_total": len(self.follower_pids),
            "replicated": self.replicated,
            "counters": dict(self.counters),
            "queue_depth": self._queue.qsize(),
            "last_event_age_s": round(time.monotonic() - self.last_event_at, 1) if self.last_event_at else None,
            "last_replay_age_s": round(time.monotonic() - self.last_replay_at, 1) if self.last_replay_at else None,
            "last_drop_reason": self.last_drop_reason,
            "hook_reinstalls": self.hook_reinstalls,
            "master_pid_value": self.master_pid,
            "follower_pid_values": list(self.follower_pids),
            "master_hwnd_value": int(self._master_hwnd or 0),
            "follower_hwnd_values": [int(h or 0) for h in self._follower_hwnds.values()],
            "page_top_offset": self.page_top_offset,
            "menu_cache_age_s": round(time.monotonic() - self._menu_cache[1], 2)
            if self._menu_cache else None,
            "page_handler_set": self.page_handler is not None,
            "delay_click": self.delay_click,
            "delay_input": self.delay_input,
        }

    def _count(self, name: str, n: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + n

    def _drop(self, reason: str) -> None:
        self._count("filtered")
        self._count(f"drop_{reason}")
        self.last_drop_reason = reason

    def set_page_top_offset(self, px: int) -> None:
        try:
            value = int(px)
        except (TypeError, ValueError):
            return
        if 0 <= value <= 400:
            self.page_top_offset = value

    def set_viewport_height(self, px: float) -> None:
        """Master page viewport height (device px); page_top_offset is
        derived as client_height - viewport_height on window refresh."""
        try:
            value = int(round(float(px)))
        except (TypeError, ValueError):
            return
        if value > 100:
            self.viewport_height = value

    def _post(self, u, hwnd, msg, wparam, lparam) -> bool:
        ok = bool(u.PostMessageW(hwnd, msg, wparam, lparam))
        if ok:
            self._count("posted")
            self.last_replay_at = time.monotonic()
        else:
            self._count("post_failed")
            self.last_drop_reason = f"PostMessageW失败 msg=0x{msg:04X}"
        return ok

    # -- ctypes plumbing --
    def _user32(self):
        user32, _k, ctypes, wintypes, _hp, _ep = _load_dlls()
        return user32, ctypes, wintypes

    def _pid_of(self, u, hwnd) -> int:
        import ctypes
        if not hwnd:
            return 0
        pid = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def _master_foreground(self, u) -> bool:
        return bool(self.master_pid) and \
            self._pid_of(u, u.GetForegroundWindow()) == self.master_pid

    def _mk_flags(self, u) -> int:
        mk = 0
        for vk, flag in ((0x01, 1), (0x02, 2), (0x10, 4), (0x11, 8), (0x04, 16)):
            if u.GetAsyncKeyState(vk) & 0x8000:
                mk |= flag
        return mk

    @staticmethod
    def _is_move_ev(ev: tuple) -> bool:
        return ev[0] == "move" or (ev[0] == "raw_mouse" and len(ev) > 1
                                   and ev[1] == WM_MOUSEMOVE)

    def _push(self, ev: tuple) -> None:
        try:
            self._queue.put_nowait(ev)
        except queue.Full:
            if self._is_move_ev(ev):
                return  # hover moves are expendable
            # Clicks/keys/wheel must not be dropped because hover moves
            # flooded the queue: evict oldest move events to make room.
            with self._queue.mutex:
                items = self._queue.queue
                for i, old in enumerate(items):
                    if self._is_move_ev(old):
                        del items[i]
                        break
                else:
                    items.popleft()
                items.append(ev)
                self._queue.not_empty.notify()

    def _hook_thread(self, gen: int) -> None:
        import ctypes
        from ctypes import wintypes
        try:
            u, kernel32, _c, _w, HOOKPROC, _ep = _load_dlls()
        except Exception as exc:  # noqa: BLE001
            if gen == self._generation:
                self.error = f"加载 user32/kernel32 失败：{exc}"
                self.hook_ok = False
                self._ready.set()
            return
        self._hook_tid = int(kernel32.GetCurrentThreadId())

        # Resolve the master HWND *before* installing hooks so the very
        # first click is not misclassified as a menu popup.
        try:
            master_hwnd = self._find_window(u, self.master_pid)
            if gen == self._generation:
                self._master_hwnd = master_hwnd or 0
        except Exception:  # noqa: BLE001
            pass

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class MSLL(ctypes.Structure):
            _fields_ = [("pt", POINT), ("mouseData", ctypes.c_ulong),
                        ("flags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                        ("extra", ctypes.c_size_t)]

        class KBDLL(ctypes.Structure):
            _fields_ = [("vkCode", ctypes.c_ulong), ("scanCode", ctypes.c_ulong),
                        ("flags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                        ("extra", ctypes.c_size_t)]

        # CRITICAL: low-level hook callbacks must return fast. Windows
        # silently removes a WH_*_LL hook whose callback exceeds
        # LowLevelHooksTimeout (~300ms default, can be far lower), and
        # Python callbacks contending for the GIL with CDP polling are
        # exactly the kind that blow it. The old callback called
        # WindowFromPoint/GetAncestor/GetWindowThreadProcessId/
        # GetClassNameW/GetAsyncKeyState x5 on *every* mouse move.
        # Now callbacks only read the struct and enqueue raw events;
        # all hit-testing/filtering happens on the replay thread.
        last_move_ms = [0]

        def mouse_proc(code, wp, lp):
            try:
                if code >= 0 and gen == self._generation:
                    s = ctypes.cast(lp, ctypes.POINTER(MSLL)).contents
                    if not (s.flags & 0x01) or int(s.extra) == 0xD00B5EED:  # injected ignored except e2e marker
                        msg = int(wp)
                        if msg == WM_MOUSEMOVE:
                            # Throttle hover by event timestamp (no clock
                            # call): ~40/s is plenty for highlight sync.
                            if (int(s.time) - last_move_ms[0]) & 0xFFFFFFFF < 25:
                                return u.CallNextHookEx(None, code, wp, lp)
                            last_move_ms[0] = int(s.time)
                        elif msg not in BUTTON_MSGS and msg not in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                            return u.CallNextHookEx(None, code, wp, lp)
                        self._count("captured_mouse")
                        self.last_event_at = time.monotonic()
                        self._push(("raw_mouse", msg, int(s.pt.x), int(s.pt.y),
                                    int(s.mouseData), time.monotonic()))
            except Exception:  # noqa: BLE001 - a hook proc must never raise
                pass
            return u.CallNextHookEx(None, code, wp, lp)

        def kbd_proc(code, wp, lp):
            try:
                if code >= 0 and gen == self._generation:
                    s = ctypes.cast(lp, ctypes.POINTER(KBDLL)).contents
                    msg = int(wp)
                    if ((not (s.flags & 0x10) or int(s.extra) == 0xD00B5EED)  # injected ignored except e2e marker
                            and msg in (WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP)
                            and int(s.vkCode) != VK_PROCESSKEY):
                        self._count("captured_key")
                        self.last_event_at = time.monotonic()
                        self._push(("key", msg, int(s.vkCode), int(s.scanCode),
                                    bool(s.flags & 0x01)))  # LLKHF_EXTENDED
            except Exception:  # noqa: BLE001
                pass
            return u.CallNextHookEx(None, code, wp, lp)

        mouse_cb, kbd_cb = HOOKPROC(mouse_proc), HOOKPROC(kbd_proc)
        hmod = kernel32.GetModuleHandleW(None) or None

        def install_hooks():
            mh = u.SetWindowsHookExW(14, mouse_cb, hmod, 0)   # WH_MOUSE_LL
            merr = 0 if mh else _last_error(kernel32)
            kh = u.SetWindowsHookExW(13, kbd_cb, hmod, 0)       # WH_KEYBOARD_LL
            kerr = 0 if kh else _last_error(kernel32)
            return mh, merr, kh, kerr

        mouse_hook, mouse_err, kbd_hook, kbd_err = install_hooks()
        if gen == self._generation:
            if mouse_hook and kbd_hook:
                self.hook_ok = True
                self.error = None
            else:
                self.hook_ok = False
                parts = []
                if not mouse_hook:
                    parts.append(f"鼠标钩子 SetWindowsHookExW(WH_MOUSE_LL) 失败 "
                                 f"GetLastError={mouse_err}")
                if not kbd_hook:
                    parts.append(f"键盘钩子 SetWindowsHookExW(WH_KEYBOARD_LL) 失败 "
                                 f"GetLastError={kbd_err}")
                self.error = "；".join(parts) + "，已回退 CDP 同步"
            self._ready.set()
        if not (mouse_hook and kbd_hook):
            if mouse_hook:
                u.UnhookWindowsHookEx(mouse_hook)
            if kbd_hook:
                u.UnhookWindowsHookEx(kbd_hook)
            self._hook_tid = 0
            return
        # Watchdog: if Windows silently removed a hook (callback timeout),
        # reinstall both every 5s. Reinstalling a live hook is harmless
        # (brief gap), and hook_reinstalls in status proves it ran.
        timer_id = 0
        try:
            timer_id = int(u.SetTimer(None, 0xEB51, 5000, None) or 0)
        except Exception:  # noqa: BLE001
            timer_id = 0
        msg = wintypes.MSG()
        while not self._stop.is_set() and gen == self._generation:
            r = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r <= 0:
                break
            if int(msg.message) == 0x0113 and int(msg.wParam) == 0xEB51:  # WM_TIMER
                if mouse_hook:
                    u.UnhookWindowsHookEx(mouse_hook)
                if kbd_hook:
                    u.UnhookWindowsHookEx(kbd_hook)
                mouse_hook, mouse_err, kbd_hook, kbd_err = install_hooks()
                self.hook_reinstalls += 1
                if mouse_hook and kbd_hook:
                    self.hook_ok = True
                    self.error = None
                else:
                    self.hook_ok = False
                    self.error = (f"同步钩子重装失败 mouse_err={mouse_err} "
                                  f"kbd_err={kbd_err}，已回退 CDP 同步")
                continue
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
        if timer_id:
            try:
                u.KillTimer(None, 0xEB51)
            except Exception:  # noqa: BLE001
                pass
        if mouse_hook:
            u.UnhookWindowsHookEx(mouse_hook)
        if kbd_hook:
            u.UnhookWindowsHookEx(kbd_hook)
        if gen == self._generation:
            self.hook_ok = False
        self._hook_tid = 0

    # -- window lookup --
    def _class_name(self, u, hwnd) -> str:
        import ctypes
        buf = ctypes.create_unicode_buffer(128)
        n = u.GetClassNameW(hwnd, buf, 128)
        return buf.value[:max(0, n)]

    def _find_window(self, u, pid: int):
        import ctypes
        from ctypes import wintypes
        best: list = [None, -1]
        _u, _k, _c, _w, _hp, ENUMPROC = _load_dlls()

        def cb(hwnd, _lp):
            try:
                if self._pid_of(u, hwnd) != pid:
                    return True
                cls = self._class_name(u, hwnd)
                if "Chrome_WidgetWin" not in cls:
                    return True
                visible = bool(u.IsWindowVisible(hwnd))
                iconic = bool(u.IsIconic(hwnd))
                pl = _WINDOWPLACEMENT()
                pl.length = ctypes.sizeof(_WINDOWPLACEMENT)
                w = h = 0
                if u.GetWindowPlacement(hwnd, ctypes.byref(pl)):
                    w = pl.rcNormal.right - pl.rcNormal.left
                    h = pl.rcNormal.bottom - pl.rcNormal.top
                if w <= 0 or h <= 0:
                    r = wintypes.RECT()
                    if u.GetWindowRect(hwnd, ctypes.byref(r)):
                        w, h = r.right - r.left, r.bottom - r.top
                exstyle = int(u.GetWindowLongPtrW(hwnd, -20)) & 0xFFFFFFFF  # GWL_EXSTYLE
                buf = ctypes.create_unicode_buffer(128)
                title_len = u.GetWindowTextW(hwnd, buf, 128)
                score = window_score(
                    visible, iconic, bool(exstyle & 0x80), bool(u.GetWindow(hwnd, 4)),
                    "Chrome_WidgetWin_1" in cls, w, h, title_len > 0)
                if score is not None and score > best[1]:
                    best[0], best[1] = hwnd, score
            except Exception:  # noqa: BLE001
                pass
            return True

        u.EnumWindows(ENUMPROC(cb), 0)
        return best[0]

    def _is_menu_hwnd(self, u, hwnd, main_hwnd) -> bool:
        if not hwnd or (main_hwnd and int(hwnd) == int(main_hwnd)):
            return False
        cls = self._class_name(u, hwnd)
        style = int(u.GetWindowLongPtrW(hwnd, -16)) & 0xFFFFFFFF  # GWL_STYLE
        owned = bool(u.GetWindow(hwnd, 4))  # GW_OWNER
        return is_menu_window(cls, style, owned, False)

    def _find_popups(self, u, pid: int, main_hwnd) -> list:
        import ctypes
        from ctypes import wintypes
        found: list = []
        _u, _k, _c, _w, _hp, ENUMPROC = _load_dlls()

        def cb(hwnd, _lp):
            try:
                if (self._pid_of(u, hwnd) == pid
                        and u.IsWindowVisible(hwnd)
                        and self._is_menu_hwnd(u, hwnd, main_hwnd)):
                    r = wintypes.RECT()
                    if u.GetWindowRect(hwnd, ctypes.byref(r)) \
                            and r.right - r.left > 50 and r.bottom - r.top > 30:
                        found.append((hwnd, (r.left, r.top,
                                              r.right - r.left, r.bottom - r.top)))
            except Exception:  # noqa: BLE001
                pass
            return True

        u.EnumWindows(ENUMPROC(cb), 0)
        return found

    def _find_popup(self, u, pid: int, main_hwnd, prefer: tuple[int, int] | None):
        found = self._find_popups(u, pid, main_hwnd)
        if not found:
            return None
        if prefer:
            return min(found, key=lambda it: abs(it[1][2] - prefer[0]) + abs(it[1][3] - prefer[1]))
        return found[0]

    def _client_size(self, u, hwnd) -> tuple[int, int] | None:
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        if not u.GetClientRect(hwnd, ctypes.byref(r)):
            return None
        w, h = r.right - r.left, r.bottom - r.top
        return (w, h) if w > 50 and h > 50 else None

    def _screen_to_client(self, u, hwnd, x: int, y: int) -> tuple[int, int] | None:
        import ctypes
        from ctypes import wintypes
        pt = wintypes.POINT(x, y)
        return (pt.x, pt.y) if u.ScreenToClient(hwnd, ctypes.byref(pt)) else None

    def _client_to_screen(self, u, hwnd, x: int, y: int) -> tuple[int, int]:
        import ctypes
        from ctypes import wintypes
        pt = wintypes.POINT(x, y)
        u.ClientToScreen(hwnd, ctypes.byref(pt))
        return pt.x, pt.y

    def _send_timeout(self, u, hwnd, msg, wparam, lparam, timeout_ms=800) -> bool:
        import ctypes
        result = ctypes.c_size_t(0)
        ok = bool(u.SendMessageTimeoutW(
            hwnd, msg, wparam, lparam, 0x0002, timeout_ms, ctypes.byref(result)))
        self._count("menu_send_ok" if ok else "menu_send_fail")
        return ok

    def _real_click_at(self, u, sx: int, sy: int, down_msg: int) -> bool:
        """Last-resort real mouse click (SendInput) at a screen point.

        Only used when posted/sent menu clicks left the follower menu
        open. Cursor position and master foreground are restored.
        Injected events carry LLMHF_INJECTED, so our own hook ignores
        them and there is no feedback loop.
        """
        import ctypes
        from ctypes import wintypes
        # Never click through another app: the point must currently hit
        # a follower/master browser window.
        hit = u.WindowFromPoint(wintypes.POINT(sx, sy))
        hit_pid = self._pid_of(u, hit)
        if hit_pid not in self.follower_pids:
            self._count("menu_real_click_blocked")
            return False
        cursor = wintypes.POINT()
        have_cursor = bool(u.GetCursorPos(ctypes.byref(cursor)))

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                        ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                        ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]

        class _INPUTUNION(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("pad", ctypes.c_byte * 32)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]

        vx = int(u.GetSystemMetrics(76))   # SM_XVIRTUALSCREEN
        vy = int(u.GetSystemMetrics(77))   # SM_YVIRTUALSCREEN
        vw = max(1, int(u.GetSystemMetrics(78)))   # SM_CXVIRTUALSCREEN
        vh = max(1, int(u.GetSystemMetrics(79)))   # SM_CYVIRTUALSCREEN
        nx = round((sx - vx) * 65535 / max(1, vw - 1))
        ny = round((sy - vy) * 65535 / max(1, vh - 1))
        down_flag = {WM_LBUTTONDOWN: 0x0002, WM_RBUTTONDOWN: 0x0008,
                     WM_MBUTTONDOWN: 0x0020}.get(down_msg, 0x0002)
        up_flag = {WM_LBUTTONDOWN: 0x0004, WM_RBUTTONDOWN: 0x0010,
                   WM_MBUTTONDOWN: 0x0040}.get(down_msg, 0x0004)
        move_abs = 0x0001 | 0x8000 | 0x4000  # MOVE|ABSOLUTE|VIRTUALDESK

        def send(flags: int) -> bool:
            inp = INPUT()
            inp.type = 0  # INPUT_MOUSE
            inp.u.mi = MOUSEINPUT(nx, ny, 0, flags, 0, 0)
            return int(u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))) == 1

        ok = send(move_abs)
        time.sleep(0.04)
        ok = send(move_abs | down_flag) and ok
        time.sleep(0.07)
        ok = send(move_abs | up_flag) and ok
        if have_cursor:
            u.SetCursorPos(int(cursor.x), int(cursor.y))
        if self._master_hwnd:
            try:
                u.SetForegroundWindow(self._master_hwnd)
            except Exception:  # noqa: BLE001
                pass
        self._count("menu_real_click" if ok else "menu_real_click_fail")
        return ok


    def _real_accelerator(self, u, slave_hwnd: int, vk: int, ctrl: bool, shift: bool) -> bool:
        """F12 / Ctrl+Shift+I: PostMessage and CDP both ignored by Chrome
        UI (e2e-verified). Briefly foreground follower, SendInput the
        combo (injected, hook ignores -> no loop), restore master."""
        import ctypes
        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                        ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                        ("dwExtraInfo", ctypes.c_size_t)]
        class _U(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]
        class INPUT(ctypes.Structure):
            _fields_ = [("type", ctypes.c_ulong), ("u", _U)]
        def send(v, up=False):
            inp = INPUT(); inp.type = 1
            inp.u.ki = KEYBDINPUT(v, 0, 2 if up else 0, 0, 0)
            return int(u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))) == 1
        try:
            u.SetForegroundWindow(slave_hwnd); time.sleep(0.15)
            ok = True
            if ctrl: ok = send(0x11) and ok
            if shift: ok = send(0x10) and ok
            ok = send(vk) and ok; time.sleep(0.05); ok = send(vk, True) and ok
            if shift: send(0x10, True)
            if ctrl: send(0x11, True)
            time.sleep(0.2)
        finally:
            if self._master_hwnd:
                u.SetForegroundWindow(self._master_hwnd)
        self._count("accel_real_ok" if ok else "accel_real_fail")
        return ok

    def _replay_menu_click(self, pid: int, rel_x: int, rel_y: int,
                           menu_w: int, menu_h: int, down_msg: int = WM_LBUTTONDOWN) -> None:
        up_msg = {WM_LBUTTONDOWN: WM_LBUTTONUP, WM_RBUTTONDOWN: WM_RBUTTONUP,
                  WM_MBUTTONDOWN: WM_MBUTTONUP}.get(down_msg, WM_LBUTTONUP)
        gen = self._generation

        def work() -> None:
            delay = delay_seconds(self.delay_click, kind="click")
            if delay:
                time.sleep(delay)
            u, _, _ = self._user32()
            # The follower popup may lag the master's (its own menu opens
            # after the replayed toolbar/tab click): poll up to ~2s.
            hit = None
            main = None
            for _ in range(80):
                if self._stop.is_set() or gen != self._generation:
                    return
                main = self._find_window(u, pid)
                hit = self._find_popup(u, pid, main, (menu_w, menu_h))
                if hit:
                    break
                time.sleep(0.025)
            if not hit:
                self._count("menu_popup_not_found")
                self.last_drop_reason = "被控菜单弹窗未找到"
                return
            menu, (ml, mt, w, h) = hit
            popups_before = len(self._find_popups(u, pid, main))
            # Desired point in screen coords, then to popup client coords
            # (window rect may include shadow/border insets).
            sx = ml + scale_coord(rel_x, menu_w, w)
            sy = mt + scale_coord(rel_y, menu_h, h)
            cpt = self._screen_to_client(u, menu, sx, sy)
            cx, cy = cpt if cpt is not None else (sx - ml, sy - mt)
            lp = pack_xy(cx, cy)

            def menu_done() -> bool:
                """Popup closed, or a submenu opened (more popups)."""
                time.sleep(0.16)
                if not u.IsWindow(menu) or not u.IsWindowVisible(menu):
                    return True
                return len(self._find_popups(u, pid, main)) > popups_before

            # Attempt 1: synchronous send (menu modal loop pumps it).
            self._post(u, menu, WM_MOUSEMOVE, 0, lp)
            time.sleep(0.03)
            self._send_timeout(u, menu, down_msg, mk_for_msg(down_msg, 0), lp)
            time.sleep(0.07)
            self._send_timeout(u, menu, up_msg, mk_for_msg(up_msg, 0), lp)
            self._count("menu_click_sent")
            if menu_done():
                self._count("menu_click_verified")
                self.replicated += 1
                return
            # Attempt 2: posted click with activation message first
            # (inactive follower widget may eat the first click).
            self._count("menu_click_retry")
            self._post(u, menu, WM_MOUSEACTIVATE, main or menu,
                       HTCLIENT | (down_msg << 16))
            self._post(u, menu, WM_MOUSEMOVE, 0, lp)
            time.sleep(0.03)
            self._post(u, menu, down_msg, mk_for_msg(down_msg, 0), lp)
            time.sleep(0.07)
            self._post(u, menu, up_msg, mk_for_msg(up_msg, 0), lp)
            if menu_done():
                self._count("menu_click_verified")
                self.replicated += 1
                return
            # Attempt 3: real input click at the on-screen item.
            self._count("menu_click_retry")
            if self._real_click_at(u, sx, sy, down_msg) and menu_done():
                self._count("menu_click_verified")
                self.replicated += 1
                return
            self._count("menu_click_still_open")
            self.last_drop_reason = "被控菜单点击后仍未关闭"
        threading.Thread(target=work, daemon=True, name="envbox-sync-menu").start()

    def _refresh_windows(self, u) -> None:
        master_hwnd = self._find_window(u, self.master_pid) if self.master_pid else None
        self._master_hwnd = master_hwnd or 0
        self._follower_hwnds = {p: self._find_window(u, p) for p in self.follower_pids}
        try:
            self._master_foreground_cached = self._master_foreground(u)
        except Exception:  # noqa: BLE001
            pass
        if self._master_hwnd and self.master_pid:
            try:
                hit = self._find_popup(u, self.master_pid, self._master_hwnd, None)
                if hit:
                    self._menu_cache = (hit[1], time.monotonic())
            except Exception:  # noqa: BLE001
                pass
        if self._master_hwnd and self.viewport_height:
            size = self._client_size(u, self._master_hwnd)
            if size:
                offset = size[1] - self.viewport_height
                if 20 <= offset <= 400:
                    self.page_top_offset = offset

    def _menu_rect_at(self, u, x: int, y: int):
        """(menu_rect|None, hit_pid) for a screen point, replay-thread only."""
        import ctypes
        from ctypes import wintypes
        hit = u.WindowFromPoint(wintypes.POINT(x, y))
        if not hit:
            return None, 0
        hit_pid = self._pid_of(u, hit)
        if hit_pid != self.master_pid:
            return None, hit_pid
        root = u.GetAncestor(hit, 2) or hit
        if not root or not self._is_menu_hwnd(u, root, self._master_hwnd):
            return None, hit_pid
        r = wintypes.RECT()
        if u.GetWindowRect(root, ctypes.byref(r)):
            return (r.left, r.top, r.right - r.left, r.bottom - r.top), hit_pid
        return None, hit_pid

    # -- replay --
    def _replay_loop(self, gen: int) -> None:
        u, _, _ = self._user32()
        shift = ctrl = alt = False
        caps = bool(u.GetKeyState(0x14) & 1)
        keys_down: set[int] = set()
        refreshed = 0.0
        try:
            self._refresh_windows(u)
            refreshed = time.monotonic()
        except Exception:  # noqa: BLE001
            pass
        while not self._stop.is_set() and gen == self._generation:
            try:
                ev = self._queue.get(timeout=0.05)
            except queue.Empty:
                ev = None
            now = time.monotonic()
            if now - refreshed > 0.5:
                # Refresh even when idle so status() HWND counts and the
                # hook's menu detection stay truthful.
                refreshed = now
                try:
                    self._refresh_windows(u)
                except Exception:  # noqa: BLE001
                    pass
            if ev is None:
                continue
            self._count("queued")
            master_hwnd = self._master_hwnd
            if not master_hwnd:
                self._drop("no_master_hwnd")
                continue
            slaves = [(p, h) for p, h in self._follower_hwnds.items() if h]
            if not slaves:
                self._drop("no_follower_hwnd")
                continue
            msize = self._client_size(u, master_hwnd)
            if not msize:
                self._drop("no_master_size")
                continue
            # Raw hook events: hit-test/filter here, not in the callback.
            if ev[0] == "raw_mouse":
                _, rmsg, rx, ry, mouse_data, ev_ts = ev
                menu, hit_pid = self._menu_rect_at(u, rx, ry)
                if hit_pid != self.master_pid:
                    self._drop("not_master")
                    continue
                if menu is not None:
                    self._menu_cache = (menu, ev_ts)
                elif rmsg in BUTTON_MSGS or rmsg == WM_MOUSEMOVE:
                    # Master menu may already have closed (it closes on
                    # mouse-up, before this queued event is processed):
                    # route by the cached rect if the click was captured
                    # inside it moments ago.
                    cached = cached_menu_rect(self._menu_cache, rx, ry, ev_ts)
                    if cached is not None:
                        menu = cached
                        self._count("menu_cached_hit")
                        if rmsg in BUTTON_DOWN_MSGS:
                            self._menu_cache = None  # consumed by this click
                    elif rmsg in BUTTON_DOWN_MSGS:
                        self._menu_cache = None  # click elsewhere closes menu
                mk = self._mk_flags(u)
                if rmsg in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                    import ctypes as _ct
                    delta = _ct.c_short((mouse_data >> 16) & 0xFFFF).value
                    if not delta:
                        continue
                    ev = ("wheel", rmsg, delta, rx, ry, mk, menu)
                elif rmsg == WM_MOUSEMOVE:
                    ev = ("move", rx, ry, mk, menu)
                else:
                    xbutton = (mouse_data >> 16) & 0xFFFF if rmsg in (WM_XBUTTONDOWN, WM_XBUTTONUP) else 0
                    ev = ("click", rmsg, rx, ry, mk, menu, int(xbutton))
            elif ev[0] == "key":
                # Keyboard only while master (or its menu) is foreground;
                # refresh cache at most via _refresh_windows cadence, but
                # verify live for key-downs so shortcuts never leak.
                if ev[1] in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    try:
                        self._master_foreground_cached = self._master_foreground(u)
                    except Exception:  # noqa: BLE001
                        pass
                if not self._master_foreground_cached:
                    self._drop("key_not_foreground")
                    continue
            mw, mh = msize
            kind = ev[0]
            posted = False
            try:
                if kind in ("click", "move"):
                    if not self.sync_clicks:
                        continue
                    if kind == "click":
                        _, msg, x, y, mk, menu, xbutton = ev
                    else:
                        _, x, y, mk, menu = ev
                        msg, xbutton = WM_MOUSEMOVE, 0
                    if menu is not None:
                        ml, mt, menu_w, menu_h = menu
                        if msg in BUTTON_DOWN_MSGS:
                            for pid, _h in slaves:
                                self._replay_menu_click(pid, x - ml, y - mt,
                                                        menu_w, menu_h, msg)
                            posted = True
                        elif msg == WM_MOUSEMOVE:
                            # hover: highlight item / expand submenu
                            for pid, h in slaves:
                                hit = self._find_popup(u, pid, h, (menu_w, menu_h))
                                if hit:
                                    pop, (_l, _t, w, hh) = hit
                                    posted = self._post(u, pop, WM_MOUSEMOVE, mk, pack_xy(
                                        scale_coord(x - ml, menu_w, w),
                                        scale_coord(y - mt, menu_h, hh))) or posted
                        # Button-up inside a menu: the menu click worker
                        # already posts down+up; forwarding the real up
                        # would double-fire / close the follower menu.
                        if posted:
                            self.replicated += 1
                        continue
                    # Client coords: Chrome's tab strip / toolbar live in
                    # the client area, so scaling client->client covers
                    # tabs, toolbar, address bar and page alike. Points
                    # slightly outside (frame) keep their sign.
                    cpt = self._screen_to_client(u, master_hwnd, x, y)
                    if cpt is None:
                        self._drop("screen_to_client")
                        continue
                    if classify_client_point(cpt[1], self.page_top_offset) == "page" \
                            and self.delegate_page_to_capture:
                        self._count("page_delegated_to_capture")
                        continue
                    if classify_client_point(cpt[1], self.page_top_offset) == "page" \
                            and self.page_handler is not None:
                        # Page content: dispatch straight into the follower
                        # renderer via CDP Input (window_manager handler,
                        # persistent session). The old design relied on a
                        # JS capture queue in the master page polled every
                        # 220ms and session-per-event replay on followers;
                        # move-event floods + wrong-tab attach (NTP/workbench)
                        # made page clicks/wheel effectively never land.
                        if msg == WM_MOUSEMOVE and not (mk & _MK_BUTTON_BITS):
                            self._count("page_hover_skipped")
                            continue
                        rx, ry = page_relative(cpt[0], cpt[1], mw, mh,
                                               self.page_top_offset)
                        button = {WM_LBUTTONDOWN: "left", WM_LBUTTONUP: "left",
                                  WM_RBUTTONDOWN: "right", WM_RBUTTONUP: "right",
                                  WM_MBUTTONDOWN: "middle", WM_MBUTTONUP: "middle",
                                  }.get(msg, "none")
                        ev_type = ("mouseMoved" if msg == WM_MOUSEMOVE else
                                   "mousePressed" if msg in BUTTON_DOWN_MSGS
                                   else "mouseReleased")
                        if msg in BUTTON_DOWN_MSGS:
                            delay = delay_seconds(self.delay_click, kind="click")
                            if delay:
                                time.sleep(delay)
                        for pid, _slave in slaves:
                            try:
                                ok = bool(self.page_handler(pid, {
                                    "type": ev_type, "rx": rx, "ry": ry,
                                    "button": button, "mk": mk,
                                }))
                            except Exception as exc:  # noqa: BLE001
                                ok = False
                                self.last_drop_reason = f"页面CDP投递失败：{exc}"
                            self._count("page_cdp_ok" if ok else "page_cdp_fail")
                            posted = ok or posted
                        if posted:
                            self.replicated += 1
                        continue
                    if msg in BUTTON_DOWN_MSGS:
                        delay = delay_seconds(self.delay_click, kind="click")
                        last = self._last_down
                        is_double = bool(last and last[0] == msg
                                         and abs(last[1] - x) < 6 and abs(last[2] - y) < 6
                                         and now - last[3] < 0.45)
                        self._last_down = (msg, x, y, now)
                        if delay and not is_double:
                            # One random delay per click event, applied in
                            # queue order so down/up/drag never reorder.
                            time.sleep(delay)
                    for _pid, slave in slaves:
                        ssize = self._client_size(u, slave)
                        if not ssize:
                            continue
                        sx = scale_coord(cpt[0], mw, ssize[0])
                        sy = scale_coord(cpt[1], mh, ssize[1])
                        if msg in BUTTON_DOWN_MSGS:
                            self._post(u, slave, WM_MOUSEMOVE, mk, pack_xy(sx, sy))
                        posted = self._post(u, slave, msg, mk_for_msg(msg, mk, xbutton),
                                            pack_xy(sx, sy)) or posted
                        if msg == WM_RBUTTONUP:
                            # Posted RBUTTON alone does not open Chrome's
                            # context menu; WM_CONTEXTMENU (screen coords) does.
                            spx, spy = self._client_to_screen(u, slave, sx, sy)
                            self._post(u, slave, WM_CONTEXTMENU, slave,
                                       pack_xy(spx, spy))
                elif kind == "wheel":
                    if not self.sync_scroll:
                        continue
                    _, msg, delta, x, y, mk, menu = ev
                    if menu is not None:
                        ml, mt, menu_w, menu_h = menu
                        for pid, h in slaves:
                            hit = self._find_popup(u, pid, h, (menu_w, menu_h))
                            if hit:
                                pop, (pl, pt_, w, hh) = hit
                                spx = pl + scale_coord(x - ml, menu_w, w)
                                spy = pt_ + scale_coord(y - mt, menu_h, hh)
                                posted = self._post(u, pop, msg, wheel_wparam(delta, mk),
                                                    pack_xy(spx, spy)) or posted
                    else:
                        cpt = self._screen_to_client(u, master_hwnd, x, y)
                        if cpt is None or not (0 <= cpt[0] < mw and 0 <= cpt[1] < mh):
                            self._drop("wheel_outside")
                            continue
                        if classify_client_point(cpt[1], self.page_top_offset) == "page" \
                                and self.delegate_page_to_capture:
                            self._count("wheel_delegated_to_capture")
                            continue
                        if classify_client_point(cpt[1], self.page_top_offset) == "page" \
                                and self.page_handler is not None:
                            rx, ry = page_relative(cpt[0], cpt[1], mw, mh,
                                                   self.page_top_offset)
                            for pid, _slave in slaves:
                                try:
                                    ok = bool(self.page_handler(pid, {
                                        "type": "mouseWheel", "rx": rx, "ry": ry,
                                        # Win32 delta>0 = wheel up; CDP
                                        # deltaY>0 = scroll down.
                                        "delta_x": -delta if msg == WM_MOUSEHWHEEL else 0,
                                        "delta_y": -delta if msg == WM_MOUSEWHEEL else 0,
                                        "mk": mk,
                                    }))
                                except Exception as exc:  # noqa: BLE001
                                    ok = False
                                    self.last_drop_reason = f"滚轮CDP投递失败：{exc}"
                                self._count("wheel_cdp_ok" if ok else "wheel_cdp_fail")
                                posted = ok or posted
                            if posted:
                                self.replicated += 1
                            continue
                        for _pid, slave in slaves:
                            ssize = self._client_size(u, slave)
                            if not ssize:
                                continue
                            # WM_MOUSEWHEEL lParam is screen coords.
                            spx, spy = self._client_to_screen(
                                u, slave,
                                scale_coord(cpt[0], mw, ssize[0]),
                                scale_coord(cpt[1], mh, ssize[1]))
                            posted = self._post(u, slave, msg, wheel_wparam(delta, mk),
                                                pack_xy(spx, spy)) or posted
                elif kind == "key":
                    if not self.sync_keyboard:
                        continue
                    _, msg, vk, scan, extended = ev
                    down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    if vk in (0x10, 0xA0, 0xA1):
                        shift = down
                    elif vk in (0x11, 0xA2, 0xA3):
                        ctrl = down
                    elif vk in (0x12, 0xA4, 0xA5):
                        alt = down
                    elif vk == 0x14 and down and vk not in keys_down:
                        caps = not caps
                    if down:
                        keys_down.add(vk)
                    else:
                        keys_down.discard(vk)
                    is_modifier = vk in (0x10, 0xA0, 0xA1, 0x11, 0xA2, 0xA3,
                                         0x12, 0xA4, 0xA5, 0x5B, 0x5C)
                    if down and not is_modifier:
                        delay = delay_seconds(self.delay_input, kind="input")
                        if delay:
                            # Small random delay per key-down, in queue
                            # order. Modifier state is physical (the user
                            # is holding Ctrl/Shift on the master), so
                            # keeping it <=~120ms avoids shortcut drift.
                            time.sleep(delay)
                    # Menu open on master: keys (arrows/Enter/Esc/typeahead)
                    # must go to the follower popup, not its main window.
                    menu_open = bool(self._menu_cache) and \
                        now - self._menu_cache[1] < 2.0
                    if down and vk == 0x1B:  # Esc closes menu
                        self._menu_cache = None
                    # Browser accelerators (F12 devtools, Ctrl+T/W/N/Tab,
                    # Alt+arrows...) act on Chrome UI, not the renderer:
                    # PostMessage to main HWND. Everything else goes CDP
                    # dispatchKeyEvent so page/omnibox-independent keys,
                    # F1-F11, Ctrl+C/V/X/A/Z all land; PostMessage+WM_CHAR
                    # double-typed and shortcuts were swallowed.
                    accelerator = (
                        0x70 <= vk <= 0x7B  # F1-F12
                        or (ctrl and vk in (0x54, 0x57, 0x4E, 0x09, 0x4C, 0x52))
                        or (alt and vk in (0x25, 0x27, 0x44))
                        or (ctrl and shift and vk in (0x49, 0x4A, 0x43, 0x54, 0x4E)))
                    if not menu_open and not accelerator and self.key_handler is not None:
                        for pid, _slave in slaves:
                            try:
                                ok = bool(self.key_handler(pid, {
                                    "msg": msg, "vk": vk, "scan": scan,
                                    "extended": extended, "down": down,
                                    "shift": shift, "ctrl": ctrl, "alt": alt,
                                    "caps": caps}))
                            except Exception as exc:  # noqa: BLE001
                                ok = False
                                self.last_drop_reason = f"按键CDP投递失败：{exc}"
                            self._count("key_cdp_ok" if ok else "key_cdp_fail")
                            posted = ok or posted
                        if posted:
                            self.replicated += 1
                        continue
                    for pid, slave in slaves:
                        target = slave
                        if menu_open:
                            hit = self._find_popup(u, pid, slave, None)
                            if hit:
                                target = hit[0]
                                self._count("key_to_menu")
                        posted = self._post(u, target, msg, vk,
                                            key_lparam(scan, extended, down)) or posted
                        if accelerator and not menu_open and self.key_handler is not None:
                            # PostMessage F12/accelerators are ignored by
                            # Chrome UI; CDP dispatchKeyEvent reaches the
                            # browser accelerator handling (e2e-verified).
                            try:
                                ok = bool(self.key_handler(pid, {
                                    "msg": msg, "vk": vk, "scan": scan,
                                    "extended": extended, "down": down,
                                    "shift": shift, "ctrl": ctrl, "alt": alt,
                                    "caps": caps}))
                            except Exception:
                                ok = False
                            self._count("accel_cdp_ok" if ok else "accel_cdp_fail")
                        if down and not menu_open and (vk == 0x7B or (ctrl and shift and vk in (0x49, 0x4A))):
                            self._real_accelerator(u, slave, vk, ctrl, shift)
                        if down and not ctrl and not alt and not menu_open and not accelerator:
                            ch = char_for(vk, shift, caps)
                            # Printable chars only: Enter/Backspace/Tab/Esc
                            # are handled by Chrome from the key-down;
                            # also posting WM_CHAR for them double-fires
                            # (e.g. two deletions) in some text fields.
                            if ch and ord(ch) >= 0x20:
                                raw = ch.encode("utf-16-le")
                                for i in range(0, len(raw), 2):
                                    unit = int.from_bytes(raw[i:i + 2], "little")
                                    self._post(u, target, WM_CHAR, unit, 1)
                if posted:
                    self.replicated += 1
            except Exception as exc:  # noqa: BLE001
                self.error = str(exc)


engine = Win32SyncEngine()
