"""Antigravity PreToolUse Auto-Skeleton Gate for large whole-file `read_file` calls.

When the agent calls `read_file` (or `view_file`) on a large code file
(>= 16 KB and >= 400 lines) WITHOUT specifying StartLine/EndLine/ByteOffset,
this hook returns a compact line-numbered symbol map (or Trimtok AST skeleton)
plus a CCR #ref in `decision: "deny"` so the agent can immediately read only
the exact line range it needs instead of pulling 800 lines into context.

Safety & anti-loop guardrails:
  * Fail-open on any error, missing file, non-code file, or small file.
  * Never blocks when StartLine, EndLine, or ByteOffset is already set.
  * Repeat-to-override: calling read_file on the same file again within 60s
    automatically allows the raw read (prevents any retry loop).
  * Kill switch: TRIMTOK_AGY_DISABLE=1 or TRIMTOK_AGY_READ_GATE=0.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import pathlib
import re
import sys
import tempfile
import time

MIN_BYTES = int(os.environ.get("TRIMTOK_AGY_READ_MIN_BYTES", "16384") or 16384)
MIN_LINES = int(os.environ.get("TRIMTOK_AGY_READ_MIN_LINES", "400") or 400)
MAX_REASON_CHARS = int(os.environ.get("TRIMTOK_AGY_READ_MAX_CHARS", "5500") or 5500)
REPEAT_OVERRIDE_SECS = 60.0

AGY_TRIMTOK_DIR = os.environ.get("TRIMTOK_AGY_DIR") or str(Path.home() / ".gemini" / "antigravity" / "brain" / "trimtok_ccr")

CODE_EXTS = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".cs",
        ".cpp",
        ".cc",
        ".cxx",
        ".c",
        ".h",
        ".hpp",
        ".rb",
        ".php",
        ".swift",
    }
)

_GENERIC_SYM_RE = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?:export\s+(?:default\s+)?)?"
    r"(?:pub(?:\([^)]*\))?\s+)?"
    r"(?:public|private|protected|internal|static|async|abstract|final|override|virtual|inline|extern|const)?\s*"
    r"(?:class|interface|struct|enum|trait|impl|type|func|fn|function|def|module|namespace)\s+"
    r"[A-Za-z_][A-Za-z0-9_<>,\s:.()*&\[\]-]{0,90}"
)


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


def _state_dir() -> pathlib.Path:
    base = os.environ.get("PLUGIN_DATA") or tempfile.gettempdir()
    d = pathlib.Path(base) / "trimtok-agy-hooks" / "read_gate"
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d
    except OSError:
        fb = pathlib.Path(tempfile.gettempdir()) / "trimtok-agy-hooks" / "read_gate"
        fb.mkdir(parents=True, exist_ok=True)
        return fb


def _repeat_marker(session_id: str, file_path: str) -> pathlib.Path:
    key = hashlib.sha1(f"{session_id}|{os.path.normcase(file_path)}".encode("utf-8", "replace")).hexdigest()[:16]
    return _state_dir() / f"{key}.ts"


def _consume_repeat_override(session_id: str, file_path: str) -> bool:
    """Return True and clear marker if this (session, path) was gated within REPEAT_OVERRIDE_SECS."""
    marker = _repeat_marker(session_id, file_path)
    try:
        if marker.is_file():
            prev = float(marker.read_text(encoding="utf-8").strip() or "0")
            if time.time() - prev <= REPEAT_OVERRIDE_SECS:
                marker.unlink(missing_ok=True)
                return True
    except OSError:
        return False
    return False


def _plugin_version() -> str:
    try:
        meta = json.loads((pathlib.Path(__file__).resolve().parents[1] / "plugin.json").read_text(encoding="utf-8"))
        return str(meta.get("version") or "0.0.0")
    except Exception:
        return "0.0.0"


def _mark_gated(session_id: str, file_path: str) -> None:
    try:
        marker = _repeat_marker(session_id, file_path)
        marker.write_text(str(time.time()), encoding="utf-8")
        cutoff = time.time() - 3600.0
        for p in marker.parent.glob("*.ts"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _configure_ccr_dir() -> pathlib.Path:
    preferred = pathlib.Path(os.environ.get("TRIMTOK_DATA_DIR") or AGY_TRIMTOK_DIR)
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / f".tt_probe_{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink(missing_ok=True)
        os.environ["TRIMTOK_DATA_DIR"] = str(preferred)
        return preferred
    except OSError:
        pass
    fb = pathlib.Path(tempfile.gettempdir()) / "trimtok_ccr"
    try:
        fb.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    os.environ["TRIMTOK_DATA_DIR"] = str(fb)
    return fb


def _log_read_gate(
    *,
    path: pathlib.Path,
    gate: str,
    before: int,
    after: int,
    ms: float,
    reason: str | None = None,
) -> None:
    """Zero-import JSONL telemetry for read_file auto-skeleton gate & override rate."""
    try:
        data_dir = _configure_ccr_dir()
        row = {
            "hook": "read_file",
            "surface": "agy-hook",
            "cmd": path.suffix.lower().lstrip(".") or "code",
            "kind": "file_skeleton" if gate == "ok" else None,
            "shape": "code",
            "gate": gate,
            "before": before,
            "after": after,
            "saved": max(0, before - after),
            "hash": "",
            "reason": reason,
            "ms": round(ms, 2),
            "ts": int(time.time()),
            "version": _plugin_version(),
        }
        with (data_dir / "usage.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _python_outline(text: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            end = getattr(node, "end_lineno", node.lineno)
            out.append(f"L{node.lineno}-{end}: class {node.name}")
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    send = getattr(sub, "end_lineno", sub.lineno)
                    prefix = "async def" if isinstance(sub, ast.AsyncFunctionDef) else "def"
                    out.append(f"  L{sub.lineno}-{send}: {prefix} {sub.name}(...)")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(node, "end_lineno", node.lineno)
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            out.append(f"L{node.lineno}-{end}: {prefix} {node.name}(...)")
    return out


def _generic_outline(lines: list[str]) -> list[str]:
    out: list[str] = []
    for idx, line in enumerate(lines, 1):
        m = _GENERIC_SYM_RE.match(line)
        if m:
            indent = "  " if len(m.group("indent")) >= 2 else ""
            sig = line.strip()
            if len(sig) > 100:
                sig = sig[:97] + "..."
            out.append(f"{indent}L{idx}: {sig}")
    return out


def _build_skeleton_reason(path: pathlib.Path, text: str, lines: list[str]) -> str | None:
    ext = path.suffix.lower()
    outline = _python_outline(text) if ext == ".py" else _generic_outline(lines)

    body = ""
    if len(outline) >= 3:
        body = "\n".join(outline)
    else:
        try:
            import trimtok

            skel = trimtok.skeletonize_code(text, max_body_lines=2)
            if skel and len(skel) < len(text) * 0.65:
                body = skel
        except Exception:
            pass

    if not body:
        return None

    # Store full original in CCR (best-effort)
    ref = ""
    try:
        _configure_ccr_dir()
        from trimtok import ccr

        ref = ccr.put(text) or ""
    except Exception:
        ref = ""

    approx_tokens = len(text) // 4
    header = (
        f"[trimtok auto-skeleton] {path.name} ({len(lines)} lines, {len(text) / 1024:.1f} KB, ~{approx_tokens:,} tokens)\n"
        f"Whole-file read intercepted to save context. Use read_file(StartLine=..., EndLine=...) for exact sections, "
        f"or repeat the same read_file call within {int(REPEAT_OVERRIDE_SECS)}s to read raw."
    )
    footer = f"\nCCR ref: {ref}" if ref else ""

    budget = max(800, MAX_REASON_CHARS - len(header) - len(footer) - 64)
    if len(body) > budget:
        body = body[:budget].rstrip() + "\n... [outline truncated; use StartLine/EndLine to inspect]"

    reason = f"{header}\n\n{body}{footer}"
    # Only gate if we actually save meaningful context (>= 35% smaller than raw).
    if len(reason) >= len(text) * 0.65:
        return None
    return reason


def main() -> int:
    allow = {"decision": "allow"}
    try:
        if os.environ.get("TRIMTOK_AGY_DISABLE", "").strip() in {"1", "true", "yes"}:
            _emit(allow)
            return 0
        if os.environ.get("TRIMTOK_AGY_READ_GATE", "1").strip() in {"0", "false", "no"}:
            _emit(allow)
            return 0

        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        call = data.get("toolCall") or {}
        name = str(call.get("name") or "")
        if name not in {"read_file", "view_file"}:
            _emit(allow)
            return 0

        args = call.get("args") or {}
        # Never intercept bounded/ranged reads.
        if (
            args.get("StartLine") is not None
            or args.get("EndLine") is not None
            or args.get("ByteOffset") is not None
            or args.get("start_line") is not None
            or args.get("end_line") is not None
        ):
            _emit(allow)
            return 0

        raw_path = str(args.get("Path") or args.get("AbsolutePath") or args.get("path") or "").strip()
        if not raw_path:
            _emit(allow)
            return 0

        path = pathlib.Path(raw_path)
        if path.suffix.lower() not in CODE_EXTS or not path.is_file():
            _emit(allow)
            return 0

        size = path.stat().st_size
        if size < MIN_BYTES:
            _emit(allow)
            return 0

        started = time.perf_counter()
        session_id = str(data.get("conversationId") or "")
        if _consume_repeat_override(session_id, str(path)):
            _log_read_gate(
                path=path,
                gate="override_repeat",
                before=size,
                after=size,
                ms=(time.perf_counter() - started) * 1000.0,
                reason="repeat_within_60s",
            )
            _emit(allow)
            return 0

        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        if len(lines) < MIN_LINES:
            _emit(allow)
            return 0

        reason = _build_skeleton_reason(path, text, lines)
        if not reason:
            _emit(allow)
            return 0

        _mark_gated(session_id, str(path))
        _log_read_gate(
            path=path,
            gate="ok",
            before=len(text),
            after=len(reason),
            ms=(time.perf_counter() - started) * 1000.0,
        )
        _emit({"decision": "deny", "reason": reason})
        return 0
    except Exception:
        _emit(allow)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
