"""Incremental source polling and durable one-way delivery of sanitized snapshots."""
from __future__ import annotations

import ipaddress
import json
import os
import queue
import socket
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .db import CortexDB, resolve_db_path
from .ingest import run_sync


class HubUnavailable(Exception):
    """Connection or service failure, never an authorization failure."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_hub_slots = threading.BoundedSemaphore(4)


def hub_json(path, payload):
    # urllib's timeout covers idle socket time, not a slowly streaming peer.
    # Bound caller latency and the number of in-flight reads/writes in either case.
    if not _hub_slots.acquire(blocking=False):
        raise HubUnavailable("hub transport busy")
    done = queue.Queue(maxsize=1)
    def send_once():
        try:
            done.put((True,_hub_request(path,payload)))
        except Exception as exc:
            done.put((False,exc))
        finally:
            _hub_slots.release()
    threading.Thread(target=send_once,daemon=True,name="cortex-hub-request").start()
    try:
        ok, value = done.get(timeout=2.5)
    except queue.Empty:
        raise HubUnavailable("hub deadline reached") from None
    if not ok:
        raise value
    return value


def _hub_request(path, payload):
    url = os.environ["ATLAS_CORTEX_HUB_URL"].rstrip("/")
    parsed = urlsplit(url)
    token = os.environ.get("ATLAS_CORTEX_HUB_TOKEN", "")
    host = parsed.hostname or ""
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host.lower() == "localhost"
    if (not host or parsed.scheme not in {"http","https"} or parsed.username is not None or
        parsed.password is not None or parsed.query or parsed.fragment or
        (not local and (parsed.scheme != "https" or not token))):
        raise ValueError("hub requires credential-free URL and HTTPS with bearer authentication outside loopback")
    headers = {"Content-Type": "application/json", "Accept":"application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if api_token := os.environ.get("ATLAS_CORTEX_HUB_API_TOKEN"):
        headers["X-Atlas-Api-Token"] = api_token
    req = Request(url + path, data=json.dumps(payload, ensure_ascii=False).encode(), headers=headers)
    # Do not send transcripts or credentials through ambient HTTP proxies.
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req,timeout=2.5) as resp:
            raw = resp.read(16*1024*1024+1)
            if len(raw)>16*1024*1024:
                raise ValueError("hub reply exceeds limit")
            return json.loads(raw)
    except HTTPError as exc:
        if exc.code in (502,503,504):
            raise HubUnavailable("hub temporarily unavailable") from None
        raise ValueError(f"hub rejected request (HTTP {exc.code})") from None
    except (URLError, ConnectionError, socket.timeout) as exc:
        raise HubUnavailable("hub connection unavailable") from None


def _snapshot(db, sid):
    # One short read transaction guarantees a consistent revision, including sessions >2000 events.
    with db.conn:
        db.conn.execute("BEGIN")
        row = db.conn.execute("SELECT revision FROM cortex_outbox WHERE session_id=?", (sid,)).fetchone()
        if not row:
            return None, None
        obj = db.get_session_detail(sid, event_limit=2000)
        if not obj:
            return None, None
        events = obj["events"]
        while len(events)<obj["event_count"]:
            page = db.get_session_detail(sid, event_limit=2000, offset=len(events))["events"]
            if not page:
                raise ValueError("incomplete local snapshot")
            events.extend(page)
        return row[0], obj


def flush_outbox(db, stop=None, max_items=24):
    if not os.environ.get("ATLAS_CORTEX_HUB_URL"):
        return
    error, success = "", 0.
    rows = db.conn.execute("SELECT session_id FROM cortex_outbox ORDER BY rowid LIMIT ?",(max_items,)).fetchall()
    for row in rows:
        if stop is not None and stop.is_set():
            break
        try:
            revision, item = _snapshot(db,row[0])
            if item is None:
                continue
            result = hub_json("/api/cortex/ingest/sessions", {"sessions":[item]})
            if not isinstance(result,dict) or result.get("ok") is not True or (
                result.get("sessions_ingested",0) + result.get("sessions_skipped",0) != 1):
                raise ValueError("hub did not acknowledge snapshot")
            receipts = result.get("receipts")
            if not isinstance(receipts,list) or len(receipts) != 1 or not isinstance(receipts[0],dict):
                raise ValueError("missing v2 snapshot receipt")
            receipt = receipts[0]
            if (receipt.get("session_id") != item["session_id"] or receipt.get("device_id") != item["device_id"] or
                    not isinstance(receipt.get("updated_at"), (float,int)) or not isinstance(receipt.get("event_count"),int)
                    or not receipt["updated_at"] >= item["updated_at"] or receipt["event_count"] < len(item["events"])):
                raise ValueError("hub snapshot identity or watermark mismatch")
            with db.conn:
                db.conn.execute("DELETE FROM cortex_outbox WHERE session_id=? AND revision=?", (row[0],revision))
            success = time.time()
        except (OSError,ValueError,HubUnavailable,TypeError) as exc:
            error = "snapshot not acknowledged: " + type(exc).__name__
            break
    now = time.time()
    pending = db.conn.execute("SELECT count(*) FROM cortex_outbox").fetchone()[0]
    with db.conn:
        db.conn.execute("""INSERT INTO sync_health(source_agent,hub_last_push_at,hub_last_error,hub_error_since,pending_push_count)
            VALUES('hub',?,?,?,?) ON CONFLICT(source_agent) DO UPDATE SET
            hub_last_push_at=CASE WHEN excluded.hub_last_push_at>0 THEN excluded.hub_last_push_at ELSE hub_last_push_at END,
            hub_error_since=CASE WHEN excluded.hub_last_error='' THEN 0 WHEN hub_error_since>0 AND excluded.hub_last_push_at=0
                THEN hub_error_since ELSE excluded.hub_error_since END,
            hub_last_error=excluded.hub_last_error,pending_push_count=excluded.pending_push_count""",
            (success,error,now if error else 0,pending))


_scan_lock = threading.Lock()
_active = {}


def _scan(db, min_interval_sec=5., max_sessions=120):
    # A single SQLite clock covers separate stdio, REST and daemon processes.
    now = time.time()
    with db.conn:
        changed = db.conn.execute("""INSERT INTO cortex_scan_clock VALUES(1,?) ON CONFLICT(singleton)
            DO UPDATE SET started=excluded.started WHERE started<=? OR started>?""",
            (now, now-min_interval_sec, now)).rowcount
    if changed:
        return run_sync(db,max_per_agent=max_sessions)
    return {"debounced":True}


def ensure_fresh_sync(db, min_interval_sec=5.0, budget_ms=800):
    """The waiting reader never shares a connection with a slow file parser."""
    path = str(Path(db.db_path).resolve())
    with _scan_lock:
        thread = _active.get(path)
        if thread is None:
            def worker():
                try:
                    with closing(CortexDB(path)) as conn:
                        _scan(conn,min_interval_sec,max_sessions=8)
                except Exception:
                    # The prior snapshot is still safe to read even during a migration/lock.
                    pass
                finally:
                    with _scan_lock:
                        _active.pop(path,None)
            thread = threading.Thread(target=worker,daemon=True,name="cortex-fresh")
            _active[path] = thread
            thread.start()
    thread.join(max(0,budget_ms)/1000)
    return {"completed":not thread.is_alive()}


def run_nightly(db, local_time=None):
    """Offline only; the hub/standalone host runs each local night, never the spoke."""
    from datetime import datetime
    clock = local_time or datetime.now().astimezone()
    if os.getenv("ATLAS_CORTEX_HUB_URL") or clock.hour >= 6:
        return False
    now = time.time()
    day = clock.date().isoformat()
    with db.conn:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS cortex_nightly(day TEXT PRIMARY KEY,
            attempted REAL NOT NULL, complete INTEGER NOT NULL DEFAULT 0)""")
        changed = db.conn.execute("""INSERT INTO cortex_nightly(day,attempted) VALUES(?,?)
            ON CONFLICT(day) DO UPDATE SET attempted=excluded.attempted
            WHERE complete=0 AND attempted<?""",(day,now,now-3600)).rowcount
    if not changed:
        return False
    from .dream_engine import generate_dream
    from .living_profile import synthesize_living_profile
    generate_dream(db)
    synthesize_living_profile(db)
    if os.getenv("ATLAS_CORTEX_AUTO_BACKUP") == "1":
        try:
            from .cold_backup import create_cold_backup
            create_cold_backup(db.db_path)
        except Exception:
            pass
    with db.conn:
        db.conn.execute("UPDATE cortex_nightly SET complete=1 WHERE day=?",(day,))
    return True


class CortexSyncDaemon:
    def __init__(self,db_path=None,interval_sec=60.0):
        self.db_path = db_path or resolve_db_path()
        self.interval = max(1.,float(interval_sec))
        self._stop = threading.Event()
        self.thread = None

    def run_once(self):
        with closing(CortexDB(self.db_path)) as db:
            result = _scan(db,min_interval_sec=0.)
            flush_outbox(db,self._stop)
            return {"sync":result,"health":db.get_sync_health()}

    def run(self):
        while not self._stop.is_set():
            try:
                with closing(CortexDB(self.db_path)) as db:
                    _scan(db)
                    flush_outbox(db,self._stop)
                    run_nightly(db)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("Cortex sync cycle failed: %s",type(exc).__name__)
            if self._stop.wait(self.interval):
                break

    def start(self):
        if not self.thread or not self.thread.is_alive():
            self._stop.clear()
            self.thread = threading.Thread(target=self.run,daemon=True,name="cortex-sync")
            self.thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self.thread:
            self.thread.join(timeout=3.0)


if __name__ == "__main__":
    try:
        CortexSyncDaemon().run()
    except KeyboardInterrupt:
        pass
