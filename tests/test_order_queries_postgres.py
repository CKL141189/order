"""Run with TEST_DATABASE_URL pointing to a test PostgreSQL database.

All fixtures use connection-local temporary tables, never production tables.
"""
from contextlib import contextmanager
import json
import os
import unittest
from unittest.mock import MagicMock, patch

import psycopg2

from order_queries import get_order_page, get_order_summary, list_options
from order_schema import ensure_listing_schema


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL not set")
class OrderQueryPostgresTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg2.connect(os.environ["TEST_DATABASE_URL"])
        self.addCleanup(self.conn.close)
        with self.conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE orders (id SERIAL PRIMARY KEY, data TEXT NOT NULL)")
            cur.execute("CREATE TEMP TABLE drivers (order_id TEXT PRIMARY KEY, name TEXT NOT NULL)")
            for i in range(1, 124):
                order = {"訂單號碼": f"TEST-{i:03}", "預約日期": "10/21" if i <= 120 else "10/27",
                         "預約時間": "下午 21：35抵達", "created_at": "2026/10/20 09:00:00" if i % 2 else "2026/10/21 09:00:00",
                         "聯絡電話": f"09{i:08}", "付費方式": "需開發票" if i % 3 == 0 else "現金",
                         "接送車型": "ALPHARD" if i % 5 == 0 else "五人座",
                         "服務項目": "單程" if i % 7 == 0 else "送機"}
                cur.execute("INSERT INTO orders (data) VALUES (%s)", (json.dumps(order, ensure_ascii=False),))
                if i % 2 == 0:
                    cur.execute("INSERT INTO drivers VALUES (%s, %s)", (str(i), "Test driver"))
            ensure_listing_schema(cur)
            ensure_listing_schema(cur)

    @contextmanager
    def get_db(self):
        yield self.conn

    def page(self, **args):
        return get_order_page(self.get_db, list_options(args, "2026/10/21"))

    def test_calendar_years_and_review(self):
        with self.conn.cursor() as cur:
            for date, created in [("1/5", "2026/12/31"), ("1/5", "2025/12/31"),
                                  ("2028/1/5", "2026/12/31"), ("1/5", ""), ("12/31", "2027/1/1")]:
                cur.execute("INSERT INTO orders (data) VALUES (%s)", (json.dumps({"預約日期": date, "created_at": created}),))
        for year in (2026, 2027, 2028):
            page = self.page(tab=f"{year}/1/5")
            self.assertEqual(page["total"], 1)
            self.assertEqual(page["orders"][0]["_booking_date"], f"{year}/1/5")
        self.assertEqual(self.page(tab="2026/12/31", sort="created")["total"], 2)
        self.assertEqual(self.page(tab="custom", start="2026/12/31", end="2027/1/5")["total"], 2)
        self.assertEqual(self.page(tab="review")["total"], 2)
        self.assertEqual(self.page(tab="review", q="TEST-001")["total"], 0)
        counts = {r["date"]: r["total"] for r in get_order_summary(self.get_db, "date")}
        self.assertEqual([counts[d] for d in (20260105, 20270105, 20280105)], [1, 1, 1])
        import app as order_app
        with patch.object(order_app, "_db_initialized", True), patch.object(order_app, "get_db", self.get_db):
            response = order_app.app.test_client().post("/api/orders/127", json={"預約日期": "2029-01-05"})
            self.assertEqual(response.status_code, 200)
        self.assertEqual(self.page(tab="review")["total"], 1)
        self.assertEqual(self.page(tab="2029/1/5")["total"], 1)

    def test_pages_are_bounded_stable_and_nonoverlapping(self):
        first, second, last = self.page(), self.page(page="2"), self.page(page="999")
        self.assertEqual(first["total"], 120)
        self.assertEqual(first["pages"], 2)
        self.assertEqual(first["page_size"], 100)
        self.assertEqual(len(first["orders"]), 100)
        self.assertEqual([int(o["_id"]) for o in second["orders"]], list(range(101, 121)))
        self.assertEqual(last["page"], 2)
        self.assertEqual(len(last["orders"]), 20)

    def test_counts_and_cards_share_one_query(self):
        cursors = []
        connection = MagicMock(wraps=self.conn)
        def cursor(**kwargs):
            real = self.conn.cursor(**kwargs)
            spy = MagicMock(wraps=real)
            spy.__enter__.return_value = spy
            spy.__exit__.side_effect = real.__exit__
            cursors.append(spy)
            return spy
        connection.cursor.side_effect = cursor
        @contextmanager
        def get_db():
            yield connection
        result = get_order_page(get_db, list_options({}, "2026/10/21"))
        reads = [call.args[0] for cur in cursors for call in cur.execute.call_args_list
                 if call.args[0].lstrip().startswith("WITH")]
        self.assertEqual(len(reads), 1)
        self.assertEqual(result["total"], 120)
        self.assertEqual(len(result["orders"]), 100)

    def test_counts_are_scope_wide_and_filters_combine(self):
        result = self.page(invoice="1", luxury="1", driver="assigned")
        self.assertEqual(result["counts"], {"total": 120, "assigned": 60, "unassigned": 60, "cancelled": 0, "invoice": 40, "luxury": 24, "svc": 17})
        self.assertEqual([o["_id"] for o in result["orders"]], ["30", "60", "90", "120"])
        self.assertEqual(result["total"], 4)

    def test_passenger_cancelled_filter_retains_order_and_driver(self):
        import app as order_app
        with patch.object(order_app, "_db_initialized", True), patch.object(order_app, "get_db", self.get_db):
            client = order_app.app.test_client()
            for order_id in (1, 2, 123):
                response = client.post(f"/api/orders/{order_id}", json={"_passenger_cancelled": True})
                self.assertEqual(response.status_code, 200)
            result = self.page(driver="cancelled")
            self.assertEqual([o["_id"] for o in result["orders"]], ["1", "2"])
            self.assertEqual(result["drivers"], {"2": "Test driver"})
            self.assertEqual(result["counts"]["cancelled"], 2)
            self.assertEqual(self.page()["total"], 120)
            self.assertEqual(self.page(driver="assigned")["total"], 59)
            self.assertEqual(self.page(driver="unassigned")["total"], 59)
            self.assertEqual([o["_id"] for o in self.page(driver="cancelled", q="TEST-123")["orders"]], ["123"])
            html = client.get("/api/orders?tab=2026/10/21&driver=cancelled").get_json()["html"]
            self.assertEqual(html.count('class="chtag passenger-cancelled"'), 2)
            self.assertEqual(client.post("/api/orders/2", json={"_passenger_cancelled": False}).status_code, 200)
            self.assertEqual(self.page(driver="cancelled")["total"], 1)
            self.assertEqual(self.page(driver="assigned")["drivers"]["2"], "Test driver")

    def test_created_date_is_filtered_and_sorted_not_booking_date(self):
        result = self.page(sort="created")
        self.assertEqual(result["total"], 61)
        self.assertEqual(result["orders"][0]["_id"], "122")
        self.assertTrue(all(o["created_at"].startswith("2026/10/21") for o in result["orders"]))

    def test_search_periods_use_booking_day_before_pagination(self):
        with self.conn.cursor() as cur:
            for day in ("2026/12/30", "2026/12/31", "2027/1/1", "2025/12/31", ""):
                cur.execute("INSERT INTO orders (data) VALUES (%s)", (json.dumps({
                    "訂單號碼": "ROUND", "預約日期": day, "預約時間": "上午01:00",
                    "created_at": "2026/12/31 13:00"}),))
        def search(q="ROUND", **kwargs):
            return get_order_page(self.get_db, list_options({"q": q, **kwargs}, "2026/12/31"))
        result = search(sort="created")
        self.assertEqual(result["period_counts"], {"upcoming": 2, "past": 2, "all": 5})
        self.assertEqual([o["預約日期"] for o in result["orders"]], ["2026/12/31", "2027/1/1"])
        past = search(period="past")
        self.assertEqual([o["預約日期"] for o in past["orders"]], ["2026/12/30", "2025/12/31"])
        self.assertTrue(all(o["_past"] for o in past["orders"]))
        self.assertEqual(search(period="all")["total"], 5)
        self.assertEqual(search("TEST-", page="2")["period"], "past")
        self.assertEqual(search("TEST-", page="2")["total"], 123)
        self.assertEqual(search("TEST-", period="upcoming")["total"], 0)

    def test_global_search_and_literal_wildcards(self):
        self.assertEqual(self.page(q="test-123")["total"], 1)
        self.assertEqual(self.page(q="0900000123")["total"], 1)
        self.assertEqual(self.page(q="%")["total"], 0)
        self.assertEqual(self.page(q="' OR TRUE --")["total"], 0)

    def test_summary_includes_dates_outside_current_page(self):
        rows = get_order_summary(self.get_db, "date")
        self.assertEqual(rows, [{"date": 20261021, "total": 120, "invoice": 40, "luxury": 24, "svc": 17},
                                {"date": 20261027, "total": 3, "invoice": 1, "luxury": 0, "svc": 0}])
        self.assertEqual([r["total"] for r in get_order_summary(self.get_db, "created")], [62, 61])

    def test_date_query_uses_stored_metadata_index(self):
        from order_queries import LISTING_CTE
        with self.conn.cursor() as cur:
            cur.execute("SET LOCAL enable_seqscan = off")
            cur.execute("EXPLAIN (FORMAT JSON) " + LISTING_CTE + " SELECT id FROM listing WHERE booking_day=20261027")
            plan = json.dumps(cur.fetchone()[0])
        self.assertIn('orders_calendar_booking_day_idx', plan)
        self.assertNotIn('CTE parsed', plan)

    def test_normalized_dates_custom_range_and_empty_day(self):
        with self.conn.cursor() as cur:
            cur.execute("UPDATE orders SET data=%s WHERE id=1", (json.dumps({"預約日期": "2026／05／16 星期六", "預約時間": "上午 03：20"}),))
        self.assertEqual(self.page(tab="5/16")["total"], 1)
        self.assertEqual(self.page(tab="custom", start="10/21", end="10/27")["total"], 122)
        empty = self.page(tab="1/1")
        self.assertEqual((empty["orders"], empty["total"], empty["pages"], empty["page"]), ([], 0, 1, 1))

    def test_metadata_migration_preserves_raw_text_and_restores_recompute(self):
        raw = '{"預約日期":"2026/5/16", "預約時間":"下午19：00", "_field_order":["預約日期","預約時間"]}'
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO orders (data) VALUES (%s) RETURNING id", (raw,))
            order_id = cur.fetchone()[0]
            ensure_listing_schema(cur)
            cur.execute("SELECT data, (listing_meta->>'time_minutes')::int FROM orders WHERE id=%s", (order_id,))
            self.assertEqual(tuple(cur.fetchone()), (raw, 1140))
        self.assertEqual(self.page(tab="5/16")["orders"][0]["_field_order"], ["預約日期", "預約時間"])

    def test_edits_driver_changes_and_deletes_are_visible_immediately(self):
        with self.conn.cursor() as cur:
            cur.execute("UPDATE orders SET data=%s WHERE id=1", (json.dumps({"預約日期": "2026/10/27", "備註": "開發票", "預約時間": "上午01:00"}),))
            cur.execute("INSERT INTO drivers VALUES ('1', 'New driver')")
        result = self.page(tab="10/27", invoice="1", driver="assigned")
        self.assertEqual([o["_id"] for o in result["orders"]], ["1"])
        self.assertEqual(result["drivers"], {"1": "New driver"})
        self.assertEqual(get_order_summary(self.get_db, "date")[1]["invoice"], 2)
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM orders WHERE id > 100")
        self.assertEqual(self.page(page="3")["page"], 1)
