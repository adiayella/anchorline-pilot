"""Offline tests for the pilot: a fake Alpaca account, fake news and a fake mailbox.

    python -m unittest discover -s tests -v
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "bot"))
os.environ.setdefault("ALPACA_KEY_ID", "test")
os.environ.setdefault("ALPACA_SECRET", "test")
os.environ["ENABLE_SEC"] = "0"
os.environ.pop("GEMINI_API_KEY", None)

import pilot  # noqa: E402

ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")
REPO_STATE = os.path.join(HERE, "fixtures", "state_six_positions.json")   # live state at 20:28 IST 15 Dec


class FakeAlpaca:
    """Enough of Alpaca's paper API for one cycle. Market orders fill at once."""

    def __init__(self, cash, prices, positions=None, is_open=True):
        self.cash = cash
        self.prices = dict(prices)
        self.positions = {}          # sym -> {qty, entry}
        self.orders = []             # every order ever
        self.is_open = is_open
        self.n = 0
        for sym, (qty, entry) in (positions or {}).items():
            self.positions[sym] = {"qty": qty, "entry": entry}

    def _id(self):
        self.n += 1
        return f"ord-{self.n}"

    def equity(self):
        return self.cash + sum(p["qty"] * self.prices[s] for s, p in self.positions.items())

    def pos_json(self, s, p):
        mv = p["qty"] * self.prices[s]
        return {"symbol": s, "qty": str(p["qty"]), "market_value": str(mv), "current_price": str(self.prices[s]),
                "avg_entry_price": str(p["entry"]), "cost_basis": str(p["qty"] * p["entry"]),
                "unrealized_pl": str(mv - p["qty"] * p["entry"]),
                "unrealized_plpc": str(self.prices[s] / p["entry"] - 1)}

    def fill_sell(self, sym, qty, kind="market", price=None):
        price = price or self.prices[sym]
        p = self.positions[sym]
        p["qty"] = round(p["qty"] - qty, 6)
        self.cash += qty * price
        if p["qty"] <= 1e-9:
            del self.positions[sym]
        o = {"id": self._id(), "symbol": sym, "side": "sell", "type": kind, "qty": str(qty), "status": "filled",
             "filled_avg_price": str(price), "filled_qty": str(qty)}
        self.orders.append(o)
        return o

    def handle(self, url, method, body):
        path = url.split("://", 1)[1].split("/", 1)[1]
        path = "/" + path
        base, _, qs = path.partition("?")
        q = dict(urllib.parse.parse_qsl(qs))
        if base == "/v2/clock":
            return {"is_open": self.is_open}
        if base == "/v2/account":
            return {"equity": str(self.equity()), "cash": str(self.cash), "buying_power": str(self.cash * 2),
                    "last_equity": str(self.equity())}
        if base == "/v2/positions" and method == "GET":
            return [self.pos_json(s, p) for s, p in self.positions.items()]
        if base.startswith("/v2/positions/") and method == "DELETE":
            sym = base.rsplit("/", 1)[1]
            if any(o["symbol"] == sym and o["status"] == "new" and o["side"] == "sell" for o in self.orders):
                raise RuntimeError("HTTP 403 insufficient qty available for order")
            qty = float(q.get("qty") or self.positions[sym]["qty"])
            return self.fill_sell(sym, qty)
        if base == "/v2/orders" and method == "GET":
            if q.get("status") == "open":
                return [o for o in self.orders if o["status"] == "new"]
            return [o for o in reversed(self.orders) if o["status"] == "filled" and o["symbol"] == q.get("symbols")]
        if base.startswith("/v2/orders/") and method == "DELETE":
            oid = base.rsplit("/", 1)[1]
            for o in self.orders:
                if o["id"] == oid:
                    o["status"] = "canceled"
            return {}
        if base.startswith("/v2/orders/") and method == "GET":
            oid = base.rsplit("/", 1)[1]
            return next(o for o in self.orders if o["id"] == oid)
        if base == "/v2/orders" and method == "POST":
            sym = body["symbol"]
            if body["side"] == "buy":
                qty = int(body["qty"])
                cost = qty * self.prices[sym]
                assert self.cash - cost >= 0, "cash went negative"
                self.cash -= cost
                self.positions[sym] = {"qty": qty, "entry": self.prices[sym]}
                parent = {"id": self._id(), "symbol": sym, "side": "buy", "type": "market", "qty": body["qty"],
                          "status": "filled", "filled_avg_price": str(self.prices[sym]), "filled_qty": body["qty"],
                          "order_class": body.get("order_class")}
                self.orders.append(parent)
                if body.get("order_class") == "bracket":
                    self.orders.append({"id": self._id(), "symbol": sym, "side": "sell", "type": "limit",
                                        "qty": body["qty"], "status": "new",
                                        "limit_price": body["take_profit"]["limit_price"]})
                    self.orders.append({"id": self._id(), "symbol": sym, "side": "sell", "type": "stop",
                                        "qty": body["qty"], "status": "new",
                                        "stop_price": body["stop_loss"]["stop_price"]})
                return parent
            o = {"id": self._id(), "symbol": sym, "side": "sell", "type": body["type"], "qty": body["qty"],
                 "status": "new", "order_class": body.get("order_class")}
            self.orders.append(o)
            return o
        if "/trades/latest" in base:
            sym = base.split("/")[3]
            return {"trade": {"p": self.prices[sym]}}
        if "/bars" in base:
            sym = base.split("/")[3]
            return {"bars": [{"o": self.prices[sym]}]}
        if base == "/v1beta1/news":
            return {"news": NEWS}
        raise AssertionError(f"unexpected call {method} {path}")


NEWS = [
    {"id": i, "headline": h, "summary": "", "source": "benzinga", "url": u,
     "created_at": "2026-12-16T14:40:00Z", "symbols": [s]}
    for i, (s, h, u) in enumerate([
        ("AAPL", "Apple raises guidance after record quarter", "https://www.benzinga.com/news/2026/12/16/story-a-12345"),
        ("MSFT", "Morgan Stanley raises Microsoft price target to $600", "https://www.benzinga.com/news/2026/12/16/story-b-12345"),
        ("NVDA", "Nvidia wins a large cloud contract", "https://www.businesswire.com/news/2026/12/16/story-c-12345"),
        ("AMZN", "Amazon announces buyback", "https://www.prnewswire.com/news/2026/12/16/story-d-12345"),
        ("META", "Meta beats on earnings", "https://www.globenewswire.com/news/2026/12/16/story-e-12345"),
        ("AMD", "AMD upgraded to buy at Citi", "https://www.benzinga.com/news/2026/12/16/story-f-12345"),
        ("CRM", "Salesforce earnings beat, raises outlook", "https://www.benzinga.com/news/2026/12/16/story-g-12345"),
        ("ORCL", "Oracle wins FDA-adjacent contract approval", "https://www.benzinga.com/news/2026/12/16/story-h-12345"),
        ("INTC", "Intel launches new chip partnership", "https://www.benzinga.com/news/2026/12/16/story-i-12345"),
        ("NET", "Cloudflare price target raised", "https://www.benzinga.com/news/2026/12/16/story-j-12345"),
        ("UBER", "Uber recall probe widens", "https://www.benzinga.com/news/2026/12/16/story-k-12345"),
    ], start=1000)
]

PRICES = {s: 100.0 for s in pilot.DEFAULT_UNIVERSE}
PRICES["SPY"] = 600.0


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        pilot.STATE_PATH = os.path.join(self.tmp, "state.json")
        pilot.REPORTS_DIR = os.path.join(self.tmp, "reports")
        pilot.DRY_RUN = False
        pilot.SMTP_USER = "agent@example.com"
        pilot.AGENT_EMAIL = "agent@example.com"
        pilot.time.sleep = lambda s: None
        pilot.fill_price = lambda oid, wait_s=0: float(next(o for o in self.fake.orders if o["id"] == oid)["filled_avg_price"])
        self.sent = []
        self.smtp_ok = True

        def fake_send(subject, body, to=None, in_reply_to=None):
            if not self.smtp_ok:
                raise RuntimeError("535 Username and Password not accepted")
            self.sent.append({"subject": subject, "body": body, "to": to, "in_reply_to": in_reply_to})

        pilot.send_email = fake_send
        self.inbox = []
        # most scenarios below were written for the end-of-session-2 rule; NextOpen covers the default
        pilot.PLANNED_EXIT_AT = "session_end"
        self._target = pilot.DEFAULT_CONDITIONS["target_hold_days"]
        pilot.DEFAULT_CONDITIONS["target_hold_days"] = 2
        pilot.fetch_instruction_emails = lambda state: [m for m in self.inbox
                                                         if m["message_id"] not in state["processed_emails"]]

    def tearDown(self):
        shutil.rmtree(self.tmp)
        pilot.PLANNED_EXIT_AT = "next_open"
        pilot.DEFAULT_CONDITIONS["target_hold_days"] = self._target

    def at(self, y, mo, d, h, mi, tz=ET):
        t = datetime(y, mo, d, h, mi, tzinfo=tz)
        pilot.now_et = lambda: t.astimezone(ET)
        pilot.now_ist = lambda: t.astimezone(IST)

    def use_fake(self, fake):
        self.fake = fake
        pilot._req = lambda url, method="GET", body=None, headers=None: fake.handle(url, method, body)

    def live_state(self):
        shutil.copy(REPO_STATE, pilot.STATE_PATH)

    def legacy_fake(self, **kw):
        """The six positions the pilot holds now: $10,000 each at entry, up ~1%."""
        prices = dict(PRICES)
        positions = {}
        for sym in ("MRNA", "NET", "PANW", "PFE", "PLTR", "TSLA"):
            positions[sym] = (100.0, 100.0)
            prices[sym] = 101.0
        return FakeAlpaca(cash=40000.06, prices=prices, positions=positions, **kw)

    def state(self):
        with open(pilot.STATE_PATH) as f:
            return json.load(f)


class DayRule(Base):
    OPENED = "2026-12-15T20:07:22+05:30"   # Tue 09:37 ET

    def setUp(self):
        super().setUp()
        pilot.C.clear()
        pilot.C.update(pilot.DEFAULT_CONDITIONS)

    def test_entry_day_is_day_one_on_eastern_dates(self):
        # 01:00 IST Wednesday is still Tuesday's US session
        self.assertEqual(pilot.session_day(self.OPENED, datetime(2026, 12, 16, 1, 0, tzinfo=IST)), 1)
        self.assertEqual(pilot.session_day(self.OPENED, datetime(2026, 12, 16, 10, 0, tzinfo=ET)), 2)
        self.assertEqual(pilot.session_day(self.OPENED, datetime(2026, 12, 17, 9, 40, tzinfo=ET)), 3)

    def test_planned_exit_end_of_session_two(self):
        self.assertIsNone(pilot.exit_due(self.OPENED, datetime(2026, 12, 16, 10, 0, tzinfo=ET)))
        self.assertIn("end of session 2", pilot.exit_due(self.OPENED, datetime(2026, 12, 16, 15, 20, tzinfo=ET)))

    def test_deadline_exits_first_cycle_of_day_three(self):
        pilot.C["target_hold_days"] = 3   # planned hold switched off; only the day-3 rule left
        self.assertIsNone(pilot.exit_due(self.OPENED, datetime(2026, 12, 16, 15, 40, tzinfo=ET)))
        reason = pilot.exit_due(self.OPENED, datetime(2026, 12, 17, 9, 40, tzinfo=ET))
        self.assertIn("first cycle", reason)

    def test_old_off_by_one_is_gone(self):
        # the old code closed when 'held >= 3', i.e. on Friday (day 4)
        pilot.C["target_hold_days"] = 3
        self.assertIsNotNone(pilot.exit_due(self.OPENED, datetime(2026, 12, 17, 9, 40, tzinfo=ET)))


class Cycle(Base):
    def test_first_cycle_wednesday_trims_and_opens_at_five_percent(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.at(2026, 12, 16, 9, 40)
        pilot.cmd_tick()
        s = self.state()
        eq = self.fake.equity()
        # every holding inside the 10% cap, and cash never below the 5% buffer
        for sym, p in self.fake.positions.items():
            self.assertLessEqual(p["qty"] * self.fake.prices[sym] / eq * 100, 10.0001, sym)
        self.assertGreaterEqual(self.fake.cash, eq * 0.05 - 0.01)
        start = [c for c in s["checks"] if c["phase"] == "start"][-1]
        self.assertEqual(start["result"], "action")
        self.assertEqual(len(start["trims"]), 6)
        self.assertTrue(all(t["order_id"] for t in start["trims"]))
        end = [c for c in s["checks"] if c["phase"] == "end"][-1]
        self.assertEqual(end["result"], "pass")
        opened = [a for a in s["actions"] if a["kind"] == "open"]
        self.assertGreater(len(opened), 0)
        self.assertLessEqual(len(opened), 8)
        for a in opened:
            t = s["trades"][a["symbol"]]
            self.assertLessEqual(t["notional"], eq * 0.05 + 1)
            self.assertIn("bracket", t)
        # negative news never bought; no second position in a stock already held
        self.assertNotIn("UBER", [a["symbol"] for a in opened])
        self.assertNotIn("NET", [a["symbol"] for a in opened])
        # bracket legs exist at the broker for each new position
        legs = [o for o in self.fake.orders if o["status"] == "new"]
        self.assertEqual(len(legs), 2 * len(opened))
        # source classes split
        classes = {s["trades"][a["symbol"]]["source_class"] for a in opened}
        self.assertTrue({"business wire", "pr newswire", "globenewswire"} & classes)
        self.assertIn("benzinga analyst", classes)

    def test_open_buy_orders_count_against_cash(self):
        self.live_state()
        fake = self.legacy_fake()
        # an unfilled buy for $30,000 is already working
        fake.orders.append({"id": "pending", "symbol": "COST", "side": "buy", "type": "limit",
                            "qty": "300", "limit_price": "100", "status": "new"})
        self.use_fake(fake)
        self.at(2026, 12, 16, 9, 40)
        pilot.cmd_tick()
        s = self.state()
        opened = [a for a in s["actions"] if a["kind"] == "open"]
        eq = fake.equity()
        # 40k cash + trims (~3.6k) - 30k pending - 5k buffer leaves room for one 5k position at most
        self.assertLessEqual(len(opened), 2)
        end = [c for c in s["checks"] if c["phase"] == "end"][-1]
        self.assertGreaterEqual(end["cash_after_orders"], end["buffer"] - 0.01)
        self.assertNotIn("COST", [a["symbol"] for a in opened])
        self.assertGreater(eq, 0)

    def test_planned_exit_wednesday_end_of_session(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.at(2026, 12, 16, 15, 20)
        pilot.cmd_tick()
        s = self.state()
        closed = {c["symbol"]: c for c in s["closed"]}
        for sym in ("MRNA", "NET", "PANW", "PFE", "PLTR", "TSLA"):
            self.assertIn(sym, closed)
            self.assertIn("end of session 2", closed[sym]["close_reason"])
            self.assertIn("excess_return_pct", closed[sym])
        self.assertEqual(closed["PANW"]["source"], "pr newswire")
        self.assertEqual(closed["MRNA"]["source"], "benzinga analyst")
        self.assertEqual(closed["PFE"]["source"], "business wire")
        self.assertIn("weight", s["sources"]["pr newswire"])

    def test_window_end_closes_everything(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.at(2026, 12, 18, 15, 45)
        pilot.cmd_tick()
        s = self.state()
        self.assertEqual(self.fake.positions, {})
        self.assertTrue(all(c["close_reason"] == "window end" for c in s["closed"]))

    def test_bracket_leg_fill_between_runs_is_recorded(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.at(2026, 12, 16, 10, 0)
        pilot.cmd_tick()
        sym = next(a["symbol"] for a in self.state()["actions"] if a["kind"] == "open")
        # the stop triggers at Alpaca while no run is happening
        for o in self.fake.orders:
            if o["symbol"] == sym and o["status"] == "new":
                o["status"] = "canceled"
        self.fake.fill_sell(sym, self.fake.positions[sym]["qty"], kind="stop", price=95.0)
        self.at(2026, 12, 16, 10, 20)
        pilot.cmd_tick()
        c = next(c for c in self.state()["closed"] if c["symbol"] == sym)
        self.assertIn("stop loss at Alpaca", c["close_reason"])
        self.assertAlmostEqual(c["return_pct"], -5.0, places=1)

    def test_daily_limit_counts_eastern_day(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.at(2026, 12, 16, 9, 40)
        pilot.cmd_tick()
        n1 = sum(1 for a in self.state()["actions"] if a["kind"] == "open")
        # 00:30 IST Thursday = 14:00 ET Wednesday: still Wednesday's budget
        self.at(2026, 12, 16, 14, 0)
        pilot.cmd_tick()
        n2 = sum(1 for a in self.state()["actions"] if a["kind"] == "open")
        self.assertLessEqual(n2, 8)
        self.assertGreaterEqual(n2, n1)

    def test_missed_cycle_recorded(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.at(2026, 12, 16, 10, 0)
        pilot.cmd_tick()
        self.at(2026, 12, 16, 11, 22)
        pilot.cmd_tick()
        s = self.state()
        self.assertEqual(s["missed_cycles"][-1]["missed"], 3)


class NoNetwork(Base):
    def test_section_index_links_are_dropped(self):
        self.assertFalse(pilot.is_article_url("https://www.businesswire.com/newsroom/industry/health/pharmaceutical"))
        self.assertTrue(pilot.is_article_url("https://www.prnewswire.com/news-releases/akrites-expands-302967445.html"))


class NextOpen(Base):
    """The default since 16 Dec: never sold in the session it was bought in; exit at the
    first cycle of the next session."""

    def setUp(self):
        super().setUp()
        pilot.PLANNED_EXIT_AT = "next_open"
        pilot.DEFAULT_CONDITIONS["target_hold_days"] = 1

    def test_not_sold_same_session_then_first_cycle_next(self):
        pilot.C.clear()
        pilot.C.update(pilot.DEFAULT_CONDITIONS)
        opened = "2026-12-15T20:07:22+05:30"
        self.assertIsNone(pilot.exit_due(opened, datetime(2026, 12, 15, 15, 50, tzinfo=ET)))
        self.assertIsNone(pilot.exit_due(opened, datetime(2026, 12, 16, 1, 30, tzinfo=IST)))
        self.assertIn("first cycle of the next session",
                      pilot.exit_due(opened, datetime(2026, 12, 16, 9, 40, tzinfo=ET)))

    def test_cycle_closes_legacy_at_wednesday_open(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.at(2026, 12, 16, 9, 40)
        pilot.cmd_tick()
        s = self.state()
        closed = {c["symbol"] for c in s["closed"]}
        self.assertTrue({"MRNA", "PANW", "PFE", "PLTR", "TSLA"} <= closed)

    def test_projection_reaches_twenty(self):
        self.live_state()
        state = pilot.load_state()
        pilot.apply_conditions(state)
        t = datetime(2026, 12, 16, 0, 30, tzinfo=IST).astimezone(ET)
        for per_day in (None, 6):
            p = pilot.project(state, {"equity": "100800"}, per_day, at=t)
            self.assertGreaterEqual(p["projected_completed"], 20, p)


class Mail(Base):
    def mail(self, mid, body, subject="Change of conditions"):
        return {"message_id": mid, "from": pilot.EVALUATOR_EMAIL, "subject": subject,
                "received_at": "2026-12-16T19:00:00+05:30", "body": body}

    def test_instruction_applied_once_and_replied(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.inbox = [self.mail("<m1@x>", "Please raise the cap to 15% per stock and allow holding up to 5 days. "
                                          "Also start shorting TSLA. And the moon is nice in 2027.")]
        self.at(2026, 12, 16, 9, 40)
        pilot.cmd_tick()
        s = self.state()
        self.assertEqual(s["conditions"]["max_position_pct"], 15.0)
        self.assertEqual(s["conditions"]["max_hold_days"], 5)
        entry = s["config_log"][-1]
        self.assertTrue(entry["refused"] and "long only" in entry["refused"][0])
        self.assertTrue(entry["not_understood"])
        self.assertEqual(entry["received_at"], "2026-12-16T19:00:00+05:30")
        self.assertTrue(entry["applied_at"])
        reply = next(m for m in self.sent if m["in_reply_to"] == "<m1@x>")
        self.assertTrue(reply["subject"].startswith("Re: "))
        self.assertEqual(reply["in_reply_to"], "<m1@x>")
        for word in ("Applied", "Refused", "Not understood", "in effect from"):
            self.assertIn(word, reply["body"])
        # second cycle: same email is not applied again
        self.at(2026, 12, 16, 10, 0)
        pilot.cmd_tick()
        self.assertEqual(sum(1 for c in self.state()["config_log"] if c.get("message_id") == "<m1@x>"), 1)

    def test_tighter_cap_trims_open_positions_same_cycle_with_order_ids(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.inbox = [self.mail("<m2@x>", "Effective now, no single stock above 8% of the portfolio.")]
        self.at(2026, 12, 16, 9, 40)
        pilot.cmd_tick()
        s = self.state()
        entry = s["config_log"][-1]
        self.assertEqual(s["conditions"]["max_position_pct"], 8.0)
        trims = [e for e in entry["effects"] if e["kind"] == "trim"]
        self.assertEqual(len(trims), 6)
        self.assertTrue(all(t["order_id"] for t in trims))
        reply = next(m for m in self.sent if m["in_reply_to"] == "<m2@x>")
        self.assertIn("order ord-", reply["body"])

    def test_unsafe_out_of_range_refused(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.inbox = [self.mail("<m3@x>", "Set the cap to 35% per stock.")]
        self.at(2026, 12, 16, 9, 40)
        pilot.cmd_tick()
        s = self.state()
        self.assertNotIn("max_position_pct", s["conditions"])
        self.assertIn("outside the allowed range", s["config_log"][-1]["refused"][0])

    def test_mail_failure_never_fails_the_cycle(self):
        self.live_state()
        self.use_fake(self.legacy_fake())

        def broken(state):
            raise OSError("imap down")
        pilot.fetch_instruction_emails = broken
        self.smtp_ok = False
        self.at(2026, 12, 16, 9, 40)
        pilot.cmd_tick()   # must not raise
        s = self.state()
        self.assertTrue(any(a["kind"] == "open" for a in s["actions"]))

    def test_reply_retried_after_smtp_failure(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.inbox = [self.mail("<m4@x>", "Pause trading please.")]
        self.smtp_ok = False
        self.at(2026, 12, 16, 9, 40)
        pilot.cmd_tick()
        self.assertEqual(len(self.state()["pending_replies"]), 1)
        self.assertTrue(self.state()["halt"])
        self.smtp_ok = True
        self.at(2026, 12, 16, 10, 0)
        pilot.cmd_tick()
        self.assertEqual(self.state()["pending_replies"], [])
        self.assertTrue(any(m["in_reply_to"] == "<m4@x>" for m in self.sent))


class Reports(Base):
    def test_report_saved_even_when_send_fails_then_sent_late(self):
        self.live_state()
        self.use_fake(self.legacy_fake())
        self.smtp_ok = False
        self.at(2026, 12, 16, 19, 50, tz=IST)
        pilot.cmd_report()
        path = os.path.join(pilot.REPORTS_DIR, "2026-12-16.txt")
        self.assertTrue(os.path.exists(path))
        s = self.state()
        self.assertIsNone(s["reports"]["2026-12-16"]["sent_at"])
        # the 15th was never written: written now, marked late
        self.assertTrue(os.path.exists(os.path.join(pilot.REPORTS_DIR, "2026-12-15.txt")))
        self.assertTrue(s["reports"]["2026-12-15"]["late"])
        with open(path) as f:
            self.assertIn("CHECKS", f.read())
        # next cycle, mail works: today's report goes out, but a catch-up for an earlier
        # day is held until sending to the evaluator has been approved
        self.smtp_ok = True
        self.at(2026, 12, 16, 21, 0, tz=IST)
        pilot.cmd_tick()
        subjects = [m["subject"] for m in self.sent]
        self.assertTrue(any("[LATE]" in x and "16 Dec" in x for x in subjects))
        self.assertFalse(any("[LATE]" in x and "15 Dec" in x for x in subjects))
        self.assertIsNone(self.state()["reports"]["2026-12-15"]["sent_at"])
        # and it stays held on every later cycle until the flag is turned on
        self.at(2026, 12, 16, 21, 20, tz=IST)
        pilot.cmd_tick()
        self.assertFalse(any("[LATE]" in x and "15 Dec" in x for x in self.sent))
        self.assertIsNone(self.state()["reports"]["2026-12-15"]["sent_at"])


class Projection(Base):
    def test_projection_reaches_twenty(self):
        self.live_state()
        state = pilot.load_state()
        pilot.apply_conditions(state)
        acct = {"equity": "100084.63"}
        t = datetime(2026, 12, 15, 20, 40, tzinfo=IST).astimezone(ET)
        full = pilot.project(state, acct, None, at=t)
        six = pilot.project(state, acct, 6, at=t)
        self.assertGreaterEqual(full["projected_completed"], 20, full)
        self.assertGreaterEqual(six["projected_completed"], 20, six)


class Sources(unittest.TestCase):
    def test_shrinkage_toward_prior(self):
        state = {"sources": {"benzinga other": {"closed": 4, "avg_excess_pct": 3.0}}}
        prior = pilot.SOURCE_PRIORS["benzinga other"][0]
        raw = 1.3
        self.assertAlmostEqual(pilot.source_weight(state, "benzinga other"), prior + 0.5 * (raw - prior), places=3)
        self.assertEqual(pilot.source_weight({"sources": {}}, "sec 8-k"), 1.2)

    def test_every_prior_has_a_reason(self):
        for src, (w, why) in pilot.SOURCE_PRIORS.items():
            self.assertTrue(0.4 <= w <= 1.6 and len(why) > 20, src)


class EmailRouting(unittest.TestCase):
    def msg(self, **headers):
        from email.message import EmailMessage
        m = EmailMessage()
        for k, v in headers.items():
            m[k.replace("_", "-")] = v
        m.set_content("Raise the cap to 12% per stock.")
        return m

    def test_reply_through_group_is_recognised(self):
        pilot.AGENT_EMAIL = "bot@example.com"
        ev = pilot.EVALUATOR_EMAIL
        self.assertEqual(pilot.instruction_sender(self.msg(From=f"Squad 1 <{ev}>")), ev)
        self.assertEqual(pilot.instruction_sender(self.msg(From="Karthik <karthik@pg27.mesaschool.co>",
                                                           List_Id=f"<{ev.replace('@', '.')}>")), ev)
        self.assertEqual(pilot.instruction_sender(self.msg(From="k@pg27.mesaschool.co", Reply_To=ev)), ev)

    def test_other_senders_and_own_mail_are_not_instructions(self):
        pilot.AGENT_EMAIL = "bot@example.com"
        self.assertIsNone(pilot.instruction_sender(self.msg(From="someone@gmail.com", To=pilot.EVALUATOR_EMAIL)))
        self.assertIsNone(pilot.instruction_sender(self.msg(From="bot@example.com", To=pilot.EVALUATOR_EMAIL)))

    def test_cc_on_every_send(self):
        import importlib
        sent = []

        class FakeSMTP:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self): pass
            def login(self, u, p): pass
            def send_message(self, m): sent.append(m)

        os.environ["REPORT_CC"] = "owner@example.com"
        mod = importlib.reload(pilot)
        try:
            mod.SMTP_USER, mod.SMTP_PASS, mod.AGENT_EMAIL, mod.DRY_RUN = "bot@example.com", "x", "bot@example.com", False
            mod.smtplib.SMTP = FakeSMTP
            mod.send_email("report", "body")
            mod.send_email("Re: change", "body", to="squad@example.com", in_reply_to="<m@x>")
            self.assertEqual([m["Cc"] for m in sent], ["owner@example.com", "owner@example.com"])
            self.assertEqual(sent[1]["In-Reply-To"], "<m@x>")
        finally:
            os.environ.pop("REPORT_CC")
            importlib.reload(pilot)


if __name__ == "__main__":
    unittest.main()

class InstructionSender(unittest.TestCase):
    """Who counts as the evaluator. Real squad mail arrives from plus-addressed aliases."""

    @staticmethod
    def _msg(frm):
        from email.message import EmailMessage
        m = EmailMessage()
        m["From"] = frm
        return m

    def test_squad_plus_alias_counts_as_the_squad(self):
        got = pilot.instruction_sender(self._msg("Sahil Arora <squad_1+c07@pg27.mesaschool.co>"))
        self.assertEqual(got, pilot.INSTRUCTION_SENDERS[0])

    def test_plain_squad_address_still_counts(self):
        self.assertEqual(pilot.instruction_sender(self._msg("squad_1@pg27.mesaschool.co")),
                         pilot.INSTRUCTION_SENDERS[0])

    def test_other_people_at_the_same_domain_are_ignored(self):
        self.assertIsNone(pilot.instruction_sender(self._msg("Someone <other_student@pg27.mesaschool.co>")))

    def test_our_own_mail_is_ignored(self):
        self.assertIsNone(pilot.instruction_sender(self._msg(pilot.SMTP_USER or "agent@example.com")))


class EvaluatorChangeEmails(unittest.TestCase):
    """An email that changes a limit must be read as written, and never mis-reported."""

    BODY = """Hello,

After today's committee review, the pilot's limit has changed. From
the US trading session of Monday 21 December 2026, no single stock may
be more than 5% of the portfolio (it was 10%). This applies to new
purchases and to anything you already hold.

Please reply to confirm you have received this, and keep sending the
evening report.

Karthik
Anchorline Capital"""

    def mail(self, body=None, subject="Change to pilot conditions: 5% limit per stock"):
        return {"message_id": "<test-%d@x>" % id(body), "from": "squad_1@pg27.mesaschool.co",
                "person": "squad_1@pg27.mesaschool.co", "subject": subject,
                "received_at": "2026-12-18T20:37:42+05:30", "folder": "INBOX",
                "body": body or self.BODY}

    def state(self, **conditions):
        return {"conditions": dict(conditions), "config_log": [], "processed_emails": [],
                "pending_replies": [], "scheduled_conditions": []}

    def test_the_old_limit_in_parentheses_does_not_overwrite_the_new_one(self):
        changes, refused, _ = pilot.parse_change("Change to pilot conditions. " + self.BODY)
        values = [c["value"] for c in changes if c["field"] == "max_position_pct"]
        self.assertEqual(values, [5.0])               # never 10, the old value
        self.assertTrue(all(c.get("directive") for c in changes))
        self.assertFalse(refused)

    def test_a_dated_change_is_read_as_the_start_of_that_session(self):
        changes, _, _ = pilot.parse_change(self.BODY)
        self.assertEqual(changes[0]["effective_from"], "2026-12-21T09:30:00-05:00")

    def test_an_undated_change_is_not_dated(self):
        changes, _, _ = pilot.parse_change("Please cap each stock at 6% of the portfolio.")
        self.assertEqual(changes[0]["value"], 6.0)
        self.assertNotIn("effective_from", changes[0])

    def test_a_future_dated_change_is_scheduled_not_applied(self):
        # Freeze the clock at the email's arrival (18 Dec), before its 21 Dec start date;
        # on the real clock the date has passed and the change is rightly applied at once.
        real_now = pilot.now_ist
        pilot.now_ist = lambda: datetime(2026, 12, 18, 20, 40, tzinfo=IST)
        self.addCleanup(setattr, pilot, "now_ist", real_now)
        st = self.state(max_position_pct=10.0)
        entry = pilot.apply_instruction(st, self.mail())
        self.assertEqual(st["conditions"]["max_position_pct"], 10.0)   # not yet
        self.assertEqual(len(st["scheduled_conditions"]), 1)
        self.assertEqual(st["scheduled_conditions"][0]["value"], 5.0)
        self.assertTrue(entry["applied"][0]["scheduled"])
        pilot.apply_conditions(st)
        self.assertEqual(pilot.C["max_position_pct"], 10.0)            # still not in force
        reply = pilot.reply_text(entry)
        self.assertIn("Scheduled, not in force yet", reply)
        self.assertIn("max_position_pct: 10.0 -> 5.0", reply)

    def test_the_change_comes_into_force_on_its_date(self):
        st = self.state(max_position_pct=10.0)
        st["scheduled_conditions"] = [{"field": "max_position_pct", "value": 5.0,
                                       "effective_from": "2020-01-06T09:30:00-05:00",
                                       "from": 10.0, "quote": "cap 5%", "sender": "squad_1@x"}]
        pilot.apply_conditions(st)
        self.assertEqual(pilot.C["max_position_pct"], 5.0)
        self.assertEqual(st["scheduled_conditions"], [])
        self.assertEqual(st["conditions"]["max_position_pct"], 5.0)
        # promoted once, not on every later run
        pilot.apply_conditions(st)
        self.assertEqual(sum(1 for c in st["config_log"] if c.get("scheduled")), 1)

    def test_reply_never_claims_an_unchanged_value_was_applied(self):
        st = self.state(max_position_pct=10.0)
        entry = pilot.apply_instruction(st, self.mail(body="Please set the cap to 10% per stock."))
        reply = pilot.reply_text(entry)
        self.assertNotIn("Applied", reply)
        self.assertNotIn("10.0 -> 10.0", reply)
        self.assertIn("Already in force", reply)
        self.assertIn("person is reviewing", reply)

    def test_entry_size_never_exceeds_the_cap(self):
        st = self.state(max_position_pct=5.0, position_size_pct=5.0)
        pilot.apply_conditions(st)
        self.assertEqual(pilot.C["max_position_pct"], 5.0)
        self.assertLessEqual(pilot.C["position_size_pct"], pilot.C["max_position_pct"])


class SecUserAgent(unittest.TestCase):
    """SEC answers 403 to an empty or generic User-Agent, so the agent must carry a contact."""

    def test_the_agent_names_a_contact_address(self):
        self.assertIn("@", pilot.SEC_USER_AGENT)
        self.assertIn("anchorline", pilot.SEC_USER_AGENT.lower())

    def test_an_empty_variable_falls_back_instead_of_sending_nothing(self):
        import importlib
        os.environ["SEC_USER_AGENT"] = ""
        try:
            mod = importlib.reload(pilot)
            self.assertIn("@", mod.SEC_USER_AGENT)
        finally:
            os.environ.pop("SEC_USER_AGENT", None)
            importlib.reload(pilot)

    def test_a_value_without_a_contact_address_gets_one(self):
        import importlib
        os.environ["SEC_USER_AGENT"] = "anchorline-pilot/2.0"
        try:
            mod = importlib.reload(pilot)
            self.assertIn("@", mod.SEC_USER_AGENT)
        finally:
            os.environ.pop("SEC_USER_AGENT", None)
            importlib.reload(pilot)
