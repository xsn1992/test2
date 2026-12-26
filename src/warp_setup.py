"""Cloudflare WARP 启用脚本（后台运行，绝不阻塞 GitHub Actions 主流程）。

历史事故（都是 WARP 步骤卡死 45 分钟 → job 被 cancelled → 主流程没跑 → 推送丢失）：
  12-20 周日晚报、12-23 早报、12-24 早报、12-25 晚评。
前几次在 workflow 里用 `timeout` / `setsid + 看门狗` 都仍会偶发卡死（连 step 的
timeout-minutes 都没生效），所以彻底换思路：

  1) workflow 里只做 `nohup setsid python -m src.warp_setup &` 立刻返回（<1 秒），
     主流程开始前单独一个步骤最多等 60 秒读 /tmp/warp_ready；
     → 无论 WARP 成功、失败还是卡死，都不可能拖住 runner / 主流程。
  2) 本脚本内每个外部命令都用 subprocess + start_new_session + 超时后 killpg 整组强杀；
  3) 关掉 sudo 的 use_pty（避免子进程另开 session 脱离进程组，超时杀不干净）；
  4) 用空壳 resolvconf/resolvectl 跳过 wg-quick 的 DNS 配置（不覆盖 runner 的 resolv.conf，
     之前实测强制 1.1.1.1 会让后续 DNS 解析挂起）；
  5) 无论成功失败都会写 /tmp/warp_ready（1/0）并打印 WARP_ENABLED=1/0。

单独运行：python -m src.warp_setup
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
FAKEBIN = Path("/tmp/warp_fakebin")
WG_DIR = Path("/etc/wireguard")


def log(msg: str) -> None:
    print(f"[warp] {msg}", flush=True)


def run(cmd: list[str], timeout: int, env: dict | None = None, cwd: str | None = None):
    """执行命令，超时按进程组 SIGKILL。返回 (returncode, 输出文本)。"""
    try:
        p = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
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
        out, _ = p.communicate(timeout=timeout)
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


def _disable_sudo_pty() -> None:
    """关掉 sudo use_pty：让 sudo 的子进程留在同一进程组，超时时能一起杀掉。"""
    rc, out = run(
        [
            "sudo", "-n", "sh", "-c",
            "printf 'Defaults !use_pty\\n' > /etc/sudoers.d/99-nopty && chmod 440 /etc/sudoers.d/99-nopty",
        ],
        timeout=15,
    )
    if rc == 0:
        log("已关闭 sudo use_pty")
    else:
        log(f"关闭 sudo use_pty 失败（忽略，继续）：rc={rc} {out.strip()[:200]}")


def _ensure_wireguard() -> bool:
    if shutil.which("wg-quick"):
        log("wg-quick 已预装，跳过 apt-get")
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
    if rc == 0 and shutil.which("wg-quick"):
        log("wireguard-tools 安装成功")
        return True
    log(f"wireguard-tools 安装失败 rc={rc}：{out.strip()[-300:]}")
    return False


def _prepare_conf() -> bool:
    """生成 warp.conf：优先复用 Secret WARP_CONF_B64，否则现场注册。"""
    conf = Path("warp.conf")
    refresh = os.environ.get("REFRESH_WARP_KEY") == "1"
    b64 = (os.environ.get("WARP_CONF_B64") or "").strip()
    if refresh:
        log("refresh_warp_key=1，忽略 Secret，重新注册 WARP 账号")
        conf.unlink(missing_ok=True)
    elif b64:
        try:
            conf.write_bytes(base64.b64decode(b64))
            if conf.stat().st_size > 0:
                log("使用已保存的 WARP 固定密钥（Secret WARP_CONF_B64）")
                return True
        except Exception as exc:  # noqa: BLE001
            log(f"WARP_CONF_B64 解码失败：{exc}")
        conf.unlink(missing_ok=True)

    log("现场注册一次 WARP 账号（超时 60s）")
    rc, out = run([sys.executable, "-m", "src.warp"], timeout=60)
    if out:
        log("注册输出：" + out.strip()[-800:])
    if rc == 0 and conf.exists() and conf.stat().st_size > 0:
        return True
    log(f"注册失败 rc={rc}")
    return False


def _make_fake_resolvconf() -> None:
    """wg-quick 在配置里没有 DNS 行时本就不会调 resolvconf；这里再放空壳垫片兜底。"""
    FAKEBIN.mkdir(parents=True, exist_ok=True)
    for name in ("resolvconf", "resolvectl"):
        p = FAKEBIN / name
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)


def _interface_up() -> bool:
    rc, out = run(["sudo", "-n", "wg", "show", "warp"], timeout=8)
    if rc == 0 and out.strip():
        return True
    rc2, out2 = run(["ip", "link", "show", "warp"], timeout=8)
    return rc2 == 0 and "warp" in out2


def _bring_up() -> bool:
    env = dict(os.environ)
    env["PATH"] = f"{FAKEBIN}:{env.get('PATH', '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin')}"
    rc, out = run(["sudo", "-n", "env", f"PATH={env['PATH']}", "wg-quick", "up", "warp"], timeout=25)
    if out.strip():
        log("wg-quick 输出：" + out.strip()[-600:])
    if rc == 0:
        log("隧道已启动")
        return True
    # 超时/报错但接口其实已经建起来了（多半死在收尾步骤）→ 也按成功处理
    if _interface_up():
        log(f"wg-quick rc={rc}，但 warp 接口已存在，按启动成功处理")
        return True
    log(f"wg-quick 启动失败 rc={rc}")
    run(["sudo", "-n", "wg-quick", "down", "warp"], timeout=15)
    return False


def _verify() -> None:
    """打印出口信息（仅日志用途，不影响成功判定）。"""
    rc, out = run(
        ["curl", "-sS", "--max-time", "10", "https://www.cloudflare.com/cdn-cgi/trace"],
        timeout=15,
    )
    if rc == 0 and out:
        info = " ".join(line for line in out.splitlines() if line.startswith(("ip=", "warp=", "loc=")))
        log(f"出口自检：{info or out.strip()[:200]}")
    else:
        log(f"出口自检失败（不影响主流程）：rc={rc}")


def main() -> int:
    started = time.time()
    ok = False
    try:
        _disable_sudo_pty()
        if not _ensure_wireguard():
            return 0
        if not _prepare_conf():
            return 0
        rc, out = run(["sudo", "-n", "mkdir", "-p", str(WG_DIR)], timeout=10)
        rc, out = run(["sudo", "-n", "cp", "warp.conf", str(WG_DIR / "warp.conf")], timeout=10)
        if rc != 0:
            log(f"复制配置失败 rc={rc} {out.strip()[:200]}")
            return 0
        run(["sudo", "-n", "chmod", "600", str(WG_DIR / "warp.conf")], timeout=10)
        _make_fake_resolvconf()
        if _bring_up():
            ok = True
            _verify()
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
        log(f"结束（{'成功' if ok else '未启用代理，直连'}），耗时 {time.time() - started:.1f}s")


if __name__ == "__main__":
    sys.exit(main())
