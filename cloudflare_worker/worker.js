/**
 * Cloudflare Worker: Telegram Webhook tức thì + Cron Trigger 24/7 + Thống kê realtime
 * - Lưu cài đặt (hunter_settings) và thống kê từ mốc đổi cấu hình gần nhất (hunter_stats) trong SETTINGS_KV.
 * - Nút "📊 Thống kê" hiển thị ngay tiến độ tính từ lần đổi khung giờ/cấu hình gần nhất.
 * - shortcut: Cloudflare Free KV giới hạn 1.000 lượt ghi/ngày (~288 lượt/ngày ở nhịp 5p); nếu chạy nhanh hơn 2p nên gộp 3 lần ghi 1 lần.
 */

const GH_OWNER = "manhcuong2112003";
const GH_REPO = "server-vincent-oci-oracle";
const GH_WORKFLOW = "oci-a1.yml";

const DEFAULT_SETTINGS = {
  target_mode: "both",
  window_hours: "0-24",
  retry_interval: 300,
  rate_limit_backoff: 300,
  notify_summary: false,
  config_updated_at: 0,
};

const TARGET_LABELS = {
  arm: "🦾 Chỉ ARM (2 OCPU / 12 GB)",
  amd: "⚡ Chỉ AMD (1 OCPU / 1 GB)",
  both: "🎯 Cả 2 (ARM 2C/12G + AMD 1C/1G)",
};

const WINDOW_LABELS = {
  "22-6": "🌃 22:00 – 06:00 (VN)",
  "6-16": "☀️ 06:00 – 16:00 (VN)",
  "16-22": "🌆 16:00 – 22:00 (VN)",
  "0-24": "🔥 Chạy 24/7",
  "off": "⏸️ Đang tạm dừng",
};

const VALID_INTERVALS = new Set([120, 300, 600, 1800]);
const VALID_BACKOFFS = new Set([180, 300, 600]);

function nowVNDate(ms = Date.now()) {
  return new Date(ms + 7 * 3600 * 1000);
}

function fmtVN(ms = Date.now()) {
  const vn = nowVNDate(ms);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(vn.getUTCHours())}:${pad(vn.getUTCMinutes())} ${pad(vn.getUTCDate())}/${pad(vn.getUTCMonth() + 1)}/${vn.getUTCFullYear()}`;
}

function fmtDuration(ms) {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const days = Math.floor(totalSec / 86400);
  const hours = Math.floor((totalSec % 86400) / 3600);
  const mins = Math.floor((totalSec % 3600) / 60);
  const parts = [];
  if (days) parts.push(`${days} ngày`);
  if (hours) parts.push(`${hours} tiếng`);
  if (mins || !parts.length) parts.push(`${mins} phút`);
  return parts.join(" ");
}

function isWithinWindow(windowHours) {
  if (windowHours === "off") return false;
  if (windowHours === "0-24") return true;
  const parts = String(windowHours || "").split("-");
  if (parts.length !== 2) return true;
  const startH = Number(parts[0]);
  const endH = Number(parts[1]);
  const curH = nowVNDate().getUTCHours();
  return startH < endH ? (curH >= startH && curH < endH) : (curH >= startH || curH < endH);
}

function emptyStats(startedAt = Date.now()) {
  return {
    started_at: startedAt,
    attempts: 0,
    out_of_capacity: 0,
    timeouts: 0,
    rate_limits: 0,
    other_errors: 0,
    last_attempt_at: null,
    last_result: "Chưa có lượt thử nào kể từ lúc đổi cấu hình",
  };
}

async function loadSettings(env) {
  if (!env.SETTINGS_KV) return { ...DEFAULT_SETTINGS };
  try {
    const raw = await env.SETTINGS_KV.get("hunter_settings", "json");
    if (raw && typeof raw === "object") {
      return { ...DEFAULT_SETTINGS, ...raw };
    }
  } catch (_) {}
  return { ...DEFAULT_SETTINGS };
}

async function saveSettings(env, settings) {
  if (!env.SETTINGS_KV) return false;
  await env.SETTINGS_KV.put("hunter_settings", JSON.stringify(settings));
  return true;
}

async function loadStats(env, fallbackStart = Date.now()) {
  if (!env.SETTINGS_KV) return emptyStats(fallbackStart);
  try {
    const raw = await env.SETTINGS_KV.get("hunter_stats", "json");
    if (raw && typeof raw === "object") {
      return { ...emptyStats(fallbackStart), ...raw };
    }
  } catch (_) {}
  return emptyStats(fallbackStart);
}

async function saveStats(env, stats) {
  if (!env.SETTINGS_KV) return false;
  await env.SETTINGS_KV.put("hunter_stats", JSON.stringify(stats));
  return true;
}

async function ghRequest(env, path, method = "GET", body = null) {
  const headers = {
    Authorization: `Bearer ${env.GH_PAT}`,
    Accept: "application/vnd.github+json",
    "User-Agent": "OracleA1CloudflareCron/1.0",
    "X-GitHub-Api-Version": "2022-11-28",
  };
  if (body) headers["Content-Type"] = "application/json";
  return fetch(`https://api.github.com${path}`, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
}

async function dispatchGitHubHunter(env, force = false) {
  if (!env.GH_PAT) return { ok: false, reason: "Chưa cấu hình GH_PAT" };
  const ghOwner = env.GH_OWNER || GH_OWNER;
  const ghRepo = env.GH_REPO || GH_REPO;

  const settings = await loadSettings(env);
  if (!force) {
    if (settings.window_hours === "off") {
      return { ok: false, skipped: true, reason: "Đang tạm dừng trên menu Telegram" };
    }
    if (!isWithinWindow(settings.window_hours)) {
      return { ok: false, skipped: true, reason: `Ngoài khung giờ ${settings.window_hours}` };
    }
  }

  const wfResp = await ghRequest(env, `/repos/${ghOwner}/${ghRepo}/actions/workflows/${GH_WORKFLOW}`);
  if (wfResp.ok) {
    const wf = await wfResp.json();
    if (wf.state !== "active") {
      return { ok: false, skipped: true, reason: `Workflow đang ${wf.state} (có thể đã trúng VPS!)` };
    }
  }

  const runsResp = await ghRequest(
    env,
    `/repos/${ghOwner}/${ghRepo}/actions/workflows/${GH_WORKFLOW}/runs?per_page=3`
  );
  if (runsResp.ok) {
    const runsData = await runsResp.json();
    const activeRun = (runsData.workflow_runs || []).find(
      (r) => r.status === "in_progress" || r.status === "queued" || r.status === "waiting"
    );
    if (activeRun) {
      return { ok: false, skipped: true, reason: `Phiên #${activeRun.run_number} đang chạy (${activeRun.status})` };
    }
  }

  const dispResp = await ghRequest(
    env,
    `/repos/${ghOwner}/${ghRepo}/actions/workflows/${GH_WORKFLOW}/dispatches`,
    "POST",
    { ref: "main", inputs: { mode: "tick", session_minutes: "45" } }
  );

  if (dispResp.status === 204 || dispResp.ok) {
    return { ok: true, reason: "Đã kích hoạt phiên săn 45 phút mới trên GitHub Actions!" };
  }
  const errText = await dispResp.text().catch(() => "");
  return { ok: false, reason: `GitHub API lỗi ${dispResp.status}: ${errText.slice(0, 120)}` };
}

function buildKeyboard(settings) {
  const target = settings.target_mode || "both";
  const win = settings.window_hours || "0-24";
  const interval = Number(settings.retry_interval || 300);
  const backoff = Number(settings.rate_limit_backoff || 300);
  const summary = Boolean(settings.notify_summary);
  const mark = (active, label) => (active ? `✅ ${label}` : label);

  return {
    inline_keyboard: [
      [
        { text: mark(target === "arm", "🦾 ARM 2C/12G"), callback_data: "set_target:arm" },
        { text: mark(target === "amd", "⚡ AMD 1C/1G"), callback_data: "set_target:amd" },
        { text: mark(target === "both", "🎯 Cả 2"), callback_data: "set_target:both" },
      ],
      [
        { text: mark(win === "22-6", "🌃 22h–6h"), callback_data: "set_window:22-6" },
        { text: mark(win === "6-16", "☀️ 6h–16h"), callback_data: "set_window:6-16" },
        { text: mark(win === "16-22", "🌆 16h–22h"), callback_data: "set_window:16-22" },
      ],
      [
        { text: mark(win === "0-24", "🔥 Chạy 24h"), callback_data: "set_window:0-24" },
        { text: mark(win === "off", "⏸️ Tạm dừng"), callback_data: "set_window:off" },
      ],
      [
        { text: mark(interval === 120, "⚡ 2p"), callback_data: "set_interval:120" },
        { text: mark(interval === 300, "🐢 5p"), callback_data: "set_interval:300" },
        { text: mark(interval === 600, "🕒 10p"), callback_data: "set_interval:600" },
        { text: mark(interval === 1800, "🕧 30p"), callback_data: "set_interval:1800" },
      ],
      [
        { text: mark(backoff === 180, "🛡️ 429 nghỉ 3p"), callback_data: "set_backoff:180" },
        { text: mark(backoff === 300, "🛡️ 429 nghỉ 5p"), callback_data: "set_backoff:300" },
        { text: mark(backoff === 600, "🛡️ 429 nghỉ 10p"), callback_data: "set_backoff:600" },
      ],
      [
        { text: "📊 Thống kê", callback_data: "show_stats" },
        { text: "🚀 Săn ngay", callback_data: "trigger_now" },
        { text: `🔔 Báo phiên: ${summary ? "BẬT" : "TẮT"}`, callback_data: "toggle_summary" },
      ],
    ],
  };
}

function formatMenuText(settings, note = "") {
  const targetLabel = TARGET_LABELS[settings.target_mode] || TARGET_LABELS.both;
  const winLabel = WINDOW_LABELS[settings.window_hours] || settings.window_hours;
  const intervalMin = Math.round(Number(settings.retry_interval || 300) / 60);
  const backoffMin = Math.round(Number(settings.rate_limit_backoff || 300) / 60);
  const summaryStr = settings.notify_summary ? "BẬT" : "TẮT";

  return (
    `🎛️ <b>BẢNG ĐIỀU KHIỂN SĂN VPS ORACLE (24/7 TURBO)</b>\n` +
    (note ? `\n${note}\n` : "") +
    `\n• Mục tiêu săn: <b>${targetLabel}</b>\n` +
    `• Khung giờ săn: <b>${winLabel}</b>\n` +
    `• Nghỉ giữa các nhịp: <b>${intervalMin} phút</b> (${settings.retry_interval}s)\n` +
    `• Khi Oracle báo 429: <b>nghỉ ${backoffMin} phút</b> (${settings.rate_limit_backoff}s)\n` +
    `• Báo tóm tắt cuối phiên: <b>${summaryStr}</b>\n` +
    `• Cập nhật: ${fmtVN()} (GMT+7)\n\n` +
    `<i>⚡ Bấm 📊 Thống kê bất cứ lúc nào để xem số liệu từ mốc đổi cấu hình gần nhất.</i>`
  );
}

function formatStatsBlock(settings, stats) {
  const startedAt = stats.started_at || settings.config_updated_at || Date.now();
  const elapsed = fmtDuration(Date.now() - startedAt);
  const lastAt = stats.last_attempt_at ? fmtVN(stats.last_attempt_at) : "Chưa có";
  return (
    `📊 <b>THỐNG KÊ TỪ MỐC CẤU HÌNH GẦN NHẤT</b>\n` +
    `• Mốc bắt đầu: <b>${fmtVN(startedAt)}</b> (đã chạy ${elapsed})\n` +
    `• Tổng số lần thử: <b>${stats.attempts}</b> ` +
    `(Hết chỗ: ${stats.out_of_capacity} | 429: ${stats.rate_limits} | Timeout: ${stats.timeouts} | Khác: ${stats.other_errors})\n` +
    `• Lần thử gần nhất: ${lastAt}\n` +
    `• Kết quả gần nhất: <code>${stats.last_result || "-"}</code>`
  );
}

async function tgCall(env, method, payload) {
  const resp = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return resp.json();
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(
      dispatchGitHubHunter(env, false).then((res) => {
        console.log("Cron dispatch result:", JSON.stringify(res));
      })
    );
  },

  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/") {
      return new Response("Oracle A1/AMD Telegram + Cron Controller Worker is running.", { status: 200 });
    }

    if (request.method === "GET" && url.pathname === "/settings") {
      const auth = request.headers.get("X-Auth-Token") || "";
      if (!env.TELEGRAM_BOT_TOKEN || auth !== env.TELEGRAM_BOT_TOKEN) {
        return new Response("Unauthorized", { status: 401 });
      }
      const settings = await loadSettings(env);
      return new Response(JSON.stringify(settings), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    // Nhận cập nhật thống kê realtime sau mỗi lần thử từ GitHub Actions
    if (request.method === "POST" && url.pathname === "/stats") {
      const auth = request.headers.get("X-Auth-Token") || "";
      if (!env.TELEGRAM_BOT_TOKEN || auth !== env.TELEGRAM_BOT_TOKEN) {
        return new Response("Unauthorized", { status: 401 });
      }
      const body = await request.json().catch(() => null);
      if (!body) return new Response("Bad Request", { status: 400 });

      const settings = await loadSettings(env);
      // Nếu người dùng vừa đổi cấu hình sau khi phiên cũ bắt đầu, bỏ qua số liệu phiên cũ
      if (settings.config_updated_at && body.config_updated_at && Number(body.config_updated_at) < Number(settings.config_updated_at)) {
        return new Response(JSON.stringify({ ignored: true }), { status: 200, headers: { "Content-Type": "application/json" } });
      }

      const stats = await loadStats(env, settings.config_updated_at || Date.now());
      stats.attempts += Number(body.attempts || 0);
      stats.out_of_capacity += Number(body.out_of_capacity || 0);
      stats.timeouts += Number(body.timeouts || 0);
      stats.rate_limits += Number(body.rate_limits || 0);
      stats.other_errors += Number(body.other_errors || 0);
      stats.last_attempt_at = Date.now();
      if (body.last_result) stats.last_result = String(body.last_result).slice(0, 140);
      await saveStats(env, stats);

      return new Response(JSON.stringify({ ok: true, stats }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    if (request.method === "GET" && url.pathname === "/trigger-now") {
      const tokenParam = url.searchParams.get("token") || "";
      if (!env.TELEGRAM_BOT_TOKEN || tokenParam !== env.TELEGRAM_BOT_TOKEN) {
        return new Response("Unauthorized", { status: 401 });
      }
      const res = await dispatchGitHubHunter(env, true);
      return new Response(JSON.stringify(res, null, 2), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    if (request.method === "GET" && url.pathname === "/setup-webhook") {
      const tokenParam = url.searchParams.get("token") || "";
      if (!env.TELEGRAM_BOT_TOKEN || tokenParam !== env.TELEGRAM_BOT_TOKEN) {
        return new Response("Unauthorized", { status: 401 });
      }
      const webhookUrl = `${url.origin}/webhook`;
      const hookRes = await tgCall(env, "setWebhook", {
        url: webhookUrl,
        allowed_updates: ["message", "callback_query"],
      });
      const settings = await loadSettings(env);
      if (!settings.config_updated_at) {
        settings.config_updated_at = Date.now();
        await saveSettings(env, settings);
        await saveStats(env, emptyStats(settings.config_updated_at));
      }
      if (env.TELEGRAM_CHAT_ID) {
        await tgCall(env, "sendMessage", {
          chat_id: env.TELEGRAM_CHAT_ID,
          text: formatMenuText(settings, "📊 <b>Đã thêm nút Thống kê realtime (tính từ mốc đổi cấu hình gần nhất)!</b>"),
          parse_mode: "HTML",
          reply_markup: buildKeyboard(settings),
        });
      }
      return new Response(
        JSON.stringify({ webhookUrl, telegram: hookRes, has_kv: Boolean(env.SETTINGS_KV), has_gh_pat: Boolean(env.GH_PAT) }, null, 2),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }

    if (request.method === "POST" && url.pathname === "/webhook") {
      const update = await request.json().catch(() => null);
      if (!update) return new Response("OK");

      const ownerId = String(env.TELEGRAM_CHAT_ID || "").trim();

      if (update.callback_query) {
        const cb = update.callback_query;
        const chatId = String(cb.message?.chat?.id || "");
        if (ownerId && chatId !== ownerId) return new Response("OK");

        const settings = await loadSettings(env);
        const data = cb.data || "";
        let toast = "Đã cập nhật!";
        let note = "";
        let resetStats = false;

        if (data === "show_stats") {
          const stats = await loadStats(env, settings.config_updated_at || Date.now());
          toast = `Đã thử ${stats.attempts} lần`;
          note = formatStatsBlock(settings, stats);
        } else if (data === "trigger_now") {
          const res = await dispatchGitHubHunter(env, true);
          toast = res.ok ? "🚀 Đã bấm chạy!" : res.reason;
          note = res.ok ? `🚀 <b>${res.reason}</b>` : `ℹ️ ${res.reason}`;
        } else if (data.startsWith("set_target:")) {
          const val = data.split(":")[1];
          if (TARGET_LABELS[val]) {
            settings.target_mode = val;
            resetStats = true;
            toast = `Mục tiêu: ${TARGET_LABELS[val]}`;
            note = `✅ Đã đổi mục tiêu ➜ <b>${TARGET_LABELS[val]}</b>\n🔄 Đã đặt lại mốc thống kê từ bây giờ.`;
          }
        } else if (data.startsWith("set_window:")) {
          const val = data.split(":")[1];
          if (WINDOW_LABELS[val]) {
            settings.window_hours = val;
            resetStats = true;
            toast = `Khung giờ: ${WINDOW_LABELS[val]}`;
            note = `✅ Đã chuyển khung giờ ➜ <b>${WINDOW_LABELS[val]}</b>\n🔄 Đã đặt lại mốc thống kê từ bây giờ.`;
          }
        } else if (data.startsWith("set_interval:")) {
          const val = Number(data.split(":")[1]);
          if (VALID_INTERVALS.has(val)) {
            settings.retry_interval = val;
            resetStats = true;
            toast = `Nhịp săn: ${val / 60} phút`;
            note = `✅ Đã đổi nghỉ giữa các nhịp ➜ <b>${val / 60} phút</b>\n🔄 Đã đặt lại mốc thống kê từ bây giờ.`;
          }
        } else if (data.startsWith("set_backoff:")) {
          const val = Number(data.split(":")[1]);
          if (VALID_BACKOFFS.has(val)) {
            settings.rate_limit_backoff = val;
            resetStats = true;
            toast = `429 nghỉ: ${val / 60} phút`;
            note = `✅ Đã đổi thời gian nghỉ 429 ➜ <b>${val / 60} phút</b>\n🔄 Đã đặt lại mốc thống kê từ bây giờ.`;
          }
        } else if (data === "toggle_summary") {
          settings.notify_summary = !settings.notify_summary;
          toast = `Báo phiên: ${settings.notify_summary ? "BẬT" : "TẮT"}`;
          note = `✅ Báo cuối phiên ➜ <b>${settings.notify_summary ? "BẬT" : "TẮT"}</b>`;
          await saveSettings(env, settings);
        }

        if (resetStats) {
          const nowMs = Date.now();
          settings.config_updated_at = nowMs;
          await saveSettings(env, settings);
          await saveStats(env, emptyStats(nowMs));
        }

        await tgCall(env, "answerCallbackQuery", { callback_query_id: cb.id, text: toast });
        await tgCall(env, "editMessageText", {
          chat_id: chatId,
          message_id: cb.message.message_id,
          text: formatMenuText(settings, note),
          parse_mode: "HTML",
          reply_markup: buildKeyboard(settings),
        });
        return new Response("OK");
      }

      if (update.message?.text) {
        const chatId = String(update.message.chat.id);
        if (ownerId && chatId !== ownerId) return new Response("OK");

        const cmd = update.message.text.trim().toLowerCase().split(/\s+/)[0].split("@")[0];
        if (cmd === "/start" || cmd === "/menu" || cmd === "/help" || cmd === "/stats") {
          const settings = await loadSettings(env);
          const note = cmd === "/stats" ? formatStatsBlock(settings, await loadStats(env, settings.config_updated_at || Date.now())) : "";
          await tgCall(env, "sendMessage", {
            chat_id: chatId,
            text: formatMenuText(settings, note),
            parse_mode: "HTML",
            reply_markup: buildKeyboard(settings),
          });
        }
      }

      return new Response("OK");
    }

    return new Response("Not Found", { status: 404 });
  },
};
