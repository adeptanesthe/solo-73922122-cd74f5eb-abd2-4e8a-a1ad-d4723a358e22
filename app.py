"""NPCG — chain-game item with a prepaid rental lease, offline desk.

Domain summary
--------------
* One built-in NFT (``NPCG-0001``) and one prepaid lease.
* Lease covers blocks ``LEASE_START .. LEASE_START + LEASE_BLOCKS - 1`` and
  pays a fixed integer rent per block.
* Rent of block B belongs to the holder at the *end* of block B.  A transfer
  registered at block B takes effect at block B (new holder earns B's rent).
* Transfers and early terminations are accepted in non-decreasing block order;
  several transfers may occur in the same block.
* A transfer never interrupts the tenant's usage.  Termination or expiry stops
  usage and rent from that block on.  Early termination refunds the unexpired
  prepaid remainder.
* The operator advances a confirmed height.  Blocks at or below it are frozen
  (no new changes accepted there).  Pending changes registered at blocks within
  the newly confirmed range are included in that confirmation's rent
  settlement.
* Rent is settled per confirmed interval (segment), not per block, and the
  tenant can query an address's confirmed rent ranges and claim each segment
  exactly once.  Confirmation and claiming cost is proportional to the number
  of events/segments, never to the block span.

Money is integer base units only.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager

from flask import Flask, g, jsonify, redirect, render_template, request, url_for

# --------------------------------------------------------------------------
# Built-in demo constants
# --------------------------------------------------------------------------

LEASE_START = 1
LEASE_BLOCKS = 120
RENT_PER_BLOCK = 7
LEASE_PREPAID_TOTAL = LEASE_BLOCKS * RENT_PER_BLOCK

ITEM_NAME = "Dragonforge Emberblade #0001"
ITEM_TOKEN = "NPCG-0001"
INITIAL_HOLDER = "holder-zhou"
TENANT = "tenant-lin"

PENDING = "pending"
CONFIRMED = "confirmed"

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "npcg.db")
DB_PATH = os.environ.get("NPCG_DB", DEFAULT_DB)


# --------------------------------------------------------------------------
# Database plumbing
# --------------------------------------------------------------------------

def connect(db_path: str | None = None) -> sqlite3.Connection:
    """Open a connection in autocommit mode; writes use explicit BEGIN."""
    conn = sqlite3.connect(db_path or DB_PATH, isolation_level=None, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def tx(conn: sqlite3.Connection):
    """Explicit immediate transaction (serialises writers)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS item (
            id             INTEGER PRIMARY KEY,
            name           TEXT NOT NULL,
            token          TEXT NOT NULL UNIQUE,
            initial_holder TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS lease (
            id             INTEGER PRIMARY KEY,
            item_id        INTEGER NOT NULL REFERENCES item(id),
            tenant         TEXT NOT NULL,
            start_block    INTEGER NOT NULL,
            total_blocks   INTEGER NOT NULL,
            rent_per_block INTEGER NOT NULL,
            prepaid_total  INTEGER NOT NULL
        );

        -- Accepted changes.  Processing order is (block_no, id); intake
        -- enforces non-decreasing block_no but allows several per block.
        CREATE TABLE IF NOT EXISTS events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            block_no    INTEGER NOT NULL,
            kind        TEXT NOT NULL CHECK (kind IN ('transfer', 'terminate')),
            new_holder  TEXT,
            tenant      TEXT,
            state       TEXT NOT NULL CHECK (state IN ('pending', 'confirmed')),
            created_seq INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_events_block ON events(block_no, id);
        CREATE INDEX IF NOT EXISTS ix_events_state ON events(state);
        -- Supports the per-block "block-end state" lookup used by the
        -- O(registered-blocks) confirmation walk.
        CREATE INDEX IF NOT EXISTS ix_events_block_kind_id
            ON events(block_no, kind, id);

        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value INTEGER NOT NULL
        );

        -- Singleton checkpoint: the holder/lease-active state at the current
        -- confirmed height.  Confirmation only advances forward and frozen
        -- blocks never receive new events, so the checkpoint lets a confirm
        -- start from the previous boundary instead of replaying the whole
        -- event ledger.  Rebuilt once by migration on older databases.
        CREATE TABLE IF NOT EXISTS settlement_checkpoint (
            id           INTEGER PRIMARY KEY CHECK (id = 1),
            height       INTEGER NOT NULL,
            holder       TEXT NOT NULL,
            lease_active INTEGER NOT NULL CHECK (lease_active IN (0, 1)),
            updated_at   TEXT NOT NULL
        );

        -- Confirmed rent, stored as half-open interval [first_block, last_block]
        -- with a fixed per-block price.  One row per contiguous segment, so the
        -- row count tracks events, not the block span.
        CREATE TABLE IF NOT EXISTS rent_segments (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            holder      TEXT NOT NULL,
            first_block INTEGER NOT NULL,
            last_block  INTEGER NOT NULL,
            per_block   INTEGER NOT NULL,
            lease_id    INTEGER NOT NULL REFERENCES lease(id),
            claimed     INTEGER NOT NULL DEFAULT 0 CHECK (claimed IN (0, 1)),
            UNIQUE(first_block)
        );
        CREATE INDEX IF NOT EXISTS ix_segments_holder
            ON rent_segments(holder, claimed);

        -- One row per paid segment; (holder, range) can never be paid twice.
        CREATE TABLE IF NOT EXISTS claims (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            holder      TEXT NOT NULL,
            first_block INTEGER NOT NULL,
            last_block  INTEGER NOT NULL,
            amount      INTEGER NOT NULL,
            created_at  TEXT NOT NULL,
            UNIQUE(holder, first_block, last_block)
        );

        -- Early-termination refunds, recorded when the termination is confirmed.
        CREATE TABLE IF NOT EXISTS refunds (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            lease_id   INTEGER NOT NULL REFERENCES lease(id),
            block_no   INTEGER NOT NULL UNIQUE,
            tenant     TEXT NOT NULL,
            amount     INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )


def seed_demo(conn: sqlite3.Connection) -> None:
    """Install the built-in NFT, lease and confirmation floor exactly once."""
    conn.execute(
        "INSERT OR IGNORE INTO item(id, name, token, initial_holder)"
        " VALUES (1, ?, ?, ?)",
        (ITEM_NAME, ITEM_TOKEN, INITIAL_HOLDER),
    )
    conn.execute(
        "INSERT OR IGNORE INTO lease(id, item_id, tenant, start_block,"
        " total_blocks, rent_per_block, prepaid_total)"
        " VALUES (1, 1, ?, ?, ?, ?, ?)",
        (TENANT, LEASE_START, LEASE_BLOCKS, RENT_PER_BLOCK, LEASE_PREPAID_TOTAL),
    )
    conn.execute(
        "INSERT OR IGNORE INTO settings(key, value) VALUES ('confirmed_height', 0)"
    )


def bootstrap(db_path: str | None = None) -> None:
    with closing(connect(db_path)) as conn:
        init_db(conn)
        seed_demo(conn)
        # Additive migration: make sure the settled-state checkpoint exists,
        # rebuilding it from an existing volume's frozen ledger if needed.
        ensure_checkpoint(conn)


# --------------------------------------------------------------------------
# Lookup helpers (all read-only)
# --------------------------------------------------------------------------

def _lease(conn):
    return conn.execute("SELECT * FROM lease WHERE id = 1").fetchone()


def _item(conn):
    return conn.execute("SELECT * FROM item WHERE id = 1").fetchone()


def lease_end_block(lease) -> int:
    return lease["start_block"] + lease["total_blocks"] - 1


def confirmed_height(conn) -> int:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'confirmed_height'"
    ).fetchone()
    return row["value"] if row else 0


def get_checkpoint(conn):
    """Singleton settled-state checkpoint at the confirmed height, or None."""
    return conn.execute(
        "SELECT height, holder, lease_active FROM settlement_checkpoint"
        " WHERE id = 1"
    ).fetchone()


def ensure_checkpoint(conn) -> dict:
    """Return the settled-state checkpoint, creating/rebuilding it once.

    Fresh databases are seeded at height 0 with the initial holder.  A
    SQLite volume created by an older version (or carrying confirmed data
    from a previous run) may predate ``settlement_checkpoint``; in that case
    rebuild the checkpoint by replaying the frozen ledger up to the current
    height.  This migration runs at most once per database.
    """
    row = get_checkpoint(conn)
    if row is not None:
        return {
            "height": row["height"],
            "holder": row["holder"],
            "lease_active": bool(row["lease_active"]),
        }
    conf = confirmed_height(conn)
    holder, active = state_at(conn, conf)
    conn.execute(
        "INSERT INTO settlement_checkpoint"
        " (id, height, holder, lease_active, updated_at)"
        " VALUES (1, ?, ?, ?, datetime('now'))",
        (conf, holder, 1 if active else 0),
    )
    return {"height": conf, "holder": holder, "lease_active": active}


def all_events(conn) -> list:
    return conn.execute(
        "SELECT * FROM events ORDER BY block_no, id"
    ).fetchall()


def pending_events(conn) -> list:
    return conn.execute(
        "SELECT * FROM events WHERE state = 'pending' ORDER BY block_no, id"
    ).fetchall()


def last_event_block(conn) -> int:
    row = conn.execute("SELECT MAX(block_no) AS m FROM events").fetchone()
    return row["m"] if row and row["m"] is not None else LEASE_START - 1


def apply_event(holder, active, event):
    if event["kind"] == "transfer":
        return event["new_holder"], active
    if event["kind"] == "terminate":
        return holder, False
    return holder, active


def state_at(conn, block_no: int):
    """(holder, lease_active) at the end of ``block_no``.

    All accepted events (pending or confirmed) with block_no <= the queried
    block are applied.  This is O(number of events), never O(block span).
    """
    item = _item(conn)
    holder = item["initial_holder"]
    active = True
    for ev in all_events(conn):
        if ev["block_no"] > block_no:
            break
        holder, active = apply_event(holder, active, ev)
    return holder, active


def lease_status(conn, block_no: int) -> str:
    """Human-readable lease usability at block ``block_no``."""
    lease = _lease(conn)
    end = lease_end_block(lease)
    _, active = state_at(conn, block_no)
    if block_no < lease["start_block"]:
        return "not_started"
    if not active:
        return "terminated"
    if block_no > end:
        return "expired"
    return "active"


def rent_for_block(conn, block_no: int) -> int:
    lease = _lease(conn)
    if block_no < lease["start_block"] or block_no > lease_end_block(lease):
        return 0
    holder, active = state_at(conn, block_no)
    return lease["rent_per_block"] if active and holder else 0


def block_info(conn, block_no: int) -> dict:
    holder, active = state_at(conn, block_no)
    lease = _lease(conn)
    evs = conn.execute(
        "SELECT * FROM events WHERE block_no = ? ORDER BY id", (block_no,)
    ).fetchall()
    return {
        "block_no": block_no,
        "holder": holder,
        "lease_active": active,
        "usable": active
        and lease["start_block"] <= block_no <= lease_end_block(lease),
        "status": lease_status(conn, block_no),
        "rent": rent_for_block(conn, block_no),
        "confirmed": block_no <= confirmed_height(conn),
        "events": evs,
    }


def segments_for(conn, holder: str):
    return conn.execute(
        "SELECT * FROM rent_segments WHERE holder = ? ORDER BY first_block",
        (holder,),
    ).fetchall()


def unclaimed_segments(conn, holder: str):
    return conn.execute(
        "SELECT * FROM rent_segments WHERE holder = ? AND claimed = 0"
        " ORDER BY first_block",
        (holder,),
    ).fetchall()


# --------------------------------------------------------------------------
# Confirmation and rent materialisation
# --------------------------------------------------------------------------
# One row per DISTINCT registered block inside the confirmation window.  The
# block-end state is all rent settlement needs:
#   * the last transfer of the block (MAX(id) among transfers) sets the
#     block-end holder, because transfers overwrite the holder and intake
#     records same-block transfers in entry order;
#   * any termination in the block switches the lease off (monotonic).
# The correlated lookups are backed by ix_events_block_kind_id /
# ix_events_block, so beyond index positioning the confirm reads exactly
# one ledger row per registered block, independent of how many transfers
# that block contains.
WINDOW_BLOCKS_SQL = """
SELECT b.block_no AS block_no,
       lt.new_holder AS last_transfer_holder,
       (SELECT COUNT(*) FROM events t
         WHERE t.block_no = b.block_no AND t.kind = 'terminate')
           AS terminate_count
FROM (
    SELECT DISTINCT block_no FROM events
    WHERE block_no > ? AND block_no <= ?
) AS b
LEFT JOIN events lt
       ON lt.id = (
           SELECT MAX(e.id) FROM events e
           WHERE e.block_no = b.block_no AND e.kind = 'transfer'
       )
ORDER BY b.block_no
"""


def _segment_tuple(holder, active, start, stop, lease):
    """Return the segment tuple for the half-open-ish interval [start, stop].

    Returns ``None`` when the interval earns no rent (no holder, lease
    stopped, or outside the lease term).  Blocks are inclusive on both ends.
    """
    if holder is None or not active:
        return None
    end = lease_end_block(lease)
    if start > stop or start > end:
        return None
    last = min(stop, end)
    if start > last:
        return None
    return (holder, start, last, lease["rent_per_block"], lease["id"])


def _window_block_rows(conn, old_height: int, new_height: int) -> list:
    return conn.execute(
        WINDOW_BLOCKS_SQL, (old_height, new_height)
    ).fetchall()


def _plan_segments(rows, holder, active, old_height: int, new_height: int, lease):
    """Walk the per-block rows and plan rent segments.

    Mirrors the original event-ordered interval cut, but consumes only the
    block-end state of each registered block.  Returns
    ``(segments, block_count, end_holder, end_active)``.
    """
    segments = []
    cursor = old_height + 1
    for row in rows:
        block = row["block_no"]
        # Blocks [cursor, block-1] carry the state at the end of the previous
        # registered block (the checkpoint state for the first window block).
        seg = _segment_tuple(holder, active, cursor, block - 1, lease)
        if seg is not None:
            segments.append(seg)
        # Apply this block's end state: the last transfer in entry order wins;
        # a termination in the block stops the lease from this block on.
        if row["last_transfer_holder"]:
            holder = row["last_transfer_holder"]
        if row["terminate_count"]:
            active = False
        cursor = block
    seg = _segment_tuple(holder, active, cursor, new_height, lease)
    if seg is not None:
        segments.append(seg)
    return segments, len(rows), holder, active


def _settle_window(conn, old_height: int, new_height: int,
                   holder: str, active: bool, lease) -> tuple:
    """Materialise segments for ``(old_height, new_height]``.

    The read/write volume of this settlement pass is bounded by the number
    of distinct registered blocks in the window (plus the planned segment
    rows), never by the number of transfer rows inside those blocks.
    """
    rows = _window_block_rows(conn, old_height, new_height)
    segments, block_count, end_holder, end_active = _plan_segments(
        rows, holder, active, old_height, new_height, lease
    )
    created = 0
    for seg in segments:
        cur = conn.execute(
            "INSERT OR IGNORE INTO rent_segments"
            "(holder, first_block, last_block, per_block, lease_id)"
            " VALUES (?, ?, ?, ?, ?)",
            seg,
        )
        created += max(cur.rowcount, 0)
    return created, block_count, end_holder, end_active


def _window_counts(conn, old_height: int, new_height: int) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS n,"
        " COALESCE(SUM(CASE WHEN kind = 'transfer' THEN 1 ELSE 0 END), 0) AS transfers,"
        " COALESCE(SUM(CASE WHEN kind = 'terminate' THEN 1 ELSE 0 END), 0) AS terminates"
        " FROM events"
        " WHERE state = 'pending' AND block_no > ? AND block_no <= ?",
        (old_height, new_height),
    ).fetchone()
    return {
        "events": row["n"],
        "transfers": row["transfers"],
        "terminates": row["terminates"],
    }


def preview_confirmation(conn, new_height: int) -> dict:
    """Read-only dry run of ``advance_confirmation`` for the web preview."""
    if isinstance(new_height, bool) or not isinstance(new_height, int):
        raise ValueError("height must be an integer")
    old = confirmed_height(conn)
    if new_height < old:
        raise ValueError(
            f"confirmed height cannot decrease ({old} -> {new_height})"
        )
    preview = {
        "ok": True,
        "old_height": old,
        "height": new_height,
        "advanced": new_height > old,
        "blocks_confirmed": 0,
        "events_confirmed": 0,
        "transfers": 0,
        "terminates": 0,
        "segments_created": 0,
        "refunds_created": 0,
        "refund_total": 0,
        "end_holder": None,
        "lease_active": True,
    }
    if new_height == old:
        return preview

    lease = _lease(conn)
    cp = ensure_checkpoint(conn)
    rows = _window_block_rows(conn, old, new_height)
    segments, block_count, end_holder, end_active = _plan_segments(
        rows, cp["holder"], cp["lease_active"], old, new_height, lease
    )
    counts = _window_counts(conn, old, new_height)
    end = lease_end_block(lease)
    refund_total = 0
    refund_count = 0
    for ev in conn.execute(
        "SELECT block_no FROM events WHERE kind = 'terminate'"
        " AND block_no > ? AND block_no <= ?",
        (old, new_height),
    ).fetchall():
        refund_count += 1
        refund_total += max(0, end - ev["block_no"] + 1) * lease["rent_per_block"]

    preview.update({
        "blocks_confirmed": block_count,
        "events_confirmed": counts["events"],
        "transfers": counts["transfers"],
        "terminates": counts["terminates"],
        "segments_created": len(segments),
        "refunds_created": refund_count,
        "refund_total": refund_total,
        "end_holder": end_holder,
        "lease_active": end_active,
    })
    return preview


def advance_confirmation(conn, new_height: int) -> dict:
    """Advance the confirmed height and settle the new range atomically.

    Every mutation (rent segments, refunds, per-registration confirmation
    flags, height and checkpoint) happens in one immediate transaction;
    any failure rolls the whole confirmation back so height, rent and
    refunds stay exactly as before.
    """
    if isinstance(new_height, bool) or not isinstance(new_height, int):
        raise ValueError("height must be an integer")
    old = confirmed_height(conn)
    if new_height < old:
        raise ValueError(
            f"confirmed height cannot decrease ({old} -> {new_height})"
        )
    if new_height == old:
        return {"confirmed_height": old, "advanced": False,
                "segments_created": 0, "events_confirmed": 0,
                "refunds_created": 0, "blocks_confirmed": 0}

    with tx(conn):
        lease = _lease(conn)
        end = lease_end_block(lease)

        # State at the previous confirmed boundary.  That boundary is frozen
        # and all events at/below it are confirmed, so the checkpoint is
        # authoritative and the confirm never replays the whole ledger.
        cp = get_checkpoint(conn)
        if cp is None or cp["height"] != old:
            # Defensive rebuild (bootstrap normally creates the checkpoint).
            cp_holder, cp_active = state_at(conn, old)
            conn.execute(
                "INSERT OR REPLACE INTO settlement_checkpoint"
                " (id, height, holder, lease_active, updated_at)"
                " VALUES (1, ?, ?, ?, datetime('now'))",
                (old, cp_holder, 1 if cp_active else 0),
            )
            holder, active = cp_holder, cp_active
        else:
            holder, active = cp["holder"], bool(cp["lease_active"])

        # Rent settlement over the registered blocks of this window only.
        segments_created, blocks_confirmed, end_holder, end_active = (
            _settle_window(conn, old, new_height, holder, active, lease)
        )

        # A confirmed early termination refunds the unexpired prepaid blocks.
        # Terminations belong to exactly one confirmation window; INSERT OR
        # IGNORE keeps the refund idempotent.
        refunds_created = 0
        for ev in conn.execute(
            "SELECT * FROM events WHERE kind = 'terminate'"
            " AND block_no > ? AND block_no <= ?",
            (old, new_height),
        ).fetchall():
            b = ev["block_no"]
            amount = max(0, end - b + 1) * lease["rent_per_block"]
            cur = conn.execute(
                "INSERT OR IGNORE INTO refunds"
                "(lease_id, block_no, tenant, amount, created_at)"
                " VALUES (?, ?, ?, ?, datetime('now'))",
                (lease["id"], b, ev["tenant"], amount),
            )
            refunds_created += max(cur.rowcount, 0)

        # Mark every registration in the window confirmed (each transfer row
        # keeps its own status for the audit view).  The rowcount is the
        # actual number of registrations confirmed by this call.
        cur = conn.execute(
            "UPDATE events SET state = 'confirmed'"
            " WHERE state = 'pending' AND block_no > ? AND block_no <= ?",
            (old, new_height),
        )
        events_confirmed = max(cur.rowcount, 0)

        conn.execute(
            "UPDATE settings SET value = ? WHERE key = 'confirmed_height'",
            (new_height,),
        )
        conn.execute(
            "UPDATE settlement_checkpoint"
            " SET height = ?, holder = ?, lease_active = ?,"
            "     updated_at = datetime('now') WHERE id = 1",
            (new_height, end_holder, 1 if end_active else 0),
        )

    return {
        "confirmed_height": new_height,
        "advanced": True,
        "segments_created": segments_created,
        "events_confirmed": events_confirmed,
        "blocks_confirmed": blocks_confirmed,
        "refunds_created": refunds_created,
    }


# --------------------------------------------------------------------------
# Change intake
# --------------------------------------------------------------------------

def _next_seq(conn) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(created_seq), 0) AS m FROM events"
    ).fetchone()
    return row["m"] + 1


def _intake_checks(conn, block_no: int) -> None:
    if not isinstance(block_no, int):
        raise ValueError("block must be an integer")
    if block_no < LEASE_START:
        raise ValueError(f"block must be >= {LEASE_START}")
    conf = confirmed_height(conn)
    if block_no <= conf:
        raise ValueError(
            f"block {block_no} is already confirmed (height {conf});"
            " confirmed blocks are frozen"
        )
    last = last_event_block(conn)
    if block_no < last:
        raise ValueError(
            f"block order regression: last recorded block {last},"
            f" got {block_no} (non-decreasing order required)"
        )


def _check_block_int(block_no) -> int:
    if isinstance(block_no, bool) or not isinstance(block_no, int):
        raise ValueError("block must be an integer")
    return block_no


def record_transfer(conn, block_no: int, new_holder: str) -> None:
    block_no = _check_block_int(block_no)
    new_holder = (new_holder or "").strip()
    if not new_holder:
        raise ValueError("new_holder required")
    # Checks run inside the immediate write transaction so that a concurrent
    # confirmation cannot advance the freeze boundary between the check and
    # the insert.
    with tx(conn):
        _intake_checks(conn, block_no)
        conn.execute(
            "INSERT INTO events(block_no, kind, new_holder, tenant, state,"
            " created_seq) VALUES (?, 'transfer', ?, NULL, ?, ?)",
            (block_no, new_holder, PENDING, _next_seq(conn)),
        )


def record_terminate(conn, block_no: int, tenant: str) -> dict:
    block_no = _check_block_int(block_no)
    tenant = (tenant or "").strip()
    with tx(conn):
        _intake_checks(conn, block_no)
        lease = _lease(conn)
        if tenant != lease["tenant"]:
            raise ValueError("only the lease tenant may terminate the lease")
        if block_no > lease_end_block(lease):
            raise ValueError("lease has already expired at that block")
        if conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE kind = 'terminate'"
        ).fetchone()["n"]:
            raise ValueError("lease already terminated")
        conn.execute(
            "INSERT INTO events(block_no, kind, new_holder, tenant, state,"
            " created_seq) VALUES (?, 'terminate', NULL, ?, ?, ?)",
            (block_no, tenant, PENDING, _next_seq(conn)),
        )
        end = lease_end_block(lease)
        remaining = max(0, end - block_no + 1)
    return {
        "block_no": block_no,
        "refund_blocks": remaining,
        "refund": remaining * lease["rent_per_block"],
    }


# --------------------------------------------------------------------------
# Claiming
# --------------------------------------------------------------------------

def claimable(conn, holder: str) -> dict:
    """Confirmed, unclaimed rent segments for an address."""
    conf = confirmed_height(conn)
    rows = conn.execute(
        "SELECT * FROM rent_segments WHERE holder = ? AND claimed = 0"
        " AND last_block <= ? ORDER BY first_block",
        (holder, conf),
    ).fetchall()
    total = sum(r["per_block"] * (r["last_block"] - r["first_block"] + 1)
                for r in rows)
    return {
        "holder": holder,
        "confirmed_height": conf,
        "segments": rows,
        "total": total,
    }


def claim(conn, holder: str, segment_ids=None) -> dict:
    """Pay confirmed unclaimed segments of ``holder`` exactly once.

    ``segment_ids`` empty/None means "all currently unclaimed segments".
    Claiming marks each segment and records one claim row; a segment can never
    be paid twice.
    """
    holder = (holder or "").strip()
    if not holder:
        raise ValueError("holder required")
    conf = confirmed_height(conn)
    with tx(conn):
        rows = conn.execute(
            "SELECT * FROM rent_segments WHERE holder = ? AND claimed = 0"
            " AND last_block <= ? ORDER BY first_block",
            (holder, conf),
        ).fetchall()
        if segment_ids is not None:
            wanted = {int(x) for x in segment_ids}
            rows = [r for r in rows if r["id"] in wanted]
            missing = wanted - {r["id"] for r in rows}
            if missing:
                raise ValueError(
                    "segment(s) not claimable: " + ", ".join(map(str, sorted(missing)))
                )
        if not rows:
            raise ValueError("no confirmed unclaimed rent for this address")

        paid = []
        for r in rows:
            cur = conn.execute(
                "UPDATE rent_segments SET claimed = 1"
                " WHERE id = ? AND claimed = 0",
                (r["id"],),
            )
            if cur.rowcount != 1:
                raise ValueError("segment already claimed")
            amount = r["per_block"] * (r["last_block"] - r["first_block"] + 1)
            conn.execute(
                "INSERT INTO claims"
                "(holder, first_block, last_block, amount, created_at)"
                " VALUES (?, ?, ?, ?, datetime('now'))",
                (holder, r["first_block"], r["last_block"], amount),
            )
            paid.append({
                "first_block": r["first_block"],
                "last_block": r["last_block"],
                "amount": amount,
            })
    return {
        "holder": holder,
        "segments": paid,
        "amount": sum(p["amount"] for p in paid),
    }


# --------------------------------------------------------------------------
# Flask application
# --------------------------------------------------------------------------

def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or DB_PATH
    bootstrap(app.config["DB_PATH"])

    @app.before_request
    def _open_db():
        if "db" not in g:
            g.db = connect(app.config["DB_PATH"])

    @app.teardown_appcontext
    def _close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def db():
        return g.db

    # ---- view helpers ---------------------------------------------------

    def dashboard(error: str | None = None, message: str | None = None):
        conn = db()
        lease = _lease(conn)
        conf = confirmed_height(conn)
        latest = max(conf, last_event_block(conn))
        settled_holder, settled_active = state_at(conn, conf)
        live_holder, live_active = state_at(conn, latest)
        end = lease_end_block(lease)
        term = conn.execute(
            "SELECT * FROM events WHERE kind = 'terminate' ORDER BY id LIMIT 1"
        ).fetchone()
        refund_row = conn.execute(
            "SELECT * FROM refunds ORDER BY block_no LIMIT 1"
        ).fetchone()
        projected_refund = None
        if term is not None:
            projected_refund = max(0, end - term["block_no"] + 1) * lease["rent_per_block"]
        pending_summary = conn.execute(
            "SELECT COUNT(*) AS n,"
            " COUNT(DISTINCT block_no) AS blocks"
            " FROM events WHERE state = 'pending'"
        ).fetchone()
        return {
            "item": _item(conn),
            "lease": lease,
            "lease_end": end,
            "confirmed": conf,
            "latest_block": latest,
            "settled_holder": settled_holder,
            "settled_active": settled_active,
            "settled_status": lease_status(conn, conf),
            "live_holder": live_holder,
            "live_active": live_active,
            "live_status": lease_status(conn, latest),
            "events": all_events(conn),
            "pending": pending_events(conn),
            "pending_count": pending_summary["n"],
            "pending_block_count": pending_summary["blocks"],
            "claims": conn.execute(
                "SELECT * FROM claims ORDER BY id DESC"
            ).fetchall(),
            "refunds": conn.execute(
                "SELECT * FROM refunds ORDER BY block_no"
            ).fetchall(),
            "termination": term,
            "projected_refund": projected_refund,
            "refund_row": refund_row,
            "error": error,
            "message": message,
            "query_block": None,
        }

    # ---- HTML pages -----------------------------------------------------

    @app.get("/")
    def index():
        st = dashboard(message=request.args.get("message") or None)
        if "block" in request.args:
            raw = request.args.get("block", "").strip()
            try:
                b = int(raw)
                st["query_block"] = block_info(db(), b)
            except ValueError:
                st["error"] = "block must be an integer"
        return render_template("index.html", **st)

    @app.post("/transfer")
    def transfer_form():
        conn = db()
        try:
            b = int(request.form.get("block_no", ""))
            holder = request.form.get("new_holder", "")
            record_transfer(conn, b, holder)
        except ValueError as e:
            return render_template("index.html", **{**dashboard(), "error": str(e)}), 400
        return redirect(url_for(
            "index",
            message=f"过户已登记：块 {b} → {holder.strip()}（待确认；同块多次过户按登记顺序认账）。",
        ))

    @app.post("/terminate")
    def terminate_form():
        conn = db()
        try:
            b = int(request.form.get("block_no", ""))
            tenant = request.form.get("tenant", "")
            res = record_terminate(conn, b, tenant)
        except ValueError as e:
            return render_template("index.html", **{**dashboard(), "error": str(e)}), 400
        return redirect(url_for(
            "index",
            message=f"退租已登记：自块 {b} 起停租，确认后退回余款 {res['refund']}"
                   f"（{res['refund_blocks']} 块 × {_lease(conn)['rent_per_block']}）。",
        ))

    @app.post("/confirm")
    def confirm_form():
        conn = db()
        try:
            h = int(request.form.get("height", ""))
            res = advance_confirmation(conn, h)
        except ValueError as e:
            return render_template("index.html", **{**dashboard(), "error": str(e)}), 400
        if not res.get("advanced"):
            msg = f"确认高度已在块 {res['confirmed_height']}，本次没有新的范围；重复提交不会重复入账。"
        elif res["events_confirmed"] == 0:
            msg = (f"确认高度已推进到块 {res['confirmed_height']}：区间内没有待确认登记，"
                   "租金与退款无变化。")
        else:
            msg = (
                f"推进确认到块 {res['confirmed_height']}：本次实际确认登记 "
                f"{res['events_confirmed']} 笔（涉及 {res['blocks_confirmed']} 个有登记的块），"
                f"新增租金段 {res['segments_created']} 段，退款入账 {res['refunds_created']} 笔。"
            )
        return redirect(url_for("index", message=msg))

    @app.get("/rent")
    def rent_page():
        conn = db()
        address = request.args.get("address", "").strip()
        st = {
            "address": address,
            "confirmed": confirmed_height(conn),
            "error": request.args.get("error"),
            "message": request.args.get("message"),
            "segments": [],
            "claims": [],
            "total_unclaimed": 0,
        }
        if address:
            st["segments"] = segments_for(conn, address)
            st["total_unclaimed"] = sum(
                s["per_block"] * (s["last_block"] - s["first_block"] + 1)
                for s in st["segments"] if not s["claimed"]
            )
            st["claims"] = conn.execute(
                "SELECT * FROM claims WHERE holder = ? ORDER BY id DESC",
                (address,),
            ).fetchall()
        return render_template("rent.html", **st)

    @app.post("/claim")
    def claim_form():
        conn = db()
        address = request.form.get("address", "").strip()
        raw = request.form.get("segment_id", "").strip()
        ids = [int(raw)] if raw else None
        try:
            res = claim(conn, address, ids)
        except ValueError as e:
            return redirect(url_for("rent_page", address=address, error=str(e)))
        return redirect(
            url_for(
                "rent_page",
                address=address,
                message=f"paid {res['amount']} base units across"
                        f" {len(res['segments'])} segment(s)",
            )
        )

    # ---- JSON API -------------------------------------------------------

    @app.get("/api/state")
    def api_state():
        conn = db()
        lease = _lease(conn)
        conf = confirmed_height(conn)
        latest = max(conf, last_event_block(conn))
        settled_holder, settled_active = state_at(conn, conf)
        live_holder, live_active = state_at(conn, latest)
        return jsonify({
            "item": dict(_item(conn)),
            "lease": dict(lease),
            "lease_end": lease_end_block(lease),
            "confirmed_height": conf,
            "latest_block": latest,
            "settled": {
                "block": conf,
                "holder": settled_holder,
                "lease_active": settled_active,
                "status": lease_status(conn, conf),
            },
            "live": {
                "block": latest,
                "holder": live_holder,
                "lease_active": live_active,
                "status": lease_status(conn, latest),
            },
            "pending": [dict(e) for e in pending_events(conn)],
            "events": [dict(e) for e in all_events(conn)],
            "refunds": [dict(r) for r in conn.execute(
                "SELECT * FROM refunds ORDER BY block_no"
            ).fetchall()],
        })

    @app.get("/api/block/<int:block_no>")
    def api_block(block_no):
        info = block_info(db(), block_no)
        info["events"] = [dict(e) for e in info["events"]]
        return jsonify(info)

    def payload():
        return request.get_json(silent=True) or request.form

    @app.post("/api/transfer")
    def api_transfer():
        try:
            data = payload()
            record_transfer(db(), int(data["block_no"]), data.get("new_holder", ""))
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify({"ok": True})

    @app.post("/api/terminate")
    def api_terminate():
        try:
            data = payload()
            res = record_terminate(
                db(), int(data["block_no"]), data.get("tenant", "")
            )
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify({"ok": True, **res})

    @app.get("/api/confirm/preview")
    def api_confirm_preview():
        raw = request.args.get("height", "").strip()
        try:
            height = int(raw)
            preview = preview_confirmation(db(), height)
        except (TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify(preview)

    @app.post("/api/confirm")
    def api_confirm():
        try:
            data = payload()
            res = advance_confirmation(db(), int(data["height"]))
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify({"ok": True, **res})

    @app.get("/api/rent")
    def api_rent():
        address = request.args.get("address", "").strip()
        if not address:
            return jsonify({"ok": False, "error": "address required"}), 400
        res = claimable(db(), address)
        res["ok"] = True
        res["segments"] = [dict(s) for s in res["segments"]]
        return jsonify(res)

    @app.post("/api/claim")
    def api_claim():
        try:
            data = payload()
            ids = data.get("segment_ids")
            if isinstance(ids, (str, int)):
                ids = [int(x) for x in str(ids).split(",") if str(x).strip()]
            res = claim(db(), data.get("address", ""), ids)
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify({"ok": True, **res})

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)
