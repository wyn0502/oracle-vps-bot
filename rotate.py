"""Northflank worker for wyn0502/oracle-vps-bot. Put beside bot.py.
python -u rotate.py --check   validates inputs only
python -u rotate.py           runs until the first accepted launch
ALLOW_PAID_4_24=true enables a potentially billable profile.
Use one replica. Stop the service after success. No billing checks are implied.
"""
import argparse
import os
import random
import threading
import time
import uuid
from dataclasses import replace

import oci
import bot

log = bot.logger


def run(cfg, compute, network, ads, paid, sleep=time.sleep):
    # Keep the same retry token and payload after an ambiguous network error.
    small = (2, 12)
    large = (4, 24)
    size = small
    index = 0
    token = uuid.uuid4().hex
    while True:
        active = replace(cfg, ocpus=size[0], memory_in_gbs=size[1])
        ad = ads[index]
        pause = cfg.retry_interval_seconds + random.randint(0, cfg.retry_jitter_seconds)
        try:
            existing = bot.find_existing_instance(compute, cfg)
            if existing:
                log.info("Đã có máy %s (%s). Dừng gửi yêu cầu.", cfg.display_name, existing.lifecycle_state)
                return
            log.info("Thử %s • %s OCPU • %s GB RAM • %s GB ổ đĩa", ad, *size, cfg.boot_volume_size_in_gbs)
            details = bot.build_launch_details(active, ad)
            instance = compute.launch_instance(
                details, opc_retry_token=token, retry_strategy=oci.retry.NoneRetryStrategy()
            ).data
        except oci.exceptions.ServiceError as exc:
            code = (exc.code or "").lower()
            if code in ("limitexceeded", "quotaexceeded") and size == large:
                log.warning("Oracle từ chối hạn mức 4/24. Chỉ thử 2/12 đến khi khởi động lại.")
                paid = False
                size = small
                token = uuid.uuid4().hex
            elif exc.status == 429 or code == "toomanyrequests":
                if exc.status == 429:
                    pause += 60
                    log.warning("Oracle giới hạn tốc độ (429). Cộng 60 giây cho lượt này.")
                else:
                    log.warning("Oracle giới hạn tốc độ. Giữ nguyên cấu hình.")
            elif exc.status >= 500 and "capacity" in (exc.message or "").lower():
                log.info("Hết chỗ tại %s.", ad)
                if paid and size == small:
                    size = large
                else:
                    size = small
                    index = (index + 1) % len(ads)
                token = uuid.uuid4().hex
            elif exc.status >= 500 or exc.status == 408:
                log.warning("OCI HTTP %s. Thử lại cùng mã yêu cầu.", exc.status)
            else:
                raise
        except (oci.exceptions.RequestException, ConnectionError, TimeoutError) as exc:
            log.warning("Lỗi mạng %s. Giữ nguyên mã yêu cầu.", type(exc).__name__)
        else:
            # An accepted launch must never be retried because IP lookup failed.
            log.info("Oracle đã nhận yêu cầu tạo %s. Ngừng thử.", instance.id)
            try:
                ip = bot.get_public_ip(compute, network, cfg.compartment_id, instance.id)
            except Exception:
                ip = None
            msg = (f"Oracle đã nhận tạo {cfg.display_name} tại {ad}. "
                   f"{size[0]} OCPU / {size[1]} GB RAM / {cfg.boot_volume_size_in_gbs} GB. "
                   f"IP: {ip or 'xem trong OCI Console'}. Hãy dừng service Northflank.")
            log.info(msg)
            bot.notify(active, msg)
            return
        log.info("Chờ %s giây.", pause)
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
    run(cfg, compute, network, ads, paid)


if __name__ == "__main__":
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
