"""Windows 真机级同步集成测试（GitHub Actions runner 上跑）。

装好的 DuoBox 起面板 -> 建 2 环境 -> 打开本地测试页 -> 启动全窗口同步
-> SendInput 在主控模拟点击/滚轮/右键/Ctrl+V/F12
-> CDP evaluate 查被控页面状态。每项打印 PASS/FAIL，任一失败退出码 1。
"""
import ctypes, json, os, subprocess, sys, threading, time, urllib.request
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

APP = Path(os.environ.get("DUOBOX_APP", Path.home() / "AppData/Local/EnvBoxMoltskin"))
DATA = Path(os.environ.get("DUOBOX_E2E_DATA", Path.cwd() / "e2e-data"))
PORT = 18766
BASE = f"http://127.0.0.1:{PORT}"
results = {}

PAGE = """<!doctype html><title>sync-e2e</title>
<body style="margin:0;height:4000px">
<button id=b style="position:absolute;left:60px;top:60px;width:160px;height:60px">btn</button>
<input id=i style="position:absolute;left:60px;top:160px;width:300px;height:40px">
<script>
window.__clicks=0;window.__ctx=0;
document.getElementById('b').onclick=()=>window.__clicks++;
document.addEventListener('contextmenu',()=>window.__ctx++);
</script></body>"""


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGE.encode()
        self.send_response(200); self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass


def api(method, path, payload=None, token=""):
    req = urllib.request.Request(BASE + path, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    for attempt in range(8):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code not in (502, 503, 504) or attempt == 7: raise
            print("api retry", method, path, e.code, flush=True); time.sleep(3)


def ev(pid, expr, token):
    wrapped = f"JSON.stringify((()=>{{const v=({expr});return v===undefined?null:v}})())"
    d = api("POST", f"/api/v1/profiles/{pid}/pages/evaluate", {"expression": wrapped}, token)
    print("ev raw:", json.dumps(d)[:300], flush=True)
    def find(o):
        if isinstance(o, str):
            try: return json.loads(o)
            except Exception: return o
        if isinstance(o, dict):
            for k in ("value", "result", "data"):
                if k in o:
                    r = find(o[k])
                    if r is not None: return r
        return None
    return find(d)


# ---- Win32 SendInput ----
user32 = ctypes.WinDLL("user32", use_last_error=True)

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]
class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]
class INPUT(ctypes.Structure):
    class U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]
    _fields_ = [("type", wintypes.DWORD), ("u", U)]

def send(*inputs):
    arr = (INPUT * len(inputs))(*inputs)
    n = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if n != len(inputs):
        raise OSError(f"SendInput {n}/{len(inputs)} err={ctypes.get_last_error()}")

def mouse(flags, data=0):
    i = INPUT(); i.type = 0; i.u.mi.dwFlags = flags; i.u.mi.mouseData = data; i.u.mi.dwExtraInfo = 0xD00B5EED; return i

def key(vk, up=False):
    i = INPUT(); i.type = 1; i.u.ki.wVk = vk; i.u.ki.dwFlags = 2 if up else 0; i.u.ki.dwExtraInfo = 0xD00B5EED; return i

def move_click(x, y, right=False):
    user32.SetCursorPos(x, y); time.sleep(0.3)
    send(mouse(0x0008 if right else 0x0002)); time.sleep(0.15)
    send(mouse(0x0010 if right else 0x0004)); time.sleep(0.5)

def set_clipboard(text):
    CF_UNICODETEXT = 13
    user32.OpenClipboard(None); user32.EmptyClipboard()
    buf = ctypes.create_unicode_buffer(text)
    k32 = ctypes.WinDLL("kernel32")
    k32.GlobalAlloc.restype = ctypes.c_void_p; k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    h = k32.GlobalAlloc(0x0042, ctypes.sizeof(buf))
    p = k32.GlobalLock(h)
    ctypes.memmove(p, buf, ctypes.sizeof(buf))
    k32.GlobalUnlock(ctypes.c_void_p(h))
    user32.SetClipboardData.argtypes=[ctypes.c_uint, ctypes.c_void_p]; user32.SetClipboardData(CF_UNICODETEXT, ctypes.c_void_p(h)); user32.CloseClipboard()

def windows_of_pid(pid):
    out = []
    CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        p = wintypes.DWORD(); user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(256); user32.GetClassNameW(hwnd, buf, 256)
            out.append((hwnd, buf.value))
        return True
    user32.EnumWindows(CB(cb), 0)
    return out

def check(name, fn, timeout=8):
    t0 = time.time(); last = None
    while time.time() - t0 < timeout:
        try:
            last = fn()
            if last:
                results[name] = f"PASS ({last})"; print(name, results[name], flush=True); return
        except Exception as e:
            last = repr(e)
        time.sleep(0.5)
    results[name] = f"FAIL (last={last})"; print(name, results[name], flush=True)


def main():
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    page_url = f"http://127.0.0.1:{srv.server_address[1]}/"
    env = dict(os.environ, MOLTSKIN_DATA_DIR=str(DATA),
               MOLTSKIN_CHROMIUM_BINARY=str(APP / "Browser/chrome.exe"))
    DATA.mkdir(parents=True, exist_ok=True)
    panel = subprocess.Popen([str(APP / "python/python.exe"), "-m", "uvicorn",
        "moltskin.services.core.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=str(APP), env=env, stdout=open("e2e-panel.log", "w"), stderr=subprocess.STDOUT)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(BASE + "/api/v1/health", timeout=3); break
            except Exception: time.sleep(2)
        token = (DATA / "api.token").read_text().strip()
        ids = []
        for name in ("sync-master", "sync-slave"):
            d = api("POST", "/api/v1/profiles", {"name": name}, token)
            pid = (d.get("data") or d)["id"]; ids.append(pid)
            api("POST", f"/api/v1/profiles/{pid}/launch", {}, token)
            print("launched", name, pid, flush=True)
        time.sleep(10)
        for pid in ids:
            api("POST", f"/api/v1/profiles/{pid}/pages/navigate", {"url": page_url}, token)
        time.sleep(3)
        master, slave = ids
        st = api("POST", "/api/v1/synchronizer/start",
                 {"master_profile_id": master, "follower_profile_ids": [slave],
                  "sync_mode": "full", "arrange_layout": "unify",
                  "screen_width": 1280, "screen_height": 800}, token)
        print("sync start:", json.dumps(st)[:500], flush=True)
        time.sleep(3)
        status = api("GET", "/api/v1/synchronizer/status", token=token)["data"]
        print("status:", json.dumps(status.get("win32"))[:500], flush=True)
        mpid = status["win32"]["master_pid"]
        wins = [(h, c) for h, c in windows_of_pid(mpid) if "Chrome_WidgetWin" in c]
        print("master windows:", wins, flush=True)
        hwnd = wins[0][0]
        user32.ShowWindow(hwnd, 9); user32.SetForegroundWindow(hwnd); time.sleep(1)

        def screen_xy(expr):
            v = ev(master, expr, token)
            return int(v["x"]), int(v["y"])
        btn = screen_xy("(()=>{const r=document.getElementById('b').getBoundingClientRect();"
                        "return {x:screenX+(outerWidth-innerWidth)/2+r.x+r.width/2,"
                        "y:screenY+(outerHeight-innerHeight)+r.y+r.height/2}})()")
        print("btn screen xy", btn, flush=True)
        print("foreground:", user32.GetForegroundWindow(), "master hwnd:", hwnd, flush=True)
        move_click(*btn)
        print("master clicks:", ev(master, "window.__clicks", token), flush=True)
        print("counters after click:", json.dumps(api("GET", "/api/v1/synchronizer/status", token=token)["data"].get("win32"))[:600], flush=True)
        check("click", lambda: ev(slave, "window.__clicks", token))
        # wheel over page center
        user32.SetCursorPos(btn[0] + 200, btn[1] + 200); time.sleep(0.3)
        for _ in range(5):
            send(mouse(0x0800, (-240) & 0xFFFFFFFF)); time.sleep(0.2)
        check("wheel", lambda: ev(slave, "window.scrollY", token))
        # right click
        move_click(btn[0] + 250, btn[1] + 100, right=True)
        check("rightclick_ctx", lambda: ev(slave, "window.__ctx", token))
        send(key(0x1B), key(0x1B, True)); time.sleep(0.5)
        # Ctrl+V into input: click input first (synced), set clipboard, paste on master
        inp = screen_xy("(()=>{const r=document.getElementById('i').getBoundingClientRect();"
                        "return {x:screenX+(outerWidth-innerWidth)/2+r.x+50,"
                        "y:screenY+(outerHeight-innerHeight)-scrollY+r.y+r.height/2}})()")
        # master may have scrolled; scroll both back via evaluate then recompute
        ev(master, "scrollTo(0,0)", token); ev(slave, "scrollTo(0,0)", token); time.sleep(0.5)
        inp = screen_xy("(()=>{const r=document.getElementById('i').getBoundingClientRect();"
                        "return {x:screenX+(outerWidth-innerWidth)/2+r.x+50,"
                        "y:screenY+(outerHeight-innerHeight)+r.y+r.height/2}})()")
        move_click(*inp)
        set_clipboard("paste-e2e-123")
        send(key(0x11), key(0x56), key(0x56, True), key(0x11, True)); time.sleep(0.5)
        check("ctrl_v", lambda: "paste-e2e-123" in str(ev(slave, "document.getElementById('i').value", token)) or None)
        # F12
        send(key(0x7B), key(0x7B, True)); time.sleep(2)
        def devtools():
            # pages API filters non-page targets; read CDP /json/list raw
            port_file = DATA / "profiles" / slave / "DevToolsActivePort"
            print("port file exists:", port_file.exists(), flush=True)
            if port_file.exists():
                port = port_file.read_text().splitlines()[0]
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
                    targets = r.read().decode()
                print("slave targets:", targets[:600], flush=True)
                if "devtools" in targets.lower():
                    return True
            wins = windows_of_pid(api("GET", "/api/v1/synchronizer/status", token=token)["data"]["win32"]["follower_pids"][0])
            print("slave windows:", wins, flush=True)
            return None
        check("f12_devtools", devtools)
        status = api("GET", "/api/v1/synchronizer/status", token=token)["data"]
        print("final counters:", json.dumps(status.get("sync_counters")), flush=True)
        print("final win32:", json.dumps(status.get("win32"))[:800], flush=True)
    finally:
        panel.terminate()
    print("RESULTS:", json.dumps(results, ensure_ascii=False))
    sys.exit(0 if results and all(v.startswith("PASS") for v in results.values()) else 1)


if __name__ == "__main__":
    main()
