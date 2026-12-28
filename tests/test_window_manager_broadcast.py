"""Broadcast actions, hotkey handling and Win32-hook-failure fallback."""

from pathlib import Path
import sys
from typing import Any

import pytest

from moltskin.services.core import cdp, social_accounts, win32_sync, window_manager


@pytest.fixture(autouse=True)
def _reset_remembered():
    window_manager.synchronizer._remembered.clear()
    yield
    window_manager.synchronizer._remembered.clear()
    window_manager.synchronizer.stop()


@pytest.fixture()
def targets(tmp_path: Path) -> list[tuple[str, Path]]:
    return [("pf_1", tmp_path / "pf_1"), ("pf_2", tmp_path / "pf_2")]


@pytest.fixture()
def typed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def fake_paste(pdir: str, text: str, **_kw: Any) -> dict[str, Any]:
        calls.append((Path(pdir).name, text))
        return {"typed": True, "length": len(text)}

    monkeypatch.setattr(social_accounts, "paste_as_human_typing", fake_paste)
    return calls


def _pages(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, list[dict[str, Any]]]):
    monkeypatch.setattr(cdp, "list_pages", lambda pdir: list(mapping[Path(pdir).name]))


def test_clear_text_focused_and_selector(targets, monkeypatch):
    keys: list[str] = []
    monkeypatch.setattr(cdp, "press_key",
                        lambda pdir, key, **kw: keys.append(key) or {})
    res = window_manager.broadcast_action(targets[:1], action="clear_text")
    assert res == [{"profile_id": "pf_1", "ok": True, "cleared": True}]
    assert keys == ["Control+A", "Backspace"]

    fills: list[tuple] = []
    monkeypatch.setattr(cdp, "fill",
                        lambda pdir, sel, val, **kw: fills.append((sel, val)) or {})
    res = window_manager.broadcast_action(targets[:1], action="clear_text", selector="#in")
    assert res[0]["ok"] and fills == [("#in", "")]


def test_paste_clipboard_and_failure_reason(targets, typed, monkeypatch):
    monkeypatch.setattr(win32_sync, "read_clipboard_text", lambda: "clip text")
    res = window_manager.broadcast_action(targets, action="paste_clipboard")
    assert all(r["ok"] for r in res)
    assert sorted(typed) == [("pf_1", "clip text"), ("pf_2", "clip text")]

    def boom() -> str:
        raise RuntimeError("本机剪贴板里没有文本（请先复制一段文字）")
    monkeypatch.setattr(win32_sync, "read_clipboard_text", boom)
    res = window_manager.broadcast_action(targets, action="paste_clipboard")
    assert all(not r["ok"] and "剪贴板" in r["error"] for r in res)


def test_random_number_in_range(targets, typed):
    res = window_manager.broadcast_action(
        targets, action="random_number", number_min=42, number_max=42)
    assert [r["preview"] for r in res] == ["42", "42"]
    res = window_manager.broadcast_action(
        targets, action="random_number", number_min=10, number_max=12)
    assert all(10 <= int(r["preview"]) <= 12 for r in res)


def test_text_modes(targets, typed):
    lines = ["a", "b", "c"]
    res = window_manager.broadcast_action(
        targets, action="paste_same", texts_per_window=lines,
        text_mode="designated", designated_index=1)
    assert [r["preview"] for r in res] == ["b", "b"]
    res = window_manager.broadcast_action(
        targets, action="paste_same", texts_per_window=lines, text_mode="sequential")
    assert [r["preview"] for r in res] == ["a", "b"]
    res = window_manager.broadcast_action(
        targets, action="paste_unique", texts_per_window=lines, text_mode="random")
    assert all(r["preview"] in lines for r in res)
    # designated without an index falls back to per-window sequential
    res = window_manager.broadcast_action(
        targets, action="paste_same", texts_per_window=lines, text_mode="designated")
    assert [r["preview"] for r in res] == ["a", "b"]


def test_open_urls_first_in_current(targets, monkeypatch):
    nav: list[tuple] = []
    new: list[tuple] = []
    _pages(monkeypatch, {"pf_1": [{"target_id": "cur", "url": "https://old.com"}],
                         "pf_2": [{"target_id": "cur", "url": "https://old.com"}]})
    monkeypatch.setattr(window_manager, "_current_page_id", lambda pdir, pages: "cur")
    monkeypatch.setattr(cdp, "navigate",
                        lambda pdir, url, **kw: nav.append((url, kw.get("target_id"))) or {"url": url})
    monkeypatch.setattr(cdp, "new_page",
                        lambda pdir, url, background=False: new.append((url, background)) or {})
    res = window_manager.broadcast_action(
        targets[:1], action="open_urls",
        urls="a.com\nhttps://b.com\nc.com", first_in_current=True)
    assert res[0]["ok"] and res[0]["count"] == 3
    assert nav == [("https://a.com", "cur")]
    assert new == [("https://b.com", True), ("https://c.com", True)]

    nav.clear(); new.clear()
    res = window_manager.broadcast_action(
        targets[:1], action="open_urls", urls=["a.com", "b.com"])
    assert res[0]["count"] == 2 and not nav
    assert new == [("https://a.com", False), ("https://b.com", True)]


def test_unify_tabs_opens_missing_keeps_extra(targets, monkeypatch):
    _pages(monkeypatch, {
        "pf_1": [{"target_id": "s1", "url": "https://a.com"},
                 {"target_id": "s2", "url": "https://b.com"},
                 {"target_id": "s3", "url": "about:blank"}],
        "pf_2": [{"target_id": "t1", "url": "https://a.com"},
                 {"target_id": "t2", "url": "https://extra.com"},
                 {"target_id": "t3", "url": "about:blank"}],
    })
    nav: list[tuple] = []
    new: list[str] = []
    monkeypatch.setattr(cdp, "navigate",
                        lambda pdir, url, **kw: nav.append((url, kw.get("target_id"))) or {"url": url})
    monkeypatch.setattr(cdp, "new_page",
                        lambda pdir, url, background=False: new.append(url) or {})
    res = window_manager.broadcast_action(
        targets, action="unify_tabs", source_profile_id="pf_1")
    assert res[0]["source"] is True
    assert res[1]["ok"] and res[1]["opened"] == ["https://b.com"]
    # missing tab reuses the blank tab; extra tab is kept (not closed)
    assert nav == [("https://b.com", "t3")] and new == []

    res = window_manager.broadcast_action(targets, action="unify_tabs")
    assert all(not r["ok"] and "source_profile_id" in r["error"] for r in res)


def test_close_tab_actions(targets, monkeypatch):
    pages = [{"target_id": "cur", "url": "https://a.com"},
             {"target_id": "x", "url": "https://b.com"},
             {"target_id": "blank", "url": "about:blank"}]
    _pages(monkeypatch, {"pf_1": pages, "pf_2": pages})
    monkeypatch.setattr(window_manager, "_current_page_id", lambda pdir, p: "cur")
    closed: list[str] = []
    monkeypatch.setattr(cdp, "close_page",
                        lambda pdir, tid: closed.append(tid) or {"closed": True})

    res = window_manager.broadcast_action(targets[:1], action="close_other_tabs")
    assert res[0]["closed"] == 2 and res[0]["kept_target_id"] == "cur"
    assert closed == ["x", "blank"]

    closed.clear()
    res = window_manager.broadcast_action(targets[:1], action="close_current_tab")
    assert closed == ["cur"] and res[0]["kept_window"] is False

    closed.clear()
    res = window_manager.broadcast_action(targets[:1], action="close_blank_tabs")
    assert closed == ["blank"]


def test_close_current_last_tab_keeps_window(targets, monkeypatch):
    _pages(monkeypatch, {"pf_1": [{"target_id": "only", "url": "https://a.com"}],
                         "pf_2": []})
    monkeypatch.setattr(window_manager, "_current_page_id", lambda pdir, p: "only")
    events: list[str] = []
    monkeypatch.setattr(cdp, "new_page",
                        lambda pdir, url, background=False: events.append(f"new:{url}") or {})
    monkeypatch.setattr(cdp, "close_page",
                        lambda pdir, tid: events.append(f"close:{tid}") or {})
    res = window_manager.broadcast_action(targets[:1], action="close_current_tab")
    assert res[0]["kept_window"] is True
    assert events == ["new:about:blank", "close:only"]


def test_close_blank_tabs_keeps_one_when_all_blank(targets, monkeypatch):
    pages = [{"target_id": f"b{i}", "url": "about:blank"} for i in range(3)]
    _pages(monkeypatch, {"pf_1": pages, "pf_2": pages})
    closed: list[str] = []
    monkeypatch.setattr(cdp, "close_page", lambda pdir, tid: closed.append(tid) or {})
    res = window_manager.broadcast_action(targets[:1], action="close_blank_tabs")
    assert res[0]["closed"] == 2 and closed == ["b1", "b2"]


def test_broadcast_remembers_config_for_hotkeys(targets, typed):
    window_manager.broadcast_action(
        targets, action="paste_same", text="hello",
        number_min=1, number_max=9, delay_input=True)
    remembered = window_manager.synchronizer.status()["remembered"]
    assert remembered["has_text"] is True
    assert remembered["number_min"] == 1 and remembered["number_max"] == 9
    assert remembered["delay_input"] is True


def test_hotkey_actions_use_remembered_config(targets, monkeypatch):
    manager = window_manager.SynchronizerManager()
    calls: list[tuple] = []
    monkeypatch.setattr(manager, "start",
                        lambda *a, **kw: calls.append(("start", a, kw)) or {})
    monkeypatch.setattr(manager, "stop", lambda: calls.append(("stop",)) or {})
    manager.remember(master_id="pf_1", follower_ids=["pf_2"],
                     dir_resolver=lambda pid: Path(pid),
                     text="same", number_min=3, number_max=4,
                     broadcast_targets=targets)
    manager.handle_hotkey("toggle_sync")  # inactive -> start remembered
    assert calls[-1][0] == "start" and calls[-1][1][:2] == ("pf_1", ["pf_2"])
    manager._active = True
    manager.handle_hotkey("toggle_sync")  # active -> stop
    assert calls[-1] == ("stop",)
    manager.handle_hotkey("restart_sync")
    assert calls[-1][0] == "start"

    broadcasts: list[dict] = []
    monkeypatch.setattr(window_manager, "broadcast_action",
                        lambda t, **kw: broadcasts.append(kw) or [])
    manager.handle_hotkey("random_number")
    assert broadcasts[-1]["action"] == "random_number"
    assert broadcasts[-1]["number_min"] == 3
    manager.handle_hotkey("paste_same")
    assert broadcasts[-1]["action"] == "paste_same"
    assert broadcasts[-1]["text"] == "same"

    arranged: list[tuple] = []
    monkeypatch.setattr(window_manager, "arrange_browser_windows",
                        lambda t, **kw: arranged.append((t, kw)) or [])
    manager.remember(arrange_targets=targets, arrange_opts={"layout": "grid"})
    manager.handle_hotkey("arrange")
    assert arranged and arranged[-1][1] == {"layout": "grid"}
    assert manager._hotkey_error is None


def test_hotkey_without_config_records_error():
    manager = window_manager.SynchronizerManager()
    manager.handle_hotkey("toggle_sync")
    assert manager._hotkey_error and "尚无同步配置" in manager._hotkey_error


def test_start_hook_failure_falls_back_to_cdp_with_reason(monkeypatch, tmp_path):
    manager = window_manager.SynchronizerManager()
    monkeypatch.setattr(manager, "_loop", lambda: None)
    monkeypatch.setattr(manager, "ensure_hotkeys", lambda: {})
    monkeypatch.setattr(window_manager, "_read_profile_pid", lambda pdir: 4242)
    monkeypatch.setattr(sys, "platform", "win32")

    def fake_engine_start(master_pid, follower_pids, **kw):
        win32_sync.engine.error = (
            "鼠标钩子 SetWindowsHookExW(WH_MOUSE_LL) 失败 GetLastError=5，已回退 CDP 同步")
        win32_sync.engine.hook_ok = False
        return False

    monkeypatch.setattr(win32_sync.engine, "start", fake_engine_start)
    monkeypatch.setattr(win32_sync.engine, "stop", lambda: None)
    status = manager.start("pf_1", ["pf_2"], lambda pid: tmp_path / pid,
                           sync_mode="full", delay_click=True, text="hi", number_min=1, number_max=2)
    assert status["active"] is True  # CDP synchronizer still runs
    assert status["win32_sync"] is False
    assert status["win32"]["hook_ok"] is False
    assert "GetLastError=5" in status["last_error"]
    assert "回退 CDP" in status["last_error"]
    assert status["remembered"]["master_profile_id"] == "pf_1"
    assert status["delay_click"] is True
    manager.stop()


def test_router_broadcast_passthrough(targets, monkeypatch):
    from moltskin.services.routers import social_suite

    captured: dict[str, Any] = {}
    monkeypatch.setattr(social_suite, "_collect_running_targets",
                        lambda ids=None: targets)
    monkeypatch.setattr(social_suite, "_resolve_running_dir_if_alive",
                        lambda pid: Path(pid))
    monkeypatch.setattr(social_suite.db, "log", lambda *a, **kw: None)

    def fake_broadcast(t, **kw):
        captured.update(kw)
        return [{"profile_id": "pf_1", "ok": True}]

    monkeypatch.setattr(window_manager, "broadcast_action", fake_broadcast)
    out = social_suite.synchronizer_broadcast({
        "profile_ids": ["pf_1"], "action": "open_urls",
        "urls": "a.com\nb.com", "first_in_current": True,
        "number_min": 1, "number_max": 9, "delay_click": True,
        "delay_input": 200, "source_profile_id": "pf_9",
        "text_mode": "designated", "designated_index": 2, "text": "hi",
    })
    assert out["data"]["ok"] == 1
    assert captured["urls"] == "a.com\nb.com"
    assert captured["first_in_current"] is True
    assert captured["number_min"] == 1 and captured["number_max"] == 9
    assert captured["delay_click"] is True and captured["delay_input"] == 200
    assert captured["source_profile_id"] == "pf_9"
    assert captured["source_target"] == ("pf_9", Path("pf_9"))
    assert captured["text_mode"] == "designated"
    assert captured["designated_index"] == 2


def test_router_start_passthrough(monkeypatch):
    from moltskin.services.routers import social_suite

    captured: dict[str, Any] = {}
    monkeypatch.setattr(social_suite, "_resolve_running_dir_if_alive",
                        lambda pid: Path(pid))
    monkeypatch.setattr(social_suite.db, "log", lambda *a, **kw: None)

    def fake_start(master_id, follower_ids, resolver, **kw):
        captured.update(kw)
        return {"active": True}

    monkeypatch.setattr(window_manager.synchronizer, "start", fake_start)
    out = social_suite.synchronizer_start({
        "master_profile_id": "pf_1", "follower_profile_ids": ["pf_2"],
        "delay_click": True, "delay_input": 150, "text": "hi",
        "number_min": 5, "number_max": 6,
    })
    assert out["data"]["active"] is True
    assert captured["delay_click"] is True and captured["delay_input"] == 150
    assert captured["text"] == "hi"
    assert captured["number_min"] == 5 and captured["number_max"] == 6
