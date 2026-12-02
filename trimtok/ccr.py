"""trimtok CCR: two-tier content-addressed store (LRU + SQLite WAL, zstd). Never raises."""

from __future__ import annotations

import atexit
import hashlib
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

# Optional Zstandard compression
_ZSTD_AVAILABLE = False
_ZSTD_CCTX = None
_ZSTD_DCTX = None
try:
    import zstandard as zstd
    _ZSTD_CCTX = zstd.ZstdCompressor(level=3)
    _ZSTD_DCTX = zstd.ZstdDecompressor()
    _ZSTD_AVAILABLE = True
except Exception:
    pass

import zlib

_BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
# A #ref stub stays in the transcript for weeks, but its original used to expire
# after 24h: measured 30/2,534 refs in active messages still resolved (1.2%).
# 7 days costs ~106 entries/day * ~2KB = ~1.5MB, against a 52MB cap.
DEFAULT_TTL_HOURS = 168
_MAX_MEM_ITEMS = 512
_MAX_MEM_BYTES = 32 * 1024 * 1024  # 32 MB RAM LRU ceiling
# Steady-state write budget. put() on a 1MB payload costs ~26ms, so 250ms is ~10x
# headroom; the 10s used during schema setup is for one-time DDL, not the hot path.
_WRITE_BUSY_TIMEOUT_S = 0.25
_HEX12_RE = re.compile(r"^[0-9a-f]{12,64}$")
_LOCK = threading.Lock()
_ZSTD_LOCK = threading.Lock()
_STORES: OrderedDict[Path, FastCCRStore] = OrderedDict()
_MAX_OPEN_STORES = 8
_GLOBAL_STORE: FastCCRStore | None = None

_PUT_COUNT = 0
_FILE_MEM_LRU: OrderedDict[tuple[Path, str], tuple[str, float]] = OrderedDict()


def default_dir() -> Path:
    """Canonical store directory: TRIMTOK_DATA_DIR > ~/.trimtok.

    Auto-migrates legacy Hermes plugin data if ~/.trimtok is not yet present.
    """
    if os.environ.get("TRIMTOK_DATA_DIR"):
        return Path(os.environ["TRIMTOK_DATA_DIR"]).expanduser()

    home = Path(os.path.expanduser("~"))
    canonical_dir = home / ".trimtok"

    if not canonical_dir.exists():
        legacy_candidates = []
        if os.environ.get("LOCALAPPDATA"):
            legacy_candidates.append(Path(os.environ["LOCALAPPDATA"]) / "hermes" / "plugin-data" / "trimtok")
        legacy_candidates.append(home / ".hermes" / "plugin-data" / "trimtok")
        for legacy in legacy_candidates:
            if legacy.is_dir() and any(legacy.iterdir()):
                try:
                    import shutil
                    canonical_dir.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(legacy, canonical_dir, dirs_exist_ok=True)
                    break
                except Exception:
                    pass

    return canonical_dir


def _to_base62(num: int) -> str:
    if num <= 0:
        return "0"
    out = []
    while num:
        num, rem = divmod(num, 62)
        out.append(_BASE62[rem])
    return "".join(reversed(out))


def _compress_payload(content_str: str) -> bytes | str:
    """Compress content with zstd or zlib if size > 1500 chars, else keep clean UTF-8 str."""
    raw = content_str.encode("utf-8", "replace")
    if len(raw) < 1500:
        return raw.decode("utf-8")
    if _ZSTD_AVAILABLE and _ZSTD_CCTX is not None:
        try:
            with _ZSTD_LOCK:
                return b"zstd:" + _ZSTD_CCTX.compress(raw)
        except Exception:
            pass
    try:
        return b"zlib:" + zlib.compress(raw, level=6)
    except Exception:
        return raw.decode("utf-8")


def _decompress_payload(stored: Any) -> str | None:
    """Decompress zstd, zlib, or raw str content."""
    if stored is None:
        return None
    if isinstance(stored, str):
        return stored
    if isinstance(stored, (bytes, bytearray, memoryview)):
        b = bytes(stored)
        if b.startswith(b"zstd:"):
            if not _ZSTD_AVAILABLE or _ZSTD_DCTX is None:
                return None
            try:
                with _ZSTD_LOCK:
                    return _ZSTD_DCTX.decompress(b[5:]).decode("utf-8", errors="replace")
            except Exception:
                return None
        if b.startswith(b"zlib:"):
            try:
                return zlib.decompress(b[5:]).decode("utf-8", errors="replace")
            except Exception:
                return None
        try:
            return b.decode("utf-8", errors="replace")
        except Exception:
            return None
    return str(stored)


def _is_hex_digest(s: str) -> bool:
    """True if s looks like a hex content digest (>=8 hex chars)."""
    return len(s) >= 8 and all(c in "0123456789abcdef" for c in s.lower())


def _hex_prefix_upper(prefix: str) -> str:
    """Exclusive upper bound for indexed range query `sha >= prefix AND sha < upper`."""
    if not prefix:
        return "g"
    # Increment last hex digit; if all 'f', 'g' is > any lowercase hex string
    chars = list(prefix)
    for i in range(len(chars) - 1, -1, -1):
        v = int(chars[i], 16)
        if v < 15:
            chars[i] = format(v + 1, "x")
            return "".join(chars[: i + 1])
    return "g"


_SHORT_ALIAS_RE = re.compile(r"^c[0-9A-Za-z]+$")


def _norm_ref(ref: str) -> str:
    """`c1` -> `#c1`; everything else is stripped and returned as-is."""
    target = (ref or "").strip()
    if _SHORT_ALIAS_RE.match(target) and len(target) <= 8 and not _is_hex_digest(target):
        return f"#{target}"
    return target


def _is_alias_ref(target: str) -> bool:
    """True for a `#c...` alias, false for a `#<hex>` content digest."""
    bare = target.lstrip("#")
    if _is_hex_digest(bare):
        return False
    return target.startswith("#c") or target.startswith("#")


_MAX_FTS_CHARS = 16_384
_FTS_SIGNAL_RE = re.compile(
    r"(?i)(?:error|exception|traceback|failed|fatal|panic|critical|"
    r"^\s*(?:async\s+)?(?:def|class|function|func|fn|struct|interface|type)\b|^\s*#{1,4}\s)"
)


def _fts_index_text(content: str, max_chars: int = _MAX_FTS_CHARS) -> str:
    """Bound FTS5 plaintext size while keeping head, tail, and middle symbol/fault lines."""
    if not content or len(content) <= max_chars:
        return content
    head_budget = max_chars // 2          # 8,192 chars
    tail_budget = max_chars // 4          # 4,096 chars
    mid_budget = max_chars - head_budget - tail_budget  # 4,096 chars
    head = content[:head_budget]
    tail = content[-tail_budget:]
    sig_lines: list[str] = []
    used = 0
    pos = head_budget
    end = len(content) - tail_budget
    # Stream line-by-line without allocating a full splitlines() list on MB-scale payloads.
    while pos < end and used < mid_budget:
        nl = content.find("\n", pos, end)
        nxt = end if nl == -1 else nl
        if nxt > pos:
            raw_ln = content[pos:min(nxt, pos + 320)]
            s = raw_ln.strip()
            if s and _FTS_SIGNAL_RE.search(s):
                piece = s[:240]
                if used + len(piece) + 1 > mid_budget:
                    break
                sig_lines.append(piece)
                used += len(piece) + 1
        pos = nxt + 1
    parts = [head]
    if sig_lines:
        parts.append("\n".join(sig_lines))
    parts.append(tail)
    return "\n".join(parts)[:max_chars]


def _sanitize_fts5_query(query: str) -> str:
    """Quote each whitespace-separated token so FTS5 parses it literally.

    Only quoting is applied; unicode61 does the tokenising, so any script the
    SQLite build knows about is searchable. Tokens with no alphanumeric
    character are dropped (FTS5 would match nothing and can error on them).
    """
    tokens: list[str] = []
    for tok in re.split(r"\s+", (query or "").strip()):
        if tok and any(ch.isalnum() for ch in tok):
            tokens.append('"' + tok.replace('"', '""') + '"')
    return " ".join(tokens)


class FastCCRStore:
    """Two-Tier content-addressed store: RAM LRU + SQLite WAL with Base62 aliases."""

    def __init__(self, db_dir: Path | None = None, max_mem_items: int = _MAX_MEM_ITEMS) -> None:
        self.base = Path(db_dir) if db_dir else default_dir()
        self.db_path = self.base / "trimtok_ccr_v2.sqlite3"
        self.max_mem_items = max_mem_items
        self._lock = threading.Lock()
        self._mem: OrderedDict[str, str] = OrderedDict()
        self._mem_bytes: int = 0
        self._mem_meta: dict[str, tuple[float, bool]] = {}
        self._alias_mem: dict[str, str] = {}
        self._sha_alias: dict[str, str] = {}
        self._conn: sqlite3.Connection | None = None
        self._alias_seq = 0
        self._writable = False
        self._fts_ok = False
        try:
            self.base.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(self.db_path), check_same_thread=False, timeout=10.0, isolation_level=None
            )
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA temp_store=MEMORY;")
            cur.execute("PRAGMA busy_timeout=10000;")
            cur.execute("PRAGMA journal_size_limit=4194304;")
            cur.execute("PRAGMA wal_autocheckpoint=100;")
            cur.execute(
                "CREATE TABLE IF NOT EXISTS chunks ("
                " sha TEXT PRIMARY KEY, alias TEXT UNIQUE, content BLOB, created_at REAL, pinned INTEGER DEFAULT 0)"
            )
            try:
                cur.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(alias, content);")
                self._fts_ok = True
            except Exception:
                self._fts_ok = False
            # Migrate legacy schema (sha12 column) to new (sha) column and ensure pinned exists.
            try:
                cols = {r[1] for r in cur.execute("PRAGMA table_info(chunks)").fetchall()}
                if "sha" not in cols and "sha12" in cols:
                    cur.execute("ALTER TABLE chunks RENAME COLUMN sha12 TO sha;")
                if "pinned" not in cols:
                    cur.execute("ALTER TABLE chunks ADD COLUMN pinned INTEGER DEFAULT 0;")
            except Exception:
                pass
            cur.execute("CREATE INDEX IF NOT EXISTS idx_alias ON chunks(alias);")
            cur.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);")
            row = cur.execute("SELECT value FROM meta WHERE key='alias_seq'").fetchone()
            self._alias_seq = int(row[0]) if row and str(row[0]).isdigit() else 0
            if self._fts_ok:
                self._backfill_fts(cur)
            cur.execute(f"PRAGMA busy_timeout={int(_WRITE_BUSY_TIMEOUT_S * 1000)};")
            self._writable = True
        except Exception:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    @staticmethod
    def _backfill_fts(cur: sqlite3.Cursor) -> None:
        """Index chunks written before the FTS table existed, once per database."""
        try:
            done = cur.execute("SELECT value FROM meta WHERE key='fts_synced'").fetchone()
            if done and str(done[0]) == "1":
                return
            cur.execute("BEGIN IMMEDIATE")
            done2 = cur.execute("SELECT value FROM meta WHERE key='fts_synced'").fetchone()
            if done2 and str(done2[0]) == "1":
                cur.execute("COMMIT")
                return
            indexed = {r[0] for r in cur.execute("SELECT alias FROM chunks_fts").fetchall()}
            missing = [
                (alias, blob)
                for alias, blob in cur.execute("SELECT alias, content FROM chunks").fetchall()
                if alias and alias not in indexed
            ]
            for alias, blob in missing:
                text = _decompress_payload(blob)
                if text:
                    cur.execute("INSERT INTO chunks_fts (alias, content) VALUES (?, ?)", (alias, _fts_index_text(text)))
            cur.execute(
                "INSERT INTO meta(key, value) VALUES('fts_synced', '1') "
                "ON CONFLICT(key) DO UPDATE SET value='1'"
            )
            cur.execute("COMMIT")
        except Exception:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except Exception:
                    pass
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def put(
        self,
        content: str,
        *,
        ttl_hours: int = DEFAULT_TTL_HOURS,
        max_entries: int = 0,
        max_bytes: int = 0,
    ) -> str:
        """Store content, return Base62 alias (e.g. #c1). Never raises."""
        if not isinstance(content, str) or not content:
            return ""
        try:
            sha = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()
        except Exception:
            return ""
        with self._lock:
            if not self._writable or self._conn is None:
                # Fail open: never emit a retrieval marker that cannot be
                # resolved after a process restart (in-memory-only alias).
                return ""

            # Fast RAM path: verify SQLite row still exists and is within TTL.
            if sha in self._sha_alias and sha in self._mem:
                alias = self._sha_alias[sha]
                now_chk = time.time()
                meta = self._mem_meta.get(sha)
                expired_mem = (
                    ttl_hours > 0
                    and meta is not None
                    and not meta[1]
                    and (now_chk - meta[0]) > (ttl_hours * 3600.0)
                )
                row_chk = None
                if not expired_mem:
                    try:
                        row_chk = self._conn.execute(
                            "SELECT alias, created_at, pinned FROM chunks WHERE sha=?",
                            (sha,),
                        ).fetchone()
                    except Exception:
                        row_chk = None
                if row_chk and row_chk[0]:
                    is_pinned = bool(row_chk[2]) if len(row_chk) > 2 else False
                    row_ts = float(row_chk[1]) if row_chk[1] is not None else now_chk
                    if ttl_hours <= 0 or is_pinned or (now_chk - row_ts) <= (ttl_hours * 3600.0):
                        self._mem.move_to_end(sha)
                        self._mem_meta[sha] = (row_ts, is_pinned)
                        return row_chk[0]
                self._mem.pop(sha, None)
                self._mem_meta.pop(sha, None)
                self._sha_alias.pop(sha, None)
                self._alias_mem.pop(alias, None)

            t_start = time.monotonic()
            for attempt in range(3):
                try:
                    cur = self._conn.cursor()
                    cur.execute("BEGIN IMMEDIATE")
                    now = time.time()
                    row = cur.execute("SELECT alias, created_at, pinned FROM chunks WHERE sha=?", (sha,)).fetchone()
                    if row and row[0]:
                        alias = row[0]
                        is_pinned = bool(row[2]) if len(row) > 2 else False
                        cur.execute("UPDATE chunks SET created_at=? WHERE sha=?", (now, sha))
                        cur.execute("COMMIT")
                        self._set_mem(sha, alias, content, created_at=now, pinned=is_pinned)
                        return alias

                    cur.execute(
                        "INSERT INTO meta (key, value) VALUES ('alias_seq', '1') "
                        "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)"
                    )
                    seq_row = cur.execute("SELECT value FROM meta WHERE key='alias_seq'").fetchone()
                    seq_num = int(seq_row[0]) if seq_row and str(seq_row[0]).isdigit() else 1
                    self._alias_seq = max(self._alias_seq, seq_num)
                    alias = f"#c{_to_base62(seq_num)}"

                    stored_blob = _compress_payload(content)
                    cur.execute(
                        "INSERT INTO chunks (sha, alias, content, created_at) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(sha) DO UPDATE SET content=excluded.content, created_at=excluded.created_at",
                        (sha, alias, stored_blob, now),
                    )
                    if self._fts_ok:
                        try:
                            cur.execute("INSERT INTO chunks_fts (alias, content) VALUES (?, ?)", (alias, _fts_index_text(content)))
                        except Exception:
                            pass
                    evicted_ram: list[tuple[str | None, str | None]] = []
                    # Opportunistic TTL sweep (at most once every 50 writes)
                    if ttl_hours > 0 and (seq_num % 50 == 0):
                        expire_before = now - (ttl_hours * 3600.0)
                        try:
                            for row in cur.execute(
                                "SELECT sha, alias FROM chunks WHERE sha != ? AND created_at < ? AND (pinned IS NULL OR pinned = 0)",
                                (sha, expire_before),
                            ).fetchall():
                                if not row:
                                    continue
                                if row[1] and self._fts_ok:
                                    cur.execute("DELETE FROM chunks_fts WHERE alias = ?", (row[1],))
                                evicted_ram.append((row[0], row[1]))
                        except Exception:
                            pass
                        cur.execute(
                            "DELETE FROM chunks WHERE sha != ? AND created_at < ? AND (pinned IS NULL OR pinned = 0)",
                            (sha, expire_before),
                        )

                    # Opportunistic cap enforcement (respects pinned=1 and NEVER evicts the newly inserted sha)
                    enforce_caps = (
                        (max_entries > 0 and (max_entries <= 50 or seq_num % 25 == 0))
                        or (max_bytes > 0 and (max_bytes <= 1_048_576 or seq_num % 25 == 0))
                    )
                    if enforce_caps:
                        if max_entries > 0:
                            try:
                                total_cnt = int(cur.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] or 0)
                                excess = total_cnt - max_entries
                                if excess > 0:
                                    victims = cur.execute(
                                        "SELECT sha, alias FROM chunks WHERE sha != ? AND (pinned IS NULL OR pinned = 0) "
                                        "ORDER BY created_at ASC LIMIT ?",
                                        (sha, excess),
                                    ).fetchall()
                                    for v_sha, v_alias in victims:
                                        if v_alias and self._fts_ok:
                                            cur.execute("DELETE FROM chunks_fts WHERE alias = ?", (v_alias,))
                                        if v_sha:
                                            cur.execute("DELETE FROM chunks WHERE sha = ?", (v_sha,))
                                        evicted_ram.append((v_sha, v_alias))
                            except Exception:
                                pass
                        if max_bytes > 0:
                            try:
                                p_bytes = int(cur.execute("SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) FROM chunks").fetchone()[0] or 0)
                                try:
                                    fts_lens = dict(cur.execute("SELECT alias, LENGTH(CAST(content AS BLOB)) FROM chunks_fts").fetchall()) if self._fts_ok else {}
                                except Exception:
                                    fts_lens = {}
                                total_bytes = p_bytes + sum(fts_lens.values())
                                if total_bytes > max_bytes:
                                    for v_sha, v_alias, v_sz in cur.execute(
                                        "SELECT sha, alias, LENGTH(CAST(content AS BLOB)) FROM chunks "
                                        "WHERE sha != ? AND (pinned IS NULL OR pinned = 0) ORDER BY created_at ASC",
                                        (sha,),
                                    ).fetchall():
                                        if total_bytes <= max_bytes:
                                            break
                                        if v_alias and self._fts_ok:
                                            cur.execute("DELETE FROM chunks_fts WHERE alias = ?", (v_alias,))
                                        cur.execute("DELETE FROM chunks WHERE sha = ?", (v_sha,))
                                        evicted_ram.append((v_sha, v_alias))
                                        total_bytes -= int(v_sz or 0) + int(fts_lens.pop(v_alias, 0) or 0)
                            except Exception:
                                pass

                    cur.execute("COMMIT")
                    for e_sha, e_alias in evicted_ram:
                        self._forget_ram(e_sha or "", e_alias)
                    self._set_mem(sha, alias, content, created_at=now, pinned=False)
                    return alias
                except sqlite3.OperationalError as exc:
                    try:
                        self._conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    # A lock error that already burned the busy_timeout is not
                    # transient: retrying only multiplies the stall (3 attempts x
                    # 250ms held one tool call for 1.1s; telemetry saw 5042ms).
                    # Retry only failures that came back immediately.
                    is_lock = "locked" in str(exc) or "busy" in str(exc)
                    if is_lock and (time.monotonic() - t_start) >= _WRITE_BUSY_TIMEOUT_S:
                        return ""
                    if attempt < 2:
                        time.sleep(0.015 * (attempt + 1))
                        continue
                    return ""
                except Exception:
                    try:
                        self._conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    # Strict fail-open: never emit an unresolvable in-memory alias!
                    return ""
            return ""

    def get(self, ref: str, *, ttl_hours: int = DEFAULT_TTL_HOURS) -> str | None:
        """Retrieve original content by #ref (e.g. #c1) or sha hash."""
        if not ref:
            return None
        target = _norm_ref(ref)
        with self._lock:
            # A "#<hex>" ref may be a digest (content hash) rather than a CCR
            # alias; resolve by sha prefix in that case.
            is_alias = target.startswith("#") and not _is_hex_digest(target.lstrip("#"))
            if is_alias:
                sha = self._alias_mem.get(target)
            else:
                sha = target.lstrip("#").lower()
            if sha and sha in self._mem:
                meta = self._mem_meta.get(sha)
                mem_expired = (
                    ttl_hours > 0
                    and meta is not None
                    and not meta[1]
                    and (time.time() - meta[0]) > (ttl_hours * 3600.0)
                )
                if not mem_expired:
                    self._mem.move_to_end(sha)
                    return self._mem[sha]
                old_alias = self._sha_alias.get(sha)
                self._forget_ram(sha, old_alias)
                if self._writable and self._conn is not None:
                    try:
                        cur_del = self._conn.execute(
                            "DELETE FROM chunks WHERE sha=? AND (pinned IS NULL OR pinned = 0)", (sha,)
                        )
                        if cur_del.rowcount > 0 and old_alias and self._fts_ok:
                            self._conn.execute("DELETE FROM chunks_fts WHERE alias=?", (old_alias,))
                    except Exception:
                        pass
                return None

            if not self._writable or self._conn is None:
                return self._mem.get(sha) if sha else None

            try:
                cur = self._conn.cursor()
                if is_alias:
                    row = cur.execute(
                        "SELECT sha, alias, content, created_at, pinned FROM chunks WHERE alias=?",
                        (target,),
                    ).fetchone()
                elif not _is_hex_digest(sha):
                    return None
                elif len(sha) < 64:
                    row = cur.execute(
                        "SELECT sha, alias, content, created_at, pinned FROM chunks WHERE sha >= ? AND sha < ? LIMIT 1",
                        (sha, _hex_prefix_upper(sha)),
                    ).fetchone()
                else:
                    row = cur.execute(
                        "SELECT sha, alias, content, created_at, pinned FROM chunks WHERE sha=?",
                        (sha,),
                    ).fetchone()

                if row:
                    sha, row_alias, blob, created_at = row[0], row[1], row[2], row[3]
                    is_pinned = bool(row[4]) if len(row) > 4 else False
                    if (
                        ttl_hours > 0
                        and not is_pinned
                        and created_at is not None
                        and (time.time() - float(created_at)) > (ttl_hours * 3600.0)
                    ):
                        cur.execute("DELETE FROM chunks WHERE sha=?", (sha,))
                        if row_alias and self._fts_ok:
                            try:
                                cur.execute("DELETE FROM chunks_fts WHERE alias=?", (row_alias,))
                            except Exception:
                                pass
                        self._forget_ram(sha, row_alias)
                        return None
                    decomp = _decompress_payload(blob)
                    if decomp is not None:
                        alias = row_alias or (target if target.startswith("#") else f"#{sha}")
                        self._set_mem(
                            sha,
                            alias,
                            decomp,
                            created_at=float(created_at) if created_at is not None else time.time(),
                            pinned=is_pinned,
                        )
                        return decomp
            except Exception:
                return None
        return None

    def _set_mem(
        self,
        sha: str,
        alias: str,
        content: str,
        *,
        created_at: float | None = None,
        pinned: bool = False,
    ) -> None:
        prev = self._mem.get(sha)
        if prev is not None:
            self._mem_bytes = max(0, self._mem_bytes - len(prev))
        self._mem[sha] = content
        self._mem.move_to_end(sha)
        self._mem_bytes += len(content)
        self._mem_meta[sha] = (float(created_at) if created_at is not None else time.time(), bool(pinned))
        self._alias_mem[alias] = sha
        self._sha_alias[sha] = alias
        while len(self._mem) > self.max_mem_items or (len(self._mem) > 1 and self._mem_bytes > _MAX_MEM_BYTES):
            old_sha, old_val = self._mem.popitem(last=False)
            self._mem_bytes = max(0, self._mem_bytes - len(old_val))
            self._mem_meta.pop(old_sha, None)
            old_alias = self._sha_alias.pop(old_sha, None)
            if old_alias:
                self._alias_mem.pop(old_alias, None)

    def stats(self) -> dict[str, int]:
        """Total entries and bytes cached (payload + full-text index)."""
        count = 0
        payload_bytes = 0
        fts_bytes = 0
        with self._lock:
            if self._writable and self._conn is not None:
                try:
                    cur = self._conn.cursor()
                    row = cur.execute("SELECT COUNT(*), SUM(LENGTH(CAST(content AS BLOB))) FROM chunks").fetchone()
                    count = row[0] or 0
                    payload_bytes = row[1] or 0
                    # The FTS5 table keeps a plaintext copy for snippet(); it is
                    # part of the on-disk footprint and must be reported, not hidden.
                    try:
                        fts_bytes = cur.execute(
                            "SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) FROM chunks_fts"
                        ).fetchone()[0] or 0
                    except Exception:
                        fts_bytes = 0
                except Exception:
                    pass
            if not count:
                count = len(self._mem)
                payload_bytes = sum(len(v) for v in self._mem.values())
                fts_bytes = 0
        return {
            "entries": count,
            # `bytes` is the real footprint, so evict_to_size(x) and
            # stats()["bytes"] <= x mean the same thing.
            "bytes": payload_bytes + fts_bytes,
            "payload_bytes": payload_bytes,
            "fts_bytes": fts_bytes,
        }

    def _forget_ram(self, sha: str, alias: str | None) -> None:
        """Drop RAM cache maps for a chunk (no SQLite side effects)."""
        if sha:
            old_val = self._mem.pop(sha, None)
            if old_val is not None:
                self._mem_bytes = max(0, self._mem_bytes - len(old_val))
            self._mem_meta.pop(sha, None)
            old_alias = self._sha_alias.pop(sha, None)
            if old_alias:
                self._alias_mem.pop(old_alias, None)
        if alias:
            self._alias_mem.pop(alias, None)

    def _forget(self, sha: str, alias: str | None) -> None:
        """Drop RAM maps + FTS row for a chunk (the chunks row is the caller's job)."""
        self._forget_ram(sha, alias)
        if alias and self._conn is not None and self._fts_ok:
            try:
                self._conn.execute("DELETE FROM chunks_fts WHERE alias = ?", (alias,))
            except Exception:
                pass

    def evict_to_size(self, max_bytes: int, *, include_pinned: bool = False) -> int:
        """Delete the oldest chunks until payload + FTS index are under `max_bytes`."""
        if max_bytes <= 0:
            return 0
        evicted = 0
        with self._lock:
            if not (self._writable and self._conn is not None):
                return 0
            try:
                cur = self._conn.cursor()
                cur.execute("BEGIN IMMEDIATE")
                row = cur.execute("SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) FROM chunks").fetchone()
                total = int(row[0] or 0)
                try:
                    fts_lens = dict(cur.execute("SELECT alias, LENGTH(CAST(content AS BLOB)) FROM chunks_fts").fetchall()) if self._fts_ok else {}
                except Exception:
                    fts_lens = {}
                total += sum(fts_lens.values())
                if total <= max_bytes:
                    cur.execute("COMMIT")
                    return 0
                pin_clause = "" if include_pinned else " WHERE (pinned IS NULL OR pinned = 0)"
                victims: list[tuple[str, str | None]] = []
                for sha, alias, size in cur.execute(
                    f"SELECT sha, alias, LENGTH(CAST(content AS BLOB)) FROM chunks{pin_clause} ORDER BY created_at ASC"
                ).fetchall():
                    if total <= max_bytes:
                        break
                    if alias and self._fts_ok:
                        cur.execute("DELETE FROM chunks_fts WHERE alias = ?", (alias,))
                    cur.execute("DELETE FROM chunks WHERE sha = ?", (sha,))
                    victims.append((sha, alias))
                    total -= int(size or 0) + int(fts_lens.pop(alias, 0) or 0)
                    evicted += 1
                cur.execute("COMMIT")
                for sha, alias in victims:
                    self._forget_ram(sha, alias)
                if evicted:
                    self._conn.execute("VACUUM")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
        return evicted

    def set_ttl_hours(self, hours: int) -> None:
        """Persist the retention window in the store's meta table."""
        if hours <= 0:
            return
        with self._lock:
            if not (self._writable and self._conn is not None):
                return
            try:
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES('ttl_hours', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(int(hours)),),
                )
                self._conn.commit()
            except Exception:
                pass

    def ttl_hours(self, default: int = 24) -> int:
        with self._lock:
            if self._writable and self._conn is not None:
                try:
                    row = self._conn.execute(
                        "SELECT value FROM meta WHERE key='ttl_hours'"
                    ).fetchone()
                    if row and str(row[0]).isdigit():
                        return int(row[0])
                except Exception:
                    pass
        return default

    def purge(self, *, before_seconds: float = 0, include_pinned: bool = False) -> int:
        """Purge stored chunks (all when before_seconds <= 0, or older than before_seconds)."""
        count = 0
        with self._lock:
            if self._writable and self._conn is not None:
                try:
                    cur = self._conn.cursor()
                    cur.execute("BEGIN IMMEDIATE")
                    pin_and = "" if include_pinned else " AND (pinned IS NULL OR pinned = 0)"
                    clear_all = False
                    victims: list[tuple[str, str | None]] = []
                    if before_seconds > 0:
                        cutoff = time.time() - before_seconds
                        rows = cur.execute(
                            f"SELECT sha, alias FROM chunks WHERE created_at < ?{pin_and}",
                            (cutoff,),
                        ).fetchall()
                        count = len(rows)
                        for sha, alias in rows:
                            if alias and self._fts_ok:
                                cur.execute("DELETE FROM chunks_fts WHERE alias = ?", (alias,))
                            victims.append((sha, alias))
                        cur.execute(f"DELETE FROM chunks WHERE created_at < ?{pin_and}", (cutoff,))
                    elif include_pinned:
                        row = cur.execute("SELECT COUNT(*) FROM chunks").fetchone()
                        count = row[0] or 0
                        cur.execute("DELETE FROM chunks")
                        if self._fts_ok:
                            try:
                                cur.execute("DELETE FROM chunks_fts")
                            except Exception:
                                pass
                        clear_all = True
                    else:
                        rows = cur.execute(
                            "SELECT sha, alias FROM chunks WHERE (pinned IS NULL OR pinned = 0)"
                        ).fetchall()
                        count = len(rows)
                        for sha, alias in rows:
                            if alias and self._fts_ok:
                                cur.execute("DELETE FROM chunks_fts WHERE alias = ?", (alias,))
                            victims.append((sha, alias))
                        cur.execute("DELETE FROM chunks WHERE (pinned IS NULL OR pinned = 0)")
                    cur.execute("COMMIT")
                    if clear_all:
                        self._mem.clear()
                        self._mem_bytes = 0
                        self._mem_meta.clear()
                        self._alias_mem.clear()
                        self._sha_alias.clear()
                    else:
                        for sha, alias in victims:
                            self._forget_ram(sha, alias)
                    if count:
                        self._conn.execute("VACUUM")
                except Exception:
                    try:
                        self._conn.execute("ROLLBACK")
                    except Exception:
                        pass
            elif before_seconds <= 0 and include_pinned:
                self._mem.clear()
                self._mem_bytes = 0
                self._mem_meta.clear()
                self._alias_mem.clear()
                self._sha_alias.clear()
        return count

    def pin(self, ref: str) -> bool:
        """Mark a chunk as pinned so it will not be deleted by TTL sweep."""
        if not ref:
            return False
        target = _norm_ref(ref)
        with self._lock:
            if not self._writable or self._conn is None:
                return False
            try:
                cur = self._conn.cursor()
                if _is_alias_ref(target):
                    row = cur.execute("SELECT sha FROM chunks WHERE alias = ?", (target,)).fetchone()
                    sha = row[0] if row else ""
                    cur.execute("UPDATE chunks SET pinned = 1 WHERE alias = ?", (target,))
                else:
                    bare = target.lstrip("#").lower()
                    if not _is_hex_digest(bare):
                        return False
                    row = cur.execute(
                        "SELECT sha FROM chunks WHERE sha >= ? AND sha < ? LIMIT 1",
                        (bare, _hex_prefix_upper(bare)),
                    ).fetchone()
                    if not row:
                        return False
                    sha = row[0]
                    cur.execute("UPDATE chunks SET pinned = 1 WHERE sha = ?", (sha,))
                if sha and sha in self._mem_meta:
                    self._mem_meta[sha] = (self._mem_meta[sha][0], True)
                return cur.rowcount > 0
            except Exception:
                return False

    def unpin(self, ref: str) -> bool:
        """Unpin a chunk, allowing it to expire according to TTL."""
        if not ref:
            return False
        target = _norm_ref(ref)
        with self._lock:
            if not self._writable or self._conn is None:
                return False
            try:
                cur = self._conn.cursor()
                if _is_alias_ref(target):
                    row = cur.execute("SELECT sha, alias FROM chunks WHERE alias = ?", (target,)).fetchone()
                    sha = row[0] if row else ""
                    alias = row[1] if row else target
                    cur.execute("UPDATE chunks SET pinned = 0 WHERE alias = ?", (target,))
                else:
                    bare = target.lstrip("#").lower()
                    if not _is_hex_digest(bare):
                        return False
                    row = cur.execute(
                        "SELECT sha, alias FROM chunks WHERE sha >= ? AND sha < ? LIMIT 1",
                        (bare, _hex_prefix_upper(bare)),
                    ).fetchone()
                    if not row:
                        return False
                    sha, alias = row[0], row[1]
                    cur.execute("UPDATE chunks SET pinned = 0 WHERE sha = ?", (sha,))
                if sha:
                    self._forget_ram(sha, alias)
                return cur.rowcount > 0
            except Exception:
                return False

    def search(self, query: str, limit: int = 5, ttl_hours: int = DEFAULT_TTL_HOURS) -> list[dict[str, Any]]:
        """Search stored CCR payloads via SQLite FTS5 BM25. Never raises."""
        fts_query = _sanitize_fts5_query(query)
        if not fts_query:
            return []
        with self._lock:
            if not (self._writable and self._conn is not None) or not self._fts_ok:
                return []
            try:
                cur = self._conn.cursor()
                # Join chunks so hits respect TTL and pinning: an alias that
                # get() would refuse to serve must not be offered by search().
                sql = (
                    "SELECT f.alias, snippet(chunks_fts, 1, '<b>', '</b>', '...', 15), f.rank "
                    "FROM chunks_fts f JOIN chunks c ON c.alias = f.alias "
                    "WHERE chunks_fts MATCH ? AND (c.pinned = 1 OR c.created_at IS NULL OR c.created_at >= ?) "
                    "ORDER BY f.rank LIMIT ?"
                )
                cutoff = time.time() - (ttl_hours * 3600.0) if ttl_hours > 0 else 0.0
                hits: list[dict[str, Any]] = []
                for row in cur.execute(sql, (fts_query, cutoff, max(1, limit))).fetchall():
                    hits.append({
                        "alias": row[0] or "",
                        "snippet": row[1] if row[1] else "",
                        "rank": float(row[2]) if row[2] is not None else 0.0,
                    })
                return hits
            except Exception:
                return []


# ---------------------------------------------------------------------------
# File-Based CCR Operations (Legacy & Seaming support when dir is passed)
# ---------------------------------------------------------------------------
def _file_put(
    content: str,
    base: Path,
    max_entries: int = 1000,
    max_bytes: int = 50 * 1024 * 1024,
    ttl_hours: int = DEFAULT_TTL_HOURS,
) -> str:
    global _PUT_COUNT
    temp_path: Path | None = None
    try:
        base.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8", "replace")
        digest = hashlib.sha256(data).hexdigest()[:12]
        path = base / (digest + ".txt")
        if not path.exists():
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=base, prefix=f".{digest}.", suffix=".tmp", delete=False
            ) as f:
                temp_path = Path(f.name)
                f.write(data)
                f.flush()
            for attempt in range(5):
                try:
                    os.replace(temp_path, path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02 * (2 ** attempt))
            temp_path = None
        with _LOCK:
            _PUT_COUNT += 1
            _FILE_MEM_LRU[(base, digest)] = (content, time.time())
            _FILE_MEM_LRU.move_to_end((base, digest))
            if len(_FILE_MEM_LRU) > _MAX_MEM_ITEMS:
                _FILE_MEM_LRU.popitem(last=False)
            if _PUT_COUNT % 16 == 0:
                _file_evict(base, max_entries, max_bytes, ttl_hours)
        return digest
    except Exception:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except Exception:
                pass
        return ""


def _file_get(digest: str, base: Path, ttl_hours: int = DEFAULT_TTL_HOURS) -> str | None:
    try:
        clean = "".join(c for c in (digest or "") if c in "0123456789abcdef")[:16]
        if not clean:
            return None
        direct = base / (clean + ".txt")
        if direct.is_file():
            match = direct
        else:
            matches = sorted(base.glob(clean + "*.txt"))
            if len(matches) != 1:
                return None
            match = matches[0]
        cutoff = time.time() - max(0, ttl_hours) * 3600
        st = match.stat()
        # ttl_hours=0 means "no expiry" here, matching the SQLite tier; it must
        # not turn a read into a delete.
        if ttl_hours > 0 and st.st_mtime < cutoff:
            match.unlink(missing_ok=True)
            with _LOCK:
                _FILE_MEM_LRU.pop((base, match.stem), None)
            return None
        key = (base, match.stem)
        with _LOCK:
            if key in _FILE_MEM_LRU and _FILE_MEM_LRU[key][1] >= st.st_mtime:
                _FILE_MEM_LRU.move_to_end(key)
                return _FILE_MEM_LRU[key][0]
        text = match.read_text(encoding="utf-8", errors="replace")
        with _LOCK:
            _FILE_MEM_LRU[key] = (text, st.st_mtime)
            _FILE_MEM_LRU.move_to_end(key)
            if len(_FILE_MEM_LRU) > _MAX_MEM_ITEMS:
                _FILE_MEM_LRU.popitem(last=False)
        return text
    except Exception:
        return None


def _file_evict(base: Path, max_entries: int, max_bytes: int, ttl_hours: int) -> None:
    try:
        cutoff = time.time() - (ttl_hours * 3600)
        files = []
        for p in base.glob("*.txt"):
            try:
                st = p.stat()
                if ttl_hours > 0 and st.st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                else:
                    files.append((p, st))
            except Exception:
                pass
        files.sort(key=lambda t: t[1].st_mtime)
        while len(files) > max_entries:
            p, _ = files.pop(0)
            p.unlink(missing_ok=True)
        total = sum(st.st_size for _, st in files)
        while files and total > max_bytes:
            p, st = files.pop(0)
            p.unlink(missing_ok=True)
            total -= st.st_size
    except Exception:
        pass


def _file_stats(base: Path, ttl_hours: int = DEFAULT_TTL_HOURS) -> dict[str, int]:
    try:
        if not base.exists():
            return {"entries": 0, "bytes": 0}
        cutoff = time.time() - max(0, ttl_hours) * 3600
        files = []
        for p in base.glob("*.txt"):
            try:
                st = p.stat()
                if ttl_hours > 0 and st.st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                else:
                    files.append((p, st))
            except Exception:
                pass
        return {"entries": len(files), "bytes": sum(st.st_size for _, st in files)}
    except Exception:
        return {"entries": 0, "bytes": 0}


def _file_purge(base: Path, before_seconds: float = 0) -> int:
    try:
        if not base.exists():
            return 0
        now = time.time()
        purged = 0
        for p in base.glob("*.txt"):
            if before_seconds <= 0 or (now - p.stat().st_mtime) > before_seconds:
                p.unlink(missing_ok=True)
                with _LOCK:
                    _FILE_MEM_LRU.pop((base, p.stem), None)
                purged += 1
        return purged
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# Public Facade
# ---------------------------------------------------------------------------
def _get_store(base_dir: Path | None = None) -> FastCCRStore:
    raw = Path(base_dir) if base_dir else default_dir()
    try:
        key = raw.resolve()
    except Exception:
        key = raw
    global _GLOBAL_STORE
    with _LOCK:
        store = _STORES.get(key)
        if store is not None:
            _STORES.move_to_end(key)
            _GLOBAL_STORE = store
            return store
        store = FastCCRStore(raw)
        _STORES[key] = store
        _GLOBAL_STORE = store
        while len(_STORES) > _MAX_OPEN_STORES:
            _, evicted = _STORES.popitem(last=False)
            evicted.close()
        return store


def close(dir: Path | None = None) -> None:
    global _GLOBAL_STORE
    with _LOCK:
        if dir is None:
            for st in _STORES.values():
                st.close()
            _STORES.clear()
            _GLOBAL_STORE = None
        else:
            raw = Path(dir)
            try:
                key = raw.resolve()
            except Exception:
                key = raw
            st = _STORES.pop(key, None)
            if st is not None:
                st.close()
                if _GLOBAL_STORE is st:
                    _GLOBAL_STORE = None


def put(content: str, *, dir: Path | None = None, ttl_hours: int = DEFAULT_TTL_HOURS, **kwargs: Any) -> str:
    """Store content, return alias ref or digest. Never raises."""
    try:
        if dir is not None:
            return _file_put(content, Path(dir), ttl_hours=ttl_hours, **kwargs)
        max_entries = int(kwargs.get("max_entries") or 0)
        max_bytes = int(kwargs.get("max_bytes") or 0)
        return _get_store().put(
            content,
            ttl_hours=ttl_hours,
            max_entries=max_entries,
            max_bytes=max_bytes,
        )
    except Exception:
        return ""


def _fallback_dirs(primary: Path) -> list[Path]:
    """Return existing secondary CCR directories from TRIMTOK_FALLBACK_DIR."""
    raw = os.environ.get("TRIMTOK_FALLBACK_DIR", "").strip()
    if not raw:
        return []
    out: list[Path] = []
    try:
        prim_res = primary.resolve()
    except OSError:
        prim_res = primary
    for part in raw.split(os.pathsep):
        part = part.strip()
        if not part:
            continue
        p = Path(part).expanduser()
        if not p.is_dir():
            continue
        try:
            if p.resolve() == prim_res:
                continue
        except OSError:
            pass
        out.append(p)
    return out


def _get_from_dir(target: str, base: Path, *, ttl_hours: int) -> str | None:
    if _is_alias_ref(_norm_ref(target)):
        return _get_store(base).get(target, ttl_hours=ttl_hours)
    store_res = _get_store(base).get(target, ttl_hours=ttl_hours)
    if store_res is not None:
        return store_res
    return _file_get(target, base, ttl_hours=ttl_hours)


def get(ref: str, *, dir: Path | None = None, ttl_hours: int = DEFAULT_TTL_HOURS, **kwargs: Any) -> str | None:
    """Retrieve content by #c... alias or 12-char hex digest."""
    try:
        if not ref:
            return None
        target = ref.strip()
        base = Path(dir) if dir else default_dir()
        res = _get_from_dir(target, base, ttl_hours=ttl_hours)
        if res is not None:
            return res
        if dir is None:
            for fb in _fallback_dirs(base):
                res = _get_from_dir(target, fb, ttl_hours=ttl_hours)
                if res is not None:
                    return res
        return None
    except Exception:
        return None


def evict_to_size(max_bytes: int, *, dir: Path | None = None) -> int:
    """Drop the oldest cached chunks until the store fits under `max_bytes`."""
    try:
        if dir is not None:
            base = Path(dir)
            files = sorted(
                (p for p in base.glob("*.txt") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
            )
            total = sum(p.stat().st_size for p in files)
            evicted = 0
            for p in files:
                if total <= max_bytes:
                    break
                try:
                    total -= p.stat().st_size
                    p.unlink()
                    evicted += 1
                except Exception:
                    pass
            return evicted
        return _get_store().evict_to_size(max_bytes)
    except Exception:
        return 0


def set_ttl_hours(hours: int, *, dir: Path | None = None) -> None:
    """Persist the CCR retention window (hours)."""
    try:
        if dir is not None:
            meta = Path(dir) / "ttl_hours.txt"
            meta.write_text(str(int(hours)), encoding="utf-8")
            return
        _get_store().set_ttl_hours(int(hours))
    except Exception:
        pass


def stats(*, dir: Path | None = None, ttl_hours: int = DEFAULT_TTL_HOURS, **kwargs: Any) -> dict[str, int]:
    try:
        if dir is not None:
            return _file_stats(Path(dir), ttl_hours=ttl_hours)
        return _get_store().stats()
    except Exception:
        return {"entries": 0, "bytes": 0}



def purge(*, dir: Path | None = None, before_seconds: float = 0, include_pinned: bool = False, **kwargs: Any) -> int:
    try:
        if dir is not None:
            return _file_purge(Path(dir), before_seconds=before_seconds)
        return _get_store().purge(before_seconds=before_seconds, include_pinned=include_pinned)
    except Exception:
        return 0


def resolve_hash(ref: str) -> str | None:
    """Resolve an alias #c... or hex digest to the canonical 12-hex hash."""
    if not ref:
        return None
    target = _norm_ref(ref)
    bare = target.lstrip("#")
    if _HEX12_RE.match(bare):
        return bare[:12]
    store = _get_store()
    with store._lock:
        sha = store._alias_mem.get(target)
        if sha:
            return sha[:12]
        if target.startswith("#") and store._writable and store._conn is not None:
            try:
                row = store._conn.execute(
                    "SELECT sha FROM chunks WHERE alias=?", (target,)
                ).fetchone()
                if row and row[0]:
                    store._alias_mem[target] = row[0]
                    store._sha_alias[row[0]] = target
                    return row[0][:12]
            except Exception:
                pass
    return None


def pin(ref: str, *, dir: Path | None = None) -> bool:
    """Pin a CCR chunk by ref or hash to prevent TTL eviction."""
    try:
        base = Path(dir) if dir else default_dir()
        return _get_store(base).pin(ref)
    except Exception:
        return False


def unpin(ref: str, *, dir: Path | None = None) -> bool:
    """Unpin a CCR chunk by ref or hash."""
    try:
        base = Path(dir) if dir else default_dir()
        return _get_store(base).unpin(ref)
    except Exception:
        return False


def search(query: str, limit: int = 5, *, dir: Path | None = None, ttl_hours: int = DEFAULT_TTL_HOURS) -> list[dict[str, Any]]:
    """Search stored CCR payloads via SQLite FTS5 BM25."""
    try:
        base = Path(dir) if dir else default_dir()
        return _get_store(base).search(query, limit=limit, ttl_hours=ttl_hours)
    except Exception:
        return []


def fts_ready(*, dir: Path | None = None) -> bool:
    """False when this SQLite build has no FTS5, so callers can say so instead of 'no hits'."""
    try:
        base = Path(dir) if dir else default_dir()
        return bool(_get_store(base)._fts_ok)
    except Exception:
        return False


atexit.register(close)
