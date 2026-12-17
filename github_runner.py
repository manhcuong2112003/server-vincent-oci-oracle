#!/usr/bin/env python3
"""
Optimized Oracle A1 Hunter for GitHub Actions with Telegram Notifications.
- Uses native OCI Python SDK (fast, resilient, no subprocess).
- Session-based hunting: retries safely during a session (default 15 minutes, 120s interval).
- Backs off smoothly on HTTP 429 (TooManyRequests).
- Sends rich Telegram reports via TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID secrets.
- Automatically captures public IP upon success and signals GitHub Actions to disable the workflow.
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
VN_TZ = dt.timezone(dt.timedelta(hours=7))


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


def send_telegram(text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        log("Chưa cấu hình TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID; bỏ qua gửi Telegram.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            if res.get("ok"):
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
    rm_client = oci.resource_manager.ResourceManagerClient(config)
    compute_client = oci.core.ComputeClient(config)
    network_client = oci.core.VirtualNetworkClient(config)
    identity_client = oci.identity.IdentityClient(config)
    return config, rm_client, compute_client, network_client, identity_client


def check_existing_a1(config, compute_client):
    """Kiểm tra xem tài khoản đã có máy A1 nào đang chạy chưa."""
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


def run_session(stack_id: str, region: str, session_minutes: int, retry_interval: int, notify_summary: bool = False):
    started_at = now_vn()
    log("=" * 65)
    log("   ORACLE CLOUD A1 ALWAYS FREE HUNTER - GITHUB ACTIONS + TELE")
    log("=" * 65)
    log(f" - Stack ID: {stack_id}")
    log(f" - Region: {region}")
    log(f" - Thời gian phiên săn: {session_minutes} phút")
    log(f" - Giãn cách thử lại: {retry_interval} giây/lần")
    log("=" * 65)

    config, rm_client, compute_client, network_client, _ = get_oci_clients(region=region)
    tenancy_id = config["tenancy"]

    # 1. Kiểm tra xem đã có máy A1 tạo từ trước chưa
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
        if elapsed >= session_timeout:
            log(f"\n[HẾT GIỜ PHIÊN] Đã chạy xong {session_minutes} phút ({stats['attempts']} lần thử) mà chưa có chỗ.")
            if notify_summary:
                send_telegram(
                    f"📊 <b>Kết thúc phiên săn GitHub Actions ({session_minutes} phút)</b>\n"
                    f"• Vùng: <code>{region}</code>\n"
                    f"• Số lần thử: {stats['attempts']} "
                    f"(Hết chỗ: {stats['capacity']} | 429: {stats['rate_limit']} | Khác: {stats['other']})\n"
                    f"• Trạng thái: Chưa có máy, sẽ tự chạy tiếp ở lịch sau."
                )
            output_github("terminal", "false")
            output_github("success", "false")
            return 0

        # Kiểm tra nếu đang có job khác chạy dở trên Stack
        try:
            recent_jobs = rm_client.list_jobs(compartment_id=tenancy_id, stack_id=stack_id).data
            active_jobs = [j for j in recent_jobs if j.lifecycle_state in ["ACCEPTED", "IN_PROGRESS"]]
            if active_jobs:
                running_job = active_jobs[0]
                log(f"⏳ Có Job {running_job.display_name} đang chạy, đợi 15s...")
                time.sleep(15)
                continue
        except Exception as e:
            log(f"Cảnh báo kiểm tra job cũ: {e}")

        stats["attempts"] += 1
        job_name = f"a1-hunt-{now_vn().strftime('%Y%m%d-%H%M%S')}"
        log(f"\n[Lần thử #{stats['attempts']} | Phút {int(elapsed // 60)}/{session_minutes}] Gửi lệnh Apply vào Stack...")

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
                        log(f" - IP Public: {pub_ip}")
                        log(f" - IP Private: {priv_ip}")
                        msg = build_victory_message(inst, pub_ip, priv_ip, region, total_applies, stats, started_at)
                        send_telegram(msg)
                    else:
                        send_telegram(
                            f"🚀 <b>ĐÃ SĂN ĐƯỢC VPS ORACLE ARM A1!</b>\n"
                            f"Apply Job <code>{job_name}</code> đã SUCCEEDED tại {region}.\n"
                            f"Hãy mở Oracle Cloud Console để xem IP Public."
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
                        log("⚠️ Oracle cảnh báo tần suất (429). Tự động nghỉ 180s...")
                        time.sleep(180)
                    else:
                        stats["other"] += 1
                        log(f"⚠️ Job kết thúc với trạng thái: {state}")
                    break

        except oci.exceptions.ServiceError as se:
            if se.status == 429 or "Too many requests" in (se.message or ""):
                stats["rate_limit"] += 1
                log("⚠️ Bị Rate Limit (HTTP 429). Tự động nghỉ 180s...")
                time.sleep(180)
            else:
                stats["other"] += 1
                log(f"Lỗi OCI Service ({se.status}): {se.message}")
        except Exception as ex:
            stats["other"] += 1
            log(f"Lỗi ngoại lệ: {ex}")

        # Không ngủ quá thời gian còn lại của phiên
        remaining = session_timeout - (time.time() - session_start)
        if remaining <= 15:
            continue
        sleep_sec = min(retry_interval, int(remaining))
        log(f"Chờ {sleep_sec}s trước lượt tiếp theo...")
        try:
            time.sleep(sleep_sec)
        except KeyboardInterrupt:
            log("Người dùng bấm dừng.")
            output_github("terminal", "false")
            return 0


def main():
    parser = argparse.ArgumentParser(description="Oracle A1 Capacity Hunter (GitHub Actions + Telegram)")
    parser.add_argument(
        "mode",
        nargs="?",
        default="tick",
        choices=["tick", "setup", "status", "test_telegram"],
        help="Mode: tick (săn), status (kiểm tra), setup (kiểm tra kết nối), test_telegram (gửi tin nhắn thử)",
    )
    parser.add_argument("--stack-id", default=STACK_ID, help="Stack OCID")
    parser.add_argument("--region", default=REGION, help="OCI Region")
    parser.add_argument("--session-minutes", type=int, default=15, help="Thời gian mỗi phiên săn (phút)")
    parser.add_argument("--retry-interval", type=int, default=120, help="Khoảng cách giữa các lần thử (giây)")
    parser.add_argument("--notify-summary", action="store_true", help="Gửi báo cáo Telegram cuối phiên kể cả khi chưa trúng")
    parser.add_argument("--window-hours", default="", help="Khung giờ VN (GMT+7) cho phép chạy tự động, VD: 0-7")
    parser.add_argument("--min-interval-seconds", type=int, default=0, help="Dành cho tương thích cũ")

    args = parser.parse_args()

    if args.mode == "tick" and args.window_hours:
        try:
            start_h, end_h = [int(x) for x in args.window_hours.split("-", 1)]
            cur_h = now_vn().hour
            in_window = (start_h <= cur_h < end_h) if start_h < end_h else (cur_h >= start_h or cur_h < end_h)
            if not in_window:
                log(f"Ngoài khung giờ săn ({args.window_hours}h VN; hiện tại {now_vn().strftime('%H:%M')} GMT+7). Bỏ qua phiên này.")
                output_github("terminal", "false")
                output_github("success", "false")
                return 0
        except ValueError:
            log(f"Bỏ qua --window-hours không hợp lệ: {args.window_hours}")

    if args.mode == "test_telegram":
        ok = send_telegram(
            f"✅ <b>Kết nối GitHub Actions ➜ Telegram thành công!</b>\n"
            f"• Thời gian: {now_vn().strftime('%H:%M:%S ngày %d/%m/%Y')} (GMT+7)\n"
            f"• Vùng săn: <code>{args.region}</code>\n"
            f"• Khi nào săn được VPS ARM (2 OCPU / 12 GB), bot sẽ báo ngay vào đây 🚀"
        )
        return 0 if ok else 1

    if args.mode == "status":
        config, _, compute_client, _, identity_client = get_oci_clients(region=args.region)
        user = identity_client.get_user(config["user"]).data
        log(f"User: {user.name} ({user.lifecycle_state})")
        existing = check_existing_a1(config, compute_client)
        log(f"Số máy A1 đang chạy: {len(existing)}")
        for i in existing:
            log(f" - {i.display_name}: {i.lifecycle_state}")
        return 0

    if args.mode == "setup":
        config, rm_client, _, _, identity_client = get_oci_clients(region=args.region)
        user = identity_client.get_user(config["user"]).data
        stack = rm_client.get_stack(args.stack_id).data
        log(f"Kết nối thành công! User: {user.name}, Stack: {stack.display_name} ({stack.lifecycle_state})")
        return 0

    return run_session(
        stack_id=args.stack_id,
        region=args.region,
        session_minutes=args.session_minutes,
        retry_interval=args.retry_interval,
        notify_summary=args.notify_summary,
    )


if __name__ == "__main__":
    sys.exit(main() or 0)
