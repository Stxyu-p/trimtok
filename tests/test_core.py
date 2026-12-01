"""trimtok Phase 1 tests: stdlib assert-based (ponytail rule). Run: python test_core.py"""

import os
import sys
import tempfile
import time
from pathlib import Path as _Path

import atexit as _atexit, shutil as _shutil
_OWN_TMP_DIR = tempfile.mkdtemp(prefix="trimtok-test-core-") if "TRIMTOK_DATA_DIR" not in os.environ else None
if _OWN_TMP_DIR:
    os.environ["TRIMTOK_DATA_DIR"] = _OWN_TMP_DIR
    def _cleanup_tmp():
        try:
            from trimtok import ccr as _ccr
            _ccr.close(_Path(_OWN_TMP_DIR))
        except Exception:
            pass
        _shutil.rmtree(_OWN_TMP_DIR, ignore_errors=True)
    _atexit.register(_cleanup_tmp)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from trimtok.core import LEGEND, SENTINEL_RE, compress_terminal, detect_kind, is_important, strip_ansi
from trimtok.ccr import get as ccr_get, put as ccr_put, stats as ccr_stats
from trimtok.ccr import default_dir as ccr_default_dir
import trimtok as plugin


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        check.failed += 1
check.failed = 0

check("direct-test-ccr-isolated", ccr_default_dir() == _Path(os.environ["TRIMTOK_DATA_DIR"]))
check("terminal-json-toon-shape", plugin._terminal_shape({"kind": "json_toon"}) == "json")
check("terminal-mixed-toon-shape", plugin._terminal_shape({"kind": "json_toon_buckets"}) == "json")
check("tool-json-toon-shape", plugin._tool_shape({"kind": "json_toon"}) == "json")
check("tool-mixed-toon-shape", plugin._tool_shape({"kind": "json_toon_buckets"}) == "json")


# 1. small output passthrough
out, st = compress_terminal("ls", "a\nb\n")
check("small-passthrough", out == "a\nb\n" and st["gate"] == "passthrough_small")

# 2. non-str passthrough
out, st = compress_terminal("x", None)
check("non-str-passthrough", out is None and st["gate"] == "passthrough_non_str")

# 3. noisy log folds repeats, keeps errors
lines = ["2026-10-11 20:00:01 INFO heartbeat ok"] * 50
lines.insert(10, "2026-10-11 20:00:01 ERROR boom failed")
big = "\n".join(lines) + "\n" + "x" * 1500
out, st = compress_terminal("pytest", big)
check("log-gate-ok", st["gate"] == "ok")
check("log-keeps-error", "ERROR boom failed" in out)
check("log-marker-head", out.startswith("[tt:terminal"))
check("log-legend-second", out.split("\n")[1] == LEGEND)
check("log-saved", st["saved_chars"] > 0)

# 4. never-inflate: random-ish unique lines that would grow -> revert
uniq = "\n".join(f"unique-line-{i}-abcdef" for i in range(300)) + "\n" + "y" * 500
out2, st2 = compress_terminal("echo", uniq)
check("never-inflate", st2["gate"] in ("ok", "reverted_gate") and len(out2) <= len(uniq))

# 5. idempotency: already-compressed passes through (gate name may vary by size)
out3, st3 = compress_terminal("pytest", out)
check("idempotent", out3 == out and st3["gate"].startswith("passthrough"))
# W10: bare "[tt:word" mentions in legit logs must NOT trip the sentinel gate
_fp = ("x" * 1900) + "\n[tt:note this is just log text\n" + ("data line payload here\n" * 200)
_fp_out, _fp_st = compress_terminal("cat", _fp)
check("sentinel-no-false-positive", _fp_st["gate"] != "passthrough_sentinel")
check("sentinel-real-marker", bool(SENTINEL_RE.search("[tt:seen lines=60 retrieve:abc123def456]")))
check("sentinel-v2-ref", bool(SENTINEL_RE.search("[@#c7]")) and bool(SENTINEL_RE.search("[@#c1x5]")) and bool(SENTINEL_RE.search("[tt:terminal kind=log hidden=42 #c1]")))
check("sentinel-bare-mention", not SENTINEL_RE.search("[tt:note this is just log"))

# 6. TRIMTOK_KEEP: lines survive windowing
many = [f"line {i} filler text here" for i in range(400)]
many[350] = "TRIMTOK_KEEP: account 123 balance 456.78"
big2 = "\n".join(many)
out4, st4 = compress_terminal("dump", big2)
check("keep-prefix", "TRIMTOK_KEEP: account 123 balance 456.78" in out4)

# 7. ANSI stripped
ansi = "\x1b[31m" + "red line\n" * 100 + "\x1b[0m" + "z" * 1500
out5, st5 = compress_terminal("ls --color", ansi)
check("ansi-stripped", "\x1b[" not in out5)

# 8. CCR roundtrip + TTL/evict basics
with tempfile.TemporaryDirectory() as td:
    from pathlib import Path
    import json
    d = Path(td)
    sample_text = "line 1 alpha\nline 2 needle here\nline 3 beta\nline 4 needle again\nline 5 gamma\n"
    h = ccr_put(sample_text * 50, dir=d)
    check("ccr-put", len(h) == 12)
    check("ccr-get", (ccr_get(h, dir=d) or "").startswith("line 1 alpha"))
    check("ccr-missing", ccr_get("deadbeef1234", dir=d) is None)
    check("ccr-bad-hash", ccr_get("!!!", dir=d) is None)

    expired_read = ccr_put("expired read entry", dir=d)
    expired_read_path = d / (expired_read + ".txt")
    old_time = time.time() - 2 * 3600
    os.utime(expired_read_path, (old_time, old_time))
    check(
        "ccr-get-removes-expired",
        ccr_get(expired_read, dir=d, ttl_hours=1) is None and not expired_read_path.exists(),
    )

    # A failed atomic publish must not leave a partial cache entry or temp file.
    from unittest.mock import patch
    failed_d = d / "failed-write"
    failed_d.mkdir()
    with patch("trimtok.ccr.os.replace", side_effect=OSError("simulated publish failure")):
        failed_hash = ccr_put("content that cannot be published", dir=failed_d)
    check("ccr-write-failure-cleans-temp", failed_hash == "" and not list(failed_d.iterdir()))

    # Status/stat sweeps remove expired files even without another cache write.
    expiry_d = d / "expiry"
    fresh_hash = ccr_put("fresh entry", dir=expiry_d)
    expired_hash = ccr_put("expired entry", dir=expiry_d)
    expired_path = expiry_d / (expired_hash + ".txt")
    old_time = time.time() - 2 * 3600
    os.utime(expired_path, (old_time, old_time))
    try:
        expiry_stats = ccr_stats(dir=expiry_d, ttl_hours=1)
        expiry_ok = (
            expiry_stats == {"entries": 1, "bytes": len("fresh entry")}
            and not expired_path.exists()
            and (expiry_d / (fresh_hash + ".txt")).exists()
        )
    except TypeError:
        expiry_ok = False
    check("ccr-stats-removes-expired", expiry_ok)

    # CCR Pinning protects chunks from TTL sweep
    from trimtok.ccr import _get_store, pin as ccr_pin, unpin as ccr_unpin
    pin_d = d / "pinning"
    pin_d.mkdir()
    store = _get_store(pin_d)
    pin_ref = store.put("important pinned content")
    cur = store._conn.cursor()
    cur.execute("UPDATE chunks SET created_at = ? WHERE alias = ?", (time.time() - 48 * 3600, pin_ref))
    store._conn.commit()
    pinned_ok = ccr_pin(pin_ref, dir=pin_d)
    retrieved_pinned = store.get(pin_ref, ttl_hours=24)
    unpinned_ok = ccr_unpin(pin_ref, dir=pin_d)
    retrieved_expired = store.get(pin_ref, ttl_hours=24)
    check("ccr-pin-protects-from-ttl", pinned_ok and retrieved_pinned == "important pinned content")
    check("ccr-unpin-allows-expiry", unpinned_ok and retrieved_expired is None)

    # Windows cannot delete a temp dir while its SQLite store is still open.
    from trimtok import ccr as _ccr
    _ccr.close(pin_d)
    _ccr.close(d)
    store.close()

    # Failed cache storage must leave terminal and tool outputs uncompressed.
    import trimtok as plugin
    class _Config:
        @staticmethod
        def get_config(key, default):
            # Test doubles must never write production telemetry: mocked-gate rows
            # in the real usage.jsonl distorted every real-world measurement.
            return False if key == "usage_enabled" else default
    plugin._on_transform._ctx = _Config()
    plugin._on_tool_result._ctx = _Config()
    with patch("trimtok.ccr_put", return_value=""):
        check("transform-fails-open-without-ccr", plugin._on_transform(command="pytest", output=big) is None)
        payload = json.dumps({"items": [{"id": i, "name": "x" * 40} for i in range(100)]}, indent=2)
        check(
            "tool-result-fails-open-without-ccr",
            plugin._on_tool_result(tool_name="search_files", result=payload) is None,
        )

    class _ConfigValues:
        def __init__(self, values):
            self.values = {**values, "usage_enabled": False}

        def get_config(self, key, default):
            return self.values.get(key, default)

    plugin._on_transform._ctx = _ConfigValues({"exclude_commands": ["git status"]})
    with patch.object(plugin, "compress_terminal", return_value=("unchanged", {"gate": "small"})) as compress_call:
        excluded = plugin._on_transform(command="GIT   status --short", output=big)
    check("exclude-command-normalized-prefix", excluded is None and not compress_call.called)

    with patch.object(plugin, "compress_terminal", return_value=("unchanged", {"gate": "small"})) as compress_call:
        plugin._on_transform(command="git statusx", output=big)
    check("exclude-command-prefix-boundary", compress_call.called)

    plugin._on_transform._ctx = _ConfigValues({"exclude_commands": "git status"})
    with patch.object(plugin, "compress_terminal", return_value=("unchanged", {"gate": "small"})) as compress_call:
        plugin._on_transform(command="git status", output=big)
    check("exclude-command-invalid-config-ignored", compress_call.called)

    plugin._on_tool_result._ctx = _ConfigValues({"exclude_tools": ["Read_File"]})
    with patch.object(plugin, "compress_tool_result", return_value=("unchanged", {"gate": "small"})) as compress_call:
        excluded = plugin._on_tool_result(tool_name="read_file", result=payload)
    check("exclude-tool-case-insensitive-exact", excluded is None and not compress_call.called)

    plugin._on_tool_result._ctx = _ConfigValues({"exclude_tools": ["read_file"]})
    with patch.object(plugin, "compress_tool_result", return_value=("unchanged", {"gate": "small"})) as compress_call:
        plugin._on_tool_result(tool_name="read_file_extra", result=payload)
    check("exclude-tool-exact-name", compress_call.called)

    # 8b. retrieve tool with pagination and grep
    from trimtok import _handle_retrieve
    # monkeypatch default_dir for test
    from trimtok import ccr
    from trimtok import ccr as ccr_v2
    orig_dir = ccr.default_dir
    ccr.default_dir = lambda: d
    try:
        res_full = json.loads(_handle_retrieve({"hash": h}))
        check("retrieve-full", "original_content" in res_full and res_full["total_lines"] > 10)

        res_slice = json.loads(_handle_retrieve({"hash": h, "offset": 2, "limit": 2}))
        check("retrieve-slice", "2|line 2 needle here" in res_slice["lines"] and res_slice["returned_lines"] == 2)

        res_grep = json.loads(_handle_retrieve({"hash": h, "grep": "needle"}))
        check("retrieve-grep", res_grep["matches_count"] == 100 and "needle here" in res_grep["matches"])

        compile_grep = getattr(plugin, "_compile_grep", None)
        if compile_grep:
            try:
                compile_grep("(a+)+$")
                unsafe_rejected = False
            except ValueError:
                unsafe_rejected = True
            try:
                compile_grep("x" * 257)
                oversized_rejected = False
            except ValueError:
                oversized_rejected = True
        else:
            unsafe_rejected = oversized_rejected = False
        check("grep-rejects-unsafe-regex", unsafe_rejected)
        check("grep-rejects-oversized-pattern", oversized_rejected)
        check("grep-allows-bounded-pattern", compile_grep is not None and bool(compile_grep("foo.*bar").search("FOO---BAR")))
        check("grep-allows-escaped-delimiters", compile_grep is not None and bool(compile_grep(r"\(foo\)").search("(FOO)")))

        many_matches = "\n".join(["match line"] * 1200)
        many_hash = ccr_put(many_matches, dir=d)
        bounded = json.loads(_handle_retrieve({"hash": many_hash, "grep": "match"}))
        check(
            "retrieve-grep-bounds-output",
            bounded.get("matches_count") == 1200
            and bounded.get("truncated") is True
            and len(bounded.get("matches", "")) <= 100_000,
        )
        with patch.object(plugin, "ccr_get", return_value="x" * 1_000_001):
            oversized_input = json.loads(_handle_retrieve({"hash": h, "grep": "x"}))
        check("retrieve-grep-rejects-oversized-input", "error" in oversized_input)
    finally:
        ccr.default_dir = orig_dir
        ccr_v2.close(dir=d)

# 9. detect kinds
check("detect-diff", detect_kind("diff --git a/b\n@@ -1 +1 @@\n-x\n+y\n" * 30) == "diff")
check("detect-log", detect_kind("Traceback (most recent call last):\n  File x\n" * 30) == "log")
check("detect-search", detect_kind("memcore/core.py:604:def promote():\n" * 60) == "search")

# Audit history is bounded and status includes the retained rotated segment.
with tempfile.TemporaryDirectory() as td:
    from pathlib import Path
    from unittest.mock import patch
    audit_path = Path(td) / "audit.jsonl"
    # 400B fits three ~131B entries (audit entries now carry ts+version), so the
    # cap still forces rotation while leaving real rows for `status` to count.
    with patch.object(plugin, "_audit_path", return_value=audit_path), \
         patch.object(plugin, "_MAX_AUDIT_BYTES", 400, create=True), \
         patch.object(ccr, "default_dir", return_value=Path(td)):
        for saved in range(1, 11):
            plugin._audit({"saved_chars": saved, "detail": "x" * 60})
        backup = audit_path.with_name(audit_path.name + ".1")
        status = plugin._handle_ts_command("status")
        bounded_files = audit_path.exists() and backup.exists()
        bounded_sizes = bounded_files and audit_path.stat().st_size <= 400 and backup.stat().st_size <= 400
        check("audit-log-rotates-with-cap", bounded_sizes)
        check("audit-status-includes-rotated-log", "4 transforms logged" in status and "~34 chars saved" in status)
        oversized_path = Path(td) / "oversized.jsonl"
        with patch.object(plugin, "_audit_path", return_value=oversized_path):
            plugin._audit({"detail": "x" * 1000})
        check("audit-single-entry-respects-cap", oversized_path.stat().st_size <= 400)
        legacy_path = Path(td) / "legacy.jsonl"
        legacy_path.write_text("x" * 500, encoding="utf-8")
        with patch.object(plugin, "_audit_path", return_value=legacy_path):
            plugin._audit({"saved_chars": 3})
        check("audit-trims-oversized-existing-log", legacy_path.stat().st_size <= 400)
        ccr_v2.close(dir=Path(td))

# `status` must quote both windows: the usage window (intake denominator,
# passthrough rows included) and the all-time audit (compressed payloads only).
# Reporting the audit total as "recent window" contradicted `usage` by ~4.75x.
with tempfile.TemporaryDirectory() as td:
    from pathlib import Path as _SP
    from unittest.mock import patch as _spatch
    _audit = _SP(td) / "audit.jsonl"
    _usage = _SP(td) / "usage.jsonl"
    _audit.write_text(chr(10).join(json.dumps(r) for r in (
        {"tool": "terminal", "before_chars": 1000, "saved_chars": 500},
        {"tool": "terminal", "before_chars": 500, "saved_chars": 100},
    )), encoding="utf-8")
    _usage.write_text(chr(10).join(json.dumps(r) for r in (
        {"hook": "terminal", "tool": None, "gate": "ok", "before": 1000, "after": 500, "saved": 500},
        {"hook": "terminal", "tool": None, "gate": "passthrough_small", "before": 2000, "after": 2000, "saved": 0},
    )), encoding="utf-8")
    with (
        _spatch.object(plugin, "_audit_path", return_value=_audit),
        _spatch.object(plugin, "_usage_path", return_value=_usage),
        _spatch.object(ccr, "default_dir", return_value=_SP(td)),
    ):
        _st = plugin._handle_ts_command("status")
    check("status-quotes-usage-window", "usage window" in _st and "500 of 3,000 chars saved" in _st)
    check("status-window-includes-passthrough-intake", "1,000 of" not in _st)
    check("status-quotes-all-time-audit", "2 transforms logged (all-time audit" in _st and "~600 chars saved" in _st)
    check("status-drops-recent-window-label", "recent window" not in _st)
    ccr_v2.close(dir=_SP(td))
# Usage log: every gate incl. non-ok, both hook shapes, retrieve hits, rotation.
with tempfile.TemporaryDirectory() as td:
    from pathlib import Path as _P
    from unittest.mock import patch as _patch
    usage_path = _P(td) / "usage.jsonl"
    with _patch.object(plugin, "_usage_path", return_value=usage_path), \
         _patch.object(ccr, "default_dir", return_value=_P(td)):
        class _UCtx:
            @staticmethod
            def get_config(key, default):
                return default
        plugin._on_transform._ctx = _UCtx()
        plugin._on_tool_result._ctx = _UCtx()
        plugin._handle_retrieve._ctx = _UCtx()
        big_ok = "\n".join(["2026-10-11 20:00:01 INFO heartbeat ok"] * 50) + "\n" + "x" * 1500
        out_ok = plugin._on_transform(command="pytest", output=big_ok)
        tiny = "a\nb\n"
        out_tiny = plugin._on_transform(command="ls", output=tiny)
        payload = json.dumps({"items": [{"id": i, "name": "x" * 40} for i in range(100)]}, indent=2)
        out_tool = plugin._on_tool_result(tool_name="search_files", result=payload)
        def _all_rows():
            out = []
            for f in (usage_path.with_name(usage_path.name + ".1"), usage_path):
                if f.exists():
                    out.extend(json.loads(ln) for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("{"))
            return out
        rows = _all_rows()
        check("usage-logs-all-gates", {r.get("gate") for r in rows} >= {"ok", "passthrough_small"})
        check("usage-terminal-shape", any(r.get("hook") == "terminal" and r.get("shape") in ("repeat", "mixed") for r in rows))
        hook_tool = [r for r in rows if r.get("hook") == "tool"]
        check("usage-tool-shape", len(hook_tool) >= 1 and all(r.get("shape") for r in hook_tool))
        check("usage-no-content", all("heartbeat ok payload" not in json.dumps(r) and len(r.get("cmd", "") or r.get("tool", "")) <= 120 for r in rows))
        # Passthrough rows must report after == before: a 0 there makes every
        # aggregate of 1-after/before read them as "100% saved" and inflated the
        # published headline ~3.5x.
        check(
            "usage-passthrough-after-honest",
            all(r["after"] > 0 and (r["after"] != 0 or r["before"] == 0) for r in rows if r.get("hook") in ("tool", "terminal")),
        )
        check("usage-tool-carries-reason-key", all("reason" in r for r in hook_tool))
        # read_file verbatim band must name its reason and its own shape, or it
        # hides ~15% of all tokens at 0% saving inside shape="mixed".
        _rf_src = "\n".join(f"{i}|def f{i}(): pass" for i in range(1, 600))
        _rf_out, _rf_stats = plugin.compress_tool_result(
            "read_file", _rf_src, args={"path": "big.py", "offset": 1, "limit": 2000},
            session_id="usage-reason",
        )
        check("read-file-verbatim-reason", _rf_stats.get("reason") in ("below_skeleton_min", "targeted_slice", "small", "skeleton_no_gain", "skeleton_budget"))
        check("read-file-verbatim-shape", plugin._tool_shape(_rf_stats) == "ref-verbatim")
        # retrieve hit + miss both logged
        import re as _re
        m = _re.search(r"#(c[0-9A-Za-z]+|[0-9a-f]{12})", out_ok or "")
        if m:
            plugin._handle_retrieve({"hash": m.group(1)})
        plugin._handle_retrieve({"hash": "deadbeef1234"})
        rows2 = _all_rows()
        retr = [r for r in rows2 if r.get("hook") == "retrieve"]
        check("usage-retrieve-hit-miss", {r.get("hit") for r in retr} >= {True, False})
        summ = plugin._handle_ts_command("usage")
        check("usage-summary", "usage:" in summ and "retrieve:" in summ)
        # opt-out switch
        class _UOff:
            @staticmethod
            def get_config(key, default):
                return False if key == "usage_enabled" else default
        before = len(_all_rows())
        plugin._usage({"gate": "ok"}, ctx=_UOff())
        after = len(_all_rows())
        check("usage-opt-out", before == after)
        ccr_v2.close(dir=Path(td))
# rotation under a small cap (single backup generation, same as audit)
with tempfile.TemporaryDirectory() as td:
    from pathlib import Path as _P2
    from unittest.mock import patch as _patch2
    usage_path2 = _P2(td) / "usage.jsonl"
    with _patch2.object(plugin, "_usage_path", return_value=usage_path2), \
         _patch2.object(plugin, "_MAX_USAGE_BYTES", 400, create=True):
        for _ in range(30):
            plugin._usage({"gate": "ok", "hook": "tool", "pad": "y" * 100})
        uback = usage_path2.with_name(usage_path2.name + ".1")
        check("usage-rotates-with-cap", usage_path2.stat().st_size <= 400 and uback.exists())

# Trinity trace correlation
with tempfile.TemporaryDirectory() as td:
    from pathlib import Path as _PT
    from unittest.mock import patch as _patchT
    usage_pt = _PT(td) / "usage.jsonl"
    with _patchT.object(plugin, "_usage_path", return_value=usage_pt), \
         _patchT.dict(os.environ, {"TRINITY_TRACE_ID": "trinity-trace-test-123"}):
        plugin._usage({"gate": "ok", "hook": "terminal"})
        tlines = usage_pt.read_text(encoding="utf-8").splitlines()
        trow = json.loads(tlines[0]) if tlines else {}
        check("usage-carries-trinity-trace-id", trow.get("trace_id") == "trinity-trace-test-123")

# 10. determinism: same input -> same bytes
a1, _ = compress_terminal("pytest", big)
a2, _ = compress_terminal("pytest", big)
check("deterministic", a1 == a2)

# 11. perf regression guard (median of 3, warm). Asserts the p99<100ms SPEC
# budget, NOT p50<20ms: absolute-ms asserts flake on a loaded box (observed
# 5-98ms on identical input across parallel sessions). p50 is verified by the
# audit-log ms field in a real session instead.
blob = ("2026-10-11 INFO tick\n" * 3000) + "ERROR final fail\n" + "z" * 2000
compress_terminal("tail", blob)  # warmup
_ms = sorted(compress_terminal("tail", blob)[1].get("ms", 1e9) for _ in range(3))[1]
check("perf-p99", _ms < 100)

# 12. error rails: real failure shapes (W14) + Thai rails (W2)
_rail_hit = [
    "ERROR boom", "errors: 3", "AssertionError: x != y", "Assertion failed: x",
    "Segmentation fault (core dumped)", "segfault", "exit code 1",
    "EPIPE broken pipe", "OOM killed", "out of memory",
    "ข้อผิดพลาด: การเชื่อมต่อล้มเหลว", "ผลลัพธ์ผิดพลาด",
    "ระบบล้มเหลว", "โปรแกรมขัดข้อง",
]
_rail_miss = [
    "errores happened", "failed_login attempt", "tracebacks?",
    "exit code 0", "INFO all good",
]
check("rails-hit", all(is_important(ln) for ln in _rail_hit))
check("rails-miss", not any(is_important(ln) for ln in _rail_miss))
# Thai error mid-document is kept by rail, not just by tail position
_thai_mid = [f"บรรทัดที่ {i} ระบบทำงานปกติ" for i in range(600)]
_thai_mid.insert(300, "ข้อผิดพลาด: ดิสก์เต็ม ล้มเหลว")
_thai_out, _thai_st = compress_terminal("tail app.log", "\n".join(_thai_mid) + "\n" + "ก" * 1500)
check("rails-thai-mid-kept", "ข้อผิดพลาด" in _thai_out and _thai_st["gate"] == "ok")

# 13. W1: error-overflow emits partial (not 0%); normal errors stay complete
_err3k = "\n".join(f"ERROR {i}: connection failed timeout task {i}" for i in range(3000))
_o3k, _s3k = compress_terminal("pytest", _err3k)
check("overflow-partial", _s3k["gate"] == "ok" and _s3k.get("partial") is True)
check("overflow-saves", _s3k.get("saved_chars", 0) > 100_000)
_o3k_lines = _o3k.split("\n")
_kept_err = sum(1 for _ln in _o3k_lines if _ln.startswith("ERROR "))
_hdr_hidden = int(_re.search(r"hidden=(\d+)", _o3k_lines[0]).group(1))
# The header must account for exactly the lines that are not in the body.
check("overflow-head-counts", _hdr_hidden == 3000 - _kept_err and _kept_err > 0)
# non-overflow path keeps every error with no partial flag
_ok2, _sok2 = compress_terminal("pytest", big)
check("no-overflow-complete", _sok2["gate"] == "ok" and not _sok2.get("partial", False))

# 14. Drain template fold: scattered same-template lines (non-adjacent).
# Timestamps/PIDs vary so adjacent-repeat folding cannot fire; templates must.
_drain_lines = []
for _i in range(60):
    _drain_lines.append(f"2026-10-11 20:00:{_i % 60:02d} INFO worker-{_i % 3} done task payload-xyz")
    _drain_lines.append(f"DEBUG detail filler line number {_i} with padding content here")
_drain_big = "\n".join(_drain_lines) + "\n" + "x" * 1500
_drain_out, _drain_st = compress_terminal("tail app.log", _drain_big)
check("drain-template-fires", "[template " in _drain_out and _drain_st["gate"] == "ok")
check("drain-template-sample", "payload-xyz" in _drain_out)
check("drain-template-count", "×" in _drain_out)

# 15. Hardening: late failure detection and PID prefix preservation
late_fail_text = ("passing log info line with padding content\n" * 300) + "\nTraceback (most recent call last):\n  File 'test.py', line 10\nZeroDivisionError"
check("late-traceback-detect-log", detect_kind(late_fail_text) == "log")

from trimtok.core import _normalize_line
check("status-code-not-stripped", _normalize_line("404 Not Found: /api/v1/users").startswith("404"))
check("pid-bracket-stripped", not _normalize_line("[12345] Real log message").startswith("[12345]"))

# Snapshot: pytest must fail if any module-level check above failed,
# even if a later module or a duplicate import perturbs the counter.
_IMPORT_FAILURES = check.failed

import unittest

class TestCoreSuite(unittest.TestCase):
    def test_core_checks_pass(self) -> None:
        self.assertEqual(_IMPORT_FAILURES, 0)


print(f"\n{check.failed} failures")
if __name__ == "__main__":
    sys.exit(1 if check.failed else 0)
