"""Offline regression tests for the 2027/01/01 receipt/summary hotfix."""
import json
import re
import time
import unittest
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote
from pathlib import Path

from reliable_orders import ReliableOrders, HEADERS
from sheets_runtime import SheetsBusy
import order_summary_v1 as parser
from test_alert_recovery import functions


class Event:
    def __init__(self, eid="evt1"):
        self.eid = eid

    def as_json_dict(self):
        return {"webhookEventId":self.eid, "timestamp":1798760000000,
                "source":{"groupId":"test"},"message":{"id":self.eid,"text":"test"},
                "replyToken":"private-token"}


class FakeBot:
    BOT_RECORD_SHEET_ID = "test"
    quote = staticmethod(quote)

    def __init__(self):
        self.rows = [HEADERS.copy()]
        self.app = SimpleNamespace(logger=Mock())
        self.appends = 0
        self.index_reads = 0
        self.reads = []
        self.response_style = "normal"
        self.fail_page = None
        self.fail_post = None
        self.gap = 0
        self.insert_without_commit = False

    def _taipei_now_iso(self):
        return "2027-01-01T03:00:00+08:00"

    def _line_event_id(self, event):
        return event.eid

    def _ensure_sheet_tab(self,*args):
        return [HEADERS]

    def _sheet_metadata(self,*args):
        return {"sheets":[{"properties":{"title":"訂單收件匣","sheetId":1,
                "gridProperties":{"rowCount":max(len(self.rows), 1000)}}}]}

    def _google_headers(self):
        return {}

    def _sheet_values(self,_,rng):
        self.reads.append(rng)
        m = re.search(r"!A(\d+):H(\d+)",rng)
        return self.rows[int(m[1])-1:int(m[2])] if m else []

    def _google_request(self,method,url,**kwargs):
        if method == "GET":
            self.index_reads += 1
            ranges=kwargs["params"]["ranges"]
            start=int(re.search(r"!A(\d+):",ranges[0])[1])
            if start == self.fail_page:
                self.fail_page=None
                raise SheetsBusy(2)
            end=int(re.search(r":A(\d+)$",ranges[0])[1])
            rows=self.rows[start-1:end]
            return SimpleNamespace(json=lambda:{"valueRanges":[
                {"values":[[r[0]] if r else [] for r in rows]},
                {"values":[[r[2]] if len(r)>2 else [] for r in rows]}]})
        self.appends += 1
        if self.fail_post == "busy":
            raise SheetsBusy(4)
        row=kwargs["json"]["values"][0]
        if not self.insert_without_commit:
            self.rows.extend([[]] * self.gap)
            self.rows.append(row)
        n=len(self.rows)
        if self.fail_post == "lost":
            raise ConnectionError("response lost")
        data={
            "normal":{"updates":{"updatedRange":f"'訂單收件匣'!A{n}:H{n}"}},
            "bare":{"updates":{"updatedRange":f"$A${n}:$H${n}"}},
            "nested":{"updates":{"updatedData":{"range":f"訂單收件匣!A{n}:H{n}"}}},
            "single":{"updates":{"updatedRange":f"訂單收件匣!A{n}"}},
            "table":{"tableRange":f"'訂單收件匣'!A1:H{n-1}","updates":{}},
            "missing":{},
            "shifted":{"updates":{"updatedRange":f"訂單收件匣!B{n}:I{n}"}},
        }[self.response_style]
        return SimpleNamespace(json=lambda:data)


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.bot=FakeBot()
        self.inbox=ReliableOrders(self.bot,"訂單收件匣")

    def test_normal_and_bare_and_nested_ranges(self):
        for i, style in enumerate(("normal","bare","nested")):
            self.bot.response_style=style
            eid=f"event{i}"
            self.assertEqual(self.inbox.receive(Event(eid)),(eid,True))
            self.assertEqual(self.inbox.index[eid]["row"],i+2)
        self.assertEqual(self.bot.index_reads,1)
        self.assertEqual(self.bot.reads,[])

    def test_missing_range_verified_by_id_without_full_scan(self):
        self.bot.response_style="missing"
        self.assertEqual(self.inbox.receive(Event()),("evt1",True))
        self.assertEqual(self.bot.index_reads,1)
        self.assertEqual(self.bot.reads,["'訂單收件匣'!A2:H2"])
        self.assertEqual(self.inbox.receive(Event()),("evt1",False))
        self.assertEqual(self.bot.appends,1)

    def test_table_and_single_cell_range_use_readback(self):
        for i, style in enumerate(("table","single")):
            self.bot.response_style=style
            self.inbox.receive(Event(f"e{i}"))
        self.assertEqual(self.bot.index_reads,1)
        self.assertEqual(len(self.bot.reads),2)

    def test_missing_range_with_gap_recovers_via_index(self):
        self.bot.response_style="missing"
        self.bot.gap=20
        self.inbox.receive(Event())
        self.assertEqual(self.inbox.index["evt1"]["row"],22)
        self.assertEqual(self.bot.index_reads,2)
        self.assertEqual(self.bot.appends,1)

    def test_missing_range_without_receipt_cannot_ack(self):
        self.bot.response_style="missing"
        self.bot.insert_without_commit=True
        with self.assertRaises(RuntimeError):
            self.inbox.receive(Event())
        self.assertTrue(self.inbox.refresh_needed)
        self.assertEqual(self.inbox.report()["uncertain_receipts"],1)
        self.assertNotIn("evt1",self.inbox.index)

    def test_transport_loss_reconciles_before_reappend(self):
        self.bot.fail_post="lost"
        with self.assertRaises(ConnectionError):
            self.inbox.receive(Event())
        self.assertTrue(self.inbox.refresh_needed)
        self.bot.fail_post=None
        self.assertEqual(self.inbox.receive(Event()),("evt1",False))
        self.assertEqual(self.bot.appends,1)
        self.assertEqual(self.inbox.report()["uncertain_receipts"],0)

    def test_local_quota_does_not_force_full_scan(self):
        self.bot.fail_post="busy"
        with self.assertRaises(SheetsBusy):
            self.inbox.receive(Event())
        self.assertFalse(self.inbox.refresh_needed)
        self.assertEqual(self.inbox.report()["uncertain_receipts"],1)
        self.bot.fail_post=None
        self.inbox.receive(Event())
        self.assertEqual(self.bot.index_reads,1)
        self.assertEqual(self.inbox.report()["uncertain_receipts"],0)

    def test_resume_partial_index_scan(self):
        self.bot.rows += [[]] * 5500
        self.bot.fail_page=5002
        with self.assertRaises(SheetsBusy):
            self.inbox.refresh()
        self.assertTrue(self.inbox.refresh_needed)
        self.assertEqual(self.inbox._refresh_progress["next_row"],5002)
        start_reads=self.bot.index_reads
        self.inbox.refresh()
        self.assertEqual(self.bot.index_reads,start_reads+1)
        self.assertFalse(self.inbox.refresh_needed)

    def test_shifted_range_requires_verification(self):
        self.bot.response_style="shifted"
        self.bot.insert_without_commit=True
        with self.assertRaises(RuntimeError):
            self.inbox.receive(Event())
        self.assertEqual(self.inbox.report()["uncertain_receipts"],1)


class ChecklistTests(unittest.TestCase):
    def test_summary_group_bypasses_inbox_even_when_writes_fail(self):
        business=Mock()
        inbox=SimpleNamespace(receive=Mock(side_effect=SheetsBusy(10)),drain=Mock())
        ns=functions({"handle_message"},{
            "_admin_inbox_command":lambda *_:False,
            "_is_informational_command":lambda text: text.startswith("簡表"),
            "_is_authorized_order_source":lambda _:True,
            "_handle_message_business":business,
            "reliable_orders":inbox,
            "_reliable_skip_capture":False,
        })
        event=SimpleNamespace(message=SimpleNamespace(text="簡表 1/1 9353"))
        ns["handle_message"](event)
        business.assert_called_once_with(event)
        inbox.receive.assert_not_called()
        inbox.drain.assert_not_called()

    def make_summary_ns(self,pending=0,uncertain=0,refresh=False,dirty=False):
        reply,push=Mock(),Mock()
        inbox=SimpleNamespace(
            report=lambda:{"pending":pending,"counts":{"REVIEW":0},
                           "uncertain_receipts":uncertain,"index_refresh_pending":refresh},
            dirty=dirty,reload_after_failed_commit=Mock(),drain=Mock())
        load=Mock(return_value=[])
        ns=functions({"handle_order_v1_command","_refresh_order_state_from_sheet"},{
            "re":re, "time":time, "app":SimpleNamespace(logger=Mock()),
            "_strip_summary_password":lambda text:text.rsplit(" ",1)[0],
            "_summary_password_ok":lambda text:text.endswith(" 9353"),
            "parse_line_command":parser.parse_line_command,
            "reliable_orders":inbox,
            "line_bot_api":SimpleNamespace(reply_message=reply,push_message=push),
            "TextSendMessage":lambda text:SimpleNamespace(text=text),
            "_line_source_target_id":lambda _:"group",
            "_record_bot_usage":Mock(),
            "_resolve_order_sheet_date":lambda _: (2027,1,1),
            "load_orders_for_date":load,
            "generate_daily_summary":parser.generate_daily_summary,
            "generate_unassigned_summary":parser.generate_unassigned_summary,
            "order_event_store":None,"line_order_store":SimpleNamespace(records={}),
            "ORDER_SHOW_UNASSIGNED":False, "extract_date":parser.extract_date,
            "_split_line_text":lambda text,**kwargs:[text],
            "SheetsBusy":SheetsBusy,
        })
        return ns,inbox,reply,push,load

    def test_clean_summary_reads_only_month_no_backlog_drain(self):
        ns,inbox,reply,push,load=self.make_summary_ns()
        ns["handle_order_v1_command"](SimpleNamespace(reply_token="token"),"簡表 1/1 9353")
        load.assert_called_once_with("2027/01/01")
        inbox.drain.assert_not_called()
        inbox.reload_after_failed_commit.assert_not_called()
        self.assertIn("2027/01/01",push.call_args.args[1][0].text)

    def test_normal_summary_refuses_incomplete_receipt_index(self):
        for kwargs in ({"pending":2},{"uncertain":1},{"refresh":True}):
            ns,inbox,reply,push,load=self.make_summary_ns(**kwargs)
            ns["handle_order_v1_command"](SimpleNamespace(reply_token="token"),"未派 1/1 9353")
            self.assertIn("暫不產生簡表",reply.call_args.args[1].text)
            self.assertIn("暫用",reply.call_args.args[1].text)
            load.assert_not_called()
            push.assert_not_called()

    def test_preview_is_explicitly_incomplete_even_if_dirty_state(self):
        ns,inbox,reply,push,load=self.make_summary_ns(pending=3,uncertain=1,refresh=True,dirty=True)
        ns["handle_order_v1_command"](SimpleNamespace(reply_token="token"),"未派 1/1 暫用 9353")
        inbox.reload_after_failed_commit.assert_called_once()
        result=push.call_args.args[1][0].text
        self.assertIn("暫用檢表｜非完整",result)
        self.assertIn("待重試 3 筆",result)
        self.assertIn("2027/01/01 未派簡表",result)
        self.assertIn("不可當作完整派單清單",result)

    def test_preview_does_not_show_uncommitted_state_on_failed_reload(self):
        ns,inbox,reply,push,load=self.make_summary_ns(pending=1,dirty=True)
        inbox.reload_after_failed_commit.side_effect=SheetsBusy(10)
        ns["handle_order_v1_command"](SimpleNamespace(reply_token="token"),"簡表 1/1 暫用 9353")
        load.assert_not_called()
        self.assertIn("限流",push.call_args.args[1].text)

    def test_wrong_password_cannot_get_preview(self):
        ns,inbox,reply,push,load=self.make_summary_ns(pending=1)
        ns["handle_order_v1_command"](SimpleNamespace(reply_token="token"),"簡表 1/1 暫用 0000")
        self.assertIn("密碼錯誤",reply.call_args.args[1].text)
        load.assert_not_called()
        push.assert_not_called()


if __name__=="__main__":
    unittest.main()
