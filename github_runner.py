#!/usr/bin/env python3
"""
Oracle A1 Always Free Hunter for GitHub Actions + Interactive Telegram Menu.
- Stores menu settings (window, retry interval, 429 backoff, summary alerts) in OCI Object Storage.
- Syncs Telegram button clicks at the start of every GitHub Actions run.
- Outside the chosen hunting window, exits in seconds without calling OCI Apply.
- Sends a full victory report + Public IP + SSH command to Telegram when VPS is created, then disables workflow.
"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys
import time
import urllib.request

try:
    import oci
except ImportError:
    print("[ERROR] Thư viện 'oci' chưa được cài đặt. Vui lòng chạy: pip install oci")
    sys.exit(1)

STACK_ID = "ocid1.ormstack.oc1.ap-singapore-1.amaaaaaagpymwhaatowy44ouukibise6bcbe5zgjtkau2bkxk5olkstupzua"
REGION = "ap-singapore-1"
STATE_BUCKET = "vincent-a1-state-" + STACK_ID[-8:]
SETTINGS_OBJECT = "hunter_settings.json"
VN_TZ = dt.timezone(dt.timedelta(hours=7))

DEFAULT_SETTINGS = {
    "window_hours": "22-6",
    "retry_interval": 300,
    "rate_limit_backoff": 300,
    "notify_summary": False,
    "last_update_id": 0,
}

WINDOW_LABELS = {
    "22-6": "🌃 22:00 – 06:00 (VN)",
    "6-16": "☀️ 06:00 – 16:00 (VN)",
    "16-22": "🌆 16:00 – 22:00 (VN)",
    "0-24": "🔥 Chạy 24/7",
    "off": "⏸️ Đang tạm dừng",
}

VALID_INTERVALS = (120, 300, 600, 1800)
VALID_BACKOFFS = (180, 300, 600)


def now_vn():
    return dt.datetime.now(VN_TZ)


def log(msg: str):
    timestamp = now_vn().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {msg}", flush=True)


def output_github(key: str, value: str):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(f"{key}={value}\n")
        except Exception as e:
            log(f"Không ghi được GITHUB_OUTPUT: {e}")


def tg_credentials():
    return (
        os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
    )


def tg_call(method: str, payload: dict | None = None, timeout: int = 15):
    token, _ = tg_credentials()
    if not token:
        return None
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data else "GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram(text: str, reply_markup: dict | None = None) -> bool:
    token, chat_id = tg_credentials()
    if not token or not chat_id:
        log("Chưa cấu hình TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID; bỏ qua gửi Telegram.")
        return False

    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup

    try:
        res = tg_call("sendMessage", payload, timeout=15)
        if res and res.get("ok"):
            log("Đã gửi thông báo Telegram thành công.")
            return True
        log(f"Telegram API trả về lỗi: {res}")
        return False
    except Exception as exc:
        log(f"Lỗi gửi Telegram: {exc}")
        return False


def build_menu_keyboard(settings: dict) -> dict:
    win = settings.get("window_hours", "22-6")
    interval = int(settings.get("retry_interval", 300))
    backoff = int(settings.get("rate_limit_backoff", 300))
    summary = bool(settings.get("notify_summary", False))

    def mark(active: bool, label: str) -> str:
        return f"✅ {label}" if active else label

    return {
        "inline_keyboard": [
            [
                {"text": mark(win == "22-6", "🌃 22h–6h"), "callback_data": "set_window:22-6"},
                {"text": mark(win == "6-16", "☀️ 6h–16h"), "callback_data": "set_window:6-16"},
                {"text": mark(win == "16-22", "🌆 16h–22h"), "callback_data": "set_window:16-22"},
            ],
            [
                {"text": mark(win == "0-24", "🔥 Chạy 24h"), "callback_data": "set_window:0-24"},
                {"text": mark(win == "off", "⏸️ Tạm dừng"), "callback_data": "set_window:off"},
            ],
            [
                {"text": mark(interval == 120, "⚡ 2p"), "callback_data": "set_interval:120"},
                {"text": mark(interval == 300, "🐢 5p"), "callback_data": "set_interval:300"},
                {"text": mark(interval == 600, "🕒 10p"), "callback_data": "set_interval:600"},
                {"text": mark(interval == 1800, "🕧 30p"), "callback_data": "set_interval:1800"},
            ],
            [
                {"text": mark(backoff == 180, "🛡️ 429 nghỉ 3p"), "callback_data": "set_backoff:180"},
                {"text": mark(backoff == 300, "🛡️ 429 nghỉ 5p"), "callback_data": "set_backoff:300"},
                {"text": mark(backoff == 600, "🛡️ 429 nghỉ 10p"), "callback_data": "set_backoff:600"},
            ],
            [
                {"text": "📊 Trạng thái OCI", "callback_data": "show_status"},
                {"text": f"🔔 Báo cuối phiên: {'BẬT' if summary else 'TẮT'}", "callback_data": "toggle_summary"},
            ],
        ]
    }


def format_menu_text(settings: dict, header: str = "🎛️ <b>BẢNG ĐIỀU KHIỂN SĂN VPS ORACLE (GITHUB ACTIONS)</b>") -> str:
    win = settings.get("window_hours", "22-6")
    win_label = WINDOW_LABELS.get(win, f"⏰ {win}h (VN)")
    interval = int(settings.get("retry_interval", 300))
    backoff = int(settings.get("rate_limit_backoff", 300))
    summary = "BẬT" if settings.get("notify_summary", False) else "TẮT"
    return (
        f"{header}\n\n"
        f"• Khung giờ săn: <b>{win_label}</b>\n"
        f"• Thời gian nghỉ giữa các nhịp: <b>{interval // 60} phút</b> ({interval} giây)\n"
        f"• Khi Oracle báo 429: <b>nghỉ thêm {backoff // 60} phút</b> ({backoff} giây)\n"
        f"• Báo tóm tắt cuối phiên: <b>{summary}</b>\n"
        f"• Cập nhật lúc: {now_vn().strftime('%H:%M %d/%m/%Y')} (GMT+7)\n\n"
        f"<i>⚠️ Lưu ý: Vì không chạy server trên PC nên khi bạn bấm nút, GitHub Actions sẽ đọc và phản hồi ở lượt thức dậy tiếp theo (~15–30 phút).</i>"
    )


def get_oci_clients(config_path=None, region=REGION):
    try:
        if config_path and Path(config_path).exists():
            config = oci.config.from_file(config_path)
        else:
            config = oci.config.from_file()
    except Exception:
        user = os.environ.get("OCI_USER_OCID")
        tenancy = os.environ.get("OCI_TENANCY_OCID")
        fingerprint = os.environ.get("OCI_FINGERPRINT")
        key_content = os.environ.get("OCI_PRIVATE_KEY")
        if user and tenancy and fingerprint and key_content:
            config = {
                "user": user.strip(),
                "tenancy": tenancy.strip(),
                "fingerprint": fingerprint.strip(),
                "key_content": key_content.strip(),
                "region": region,
            }
        else:
            raise RuntimeError("Không tìm thấy cấu hình OCI (~/.oci/config hoặc OCI_* env vars).")

    config["region"] = region
    rm_client = oci.resource_manager.ResourceManagerClient(config)
    compute_client = oci.core.ComputeClient(config)
    network_client = oci.core.VirtualNetworkClient(config)
    identity_client = oci.identity.IdentityClient(config)
    os_client = oci.object_storage.ObjectStorageClient(config)
    return config, rm_client, compute_client, network_client, identity_client, os_client


class RemoteSettings:
    """Lưu cấu hình menu Telegram trong bucket Object Storage riêng tư của OCI."""

    def __init__(self, os_client, compartment_id: str, bucket: str = STATE_BUCKET):
        self.os_client = os_client
        self.compartment_id = compartment_id
        self.bucket = bucket
        self.namespace = os_client.get_namespace().data

    def _ensure_bucket(self):
        try:
            self.os_client.get_bucket(self.namespace, self.bucket)
        except oci.exceptions.ServiceError as exc:
            if exc.status == 404:
                self.os_client.create_bucket(
                    self.namespace,
                    oci.object_storage.models.CreateBucketDetails(
                        name=self.bucket,
                        compartment_id=self.compartment_id,
                        public_access_type="NoPublicAccess",
                        storage_tier="Standard",
                    ),
                )
            else:
                raise

    def load(self) -> dict:
        data = dict(DEFAULT_SETTINGS)
        try:
            obj = self.os_client.get_object(self.namespace, self.bucket, SETTINGS_OBJECT)
            saved = json.loads(obj.data.content.decode("utf-8"))
            if isinstance(saved, dict):
                data.update(saved)
        except oci.exceptions.ServiceError as exc:
            if exc.status != 404:
                log(f"Không đọc được {SETTINGS_OBJECT} ({exc.status}): dùng cấu hình mặc định.")
        except Exception as exc:
            log(f"Lỗi đọc cấu hình từ Object Storage: {exc}")
        # Chuẩn hóa giá trị cũ nếu cần
        if data.get("window_hours") not in WINDOW_LABELS:
            data["window_hours"] = DEFAULT_SETTINGS["window_hours"]
        return data

    def save(self, data: dict):
        try:
            self._ensure_bucket()
            raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            self.os_client.put_object(
                self.namespace,
                self.bucket,
                SETTINGS_OBJECT,
                raw,
                content_type="application/json",
            )
        except Exception as exc:
            log(f"Không lưu được {SETTINGS_OBJECT}: {exc}")


def check_existing_a1(config, compute_client):
    instances = compute_client.list_instances(compartment_id=config["tenancy"]).data
    return [
        inst for inst in instances
        if inst.shape == "VM.Standard.A1.Flex" and inst.lifecycle_state in ["RUNNING", "PROVISIONING", "STARTING"]
    ]


def get_instance_ips(compute_client, network_client, tenancy_id, instance_id):
    public_ip, private_ip = "Đang cấp phát", "-"
    try:
        vnics = compute_client.list_vnic_attachments(compartment_id=tenancy_id, instance_id=instance_id).data
        for vnic in vnics:
            v = network_client.get_vnic(vnic.vnic_id).data
            if v.public_ip:
                public_ip = v.public_ip
            if v.private_ip:
                private_ip = v.private_ip
            break
    except Exception as ve:
        log(f"Không lấy được IP: {ve}")
    return public_ip, private_ip


def sync_telegram_menu(store: RemoteSettings, settings: dict, config, compute_client, rm_client, stack_id: str) -> dict:
    """Đọc các nút bấm / lệnh người dùng đã gửi trên Telegram và cập nhật cài đặt."""
    token, owner_chat_id = tg_credentials()
    if not token or not owner_chat_id:
        return settings

    offset = int(settings.get("last_update_id", 0)) + 1
    try:
        res = tg_call(
            "getUpdates",
            {"offset": offset, "timeout": 0, "allowed_updates": ["message", "callback_query"]},
            timeout=15,
        )
    except Exception as exc:
        log(f"Không đọc được lệnh Telegram: {exc}")
        return settings

    updates = (res or {}).get("result", [])
    if not updates:
        return settings

    changed = False
    want_menu = False
    want_status = False
    change_notes = []

    for upd in updates:
        uid = upd.get("update_id", 0)
        if uid >= settings.get("last_update_id", 0):
            settings["last_update_id"] = uid
            changed = True

        if "callback_query" in upd:
            cb = upd["callback_query"]
            cid = str(cb.get("message", {}).get("chat", {}).get("id", ""))
            if cid != owner_chat_id:
                continue
            data = cb.get("data", "")
            try:
                tg_call("answerCallbackQuery", {"callback_query_id": cb["id"], "text": "Đã cập nhật!"})
            except Exception:
                pass

            if data.startswith("set_window:"):
                val = data.split(":", 1)[1]
                if val in WINDOW_LABELS:
                    settings["window_hours"] = val
                    change_notes.append(f"Khung giờ ➜ <b>{WINDOW_LABELS[val]}</b>")
                    want_menu = True
            elif data.startswith("set_interval:"):
                val = int(data.split(":", 1)[1])
                if val in VALID_INTERVALS:
                    settings["retry_interval"] = val
                    change_notes.append(f"Nghỉ giữa các nhịp ➜ <b>{val // 60} phút</b>")
                    want_menu = True
            elif data.startswith("set_backoff:"):
                val = int(data.split(":", 1)[1])
                if val in VALID_BACKOFFS:
                    settings["rate_limit_backoff"] = val
                    change_notes.append(f"Nghỉ khi bị 429 ➜ <b>{val // 60} phút</b>")
                    want_menu = True
            elif data == "toggle_summary":
                settings["notify_summary"] = not bool(settings.get("notify_summary", False))
                state_str = "BẬT" if settings["notify_summary"] else "TẮT"
                change_notes.append(f"Báo cuối phiên ➜ <b>{state_str}</b>")
                want_menu = True
            elif data == "show_status":
                want_status = True

        elif "message" in upd and upd["message"].get("text"):
            msg = upd["message"]
            cid = str(msg.get("chat", {}).get("id", ""))
            if cid != owner_chat_id:
                continue
            cmd = msg["text"].strip().lower().split()[0].split("@")[0]
            if cmd in ("/start", "/menu", "/help"):
                want_menu = True
            elif cmd == "/status":
                want_status = True

    if changed:
        store.save(settings)

    if want_status:
        active = check_existing_a1(config, compute_client)
        try:
            jobs = rm_client.list_jobs(compartment_id=config["tenancy"], stack_id=stack_id).data
            total_applies = sum(1 for j in jobs if j.operation == "APPLY")
            latest_time = jobs[0].time_created.astimezone(VN_TZ).strftime("%H:%M %d/%m") if jobs else "Chưa có"
        except Exception:
            total_applies, latest_time = 0, "-"
        header = (
            f"📊 <b>TRẠNG THÁI ORACLE CLOUD</b>\n"
            f"• Máy A1 đang chạy: <b>{len(active)}</b>\n"
            f"• Tổng số lần Apply đã thử: <b>{total_applies}</b>\n"
            f"• Lần thử gần nhất: {latest_time} (VN)"
        )
        send_telegram(format_menu_text(settings, header=header), reply_markup=build_menu_keyboard(settings))
    elif want_menu:
        header = (
            "✅ <b>ĐÃ CẬP NHẬT CÀI ĐẶT</b>\n" + "\n".join(f"• {n}" for n in change_notes)
            if change_notes
            else "🎛️ <b>BẢNG ĐIỀU KHIỂN SĂN VPS ORACLE (GITHUB ACTIONS)</b>"
        )
        send_telegram(format_menu_text(settings, header=header), reply_markup=build_menu_keyboard(settings))

    return settings


def is_within_window(window_hours: str) -> bool:
    if window_hours == "off":
        return False
    if window_hours == "0-24":
        return True
    try:
        start_h, end_h = [int(x) for x in window_hours.split("-", 1)]
        cur_h = now_vn().hour
        return (start_h <= cur_h < end_h) if start_h < end_h else (cur_h >= start_h or cur_h < end_h)
    except ValueError:
        return True


def build_victory_message(inst, public_ip, private_ip, region, total_apply_jobs, session_stats, started_at):
    hit_time = now_vn()
    ocpus = int(getattr(inst.shape_config, "ocpus", 2) or 2) if getattr(inst, "shape_config", None) else 2
    ram_gb = int(getattr(inst.shape_config, "memory_in_gbs", 12) or 12) if getattr(inst, "shape_config", None) else 12
    elapsed_min = max(1, int((time.time() - session_stats["start_ts"]) // 60))

    return (
        f"🚀 <b>ĐÃ SĂN ĐƯỢC VPS ORACLE CLOUD MIỄN PHÍ</b>\n\n"
        f"🖥️ <b>CẤU HÌNH</b>\n"
        f"• Máy: {inst.shape} (ARM Ampere)\n"
        f"• Tên: <code>{inst.display_name}</code>\n"
        f"• CPU: {ocpus} OCPU · RAM: {ram_gb} GB\n"
        f"• Vùng: Singapore ({region})\n"
        f"• Chi phí: 0 USD/tháng (Always Free)\n\n"
        f"⏱️ <b>HÀNH TRÌNH SĂN MÁY (GitHub Actions)</b>\n"
        f"• Phiên bắt đầu: {started_at.strftime('%H:%M ngày %d/%m/%Y')}\n"
        f"• Có máy lúc: {hit_time.strftime('%H:%M ngày %d/%m/%Y')} (~{elapsed_min} phút trong phiên)\n"
        f"• Tổng số lần Apply tích lũy: <b>{total_apply_jobs} lần</b>\n"
        f"• Trong phiên này: {session_stats['attempts']} lần thử "
        f"({session_stats['capacity']} hết chỗ, {session_stats['rate_limit']} bị 429, "
        f"{session_stats['other']} lỗi khác) 🎯\n\n"
        f"🌐 <b>THÔNG TIN KẾT NỐI</b>\n"
        f"• IP Public: <code>{public_ip}</code>\n"
        f"• IP Private: <code>{private_ip}</code>\n"
        f"• Lệnh SSH:\n<code>ssh -i \"ssh-key-2026-11-01.key\" ubuntu@{public_ip}</code>\n\n"
        f"✅ Workflow GitHub Actions sẽ tự động tắt để tránh tạo trùng."
    )


def load_worker_settings() -> dict | None:
    """Đọc cài đặt từ Cloudflare Worker nếu WORKER_SETTINGS_URL đã được cấu hình."""
    worker_url = os.environ.get("WORKER_SETTINGS_URL", "").strip().rstrip("/")
    token, _ = tg_credentials()
    if not worker_url or not token:
        return None
    endpoint = worker_url if worker_url.endswith("/settings") else f"{worker_url}/settings"
    req = urllib.request.Request(
        endpoint,
        headers={"X-Auth-Token": token, "User-Agent": "OracleA1Hunter/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict):
                merged = dict(DEFAULT_SETTINGS)
                merged.update(data)
                log(f"Đã đọc cài đặt từ Cloudflare Worker: window={merged['window_hours']}, interval={merged['retry_interval']}s, backoff429={merged['rate_limit_backoff']}s")
                return merged
    except Exception as exc:
        log(f"Không đọc được cài đặt từ Cloudflare Worker ({exc}); dùng fallback Object Storage.")
    return None


def run_session(stack_id: str, region: str, session_minutes: int, override_interval: int | None, enforce_window: bool):
    started_at = now_vn()
    config, rm_client, compute_client, network_client, _, os_client = get_oci_clients(region=region)
    tenancy_id = config["tenancy"]

    # 1. Ưu tiên đọc cài đặt từ Cloudflare Worker (chế độ Webhook tức thì); fallback Object Storage
    worker_settings = load_worker_settings()
    if worker_settings is not None:
        settings = worker_settings
    else:
        store = RemoteSettings(os_client, tenancy_id)
        settings = store.load()
        settings = sync_telegram_menu(store, settings, config, compute_client, rm_client, stack_id)

    window_hours = settings.get("window_hours", "22-6")
    retry_interval = override_interval or int(settings.get("retry_interval", 300))
    rate_limit_backoff = int(settings.get("rate_limit_backoff", 300))
    notify_summary = bool(settings.get("notify_summary", False))

    # 2. Kiểm tra khung giờ săn (khi chạy tự động)
    if enforce_window:
        if window_hours == "off":
            log("Bot đang ở chế độ TẠM DỪNG (chọn từ menu Telegram). Bỏ qua phiên này.")
            output_github("terminal", "false")
            output_github("success", "false")
            return 0
        if not is_within_window(window_hours):
            log(f"Ngoài khung giờ săn ({window_hours}h VN; hiện tại {now_vn().strftime('%H:%M')} GMT+7). Bỏ qua phiên này.")
            output_github("terminal", "false")
            output_github("success", "false")
            return 0

    log("=" * 65)
    log("   ORACLE CLOUD A1 ALWAYS FREE HUNTER - GITHUB ACTIONS + TELE")
    log("=" * 65)
    log(f" - Stack ID: {stack_id}")
    log(f" - Region: {region}")
    log(f" - Khung giờ: {WINDOW_LABELS.get(window_hours, window_hours)}")
    log(f" - Phiên tối đa: {session_minutes} phút | Nghỉ giữa nhịp: {retry_interval // 60} phút | 429 nghỉ: {rate_limit_backoff // 60} phút")
    log("=" * 65)

    # 3. Kiểm tra xem đã có máy A1 tạo từ trước chưa
    existing_a1 = check_existing_a1(config, compute_client)
    if existing_a1:
        inst = existing_a1[0]
        pub_ip, priv_ip = get_instance_ips(compute_client, network_client, tenancy_id, inst.id)
        log(f"🎉 Máy chủ A1 đã tồn tại: {inst.display_name} ({inst.lifecycle_state}) | IP: {pub_ip}")
        send_telegram(
            f"🎉 <b>MÁY CHỦ ORACLE ARM ĐÃ TỒN TẠI!</b>\n\n"
            f"• Tên: <code>{inst.display_name}</code>\n"
            f"• Trạng thái: <code>{inst.lifecycle_state}</code>\n"
            f"• IP Public: <code>{pub_ip}</code>\n"
            f"• IP Private: <code>{priv_ip}</code>\n\n"
            f"✅ Tự động tắt workflow GitHub Actions."
        )
        output_github("terminal", "true")
        output_github("success", "true")
        return 0

    session_start = time.time()
    session_timeout = session_minutes * 60
    stats = {"start_ts": session_start, "attempts": 0, "capacity": 0, "rate_limit": 0, "other": 0}

    while True:
        elapsed = time.time() - session_start
        if stats["attempts"] > 0 and elapsed >= session_timeout:
            break

        try:
            recent_jobs = rm_client.list_jobs(compartment_id=tenancy_id, stack_id=stack_id).data
            active_jobs = [j for j in recent_jobs if j.lifecycle_state in ["ACCEPTED", "IN_PROGRESS"]]
            if active_jobs:
                log(f"⏳ Có Job {active_jobs[0].display_name} đang chạy, đợi 15s...")
                time.sleep(15)
                continue
        except Exception as e:
            log(f"Cảnh báo kiểm tra job cũ: {e}")

        stats["attempts"] += 1
        job_name = f"a1-hunt-{now_vn().strftime('%Y%m%d-%H%M%S')}"
        log(f"\n[Lần thử #{stats['attempts']} | Phút {int(elapsed // 60)}/{session_minutes}] Gửi lệnh Apply vào Stack...")

        hit_rate_limit = False
        try:
            create_job_details = oci.resource_manager.models.CreateJobDetails(
                stack_id=stack_id,
                display_name=job_name,
                operation="APPLY",
                job_operation_details=oci.resource_manager.models.CreateApplyJobOperationDetails(
                    execution_plan_strategy="AUTO_APPROVED"
                ),
            )
            job = rm_client.create_job(create_job_details).data
            job_id = job.id

            while True:
                time.sleep(10)
                current_job = rm_client.get_job(job_id).data
                state = current_job.lifecycle_state

                if state == "SUCCEEDED":
                    log("\n" + "=" * 65)
                    log("🎉🎉🎉 CHÚC MỪNG! ĐÃ TẠO THÀNH CÔNG SERVER ARM A1! 🎉🎉🎉")
                    log("=" * 65)

                    time.sleep(5)
                    active_a1 = check_existing_a1(config, compute_client)
                    try:
                        all_jobs = rm_client.list_jobs(compartment_id=tenancy_id, stack_id=stack_id).data
                        total_applies = sum(1 for j in all_jobs if j.operation == "APPLY")
                    except Exception:
                        total_applies = stats["attempts"]

                    if active_a1:
                        inst = active_a1[0]
                        pub_ip, priv_ip = get_instance_ips(compute_client, network_client, tenancy_id, inst.id)
                        log(f" - Tên máy: {inst.display_name} ({inst.lifecycle_state})")
                        log(f" - IP Public: {pub_ip} | IP Private: {priv_ip}")
                        msg = build_victory_message(inst, pub_ip, priv_ip, region, total_applies, stats, started_at)
                        send_telegram(msg)
                    else:
                        send_telegram(
                            f"🚀 <b>ĐÃ SĂN ĐƯỢC VPS ORACLE ARM A1!</b>\n"
                            f"Apply Job <code>{job_name}</code> đã SUCCEEDED tại {region}."
                        )

                    output_github("terminal", "true")
                    output_github("success", "true")
                    return 0

                elif state in ["FAILED", "CANCELED"]:
                    is_out_of_capacity = False
                    is_rate_limited = False
                    try:
                        logs = rm_client.get_job_logs(job_id).data
                        for entry in logs:
                            msg = entry.message
                            if "Out of host capacity" in msg or "500-InternalError" in msg:
                                is_out_of_capacity = True
                            if "TooManyRequests" in msg or "429" in msg:
                                is_rate_limited = True
                    except Exception:
                        pass

                    if is_out_of_capacity:
                        stats["capacity"] += 1
                        log("⏳ Oracle báo: Hết chỗ trống tạm thời (Out of host capacity).")
                    elif is_rate_limited:
                        stats["rate_limit"] += 1
                        hit_rate_limit = True
                        log(f"⚠️ Oracle cảnh báo tần suất (429). Nghỉ {rate_limit_backoff}s ({rate_limit_backoff // 60} phút)...")
                    else:
                        stats["other"] += 1
                        log(f"⚠️ Job kết thúc với trạng thái: {state}")
                    break

        except oci.exceptions.ServiceError as se:
            if se.status == 429 or "Too many requests" in (se.message or ""):
                stats["rate_limit"] += 1
                hit_rate_limit = True
                log(f"⚠️ Bị Rate Limit (HTTP 429). Nghỉ {rate_limit_backoff}s ({rate_limit_backoff // 60} phút)...")
            else:
                stats["other"] += 1
                log(f"Lỗi OCI Service ({se.status}): {se.message}")
        except Exception as ex:
            stats["other"] += 1
            log(f"Lỗi ngoại lệ: {ex}")

        wait_needed = rate_limit_backoff if hit_rate_limit else retry_interval
        remaining = session_timeout - (time.time() - session_start)

        # Nếu thời gian nghỉ >= thời gian còn lại của phiên (VD: chọn nhịp 30 phút), kết thúc phiên gọn để tiết kiệm phút GitHub
        if remaining < wait_needed + 30:
            log(f"Không đủ thời gian phiên cho lượt tiếp theo (cần nghỉ {wait_needed}s, còn {int(max(0, remaining))}s). Kết thúc phiên gọn.")
            break

        log(f"Chờ {wait_needed}s ({wait_needed // 60} phút) trước lượt tiếp theo...")
        try:
            time.sleep(wait_needed)
        except KeyboardInterrupt:
            log("Người dùng bấm dừng.")
            output_github("terminal", "false")
            return 0

    log(f"\n[KẾT THÚC PHIÊN] Tổng thử: {stats['attempts']} lần (Hết chỗ: {stats['capacity']}, 429: {stats['rate_limit']}, Khác: {stats['other']}).")
    if notify_summary:
        send_telegram(
            f"📊 <b>Kết thúc phiên săn</b>\n"
            f"• Vùng: <code>{region}</code>\n"
            f"• Số lần thử: {stats['attempts']} "
            f"(Hết chỗ: {stats['capacity']} | 429: {stats['rate_limit']} | Khác: {stats['other']})\n"
            f"• Trạng thái: Chưa có máy, sẽ tiếp tục theo lịch {WINDOW_LABELS.get(window_hours, window_hours)}.",
            reply_markup=build_menu_keyboard(settings),
        )
    output_github("terminal", "false")
    output_github("success", "false")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Oracle A1 Capacity Hunter (GitHub Actions + Telegram Menu)")
    parser.add_argument(
        "mode",
        nargs="?",
        default="tick",
        choices=["tick", "send_menu", "test_telegram", "status"],
        help="Mode: tick (săn), send_menu (đồng bộ & gửi bảng điều khiển Telegram), test_telegram, status",
    )
    parser.add_argument("--stack-id", default=STACK_ID, help="Stack OCID")
    parser.add_argument("--region", default=REGION, help="OCI Region")
    parser.add_argument("--session-minutes", type=int, default=45, help="Thời gian mỗi phiên săn (phút)")
    parser.add_argument("--retry-interval", type=int, default=0, help="Ghi đè nhịp săn (0 = dùng cài đặt từ Telegram)")
    parser.add_argument("--enforce-window", action="store_true", help="Áp dụng khung giờ đã chọn trên Telegram")

    args = parser.parse_args()

    if args.mode == "test_telegram":
        ok = send_telegram(
            f"✅ <b>Kết nối GitHub Actions ➜ Telegram thành công!</b>\n"
            f"• Thời gian: {now_vn().strftime('%H:%M:%S ngày %d/%m/%Y')} (GMT+7)\n"
            f"• Vùng săn: <code>{args.region}</code>"
        )
        return 0 if ok else 1

    config, rm_client, compute_client, _, identity_client, os_client = get_oci_clients(region=args.region)

    if args.mode == "send_menu":
        store = RemoteSettings(os_client, config["tenancy"])
        settings = store.load()
        settings = sync_telegram_menu(store, settings, config, compute_client, rm_client, args.stack_id)
        store.save(settings)
        ok = send_telegram(format_menu_text(settings), reply_markup=build_menu_keyboard(settings))
        return 0 if ok else 1

    if args.mode == "status":
        user = identity_client.get_user(config["user"]).data
        log(f"User: {user.name} ({user.lifecycle_state})")
        existing = check_existing_a1(config, compute_client)
        log(f"Số máy A1 đang chạy: {len(existing)}")
        store = RemoteSettings(os_client, config["tenancy"])
        log(f"Cài đặt hiện tại: {store.load()}")
        return 0

    return run_session(
        stack_id=args.stack_id,
        region=args.region,
        session_minutes=args.session_minutes,
        override_interval=args.retry_interval if args.retry_interval > 0 else None,
        enforce_window=args.enforce_window,
    )


if __name__ == "__main__":
    sys.exit(main() or 0)
