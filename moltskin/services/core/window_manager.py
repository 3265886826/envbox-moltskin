"""Multi-window screen arrangement and Master->Followers real-time Synchronizer."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from . import cdp, config, social_accounts, win32_sync


def compute_window_bounds(
    count: int,
    *,
    layout: str = "grid",
    screen_x: int = 0,
    screen_y: int = 28,
    screen_width: int = 1728,
    screen_height: int = 1040,
    gap: int = 8,
    columns: int = 0,
) -> list[dict[str, int]]:
    """Compute `(left, top, width, height)` rectangles for `count` browser windows."""
    n = max(1, int(count))
    sx, sy = int(screen_x), int(screen_y)
    sw = max(640, int(screen_width))
    sh = max(480, int(screen_height))
    g = max(0, min(40, int(gap)))
    mode = (layout or "grid").strip().lower()

    if mode == "unify":
        # Same size for every window (grid cell), cascaded so title bars
        # stay visible; measured-equal by construction.
        cols = max(1, min(math.ceil(math.sqrt(n)), n))
        rows = math.ceil(n / cols)
        win_w = max(360, (sw - g * (cols + 1)) // cols)
        win_h = max(300, (sh - g * (rows + 1)) // rows)
        return [
            {"left": sx + g + (idx % cols) * (win_w + g),
             "top": sy + g + (idx // cols) * (win_h + g),
             "width": win_w, "height": win_h}
            for idx in range(n)
        ]

    if mode == "cascade":
        win_w = max(520, min(1280, int(sw * 0.68)))
        win_h = max(420, min(860, int(sh * 0.74)))
        step_x = 38
        step_y = 32
        rects = []
        for idx in range(n):
            ox = (idx * step_x) % max(40, sw - win_w)
            oy = (idx * step_y) % max(40, sh - win_h)
            rects.append({"left": sx + ox, "top": sy + oy, "width": win_w, "height": win_h})
        return rects

    if mode == "horizontal":
        cols = n
        rows = 1
    else:
        cols = int(columns) if columns and columns > 0 else math.ceil(math.sqrt(n))
        cols = max(1, min(cols, n))
        rows = math.ceil(n / cols)

    cell_w = max(360, (sw - g * (cols + 1)) // cols)
    cell_h = max(300, (sh - g * (rows + 1)) // rows)
    rects = []
    for idx in range(n):
        r = idx // cols
        c = idx % cols
        rects.append(
            {
                "left": sx + g + c * (cell_w + g),
                "top": sy + g + r * (cell_h + g),
                "width": cell_w,
                "height": cell_h,
            }
        )
    return rects


def _read_profile_pid(profile_dir: Path) -> int | None:
    if sys.platform == "win32":
        return _windows_profile_pid(profile_dir)
    lock_path = profile_dir / "SingletonLock"
    try:
        target = os.readlink(lock_path)
        pid_str = target.rsplit("-", 1)[-1]
        pid = int(pid_str)
        return pid if pid > 0 else None
    except Exception:  # noqa: BLE001
        return None


def _windows_profile_pid(profile_dir: Path) -> int | None:
    """Windows has no SingletonLock symlink; match the live command line."""
    from moltskin._platforms import current as host_platform

    try:
        processes = host_platform.process_list()
    except OSError:
        return None
    candidates = [
        pid
        for pid, command in processes
        if "--user-data-dir=" in command and " --type=" not in command
        and host_platform.matches_process(profile_dir, pid)
    ]
    return min(candidates) if candidates else None


def _raise_macos_browser_pids(pids: list[int]) -> None:
    if sys.platform != "darwin" or not pids:
        return
    pid_list = ",".join(str(int(p)) for p in pids if int(p) > 0)
    if not pid_list:
        return
    jxa = (
        'ObjC.import("AppKit");'
        f"var pids=[{pid_list}];"
        "for(var i=0;i<pids.length;i++){"
        "var app=$.NSRunningApplication.runningApplicationWithProcessIdentifier(pids[i]);"
        "if(app&&!app.isTerminated){app.unhide();app.activateWithOptions(3);}"
        "}"
    )
    try:
        subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", jxa],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4.0,
        )
    except Exception:  # noqa: BLE001
        pass


def _raise_windows_browser_pids(pids: list[int]) -> None:
    if sys.platform != "win32" or not pids:
        return
    from moltskin._platforms.windows import bring_process_windows_to_front

    try:
        bring_process_windows_to_front(pids)
    except OSError:
        pass


def bring_profile_to_front(profile_dir: Path) -> bool:
    """Activate and bring the running Chromium desktop window for ``profile_dir`` to the foreground."""
    pid = _windows_profile_pid(profile_dir) if sys.platform == "win32" else _read_profile_pid(profile_dir)
    if not pid:
        return False
    if sys.platform == "darwin":
        from . import launcher

        if launcher.activate_pid_fast(pid):
            return True
        _raise_macos_browser_pids([pid])
        return True
    if sys.platform == "win32":
        _raise_windows_browser_pids([pid])
        return True
    return False


def position_and_focus_profile_window(
    profile_dir: Path,
    bounds: dict[str, int] | None = None,
    *,
    apply_bounds: bool = True,
    focus: bool = True,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Optionally snap a running profile's Chromium window to ``bounds`` and raise it fast.

    When ``apply_bounds`` is False (e.g. switching between warm-pooled windows already positioned
    at the same docked rectangle), skips CDP entirely and runs in-process OS activation (<5ms on
    the main thread on macOS).
    """
    bounds_applied = False
    actual_bounds: dict[str, int] | None = None
    error = ""

    if apply_bounds and bounds:
        target = {
            "left": int(bounds["left"]),
            "top": int(bounds["top"]),
            "width": int(bounds["width"]),
            "height": int(bounds["height"]),
        }
        try:
            with cdp.CDPBrowserSession(profile_dir, timeout=timeout) as session:
                page = session.resolve_page_target(create_if_empty=False)
                win = session.call("Browser.getWindowForTarget", {"targetId": page["target_id"]})
                win_id = win["windowId"]
                cur = win.get("bounds") if isinstance(win, dict) else None
                cur_state = str(cur.get("windowState") or "") if isinstance(cur, dict) else ""
                if cur_state and cur_state != "normal":
                    session.call(
                        "Browser.setWindowBounds",
                        {"windowId": win_id, "bounds": {"windowState": "normal"}},
                    )
                session.call(
                    "Browser.setWindowBounds",
                    {"windowId": win_id, "bounds": target},
                )
                bounds_applied = True
                actual_bounds = target
        except Exception as exc:  # noqa: BLE001
            error = str(exc)

    focused = bring_profile_to_front(profile_dir) if focus else False
    return {
        "bounds_applied": bounds_applied,
        "focused": focused,
        "bounds": actual_bounds,
        "error": error,
    }


def _resolve_macos_panel_app(data_dir: Path | None = None) -> Path | None:
    """Resolve the running Moltskin desktop panel ``.app`` bundle for ``data_dir``."""
    base = data_dir or config.DATA_DIR
    pid = _read_profile_pid(base / "manager-desktop")
    if not pid:
        return None
    try:
        proc = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        comm = (proc.stdout or "").strip()
        if proc.returncode == 0 and comm:
            exe = Path(comm)
            for parent in exe.parents:
                if parent.suffix == ".app" and (parent / "Contents/MacOS").is_dir():
                    return parent
    except Exception:  # noqa: BLE001
        pass
    for cand in sorted(base.glob("*.app")):
        if (cand / "Contents/MacOS").is_dir():
            return cand
    return None


def set_panel_window_bounds(bounds: dict[str, Any]) -> dict[str, Any]:
    """Move and resize the local Moltskin desktop control-panel window cleanly.

    Returns ``{"ok": True, "bounds": {left, top, width, height}}`` with the actual
    OS-clamped panel bounds, or ``{"ok": False, "reason": ...}`` when opened in a
    standalone browser tab rather than the desktop panel app.
    """
    try:
        left = max(-7680, min(7680, int(round(float(bounds["left"])))))
        top = max(-4320, min(4320, int(round(float(bounds["top"])))))
        width = max(320, min(3840, int(round(float(bounds["width"])))))
        height = max(400, min(2560, int(round(float(bounds["height"])))))
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "reason": "invalid_bounds"}

    if sys.platform == "darwin":
        panel_app = _resolve_macos_panel_app()
        if panel_app is None:
            return {"ok": False, "reason": "panel_window_not_found"}
        script = (
            "on run argv\n"
            "  set appPath to item 1 of argv\n"
            "  set l to (item 2 of argv) as integer\n"
            "  set t to (item 3 of argv) as integer\n"
            "  set r to (item 4 of argv) as integer\n"
            "  set b to (item 5 of argv) as integer\n"
            "  tell application appPath\n"
            "    if (count of windows) > 0 then\n"
            "      set bounds of window 1 to {l, t, r, b}\n"
            "      return bounds of window 1\n"
            "    end if\n"
            "  end tell\n"
            "  return \"\"\n"
            "end run\n"
        )
        try:
            proc = subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e",
                    script,
                    "--",
                    str(panel_app),
                    str(left),
                    str(top),
                    str(left + width),
                    str(top + height),
                ],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}
        if proc.returncode != 0:
            return {"ok": False, "reason": (proc.stderr or "").strip() or "osascript_failed"}
        parts = [p.strip() for p in (proc.stdout or "").strip().split(",") if p.strip()]
        if len(parts) == 4:
            try:
                al, at, ar, ab = (int(p) for p in parts)
                return {
                    "ok": True,
                    "bounds": {
                        "left": al,
                        "top": at,
                        "width": max(1, ar - al),
                        "height": max(1, ab - at),
                    },
                }
            except ValueError:
                pass
        return {"ok": True, "bounds": {"left": left, "top": top, "width": width, "height": height}}

    if sys.platform == "win32":
        from moltskin._platforms.windows import WindowsPlatform, set_process_window_bounds

        pid = WindowsPlatform().find_profile_process(config.DATA_DIR / "manager-desktop")
        if pid is None:
            return {"ok": False, "reason": "panel_window_not_found"}
        actual = set_process_window_bounds(pid, left, top, width, height)
        if actual is None:
            return {"ok": False, "reason": "panel_window_not_found"}
        return {"ok": True, "bounds": actual}

    return {"ok": False, "reason": "unsupported_platform"}


def arrange_browser_windows(
    targets: list[tuple[str, Path]],
    *,
    layout: str = "grid",
    screen_x: int = 0,
    screen_y: int = 28,
    screen_width: int = 1728,
    screen_height: int = 1040,
    gap: int = 8,
    columns: int = 0,
) -> list[dict[str, Any]]:
    """Position, resize, and raise running browser windows via CDP + native OS activation."""
    if not targets:
        return []
    # Remember for Ctrl+Alt+Z (one-key arrange) and make sure the global
    # hotkeys are registered once the user has used window sync at all.
    synchronizer.remember_arrange(
        list(targets), layout=layout, screen_x=screen_x, screen_y=screen_y,
        screen_width=screen_width, screen_height=screen_height,
        gap=gap, columns=columns)
    synchronizer.ensure_hotkeys()
    rects = compute_window_bounds(
        len(targets),
        layout=layout,
        screen_x=screen_x,
        screen_y=screen_y,
        screen_width=screen_width,
        screen_height=screen_height,
        gap=gap,
        columns=columns,
    )
    results: list[dict[str, Any]] = []
    pids_to_raise: list[int] = []
    for (profile_id, profile_dir), bounds in zip(targets, rects):
        try:
            with cdp.CDPBrowserSession(profile_dir, timeout=5.0) as session:
                page = session.resolve_page_target(create_if_empty=False)
                win = session.call("Browser.getWindowForTarget", {"targetId": page["target_id"]})
                win_id = win["windowId"]
                # Unmaximize/unminimize first so bounds take effect cleanly across platforms
                session.call(
                    "Browser.setWindowBounds",
                    {"windowId": win_id, "bounds": {"windowState": "normal"}},
                )
                session.call(
                    "Browser.setWindowBounds",
                    {"windowId": win_id, "bounds": bounds},
                )
                try:
                    attached = session.call(
                        "Target.attachToTarget",
                        {"targetId": page["target_id"], "flatten": True},
                    )
                    sid = attached.get("sessionId")
                    if sid:
                        session.call("Page.bringToFront", session_id=sid)
                except Exception:  # noqa: BLE001
                    pass
                pid = _read_profile_pid(profile_dir)
                if pid:
                    pids_to_raise.append(pid)
                results.append({"profile_id": profile_id, "ok": True, "window_id": win_id, "bounds": bounds})
        except Exception as exc:  # noqa: BLE001
            results.append({"profile_id": profile_id, "ok": False, "error": str(exc), "bounds": bounds})
    _raise_macos_browser_pids(pids_to_raise)
    _raise_windows_browser_pids(pids_to_raise)
    return results


# ---------------------------------------------------------------------------
# Stealth Isolated-World Multi-Window Synchronizer (Master -> Followers)
# ---------------------------------------------------------------------------

_MASTER_CAPTURE_JS = """
(() => {
  if (!globalThis.__moltskinSyncInstalled) {
    globalThis.__moltskinSyncInstalled = true;
    globalThis.__moltskinSyncQueue = [];
    const push = (ev) => {
      if (globalThis.__moltskinSyncQueue.length > 40) globalThis.__moltskinSyncQueue.shift();
      globalThis.__moltskinSyncQueue.push(ev);
    };
    const quickSelector = (el) => {
      if (!el || el.nodeType !== 1) return '';
      if (el.id && /^[A-Za-z_][A-Za-z0-9_\\-:.]*$/.test(el.id)) return '#' + CSS.escape(el.id);
      for (const attr of ['data-testid', 'name', 'aria-label', 'placeholder']) {
        const v = el.getAttribute(attr);
        if (v && v.length <= 64) {
          const c = `${el.tagName.toLowerCase()}[${attr}="${CSS.escape(v)}"]`;
          try { if (document.querySelectorAll(c).length === 1) return c; } catch (_) {}
        }
      }
      return '';
    };
    document.addEventListener('contextmenu', (e) => {
      if (!e.isTrusted) return;
      push({
        type: 'contextmenu',
        rx: e.clientX / Math.max(1, window.innerWidth),
        ry: e.clientY / Math.max(1, window.innerHeight),
      });
    }, true);

    let wheelTimer = null, wheelAcc = 0, wheelX = 0.5, wheelY = 0.5;
    document.addEventListener('wheel', (e) => {
      if (!e.isTrusted) return;
      wheelAcc += e.deltaY || 0;
      wheelX = e.clientX / Math.max(1, window.innerWidth);
      wheelY = e.clientY / Math.max(1, window.innerHeight);
      clearTimeout(wheelTimer);
      wheelTimer = setTimeout(() => {
        if (wheelAcc) push({ type: 'wheel', delta_y: Math.round(wheelAcc), rx: wheelX, ry: wheelY });
        wheelAcc = 0;
      }, 120);
    }, { capture: true, passive: true });

    document.addEventListener('click', (e) => {
      if (!e.isTrusted) return;
      const target = e.target && e.target.closest ? (e.target.closest('button,a,input,textarea,select,[role="button"],label') || e.target) : e.target;
      push({
        type: 'click',
        selector: quickSelector(target),
        rx: e.clientX / Math.max(1, window.innerWidth),
        ry: e.clientY / Math.max(1, window.innerHeight),
      });
    }, true);

    let scrollTimer = null;
    window.addEventListener('scroll', () => {
      clearTimeout(scrollTimer);
      scrollTimer = setTimeout(() => {
        push({
          type: 'scroll_to',
          rx: window.scrollX / Math.max(1, document.documentElement.scrollWidth - window.innerWidth),
          ry: window.scrollY / Math.max(1, document.documentElement.scrollHeight - window.innerHeight),
          y: Math.round(window.scrollY),
        });
      }, 110);
    }, { capture: true, passive: true });

    let inputTimer = null;
    document.addEventListener('input', (e) => {
      if (!e.isTrusted || !e.target) return;
      const el = e.target;
      if (!('value' in el)) return;
      const sel = quickSelector(el);
      clearTimeout(inputTimer);
      inputTimer = setTimeout(() => {
        push({
          type: 'fill',
          selector: sel,
          value: String(el.value || ''),
          rx: (el.getBoundingClientRect().left + el.getBoundingClientRect().width * 0.4) / Math.max(1, window.innerWidth),
          ry: (el.getBoundingClientRect().top + el.getBoundingClientRect().height * 0.5) / Math.max(1, window.innerHeight),
        });
      }, 180);
    }, true);

    let moveTimer = 0;
    document.addEventListener('mousemove', (e) => {
      if (!e.isTrusted) return;
      const now = Date.now();
      if (now - moveTimer < 90) return;
      moveTimer = now;
      push({ type: 'move', rx: e.clientX / Math.max(1, window.innerWidth),
             ry: e.clientY / Math.max(1, window.innerHeight) });
    }, true);
    document.addEventListener('keydown', (e) => {
      if (!e.isTrusted) return;
      if (['Enter', 'Escape', 'Tab', 'ArrowDown', 'ArrowUp'].includes(e.key)) {
        push({ type: 'key', key: e.key });
      }
    }, true);
  }
  const drained = globalThis.__moltskinSyncQueue.splice(0, 20);
  return { url: location.href, events: drained, inner_w: window.innerWidth, inner_h: window.innerHeight, dpr: window.devicePixelRatio || 1 };
})()
"""


def filter_sync_batch(events: list[dict[str, Any]], *, win32_active: bool,
                      sync_clicks: bool = True, sync_scroll: bool = True,
                      sync_keyboard: bool = True) -> list[dict[str, Any]]:
    """Decide which JS-captured master events replay via CDP.

    Original Moltskin design: JS capture in the master page is the
    page-sync path (click/wheel/scroll/fill). Win32 hook only covers
    Chrome UI (tabs/toolbar/menus) and keys, and delegates page-area
    mouse/wheel to this capture, so both run without double-firing.
    Suppressing this batch when Win32 was active (v1.0.23-27) killed
    page sync whenever the hook replay missed.

    Win32 inactive (CDP fallback): click/contextmenu/wheel/scroll/fill/
    key replay, but mousemove hover is dropped -- session-per-move
    replay flooded the queue and starved real clicks (v1.0.26 page
    sync failure), and consecutive wheel/scroll events coalesce.
    """
    batch: list[dict[str, Any]] = []
    for ev in events or []:
        t = ev.get("type")
        if win32_active and t != "fill":
            # Hook delivers page click/wheel/right-click direct via CDP
            # and keys via dispatchKeyEvent; JS capture would double-fire
            # and cannot install on NTP/chrome:// anyway. Only committed
            # IME text (fill) still comes from capture.
            continue
        if t in ("click", "contextmenu") and sync_clicks:
            batch.append(ev)
        elif t == "wheel" and sync_scroll:
            if batch and batch[-1].get("type") == "wheel":
                batch[-1] = {**batch[-1],
                             "delta_y": float(batch[-1].get("delta_y") or 0)
                             + float(ev.get("delta_y") or 0)}
            else:
                batch.append(ev)
        elif t == "scroll_to" and sync_scroll:
            if batch and batch[-1].get("type") == "scroll_to":
                batch[-1] = ev
            else:
                batch.append(ev)
        elif t in ("fill", "key") and sync_keyboard:
            batch.append(ev)
        # move: intentionally dropped (see docstring)
    return batch


def pick_active_page(pages: list[dict[str, Any]],
                     visible_ids: set[str] | None = None) -> dict[str, Any] | None:
    """Active user tab: exclude workbench, include NTP/chrome:// pages.

    The old resolve_page_target skipped chrome:// and returned the
    first tab, so with master/follower on the new-tab page the sync
    poll/dispatch attached to the workbench tab and NTP clicks (app
    store shortcut etc.) never synced.
    """
    candidates = [pg for pg in pages or []
                  if pg.get("target_id") and "/workbench/" not in str(pg.get("url") or "")]
    if not candidates:
        return None
    if visible_ids:
        for pg in candidates:
            if str(pg["target_id"]) in visible_ids:
                return pg
    return candidates[0]


def cdp_mouse_params(ev: dict[str, Any], viewport_w: float,
                     viewport_h: float) -> dict[str, Any]:
    """Input.dispatchMouseEvent params from a relative page event."""
    x = float(ev.get("rx", 0.5)) * max(1.0, viewport_w)
    y = float(ev.get("ry", 0.5)) * max(1.0, viewport_h)
    mk = int(ev.get("mk") or 0)
    modifiers = (8 if mk & 4 else 0) | (2 if mk & 8 else 0)  # Shift|Ctrl
    params: dict[str, Any] = {
        "type": str(ev.get("type") or "mouseMoved"),
        "x": x, "y": y, "modifiers": modifiers,
    }
    if params["type"] == "mouseWheel":
        params["deltaX"] = float(ev.get("delta_x") or 0)
        params["deltaY"] = float(ev.get("delta_y") or 0)
    else:
        button = str(ev.get("button") or "none")
        params["button"] = button
        params["buttons"] = {"left": 1, "right": 2, "middle": 4}.get(button, 0) \
            if params["type"] in ("mousePressed", "mouseMoved") else 0
        if params["type"] in ("mousePressed", "mouseReleased"):
            params["clickCount"] = 1
    return params


_VK_KEY_NAMES = {
    0x08: ("Backspace", "Backspace"), 0x09: ("Tab", "Tab"),
    0x0D: ("Enter", "Enter"), 0x10: ("Shift", "ShiftLeft"),
    0x11: ("Control", "ControlLeft"), 0x12: ("Alt", "AltLeft"),
    0x14: ("CapsLock", "CapsLock"), 0x1B: ("Escape", "Escape"),
    0x20: (" ", "Space"), 0x21: ("PageUp", "PageUp"),
    0x22: ("PageDown", "PageDown"), 0x23: ("End", "End"),
    0x24: ("Home", "Home"), 0x25: ("ArrowLeft", "ArrowLeft"),
    0x26: ("ArrowUp", "ArrowUp"), 0x27: ("ArrowRight", "ArrowRight"),
    0x28: ("ArrowDown", "ArrowDown"), 0x2D: ("Insert", "Insert"),
    0x2E: ("Delete", "Delete"), 0x5B: ("Meta", "MetaLeft"),
    0x5C: ("Meta", "MetaRight"), 0xA0: ("Shift", "ShiftLeft"),
    0xA1: ("Shift", "ShiftRight"), 0xA2: ("Control", "ControlLeft"),
    0xA3: ("Control", "ControlRight"), 0xA4: ("Alt", "AltLeft"),
    0xA5: ("Alt", "AltRight"),
}
_EDIT_COMMANDS = {0x43: "copy", 0x58: "cut", 0x56: "paste",
                  0x41: "selectAll", 0x5A: "undo", 0x59: "redo"}


def cdp_key_params(ev: dict[str, Any]) -> dict[str, Any]:
    """Input.dispatchKeyEvent params for one Win32 key event.

    Covers F1-F12, navigation/edit keys, letters/digits/punct and
    Ctrl/Alt/Shift combos. Ctrl+C/X/V/A/Z/Y carry CDP edit commands so
    copy/cut/paste/select-all act in the follower (shared clipboard).
    """
    vk = int(ev.get("vk") or 0)
    down = bool(ev.get("down"))
    shift, ctrl, alt = bool(ev.get("shift")), bool(ev.get("ctrl")), bool(ev.get("alt"))
    modifiers = (1 if alt else 0) | (2 if ctrl else 0) | (8 if shift else 0)
    if 0x70 <= vk <= 0x7B:
        key = code = f"F{vk - 0x6F}"
    elif vk in _VK_KEY_NAMES:
        key, code = _VK_KEY_NAMES[vk]
    elif 0x41 <= vk <= 0x5A:
        ch = chr(vk)
        key = ch if shift else ch.lower()
        code = f"Key{ch}"
    elif 0x30 <= vk <= 0x39:
        key = ")!@#$%^&*("[vk - 0x30] if shift else chr(ord("0") + vk - 0x30)
        code = f"Digit{vk - 0x30}"
    elif 0x60 <= vk <= 0x69:
        key, code = chr(ord("0") + vk - 0x60), f"Numpad{vk - 0x60}"
    else:
        key = win32_sync.char_for(vk, shift, bool(ev.get("caps"))) or ""
        code = ""
    params: dict[str, Any] = {
        "type": "rawKeyDown" if down else "keyUp",
        "modifiers": modifiers,
        "windowsVirtualKeyCode": vk,
        "nativeVirtualKeyCode": int(ev.get("scan") or 0),
        "key": key, "code": code,
    }
    if down and ctrl and not alt and vk in _EDIT_COMMANDS:
        params["commands"] = [_EDIT_COMMANDS[vk]]
    if down and not ctrl and not alt and len(key) == 1 and ord(key) >= 0x20:
        params["type"] = "keyDown"
        params["text"] = key
        params["unmodifiedText"] = key
    return params


class _FollowerInput:
    """Persistent CDP session dispatching mouse/wheel into one follower.

    Session-per-event replay (new websocket + attach + humanize per
    click) was too slow and flooded; this keeps one session, re-picks
    the visible tab at most every 2s, and reconnects once on failure.
    """

    def __init__(self, profile_dir: Path) -> None:
        self._dir = Path(profile_dir)
        self._lock = threading.Lock()
        self._session: Any = None
        self._sid: str = ""
        self._target_id: str = ""
        self._viewport: tuple[float, float] = (1280.0, 800.0)
        self._picked_at: float = 0.0

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:  # noqa: BLE001
                pass
        self._session = None
        self._sid = ""
        self._target_id = ""

    def _ensure_locked(self) -> None:
        if self._session is None:
            self._session = cdp.CDPBrowserSession(self._dir, timeout=4.0)
            self._picked_at = 0.0
        now = time.monotonic()
        if self._sid and now - self._picked_at < 2.0:
            return
        pages = self._session.page_targets()
        visible: set[str] = set()
        candidates = [pg for pg in pages if "/workbench/" not in str(pg.get("url") or "")]
        if len(candidates) > 1:
            for pg in candidates:
                try:
                    sid, _ = self._session.attach_page(str(pg["target_id"]))
                    state = self._session.eval_main(
                        sid, "document.visibilityState", await_promise=False)
                    if str(state or "") == "visible":
                        visible.add(str(pg["target_id"]))
                        self._sid, self._target_id = sid, str(pg["target_id"])
                        break
                except Exception:  # noqa: BLE001
                    continue
        page = pick_active_page(pages, visible)
        if page is None:
            # Only workbench (or no page target at all): open an NTP tab
            # in the follower instead of failing every page dispatch.
            created = self._session.call(
                "Target.createTarget", {"url": "chrome://newtab/"})
            page = {"target_id": created["targetId"], "url": "chrome://newtab/"}
        if str(page["target_id"]) != self._target_id or not self._sid:
            self._sid, _ = self._session.attach_page(str(page["target_id"]))
            self._target_id = str(page["target_id"])
        self._picked_at = now
        try:
            metrics = self._session.call(
                "Page.getLayoutMetrics", session_id=self._sid)
            vp = metrics.get("cssLayoutViewport") or metrics.get("layoutViewport") or {}
            w, h = float(vp.get("clientWidth") or 0), float(vp.get("clientHeight") or 0)
            if w > 50 and h > 50:
                self._viewport = (w, h)
        except Exception:  # noqa: BLE001
            pass

    def dispatch(self, ev: dict[str, Any]) -> bool:
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_locked()
                    params = cdp_mouse_params(ev, *self._viewport)
                    self._session.call("Input.dispatchMouseEvent", params,
                                       session_id=self._sid)
                    return True
                except Exception:  # noqa: BLE001
                    self._close_locked()
                    if attempt == 1:
                        raise
            return False

    def dispatch_key(self, ev: dict[str, Any]) -> bool:
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_locked()
                    self._session.call(
                        "Input.dispatchKeyEvent", cdp_key_params(ev),
                        session_id=self._sid)
                    return True
                except Exception:  # noqa: BLE001
                    self._close_locked()
                    if attempt == 1:
                        raise
            return False

    def eval_active(self, expression: str) -> Any:
        with self._lock:
            self._ensure_locked()
            return self._session.eval_main(self._sid, expression,
                                           await_promise=False)


class SynchronizerManager:
    """Replicates Master window actions or broadcasts multi-window actions across Followers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._master_id: str = ""
        self._follower_ids: list[str] = []
        self._sync_url: bool = True
        self._sync_clicks: bool = True
        self._sync_scroll: bool = True
        self._sync_keyboard: bool = True
        self._sync_mode: str = "full"
        self._delay_click: Any = False
        self._delay_input: Any = False
        self._replicated_count: int = 0
        self._last_url: str = ""
        self._last_error: str | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._dir_resolver: Callable[[str], Path | None] | None = None
        # Most recent sync/broadcast/arrange configuration, kept across
        # stop() so the global hotkeys (Ctrl+Alt+S/R/Z/F/G) can restart
        # sync, re-arrange, or input random/same text without the panel.
        self._remembered: dict[str, Any] = {}
        self._hotkey_error: str | None = None
        self._counters: dict[str, int] = {}
        self._follower_inputs: dict[str, _FollowerInput] = {}
        self._pid_dirs: dict[int, Path] = {}

    def _count(self, name: str, n: int = 1) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0) + n

    def _input_for(self, profile_dir: Path) -> _FollowerInput:
        key = str(profile_dir)
        with self._lock:
            inp = self._follower_inputs.get(key)
            if inp is None:
                inp = _FollowerInput(Path(profile_dir))
                self._follower_inputs[key] = inp
            return inp

    def _page_input_dispatch(self, pid: int, ev: dict[str, Any]) -> bool:
        """Win32 engine page-area handler: CDP Input into the follower."""
        profile_dir = self._pid_dirs.get(int(pid))
        if profile_dir is None:
            self._count("page_input_no_dir")
            return False
        try:
            ok = self._input_for(profile_dir).dispatch(ev)
        except Exception as exc:  # noqa: BLE001
            self._count(f"page_input_fail_{ev.get('type')}")
            with self._lock:
                self._last_error = f"页面同步投递失败：{exc}"
            return False
        self._count(f"page_input_ok_{ev.get('type')}")
        return ok

    def _key_input_dispatch(self, pid: int, ev: dict[str, Any]) -> bool:
        profile_dir = self._pid_dirs.get(int(pid))
        if profile_dir is None:
            self._count("key_input_no_dir")
            return False
        try:
            ok = self._input_for(profile_dir).dispatch_key(ev)
        except Exception as exc:  # noqa: BLE001
            self._count("key_input_fail")
            with self._lock:
                self._last_error = f"按键同步投递失败：{exc}"
            return False
        self._count("key_input_ok")
        return ok

    # -- remembered configuration / hotkeys --
    def remember(self, **fields: Any) -> None:
        with self._lock:
            for key, value in fields.items():
                if value is not None and value != "" and value != []:
                    self._remembered[key] = value

    def remember_arrange(self, targets: list[tuple[str, Path]], **opts: Any) -> None:
        self.remember(arrange_targets=list(targets), arrange_opts=dict(opts))

    def ensure_hotkeys(self) -> dict[str, Any]:
        """Register Ctrl+Alt+S/R/Z/F/G (Windows only, failure is recorded,
        never raised -- e.g. when AdsPower already owns a combo)."""
        try:
            return win32_sync.hotkeys.start(self.handle_hotkey)
        except Exception as exc:  # noqa: BLE001
            self._hotkey_error = str(exc)
            return win32_sync.hotkeys.status()

    def _remembered_targets(self) -> list[tuple[str, Path]]:
        """Windows for hotkey input actions: last broadcast targets, else
        master+followers resolved through the remembered dir resolver."""
        with self._lock:
            remembered = dict(self._remembered)
        targets = remembered.get("broadcast_targets") or []
        if targets:
            return list(targets)
        resolver = remembered.get("dir_resolver") or self._dir_resolver
        ids = []
        if remembered.get("master_id"):
            ids.append(remembered["master_id"])
        ids.extend(remembered.get("follower_ids") or [])
        out: list[tuple[str, Path]] = []
        if resolver:
            for pid in ids:
                pdir = resolver(pid)
                if pdir is not None:
                    out.append((pid, pdir))
        return out

    def handle_hotkey(self, name: str) -> None:
        """Global hotkey actions; runs on its own thread (see win32_sync)."""
        try:
            with self._lock:
                remembered = dict(self._remembered)
                active = self._active
            if name in ("toggle_sync", "restart_sync"):
                if name == "toggle_sync" and active:
                    self.stop()
                    return
                master_id = remembered.get("master_id") or ""
                follower_ids = list(remembered.get("follower_ids") or [])
                resolver = remembered.get("dir_resolver") or self._dir_resolver
                if not master_id or not follower_ids or resolver is None:
                    raise ValueError("尚无同步配置：请先在窗口同步里选好主控/被控并启动一次")
                self.start(
                    master_id, follower_ids, resolver,
                    sync_url=remembered.get("sync_url", True),
                    sync_clicks=remembered.get("sync_clicks", True),
                    sync_scroll=remembered.get("sync_scroll", True),
                    sync_keyboard=remembered.get("sync_keyboard", True),
                    sync_mode=remembered.get("sync_mode", "original"),
                    delay_click=remembered.get("delay_click", False),
                    delay_input=remembered.get("delay_input", False),
                    text=remembered.get("text", ""),
                    number_min=remembered.get("number_min"),
                    number_max=remembered.get("number_max"),
                )
            elif name == "arrange":
                targets = remembered.get("arrange_targets") or self._remembered_targets()
                if not targets:
                    raise ValueError("尚无排列配置：请先排列一次窗口或启动同步")
                arrange_browser_windows(list(targets), **(remembered.get("arrange_opts") or {}))
            elif name == "random_number":
                targets = self._remembered_targets()
                if not targets:
                    raise ValueError("尚无目标窗口：请先启动同步或执行一次群控输入")
                broadcast_action(
                    targets, action="random_number",
                    number_min=remembered.get("number_min"),
                    number_max=remembered.get("number_max"),
                    delay_input=remembered.get("delay_input", False),
                    selector=remembered.get("selector", ""),
                )
            elif name == "paste_same":
                targets = self._remembered_targets()
                text = remembered.get("text") or ""
                if not targets:
                    raise ValueError("尚无目标窗口：请先启动同步或执行一次群控输入")
                if not text:
                    raise ValueError("尚无相同文本：请先在群控里输入一次相同文本")
                broadcast_action(
                    targets, action="paste_same", text=text,
                    delay_input=remembered.get("delay_input", False),
                    selector=remembered.get("selector", ""),
                )
            else:
                raise ValueError(f"未知热键动作：{name}")
            self._hotkey_error = None
        except Exception as exc:  # noqa: BLE001
            self._hotkey_error = f"热键 {name} 执行失败：{exc}"
            with self._lock:
                self._last_error = self._hotkey_error

    def status(self) -> dict[str, Any]:
        with self._lock:
            remembered = dict(self._remembered)
            base = {
                "active": self._active,
                "master_profile_id": self._master_id,
                "follower_profile_ids": list(self._follower_ids),
                "sync_url": self._sync_url,
                "sync_clicks": self._sync_clicks,
                "sync_scroll": self._sync_scroll,
                "sync_keyboard": self._sync_keyboard,
                "sync_mode": self._sync_mode,
                "sync_mode_label": "原版同步（页面级）" if self._sync_mode == "original" else "全窗口同步（全部动作）",
                "delay_click": self._delay_click,
                "delay_input": self._delay_input,
                "replicated_events": self._replicated_count + win32_sync.engine.replicated,
                # Back-compat boolean; full diagnostics in "win32".
                "win32_sync": win32_sync.engine.active,
                "win32_hook_ok": bool(win32_sync.engine.hook_ok) if self._active else None,
                "win32_error": win32_sync.engine.error,
                "win32": win32_sync.engine.status(),
                "hotkeys": win32_sync.hotkeys.status(),
                "hotkey_error": self._hotkey_error,
                "remembered": {
                    "master_profile_id": remembered.get("master_id", ""),
                    "follower_profile_ids": list(remembered.get("follower_ids") or []),
                    "has_text": bool(remembered.get("text")),
                    "number_min": remembered.get("number_min"),
                    "number_max": remembered.get("number_max"),
                    "delay_click": remembered.get("delay_click", False),
                    "delay_input": remembered.get("delay_input", False),
                    "sync_mode": remembered.get("sync_mode", "original"),
                },
                "last_url": self._last_url,
                "last_error": self._last_error,
                "sync_counters": dict(self._counters),
            }
        return base

    def start(
        self,
        master_id: str,
        follower_ids: list[str],
        dir_resolver: Callable[[str], Path | None],
        *,
        sync_url: bool = True,
        sync_clicks: bool = True,
        sync_scroll: bool = True,
        sync_keyboard: bool = True,
        sync_mode: str = "full",
        delay_click: Any = False,
        delay_input: Any = False,
        text: str = "",
        number_min: Any = None,
        number_max: Any = None,
    ) -> dict[str, Any]:
        sync_mode = "original" if str(sync_mode).lower() in ("original", "page") else "full"
        # 同步项不再可选：全部动作同步（旧客户端传 false 也忽略）
        sync_url = sync_clicks = sync_scroll = sync_keyboard = True
        clean_followers = [fid for fid in dict.fromkeys(follower_ids) if fid and fid != master_id]
        if not master_id or not clean_followers:
            raise ValueError("开启同步器需要指定 1 个主控窗口和至少 1 个被控窗口")
        self.stop()
        self.remember(
            master_id=master_id, follower_ids=clean_followers,
            dir_resolver=dir_resolver, sync_url=sync_url,
            sync_clicks=sync_clicks, sync_scroll=sync_scroll,
            sync_keyboard=sync_keyboard, sync_mode=sync_mode, delay_click=delay_click,
            delay_input=delay_input, text=text,
            number_min=number_min, number_max=number_max)
        self.ensure_hotkeys()
        with self._lock:
            self._active = True
            self._master_id = master_id
            self._follower_ids = clean_followers
            self._sync_url = sync_url
            self._sync_clicks = sync_clicks
            self._sync_scroll = sync_scroll
            self._sync_keyboard = sync_keyboard
            self._sync_mode = sync_mode
            self._delay_click = delay_click
            self._delay_input = delay_input
            self._replicated_count = 0
            self._last_url = ""
            self._last_error = None
            self._dir_resolver = dir_resolver
            self._stop_event = threading.Event()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="moltskin-synchronizer")
            self._thread.start()
        # Whole-window input sync (tab strip / toolbar / menus / address
        # bar): Win32 hooks replay master input to followers. CDP page
        # sync then only carries committed IME text (fill events).
        # engine.start() now waits for hook installation to be confirmed;
        # if it fails, engine.active stays False and _loop automatically
        # falls back to CDP click/scroll/url sync (v1.0.23 went dark
        # because a dead hook still reported active).
        master_dir = dir_resolver(master_id)
        master_pid = _read_profile_pid(master_dir) if master_dir else None
        follower_pids = []
        self._pid_dirs = {}
        self._counters = {}
        for fid in clean_followers:
            fdir = dir_resolver(fid)
            pid = _read_profile_pid(fdir) if fdir else None
            if pid:
                follower_pids.append(pid)
                if fdir is not None:
                    self._pid_dirs[int(pid)] = Path(fdir)
        win32_error: str | None = None
        if sync_mode != "full":
            # 原版同步：彻底关 Win32 钩子，避免与页面 CDP 同步打架
            # （右键菜单错乱/双投递）。页面点击/右键/滚轮/输入/网址
            # 走原版 JS 捕获 + CDP 回放；标签栏/工具栏菜单不同步。
            win32_sync.engine.page_handler = None
            win32_sync.engine.key_handler = None
            win32_sync.engine.stop()
        elif sys.platform == "win32":
            win32_sync.engine.page_handler = self._page_input_dispatch
            win32_sync.engine.key_handler = self._key_input_dispatch
            if master_pid and follower_pids:
                if not win32_sync.engine.start(
                        master_pid, follower_pids,
                        delay_click=delay_click, delay_input=delay_input,
                        sync_clicks=sync_clicks, sync_scroll=sync_scroll,
                        sync_keyboard=sync_keyboard):
                    win32_error = win32_sync.engine.error or "Win32 同步钩子安装失败"
            else:
                win32_error = "未找到主控/被控窗口进程 PID，Win32 全窗口同步未启用"
        if win32_error:
            with self._lock:
                self._last_error = f"{win32_error}，已回退 CDP 页面同步（标签栏/工具栏/菜单不同步）"
        return self.status()

    def stop(self) -> dict[str, Any]:
        win32_sync.engine.page_handler = None
        win32_sync.engine.key_handler = None
        win32_sync.engine.stop()
        with self._lock:
            inputs = list(self._follower_inputs.values())
            self._follower_inputs = {}
            self._pid_dirs = {}
        for inp in inputs:
            inp.close()
        with self._lock:
            self._active = False
            ev = self._stop_event
            th = self._thread
            self._thread = None
        ev.set()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)
        # Remembered config intentionally survives stop() for hotkeys.
        return self.status()

    def _poll_master_isolated(self, master_dir: Path) -> dict[str, Any] | None:
        with cdp.CDPBrowserSession(master_dir, timeout=3.0) as session:
            pages = session.page_targets()
            visible: set[str] = set()
            candidates = [pg for pg in pages
                          if "/workbench/" not in str(pg.get("url") or "")]
            sid = ""
            if len(candidates) > 1:
                for pg in candidates:
                    try:
                        cand_sid, _ = session.attach_page(str(pg["target_id"]))
                        state = session.eval_main(
                            cand_sid, "document.visibilityState",
                            await_promise=False)
                        if str(state or "") == "visible":
                            visible.add(str(pg["target_id"]))
                            sid = cand_sid
                            break
                    except Exception:  # noqa: BLE001
                        continue
            page = pick_active_page(pages, visible)
            if page is None:
                return {"url": "", "events": []}
            if not sid:
                sid, _ = session.attach_page(str(page["target_id"]))
            url = str(page.get("url") or "")
            if url.startswith("chrome://"):
                # WebUI/NTP: JS capture cannot install; Win32+CDP Input
                # path carries clicks/wheel. Still report viewport so
                # page_top_offset stays calibrated.
                inner_h = 0
                try:
                    metrics = session.call("Page.getLayoutMetrics", session_id=sid)
                    vp = metrics.get("cssLayoutViewport") or {}
                    inner_h = float(vp.get("clientHeight") or 0)
                except Exception:  # noqa: BLE001
                    pass
                return {"url": url, "events": [], "inner_h": inner_h, "dpr": 1}
            tree = session.call("Page.getFrameTree", session_id=sid)
            frame_id = tree["frameTree"]["frame"]["id"]
            world = session.call(
                "Page.createIsolatedWorld",
                {"frameId": frame_id, "worldName": "moltskin_sync", "grantUniveralAccess": True},
                session_id=sid,
            )
            return session._evaluate_in_context(
                sid, _MASTER_CAPTURE_JS, context_id=world["executionContextId"], await_promise=False
            )

    def _apply_event_to_follower(self, follower_dir: Path, ev: dict[str, Any]) -> None:
        kind = ev.get("type")
        # Delay options also apply on the CDP fallback path (workers run
        # per follower in parallel, so each window gets its own jitter).
        if kind in ("click", "contextmenu"):
            delay = win32_sync.delay_seconds(self._delay_click, kind="click")
        elif kind in ("fill", "key"):
            delay = win32_sync.delay_seconds(self._delay_input, kind="input")
        else:
            delay = 0.0
        if delay:
            time.sleep(delay)
        if kind == "url":
            url = str(ev.get("url") or "")
            if url.startswith(("http://", "https://")):
                cdp.navigate(follower_dir, url, wait_until="domcontentloaded", timeout=15.0)
        elif kind in ("click", "contextmenu"):
            # Direct CDP Input dispatch at relative coords (persistent
            # session). Selector/humanize replay was slow and attached
            # to the wrong tab on NTP; coordinates match the master
            # layout when windows are unified in size.
            button = "right" if kind == "contextmenu" else "left"
            inp = self._input_for(follower_dir)
            inp.dispatch({"type": "mouseMoved", "rx": ev.get("rx", 0.5),
                          "ry": ev.get("ry", 0.5), "button": "none"})
            inp.dispatch({"type": "mousePressed", "rx": ev.get("rx", 0.5),
                          "ry": ev.get("ry", 0.5), "button": button})
            inp.dispatch({"type": "mouseReleased", "rx": ev.get("rx", 0.5),
                          "ry": ev.get("ry", 0.5), "button": button})
        elif kind == "move":
            pass  # hover dropped in filter_sync_batch; ignore if present
        elif kind == "wheel":
            self._input_for(follower_dir).dispatch({
                "type": "mouseWheel", "rx": ev.get("rx", 0.5),
                "ry": ev.get("ry", 0.5),
                "delta_y": float(ev.get("delta_y") or 0),
            })
        elif kind == "scroll_to":
            y = float(ev.get("y", 0))
            self._input_for(follower_dir).eval_active(
                f"window.scrollTo({{ top: {y}, behavior: 'smooth' }})")
        elif kind == "fill":
            sel = str(ev.get("selector") or "")
            val = str(ev.get("value") or "")
            if sel:
                cdp.fill(follower_dir, sel, val, clear=True, humanize_input=True, speed=1.8)
        elif kind == "key":
            cdp.press_key(follower_dir, str(ev.get("key") or "Enter"), humanize_input=True, speed=1.6)

    def _loop(self) -> None:
        while not self._stop_event.wait(0.22):
            with self._lock:
                if not self._active or self._dir_resolver is None:
                    break
                master_id = self._master_id
                followers = list(self._follower_ids)
                resolver = self._dir_resolver
                sync_url = self._sync_url
                sync_clicks = self._sync_clicks
                sync_scroll = self._sync_scroll
                sync_kb = self._sync_keyboard

            master_dir = resolver(master_id)
            if master_dir is None:
                with self._lock:
                    self._last_error = "主控窗口已关闭，同步自动暂停"
                    self._active = False
                break

            try:
                polled = self._poll_master_isolated(master_dir) or {}
                self._count("poll_ok")
            except Exception as exc:  # noqa: BLE001
                self._count("poll_fail")
                with self._lock:
                    self._last_error = f"主控轮询失败：{exc}"
                continue

            batch: list[dict[str, Any]] = []
            cur_url = str(polled.get("url") or "")
            win32_active = win32_sync.engine.active
            # Page-top offset (tabs+toolbar+bookmarks height) so Win32
            # replay skips page content that CDP syncs below. Estimated
            # from master client height via engine status is unavailable
            # here; use viewport vs typical chrome UI: manager sets it
            # from polled inner_h and follower-agnostic 0 fallback.
            try:
                inner_h = float(polled.get("inner_h") or 0)
                dpr = float(polled.get("dpr") or 1)
                if inner_h > 0:
                    win32_sync.engine.set_viewport_height(inner_h * dpr)
            except Exception:  # noqa: BLE001
                pass
            if sync_url and not win32_active and cur_url.startswith(("http://", "https://")) and "/workbench/" not in cur_url:
                with self._lock:
                    prev_url = self._last_url
                    if cur_url != prev_url:
                        self._last_url = cur_url
                        if prev_url:
                            batch.append({"type": "url", "url": cur_url})

            for ev in polled.get("events") or []:
                self._count(f"captured_{ev.get('type')}")
            batch.extend(filter_sync_batch(
                polled.get("events") or [], win32_active=win32_active,
                sync_clicks=sync_clicks, sync_scroll=sync_scroll,
                sync_keyboard=sync_kb))

            if not batch:
                continue

            follower_dirs = [(fid, resolver(fid)) for fid in followers]
            active_followers = [d for _, d in follower_dirs if d is not None]
            if not active_followers:
                continue

            with ThreadPoolExecutor(max_workers=min(8, len(active_followers))) as pool:
                for ev in batch:
                    futs = [pool.submit(self._apply_event_to_follower, fdir, ev) for fdir in active_followers]
                    for f in futs:
                        try:
                            f.result(timeout=12.0)
                            self._count(f"applied_{ev.get('type')}")
                        except Exception as exc:  # noqa: BLE001
                            self._count(f"apply_fail_{ev.get('type')}")
                            with self._lock:
                                self._last_error = f"同步{ev.get('type')}失败：{exc}"
            with self._lock:
                self._replicated_count += len(batch)


def _user_pages(pdir: Path) -> list[dict[str, Any]]:
    """Tab pages excluding the panel/workbench tab (never closed/unified)."""
    return [
        p for p in cdp.list_pages(pdir)
        if p.get("target_id") and "/workbench/" not in str(p.get("url") or "")
    ]


def _current_page_id(pdir: Path, pages: list[dict[str, Any]]) -> str:
    """Best-effort active tab id.

    CDP Target infos carry no active flag, so ask each page for its
    visibilityState (the active tab is "visible", background tabs are
    "hidden"). Falls back to the first non-blank/non-internal page,
    matching resolve_page_target's preference.
    """
    if not pages:
        return ""
    if len(pages) == 1:
        return str(pages[0]["target_id"])
    try:
        with cdp.CDPBrowserSession(pdir, timeout=4.0) as session:
            for page in pages:
                try:
                    sid, _ = session.attach_page(str(page["target_id"]))
                    state = session.eval_isolated(
                        sid, "document.visibilityState + '|' + document.hasFocus()")
                except Exception:  # noqa: BLE001
                    continue
                if str(state or "").startswith("visible"):
                    return str(page["target_id"])
    except Exception:  # noqa: BLE001
        pass
    for page in pages:
        url = str(page.get("url") or "")
        if url and not win32_sync.is_blank_url(url) and not url.startswith("chrome://"):
            return str(page["target_id"])
    return str(pages[0]["target_id"])


def broadcast_action(
    targets: list[tuple[str, Path]],
    *,
    action: str,
    url: str = "",
    text: str = "",
    texts_per_window: list[str] | None = None,
    selector: str = "",
    delta_y: float = 500.0,
    clear: bool = False,
    submit: bool = False,
    speed: float = 1.3,
    urls: Any = None,
    first_in_current: bool = False,
    number_min: Any = None,
    number_max: Any = None,
    delay_click: Any = False,
    delay_input: Any = False,
    source_profile_id: str = "",
    source_target: tuple[str, Path] | None = None,
    text_mode: str = "",
    designated_index: int | None = None,
) -> list[dict[str, Any]]:
    """Execute a synchronized broadcast action across multiple running windows concurrently.

    Actions:
    - `navigate`: Open `url` in all selected windows.
    - `open_urls`: Open `urls` (list or multi-line string); with
      `first_in_current` the first URL replaces the current tab and the
      rest open as new tabs, otherwise all open as new tabs.
    - `paste_same` / `paste_unique`: Human-type text into all windows.
      With `texts_per_window` + `text_mode` the line per window is
      sequential / random / designated (see win32_sync.choose_text;
      designated_index is a 0-based line index for every window, or
      per-window sequential when omitted).
    - `clear_text`: Clear the focused input (or `selector` if given).
    - `paste_clipboard`: Type the local Windows clipboard text.
    - `random_number`: Type a random integer in [number_min, number_max].
    - `unify_tabs`: Open the source window's tabs (source_profile_id /
      source_target) in every other window; extra tabs are kept
      (AdsPower semantics: unify opens what is missing, closes nothing).
    - `close_other_tabs` / `close_current_tab` / `close_blank_tabs`.
    - `scroll`: Momentum-scroll all selected windows by `delta_y`.

    `delay_click` / `delay_input` add a per-window random small delay
    before click-like / input-like actions (bool, ms, or seconds).
    """
    if not targets:
        return []
    action = (action or "").strip().lower()
    # Remember for Ctrl+Alt+F/G and hotkey target resolution. Only
    # non-empty fields overwrite, so a random_number broadcast does not
    # erase the remembered same-text and vice versa.
    synchronizer.remember(
        broadcast_targets=list(targets), text=text,
        texts_per_window=list(texts_per_window or []),
        number_min=number_min, number_max=number_max,
        delay_click=delay_click, delay_input=delay_input, selector=selector)
    synchronizer.ensure_hotkeys()

    clipboard_text: str | None = None
    clipboard_error: str | None = None
    if action == "paste_clipboard":
        try:
            clipboard_text = win32_sync.read_clipboard_text()
        except Exception as exc:  # noqa: BLE001
            clipboard_error = str(exc)

    source_urls: list[str] | None = None
    source_error: str | None = None
    if action == "unify_tabs":
        src = source_target
        if src is None and source_profile_id:
            src = next((t for t in targets if t[0] == source_profile_id), None)
        if src is None:
            source_error = "统一标签页需要指定来源窗口（source_profile_id）"
        else:
            try:
                source_urls = [
                    str(p.get("url") or "") for p in _user_pages(src[1])
                    if str(p.get("url") or "")
                    and not win32_sync.is_blank_url(str(p.get("url") or ""))
                ]
            except Exception as exc:  # noqa: BLE001
                source_error = f"读取来源窗口标签页失败：{exc}"

    def _paste_multi_tab_aware(pdir: Path, content: str) -> dict[str, Any]:
        try:
            return social_accounts.paste_as_human_typing(
                str(pdir), content, selector=selector, clear=clear, submit=submit, speed=speed
            )
        except cdp.CDPError as first_err:
            if not selector or first_err.code != "ELEMENT_NOT_FOUND":
                raise
            pages = [
                p
                for p in cdp.list_pages(pdir)
                if p.get("target_id")
                and "/workbench/" not in str(p.get("url") or "")
                and not str(p.get("url") or "").startswith("chrome://")
            ]
            last_err: Exception = first_err
            for page in reversed(pages):
                try:
                    return social_accounts.paste_as_human_typing(
                        str(pdir),
                        content,
                        selector=selector,
                        clear=clear,
                        submit=submit,
                        target_id=str(page["target_id"]),
                        speed=speed,
                    )
                except cdp.CDPError as retry_err:
                    last_err = retry_err
                    if retry_err.code != "ELEMENT_NOT_FOUND":
                        raise
            raise last_err

    def _typed(pid: str, pdir: Path, content: str) -> dict[str, Any]:
        if not content:
            return {"profile_id": pid, "ok": False, "error": "未分配对应文本"}
        res = _paste_multi_tab_aware(pdir, content)
        return {"profile_id": pid, "ok": True,
                "typed": res.get("length", len(content)), "preview": content[:32]}

    def _close_pages(pid: str, pdir: Path, pages: list[dict[str, Any]],
                     keep_id: str = "") -> dict[str, Any]:
        closed = []
        for page in pages:
            tid = str(page["target_id"])
            if tid == keep_id:
                continue
            cdp.close_page(pdir, tid)
            closed.append(tid)
        return {"profile_id": pid, "ok": True, "closed": len(closed),
                "closed_target_ids": closed, "kept_target_id": keep_id}

    def _worker(idx_item: tuple[int, tuple[str, Path]]) -> dict[str, Any]:
        idx, (pid, pdir) = idx_item
        try:
            input_actions = {"paste_same", "paste_unique", "clear_text",
                             "paste_clipboard", "random_number"}
            delay = win32_sync.delay_seconds(
                delay_input if action in input_actions else delay_click,
                kind="input" if action in input_actions else "click")
            if delay:
                time.sleep(delay)
            if action == "navigate":
                res = cdp.navigate(pdir, win32_sync.normalize_url(url),
                                   wait_until="domcontentloaded", timeout=20.0)
                return {"profile_id": pid, "ok": True, "url": res.get("url")}
            if action == "open_urls":
                url_list = win32_sync.parse_urls(urls, url)
                if not url_list:
                    return {"profile_id": pid, "ok": False, "error": "请填写至少一个网址"}
                opened: list[str] = []
                rest = url_list
                if first_in_current:
                    pages = _user_pages(pdir)
                    current_id = _current_page_id(pdir, pages)
                    cdp.navigate(pdir, url_list[0], target_id=current_id,
                                 wait_until="domcontentloaded", timeout=20.0)
                    opened.append(url_list[0])
                    rest = url_list[1:]
                for i, one in enumerate(rest):
                    # First new tab foreground when nothing was opened in
                    # the current tab; the rest background so windows do
                    # not flicker through every tab.
                    cdp.new_page(pdir, one, background=bool(first_in_current or i > 0))
                    opened.append(one)
                return {"profile_id": pid, "ok": True, "opened": opened,
                        "count": len(opened)}
            if action in ("paste_same", "paste_unique"):
                lines = [s for s in (texts_per_window or []) if str(s).strip()]
                if action == "paste_unique" or (text_mode and lines):
                    mode = text_mode or "sequential"
                    chosen = win32_sync.choose_text(
                        lines, mode=mode, index=idx,
                        designated_index=designated_index)
                    return _typed(pid, pdir, chosen)
                return _typed(pid, pdir, text)
            if action == "clear_text":
                if selector:
                    cdp.fill(pdir, selector, "", clear=True,
                             humanize_input=True, speed=speed)
                else:
                    # Focused element: select-all + delete as trusted keys.
                    cdp.press_key(pdir, "Control+A", humanize_input=True, speed=speed)
                    cdp.press_key(pdir, "Backspace", humanize_input=True, speed=speed)
                return {"profile_id": pid, "ok": True, "cleared": True}
            if action == "paste_clipboard":
                if clipboard_error:
                    return {"profile_id": pid, "ok": False, "error": clipboard_error}
                return _typed(pid, pdir, clipboard_text or "")
            if action == "random_number":
                return _typed(pid, pdir,
                              win32_sync.random_number_text(number_min, number_max))
            if action == "unify_tabs":
                if source_error:
                    return {"profile_id": pid, "ok": False, "error": source_error}
                if source_profile_id and pid == source_profile_id:
                    return {"profile_id": pid, "ok": True, "source": True,
                            "opened": [], "count": 0}
                pages = _user_pages(pdir)
                existing = [str(p.get("url") or "") for p in pages]
                missing = win32_sync.missing_urls(source_urls or [], existing)
                blank_pages = [p for p in pages
                               if win32_sync.is_blank_url(str(p.get("url") or ""))]
                opened = []
                for one in missing:
                    if blank_pages:
                        # Reuse a blank tab instead of piling up new ones.
                        blank = blank_pages.pop(0)
                        cdp.navigate(pdir, one, target_id=str(blank["target_id"]),
                                     wait_until="domcontentloaded", timeout=20.0)
                    else:
                        cdp.new_page(pdir, one, background=True)
                    opened.append(one)
                return {"profile_id": pid, "ok": True, "opened": opened,
                        "count": len(opened),
                        "kept_extra": max(0, len(pages) - len(blank_pages))}
            if action == "close_other_tabs":
                pages = _user_pages(pdir)
                if len(pages) <= 1:
                    return {"profile_id": pid, "ok": True, "closed": 0,
                            "kept_target_id": str(pages[0]["target_id"]) if pages else ""}
                return _close_pages(pid, pdir, pages,
                                    keep_id=_current_page_id(pdir, pages))
            if action == "close_current_tab":
                pages = _user_pages(pdir)
                if not pages:
                    return {"profile_id": pid, "ok": False, "error": "没有可关闭的标签页"}
                current_id = _current_page_id(pdir, pages)
                kept_window = False
                if len(pages) == 1:
                    # Closing the last tab would close the whole window;
                    # open a blank tab first so the window survives.
                    cdp.new_page(pdir, "about:blank", background=True)
                    kept_window = True
                cdp.close_page(pdir, current_id)
                return {"profile_id": pid, "ok": True, "closed": 1,
                        "closed_target_ids": [current_id], "kept_window": kept_window}
            if action == "close_blank_tabs":
                pages = _user_pages(pdir)
                blanks = [p for p in pages
                          if win32_sync.is_blank_url(str(p.get("url") or ""))]
                if blanks and len(blanks) == len(pages):
                    blanks = blanks[1:]  # keep one tab so the window survives
                return _close_pages(pid, pdir, blanks)
            if action == "scroll":
                res = cdp.scroll(pdir, delta_y=delta_y, humanize_input=True, speed=speed)
                return {"profile_id": pid, "ok": True, "scroll_y": res.get("scroll_y")}
            raise ValueError(f"不支持的群控动作：{action}")
        except Exception as exc:  # noqa: BLE001
            return {"profile_id": pid, "ok": False, "error": str(exc)}

    with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
        return list(pool.map(_worker, enumerate(targets)))


synchronizer = SynchronizerManager()
