# 定时触发配置（Cloudflare Worker）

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

所以 workflow 里已移除 `schedule`，改由 **Cloudflare Worker 的 Cron Trigger** 在固定时间调用
GitHub API 的 `workflow_dispatch`（即时触发，实测 1 分钟内开跑）。

---

## 架构

```
Cloudflare Cron Trigger（2 条）
  ├─ 0 1,4,13,15 * * *  触发：worker.js scheduled() 按 UTC 星期/小时过滤
  │    ├─ 周一~周五 01:00 UTC → slot=morning  （北京 09:00 早报）
  │    ├─ 周一~周五 04:00 UTC → slot=noon     （北京 12:00 午报）
  │    ├─ 周一~周五 15:00 UTC → slot=evening  （北京 23:00 晚间复盘）
  │    └─ 周日      13:00 UTC → slot=evening  （北京 21:00 周末晚报）
  │    └─ POST https://api.github.com/repos/xsn1992/test2/actions/workflows/daily.yml/dispatches
  └─ 12 * * * *  健康检查：触发后 12 分钟（每小时 :12）检查对应时间窗内的 run
       ├─ 已 success        → 不动
       ├─ 仍 in_progress    → 不动（避免重复推送）
       └─ 无 run / 失败 / 被取消 → 自动重新 dispatch 一次（兜底漏推）
```

- 账号：`271a930810c8b2704e1c6e14e50216fd`，Worker 名：`market-briefing-cron`
- 子域：`market-briefing-cron.zzzaa301.workers.dev`（国内网络不可直连，不影响 cron）
- Secret：`GH_TOKEN`（GitHub token，需要 `xsn1992/test2` 的 Actions: Read and write）
- 文件：`cron-worker/worker.js` + `cron-worker/wrangler.toml`

> **为什么 4 个触发时刻合成 1 条 cron**：Cloudflare **免费版每账号最多 5 条 cron**
> （`cloud-mail` 已占 1 条），4 条拆开会超限（报错 `code 10072`）。cron 支持小时逗号列表，
> 合成 `0 1,4,13,15 * * *` 完全等价，代码按 `event.scheduledTime` 判断即可。

> **cron 为什么全用「每天」而不是 `* * 1-5`**：Cloudflare cron 的 day-of-week 语义是
> `1=周日`（与标准 `0=周日` 不一致），直接写星期容易踩坑，所以改成每天触发、由
> `worker.js` 按 `event.scheduledTime` 的 UTC 星期过滤后决定跳过/触发。

---

## 部署 / 修改流程（重要）

**必须用 wrangler 部署**，不要用裸 API 设 cron：

```bash
cd cron-worker
CLOUDFLARE_API_TOKEN=<token> CLOUDFLARE_ACCOUNT_ID=271a930810c8b2704e1c6e14e50216fd \
  npx wrangler deploy
```

成功后输出里应看到：

```
Deployed market-briefing-cron triggers
  schedule: 0 1,4,13,15 * * *
  schedule: 12 * * * *
```

> **踩过的坑**：用裸 API `PUT /accounts/{acc}/workers/scripts/{name}/schedules` 设 cron 时，
> 接口返回 `success: true`、`GET .../schedules` 也能查到 cron，但 Cloudflare 实际
> **一次都不会调度**（实测该 Worker 创建后 0 次调用；对照账号里 Dashboard 部署的
> `cloud-mail` 整点准时触发）。改用 `wrangler deploy`（会输出 "Deployed ... triggers"）
> 后，cron 立刻按时触发并成功触发 GitHub run。

首次部署（或重建 Worker）时还需要：

1. 设置 Secret：
   ```bash
   printf '<github_token>' | npx wrangler secret put GH_TOKEN
   ```
   （或 API `PUT .../workers/scripts/market-briefing-cron/secrets`）
2. `wrangler.toml` 里的 `[triggers] crons` 即为最终 cron 列表，改 cron 只需改该文件再 deploy。

---

## 验证

1. 看 Cloudflare 调用记录（GraphQL `workersInvocationsAdaptive`，scriptName=`market-briefing-cron`），
   对应整点后 1 分钟内应出现 `status: success` 的 invocation。
2. 看 GitHub Actions：https://github.com/xsn1992/test2/actions
   每次触发会出现一条 `workflow_dispatch` 记录。
3. 想只验证触发链路、不碰 DeepSeek：临时把 `worker.js` 里 `dispatch(env, slot, false)`
   改成 `true`（probe_only=1）并加一个测试 cron，验证完改回 `false` 再 deploy。
   注意 probe run 里「安装 Playwright / 主流程 / 上传产物」都会被跳过，属于正常。

---

## 手动测试 Worker 的 HTTP 入口（可选）

`worker.js` 的 `fetch` 入口可用来自动触发（需请求头 `X-Test-Key: <GH_TOKEN>`）：

```
GET https://market-briefing-cron.zzzaa301.workers.dev/?slot=noon&probe_only=1
X-Test-Key: <GH_TOKEN>
```

（本地国内网络访问 workers.dev 会被 DNS 污染，需在海外网络/代理下测。）

---

## 备用：手动触发 GitHub Actions

```bash
# 需要本机有 GH_TOKEN 环境变量
python gh_dispatch.py slot=noon use_warp=1 probe_only=0 visual_test=0 force_login=0 refresh_warp_key=0
```

---

## 漏推防护（2026-12-23 事故后新增）

### 事故：12-23 早报未推送
- 现象：Worker 01:00:22 UTC 正常触发，run `51213958086` 在 01:00:24 创建，但卡在
  **「启用 Cloudflare WARP」步骤** 直到 01:45:40 被 job 超时 cancelled，主流程根本没跑。
- 根因：WARP 步骤里的 `sudo`（Ubuntu 默认 `use_pty`）会给子命令另开 session，
  `timeout` 的进程组信号打不到真正的孙进程；只要还有子进程存活，runner 就一直等，
  连 step 的 `timeout-minutes: 6` 都救不回来。
- 修复（workflow `daily.yml`）：
  1. WARP 步骤所有逻辑放进 `setsid` 独立会话的子 shell，stdin/stdout/stderr 全重定向到日志文件
     → 孙进程残留也拿不到 runner 的 stdout 管道；
  2. 父 shell 只做看门狗轮询（最多 150 秒），超时按会话整组 `kill -9`，然后 `exit 0` 保证后续步骤执行；
  3. 各步骤补齐 `timeout-minutes`：Playwright 8 / 还原登录态 2 / 主流程 22 / 上传产物 5。
  - 验证：probe run `51256801929` 2 分 20 秒成功，WARP 步骤只用 4 秒（`warp_enabled=1`）。

### 兜底：Worker 健康检查 + 自动重试
- 新增 cron `12 * * * *`（每小时 :12），在每次触发后 12 分钟检查 `[slotTime-2min, slotTime+10min]`
  时间窗内的 workflow_dispatch run：
  - 已 `success` → 不动；
  - 仍有 `in_progress` → 不动（避免重复推送）；
  - 无 run / 全部失败或被取消 → **自动重新 dispatch 一次**（每个时段最多重试 1 次）。
- 仅处理 4 个档期小时（01/04/13/15 UTC），其余小时直接跳过，不调 GitHub API。
