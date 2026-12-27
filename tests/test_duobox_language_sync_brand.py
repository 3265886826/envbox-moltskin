"""DuoBox v1.0.26: zh-CN default language, sync diagnostics, rebrand compat."""
from __future__ import annotations
import json
from pathlib import Path

from moltskin.services.core import chromium, config, db, profile_defaults, win32_sync

ROOT = Path(__file__).resolve().parents[1]

def test_japan_proxy_language_zh_timezone_tokyo():
    lang, tz = profile_defaults.resolve_ip_locale(proxy_country="JP", proxy_timezone="Asia/Tokyo")
    assert (lang, tz) == ("zh-CN", "Asia/Tokyo")
    assert config.DEFAULT_BROWSER_LANGUAGE == "zh-CN"
    assert config.DEFAULTS["profile_defaults"]["browser_language"] == "zh-CN"

def test_existing_auto_profile_migrates_manual_preserved(data_dir):
    db.init_db()
    with db.session() as conn:
        conn.execute("DELETE FROM settings WHERE key='_migration_duobox_default_zh_cn_v1'")
        conn.execute("INSERT INTO profiles(id,name,user_data_dir,browser_language,browser_timezone,locale_auto,created_at,updated_at) VALUES('p_auto','A','x','ja-JP','Asia/Tokyo',1,'2026-01-01','2026-01-01')")
        conn.execute("INSERT INTO profiles(id,name,user_data_dir,browser_language,browser_timezone,locale_auto,created_at,updated_at) VALUES('p_man','M','y','en-GB','Europe/London',0,'2026-01-01','2026-01-01')")
        conn.execute("INSERT INTO profiles(id,name,user_data_dir,browser_language,browser_timezone,locale_auto,created_at,updated_at) VALUES('p_empty','E','z','','',0,'2026-01-01','2026-01-01')")
        conn.execute("INSERT INTO settings(key,value) VALUES('profile_defaults',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (json.dumps({"language_mode":"auto_ip","browser_language":""}),))
    db.init_db()
    with db.session() as conn:
        rows={r["id"]:(r["browser_language"],r["browser_timezone"]) for r in conn.execute("SELECT id,browser_language,browser_timezone FROM profiles WHERE id LIKE 'p_%'")}
        defs=json.loads(conn.execute("SELECT value FROM settings WHERE key='profile_defaults'").fetchone()[0])
    assert rows["p_auto"]==("zh-CN","Asia/Tokyo")
    assert rows["p_man"]==("en-GB","Europe/London")
    assert rows["p_empty"][0]=="zh-CN"
    assert defs["language_mode"]=="fixed" and defs["browser_language"]=="zh-CN"

def test_chromium_prefs_force_zh_and_lang_arg(tmp_path):
    prof=tmp_path/"p"; (prof/"Default").mkdir(parents=True)
    (prof/"Default"/"Preferences").write_text(json.dumps({"intl":{"app_locale":"ja","accept_languages":"ja,en"}}))
    assert chromium.ensure_browser_language_preferences(prof,"zh-CN") is True
    prefs=json.loads((prof/"Default"/"Preferences").read_text())
    assert prefs["intl"]=={"app_locale":"zh-CN","accept_languages":"zh-CN,zh"}
    src=(ROOT/"moltskin/services/core/chromium.py").read_text()
    assert '"--lang={effective_ui_language}"' in src or "'--lang=" in src or 'f"--lang={effective_ui_language}"' in src

def test_sync_counters_status_and_light_callback():
    e=win32_sync.Win32SyncEngine()
    e._count("captured_mouse",3); e._drop("not_master")
    class FakeU:
        def PostMessageW(self,*a): return 0
    assert e._post(FakeU(),123,0x201,1,0) is False
    st=e.status()
    assert st["counters"]["captured_mouse"]==3
    assert st["counters"]["post_failed"]==1
    assert st["last_drop_reason"].startswith("PostMessageW")
    src=(ROOT/"moltskin/services/core/win32_sync.py").read_text()
    hook=src[src.index("def mouse_proc"):src.index("def kbd_proc")]
    assert "WindowFromPoint" not in hook and "_mk_flags" not in hook
    assert "WM_TIMER" in src and "hook_reinstalls" in src
    assert "_activate_follower" not in src
    wm=(ROOT/"moltskin/services/core/window_manager.py").read_text()
    assert '"win32_hook_ok"' in wm and '"win32_error"' in wm
    assert "filter_sync_batch" in wm and "page_handler" in wm
    assert "menu_cached_hit" in src and "menu_click_verified" in src

def test_duobox_brand_and_data_compat():
    iss=(ROOT/"release/windows/EnvBoxSetup.iss").read_text()
    assert "AppName=多开盒 DuoBox" in iss
    assert "DefaultDirName={localappdata}\\EnvBoxMoltskin" in iss  # data/install compat
    assert "{group}\\多开盒 DuoBox" in iss and "DuoBox.exe" in iss and "duobox.ico" in iss
    assert (ROOT/"release/windows/duobox.ico").is_file()
    index=(ROOT/"web/index.html").read_text()
    assert "多开盒 DuoBox" in index
    assert "duobox_ui_lang_v2" in (ROOT/"web/i18n.js").read_text()
