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
"""

from __future__ import annotations

import queue
import sys
import threading
import time
from typing import Any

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

BUTTON_MSGS = {
    WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP,
    WM_MBUTTONDOWN, WM_MBUTTONUP, WM_XBUTTONDOWN, WM_XBUTTONUP,
}
VK_PROCESSKEY = 0xE5


def scale_coord(v: int, master_size: int, slave_size: int) -> int:
    if master_size <= 0:
        return int(v)
    return round(v * slave_size / master_size)


def pack_xy(x: int, y: int) -> int:
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def wheel_wparam(delta: int, mk_flags: int) -> int:
    return ((delta & 0xFFFF) << 16) | (mk_flags & 0xFFFF)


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


# --- Windows engine ------------------------------------------------------

class Win32SyncEngine:
    """Hook master input, replay to follower HWNDs. Windows only."""

    def __init__(self) -> None:
        self._queue: queue.Queue = queue.Queue(maxsize=8192)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.master_pid = 0
        self.follower_pids: list[int] = []
        self.replicated = 0
        self.error: str | None = None
        self._hook_tid = 0
        self._master_hwnd = 0

    # -- lifecycle --
    def start(self, master_pid: int, follower_pids: list[int]) -> bool:
        if sys.platform != "win32" or not master_pid or not follower_pids:
            return False
        self.stop()
        self.master_pid = int(master_pid)
        self.follower_pids = [int(p) for p in follower_pids if p]
        self._stop = threading.Event()
        self.replicated = 0
        self.error = None
        for target, name in ((self._hook_thread, "envbox-sync-hook"),
                             (self._replay_loop, "envbox-sync-replay")):
            th = threading.Thread(target=target, daemon=True, name=name)
            th.start()
            self._threads.append(th)
        return True

    def stop(self) -> None:
        self._stop.set()
        if sys.platform == "win32" and self._hook_tid:
            try:
                import ctypes
                ctypes.windll.user32.PostThreadMessageW(self._hook_tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception:  # noqa: BLE001
                pass
        self._threads = []
        self.master_pid = 0
        self.follower_pids = []

    @property
    def active(self) -> bool:
        return bool(self.master_pid) and not self._stop.is_set()

    # -- ctypes plumbing --
    def _user32(self):
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        u.SetWindowsHookExW.restype = ctypes.c_void_p
        u.CallNextHookEx.restype = ctypes.c_ssize_t
        u.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                     ctypes.c_size_t, ctypes.c_ssize_t]
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.WindowFromPoint.restype = ctypes.c_void_p
        u.GetAncestor.restype = ctypes.c_void_p
        u.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                   ctypes.c_size_t, ctypes.c_ssize_t]
        u.EnumWindows.argtypes = [ctypes.c_void_p, ctypes.c_ssize_t]
        return u, ctypes, wintypes

    def _pid_of(self, u, hwnd) -> int:
        import ctypes
        pid = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def _master_foreground(self, u) -> bool:
        return bool(self.master_pid) and self._pid_of(u, u.GetForegroundWindow()) == self.master_pid

    def _mk_flags(self, u) -> int:
        mk = 0
        for vk, flag in ((0x01, 1), (0x02, 2), (0x10, 4), (0x11, 8), (0x04, 16)):
            if u.GetAsyncKeyState(vk) & 0x8000:
                mk |= flag
        return mk

    def _push(self, ev: tuple) -> None:
        try:
            self._queue.put_nowait(ev)
        except queue.Full:
            pass

    def _hook_thread(self) -> None:
        import ctypes
        from ctypes import wintypes
        u, _, _ = self._user32()
        kernel32 = ctypes.windll.kernel32
        self._hook_tid = kernel32.GetCurrentThreadId()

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

        HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                      ctypes.c_size_t, ctypes.c_ssize_t)
        last_move = [0.0]

        def mouse_proc(code, wp, lp):
            if code >= 0 and self.master_pid:
                s = ctypes.cast(lp, ctypes.POINTER(MSLL)).contents
                if not (s.flags & 0x01):  # LLMHF_INJECTED
                    msg = int(wp)
                    if msg in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                        if self._master_foreground(u):
                            delta = ctypes.c_short((s.mouseData >> 16) & 0xFFFF).value
                            if delta:
                                self._push(("wheel", msg, delta, s.pt.x, s.pt.y, self._mk_flags(u)))
                    elif msg in BUTTON_MSGS or msg == WM_MOUSEMOVE:
                        hit = u.WindowFromPoint(POINT(s.pt.x, s.pt.y))
                        if hit and self._pid_of(u, hit) == self.master_pid:
                            root = u.GetAncestor(hit, 2) or hit  # GA_ROOT
                            menu = None
                            if root != self._master_hwnd:
                                r = wintypes.RECT()
                                if u.GetWindowRect(root, ctypes.byref(r)):
                                    menu = (r.left, r.top, r.right - r.left, r.bottom - r.top)
                            if msg == WM_MOUSEMOVE:
                                now = time.monotonic()
                                dragging = bool(self._mk_flags(u) & 0x13)
                                if not dragging and now - last_move[0] < 0.03:
                                    return u.CallNextHookEx(None, code, wp, lp)
                                last_move[0] = now
                                self._push(("move", s.pt.x, s.pt.y, self._mk_flags(u), menu))
                            else:
                                self._push(("click", msg, s.pt.x, s.pt.y, self._mk_flags(u), menu))
            return u.CallNextHookEx(None, code, wp, lp)

        def kbd_proc(code, wp, lp):
            if code >= 0 and self.master_pid:
                s = ctypes.cast(lp, ctypes.POINTER(KBDLL)).contents
                msg = int(wp)
                if (not (s.flags & 0x10)  # LLKHF_INJECTED
                        and msg in (WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP)
                        and self._master_foreground(u)):
                    if s.vkCode == VK_PROCESSKEY:
                        pass  # IME composition: never forward
                    else:
                        self._push(("key", msg, int(s.vkCode), int(s.scanCode),
                                    bool(s.flags & 0x01)))  # LLKHF_EXTENDED
            return u.CallNextHookEx(None, code, wp, lp)

        mouse_cb, kbd_cb = HOOKPROC(mouse_proc), HOOKPROC(kbd_proc)
        hmod = kernel32.GetModuleHandleW(None)
        mouse_hook = u.SetWindowsHookExW(14, mouse_cb, hmod, 0)   # WH_MOUSE_LL
        kbd_hook = u.SetWindowsHookExW(13, kbd_cb, hmod, 0)       # WH_KEYBOARD_LL
        if not mouse_hook or not kbd_hook:
            self.error = "同步钩子安装失败"
        msg = wintypes.MSG()
        while not self._stop.is_set():
            r = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r <= 0:
                break
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
        if mouse_hook:
            u.UnhookWindowsHookEx(mouse_hook)
        if kbd_hook:
            u.UnhookWindowsHookEx(kbd_hook)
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

        def cb(hwnd, _lp):
            if self._pid_of(u, hwnd) != pid:
                return True
            cls = self._class_name(u, hwnd)
            if "Chrome_WidgetWin" not in cls:
                return True
            visible = bool(u.IsWindowVisible(hwnd))
            iconic = bool(u.IsIconic(hwnd))
            # normal (restored) size via placement
            class PLACEMENT(ctypes.Structure):
                _fields_ = [("length", ctypes.c_uint), ("flags", ctypes.c_uint),
                            ("showCmd", ctypes.c_uint), ("ptMin", wintypes.POINT),
                            ("ptMax", wintypes.POINT), ("rcNormal", wintypes.RECT)]
            pl = PLACEMENT()
            pl.length = ctypes.sizeof(PLACEMENT)
            w = h = 0
            if u.GetWindowPlacement(hwnd, ctypes.byref(pl)):
                w = pl.rcNormal.right - pl.rcNormal.left
                h = pl.rcNormal.bottom - pl.rcNormal.top
            if w <= 0 or h <= 0:
                r = wintypes.RECT()
                if u.GetWindowRect(hwnd, ctypes.byref(r)):
                    w, h = r.right - r.left, r.bottom - r.top
            exstyle = u.GetWindowLongW(hwnd, -20) & 0xFFFFFFFF  # GWL_EXSTYLE
            buf = ctypes.create_unicode_buffer(128)
            title_len = u.GetWindowTextW(hwnd, buf, 128)
            score = window_score(
                visible, iconic, bool(exstyle & 0x80), bool(u.GetWindow(hwnd, 4)),
                "Chrome_WidgetWin_1" in cls, w, h, title_len > 0)
            if score is not None and score > best[1]:
                best[0], best[1] = hwnd, score
            return True

        ENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_ssize_t)
        u.EnumWindows(ENUMPROC(cb), 0)
        return best[0]

    def _find_popup(self, u, pid: int, main_hwnd, prefer: tuple[int, int] | None):
        import ctypes
        from ctypes import wintypes
        found: list = []

        def cb(hwnd, _lp):
            if (self._pid_of(u, hwnd) == pid and hwnd != main_hwnd
                    and u.IsWindowVisible(hwnd)):
                cls = self._class_name(u, hwnd)
                if "Chrome_WidgetWin" in cls or cls == "#32768":
                    r = wintypes.RECT()
                    if u.GetWindowRect(hwnd, ctypes.byref(r)) \
                            and r.right - r.left > 50 and r.bottom - r.top > 30:
                        found.append((hwnd, (r.left, r.top, r.right - r.left, r.bottom - r.top)))
            return True

        ENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_ssize_t)
        u.EnumWindows(ENUMPROC(cb), 0)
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

    def _replay_menu_click(self, pid: int, rel_x: int, rel_y: int, menu_w: int, menu_h: int) -> None:
        def work() -> None:
            u, _, _ = self._user32()
            for _ in range(40):
                if self._stop.is_set():
                    return
                main = self._find_window(u, pid)
                hit = self._find_popup(u, pid, main, (menu_w, menu_h))
                if hit:
                    menu, (_l, _t, w, h) = hit
                    x = scale_coord(rel_x, menu_w, w)
                    y = scale_coord(rel_y, menu_h, h)
                    lp = pack_xy(x, y)
                    u.PostMessageW(menu, WM_MOUSEMOVE, 0, lp)
                    u.PostMessageW(menu, WM_LBUTTONDOWN, 1, lp)
                    time.sleep(0.07)
                    u.PostMessageW(menu, WM_LBUTTONUP, 0, lp)
                    return
                time.sleep(0.025)
        threading.Thread(target=work, daemon=True, name="envbox-sync-menu").start()

    # -- replay --
    def _replay_loop(self) -> None:
        u, _, _ = self._user32()
        shift = ctrl = False
        caps = bool(u.GetKeyState(0x14) & 1)
        keys_down: set[int] = set()
        master_hwnd = None
        follower_hwnds: dict[int, Any] = {}
        refreshed = 0.0
        while not self._stop.is_set():
            try:
                ev = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            now = time.monotonic()
            if now - refreshed > 0.5 or master_hwnd is None:
                refreshed = now
                master_hwnd = self._find_window(u, self.master_pid)
                self._master_hwnd = master_hwnd or 0
                follower_hwnds = {p: self._find_window(u, p) for p in self.follower_pids}
            if not master_hwnd:
                continue
            slaves = [(p, h) for p, h in follower_hwnds.items() if h]
            if not slaves:
                continue
            msize = self._client_size(u, master_hwnd)
            if not msize:
                continue
            mw, mh = msize
            kind = ev[0]
            try:
                if kind in ("click", "move"):
                    if kind == "click":
                        _, msg, x, y, mk, menu = ev
                    else:
                        _, x, y, mk, menu = ev
                        msg = WM_MOUSEMOVE
                    if menu is not None:
                        ml, mt, menu_w, menu_h = menu
                        if msg == WM_LBUTTONDOWN:
                            for pid, _h in slaves:
                                self._replay_menu_click(pid, x - ml, y - mt, menu_w, menu_h)
                        elif msg == WM_MOUSEMOVE:
                            # hover: highlight item / expand submenu in follower menu
                            for pid, h in slaves:
                                hit = self._find_popup(u, pid, h, (menu_w, menu_h))
                                if hit:
                                    pop, (_l, _t, w, hh) = hit
                                    u.PostMessageW(pop, WM_MOUSEMOVE, mk, pack_xy(
                                        scale_coord(x - ml, menu_w, w),
                                        scale_coord(y - mt, menu_h, hh)))
                        continue
                    cpt = self._screen_to_client(u, master_hwnd, x, y)
                    if cpt is None:
                        continue
                    for _pid, slave in slaves:
                        ssize = self._client_size(u, slave)
                        if not ssize:
                            continue
                        sx = scale_coord(cpt[0], mw, ssize[0])
                        sy = scale_coord(cpt[1], mh, ssize[1])
                        u.PostMessageW(slave, msg, mk, pack_xy(sx, sy))
                        if msg == WM_RBUTTONUP:
                            # posted RBUTTON alone does not open Chrome's
                            # context menu; WM_CONTEXTMENU (screen coords) does
                            spx, spy = self._client_to_screen(u, slave, sx, sy)
                            u.PostMessageW(slave, WM_CONTEXTMENU, slave, pack_xy(spx, spy))
                elif kind == "wheel":
                    _, msg, delta, x, y, mk = ev
                    cpt = self._screen_to_client(u, master_hwnd, x, y)
                    if cpt is None or not (0 <= cpt[0] < mw and 0 <= cpt[1] < mh):
                        continue
                    for _pid, slave in slaves:
                        ssize = self._client_size(u, slave)
                        if not ssize:
                            continue
                        spx, spy = self._client_to_screen(
                            u, slave,
                            scale_coord(cpt[0], mw, ssize[0]),
                            scale_coord(cpt[1], mh, ssize[1]))
                        u.PostMessageW(slave, msg, wheel_wparam(delta, mk), pack_xy(spx, spy))
                elif kind == "key":
                    _, msg, vk, scan, extended = ev
                    down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    if vk in (0x10, 0xA0, 0xA1):
                        shift = down
                    elif vk in (0x11, 0xA2, 0xA3):
                        ctrl = down
                    elif vk == 0x14 and down and vk not in keys_down:
                        caps = not caps
                    if down:
                        keys_down.add(vk)
                    else:
                        keys_down.discard(vk)
                    for _pid, slave in slaves:
                        u.PostMessageW(slave, msg, vk, key_lparam(scan, extended, down))
                        if down and not ctrl:
                            ch = char_for(vk, shift, caps)
                            if ch:
                                raw = ch.encode("utf-16-le")
                                for i in range(0, len(raw), 2):
                                    unit = int.from_bytes(raw[i:i + 2], "little")
                                    u.PostMessageW(slave, WM_CHAR, unit, 1)
                self.replicated += 1
            except Exception as exc:  # noqa: BLE001
                self.error = str(exc)


engine = Win32SyncEngine()
