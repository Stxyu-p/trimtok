"""JSON envelope folding.

Tool results routinely arrive wrapped in a JSON object:

    {"output": "<30k chars of terminal text>"}
    {"success": true, "items": [{...}, {...}]}

``minify_json`` only strips whitespace from these, so they sit near 4% savings
while the payload inside is a shape trimtok already compresses well. These
helpers unwrap the wrapper, fold the payload, and re-emit the envelope without
losing a byte: the original is in CCR and the wrapper keys are unchanged.

Every function is fail-open: any parse problem, unsupported shape, or failed
round-trip returns ``None`` and the caller keeps the original text.
"""

from __future__ import annotations

import json

try:
    from .signals import fast_json_loads as _fast_json_loads
except ImportError:
    try:
        from signals import fast_json_loads as _fast_json_loads  # type: ignore
    except ImportError:
        _fast_json_loads = json.loads

MAX_DEPTH = 4
MIN_STRING_CHARS = 1024
MIN_ROWS = 3
MAX_FIELDS = 128


def _walk_strings(node, path=(), depth=0):
    """Yield (path, value) for every string >= MIN_STRING_CHARS, deepest last."""
    if depth > MAX_DEPTH:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if not isinstance(key, str):
                continue
            yield from _walk_strings(value, path + (key,), depth + 1)
            if isinstance(value, str) and len(value) >= MIN_STRING_CHARS:
                yield path + (key,), value
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _walk_strings(value, path + (index,), depth + 1)
            if isinstance(value, str) and len(value) >= MIN_STRING_CHARS:
                yield path + (index,), value


def _walk_arrays(node, path=(), depth=0):
    """Yield (path, rows) for arrays of >= MIN_ROWS dicts."""
    if depth > MAX_DEPTH:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if not isinstance(key, str):
                continue
            if (
                isinstance(value, list)
                and len(value) >= MIN_ROWS
                and value
                and all(isinstance(row, dict) for row in value)
            ):
                yield path + (key,), value
            yield from _walk_arrays(value, path + (key,), depth + 1)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _walk_arrays(value, path + (index,), depth + 1)


def _set_path(node, path, value):
    """Return a copy of ``node`` with ``path`` replaced by ``value``."""
    if not path:
        return value
    head, rest = path[0], path[1:]
    if isinstance(node, list):
        copy = list(node)
        copy[head] = _set_path(copy[head], rest, value)
        return copy
    copy = dict(node)
    copy[head] = _set_path(copy[head], rest, value)
    return copy


def _path_label(path) -> str:
    return ".".join(str(part) for part in path)


def _parse_json_object(raw_text: str) -> dict | None:
    if not isinstance(raw_text, str):
        return None
    stripped = raw_text.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        data = _fast_json_loads(stripped)
    except Exception:
        return None
    return data if isinstance(data, dict) and data else None


def fold_envelope_text(raw_text: str, compress_inner) -> tuple[str, dict] | None:
    """Compress the dominant string inside a JSON object and re-emit the envelope."""
    data = _parse_json_object(raw_text)
    if data is None:
        return None
    candidates = list(_walk_strings(data))
    if not candidates:
        return None
    path, text = max(candidates, key=lambda item: len(item[1]))
    if len(text) < MIN_STRING_CHARS:
        return None
    try:
        folded = compress_inner(text)
    except Exception:
        return None
    if not isinstance(folded, str) or len(folded) >= len(text):
        return None
    if not folded.strip() or folded == text:
        return None
    try:
        candidate = json.dumps(
            _set_path(data, path, folded), ensure_ascii=False, separators=(",", ":")
        )
    except Exception:
        return None
    if len(candidate) >= len(raw_text):
        return None
    return candidate, {
        "envelope_path": _path_label(path),
        "envelope_inner_before": len(text),
        "envelope_inner_after": len(folded),
    }


def _omit_path(node, path):
    if not path:
        return node
    head, rest = path[0], path[1:]
    if isinstance(node, dict):
        if not rest:
            return {k: v for k, v in node.items() if k != head}
        return {k: (_omit_path(v, rest) if k == head else v) for k, v in node.items()}
    if isinstance(node, list) and isinstance(head, int):
        if not rest:
            return [v for i, v in enumerate(node) if i != head]
        return [(_omit_path(v, rest) if i == head else v) for i, v in enumerate(node)]
    return node


def fold_envelope_array(raw_text: str) -> tuple[str, dict] | None:
    """Fold an array of records nested inside a JSON object via uniform/merged/bucket TOON."""
    try:
        from .toon_codec import encode_rows_to_toon
    except Exception:
        try:
            from toon_codec import encode_rows_to_toon  # type: ignore
        except Exception:
            return None
    data = _parse_json_object(raw_text)
    if data is None:
        return None
    found = list(_walk_arrays(data))
    if not found:
        return None
    path, rows = max(found, key=lambda item: len(item[1]))
    encoded = encode_rows_to_toon(rows, min_rows=MIN_ROWS, max_schemas=MAX_FIELDS)
    if encoded is None:
        return None
    body, mode = encoded

    siblings = _omit_path(data, path)
    header = f"@envelope:{json.dumps(siblings, ensure_ascii=False, separators=(',', ':'))}"
    label = f"@{_path_label(path)}[{len(rows)}]"
    candidate = "\n".join([header, label, body])
    if len(candidate) >= len(raw_text):
        return None
    return candidate, {
        "envelope_path": _path_label(path),
        "envelope_rows": len(rows),
        "envelope_mode": mode,
    }
