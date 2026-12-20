"""Cloudflare WARP 匿名注册 + WireGuard 配置生成（GitHub Actions 云端运行）。

目的：把 GitHub Actions 的机房出口 IP 换成 Cloudflare WARP 的普通用户出口 IP，
      降低 DeepSeek 对机房 IP 的风控（40303 CHALLENGE_REQUIRED / 消息未能发送）。

流程（全部在云端执行）：
  1. 用 cryptography 生成 x25519 密钥对；
  2. POST api.cloudflareclient.com/v0a2158/reg 匿名注册，拿到服务端 peer 公钥、
     endpoint、分配的虚拟 IP；
  3. 写出 /etc/wireguard/warp.conf；
  4. 由 workflow 调 `wg-quick up warp` 启动，之后浏览器流量走 WARP 出口。

完全免费、无需注册账号、无需信用卡。失败时返回非 0，workflow 可 continue-on-error。
"""
from __future__ import annotations

import base64
import json
import os
import random
import string
import sys
import time
from pathlib import Path

import requests

REG_URL = "https://api.cloudflareclient.com/v0a2158/reg"
HEADERS = {
    "User-Agent": "okhttp/3.12.1",
    "CF-Client-Version": "a-6.10-2158",
    "Content-Type": "application/json",
}


def _rand(n: int) -> str:
    return "".join(random.choice(string.ascii_letters + string.digits) for _ in range(n))


def _gen_keypair() -> tuple[str, str]:
    """生成 x25519 私钥/公钥，返回 (private_b64, public_b64)。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    priv = X25519PrivateKey.generate()
    priv_b64 = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_b64 = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(priv_b64).decode(), base64.b64encode(pub_b64).decode()


def register() -> dict:
    priv, pub = _gen_keypair()
    install_id = _rand(22)
    fcm_token = f"{install_id}:APA91b{_rand(134)}"
    tos = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())

    payload = {
        "key": pub,
        "install_id": install_id,
        "fcm_token": fcm_token,
        "tos": tos,
        "model": "PC",
        "serial_number": install_id,
        "locale": "zh_CN",
    }

    account = None
    last_err = None
    for attempt in range(1, 8):
        try:
            r = requests.post(REG_URL, headers=HEADERS, json=payload, timeout=30)
            data = r.json()
            if "config" in data and "peers" in data.get("config", {}):
                account = data
                break
            last_err = f"HTTP {r.status_code} {str(data)[:200]}"
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
        print(f"[warp] 注册重试 {attempt}/7: {last_err}", flush=True)
        time.sleep(2)

    if account is None:
        raise RuntimeError(f"WARP 匿名注册失败：{last_err}")

    cfg = account["config"]
    peer = cfg["peers"][0]
    addresses = cfg["interface"]["addresses"]
    # Cloudflare reg 接口实测返回结构（2026-12）：
    #   interface.addresses = {"v4": "10.x.x.x/32", "v6": "fd00::/128"}
    #   peers[0] = {"public_key": "...", "endpoint": {"host": "engage.cloudflareclient.com:2408",
    #               "v4": "162.159.192.4:0", "v6": "...", "ports": [2408,500,1701,4500]}}
    # 兼容三种格式：dict{v4,v6} / 字符串列表 / 对象列表。
    if isinstance(addresses, dict):
        v4 = addresses.get("v4")
        v6 = addresses.get("v6")
    else:
        addrs = [a if isinstance(a, str) else a.get("address", "") for a in addresses]
        v4 = next((a for a in addrs if a and ":" not in a), None)
        v6 = next((a for a in addrs if a and ":" in a), None)
    if not v4:
        raise RuntimeError(f"未拿到 WARP IPv4 地址：{addresses}")

    pub_key = peer.get("public_key") or peer.get("publicKey")
    endpoint = peer.get("endpoint") or peer.get("server")
    if isinstance(endpoint, dict):
        endpoint = endpoint.get("host") or endpoint.get("v4")
    if not pub_key or not endpoint:
        raise RuntimeError(f"WARP peer 结构异常：{list(peer.keys())}")
    # 去掉 endpoint 尾部的 :0（Cloudflare 对 v4/v6 字段会带，host 字段一般已是正确的 2408）
    if endpoint.endswith(":0"):
        endpoint = endpoint[:-2] + ":2408"

    print(f"[warp] 注册结构 OK: v4={v4} endpoint={endpoint}", flush=True)
    return {
        "private_key": priv,
        "public_key": pub_key,
        "endpoint": endpoint,
        "v4": v4,
        "v6": v6,
        "client_id": account.get("id", ""),
        "token": account.get("token", ""),
    }


def write_config(info: dict, path: str = "warp.conf") -> None:
    address = info["v4"] + (f", {info['v6']}" if info["v6"] else "")
    # 不覆盖 DNS：GitHub Actions 下强制 1.1.1.1 会让后续 curl 的 DNS 解析挂起
    conf = f"""[Interface]
PrivateKey = {info['private_key']}
Address = {address}

[Peer]
PublicKey = {info['public_key']}
Endpoint = {info['endpoint']}
AllowedIPs = 0.0.0.0/0, ::/0
PersistentKeepalive = 25
"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(conf)
    try:
        p.chmod(0o600)
    except Exception:  # noqa: BLE001
        pass
    print(f"[warp] 配置已写入 {path}", flush=True)
    # 保存注册信息供后续可能的账号操作，不打印 token
    Path("warp_account.json").write_text(
        json.dumps({"client_id": info["client_id"], "token": info["token"]})
    )


def main() -> int:
    import base64
    try:
        info = register()
        print(
            f"[warp] 注册成功：v4={info['v4']} endpoint={info['endpoint']}",
            flush=True,
        )
        write_config(info)
        # 把生成的配置 base64 打印到日志，供首次注册后抓取并存为 Secret WARP_CONF_B64。
        # 后续 run 从 Secret 复用固定密钥，不再重复注册。
        conf = Path("warp.conf").read_text()
        b64 = base64.b64encode(conf.encode()).decode()
        print(f"[warp] WARP_CONF_B64_BEGIN", flush=True)
        print(b64, flush=True)
        print(f"[warp] WARP_CONF_B64_END", flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[warp] 失败：{exc}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
