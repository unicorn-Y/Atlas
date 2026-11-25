"""Derived search index over the memory library (rebuildable from the Markdown files).

Ported from OpenClaw memory-core:
- ``tokenize`` follows ``extensions/memory-core/src/memory/tokenize.ts`` (words, plus
  bigrams only inside runs of CJK characters), so two-character Chinese words such as
  "老王" or "面试" are searchable; SQLite's trigram tokenizer alone cannot match them.
- the provenance columns follow ``memory-schema-provenance.ts``: ``origin_class`` is set
  by code from the entry's source, never by the model, and unknown provenance is
  ``untrusted``.
- ranking is relevance x recency decay (30-day half-life for diary pages only) x importance.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import math
import os
import re
import sqlite3
import struct
import threading
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog

from .store import (
    DIARY,
    EPISODES,
    SRC_DREAM,
    SRC_EDITED,
    SRC_EPISODE,
    SRC_SAID,
    SRC_SELF,
    MemoryStore,
    Page,
    is_expired,
)

_CJK = r"぀-ゟ゠-ヿ㐀-䶿一-鿿가-힯"
_CJK_RUN = re.compile(f"[{_CJK}]+")
_WORD = re.compile(r"[^\W_][\w]*", re.UNICODE)
HALF_LIFE_DAYS = 30.0
log = structlog.get_logger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, sha TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS items (
  rowid INTEGER PRIMARY KEY,
  id TEXT NOT NULL,
  path TEXT NOT NULL,
  kind TEXT NOT NULL,            -- fact | diary
  bucket TEXT NOT NULL,          -- current | history | diary
  text TEXT NOT NULL,
  key TEXT, src TEXT, at TEXT, until TEXT, quote TEXT, mode TEXT,
  ref TEXT,
  importance INTEGER NOT NULL DEFAULT 5,
  trigger TEXT,
  tokens TEXT NOT NULL,
  origin_class TEXT NOT NULL CHECK (origin_class IN ('owner','agent','untrusted','system','episode')),
  observed_at TEXT,
  scope TEXT NOT NULL DEFAULT 'global'
);
CREATE INDEX IF NOT EXISTS items_path ON items(path);
CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(body, tokenize='trigram');
"""


def tokenize(text: str) -> set[str]:
    lower = (text or "").casefold()
    tokens = set(_WORD.findall(_CJK_RUN.sub(" ", lower)))
    for run in _CJK_RUN.findall(lower):
        if len(run) == 1:
            tokens.add(run)
        tokens.update(run[i - 1:i + 1] for i in range(1, len(run)))
    return tokens


def origin_class(src: str) -> str:
    if src == SRC_EPISODE:
        return "episode"
    if src in (SRC_SAID, SRC_EDITED):
        return "owner"
    if src == SRC_DREAM:
        return "system"
    if src:
        return "agent"
    return "untrusted"


def _diary_blocks(text: str) -> list[tuple[str, str]]:
    """Split a diary page into (heading, body) blocks at each ``## HH:MM`` heading."""
    blocks: list[tuple[str, str]] = []
    head, body = "", []
    for raw in text.splitlines():
        if raw.startswith("## "):
            if body:
                blocks.append((head, "\n".join(body).strip()))
            head, body = raw[3:].strip(), []
        elif not raw.startswith("# "):
            body.append(raw)
    if body and "\n".join(body).strip():
        blocks.append((head, "\n".join(body).strip()))
    return blocks


class MemoryIndex:
    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.path = store.root / ".index.sqlite"
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        self._idf_cache: tuple[int, dict[str, float]] | None = None
        self._embedding_task: Any = None
        self._embedding_state = "building"
        self._event_loop: asyncio.AbstractEventLoop | None = None
        self._embedding_lock = threading.Lock()
        self._embedding_thread: threading.Thread | None = None
        self._vector_cache: dict[str, list[dict[str, Any]]] = {}
        self._vector_matrix_cache: dict[tuple[str, int], tuple[list[dict[str, Any]], Any, Any]] | None = None
        self._entities_cache: list[tuple[str, list[str]]] | None = None
        # Lifecycle: the embedding worker must be stoppable and the sqlite
        # handle closable (with a WAL checkpoint) on service shutdown. ``_closed``
        # also keeps a late embedding thread from silently reopening the index
        # after shutdown and resurrecting forgotten rows.
        self._stop_event = threading.Event()
        self._closed = False

    def _conn(self) -> sqlite3.Connection:
        # Creation/migration touches the shared connection, so serialise it.
        # RLock keeps the many ``with self._lock: ... self._conn()`` callers working.
        with self._lock:
            return self._open_conn_locked()

    def _open_conn_locked(self) -> sqlite3.Connection:
        if self._db is None:
            if self._closed:
                raise RuntimeError("memory index is closed; call resume() first")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, check_same_thread=False)
            db.row_factory = sqlite3.Row
            # The index is written both by the foreground sync() and by the
            # background embedding thread. WAL + a real busy timeout let those
            # writers interleave instead of failing with "database is locked".
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA busy_timeout = 5000")
            # Derived rows are the search copy of user text; overwrite deleted
            # cells so a forgotten phrase cannot be scraped out of free pages.
            db.execute("PRAGMA secure_delete = ON")
            db.executescript(_SCHEMA)
            schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='items'").fetchone()[0]
            if "'episode'" not in schema:
                db.executescript("""
                    ALTER TABLE items RENAME TO items_old;
                    CREATE TABLE items_new (
                      rowid INTEGER PRIMARY KEY, id TEXT NOT NULL, path TEXT NOT NULL,
                      kind TEXT NOT NULL, bucket TEXT NOT NULL, text TEXT NOT NULL,
                      key TEXT, src TEXT, at TEXT, until TEXT, quote TEXT, mode TEXT, ref TEXT,
                      importance INTEGER NOT NULL DEFAULT 5, trigger TEXT, tokens TEXT NOT NULL,
                      origin_class TEXT NOT NULL CHECK (origin_class IN ('owner','agent','untrusted','system','episode')),
                      observed_at TEXT,
                      scope TEXT NOT NULL DEFAULT 'global'
                    );
                    INSERT INTO items_new(id,path,kind,bucket,text,key,src,at,until,quote,mode,
                      importance,trigger,tokens,origin_class,observed_at)
                    SELECT id,path,kind,bucket,text,key,src,at,until,quote,mode,
                      importance,trigger,tokens,origin_class,observed_at FROM items_old;
                    DROP TABLE items_old;
                    ALTER TABLE items_new RENAME TO items;
                    CREATE INDEX IF NOT EXISTS items_path ON items(path);
                """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(items)")}
            if "ref" not in columns:
                db.execute("ALTER TABLE items ADD COLUMN ref TEXT")
            if "scope" not in columns:
                db.execute("ALTER TABLE items ADD COLUMN scope TEXT NOT NULL DEFAULT 'global'")
            db.execute("CREATE INDEX IF NOT EXISTS items_scope ON items(scope)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS vectors("
                "id TEXT PRIMARY KEY, dim INTEGER NOT NULL, vec BLOB NOT NULL, text_hash TEXT NOT NULL)"
            )
            self._db = db
        return self._db

    # ---------- sync ----------
    def _invalidate_caches(self) -> None:
        """Drop every in-memory derivation of the index in one place.

        Sync, rebuild and forget all change what the index means; a caller that
        forgets one of these caches hands a forgotten row back to the next
        search (``_vector_cache`` is keyed by query and would survive a delete
        untouched). Keeping the list here means a future cache has one place to
        register instead of three branches to remember.
        """
        self._idf_cache = None
        self._vector_cache.clear()
        self._vector_matrix_cache = None
        self._entities_cache = None

    def sync(self) -> int:
        """Re-index every file whose content hash changed; drop vanished files."""
        with self._lock:
            db = self._conn()
            known = {row["path"]: row["sha"] for row in db.execute("SELECT path, sha FROM files")}
            present = self.store.pages() + self.store.diary_pages()
            changed = 0
            for rel in present:
                try:
                    raw = (self.store.root / rel).read_bytes()
                except OSError:
                    continue
                sha = hashlib.sha1(raw).hexdigest()
                if known.get(rel) == sha:
                    continue
                self._reindex(db, rel, raw.decode("utf-8", errors="replace"))
                db.execute("INSERT OR REPLACE INTO files(path, sha) VALUES(?, ?)", (rel, sha))
                changed += 1
            for rel in set(known) - set(present):
                self._drop(db, rel)
                db.execute("DELETE FROM files WHERE path = ?", (rel,))
                changed += 1
            if changed:
                db.commit()
                self._invalidate_caches()
            self._schedule_embeddings()
            return changed

    def rebuild(self) -> None:
        with self._lock:
            db = self._conn()
            # Vectors are keyed by item id, not by path: without this a rebuild
            # keeps embeddings for entries the user already forgot.
            db.executescript(
                "DELETE FROM items; DELETE FROM items_fts; DELETE FROM files; DELETE FROM vectors;"
            )
            db.commit()
            self._invalidate_caches()
        self.sync()

    def forget(self, item_ids: Iterable[str] = (), paths: Iterable[str] = ()) -> dict[str, int]:
        """Purge derived state for forgotten entries, deterministically.

        ``sync()`` only reindexes a page whose content hash changed, so a forget
        that races a sync, or a page whose bytes happen to stay identical, can
        leave the old text in ``items_fts`` and its embedding in ``vectors``.
        This runs under the index lock, deletes by id *and* by path, forgets the
        ``files`` hash (so the next sync re-reads the authoritative page) and
        clears every query cache, including ``_vector_cache``.

        Returns counts for the caller's report/tests.
        """
        ids = {str(item_id) for item_id in item_ids if item_id}
        rels = {str(rel) for rel in paths if rel}
        with self._lock:
            db = self._conn()
            item_rows = 0
            fts_rows = 0
            vector_rows = 0
            for rel in rels:
                dropped = self._drop(db, rel)
                item_rows += dropped["items"]
                fts_rows += dropped["fts"]
                vector_rows += dropped["vectors"]
                db.execute("DELETE FROM files WHERE path = ?", (rel,))
            # An id that already vanished from ``items`` (rebuilt/synced between the
            # page write and this call) still leaves its vector keyed by id.
            for item_id in ids:
                vector_rows += max(0, db.execute("DELETE FROM vectors WHERE id = ?", (item_id,)).rowcount)
            db.commit()
            self._invalidate_caches()
        return {"ids": len(ids), "paths": len(rels), "items": item_rows,
                "fts": fts_rows, "vectors": vector_rows}

    def _drop(self, db: sqlite3.Connection, rel: str) -> dict[str, int]:
        """Delete every derived row for one page; returns what was removed."""
        rows = [row["rowid"] for row in db.execute("SELECT rowid FROM items WHERE path = ?", (rel,))]
        ids = [row["id"] for row in db.execute("SELECT id FROM items WHERE path = ?", (rel,))]
        db.executemany("DELETE FROM items_fts WHERE rowid = ?", [(r,) for r in rows])
        db.executemany("DELETE FROM vectors WHERE id = ?", [(item_id,) for item_id in ids])
        db.execute("DELETE FROM items WHERE path = ?", (rel,))
        return {"items": len(rows), "fts": len(rows), "vectors": len(ids)}

    def _insert(self, db: sqlite3.Connection, row: dict[str, Any]) -> None:
        searchable = " ".join(filter(None, [row.get("search_text") or row["text"],
                                             row.get("quote") or "", row.get("trigger") or ""]))
        row["tokens"] = " ".join(sorted(tokenize(searchable)))
        cur = db.execute(
            "INSERT INTO items(id, path, kind, bucket, text, key, src, at, until, quote, mode, ref,"
            " importance, trigger, tokens, origin_class, observed_at, scope)"
            " VALUES(:id, :path, :kind, :bucket, :text, :key, :src, :at, :until, :quote, :mode, :ref,"
            " :importance, :trigger, :tokens, :origin_class, :observed_at, :scope)",
            {"scope": "global", **row},
        )
        db.execute("INSERT INTO items_fts(rowid, body) VALUES(?, ?)", (cur.lastrowid, searchable))

    def _reindex(self, db: sqlite3.Connection, rel: str, text: str) -> None:
        self._drop(db, rel)
        if rel.startswith(DIARY + "/"):
            day = Path(rel).stem
            for n, (head, body) in enumerate(_diary_blocks(text)):
                mode = "expert" if '"mode":"expert"' in body else ""
                ref_match = re.search(r'"ref":"([^"\\]*)"', body)
                clean = re.sub(r"<!--.*?-->", "", body, flags=re.S).strip()
                if not clean:
                    continue
                self._insert(db, {
                    "id": f"d_{day}_{n}", "path": rel, "kind": "diary", "bucket": "diary",
                    "text": clean, "key": "", "src": "", "at": f"{day}T{head or '00:00'}",
                    "until": "", "quote": "", "mode": mode,
                    "ref": ref_match.group(1) if ref_match else "", "importance": 5, "trigger": "",
                    "origin_class": "system", "observed_at": day,
                    "scope": "global",
                })
            return
        page = Page.parse(rel, text)
        if rel.startswith(EPISODES + "/"):
            for entry in page.current:
                self._insert(db, {
                    "id": entry.id, "path": rel, "kind": "episode", "bucket": "current",
                    "text": entry.text, "search_text": " ".join([entry.text, entry.outcome,
                                                                     *entry.trigger]),
                    "key": "", "src": entry.src, "at": entry.at, "until": "",
                    "quote": "", "mode": entry.mode, "ref": entry.ref, "importance": 5,
                    "trigger": " ".join(entry.trigger), "origin_class": origin_class(entry.src),
                    "observed_at": entry.at,
                    "scope": entry.scope or "global",
                })
            return
        names = [page.title, *page.aliases] if page.kind in ("person", "thing") else []
        for bucket in ("current", "history"):
            for entry in getattr(page, bucket):
                self._insert(db, {
                    "id": entry.id, "path": rel,
                    "kind": "dream" if entry.src == SRC_DREAM else "fact", "bucket": bucket,
                    "text": entry.text, "key": entry.key, "src": entry.src, "at": entry.at,
                    "until": entry.until, "quote": entry.quote, "mode": entry.mode, "ref": entry.ref,
                    "importance": int(entry.importance or 5),
                    "trigger": " ".join([*entry.trigger, *names]),
                    "origin_class": origin_class(entry.src), "observed_at": entry.at,
                    "scope": entry.scope or "global",
                })

    # ---------- search ----------
    def _idf(self, db: sqlite3.Connection) -> dict[str, float]:
        total = db.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        if self._idf_cache and self._idf_cache[0] == total:
            return self._idf_cache[1]
        counts: dict[str, int] = {}
        for row in db.execute("SELECT tokens FROM items"):
            for token in row["tokens"].split():
                counts[token] = counts.get(token, 0) + 1
        idf = {t: math.log(1 + total / c) for t, c in counts.items()}
        self._idf_cache = (total, idf)
        return idf

    def _keyword_search(self, query: str, *, limit: int = 8, kinds: tuple[str, ...] = ("fact", "diary"),
               include_history: bool = False, now: datetime | None = None,
               exclude_paths: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        q_tokens = tokenize(query)
        if not q_tokens:
            return []
        with self._lock:
            db = self._conn()
            idf = self._idf(db)
            useful = {t for t in q_tokens if t in idf}
            if not useful:
                return []
            # Prefix expansion: a query word with no exact vocabulary match is usually an
            # inflected form ("research" vs "researching", "paint" vs "painting"). Without
            # this, those turns never enter the candidate pool at all, so no ranking tweak
            # can recover them. On LoCoMo-Refined conv-26 this lifted single-hop accuracy
            # from 40% to 60% (overall 62.1% -> 66.7%).
            for term in q_tokens:
                if term in idf or len(term) < 5:
                    continue
                added = 0
                for candidate in idf:
                    if candidate.startswith(term) and len(candidate) <= len(term) + 4:
                        useful.add(candidate)
                        added += 1
                        if added >= 6:
                            break
            long_terms = [t for t in useful if len(t) >= 3]
            short_terms = [t for t in useful if len(t) < 3]
            rowids: set[int] = set()
            if long_terms:
                match = " OR ".join('"' + t.replace('"', '""') + '"' for t in long_terms)
                rowids.update(r[0] for r in db.execute(
                    "SELECT rowid FROM items_fts WHERE items_fts MATCH ? LIMIT 400", (match,)))
            for term in short_terms:
                rowids.update(r[0] for r in db.execute(
                    "SELECT rowid FROM items WHERE (' ' || tokens || ' ') LIKE ? LIMIT 400",
                    (f"% {term} %",)))
            if not rowids:
                return []
            marks = ",".join("?" * len(rowids))
            rows = [dict(r) for r in db.execute(f"SELECT * FROM items WHERE rowid IN ({marks})", list(rowids))]
            row_avg = db.execute(
                "SELECT AVG(LENGTH(tokens) - LENGTH(REPLACE(tokens, ' ', '')) + 1) FROM items"
            ).fetchone()
            avg_len = float(row_avg[0]) if row_avg and row_avg[0] else 20.0
        now = now or datetime.now().astimezone()
        excluded = set(exclude_paths)
        results = []
        for row in rows:
            if (row["kind"] not in kinds or row["path"] in excluded or
                    (row["bucket"] == "history" and not include_history)):
                continue
            expired = is_expired(row["until"], now)
            if expired and not include_history:
                continue
            item_tokens = set(row["tokens"].split())
            hit = useful & item_tokens
            if not hit:
                continue
            doc_tokens = row["tokens"].split()
            doc_len = len(doc_tokens)
            term_freq: dict[str, int] = {}
            for token in doc_tokens:
                if token in hit:
                    term_freq[token] = term_freq.get(token, 0) + 1
            # BM25 length normalisation. The previous formula divided by the sum of idf
            # over *every* token in the document, which punishes long entries so hard that
            # an 8-word filler line outranks a 400-word answer turn (measured on
            # LoCoMo-Refined conv-26: blended 38.8% recall@10 vs BM25 54.1%). BM25's
            # b=0.75 saturates instead of scaling linearly with total token weight.
            relevance = 0.0
            for term, freq in term_freq.items():
                relevance += idf[term] * (freq * 2.2) / (
                    freq + 1.2 * (0.25 + 0.75 * doc_len / avg_len)
                )
            importance = 1.0 + (int(row["importance"] or 5) - 5) / 10.0
            row["score"] = round(relevance * importance, 4)
            row["matched"] = sorted(hit)
            if expired:
                row["expired"] = True
            row.pop("tokens", None)
            results.append(row)
        results.sort(key=lambda r: r["score"], reverse=True)
        return results[:limit]

    def _schedule_embeddings(self) -> None:
        # The citation acceptance fixture validates lexical recall and runs in
        # a disposable CLI process. Avoid starting an unrelated vector worker
        # there; production behavior stays enabled unless explicitly opted out.
        if os.environ.get("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS") == "1":
            self._embedding_state = "disabled_for_test"
            return
        if self._closed or self._stop_event.is_set():
            self._embedding_state = "stopped"
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = self._event_loop
        if loop is not None and loop.is_running():
            with self._embedding_lock:
                if self._embedding_task is not None and not self._embedding_task.done():
                    return
                if self._embedding_thread is not None and self._embedding_thread.is_alive():
                    return
                self._embedding_state = "building"
                try:
                    current_loop = asyncio.get_running_loop()
                except RuntimeError:
                    current_loop = None
                if current_loop is loop:
                    self._embedding_task = loop.create_task(asyncio.to_thread(self.embed_missing))
                else:
                    self._embedding_task = asyncio.run_coroutine_threadsafe(
                        asyncio.to_thread(self.embed_missing), loop
                    )
            return
        with self._embedding_lock:
            if self._embedding_thread is not None and self._embedding_thread.is_alive():
                return
            if self._embedding_task is not None and not self._embedding_task.done():
                return
            self._embedding_state = "building"

            def run() -> None:
                try:
                    self.embed_missing()
                finally:
                    self._embedding_thread = None

            self._embedding_thread = threading.Thread(
                target=run, name="memory-library-embeddings", daemon=True
            )
            self._embedding_thread.start()

    def schedule_embeddings(self) -> None:
        """Public entry point; eval benches still patch the private worker hook."""
        self._schedule_embeddings()

    # ---------- lifecycle ----------
    def resume(self) -> None:
        """Allow work again after :meth:`close`; safe to call before any use."""
        with self._lock:
            self._stop_event.clear()
            if self._closed:
                self._closed = False
                self._embedding_state = "building"

    def request_stop(self) -> None:
        """Ask the embedding worker to stop; it exits at the next batch boundary."""
        self._stop_event.set()

    async def aclose(self, timeout: float = 5.0) -> dict[str, Any]:
        """Stop the vector worker (bounded) and close the sqlite handle."""
        self.request_stop()
        pending = self._embedding_task
        if pending is not None and not pending.done():
            cancel = getattr(pending, "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except (AttributeError, RuntimeError) as exc:
                    log.debug("memory.index.cancel_failed", error=str(exc))
            awaitable: Any = pending if asyncio.isfuture(pending) else None
            if awaitable is None and isinstance(pending, concurrent.futures.Future):
                awaitable = asyncio.wrap_future(pending)
            if awaitable is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(awaitable), max(0.1, timeout))
                except (asyncio.CancelledError, TimeoutError, Exception) as exc:  # noqa: BLE001 - a worker that outlives the timeout is joined below.
                    log.debug("memory.index.embed_worker_still_running", error=str(exc))
        return await asyncio.to_thread(self.close, timeout)

    def close(self, timeout: float = 5.0) -> dict[str, Any]:
        """Join the embedding thread (bounded) and close the index database.

        Idempotent. The WAL checkpoint runs before ``close()`` so a shutdown
        leaves no ``-wal`` file holding forgotten rows behind; ``_closed`` stops
        an embedding worker that outlived the join from reopening the database
        and writing a stale vector.
        """
        self._stop_event.set()
        thread = self._embedding_thread
        joined = True
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(max(0.0, timeout))
            joined = not thread.is_alive()
        with self._lock:
            db, self._db = self._db, None
            checkpoint: dict[str, Any] = {"performed": False}
            if db is not None:
                try:
                    row = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    checkpoint = {"performed": True, "result": list(row) if row else []}
                except sqlite3.Error as exc:
                    checkpoint = {"performed": False, "error": str(exc)}
                try:
                    db.close()
                except sqlite3.Error as exc:
                    log.warning("memory.index.close_failed", error=str(exc))
            self._closed = True
            self._embedding_task = None
            self._embedding_thread = None if joined else thread
            self._invalidate_caches()
            self._embedding_state = "stopped"
        return {"closed": True, "thread_joined": joined, "checkpoint": checkpoint}

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._event_loop = loop

    def embed_missing(self) -> int:
        from .embed import embed_texts

        added = 0
        stopped = False
        if self._closed or self._stop_event.is_set():
            self._embedding_state = "stopped"
            return added
        try:
            # Every DB read/write holds the same lock as sync(); only the
            # embedding computation runs outside it.
            with self._lock:
                if self._stop_event.is_set() or self._closed:
                    self._embedding_state = "stopped"
                    return added
                db = self._conn()
                rows = []
                for row in db.execute("SELECT i.id,i.text,v.text_hash FROM items i LEFT JOIN vectors v ON i.id=v.id"):
                    row = dict(row)
                    digest = hashlib.sha256(row["text"].encode("utf-8")).hexdigest()
                    if row["text_hash"] != digest:
                        rows.append(row)
                rows = rows[:100000]
            for start in range(0, len(rows), 64):
                if self._stop_event.is_set() or self._closed:
                    stopped = True
                    break
                batch = rows[start:start + 64]
                vectors = embed_texts([row["text"] for row in batch])
                if vectors is None:
                    self._embedding_state = "unavailable"
                    return added
                written = 0
                with self._lock:
                    if self._stop_event.is_set() or self._closed:
                        stopped = True
                        break
                    db = self._conn()
                    for row, vector in zip(batch, vectors):
                        # rebuild()/forget may have removed or rewritten the item
                        # while the vector was being computed; never revive an
                        # absent entry or attach a stale vector to new text.
                        current = db.execute(
                            "SELECT text FROM items WHERE id = ?", (row["id"],),
                        ).fetchone()
                        if current is None or str(current[0] or "") != row["text"]:
                            continue
                        packed = struct.pack(f"{len(vector)}f", *vector)
                        db.execute("INSERT OR REPLACE INTO vectors(id,dim,vec,text_hash) VALUES(?,?,?,?)",
                                   (row["id"], len(vector), packed,
                                    hashlib.sha256(row["text"].encode("utf-8")).hexdigest()))
                        written += 1
                    db.commit()
                added += written
            if added:
                self._vector_cache.clear()
                self._vector_matrix_cache = None
            self._embedding_state = "stopped" if stopped else "ready"
            return added
        except Exception as exc:  # noqa: BLE001 - vector failures must not take down lexical search.
            if self._stop_event.is_set() or self._closed:
                self._embedding_state = "stopped"
                return added
            self._embedding_state = "unavailable"
            log.warning("memory.index.embed_failed", error=str(exc), exc_info=True)
            return added

    @property
    def embedding_state(self) -> str:
        if self._embedding_task is not None and not self._embedding_task.done():
            return "building"
        return self._embedding_state

    def _vector_search(self, query: str, *, kinds: tuple[str, ...], include_history: bool,
                       now: datetime, exclude_paths: tuple[str, ...]) -> list[dict[str, Any]]:
        rows = self._vector_cache.get(query)
        if rows is None:
            from .embed import embed_texts

            vectors = embed_texts([query])
            if not vectors:
                return []
            import numpy as np

            q = np.asarray(vectors[0], dtype=np.float32)
            qnorm = float(np.linalg.norm(q))
            if not qnorm:
                return []
            if self._vector_matrix_cache is None:
                grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
                with self._lock:
                    for source in self._conn().execute(
                        "SELECT i.*,v.dim,v.vec FROM items i JOIN vectors v ON i.id=v.id"
                    ):
                        row = dict(source)
                        grouped.setdefault((row["kind"], int(row["dim"])), []).append(row)
                matrices = {}
                for key, candidates in grouped.items():
                    matrix = np.stack([
                        np.frombuffer(row["vec"], dtype=np.float32) for row in candidates
                    ])
                    matrices[key] = (candidates, matrix, np.linalg.norm(matrix, axis=1))
                self._vector_matrix_cache = matrices
            if not self._vector_matrix_cache:
                return []
            rows = []
            for (kind, dim), (candidates, matrix, norms) in self._vector_matrix_cache.items():
                if dim != q.size:
                    continue
                scores = np.divide(matrix @ q, norms * qnorm,
                                   out=np.zeros(len(candidates), dtype=np.float32), where=norms > 0)
                size = min(400, len(candidates))
                top = np.argpartition(scores, -size)[-size:]
                top = top[np.argsort(scores[top])[::-1]]
                for index in top:
                    row = dict(candidates[int(index)])
                    row["vector_score"] = max(0.0, float(scores[index]))
                    row.pop("vec", None)
                    rows.append(row)
            self._vector_cache[query] = rows
            if len(self._vector_cache) > 8:
                self._vector_cache.pop(next(iter(self._vector_cache)))
        excluded = set(exclude_paths)
        results = [row for row in rows if row["kind"] in kinds and row["path"] not in excluded
                   and (include_history or (row["bucket"] != "history" and not is_expired(row["until"], now)))]
        results.sort(key=lambda row: row["vector_score"], reverse=True)
        return results[:400]

    def search(self, query: str, *, limit: int = 8, kinds: tuple[str, ...] = ("fact", "diary"),
               include_history: bool = False, now: datetime | None = None,
               exclude_paths: tuple[str, ...] = (), scope: str | None = None,
               project_scope: str | None = None) -> list[dict[str, Any]]:
        from .hybrid import merge_scores

        now = now or datetime.now().astimezone()
        requested = tuple(k for k in kinds if k != "raw")
        keyword = self._keyword_search(query, limit=400, kinds=requested,
                                       include_history=include_history, now=now,
                                       exclude_paths=exclude_paths) if requested else []
        test_embeddings_disabled = os.environ.get("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS") == "1"
        vector = (
            self._vector_search(query, kinds=requested, include_history=include_history,
                                now=now, exclude_paths=exclude_paths)
            if requested and not test_embeddings_disabled else []
        )
        include_raw = "raw" in kinds
        results = merge_scores(keyword, vector, now=now, limit=400)
        visible_scopes = ({scope} if isinstance(scope, str) else set(scope or ()))
        if scope is None:
            visible_scopes = {"global", *([project_scope] if project_scope else [])}
        results = [row for row in results if row.get("scope", "global") in visible_scopes]
        if include_raw:
            from .sources import search_raw

            results.extend(row for row in search_raw(query, limit)
                           if row.get("scope", "global") in visible_scopes)
            results.sort(key=lambda row: float(row.get("score", 0)), reverse=True)
            results = results[:limit]
        elif len(results) > limit:
            from .hybrid import mmr_select
            results = mmr_select(results, limit=limit)
        return results

    def facts(self, paths: list[str] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            db = self._conn()
            if paths:
                marks = ",".join("?" * len(paths))
                cur = db.execute(
                    f"SELECT * FROM items WHERE kind='fact' AND bucket='current' AND path IN ({marks})", paths)
            else:
                cur = db.execute("SELECT * FROM items WHERE kind='fact' AND bucket='current'")
            return [dict(r) for r in cur]

    def entities(self) -> list[tuple[str, list[str]]]:
        """(page path, names) for every person / thing page, used for cue triggering."""
        with self._lock:
            if self._entities_cache is None:
                self._entities_cache = []
                for rel in self.store.pages():
                    if rel.startswith(("人/", "事/")):
                        page = self.store.read(rel)
                        self._entities_cache.append((rel, [page.title, *page.aliases]))
            return list(self._entities_cache)


__all__ = ["MemoryIndex", "tokenize", "origin_class", "SRC_SELF"]
