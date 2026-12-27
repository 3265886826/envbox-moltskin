"""Subscription proxy pool: parsing, refresh identity, API and speed test."""

from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient

from moltskin.services.core import db, launcher, main, proxy_checker, subscription_proxy as sp
from moltskin.services.core.secret_store import is_encrypted
from moltskin.services.core.security import get_token


CLASH_YAML = """\
proxies:
  - {name: HK, type: ss, server: h.example, port: 8388, cipher: aes-128-gcm, password: pw}
  - {name: "剩余流量：100GB", type: ss, server: real.example, port: 8388, cipher: aes-128-gcm, password: x}
  - {name: "套餐到期：2027-01-01", type: trojan, server: real.example, port: 443, password: x}
  - name: JP
    type: vless
    server: j.example
    port: '443'
    uuid: u1
    tls: true
    flow: xtls-rprx-vision
    reality-opts: {public-key: KEY, short-id: ab}
    client-fingerprint: chrome
  - {name: JP, type: vless, server: j.example, port: 443, uuid: u1, tls: true}
  - {name: HY, type: hysteria2, server: hy.example, port: 443, password: pw, sni: hy.example, obfs: salamander, obfs-password: ob}
  - {name: WS, type: vmess, server: w.example, port: 443, uuid: u2, alterId: 0, cipher: auto, tls: true, network: ws, ws-opts: {path: /ws, headers: {Host: cdn.example}}}
"""


def test_parse_clash_yaml_filters_info_and_dedupes():
    nodes = sp.parse_subscription(CLASH_YAML)
    assert [n.name for n in nodes] == ["HK", "JP", "HY", "WS"]
    jp = nodes[1]
    assert jp.port == 443 and jp.protocol == "vless"
    assert jp.outbound["tls"]["reality"] == {
        "enabled": True, "public_key": "KEY", "short_id": "ab"}
    assert jp.outbound["tls"]["utls"]["fingerprint"] == "chrome"
    assert jp.outbound["flow"] == "xtls-rprx-vision"
    hy = nodes[2]
    assert hy.outbound["type"] == "hysteria2"
    assert hy.outbound["obfs"] == {"type": "salamander", "password": "ob"}
    assert nodes[3].outbound["transport"] == {
        "type": "ws", "path": "/ws", "headers": {"Host": "cdn.example"}}


def test_parse_base64_urlsafe_no_padding_links():
    raw = (
        "STATUS=ok\nREMARKS=x\n"
        "anytls://pw@a.example:443?sni=a.example#AT\n"
        "trojan://pw@b.example:443#T\n"
        "socks5://u:p@127.0.0.1:10808#L\n"
    )
    enc = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    nodes = sp.parse_subscription(enc)
    assert [n.protocol for n in nodes] == ["anytls", "trojan", "socks5"]
    assert nodes[2].outbound["username"] == "u"


def test_parse_hysteria2_and_vless_reality_links():
    hy = sp.parse_link(
        "hysteria2://pw@a.example:20000-30000?sni=a.example&insecure=1"
        "&obfs=salamander&obfs-password=ob#HY2")
    assert hy is not None and hy.protocol == "hysteria2" and hy.port == 20000
    assert hy.outbound["server_ports"] == ["20000:30000"]
    assert hy.outbound["tls"]["insecure"] is True
    assert hy.outbound["obfs"]["password"] == "ob"

    vl = sp.parse_link(
        "vless://uuid-1@h.example:443?security=reality&pbk=KEY&sid=ab"
        "&flow=xtls-rprx-vision&type=grpc&serviceName=svc#JP")
    assert vl is not None
    assert vl.outbound["tls"]["reality"]["public_key"] == "KEY"
    assert vl.outbound["tls"]["utls"]["fingerprint"] == "chrome"
    assert vl.outbound["transport"] == {"type": "grpc", "service_name": "svc"}


def test_parse_ss_vmess_tuic_links():
    ss = sp.parse_link("ss://YWVzLTI1Ni1nY206cGFzcw@example.com:8388#HK1")
    assert ss is not None and ss.outbound["method"] == "aes-256-gcm"
    vmess_payload = base64.b64encode(json.dumps({
        "ps": "VM", "add": "v.example", "port": "443", "id": "uuid",
        "aid": "0", "scy": "auto", "net": "ws", "path": "/p",
        "host": "cdn.example", "tls": "tls", "sni": "v.example",
    }).encode()).decode()
    vm = sp.parse_link(f"vmess://{vmess_payload}")
    assert vm is not None and vm.name == "VM"
    assert vm.outbound["transport"]["path"] == "/p"
    tuic = sp.parse_link("tuic://uuid:pass@t.example:443?sni=t.example#TU")
    assert tuic is not None and tuic.outbound["uuid"] == "uuid"
    assert tuic.outbound["tls"]["alpn"] == ["h3"]


def test_info_nodes_and_bad_content():
    assert sp.is_info_node("剩余流量：100GB", "real.example")
    assert sp.is_info_node("官网 example.com", "real.example")
    assert not sp.is_info_node("JP日本专线-0.1倍率", "real.example")
    assert not sp.is_info_node("HK大流量专线", "real.example")
    with pytest.raises(sp.SubscriptionProxyError, match="网页"):
        sp.parse_subscription("<html>login</html>")
    with pytest.raises(sp.SubscriptionProxyError):
        sp.parse_subscription("")
    with pytest.raises(sp.SubscriptionProxyError, match="proxy-providers"):
        sp.parse_subscription("proxy-providers:\n  a: {type: http, url: x}\n")


def test_format_sub_info():
    info = sp.format_sub_info(
        "upload=1000000000; download=2000000000; total=100000000000; expire=1893456000",
        now=1767225600,
    )
    assert info.startswith("已用 3.0GB / 共 100.0GB")
    assert "天后到期" in info
    assert sp.format_sub_info("") == ""


def test_plan_refresh_keeps_bound_ids():
    existing = [
        {"id": "a", "name": "A", "server": "a.example", "port": 443, "bound": True},
        {"id": "b", "name": "B", "server": "b.example", "port": 443, "bound": False},
        {"id": "c", "name": "C", "server": "c.example", "port": 443, "bound": True},
    ]
    nodes = [
        sp.Node("A", "trojan", "a.example", 443, {"type": "trojan"}),
        sp.Node("D", "trojan", "d.example", 443, {"type": "trojan"}),
    ]
    plan = sp.plan_subscription_refresh(existing, nodes)
    assert [pid for pid, _ in plan["update"]] == ["a"]
    assert [n.name for n in plan["insert"]] == ["D"]
    assert plan["delete_ids"] == ["b"]
    assert plan["detach_ids"] == ["c"]


def test_fetch_subscription_retries_user_agents(monkeypatch):
    monkeypatch.setattr(sp, "_local_proxy_fallbacks", lambda: [])
    seen_uas = []
    body = base64.b64encode(b"trojan://pw@b.example:443#T").decode()

    class FakeResponse:
        def __init__(self, text, headers=None):
            self.status_code = 200
            self.content = text.encode()
            self.headers = headers or {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen_uas.append(kwargs["headers"]["User-Agent"])

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url):
            if len(seen_uas) == 1:
                return FakeResponse("<html>blocked</html>")
            return FakeResponse(body, {
                "subscription-userinfo": "upload=0; download=1000000000; total=10000000000",
            })

    monkeypatch.setattr(sp.httpx, "Client", FakeClient)
    nodes, info = sp.fetch_subscription("https://sub.example/link?token=secret")
    assert [n.name for n in nodes] == ["T"]
    assert seen_uas[0].startswith("clash.meta")
    assert seen_uas[1].startswith("v2rayN")
    assert "已用 1.0GB" in info


@pytest.fixture
def client(data_dir):
    db.init_db()
    headers = {"Authorization": f"Bearer {get_token()}"}
    with TestClient(main.app, headers=headers) as api:
        yield api


def _import_content(client, text, name="我的机场"):
    return client.post(
        "/api/v1/proxies/subscription/content", json={"text": text, "name": name}
    ).raise_for_status().json()["data"]


def test_subscription_api_refresh_keeps_bound_id_and_delete_keeps_bound(client):
    v1 = "trojan://pw1@a.example:443#NodeA\ntrojan://pw@b.example:443#NodeB\n"
    data = _import_content(client, v1)
    assert data["total"] == 2 and data["added"] == 2
    proxies = client.get("/api/v1/proxies").raise_for_status().json()["data"]
    by_name = {p["name"]: p for p in proxies}
    assert by_name["NodeA"]["node_protocol"] == "trojan"
    assert by_name["NodeA"]["source"] == "subscription"
    assert by_name["NodeA"]["subscription_name"] == "我的机场"
    assert (by_name["NodeA"]["protocol"], by_name["NodeA"]["host"],
            by_name["NodeA"]["port"]) == ("socks5", "127.0.0.1", 1)
    with db.session() as conn:
        row = conn.execute("SELECT node_json FROM proxies WHERE id=?",
                           (by_name["NodeA"]["id"],)).fetchone()
    assert is_encrypted(row["node_json"]) and "pw1" not in row["node_json"]

    profile = client.post("/api/v1/profiles", json={
        "name": "sub-env", "engine": "chromium",
        "proxy_id": by_name["NodeA"]["id"],
    }).raise_for_status().json()["data"]

    # Refresh: NodeA same identity (password rotated), NodeB gone, NodeC new.
    v2 = "trojan://pw2@a.example:443#NodeA\nhysteria2://pw@c.example:443#NodeC\n"
    data = _import_content(client, v2)
    assert data["updated"] == 1 and data["added"] == 1 and data["removed"] == 1
    proxies = client.get("/api/v1/proxies").raise_for_status().json()["data"]
    by_name = {p["name"]: p for p in proxies}
    assert "NodeB" not in by_name
    assert by_name["NodeC"]["node_protocol"] == "hysteria2"
    with db.session() as conn:
        bound = conn.execute("SELECT proxy_id FROM profiles WHERE id=?",
                             (profile["id"],)).fetchone()["proxy_id"]
    assert bound == by_name["NodeA"]["id"]

    subs = client.get("/api/v1/proxies/subscriptions").raise_for_status().json()["data"]
    assert len(subs) == 1 and subs[0]["node_count"] == 2 and subs[0]["has_url"] is False
    assert "url" not in subs[0]

    deleted = client.delete(
        f"/api/v1/proxies/subscriptions/{subs[0]['id']}").raise_for_status().json()["data"]
    assert deleted["nodes_deleted"] == 1 and deleted["kept_bound"] == 1
    proxies = client.get("/api/v1/proxies").raise_for_status().json()["data"]
    assert [p["name"] for p in proxies] == ["NodeA"]
    assert proxies[0]["subscription_name"] is None


def test_check_subscription_node_real_latency_and_failure(data_dir, monkeypatch):
    db.init_db()
    node = sp.Node("A", "trojan", "a.example", 443,
                   {"type": "trojan", "server": "a.example", "server_port": 443,
                    "password": "pw", "tls": {"enabled": True, "server_name": "a.example"}})
    proxy = {"id": "px1", "node_json": sp.encode_node_json(node)}

    class FakeHandle:
        socks_url = "socks5://127.0.0.1:1080"
        closed = False

        def close(self):
            self.closed = True

    handle = FakeHandle()
    monkeypatch.setattr(sp, "start_singbox", lambda outbound, tag="node", relay_url=None: handle)

    class FakeResponse:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload
            self.text = text

        def raise_for_status(self):
            assert self.status_code < 400

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            assert kwargs["proxy"] == "socks5://127.0.0.1:1080"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url):
            if "generate_204" in url:
                return FakeResponse(204)
            return FakeResponse(200, {
                "ip": "203.0.113.9", "country": "JP",
                "timezone": "Asia/Tokyo", "loc": "35.6,139.7",
            }, text='{"ip": "203.0.113.9"}')

    monkeypatch.setattr(proxy_checker.httpx, "Client", FakeClient)
    result = proxy_checker.check_subscription_node(proxy)
    assert result["status"] in ("ok", "slow")
    assert result["exit_ip"] == "203.0.113.9"
    assert result["country"] == "JP" and result["timezone"] == "Asia/Tokyo"
    assert result["latency_ms"] is not None and result["latency_ms"] >= 1
    assert handle.closed

    def boom(outbound, tag="node", relay_url=None):
        raise sp.SubscriptionProxyError("代理转发启动失败：boom")

    monkeypatch.setattr(sp, "start_singbox", boom)
    failed = proxy_checker.check_subscription_node(proxy)
    assert failed["status"] == "failed"
    assert failed["latency_ms"] is None
    assert "boom" in failed["error"]


def test_close_bridge_stops_singbox():
    class FakeSingBox:
        closed = False

        def close(self):
            self.closed = True

    fake = FakeSingBox()
    launcher._active_singbox["ss_test"] = fake
    launcher._close_bridge("ss_test")
    assert fake.closed
    assert "ss_test" not in launcher._active_singbox


def test_singbox_assets_pinned():
    filename, sha = sp._SINGBOX_ASSETS[("windows", "amd64")]
    assert filename == "sing-box-1.12.24-windows-amd64.zip"
    assert sha == "41b9cc397ca6a0b364b3ac7abb6ce4fcc2fd925fde11b99e68441176a7014d0a"
    assert ("linux", "amd64") in sp._SINGBOX_ASSETS
    assert ("darwin", "arm64") in sp._SINGBOX_ASSETS


def test_subscription_url_import_encrypts_url_and_refreshes(client, monkeypatch):
    from moltskin.services.routers import proxies as proxies_router

    nodes = sp.parse_subscription("trojan://pw@a.example:443#NodeA")
    monkeypatch.setattr(
        proxies_router.subscription_proxy, "fetch_subscription",
        lambda url: (nodes, "已用 1.0GB / 共 10.0GB"),
    )
    resp = client.post("/api/v1/proxies/subscription", json={
        "url": "https://sub.example/link?token=TOPSECRET", "name": "机场A",
    }).raise_for_status()
    assert "TOPSECRET" not in resp.text
    data = resp.json()["data"]
    assert data["total"] == 1 and data["info"].startswith("已用")
    with db.session() as conn:
        row = conn.execute("SELECT url_enc FROM subscriptions WHERE name='机场A'").fetchone()
        logs = conn.execute("SELECT group_concat(detail) FROM logs").fetchone()[0] or ""
    assert is_encrypted(row["url_enc"]) and "TOPSECRET" not in row["url_enc"]
    assert "TOPSECRET" not in logs
    subs = client.get("/api/v1/proxies/subscriptions").raise_for_status().json()["data"]
    assert subs[0]["has_url"] is True and "TOPSECRET" not in json.dumps(subs)
    refreshed = client.post(
        f"/api/v1/proxies/subscriptions/{subs[0]['id']}/refresh"
    ).raise_for_status().json()["data"]
    assert refreshed["total"] == 1 and refreshed["updated"] == 1


def test_check_batch_includes_subscription_nodes(client, monkeypatch):
    _import_content(client, "trojan://pw@a.example:443#NodeA")
    proxies = client.get("/api/v1/proxies").raise_for_status().json()["data"]
    monkeypatch.setattr(proxy_checker, "check_subscription_node", lambda proxy, channel=None: {
        "status": "ok", "exit_ip": "203.0.113.9", "country": "JP", "region": None,
        "city": None, "timezone": "Asia/Tokyo", "locale": "ja-JP", "latitude": 35.6,
        "longitude": 139.7, "latency_ms": 88, "error": None,
    })
    results = client.post("/api/v1/proxies/check-batch", json={
        "ids": [proxies[0]["id"]],
    }).raise_for_status().json()["data"]
    assert results[0]["status"] == "ok" and results[0]["latency_ms"] == 88
    after = client.get("/api/v1/proxies").raise_for_status().json()["data"]
    assert after[0]["status"] == "ok" and after[0]["exit_ip"] == "203.0.113.9"


def test_info_node_permanent_traffic_and_labels():
    assert sp.is_info_node("永久流量:75.1G", "real.example")
    assert sp.is_info_node("流量：100GB", "real.example")
    assert sp.is_info_node("余额：10元", "real.example")
    assert not sp.is_info_node("HK大流量专线", "real.example")
    assert not sp.is_info_node("香港·AWS·1倍消耗", "real.example")
    nodes = sp.parse_subscription(
        "vless://u@a.example:443?security=reality&pbk=K&sid=ab#永久流量:75.1G\n"
        "vless://u@b.example:443?security=reality&pbk=K&sid=ab#日本一区")
    assert [n.name for n in nodes] == ["日本一区"]


def test_vless_ws_early_data_and_flow_normalization():
    vl = sp.parse_link(
        "vless://u@h.example:443?security=tls&type=ws&path=%2Fws%3Fed%3D2048"
        "&host=cdn.example&flow=xtls-rprx-vision&packetEncoding=xudp#WS")
    assert vl is not None
    assert vl.outbound["transport"] == {
        "type": "ws", "path": "/ws", "max_early_data": 2048,
        "early_data_header_name": "Sec-WebSocket-Protocol",
        "headers": {"Host": "cdn.example"}}
    assert "flow" not in vl.outbound
    assert vl.outbound["packet_encoding"] == "xudp"
    xh = sp.parse_link("vless://u@h.example:443?security=tls&type=xhttp#XH")
    assert xh is not None and xh.outbound["transport"] == {"type": "xhttp"}


def test_singbox_config_relay_detour():
    cfg = sp.singbox_config(1080, {"type": "vless", "server": "a.example",
                                   "server_port": 443, "uuid": "u"},
                            relay_url="http://127.0.0.1:7897")
    assert cfg["outbounds"][0]["detour"] == "relay"
    assert cfg["outbounds"][1] == {"type": "http", "tag": "relay",
                                   "server": "127.0.0.1", "server_port": 7897}
    direct = sp.singbox_config(1080, {"type": "vless"})
    assert "detour" not in direct["outbounds"][0]
    assert sp.relay_outbound("socks5://u:p@127.0.0.1:10808")["type"] == "socks"
    assert sp.relay_outbound("not a url") is None
