# 定时触发配置（cron-job.org）

## 为什么要换掉 GitHub 自带定时

GitHub Actions 的 `schedule` 事件是"进队列"而不是"准时执行"。2026-12-19 起本仓库的定时任务
被 GitHub 调度队列延迟 **4.5～5.5 小时**：

| 计划（北京时间） | 实际触发 | 延迟 |
|---|---|---|
| 12-19 09:00 早报 | 12-19 13:53 | +4h53m |
| 12-19 12:00 午报 | 12-19 17:45 | +5h45m |
| 12-19 18:00 晚报 | 12-19 23:24 | +5h24m |
| 12-20 09:00 早报 | 12-20 13:51 | +4h51m |
| 12-20 周日 21:00 晚报 | 12-21 01:38（还卡死被取消） | +4h38m |

所以 workflow 里已移除 `schedule`，改由 **cron-job.org** 在固定时间调用 GitHub API 的
`workflow_dispatch`（即时触发，实测 1 分钟内开跑）。

---

## 第一步：创建一个只用于触发的 GitHub Token（推荐 fine-grained）

1. GitHub 右上头像 → **Settings** → **Developer settings** → **Personal access tokens** → **Fine-grained tokens** → **Generate new token**
2. 填写：
   - Token name：`cron-job-trigger`
   - Expiration：`90 days`（到期前重新生成并替换，或选更长）
   - Repository access：**Only select repositories** → 勾选 `xsn1992/test2`
   - Permissions → Repository permissions → **Actions: Read and write**（其余保持默认）
3. 生成后复制 `github_pat_...`（只显示一次）。

> 用 fine-grained token 是因为它只能触发这一个仓库的 Actions，即使泄露也看不到代码和 Secrets。
> 之前的 classic token（`ghp_...`）权限过大，建议尽快在 Settings 里吊销。

---

## 第二步：在 cron-job.org 建 4 个定时任务

注册并登录 <https://cron-job.org> → **Cronjobs** → **Create cronjob**，每个任务按下面填。

**通用配置（4 个任务都一样）：**

- URL：
  ```
  https://api.github.com/repos/xsn1992/test2/actions/workflows/daily.yml/dispatches
  ```
- **Advanced** → Request method：`POST`
- **Advanced** → Headers（逐条添加）：
  | Key | Value |
  |---|---|
  | `Authorization` | `Bearer 你的github_pat_...` |
  | `Accept` | `application/vnd.github+json` |
  | `Content-Type` | `application/json` |
- **Advanced** → Timezone：`UTC`（如果界面没有时区选项，就按 UTC 表达式填）
- 调度方式选 **User-defined / cron expression**，按下表填 cron 和 Request body。

**4 个任务：**

| 标题 | cron（UTC） | 对应北京时间 | Request body |
|---|---|---|---|
| 早报 | `0 1 * * 1-5` | 周一~周五 09:00 | `{"ref":"main","inputs":{"slot":"morning","use_warp":"1","probe_only":"0","visual_test":"0","force_login":"0","refresh_warp_key":"0"}}` |
| 午报 | `0 4 * * 1-5` | 周一~周五 12:00 | `{"ref":"main","inputs":{"slot":"noon","use_warp":"1","probe_only":"0","visual_test":"0","force_login":"0","refresh_warp_key":"0"}}` |
| 晚间复盘 | `0 15 * * 1-5` | 周一~周五 23:00 | `{"ref":"main","inputs":{"slot":"evening","use_warp":"1","probe_only":"0","visual_test":"0","force_login":"0","refresh_warp_key":"0"}}` |
| 周末晚报 | `0 13 * * 0` | 周日 21:00 | `{"ref":"main","inputs":{"slot":"evening","use_warp":"1","probe_only":"0","visual_test":"0","force_login":"0","refresh_warp_key":"0"}}` |

> 周末晚报 `mode` 留空即可：程序按北京时间自动判定周日为 `weekend`，标题自动是「周末晚报」。
> 若 cron-job.org 界面要求时区选本地，就选 `Asia/Shanghai`，并把 cron 换成
> `0 9 * * 1-5` / `0 12 * * 1-5` / `0 23 * * 1-5` / `0 21 * * 0`。

**成功后**：GitHub API 返回 `204 No Content`（cron-job.org 的执行历史里能看到状态码 204）。

---

## 验证

- 在 cron-job.org 任务页面点 **Test run** 会**真的触发一次完整流程**（会调 DeepSeek 并推钉钉）。
  想只验证触发链路、不碰 DeepSeek，可把 body 里的 `"probe_only":"0"` 临时改成 `"1"` 再 Test run，
  测完改回 `0`。
- 也可以看 GitHub Actions 页面：https://github.com/xsn1992/test2/actions
  每次触发会出现一条 `workflow_dispatch` 记录，约 4~7 分钟跑完。

---

## 备用：手动触发

```bash
# 需要本机有 GH_TOKEN 环境变量
python gh_dispatch.py slot=noon use_warp=1 probe_only=0 visual_test=0 force_login=0 refresh_warp_key=0
```
