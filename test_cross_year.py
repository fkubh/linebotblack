"""Offline, deterministic tests for the cross-year release (no real LINE/Sheets)."""
import ast
import json
import tempfile
import unittest
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import order_summary_v1 as p

HERE = Path(__file__).resolve().parent
CLOUD = ast.parse((HERE / "lineborblack_cloud.py").read_text(encoding="utf-8"))
DEC31 = "2026-12-31T23:00:00+08:00"
JAN01 = "2027-01-01T00:10:00+08:00"


def order_text(oid, day, trip="送機"):
    pickup, dropoff = ("台北市中山區", "桃園機場") if trip == "送機" else ("桃園機場", "台北市中山區")
    return (f"九座{trip}-ni\n{oid}\n出發日期：{day} 08:30\n乘車人數：4\n"
            f"航班編號：BR123【08:30】\n上車地點：{pickup}\n下車地點：{dropoff}")


def line(oid, day, timestamp):
    o = p.parse_line_order_text(order_text(oid, day))
    p.set_line_service_date(o, timestamp)
    return o


def cloud_symbols(names, extra=None):
    ns = {name: getattr(p, name) for name in (
        "resolve_service_date", "parse_rows", "merge_sheet_and_line_orders", "parse_line_order_text",
        "set_line_service_date", "restore_order_date", "orders_core_equal", "parse_fields",
        "detect_line_event_alias", "extract_driver_info", "Event", "extract_date")}
    ns.update({"json": json, "app": SimpleNamespace(logger=Mock()), "ORDER_SHEET_ID": "test",
               "ORDER_SHEET_TAB_TEMPLATE": "{year}/{month}月", "ORDER_SHEET_MAX_COL": "H"})
    ns.update(extra or {})
    nodes = [n for n in CLOUD.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(HERE / "lineborblack_cloud.py"), "exec"), ns)
    return ns


class DateTests(unittest.TestCase):
    def test_december_lookahead_and_recent_past(self):
        expected = {"12/30": "2026-12-30", "12/31":"2026-12-31",
                    "1/1":"2027-01-01", "1/2":"2027-01-02", "2/10":"2027-02-10",
                    "4/20":"2027-04-20", "12/1":"2026-12-01", "11/30":"2027-11-30"}
        for raw, want in expected.items():
            with self.subTest(raw=raw):
                self.assertEqual(p.resolve_service_date(raw, DEC31).isoformat(), want)

    def test_january_recent_previous_year(self):
        for raw, want in {"12/31":"2026-12-31", "12/2":"2026-12-02",
                          "12/1":"2027-12-01", "1/1":"2027-01-01", "1/2":"2027-01-02"}.items():
            self.assertEqual(p.resolve_service_date(raw, JAN01).isoformat(), want)

    def test_explicit_year_wins(self):
        for raw in ("2026/1/1","2026-01-01","2026/1/1 08:30"):
            self.assertEqual(p.resolve_service_date(raw, DEC31), date(2026,1,1))
        self.assertEqual(p.resolve_service_date("2028/2/29", DEC31), date(2028,2,29))

    def test_leap_day_next_year(self):
        self.assertEqual(p.resolve_service_date("2/29", "2027-12-31"), date(2028,2,29))

    def test_bad_dates(self):
        for raw in ("23/11", "2/30", "2026/2/29", "12/0", "2027/13/1", "", "2/29"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                p.resolve_service_date(raw, "2026-12-31")

    def test_taipei_timezone_and_future_year(self):
        self.assertEqual(p.local_reference_date("2026-12-31T16:01:00+00:00"), date(2027,1,1))
        self.assertEqual(p.resolve_service_date("1/1", "2028-12-31").isoformat(), "2029-01-01")

    def test_raw_text_kept(self):
        raw = order_text("NEW123456", "1/1")
        o = p.parse_line_order_text(raw)
        p.set_line_service_date(o, DEC31)
        self.assertEqual(o.raw_text, raw)
        self.assertEqual(o.date, "1/1")
        self.assertEqual(o.service_date, "2027-01-01")

    def test_explicit_line_date(self):
        o = line("NEW123456", "2026/1/1", DEC31)
        self.assertEqual(o.service_date,"2026-01-01")

    def test_repost_does_not_recalculate_year(self):
        old = line("OLD123456", "1/1", "2025-12-31")
        repost = p.parse_line_order_text(order_text("OLD123456", "1/1"))
        p.set_line_service_date(repost, DEC31, old)
        self.assertEqual(repost.service_date,"2026-01-01")
        self.assertEqual(repost.source_service_date,"2026-01-01")

    def test_correction_moves_across_year(self):
        old = line("NEW123456", "12/31", DEC31)
        new = p.parse_line_order_text(order_text("NEW123456","1/1"))
        p.set_line_service_date(new, DEC31, old)
        self.assertEqual(new.service_date,"2027-01-01")
        self.assertEqual(new.source_service_date,"2026-12-31")

    def test_timestamp_less_legacy_not_reinterpreted(self):
        o = p.parse_line_order_text(order_text("OLD123456","1/1"))
        p.restore_order_date(o,"")
        self.assertFalse(o.service_date)
        self.assertNotIn("OLD123456",p.generate_daily_summary([o],"2027/1/1"))

    def test_explicit_date_edit(self):
        o = line("NEW123456","12/31",DEC31)
        ev = p.Event(o.order_id,"edited",DEC31,note="日期=2027/1/1")
        self.assertEqual(p.effective_order(o,[ev]).service_date,"2027-01-01")
        ev.note="日期=1/1"
        self.assertEqual(p.effective_order(o,[ev]).service_date,"2027-01-01")

    def test_legacy_local_store_loads_once_and_preserves_year(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/"line.json"
            old = asdict(p.parse_line_order_text(order_text("OLD123456","1/1")))
            old.pop("service_date"); old.pop("source_service_date")
            path.write_text(json.dumps({"OLD123456":{"order":old,"updated_at":"2025-12-31T10:00:00+08:00"}}))
            store=p.LineOrderStore(path)
            self.assertEqual(store.get("OLD123456").order.service_date,"2026-01-01")
            store.upsert(p.parse_line_order_text(order_text("OLD123456","1/1")),DEC31)
            self.assertEqual(p.LineOrderStore(path).get("OLD123456").order.service_date,"2026-01-01")

    def test_sheet_parsing_with_year(self):
        rows=[[order_text("OLD123456","1/1"),"OLD123456"]]
        old,new=p.parse_rows(rows,2026)[0],p.parse_rows(rows,2027)[0]
        self.assertEqual(old.service_date,"2026-01-01")
        self.assertEqual(new.service_date,"2027-01-01")
        self.assertFalse(p.orders_core_equal(old,new))

    def test_explicit_sheet_year_and_leap_validation(self):
        rows=[[order_text("OLD123456","2026/1/1")]]
        self.assertEqual(p.parse_rows(rows,2027)[0].service_date,"2026-01-01")
        self.assertFalse(p.parse_rows([[order_text("OLD123456","2/29")]],2027)[0].service_date)


class IntegrationTests(unittest.TestCase):
    def make_store(self, orders):
        return SimpleNamespace(records={o.order_id:p.LineOrderRecord(o,DEC31) for o in orders})

    def test_load_sheet_year_and_full_summary_no_mixing(self):
        old=line("OLD123456","1/1","2025-12-31")
        new=line("NEW123456","1/1",DEC31)
        sheet_rows = {"'2026/1月'!A:H":[[order_text("SIX123456","1/1")]],
                      "'2027/1月'!A:H":[[order_text("SEV123456","1/1")]]}
        sheet=Mock(side_effect=lambda _, rng: sheet_rows[rng])
        ns=cloud_symbols({"_resolve_order_sheet_date","load_orders_for_date"}, {
            "_sheet_values":sheet,"line_order_store":self.make_store([old,new])})
        year,month,day=ns["_resolve_order_sheet_date"]("1/1", DEC31)
        target=f"{year}/{month}/{day}"
        orders=ns["load_orders_for_date"](target)
        sheet.assert_called_once_with("test","'2027/1月'!A:H")
        for generator in (p.generate_daily_summary,p.generate_unassigned_summary):
            result=generator(orders,target)
            self.assertTrue(result.startswith("2027/01/01"))
            self.assertIn("NEW123456",result)
            self.assertIn("SEV123456",result)
            self.assertNotIn("OLD123456",result)
            self.assertNotIn("SIX123456",result)
        old_orders=ns["load_orders_for_date"]("2026/1/1")
        old_result=p.generate_daily_summary(old_orders,"2026/1/1")
        self.assertIn("OLD123456",old_result)
        self.assertIn("SIX123456",old_result)
        self.assertNotIn("NEW123456",old_result)

    def test_unresolved_line_cannot_replace_dated_sheet(self):
        o=p.parse_line_order_text(order_text("OLD123456","1/1"))
        source=p.parse_rows([[order_text("OLD123456","1/1")]],2027)
        orders=p.merge_sheet_and_line_orders(source,self.make_store([o]))
        self.assertEqual(orders[0].service_date,"2027-01-01")
        self.assertEqual(len(orders),1)

    def test_old_line_same_id_not_overlaid_on_new_year(self):
        o=line("OLD123456","1/1","2025-12-31")
        source=p.parse_rows([[order_text("OLD123456","1/1")]],2027)
        orders=p.merge_sheet_and_line_orders(source,self.make_store([o]))
        self.assertEqual(orders[0].service_date,"2027-01-01")
        self.assertEqual(p.generate_daily_summary(orders,"2027/1/1").count("OLD123456"),1)

    def test_moved_order_does_not_remain_on_original_date(self):
        o=line("NEW123456","1/1",DEC31)
        o.source_service_date="2026-12-31"
        store=SimpleNamespace(records={o.order_id:p.LineOrderRecord(o,DEC31,"override")})
        original=p.parse_rows([[order_text("NEW123456","12/31")]],2026)
        merged=p.merge_sheet_and_line_orders(original,store)
        self.assertNotIn("NEW123456",p.generate_daily_summary(merged,"2026/12/31"))
        self.assertIn("NEW123456",p.generate_daily_summary(merged,"2027/1/1"))

    def test_existing_duplicate_a_b_orders_preserved(self):
        raw=order_text("NEW123456","1/1")
        sheet=p.parse_rows([[raw,"NEW123456","","A車"],[raw,"NEW123456","","B車"]],2027)
        merged=p.merge_sheet_and_line_orders(sheet,self.make_store([line("NEW123456","1/1",DEC31)]))
        result=p.generate_daily_summary(merged,"2027/1/1")
        self.assertIn("(A車)",result)
        self.assertIn("(B車)",result)
        self.assertEqual(result.count("NEW123456"),2)

    def test_assigned_cancelled_and_restored_still_apply(self):
        o=line("NEW123456","1/1",DEC31)
        with tempfile.TemporaryDirectory() as d:
            events=p.EventStore(Path(d)/"events.json")
            self.assertIn(o.order_id,p.generate_unassigned_summary([o],"2027/1/1",events))
            events.add(p.Event(o.order_id,"assigned",DEC31,driver_name="王小明",plate="ABC-1234"))
            self.assertNotIn(o.order_id,p.generate_unassigned_summary([o],"2027/1/1",events))
            events.add(p.Event(o.order_id,"cancelled","2026-12-31T23:10:01+08:00"))
            self.assertIn("取消",p.generate_daily_summary([o],"2027/1/1",events))
            events.add(p.Event(o.order_id,"restored","2026-12-31T23:11:00+08:00"))
            self.assertNotIn("取消",p.generate_daily_summary([o],"2027/1/1",events))

    def test_same_year_line_overlay_keeps_existing_behavior(self):
        o=line("NEW123456","1/2",DEC31)
        sheet=p.parse_rows([[order_text("NEW123456","1/1")]],2027)
        merged=p.merge_sheet_and_line_orders(sheet,self.make_store([o]))
        self.assertNotIn("NEW123456",p.generate_daily_summary(merged,"2027/1/1"))
        self.assertIn("NEW123456",p.generate_daily_summary(merged,"2027/1/2"))

    def test_google_append_and_restart_legacy_repost(self):
        old=asdict(p.parse_line_order_text(order_text("OLD123456","1/1")))
        old.pop("service_date");old.pop("source_service_date")
        rows=[["OLD123456","2025-12-31T08:00:00+08:00","line_added",json.dumps(old)],
              ["OLD123456",DEC31,"line_added",json.dumps(old)]]
        append=Mock(side_effect=lambda _, __, row: rows.append(row))
        ns=cloud_symbols({"GoogleSheetLineOrderStore"},{
            "_ensure_sheet_tab":Mock(),"_sheet_rows":lambda *args,**kw: list(rows),"_sheet_append":append})
        store=ns["GoogleSheetLineOrderStore"]("test","LINE訂單")
        self.assertEqual(store.get("OLD123456").order.service_date,"2026-01-01")
        store.upsert(p.parse_line_order_text(order_text("NEW123456","1/1")),DEC31)
        payload=json.loads(append.call_args.args[2][3])
        self.assertEqual(payload["service_date"],"2027-01-01")
        store.load()
        self.assertEqual(store.get("NEW123456").order.service_date,"2027-01-01")
        self.assertEqual(store.get("OLD123456").order.service_date,"2026-01-01")

    def test_capture_uses_original_line_event_date_for_source_tab(self):
        raw=order_text("NEW123456","1/1")
        store=SimpleNamespace(get=lambda _:None,upsert=Mock())
        sheet=Mock(return_value=[])
        ns=cloud_symbols({"capture_line_activity"},{
            "re":__import__("re"),"_is_authorized_order_source":lambda _:True,
            "_cleanup_google_sheet_records":Mock(),"_order_event_time":lambda _:DEC31,
            "_line_event_id":lambda _:"event","_line_is_redelivery":lambda _:True,
            "line_order_store":store,"_sheet_orders_only_for_date":sheet,
            "_latest_event":lambda _:None,"_events_for_order_id":lambda _:[],
            "_record_bot_usage":Mock(),"_add_event":Mock()})
        ns["capture_line_activity"](None,raw)
        sheet.assert_called_once_with("2027-01-01")
        saved=store.upsert.call_args.args[0]
        self.assertEqual(saved.service_date,"2027-01-01")
        self.assertEqual(saved.raw_text,raw)


if __name__ == "__main__":
    unittest.main()
