"""Guards for scripts/noise_report.py: metric polarity and the noise classes."""

import importlib.util
import json
import os
import pathlib
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _load_script():
    path = ROOT / "scripts" / "noise_report.py"
    spec = importlib.util.spec_from_file_location("noise_report", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nr = _load_script()


def test_savings_polarity_ignores_passthrough_rows():
    """Passthrough rows carry after=0; 1-after/before would score them as 100% saved."""
    home = pathlib.Path(tempfile.mkdtemp(prefix="nr-home-"))
    rows = [
        {"hook": "tool", "version": "1.0", "before": 1000, "after": 700, "saved": 300, "gate": "ok"},
        {"hook": "terminal", "version": "1.0", "before": 500, "after": 0, "saved": 0, "gate": "passthrough_small"},
    ]
    (home / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    got = nr.trimtok_usage(home)
    assert got["before"] == 1500
    assert got["saved"] == 300
    assert round(100 * got["saved"] / got["before"], 1) == 20.0
    # the buggy formula would have said 53.3%
    assert round(100 * (1 - 700 / 1500), 1) == 53.3


def test_noise_inventory_counts_json_indentation_and_keys():
    import sqlite3
    db = pathlib.Path(tempfile.mkdtemp(prefix="nr-db-")) / "state.db"
    con = sqlite3.connect(db)
    con.execute("""create table messages (id integer primary key, session_id text, role text,
        content text, reasoning text, reasoning_content text, tool_calls text,
        tool_name text, tool_call_id text, message_uid text, timestamp real)""")
    payload = json.dumps([{"id": i, "name": f"n{i}", "status": "ok"} for i in range(50)], indent=2)
    con.execute("insert into messages (session_id, role, content, message_uid, timestamp) values (?,?,?,?,?)",
                ("s1", "tool", payload, "u1", 1.0))
    con.execute("insert into messages (session_id, role, content, reasoning, message_uid, timestamp) values (?,?,?,?,?,?)",
                ("s1", "assistant", "answer", "x" * 5000, "u2", 2.0))
    con.commit()
    con.close()

    con = nr._connect(db)
    inv = nr.noise_inventory(con.cursor(), ["s1"])
    chars = inv["chars"]
    assert chars["json_ws"] > 0, "indentation must be counted"
    assert chars["json_keys"] > 0, "repeated keys must be counted"
    assert chars["reasoning"] == 5000
    assert inv["counts"]["tool"] == 1


def test_behaviour_flags_a_stub_then_recall():
    import sqlite3
    db = pathlib.Path(tempfile.mkdtemp(prefix="nr-db2-")) / "state.db"
    con = sqlite3.connect(db)
    con.execute("""create table messages (id integer primary key, session_id text, role text,
        content text, reasoning text, reasoning_content text, tool_calls text,
        tool_name text, tool_call_id text, message_uid text, timestamp real)""")
    call = json.dumps([{"id": "c1", "function": {"name": "web_search", "arguments": '{"query":"x"}'}}])
    con.execute("insert into messages (session_id, role, content, tool_calls, message_uid, timestamp) values (?,?,?,?,?,?)",
                ("s1", "assistant", "", call, "u1", 1.0))
    con.execute("insert into messages (session_id, role, content, tool_name, tool_call_id, message_uid, timestamp) values (?,?,?,?,?,?,?)",
                ("s1", "tool", "[tt:stashed web_search result (2 lines, 900 chars) · trimtok_retrieve '#cAB']",
                 "web_search", "c1", "u2", 2.0))
    con.execute("insert into messages (session_id, role, content, tool_calls, message_uid, timestamp) values (?,?,?,?,?,?)",
                ("s1", "assistant", "", call, "u3", 3.0))
    con.commit()
    con.close()

    con = nr._connect(db)
    beh = nr.behaviour(con.cursor(), ["s1"])
    st = beh["stat"]
    assert st["calls"] == 2
    assert st["first_stub"] == 1
    assert st["repeat_after_stub"] == 1
