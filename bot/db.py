"""Mirror the pilot's state into Neon Postgres.

state.json in git stays the pilot's working memory; Neon holds the same records as
tables so they can be queried (trades, closes, limit checks, instructions, reports,
source weights, account snapshots). Every write is an idempotent upsert, so running
the sync twice changes nothing, and a database outage never stops a trading cycle:
sync() logs the error and returns False.

The connection string is read from DATABASE_URL only. It is never logged or written
to the repo.
"""

from __future__ import annotations

import json
import os

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()


def enabled() -> bool:
    return bool(DATABASE_URL)


def _j(v):
    return json.dumps(v, default=str)


def _connect():
    import psycopg  # imported here so the bot still runs without the package

    return psycopg.connect(DATABASE_URL, connect_timeout=15, autocommit=False)


def ping() -> str:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("select current_database(), now()")
        db, now = cur.fetchone()
        cur.execute("select count(*) from information_schema.tables where table_schema='public'")
        return f"{db} reachable at {now}; {cur.fetchone()[0]} tables"


def sync(state: dict, log=print) -> bool:
    if not enabled():
        log("DATABASE_URL not set; Neon sync skipped")
        return False
    try:
        with _connect() as conn, conn.cursor() as cur:
            for c in state.get("cycles", []):
                cur.execute(
                    "insert into cycles (at, source, late_min, gap_min, late) values (%s,%s,%s,%s,%s) "
                    "on conflict (at) do nothing",
                    (c["at"], c.get("source"), c.get("late_min"), c.get("gap_min"), bool(c.get("late"))))

            for sym, t in state.get("trades", {}).items():
                a = t.get("article", {})
                cur.execute(
                    "insert into trades (symbol, opened_at, status, qty, entry_price, notional, source_class, "
                    "headline, url, published, score, rationale, order_id) "
                    "values (%s,%s,'open',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "on conflict (symbol, opened_at) do update set qty=excluded.qty, "
                    "entry_price=coalesce(excluded.entry_price, trades.entry_price), status='open'",
                    (sym, t["opened_at"], t.get("qty"), t.get("entry_price"), t.get("notional"),
                     t.get("source_class"), a.get("headline"), a.get("url"), a.get("published"),
                     t.get("score"), t.get("rationale"), t.get("order_id")))

            for c in state.get("closed", []):
                a = c.get("article", {})
                cur.execute(
                    "insert into trades (symbol, opened_at, status, notional, entry_price, source_class, headline, "
                    "url, published, closed_at, exit_price, return_pct, spy_return_pct, excess_return_pct, "
                    "close_reason, close_order_id) "
                    "values (%s,%s,'closed',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "on conflict (symbol, opened_at) do update set status='closed', closed_at=excluded.closed_at, "
                    "exit_price=excluded.exit_price, return_pct=excluded.return_pct, "
                    "spy_return_pct=excluded.spy_return_pct, excess_return_pct=excluded.excess_return_pct, "
                    "close_reason=excluded.close_reason, close_order_id=excluded.close_order_id, "
                    "source_class=excluded.source_class",
                    (c["symbol"], c["opened_at"], c.get("entry_notional"), c.get("entry_price"), c.get("source"),
                     a.get("headline"), a.get("url"), a.get("published"), c["closed_at"], c.get("exit_price"),
                     c.get("return_pct"), c.get("spy_return_pct"), c.get("excess_return_pct"),
                     c.get("close_reason"), c.get("close_order_id")))

            for x in state.get("actions", []):
                cur.execute(
                    "insert into actions (at, kind, symbol, order_id, detail) values (%s,%s,%s,%s,%s) "
                    "on conflict do nothing",
                    (x["at"], x["kind"], x["symbol"], x.get("order_id"), x.get("detail")))

            for k in state.get("checks", []):
                cur.execute(
                    "insert into limit_checks (at, phase, result, equity, cash, open_buy_orders, buffer, cash_ok, "
                    "biggest, biggest_pct, cap_pct, over_cap, trims) "
                    "values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing",
                    (k["at"], k["phase"], k.get("result"), k.get("equity"), k.get("cash"), k.get("open_buy_orders"),
                     k.get("buffer"), k.get("cash_ok"), k.get("biggest"), k.get("biggest_pct"), k.get("cap_pct"),
                     _j(k.get("over_cap")), _j(k.get("trims"))))

            for i in state.get("config_log", []):
                mid = i.get("message_id") or f"legacy-{i.get('at')}"
                cur.execute(
                    "insert into instructions (message_id, from_addr, subject, received_at, applied_at, replied_at, "
                    "summary, applied, refused, not_understood, effects) "
                    "values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "on conflict (message_id) do update set replied_at=excluded.replied_at, effects=excluded.effects",
                    (mid, i.get("from"), i.get("subject"), i.get("received_at"), i.get("applied_at") or i.get("at"),
                     i.get("replied_at"), i.get("summary"), _j(i.get("applied")), _j(i.get("refused")),
                     _j(i.get("not_understood")), _j(i.get("effects"))))

            for day, r in state.get("reports", {}).items():
                body = None
                if r.get("path") and os.path.exists(r["path"]):
                    with open(r["path"]) as f:
                        body = f.read()
                cur.execute(
                    "insert into reports (report_date, written_at, sent_at, late, error, body) "
                    "values (%s,%s,%s,%s,%s,%s) on conflict (report_date) do update set written_at=excluded.written_at, "
                    "sent_at=excluded.sent_at, late=excluded.late, error=excluded.error, "
                    "body=coalesce(excluded.body, reports.body)",
                    (day, r.get("written_at"), r.get("sent_at"), r.get("late"), r.get("error"), body))

            for src, r in state.get("sources", {}).items():
                cur.execute(
                    "insert into sources (source, prior, prior_reason, closed, wins, avg_return_pct, avg_excess_pct, "
                    "weight, updated_at) values (%s,%s,%s,%s,%s,%s,%s,%s,now()) on conflict (source) do update set "
                    "prior=excluded.prior, prior_reason=excluded.prior_reason, closed=excluded.closed, "
                    "wins=excluded.wins, avg_return_pct=excluded.avg_return_pct, "
                    "avg_excess_pct=excluded.avg_excess_pct, weight=excluded.weight, updated_at=now()",
                    (src, r.get("prior"), r.get("prior_reason"), r.get("closed", 0), r.get("wins", 0),
                     r.get("avg_return_pct"), r.get("avg_excess_pct"), r.get("weight")))

            snap = state.get("snapshot")
            if snap and snap.get("as_of"):
                cur.execute(
                    "insert into snapshots (as_of, equity, cash, positions, open_orders) values (%s,%s,%s,%s,%s) "
                    "on conflict do nothing",
                    (snap["as_of"], snap.get("equity"), snap.get("cash"), _j(snap.get("positions")),
                     _j(snap.get("open_orders"))))

            cur.execute(
                "insert into pilot_state (id, state, updated_at) values (1, %s, now()) "
                "on conflict (id) do update set state=excluded.state, updated_at=now()", (_j(state),))
            conn.commit()
        log("Neon sync done")
        return True
    except Exception as e:  # noqa: BLE001 - the database is a mirror; it never stops the pilot
        log(f"Neon sync failed (pilot carries on): {type(e).__name__}: {str(e)[:200]}")
        return False
