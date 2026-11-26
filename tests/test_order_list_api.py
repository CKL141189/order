import json
import unittest
from unittest.mock import patch
from psycopg2.errors import QueryCanceled

import app as order_app


class OrderListApiTests(unittest.TestCase):
    def setUp(self):
        self.db_init = patch.object(order_app, "_db_initialized", True)
        self.db_init.start()
        self.addCleanup(self.db_init.stop)
        self.client = order_app.app.test_client()

    def test_list_shell_does_not_load_all_orders(self):
        with patch.object(order_app, "load_orders", return_value=[]) as load_all, patch.object(order_app, "get_db"):
            response = self.client.get("/orders")
        self.assertEqual(response.status_code, 200)
        load_all.assert_not_called()
        self.assertIn('id="orderGrid"', response.get_data(as_text=True))
        self.assertIn('id="searchInput"', response.get_data(as_text=True))

    def test_bare_hv_number_survives_import_and_list_rendering(self):
        raw = ("HV2257\n用車日期 ： 11/29\n用車時間 ： 上午 09:30\n航班編號：TR892\n\n"
               "HV2257\n用車日期 ： 12/05\n用車時間 ： 晚上 22:10抵達\n航班編號：TR893")
        parsed = self.client.post("/api/parse", json={"text": raw}).get_json()
        self.assertEqual(parsed["failed"], [])
        with patch.object(order_app, "get_db") as get_db:
            response = self.client.post("/api/add_orders", json={"orders": parsed["orders"]})
        self.assertEqual(response.status_code, 200)
        cursor = get_db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        stored = [json.loads(call.args[1][0]) for call in cursor.execute.call_args_list]
        self.assertEqual([(o.get("訂單號碼"), o["預約日期"], o["航班編號"]) for o in stored],
                         [("HV2257", "11/29", "TR892"), ("HV2257", "12/5", "TR893")])
        page = {"orders": [dict(o, _id=str(i)) for i, o in enumerate(stored, 1)],
                "drivers": {}, "total": 2, "page": 1, "pages": 1, "page_size": 100, "counts": {}}
        with patch.object(order_app, "get_order_page", return_value=page):
            html = self.client.get("/api/orders?tab=all").get_json()["html"]
        self.assertEqual(html.count('class="order-no-text">HV2257</span>'), 2)

    def test_page_api_returns_bounded_cards_and_counts(self):
        page = {"orders": [{"_id": "1", "訂單號碼": "TEST-1", "預約日期": "10/21"}],
                "drivers": {}, "total": 73, "page": 1, "pages": 1, "page_size": 100,
                "counts": {"total": 73, "assigned": 3, "unassigned": 70, "invoice": 8, "luxury": 2, "svc": 1}}
        with patch.object(order_app, "get_order_page", return_value=page, create=True):
            response = self.client.get("/api/orders?tab=10/21")
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["total"], 73)
        self.assertEqual(result["pages"], 1)
        self.assertEqual(result["page_size"], 100)
        self.assertEqual(result["counts"]["invoice"], 8)
        self.assertIn("TEST-1", result["html"])
        self.assertNotIn("orders", result)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_api_exposes_nonsensitive_query_and_render_timings(self):
        page = {"orders": [], "drivers": {}, "total": 0, "page": 1, "pages": 1, "page_size": 100, "counts": {}}
        with patch.object(order_app, "get_order_page", return_value=page):
            response = self.client.get("/api/orders")
        self.assertIn("query;dur=", response.headers.get("Server-Timing", ""))
        self.assertIn("render;dur=", response.headers.get("Server-Timing", ""))

    def test_summary_has_no_order_details(self):
        dates = [{"date": 1021, "total": 73, "invoice": 8, "luxury": 2, "svc": 1}]
        with patch.object(order_app, "get_order_summary", return_value=dates, create=True):
            response = self.client.get("/api/orders/summary?sort=created")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["dates"], dates)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_invalid_filters_do_not_query_database(self):
        with patch.object(order_app, "get_order_page") as page, patch.object(order_app, "get_order_summary") as summary:
            for url in ("/api/orders?tab=2/31", "/api/orders?page=no", "/api/orders?sort=bad", "/api/orders/summary?sort=bad"):
                self.assertEqual(self.client.get(url).status_code, 400)
            page.assert_not_called()
            summary.assert_not_called()

    def test_slow_queries_return_a_retryable_timeout(self):
        for name, url in (("get_order_page", "/api/orders"), ("get_order_summary", "/api/orders/summary")):
            with self.subTest(url=url), patch.object(order_app, name, side_effect=QueryCanceled("timeout")):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.get_json(), {"ok": False, "error": "query_timeout"})


if __name__ == "__main__":
    unittest.main()
