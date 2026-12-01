#!/usr/bin/env python3
"""End-to-end drill for the NPCG web/API against a RUNNING server.

Run the server first (same command as the container):

    NPCG_DB=/data/npcg.db python app.py
    # or:  docker compose up --build

Then:

    python scripts/drill_live.py [base_url]

The drill covers: same-block multi-transfer ordering and block-end rent
attribution, early termination + refund, freeze rejection, the read-only
preview, the HTML form confirmation flash, ledger/block views by original
number/order, and exactly-once claiming.  It prints a transcript and exits
non-zero if any check fails.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILS = []
CHECKS = 0


def check(name, cond, detail=""):
    global CHECKS
    CHECKS += 1
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def request(method, path, body=None, form=False, allow_error=False):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode()
            ctype = resp.headers.get("Content-Type", "")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        status = e.code
        ctype = e.headers.get("Content-Type", "")
    if "application/json" in ctype:
        try:
            return status, json.loads(raw)
        except json.JSONDecodeError:
            return status, raw
    return status, raw


def main():
    print(f"# NPCG live drill against {BASE}\n")

    # ---- 0. server up and seeded ----------------------------------------
    status, state = request("GET", "/api/state")
    check("GET /api/state 200", status == 200, f"status={status}")
    check("seed confirmed_height=0", state.get("confirmed_height") == 0,
          str(state.get("confirmed_height")))
    check("seed item NPCG-0001", state["item"]["token"] == "NPCG-0001")

    # ---- 1. three transfers in the SAME block 12 -------------------------
    same_block_holders = ["drill-a", "drill-b", "drill-c"]
    for h in same_block_holders:
        st, data = request("POST", "/api/transfer",
                           {"block_no": 12, "new_holder": h})
        check(f"transfer block12 -> {h} accepted", st == 200 and data.get("ok"),
              f"{st} {data}")

    # ---- 2. early termination at block 40 -------------------------------
    st, term = request("POST", "/api/terminate",
                       {"block_no": 40, "tenant": "tenant-lin"})
    check("terminate block40 accepted with refund quote",
          st == 200 and term.get("refund") == 567, str(term))

    # ---- 3. read-only preview to height 60 -------------------------------
    st, prev = request("GET", "/api/confirm/preview?height=60")
    check("preview 200", st == 200 and prev.get("ok"), f"{st} {prev}")
    check("preview counts: 4 registrations / 2 blocks",
          prev.get("events_confirmed") == 4 and prev.get("blocks_confirmed") == 2,
          str(prev))
    check("preview segments=2 refund=1/567",
          prev.get("segments_created") == 2 and prev.get("refunds_created") == 1
          and prev.get("refund_total") == 567, str(prev))
    print(f"  preview payload: {json.dumps(prev, ensure_ascii=False)}")

    # ---- 4. confirm via JSON API -----------------------------------------
    st, conf = request("POST", "/api/confirm", {"height": 60})
    check("confirm height=60 200", st == 200 and conf.get("ok"), f"{st} {conf}")
    check("confirm returns ACTUAL events_confirmed=4",
          conf.get("events_confirmed") == 4, str(conf))
    check("confirm blocks_confirmed=2", conf.get("blocks_confirmed") == 2, str(conf))
    check("confirm segments_created=2", conf.get("segments_created") == 2, str(conf))
    check("confirm refunds_created=1", conf.get("refunds_created") == 1, str(conf))
    print(f"  confirm payload: {json.dumps(conf, ensure_ascii=False)}")

    # ---- 5. rent attribution ---------------------------------------------
    st, zhou = request("GET", "/api/rent?address=holder-zhou")
    check("zhou rent blocks 1..11 = 77", zhou.get("total") == 77, str(zhou.get("total")))
    st, ca = request("GET", "/api/rent?address=drill-a")
    check("intermediate same-block holder drill-a earns 0", ca.get("total") == 0,
          str(ca.get("total")))
    st, cb = request("GET", "/api/rent?address=drill-b")
    check("intermediate same-block holder drill-b earns 0", cb.get("total") == 0,
          str(cb.get("total")))
    st, cc = request("GET", "/api/rent?address=drill-c")
    check("block-end holder drill-c earns blocks 12..39 = 196",
          cc.get("total") == 196, str(cc.get("total")))
    check("drill-c has exactly one segment [12,39]",
          len(cc.get("segments", [])) == 1
          and cc["segments"][0]["first_block"] == 12
          and cc["segments"][0]["last_block"] == 39, str(cc.get("segments")))

    # ---- 6. block views + audit ordering ----------------------------------
    st, b12 = request("GET", "/api/block/12")
    check("/api/block/12 holder=drill-c rent=7 confirmed",
          b12.get("holder") == "drill-c" and b12.get("rent") == 7
          and b12.get("confirmed") is True, str(b12))
    check("/api/block/12 itemises 3 transfers in order",
          [e["new_holder"] for e in b12.get("events", [])] == same_block_holders
          and [e["state"] for e in b12["events"]] == ["confirmed"] * 3,
          str(b12.get("events")))
    st, b40 = request("GET", "/api/block/40")
    check("/api/block/40 terminated: usable=false rent=0",
          b40.get("usable") is False and b40.get("rent") == 0
          and b40.get("status") == "terminated", str(b40))

    st, state2 = request("GET", "/api/state")
    evs = state2["events"]
    check("ledger ordered by (block,id) and all confirmed",
          [(e["block_no"], e["id"]) for e in evs] ==
          sorted((e["block_no"], e["id"]) for e in evs)
          and all(e["state"] == "confirmed" for e in evs),
          str([(e["id"], e["block_no"], e["state"]) for e in evs]))
    check("refund row 567 on block 40",
          len(state2["refunds"]) == 1 and state2["refunds"][0]["amount"] == 567
          and state2["refunds"][0]["block_no"] == 40, str(state2["refunds"]))

    # ---- 7. freeze rejects later registration in confirmed block ---------
    st, denied = request("POST", "/api/transfer",
                        {"block_no": 12, "new_holder": "late-after-freeze"})
    check("post-confirm transfer into block 12 rejected 400",
          st == 400 and "confirmed" in denied.get("error", ""), f"{st} {denied}")

    # ---- 8. HTML forms: transfer then confirm with flash ------------------
    st, transfer_page = request("POST", "/transfer",
                               {"block_no": 70, "new_holder": "web-d"}, form=True)
    check("HTML /transfer accepted and redirects to index (200 after follow)",
          st == 200 and isinstance(transfer_page, str)
          and "过户已登记：块 70" in transfer_page, f"status={st}")
    st, raw = request("POST", "/confirm", {"height": 80}, form=True)
    # urllib follows the 302 redirect to the index HTML.
    check("HTML /confirm followed to index 200", st == 200 and isinstance(raw, str),
          f"status={st}")
    check("index flash reports actual counts (1 registration / 1 block)",
          isinstance(raw, str) and "本次实际确认登记 1 笔" in raw
          and "1 个有登记的块" in raw, "flash text missing")
    check("index ledger lists web-d", isinstance(raw, str) and "web-d" in raw)

    # The form confirmation really advanced to 80 and confirmed web-d.
    st, state3 = request("GET", "/api/state")
    check("height advanced to 80 via web form",
          state3["confirmed_height"] == 80, str(state3["confirmed_height"]))
    web_d = [e for e in state3["events"] if e["new_holder"] == "web-d"]
    check("web-form transfer web-d confirmed",
          len(web_d) == 1 and web_d[0]["state"] == "confirmed"
          and web_d[0]["block_no"] == 70, str(web_d))

    # ---- 9. HTML pages render with the new audit/preview UI --------------
    st, idx = request("GET", "/")
    check("GET / renders 200 with preview button",
          st == 200 and isinstance(idx, str)
          and "confirm-preview-btn" in idx and "变动账本" in idx, f"status={st}")
    st, q = request("GET", "/?block=12")
    check("GET /?block=12 shows itemised registrations",
          st == 200 and "drill-c" in q and "原编号" in q, f"status={st}")
    st, rent_page = request("GET", "/rent?address=drill-c")
    check("GET /rent?address=drill-c shows segment",
          st == 200 and "12 – 39" in rent_page and "196" in rent_page, f"status={st}")

    # ---- 10. exactly-once claim ------------------------------------------
    st, claim1 = request("POST", "/api/claim", {"address": "drill-c"})
    check("claim drill-c pays 196 once",
          st == 200 and claim1.get("amount") == 196
          and len(claim1.get("segments", [])) == 1, f"{st} {claim1}")
    st, claim2 = request("POST", "/api/claim", {"address": "drill-c"})
    check("second claim rejected", st == 400 and "no confirmed unclaimed" in
          claim2.get("error", ""), f"{st} {claim2}")

    print(f"\n# drill summary: {CHECKS - len(FAILS)}/{CHECKS} checks passed")
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
        return 1
    print("DRILL OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
