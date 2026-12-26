"""Cloudflare WARP 启用脚本（独立 network namespace 方案，不影响 GitHub runner 控制连接）。

== 根因（2026-12-26 定位）==
历史上 12-20 / 12-23 / 12-24 / 12-25 四次 run 卡在 WARP 步骤 45 分钟被 cancelled。
真正原因不是脚本死循环，而是：`wg-quick up` 在**主机网络栈**里改默认路由后，
GitHub runner 到 GitHub 的控制连接（源 IP 变化）被打断且不一定能恢复 →
runner 无法上报步骤完成，step 永远 in_progress，连 step 的 timeout-minutes 和
cancel 都失效，直到 job 超时。实测复现：只要后台/前台把 WARP 起在主机上，
正在跑的下一步骤就会永久卡住；而起隧道只花 10 秒。

== 方案 ==
不碰主机路由：新建一个 network namespace `warpns`，把 WireGuard 接口放进去、
在 netns 内部设默认路由；只有主流程（`ip netns exec warpns python -m src.main`）
走 WARP 出口，runner 自身连接一直留在主机网络 → 永远不会卡 runner。

流程：
  1. 安装 wireguard-tools（超时保护）；
  2. 取 warp.conf（优先 Secret WARP_CONF_B64，否则现场注册 src.warp）；
  3. 建 netns，wg 接口放进去（配置写 /etc/wireguard/warp.conf 走 AppArmor 白名单），
     并建 veth 对 + 主机 NAT + fwmark 策略路由，让 wg 加密 UDP 有底层出口；
  4. 自检 netns 内 curl cloudflare trace 是否 warp=on；
  5. 写 /tmp/warp_ready（1/0）并打印 WARP_ENABLED=1/0。

所有外部命令都带超时（subprocess + start_new_session + 超时 killpg 整组强杀），
脚本本身 20 秒内结束，且不会阻塞/影响 runner。
"""
from __future__ import annotations

import base64
import ipaddress
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

READY_FILE = Path("/tmp/warp_ready")
NETNS = "warpns"
IFACE = "warp"
WG_CONF = "/etc/wireguard/warp.conf"  # 必须放这里：wg 的 AppArmor profile 只允许读 /etc/wireguard/
FWMARK = "51820"
ROUTE_TABLE = "51820"
VETH_HOST = "warpv0"
VETH_NS = "warpv1"
HOST_IP = "10.200.77.1"
NS_IP = "10.200.77.2"
VETH_PREFIX = "24"


def log(msg: str) -> None:
    print(f"[warp] {msg}", flush=True)


def run(cmd: list[str], timeout: int, env: dict | None = None, cwd: str | None = None,
        input_text: str | None = None):
    """执行命令，超时按进程组 SIGKILL。返回 (returncode, 输出文本)。"""
    try:
        p = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
            cwd=cwd,
            text=True,
            errors="replace",
        )
    except Exception as exc:  # noqa: BLE001
        return 127, f"启动失败：{exc}"
    try:
        out, _ = p.communicate(input=input_text, timeout=timeout)
        return p.returncode, out or ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except Exception:  # noqa: BLE001
            pass
        try:
            out, _ = p.communicate(timeout=5)
        except Exception:  # noqa: BLE001
            out = ""
        return -9, (out or "") + f"\n[warp] 命令超时 {timeout}s，已整组 SIGKILL"


def _ensure_wireguard() -> bool:
    if shutil.which("wg-quick") and shutil.which("wg"):
        log("wireguard-tools 已预装")
        return True
    log("安装 wireguard-tools（超时 100s）")
    rc, out = run(
        [
            "sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive",
            "apt-get", "install", "-y", "-qq", "--no-install-recommends",
            "-o", "Dpkg::Options::=--force-confdef",
            "-o", "Dpkg::Options::=--force-confold",
            "-o", "DPkg::Lock::Timeout=20",
            "-o", "Acquire::http::Timeout=15",
            "-o", "Acquire::https::Timeout=15",
            "-o", "Acquire::Retries=1",
            "wireguard-tools",
        ],
        timeout=100,
    )
    if rc == 0 and shutil.which("wg"):
        log("wireguard-tools 安装成功")
        return True
    log(f"wireguard-tools 安装失败 rc={rc}：{out.strip()[-300:]}")
    return False


def _load_conf_text() -> str:
    """返回 warp.conf 文本：优先 Secret WARP_CONF_B64，否则现场注册。"""
    conf = Path("warp.conf")
    refresh = os.environ.get("REFRESH_WARP_KEY") == "1"
    b64 = (os.environ.get("WARP_CONF_B64") or "").strip()
    if refresh:
        log("refresh_warp_key=1，忽略 Secret，重新注册 WARP 账号")
        conf.unlink(missing_ok=True)
    elif b64:
        try:
            raw = base64.b64decode(b64).decode("utf-8", "replace")
            if raw.strip():
                log("使用已保存的 WARP 固定密钥（Secret WARP_CONF_B64）")
                conf.write_text(raw)
                return raw
        except Exception as exc:  # noqa: BLE001
            log(f"WARP_CONF_B64 解码失败：{exc}")
        conf.unlink(missing_ok=True)

    log("现场注册一次 WARP 账号（超时 60s）")
    rc, out = run([sys.executable, "-m", "src.warp"], timeout=60)
    if out:
        log("注册输出：" + out.strip()[-600:])
    if rc == 0 and conf.exists():
        return conf.read_text(encoding="utf-8", errors="replace")
    log(f"注册失败 rc={rc}")
    return ""


def _parse_conf(text: str) -> tuple[str, list[str], list[str]]:
    """拆出 (PrivateKey, Address 列表, [Peer] 段行列表)。"""
    section = ""
    priv = ""
    addrs: list[str] = []
    peer: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s.lower()
            continue
        if section == "[interface]":
            low = s.lower()
            if low.startswith("privatekey"):
                priv = s.split("=", 1)[1].strip()
            elif low.startswith("address"):
                addrs += [a.strip() for a in s.split("=", 1)[1].split(",") if a.strip()]
        elif section == "[peer]":
            peer.append(line)
    return priv, addrs, peer


def _resolve_endpoint_lines(peer: list[str]) -> list[str]:
    """把 [Peer] 里的 Endpoint 域名在主机侧预解析成 IP。

    wg setconf 会对 Endpoint 做 getaddrinfo；而 netns 里此时还没路由/DNS，
    解析会卡住直到超时（实测卡满 10s 被杀）。所以先在主机网络里解析好再写配置。
    """
    out: list[str] = []
    for line in peer:
        s = line.strip()
        if s.lower().startswith("endpoint") and "=" in s:
            val = s.split("=", 1)[1].strip()
            host, _, port = val.rpartition(":")
            if host.startswith("[") and host.endswith("]"):
                host = host[1:-1]
            try:
                ipaddress.ip_address(host)
                out.append(line)
                continue
            except ValueError:
                pass
            try:
                infos = socket.getaddrinfo(host, port or "2408", type=socket.SOCK_DGRAM)
                v4 = [i[4][0] for i in infos if i[0] == socket.AF_INET]
                ips = v4 or [i[4][0] for i in infos]
                if ips:
                    log(f"Endpoint 域名 {host} 预解析为 {ips[0]}")
                    out.append(f"Endpoint = {ips[0]}:{port or '2408'}")
                    continue
            except Exception as exc:  # noqa: BLE001
                log(f"Endpoint 域名解析失败：{exc}")
        out.append(line)
    return out


def _default_wan_iface() -> str:
    """主机默认出口网卡（给 netns 做 NAT 用）。"""
    rc, out = run(["ip", "route", "show", "default"], timeout=8)
    for line in out.splitlines():
        parts = line.split()
        if "dev" in parts:
            i = parts.index("dev")
            if i + 1 < len(parts):
                return parts[i + 1]
    return ""


def _setup_netns(priv: str, addrs: list[str], peer: list[str]) -> bool:
    """在独立 netns 内起 WARP，不动主机默认路由。

    netns 里的 WireGuard 需要一条「不走隧道」的底层出口发加密 UDP，否则会路由回自己：
      主机 eth0 <--NAT--> warpv0(veth) <--> warpv1(netns) --(主表, 仅 fwmark 51820 的 wg UDP)--> 主机
      主流程流量（未打 fwmark）--(策略路由 table 51820)--> warp 接口 --> 隧道
    """
    peer = _resolve_endpoint_lines(peer)
    wg_conf = f"[Interface]\nPrivateKey = {priv}\n\n[Peer]\n" + "\n".join(peer) + "\n"
    # Ubuntu 26.04 的 wireguard-tools 自带 AppArmor 强制 profile（profile="wg"），
    # 只允许 wg 读 /etc/wireguard/*.conf，读 /tmp 或 /dev/stdin 都会被 DENIED（表现为
    # "fopen: Permission denied"）。所以配置必须由 root 写到 /etc/wireguard/warp.conf（600），
    # setconf 完立即删除，不长期落盘。
    run(["sudo", "-n", "mkdir", "-p", "/etc/wireguard"], timeout=8)
    rc, out = run(["sudo", "-n", "tee", WG_CONF], timeout=10, input_text=wg_conf)
    if rc != 0:
        log(f"写 {WG_CONF} 失败 rc={rc} {out.strip()[:200]}")
        return False
    run(["sudo", "-n", "chmod", "600", WG_CONF], timeout=8)

    # netns 与 lo
    rc, out = run(["sudo", "-n", "ip", "netns", "add", NETNS], timeout=10)
    if rc != 0 and "File exists" not in out:
        log(f"创建 netns 失败 rc={rc} {out.strip()[:200]}")
    run(["sudo", "-n", "ip", "netns", "exec", NETNS, "ip", "link", "set", "lo", "up"], timeout=10)

    # 清理旧接口（含上次残留 veth）
    for cmd in (
        ["sudo", "-n", "ip", "link", "del", IFACE],
        ["sudo", "-n", "ip", "link", "del", VETH_HOST],
        ["sudo", "-n", "ip", "-n", NETNS, "link", "del", IFACE],
        ["sudo", "-n", "ip", "-n", NETNS, "link", "del", VETH_NS],
    ):
        run(cmd, timeout=8)

    steps = [
        (["sudo", "-n", "ip", "link", "add", IFACE, "type", "wireguard"], 10, "建 wireguard 接口"),
        (["sudo", "-n", "ip", "link", "set", IFACE, "netns", NETNS], 10, "移入 netns"),
        (["sudo", "-n", "ip", "netns", "exec", NETNS, "wg", "setconf", IFACE, WG_CONF], 10, "wg setconf"),
        (["sudo", "-n", "ip", "netns", "exec", NETNS, "wg", "set", IFACE, "fwmark", FWMARK], 10, "wg fwmark"),
    ]
    # 地址添加失败不算致命（IPv6 可能被禁用），最终由出口自检判定
    for addr in addrs:
        steps.append((["sudo", "-n", "ip", "-n", NETNS, "addr", "add", addr, "dev", IFACE], 10, f"addr {addr}"))
    steps += [
        (["sudo", "-n", "ip", "-n", NETNS, "link", "set", "mtu", "1420", "up", "dev", IFACE], 10, "link up"),
        (["sudo", "-n", "ip", "link", "add", VETH_HOST, "type", "veth", "peer", "name", VETH_NS], 10, "建 veth"),
        (["sudo", "-n", "ip", "link", "set", VETH_NS, "netns", NETNS], 10, "veth 移入 netns"),
        (["sudo", "-n", "ip", "addr", "add", f"{HOST_IP}/{VETH_PREFIX}", "dev", VETH_HOST], 10, "host veth 地址"),
        (["sudo", "-n", "ip", "link", "set", VETH_HOST, "up"], 10, "host veth up"),
        (["sudo", "-n", "ip", "-n", NETNS, "addr", "add", f"{NS_IP}/{VETH_PREFIX}", "dev", VETH_NS], 10, "netns veth 地址"),
        (["sudo", "-n", "ip", "-n", NETNS, "link", "set", VETH_NS, "up"], 10, "netns veth up"),
        (["sudo", "-n", "ip", "-n", NETNS, "route", "add", "default", "via", HOST_IP, "dev", VETH_NS], 10, "netns 底层默认路由"),
        (["sudo", "-n", "ip", "-n", NETNS, "route", "add", "default", "dev", IFACE, "table", ROUTE_TABLE], 10, "warp 路由表"),
        (["sudo", "-n", "ip", "-n", NETNS, "rule", "add", "not", "fwmark", FWMARK, "table", ROUTE_TABLE], 10, "策略路由规则"),
        (["sudo", "-n", "ip", "-6", "-n", NETNS, "route", "add", "default", "dev", IFACE, "table", ROUTE_TABLE], 10, "warp IPv6 路由表"),
        (["sudo", "-n", "ip", "-6", "-n", NETNS, "rule", "add", "not", "fwmark", FWMARK, "table", ROUTE_TABLE], 10, "IPv6 策略路由规则"),
    ]
    ok = True
    for cmd, t, desc in steps:
        rc, out = run(cmd, timeout=t)
        if rc != 0:
            if desc.startswith(("addr", "warp IPv6", "IPv6 策略")):
                log(f"{desc} 失败 rc={rc} {out.strip()[:150]}（忽略）")
                continue
            log(f"{desc} 失败 rc={rc} {out.strip()[:200]}")
            ok = False
            break
    # 私钥文件用完即删
    run(["sudo", "-n", "rm", "-f", WG_CONF], timeout=8)
    if not ok:
        return False

    # 主机侧 NAT：让 netns 的底层出口（wg 加密 UDP）能到公网；不动主机默认路由
    wan = _default_wan_iface()
    if not wan:
        log("找不到主机默认出口网卡，NAT 跳过")
    else:
        log(f"主机 NAT 出口网卡：{wan}")
        nat_cmds = [
            (["sudo", "-n", "sysctl", "-w", "net.ipv4.ip_forward=1"], "开启 ip_forward"),
            (["sudo", "-n", "iptables", "-t", "nat", "-A", "POSTROUTING",
              "-s", f"{NS_IP}/32", "-o", wan, "-j", "MASQUERADE"], "NAT MASQUERADE"),
            (["sudo", "-n", "iptables", "-I", "FORWARD", "1", "-i", VETH_HOST, "-o", wan,
              "-j", "ACCEPT"], "FORWARD 出向"),
            (["sudo", "-n", "iptables", "-I", "FORWARD", "1", "-i", wan, "-o", VETH_HOST,
              "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED", "-j", "ACCEPT"], "FORWARD 回向"),
        ]
        for cmd, desc in nat_cmds:
            rc, out = run(cmd, timeout=10)
            if rc != 0:
                log(f"{desc} 失败 rc={rc} {out.strip()[:200]}")

    # netns 内 DNS（1.1.1.1 走隧道）
    rc, out = run(
        ["sudo", "-n", "sh", "-c",
         f"mkdir -p /etc/netns/{NETNS} && printf 'nameserver 1.1.1.1\\nnameserver 1.0.0.1\\n' > /etc/netns/{NETNS}/resolv.conf"],
        timeout=10,
    )
    if rc != 0:
        log(f"写 netns DNS 失败 rc={rc}（忽略）")
    return True


def _verify_netns() -> bool:
    rc, out = run(
        ["sudo", "-n", "ip", "netns", "exec", NETNS, "curl", "-sS", "--max-time", "12",
         "https://www.cloudflare.com/cdn-cgi/trace"],
        timeout=18,
    )
    if rc == 0 and out:
        info = " ".join(l for l in out.splitlines() if l.startswith(("ip=", "warp=", "loc=")))
        log(f"netns 出口自检：{info or out.strip()[:200]}")
        return "warp=on" in out
    log(f"netns 出口自检失败 rc={rc} {out.strip()[:200]}")
    return False


def main() -> int:
    started = time.time()
    ok = False
    try:
        if not _ensure_wireguard():
            return 0
        text = _load_conf_text()
        if not text.strip():
            log("没有可用的 warp.conf，跳过")
            return 0
        priv, addrs, peer = _parse_conf(text)
        if not priv or not peer:
            log("warp.conf 解析失败（缺 PrivateKey 或 Peer）")
            return 0
        if not _setup_netns(priv, addrs, peer):
            return 0
        ok = _verify_netns()
        return 0
    except Exception as exc:  # noqa: BLE001
        log(f"异常：{exc}")
        return 0
    finally:
        try:
            READY_FILE.write_text("1" if ok else "0")
        except Exception:  # noqa: BLE001
            pass
        print(f"WARP_ENABLED={'1' if ok else '0'}", flush=True)
        log(f"结束（{'成功' if ok else '未启用代理'}），耗时 {time.time() - started:.1f}s")


if __name__ == "__main__":
    sys.exit(main())
