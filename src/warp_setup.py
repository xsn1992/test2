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
  3. 建 netns + wg 接口 + 地址 + 默认路由 + netns 内 DNS（1.1.1.1）；
  4. 自检 netns 内 curl cloudflare trace 是否 warp=on；
  5. 写 /tmp/warp_ready（1/0）并打印 WARP_ENABLED=1/0。

所有外部命令都带超时（subprocess + start_new_session + 超时 killpg 整组强杀），
脚本本身 20 秒内结束，且不会阻塞/影响 runner。
"""
from __future__ import annotations

import base64
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

READY_FILE = Path("/tmp/warp_ready")
NETNS = "warpns"
IFACE = "warp"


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


def _setup_netns(priv: str, addrs: list[str], peer: list[str]) -> bool:
    """在独立 netns 内起 WARP，不动主机路由。"""
    wg_conf = f"[Interface]\nPrivateKey = {priv}\n\n[Peer]\n" + "\n".join(peer) + "\n"

    # netns 与 lo
    rc, out = run(["sudo", "-n", "ip", "netns", "add", NETNS], timeout=10)
    if rc != 0 and "File exists" not in out:
        log(f"创建 netns 失败 rc={rc} {out.strip()[:200]}")
    run(["sudo", "-n", "ip", "netns", "exec", NETNS, "ip", "link", "set", "lo", "up"], timeout=10)

    # 清理旧接口
    run(["sudo", "-n", "ip", "link", "del", IFACE], timeout=8)
    run(["sudo", "-n", "ip", "-n", NETNS, "link", "del", IFACE], timeout=8)

    # wg setconf 经 /dev/stdin 传入配置：不落盘，也不依赖 root 读取 runner 用户文件
    # （实测 sudo -n ip netns exec ... wg setconf warp /tmp/xxx.conf 会 fopen: Permission denied）
    steps = [
        (["sudo", "-n", "ip", "link", "add", IFACE, "type", "wireguard"], 10, "建 wireguard 接口", None),
        (["sudo", "-n", "ip", "link", "set", IFACE, "netns", NETNS], 10, "移入 netns", None),
        (["sudo", "-n", "ip", "netns", "exec", NETNS, "wg", "setconf", IFACE, "/dev/stdin"], 10, "wg setconf", wg_conf),
    ]
    for addr in addrs:
        steps.append((["sudo", "-n", "ip", "-n", NETNS, "addr", "add", addr, "dev", IFACE], 10, f"addr {addr}", None))
    steps += [
        (["sudo", "-n", "ip", "-n", NETNS, "link", "set", "mtu", "1420", "up", "dev", IFACE], 10, "link up", None),
        (["sudo", "-n", "ip", "-n", NETNS, "route", "add", "default", "dev", IFACE], 10, "默认路由", None),
    ]
    for cmd, t, desc, stdin_text in steps:
        rc, out = run(cmd, timeout=t, input_text=stdin_text)
        if rc != 0:
            log(f"{desc} 失败 rc={rc} {out.strip()[:200]}")
            if desc in ("建 wireguard 接口", "移入 netns", "wg setconf", "link up", "默认路由"):
                return False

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
