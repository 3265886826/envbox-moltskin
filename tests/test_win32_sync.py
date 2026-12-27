"""Whole-window sync helpers (pure logic, runs on any platform)."""

from moltskin.services.core.win32_sync import (
    char_for, key_lparam, pack_xy, scale_coord, wheel_wparam, window_score,
)


def test_scale_coord():
    assert scale_coord(500, 1000, 500) == 250
    assert scale_coord(10, 0, 500) == 10
    assert scale_coord(0, 1000, 500) == 0


def test_pack_xy_negative():
    assert pack_xy(3, 4) == (4 << 16) | 3
    assert pack_xy(-1, -2) == 0xFFFEFFFF


def test_wheel_wparam_signed_delta():
    assert wheel_wparam(120, 0) == 120 << 16
    assert wheel_wparam(-120, 8) == (0xFF88 << 16) | 8


def test_key_lparam():
    assert key_lparam(0x1C, False, True) == 1 | (0x1C << 16)
    lp = key_lparam(0x1C, True, False)
    assert lp & (1 << 24) and lp & (1 << 30) and lp & (1 << 31)


def test_char_for():
    assert char_for(0x41, False, False) == "a"
    assert char_for(0x41, True, False) == "A"
    assert char_for(0x41, True, True) == "a"
    assert char_for(0x31, True, False) == "!"
    assert char_for(0x0D, False, False) == "\r"
    assert char_for(0x70, False, False) is None  # F1


def test_window_score_minimized_matches():
    assert window_score(False, True, False, False, True, 900, 700, True) is not None
    assert window_score(True, False, True, False, True, 900, 700, True) is None
    assert window_score(True, False, False, True, True, 900, 700, True) is None
    assert window_score(True, False, False, False, True, 100, 700, True) is None
    visible = window_score(True, False, False, False, True, 900, 700, True)
    iconic = window_score(False, True, False, False, True, 900, 700, True)
    assert visible > iconic


# --- v1.0.23 regression: ctypes signatures / hook failure / helpers ---

import ctypes
import sys
from types import SimpleNamespace

import pytest

from moltskin.services.core import win32_sync
from moltskin.services.core.win32_sync import (
    HOTKEY_DEFS, Win32SyncEngine, _configure_dlls, choose_text, delay_seconds,
    is_blank_url, is_popup_class, missing_urls, mk_for_msg, normalize_url,
    parse_urls, random_number_text,
    WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_XBUTTONDOWN,
)


class _FakeFn:
    argtypes = None
    restype = None


class _FakeDll:
    def __getattr__(self, name):
        fn = _FakeFn()
        setattr(self, name, fn)
        return fn


def test_all_win32_functions_get_pointer_sized_signatures():
    user32, kernel32 = _FakeDll(), _FakeDll()
    _configure_dlls(user32, kernel32)
    # The v1.0.23 bug: GetModuleHandleW truncated to c_int.
    assert kernel32.GetModuleHandleW.restype is ctypes.c_void_p
    assert kernel32.GetModuleHandleW.argtypes == [ctypes.c_wchar_p]
    assert kernel32.GlobalLock.restype is ctypes.c_void_p
    assert user32.SetWindowsHookExW.restype is ctypes.c_void_p
    assert user32.SetWindowsHookExW.argtypes[2] is ctypes.c_void_p  # hMod
    assert user32.GetForegroundWindow.restype is ctypes.c_void_p
    assert user32.WindowFromPoint.restype is ctypes.c_void_p
    assert user32.GetAncestor.restype is ctypes.c_void_p
    assert user32.PostMessageW.argtypes[0] is ctypes.c_void_p  # HWND
    assert user32.RegisterHotKey.argtypes == [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
    assert user32.RegisterHotKey.restype is ctypes.c_bool
    assert user32.GetWindowLongPtrW.restype is ctypes.c_ssize_t
    for dll in (user32, kernel32):
        for fn in vars(dll).values():
            assert fn.argtypes is not None and fn.restype is not None


@pytest.mark.skipif(sys.platform == "win32", reason="non-Windows failure path")
def test_engine_start_failure_is_not_active_and_reports_error():
    engine = Win32SyncEngine()
    assert engine.start(111, [222]) is False
    assert engine.active is False
    assert engine.hook_ok is False
    status = engine.status()
    assert status["hook_ok"] is False
    assert status["error"]
    assert status["master_hwnd_found"] is False
    assert status["follower_hwnds_found"] == 0
    assert status["replicated"] == 0


def test_mk_for_msg_forces_button_bits_and_xbutton():
    assert mk_for_msg(WM_LBUTTONDOWN, 0) & 0x0001
    assert not (mk_for_msg(WM_LBUTTONUP, 0x0001) & 0x0001)
    assert mk_for_msg(WM_RBUTTONDOWN, 0) & 0x0002
    assert mk_for_msg(WM_XBUTTONDOWN, 0, xbutton=2) == (2 << 16) | 0x0040


def test_is_popup_class():
    assert is_popup_class("#32768")
    assert is_popup_class("Chrome_WidgetWin_2")
    assert not is_popup_class("Chrome_WidgetWin_1")
    assert not is_popup_class("")


class _MidRng:
    @staticmethod
    def uniform(a, b):
        return (a + b) / 2

    @staticmethod
    def choice(seq):
        return seq[-1]

    @staticmethod
    def randint(a, b):
        return a


def test_delay_seconds_shapes():
    assert delay_seconds(False) == 0.0
    assert delay_seconds(None) == 0.0
    assert delay_seconds(0) == 0.0
    assert 0.03 <= delay_seconds(True, kind="click", rng=_MidRng) <= 0.18
    assert 0.02 <= delay_seconds(True, kind="input", rng=_MidRng) <= 0.12
    assert delay_seconds(200, rng=_MidRng) == pytest.approx(0.2)  # ms
    assert delay_seconds(0.5, rng=_MidRng) == pytest.approx(0.5)  # seconds
    assert delay_seconds(999999, rng=_MidRng) <= 2.0  # capped


def test_choose_text_modes():
    lines = ["a", "b", "c"]
    assert choose_text(lines, mode="sequential", index=1) == "b"
    assert choose_text(lines, mode="sequential", index=3) == "a"
    assert choose_text(lines, mode="random", rng=_MidRng) == "c"
    # designated_index: 0-based, same line for every window
    assert choose_text(lines, mode="designated", index=0, designated_index=1) == "b"
    assert choose_text(lines, mode="designated", index=2, designated_index=1) == "b"
    # designated without index: per-window sequential
    assert choose_text(lines, mode="designated", index=2) == "c"
    assert choose_text([], mode="random") == ""


def test_random_number_and_url_helpers():
    assert random_number_text(5, 5) == "5"
    assert random_number_text(9, 3, rng=_MidRng) == "3"  # swapped bounds
    assert normalize_url("example.com/x") == "https://example.com/x"
    assert normalize_url("http://a.com") == "http://a.com"
    assert normalize_url("localhost:8080") == "http://localhost:8080"
    assert parse_urls("a.com\n\nhttps://b.com") == ["https://a.com", "https://b.com"]
    assert parse_urls(["a.com", "b.com\nc.com"]) == [
        "https://a.com", "https://b.com", "https://c.com"]
    assert parse_urls(None, "x.com") == ["https://x.com"]
    assert is_blank_url("about:blank") and is_blank_url("chrome://newtab/")
    assert not is_blank_url("https://a.com")
    assert missing_urls(["a", "b", "b"], ["b", "c"]) == ["a", "b"]


def test_hotkey_defs_are_ads_power_bindings():
    combos = {d["combo"]: d["name"] for d in HOTKEY_DEFS}
    assert combos == {
        "Ctrl+Alt+S": "toggle_sync", "Ctrl+Alt+R": "restart_sync",
        "Ctrl+Alt+Z": "arrange", "Ctrl+Alt+F": "random_number",
        "Ctrl+Alt+G": "paste_same",
    }
    assert len({d["id"] for d in HOTKEY_DEFS}) == len(HOTKEY_DEFS)


@pytest.mark.skipif(sys.platform == "win32", reason="non-Windows failure path")
def test_hotkey_manager_failure_is_recorded_not_raised():
    manager = win32_sync.HotkeyManager()
    status = manager.start(lambda name: None)
    assert status["supported"] is False
    assert status["running"] is False
    assert manager.last_error
    # Dispatch still routes to the handler (in a thread) without raising.
    seen = []
    manager._handler = seen.append
    manager._dispatch("toggle_sync")
    for _ in range(50):
        if seen:
            break
        import time
        time.sleep(0.01)
    assert seen == ["toggle_sync"]
    assert manager.last_action == "toggle_sync"


@pytest.mark.skipif(sys.platform == "win32", reason="non-Windows failure path")
def test_clipboard_read_failure_has_reason():
    with pytest.raises(RuntimeError, match="Windows"):
        win32_sync.read_clipboard_text()


def test_push_click_evicts_move_when_queue_full():
    engine = win32_sync.Win32SyncEngine()
    engine._queue = __import__("queue").Queue(maxsize=3)
    for i in range(3):
        engine._push(("move", i, i, 0, None))
    engine._push(("click", win32_sync.WM_LBUTTONDOWN, 10, 10, 0, None, 0))
    items = list(engine._queue.queue)
    assert items[-1][0] == "click"
    assert [it[1] for it in items[:2]] == [1, 2]  # oldest move evicted
    engine._push(("move", 99, 99, 0, None))  # move dropped when full
    assert list(engine._queue.queue) == items
