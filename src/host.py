"""把成片上传到 GitHub Release，拿到一个可直接下载的公开链接。

公开仓库的 release asset 不需要任何额外凭证，用 Actions 自带的 GITHUB_TOKEN 即可。
私有仓库的下载链接需要登录，这种情况请改用飞书自建应用直接发文件。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

import requests

log = logging.getLogger(__name__)

API = "https://api.github.com"


def upload_to_release(file_path: Path, tag: str) -> str:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        log.warning("缺少 GITHUB_TOKEN / GITHUB_REPOSITORY，跳过上传")
        return ""

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    try:
        r = requests.get(f"{API}/repos/{repo}/releases/tags/{tag}", headers=headers, timeout=30)
        if r.status_code == 200:
            rel = r.json()
        else:
            r = requests.post(
                f"{API}/repos/{repo}/releases",
                headers=headers,
                json={"tag_name": tag, "name": tag, "body": "自动生成的市场点评视频"},
                timeout=30,
            )
            rel = r.json()
            if "upload_url" not in rel:
                log.error("创建 release 失败：%s", rel)
                return ""

        upload_url = rel["upload_url"].split("{")[0]

        def _upload() -> requests.Response:
            with file_path.open("rb") as fh:
                return requests.post(
                    upload_url,
                    params={"name": file_path.name},
                    headers={**headers, "Content-Type": "video/mp4"},
                    data=fh,
                    timeout=600,
                )

        r = _upload()

        # 同名 asset 已存在（重跑同一时段会 422）→ 删掉旧的再传一次
        if r.status_code == 422:
            log.warning("release 里已存在同名 asset，删除后重传：%s", file_path.name)
            try:
                assets = requests.get(
                    f"{API}/repos/{repo}/releases/{rel['id']}/assets",
                    headers=headers,
                    timeout=30,
                ).json()
                for a in assets if isinstance(assets, list) else []:
                    if a.get("name") == file_path.name:
                        requests.delete(a["url"], headers=headers, timeout=30)
                r = _upload()
            except Exception as exc:  # noqa: BLE001
                log.warning("清理旧 asset 失败：%s", exc)

        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        url = data.get("browser_download_url", "")
        if not url:
            log.error("上传 asset 失败（HTTP %s）：%s", r.status_code, str(data)[:300])
        return url
    except Exception as exc:  # noqa: BLE001
        log.error("上传 release 异常：%s", exc)
        return ""
