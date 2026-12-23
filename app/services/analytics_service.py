"""
First-party SQLite analytics storage, event ingestion, and aggregation service.
Uses WAL mode and parameterized queries in backend/app/database.db.
"""
import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger("tiana-bff.analytics")

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "database.db"

SENSITIVE_KEYS = {
    "password",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "api_key",
    "authorization",
    "email",
    "phone",
    "phone_number",
    "shipping_phone",
    "address",
    "address_line",
    "shipping_address",
    "postal_code",
    "razorpay_signature",
    "card",
    "cvv",
}

FUNNEL_STEPS = [
    ("landing_viewed", "Session Landing"),
    ("catalog_viewed", "Catalog Viewed"),
    ("product_viewed", "Product Viewed"),
    ("cart_item_added", "Added to Bag"),
    ("checkout_started", "Checkout Started"),
    ("payment_initiated", "Payment Initiated"),
    ("order_completed", "Order Completed"),
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: Optional[datetime] = None) -> str:
    return (dt or utc_now()).astimezone(timezone.utc).isoformat()


def sanitize_dict(data: Any, depth: int = 0) -> Any:
    """Recursively strip sensitive PII/credential keys and limit nesting."""
    if depth > 4:
        return None
    if isinstance(data, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in data.items():
            key_str = str(k).strip()
            if key_str.lower() in SENSITIVE_KEYS:
                continue
            val = sanitize_dict(v, depth + 1)
            if val is not None:
                cleaned[key_str[:64]] = val
        return cleaned
    if isinstance(data, list):
        return [sanitize_dict(item, depth + 1) for item in data[:25]]
    if isinstance(data, str):
        return data[:500]
    if isinstance(data, (int, float, bool)) or data is None:
        return data
    return str(data)[:200]


def parse_user_agent(ua: str) -> Dict[str, Any]:
    """Lightweight User-Agent parser for device, browser, OS, and bot detection."""
    ua_l = (ua or "").lower()
    is_bot = any(
        b in ua_l
        for b in ("bot", "crawler", "spider", "headless", "curl/", "wget/", "python-requests", "uptime")
    )

    if is_bot:
        device_type = "bot"
    elif any(t in ua_l for t in ("ipad", "tablet", "playbook", "silk")) or (
        "android" in ua_l and "mobile" not in ua_l
    ):
        device_type = "tablet"
    elif any(m in ua_l for m in ("mobi", "iphone", "ipod", "android", "blackberry", "opera mini")):
        device_type = "mobile"
    else:
        device_type = "desktop"

    if "edg/" in ua_l or "edge/" in ua_l:
        browser = "Edge"
    elif "opr/" in ua_l or "opera" in ua_l:
        browser = "Opera"
    elif "chrome/" in ua_l and "chromium" not in ua_l:
        browser = "Chrome"
    elif "firefox/" in ua_l:
        browser = "Firefox"
    elif "safari/" in ua_l and "chrome/" not in ua_l:
        browser = "Safari"
    else:
        browser = "Other"

    if "windows" in ua_l:
        os_name = "Windows"
    elif "iphone" in ua_l or "ipad" in ua_l or "ios" in ua_l:
        os_name = "iOS"
    elif "mac os x" in ua_l or "macintosh" in ua_l:
        os_name = "macOS"
    elif "android" in ua_l:
        os_name = "Android"
    elif "linux" in ua_l:
        os_name = "Linux"
    else:
        os_name = "Other"

    return {
        "is_bot": is_bot,
        "device_type": device_type,
        "browser": browser,
        "os": os_name,
    }


def normalize_referrer(referrer: Optional[str]) -> str:
    if not referrer:
        return "Direct"
    try:
        parsed = urlparse(referrer)
        host = (parsed.netloc or "").lower().lstrip("www.")
        if not host:
            return "Direct"
        if "tianaluxora.com" in host or "localhost" in host:
            return "Internal / Direct"
        return host
    except Exception:
        return "Direct"


def hash_ip(ip: str, day_str: str) -> str:
    if not ip:
        return ""
    salt = os.getenv("JWT_SECRET_KEY", "tiana-analytics-salt")[:16]
    return hashlib.sha256(f"{day_str}:{salt}:{ip}".encode("utf-8")).hexdigest()[:24]


class AnalyticsService:
    """Thread-safe SQLite analytics store and query engine."""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self._write_lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def ensure_schema(self) -> None:
        if self._initialized:
            return
        with self._write_lock:
            if self._initialized:
                return
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS analytics_sessions (
                        session_id TEXT PRIMARY KEY,
                        anonymous_id TEXT NOT NULL,
                        user_id TEXT,
                        started_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        entry_path TEXT,
                        exit_path TEXT,
                        referrer TEXT,
                        utm_source TEXT,
                        utm_medium TEXT,
                        utm_campaign TEXT,
                        device_type TEXT DEFAULT 'desktop',
                        browser TEXT DEFAULT 'Other',
                        os TEXT DEFAULT 'Other',
                        viewport_w INTEGER,
                        viewport_h INTEGER,
                        ip_hash TEXT,
                        pageview_count INTEGER NOT NULL DEFAULT 0,
                        event_count INTEGER NOT NULL DEFAULT 0,
                        converted INTEGER NOT NULL DEFAULT 0,
                        revenue REAL NOT NULL DEFAULT 0.0
                    );

                    CREATE TABLE IF NOT EXISTS analytics_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT UNIQUE,
                        event_name TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        anonymous_id TEXT NOT NULL,
                        user_id TEXT,
                        path TEXT,
                        title TEXT,
                        properties_json TEXT NOT NULL DEFAULT '{}',
                        client_ts TEXT,
                        server_ts TEXT NOT NULL,
                        source TEXT NOT NULL DEFAULT 'client'
                    );

                    CREATE INDEX IF NOT EXISTS idx_events_server_ts ON analytics_events(server_ts);
                    CREATE INDEX IF NOT EXISTS idx_events_name_ts ON analytics_events(event_name, server_ts);
                    CREATE INDEX IF NOT EXISTS idx_events_session ON analytics_events(session_id);
                    CREATE INDEX IF NOT EXISTS idx_events_user ON analytics_events(user_id);
                    CREATE INDEX IF NOT EXISTS idx_sessions_started ON analytics_sessions(started_at);
                    CREATE INDEX IF NOT EXISTS idx_sessions_last_seen ON analytics_sessions(last_seen_at);
                    CREATE INDEX IF NOT EXISTS idx_sessions_anon ON analytics_sessions(anonymous_id);
                    """
                )
                conn.commit()
                self._initialized = True
            finally:
                conn.close()

    def _ingest_sync(
        self,
        events: List[Dict[str, Any]],
        user_agent: str = "",
        client_ip: str = "",
    ) -> int:
        self.ensure_schema()
        if not events:
            return 0

        ua_info = parse_user_agent(user_agent)
        if ua_info["is_bot"]:
            return 0

        now = utc_now()
        now_iso = now.isoformat()
        day_str = now.strftime("%Y-%m-%d")
        ip_digest = hash_ip(client_ip, day_str)
        inserted = 0

        with self._write_lock:
            conn = self._connect()
            try:
                for raw in events:
                    event_name = str(raw.get("event_name") or "").strip()[:80]
                    if not event_name:
                        continue

                    event_type = str(raw.get("event_type") or "track").strip()[:32]
                    session_id = str(raw.get("session_id") or "").strip()[:96]
                    anonymous_id = str(raw.get("anonymous_id") or "").strip()[:96]
                    if not session_id or not anonymous_id:
                        continue

                    event_id = str(raw.get("event_id") or uuid.uuid4().hex)[:96]
                    user_id = str(raw["user_id"]).strip()[:96] if raw.get("user_id") else None
                    path = str(raw.get("path") or "/")[:300]
                    title = str(raw.get("title") or "")[:200]
                    client_ts = str(raw.get("timestamp") or now_iso)[:64]
                    source = str(raw.get("source") or "client")[:16]

                    # Skip admin routes from storefront metrics
                    if source == "client" and path.startswith("/admin"):
                        continue

                    props = sanitize_dict(raw.get("properties") or {})
                    if not isinstance(props, dict):
                        props = {}
                    props_json = json.dumps(props, separators=(",", ":"))

                    ctx = raw.get("context") or {}
                    utm = ctx.get("utm") or {}
                    referrer = normalize_referrer(ctx.get("referrer") or raw.get("referrer"))
                    utm_source = (utm.get("utm_source") or None)
                    utm_medium = (utm.get("utm_medium") or None)
                    utm_campaign = (utm.get("utm_campaign") or None)
                    vw = ctx.get("viewport_w")
                    vh = ctx.get("viewport_h")

                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO analytics_events (
                            event_id, event_name, event_type, session_id, anonymous_id,
                            user_id, path, title, properties_json, client_ts, server_ts, source
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event_id,
                            event_name,
                            event_type,
                            session_id,
                            anonymous_id,
                            user_id,
                            path,
                            title,
                            props_json,
                            client_ts,
                            now_iso,
                            source,
                        ),
                    )
                    if cur.rowcount == 0:
                        continue

                    inserted += 1
                    is_pageview = 1 if event_type == "page" or event_name == "page_viewed" else 0
                    is_order = 1 if event_name == "order_completed" else 0
                    order_rev = float(props.get("revenue") or props.get("total_amount") or 0.0) if is_order else 0.0

                    conn.execute(
                        """
                        INSERT INTO analytics_sessions (
                            session_id, anonymous_id, user_id, started_at, last_seen_at,
                            entry_path, exit_path, referrer, utm_source, utm_medium, utm_campaign,
                            device_type, browser, os, viewport_w, viewport_h, ip_hash,
                            pageview_count, event_count, converted, revenue
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(session_id) DO UPDATE SET
                            last_seen_at = excluded.last_seen_at,
                            user_id = COALESCE(excluded.user_id, analytics_sessions.user_id),
                            exit_path = CASE WHEN excluded.exit_path != '' THEN excluded.exit_path ELSE analytics_sessions.exit_path END,
                            utm_source = COALESCE(analytics_sessions.utm_source, excluded.utm_source),
                            utm_medium = COALESCE(analytics_sessions.utm_medium, excluded.utm_medium),
                            utm_campaign = COALESCE(analytics_sessions.utm_campaign, excluded.utm_campaign),
                            pageview_count = analytics_sessions.pageview_count + excluded.pageview_count,
                            event_count = analytics_sessions.event_count + 1,
                            converted = MAX(analytics_sessions.converted, excluded.converted),
                            revenue = analytics_sessions.revenue + excluded.revenue
                        """,
                        (
                            session_id,
                            anonymous_id,
                            user_id,
                            now_iso,
                            now_iso,
                            path,
                            path if is_pageview else "",
                            referrer,
                            str(utm_source)[:100] if utm_source else None,
                            str(utm_medium)[:100] if utm_medium else None,
                            str(utm_campaign)[:120] if utm_campaign else None,
                            ua_info["device_type"],
                            ua_info["browser"],
                            ua_info["os"],
                            int(vw) if isinstance(vw, (int, float)) else None,
                            int(vh) if isinstance(vh, (int, float)) else None,
                            ip_digest,
                            is_pageview,
                            is_order,
                            order_rev,
                        ),
                    )

                    # Stitch user_id onto prior events/session if identified
                    if user_id:
                        conn.execute(
                            "UPDATE analytics_sessions SET user_id = COALESCE(user_id, ?) WHERE session_id = ?",
                            (user_id, session_id),
                        )

                conn.commit()
            finally:
                conn.close()

        return inserted

    async def ingest_events(
        self,
        events: List[Dict[str, Any]],
        user_agent: str = "",
        client_ip: str = "",
    ) -> int:
        return await asyncio.to_thread(self._ingest_sync, events, user_agent, client_ip)

    def _record_server_event_sync(
        self,
        event_name: str,
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        anonymous_id: Optional[str] = None,
        path: str = "/checkout",
        properties: Optional[Dict[str, Any]] = None,
        event_id: Optional[str] = None,
    ) -> None:
        self.ensure_schema()
        now_iso = iso_utc()
        resolved_session = session_id or ""
        resolved_anon = anonymous_id or ""

        # Link to the user's most recent active browser session if session_id wasn't supplied
        if not resolved_session and user_id:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT session_id, anonymous_id FROM analytics_sessions
                    WHERE user_id = ?
                    ORDER BY last_seen_at DESC
                    LIMIT 1
                    """,
                    (str(user_id),),
                ).fetchone()
                if row:
                    resolved_session = row["session_id"]
                    resolved_anon = resolved_anon or row["anonymous_id"]
            finally:
                conn.close()

        if not resolved_session:
            resolved_session = f"srv-{user_id or uuid.uuid4().hex[:12]}"
        if not resolved_anon:
            resolved_anon = f"user-{user_id}" if user_id else f"srv-{uuid.uuid4().hex[:12]}"

        self._ingest_sync(
            [
                {
                    "event_id": event_id or f"srv-{uuid.uuid4().hex}",
                    "event_name": event_name,
                    "event_type": "track",
                    "session_id": resolved_session,
                    "anonymous_id": resolved_anon,
                    "user_id": str(user_id) if user_id else None,
                    "path": path,
                    "title": "",
                    "properties": properties or {},
                    "timestamp": now_iso,
                    "source": "server",
                }
            ]
        )

    async def record_server_event(
        self,
        event_name: str,
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        anonymous_id: Optional[str] = None,
        path: str = "/checkout",
        properties: Optional[Dict[str, Any]] = None,
        event_id: Optional[str] = None,
    ) -> None:
        try:
            await asyncio.to_thread(
                self._record_server_event_sync,
                event_name,
                user_id,
                session_id,
                anonymous_id,
                path,
                properties,
                event_id,
            )
        except Exception as exc:
            logger.error(f"Failed to record server analytics event {event_name}: {exc}")

    def _window_start(self, days: int) -> str:
        safe_days = max(1, min(int(days), 365))
        return (utc_now() - timedelta(days=safe_days)).isoformat()

    def _get_overview_sync(self, days: int) -> Dict[str, Any]:
        self.ensure_schema()
        since = self._window_start(days)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_sessions,
                    COUNT(DISTINCT anonymous_id) AS unique_visitors,
                    COALESCE(SUM(pageview_count), 0) AS total_pageviews,
                    COALESCE(SUM(CASE WHEN pageview_count <= 1 THEN 1 ELSE 0 END), 0) AS bounce_sessions,
                    COALESCE(SUM(converted), 0) AS converted_sessions,
                    COALESCE(SUM(revenue), 0.0) AS total_revenue
                FROM analytics_sessions
                WHERE started_at >= ?
                """,
                (since,),
            ).fetchone()

            total_sessions = int(row["total_sessions"] or 0)
            unique_visitors = int(row["unique_visitors"] or 0)
            total_pageviews = int(row["total_pageviews"] or 0)
            bounce_sessions = int(row["bounce_sessions"] or 0)
            converted_sessions = int(row["converted_sessions"] or 0)
            total_revenue = round(float(row["total_revenue"] or 0.0), 2)

            # Average session duration from started_at -> last_seen_at
            dur_rows = conn.execute(
                "SELECT started_at, last_seen_at FROM analytics_sessions WHERE started_at >= ?",
                (since,),
            ).fetchall()
            durations = []
            for dr in dur_rows:
                try:
                    t0 = datetime.fromisoformat(dr["started_at"])
                    t1 = datetime.fromisoformat(dr["last_seen_at"])
                    sec = max(0.0, (t1 - t0).total_seconds())
                    if sec <= 7200:
                        durations.append(sec)
                except Exception:
                    pass
            avg_duration_sec = round(sum(durations) / len(durations), 1) if durations else 0.0

            # Active time from page_engagement events
            eng_rows = conn.execute(
                """
                SELECT properties_json FROM analytics_events
                WHERE event_name = 'page_engagement' AND server_ts >= ?
                """,
                (since,),
            ).fetchall()
            eng_times = []
            for er in eng_rows:
                try:
                    p = json.loads(er["properties_json"] or "{}")
                    ms = float(p.get("duration_ms") or 0)
                    if 0 < ms <= 1800000:
                        eng_times.append(ms / 1000.0)
                except Exception:
                    pass
            avg_page_time_sec = round(sum(eng_times) / len(eng_times), 1) if eng_times else 0.0

            # Daily trend
            daily_rows = conn.execute(
                """
                SELECT
                    substr(started_at, 1, 10) AS day,
                    COUNT(DISTINCT anonymous_id) AS visitors,
                    COUNT(*) AS sessions,
                    COALESCE(SUM(pageview_count), 0) AS pageviews,
                    COALESCE(SUM(converted), 0) AS orders,
                    COALESCE(SUM(revenue), 0.0) AS revenue
                FROM analytics_sessions
                WHERE started_at >= ?
                GROUP BY substr(started_at, 1, 10)
                ORDER BY day ASC
                """,
                (since,),
            ).fetchall()

            return {
                "days": days,
                "unique_visitors": unique_visitors,
                "total_sessions": total_sessions,
                "total_pageviews": total_pageviews,
                "bounce_rate": round((bounce_sessions / total_sessions) * 100, 1) if total_sessions else 0.0,
                "conversion_rate": round((converted_sessions / total_sessions) * 100, 2) if total_sessions else 0.0,
                "converted_sessions": converted_sessions,
                "total_revenue": total_revenue,
                "avg_session_duration_sec": avg_duration_sec,
                "avg_page_time_sec": avg_page_time_sec,
                "daily_trend": [
                    {
                        "date": r["day"],
                        "visitors": int(r["visitors"]),
                        "sessions": int(r["sessions"]),
                        "pageviews": int(r["pageviews"]),
                        "orders": int(r["orders"]),
                        "revenue": round(float(r["revenue"] or 0.0), 2),
                    }
                    for r in daily_rows
                ],
            }
        finally:
            conn.close()

    def _get_funnel_sync(self, days: int) -> Dict[str, Any]:
        self.ensure_schema()
        since = self._window_start(days)
        conn = self._connect()
        try:
            total_sessions_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM analytics_sessions WHERE started_at >= ?",
                (since,),
            ).fetchone()
            total_sessions = int(total_sessions_row["cnt"] or 0)

            event_counts_rows = conn.execute(
                """
                SELECT event_name, COUNT(DISTINCT session_id) AS session_cnt, COUNT(*) AS total_cnt
                FROM analytics_events
                WHERE server_ts >= ?
                GROUP BY event_name
                """,
                (since,),
            ).fetchall()
            session_map = {r["event_name"]: int(r["session_cnt"]) for r in event_counts_rows}
            total_map = {r["event_name"]: int(r["total_cnt"]) for r in event_counts_rows}

            # Landing is max of explicit landing_viewed or total sessions
            landing_cnt = max(total_sessions, session_map.get("landing_viewed", 0))

            steps = []
            prev_cnt = None
            first_cnt = landing_cnt or 0
            for key, label in FUNNEL_STEPS:
                cnt = landing_cnt if key == "landing_viewed" else session_map.get(key, 0)
                step_conv = round((cnt / prev_cnt) * 100, 1) if (prev_cnt and prev_cnt > 0) else (100.0 if cnt > 0 else 0.0)
                drop_off = round(max(0.0, 100.0 - step_conv), 1) if prev_cnt else 0.0
                overall_conv = round((cnt / first_cnt) * 100, 2) if first_cnt > 0 else 0.0
                steps.append(
                    {
                        "key": key,
                        "label": label,
                        "sessions": cnt,
                        "total_events": total_sessions if key == "landing_viewed" else total_map.get(key, 0),
                        "step_conversion_pct": step_conv,
                        "drop_off_pct": drop_off,
                        "overall_conversion_pct": overall_conv,
                    }
                )
                prev_cnt = cnt

            friction = {
                "cart_viewed": session_map.get("cart_viewed", 0),
                "address_saved": session_map.get("address_saved", 0),
                "coupon_applied": total_map.get("coupon_applied", 0),
                "coupon_failed": total_map.get("coupon_failed", 0),
                "payment_dismissed": total_map.get("payment_dismissed", 0),
                "payment_failed": total_map.get("payment_failed", 0),
                "login_completed": total_map.get("login_completed", 0),
                "signup_completed": total_map.get("signup_completed", 0),
            }

            return {"days": days, "steps": steps, "friction": friction}
        finally:
            conn.close()

    def _get_pages_sync(self, days: int) -> Dict[str, Any]:
        self.ensure_schema()
        since = self._window_start(days)
        conn = self._connect()
        try:
            pv_rows = conn.execute(
                """
                SELECT
                    path,
                    COUNT(*) AS views,
                    COUNT(DISTINCT anonymous_id) AS unique_visitors
                FROM analytics_events
                WHERE (event_type = 'page' OR event_name = 'page_viewed')
                  AND server_ts >= ?
                  AND path NOT LIKE '/admin%'
                GROUP BY path
                ORDER BY views DESC
                LIMIT 25
                """,
                (since,),
            ).fetchall()

            eng_rows = conn.execute(
                """
                SELECT path, properties_json
                FROM analytics_events
                WHERE event_name = 'page_engagement'
                  AND server_ts >= ?
                  AND path NOT LIKE '/admin%'
                """,
                (since,),
            ).fetchall()

            eng_stats: Dict[str, Dict[str, List[float]]] = {}
            for r in eng_rows:
                p_path = r["path"] or "/"
                try:
                    props = json.loads(r["properties_json"] or "{}")
                except Exception:
                    props = {}
                bucket = eng_stats.setdefault(p_path, {"dur": [], "scroll": []})
                dur = float(props.get("duration_ms") or 0)
                if 0 < dur <= 1800000:
                    bucket["dur"].append(dur / 1000.0)
                scroll = props.get("max_scroll_pct")
                if isinstance(scroll, (int, float)) and 0 <= scroll <= 100:
                    bucket["scroll"].append(float(scroll))

            exit_rows = conn.execute(
                """
                SELECT exit_path, COUNT(*) AS exits
                FROM analytics_sessions
                WHERE started_at >= ? AND exit_path IS NOT NULL AND exit_path != ''
                GROUP BY exit_path
                ORDER BY exits DESC
                LIMIT 10
                """,
                (since,),
            ).fetchall()
            exit_map = {r["exit_path"]: int(r["exits"]) for r in exit_rows}

            pages = []
            for r in pv_rows:
                p_path = r["path"] or "/"
                st = eng_stats.get(p_path, {"dur": [], "scroll": []})
                avg_time = round(sum(st["dur"]) / len(st["dur"]), 1) if st["dur"] else 0.0
                avg_scroll = round(sum(st["scroll"]) / len(st["scroll"]), 1) if st["scroll"] else 0.0
                pages.append(
                    {
                        "path": p_path,
                        "views": int(r["views"]),
                        "unique_visitors": int(r["unique_visitors"]),
                        "avg_time_sec": avg_time,
                        "avg_scroll_pct": avg_scroll,
                        "exits": exit_map.get(p_path, 0),
                    }
                )

            return {"days": days, "pages": pages}
        finally:
            conn.close()

    def _get_products_sync(self, days: int) -> Dict[str, Any]:
        self.ensure_schema()
        since = self._window_start(days)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT event_name, properties_json
                FROM analytics_events
                WHERE event_name IN ('product_viewed', 'cart_item_added', 'order_completed')
                  AND server_ts >= ?
                """,
                (since,),
            ).fetchall()

            products: Dict[str, Dict[str, Any]] = {}

            def ensure_prod(pid: str, name: str = "") -> Dict[str, Any]:
                if pid not in products:
                    products[pid] = {
                        "product_id": pid,
                        "name": name or f"Product #{pid}",
                        "views": 0,
                        "add_to_cart": 0,
                        "purchases": 0,
                        "revenue": 0.0,
                    }
                elif name and products[pid]["name"].startswith("Product #"):
                    products[pid]["name"] = name
                return products[pid]

            for r in rows:
                ev = r["event_name"]
                try:
                    props = json.loads(r["properties_json"] or "{}")
                except Exception:
                    props = {}

                if ev in ("product_viewed", "cart_item_added"):
                    pid = str(props.get("product_id") or "").strip()
                    if not pid:
                        continue
                    item = ensure_prod(pid, str(props.get("name") or props.get("product_name") or ""))
                    if ev == "product_viewed":
                        item["views"] += 1
                    else:
                        item["add_to_cart"] += int(props.get("quantity") or 1)
                elif ev == "order_completed":
                    items = props.get("items") or []
                    if isinstance(items, list):
                        for it in items:
                            if not isinstance(it, dict):
                                continue
                            pid = str(it.get("product_id") or "").strip()
                            if not pid:
                                continue
                            qty = int(it.get("quantity") or 1)
                            unit_p = float(it.get("unit_price") or it.get("price") or 0.0)
                            item = ensure_prod(pid, str(it.get("product_name") or it.get("name") or ""))
                            item["purchases"] += qty
                            item["revenue"] = round(item["revenue"] + (unit_p * qty), 2)

            ranked = sorted(
                products.values(),
                key=lambda x: (x["purchases"], x["add_to_cart"], x["views"]),
                reverse=True,
            )[:25]
            for p in ranked:
                p["view_to_cart_pct"] = round((p["add_to_cart"] / p["views"]) * 100, 1) if p["views"] else 0.0

            return {"days": days, "products": ranked}
        finally:
            conn.close()

    def _get_acquisition_sync(self, days: int) -> Dict[str, Any]:
        self.ensure_schema()
        since = self._window_start(days)
        conn = self._connect()
        try:
            referrers = conn.execute(
                """
                SELECT COALESCE(referrer, 'Direct') AS name, COUNT(*) AS sessions,
                       COALESCE(SUM(converted), 0) AS orders
                FROM analytics_sessions
                WHERE started_at >= ?
                GROUP BY COALESCE(referrer, 'Direct')
                ORDER BY sessions DESC
                LIMIT 10
                """,
                (since,),
            ).fetchall()

            utms = conn.execute(
                """
                SELECT
                    COALESCE(utm_source, '(none)') AS source,
                    COALESCE(utm_medium, '(none)') AS medium,
                    COALESCE(utm_campaign, '(none)') AS campaign,
                    COUNT(*) AS sessions,
                    COALESCE(SUM(converted), 0) AS orders,
                    COALESCE(SUM(revenue), 0.0) AS revenue
                FROM analytics_sessions
                WHERE started_at >= ?
                  AND (utm_source IS NOT NULL OR utm_medium IS NOT NULL OR utm_campaign IS NOT NULL)
                GROUP BY source, medium, campaign
                ORDER BY sessions DESC
                LIMIT 15
                """,
                (since,),
            ).fetchall()

            devices = conn.execute(
                """
                SELECT COALESCE(device_type, 'desktop') AS name, COUNT(*) AS count
                FROM analytics_sessions
                WHERE started_at >= ?
                GROUP BY COALESCE(device_type, 'desktop')
                ORDER BY count DESC
                """,
                (since,),
            ).fetchall()

            browsers = conn.execute(
                """
                SELECT COALESCE(browser, 'Other') AS name, COUNT(*) AS count
                FROM analytics_sessions
                WHERE started_at >= ?
                GROUP BY COALESCE(browser, 'Other')
                ORDER BY count DESC
                LIMIT 6
                """,
                (since,),
            ).fetchall()

            return {
                "days": days,
                "referrers": [dict(r) for r in referrers],
                "campaigns": [
                    {
                        **dict(u),
                        "revenue": round(float(u["revenue"] or 0.0), 2),
                    }
                    for u in utms
                ],
                "devices": [dict(d) for d in devices],
                "browsers": [dict(b) for b in browsers],
            }
        finally:
            conn.close()

    def _get_telemetry_sync(self, days: int) -> Dict[str, Any]:
        self.ensure_schema()
        since = self._window_start(days)
        conn = self._connect()
        try:
            vital_rows = conn.execute(
                """
                SELECT properties_json
                FROM analytics_events
                WHERE event_type = 'vital' AND server_ts >= ?
                """,
                (since,),
            ).fetchall()

            metrics: Dict[str, List[float]] = {"LCP": [], "INP": [], "CLS": [], "TTFB": []}
            for r in vital_rows:
                try:
                    props = json.loads(r["properties_json"] or "{}")
                    name = str(props.get("metric") or "").upper()
                    val = float(props.get("value"))
                    if name in metrics:
                        metrics[name].append(val)
                except Exception:
                    pass

            vitals_summary = {}
            for k, vals in metrics.items():
                if not vals:
                    vitals_summary[k] = {"p75": None, "samples": 0}
                else:
                    s = sorted(vals)
                    idx = min(len(s) - 1, int(0.75 * (len(s) - 1)))
                    vitals_summary[k] = {
                        "p75": round(s[idx], 3 if k == "CLS" else 0),
                        "samples": len(s),
                    }

            err_rows = conn.execute(
                """
                SELECT event_name, path, properties_json, server_ts
                FROM analytics_events
                WHERE event_type = 'error' AND server_ts >= ?
                ORDER BY id DESC
                LIMIT 25
                """,
                (since,),
            ).fetchall()

            errors = []
            for er in err_rows:
                try:
                    props = json.loads(er["properties_json"] or "{}")
                except Exception:
                    props = {}
                errors.append(
                    {
                        "event_name": er["event_name"],
                        "path": er["path"],
                        "message": props.get("message") or props.get("endpoint") or "Unknown error",
                        "status": props.get("status"),
                        "server_ts": er["server_ts"],
                    }
                )

            return {
                "days": days,
                "vitals": vitals_summary,
                "error_count": len(errors),
                "recent_errors": errors,
            }
        finally:
            conn.close()

    def _get_live_sync(self, minutes: int = 15) -> Dict[str, Any]:
        self.ensure_schema()
        since = (utc_now() - timedelta(minutes=minutes)).isoformat()
        conn = self._connect()
        try:
            active_row = conn.execute(
                """
                SELECT COUNT(*) AS active_sessions, COUNT(DISTINCT anonymous_id) AS active_visitors
                FROM analytics_sessions
                WHERE last_seen_at >= ?
                """,
                (since,),
            ).fetchone()

            recent_events = conn.execute(
                """
                SELECT event_name, event_type, path, user_id, source, server_ts, properties_json
                FROM analytics_events
                ORDER BY id DESC
                LIMIT 25
                """
            ).fetchall()

            return {
                "window_minutes": minutes,
                "active_sessions": int(active_row["active_sessions"] or 0),
                "active_visitors": int(active_row["active_visitors"] or 0),
                "recent_events": [
                    {
                        "event_name": r["event_name"],
                        "event_type": r["event_type"],
                        "path": r["path"],
                        "user_id": r["user_id"],
                        "source": r["source"],
                        "server_ts": r["server_ts"],
                        "properties": json.loads(r["properties_json"] or "{}"),
                    }
                    for r in recent_events
                ],
            }
        finally:
            conn.close()

    async def get_overview(self, days: int = 30) -> Dict[str, Any]:
        return await asyncio.to_thread(self._get_overview_sync, days)

    async def get_funnel(self, days: int = 30) -> Dict[str, Any]:
        return await asyncio.to_thread(self._get_funnel_sync, days)

    async def get_pages(self, days: int = 30) -> Dict[str, Any]:
        return await asyncio.to_thread(self._get_pages_sync, days)

    async def get_products(self, days: int = 30) -> Dict[str, Any]:
        return await asyncio.to_thread(self._get_products_sync, days)

    async def get_acquisition(self, days: int = 30) -> Dict[str, Any]:
        return await asyncio.to_thread(self._get_acquisition_sync, days)

    async def get_telemetry(self, days: int = 30) -> Dict[str, Any]:
        return await asyncio.to_thread(self._get_telemetry_sync, days)

    async def get_live(self, minutes: int = 15) -> Dict[str, Any]:
        return await asyncio.to_thread(self._get_live_sync, minutes)


analytics_service = AnalyticsService()
