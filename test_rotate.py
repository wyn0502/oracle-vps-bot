"""Offline checks for the Northflank worker. Run with python -m unittest test_rotate."""
import logging
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import rotate


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = rotate.bot.BotConfig(
            oci_config_file="", oci_profile="DEFAULT", compartment_id="test",
            availability_domain="AUTO", subnet_id="test", image_id="test",
            ssh_public_key="", display_name="example", shape="VM.Standard.A1.Flex",
            ocpus=2, memory_in_gbs=12, boot_volume_size_in_gbs=200,
            retry_interval_seconds=90, retry_jitter_seconds=0,
            telegram_bot_token="dummy", telegram_chat_id="test", discord_webhook_url="",
        )
        self.compute = Mock()
        self.compute.list_instances.return_value.data = []
        self.success = SimpleNamespace(data=SimpleNamespace(id="vm"))
        for stub in (
            patch.object(rotate.bot, "get_public_ip", return_value=None),
            patch.object(rotate.bot, "build_launch_details", return_value=object()),
            patch.object(rotate.oci.retry, "NoneRetryStrategy", return_value=None),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        sender = patch.object(rotate.requests, "post")
        self.post = sender.start()
        self.addCleanup(sender.stop)
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = {"ok": True}

    def test_vietnam_date_rollover(self):
        record = logging.makeLogRecord({
            "created": datetime(2026, 12, 19, 17, 1, 2, tzinfo=timezone.utc).timestamp()
        })
        self.assertEqual(rotate.VietnamFormatter().formatTime(record), "20/12/2026 00:01:02 UTC+7")

    def test_attempts_span_profiles(self):
        class ServiceError(Exception):
            status = 500
            code = "InternalError"
            message = "Out of host capacity"

        self.compute.launch_instance.side_effect = [ServiceError(), ServiceError(), self.success]
        waits = []
        with patch.object(rotate.oci.exceptions, "ServiceError", ServiceError), \
                patch.dict("os.environ", TELEGRAM_CAPACITY_INTERVAL_SECONDS="0"), \
                self.assertLogs(rotate.log, "INFO") as logs:
            rotate.run(self.cfg, self.compute, None, ["AD-1"], True, waits.append)
        self.assertEqual(waits, [90, 90])
        messages = [call.kwargs["json"]["text"] for call in self.post.call_args_list]
        self.assertEqual(len(messages), 3)
        for i, cpu in enumerate([2, 4, 2], 1):
            tag = f"Lần thử #{i} • example • AD-1 • {cpu} OCPU"
            self.assertIn("UTC+7\n" + tag, messages[i - 1])
            self.assertTrue(any(tag in line for line in logs.output))
        self.assertIn("Hết chỗ", messages[0])
        self.assertIn("Oracle đã nhận", messages[-1])

    def test_telegram_failure_after_launch_does_not_retry_or_expose_token(self):
        self.compute.launch_instance.return_value = self.success
        self.post.side_effect = TimeoutError("dummy")
        with self.assertLogs(rotate.log, "WARNING") as logs:
            rotate.run(self.cfg, self.compute, None, ["AD-1"], False, self.fail)
        self.compute.launch_instance.assert_called_once()
        self.assertNotIn("dummy", str(logs.output))


if __name__ == "__main__":
    unittest.main()
