#!/usr/bin/env python3
"""
Oracle Always Free Hunter (ARM 2C/12G & AMD 1C/1G) for GitHub Actions + Cloudflare Worker Telegram Menu.
- Calls OCI Compute LaunchInstance directly (~1s response).
- Supports 3 target modes selectable on Telegram:
    * arm  : VM.Standard.A1.Flex (2 OCPU / 12 GB RAM / 100 GB SSD / Ubuntu 24.04 ARM64)
    * amd  : VM.Standard.E2.1.Micro (1/8 OCPU / 1 GB RAM / 50 GB SSD / Ubuntu 24.04 x86_64)
    * both : Hunts both ARM and AMD safely (total 150 GB <= 200 GB Always Free)
- Rotates across Fault Domains with random jitter.
- Injects cloud-init security hardening (SSH key only, no root, UFW port 22, Fail2ban, unattended-upgrades).
- Persists cumulative hunting journey stats in OCI Object Storage.
"""
import argparse
import base64
import datetime as dt
import json
import os
from pathlib import Path
import random
import sys
import time
import urllib.request

try:
    import oci
except ImportError:
    print("[ERROR] Thư viện 'oci' chưa được cài đặt. Vui lòng chạy: pip install oci")
    sys.exit(1)

REGION = "ap-singapore-1"
STATE_BUCKET = "vincent-a1-state-kstupzua"
SETTINGS_OBJECT = "hunter_settings.json"
STATS_OBJECT = "hunter_stats.json"
VN_TZ = dt.timezone(dt.timedelta(hours=7))

TARGETS = {
    "arm": {
        "label": "ARM (2 OCPU / 12 GB)",
        "shape": "VM.Standard.A1.Flex",
        "shape_desc": "VM.Standard.A1.Flex (ARM Ampere)",
        "cpu_ram": "CPU: 2 OCPU · RAM: 12 GB",
        "os_desc": "Ubuntu 24.04 LTS (ARM64)",
        "ocpus": 2.0,
        "ram_gb": 12.0,
        "boot_gb": 100,
        "name_prefix": "vps-a1-sg",
        "is_arm": True,
    },
    "amd": {
        "label": "AMD (1 OCPU / 1 GB)",
        "shape": "VM.Standard.E2.1.Micro",
        "shape_desc": "VM.Standard.E2.1.Micro (AMD EPYC)",
        "cpu_ram": "CPU: 1/8 OCPU · RAM: 1 GB",
        "os_desc": "Ubuntu 24.04 LTS (x86_64)",
        "ocpus": None,
        "ram_gb": None,
        "boot_gb": 50,
        "name_prefix": "vps-amd-sg",
        "is_arm": False,
    },
}

DEFAULT_SSH_PUBLIC_KEY = (
    "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQDI8drllLxk4l8sLgQMT7WNfLLDQSztJTWYeIOMGgE3c+nLGcYyvW8GYU4tLPBUJhhdM3F9W4CdVCgCCUlicwoavFgZqHjvGrNcmcpTVTHjxWsTVaMQWywspaHilpHWrc1CMk8y3bnt84upXR5Uw/J7i55RJAWVdg5cAMOkgH3W0GcSRHsil1E6Mciz0Eiiw3KDKVI80Tyux2dMMrW915ITJRaiH3sVkBTxWPReNsbwIhGtdCD0DURrl1OsEMs5p+QS3Mzl3y2LNqF9QIYJax9wI7Foz9EqbOpuI3qTuUpYCsgr7JXJ52EkeK4/2x787xAEkXCU+O7eRF8ZvsJ2qSk/ ssh-key-2026-11-01"
)

CLOUD_INIT_YAML = """#cloud-config
package_update: true
packages:
  - ufw
  - fail2ban
  - unattended-upgrades
write_files:
  - path: /etc/ssh/sshd_config.d/99-hardening.conf
    content: |
      PasswordAuthentication no
      KbdInteractiveAuthentication no
      PermitRootLogin no
      PubkeyAuthentication yes
  - path: /etc/apt/apt.conf.d/20auto-upgrades
    content: |
      APT::Periodic::Update-Package-Lists "1";
      APT::Periodic::Unattended-Upgrade "1";
runcmd:
  - systemctl reload ssh || systemctl reload sshd || true
  - ufw default deny incoming
  - ufw default allow outgoing
  - ufw allow 22/tcp
  - ufw --force enable
  - systemctl enable --now fail2ban || true
  - systemctl enable --now unattended-upgrades || true
"""

DEFAULT_SETTINGS = {
    "target_mode": "both",
    "window_hours": "22-6",
    "retry_interval": 300,
    "rate_limit_backoff": 300,
    "notify_summary": False,
}

TARGET_MODE_LABELS = {
    "arm": "🦾 Chỉ ARM (2 OCPU / 12 GB)",
    "amd": "⚡ Chỉ AMD (1 OCPU / 1 GB)",
    "both": "🎯 Cả 2 (ARM 2C/12G + AMD 1C/1G)",
}

WINDOW_LABELS = {
    "22-6": "🌃 22:00 – 06:00 (VN)",
    "6-16": "☀️ 06:00 – 16:00 (VN)",
    "16-22": "🌆 16:00 – 22:00 (VN)",
    "0-24": "🔥 Chạy 24/7",
    "off": "⏸️ Đang tạm dừng",
}


def now_vn():
    return dt.datetime.now(VN_TZ)


def log(msg: str):
    timestamp = now_vn().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {msg}", flush=True)


def fmt_duration(seconds: float) -> str:
    total = max(60, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts = []
    if days:
        parts.append(f"{days} ngày")
    if hours:
        parts.append(f"{hours} tiếng")
    if mins:
        parts.append(f"{mins} phút")
    return " ".join(parts) or "1 phút"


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


def send_telegram(text: str) -> bool:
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
    no_retry = oci.retry.NoneRetryStrategy()
    compute_client = oci.core.ComputeClient(config, retry_strategy=no_retry, timeout=(10, 45))
    network_client = oci.core.VirtualNetworkClient(config, timeout=(10, 30))
    identity_client = oci.identity.IdentityClient(config, timeout=(10, 30))
    os_client = oci.object_storage.ObjectStorageClient(config, timeout=(10, 30))
    return config, compute_client, network_client, identity_client, os_client


class ObjectStore:
    """Đọc/ghi file JSON nhỏ trong bucket riêng tư của OCI Object Storage."""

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

    def load_json(self, name: str, defaults: dict) -> dict:
        data = dict(defaults)
        try:
            obj = self.os_client.get_object(self.namespace, self.bucket, name)
            saved = json.loads(obj.data.content.decode("utf-8"))
            if isinstance(saved, dict):
                data.update(saved)
        except oci.exceptions.ServiceError as exc:
            if exc.status != 404:
                log(f"Không đọc được {name} ({exc.status}); dùng mặc định.")
        except Exception as exc:
            log(f"Lỗi đọc {name}: {exc}")
        return data

    def save_json(self, name: str, data: dict):
        raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            self.os_client.put_object(
                self.namespace, self.bucket, name, raw, content_type="application/json"
            )
        except oci.exceptions.ServiceError as exc:
            if exc.status == 404:
                self._ensure_bucket()
                self.os_client.put_object(
                    self.namespace, self.bucket, name, raw, content_type="application/json"
                )
            else:
                log(f"Không lưu được {name} ({exc.status}): {exc.message}")
        except Exception as exc:
            log(f"Không lưu được {name}: {exc}")


def load_worker_settings() -> dict | None:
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
                log(
                    f"Đã đọc cài đặt từ Cloudflare Worker: target={merged['target_mode']}, "
                    f"window={merged['window_hours']}, interval={merged['retry_interval']}s, "
                    f"backoff429={merged['rate_limit_backoff']}s"
                )
                return merged
    except Exception as exc:
        log(f"Không đọc được cài đặt từ Cloudflare Worker ({exc}); dùng fallback Object Storage.")
    return None


def push_worker_stats(config_updated_at: int, delta: dict, last_result: str):
    """Đẩy số liệu từng lần thử lên Cloudflare Worker để nút 📊 Thống kê luôn cập nhật realtime."""
    worker_url = os.environ.get("WORKER_SETTINGS_URL", "").strip().rstrip("/")
    token, _ = tg_credentials()
    if not worker_url or not token:
        return
    base = worker_url[:-9] if worker_url.endswith("/settings") else worker_url
    payload = {
        "config_updated_at": int(config_updated_at or 0),
        "attempts": int(delta.get("attempts", 0)),
        "out_of_capacity": int(delta.get("out_of_capacity", 0)),
        "timeouts": int(delta.get("timeouts", 0)),
        "rate_limits": int(delta.get("rate_limits", 0)),
        "other_errors": int(delta.get("other_errors", 0)),
        "last_result": last_result,
    }
    req = urllib.request.Request(
        f"{base}/stats",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Auth-Token": token, "User-Agent": "OracleA1Hunter/1.0"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as exc:
        log(f"Không đẩy được thống kê lên Worker: {exc}")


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


def list_active_by_shape(tenancy_id: str, compute_client) -> dict:
    instances = compute_client.list_instances(compartment_id=tenancy_id).data
    active = [i for i in instances if i.lifecycle_state in ("RUNNING", "PROVISIONING", "STARTING")]
    return {
        "arm": [i for i in active if i.shape == TARGETS["arm"]["shape"]],
        "amd": [i for i in active if i.shape == TARGETS["amd"]["shape"]],
    }


def get_instance_ips(compute_client, network_client, tenancy_id: str, instance_id: str):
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


def discover_resources(tenancy_id: str, identity_client, compute_client, network_client, target_keys: list[str]):
    """Tự động dò Availability Domain, Fault Domains, Public Subnet và Ubuntu 24.04 cho từng target (arm/amd)."""
    ads = identity_client.list_availability_domains(tenancy_id).data
    ad_fd_pairs = []
    for ad in ads:
        ad_fd_pairs.append((ad.name, None))
        try:
            fds = identity_client.list_fault_domains(tenancy_id, ad.name).data
            for fd in fds:
                ad_fd_pairs.append((ad.name, fd.name))
        except Exception:
            pass
    if not ad_fd_pairs:
        raise RuntimeError("Không tìm thấy Availability Domain nào.")

    public_subnet = None
    for vcn in network_client.list_vcns(tenancy_id).data:
        for subnet in network_client.list_subnets(tenancy_id, vcn_id=vcn.id).data:
            if not subnet.prohibit_public_ip_on_vnic:
                public_subnet = subnet
                break
        if public_subnet:
            break
    if not public_subnet:
        raise RuntimeError("Không tìm thấy Public Subnet trong VCN.")

    images_map = {}
    for key in target_keys:
        spec = TARGETS[key]
        imgs = compute_client.list_images(
            tenancy_id,
            operating_system="Canonical Ubuntu",
            shape=spec["shape"],
        ).data
        chosen = None
        for img in imgs:
            name = img.display_name
            if "24.04" in name and "Minimal" not in name:
                if spec["is_arm"] and "aarch64" in name:
                    chosen = img
                    break
                if not spec["is_arm"] and "aarch64" not in name:
                    chosen = img
                    break
        if not chosen:
            for img in imgs:
                if "Minimal" not in img.display_name:
                    chosen = img
                    break
        if not chosen and imgs:
            chosen = imgs[0]
        if not chosen:
            raise RuntimeError(f"Không tìm thấy image Ubuntu 24.04 cho {spec['shape']}.")
        images_map[key] = {"id": chosen.id, "name": chosen.display_name}

    return {
        "ad_fd_pairs": ad_fd_pairs,
        "subnet_id": public_subnet.id,
        "subnet_name": public_subnet.display_name,
        "images": images_map,
    }


def compute_jitter_wait(base_seconds: int) -> int:
    if base_seconds <= 60:
        return base_seconds
    low = max(60, base_seconds - min(20, int(base_seconds * 0.08)))
    high = base_seconds + min(10, int(base_seconds * 0.04))
    return random.randint(low, high)


def build_victory_message(target_key: str, inst, public_ip, private_ip, region, journey: dict, retry_interval: int, still_hunting: list[str]):
    spec = TARGETS[target_key]
    hit_time = now_vn()
    started_ts = float(journey.get("started_ts") or time.time())
    started_dt = dt.datetime.fromtimestamp(started_ts, VN_TZ)
    total_duration = fmt_duration(time.time() - started_ts)

    attempts = int(journey.get("attempts", 1))
    out_cap = int(journey.get("out_of_capacity", 0))
    timeouts = int(journey.get("timeouts", 0))
    rate_lim = int(journey.get("rate_limits", 0))
    interval_min = max(1, retry_interval // 60)

    detail_parts = [f"{out_cap} lần 'Out of host capacity'"]
    if timeouts:
        detail_parts.append(f"{timeouts} lần hết thời gian chờ")
    if rate_lim:
        detail_parts.append(f"{rate_lim} lần bị chặn vì gọi quá nhanh")
    detail_parts.append(f"lần thứ {attempts} trúng 🎯")

    footer = (
        f"⏳ Bot sẽ tiếp tục săn nốt: <b>{', '.join(TARGETS[k]['label'] for k in still_hunting)}</b>"
        if still_hunting
        else "✅ Đã đủ mục tiêu — GitHub Actions tự động tắt workflow!"
    )

    return (
        f"🚀 <b>ĐÃ SĂN ĐƯỢC VPS ORACLE CLOUD MIỄN PHÍ</b>\n\n"
        f"🖥️ <b>CẤU HÌNH</b>\n"
        f"• Máy: {spec['shape_desc']}\n"
        f"• {spec['cpu_ram']}\n"
        f"• Ổ cứng: {spec['boot_gb']} GB\n"
        f"• Hệ điều hành: {spec['os_desc']}\n"
        f"• Vùng: Singapore ({region})\n"
        f"• Chi phí: 0 USD/tháng (Always Free)\n"
        f"• IP Public: <code>{public_ip}</code> (<code>ssh ubuntu@{public_ip}</code>)\n"
        f"• IP Private: <code>{private_ip}</code>\n"
        f"• Availability Domain: <code>{inst.availability_domain}</code>\n"
        f"• Instance OCID: <code>{inst.id}</code>\n\n"
        f"⏱️ <b>HÀNH TRÌNH SĂN MÁY</b>\n"
        f"• Bắt đầu: {started_dt.strftime('%H:%M ngày %d/%m/%Y')}\n"
        f"• Có máy: {hit_time.strftime('%H:%M ngày %d/%m/%Y')}\n"
        f"• Tổng thời gian: ~{total_duration}\n"
        f"• Số lần thử: {attempts} lần (script tự động, {interval_min} phút/lần)\n"
        f"• Kết quả trả về: {', '.join(detail_parts)}\n"
        f"• Bot tự động chốt máy thành công ngay khi Oracle vừa nhả slot 🎯\n\n"
        f"🔐 <b>ĐÃ CÀI SAU KHI CÓ MÁY</b>\n"
        f"• Tắt đăng nhập mật khẩu, chỉ vào bằng SSH key, cấm root\n"
        f"• Cài tường lửa UFW (chỉ mở cổng SSH 22) và Fail2ban chống dò mật khẩu\n"
        f"• Tự cập nhật bản vá bảo mật mỗi ngày (unattended-upgrades)\n\n"
        f"🔑 Lệnh SSH:\n<code>ssh -i \"ssh-key-2026-11-01.key\" ubuntu@{public_ip}</code>\n\n"
        f"{footer}"
    )


def compute_rate_limit_wait(base_backoff: int, consecutive_429: int) -> int:
    """Lùi cấp số nhân khi dính 429 liên tiếp (1x -> 2x -> 4x) + jitter để tránh bị Oracle khóa tần suất."""
    factor = 2 ** min(max(0, consecutive_429 - 1), 2)
    return base_backoff * factor + random.randint(15, 45)


def run_session(region: str, session_minutes: int, override_interval: int | None, enforce_window: bool):
    config, compute_client, network_client, identity_client, os_client = get_oci_clients(region=region)
    tenancy_id = config["tenancy"]
    store = ObjectStore(os_client, tenancy_id)

    settings = load_worker_settings()
    if settings is None:
        settings = store.load_json(SETTINGS_OBJECT, DEFAULT_SETTINGS)

    target_mode = settings.get("target_mode", "both")
    if target_mode not in TARGET_MODE_LABELS:
        target_mode = "both"
    window_hours = settings.get("window_hours", "22-6")
    retry_interval = override_interval or int(settings.get("retry_interval", 300))
    rate_limit_backoff = int(settings.get("rate_limit_backoff", 300))
    notify_summary = bool(settings.get("notify_summary", False))
    config_updated_at = int(settings.get("config_updated_at", 0) or 0)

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

    # Kiểm tra các máy đã có theo mục tiêu
    active_map = list_active_by_shape(tenancy_id, compute_client)
    desired = ["arm"] if target_mode == "arm" else (["amd"] if target_mode == "amd" else ["arm", "amd"])
    pending_targets = [k for k in desired if not active_map.get(k)]

    if not pending_targets:
        lines = []
        for k in desired:
            inst = active_map[k][0]
            pub_ip, _ = get_instance_ips(compute_client, network_client, tenancy_id, inst.id)
            lines.append(f"• {TARGETS[k]['label']}: <code>{inst.display_name}</code> | IP: <code>{pub_ip}</code>")
        log("🎉 Đã đủ toàn bộ mục tiêu VPS! Tự động tắt workflow.")
        send_telegram(
            "🎉 <b>ĐÃ CÓ ĐỦ MÁY CHỦ ORACLE ALWAYS FREE!</b>\n\n"
            + "\n".join(lines)
            + "\n\n✅ Tự động tắt workflow GitHub Actions."
        )
        output_github("terminal", "true")
        output_github("success", "true")
        return 0

    res = discover_resources(tenancy_id, identity_client, compute_client, network_client, pending_targets)
    ssh_pub_key = os.environ.get("SSH_PUBLIC_KEY", "").strip() or DEFAULT_SSH_PUBLIC_KEY
    user_data_b64 = base64.b64encode(CLOUD_INIT_YAML.encode("utf-8")).decode("utf-8")

    journey = store.load_json(
        STATS_OBJECT,
        {
            "started_ts": time.time(),
            "attempts": 0,
            "out_of_capacity": 0,
            "timeouts": 0,
            "rate_limits": 0,
            "other_errors": 0,
        },
    )

    log("=" * 70)
    log("  ORACLE ALWAYS FREE LAUNCHINSTANCE HUNTER (ARM 2C/12G & AMD 1C/1G)")
    log("=" * 70)
    log(f" - Region      : {region} | Subnet: {res['subnet_name']}")
    log(f" - Mục tiêu    : {TARGET_MODE_LABELS[target_mode]} (còn cần: {', '.join(pending_targets).upper()})")
    for k in pending_targets:
        log(f"   * {k.upper():3s} Image : {res['images'][k]['name']}")
    log(f" - Khung giờ   : {WINDOW_LABELS.get(window_hours, window_hours)}")
    log(f" - Phiên tối đa: {session_minutes}p | Nhịp: ~{retry_interval // 60}p (jitter) | 429 nghỉ: {rate_limit_backoff // 60}p")
    log(f" - Tích lũy    : đã thử {journey['attempts']} lần")
    log("=" * 70)

    session_start = time.time()
    session_timeout = session_minutes * 60
    session_stats = {"attempts": 0, "capacity": 0, "timeouts": 0, "rate_limit": 0, "other": 0}
    pending_kv = {"attempts": 0, "out_of_capacity": 0, "timeouts": 0, "rate_limits": 0, "other_errors": 0}
    last_attempt_result = ""
    ad_fd_pairs = res["ad_fd_pairs"]
    consecutive_429 = 0

    def flush_kv_stats():
        if pending_kv["attempts"] > 0:
            push_worker_stats(config_updated_at, pending_kv, last_attempt_result)
            for k in pending_kv:
                pending_kv[k] = 0

    try:
        while pending_targets:
            elapsed = time.time() - session_start
            if session_stats["attempts"] > 0 and elapsed >= session_timeout:
                break

            # Luân phiên 1 mục tiêu mỗi nhịp (không bắn kép 2 lệnh cách nhau 10s gây 429)
            t_key = pending_targets[journey["attempts"] % len(pending_targets)]
            spec = TARGETS[t_key]
            journey["attempts"] += 1
            session_stats["attempts"] += 1
            ad_name, fd_name = ad_fd_pairs[(journey["attempts"] - 1) % len(ad_fd_pairs)]
            fd_label = fd_name or "Auto"
            inst_name = f"{spec['name_prefix']}-{now_vn().strftime('%Y%m%d')}"

            log(
                f"Lần thử #{journey['attempts']} [{t_key.upper()}] -> "
                f"AD={ad_name}, FD={fd_label}, Shape={spec['shape']}"
            )

            vnic_details = oci.core.models.CreateVnicDetails(
                subnet_id=res["subnet_id"],
                assign_public_ip=True,
                display_name=f"{inst_name}-vnic",
            )
            source_details = oci.core.models.InstanceSourceViaImageDetails(
                source_type="image",
                image_id=res["images"][t_key]["id"],
                boot_volume_size_in_gbs=spec["boot_gb"],
                boot_volume_vpus_per_gb=10,
            )
            launch_kwargs = {
                "compartment_id": tenancy_id,
                "availability_domain": ad_name,
                "display_name": inst_name,
                "shape": spec["shape"],
                "create_vnic_details": vnic_details,
                "source_details": source_details,
                "metadata": {
                    "ssh_authorized_keys": ssh_pub_key,
                    "user_data": user_data_b64,
                },
            }
            if spec["is_arm"]:
                launch_kwargs["shape_config"] = oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=spec["ocpus"],
                    memory_in_gbs=spec["ram_gb"],
                )
            if fd_name:
                launch_kwargs["fault_domain"] = fd_name

            hit_rate_limit = False
            attempt_delta = {"attempts": 1, "out_of_capacity": 0, "timeouts": 0, "rate_limits": 0, "other_errors": 0}
            attempt_result = ""
            try:
                resp = compute_client.launch_instance(oci.core.models.LaunchInstanceDetails(**launch_kwargs))
                consecutive_429 = 0
                instance = resp.data
                attempt_result = f"[{t_key.upper()}] TRÚNG VPS 🎯"
                pending_kv["attempts"] += 1
                last_attempt_result = attempt_result
                flush_kv_stats()
                log(f"🎉 OCI chấp nhận LaunchInstance [{t_key.upper()}]! Instance ID: {instance.id}")

                for _ in range(18):
                    time.sleep(10)
                    try:
                        cur = compute_client.get_instance(instance.id).data
                        if cur.lifecycle_state == "RUNNING":
                            instance = cur
                            break
                    except Exception:
                        pass

                pub_ip, priv_ip = get_instance_ips(compute_client, network_client, tenancy_id, instance.id)
                log(f"[{t_key.upper()}] IP Public: {pub_ip} | IP Private: {priv_ip}")
                pending_targets.remove(t_key)

                msg = build_victory_message(t_key, instance, pub_ip, priv_ip, region, journey, retry_interval, pending_targets)
                send_telegram(msg)

                if not pending_targets:
                    output_github("terminal", "true")
                    output_github("success", "true")
                    return 0

            except oci.exceptions.ServiceError as se:
                msg_lower = (se.message or "").lower()
                if "out of host capacity" in msg_lower or "out of capacity" in msg_lower:
                    consecutive_429 = 0
                    journey["out_of_capacity"] += 1
                    session_stats["capacity"] += 1
                    attempt_delta["out_of_capacity"] = 1
                    attempt_result = f"[{t_key.upper()}] Out of host capacity ({fd_label})"
                    log(f"Kết quả #{journey['attempts']} [{t_key.upper()}]: [out_of_capacity] {se.message}")
                elif se.status == 429 or "too many requests" in msg_lower:
                    consecutive_429 += 1
                    journey["rate_limits"] += 1
                    session_stats["rate_limit"] += 1
                    attempt_delta["rate_limits"] = 1
                    attempt_result = f"[{t_key.upper()}] Rate limit 429 (#{consecutive_429})"
                    hit_rate_limit = True
                    log(f"Kết quả #{journey['attempts']} [{t_key.upper()}]: [rate_limit 429 #{consecutive_429}] {se.message}")
                    if consecutive_429 >= 3:
                        for k, v in attempt_delta.items():
                            pending_kv[k] += v
                        last_attempt_result = attempt_result
                        log("🛡️ Dính 429 3 lần liên tiếp — dừng sớm phiên này để hạ nhiệt hoàn toàn với Oracle.")
                        break
                elif se.status in (408, 502, 503, 504):
                    consecutive_429 = 0
                    journey["timeouts"] += 1
                    session_stats["timeouts"] += 1
                    attempt_delta["timeouts"] = 1
                    attempt_result = f"[{t_key.upper()}] Timeout HTTP {se.status}"
                    log(f"Kết quả #{journey['attempts']} [{t_key.upper()}]: [timeout HTTP {se.status}] {se.message}")
                else:
                    consecutive_429 = 0
                    journey["other_errors"] += 1
                    session_stats["other"] += 1
                    attempt_delta["other_errors"] = 1
                    attempt_result = f"[{t_key.upper()}] Lỗi {se.status}: {se.code}"
                    log(f"Kết quả #{journey['attempts']} [{t_key.upper()}]: [error {se.status}] {se.code}: {se.message}")
                    if se.status in (400, 401, 403, 404) and any(
                        k in msg_lower for k in ("limit", "quota", "notauthorized", "authentication")
                    ):
                        for k, v in attempt_delta.items():
                            pending_kv[k] += v
                        last_attempt_result = attempt_result
                        send_telegram(
                            f"⚠️ <b>Lỗi cấu hình/hạn mức OCI ({t_key.upper()}):</b>\n"
                            f"<code>{se.status} - {se.message}</code>"
                        )
                        pending_targets.remove(t_key)
                        if not pending_targets:
                            output_github("terminal", "false")
                            output_github("success", "false")
                            return 2

            except oci.exceptions.RequestException as re_exc:
                journey["timeouts"] += 1
                session_stats["timeouts"] += 1
                attempt_delta["timeouts"] = 1
                attempt_result = f"[{t_key.upper()}] Timeout kết nối"
                log(f"Kết quả #{journey['attempts']} [{t_key.upper()}]: [timeout] {re_exc}")

            except Exception as exc:
                err_str = str(exc).lower()
                if "timed out" in err_str or "timeout" in err_str:
                    journey["timeouts"] += 1
                    session_stats["timeouts"] += 1
                    attempt_delta["timeouts"] = 1
                    attempt_result = f"[{t_key.upper()}] Timeout"
                    log(f"Kết quả #{journey['attempts']} [{t_key.upper()}]: [timeout] {exc}")
                else:
                    journey["other_errors"] += 1
                    session_stats["other"] += 1
                    attempt_delta["other_errors"] = 1
                    attempt_result = f"[{t_key.upper()}] Lỗi ngoại lệ"
                    log(f"Kết quả #{journey['attempts']} [{t_key.upper()}]: [exception] {exc}")

            for k, v in attempt_delta.items():
                pending_kv[k] += v
            last_attempt_result = attempt_result
            # Gộp 5 lần thử mới ghi Cloudflare KV 1 lần (giảm 80% lượt ghi KV Free Tier)
            if pending_kv["attempts"] >= 5:
                flush_kv_stats()

            wait_needed = (
                compute_rate_limit_wait(rate_limit_backoff, consecutive_429)
                if hit_rate_limit
                else compute_jitter_wait(retry_interval)
            )
            remaining = session_timeout - (time.time() - session_start)
            if remaining < wait_needed + 15:
                log(f"Hết quỹ thời gian phiên (cần nghỉ {wait_needed}s, còn {int(max(0, remaining))}s). Kết thúc phiên gọn.")
                break

            log(f"Nghỉ {wait_needed} giây trước lần thử tiếp theo...")
            try:
                time.sleep(wait_needed)
            except KeyboardInterrupt:
                log("Người dùng bấm dừng.")
                output_github("terminal", "false")
                return 0
    finally:
        # Đẩy nốt số liệu thống kê còn lại lên Cloudflare KV và lưu 1 lần sang OCI Object Storage
        flush_kv_stats()
        store.save_json(STATS_OBJECT, journey)

    log(
        f"[KẾT THÚC PHIÊN] Phiên này: {session_stats['attempts']} lần "
        f"(Hết chỗ: {session_stats['capacity']}, Timeout: {session_stats['timeouts']}, 429: {session_stats['rate_limit']}). "
        f"Tích lũy: {journey['attempts']} lần."
    )
    if notify_summary:
        send_telegram(
            f"📊 <b>Kết thúc phiên săn ({session_minutes} phút)</b>\n"
            f"• Mục tiêu: {TARGET_MODE_LABELS[target_mode]}\n"
            f"• Phiên này: <b>{session_stats['attempts']} lần</b> "
            f"(Hết chỗ: {session_stats['capacity']} | Timeout: {session_stats['timeouts']} | 429: {session_stats['rate_limit']})\n"
            f"• Tổng tích lũy: <b>{journey['attempts']} lần</b>\n"
            f"• Khung giờ: {WINDOW_LABELS.get(window_hours, window_hours)}"
        )
    output_github("terminal", "false")
    output_github("success", "false")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Oracle Always Free Hunter (ARM 2C/12G & AMD 1C/1G)")
    parser.add_argument(
        "mode",
        nargs="?",
        default="tick",
        choices=["tick", "test_telegram", "status"],
        help="Mode: tick (săn VPS), test_telegram, status",
    )
    parser.add_argument("--region", default=REGION, help="OCI Region")
    parser.add_argument("--session-minutes", type=int, default=45, help="Thời gian mỗi phiên săn (phút)")
    parser.add_argument("--retry-interval", type=int, default=0, help="Ghi đè nhịp săn (0 = dùng cài đặt từ Cloudflare Worker)")
    parser.add_argument("--enforce-window", action="store_true", help="Áp dụng khung giờ đã chọn trên Telegram")

    args = parser.parse_args()

    if args.mode == "test_telegram":
        ok = send_telegram(
            f"✅ <b>Kết nối GitHub Actions ➜ Telegram thành công!</b>\n"
            f"• Thời gian: {now_vn().strftime('%H:%M:%S ngày %d/%m/%Y')} (GMT+7)\n"
            f"• Hỗ trợ: <b>ARM (2C/12G) + AMD (1C/1G)</b> + Cloud-init bảo mật\n"
            f"• Vùng săn: <code>{args.region}</code>"
        )
        return 0 if ok else 1

    if args.mode == "status":
        config, compute_client, network_client, identity_client, os_client = get_oci_clients(region=args.region)
        user = identity_client.get_user(config["user"]).data
        log(f"User: {user.name} ({user.lifecycle_state})")
        active = list_active_by_shape(config["tenancy"], compute_client)
        log(f"Đang chạy: ARM={len(active['arm'])}, AMD={len(active['amd'])}")
        res = discover_resources(config["tenancy"], identity_client, compute_client, network_client, ["arm", "amd"])
        for k, v in res["images"].items():
            log(f"Auto-discover [{k.upper()}]: {v['name']} | Subnet: {res['subnet_name']}")
        return 0

    return run_session(
        region=args.region,
        session_minutes=args.session_minutes,
        override_interval=args.retry_interval if args.retry_interval > 0 else None,
        enforce_window=args.enforce_window,
    )


if __name__ == "__main__":
    sys.exit(main() or 0)
