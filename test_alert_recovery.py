"""Regression tests run without external services or application credentials."""
import ast
import re
import sys
import time
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import order_summary_v1 as parser
from reliable_orders import ReliableOrders
from sheets_runtime import SheetsBusy


def functions(names, namespace):
    tree = ast.parse((ROOT / "lineborblack_cloud.py").read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<app functions>", "exec"), namespace)
    return namespace


class RecoveryTests(unittest.TestCase):
    def test_invalid_date_is_reviewed_before_reading_month_sheet(self):
        class Message:
            text = "送機\n出發日期：23/11\n乘車人數：2"
        capture = Mock(side_effect=AssertionError("must not access Sheets"))
        ns = functions({"_resolve_order_sheet_date", "_plan_reliable_order"}, {
            "datetime": datetime, "ZoneInfo": lambda _: timezone(timedelta(hours=8)), "re": re,
            "resolve_service_date": parser.resolve_service_date,
            "TextMessage": Message, "parse_fields": parser.parse_fields,
            "extract_date": parser.extract_date, "parse_line_command": lambda _: None,
            "capture_line_activity": capture, "_is_authorized_order_source": lambda _: True,
            "_order_event_time": lambda _: "2026-12-31T20:00:00+08:00",
        })
        result = ns["_plan_reliable_order"](SimpleNamespace(message=Message()))
        self.assertEqual(result["kind"], "review")
        self.assertIn("23/11", result["detail"])
        capture.assert_not_called()

    def test_valid_calendar_date_and_full_year(self):
        ns = functions({"_resolve_order_sheet_date"}, {
            "datetime": datetime, "ZoneInfo": lambda _: timezone(timedelta(hours=8)), "re": re,
            "resolve_service_date": parser.resolve_service_date,
        })
        resolve = ns["_resolve_order_sheet_date"]
        self.assertEqual(resolve("2026/12/5"), (2026, 12, 5))
        self.assertEqual(resolve("2028/2/29"), (2028, 2, 29))
        for value in ("23/11", "2/30", "2026/2/29", "12/0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                resolve(value)

    def test_alert_precedes_backlog_even_when_current_event_not_processed(self):
        calls = []
        inbox = SimpleNamespace(
            receive=lambda *a, **kw: (calls.append("receive") or ("new", True)),
            drain=lambda **kw: (calls.append("drain") or {}),
        )
        ns = functions({"handle_message"}, {
            "_admin_inbox_command": lambda *a: False,
            "_is_authorized_order_source": lambda *a: True,
            "_is_informational_command": lambda *a: False,
            "_reply_driver_alert": lambda *a: (calls.append("alert") or True),
            "reliable_orders": inbox,
        })
        ns["handle_message"](SimpleNamespace(message=SimpleNamespace(text="driver")))
        self.assertEqual(calls, ["receive", "alert", "drain"])

    def test_failed_receipt_does_not_skip_durable_capture(self):
        alert = Mock()
        inbox = SimpleNamespace(receive=Mock(side_effect=ConnectionError("offline")))
        ns = functions({"handle_message"}, {
            "_admin_inbox_command": lambda *a: False,
            "_is_authorized_order_source": lambda *a: True,
            "_is_informational_command": lambda *a: False,
            "_reply_driver_alert": alert, "reliable_orders": inbox,
        })
        with self.assertRaises(ConnectionError):
            ns["handle_message"](SimpleNamespace(message=SimpleNamespace(text="driver")))
        alert.assert_not_called()

    def test_cooldown_does_not_retry_same_event_on_every_webhook(self):
        inbox = ReliableOrders.__new__(ReliableOrders)
        inbox.retry_not_before = 0
        inbox.refresh_needed = False
        inbox.index = {"pending": {"row": 2, "status": "PENDING"}}
        inbox.bot = SimpleNamespace(_taipei_now_iso=lambda: "now",
                                    app=SimpleNamespace(logger=Mock()))
        inbox.process = Mock(side_effect=SheetsBusy(60))
        self.assertEqual(inbox.drain(), {})
        self.assertGreater(inbox.retry_not_before, time.monotonic())
        self.assertEqual(inbox.drain(), {})
        self.assertEqual(inbox.process.call_count, 1)

    def test_successful_alert_is_not_sent_twice_during_same_process(self):
        send = Mock()
        ns = functions({"_reply_driver_alert"}, {
            "_line_event_id": lambda _: "event",
            "_driver_alerted_events": set(),
            "load_driver_lists": Mock(),
            "check_name": lambda _: ("blacklist", {}, "name"),
            "check_plate": Mock(), "check_phone": Mock(), "check_account": Mock(),
            "reply_blacklist": send, "reply_special_note": Mock(),
            "app": SimpleNamespace(logger=Mock()),
        })
        self.assertTrue(ns["_reply_driver_alert"](None, "driver"))
        self.assertTrue(ns["_reply_driver_alert"](None, "driver"))
        self.assertEqual(send.call_count, 1)


if __name__ == "__main__":
    unittest.main()
