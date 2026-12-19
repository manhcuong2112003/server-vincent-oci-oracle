/**
 * Cloudflare Worker: Telegram Webhook tức thì (< 0.5s) cho Bot Săn VPS Oracle Cloud
 * - Hỗ trợ chọn mục tiêu: ARM (2C/12G), AMD (1C/1G), hoặc Cả 2 (ARM + AMD).
 * - Lưu cài đặt vào Cloudflare KV (binding: SETTINGS_KV).
 * - GitHub Actions đọc cài đặt qua GET /settings (xác thực bằng X-Auth-Token = TELEGRAM_BOT_TOKEN).
 */

const DEFAULT_SETTINGS = {
  target_mode: "both",
  window_hours: "22-6",
  retry_interval: 300,
  rate_limit_backoff: 300,
  notify_summary: false,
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

function nowVNString() {
  const vn = new Date(Date.now() + 7 * 3600 * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(vn.getUTCHours())}:${pad(vn.getUTCMinutes())} ${pad(vn.getUTCDate())}/${pad(vn.getUTCMonth() + 1)}/${vn.getUTCFullYear()}`;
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

function buildKeyboard(settings) {
  const target = settings.target_mode || "both";
  const win = settings.window_hours || "22-6";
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
        { text: `🔔 Báo cuối phiên: ${summary ? "BẬT" : "TẮT"}`, callback_data: "toggle_summary" },
        { text: "🔄 Làm mới", callback_data: "refresh_menu" },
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
    `🎛️ <b>BẢNG ĐIỀU KHIỂN SĂN VPS ORACLE (REALTIME)</b>\n` +
    (note ? `\n${note}\n` : "") +
    `\n• Mục tiêu săn: <b>${targetLabel}</b>\n` +
    `• Khung giờ săn: <b>${winLabel}</b>\n` +
    `• Nghỉ giữa các nhịp: <b>${intervalMin} phút</b> (${settings.retry_interval}s)\n` +
    `• Khi Oracle báo 429: <b>nghỉ ${backoffMin} phút</b> (${settings.rate_limit_backoff}s)\n` +
    `• Báo tóm tắt cuối phiên: <b>${summaryStr}</b>\n` +
    `• Cập nhật: ${nowVNString()} (GMT+7)\n\n` +
    `<i>⚡ Đã kết nối Cloudflare Worker — bấm nút đổi ngay tức thì!</i>`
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
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/") {
      return new Response("Oracle A1/AMD Telegram Controller Worker is running.", { status: 200 });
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
      if (env.TELEGRAM_CHAT_ID) {
        await tgCall(env, "sendMessage", {
          chat_id: env.TELEGRAM_CHAT_ID,
          text: formatMenuText(settings, "🆕 <b>Đã thêm tùy chọn săn AMD 1 CPU / 1 GB RAM!</b>"),
          parse_mode: "HTML",
          reply_markup: buildKeyboard(settings),
        });
      }
      return new Response(JSON.stringify({ webhookUrl, telegram: hookRes, has_kv: Boolean(env.SETTINGS_KV) }, null, 2), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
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

        if (data.startsWith("set_target:")) {
          const val = data.split(":")[1];
          if (TARGET_LABELS[val]) {
            settings.target_mode = val;
            toast = `Mục tiêu: ${TARGET_LABELS[val]}`;
            note = `✅ Đã đổi mục tiêu ➜ <b>${TARGET_LABELS[val]}</b>`;
          }
        } else if (data.startsWith("set_window:")) {
          const val = data.split(":")[1];
          if (WINDOW_LABELS[val]) {
            settings.window_hours = val;
            toast = `Khung giờ: ${WINDOW_LABELS[val]}`;
            note = `✅ Đã chuyển khung giờ ➜ <b>${WINDOW_LABELS[val]}</b>`;
          }
        } else if (data.startsWith("set_interval:")) {
          const val = Number(data.split(":")[1]);
          if (VALID_INTERVALS.has(val)) {
            settings.retry_interval = val;
            toast = `Nhịp săn: ${val / 60} phút`;
            note = `✅ Đã đổi nghỉ giữa các nhịp ➜ <b>${val / 60} phút</b>`;
          }
        } else if (data.startsWith("set_backoff:")) {
          const val = Number(data.split(":")[1]);
          if (VALID_BACKOFFS.has(val)) {
            settings.rate_limit_backoff = val;
            toast = `429 nghỉ: ${val / 60} phút`;
            note = `✅ Đã đổi thời gian nghỉ 429 ➜ <b>${val / 60} phút</b>`;
          }
        } else if (data === "toggle_summary") {
          settings.notify_summary = !settings.notify_summary;
          toast = `Báo cuối phiên: ${settings.notify_summary ? "BẬT" : "TẮT"}`;
          note = `✅ Báo cuối phiên ➜ <b>${settings.notify_summary ? "BẬT" : "TẮT"}</b>`;
        } else if (data === "refresh_menu") {
          toast = "Đã làm mới!";
        }

        const saved = await saveSettings(env, settings);
        if (!saved) {
          note = "⚠️ <b>Chưa gắn KV Namespace (SETTINGS_KV) trên Cloudflare!</b>";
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
        if (cmd === "/start" || cmd === "/menu" || cmd === "/help") {
          const settings = await loadSettings(env);
          await tgCall(env, "sendMessage", {
            chat_id: chatId,
            text: formatMenuText(settings),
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
