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


# --- v1.0.27 menu/page sync redo ---

from moltskin.services.core.win32_sync import (
    WS_CHILD, WS_POPUP, cached_menu_rect, classify_client_point,
    is_menu_window, page_relative, point_in_rect,
)
from moltskin.services.core.window_manager import (
    cdp_mouse_params, filter_sync_batch, pick_active_page,
)


def test_is_menu_window_style_and_ownership():
    # Profile bubble may share the _1 class suffix: owned/popup counts.
    assert is_menu_window("Chrome_WidgetWin_1", WS_POPUP, True, False)
    assert is_menu_window("Chrome_WidgetWin_2", WS_POPUP, False, False)
    assert is_menu_window("#32768", WS_POPUP, False, False)
    # Second browser window: overlapped, unowned -> not a menu.
    assert not is_menu_window("Chrome_WidgetWin_1", 0x00CF0000, False, False)
    assert not is_menu_window("Chrome_WidgetWin_1", WS_POPUP, True, True)
    assert not is_menu_window("Chrome_WidgetWin_2", WS_CHILD, True, False)
    assert not is_menu_window("Notepad", WS_POPUP, True, False)


def test_cached_menu_rect_after_menu_closed():
    cache = ((100, 50, 300, 400), 10.0)
    assert point_in_rect(150, 100, cache[0])
    assert not point_in_rect(50, 100, cache[0])
    # Click captured 0.3s after menu last seen, inside rect -> menu click.
    assert cached_menu_rect(cache, 150, 100, 10.3) == cache[0]
    # Stale cache or outside point -> not a menu click.
    assert cached_menu_rect(cache, 150, 100, 12.0) is None
    assert cached_menu_rect(cache, 500, 100, 10.3) is None
    assert cached_menu_rect(None, 150, 100, 10.3) is None


def test_classify_and_page_relative():
    assert classify_client_point(60, 112) == "chrome_ui"   # toolbar/bookmarks
    assert classify_client_point(200, 112) == "page"
    assert classify_client_point(200, 0) == "chrome_ui"    # offset unknown
    rx, ry = page_relative(500, 312, 1000, 912, 112)
    assert rx == 0.5 and ry == 0.25
    assert page_relative(-5, 50, 1000, 912, 112) == (0.0, 0.0)


def test_filter_sync_batch_win32_active_only_ime_fill():
    # v1.0.30: hook delivers page click/wheel/right-click direct via CDP
    # (JS capture cannot install on NTP and would double-fire); only
    # committed IME text still comes from capture.
    events = [{"type": "click"}, {"type": "wheel", "delta_y": 100},
              {"type": "contextmenu"}, {"type": "move"},
              {"type": "fill", "value": "x"}, {"type": "key", "key": "Enter"}]
    batch = filter_sync_batch(events, win32_active=True)
    assert [e["type"] for e in batch] == ["fill"]


def test_filter_sync_batch_fallback_coalesces_and_drops_move():
    events = [{"type": "move"}, {"type": "wheel", "delta_y": 100},
              {"type": "wheel", "delta_y": 50}, {"type": "click"},
              {"type": "scroll_to", "y": 10}, {"type": "scroll_to", "y": 99}]
    batch = filter_sync_batch(events, win32_active=False)
    assert [e["type"] for e in batch] == ["wheel", "click", "scroll_to"]
    assert batch[0]["delta_y"] == 150
    assert batch[2]["y"] == 99
    assert filter_sync_batch(events, win32_active=False,
                             sync_clicks=False, sync_scroll=False) == []


def test_pick_active_page_includes_ntp_excludes_workbench():
    pages = [
        {"target_id": "wb", "url": "http://127.0.0.1:8765/workbench/x"},
        {"target_id": "ntp", "url": "chrome://newtab/"},
        {"target_id": "web", "url": "https://example.com/"},
    ]
    assert pick_active_page(pages, {"ntp"})["target_id"] == "ntp"
    assert pick_active_page(pages)["target_id"] == "ntp"
    assert pick_active_page(pages[:1]) is None
    assert pick_active_page([]) is None


def test_cdp_mouse_params_click_wheel_drag():
    p = cdp_mouse_params({"type": "mousePressed", "rx": 0.5, "ry": 0.25,
                          "button": "left", "mk": 4}, 1000, 800)
    assert (p["x"], p["y"], p["button"], p["buttons"], p["clickCount"]) == \
        (500.0, 200.0, "left", 1, 1)
    assert p["modifiers"] == 8  # Shift
    w = cdp_mouse_params({"type": "mouseWheel", "rx": 0.5, "ry": 0.5,
                          "delta_y": 120}, 1000, 800)
    assert w["deltaY"] == 120.0 and "button" not in w
    r = cdp_mouse_params({"type": "mouseReleased", "rx": 0, "ry": 0,
                          "button": "right"}, 1000, 800)
    assert r["buttons"] == 0 and r["clickCount"] == 1


def test_original_sync_mode_default_no_win32(monkeypatch, tmp_path):
    from moltskin.services.core import window_manager as wm
    stopped = []
    monkeypatch.setattr(wm.win32_sync.engine, "stop", lambda: stopped.append(1))
    monkeypatch.setattr(wm.win32_sync.engine, "start",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("win32 must not start")))
    mgr = wm.SynchronizerManager()
    monkeypatch.setattr(mgr, "ensure_hotkeys", lambda: {})
    st = mgr.start("m", ["f"], lambda pid: tmp_path, sync_mode="original",
                   sync_clicks=False, sync_keyboard=False)
    assert st["sync_mode"] == "original"
    assert "原版同步" in st["sync_mode_label"]
    # 同步项不可选：传 false 也强制全同步
    assert st["sync_clicks"] and st["sync_keyboard"] and st["sync_scroll"]
    assert stopped
    mgr.stop()
    # contextmenu passes filter in original (win32 inactive) mode
    ev = [{"type": "contextmenu", "rx": 0.5, "ry": 0.5},
          {"type": "key", "key": "ArrowDown"}]
    assert filter_sync_batch(ev, win32_active=False) == ev


def test_cdp_key_params_fkeys_and_edit_commands():
    from moltskin.services.core.window_manager import cdp_key_params
    f12 = cdp_key_params({"vk": 0x7B, "down": True})
    assert f12["key"] == "F12" and f12["windowsVirtualKeyCode"] == 0x7B
    assert f12["type"] == "rawKeyDown"
    paste = cdp_key_params({"vk": 0x56, "down": True, "ctrl": True})
    assert paste["commands"] == ["paste"] and paste["modifiers"] == 2
    copy = cdp_key_params({"vk": 0x43, "down": True, "ctrl": True})
    assert copy["commands"] == ["copy"]
    a = cdp_key_params({"vk": 0x41, "down": True})
    assert a["type"] == "keyDown" and a["text"] == "a" and a["code"] == "KeyA"
    up = cdp_key_params({"vk": 0x41, "down": False})
    assert up["type"] == "keyUp" and "text" not in up


def test_sync_opt_checkboxes_removed():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    html = (root / "web/partials/modals-core.html").read_text(encoding="utf-8")
    js = (root / "web/js/social-suite.js").read_text(encoding="utf-8")
    assert "syncOpt" not in html and "syncOpt" not in js
    assert "网址跳转</label>" not in html
