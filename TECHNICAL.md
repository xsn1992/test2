# 股市点评视频自动生产 + 企业微信/飞书/钉钉推送（GitHub Actions 版）

工作日 **每天 3 条**（09:00 早报 / 12:00 午报 / 23:00 晚间复盘），周末只在**周日 21:00** 出一条「周末晚报」（北京时间）。自动出片：大模型联网写稿 → 合规清洗 → 配音 → 生成竖屏视频 → 推送企业微信/飞书/钉钉，你下载后自己发布。

> 本轮更新：排期改为「工作日 3 条（09:00 / 12:00 / 23:00）+ 周日 1 条（21:00）」；晚间 23:00 可看到美股开盘走势并写入提示词；停用本地行情抓取（改由 DeepSeek 网页版联网检索）；新增**企业微信**推送、**登录失败告警**。

---

## 关于 AMD 网关的实测结论（重要）

| 测试项 | 结果 |
|---|---|
| `/v1/chat/completions` 基础对话 | ✅ 正常，OpenAI 兼容 |
| 模型列表 `/v1/models` | ✅ 16 个模型，DeepSeek-V4.1-Flash 上下文 1M，支持 function calling |
| **原生联网搜索** | ❌ **不支持**，直接报 `does not support native web search` |
| `:online` 后缀 | ❌ 404，不支持 |
| `plugins` 插件 | ⚠️ 只支持 `response-healing`（修复畸形 JSON），没有 web 插件 |
| 模型回退 | ✅ 主模型 404 后自动切 Hy4-flash 成功 |
| 响应速度 | 慢，简单问答约 5–7 秒，长文约 40 秒 |

**结论：这个网关不能自己联网查行情。** 所以行情数据必须自己取，再喂给模型。
代码里用东方财富 + 腾讯的公开接口（`src/market.py`，纯 requests，不依赖 akshare），
取到的数字准确，模型只负责「写」。

---

## 两种 provider（级联使用）

`config.yaml` 里配置**级联顺序**，前一个失败自动换下一个，保证不断更：

```yaml
llm:
  providers:
    - deepseek_web     # 先试网页版（免费 + 自带联网搜索）
    - api              # 网页版被风控/超时/登录失效时，自动退回 API
```

### A. `api` —— OpenAI 兼容接口

AMD 网关，主备模型自动回退，带完整重试退避（见下节）。

### B. `deepseek_web` —— Playwright 驱动 DeepSeek 网页版

DeepSeek 官方网页版/App **自带免费联网搜索**，但它不是 API。这里用浏览器自动化：
打开 chat.deepseek.com → 点「开启新对话」→ 点开「联网搜索」→ 输入 → 等流式回答结束 → 取文本。

**登录需要准备什么（`python -m src.deepseek_web --login`）：**

1. 一台**能弹出图形界面浏览器**的电脑（Windows / macOS 桌面，不能是纯命令行服务器）。
2. 已装好依赖：`pip install playwright && playwright install chromium`（约 150MB 浏览器内核）。
3. 一个 **DeepSeek 账号**：手机号 + 短信验证码，或微信/扫码登录（网页版支持手机号验证码、密码、微信扫码）。
4. 人工操作 1 分钟：脚本会打开 `chat.deepseek.com`，你在浏览器里完成登录，回到终端按回车，就会生成 `deepseek_state.json`。
5. 想放到 Actions 用，再把 `deepseek_state.json` 转 base64 存进仓库 Secret `DEEPSEEK_STATE_B64`。

**首次使用（必须做一次）：**

```bash
pip install playwright && playwright install chromium
python -m src.deepseek_web --login     # 弹出浏览器，手机号/扫码登录后按回车
# 生成 deepseek_state.json，之后复用
```

**在 GitHub Actions 上用：**

```bash
# 本地把登录态转成 base64
base64 -w0 deepseek_state.json > state.b64
# 把内容填进仓库 Secrets：DEEPSEEK_STATE_B64
```

workflow 里会自动解码还原。**但要注意**：Actions 出口是机房 IP，DeepSeek 网页版对机房 IP 风控较严，建议在固定家庭宽带的机器上跑这一步。

**容错告警（本轮新增）：** `deepseek_web` 一旦失败，`main.py` 会立刻通过企业微信发告警：

| 情况 | 告警标题 | 之后发生什么 |
|---|---|---|
| 登录态失效 / 缺 `deepseek_state.json` / 找不到输入框（登录页） / 验证码 | ⚠️ DeepSeek 网页版登录失败 | 自动回退 `api` 继续出片，内容不受影响；提示你重跑 `--login` 并更新 `DEEPSEEK_STATE_B64` |
| 超时 / 断流 / 页面改版等非登录问题 | ⚠️ DeepSeek 网页版调用失败（已自动回退） | 自动回退 `api` 继续出片 |
| 全部 provider 都失败 | ❌ 本期内容生成失败 | 本期无视频，请检查密钥/网络/额度后手动重跑 |

**可能遇到的问题：**

| 问题 | 处理 |
|---|---|
| 登录态失效 | 重跑 `--login`，把新的 `deepseek_state.json` 重新做 base64 覆盖 `DEEPSEEK_STATE_B64` |
| 找不到输入框/按钮 | 改 `config.yaml` 的 `deepseek_web.selectors`，不用改代码 |
| 网页版每日额度用尽 | 换账号或直接依赖 `api` 回退 |
| 等待超时 | 调大 `deepseek_web.timeout`（默认 300 秒） |
| 触发验证码 | 截图会存到 `output/`，人工过一次 |

> 网页版没有 system 角色，代码会把系统提示拼进 user 消息一起发。
> 网页版是流式输出，`_wait_answer` 靠「停止生成按钮消失 + 文本连续稳定 3 次」判定完成。

---

## 怎么控制出口 IP（避开 DeepSeek 风控）

### 先说事实：GitHub 托管 runner 的 IP 池有多大

GitHub 官方只发布 IP 段列表，不保证任何稳定性。实测抓 `https://api.github.com/meta`：

| 指标 | 数值 |
|---|---|
| actions IP 段总数 | **7475** 段（IPv4 5790 段 + IPv6） |
| IPv4 地址总量 | 约 **2917 万个**（全部 Azure） |
| 单次 job 内 | 一个 IP，job 期间不变 |
| 两次 job 之间 | 从池里重新分配，**多数情况不同，偶尔连续相同** |

**结论：每次运行换一个的概率很高，而且你没有任何手段让它固定。** GitHub 不提供 sticky IP，
也没有"给 runner 绑定固定出口"的官方能力。

### 所以，全自动 + GitHub Actions 的正解不是硬刚风控

用 **provider 级联**：网页版能用就用，被拦就自动退回 API。

```yaml
llm:
  providers:
    - deepseek_web   # 先试免费的网页版联网
    - api            # 失败自动退回 AMD 网关（不看 IP 类型）
```

代码里 `analyze.py` 按顺序尝试，前一个抛异常就换下一个，全失败才报错。
实测：`deepseek_web` 因环境缺失失败后，33 秒内自动落到 `api` 并成功出稿。

**只要 api 这条兜底在，DeepSeek 风控就永远不会导致断更**——最多是那条视频少了联网增强。

### 想进一步降低网页版被拦概率

| 手段 | 做法 | 效果 |
|---|---|---|
| 降低频率 | 一天 3 次已经很低，别再加密 | 中 |
| 随机延迟 | `runtime.startup_jitter_seconds: 300`（已默认开启，仅定时触发生效） | 小 |
| 固定指纹 | storage_state 复用 + 固定 UA/时区/语言（已做） | 中 |
| 降低失败即降级 | provider 级联（已做） | **最关键** |
| 换出口 IP | 见下面三条路 | 高，但要额外投入 |

### 如果还是想要固定 IP（三条路）

GitHub 托管 runner 的出口 IP 是 Azure 机房段，**而且每次运行都不一样** —— 你控制不了。
登录态从不同 IP 进出，DeepSeek 网页版很快会要求验证码。三条路：

### 方案 A：自建 runner（推荐，家宽固定 IP）

把执行机器换成你自己的电脑（家用宽带，IP 固定且是住宅段）。

1. 仓库 → Settings → Actions → Runners → **New self-hosted runner**
2. 按页面给的命令在那台机器上装 runner，然后运行 `./run.sh`（Linux/macOS）或 `run.cmd`（Windows）
3. 在那台机器上装好依赖：`python3.11`、`ffmpeg`、`fonts-noto-cjk`、`pip install -r requirements.txt`、`playwright install chromium`
4. 仓库 → Settings → Variables → 新建 **`RUNNER_LABEL` = `self-hosted`**

workflow 里 `runs-on: ${{ vars.RUNNER_LABEL || 'ubuntu-latest' }}`，设了这个变量就自动切过去。
登录态文件直接放本机，不用再往 Secrets 里塞 base64。

> Windows 机器也能当 runner：装个 WSL2，在 WSL 里跑 Linux runner 最省事（步骤和上面完全一样）。

### 方案 B：Tailscale 出口节点（保留 Actions，但流量从家里出）

Actions 跑在 GitHub，但网络出口走你家宽带：

1. 家里机器：`tailscale up --advertise-exit-node`，在 Tailscale 后台批准该节点为 exit node
2. Actions 里加一步：装 tailscale → `tailscale up --authkey=${{ secrets.TS_AUTHKEY }} --exit-node=<家里节点名>`
3. 之后所有流量（包括浏览器）都从你家的 IP 出去

缺点：多一个依赖，Tailscale 节点要是没开机就整条链路断掉。

### 方案 C：干脆不走 Actions

用 Windows 任务计划程序 / cron 在本机定时跑 `python -m src.main`，
Actions 只负责出片不发布。最省事，也最不容易翻车。

### 小结

| 方案 | IP 来源 | 稳定性 | 折腾程度 |
|---|---|---|---|
| A 自建 runner | 家宽固定 | 高 | 中 |
| B Tailscale 出口 | 家宽固定 | 中 | 高 |
| C 本机定时任务 | 家宽固定 | 高 | 低 |
| 默认托管 runner | Azure 机房，每次变 | 低 | 零 |

**如果只是为了跑 `provider: api`（AMD 网关），机房 IP 完全没问题** —— 走 API 不看 IP 类型，
只有 `deepseek_web` 这种网页自动化才需要管出口 IP。

---

## 架构

```
GitHub Actions（工作日 3 个 cron：09:00 / 12:00 / 23:00 + 周日 21:00，北京时间）
        │
        ▼
  slot.py          自动判定 早/中/晚 + 交易日/周末
        │
        ▼
  market.py        已停用（行情由模型联网检索；文件保留备回退）
        │          取不到时自动降级，不影响出片
        ▼
  prompts.py       按「时段 × 场景」拼提示词，行情快照注入其中
        │
        ▼
  llm.py           重试 + 退避 + 模型回退（免费网关的核心保障）
        │
        ▼
  analyze.py       JSON 解析 + 修复重试
        │
        ▼
  sanitize.py      合规清洗（红线删句 / 绝对化替换 / 引流删句）
        │
        ▼
  tts.py           edge-tts 配音（免费）
        │
        ▼
  render_video.py  Pillow 画 1080×1920 幻灯片 → ffmpeg 合成 mp4
        │
        ▼
  host.py          上传 GitHub Release → 公开下载链接
        │
        ▼
  notify.py        推送企业微信 / 飞书 / 钉钉（视频 + 文档）
```

---

## 免费网关的重试机制（`src/llm.py`）

免费模型断流、限速是常态，这里做了四层保障：

| 故障 | 处理 |
|---|---|
| **429 限速** | 指数退避（3s → 6s → 12s → 24s），优先读 `Retry-After` 头 |
| **5xx 网关错误** | 同上，退避重试 |
| **超时 / 连接重置** | 重试，`timeout` 默认 180s |
| **返回空内容（断流）** | 判定为失败，重试 |
| **4xx（除 429）** | 该模型不可用，立刻切下一个模型 |
| **模型全挂** | 抛 `LLMError`，日志记录最后一次错误 |
| **JSON 畸形** | 1) 开 `response-healing` 插件；2) 解析失败再问一次「只输出 JSON」 |

配置在 `config.yaml`：

```yaml
llm:
  models: [DeepSeek-V4.1-Flash, Hy4-flash]   # 主备回退
  timeout: 180
  max_retries: 4
  base_wait: 3
  max_wait: 60
  plugins:
    - id: response-healing
```

每个模型重试 `max_retries` 次，全失败才换下一个；两个都挂才整体失败。

---

## 排期

| 时间（北京时间） | 工作日（周一–周五） | 周末 |
|---|---|---|
| 09:00 | **早盘前瞻**：昨日回顾 + 隔夜外围 + 今日观察框架 | — |
| 12:00 | **午间点评**：半日量价 + 领涨领跌 + 下午观察点 | — |
| 21:00 | — | **周末晚报**（仅周日）：串起周末外围与政策 + 周一观察框架 |
| 23:00 | **晚间复盘**：A 股全天复盘 + 情绪 + 板块轮动 + **美股开盘走势**（三大指数/美债/美元/黄金原油/中概/A50）+ 明日框架 | — |

时段由 `slot.py` 按北京时间自动判定，工作流也支持 `workflow_dispatch` 手动指定。
GitHub Actions 的 cron 用 UTC（周一到周五 `1-5`，周日 `0`）：
`0 1 * * 1-5`（09:00 早报）/ `0 4 * * 1-5`（12:00 午报）/ `0 15 * * 1-5`（23:00 晚间复盘）/ `0 13 * * 0`（周日 21:00 周末晚报）。

---

## 推送通道

### 方式 A：飞书群机器人 webhook（最快）

群设置 → 群机器人 → 添加自定义机器人 → 复制 webhook → 填 `FEISHU_WEBHOOK`。

### 方式 B：飞书自建应用（推荐，直接发 mp4 文件）

webhook 只能发链接。要直接收到 mp4 附件：open.feishu.cn 创建企业自建应用 → 开通 `im:resource`、`im:message` → 填 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_CHAT_ID`。

### 方式 C：钉钉群机器人（企业微信的备用通道）

填 `DINGTALK_WEBHOOK` + `DINGTALK_SECRET`（加签，可留空）。
机器人安全设置选「自定义关键词」，关键词填 **分析**（`DINGTALK_KEYWORD`，默认就是「分析」，代码会自动补进标题和正文，不用你手动改文案）。

**触发规则：** 企业微信是主通道，**只有企业微信没配、或企业微信推送失败（主消息或视频没发出去）时才会发钉钉**，避免重复打扰。
钉钉机器人不支持发文件，发的是 markdown 摘要 + Release 下载链接。

### 方式 D：企业微信群机器人（主通道，视频 + 文档直接发群）

企业微信群 → 群设置 → 群机器人 → 添加 → 复制 webhook 地址，然后二选一填：

```bash
WECHAT_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxx
# 或者只填 key
WECHAT_KEY=xxxx
```

推送内容：**一条 markdown 摘要** + **`final.mp4` 视频文件** + **`brief.md`（人读文案）+ `script.json` + `compliance_report.json`**。
文件走 `upload_media` 临时素材接口（单文件上限 20MB），所以你不用再点下载链接。

> 企业微信机器人限频 20 条/分钟；本项目一次推送约 4~5 条消息，完全够用。

四个通道可同时配，互不影响；告警（DeepSeek 登录失败等）走同一套通道发文本，同样享受「企信失败 → 钉钉兜底」。

---

## 快速开始

```bash
pip install -r requirements.txt
cp .env.example .env       # 填 LLM_API_KEY 和推送通道
export LLM_API_KEY=rc-xxxx
python -m src.main --slot evening --mode trading
```

产物在 `output/YYYY-MM-DD_时段/`：`script_raw.json`、`script.json`、`brief.md`、`compliance_report.json`、`voice.mp3`、`slides/*.png`、`final.mp4`。

### GitHub Secrets

| Secret | 说明 |
|---|---|
| `LLM_API_KEY` | AMD 网关 key |
| `LLM_BASE_URL` | `https://developer.amd.com.cn/radeon/api/v1` |
| `DEEPSEEK_STATE_B64` | DeepSeek 网页版登录态（`base64 -w0 deepseek_state.json`），可选；没配则自动走 `api` |
| `WECHAT_WEBHOOK` 或 `WECHAT_KEY` | 企业微信群机器人（推荐） |
| `FEISHU_WEBHOOK` | 飞书群机器人 |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_CHAT_ID` | 飞书自建应用 |
| `DINGTALK_WEBHOOK` / `DINGTALK_SECRET` | 钉钉机器人（备用通道，关键词默认「分析」） |

---

## 自动化容错清单（已加固）

按「哪一步可能挂 → 挂了怎么办」逐项兜底，任何一步出问题都会走企业微信（失败则钉钉）告警：

| 风险点 | 兜底措施 |
|---|---|
| DeepSeek 登录态失效 / 缺文件 / 触发验证码 / 找不到输入框 | 判为登录失败 → 企业微信告警「⚠️ DeepSeek 网页版登录失败」→ 自动回退 `api` 继续出片 |
| DeepSeek 页面改版、超时、额度用尽 | 告警「⚠️ 网页版调用失败（已自动回退）」→ 回退 `api` |
| 两个 provider 都失败 | 告警「❌ 本期内容生成失败」，退出码 3 |
| 模型返回畸形 JSON / 缺 sections / 类型不对 | 归一化校验 → 失败追问一次 → 仍不行换下一个 provider |
| 行情接口挂（东财/腾讯/涨停池） | 逐项 try 兜底成空，字段非数字直接跳过，不让 `:+.2f` 崩掉 |
| 免费网关限速 / 断流 / 空回复 | 指数退避重试 3 次 + 主备模型回退（`timeout` 120s） |
| TTS 卡死或失败 | 120s 超时保护，失败降级为无声视频 |
| ffmpeg 合成失败 | 不用已废弃的 `-vsync`，显式 `libx264`；失败把 stderr 写进日志并告警 |
| 同一时段重跑，Release 同名文件 422 | 自动删旧 asset 再重传 |
| Actions cron 延迟，9 点跑成 10 点被判成午间 | 用 `github.event.schedule` 反推时段，强制 `--slot` |
| 同一时段并发跑互相覆盖 | `concurrency` 分组串行 |
| Playwright 安装失败 | `continue-on-error`，不阻塞主流程，自动走 `api` |
| 登录态 base64 解码失败 | 容忍失败并删除坏文件，走告警 + 回退 |
| 企业微信推送失败 | 自动切钉钉机器人（自动补关键词「分析」） |
| 合规复检不通过 / 出片异常 / 推送异常 | 各自捕获并告警，不会静默失败 |

> ⚠️ 还有一个 GitHub 自身的坑：**公开仓库 60 天没有任何提交，Actions 定时任务会被自动禁用**。长期跑建议每月手动点一次 re-run 或提交一次小改动。

---

## 已知限制

1. **网关不支持联网搜索**，行情靠 `market.py` 取；取不到时模型会做定性描述（提示词里已约束不许编数字）。
2. **免费模型慢**：单次生成约 40 秒，加上重试，单条最坏情况几分钟。workflow `timeout-minutes: 40` 够用。
3. **东财接口偶发不稳**，指数有腾讯兜底；板块/涨停家数取不到会跳过。
4. GitHub Actions cron 会延迟几分钟到几十分钟，属正常。
5. GitHub Release 下载链接需要仓库公开；私有仓库请用飞书自建应用发文件。
6. 视频是图文轮播，不是动态画面。
7. **财经内容资质**：抖音对财经类内容有认证要求，手动发布时仍需注意平台规则。

---

## 免责声明

本项目仅用于技术学习与内容生产自动化演示。使用者需自行确保内容符合《证券法》《广告法》及平台规则，并对发布内容承担全部责任。作者不构成任何投资建议。
