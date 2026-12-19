"""Northflank worker for wyn0502/oracle-vps-bot. Put beside bot.py.
python -u rotate.py --check   validates inputs only
python -u rotate.py           runs until the first accepted launch
ALLOW_PAID_4_24=true enables a potentially billable profile.
Use one replica. Stop the service after success. No billing checks are implied.
"""
import argparse
import logging
import os
import random
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import oci
import requests
import bot

log = bot.logger
VN = timezone(timedelta(hours=7), "UTC+7")
TIME_FORMAT = "%d/%m/%Y %H:%M:%S UTC+7"


class VietnamFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, VN).strftime(TIME_FORMAT)


def configure_logging():
    formatter = VietnamFormatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in log.handlers:
        handler.setFormatter(formatter)


def telegram(cfg, message):
    """Never log URLs, exception bodies, chat identifiers or bot tokens."""
    if not cfg.telegram_bot_token or not cfg.telegram_chat_id:
        log.warning("Telegram chưa cấu hình đủ TELEGRAM_BOT_TOKEN và TELEGRAM_CHAT_ID.")
        return False
    text = f"{datetime.now(VN).strftime(TIME_FORMAT)}\n{message}"
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage",
            json={"chat_id": cfg.telegram_chat_id, "text": text},
            timeout=(4, 8), allow_redirects=False,
        )
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code == 200 and body.get("ok") is True:
            log.info("Telegram đã nhận tin nhắn.")
            return True
        code = body.get("error_code") or response.status_code
        hints = {
            400: "Kiểm tra Chat ID, nhóm đích và tư cách thành viên của bot.",
            401: "Kiểm tra token bot.",
            403: "Kiểm tra quyền gửi tin và việc bot bị chặn hoặc bị xóa khỏi nhóm.",
            404: "Kiểm tra token bot.",
            429: "Telegram giới hạn tốc độ gửi.",
        }
        log.warning("Telegram lỗi %s. %s", code, hints.get(code, "Kiểm tra kết nối và cấu hình Telegram."))
    except Exception as exc:
        log.warning("Không gửi được Telegram (%s).", type(exc).__name__)
    return False


def run(cfg, compute, network, ads, paid, sleep=time.sleep):
    """Count actual launch calls in this worker session, across all profiles."""
    small, large = (2, 12), (4, 24)
    size = small
    index = 0
    attempt = 0
    token = uuid.uuid4().hex
    interval_text = os.getenv("TELEGRAM_CAPACITY_INTERVAL_SECONDS", "1800").strip()
    interval = int(interval_text) if interval_text.isdecimal() and len(interval_text) <= 8 else 1800
    last_alert = {}

    while True:
        active = replace(cfg, ocpus=size[0], memory_in_gbs=size[1])
        ad = ads[index]
        pause = cfg.retry_interval_seconds + random.randint(0, cfg.retry_jitter_seconds)
        label = f"Kiểm tra máy trước lần thử #{attempt + 1}"
        try:
            existing = bot.find_existing_instance(compute, cfg)
            if existing:
                msg = (f"Đã có máy {cfg.display_name} ({existing.lifecycle_state}). "
                       f"Ngừng gửi yêu cầu. Số lần thử trong phiên: {attempt}.")
                log.info(msg)
                telegram(cfg, msg)
                return

            details = bot.build_launch_details(active, ad)
            attempt += 1
            label = (f"Lần thử #{attempt} • {cfg.display_name} • {ad} • "
                     f"{size[0]} OCPU / {size[1]} GB RAM / {cfg.boot_volume_size_in_gbs} GB ổ đĩa")
            log.info("%s • Đang gửi yêu cầu.", label)
            instance = compute.launch_instance(
                details, opc_retry_token=token, retry_strategy=oci.retry.NoneRetryStrategy()
            ).data
        except oci.exceptions.ServiceError as exc:
            code = (exc.code or "").lower()
            if code in ("limitexceeded", "quotaexceeded") and size == large:
                paid = False
                size = small
                token = uuid.uuid4().hex
                msg = (f"{label}\nOracle từ chối hạn mức 4/24. "
                       f"Chỉ thử 2/12 đến khi khởi động lại. Chờ {pause} giây.")
                log.warning(msg.replace("\n", " • "))
                telegram(cfg, msg)
            elif exc.status == 429 or code == "toomanyrequests":
                if exc.status == 429:
                    pause += 60
                log.warning("%s • Oracle giới hạn tốc độ (%s). Chờ %s giây.", label, exc.status, pause)
            elif exc.status >= 500 and "capacity" in (exc.message or "").lower():
                previous = size
                if paid and size == small:
                    size = large
                else:
                    size = small
                    index = (index + 1) % len(ads)
                token = uuid.uuid4().hex
                result = (f"Hết chỗ. Chờ {pause} giây rồi thử "
                          f"{size[0]} OCPU / {size[1]} GB RAM.")
                log.info("%s • %s", label, result)
                now = time.monotonic()
                if previous not in last_alert or now - last_alert[previous] >= interval:
                    if telegram(cfg, f"{label}\n{result}"):
                        last_alert[previous] = now
            elif exc.status >= 500 or exc.status == 408:
                log.warning("%s • OCI HTTP %s. Chờ %s giây.", label, exc.status, pause)
            else:
                telegram(cfg, f"{label}\nLỗi OCI {exc.status} {exc.code}. Bot ngừng thử.")
                log.error("%s • Lỗi OCI %s %s.", label, exc.status, exc.code)
                raise
        except (oci.exceptions.RequestException, ConnectionError, TimeoutError) as exc:
            # Keep the same retry token and payload if the outcome is uncertain.
            log.warning("%s • Lỗi mạng %s. Chờ %s giây.", label, type(exc).__name__, pause)
        else:
            # Never retry an accepted launch if IP lookup or a notification fails.
            log.info("%s • Oracle đã nhận yêu cầu tạo máy %s. Ngừng thử.", label, instance.id)
            try:
                ip = bot.get_public_ip(compute, network, cfg.compartment_id, instance.id)
            except Exception:
                ip = None
            msg = (f"{label}\nOracle đã nhận yêu cầu tạo máy. Bot đã ngừng thử.\n"
                   f"IP: {ip or 'xem trong OCI Console'}. Hãy dừng service Northflank.")
            log.info("Lần thử #%s • IP: %s", attempt, ip or "xem trong OCI Console")
            telegram(active, msg)
            if active.discord_webhook_url:
                bot.notify(replace(active, telegram_bot_token="", telegram_chat_id=""), msg)
            return
        sleep(pause)


def main(check):
    cfg = bot.load_config()
    if cfg.shape != "VM.Standard.A1.Flex" or (cfg.ocpus, cfg.memory_in_gbs) != (2, 12):
        raise ValueError("Đặt SHAPE=VM.Standard.A1.Flex, OCPUS=2 và MEMORY_IN_GBS=12.")
    if not 50 <= cfg.boot_volume_size_in_gbs <= 200:
        raise ValueError("Đặt ổ đĩa trong khoảng 50–200 GB và kiểm tra dung lượng còn miễn phí.")
    if not cfg.ssh_public_key.startswith(("ssh-rsa ", "ssh-ed25519 ")) or "\n" in cfg.ssh_public_key:
        raise ValueError("SSH_PUBLIC_KEY phải là một dòng khóa công khai OpenSSH.")
    if not cfg.display_name:
        raise ValueError("Thiếu DISPLAY_NAME.")
    paid = os.getenv("ALLOW_PAID_4_24", "false").strip().lower() == "true"
    if paid:
        log.warning("Đã bật luân phiên 2/12 và 4/24. Máy 4/24 có thể phát sinh phí.")
    else:
        log.info("Chỉ thử 2 OCPU / 12 GB RAM.")
    auth = oci.config.from_file(cfg.oci_config_file, cfg.oci_profile)
    oci.config.validate_config(auth)
    identity = oci.identity.IdentityClient(auth)
    compute = oci.core.ComputeClient(auth)
    network = oci.core.VirtualNetworkClient(auth)
    subnet = network.get_subnet(cfg.subnet_id).data
    if subnet.prohibit_public_ip_on_vnic or getattr(subnet, "prohibit_internet_ingress", False):
        raise ValueError("Bot yêu cầu subnet cho phép gán IP công khai.")
    ads = bot.get_availability_domains(identity, cfg)
    if subnet.availability_domain:
        ads = [ad for ad in ads if ad == subnet.availability_domain]
    if not ads:
        raise ValueError("Không có AD phù hợp với subnet.")
    image = compute.get_image(cfg.image_id).data
    if image.lifecycle_state != "AVAILABLE" or "aarch64" not in image.display_name.lower():
        raise ValueError("Chọn ảnh Ubuntu aarch64 ở trạng thái AVAILABLE.")
    log.info("Vùng %s | Subnet %s | Image %s", auth["region"], subnet.display_name, image.display_name)
    if check:
        bot.run_check(auth, identity, compute, network, cfg)
        return
    mode = "luân phiên 2/12 và 4/24" if paid else "chỉ thử 2/12"
    telegram(cfg, f"{cfg.display_name} • Bot đã kết nối OCI tại {auth['region']}, {mode}.")
    run(cfg, compute, network, ads, paid)


def cli():
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        main(args.check)
    except oci.exceptions.ServiceError as exc:
        log.error("Lỗi OCI %s %s. %s", exc.status, exc.code, exc.message)
    except (ValueError, RuntimeError) as exc:
        log.error("%s", exc)
    except Exception as exc:
        log.error("Lỗi %s. Kiểm tra cấu hình OCI, quyền truy cập và kết nối.", type(exc).__name__)
    # A service restarts exited processes. Idle until the user stops/redeploys it.
    log.info("Đã ngừng gửi yêu cầu. Dừng service hoặc cập nhật cấu hình để khởi động lại.")
    threading.Event().wait()


if __name__ == "__main__":
    cli()
