"""Tests for the same-block audit view, block-scaled confirmation,
read-only preview, atomic failure rollback and SQLite volume reuse.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as npcg  # noqa: E402


def api(client, method, path, **json_body):
    r = getattr(client, method)(path, json=json_body or None)
    return r.status_code, r.get_json()


# --------------------------------------------------------------------------
# Same-block multiple transfers: settlement uses block-end holder, but every
# registration stays visible by original number and order with its status.
# --------------------------------------------------------------------------

def test_same_block_many_transfers_rent_and_itemised_audit(client):
    holders = ["t-a", "t-b", "t-c", "t-d", "t-e"]
    for h in holders:
        status, data = api(client, "post", "/api/transfer", block_no=7, new_holder=h)
        assert status == 200, data

    status, res = api(client, "post", "/api/confirm", height=7)
    assert status == 200, res
    assert res["events_confirmed"] == 5          # every registration counted
    assert res["blocks_confirmed"] == 1         # only one registered block
    assert res["segments_created"] == 2         # zhou [1,6] + last holder [7,7]

    # Rent: only the LAST same-block holder earns block 7.
    _, zhou = api(client, "get", "/api/rent?address=holder-zhou")
    assert zhou["total"] == 6 * npcg.RENT_PER_BLOCK
    for h in holders[:-1]:
        _, rent = api(client, "get", f"/api/rent?address={h}")
        assert rent["total"] == 0, h
    _, last = api(client, "get", f"/api/rent?address={holders[-1]}")
    assert last["total"] == npcg.RENT_PER_BLOCK

    # /api/state keeps all five rows in original (block, id) order, confirmed.
    _, state = api(client, "get", "/api/state")
    block7 = [e for e in state["events"] if e["block_no"] == 7]
    assert [e["new_holder"] for e in block7] == holders
    assert [e["id"] for e in block7] == sorted(e["id"] for e in block7)
    assert all(e["state"] == "confirmed" for e in block7)
    assert [e["created_seq"] for e in block7] == list(range(1, 6))

    # Per-block API returns the itemised registrations in number order.
    status, info = api(client, "get", "/api/block/7")
    assert status == 200
    assert info["holder"] == holders[-1]
    assert info["rent"] == npcg.RENT_PER_BLOCK
    assert [e["new_holder"] for e in info["events"]] == holders
    assert [e["id"] for e in info["events"]] == sorted(e["id"] for e in info["events"])

    # The HTML ledger and block query render every transfer row.
    html = client.get("/").get_data(as_text=True)
    for h in holders:
        assert h in html
    page = client.get("/?block=7").get_data(as_text=True)
    assert "该块登记明细" in page or "原编号" in page
    assert "t-e" in page


def test_late_same_block_registration_rejected_after_freeze(client):
    api(client, "post", "/api/transfer", block_no=8, new_holder="first")
    api(client, "post", "/api/transfer", block_no=8, new_holder="second")
    status, _ = api(client, "post", "/api/confirm", height=8)
    assert status == 200

    # The block is frozen: even another same-block transfer is refused.
    status, data = api(client, "post", "/api/transfer", block_no=8, new_holder="late")
    assert status == 400
    assert "frozen" in data["error"] or "confirmed" in data["error"]


def test_transfers_and_termination_in_one_block(client):
    # Two transfers then the tenant terminates at the same block (entry order).
    api(client, "post", "/api/transfer", block_no=60, new_holder="alice")
    api(client, "post", "/api/transfer", block_no=60, new_holder="bob")
    status, term = api(client, "post", "/api/terminate", block_no=60,
                       tenant=npcg.TENANT)
    assert status == 200
    end = npcg.LEASE_START + npcg.LEASE_BLOCKS - 1
    assert term["refund"] == (end - 60 + 1) * npcg.RENT_PER_BLOCK

    status, res = api(client, "post", "/api/confirm", height=100)
    assert status == 200, res
    assert res["blocks_confirmed"] == 1
    assert res["events_confirmed"] == 3
    assert res["refunds_created"] == 1

    # Rent stops from block 60: zhou earns 1..59; block 60 rent is 0 and
    # the block-end holder is the last transfer (bob) but the lease is off.
    _, zhou = api(client, "get", "/api/rent?address=holder-zhou")
    assert zhou["total"] == 59 * npcg.RENT_PER_BLOCK
    _, info = api(client, "get", "/api/block/60")
    assert info["holder"] == "bob"
    assert info["lease_active"] is False
    assert info["usable"] is False
    assert info["rent"] == 0
    _, state = api(client, "get", "/api/state")
    assert len(state["refunds"]) == 1
    assert state["refunds"][0]["amount"] == (end - 60 + 1) * npcg.RENT_PER_BLOCK


# --------------------------------------------------------------------------
# Read-only preview and the web confirmation feedback.
# --------------------------------------------------------------------------

def test_preview_matches_actual_confirmation(client):
    api(client, "post", "/api/transfer", block_no=11, new_holder="alice")
    api(client, "post", "/api/transfer", block_no=11, new_holder="bob")
    api(client, "post", "/api/terminate", block_no=40, tenant=npcg.TENANT)

    status, prev = api(client, "get", "/api/confirm/preview?height=50")
    assert status == 200, prev
    assert prev["ok"] is True
    assert prev["old_height"] == 0
    assert prev["blocks_confirmed"] == 2          # blocks 11 and 40
    assert prev["events_confirmed"] == 3
    assert prev["transfers"] == 2
    assert prev["terminates"] == 1
    assert prev["refunds_created"] == 1
    assert prev["segments_created"] == 2          # zhou [1,10], bob [11,39]

    status, res = api(client, "post", "/api/confirm", height=50)
    assert status == 200, res
    assert res["events_confirmed"] == prev["events_confirmed"]
    assert res["blocks_confirmed"] == prev["blocks_confirmed"]
    assert res["segments_created"] == prev["segments_created"]
    assert res["refunds_created"] == prev["refunds_created"]

    # Preview of an already-reached height is a no-op, and a decrease errors.
    _, again = api(client, "get", "/api/confirm/preview?height=50")
    assert again["advanced"] is False
    status, bad = api(client, "get", "/api/confirm/preview?height=10")
    assert status == 400 and "decrease" in bad["error"]


def test_web_confirm_form_shows_actual_counts(client):
    client.post("/transfer", data={"block_no": "5", "new_holder": "alice"})
    client.post("/transfer", data={"block_no": "5", "new_holder": "bob"})
    r = client.post("/confirm", data={"height": "5"}, follow_redirects=True)
    assert r.status_code == 200
    text = r.get_data(as_text=True)
    assert "本次实际确认登记 2 笔" in text
    assert "1 个有登记的块" in text

    # Preview endpoint is reachable from the page's script target.
    r = client.get("/api/confirm/preview?height=5")
    assert r.status_code == 200
    assert r.get_json()["events_confirmed"] == 0  # already confirmed


# --------------------------------------------------------------------------
# Atomicity: a failure inside confirmation rolls height/rent/refunds back.
# --------------------------------------------------------------------------

def _tmp_db():
    fd, path = tempfile.mkstemp(suffix=".db", prefix="npcg-opt-")
    os.close(fd)
    os.unlink(path)
    return path


def test_confirmation_failure_rolls_back_height_rent_refunds(monkeypatch):
    path = _tmp_db()
    conn = npcg.connect(path)
    try:
        npcg.init_db(conn)
        npcg.seed_demo(conn)
        npcg.ensure_checkpoint(conn)
        npcg.record_transfer(conn, 10, "alice")
        npcg.record_terminate(conn, 60, npcg.TENANT)

        real_settle = npcg._settle_window

        def boom(conn_, old, new, holder, active, lease):
            out = real_settle(conn_, old, new, holder, active, lease)
            raise RuntimeError("injected settlement failure")

        monkeypatch.setattr(npcg, "_settle_window", boom)
        with pytest.raises(RuntimeError, match="injected"):
            npcg.advance_confirmation(conn, 100)

        # Height, segments, refunds, event states and checkpoint are all
        # exactly as before the failed confirmation.
        assert npcg.confirmed_height(conn) == 0
        assert conn.execute("SELECT COUNT(*) n FROM rent_segments").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) n FROM refunds").fetchone()["n"] == 0
        states = [r["state"] for r in conn.execute(
            "SELECT state FROM events ORDER BY id").fetchall()]
        assert states == ["pending", "pending"]
        cp = npcg.get_checkpoint(conn)
        assert cp["height"] == 0 and cp["holder"] == npcg.INITIAL_HOLDER

        # Remove the fault and confirm the same database cleanly.
        monkeypatch.undo()
        res = npcg.advance_confirmation(conn, 100)
        assert res["events_confirmed"] == 2
        assert res["segments_created"] == 2
        assert res["refunds_created"] == 1
        assert npcg.confirmed_height(conn) == 100
        assert conn.execute("SELECT COUNT(*) n FROM rent_segments").fetchone()["n"] == 2
        assert conn.execute("SELECT COUNT(*) n FROM refunds").fetchone()["n"] == 1
    finally:
        conn.close()
        try:
            os.unlink(path)
        except OSError:
            pass


# --------------------------------------------------------------------------
# Existing SQLite volume: additive migration rebuilds the checkpoint and the
# new code continues the ledger without losing prior confirmed state.
# --------------------------------------------------------------------------

def test_existing_volume_without_checkpoint_is_migrated_and_continues(tmp_path):
    path = str(tmp_path / "existing-volume.db")
    conn = npcg.connect(path)
    npcg.init_db(conn)
    npcg.seed_demo(conn)
    npcg.record_transfer(conn, 10, "alice")
    npcg.advance_confirmation(conn, 12)
    assert npcg.confirmed_height(conn) == 12
    # Simulate a volume created by an older release that has no checkpoint.
    conn.execute("DROP TABLE settlement_checkpoint")
    conn.close()

    # Starting the web app (bootstrap) must migrate the volume in place.
    app = npcg.create_app(path)
    assert app is not None
    conn = npcg.connect(path)
    try:
        cp = npcg.get_checkpoint(conn)
        assert cp is not None
        assert cp["height"] == 12
        assert cp["holder"] == "alice"
        assert cp["lease_active"] == 1

        # Continue operating on the reused volume.
        npcg.record_transfer(conn, 20, "bob")
        res = npcg.advance_confirmation(conn, 30)
        assert res["blocks_confirmed"] == 1
        assert res["events_confirmed"] == 1

        alice_res = npcg.claimable(conn, "alice")
        assert alice_res["total"] == 10 * npcg.RENT_PER_BLOCK  # [10,12] + [13,19]
        bob_res = npcg.claimable(conn, "bob")
        assert bob_res["total"] == 11 * npcg.RENT_PER_BLOCK   # [20,30]
        zhou_res = npcg.claimable(conn, npcg.INITIAL_HOLDER)
        assert zhou_res["total"] == 9 * npcg.RENT_PER_BLOCK   # [1,9]
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Complexity property at the data-access level: with K fixed, confirmation
# reads the same number of ledger rows whether each block has 1 or 10
# transfers (the extra transfer rows stay in the audit ledger and are only
# touched by the single bulk status UPDATE).
# --------------------------------------------------------------------------

class _CountCursor:
    def __init__(self, cur, stats):
        self._cur = cur
        self._stats = stats

    def fetchone(self):
        row = self._cur.fetchone()
        if row is not None:
            self._stats["reads"] += 1
        return row

    def fetchall(self):
        rows = self._cur.fetchall()
        self._stats["reads"] += len(rows)
        return rows

    def __iter__(self):
        for row in self._cur:
            self._stats["reads"] += 1
            yield row

    def __getattr__(self, name):
        return getattr(self._cur, name)


class _CountConn(sqlite3.Connection):
    def __init__(self, *args, stats=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.io = stats or {"reads": 0}

    def execute(self, sql, parameters=()):
        return _CountCursor(super().execute(sql, parameters), self.io)


def _counting_db(tmp_path, transfers_per_block):
    path = str(tmp_path / f"io-{transfers_per_block}.db")
    conn = _CountConn(path, isolation_level=None, timeout=15,
                      stats={"reads": 0})
    conn.row_factory = sqlite3.Row
    npcg.init_db(conn)
    npcg.seed_demo(conn)
    npcg.ensure_checkpoint(conn)
    for i in range(1, 11):  # K = 10 blocks: 10, 20, ..., 100
        b = 10 * i
        for j in range(transfers_per_block):
            npcg.record_transfer(conn, b, f"h{b}-{j}")
    conn.io["reads"] = 0
    return conn


def test_confirm_read_rows_scale_with_blocks_not_transfers(tmp_path):
    c1 = _counting_db(tmp_path, 1)
    r1 = npcg.advance_confirmation(c1, 120)
    reads_t1 = c1.io["reads"]
    c1.close()

    c10 = _counting_db(tmp_path, 10)
    r10 = npcg.advance_confirmation(c10, 120)
    reads_t10 = c10.io["reads"]
    c10.close()

    assert r1["blocks_confirmed"] == 10
    assert r10["blocks_confirmed"] == 10
    assert r1["events_confirmed"] == 10
    assert r10["events_confirmed"] == 100
    # The settlement pass reads one block row per registered block plus a
    # constant handful of boundary rows; extra same-block transfers add no
    # confirmation reads.
    assert reads_t10 == reads_t1 == 13
