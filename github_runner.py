#!/usr/bin/env python3
"""
Oracle A1 Always Free Hunter for GitHub Actions + Cloudflare Worker Telegram Menu.
- Calls OCI Compute LaunchInstance directly (~1s response, much faster than Resource Manager Terraform).
- Rotates across Fault Domains with random jitter (e.g., 280-305s for 5-min interval).
- Injects cloud-init security hardening: SSH key only, no root, UFW (port 22), Fail2ban, unattended-upgrades.
- Persists cumulative hunting journey stats in OCI Object Storage.
- Reads realtime menu settings (window, interval, 429 backoff, summary) from Cloudflare Worker.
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

STACK_ID = "ocid1.ormstack.oc1.ap-singapore-1.amaaaaaagpymwhaatowy44ouukibise6bcbe5zgjtkau2bkxk5olkstupzua"
REGION = "ap-singapore-1"
STATE_BUCKET = "vincent-a1-state-" + STACK_ID[-8:]
SETTINGS_OBJECT = "hunter_settings.json"
STATS_OBJECT = "hunter_stats.json"
VN_TZ = dt.timezone(dt.timedelta(hours=7))

# Cấu hình VPS ARM Always Free mục tiêu
TARGET_SHAPE = "VM.Standard.A1.Flex"
TARGET_OCPUS = 2.0
TARGET_RAM_GB = 12.0
TARGET_BOOT_GB = 100

# SSH Public Key (khóa công khai, an toàn để nạp vào authorized_keys)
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
        try:
            self._ensure_bucket()
            raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            self.os_client.put_object(
                self.namespace,
                self.bucket,
                name,
                raw,
                content_type="application/json",
            )
        except Exception as exc:
            log(f"Không lưu được {name}: {exc}")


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
                log(
                    f"Đã đọc cài đặt từ Cloudflare Worker: window={merged['window_hours']}, "
                    f"interval={merged['retry_interval']}s, backoff429={merged['rate_limit_backoff']}s"
                )
                return merged
    except Exception as exc:
        log(f"Không đọc được cài đặt từ Cloudflare Worker ({exc}); dùng fallback Object Storage.")
    return None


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


def check_existing_a1(tenancy_id: str, compute_client):
    instances = compute_client.list_instances(compartment_id=tenancy_id).data
    return [
        inst for inst in instances
        if inst.shape == TARGET_SHAPE and inst.lifecycle_state in ["RUNNING", "PROVISIONING", "STARTING"]
    ]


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


def discover_resources(tenancy_id: str, identity_client, compute_client, network_client):
    """Tự động dò Availability Domain, Fault Domains, Public Subnet và Ubuntu 24.04 ARM64 mới nhất."""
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

    images = compute_client.list_images(
        tenancy_id,
        operating_system="Canonical Ubuntu",
        shape=TARGET_SHAPE,
    ).data
    chosen_image = None
    for img in images:
        if "24.04" in img.display_name and "Minimal" not in img.display_name and "aarch64" in img.display_name:
            chosen_image = img
            break
    if not chosen_image:
        for img in images:
            if "Minimal" not in img.display_name:
                chosen_image = img
                break
    if not chosen_image and images:
        chosen_image = images[0]
    if not chosen_image:
        raise RuntimeError("Không tìm thấy image Ubuntu 24.04 ARM64.")

    return {
        "ad_fd_pairs": ad_fd_pairs,
        "subnet_id": public_subnet.id,
        "subnet_name": public_subnet.display_name,
        "image_id": chosen_image.id,
        "image_name": chosen_image.display_name,
    }


def compute_jitter_wait(base_seconds: int) -> int:
    """Thêm độ lệch ngẫu nhiên nhẹ (VD: 300s -> 280..305s) giống thao tác tự nhiên."""
    if base_seconds <= 60:
        return base_seconds
    low = max(60, base_seconds - min(20, int(base_seconds * 0.08)))
    high = base_seconds + min(10, int(base_seconds * 0.04))
    return random.randint(low, high)


def build_victory_message(inst, public_ip, private_ip, region, journey: dict, retry_interval: int):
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

    return (
        f"🚀 <b>ĐÃ SĂN ĐƯỢC VPS ORACLE CLOUD MIỄN PHÍ</b>\n\n"
        f"🖥️ <b>CẤU HÌNH</b>\n"
        f"• Máy: {TARGET_SHAPE} (ARM Ampere)\n"
        f"• CPU: {int(TARGET_OCPUS)} OCPU · RAM: {int(TARGET_RAM_GB)} GB\n"
        f"• Ổ cứng: {TARGET_BOOT_GB} GB\n"
        f"• Hệ điều hành: Ubuntu 24.04 LTS (ARM64)\n"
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
        f"🔑 Lệnh SSH:\n<code>ssh -i \"ssh-key-2026-11-01.key\" ubuntu@{public_ip}</code>"
    )


def run_session(region: str, session_minutes: int, override_interval: int | None, enforce_window: bool):
    config, compute_client, network_client, identity_client, os_client = get_oci_clients(region=region)
    tenancy_id = config["tenancy"]
    store = ObjectStore(os_client, tenancy_id)

    # 1. Đọc cài đặt từ Cloudflare Worker (ưu tiên) hoặc Object Storage
    settings = load_worker_settings()
    if settings is None:
        settings = store.load_json(SETTINGS_OBJECT, DEFAULT_SETTINGS)

    window_hours = settings.get("window_hours", "22-6")
    retry_interval = override_interval or int(settings.get("retry_interval", 300))
    rate_limit_backoff = int(settings.get("rate_limit_backoff", 300))
    notify_summary = bool(settings.get("notify_summary", False))

    # 2. Kiểm tra khung giờ săn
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

    # 3. Kiểm tra đã có máy A1 chưa
    existing_a1 = check_existing_a1(tenancy_id, compute_client)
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

    # 4. Dò AD/FD, Public Subnet và Ubuntu 24.04 ARM64
    res = discover_resources(tenancy_id, identity_client, compute_client, network_client)
    ssh_pub_key = os.environ.get("SSH_PUBLIC_KEY", "").strip() or DEFAULT_SSH_PUBLIC_KEY
    user_data_b64 = base64.b64encode(CLOUD_INIT_YAML.encode("utf-8")).decode("utf-8")

    # Đọc thống kê hành trình tích lũy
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

    log("=" * 68)
    log("  ORACLE A1 DIRECT LAUNCHINSTANCE HUNTER (1s API + CLOUD-INIT)")
    log("=" * 68)
    log(f" - Region      : {region} | Subnet: {res['subnet_name']}")
    log(f" - Image       : {res['image_name']}")
    log(f" - Target      : {TARGET_SHAPE} ({int(TARGET_OCPUS)} OCPU / {int(TARGET_RAM_GB)} GB RAM / {TARGET_BOOT_GB} GB SSD)")
    log(f" - Khung giờ   : {WINDOW_LABELS.get(window_hours, window_hours)}")
    log(f" - Phiên tối đa: {session_minutes}p | Nhịp: ~{retry_interval // 60}p (jitter) | 429 nghỉ: {rate_limit_backoff // 60}p")
    log(f" - Tích lũy    : đã thử {journey['attempts']} lần")
    log("=" * 68)

    session_start = time.time()
    session_timeout = session_minutes * 60
    session_stats = {"attempts": 0, "capacity": 0, "timeouts": 0, "rate_limit": 0, "other": 0}
    ad_fd_pairs = res["ad_fd_pairs"]

    while True:
        elapsed = time.time() - session_start
        if session_stats["attempts"] > 0 and elapsed >= session_timeout:
            break

        journey["attempts"] += 1
        session_stats["attempts"] += 1
        ad_name, fd_name = ad_fd_pairs[(journey["attempts"] - 1) % len(ad_fd_pairs)]
        fd_label = fd_name or "Auto"
        inst_name = f"vps-a1-sg-{now_vn().strftime('%Y%m%d')}"

        log(
            f"Lần thử #{journey['attempts']} (phiên #{session_stats['attempts']}) -> "
            f"AD={ad_name}, FD={fd_label}, Shape={TARGET_SHAPE} ({TARGET_OCPUS} OCPU / {TARGET_RAM_GB} GB)"
        )

        vnic_details = oci.core.models.CreateVnicDetails(
            subnet_id=res["subnet_id"],
            assign_public_ip=True,
            display_name=f"{inst_name}-vnic",
        )
        source_details = oci.core.models.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=res["image_id"],
            boot_volume_size_in_gbs=TARGET_BOOT_GB,
            boot_volume_vpus_per_gb=10,
        )
        launch_kwargs = {
            "compartment_id": tenancy_id,
            "availability_domain": ad_name,
            "display_name": inst_name,
            "shape": TARGET_SHAPE,
            "shape_config": oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=TARGET_OCPUS,
                memory_in_gbs=TARGET_RAM_GB,
            ),
            "create_vnic_details": vnic_details,
            "source_details": source_details,
            "metadata": {
                "ssh_authorized_keys": ssh_pub_key,
                "user_data": user_data_b64,
            },
        }
        if fd_name:
            launch_kwargs["fault_domain"] = fd_name

        hit_rate_limit = False
        try:
            resp = compute_client.launch_instance(oci.core.models.LaunchInstanceDetails(**launch_kwargs))
            instance = resp.data
            log(f"🎉 OCI chấp nhận LaunchInstance! Instance ID: {instance.id}")
            store.save_json(STATS_OBJECT, journey)

            # Chờ máy chuyển sang RUNNING để lấy IP Public (tối đa 3 phút)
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
            log(f"IP Public: {pub_ip} | IP Private: {priv_ip}")
            msg = build_victory_message(instance, pub_ip, priv_ip, region, journey, retry_interval)
            send_telegram(msg)

            output_github("terminal", "true")
            output_github("success", "true")
            return 0

        except oci.exceptions.ServiceError as se:
            msg_lower = (se.message or "").lower()
            if "out of host capacity" in msg_lower or "out of capacity" in msg_lower:
                journey["out_of_capacity"] += 1
                session_stats["capacity"] += 1
                log(f"Kết quả lần #{journey['attempts']}: [out_of_capacity] {se.code}: {se.message}")
            elif se.status == 429 or "too many requests" in msg_lower:
                journey["rate_limits"] += 1
                session_stats["rate_limit"] += 1
                hit_rate_limit = True
                log(f"Kết quả lần #{journey['attempts']}: [rate_limit 429] {se.message}")
            elif se.status in (408, 502, 503, 504):
                journey["timeouts"] += 1
                session_stats["timeouts"] += 1
                log(f"Kết quả lần #{journey['attempts']}: [timeout HTTP {se.status}] {se.message}")
            else:
                journey["other_errors"] += 1
                session_stats["other"] += 1
                log(f"Kết quả lần #{journey['attempts']}: [error {se.status}] {se.code}: {se.message}")
                if se.status in (400, 401, 403, 404) and any(
                    k in msg_lower for k in ("limit", "quota", "notauthorized", "authentication")
                ):
                    store.save_json(STATS_OBJECT, journey)
                    send_telegram(
                        f"⚠️ <b>Bot dừng do lỗi cấu hình/hạn mức OCI:</b>\n"
                        f"<code>{se.status} - {se.message}</code>"
                    )
                    output_github("terminal", "false")
                    output_github("success", "false")
                    return 2

        except oci.exceptions.RequestException as re_exc:
            journey["timeouts"] += 1
            session_stats["timeouts"] += 1
            log(f"Kết quả lần #{journey['attempts']}: [timeout] {re_exc}")

        except Exception as exc:
            err_str = str(exc).lower()
            if "timed out" in err_str or "timeout" in err_str:
                journey["timeouts"] += 1
                session_stats["timeouts"] += 1
                log(f"Kết quả lần #{journey['attempts']}: [timeout] {exc}")
            else:
                journey["other_errors"] += 1
                session_stats["other"] += 1
                log(f"Kết quả lần #{journey['attempts']}: [exception] {exc}")

        # Lưu tiến độ sau mỗi lần thử
        store.save_json(STATS_OBJECT, journey)

        wait_needed = rate_limit_backoff if hit_rate_limit else compute_jitter_wait(retry_interval)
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

    log(
        f"[KẾT THÚC PHIÊN] Phiên này: {session_stats['attempts']} lần "
        f"(Hết chỗ: {session_stats['capacity']}, Timeout: {session_stats['timeouts']}, 429: {session_stats['rate_limit']}). "
        f"Tích lũy: {journey['attempts']} lần."
    )
    if notify_summary:
        send_telegram(
            f"📊 <b>Kết thúc phiên săn ({session_minutes} phút)</b>\n"
            f"• Phiên này: <b>{session_stats['attempts']} lần</b> "
            f"(Hết chỗ: {session_stats['capacity']} | Timeout: {session_stats['timeouts']} | 429: {session_stats['rate_limit']})\n"
            f"• Tổng tích lũy: <b>{journey['attempts']} lần</b>\n"
            f"• Khung giờ: {WINDOW_LABELS.get(window_hours, window_hours)}"
        )
    output_github("terminal", "false")
    output_github("success", "false")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Oracle A1 Direct LaunchInstance Hunter (GitHub Actions + Telegram)")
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
            f"• Chế độ: <b>LaunchInstance trực tiếp (1s) + Cloud-init bảo mật</b>\n"
            f"• Vùng săn: <code>{args.region}</code>"
        )
        return 0 if ok else 1

    if args.mode == "status":
        config, compute_client, network_client, identity_client, os_client = get_oci_clients(region=args.region)
        user = identity_client.get_user(config["user"]).data
        log(f"User: {user.name} ({user.lifecycle_state})")
        existing = check_existing_a1(config["tenancy"], compute_client)
        log(f"Số máy A1 đang chạy: {len(existing)}")
        res = discover_resources(config["tenancy"], identity_client, compute_client, network_client)
        log(f"Auto-discover OK: image={res['image_name']}, subnet={res['subnet_name']}, targets={len(res['ad_fd_pairs'])}")
        store = ObjectStore(os_client, config["tenancy"])
        log(f"Journey stats: {store.load_json(STATS_OBJECT, {})}")
        return 0

    return run_session(
        region=args.region,
        session_minutes=args.session_minutes,
        override_interval=args.retry_interval if args.retry_interval > 0 else None,
        enforce_window=args.enforce_window,
    )


if __name__ == "__main__":
    sys.exit(main() or 0)
