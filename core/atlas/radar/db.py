"""Radar owns a separate WAL database. No Cortex imports or schema mutations."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from .models import RadarItem, RadarSourceConfig, SourceHealth, utcnow


_CREDENTIAL_PARAM = re.compile(r"token|auth|secret|credential|password|signature|api.?key|^key$|^sig$|session|^code$|cookie", re.I)


def canonicalize_url(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > 4096 or any(ord(c) < 33 for c in raw) or "\\" in raw:
        return ""
    try:
        p = urlsplit(raw)
        if p.scheme not in ("http", "https") or not p.hostname or p.username is not None or p.password is not None:
            return ""
        host = p.hostname.encode("idna").decode().lower()
        if ":" in host:
            host = f"[{host}]"
        if p.port and p.port != (443 if p.scheme == "https" else 80):
            host += f":{p.port}"
        pairs = parse_qsl(p.query, keep_blank_values=True, max_num_fields=128)
        if any(_CREDENTIAL_PARAM.search(k) for k, _ in pairs):
            return ""
        parts = [(k, v) for k, v in pairs
                 if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid", "mc_eid", "mc_cid"}]
        return urlunsplit((p.scheme, host, p.path or "/", urlencode(parts), ""))
    except (TypeError, UnicodeError, ValueError):
        return ""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS radar_sources(id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
 category TEXT NOT NULL,enabled INTEGER NOT NULL,poll_interval_sec INTEGER NOT NULL,config_json TEXT NOT NULL,requires_auth INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS radar_items(id TEXT PRIMARY KEY,source_id TEXT NOT NULL,platform TEXT NOT NULL,external_id TEXT NOT NULL,
 url TEXT NOT NULL,canonical_url TEXT NOT NULL,title TEXT NOT NULL,summary TEXT NOT NULL,author TEXT NOT NULL,
 published_at TEXT NOT NULL,fetched_at TEXT NOT NULL,metrics_json TEXT NOT NULL,tags TEXT NOT NULL,cluster_id TEXT,
 score REAL DEFAULT 0,priority TEXT DEFAULT 'P2',matched_rules TEXT DEFAULT '[]',is_read INTEGER DEFAULT 0,
 is_starred INTEGER DEFAULT 0,is_dismissed INTEGER DEFAULT 0,saved_to_cortex INTEGER DEFAULT 0,notified_at TEXT,
 score_reasons TEXT DEFAULT '[]',category TEXT DEFAULT '',suppressed INTEGER DEFAULT 0,
 UNIQUE(source_id,external_id),UNIQUE(source_id,canonical_url));
CREATE INDEX IF NOT EXISTS radar_recent ON radar_items(published_at);
CREATE INDEX IF NOT EXISTS radar_by_cluster ON radar_items(cluster_id);
CREATE VIRTUAL TABLE IF NOT EXISTS radar_items_fts USING fts5(id UNINDEXED,title,summary);
CREATE TRIGGER IF NOT EXISTS radar_fts_insert AFTER INSERT ON radar_items BEGIN
 INSERT INTO radar_items_fts(rowid,id,title,summary) VALUES(new.rowid,new.id,new.title,new.summary); END;
CREATE TRIGGER IF NOT EXISTS radar_fts_delete AFTER DELETE ON radar_items BEGIN
 DELETE FROM radar_items_fts WHERE rowid=old.rowid; END;
CREATE TRIGGER IF NOT EXISTS radar_fts_update AFTER UPDATE OF title,summary ON radar_items BEGIN
 UPDATE radar_items_fts SET title=new.title,summary=new.summary WHERE rowid=old.rowid; END;
CREATE TABLE IF NOT EXISTS radar_clusters(id TEXT PRIMARY KEY,title TEXT NOT NULL,url TEXT NOT NULL,first_seen_at TEXT NOT NULL,
 last_seen_at TEXT NOT NULL,platforms TEXT DEFAULT '[]',source_count INTEGER DEFAULT 0,item_count INTEGER DEFAULT 0,
 mention_velocity TEXT DEFAULT '{}',score REAL DEFAULT 0,priority TEXT DEFAULT 'P2',score_reasons TEXT DEFAULT '[]',
 tags TEXT DEFAULT '[]',matched_rules TEXT DEFAULT '[]',category TEXT DEFAULT '',representative_item_id TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS radar_rules(id TEXT PRIMARY KEY,rules_text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS radar_source_health(source_id TEXT PRIMARY KEY REFERENCES radar_sources(id) ON DELETE CASCADE,
 status TEXT NOT NULL,last_attempt_at TEXT,last_success_at TEXT,last_error TEXT,consecutive_failures INTEGER,items_fetched INTEGER);
CREATE TABLE IF NOT EXISTS radar_retry(source_id TEXT PRIMARY KEY REFERENCES radar_sources(id) ON DELETE CASCADE, not_before REAL NOT NULL);
CREATE TABLE IF NOT EXISTS radar_briefs(window_hours INTEGER PRIMARY KEY,generated_at TEXT NOT NULL,mode TEXT NOT NULL,points TEXT NOT NULL);
"""


class RadarDB:
    def __init__(self, path=None):
        from .sources.registry import default_sources

        root = Path(os.getenv("ATLAS_DATA_DIR") or Path(__file__).resolve().parents[3] / "data")
        self.path = Path(path or os.getenv("ATLAS_RADAR_DB_PATH") or root / "radar" / "radar.db")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as c:
            names = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if any(not n.startswith(("radar_", "sqlite_")) for n in names):
                raise ValueError("not_a_radar_database")
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(_SCHEMA)
        with self.transaction() as c:
            if c.execute("PRAGMA user_version").fetchone()[0] == 0:
                if not c.execute("SELECT 1 FROM radar_sources LIMIT 1").fetchone():
                    for src in default_sources():
                        self._save_source(c, src)
                c.execute("PRAGMA user_version=1")

    @contextmanager
    def connect(self):
        c = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=5000")
            yield c
        finally:
            c.close()

    @contextmanager
    def transaction(self):
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            with c:
                yield c

    @staticmethod
    def _save_source(c, src):
        from .sources.registry import validate_source
        validate_source(src)
        d = asdict(src)
        d["config_json"] = json.dumps(d["config_json"], ensure_ascii=False)
        c.execute("""INSERT INTO radar_sources VALUES(:id,:name,:kind,:category,:enabled,:poll_interval_sec,:config_json,:requires_auth)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,kind=excluded.kind,category=excluded.category,
            enabled=excluded.enabled,poll_interval_sec=excluded.poll_interval_sec,config_json=excluded.config_json,
            requires_auth=excluded.requires_auth""", d)

    def save_source(self, src: RadarSourceConfig):
        with self.transaction() as c:
            self._save_source(c, src)

    def delete_source(self, source_id):
        with self.transaction() as c:
            return bool(c.execute("DELETE FROM radar_sources WHERE id=?", (source_id,)).rowcount)

    @staticmethod
    def _source(row):
        if row is None:
            return None
        d = dict(row)
        d.update(config_json=json.loads(d["config_json"]), enabled=bool(d["enabled"]), requires_auth=bool(d["requires_auth"]))
        return RadarSourceConfig(**d)

    def list_sources(self):
        with self.connect() as c:
            return [self._source(row) for row in c.execute("SELECT * FROM radar_sources ORDER BY id")]

    def get_source(self, source_id):
        with self.connect() as c:
            return self._source(c.execute("SELECT * FROM radar_sources WHERE id=?", (source_id,)).fetchone())

    def upsert_items(self, items: list[RadarItem]) -> list[str]:
        ids = []
        with self.transaction() as c:
            for item in items:
                url = canonicalize_url(item.url)
                if not url or not item.external_id or not item.title:
                    continue
                # Same story on different sources remains distinct evidence for B's clustering.
                row = c.execute("""SELECT id FROM radar_items WHERE source_id=? AND
                    (external_id=? OR canonical_url=?) ORDER BY (external_id=?) DESC LIMIT 1""",
                    (item.source_id, item.external_id, url, item.external_id)).fetchone()
                key = row["id"] if row else item.id or uuid4().hex
                metrics = json.dumps(item.metrics_json, allow_nan=False)
                if row:
                    c.execute("UPDATE radar_items SET metrics_json=?,title=?,summary=?,author=? WHERE id=?",
                              (metrics, item.title, item.summary, item.author, key))
                else:
                    c.execute("""INSERT INTO radar_items(id,source_id,platform,external_id,url,canonical_url,title,summary,
                        author,published_at,fetched_at,metrics_json,tags,category) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (key,item.source_id,item.platform,item.external_id,url,url,item.title,item.summary,item.author,
                         item.published_at,item.fetched_at,metrics,json.dumps(item.tags),item.category))
                ids.append(key)
        return ids

    def upsert_item(self, item):
        ids = self.upsert_items([item])
        if not ids:
            raise ValueError("invalid_item")
        return ids[0]

    def search_ids(self, q):
        words = re.findall(r"[^\W_]+", q[:200], re.UNICODE)[:12]
        if not words:
            return []
        with self.connect() as c:
            match = " AND ".join('"' + w + '"*' for w in words)
            return [r[0] for r in c.execute("SELECT id FROM radar_items_fts WHERE radar_items_fts MATCH ? ORDER BY rank LIMIT 1000", (match,))]

    def list_health(self):
        with self.connect() as c:
            return [SourceHealth(**dict(r)) for r in c.execute("SELECT * FROM radar_source_health ORDER BY source_id")]

    def retry_until(self, source_id):
        with self.connect() as c:
            row = c.execute("SELECT not_before FROM radar_retry WHERE source_id=?", (source_id,)).fetchone()
            return row[0] if row else 0

    def record_health(self, source_id, status, count=0, error="", retry_until=0):
        now = utcnow()
        with self.transaction() as c:
            if not c.execute("SELECT 1 FROM radar_sources WHERE id=?", (source_id,)).fetchone():
                return
            if retry_until:
                c.execute("INSERT INTO radar_retry VALUES(?,?) ON CONFLICT(source_id) DO UPDATE SET not_before=excluded.not_before",
                          (source_id, retry_until))
            c.execute("""INSERT INTO radar_source_health VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(source_id) DO UPDATE SET status=excluded.status,last_attempt_at=excluded.last_attempt_at,
                last_success_at=COALESCE(excluded.last_success_at,radar_source_health.last_success_at),
                last_error=excluded.last_error,consecutive_failures=CASE WHEN excluded.status='error'
                THEN radar_source_health.consecutive_failures+1 ELSE 0 END,items_fetched=excluded.items_fetched""",
                (source_id,status,now,now if status=="ok" else None,error,int(status=="error"),count))
