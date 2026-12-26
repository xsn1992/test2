// Cloudflare Worker：定时触发 GitHub Actions workflow_dispatch + 触发后健康检查（自动重试/取消卡死）
// 排期（UTC）：dispatch cron 全部用「每天」触发（0 1,4,13,15 * * *），
// 具体是工作日还是周日由代码按 scheduledTime 的 UTC 星期判断后跳过/执行，
// 这样不依赖 Cloudflare cron 的 day-of-week 数字语义（其 1=周日 与标准 0=周日 不一致，易踩坑）：
//   周一~周五 01:00 → 北京 09:00 早报（morning）
//   周一~周五 04:00 → 北京 12:00 午报（noon）
//   周一~周五 15:00 → 北京 23:00 晚间复盘（evening）
//   周日      13:00 → 北京 21:00 周末晚报（evening，mode 自动判 weekend）
// 另有健康检查 cron（12,30 * * * *）：
//   在每次触发后 12 分钟 / 30 分钟检查对应时间窗内的 run：
//     - 有 success → 不动
//     - 有仍在运行且未超过 8 分钟 → 不动（正常跑 4~5 分钟）
//     - 有仍在运行但已超过 8 分钟 → 判定卡死，先 cancel 再重试一次
//     - 没有 run / 全部失败或被取消 → 重试一次
//   重试仍走同一个 workflow_dispatch（workflow 里有 concurrency 排队 + 幂等检查，不会重复推送）。
// 需要 Secret：GH_TOKEN（GitHub token，仅 xsn1992/test2 的 Actions: Read and write）

const REPO_OWNER = "xsn1992";
const REPO_NAME = "test2";
const WORKFLOW_FILE = "daily.yml";
const REF = "main";

// 排期表：hour 为 UTC 小时，dows 为 UTC 星期（0=周日）
const SCHEDULE = [
  { hour: 1, slot: "morning", dows: [1, 2, 3, 4, 5] },
  { hour: 4, slot: "noon", dows: [1, 2, 3, 4, 5] },
  { hour: 15, slot: "evening", dows: [1, 2, 3, 4, 5] },
  { hour: 13, slot: "evening", dows: [0] },
];
const CHECK_MINUTES = [12, 30]; // 健康检查在每小时 :12 / :30 执行（对应 :00 的触发）
const STUCK_MS = 8 * 60 * 1000; // run 运行超过 8 分钟仍 in_progress 视为卡死

function ghHeaders(env) {
  return {
    Authorization: `Bearer ${env.GH_TOKEN}`,
    Accept: "application/vnd.github+json",
    "Content-Type": "application/json",
    "User-Agent": "cf-worker-market-briefing",
  };
}

async function dispatch(env, slot, probeOnly) {
  const url = `https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/actions/workflows/${WORKFLOW_FILE}/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: ghHeaders(env),
    body: JSON.stringify({
      ref: REF,
      inputs: {
        slot,
        use_warp: "1",
        probe_only: probeOnly ? "1" : "0",
        visual_test: "0",
        force_login: "0",
        refresh_warp_key: "0",
        force: "0",
      },
    }),
  });
  const text = await res.text();
  console.log(`dispatch slot=${slot} probe_only=${probeOnly ? 1 : 0} status=${res.status} body=${text.slice(0, 200)}`);
  if (!res.ok) throw new Error(`dispatch failed ${res.status}: ${text.slice(0, 200)}`);
  return res;
}

async function cancelRun(env, runId) {
  const url = `https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/actions/runs/${runId}/cancel`;
  const res = await fetch(url, { method: "POST", headers: ghHeaders(env) });
  const text = await res.text();
  console.log(`cancel run ${runId} status=${res.status} body=${text.slice(0, 120)}`);
}

async function listRecentRuns(env) {
  const url = `https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/actions/runs?event=workflow_dispatch&per_page=30`;
  const res = await fetch(url, { headers: ghHeaders(env) });
  if (!res.ok) throw new Error(`list runs failed ${res.status}: ${(await res.text()).slice(0, 200)}`);
  const data = await res.json();
  return data.workflow_runs || [];
}

// 触发后健康检查：时间窗 [slotTime-2min, slotTime+10min] 内找对应的 run
async function healthCheck(env, item, slotTimeMs) {
  const runs = await listRecentRuns(env);
  const lo = slotTimeMs - 2 * 60 * 1000;
  const hi = slotTimeMs + 10 * 60 * 1000;
  const inWindow = runs.filter((r) => {
    const t = Date.parse(r.created_at);
    return t >= lo && t <= hi;
  });
  const now = Date.now();
  if (inWindow.length === 0) {
    console.log(`check ${item.slot}: 时间窗内没有 run（疑似未触发），重新 dispatch`);
    await dispatch(env, item.slot, false);
    return;
  }
  console.log(`check ${item.slot}: ` + inWindow.map((r) => `${r.id}:${r.status}/${r.conclusion}`).join(", "));
  if (inWindow.some((r) => r.conclusion === "success")) {
    console.log("check: 已成功，无需处理");
    return;
  }
  const running = inWindow.filter((r) => r.status !== "completed");
  const stuck = running.filter((r) => now - Date.parse(r.created_at) > STUCK_MS);
  const alive = running.filter((r) => now - Date.parse(r.created_at) <= STUCK_MS);
  if (alive.length > 0) {
    console.log("check: 仍在正常运行，跳过重试");
    return;
  }
  if (stuck.length > 0) {
    console.log("check: 有 run 卡死超过 8 分钟，先取消再重试");
    for (const r of stuck) {
      await cancelRun(env, r.id);
    }
    await dispatch(env, item.slot, false);
    return;
  }
  console.log("check: 全部失败/被取消，自动重试一次");
  await dispatch(env, item.slot, false);
}

export default {
  async scheduled(event, env, ctx) {
    const d = new Date(event.scheduledTime);
    const hour = d.getUTCHours();
    const minute = d.getUTCMinutes();
    const dow = d.getUTCDay(); // 0=周日

    // 健康检查分支（每小时 :12 / :30）
    if (CHECK_MINUTES.includes(minute)) {
      const item = SCHEDULE.find((s) => s.hour === hour && s.dows.includes(dow));
      if (!item) {
        console.log(`skip check cron=${event.cron} utc=${d.toISOString()}`);
        return;
      }
      const slotTimeMs = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate(), hour, 0, 0);
      await healthCheck(env, item, slotTimeMs);
      return;
    }

    // 正常触发分支（每小时 :00）
    if (minute !== 0) {
      console.log(`skip cron=${event.cron} utc=${d.toISOString()}`);
      return;
    }
    const item = SCHEDULE.find((s) => s.hour === hour && s.dows.includes(dow));
    if (!item) {
      console.log(`skip cron=${event.cron} utc=${d.toISOString()}`);
      return;
    }
    await dispatch(env, item.slot, false);
  },

  // 手动测试入口：需带 X-Test-Key: <GH_TOKEN> 请求头，避免被随意触发
  async fetch(request, env) {
    const key = request.headers.get("x-test-key");
    if (!env.GH_TOKEN || key !== env.GH_TOKEN) {
      return new Response("not found", { status: 404 });
    }
    const url = new URL(request.url);
    const slot = url.searchParams.get("slot") || "morning";
    const probeOnly = url.searchParams.get("probe_only") === "1";
    try {
      const r = await dispatch(env, slot, probeOnly);
      return new Response(`ok status=${r.status}`, { status: 200 });
    } catch (e) {
      return new Response(`error: ${e.message}`, { status: 500 });
    }
  },
};
