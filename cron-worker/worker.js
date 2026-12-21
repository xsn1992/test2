// Cloudflare Worker：定时触发 GitHub Actions workflow_dispatch
// 排期（UTC）：cron 全部用「每天」触发（0 1/4/15/13 * * *），
// 具体是工作日还是周日由代码按 scheduledTime 的 UTC 星期判断后跳过/执行，
// 这样不依赖 Cloudflare cron 的 day-of-week 数字语义（其 1=周日 与标准 0=周日 不一致，易踩坑）：
//   周一~周五 01:00 → 北京 09:00 早报（morning）
//   周一~周五 04:00 → 北京 12:00 午报（noon）
//   周一~周五 15:00 → 北京 23:00 晚间复盘（evening）
//   周日      13:00 → 北京 21:00 周末晚报（evening，mode 自动判 weekend）
// 需要 Secret：GH_TOKEN（GitHub fine-grained token，仅 xsn1992/test2 的 Actions: Read and write）

const REPO_OWNER = "xsn1992";
const REPO_NAME = "test2";
const WORKFLOW_FILE = "daily.yml";
const REF = "main";

async function dispatch(env, slot, probeOnly) {
  const url = `https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/actions/workflows/${WORKFLOW_FILE}/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "User-Agent": "cf-worker-market-briefing",
    },
    body: JSON.stringify({
      ref: REF,
      inputs: {
        slot,
        use_warp: "1",
        probe_only: probeOnly ? "1" : "0",
        visual_test: "0",
        force_login: "0",
        refresh_warp_key: "0",
      },
    }),
  });
  const text = await res.text();
  console.log(`dispatch slot=${slot} probe_only=${probeOnly ? 1 : 0} status=${res.status} body=${text.slice(0, 200)}`);
  if (!res.ok) throw new Error(`dispatch failed ${res.status}: ${text.slice(0, 200)}`);
  return res;
}

export default {
  async scheduled(event, env, ctx) {
    const d = new Date(event.scheduledTime);
    const hour = d.getUTCHours();
    const dow = d.getUTCDay(); // 0=周日
    let slot = null;
    if (dow >= 1 && dow <= 5) {
      if (hour === 1) slot = "morning";
      else if (hour === 4) slot = "noon";
      else if (hour === 15) slot = "evening";
    } else if (dow === 0 && hour === 13) {
      slot = "evening";
    }
    if (!slot) {
      console.log(`skip cron=${event.cron} utc=${d.toISOString()}`);
      return;
    }
    await dispatch(env, slot, false);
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
