// 台股掃描 Worker：靜態網頁之外，提供盤中即時掃描 API 與 12:00 Telegram 推播
// /api/scan            → 撈候選池最新報價，算亮燈
// /api/telegram-test   → 找到你的 Telegram 帳號並傳測試訊息
// 定時（平日 12:00 台北）→ 掃描，有亮燈就推 Telegram

const LIGHT = { maxDist: 0.03, minVolRatio: 1.0, rsiMax: 70, crossMax: 50 };
const MIS = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp";
const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36";
const SITE = "https://tw-stock-scanner.kuei1031.workers.dev";

// 台股成交量的「已累積佔全天比例」（09:00 起經過的分鐘數 → 比例），早盤量大、13:25 收盤集合競價再一波
const VOL_CURVE = [[0, 0], [15, 0.12], [30, 0.2], [60, 0.32], [90, 0.41], [120, 0.49], [150, 0.56],
  [180, 0.63], [210, 0.7], [240, 0.78], [265, 0.88], [270, 1]];

let memo = { at: 0, body: null };   // 同一台機器 15 秒內重複按，直接回上次結果，減少打證交所

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    if (url.pathname === "/api/scan") {
      try {
        if (Date.now() - memo.at < 15000 && memo.body) return json(memo.body);
        const body = await scan(env, url.origin);
        memo = { at: Date.now(), body };
        return json(body);
      } catch (e) {
        return json({ error: String(e && e.message || e) }, 502);
      }
    }
    if (url.pathname === "/api/telegram-test") return telegramTest(env);
    if (url.pathname === "/api/status") return json(await status(env));
    return env.ASSETS.fetch(req);
  },

  async scheduled(event, env, ctx) {
    if (event.cron === "0 4 * * 1-5") ctx.waitUntil(noonPush(env));
    else ctx.waitUntil(kickBatch(env));      // 15:25、17:10：叫 GitHub 跑盤後批次（GitHub 自己的排程常漏跑）
  },
};

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

/* ---------------- 時間 ---------------- */
function taipeiNow() {
  const t = new Date(Date.now() + 8 * 3600 * 1000);
  return {
    ymd: t.toISOString().slice(0, 10).replace(/-/g, ""),
    minutes: t.getUTCHours() * 60 + t.getUTCMinutes(),
    hms: t.toISOString().slice(11, 19),
  };
}

export function volFraction(min) {          // min = 09:00 起經過分鐘
  if (min <= 0) return 0;
  if (min >= 270) return 1;
  for (let i = 1; i < VOL_CURVE.length; i++) {
    const [m1, f1] = VOL_CURVE[i], [m0, f0] = VOL_CURVE[i - 1];
    if (min <= m1) return f0 + (f1 - f0) * (min - m0) / (m1 - m0);
  }
  return 1;
}

/* ---------------- 證交所即時報價 ---------------- */
const num = (s) => {
  if (s == null) return null;
  const v = parseFloat(String(s).replace(/,/g, ""));
  return Number.isFinite(v) ? v : null;
};
const firstOf = (s) => num(String(s || "").split("_")[0]);

async function misFetch(chans, cookie) {
  const out = [];
  for (let i = 0; i < chans.length; i += 40) {
    const q = chans.slice(i, i + 40).join("|");
    let js = null, lastErr = null;
    for (let attempt = 0; attempt < 3 && !js; attempt++) {     // 證交所偶爾回 5xx，自動重試
      if (attempt) await new Promise((res) => setTimeout(res, 800 * attempt));
      try {
        const r = await fetch(`${MIS}?ex_ch=${encodeURIComponent(q)}&json=1&delay=0&_=${Date.now()}`, {
          headers: { "User-Agent": UA, "Referer": "https://mis.twse.com.tw/stock/index.jsp", ...(cookie ? { Cookie: cookie } : {}) },
        });
        if (!r.ok) { lastErr = `證交所即時報價回應 ${r.status}`; continue; }
        js = await r.json();
      } catch (e) { lastErr = String(e.message || e); }
    }
    if (!js) throw new Error(lastErr || "證交所即時報價沒有回應");
    out.push(...(js.msgArray || []));
  }
  return out;
}

async function quotes(chans) {
  let rows = await misFetch(chans);
  if (!rows.length) {      // 有時需要先拿到網站的 cookie
    const r = await fetch("https://mis.twse.com.tw/stock/index.jsp", { headers: { "User-Agent": UA } });
    const cookie = (r.headers.get("set-cookie") || "").split(";")[0];
    rows = await misFetch(chans, cookie);
  }
  const map = {};
  for (const m of rows) {
    const last = num(m.z) ?? firstOf(m.b) ?? firstOf(m.a) ?? num(m.y);
    map[m.c] = {
      price: last, prev: num(m.y), open: num(m.o), high: num(m.h), low: num(m.l),
      vol: num(m.v), limitUp: num(m.u), date: m.d, time: m.t, name: m.n,
      askEmpty: !m.a || m.a === "-" || m.a === "",
    };
  }
  return map;
}

/* ---------------- RSI 接續計算（Wilder） ---------------- */
export function rsiNow(seed, n, prevClose, price) {
  if (!seed || seed.ag == null || seed.al == null || prevClose == null || price == null) return null;
  const d = price - prevClose;
  const ag = (seed.ag * (n - 1) + Math.max(d, 0)) / n;
  const al = (seed.al * (n - 1) + Math.max(-d, 0)) / n;
  return ag + al === 0 ? 50 : (100 * ag) / (ag + al);
}

/* ---------------- 掃描 ---------------- */
export async function scan(env, origin) {
  const poolRes = await env.ASSETS.fetch(new Request(`${origin}/data/pool.json`));
  const pool = await poolRes.json();
  const stocks = pool.stocks || [];
  const chans = stocks.map((s) => `${s.market === "上櫃" ? "otc" : "tse"}_${s.code}.tw`);
  chans.push("tse_t00.tw", "otc_o00.tw");
  const q = await quotes(chans);
  return evaluate(stocks, q, pool.date, taipeiNow());
}

export function evaluate(stocks, q, poolDate, now) {
  const idx = q.t00 || {};
  const otc = q.o00 || {};
  const quoteDate = idx.date || Object.values(q).map((x) => x.date).find(Boolean) || null;
  const today = now.ymd;
  const trading = quoteDate === today && now.minutes >= 9 * 60 && now.minutes <= 13 * 60 + 35;
  const elapsed = trading ? Math.min(270, now.minutes - 9 * 60) : 270;
  const frac = Math.max(volFraction(elapsed), 0.05);

  const lit = [], broke = [], near = [];
  let updated = 0;
  for (const s of stocks) {
    const m = q[s.code];
    if (!m || m.price == null) continue;
    updated++;
    const sameDay = m.date === today;
    // 盤後批次若已含這一天（收盤後按掃描），漲跌與 RSI 直接用當天收盤算好的值，不重複計算
    const poolHasDay = poolDate && m.date && m.date <= poolDate.replace(/-/g, "");
    const prevClose = s.close;                     // 候選池＝最近一次盤後收盤
    const price = m.price;
    const base = poolHasDay ? m.prev : prevClose;
    const chg = base ? (price / base - 1) * 100 : null;
    const high60 = s.high60;
    const dist = (high60 - price) / high60;
    const estVol = m.vol != null ? m.vol / (trading && sameDay ? frac : 1) : null;   // 非交易時間＝當天全天量
    const volRatio = estVol != null && s.vol5 ? estVol / s.vol5 : null;
    const r6 = poolHasDay ? s.rsi6 : rsiNow(s.rsi_seed?.["6"], 6, prevClose, price);
    const r12 = poolHasDay ? s.rsi12 : rsiNow(s.rsi_seed?.["12"], 12, prevClose, price);
    let rsiState = null;
    if (!poolHasDay && r6 != null && r12 != null && s.rsi6 != null && s.rsi12 != null) {
      if (s.rsi6 <= s.rsi12 && r6 > r12) rsiState = r6 < LIGHT.crossMax ? "低檔正交叉" : "正交叉";
      else if (r6 >= s.rsi6 - 0.5) rsiState = "走平向上";
    }
    const lu = m.limitUp ?? s.limit_up;
    const locked = lu != null && price >= lu && m.askEmpty;
    const item = {
      code: s.code, name: s.name, market: s.market, price: round(price), chg: round(chg),
      high60, dist: round(dist * 100), vol: m.vol, estVol: estVol != null ? Math.round(estVol) : null,
      vol5: s.vol5, volRatio: round(volRatio), rsi6: round(r6, 1), rsi12: round(r12, 1), rsiState,
      locked, open: m.open, high: m.high, low: m.low, time: m.time,
    };
    const reasons = [];
    if (dist > LIGHT.maxDist) reasons.push("距前高超過 3%");
    if (r6 != null && r6 >= LIGHT.rsiMax) reasons.push("RSI 過熱");
    if (volRatio == null || volRatio < LIGHT.minVolRatio) reasons.push("預估量不足");
    if (locked) reasons.push("漲停鎖死");
    item.reasons = reasons;
    if (price > high60) broke.push(item);
    else if (!reasons.length) lit.push(item);
    else near.push(item);
  }
  lit.sort((a, b) => a.dist - b.dist);
  broke.sort((a, b) => a.dist - b.dist);
  near.sort((a, b) => a.dist - b.dist);
  return {
    scannedAt: now.hms, quoteDate, quoteTime: idx.time || null, trading,
    elapsedPct: Math.round((elapsed / 270) * 100), volFracPct: Math.round(frac * 100),
    poolDate, poolCount: stocks.length, updated,
    index: { taiex: idx.price, taiexChg: pct(idx.price, idx.prev), otc: otc.price, otcChg: pct(otc.price, otc.prev) },
    rule: "距前高 3% 內＋預估全天量 ≥ 5 日均量＋RSI6 < 70",
    lit, broke, near,
  };
}

const round = (x, d = 2) => (x == null || !Number.isFinite(x) ? null : Math.round(x * 10 ** d) / 10 ** d);
const pct = (a, b) => (a != null && b ? round((a / b - 1) * 100) : null);

/* ---------------- Telegram ---------------- */
async function tg(env, method, body) {
  const r = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body || {}),
  });
  return r.json();
}

async function telegramTest(env) {
  const page = (msg) => new Response(`<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<body style="font:16px/1.7 sans-serif;padding:24px;max-width:560px;margin:auto">${msg}<p><a href="/">回台股掃描</a></p></body>`,
    { headers: { "content-type": "text/html; charset=utf-8" } });
  if (!env.TELEGRAM_BOT_TOKEN) return page("還沒設定 TELEGRAM_BOT_TOKEN。請到 Cloudflare → Settings → Variables and secrets 新增（Type 選 Secret）。");
  if (env.TELEGRAM_CHAT_ID) {
    const r = await tg(env, "sendMessage", { chat_id: env.TELEGRAM_CHAT_ID, text: "✅ 台股掃描：Telegram 推播設定完成，平日 12:00 有亮燈會通知你。" });
    return page(r.ok ? "✅ 已傳一則測試訊息到你的 Telegram，推播設定完成。" : `傳送失敗：${r.description || "未知原因"}`);
  }
  const up = await tg(env, "getUpdates", {});
  if (!up.ok) return page(`Token 好像不對：${up.description || ""}。請確認貼的是 BotFather 給的完整 token。`);
  const msg = (up.result || []).map((u) => u.message || u.my_chat_member).filter(Boolean).pop();
  if (!msg) return page("找不到你的帳號。請先在 Telegram 打開你的機器人，按「開始 / Start」並傳一句 hi，再重新整理這頁。");
  const chatId = msg.chat.id;
  await tg(env, "sendMessage", { chat_id: chatId, text: `👋 找到你了！最後一步：到 Cloudflare 新增 Secret，名稱 TELEGRAM_CHAT_ID，值 ${chatId}` });
  return page(`找到你的 Telegram 了，已傳一則訊息給你。<br>最後一步：到 Cloudflare → Settings → Variables and secrets → Add，Type 選 <b>Secret</b>，名稱 <b>TELEGRAM_CHAT_ID</b>，值 <b>${chatId}</b>，儲存後再打開一次這頁確認。`);
}

async function noonPush(env) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return;
  const res = await scan(env, SITE);
  if (!res.trading || !res.lit.length) return;          // 休市或沒亮燈：不打擾
  const lines = res.lit.slice(0, 10).map((x) =>
    `${x.code} ${x.name} ${x.price}（${x.chg >= 0 ? "+" : ""}${x.chg}%）距前高 ${x.dist}%，預估量比 ${x.volRatio}${x.rsiState ? "，RSI " + x.rsiState : ""}`);
  const text = `📈 ${res.scannedAt.slice(0, 5)} 盤中掃描：亮燈 ${res.lit.length} 檔\n${lines.join("\n")}` +
    (res.broke.length ? `\n已突破前高：${res.broke.slice(0, 5).map((x) => `${x.code} ${x.name}${x.locked ? "（漲停鎖死）" : ""}`).join("、")}` : "") +
    `\n詳細：${SITE}\n（程式篩選結果，非投資建議）`;
  await tg(env, "sendMessage", { chat_id: env.TELEGRAM_CHAT_ID, text, disable_web_page_preview: true });
}

/* ---------------- 備援：定時叫 GitHub 跑盤後批次 ---------------- */
async function kickBatch(env) {
  if (!env.GITHUB_TOKEN) return;
  let msg = "";
  for (let attempt = 0; attempt < 3; attempt++) {
    if (attempt) await new Promise((res) => setTimeout(res, 3000 * attempt));
    try {
      const r = await fetch("https://api.github.com/repos/Yangkuei/tw-stock-scanner/actions/workflows/batch.yml/dispatches", {
        method: "POST",
        headers: { Authorization: `Bearer ${env.GITHUB_TOKEN}`, Accept: "application/vnd.github+json", "User-Agent": "tw-stock-scanner" },
        body: JSON.stringify({ ref: "main" }),
      });
      if (r.ok) return;
      msg = `GitHub 回應 ${r.status}：${(await r.text()).slice(0, 120)}`;
    } catch (e) { msg = String(e.message || e); }
  }
  console.log("kickBatch failed", msg);
  if (env.TELEGRAM_BOT_TOKEN && env.TELEGRAM_CHAT_ID) {     // 失敗就通知貴，不再悄悄漏掉
    await tg(env, "sendMessage", { chat_id: env.TELEGRAM_CHAT_ID,
      text: `⚠️ 台股掃描：盤後資料自動更新沒有啟動（${msg}）。下次排程會自動補齊；若連續出現請告訴 Claude。` });
  }
}

/* ---------------- 狀態檢查（不會觸發任何動作） ---------------- */
async function status(env) {
  const out = { checkedAt: taipeiNow().hms };
  if (!env.GITHUB_TOKEN) out.github = "沒有設定 GITHUB_TOKEN";
  else {
    const r = await fetch("https://api.github.com/repos/Yangkuei/tw-stock-scanner/actions/workflows/batch.yml", {
      headers: { Authorization: `Bearer ${env.GITHUB_TOKEN}`, Accept: "application/vnd.github+json", "User-Agent": "tw-stock-scanner" },
    });
    out.github = r.ok ? "金鑰有效" : `金鑰無效或過期（GitHub 回應 ${r.status}）`;
    const exp = r.headers.get("github-authentication-token-expiration");
    if (exp) out.githubTokenExpires = exp;
  }
  if (!env.TELEGRAM_BOT_TOKEN) out.telegram = "沒有設定 TELEGRAM_BOT_TOKEN";
  else {
    const t = await tg(env, "getMe", {});
    out.telegram = t.ok ? `機器人正常（@${t.result.username}）` : `機器人金鑰有問題：${t.description || ""}`;
  }
  out.telegramChatId = env.TELEGRAM_CHAT_ID ? "已設定" : "沒有設定";
  return out;
}
