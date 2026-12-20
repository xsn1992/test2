"""把成片与文档推送到钉钉（主通道），供人工下载后发布。

当前启用的通道：
  1. 钉钉群机器人 webhook   —— 发 markdown 摘要 + 下载链接（唯一主通道，成功/失败都发）

飞书通道（FEISHU_WEBHOOK / FEISHU_APP_*）如需可随时启用；企业微信已按用户要求移除，
相关函数定义保留但不再被调用，避免将来误恢复。

钉钉配置：
  DINGTALK_WEBHOOK https://oapi.dingtalk.com/robot/send?access_token=xxxx
  DINGTALK_SECRET  xxxx   # 加签安全设置（可选）
  DINGTALK_KEYWORD 分析   # 自定义关键词（可选）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.parse
from pathlib import Path

import requests

log = logging.getLogger(__name__)

FEISHU_BASE = "https://open.feishu.cn/open-apis"
DINGTALK_BASE = "https://oapi.dingtalk.com"


# ============================================================ 飞书
def feishu_webhook(url: str, title: str, lines: list[str], link: str = "") -> bool:
    """飞书自定义机器人：发富文本 post 消息。"""
    if not url:
        return False
    content: list[list[dict]] = []
    for line in lines:
        content.append([{"tag": "text", "text": line}])
    if link:
        content.append([{"tag": "a", "text": "▶ 下载视频", "href": link}])

    payload = {
        "msg_type": "post",
        "content": {"post": {"zh_cn": {"title": title, "content": content}}},
    }
    try:
        r = requests.post(url, json=payload, timeout=30)
        data = r.json()
        ok = data.get("code", 0) == 0 or data.get("StatusCode", 0) == 0
        if not ok:
            log.error("飞书 webhook 失败：%s", data)
        return ok
    except Exception as exc:  # noqa: BLE001
        log.error("飞书 webhook 异常：%s", exc)
        return False


class FeishuApp:
    """飞书自建应用：可以直接把 mp4 当文件发出去。"""

    def __init__(self, app_id: str, app_secret: str, chat_id: str):
        self.app_id = app_id
        self.app_secret = app_secret
        self.chat_id = chat_id
        self._token = ""

    def token(self) -> str:
        if self._token:
            return self._token
        r = requests.post(
            f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=30,
        )
        data = r.json()
        self._token = data.get("tenant_access_token", "")
        if not self._token:
            log.error("获取飞书 token 失败：%s", data)
        return self._token

    def upload_file(self, path: Path) -> str:
        url = f"{FEISHU_BASE}/im/v1/files"
        with path.open("rb") as fh:
            r = requests.post(
                url,
                headers={"Authorization": f"Bearer {self.token()}"},
                files={"file": (path.name, fh, "video/mp4")},
                data={"file_type": "mp4", "file_name": path.name},
                timeout=600,
            )
        data = r.json()
        key = (data.get("data") or {}).get("file_key", "")
        if not key:
            log.error("飞书上传文件失败：%s", data)
        return key

    def send_file(self, file_key: str) -> bool:
        r = requests.post(
            f"{FEISHU_BASE}/im/v1/messages",
            params={"receive_id_type": "chat_id"},
            headers={
                "Authorization": f"Bearer {self.token()}",
                "Content-Type": "application/json",
            },
            json={
                "receive_id": self.chat_id,
                "msg_type": "file",
                "content": json.dumps({"file_key": file_key}),
            },
            timeout=60,
        )
        data = r.json()
        ok = data.get("code", 0) == 0
        if not ok:
            log.error("飞书发文件失败：%s", data)
        return ok

    def send_text(self, text: str) -> bool:
        r = requests.post(
            f"{FEISHU_BASE}/im/v1/messages",
            params={"receive_id_type": "chat_id"},
            headers={
                "Authorization": f"Bearer {self.token()}",
                "Content-Type": "application/json",
            },
            json={
                "receive_id": self.chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}),
            },
            timeout=60,
        )
        return r.json().get("code", 0) == 0


# ============================================================ 钉钉
def _dingtalk_sign(secret: str) -> tuple[str, str]:
    ts = str(round(time.time() * 1000))
    string_to_sign = f"{ts}\n{secret}"
    h = hmac.new(secret.encode(), string_to_sign.encode(), hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(h))
    return ts, sign


def dingtalk_webhook(
    url: str, secret: str, title: str, text: str, keyword: str = "分析"
) -> bool:
    """钉钉自定义机器人：markdown 消息。keyword 为机器人「自定义关键词」安全设置。"""
    if not url:
        return False
    # 钉钉自定义关键词校验：消息里必须包含关键词，否则报 310000
    if keyword:
        if keyword not in title:
            title = f"【{keyword}】{title}"
        if keyword not in text:
            text = f"【{keyword}】{text}"
    if secret:
        ts, sign = _dingtalk_sign(secret)
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}timestamp={ts}&sign={sign}"

    payload = {
        "msgtype": "markdown",
        "markdown": {"title": title, "text": text},
    }
    try:
        r = requests.post(url, json=payload, timeout=30)
        data = r.json()
        ok = data.get("errcode", 0) == 0
        if not ok:
            log.error("钉钉 webhook 失败：%s", data)
        return ok
    except Exception as exc:  # noqa: BLE001
        log.error("钉钉 webhook 异常：%s", exc)
        return False


# ============================================================ 企业微信
WECOM_BASE = "https://qyapi.weixin.qq.com/cgi-bin/webhook"
# 企业微信限制：text 2048 字节、markdown 4096 字节、文件 20MB
WECOM_TEXT_LIMIT = 2000
WECOM_MD_LIMIT = 4000
WECOM_FILE_LIMIT = 20 * 1024 * 1024


def _truncate_bytes(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    cut = raw[: limit - 3]
    while True:
        try:
            return cut.decode("utf-8") + "…"
        except UnicodeDecodeError:
            cut = cut[:-1]


def _wecom_target(env: dict) -> tuple[str, str]:
    """从环境变量解析企业微信 webhook 与 key，返回 (send_url, key)。"""
    hook = (env.get("WECHAT_WEBHOOK") or "").strip()
    key = (env.get("WECHAT_KEY") or "").strip()
    if hook:
        if hook.startswith("http"):
            if "key=" in hook:
                key = hook.split("key=", 1)[1].split("&")[0]
            return hook, key
        # 只填了 key
        key = hook
    if key:
        return f"{WECOM_BASE}/send?key={key}", key
    return "", ""


def _wecom_post(url: str, payload: dict) -> bool:
    try:
        r = requests.post(url, json=payload, timeout=30)
        data = r.json()
        ok = data.get("errcode", -1) == 0
        if not ok:
            log.error("企业微信发送失败：%s", data)
        return ok
    except Exception as exc:  # noqa: BLE001
        log.error("企业微信发送异常：%s", exc)
        return False


def wecom_send_text(url: str, content: str) -> bool:
    return _wecom_post(url, {"msgtype": "text", "text": {"content": _truncate_bytes(content, WECOM_TEXT_LIMIT)}})


def wecom_send_markdown(url: str, content: str) -> bool:
    return _wecom_post(url, {"msgtype": "markdown", "markdown": {"content": _truncate_bytes(content, WECOM_MD_LIMIT)}})


def wecom_upload_media(key: str, path: Path) -> str:
    """上传临时素材，返回 media_id（3 天内有效，可直接发到群里）。"""
    if not key:
        log.error("企业微信缺少 key，无法上传文件")
        return ""
    if not path.exists():
        log.error("企业微信上传文件不存在：%s", path)
        return ""
    size = path.stat().st_size
    if size < 10:
        # 企业微信对空文件/极小文件返回 40006 invalid file size
        log.warning("企业微信跳过过小文件（%d 字节）：%s", size, path.name)
        return ""
    if size > WECOM_FILE_LIMIT:
        log.error("企业微信文件超过 20MB 限制（%.1fMB）：%s", size / 1048576, path.name)
        return ""
    url = f"{WECOM_BASE}/upload_media?key={key}&type=file"
    try:
        with path.open("rb") as fh:
            r = requests.post(
                url,
                files={"media": (path.name, fh, "application/octet-stream")},
                timeout=600,
            )
        data = r.json()
        media_id = data.get("media_id", "")
        if not media_id:
            log.error("企业微信上传文件失败（%s）：%s", path.name, data)
        else:
            log.info("企业微信上传成功：%s（%.1fMB）", path.name, size / 1048576)
        return media_id
    except Exception as exc:  # noqa: BLE001
        log.error("企业微信上传异常（%s）：%s", path.name, exc)
        return ""


def wecom_send_file(url: str, media_id: str) -> bool:
    if not media_id:
        return False
    return _wecom_post(url, {"msgtype": "file", "file": {"media_id": media_id}})


def wecom_push(
    env: dict,
    title: str,
    lines: list[str],
    video_path: Path | None = None,
    video_url: str = "",
    docs: list[Path] | None = None,
) -> dict[str, bool]:
    """企业微信群机器人：一条 markdown 摘要 + 逐个上传文件（视频/文档）。"""
    url, key = _wecom_target(env)
    res: dict[str, bool] = {}
    if not url:
        return res

    md = f"**{title}**\n" + "\n".join(lines)
    if video_url:
        md += f"\n[▶ 下载视频]({video_url})"
    res["wecom_markdown"] = wecom_send_markdown(url, md)

    if video_path and Path(video_path).exists():
        mid = wecom_upload_media(key, Path(video_path))
        res["wecom_video"] = wecom_send_file(url, mid)

    for doc in docs or []:
        p = Path(doc)
        if not p.exists():
            continue
        mid = wecom_upload_media(key, p)
        res[f"wecom_doc_{p.name}"] = wecom_send_file(url, mid)

    return res


# ============================================================ 统一入口
def notify_all(
    env: dict,
    title: str,
    lines: list[str],
    video_path: Path | None = None,
    video_url: str = "",
    docs: list[Path] | None = None,
    force_dingtalk: bool = False,
) -> dict:
    """按环境变量里配置的通道逐个推送，返回每个通道的结果。

    用户要求：只用钉钉推送（企业微信已移除）。钉钉是唯一主通道，成功/失败都发。
    force_dingtalk 保留兼容旧调用，语义不变（告警留痕）。
    """
    results: dict[str, bool] = {}

    text = title + "\n\n" + "\n".join(lines)
    if video_url:
        text += f"\n\n[▶ 下载视频]({video_url})"

    # 1) 飞书 webhook
    fs_hook = env.get("FEISHU_WEBHOOK", "")
    if fs_hook:
        results["feishu_webhook"] = feishu_webhook(fs_hook, title, lines, video_url)

    # 2) 飞书自建应用（直接发文件）
    fs_id = env.get("FEISHU_APP_ID", "")
    fs_secret = env.get("FEISHU_APP_SECRET", "")
    fs_chat = env.get("FEISHU_CHAT_ID", "")
    if fs_id and fs_secret and fs_chat and video_path and video_path.exists():
        try:
            app = FeishuApp(fs_id, fs_secret, fs_chat)
            key = app.upload_file(video_path)
            if key:
                results["feishu_app_file"] = app.send_file(key)
                app.send_text(title + "\n" + "\n".join(lines))
            else:
                results["feishu_app_file"] = False
        except Exception as exc:  # noqa: BLE001
            log.error("飞书应用推送异常：%s", exc)
            results["feishu_app_file"] = False

    # 3) 企业微信已按用户要求移除（曾为主通道，现统一走钉钉）
    # 保留 wecom_push 等函数定义以备将来恢复，但 notify_all 不再调用。

    # 4) 钉钉（唯一主通道：配置了就发，成功/失败都同步）
    dt_hook = env.get("DINGTALK_WEBHOOK", "")
    if dt_hook:
        if force_dingtalk:
            log.warning("发送钉钉告警（登录失败等必须留痕场景）")
        else:
            log.info("钉钉作为唯一主通道推送（成功也发）")
        results["dingtalk_webhook"] = dingtalk_webhook(
            dt_hook,
            env.get("DINGTALK_SECRET", ""),
            title,
            text,
            env.get("DINGTALK_KEYWORD") or "分析",
        )

    if not results:
        log.warning("没有配置任何推送通道（钉钉/飞书），跳过推送")
    return results
