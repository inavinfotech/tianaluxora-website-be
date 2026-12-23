"""
Automated tests for first-party analytics ingestion, PII scrubbing, funnel math, and admin auth.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.core.security import create_access_token
from app.services.analytics_service import AnalyticsService


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.test_db = Path(self.tmp_dir.name) / "test_analytics.db"
        self.svc = AnalyticsService(db_path=self.test_db)
        self.svc.ensure_schema()

        self.patcher_api = patch("app.api.analytics.analytics_service", self.svc)
        self.patcher_admin = patch("app.api.admin_analytics.analytics_service", self.svc)
        self.patcher_api.start()
        self.patcher_admin.start()
        self.client = TestClient(app)

        self.admin_token = create_access_token({"sub": "admin-1", "roles": ["admin"]})
        self.user_token = create_access_token({"sub": "user-42", "roles": ["consumer"]})

    def tearDown(self):
        self.patcher_api.stop()
        self.patcher_admin.stop()
        self.tmp_dir.cleanup()

    def test_ingestion_pii_scrubbing_and_sendbeacon_text_plain(self):
        payload = {
            "events": [
                {
                    "event_id": "evt-1",
                    "event_name": "landing_viewed",
                    "event_type": "track",
                    "session_id": "sess-1",
                    "anonymous_id": "anon-1",
                    "path": "/",
                    "properties": {
                        "email": "secret@example.com",
                        "password": "123",
                        "campaign_tag": "diwali",
                    },
                    "context": {
                        "referrer": "https://instagram.com/tiana",
                        "utm": {"utm_source": "instagram", "utm_medium": "social"},
                        "viewport_w": 390,
                        "viewport_h": 844,
                    },
                },
                {
                    "event_id": "evt-admin-skip",
                    "event_name": "page_viewed",
                    "event_type": "page",
                    "session_id": "sess-1",
                    "anonymous_id": "anon-1",
                    "path": "/admin/orders",
                },
            ]
        }

        res = self.client.post(
            "/api/analytics/events",
            content=json.dumps(payload),
            headers={"Content-Type": "text/plain;charset=UTF-8"},
        )
        self.assertEqual(res.status_code, 202)
        self.assertEqual(res.json()["accepted"], 1)

        live = self.client.get(
            "/api/admin/analytics/live",
            headers={"Authorization": f"Bearer {self.admin_token}"},
        )
        self.assertEqual(live.status_code, 200)
        events = live.json()["recent_events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["properties"], {"campaign_tag": "diwali"})

    def test_admin_endpoints_require_admin_role(self):
        unauth = self.client.get("/api/admin/analytics/overview")
        self.assertEqual(unauth.status_code, 401)

        consumer = self.client.get(
            "/api/admin/analytics/overview",
            headers={"Authorization": f"Bearer {self.user_token}"},
        )
        self.assertEqual(consumer.status_code, 403)

    def test_funnel_progression_products_pages_and_telemetry(self):
        events = [
            {
                "event_id": "e1",
                "event_name": "landing_viewed",
                "event_type": "track",
                "session_id": "s-buy",
                "anonymous_id": "a-buy",
                "user_id": "user-42",
                "path": "/",
            },
            {
                "event_id": "e2",
                "event_name": "page_viewed",
                "event_type": "page",
                "session_id": "s-buy",
                "anonymous_id": "a-buy",
                "user_id": "user-42",
                "path": "/shop",
            },
            {
                "event_id": "e3",
                "event_name": "catalog_viewed",
                "event_type": "track",
                "session_id": "s-buy",
                "anonymous_id": "a-buy",
                "user_id": "user-42",
                "path": "/shop",
            },
            {
                "event_id": "e4",
                "event_name": "product_viewed",
                "event_type": "track",
                "session_id": "s-buy",
                "anonymous_id": "a-buy",
                "user_id": "user-42",
                "path": "/product/p-1",
                "properties": {"product_id": "p-1", "name": "Royal Oud", "price": 2499},
            },
            {
                "event_id": "e5",
                "event_name": "cart_item_added",
                "event_type": "track",
                "session_id": "s-buy",
                "anonymous_id": "a-buy",
                "user_id": "user-42",
                "path": "/product/p-1",
                "properties": {"product_id": "p-1", "name": "Royal Oud", "quantity": 2},
            },
            {
                "event_id": "e6",
                "event_name": "checkout_started",
                "event_type": "track",
                "session_id": "s-buy",
                "anonymous_id": "a-buy",
                "user_id": "user-42",
                "path": "/cart",
            },
            {
                "event_id": "e7",
                "event_name": "payment_initiated",
                "event_type": "track",
                "session_id": "s-buy",
                "anonymous_id": "a-buy",
                "user_id": "user-42",
                "path": "/cart",
            },
            {
                "event_id": "e8",
                "event_name": "page_engagement",
                "event_type": "engagement",
                "session_id": "s-buy",
                "anonymous_id": "a-buy",
                "path": "/shop",
                "properties": {"duration_ms": 12000, "max_scroll_pct": 75},
            },
            {
                "event_id": "e9",
                "event_name": "web_vital",
                "event_type": "vital",
                "session_id": "s-buy",
                "anonymous_id": "a-buy",
                "path": "/",
                "properties": {"metric": "LCP", "value": 1450},
            },
            # Second session that bounces at catalog
            {
                "event_id": "e10",
                "event_name": "page_viewed",
                "event_type": "page",
                "session_id": "s-bounce",
                "anonymous_id": "a-bounce",
                "path": "/shop",
            },
        ]
        res = self.client.post("/api/analytics/events", json={"events": events})
        self.assertEqual(res.status_code, 202)

        # Simulate server-side order completion (called twice with same event_id to verify idempotency)
        for _ in range(2):
            self.svc._record_server_event_sync(
                event_name="order_completed",
                user_id="user-42",
                path="/order-success",
                event_id="order-rzp_123",
                properties={
                    "order_id": "ord-1",
                    "revenue": 4998.0,
                    "items": [{"product_id": "p-1", "name": "Royal Oud", "quantity": 2, "unit_price": 2499}],
                },
            )

        headers = {"Authorization": f"Bearer {self.admin_token}"}
        overview = self.client.get("/api/admin/analytics/overview?days=7", headers=headers).json()
        self.assertEqual(overview["unique_visitors"], 2)
        self.assertEqual(overview["total_sessions"], 2)
        self.assertEqual(overview["converted_sessions"], 1)
        self.assertEqual(overview["total_revenue"], 4998.0)

        funnel = self.client.get("/api/admin/analytics/funnel?days=7", headers=headers).json()
        step_map = {s["key"]: s["sessions"] for s in funnel["steps"]}
        self.assertEqual(step_map["landing_viewed"], 2)
        self.assertEqual(step_map["product_viewed"], 1)
        self.assertEqual(step_map["order_completed"], 1)

        prods = self.client.get("/api/admin/analytics/products?days=7", headers=headers).json()["products"]
        self.assertEqual(prods[0]["product_id"], "p-1")
        self.assertEqual(prods[0]["purchases"], 2)
        self.assertEqual(prods[0]["revenue"], 4998.0)

        pages = self.client.get("/api/admin/analytics/pages?days=7", headers=headers).json()["pages"]
        shop_page = next(p for p in pages if p["path"] == "/shop")
        self.assertEqual(shop_page["avg_scroll_pct"], 75.0)

        telem = self.client.get("/api/admin/analytics/telemetry?days=7", headers=headers).json()
        self.assertEqual(telem["vitals"]["LCP"]["p75"], 1450)


if __name__ == "__main__":
    unittest.main()
