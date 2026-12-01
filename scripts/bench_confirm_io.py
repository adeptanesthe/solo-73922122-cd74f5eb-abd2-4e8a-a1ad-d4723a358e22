#!/usr/bin/env python3
"""Confirm I/O scaling benchmark for NPCG.

Answers the task's comparison: **same number of registered blocks K,
different numbers of transfers per block T** (so total registrations
E = K*T varies).  For each scenario one ``advance_confirmation`` call is
instrumented with a counting sqlite3 connection that counts:

* ``reads``  - ledger rows delivered to the confirmation logic via
               fetchone/fetchall/iteration (index seeks are not rows);
* ``writes`` - rows reported by cursor.rowcount for INSERT/UPDATE/DELETE.

The per-statement breakdown separates the block-level settlement pass
(which must stay O(K)) from the one bulk status flip per registration
(whose row count is the returned ``events_confirmed``).

Run:  python scripts/bench_confirm_io.py
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile

# Keep the import-time Flask app off the shipped npcg.db.
os.environ.setdefault("NPCG_DB", os.path.join(tempfile.gettempdir(), "npcg-bench-import.db"))

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import app as npcg  # noqa: E402


class CountingCursor:
    def __init__(self, cur, stats, sql=""):
        self._cur = cur
        self._stats = stats
        self._label = _sql_label(sql)

    def _tick(self, n=1):
        self._stats["reads"] += n
        bucket = self._stats["by_label"].setdefault(
            self._label, {"reads": 0, "writes": 0})
        bucket["reads"] += n

    def fetchone(self):
        row = self._cur.fetchone()
        if row is not None:
            self._tick(1)
        return row

    def fetchall(self):
        rows = self._cur.fetchall()
        self._tick(len(rows))
        return rows

    def __iter__(self):
        for row in self._cur:
            self._tick(1)
            yield row

    @property
    def rowcount(self):
        return self._cur.rowcount

    def __getattr__(self, name):
        return getattr(self._cur, name)


def _sql_label(sql: str) -> str:
    s = " ".join(sql.split())
    low = s.lower()
    if low.startswith("insert"):
        at = low.find(" into ")
        rest = s[at + 6:].strip() if at >= 0 else s
        table = re.split(r"[\s(]", rest, 1)[0] if rest else "?"
        return f"INSERT {table}"
    for kw in ("UPDATE", "DELETE FROM", "SELECT"):
        if low.startswith(kw.lower()):
            rest = s[len(kw):].strip()
            if kw == "SELECT":
                at = rest.lower().find(" from ")
                table = re.split(r"[\s(]", rest[at + 6:], 1)[0] if at >= 0 else "?"
            else:
                table = re.split(r"[\s(]", rest, 1)[0] if rest else "?"
            return f"{kw} {table}"
    return s[:40]


class CountingConnection(sqlite3.Connection):
    def __init__(self, *args, stats=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._io = stats or {"reads": 0, "writes": 0, "by_label": {}}

    def execute(self, sql, parameters=()):
        cur = super().execute(sql, parameters)
        label = _sql_label(sql)
        rc = cur.rowcount
        if rc and rc > 0 and sql.lstrip()[:6].upper() in ("INSERT", "UPDATE", "DELETE"):
            self._io["writes"] += rc
            self._io["by_label"].setdefault(label, {"reads": 0, "writes": 0})
            self._io["by_label"][label]["writes"] += rc
        return CountingCursor(cur, self._io, sql)


def make_db():
    fd, path = tempfile.mkstemp(suffix=".db", prefix="npcg-io-")
    os.close(fd)
    os.unlink(path)
    conn = CountingConnection(path, isolation_level=None, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    npcg.init_db(conn)
    npcg.seed_demo(conn)
    npcg.ensure_checkpoint(conn)
    # Widen the synthetic lease so block layouts beyond the built-in 120
    # blocks still produce full intervals; I/O scaling is the subject here.
    conn.execute(
        "UPDATE lease SET total_blocks = 100000,"
        " prepaid_total = 100000 * rent_per_block"
    )
    return conn, path


def scenario(k_blocks, t_per_block, *, terminate=False, height=120):
    conn, path = make_db()
    io = conn._io
    try:
        for i in range(k_blocks):
            b = 10 * (i + 1)
            for j in range(t_per_block):
                npcg.record_transfer(conn, b, f"holder-b{b}-{j}")
            if terminate and i == k_blocks - 1:
                npcg.record_terminate(conn, b, npcg.TENANT)
        io["reads"] = io["writes"] = 0
        io["by_label"] = {}
        res = npcg.advance_confirmation(conn, height)
        snapshot = {
            "reads": io["reads"], "writes": io["writes"],
            "by_label": {k: dict(v) for k, v in io["by_label"].items()},
        }
        # Correctness spot check: last transfer of the final block is its
        # block-end holder and collects that block's rent.
        last_b = 10 * k_blocks
        last_holder = f"holder-b{last_b}-{t_per_block - 1}"
        holder, active = npcg.state_at(conn, last_b)
        rent = npcg.claimable(conn, last_holder)
        ok = holder == last_holder and rent["total"] == npcg.RENT_PER_BLOCK * (
            0 if terminate else height - last_b + 1
        )
        return {"K": k_blocks, "T": t_per_block, "E": k_blocks * t_per_block,
                "terminate": terminate, "io": snapshot, "res": res, "ok": ok,
                "last_holder_rent": rent["total"]}
    finally:
        conn.close()
        try:
            os.unlink(path)
        except OSError:
            pass


def main():
    print("NPCG confirmation I/O benchmark")
    print(f"python={sys.version.split()[0]} sqlite={sqlite3.sqlite_version}")
    print(f"rent_per_block={npcg.RENT_PER_BLOCK} lease_blocks={npcg.LEASE_BLOCKS}\n")

    print("## Matched block count K=10, varying transfers per block T")
    print("| K (registered blocks) | T (transfers/block) | E (registrations) |"
          " reads (rows) | writes (rows) | events_confirmed | blocks_confirmed |"
          " segments | refunds | correctness |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    rows = []
    for t in (1, 5, 20):
        r = scenario(10, t)
        rows.append(r)
        res = r["res"]
        print(f"| {r['K']} | {r['T']} | {r['E']} | {r['io']['reads']} | "
              f"{r['io']['writes']} | {res['events_confirmed']} | "
              f"{res['blocks_confirmed']} | {res['segments_created']} | "
              f"{res['refunds_created']} | {'OK' if r['ok'] else 'FAIL'} |")

    print("\n## Same K=10, T=20 with a termination on the last block")
    rt = scenario(10, 20, terminate=True)
    print(f"reads={rt['io']['reads']} writes={rt['io']['writes']} "
          f"res={rt['res']} correctness={'OK' if rt['ok'] else 'FAIL'} "
          f"last_holder_rent={rt['last_holder_rent']}")
    print("per-statement I/O:")
    for label, d in sorted(rt["io"]["by_label"].items()):
        print(f"  {label:<38} reads={d['reads']:>5} writes={d['writes']:>5}")

    print("\n## K sweep at T=1 (confirm height = 10K+30)")
    print("| K | E | reads | writes | blocks_confirmed | segments |")
    print("|---|---|---|---|---|---|")
    sweep = []
    for k in (2, 5, 10, 20):
        r = scenario(k, 1, height=10 * k + 30)
        sweep.append(r)
        print(f"| {k} | {r['E']} | {r['io']['reads']} | {r['io']['writes']} | "
              f"{r['res']['blocks_confirmed']} | {r['res']['segments_created']} |")

    print("\n## Scaling verdict")
    r1, r5, r20 = rows
    flat_reads = r1["io"]["reads"] == r5["io"]["reads"] == r20["io"]["reads"]
    settle_writes = lambda r: r["io"]["by_label"].get(
        "INSERT rent_segments", {"writes": 0})["writes"]
    print(f"confirm reads identical across T=1/5/20: {flat_reads} "
          f"({r1['io']['reads']}/{r5['io']['reads']}/{r20['io']['reads']})")
    print(f"segment rows written stay K+1=11: "
          f"{settle_writes(r1)}/{settle_writes(r5)}/{settle_writes(r20)}")
    print("write growth with E is exactly the bulk events.state flip "
          f"({r1['res']['events_confirmed']}/{r5['res']['events_confirmed']}/"
          f"{r20['res']['events_confirmed']} rows, one UPDATE statement);")
    print("that is the per-registration confirmation status the audit view "
          "requires, returned as events_confirmed.")
    all_ok = all(r["ok"] for r in rows) and rt["ok"] and all(s["ok"] for s in sweep)
    if not flat_reads or not all_ok:
        print("BENCHMARK CHECK FAILED")
        return 1
    print("BENCHMARK CHECK PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
