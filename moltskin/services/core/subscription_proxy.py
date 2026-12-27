"""订阅代理池：Clash YAML / base64 分享链接解析为 sing-box outbound，
并负责 sing-box 内核按需下载（SHA256 校验）与本地 SOCKS 入站进程管理。

移植自旧 EnvBox ``src-tauri/src/proxy.rs`` + ``lib.rs`` 的订阅拉取/启动逻辑。
订阅链接与节点凭据只以加密形式落库（secret_store），绝不写日志。
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import re
import socket
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from typing import Any, Callable
from urllib.parse import unquote_plus
import zipfile

import httpx

from . import config
from .secret_store import decrypt, encrypt

log = logging.getLogger(__name__)

SINGBOX_VERSION = "1.12.24"
# (system, machine) -> (release asset, sha256). Windows hash matches the old
# EnvBox build; the rest were computed from the official GitHub release assets.
_SINGBOX_ASSETS: dict[tuple[str, str], tuple[str, str]] = {
    ("windows", "amd64"): (
        f"sing-box-{SINGBOX_VERSION}-windows-amd64.zip",
        "41b9cc397ca6a0b364b3ac7abb6ce4fcc2fd925fde11b99e68441176a7014d0a",
    ),
    ("linux", "amd64"): (
        f"sing-box-{SINGBOX_VERSION}-linux-amd64.tar.gz",
        "447d64c223808420e8ed2778d486239d374eb8d64d8e7d30c8fc536566be74b5",
    ),
    ("linux", "arm64"): (
        f"sing-box-{SINGBOX_VERSION}-linux-arm64.tar.gz",
        "4be69d5e40e554d3e2034280a9babe4bb87eedd27f34118ad16adad4faaf3f1b",
    ),
    ("darwin", "amd64"): (
        f"sing-box-{SINGBOX_VERSION}-darwin-amd64.tar.gz",
        "df1a1df094aef7783405b31c2c10c375433bc7fef367d2e1836c18c9d81965e7",
    ),
    ("darwin", "arm64"): (
        f"sing-box-{SINGBOX_VERSION}-darwin-arm64.tar.gz",
        "74327e8cf7a78c584857a2214d0cfb4b0f29abcde8a063730723236117911b41",
    ),
}
_SINGBOX_RELEASE_BASE = f"https://github.com/SagerNet/sing-box/releases/download/v{SINGBOX_VERSION}"

SUBSCRIPTION_USER_AGENTS = (
    "clash.meta/1.19.15",
    "v2rayN/7.13",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)
_MAX_SUBSCRIPTION_BYTES = 8 * 1024 * 1024


class SubscriptionProxyError(ValueError):
    """订阅解析/拉取/sing-box 启动失败（消息可直接展示给用户，不含凭据）。"""


@dataclass
class Node:
    name: str
    protocol: str
    server: str
    port: int
    outbound: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, int]:
        """Refresh identity: name + server + port (keeps bound proxy ids)."""
        return (self.name, self.server, self.port)


# --------------------------------------------------------------------------
# Parsing helpers (ported from proxy.rs)
# --------------------------------------------------------------------------

def b64_flex(text: str) -> bytes | None:
    """Decode standard/urlsafe base64 with or without padding."""
    clean = re.sub(r"\s+", "", text or "")
    if not clean:
        return None
    padded = clean + "=" * (-len(clean) % 4)
    for altchars in (None, b"-_"):
        try:
            return base64.b64decode(padded, altchars=altchars, validate=False)
        except (binascii.Error, ValueError):
            continue
    return None


def _pct(text: str) -> str:
    return unquote_plus(text or "")


def _query(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (text or "").split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[_pct(k)] = _pct(v)
    return out


def _split_host_port_raw(text: str) -> tuple[str, str, str] | None:
    """Split ``user@host:port`` / ``host:port`` (bracketed IPv6 supported).

    Returns (user, host, port_text); port_text may be a range for hysteria2.
    """
    if "@" in text:
        user, hp = text.rsplit("@", 1)
        user = _pct(user)
    else:
        user, hp = "", text
    if hp.startswith("["):
        end = hp.find("]:")
        if end < 0:
            return None
        host, port_text = hp[1:end], hp[end + 2:]
    else:
        if ":" not in hp:
            return None
        host, port_text = hp.rsplit(":", 1)
    port_text = port_text.strip().rstrip("/")
    if not host or not port_text:
        return None
    return user, host, port_text


def _split_host_port(text: str) -> tuple[str, str, int] | None:
    raw = _split_host_port_raw(text)
    if raw is None:
        return None
    user, host, port_text = raw
    try:
        port = int(port_text)
    except ValueError:
        return None
    if not 1 <= port <= 65535:
        return None
    return user, host, port


def _port_ranges(port_text: str) -> tuple[int, list[str]]:
    """Parse hysteria2 port / port-hopping spec like ``443,20000-30000``."""
    ranges: list[str] = []
    first = 0
    for part in re.split(r"[,;]", port_text or ""):
        part = part.strip()
        m = re.fullmatch(r"(\d+)(?:[-:](\d+))?", part)
        if not m:
            continue
        lo = int(m.group(1))
        if not 1 <= lo <= 65535:
            continue
        if not first:
            first = lo
        if m.group(2):
            hi = int(m.group(2))
            if lo < hi <= 65535:
                ranges.append(f"{lo}:{hi}")
    return first, ranges


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes")


def _tls_obj(server: str, q: dict[str, str]) -> dict[str, Any] | None:
    sec = (q.get("security") or "").lower()
    if sec not in ("tls", "reality"):
        return None
    tls: dict[str, Any] = {"enabled": True, "server_name": q.get("sni") or server}
    if _truthy(q.get("allowInsecure")) or _truthy(q.get("insecure")):
        tls["insecure"] = True
    if q.get("fp") or sec == "reality":
        # sing-box Reality requires a uTLS fingerprint; default to chrome.
        tls["utls"] = {"enabled": True, "fingerprint": q.get("fp") or "chrome"}
    if q.get("alpn"):
        tls["alpn"] = [a.strip() for a in q["alpn"].split(",") if a.strip()]
    if sec == "reality":
        tls["reality"] = {
            "enabled": True,
            "public_key": q.get("pbk") or "",
            "short_id": q.get("sid") or "",
        }
    return tls


def _ws_transport(path: str) -> dict[str, Any]:
    """WS transport; Clash encodes early data as ``path?ed=2048`` which
    sing-box needs as max_early_data, not as a literal query string."""
    clean, _, query = (path or "/").partition("?")
    transport: dict[str, Any] = {"type": "ws", "path": clean or "/"}
    for part in query.split("&"):
        if part.startswith("ed="):
            try:
                early = int(part[3:])
            except ValueError:
                early = 0
            if early > 0:
                transport["max_early_data"] = early
                transport["early_data_header_name"] = "Sec-WebSocket-Protocol"
    return transport


def _transport_obj(q: dict[str, str]) -> dict[str, Any] | None:
    net = (q.get("type") or q.get("net") or "").lower()
    if net == "ws":
        transport = _ws_transport(q.get("path") or "/")
        if q.get("host"):
            transport["headers"] = {"Host": q["host"]}
        return transport
    if net == "grpc":
        return {"type": "grpc", "service_name": q.get("serviceName") or q.get("path") or ""}
    if net == "httpupgrade":
        return {"type": "httpupgrade", "path": q.get("path") or "/", "host": q.get("host") or ""}
    if net in ("h2", "http"):
        transport = {"type": "http", "path": q.get("path") or "/"}
        if q.get("host"):
            transport["host"] = [h.strip() for h in q["host"].split(",") if h.strip()]
        return transport
    return None


def _name_or_endpoint(frag: str, host: str, port: int) -> str:
    return frag.strip() or f"{host}:{port}"


def parse_link(line: str) -> Node | None:
    """Parse one share link (ss/vmess/vless/trojan/hysteria2/tuic/anytls/…)."""
    line = (line or "").strip()
    if "://" not in line:
        return None
    scheme, rest = line.split("://", 1)
    scheme = scheme.strip().lower()
    if "#" in rest:
        main, frag = rest.split("#", 1)
        frag = _pct(frag)
    else:
        main, frag = rest, ""
    if "?" in main:
        main, qs_text = main.split("?", 1)
        qs = _query(qs_text)
    else:
        qs = {}

    if scheme == "ss":
        if "@" in main:
            user_b64, hp = main.rsplit("@", 1)
            decoded = b64_flex(user_b64)
            user = decoded.decode("utf-8", "replace") if decoded else _pct(user_b64)
            split = _split_host_port(hp)
            if split is None or ":" not in user:
                return None
            _, host, port = split
            method, password = user.split(":", 1)
        else:
            decoded = b64_flex(main)
            if not decoded:
                return None
            split = _split_host_port(decoded.decode("utf-8", "replace"))
            if split is None or ":" not in split[0]:
                return None
            user, host, port = split
            method, password = user.split(":", 1)
        outbound: dict[str, Any] = {
            "type": "shadowsocks", "server": host, "server_port": port,
            "method": method, "password": password,
        }
        plugin = qs.get("plugin") or ""
        if plugin:
            name_part, _, opts = plugin.partition(";")
            outbound["plugin"] = name_part
            if opts:
                outbound["plugin_opts"] = opts
        return Node(_name_or_endpoint(frag, host, port), "ss", host, port, outbound)

    if scheme == "vmess":
        decoded = b64_flex(main)
        if not decoded:
            return None
        try:
            v = json.loads(decoded.decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(v, dict) or not v.get("add"):
            return None
        host = str(v["add"])
        try:
            port = int(v.get("port") or 0)
        except (TypeError, ValueError):
            return None
        if not 1 <= port <= 65535:
            return None
        q: dict[str, str] = {}
        if str(v.get("tls") or "").lower() == "tls":
            q["security"] = "tls"
        for src, dst in (("sni", "sni"), ("net", "type"), ("path", "path"), ("host", "host")):
            if v.get(src):
                q[dst] = str(v[src])
        try:
            alter_id = int(v.get("aid") or 0)
        except (TypeError, ValueError):
            alter_id = 0
        outbound = {
            "type": "vmess", "server": host, "server_port": port,
            "uuid": str(v.get("id") or ""),
            "security": str(v.get("scy") or "auto"),
            "alter_id": alter_id,
        }
        if (tls := _tls_obj(host, q)) is not None:
            outbound["tls"] = tls
        if (transport := _transport_obj(q)) is not None:
            outbound["transport"] = transport
        name = str(v.get("ps") or "").strip() or frag.strip() or host
        return Node(name, "vmess", host, port, outbound)

    if scheme in ("vless", "trojan"):
        split = _split_host_port(main)
        if split is None:
            return None
        user, host, port = split
        outbound = (
            {"type": "vless", "server": host, "server_port": port, "uuid": user}
            if scheme == "vless"
            else {"type": "trojan", "server": host, "server_port": port, "password": user}
        )
        if qs.get("flow"):
            outbound["flow"] = qs["flow"]
        if qs.get("packetEncoding"):
            outbound["packet_encoding"] = qs["packetEncoding"]
        q = dict(qs)
        if scheme == "trojan" and "security" not in q:
            q["security"] = "tls"
        if (tls := _tls_obj(host, q)) is not None:
            outbound["tls"] = tls
        if (transport := _transport_obj(q)) is not None:
            outbound["transport"] = transport
        elif (qs.get("type") or "").lower() == "xhttp":
            outbound["transport"] = {"type": "xhttp"}
        _normalize_outbound(outbound)
        return Node(_name_or_endpoint(frag, host, port), scheme, host, port, outbound)

    if scheme in ("hysteria2", "hy2"):
        raw = _split_host_port_raw(main)
        if raw is None:
            return None
        user, host, port_text = raw
        port, ranges = _port_ranges(port_text)
        if not port:
            return None
        outbound = {
            "type": "hysteria2", "server": host, "server_port": port, "password": user,
            "tls": {
                "enabled": True,
                "server_name": qs.get("sni") or host,
                "insecure": _truthy(qs.get("insecure")) or _truthy(qs.get("allowInsecure")),
            },
        }
        if ranges:
            outbound["server_ports"] = ranges
        if qs.get("obfs"):
            outbound["obfs"] = {"type": qs["obfs"], "password": qs.get("obfs-password") or ""}
        for src, dst in (("up", "up_mbps"), ("down", "down_mbps")):
            m = re.search(r"\d+", qs.get(src) or "")
            if m:
                outbound[dst] = int(m.group())
        return Node(_name_or_endpoint(frag, host, port), "hysteria2", host, port, outbound)

    if scheme == "tuic":
        split = _split_host_port(main)
        if split is None:
            return None
        user, host, port = split
        uuid, _, password = user.partition(":")
        outbound = {
            "type": "tuic", "server": host, "server_port": port,
            "uuid": uuid, "password": password,
            "congestion_control": qs.get("congestion_control") or "bbr",
            "tls": {
                "enabled": True,
                "server_name": qs.get("sni") or host,
                "insecure": _truthy(qs.get("insecure")) or _truthy(qs.get("allowInsecure")),
                "alpn": [a.strip() for a in (qs.get("alpn") or "h3").split(",") if a.strip()],
            },
        }
        if qs.get("udp_relay_mode"):
            outbound["udp_relay_mode"] = qs["udp_relay_mode"]
        return Node(_name_or_endpoint(frag, host, port), "tuic", host, port, outbound)

    if scheme == "anytls":
        split = _split_host_port(main)
        if split is None:
            return None
        user, host, port = split
        outbound = {
            "type": "anytls", "server": host, "server_port": port, "password": user,
            "tls": {
                "enabled": True,
                "server_name": qs.get("sni") or host,
                "insecure": _truthy(qs.get("insecure")) or _truthy(qs.get("allowInsecure")),
            },
        }
        return Node(_name_or_endpoint(frag, host, port), "anytls", host, port, outbound)

    if scheme == "hysteria":
        split = _split_host_port(main)
        if split is None:
            return None
        user, host, port = split
        outbound = {
            "type": "hysteria", "server": host, "server_port": port,
            "auth_str": user or qs.get("auth") or "",
            "tls": {
                "enabled": True,
                "server_name": qs.get("peer") or qs.get("sni") or host,
                "insecure": _truthy(qs.get("insecure")) or _truthy(qs.get("allowInsecure")),
            },
        }
        for src, dst in (("upmbps", "up_mbps"), ("downmbps", "down_mbps")):
            m = re.search(r"\d+", qs.get(src) or "")
            if m:
                outbound[dst] = int(m.group())
        if qs.get("obfs"):
            outbound["obfs"] = qs["obfs"]
        return Node(_name_or_endpoint(frag, host, port), "hysteria", host, port, outbound)

    if scheme in ("socks", "socks5", "http", "https"):
        split = _split_host_port(main)
        if split is None:
            return None
        user, host, port = split
        username, _, password = user.partition(":")
        outbound = {
            "type": "socks" if scheme.startswith("socks") else "http",
            "server": host, "server_port": port,
        }
        if username:
            outbound["username"] = username
            outbound["password"] = password
        if scheme == "https":
            outbound["tls"] = {"enabled": True, "server_name": host}
        return Node(_name_or_endpoint(frag, host, port), scheme, host, port, outbound)

    return None


def _clash_str(p: dict[str, Any], key: str) -> str:
    value = p.get(key)
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _clash_node(p: Any) -> Node | None:
    if not isinstance(p, dict):
        return None
    ty = str(p.get("type") or "").strip().lower()
    host = str(p.get("server") or "").strip()
    if not ty or not host:
        return None
    name = str(p.get("name") or ty).strip() or ty
    try:
        port = int(p.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    ranges: list[str] = []
    if ty == "hysteria2" and p.get("ports"):
        first, ranges = _port_ranges(str(p["ports"]).replace("/", ","))
        port = port or first
    if not 1 <= port <= 65535:
        return None
    s = lambda k: _clash_str(p, k)  # noqa: E731
    truthy = lambda k: _truthy(p.get(k))  # noqa: E731

    if ty == "ss":
        outbound: dict[str, Any] = {"type": "shadowsocks", "server": host, "server_port": port,
                                    "method": s("cipher"), "password": s("password")}
    elif ty == "vmess":
        try:
            alter_id = int(p.get("alterId") or 0)
        except (TypeError, ValueError):
            alter_id = 0
        outbound = {"type": "vmess", "server": host, "server_port": port, "uuid": s("uuid"),
                    "security": s("cipher") or "auto", "alter_id": alter_id}
    elif ty == "vless":
        outbound = {"type": "vless", "server": host, "server_port": port, "uuid": s("uuid")}
        if s("flow"):
            outbound["flow"] = s("flow")
        if s("packet-encoding"):
            outbound["packet_encoding"] = s("packet-encoding")
    elif ty == "trojan":
        outbound = {"type": "trojan", "server": host, "server_port": port, "password": s("password")}
    elif ty == "hysteria2":
        outbound = {"type": "hysteria2", "server": host, "server_port": port, "password": s("password")}
        if ranges:
            outbound["server_ports"] = ranges
        if s("obfs"):
            outbound["obfs"] = {"type": s("obfs"), "password": s("obfs-password")}
        for src, dst in (("up", "up_mbps"), ("down", "down_mbps")):
            m = re.search(r"\d+", s(src))
            if m:
                outbound[dst] = int(m.group())
    elif ty == "tuic":
        outbound = {"type": "tuic", "server": host, "server_port": port,
                    "uuid": s("uuid"), "password": s("password")}
        if s("congestion-controller"):
            outbound["congestion_control"] = s("congestion-controller")
        if s("udp-relay-mode"):
            outbound["udp_relay_mode"] = s("udp-relay-mode")
    elif ty == "anytls":
        outbound = {"type": "anytls", "server": host, "server_port": port, "password": s("password")}
    elif ty == "hysteria":
        outbound = {"type": "hysteria", "server": host, "server_port": port,
                    "auth_str": s("auth-str") or s("auth_str")}
        for src, dst in (("up", "up_mbps"), ("down", "down_mbps")):
            m = re.search(r"\d+", s(src))
            if m:
                outbound[dst] = int(m.group())
        if s("obfs"):
            outbound["obfs"] = s("obfs")
    elif ty in ("socks5", "socks"):
        outbound = {"type": "socks", "server": host, "server_port": port}
        if s("username"):
            outbound["username"] = s("username")
            outbound["password"] = s("password")
    elif ty == "http":
        outbound = {"type": "http", "server": host, "server_port": port}
        if s("username"):
            outbound["username"] = s("username")
            outbound["password"] = s("password")
        if truthy("tls"):
            outbound["tls"] = {"enabled": True, "server_name": s("sni") or host,
                               "insecure": truthy("skip-cert-verify")}
    else:
        return None

    need_tls = (
        truthy("tls")
        or ty in ("trojan", "hysteria2", "tuic", "anytls", "hysteria")
        or isinstance(p.get("reality-opts"), dict)
    )
    if need_tls and "tls" not in outbound:
        sni = s("sni") or s("servername") or host
        tls: dict[str, Any] = {"enabled": True, "server_name": sni,
                               "insecure": truthy("skip-cert-verify")}
        if s("client-fingerprint") or isinstance(p.get("reality-opts"), dict):
            tls["utls"] = {"enabled": True,
                           "fingerprint": s("client-fingerprint") or "chrome"}
        alpn = p.get("alpn")
        if isinstance(alpn, list) and alpn:
            tls["alpn"] = [str(a) for a in alpn]
        elif ty == "tuic":
            tls["alpn"] = ["h3"]
        reality = p.get("reality-opts")
        if isinstance(reality, dict):
            tls["reality"] = {
                "enabled": True,
                "public_key": str(reality.get("public-key") or ""),
                "short_id": str(reality.get("short-id") or ""),
            }
        outbound["tls"] = tls

    if ty == "ss" and s("plugin"):
        outbound["plugin"] = s("plugin")
        opts = p.get("plugin-opts") if isinstance(p.get("plugin-opts"), dict) else {}
        parts: list[str] = []
        for key in ("mode", "host", "path", "tls", "mux"):
            value = opts.get(key)
            if value is True:
                parts.append(key)
            elif isinstance(value, str) and value:
                parts.append(f"{key}={value}")
        if parts:
            outbound["plugin_opts"] = ";".join(parts)

    network = str(p.get("network") or "").strip().lower()
    if network == "ws":
        opts = p.get("ws-opts") if isinstance(p.get("ws-opts"), dict) else {}
        headers = opts.get("headers") if isinstance(opts.get("headers"), dict) else {}
        transport = _ws_transport(str(opts.get("path") or "/"))
        early = opts.get("max-early-data")
        if isinstance(early, int) and early > 0:
            transport["max_early_data"] = early
            transport["early_data_header_name"] = str(
                opts.get("early-data-header-name") or "Sec-WebSocket-Protocol")
        host_header = headers.get("Host") or headers.get("host")
        if host_header:
            transport["headers"] = {"Host": str(host_header)}
        outbound["transport"] = transport
    elif network == "grpc":
        opts = p.get("grpc-opts") if isinstance(p.get("grpc-opts"), dict) else {}
        outbound["transport"] = {"type": "grpc",
                                 "service_name": str(opts.get("grpc-service-name") or "")}
    elif network in ("h2", "http"):
        opts = p.get("h2-opts") if isinstance(p.get("h2-opts"), dict) else (
            p.get("http-opts") if isinstance(p.get("http-opts"), dict) else {})
        path_value = opts.get("path")
        if isinstance(path_value, list):
            path_value = path_value[0] if path_value else "/"
        transport = {"type": "http", "path": str(path_value or "/")}
        host_value = opts.get("host")
        if isinstance(host_value, list) and host_value:
            transport["host"] = [str(h) for h in host_value]
        elif isinstance(host_value, str) and host_value:
            transport["host"] = [host_value]
        outbound["transport"] = transport
    elif network == "httpupgrade":
        opts = p.get("httpupgrade-opts") if isinstance(p.get("httpupgrade-opts"), dict) else {}
        outbound["transport"] = {"type": "httpupgrade",
                                 "path": str(opts.get("path") or "/"),
                                 "host": str(opts.get("host") or "")}
    elif network == "xhttp":
        # sing-box has no XHTTP transport; keep the node visible but make
        # the checker report the real reason instead of a bare timeout.
        outbound["transport"] = {"type": "xhttp"}
    _normalize_outbound(outbound)
    return Node(name, ty, host, port, outbound)


def _normalize_outbound(outbound: dict[str, Any]) -> None:
    """Fix parameter combos sing-box rejects or silently mishandles."""
    # xtls-rprx-vision flow only works over raw TCP; airports sometimes
    # copy it onto ws/grpc nodes, which then never connect.
    if outbound.get("transport") and outbound.get("flow"):
        outbound.pop("flow", None)
    tls = outbound.get("tls")
    if isinstance(tls, dict) and isinstance(tls.get("reality"), dict):
        # Reality negotiates h2; an airport alpn list starting with
        # http/1.1 breaks the handshake.
        if tls.get("alpn"):
            tls["alpn"] = ["h2"]


_INFO_KEYWORDS = (
    "剩余流量", "永久流量", "总流量", "已用流量", "可用流量", "流量剩余",
    "流量重置", "流量用完", "套餐到期", "订阅到期", "到期时间", "过期时间",
    "剩余天数", "有效期至", "请勿连接", "不要连接", "勿连接", "官网",
    "防失联", "备用域名", "更新订阅", "请更新", "订阅信息", "账户信息",
    "剩余", "到期", "过期", "套餐", "expire", "traffic left",
    "remaining traffic",
)

# Info pseudo-nodes often read like a label + value: 永久流量:75.1G /
# 流量：100GB / 到期：2027-01-01 / 余额：10元. Real nodes that merely
# mention 流量 (HK大流量专线） must survive, so require the label shape.
_INFO_LABEL_RE = re.compile(
    r"(流量|到期|过期|有效期|余额|剩余|总计|已用|可用)\s*[:：]\s*"
    r"[\d.,]+\s*(g|gb|t|tb|m|mb|元|天|%)?",
    re.IGNORECASE,
)
_INFO_PREFIX_RE = re.compile(
    r"^[\s\W_]*(永久|剩余|总|已用|可用)?流量([\s:：\d.,]+(g|gb|t|tb|m|mb)?)?\s*$",
    re.IGNORECASE,
)


def is_info_node(name: str, server: str = "") -> bool:
    """Airports inject pseudo-nodes （剩余流量/永久流量/套餐到期/官网…); match on
    name alone because some give them a real-looking server/port."""
    low = (name or "").lower()
    if any(kw in low for kw in _INFO_KEYWORDS):
        return True
    if _INFO_LABEL_RE.search(low) or _INFO_PREFIX_RE.search(low):
        return True
    return (server or "") in ("127.0.0.1", "0.0.0.0", "example.com", "localhost", "") and (
        "流量" in low or "通知" in low or "公告" in low
    )


def _finish_nodes(nodes: list[Node]) -> list[Node]:
    seen: set[tuple[str, str, int]] = set()
    out: list[Node] = []
    for node in nodes:
        if is_info_node(node.name, node.server):
            continue
        node.name = node.name[:80]
        dedupe_key = node.key
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        out.append(node)
    if not out:
        raise SubscriptionProxyError("没有可识别的节点（可能是订阅过期/流量用完，或格式不支持）")
    return out


def parse_subscription(raw: str) -> list[Node]:
    """Parse Clash YAML, a plain share-link list, or base64 of either."""
    text = (raw or "").strip().lstrip("\ufeff").strip()
    if not text:
        raise SubscriptionProxyError("订阅内容为空（链接可能失效或需要重新复制）")
    low = text.lower()
    if low.startswith("<!doctype") or low.startswith("<html"):
        raise SubscriptionProxyError(
            "订阅链接返回的是网页而不是节点数据（多半链接错了/要登录/被机场拦截），请重新复制订阅链接"
        )
    if "://" not in text and "proxies:" not in text:
        decoded = b64_flex(text)
        if decoded:
            try:
                text = decoded.decode("utf-8").strip().lstrip("\ufeff").strip()
            except UnicodeDecodeError:
                pass
    if "proxies:" in text or "proxy-providers:" in text:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - dependency guard
            raise SubscriptionProxyError("缺少 PyYAML 依赖，无法解析 Clash 订阅") from exc
        try:
            data = yaml.safe_load(text)
        except Exception as exc:  # noqa: BLE001 - surface a readable message
            raise SubscriptionProxyError(f"Clash YAML 解析失败: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("proxies"), list):
            if isinstance(data, dict) and data.get("proxy-providers"):
                raise SubscriptionProxyError(
                    "这是只有 proxy-providers 的 Clash 配置、没有直接节点；请在机场换「Clash 订阅」或通用订阅链接"
                )
            raise SubscriptionProxyError("YAML 里没有 proxies 节点列表")
        arr = data["proxies"]
        nodes = [n for n in (_clash_node(item) for item in arr) if n is not None]
        if not nodes and arr:
            raise SubscriptionProxyError(
                f"YAML 里有 {len(arr)} 个节点但协议都不支持（支持 ss/vmess/vless/trojan/hysteria2/tuic/anytls/socks/http）"
            )
        return _finish_nodes(nodes)
    nodes = []
    for line in text.splitlines():
        stripped = line.strip()
        if "://" in stripped and not stripped.startswith("#"):
            node = parse_link(stripped)
            if node is not None:
                nodes.append(node)
    return _finish_nodes(nodes)


# --------------------------------------------------------------------------
# Subscription fetching
# --------------------------------------------------------------------------

def format_sub_info(userinfo: str, *, now: float | None = None) -> str:
    """subscription-userinfo header -> 已用 xGB / 共 yGB · n天后到期."""
    values: dict[str, float] = {}
    for part in (userinfo or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                values[k.strip()] = float(v.strip())
            except ValueError:
                continue
    total = values.get("total") or 0
    if total <= 0 or "download" not in values:
        return ""
    used = (values["download"] + values.get("upload", 0)) / 1e9
    text = f"已用 {used:.1f}GB / 共 {total / 1e9:.1f}GB"
    expire = values.get("expire") or 0
    if expire > 0:
        days = int((expire - (now if now is not None else time.time())) // 86400)
        text += f" · {days}天后到期" if days >= 0 else " · 已到期"
    return text


def validate_subscription_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean:
        raise SubscriptionProxyError("请填写订阅链接")
    if len(clean) > 4096 or re.search(r"[\x00-\x20\x7f]", clean):
        raise SubscriptionProxyError("订阅链接格式无效（不能包含空格或控制字符）")
    if not clean.lower().startswith(("http://", "https://")):
        raise SubscriptionProxyError("订阅链接必须以 http:// 或 https:// 开头")
    return clean


def _local_proxy_fallbacks() -> list[str]:
    """Local proxy software that happens to be listening (old EnvBox fallback)."""
    out: list[str] = []
    for port in (7890, 7897, 10808, 10809):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                out.append(f"http://127.0.0.1:{port}")
        except OSError:
            continue
    return out


def fetch_subscription(url: str, *, timeout: float = 30.0) -> tuple[list[Node], str]:
    """Fetch + parse a subscription, retrying UAs (airports vary format by UA),
    then a listening local proxy as fallback. Never logs the URL/token."""
    clean = validate_subscription_url(url)
    errors: list[str] = []
    attempts: list[str | None] = [None, *_local_proxy_fallbacks()]
    for proxy_url in attempts:
        for ua in SUBSCRIPTION_USER_AGENTS:
            try:
                with httpx.Client(
                    proxy=proxy_url,
                    timeout=httpx.Timeout(timeout, connect=12.0),
                    trust_env=False,
                    follow_redirects=True,
                    headers={"User-Agent": ua, "Accept": "*/*"},
                ) as client:
                    resp = client.get(clean)
            except httpx.HTTPError as exc:
                errors.append(f"网络请求失败（{type(exc).__name__}）")
                continue
            if resp.status_code >= 400:
                errors.append(f"HTTP {resp.status_code}")
                continue
            if len(resp.content) > _MAX_SUBSCRIPTION_BYTES:
                errors.append("订阅内容过大")
                continue
            body = resp.content.decode("utf-8", "replace")
            try:
                nodes = parse_subscription(body)
            except SubscriptionProxyError as exc:
                errors.append(str(exc))
                continue
            info = format_sub_info(resp.headers.get("subscription-userinfo") or "")
            log.info("subscription fetched: %d nodes ua=%s via_local_proxy=%s",
                     len(nodes), ua.split("/")[0], bool(proxy_url))
            return nodes, info
    first = errors[0] if errors else "未知错误"
    raise SubscriptionProxyError(
        f"订阅拉取失败：{first}。已直连重试多种格式"
        f"{'并尝试本机代理' if len(attempts) > 1 else ''}；请确认链接完整未过期，或把订阅内容粘贴导入。"
    )


# --------------------------------------------------------------------------
# Node storage encoding
# --------------------------------------------------------------------------

def encode_node_json(node: Node) -> str:
    payload = {
        "protocol": node.protocol,
        "server": node.server,
        "server_port": node.port,
        "outbound": node.outbound,
    }
    return encrypt(json.dumps(payload, ensure_ascii=False)) or ""


def decode_node_json(stored: Any) -> dict[str, Any] | None:
    """Decrypt a stored node payload; None when absent/unreadable."""
    raw = str(stored or "").strip()
    if not raw:
        return None
    try:
        plain = decrypt(raw)
        data = json.loads(plain or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("outbound"), dict):
        return None
    if not data["outbound"].get("type"):
        return None
    return data


def outbound_from_proxy(proxy: Any) -> dict[str, Any] | None:
    """sing-box outbound for a proxy row/dict carrying node_json, else None."""
    getter = proxy.get if isinstance(proxy, dict) else (
        lambda k: proxy[k] if k in proxy.keys() else None)
    data = decode_node_json(getter("node_json"))
    return dict(data["outbound"]) if data else None


# --------------------------------------------------------------------------
# Refresh planning / DB sync
# --------------------------------------------------------------------------

def plan_subscription_refresh(
    existing: list[dict[str, Any]], nodes: list[Node]
) -> dict[str, Any]:
    """Pure refresh plan: match by name+server+port so bound ids survive.

    existing items: {id, name, server, port, bound}. Returns update pairs
    (id, node), inserts, delete_ids (unbound leftovers) and detach_ids
    (bound leftovers kept for their environments, unlinked from the sub).
    """
    by_key: dict[tuple[str, str, int], dict[str, Any]] = {}
    for row in existing:
        key = (str(row.get("name") or ""), str(row.get("server") or ""), int(row.get("port") or 0))
        by_key.setdefault(key, row)
    update: list[tuple[str, Node]] = []
    insert: list[Node] = []
    matched_ids: set[str] = set()
    for node in nodes:
        row = by_key.get(node.key)
        if row is not None and row["id"] not in matched_ids:
            update.append((str(row["id"]), node))
            matched_ids.add(str(row["id"]))
        else:
            insert.append(node)
    delete_ids: list[str] = []
    detach_ids: list[str] = []
    for row in existing:
        if str(row["id"]) in matched_ids:
            continue
        if row.get("bound"):
            detach_ids.append(str(row["id"]))
        else:
            delete_ids.append(str(row["id"]))
    return {"update": update, "insert": insert,
            "delete_ids": delete_ids, "detach_ids": detach_ids}


def _bound_proxy_ids(conn: sqlite3.Connection) -> set[str]:
    bound = {row[0] for row in conn.execute(
        "SELECT DISTINCT proxy_id FROM profiles WHERE proxy_id IS NOT NULL AND proxy_id != ''")}
    try:
        bound |= {row[0] for row in conn.execute(
            "SELECT DISTINCT json_extract(profile_json, '$.proxy_id') FROM trashed_profiles "
            "WHERE purge_started=0 AND json_extract(profile_json, '$.proxy_id') IS NOT NULL")}
    except sqlite3.Error:
        pass
    return {str(b) for b in bound if b}


def sync_subscription_nodes(
    conn: sqlite3.Connection,
    subscription_name: str,
    nodes: list[Node],
    *,
    now: str,
    id_factory: Callable[[], str],
) -> dict[str, int]:
    """Insert/refresh one subscription's nodes in the proxies table.

    Subscription nodes are stored as protocol='socks5', host='127.0.0.1',
    port=1 placeholders; the real endpoint lives encrypted in node_json and
    a local sing-box SOCKS inbound is allocated at launch/check time.
    Caller owns the transaction.
    """
    rows = conn.execute(
        "SELECT id, name, node_json FROM proxies WHERE subscription_name=?",
        (subscription_name,),
    ).fetchall()
    bound = _bound_proxy_ids(conn)
    existing: list[dict[str, Any]] = []
    old_outbounds: dict[str, Any] = {}
    for row in rows:
        data = decode_node_json(row["node_json"])
        existing.append({
            "id": row["id"],
            "name": row["name"],
            "server": (data or {}).get("server") or "",
            "port": (data or {}).get("server_port") or 0,
            "bound": row["id"] in bound,
        })
        old_outbounds[row["id"]] = (data or {}).get("outbound")
    plan = plan_subscription_refresh(existing, nodes)

    for proxy_id, node in plan["update"]:
        changed = old_outbounds.get(proxy_id) != node.outbound
        conn.execute(
            "UPDATE proxies SET name=?, protocol='socks5', host='127.0.0.1', port=1, "
            "username=NULL, password=NULL, source='subscription', node_json=?, "
            "node_protocol=?, subscription_name=?, updated_at=?"
            + (", status='unchecked', exit_ip=NULL, country=NULL, timezone=NULL, "
               "latitude=NULL, longitude=NULL, latency_ms=NULL, last_checked_at=NULL"
               if changed else "")
            + " WHERE id=?",
            (node.name[:80], encode_node_json(node), node.protocol,
             subscription_name, now, proxy_id),
        )
    for node in plan["insert"]:
        conn.execute(
            "INSERT INTO proxies(id, name, protocol, host, port, username, password, "
            "source, node_json, node_protocol, subscription_name, status, created_at, updated_at) "
            "VALUES (?, ?, 'socks5', '127.0.0.1', 1, NULL, NULL, 'subscription', ?, ?, ?, "
            "'unchecked', ?, ?)",
            (id_factory(), node.name[:80], encode_node_json(node), node.protocol,
             subscription_name, now, now),
        )
    for proxy_id in plan["delete_ids"]:
        conn.execute("DELETE FROM proxies WHERE id=?", (proxy_id,))
    for proxy_id in plan["detach_ids"]:
        # Node vanished from the subscription but an environment still uses
        # it: keep the row (and its id) working, unlink from the subscription.
        conn.execute(
            "UPDATE proxies SET subscription_name=NULL, updated_at=? WHERE id=?",
            (now, proxy_id),
        )
    return {
        "total": len(nodes),
        "updated": len(plan["update"]),
        "added": len(plan["insert"]),
        "removed": len(plan["delete_ids"]),
        "kept_bound": len(plan["detach_ids"]),
    }


# --------------------------------------------------------------------------
# sing-box binary + process management
# --------------------------------------------------------------------------

def _asset_key() -> tuple[str, str]:
    system = {"win32": "windows", "darwin": "darwin"}.get(sys.platform, "linux")
    machine = platform.machine().lower()
    machine = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64",
               "aarch64": "arm64"}.get(machine, machine)
    return system, machine


def singbox_dir() -> Path:
    return Path(config.DATA_DIR) / "singbox"


def _exe_name() -> str:
    return "sing-box.exe" if sys.platform == "win32" else "sing-box"


def _find_singbox(root: Path) -> Path | None:
    if not root.is_dir():
        return None
    direct = root / _exe_name()
    if direct.is_file():
        return direct
    for path in sorted(root.rglob(_exe_name())):
        if path.is_file():
            return path
    return None


_download_lock = threading.Lock()


def ensure_singbox() -> Path:
    """Return the sing-box executable, downloading + SHA256-verifying on demand."""
    override = os.environ.get("MOLTSKIN_SINGBOX_PATH", "").strip()
    if override and Path(override).is_file():
        return Path(override)
    found = _find_singbox(singbox_dir())
    if found is not None:
        return found
    with _download_lock:
        found = _find_singbox(singbox_dir())
        if found is not None:
            return found
        key = _asset_key()
        asset = _SINGBOX_ASSETS.get(key)
        if asset is None:
            raise SubscriptionProxyError(
                f"当前平台（{key[0]}/{key[1]}）暂无预置 sing-box {SINGBOX_VERSION} 包，"
                "请手动安装 sing-box 后设置环境变量 MOLTSKIN_SINGBOX_PATH"
            )
        filename, expected_sha = asset
        url = f"{_SINGBOX_RELEASE_BASE}/{filename}"
        dest_dir = singbox_dir()
        dest_dir.mkdir(parents=True, exist_ok=True)
        archive = dest_dir / filename
        digest = None
        last_exc: Exception | None = None
        # System proxy first (GitHub may need it), then direct, then a
        # listening local proxy. A malformed proxy env var must not be fatal.
        attempts: list[dict[str, Any]] = [
            {"trust_env": True},
            {"trust_env": False},
            *({"trust_env": False, "proxy": px} for px in _local_proxy_fallbacks()),
        ]
        for kwargs in attempts:
            try:
                with httpx.Client(timeout=httpx.Timeout(180.0, connect=20.0),
                                  follow_redirects=True, **kwargs) as client:
                    with client.stream("GET", url) as resp:
                        resp.raise_for_status()
                        digest = hashlib.sha256()
                        with archive.open("wb") as fh:
                            for chunk in resp.iter_bytes(1024 * 256):
                                digest.update(chunk)
                                fh.write(chunk)
                break
            except Exception as exc:  # noqa: BLE001 - try the next route
                last_exc = exc
                digest = None
                archive.unlink(missing_ok=True)
        if digest is None:
            raise SubscriptionProxyError(
                f"sing-box 下载失败（{type(last_exc).__name__ if last_exc else '未知错误'}），"
                "请检查网络后重试"
            )
        if digest.hexdigest() != expected_sha:
            archive.unlink(missing_ok=True)
            raise SubscriptionProxyError("sing-box 下载文件 SHA256 校验失败，已删除，请重试")
        try:
            _extract_archive(archive, dest_dir)
        finally:
            archive.unlink(missing_ok=True)
        found = _find_singbox(dest_dir)
        if found is None:
            raise SubscriptionProxyError("sing-box 解压后未找到可执行文件")
        if sys.platform != "win32":
            found.chmod(found.stat().st_mode | 0o755)
        log.info("sing-box %s ready", SINGBOX_VERSION)
        return found


def _extract_archive(archive: Path, dest_dir: Path) -> None:
    dest = dest_dir.resolve()
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as zf:
            for member in zf.infolist():
                target = (dest / member.filename).resolve()
                if not str(target).startswith(str(dest) + os.sep):
                    raise SubscriptionProxyError("sing-box 压缩包包含非法路径")
            zf.extractall(dest)
    else:
        with tarfile.open(archive, "r:gz") as tf:
            for member in tf.getmembers():
                target = (dest / member.name).resolve()
                if not str(target).startswith(str(dest) + os.sep):
                    raise SubscriptionProxyError("sing-box 压缩包包含非法路径")
            tf.extractall(dest, filter="data")


def relay_outbound(relay_url: str | None) -> dict[str, Any] | None:
    """Local front proxy (Clash/v2rayN mixed port) as a sing-box outbound.

    Many airport TCP nodes (VLESS/Reality especially) are unreachable
    direct from mainland networks while UDP nodes (HY2/AnyTLS) pass;
    dialing the node through the user's local proxy is the old EnvBox
    前置线路 behaviour.
    """
    from urllib.parse import urlsplit

    text = str(relay_url or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = f"http://{text}"
    parsed = urlsplit(text)
    scheme = (parsed.scheme or "http").lower()
    if scheme in ("socks", "socks5h"):
        scheme = "socks5"
    if scheme not in ("http", "https", "socks5"):
        return None
    host = (parsed.hostname or "").strip()
    try:
        port = parsed.port
    except ValueError:
        return None
    if not host or not port or not 1 <= port <= 65535:
        return None
    outbound: dict[str, Any] = {
        "type": "socks" if scheme == "socks5" else "http",
        "tag": "relay",
        "server": host,
        "server_port": port,
    }
    if parsed.username:
        outbound["username"] = unquote_plus(parsed.username)
        outbound["password"] = unquote_plus(parsed.password or "")
    if scheme == "https":
        outbound["tls"] = {"enabled": True, "server_name": host}
    return outbound


def singbox_config(port: int, outbound: dict[str, Any],
                   relay_url: str | None = None) -> dict[str, Any]:
    landing = dict(outbound)
    landing["tag"] = "landing"
    outbounds = [landing]
    relay = relay_outbound(relay_url)
    if relay is not None:
        landing["detour"] = "relay"
        outbounds.append(relay)
    return {
        "log": {"level": "warn"},
        "inbounds": [{"type": "socks", "tag": "in",
                      "listen": "127.0.0.1", "listen_port": port}],
        "outbounds": outbounds,
        "route": {"final": "landing"},
        "dns": {"strategy": "ipv4_only"},
    }


def local_relay_candidates() -> list[str]:
    """System proxy first, then listening local proxy ports, deduped."""
    candidates: list[str] = []
    try:
        from . import proxy_settings

        system = proxy_settings.system_proxy_url()
    except Exception:  # noqa: BLE001 - relay is best-effort
        system = None
    if system:
        candidates.append(system)
    for url in _local_proxy_fallbacks():
        if url not in candidates:
            candidates.append(url)
    return [url for url in candidates if relay_outbound(url) is not None]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def socks_handshake_ok(port: int, timeout: float = 1.5) -> bool:
    """Real SOCKS5 greeting handshake, not just a TCP accept."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"\x05\x01\x00")
            return sock.recv(2) == b"\x05\x00"
    except OSError:
        return False


def _no_window_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


class SingBoxProcess:
    """A running sing-box with a loopback SOCKS inbound for one node."""

    def __init__(self, proc: subprocess.Popen | None, port: int,
                 config_path: Path, log_path: Path, log_handle: Any,
                 adopted_pid: int | None = None) -> None:
        self.proc = proc
        self.port = port
        self.config_path = config_path
        self.log_path = log_path
        self._log_handle = log_handle
        self._adopted_pid = adopted_pid
        self._closed = False

    @property
    def socks_url(self) -> str:
        return f"socks5://127.0.0.1:{self.port}"

    def alive(self) -> bool:
        if self.proc is not None:
            return self.proc.poll() is None
        if self._adopted_pid:
            try:
                import psutil

                return psutil.pid_exists(self._adopted_pid)
            except Exception:  # noqa: BLE001
                return False
        return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.proc is not None:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        try:
                            self.proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            pass
            elif self._adopted_pid:
                import psutil

                try:
                    proc = psutil.Process(self._adopted_pid)
                    if "sing-box" in (proc.name() or ""):
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except psutil.TimeoutExpired:
                            proc.kill()
                except Exception:  # noqa: BLE001 - already gone
                    pass
        except OSError:
            pass
        finally:
            try:
                self._log_handle.close()
            except Exception:  # noqa: BLE001
                pass
            # Config carries node credentials; never leave it on disk.
            self.config_path.unlink(missing_ok=True)


def _log_tail(path: Path, limit: int = 300) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[-limit:] if text else ""


def start_singbox(
    outbound: dict[str, Any],
    *,
    tag: str = "node",
    bind_port: int | None = None,
    attempts: int = 3,
    relay_url: str | None = None,
) -> SingBoxProcess:
    """Start sing-box for one outbound; verify a real SOCKS handshake.

    free_port() releases the port before sing-box binds it (TOCTOU), so a
    failed handshake retries on a fresh port. Errors are user-readable and
    point at the singbox-run log.
    """
    if bind_port and socks_handshake_ok(bind_port):
        # A previous supervisor's sing-box may still be serving this exact
        # port (service restart while the window stayed open): adopt it so
        # close() can still stop it instead of leaking the process.
        adopted = _adopt_singbox(bind_port)
        if adopted is not None:
            return adopted
    if (outbound.get("transport") or {}).get("type") == "xhttp":
        raise SubscriptionProxyError(
            "该节点是 XHTTP 传输，sing-box 暂不支持，无法转发（请换同地区其他协议节点）"
        )
    exe = ensure_singbox()
    safe_tag = re.sub(r"[^A-Za-z0-9_.-]+", "-", tag)[:60] or "node"
    run_dir = Path(config.DATA_DIR) / "singbox-run"
    run_dir.mkdir(parents=True, exist_ok=True)
    last_error = ""
    for attempt in range(max(1, attempts)):
        port = bind_port or _free_port()
        stamp = f"{safe_tag}-{os.getpid()}-{int(time.time() * 1000)}-{attempt}"
        cfg_path = run_dir / f"{stamp}.json"
        log_path = run_dir / f"{stamp}.log"
        cfg_path.write_text(
            json.dumps(singbox_config(port, outbound, relay_url), ensure_ascii=False),
            encoding="utf-8",
        )
        if sys.platform != "win32":
            cfg_path.chmod(0o600)
        try:
            check = subprocess.run(
                [str(exe), "check", "-c", str(cfg_path)],
                capture_output=True, text=True, timeout=15,
                **_no_window_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            cfg_path.unlink(missing_ok=True)
            raise SubscriptionProxyError(f"sing-box 启动失败：{exc}") from exc
        if check.returncode != 0:
            detail = (check.stderr or check.stdout or "").strip()[:300]
            cfg_path.unlink(missing_ok=True)
            raise SubscriptionProxyError(f"节点配置不兼容 sing-box：{detail}")
        log_handle = log_path.open("ab")
        try:
            proc = subprocess.Popen(
                [str(exe), "run", "-c", str(cfg_path)],
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                **_no_window_kwargs(),
            )
        except OSError as exc:
            log_handle.close()
            cfg_path.unlink(missing_ok=True)
            raise SubscriptionProxyError(f"sing-box 启动失败：{exc}") from exc
        handle = SingBoxProcess(proc, port, cfg_path, log_path, log_handle)
        deadline = time.time() + 6.0
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            if socks_handshake_ok(port):
                return handle
            time.sleep(0.15)
        tail = _log_tail(log_path)
        handle.close()
        last_error = tail or f"本地 SOCKS 端口 {port} 无响应"
        log.warning("sing-box start attempt %d failed (%s): %s",
                    attempt + 1, safe_tag, last_error[:200])
        if bind_port:
            break
    raise SubscriptionProxyError(
        f"代理转发启动失败：{last_error}（日志在数据目录 singbox-run/，"
        "可先在代理列表点「检测」看节点是否通）"
    )


def _adopt_singbox(port: int) -> SingBoxProcess | None:
    try:
        import psutil

        for conn in psutil.net_connections(kind="tcp"):
            if (
                conn.status == psutil.CONN_LISTEN
                and conn.laddr
                and conn.laddr.port == port
                and conn.pid
            ):
                proc = psutil.Process(conn.pid)
                if "sing-box" in (proc.name() or ""):
                    run_dir = Path(config.DATA_DIR) / "singbox-run"
                    return SingBoxProcess(
                        None, port,
                        run_dir / f"adopted-{port}.json",
                        run_dir / f"adopted-{port}.log",
                        open(os.devnull, "ab"),
                        adopted_pid=conn.pid,
                    )
    except Exception:  # noqa: BLE001 - adoption is best-effort
        return None
    return None
