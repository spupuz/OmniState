"""OmniState SQLite store.

Central persistence: projects, memory (per-project + shared), FTS5 full-text
search, and GitHub PR Health tables (gh_scans/gh_repos/gh_authors/gh_labels).

All queries are parameterized (no SQL injection). Data never leaves /data.
"""
from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Any, Iterator

_token_encoder = None
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_\-]+")
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})")
_SPACE_RE = re.compile(r"\s+")



def count_tokens(text: str) -> int:
    """Real token count using tiktoken cl100k_base (single cached encoding)."""
    global _token_encoder
    if _token_encoder is None:
        import tiktoken

        _token_encoder = tiktoken.get_encoding("cl100k_base")
    # encode_ordinary is faster than encode and ignores special tokens
    return len(_token_encoder.encode_ordinary(text or ""))

def _count_tokens_batch(texts: list[str]) -> list[int]:
    """Batch token counting using tiktoken cl100k_base."""
    global _token_encoder
    if _token_encoder is None:
        import tiktoken

        _token_encoder = tiktoken.get_encoding("cl100k_base")
    return [len(x) for x in _token_encoder.encode_ordinary_batch(texts)]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


from functools import lru_cache

@lru_cache(maxsize=4096)
def _text_tokens(text: str) -> frozenset[str]:
    """Lower-cased meaningful tokens from free text (compounds expanded).

    Cached: this is called repeatedly during search/reinforcement over the
    same memory content, so memoizing avoids recomputing the token set.
    Returns a frozenset so the result is hashable for the cache.
    """
    out: set[str] = set()
    for tok in _TOKEN_RE.findall(text or ""):
        tok = tok.lower()
        if len(tok) <= 1:
            continue
        out.add(tok)
        # Avoid unnecessary string allocation (replace and split) for simple words
        if '-' in tok or '_' in tok:
            for part in tok.replace('-', '_').split('_'):
                if len(part) > 1 and part not in out:
                    out.add(part)
    return frozenset(out)


def _query_hash(text: str) -> str:
    import hashlib
    return hashlib.sha256(" ".join(sorted(_text_tokens(text))).encode("utf-8")).hexdigest()[:16]


def _content_hash(content: str) -> str:
    """Deterministic hash of normalized content for dedup indexing."""
    import hashlib
    normalized = " ".join(content.split()).lower().strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _normalize_iso(value: str, *, end: bool = False) -> str:
    """Accept 'YYYY-MM-DD' or 'YYYY-MM-DDTHH:MM:SSZ' and normalize to the
    ISO format used everywhere in the DB (..T..Z)."""
    value = (value or "").strip()
    if not value:
        return value
    if len(value) == 10:
        return value + ("T23:59:59Z" if end else "T00:00:00Z")
    return value if value.endswith("Z") else value.replace(" ", "T") + "Z"


def _parse_temporal(query: str) -> tuple[str | None, str | None, str]:
    """Extract an optional time window from a natural-language or ISO query.

    Returns (start, end, remaining_query). Recognizes ISO ranges and simple
    phrases like "last week" / "in 2025". Falls back to dateparser.search.
    """
    iso = _ISO_DATE_RE.search(query)
    if iso:
        day = f"{iso.group(1)}-{iso.group(2)}-{iso.group(3)}"
        start, end = f"{day}T00:00:00Z", f"{day}T23:59:59Z"
        rest = query[:iso.start()] + " " + query[iso.end():]
        return start, end, _SPACE_RE.sub(" ", rest).strip()

    try:
        import dateparser
        from dateparser.search import search_dates

        found = search_dates(query, languages=["en", "it", "es"], settings={"PREFER_DATES_FROM": "past", "TIMEZONE": "UTC"})
        if found:
            phrase, dt = found[0]
            if dt is not None:
                day = dt.strftime("%Y-%m-%d")
                start, end = f"{day}T00:00:00Z", f"{day}T23:59:59Z"
                rest = query.replace(phrase, "", 1)
                return start, end, _SPACE_RE.sub(" ", rest).strip()
    except Exception:
        pass
    return None, None, query


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  id              INTEGER PRIMARY KEY,
  name            TEXT UNIQUE NOT NULL,
  host_path       TEXT NOT NULL,
  container_path  TEXT NOT NULL,
  last_indexed_at TEXT,
  status          TEXT DEFAULT 'active',
  gh_repo         TEXT,
  gh_state        TEXT,
  gh_checked_at   TEXT,
  created_at      TEXT,
  workspace       TEXT
);

CREATE TABLE IF NOT EXISTS workspaces (
  id          INTEGER PRIMARY KEY,
  name        TEXT UNIQUE NOT NULL,
  host_path   TEXT NOT NULL,
  container_path TEXT NOT NULL,
  created_at  TEXT
);

CREATE TABLE IF NOT EXISTS memory (
  id                  INTEGER PRIMARY KEY,
  project_id          INTEGER REFERENCES projects(id),
  scope               TEXT NOT NULL DEFAULT 'project',
  kind                TEXT NOT NULL,
  title               TEXT,
  content             TEXT NOT NULL,
  tags                TEXT DEFAULT '[]',
  source_file         TEXT,
  source              TEXT DEFAULT '',
  created_at          TEXT,
  updated_at          TEXT,
  importance          REAL NOT NULL DEFAULT 0.5,
  lifecycle_state     TEXT NOT NULL DEFAULT 'active',
  reinforcement_count INTEGER NOT NULL DEFAULT 0,
  last_reinforced_at  TEXT,
  access_count        INTEGER NOT NULL DEFAULT 0,
  last_accessed       TEXT,
  valid_from          TEXT,
  valid_until         TEXT,
  content_hash        TEXT
);

CREATE TABLE IF NOT EXISTS memory_feedback (
  id         INTEGER PRIMARY KEY,
  memory_id  INTEGER NOT NULL,
  signal     TEXT NOT NULL,
  delta      REAL NOT NULL,
  reason     TEXT,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_feedback_memory ON memory_feedback(memory_id);

CREATE TABLE IF NOT EXISTS memory_recall_exposures (
  memory_id   INTEGER NOT NULL REFERENCES memory(id) ON DELETE CASCADE,
  query_hash  TEXT NOT NULL,
  recalled_on TEXT NOT NULL,
  created_at  TEXT,
  PRIMARY KEY (memory_id, query_hash, recalled_on)
);
CREATE INDEX IF NOT EXISTS idx_exposures_memory ON memory_recall_exposures(memory_id);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
  content, title, tags, content='memory', content_rowid='id'
);

CREATE TABLE IF NOT EXISTS gh_scans (
  id          INTEGER PRIMARY KEY,
  timestamp   TEXT NOT NULL,
  accounts    TEXT,
  method      TEXT,
  total_repos INTEGER,
  total_prs   INTEGER
);

CREATE TABLE IF NOT EXISTS gh_repos (
  id             INTEGER PRIMARY KEY,
  scan_id        INTEGER REFERENCES gh_scans(id),
  owner          TEXT, name TEXT, full_name TEXT, url TEXT,
  stars          INTEGER, language TEXT,
  is_fork        INTEGER, is_archived INTEGER, is_private INTEGER,
  open_prs       INTEGER, draft_prs INTEGER, no_reviewer INTEGER,
  stale_prs      INTEGER, oldest_pr_days INTEGER, open_issues INTEGER,
  updated_at     TEXT
);

CREATE TABLE IF NOT EXISTS gh_authors (
  id        INTEGER PRIMARY KEY,
  scan_id   INTEGER, author TEXT, pr_count INTEGER
);

CREATE TABLE IF NOT EXISTS gh_labels (
  id        INTEGER PRIMARY KEY,
  scan_id   INTEGER, label TEXT, pr_count INTEGER
);

CREATE INDEX IF NOT EXISTS idx_projects_name ON projects(name);
CREATE INDEX IF NOT EXISTS idx_memory_project ON memory(project_id);
CREATE INDEX IF NOT EXISTS idx_memory_scope ON memory(scope);
CREATE INDEX IF NOT EXISTS idx_memory_created ON memory(created_at);
CREATE INDEX IF NOT EXISTS idx_memory_updated ON memory(updated_at, project_id);
CREATE INDEX IF NOT EXISTS idx_memory_scope_lifecycle ON memory(scope, lifecycle_state);
CREATE INDEX IF NOT EXISTS idx_memory_project_updated ON memory(project_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_memory_scope_lifecycle_updated ON memory(scope, lifecycle_state, updated_at);
-- ⚡ Bolt: Composite index for frequent project-scoped queries filtering by kind and lifecycle_state with created_at ordering
CREATE INDEX IF NOT EXISTS idx_memory_project_kind_lifecycle_created ON memory(project_id, kind, lifecycle_state, created_at);
CREATE INDEX IF NOT EXISTS idx_feedback_memory ON memory_feedback(memory_id);
CREATE INDEX IF NOT EXISTS idx_feedback_memory_created ON memory_feedback(memory_id, created_at);
CREATE INDEX IF NOT EXISTS idx_gh_repos_scan ON gh_repos(scan_id);
CREATE INDEX IF NOT EXISTS idx_gh_scans_ts ON gh_scans(timestamp);
CREATE INDEX IF NOT EXISTS idx_gh_authors_scan ON gh_authors(scan_id);
CREATE INDEX IF NOT EXISTS idx_gh_labels_scan ON gh_labels(scan_id);
"""

# FTS triggers keep the external-content table in sync
FTS_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory BEGIN
  INSERT INTO memory_fts(rowid, content, title, tags)
  VALUES (new.id, new.content, new.title, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory BEGIN
  INSERT INTO memory_fts(memory_fts, rowid, content, title, tags)
  VALUES ('delete', old.id, old.content, old.title, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory BEGIN
  INSERT INTO memory_fts(memory_fts, rowid, content, title, tags)
  VALUES ('delete', old.id, old.content, old.title, old.tags);
  INSERT INTO memory_fts(rowid, content, title, tags)
  VALUES (new.id, new.content, new.title, new.tags);
END;
"""


class Store:
    def __init__(self, db_path: Path | str, shared_dir: Path | str | None = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Human-readable mirror of shared entries (DESIGN §9): /data/shared/mem-<id>.md
        self.shared_dir = Path(shared_dir) if shared_dir else None
        if self.shared_dir:
            self.shared_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._conn:
            self._conn.executescript(SCHEMA)
            self._conn.executescript(FTS_TRIGGERS)
            # Migration for pre-2.1 DBs: GitHub repo mapping/state columns.
            for col in ("gh_repo TEXT", "gh_state TEXT", "gh_checked_at TEXT", "workspace TEXT"):
                try:
                    self._conn.execute(f"ALTER TABLE projects ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass  # duplicate column: already migrated
            # Migration for post-2.3 DBs: memory lifecycle + reinforcement + exposure.
            self._migrate_memory_columns()
            # Migration for post-2.5 DBs: source, valid_from, valid_until.
            self._migrate_memory_columns_v2()

    def _migrate_memory_columns(self) -> None:
        """Add lifecycle/reinforcement columns to pre-existing memory tables.

        SQLite ALTER TABLE accepts a literal DEFAULT, so unset values get the
        same defaults as fresh tables: importance 0.5, lifecycle 'active',
        counters 0, timestamps NULL.
        """
        python_defaults = {
            "importance": "0.5",
            "lifecycle_state": "'active'",
            "reinforcement_count": "0",
            "last_reinforced_at": "NULL",
            "access_count": "0",
            "last_accessed": "NULL",
        }
        existing = {r["name"] for r in self.q("PRAGMA table_info(memory)")}
        for col, default in python_defaults.items():
            if col in existing:
                continue
            with self.tx() as conn:
                conn.execute(f"ALTER TABLE memory ADD COLUMN {col} DEFAULT {default}")

    def _migrate_memory_columns_v2(self) -> None:
        """Add source/validity columns to pre-existing memory tables."""
        python_defaults = {
            "source": "''",
            "valid_from": "NULL",
            "valid_until": "NULL",
            "content_hash": "NULL",
        }
        existing = {r["name"] for r in self.q("PRAGMA table_info(memory)")}
        for col, default in python_defaults.items():
            if col in existing:
                continue
            with self.tx() as conn:
                conn.execute(f"ALTER TABLE memory ADD COLUMN {col} DEFAULT {default}")
            if col == "content_hash":
                with self.tx() as conn:
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_content_hash ON memory(content_hash)")

    # ---------- shared memory file mirror ----------

    def _shared_file(self, mem_id: int) -> Path | None:
        return self.shared_dir / f"mem-{int(mem_id):06d}.md" if self.shared_dir else None

    def _write_shared_file(self, row: dict[str, Any]) -> None:
        path = self._shared_file(int(row["id"]))
        if path is None:
            return
        tags = json.loads(row.get("tags") or "[]")
        body = "\n".join([
            "---",
            f"id: {row['id']}",
            f"title: {row.get('title') or ''}",
            f"tags: [{', '.join(tags)}]",
            f"created_at: {row.get('created_at') or ''}",
            "---",
            "",
            row.get("content") or "",
            "",
        ])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(path)

    def _delete_shared_file(self, mem_id: int) -> None:
        path = self._shared_file(mem_id)
        if path and path.exists():
            path.unlink()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            with self._conn:
                yield self._conn

    def q(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            rows = cur.fetchall()
        return [dict(r) for r in rows]

    def q_iter(self, sql: str, params: tuple = (), chunk_size: int = 100) -> Iterator[dict[str, Any]]:
        """Stream rows in chunks to avoid materializing a large result set at once.

        Each chunk is fetched and materialized inside the thread lock, then the
        lock is released before yielding so downstream processing does not block
        other queries. The cursor is only ever stepped while the lock is held
        (never across a consumer boundary), so no other query can invalidate it
        and a live cursor never survives into consumer code.
        """
        chunk_size = max(1, int(chunk_size))
        with self._lock:
            cur = self._conn.execute(sql, params)
        try:
            while True:
                with self._lock:
                    rows = cur.fetchmany(chunk_size)
                if not rows:
                    break
                # Fast C-level iteration and mapping
                yield from map(dict, rows)
        finally:
            with self._lock:
                cur.close()

    def one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        rows = self.q(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: tuple = ()) -> int:
        with self.tx() as conn:
            cur = conn.execute(sql, params)
            return int(cur.lastrowid)

    # ---------- projects ----------

    def upsert_project(
        self, name: str, host_path: str, container_path: str, gh_repo: str | None = None,
        workspace: str | None = None
    ) -> int:
        now = _now()
        row = self.one("SELECT id FROM projects WHERE name = ?", (name,))
        if row:
            with self.tx() as conn:
                conn.execute(
                    "UPDATE projects SET host_path=?, container_path=?, status='active', "
                    "gh_repo=COALESCE(?, gh_repo), workspace=?, last_indexed_at=? WHERE id=?",
                    (host_path, container_path, gh_repo, workspace, now, row["id"]),
                )
            return int(row["id"])
        return self.execute(
            "INSERT INTO projects(name, host_path, container_path, gh_repo, workspace, created_at, last_indexed_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (name, host_path, container_path, gh_repo, workspace, now, now),
        )

    def list_projects(self) -> list[dict[str, Any]]:
        return self.q("SELECT * FROM projects ORDER BY name")

    def list_workspaces(self) -> list[dict[str, Any]]:
        """Return workspaces with their project counts."""
        return self.q("""
            SELECT w.name, w.host_path, w.container_path, w.created_at,
                   COUNT(p.id) as project_count
            FROM workspaces w
            LEFT JOIN projects p ON p.workspace = w.name
            GROUP BY w.name
            ORDER BY w.name
        """)

    def upsert_workspace(self, name: str, host_path: str, container_path: str) -> int:
        now = _now()
        row = self.one("SELECT id FROM workspaces WHERE name = ?", (name,))
        if row:
            with self.tx() as conn:
                conn.execute(
                    "UPDATE workspaces SET host_path=?, container_path=? WHERE id=?",
                    (host_path, container_path, row["id"]),
                )
            return int(row["id"])
        return self.execute(
            "INSERT INTO workspaces(name, host_path, container_path, created_at) "
            "VALUES(?,?,?,?)",
            (name, host_path, container_path, now),
        )

    def get_workspace(self, name: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM workspaces WHERE name = ?", (name,))

    def get_projects_in_workspace(self, workspace_name: str) -> list[dict[str, Any]]:
        return self.q("SELECT * FROM projects WHERE workspace = ? ORDER BY name", (workspace_name,))

    def get_project(self, name: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM projects WHERE name = ?", (name,))

    def set_project_status(self, name: str, status: str) -> None:
        self.execute("UPDATE projects SET status=? WHERE name = ?", (status, name))

    def set_project_gh_state(self, name: str, state: str, *, repo: str | None = None) -> None:
        """Single UPDATE: gh_state now, gh_repo only when provided (COALESCE)."""
        self.execute(
            "UPDATE projects SET gh_state=?, gh_repo=COALESCE(?, gh_repo), gh_checked_at=? WHERE name = ?",
            (state, repo, _now(), name),
        )

    def mark_project_removed(self, name: str) -> None:
        self.set_project_status(name, "removed")

    def merge_projects(self, source_name: str, target_name: str) -> dict[str, Any]:
        """Move all memory entries from source project to target project and mark source as removed.

        Returns a summary with counts of moved memories and the IDs involved.
        """
        src = self.get_project(source_name)
        tgt = self.get_project(target_name)
        if src is None:
            raise ValueError(f"Source project '{source_name}' not found")
        if tgt is None:
            raise ValueError(f"Target project '{target_name}' not found")
        if src["id"] == tgt["id"]:
            raise ValueError("Source and target projects must be different")
        src_id = int(src["id"])
        tgt_id = int(tgt["id"])
        now = _now()
        with self._lock:
            # Count memories to move
            cnt_row = self.one("SELECT COUNT(*) as c FROM memory WHERE project_id = ?", (src_id,))
            count = int(cnt_row["c"] if cnt_row else 0)
            # Move memories
            self._conn.execute(
                "UPDATE memory SET project_id = ?, updated_at = ? WHERE project_id = ?",
                (tgt_id, now, src_id)
            )
            self._conn.commit()
            # Mark source project removed
            self.set_project_status(source_name, "removed")
        return {
            "source": source_name,
            "target": target_name,
            "moved_memories": count,
            "source_id": src_id,
            "target_id": tgt_id,
        }

    def touch_last_indexed(self, name: str) -> None:
        """Bump last_indexed_at for a registered project without full re-discovery."""
        self.execute(
            "UPDATE projects SET last_indexed_at=? WHERE name = ?",
            (_now(), name),
        )

    def touch_all_last_indexed(self) -> int:
        """Bump last_indexed_at for all active projects. Returns count."""
        row = self.one("SELECT COUNT(*) as c FROM projects WHERE status='active'")
        count = row["c"] if row else 0
        if count > 0:
            self.execute(
                "UPDATE projects SET last_indexed_at=? WHERE status='active'",
                (_now(),),
            )
        return count

    # ---------- memory ----------

    def add_memory(
        self,
        *,
        project_id: int | None,
        scope: str,
        kind: str,
        content: str,
        title: str | None = None,
        tags: list[str] | None = None,
        source_file: str | None = None,
        source: str = "",
        valid_from: str | None = None,
        valid_until: str | None = None,
        dedup: bool = True,
    ) -> int:
        if dedup:
            existing = self._find_near_duplicate(content, kind=kind)
            if existing:
                return int(existing["id"])
        now = _now()
        c_hash = _content_hash(content)
        mem_id = self.execute(
            "INSERT INTO memory(project_id, scope, kind, title, content, tags, source_file, source, valid_from, valid_until, content_hash, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (project_id, scope, kind, title, content, json.dumps(tags or []), source_file, source, valid_from, valid_until, c_hash, now, now),
        )
        if scope == "shared":
            row = self.get_memory(mem_id)
            if row:
                self._write_shared_file(row)
        return mem_id

    def update_memory(self, mem_id: int, content: str | None = None, title: str | None = None, tags: list[str] | None = None) -> bool:
        now = _now()
        sets = ["updated_at = ?"]
        params: list = [now]
        if content is not None:
            sets.append("content = ?")
            params.append(content)
        if title is not None:
            sets.append("title = COALESCE(?, title)")
            params.append(title)
        if tags is not None:
            sets.append("tags = ?")
            params.append(json.dumps(tags))
        params.append(mem_id)
        with self.tx() as conn:
            cur = conn.execute(f"UPDATE memory SET {', '.join(sets)} WHERE id = ?", tuple(params))
        ok = cur.rowcount > 0
        if ok:
            row = self.get_memory(mem_id)
            if row and row.get("scope") == "shared":
                self._write_shared_file(row)
        return ok

    def get_memory(self, mem_id: int) -> dict[str, Any] | None:
        return self.one("SELECT * FROM memory WHERE id = ?", (mem_id,))

    def delete_memory(self, mem_id: int, reason: str = "") -> bool:
        row = self.get_memory(mem_id)
        now = _now()
        with self.tx() as conn:
            if reason:
                conn.execute(
                    "INSERT INTO memory_feedback(memory_id, signal, delta, reason, created_at) VALUES(?,?,?,?,?)",
                    (mem_id, "deleted", 0.0, reason, now),
                )
            cur = conn.execute("DELETE FROM memory WHERE id = ?", (mem_id,))
        ok = cur.rowcount > 0
        if ok and row and row.get("scope") == "shared":
            self._delete_shared_file(mem_id)
        return ok

    def archive_done_tasks(self, project_id: int) -> list[dict[str, Any]]:
        """Move done tasks to lifecycle_state='archived' instead of deleting them.

        session_snapshot calls this so completed work stays consultable in the
        project drill-down and in the doneTasks metric, while no longer polluting
        the open-tasks list of every future session_start.
        """
        now = _now()
        rows = self.list_tasks(project_id, status="done")
        archived: list[dict[str, Any]] = []
        with self.tx() as conn:
            if rows:
                conn.execute(
                    "UPDATE memory SET lifecycle_state = 'archived', updated_at = ? WHERE id IN ({})".format(
                        ",".join("?" * len(rows))
                    ),
                    (now,) + tuple(int(t["id"]) for t in rows),
                )
            archived: list[dict[str, Any]] = []
            for t in rows:
                archived.append({"id": t["id"], "title": t.get("title")})
        return archived

    def _find_near_duplicate(self, content: str, kind: str = "") -> dict[str, Any] | None:
        """Find a near-identical memory (token Jaccard >= 0.9) to avoid duplicates.

        `kind` is used to scope the comparison: a note is never collapsed into a
        chunk or a task, so session_snapshot can write both a chunk and a summary
        with the same text without one swallowing the other.
        """
        tokens = _text_tokens(content)
        if len(tokens) < 3:
            return None
        # Exact content_hash match first — cheap index lookup for the common case.
        ch = _content_hash(content)
        if ch:
            exact = self.one(
                "SELECT id, content, kind FROM memory WHERE content_hash = ?"
                + (" AND kind = ?" if kind else ""),
                (ch, kind) if kind else (ch,),
            )
            if exact:
                return exact
        sql = "SELECT id, content, kind FROM memory WHERE length(content) > 0"
        params: list = []
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY created_at DESC LIMIT 200"
        for r in self.q(sql, tuple(params)):
            rt = _text_tokens(r["content"] or "")
            if not rt:
                continue
            jac = len(tokens & rt) / max(1, len(tokens | rt))
            if jac >= 0.9:
                return r
        return None

    def search_memory(
        self,
        query: str,
        *,
        project: str | None = None,
        scope: str = "all",
        limit: int = 10,
        cursor: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        include_outdated: bool = False,
        tags: list[str] | None = None,
        debug: bool = False,
        paginate: bool = False,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Hybrid recall: FTS5 evidence + coverage + tag boost + decayed
        importance + bounded familiarity (feedback signals never rewritten here).

        Mirrors the mcp-local-memory scoring model with FTS-only evidence.

        Parameters
        ----------
        cursor : str | None
            Opaque offset cursor (the ``next_cursor`` from a previous page).
        paginate : bool
            When True, return ``{"results", "has_more", "next_cursor"}``.
            Default False preserves the historical list return value.
        """
        limit = max(1, int(limit))
        try:
            offset = max(0, int(cursor)) if cursor else 0
        except (ValueError, TypeError):
            offset = 0

        def _envelope(items: list[dict[str, Any]], more: bool):
            if not paginate:
                return items
            return {
                "results": items,
                "has_more": more,
                "next_cursor": str(offset + limit) if more else "",
            }

        start, end, rest = _parse_temporal(query)
        tokens = _text_tokens(rest)
        start = _normalize_iso(start_date) if start_date else start
        end = _normalize_iso(end_date, end=True) if end_date else end

        # Pure temporal query (dates only, no remaining tokens)
        if not tokens and (start or end):
            rows = self._recall_by_time(project, scope, start, end, limit, include_outdated)
            familiarity = self._familiarity_boost_bulk([int(r["id"]) for r in rows])
            return _envelope([self._score_row(r, debug, familiarity=familiarity.get(int(r["id"]), 0.0)) for r in rows], False)

        if not tokens:
            return _envelope([], False)

        fts_phrase = " OR ".join(f'"{t.replace(chr(34), chr(34) + chr(34))}"' for t in sorted(tokens))
        params: list = [fts_phrase]
        where: list[str] = []
        if scope == "shared":
            where.append("m.scope = 'shared'")
        elif scope == "project":
            where.append("m.scope = 'project'")
        if project:
            where.append("p.name = ?")
            params.append(project)
        if not include_outdated:
            where.append("m.lifecycle_state = 'active'")
        if start:
            where.append("m.created_at >= ?")
            params.append(start)
        if end:
            where.append("m.created_at <= ?")
            params.append(end)
        # Tag filtering: if tags provided, require that all tags are present (JSON array contains).
        # Build a subquery that filters at the DB level using JSON_EACH, avoiding a full Python scan.
        tag_filter_sql = ""
        tag_params: list = []
        if tags:
            for t in tags:
                tag_params.append(t.lower().strip())
            placeholders = ",".join("?" * len(tag_params))
            tag_filter_sql = (
                " AND m.id IN ("
                "  SELECT m2.id FROM memory m2, json_each(CASE WHEN json_valid(m2.tags) THEN m2.tags ELSE '[]' END) AS j"
                "  WHERE lower(j.value) IN (" + placeholders + ") GROUP BY m2.id HAVING COUNT(DISTINCT lower(j.value)) = " + str(len(tag_params)) +
                ")"
            )
            params.extend(tag_params)
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        # Fetch enough ranked candidates to fill the requested page (offset aware).
        pool = min(500, max(20, (offset + limit) * 4))
        rows = self.q(
            "SELECT m.*, p.name AS project_name, f.rank FROM "
            "(SELECT rowid, bm25(memory_fts) AS rank FROM memory_fts WHERE memory_fts MATCH ?) f "
            "JOIN memory m ON m.id = f.rowid "
            "LEFT JOIN projects p ON m.project_id = p.id "
            f"{where_sql} {tag_filter_sql} "
            "ORDER BY f.rank LIMIT ?",
            tuple(params) + (pool,),
        )

        if not rows:
            return _envelope([], False)

        q_tokens = tokens
        for r in rows:
            tag_tokens = _text_tokens(r.get("tags") or "")
            # Reuse memoized cache hits instead of re-allocating a new string per row
            row_tokens = _text_tokens(r.get("title", "")) | _text_tokens(r.get("content", "")) | tag_tokens
            coverage = len(q_tokens & row_tokens) / len(q_tokens)
            tag_cov = len(q_tokens & tag_tokens) / len(q_tokens) if tag_tokens else 0.0
            r["coverage"] = coverage
            r["tag_coverage"] = tag_cov

        rows.sort(key=lambda r: (r["rank"],))  # better bm25 first = lower/negative rank
        rows = rows[:pool]
        for rank_i, r in enumerate(rows):
            r["keyword_rank"] = rank_i
        rows.sort(key=lambda r: r["coverage"], reverse=True)

        # Batch familiarity lookup (one query) instead of one query per candidate.
        familiarity = self._familiarity_boost_bulk([int(r["id"]) for r in rows])
        scored = [self._score_row(r, debug, familiarity=familiarity.get(int(r["id"]), 0.0)) for r in rows]
        keep = []
        for r in scored:
            if r.get("relevance") < self._relevance_gate(len(q_tokens), r.get("coverage", 0)):
                continue
            keep.append(r)
        # greedy near-duplicate collapse (token Jaccard >= 0.9)
        collapsed: list[dict[str, Any]] = []
        kept_sets: list[set[str]] = []
        for r in keep:
            if len(q_tokens) >= 5:
                ts = _text_tokens(r.get("content", ""))
                dup = any(
                    len(ts & ks) / max(1, len(ts | ks)) >= 0.9 for ks in kept_sets
                )
                if dup:
                    continue
                kept_sets.append(ts)
            collapsed.append(r)
        collapsed.sort(key=lambda r: (r.get("score", 0), r.get("relevance", 0), r.get("coverage", 0)), reverse=True)
        has_more = len(collapsed) > offset + limit
        top = collapsed[offset:offset + limit]
        self._record_exposures([int(r["id"]) for r in top], query)
        return _envelope(top, has_more)

    def _recall_by_time(self, project, scope, start, end, limit, include_outdated):
        where: list[str] = []
        params: list = []
        if scope == "shared":
            where.append("scope = 'shared'")
        elif scope == "project":
            where.append("scope = 'project'")
        if project:
            where.append("(SELECT name FROM projects p WHERE p.id = memory.project_id) = ?")
            params.append(project)
        if not include_outdated:
            where.append("lifecycle_state = 'active'")
        if start:
            where.append("created_at >= ?")
            params.append(start)
        if end:
            where.append("created_at <= ?")
            params.append(end)
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        return self.q(
            f"SELECT *, NULL AS project_name, 0 AS rank FROM memory {where_sql} "
            "ORDER BY created_at DESC LIMIT ?",
            tuple(params) + (limit,),
        )

    def _relevance_gate(self, q_len: int, coverage: float) -> float:
        if q_len >= 4 and coverage < 0.4:
            return 0.75
        return 0.55

    def _score_row(self, r: dict[str, Any], debug: bool = False, *, familiarity: float | None = None) -> dict[str, Any]:
        """Apply the retrieval scoring model to a candidate row."""
        q_tokens = []
        # coverage/tag scores were attached by the caller (or default for time rows)
        coverage = float(r.get("coverage", 1.0))
        tag_cov = float(r.get("tag_coverage", 0.0))
        kw_rank = int(r.get("keyword_rank", 0))
        source = coverage * 0.85 + (11 / (10 + kw_rank)) * 0.15
        relevance = min(1.0, source + (1 - source) * (coverage * 0.15 + tag_cov * 0.15))

        importance = float(r.get("importance") if r.get("importance") is not None else 0.5)
        importance = self._decayed_importance(r, importance)
        base = 0.9 * relevance + 0.1 * importance

        fam = self._familiarity_boost(int(r["id"])) if familiarity is None else familiarity
        score = base + (1 - base) * fam
        out = dict(r)
        out["score"] = round(score, 4)
        out["relevance"] = round(relevance, 4)
        out["coverage"] = round(coverage, 3)
        out["tag_coverage"] = round(tag_cov, 3)
        out["importance"] = round(importance, 3)
        out["beam"] = round(base, 4)
        if debug:
            out["debug"] = {
                "source_evidence": round(source, 3),
                "familiarity": round(fam, 4),
                "keyword_rank": kw_rank,
            }
        return out

    def _decayed_importance(self, r: dict[str, Any], importance: float) -> float:
        """Half-life decay anchored to last_reinforced_at, falling back to
        created_at so a never-reinforced memory still fades over time
        (non-destructive: importance drops, the entry is never deleted)."""
        anchor = r.get("last_reinforced_at") or r.get("created_at")
        if not anchor or importance <= 0:
            return importance
        try:
            ts = datetime.strptime(str(anchor), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return importance
        weeks = max(0.0, (datetime.now(timezone.utc) - ts).total_seconds() / (7 * 24 * 3600))
        reinforcement = int(r.get("reinforcement_count") or 0)
        stability = 4 * (1 + math.log2(min(reinforcement, 20) + 1))
        return round(importance * 0.5 ** (weeks / stability), 3)

    def _familiarity_boost(self, mem_id: int) -> float:
        days = 30
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        n = self.one(
            "SELECT COUNT(DISTINCT recalled_on) AS n FROM memory_recall_exposures "
            "WHERE memory_id = ? AND recalled_on >= ?",
            (mem_id, cutoff.strftime("%Y-%m-%d")),
        )["n"] or 0
        return 0.03 * (1 - math.exp(-n / 5))

    def _familiarity_boost_bulk(self, mem_ids: list[int]) -> dict[int, float]:
        """Batch familiarity lookup to avoid one DB round-trip per candidate.

        Returns a {memory_id: boost} map; missing ids default to 0.0 in callers.
        """
        if not mem_ids:
            return {}
        days = 30
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        placeholders = ",".join("?" * len(mem_ids))
        rows = self.q(
            "SELECT memory_id, COUNT(DISTINCT recalled_on) AS n FROM memory_recall_exposures "
            f"WHERE memory_id IN ({placeholders}) AND recalled_on >= ? GROUP BY memory_id",
            tuple(mem_ids) + (cutoff,),
        )
        return {int(r["memory_id"]): 0.03 * (1 - math.exp(-int(r["n"] or 0) / 5)) for r in rows}

    def _record_exposures(self, mem_ids: list[int], query: str) -> None:
        if not mem_ids or not query.strip():
            return
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        qhash = _query_hash(query)
        now = _now()
        with self._lock:
            self._conn.executemany(
                "INSERT OR IGNORE INTO memory_recall_exposures(memory_id, query_hash, recalled_on, created_at) "
                "VALUES(?,?,?,?)",
                [(mid, qhash, today, now) for mid in mem_ids],
            )
            self._conn.execute(
                f"UPDATE memory SET access_count = access_count + 1, last_accessed = ? "
                f"WHERE id IN ({','.join('?' * len(mem_ids))})",
                (now, *mem_ids),
            )
            # Commit here: an uncommitted write transaction blocks SQLite's
            # backup API (db_backup) and any subsequent writer.
            self._conn.commit()

    # ---------- reinforcement lifecycle ----------

    SIGNAL_DELTAS = {
        "used": 0.08,
        "important": 0.18,
        "irrelevant": -0.2,
        "incorrect": -0.5,
    }

    def reinforce_memory(self, memory_id: int, signal: str, reason: str = "") -> dict[str, Any]:
        """Apply a feedback signal. outdated/incorrect suppress without deleting;
        restore re-activates. Every event is appended to memory_feedback."""
        mem = self.get_memory(memory_id)
        if mem is None:
            raise ValueError(f"memory {memory_id} not found")
        if signal not in ("used", "important", "irrelevant", "incorrect", "outdated", "restore"):
            raise ValueError("signal must be one of: used, important, irrelevant, incorrect, outdated, restore")

        importance = float(mem.get("importance") if mem.get("importance") is not None else 0.5)
        state = mem.get("lifecycle_state") or "active"
        now = _now()

        if signal in ("outdated", "restore"):
            state = "outdated" if signal == "outdated" else "active"
            delta = 0.0
        elif signal == "incorrect":
            delta = -0.5
            state = "incorrect"
        elif signal == "irrelevant":
            # negative is proportional to current importance, applied immediately
            delta = -0.2 * importance
        else:
            # positive events saturate toward 0.95, damped by recent positives
            recent = self.one(
                "SELECT COUNT(*) AS c FROM memory_feedback WHERE memory_id = ? "
                "AND signal IN ('used','important') AND created_at >= ?",
                (memory_id, (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")),
            )["c"] or 0
            delta = self.SIGNAL_DELTAS[signal] * (0.95 - importance) / (1 + recent)

        new_importance = max(0.0, min(1.0, importance + delta))
        with self.tx() as conn:
            conn.execute(
                "UPDATE memory SET importance=?, lifecycle_state=?, "
                "reinforcement_count=reinforcement_count+1, last_reinforced_at=? WHERE id=?",
                (round(new_importance, 3), state, now, memory_id),
            )
            conn.execute(
                "INSERT INTO memory_feedback(memory_id, signal, delta, reason, created_at) VALUES(?,?,?,?,?)",
                (memory_id, signal, round(delta, 4), reason or None, now),
            )
        if mem.get("scope") == "shared":
            self._write_shared_file(self.get_memory(memory_id))
        return {
            "memory_id": memory_id,
            "signal": signal,
            "delta": round(delta, 4),
            "importance": round(new_importance, 3),
            "lifecycle_state": state,
        }

    def list_recent_memories(self, limit: int = 10, project: str | None = None,
                             include_outdated: bool = False) -> list[dict[str, Any]]:
        where = [] if include_outdated else ["lifecycle_state = 'active'"]
        params: list = []
        if project:
            where.append("project_id = (SELECT id FROM projects WHERE name = ?)")
            params.append(project)
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        return self.q(
            f"SELECT id, title, content, tags, kind, scope, created_at FROM memory {where_sql} "
            "ORDER BY created_at DESC LIMIT ?",
            tuple(params) + (int(limit),),
        )

    def memory_feedback_for(self, memory_id: int) -> list[dict[str, Any]]:
        return self.q(
            "SELECT * FROM memory_feedback WHERE memory_id = ? ORDER BY created_at",
            (memory_id,),
        )

    def memory_handoff(
        self,
        *,
        project_id: int,
        current_state: str,
        completed: list[str],
        next_steps: list[str],
        risks: list[str] | None = None,
        validation: list[str] | None = None,
    ) -> int:
        now = _now()
        content = json.dumps({
            "current_state": current_state,
            "completed": completed,
            "next_steps": next_steps,
            "risks": risks or [],
            "validation": validation or [],
        }, ensure_ascii=False)
        return self.add_memory(
            project_id=project_id, scope="project", kind="handoff",
            title=f"Handoff {now}", content=content,
            tags=["handoff"], dedup=False,
        )

    def export_memories(self, path: str) -> dict[str, Any]:
        """Dump all memories + feedback to a JSON backup file."""
        import os

        p = Path(path)
        if not p.is_absolute():
            p = self.db_path.parent / p

        try:
            resolved_p = p.resolve(strict=False)
            resolved_parent = self.db_path.parent.resolve(strict=False)
        except Exception as e:
            raise ValueError(f"Invalid export path: {e}")

        try:
            resolved_p.relative_to(resolved_parent)
        except ValueError:
            raise ValueError("Invalid export path: must be within the database directory")

        p.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "exported_at": _now(),
            "memories": self.q("SELECT * FROM memory ORDER BY id"),
            "feedback": self.q("SELECT * FROM memory_feedback ORDER BY id"),
        }
        if p.exists():
            raise ValueError(f"export path already exists: {p}")
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return {"path": str(p), "memories": len(data["memories"]), "feedback_events": len(data["feedback"])}

    def export_memories_markdown(self, output_dir: str) -> dict[str, Any]:
        """Export shared memory + per-project decisions/notes as Markdown files."""
        out_dir = Path(output_dir)
        if not out_dir.is_absolute():
            out_dir = self.db_path.parent / out_dir

        import os
        try:
            resolved_p = out_dir.resolve(strict=False)
            resolved_parent = self.db_path.parent.resolve(strict=False)
        except Exception as e:
            raise ValueError(f"Invalid export path: {e}")

        try:
            resolved_p.relative_to(resolved_parent)
        except ValueError:
            raise ValueError("Invalid export path: must be within the database directory")

        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "decisions").mkdir(exist_ok=True)
        count = 0
        for m in self.q("SELECT * FROM memory WHERE lifecycle_state = 'active' ORDER BY created_at DESC"):
            tags = json.loads(m.get("tags") or "[]")
            kind = m.get("kind", "note")
            title = m.get("title") or m.get("content", "")[:60]
            header = "\n".join([
                "---",
                f"id: {m['id']}",
                f"kind: {kind}",
                f"scope: {m.get('scope')}",
                f"tags: [{', '.join(tags)}]",
                f"created_at: {m.get('created_at') or ''}",
                f"source: {m.get('source') or ''}",
                f"importance: {m.get('importance', 0.5)}",
                "---",
                "",
            ])
            body = f"# {title}\n\n{header}{m.get('content', '')}\n"
            if kind == "decision":
                path = out_dir / "decisions" / f"ADR-{int(m['id']):04d}.md"
            else:
                safe = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
                safe_kind = re.sub(r"[^a-z0-9]+", "-", kind.lower()).strip("-")
                path = out_dir / f"{safe_kind}-{safe}.md"
            path.write_text(body, encoding="utf-8")
            count += 1
        return {"output_dir": str(out_dir), "exported": count}

    def handoffs(self, project: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Return handoff entries, optionally filtered by project."""
        where = ["m.kind = 'handoff'"]
        params: list = []
        if project:
            where.append("p.name = ?")
            params.append(project)
        where_sql = "WHERE " + " AND ".join(where) if where else ""
        rows = self.q(
            f"SELECT m.*, p.name AS project_name FROM memory m "
            f"LEFT JOIN projects p ON m.project_id = p.id {where_sql} "
            "ORDER BY m.created_at DESC LIMIT ?",
            tuple(params) + (int(limit),),
        )
        for r in rows:
            try:
                r["_meta"] = json.loads(r.get("content") or "{}")
            except Exception:
                r["_meta"] = {}
        return rows

    def memory_for_project(self, project_id: int, limit: int = 20) -> list[dict[str, Any]]:
        return self.q(
            "SELECT * FROM memory WHERE project_id = ? ORDER BY created_at DESC LIMIT ?",
            (project_id, int(limit)),
        )

    def session_context(self, project_id: int) -> dict[str, Any]:
        """The exact, bounded, deduplicated context session_start returns.

        Single source of truth so token measurements always match what the
        assistant actually receives.
        """

        active = []
        # ⚡ Bolt: Push task JSON parsing to SQLite using json_extract to avoid massive dict allocations
        sql_tasks = """
            SELECT id, title,
                   CASE WHEN json_valid(content) THEN COALESCE(json_extract(content, '$.status'), 'todo') ELSE 'todo' END as task_status,
                   CASE WHEN json_valid(content) THEN json_extract(content, '$.title') ELSE NULL END as task_title
            FROM memory
            WHERE project_id = ? AND kind = 'task' AND lifecycle_state != 'archived'
              AND (NOT json_valid(content) OR COALESCE(json_extract(content, '$.status'), 'todo') != 'done')
            ORDER BY created_at DESC
        """
        for t in self.q(sql_tasks, (project_id,)):
            active.append({
                "id": t["id"],
                "title": t["task_title"] if t["task_title"] is not None else t["title"],
                "status": t["task_status"]
            })
        # ⚡ Bolt: Push content clipping to SQL (SUBSTR + ellipsis) to avoid transferring
        # large strings that are immediately truncated in Python (_clip).
        recent = self.q(
            "SELECT title, "
            "  CASE "
            "    WHEN length(content) > 600 THEN substr(content, 1, 597) || '...' "
            "    ELSE content "
            "  END as content, "
            "  created_at "
            "FROM memory WHERE project_id = ? AND lifecycle_state = 'active' "
            "AND kind IN ('chunk','summary') ORDER BY created_at DESC LIMIT 3",
            (project_id,),
        )
        # ⚡ Bolt: memory_recall_for uses ROW_NUMBER + SUBSTR for clipping.
        recall = self.memory_recall_for(project_id, limit=8)
        # ⚡ Bolt: Push content clipping to SQL for shared memories too.
        shared = self.q(
            "SELECT title, "
            "  CASE "
            "    WHEN length(content) > 200 THEN substr(content, 1, 197) || '...' "
            "    ELSE content "
            "  END as content, "
            "  tags "
            "FROM memory WHERE scope = 'shared' AND lifecycle_state = 'active' "
            "ORDER BY created_at DESC LIMIT 5"
        )
        return {
            "open_tasks": active,
            "recent_memory": [
                {"title": m["title"], "content": m["content"], "created_at": m["created_at"]}
                for m in recent
            ],
            "shared_memory": [
                {"title": m["title"], "content": m["content"], "tags": m["tags"]} for m in shared
            ],
            "recall": [
                {"title": m["title"], "content": m["content"], "created_at": m["created_at"]}
                for m in recall
            ],
        }

    def context_token_measure(self, project_id: int, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        """Measured token budget for a project.

        Real data, not an estimate: both sides are counted with a real
        tokenizer (tiktoken cl100k_base).
          - stored_tokens: all project memory content (chunks + tasks + notes)
          - loaded_tokens: the actual session_start payload that gets returned
          - token_savings: stored - loaded  (context you no longer re-read raw)

        Pass `ctx` (already-computed session_context) to avoid recomputing it.
        """
        stored = 0
        with self._lock:
            cur = self._conn.execute("SELECT content FROM memory WHERE project_id = ?", (project_id,))
        try:
            while True:
                with self._lock:
                    rows = cur.fetchmany(1000)
                if not rows:
                    break
                stored += sum(_count_tokens_batch([r["content"] or "" for r in rows]))
        finally:
            with self._lock:
                cur.close()
        # Same serialization session_start emits, so the loaded side is exact.
        # Use compact JSON (FastAPI default) for accurate token measurement.
        ctx_json = json.dumps(ctx if ctx is not None else self.session_context(project_id), separators=(',', ':'))
        loaded = _count_tokens_batch([ctx_json])[0]
        return {
            "storedTokens": stored,
            "loadedTokens": loaded,
            "tokenSavings": max(0, stored - loaded),
        }

    def memory_recall_for(self, project_id: int, limit: int = 8) -> list[dict[str, Any]]:
        """Reduced-context recall for session start (active notes only)."""
        # ⚡ Bolt: Push content clipping to SQL (SUBSTR + ellipsis) to avoid transferring
        # large strings that are immediately truncated in Python (_clip).
        kinds = ("chunk", "summary", "task")
        ph = ",".join("?" * len(kinds))
        return self.q(
            f"SELECT title, "
            f"  CASE "
            f"    WHEN length(content) > 400 THEN substr(content, 1, 397) || '...' "
            f"    ELSE content "
            f"  END as content, "
            f"  created_at "
            f"FROM memory WHERE project_id = ? "
            f"AND lifecycle_state = 'active' AND kind NOT IN ({ph}) "
            "ORDER BY updated_at DESC LIMIT ?",
            (project_id, *kinds, int(limit)),
        )

    def shared_memory(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.q(
            "SELECT m.*, NULL AS project_name FROM memory m WHERE m.scope = 'shared' "
            "ORDER BY m.created_at DESC LIMIT ?",
            (int(limit),),
        )

    # ---------- sessions / tasks (memory kinds) ----------

    def list_tasks(self, project_id: int, status: str | None = None, include_archived: bool = False) -> list[dict[str, Any]]:
        """List tasks, excluding archived ones by default (open-task view)."""
        archived_filter = "" if include_archived else "AND lifecycle_state != 'archived'"
        if status:
            return self.q(
                f"SELECT * FROM memory WHERE project_id = ? AND kind = 'task' "
                f"AND json_extract(content, '$.status') = ? {archived_filter} ORDER BY created_at DESC",
                (project_id, status),
            )
        return self.q(
            f"SELECT * FROM memory WHERE project_id = ? AND kind = 'task' {archived_filter} "
            "ORDER BY created_at DESC",
            (project_id,),
        )

    def project_metrics(self, project_id: int) -> dict[str, Any]:
        # ⚡ Bolt: Combines uncorrelated scalar aggregates into a single query using subselects to avoid DB round-trips
        row = self.one("""
            SELECT
                (SELECT COUNT(*) FROM memory WHERE project_id = ?) as total,
                SUM(CASE WHEN kind = 'task' AND json_valid(content) AND COALESCE(json_extract(content, '$.status'), 'todo') = 'done' THEN 1 ELSE 0 END) as done_tasks,
                SUM(CASE WHEN kind = 'task' AND (NOT json_valid(content) OR COALESCE(json_extract(content, '$.status'), 'todo') != 'done') THEN 1 ELSE 0 END) as active_tasks,
                SUM(CASE WHEN kind = 'chunk' THEN 1 ELSE 0 END) as chunks
            FROM memory
            WHERE project_id = ? AND kind IN ('task', 'chunk')
        """, (project_id, project_id))

        total = row["total"] or 0
        done = row["done_tasks"] or 0
        active = row["active_tasks"] or 0
        chunks = row["chunks"] or 0

        tokens = self.context_token_measure(project_id)
        return {
            "activeTasks": active,
            "doneTasks": done,
            "totalTasks": total,
            "snapshots": chunks,
            "tokenSavings": tokens["tokenSavings"],
            "storedTokens": tokens["storedTokens"],
            "loadedTokens": tokens["loadedTokens"],
        }

    def all_project_metrics(self) -> dict[int, dict[str, Any]]:
        """Bulk metrics for every project (dashboard list): single streaming pass
        so the N+1 bottleneck is gone, with the same measured token savings that
        context_token_measure() reports (tiktoken stored-minus-loaded)."""
        # ⚡ Bolt: Content clipping is now done in SQL (SUBSTR + ellipsis) in
        # recent/recall/shared queries, so no Python _clip helper is needed.

        res: dict[int, dict[str, Any]] = {
            r["id"]: {
                "activeTasks": 0, "doneTasks": 0, "totalTasks": 0, "snapshots": 0,
                "storedTokens": 0, "loadedTokens": 0, "tokenSavings": 0,
                "open_tasks": [], "recent_memory": [], "recall": [],
            }
            for r in self.q("SELECT id FROM projects")
        }

        # 1. Stream ONLY content for token counting and basic aggregation to avoid dict allocations
        # Shared/global memories (project_id IS NULL) are excluded: they are not part of any
        # project's metrics/token savings, so counting their tokens here would be wasted work.
        with self._lock:
            cur = self._conn.execute(
                "SELECT project_id, kind, content FROM memory WHERE project_id IS NOT NULL"
            )
        try:
            while True:
                with self._lock:
                    rows = cur.fetchmany(1000)
                if not rows:
                    break
                tokens = _count_tokens_batch([r["content"] or "" for r in rows])
                for r, t in zip(rows, tokens):
                    m = res.get(r["project_id"])
                    if m is None:
                        continue
                    m["totalTasks"] += 1
                    m["storedTokens"] += t
                    if r["kind"] == "chunk":
                        m["snapshots"] += 1
        finally:
            with self._lock:
                cur.close()

        # 2. Fetch tasks for all projects directly pushing logic to SQL
        sql_tasks = """
            SELECT project_id, id, created_at, title,
                   CASE WHEN json_valid(content) THEN COALESCE(json_extract(content, '$.status'), 'todo') ELSE 'todo' END as task_status,
                   CASE WHEN json_valid(content) THEN json_extract(content, '$.title') ELSE NULL END as task_title
            FROM memory
            WHERE kind = 'task'
        """
        for r in self.q(sql_tasks):
            if (pid := r["project_id"]) not in res:
                continue
            m = res[pid]
            status = r["task_status"]
            if status == "done":
                m["doneTasks"] += 1
            else:
                m["activeTasks"] += 1
                title = r["task_title"] if r["task_title"] is not None else r["title"]
                m["open_tasks"].append({
                    "id": r["id"],
                    "title": title,
                    "status": status,
                    "created_at": r["created_at"]
                })

        # 3. Fetch top 3 recent items per project via ROW_NUMBER to avoid massive python sorts
        # ⚡ Bolt: Push content clipping to SQL (SUBSTR + ellipsis) to avoid transferring
        # large strings that are immediately truncated in Python (_clip).
        sql_recent = """
            SELECT project_id, title,
                   CASE
                     WHEN length(content) > 600 THEN substr(content, 1, 597) || '...'
                     ELSE content
                   END as content,
                   created_at
            FROM (
                SELECT project_id, title, content, created_at,
                       ROW_NUMBER() OVER(PARTITION BY project_id ORDER BY created_at DESC) as rn
                FROM memory
                WHERE lifecycle_state = 'active' AND kind IN ('chunk', 'summary')
            ) WHERE rn <= 3 ORDER BY project_id, rn
        """
        for r in self.q(sql_recent):
            if (pid := r["project_id"]) in res:
                res[pid]["recent_memory"].append({
                    "title": r["title"],
                    "content": r["content"],
                    "created_at": r["created_at"]
                })

        # 4. Fetch top 8 recall items per project via ROW_NUMBER
        # ⚡ Bolt: Push content clipping to SQL (SUBSTR + ellipsis) to avoid transferring
        # large strings that are immediately truncated in Python (_clip).
        sql_recall = """
            SELECT project_id, title,
                   CASE
                     WHEN length(content) > 400 THEN substr(content, 1, 397) || '...'
                     ELSE content
                   END as content,
                   created_at
            FROM (
                SELECT project_id, title, content, created_at,
                       ROW_NUMBER() OVER(PARTITION BY project_id ORDER BY updated_at DESC) as rn
                FROM memory
                WHERE lifecycle_state = 'active' AND kind NOT IN ('chunk', 'summary', 'task')
            ) WHERE rn <= 8 ORDER BY project_id, rn
        """
        for r in self.q(sql_recall):
            if (pid := r["project_id"]) in res:
                res[pid]["recall"].append({
                    "title": r["title"],
                    "content": r["content"],
                    "created_at": r["created_at"]
                })

        # ⚡ Bolt: Push content clipping to SQL for shared memories too.
        shared_dump = [
            {"title": m["title"], "content": m["content"], "tags": m["tags"]}
            for m in self.q(
                "SELECT title, "
                "  CASE "
                "    WHEN length(content) > 200 THEN substr(content, 1, 197) || '...' "
                "    ELSE content "
                "  END as content, "
                "  tags "
                "FROM memory WHERE scope = 'shared' AND lifecycle_state = 'active' "
                "ORDER BY created_at DESC LIMIT 5"
            )
        ]

        contexts_to_encode = []
        pids = []
        for pid, m in res.items():
            m["open_tasks"].sort(key=lambda x: x["created_at"], reverse=True)
            for t in m["open_tasks"]:
                t.pop("created_at", None)

            ctx = {
                "open_tasks": m["open_tasks"],
                "recent_memory": m["recent_memory"],
                "shared_memory": shared_dump,
                "recall": m["recall"],
            }
            # Use compact JSON (FastAPI default) for accurate token measurement.
            contexts_to_encode.append(json.dumps(ctx, separators=(',', ':')))
            pids.append(pid)

        if contexts_to_encode:
            loaded_tokens = _count_tokens_batch(contexts_to_encode)
            for pid, lt in zip(pids, loaded_tokens):
                m = res[pid]
                m["loadedTokens"] = lt
                m["tokenSavings"] = max(0, m["storedTokens"] - m["loadedTokens"])
                m.pop("open_tasks", None)
                m.pop("recent_memory", None)
                m.pop("recall", None)

        return res

    # ---------- GitHub PR Health ----------

    def persist_gh_scan(self, result: dict[str, Any], accounts: list[str]) -> int:
        """Persist a scan result (from GithubClient.scan) into the gh_* tables."""
        scan_id = self.add_gh_scan(
            accounts, result["method"], result["totalRepos"], result["totalPRs"]
        )
        self.add_gh_repos(scan_id, result["repos"])
        self.add_gh_authors(scan_id, result["authors"])
        self.add_gh_labels(scan_id, result["labels"])
        return scan_id

    def add_gh_scan(self, accounts: list[str], method: str, total_repos: int, total_prs: int) -> int:
        return self.execute(
            "INSERT INTO gh_scans(timestamp, accounts, method, total_repos, total_prs) VALUES(?,?,?,?,?)",
            (_now(), ",".join(accounts), method, total_repos, total_prs),
        )

    def add_gh_repos(self, scan_id: int, repos: list[dict[str, Any]]) -> None:
        with self.tx() as conn:
            for r in repos:
                conn.execute(
                    "INSERT INTO gh_repos(scan_id, owner, name, full_name, url, stars, language, is_fork, "
                    "is_archived, is_private, open_prs, draft_prs, no_reviewer, stale_prs, oldest_pr_days, "
                    "open_issues, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        scan_id, r.get("owner"), r.get("name"), r.get("fullName"), r.get("url"),
                        r.get("stars"), r.get("language"), 1 if r.get("fork") else 0,
                        1 if r.get("archived") else 0, 1 if r.get("private") else 0,
                        r.get("openPRs"), r.get("draftPRs"), r.get("noReviewer"), r.get("stalePRs"),
                        r.get("oldestPRDays"), r.get("openIssues"), r.get("updatedRaw"),
                    ),
                )

    def add_gh_authors(self, scan_id: int, counts: dict[str, int]) -> None:
        with self.tx() as conn:
            for author, count in counts.items():
                conn.execute(
                    "INSERT INTO gh_authors(scan_id, author, pr_count) VALUES(?,?,?)",
                    (scan_id, author, count),
                )

    def add_gh_labels(self, scan_id: int, counts: dict[str, int]) -> None:
        with self.tx() as conn:
            for label, count in counts.items():
                conn.execute(
                    "INSERT INTO gh_labels(scan_id, label, pr_count) VALUES(?,?,?)",
                    (scan_id, label, count),
                )

    def latest_gh_scan(self) -> dict[str, Any] | None:
        return self.one("SELECT * FROM gh_scans ORDER BY id DESC LIMIT 1")

    def gh_scan_repos(self, scan_id: int) -> list[dict[str, Any]]:
        return self.q("SELECT * FROM gh_repos WHERE scan_id = ? ORDER BY open_prs DESC", (scan_id,))

    def gh_history(self, limit: int = 30) -> list[dict[str, Any]]:
        return self.q(
            "SELECT * FROM gh_scans ORDER BY id DESC LIMIT ?", (int(limit),)
        )[::-1]

    def gh_top_authors(self, limit: int = 10) -> list[dict[str, Any]]:
        return self.q(
            "SELECT author, SUM(pr_count) AS pr_count FROM gh_authors "
            "GROUP BY author ORDER BY pr_count DESC LIMIT ?",
            (int(limit),),
        )

    def gh_top_labels(self, limit: int = 10) -> list[dict[str, Any]]:
        return self.q(
            "SELECT label, SUM(pr_count) AS pr_count FROM gh_labels "
            "GROUP BY label ORDER BY pr_count DESC LIMIT ?",
            (int(limit),),
        )

    def gh_per_repo_trend(self, top_n: int = 5, limit: int = 30) -> list[dict[str, Any]]:
        rows = self.q(
            "SELECT full_name, open_prs, timestamp FROM gh_repos r "
            "JOIN gh_scans s ON r.scan_id = s.id ORDER BY s.id DESC LIMIT ?",
            (int(top_n * limit),),
        )
        return rows

    def db_backup(self, backup_dir: Path | str | None = None,
                  retention_days: int | None = None) -> dict[str, Any]:
        """Create a consistent backup of the SQLite DB using the SQLite backup API.

        Safe while the server is running (WAL mode): the backup API handles the
        transaction boundary correctly. Writes to /data/backups/index_YYYY-MM-DD_HHMMSS.db
        plus a SHA-256 checksum, then rotates backups based on ``retention_days``
        (default: 7, or from :class:`~server.config.Config`).

        The ``retention_days`` parameter overrides the default 7-day rotation; use
        ``None`` to fall back to the server config value.
        """
        import hashlib
        import os as _os
        # REST/MCP callers pass the configured retention; 7 is the safe default.
        days = retention_days if retention_days is not None else 7
        bdir = Path(backup_dir) if backup_dir else self.db_path.parent / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S")
        out = bdir / f"index_{stamp}.db"
        # Use SQLite's backup API for a consistent snapshot under WAL.
        with self._lock:
            dest = sqlite3.connect(str(out))
            try:
                self._conn.backup(dest)
            finally:
                dest.close()
        checksum = hashlib.sha256(out.read_bytes()).hexdigest()
        (out.with_suffix(out.suffix + ".sha256")).write_text(f"{checksum}  {out.name}\n", encoding="utf-8")
        # Rotation: keep the N most recent backups based on retention_days.
        backups = sorted(bdir.glob("index_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in backups[days:]:
            old.unlink(missing_ok=True)
            old.with_suffix(old.suffix + ".sha256").unlink(missing_ok=True)
        size = out.stat().st_size
        return {
            "file": out.name,
            "size_bytes": size,
            "size_mb": round(size / 1024 / 1024, 2),
            "sha256": checksum,
            "kept": min(len(backups), days),
        }

    async def db_backup_async(self, backup_dir: Path | str | None = None) -> dict[str, Any]:
        """Async backup: runs the SQLite backup in a thread so the event loop is not blocked."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self.db_backup, backup_dir)

    def db_maintenance(self, *, vacuum: bool = True, purge_days: int = 90,
                       purge_exposures_days: int = 60) -> dict[str, Any]:
        """Compact the DB and purge stale audit rows.

        - VACUUM: reclaims disk space and defragments (WAL checkpointed first).
        - purge_feedback: removes memory_feedback rows older than purge_days.
        - purge_exposures: removes memory_recall_exposures rows older than purge_exposures_days.
        """
        report: dict[str, Any] = {}
        with self._lock:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if vacuum:
                self._conn.execute("VACUUM")
            report["wal_checkpointed"] = True
            report["vacuumed"] = vacuum
        report["feedback_purged"] = self.purge_feedback(older_than_days=purge_days)
        cutoff = (datetime.now(timezone.utc) - timedelta(days=purge_exposures_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            cur = self._conn.execute("DELETE FROM memory_recall_exposures WHERE created_at < ?", (cutoff,))
            self._conn.commit()
            report["exposures_purged"] = cur.rowcount
        report["db_size_bytes"] = self.db_path.stat().st_size
        report["db_size_mb"] = round(self.db_path.stat().st_size / 1024 / 1024, 2)
        return report

    def stats(self) -> dict[str, Any]:
        row = self.one("""
            SELECT
                (SELECT COUNT(*) FROM projects WHERE status='active') AS projects,
                (SELECT COUNT(*) FROM memory) AS memory,
                (SELECT COUNT(*) FROM gh_scans) AS scans
        """)
        return {
            "projects": row["projects"] if row else 0,
            "memoryEntries": row["memory"] if row else 0,
            "ghScans": row["scans"] if row else 0,
            "lastUpdate": _now(),
        }

    def purge_feedback(self, older_than_days: int = 90) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            cur = self._conn.execute("DELETE FROM memory_feedback WHERE created_at < ?", (cutoff,))
            self._conn.commit()
            return cur.rowcount

    def purge_expired_memories(self) -> int:
        """Suppress memories whose validity window has passed (valid_until < now)."""
        now = _now()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE memory SET lifecycle_state = 'outdated' "
                "WHERE lifecycle_state = 'active' AND valid_until IS NOT NULL AND valid_until < ?",
                (now,),
            )
            self._conn.commit()
            return cur.rowcount

    def scheduled_purge(self, feedback_days: int = 90, exposures_days: int = 60) -> dict[str, Any]:
        """Run all automatic purges: expired memories + feedback + exposures.

        Called by the scheduler so audit tables never grow unbounded.
        """
        report: dict[str, Any] = {}
        report["expired_memories"] = self.purge_expired_memories()
        report["feedback_purged"] = self.purge_feedback(older_than_days=feedback_days)
        cutoff = (datetime.now(timezone.utc) - timedelta(days=exposures_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            cur = self._conn.execute("DELETE FROM memory_recall_exposures WHERE created_at < ?", (cutoff,))
            self._conn.commit()
            report["exposures_purged"] = cur.rowcount
        return report

    def close(self) -> None:
        with self._lock:
            self._conn.close()