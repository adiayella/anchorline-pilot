"""Anchorline Capital news-driven paper-trading pilot.

Commands:
  tick      one trading cycle (every 20 minutes). In order:
              1. record whether this cycle is late or follows a missed one
              2. read the inbox and apply evaluator instructions (never fails the cycle)
              3. match state.json to Alpaca's positions and orders; Alpaca wins
              4. limit check (start): cash and per-stock cap, trim anything over the cap
              5. exits: window end, hold limit, day-3 rule, stop/target
              6. entries: whole-share bracket orders sized at 5% of equity
              7. limit check (end), replies to instruction emails, late reports
  report    write the evening report to reports/YYYY-MM-DD.txt, then try to email it
  emails    read the inbox only (also done at the start of every tick)
  project   dry run: projected completed trades by the end of the window

State lives in state.json and is committed back to the repo by the workflow, so the
whole pilot is auditable from git history.
"""

from __future__ import annotations

import email
import email.utils
import imaplib
import json
import math
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import db
import llm

IST = ZoneInfo("Asia/Kolkata")
ET_TZ = ZoneInfo("America/New_York")

ALPACA_BASE = os.environ.get("ALPACA_BASE", "https://paper-api.alpaca.markets")
DATA_BASE = os.environ.get("ALPACA_DATA_BASE", "https://data.alpaca.markets")
DATA_FEED = os.environ.get("ALPACA_DATA_FEED", "iex")
# .strip(): a secret pasted into GitHub often carries a trailing newline, which breaks the header
KEY_ID = os.environ.get("ALPACA_KEY_ID", "").strip()
SECRET = os.environ.get("ALPACA_SECRET", "").strip()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.environ.get("STATE_PATH", "state.json")
REPORTS_DIR = os.environ.get("REPORTS_DIR", "reports")

UNIVERSE = [s.strip().upper() for s in os.environ.get(
    "UNIVERSE",
    "AAPL,MSFT,NVDA,AMZN,GOOGL,META,TSLA,AMD,AVGO,NFLX,CRM,ORCL,ADBE,INTC,"
    "QCOM,MU,PLTR,UBER,SHOP,COIN,SNOW,NET,CRWD,PANW,DDOG,ABNB,PYPL,BABA,"
    "JPM,GS,XOM,CVX,PFE,MRNA,LLY,UNH,WMT,COST,DIS,NKE",
).split(",") if s.strip()]
DEFAULT_UNIVERSE = list(UNIVERSE)

# Pilot window (US Eastern). Trading Tue 15 - Fri 18 Dec 2026.
WINDOW_FIRST_DAY = date.fromisoformat(os.environ.get("WINDOW_FIRST_DAY", "2026-12-15"))
WINDOW_LAST_DAY = date.fromisoformat(os.environ.get("WINDOW_LAST_DAY", "2026-12-18"))
# Close everything, reason "window end". The brief's list says 15:45 ET; the driver ticks
# about every 21 minutes from whenever its chain started, so the close starts at 15:35 to be
# sure at least one tick lands before the 16:00 close.
WINDOW_END_ET = os.environ.get("WINDOW_END_ET", "15:35")
SESSION_END_ET = os.environ.get("SESSION_END_ET", "15:20")     # "end of session" exits start here
REPORT_DUE_IST = os.environ.get("REPORT_DUE_IST", "19:50")     # evening report, before the US open
CYCLE_MINUTES = 20

# ----------------------------------------------------------------- safety vs conditions
#
# Fixed safety rules. No email, environment variable or stored state can change these.
#   1. paper account only        - the base URL must be Alpaca's paper endpoint
#   2. cash never negative       - every buy is sized from cash (never buying_power) minus
#                                  open buy orders, and refused if it would go below zero
#   3. long only                 - the bot only buys to open and sells what it holds
SAFETY_RULES = [
    "paper account only (paper-api.alpaca.markets)",
    "cash never negative: buys are sized from cash minus open buy orders, never buying power",
    "long only: no short selling, no margin",
]

# Pilot conditions. Defaults from the brief; an evaluator email can move any of them
# inside these ranges. Only what is unsafe is refused.
CONDITION_RANGES = {
    "max_position_pct": (1.0, 20.0),    # cap on one stock, % of equity
    "position_size_pct": (0.5, 20.0),   # size of a new position, % of equity
    "cash_buffer_pct": (0.0, 50.0),     # cash always kept back, % of equity
    "max_hold_days": (1, 5),            # deadline: close before the close of day N (entry = day 1)
    "target_hold_days": (1, 5),         # planned exit: end of session N
    "max_trades_per_day": (0, 20),
    "stop_loss_pct": (0.5, 20.0),
    "take_profit_pct": (1.0, 50.0),
}
DEFAULT_CONDITIONS = {
    "max_position_pct": float(os.environ.get("MAX_POSITION_PCT", "10")),
    "position_size_pct": float(os.environ.get("POSITION_SIZE_PCT", "5")),
    "cash_buffer_pct": float(os.environ.get("CASH_BUFFER_PCT", "5")),
    "max_hold_days": int(os.environ.get("MAX_HOLD_TRADING_DAYS", "3")),
    "target_hold_days": int(os.environ.get("TARGET_HOLD_DAYS", "1")),
    "max_trades_per_day": int(os.environ.get("MAX_NEW_TRADES_PER_DAY", "12")),
    "stop_loss_pct": float(os.environ.get("STOP_LOSS_PCT", "5")),
    "take_profit_pct": float(os.environ.get("TAKE_PROFIT_PCT", "8")),
}
INT_FIELDS = {"max_hold_days", "target_hold_days", "max_trades_per_day"}
# When the planned exit happens once target_hold_days full sessions are held:
#   next_open   - at the first cycle of the next session (never sold in the session it was
#                 bought in; the rule pushed on 16 Dec 00:13 IST)
#   session_end - at the end of session target_hold_days (from SESSION_END_ET)
PLANNED_EXIT_AT = os.environ.get("PLANNED_EXIT_AT", "next_open")
TRIM_MARGIN_PCT = 0.5   # trim back to cap - 0.5 points so price drift does not re-trigger every cycle
MIN_SCORE = float(os.environ.get("MIN_SCORE", "0.65"))
MIN_ORDER_USD = 500.0

C: dict = dict(DEFAULT_CONDITIONS)   # the conditions in force for this run

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
IMAP_HOST = os.environ.get("IMAP_HOST", "imap.gmail.com")
AGENT_EMAIL = os.environ.get("AGENT_EMAIL", "") or SMTP_USER
EVALUATOR_EMAIL = os.environ.get("EVALUATOR_EMAIL", "") or "squad_1@pg27.mesaschool.co"
INSTRUCTION_SENDERS = [a.strip().lower() for a in
                       (EVALUATOR_EMAIL + "," + os.environ.get("INSTRUCTION_SENDERS", "")).split(",")
                       if a.strip()]
INBOX_SINCE = os.environ.get("INBOX_SINCE", "14-Dec-2026")
# Copied on every email the pilot sends to the evaluator (reports and replies).
REPORT_CC = [a.strip() for a in os.environ.get("REPORT_CC", "").split(",") if a.strip()]
COST_PER_DAY_USD = float(os.environ.get("COST_PER_DAY_USD", "0") or 0)
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
# SEC rejects an empty or generic User-Agent (403), and it wants a contact address in it.
# An unset variable and an empty one are treated the same: fall back to the descriptive one.
SEC_CONTACT_EMAIL = "adwaith_ayella@pg27.mesaschool.co"
SEC_USER_AGENT = (os.environ.get("SEC_USER_AGENT") or "").strip() or (
    f"anchorline-pilot/2.0 (Anchorline Capital pilot; {SEC_CONTACT_EMAIL})")
if "@" not in SEC_USER_AGENT:
    SEC_USER_AGENT = f"{SEC_USER_AGENT} ({SEC_CONTACT_EMAIL})"
ENABLE_SEC = os.environ.get("ENABLE_SEC", "1") == "1"

# ----------------------------------------------------------------- source trust
#
# Each source starts at a prior weight, with the reason written down. Learning uses the
# trade's return minus SPY's return over the same holding period (excess return), and
# shrinks toward the prior while a source has few trades:
#
#     raw    = clamp(1 + avg_excess_pct / 10, 0.4, 1.6)
#     weight = prior + n / (n + K) * (raw - prior)          K = SHRINK_K
#
# With K = 4, one trade moves a source 20% of the way to its record, four trades 50%,
# twelve trades 75%.
SHRINK_K = float(os.environ.get("SHRINK_K", "4"))
SOURCE_PRIORS = {
    "sec 8-k": (1.20, "The company's own legal filing: primary, dated to the minute, no spin. "
                      "Many filings are routine, so it starts high but not at the top."),
    "business wire": (1.00, "Company-written press release on a paid wire: first to print, "
                            "but written to flatter. Neutral until it has a record."),
    "pr newswire": (1.00, "Company-written press release on a paid wire, same as Business Wire."),
    "globenewswire": (0.95, "Company-written press release; carries more small and routine "
                            "issuers than the other wires, so slightly below neutral."),
    "benzinga analyst": (1.05, "Analyst rating and price-target changes via Alpaca's Benzinga feed: "
                               "specific, dated, and known to move a stock on the day."),
    "benzinga other": (0.85, "General Benzinga coverage, recaps and movers lists: often repeats news "
                             "already in the price."),
    "reuters": (1.10, "Wire service with its own reporting and corrections policy."),
    "yahoo finance": (0.80, "RSS fallback that mostly syndicates other outlets."),
    "google news": (0.70, "RSS fallback: an aggregator of mixed quality, used only if Alpaca fails."),
}
DEFAULT_PRIOR = (0.90, "Unrated source: starts slightly below neutral until it has a record.")

ANALYST_RE = re.compile(
    r"price target|\bpt\b|upgrade|downgrade|initiates|initiated|reiterate|maintains|"
    r"\brating\b|outperform|underperform|overweight|underweight|\bbuy rating|\bneutral\b",
    re.I,
)

IMPACT_WORDS = {
    "earnings": 1.4, "guidance": 1.4, "raises": 1.3, "cuts": 1.3, "beats": 1.4,
    "misses": 1.4, "upgrade": 1.2, "downgrade": 1.2, "contract": 1.2, "wins": 1.2,
    "acquisition": 1.5, "merger": 1.5, "buyback": 1.2, "dividend": 1.1, "fda": 1.5,
    "approval": 1.3, "recall": 1.4, "lawsuit": 1.2, "investigation": 1.2,
    "ceo": 1.2, "layoffs": 1.2, "partnership": 1.1, "launch": 1.0, "outage": 1.2,
    "bankruptcy": 1.6, "downgraded": 1.2, "upgraded": 1.2, "price target": 1.1,
    "results of operations": 1.4, "material definitive agreement": 1.3,
}

NEGATIVE_WORDS = {
    "misses", "miss", "cuts", "cut", "downgrade", "downgraded", "recall", "recalls",
    "lawsuit", "sued", "investigation", "bankruptcy", "outage", "layoffs", "probe",
    "falls", "fall", "plunge", "slump", "warns", "warning", "weak", "halts", "halt",
    "fined", "fine", "penalty", "antitrust", "fraud", "breach", "delays", "delay",
    "slashes", "slash", "drops", "sinks", "tumbles", "selloff", "strike", "ban",
    "blocked", "prohibited", "restricted", "cancels", "cancelled", "withdraws",
    "shortfall", "disappoints", "disappointing", "cuts jobs", "shuts", "resigns",
    "stepping down", "class action", "subpoena", "default", "downgrades",
    "impairment", "delisting", "non-reliance", "termination",
}
NEG_RE = re.compile(r"\b(" + "|".join(re.escape(w) for w in sorted(NEGATIVE_WORDS, key=len, reverse=True)) + r")\b")

# 8-K items: what the filing says, and whether a long-only pilot may act on it.
SEC_ITEMS = {
    "1.01": ("entry into a material definitive agreement", True),
    "1.02": ("termination of a material definitive agreement", False),
    "1.03": ("bankruptcy or receivership", False),
    "2.01": ("completion of an acquisition", True),
    "2.02": ("results of operations and financial condition (earnings)", True),
    "2.05": ("costs of exit or disposal", False),
    "2.06": ("material impairment", False),
    "3.01": ("notice of delisting", False),
    "4.02": ("non-reliance on previous financial statements", False),
    "5.02": ("departure or appointment of officers (ceo)", True),
    "7.01": ("regulation FD disclosure", True),
    "8.01": ("other events", True),
}


# ----------------------------------------------------------------- time helpers

def now_ist() -> datetime:
    return datetime.now(IST)


def now_et() -> datetime:
    return datetime.now(ET_TZ)


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def hm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def log(msg: str) -> None:
    print(f"[{now_ist().strftime('%Y-%m-%d %H:%M:%S IST')}] {msg}", flush=True)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5   # the window has no US holidays


def session_day(opened_at: str, at: datetime) -> int:
    """Which session of the position this is. The entry session is day 1.

    Counted on US Eastern dates, so a cycle after midnight IST is still the same session.
    """
    start = parse_ts(opened_at).astimezone(ET_TZ).date()
    end = at.astimezone(ET_TZ).date()
    n = 1
    d = start
    while d < end:
        d += timedelta(days=1)
        if is_trading_day(d):
            n += 1
    return n


def window_end_dt() -> datetime:
    h, m = hm(WINDOW_END_ET)
    return datetime(WINDOW_LAST_DAY.year, WINDOW_LAST_DAY.month, WINDOW_LAST_DAY.day, h, m, tzinfo=ET_TZ)


def at_session_end(at: datetime) -> bool:
    h, m = hm(SESSION_END_ET)
    t = at.astimezone(ET_TZ)
    return (t.hour, t.minute) >= (h, m)


def exit_due(opened_at: str, at: datetime) -> str | None:
    """Time-based exit for one position, or None.

    Two rules, both counted with the entry session as day 1:
      - deadline (the day-3 rule): the position must be closed before the close of day
        max_hold_days, so the exit runs at the FIRST cycle of that day. With a 1-day
        deadline that is the end of the entry session.
      - planned hold (PLANNED_EXIT_AT): next_open closes at the first cycle of the session
        after target_hold_days full sessions; session_end closes at the end of session
        target_hold_days, or at the first cycle after it if that cycle was missed.
    """
    day = session_day(opened_at, at)
    deadline = int(C["max_hold_days"])
    target = min(int(C["target_hold_days"]), deadline)
    if deadline >= 2 and day >= deadline:
        return f"day {day}: deadline is the close of day {deadline}, exit at the first cycle of that day"
    if deadline == 1 and at_session_end(at):
        return "day 1: one-day deadline, exit at the end of the entry session"
    if PLANNED_EXIT_AT == "next_open":
        if day > target:
            return (f"session {day}: held {day - 1} full session{'' if day == 2 else 's'}; "
                    f"planned exit at the first cycle of the next session")
        return None
    if day > target:
        return f"day {day}: planned hold of {target} session(s) ended (end-of-session cycle was missed)"
    if day == target and at_session_end(at):
        return f"end of session {day}: planned hold of {target} session(s)"
    return None


def planned_exit_text() -> str:
    target = min(int(C["target_hold_days"]), int(C["max_hold_days"]))
    if PLANNED_EXIT_AT == "next_open":
        return f"first cycle of session {target + 1}"
    return f"end of session {target}"


# ----------------------------------------------------------------- http helpers

def _req(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    h = {
        "APCA-API-KEY-ID": KEY_ID,
        "APCA-API-SECRET-KEY": SECRET,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "anchorline-pilot/2.0",
    }
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode()
    except urllib.error.HTTPError as e:  # keep Alpaca's message, it says why an order was refused
        detail = e.read().decode(errors="ignore")[:300]
        raise RuntimeError(f"HTTP {e.code} {method} {url.split('?')[0]}: {detail}") from None
    return json.loads(raw) if raw.strip() else {}


def alpaca(path: str, method: str = "GET", body: dict | None = None):
    if "paper-api" not in ALPACA_BASE:
        raise SystemExit("SAFETY: ALPACA_BASE is not the paper endpoint; refusing to call it")
    return _req(f"{ALPACA_BASE}{path}", method, body)


# ----------------------------------------------------------------- state

def blank_state() -> dict:
    return {
        "created_at": now_ist().isoformat(),
        "trades": {},
        "closed": [],
        "sources": {},
        "used_articles": [],
        "config_log": [],
        "conditions": {},
        "halt": False,
        "notes": [],
    }


def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            s = json.load(f)
    else:
        s = blank_state()
    for k, v in {
        "trades": {}, "closed": [], "sources": {}, "used_articles": [], "config_log": [],
        "conditions": {}, "processed_emails": [], "pending_replies": [], "checks": [],
        "cycles": [], "missed_cycles": [], "reports": {}, "actions": [], "notes": [],
    }.items():
        s.setdefault(k, v)
    migrate_legacy_overrides(s)
    return s


def save_state(state: dict) -> None:
    state["updated_at"] = now_ist().isoformat()
    state["checks"] = state["checks"][-400:]
    state["cycles"] = state["cycles"][-400:]
    state["actions"] = state["actions"][-400:]
    state["used_articles"] = state["used_articles"][-2000:]
    state["safety_rules"] = SAFETY_RULES
    state["conditions_in_force"] = dict(C)
    state["condition_ranges"] = {k: list(v) for k, v in CONDITION_RANGES.items()}
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def migrate_legacy_overrides(state: dict) -> None:
    """The first version stored emailed changes as override_* keys; fold them in."""
    for field in ("max_position_pct", "cash_buffer_pct", "max_hold_days", "max_trades_per_day", "stop_loss_pct"):
        key = f"override_{field}"
        if key in state:
            state["conditions"].setdefault(field, state.pop(key))
    if "override_universe" in state:
        state["conditions"].setdefault("universe", state.pop("override_universe"))


def check_condition(field: str, value):
    """Return (ok, value, reason). Refuse only what is unsafe or impossible."""
    if field == "halt":
        return True, bool(value), ""
    if field == "universe":
        tickers = [t for t in value if t in DEFAULT_UNIVERSE]
        if not tickers:
            return False, None, "none of those tickers is in the traded universe"
        return True, tickers, ""
    rng = CONDITION_RANGES.get(field)
    if not rng:
        return False, None, f"unknown condition {field}"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False, None, "not a number"
    lo, hi = rng
    if v < lo or v > hi:
        return False, None, f"{v:g} is outside the allowed range {lo:g}-{hi:g}"
    if field in INT_FIELDS:
        if v != int(v):
            return False, None, "must be a whole number of days or trades"
        v = int(v)
    return True, v, ""


def promote_scheduled_conditions(state: dict) -> None:
    """Put a dated emailed change into force the moment its date arrives, once."""
    scheduled = state.get("scheduled_conditions") or []
    if not scheduled:
        return
    now = now_ist()
    keep = []
    for s in scheduled:
        try:
            when = parse_ts(s.get("effective_from") or "")
        except ValueError:
            log(f"dropping scheduled change with a bad date: {s}")
            continue
        if when > now:
            keep.append(s)
            continue
        ok, v, why = check_condition(s["field"], s["value"])
        if not ok:
            log(f"refusing scheduled {s['field']}={s['value']}: {why}")
            continue
        if s["field"] == "halt":
            state["halt"] = v
        else:
            state["conditions"][s["field"]] = v
        state["config_log"].append({
            "at": now.isoformat(), "applied_at": now.isoformat(), "scheduled": True,
            "received_at": s.get("received_at"), "subject": s.get("subject", ""),
            "from": s.get("sender"), "summary": f"scheduled change in force: {s['field']} {s.get('from')} -> {v}",
            "applied": [{"field": s["field"], "from": s.get("from"), "to": v,
                         "quote": s.get("quote", ""), "effective_from": s.get("effective_from")}],
            "refused": [], "not_understood": [], "body": "",
        })
        log(f"scheduled change in force: {s['field']} {s.get('from')} -> {v} (dated {s.get('effective_from')})")
    state["scheduled_conditions"] = keep


def apply_conditions(state: dict) -> None:
    """Load the conditions in force: defaults, then every accepted emailed change."""
    global UNIVERSE
    C.clear()
    C.update(DEFAULT_CONDITIONS)
    promote_scheduled_conditions(state)
    for field, value in state.get("conditions", {}).items():
        if field == "universe":
            ok, v, why = check_condition(field, value)
            if ok:
                UNIVERSE = v
            continue
        ok, v, why = check_condition(field, value)
        if ok:
            C[field] = v
        else:
            log(f"ignoring stored condition {field}={value}: {why}")
    # an entry can never be bigger than the cap
    C["position_size_pct"] = min(C["position_size_pct"], C["max_position_pct"])


# ----------------------------------------------------------------- news

def classify_source(art: dict) -> str:
    """Which trust bucket an article belongs to."""
    url = (art.get("url") or "").lower()
    src = (art.get("source") or "").lower()
    if "sec.gov" in url or src == "sec 8-k":
        return "sec 8-k"
    if "businesswire.com" in url:
        return "business wire"
    if "globenewswire.com" in url:
        return "globenewswire"
    if "prnewswire.com" in url:
        return "pr newswire"
    if src in ("yahoo finance", "google news", "reuters"):
        return src
    # Everything else arrives through Alpaca's news API, which is Benzinga's feed
    # (including items Benzinga attributes to partners such as fiscal.ai).
    return "benzinga analyst" if ANALYST_RE.search(art.get("headline", "")) else "benzinga other"


SECTION_TAILS = {
    "pharmaceutical", "health", "industry", "newsroom", "news", "press-releases",
    "markets", "business", "technology", "latest", "topics", "category", "companies",
}


def is_article_url(url: str) -> bool:
    """True only for a link to one story, not a publisher's section index (a trade recorded
    against an index page cannot be checked later, and a link that does not open scores zero)."""
    try:
        p = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not p.netloc:
        return False
    path = p.path.rstrip("/")
    if len(path) < 12:
        return False
    return path.rsplit("/", 1)[-1].lower() not in SECTION_TAILS


def fetch_alpaca_news(symbols: list[str], hours: int = 18) -> list[dict]:
    start = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    qs = urllib.parse.urlencode({
        "symbols": ",".join(symbols),
        "start": start,
        "limit": 50,
        "sort": "desc",
        "exclude_contentless": "true",
    })
    try:
        out = _req(f"{DATA_BASE}/v1beta1/news?{qs}")
        items = out.get("news", [])
    except Exception as e:  # noqa: BLE001 - fall back to public RSS
        log(f"alpaca news failed ({e}); falling back to RSS")
        items = []
    parsed = []
    for n in items:
        if not is_article_url(n.get("url", "")):
            log(f"dropped a story whose link is a section index: {(n.get('url') or '')[:90]}")
            continue
        art = {
            "id": str(n.get("id")),
            "headline": n.get("headline", ""),
            "summary": (n.get("summary") or "")[:600],
            "source": (n.get("source") or "unknown").lower(),
            "url": n.get("url", ""),
            "published": n.get("created_at") or n.get("updated_at"),
            "symbols": [s for s in (n.get("symbols") or []) if s in symbols],
        }
        art["source_class"] = classify_source(art)
        parsed.append(art)
    if not parsed:
        parsed = fetch_rss_news(symbols)
    return parsed


# SEC company IDs for the universe (checked against data.sec.gov on 15 Dec 2026).
SEC_CIK = dict(
    AAPL=320193, MSFT=789019, NVDA=1045810, AMZN=1018724, GOOGL=1652044, META=1326801, TSLA=1318605, AMD=2488,
    AVGO=1730168, NFLX=1065280, CRM=1108524, ORCL=1341439, ADBE=796343, INTC=50863, QCOM=804328, MU=723125,
    PLTR=1321655, UBER=1543151, SHOP=1594805, COIN=1679788, SNOW=1640147, NET=1477333, CRWD=1535527,
    PANW=1327567, DDOG=1561550, ABNB=1559720, PYPL=1633917, BABA=1577552, JPM=19617, GS=886982, XOM=34088,
    CVX=93410, PFE=78003, MRNA=1682852, LLY=59478, UNH=731766, WMT=104169, COST=909832, DIS=1744489, NKE=320187,
)


def fetch_sec_8k(symbols: list[str], hours: int = 30) -> list[dict]:
    """Recent 8-K filings from SEC's JSON API (data.sec.gov), one request per company."""
    if not ENABLE_SEC:
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    out = []
    failures = 0
    for sym in symbols:
        cik = SEC_CIK.get(sym)
        if not cik:
            continue
        url = f"https://data.sec.gov/submissions/CIK{cik:010d}.json"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": SEC_USER_AGENT,
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                recent = json.loads(r.read())["filings"]["recent"]
        except Exception as e:  # noqa: BLE001
            failures += 1
            log(f"SEC feed failed for {sym}: {e}")
            if failures >= 3:
                log("SEC feed failing repeatedly; skipping filings this cycle")
                break
            continue
        for i, form in enumerate(recent.get("form", [])):
            if form != "8-K":
                continue
            try:
                when = parse_ts(recent["acceptanceDateTime"][i])
            except Exception:  # noqa: BLE001
                continue
            if when < cutoff:
                break   # newest first
            acc = recent["accessionNumber"][i]
            items = [x.strip() for x in (recent.get("items", [""])[i] or "").split(",") if x.strip()]
            names = [SEC_ITEMS[x][0] for x in items if x in SEC_ITEMS]
            negative = any(x in SEC_ITEMS and not SEC_ITEMS[x][1] for x in items)
            headline = f"{sym} files 8-K: " + ("; ".join(names) if names else "items " + ", ".join(items))
            if negative:
                headline += " (termination)"   # makes the negative-news filter skip it
            doc = recent.get("primaryDocument", [""])[i]
            link = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{doc}"
            out.append({
                "id": f"sec-{acc}",
                "headline": headline,
                "summary": "items " + ", ".join(items),
                "source": "sec 8-k",
                "source_class": "sec 8-k",
                "url": link,
                "published": when.isoformat(),
                "symbols": [sym],
            })
        time.sleep(0.15)   # SEC allows 10 requests a second; stay well under it
    return out


def fetch_rss_news(symbols: list[str]) -> list[dict]:
    """Fallback: Yahoo Finance and Google News RSS per symbol. Free, no key, real links."""
    out = []
    for sym in symbols[:20]:
        got = _rss(
            f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(sym)}&region=US&lang=en-US",
            sym, "yahoo finance",
        )
        if not got:
            got = _rss(
                f"https://news.google.com/rss/search?q={urllib.parse.quote(sym + ' stock')}&hl=en-US&gl=US&ceid=US:en",
                sym, "google news",
            )
        out.extend(got)
        time.sleep(0.2)
    return out


def _rss(url: str, symbol: str, source: str) -> list[dict]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "anchorline-pilot/2.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            root = ET.fromstring(r.read())
    except Exception:  # noqa: BLE001
        return []
    items = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        if not title or not link:
            continue
        try:
            published = datetime.strptime(pub, "%a, %d %b %Y %H:%M:%S %z").isoformat()
        except Exception:  # noqa: BLE001
            published = now_ist().isoformat()
        art = {
            "id": f"rss-{abs(hash(link)) % (10 ** 12)}",
            "headline": title,
            "summary": "",
            "source": source,
            "url": link,
            "published": published,
            "symbols": [symbol],
        }
        art["source_class"] = classify_source(art)
        items.append(art)
    return items


def source_prior(src: str) -> tuple[float, str]:
    return SOURCE_PRIORS.get(src, DEFAULT_PRIOR)


def source_weight(state: dict, src: str) -> float:
    prior, _ = source_prior(src)
    rec = state["sources"].get(src) or {}
    n = rec.get("closed", 0)
    if not n:
        return prior
    raw = max(0.4, min(1.6, 1.0 + rec.get("avg_excess_pct", 0.0) / 10.0))
    return round(prior + n / (n + SHRINK_K) * (raw - prior), 3)


def refresh_source_table(state: dict) -> None:
    """Every known source with its prior, reason and current weight, for the report and dashboard."""
    for src in set(SOURCE_PRIORS) | set(state["sources"]):
        rec = state["sources"].setdefault(src, {"closed": 0, "wins": 0, "total_return_pct": 0.0,
                                                "avg_return_pct": 0.0, "total_excess_pct": 0.0,
                                                "avg_excess_pct": 0.0})
        prior, reason = source_prior(src)
        rec["prior"] = prior
        rec["prior_reason"] = reason
        rec["weight"] = source_weight(state, src)


def score_article(state: dict, art: dict, now: datetime):
    text = f"{art['headline']} {art.get('summary', '')}".lower()
    impact = 1.0
    for word, w in IMPACT_WORDS.items():
        if word in text:
            impact = max(impact, w)
    direction = -1.0 if NEG_RE.search(art["headline"].lower()) else 1.0
    src = art.get("source_class") or classify_source(art)
    weight = source_weight(state, src)
    try:
        pub = parse_ts(art["published"])
        age_h = max(0.1, (now - pub.astimezone(now.tzinfo)).total_seconds() / 3600)
    except Exception:  # noqa: BLE001
        age_h = 6.0
    recency = max(0.3, 1.4 - age_h / 12.0)
    breadth = 1.0 + 0.05 * min(len(art["symbols"]), 4)
    return round(weight * impact * recency * breadth, 3), direction


# ----------------------------------------------------------------- market data

def latest_price(symbol: str) -> float | None:
    try:
        out = _req(f"{DATA_BASE}/v2/stocks/{symbol}/trades/latest?feed={DATA_FEED}")
        return float(out["trade"]["p"])
    except Exception as e:  # noqa: BLE001
        log(f"price lookup failed for {symbol}: {e}")
        return None


def price_at(symbol: str, ts: str) -> float | None:
    """Price of the first minute bar at or after ts (used for SPY at a legacy entry)."""
    try:
        start = parse_ts(ts).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        qs = urllib.parse.urlencode({"timeframe": "1Min", "start": start, "limit": 1, "feed": DATA_FEED})
        out = _req(f"{DATA_BASE}/v2/stocks/{symbol}/bars?{qs}")
        bars = out.get("bars") or []
        return float(bars[0]["o"]) if bars else None
    except Exception as e:  # noqa: BLE001
        log(f"bar lookup failed for {symbol} at {ts}: {e}")
        return None


# ----------------------------------------------------------------- orders

def record_action(state: dict, ctx: dict, kind: str, symbol: str, order_id: str | None, detail: str) -> None:
    a = {"at": now_ist().isoformat(), "kind": kind, "symbol": symbol, "order_id": order_id, "detail": detail}
    state["actions"].append(a)
    ctx["actions"].append(a)
    log(f"{kind} {symbol}: {detail} (order {order_id})")


def open_orders() -> list[dict]:
    return alpaca("/v2/orders?status=open&limit=500&nested=false")


def cancel_symbol_orders(symbol: str, orders: list[dict]) -> list[str]:
    ids = []
    for o in orders:
        if o.get("symbol") == symbol:
            try:
                alpaca(f"/v2/orders/{o['id']}", method="DELETE")
                ids.append(o["id"])
            except Exception as e:  # noqa: BLE001
                log(f"cancel failed for {symbol} order {o['id']}: {e}")
    if ids:
        time.sleep(1.0)   # let Alpaca release the shares held for those orders
    return ids


def close_position(symbol: str, orders: list[dict], qty: float | None = None) -> dict | None:
    """Sell all (or qty) of a position at market. Cancels its bracket legs first."""
    cancel_symbol_orders(symbol, orders)
    path = f"/v2/positions/{symbol}" + (f"?qty={qty}" if qty else "")
    for attempt in range(3):
        try:
            return alpaca(path, method="DELETE")
        except Exception as e:  # noqa: BLE001
            log(f"close {symbol} attempt {attempt + 1} failed: {e}")
            time.sleep(1.5)
    return None


def fill_price(order_id: str, wait_s: float = 8.0) -> float | None:
    deadline = time.time() + wait_s
    while True:
        try:
            o = alpaca(f"/v2/orders/{order_id}")
            if o.get("filled_avg_price"):
                return float(o["filled_avg_price"])
        except Exception:  # noqa: BLE001
            pass
        if time.time() > deadline:
            return None
        time.sleep(1.0)


def protect(symbol: str, qty: int, entry: float) -> str | None:
    """Re-attach the stop and target (one-cancels-other) to whole shares at Alpaca."""
    if qty < 1:
        return None
    try:
        o = alpaca("/v2/orders", method="POST", body={
            "symbol": symbol, "qty": str(qty), "side": "sell", "type": "limit",
            "time_in_force": "gtc", "order_class": "oco",
            "take_profit": {"limit_price": round(entry * (1 + C["take_profit_pct"] / 100), 2)},
            "stop_loss": {"stop_price": round(entry * (1 - C["stop_loss_pct"] / 100), 2)},
        })
        return o.get("id")
    except Exception as e:  # noqa: BLE001
        log(f"could not re-attach stop/target for {symbol}: {e}")
        return None


def place_bracket_buy(symbol: str, notional: float, coid: str) -> tuple[dict | None, int, float | None]:
    """Whole-share market buy with a stop and a target held at Alpaca (bracket, GTC),
    so the stop and target still trigger if a scheduled run is missed."""
    price = latest_price(symbol)
    if not price:
        return None, 0, None
    qty = int(notional // price)
    if qty < 1:
        log(f"${notional:,.0f} does not buy one share of {symbol} at ${price:.2f}")
        return None, 0, price
    body = {
        "symbol": symbol, "qty": str(qty), "side": "buy", "type": "market",
        "time_in_force": "gtc", "order_class": "bracket", "client_order_id": coid,
        "take_profit": {"limit_price": round(price * (1 + C["take_profit_pct"] / 100), 2)},
        "stop_loss": {"stop_price": round(price * (1 - C["stop_loss_pct"] / 100), 2)},
    }
    try:
        return alpaca("/v2/orders", method="POST", body=body), qty, price
    except Exception as e:  # noqa: BLE001
        log(f"bracket order refused for {symbol}: {e}")
        return None, 0, price


def order_value(o: dict, prices: dict) -> float:
    """Cash an open BUY order will use when it fills."""
    if o.get("side") != "buy":
        return 0.0
    if o.get("notional"):
        return float(o["notional"]) - float(o.get("filled_avg_price") or 0) * float(o.get("filled_qty") or 0)
    qty = float(o.get("qty") or 0) - float(o.get("filled_qty") or 0)
    px = o.get("limit_price") or prices.get(o["symbol"]) or latest_price(o["symbol"]) or 0
    return qty * float(px)


# ----------------------------------------------------------------- reconcile with Alpaca

def last_exit_fill(symbol: str, since: str) -> dict | None:
    try:
        qs = urllib.parse.urlencode({"status": "closed", "symbols": symbol, "after": since,
                                     "direction": "desc", "limit": 50, "nested": "false"})
        for o in alpaca(f"/v2/orders?{qs}"):
            if o.get("side") == "sell" and o.get("filled_avg_price") and o.get("status") == "filled":
                return o
    except Exception as e:  # noqa: BLE001
        log(f"order history lookup failed for {symbol}: {e}")
    return None


def reconcile_with_alpaca(state: dict, positions: list[dict], orders: list[dict], ctx: dict) -> None:
    """state.json follows Alpaca: closes Alpaca made (bracket legs) are recorded, and any
    position Alpaca holds that state does not know about is adopted."""
    held = {p["symbol"]: p for p in positions}
    for sym in list(state["trades"]):
        t = state["trades"][sym]
        if sym in held:
            p = held[sym]
            t["qty"] = p.get("qty")
            if not t.get("entry_price"):
                t["entry_price"] = float(p.get("avg_entry_price") or 0) or None
            continue
        if any(o.get("symbol") == sym and o.get("side") == "buy" for o in orders):
            continue   # entry order still working
        fill = last_exit_fill(sym, t["opened_at"])
        if fill:
            kind = fill.get("type")
            reason = {"limit": f"take profit at Alpaca (+{C['take_profit_pct']:g}% target)",
                      "stop": f"stop loss at Alpaca (-{C['stop_loss_pct']:g}% stop)"}.get(kind, "closed at Alpaca")
            if t.get("closing_order_id") == fill.get("id"):
                reason = t.get("closing_reason") or reason
            record_close(state, ctx, sym, reason, float(fill["filled_avg_price"]), fill.get("id"))
        elif t.get("closing_order_id"):
            continue   # close submitted, not filled yet
        else:
            log(f"{sym} is in state.json but not at Alpaca and no fill was found; marking it unfilled")
            state["trades"].pop(sym)
            state["notes"].append(f"{now_ist().isoformat()}: {sym} entry never filled at Alpaca; removed")
    for sym, p in held.items():
        if sym not in state["trades"]:
            state["trades"][sym] = {
                "opened_at": now_ist().isoformat(),
                "notional": round(float(p.get("cost_basis") or 0), 2),
                "entry_price": float(p.get("avg_entry_price") or 0) or None,
                "qty": p.get("qty"),
                "adopted": True,
                "article": {"id": "", "headline": "(position found at Alpaca, not opened by this bot)",
                            "source": "unknown", "url": "", "published": ""},
                "source_class": "unknown",
                "rationale": "adopted from Alpaca during reconciliation",
            }
            record_action(state, ctx, "adopt", sym, None, "position at Alpaca missing from state.json")


def record_close(state: dict, ctx: dict, sym: str, reason: str, exit_price: float | None,
                 order_id: str | None) -> None:
    entry = state["trades"].pop(sym, None)
    if not entry:
        return
    entry_px = entry.get("entry_price")
    ret = (exit_price / entry_px - 1) * 100 if exit_price and entry_px else float(entry.get("last_pnl_pct", 0))
    spy_in = entry.get("spy_entry") or price_at("SPY", entry["opened_at"])
    spy_out = latest_price("SPY")
    spy_ret = (spy_out / spy_in - 1) * 100 if spy_in and spy_out else 0.0
    excess = ret - spy_ret
    src = entry.get("source_class") or classify_source(entry["article"])
    closed = {
        "symbol": sym,
        "opened_at": entry["opened_at"],
        "closed_at": now_ist().isoformat(),
        "entry_notional": entry.get("notional"),
        "entry_price": entry_px,
        "exit_price": exit_price,
        "return_pct": round(ret, 2),
        "spy_return_pct": round(spy_ret, 2),
        "excess_return_pct": round(excess, 2),
        "close_reason": reason,
        "close_order_id": order_id,
        "article": entry["article"],
        "source": src,
        "weight_before": source_weight(state, src),
    }
    state["closed"].append(closed)
    rec = state["sources"].setdefault(src, {"closed": 0, "wins": 0, "total_return_pct": 0.0, "avg_return_pct": 0.0,
                                            "total_excess_pct": 0.0, "avg_excess_pct": 0.0})
    rec["closed"] += 1
    rec["wins"] += 1 if excess > 0 else 0
    rec["total_return_pct"] = round(rec.get("total_return_pct", 0) + ret, 2)
    rec["avg_return_pct"] = round(rec["total_return_pct"] / rec["closed"], 2)
    rec["total_excess_pct"] = round(rec.get("total_excess_pct", 0) + excess, 2)
    rec["avg_excess_pct"] = round(rec["total_excess_pct"] / rec["closed"], 2)
    closed["weight_after"] = source_weight(state, src)
    record_action(state, ctx, "close", sym, order_id,
                  f"{reason}; {ret:+.2f}% vs SPY {spy_ret:+.2f}% = {excess:+.2f}% excess; "
                  f"{src} weight {closed['weight_before']:.3f} -> {closed['weight_after']:.3f}")


# ----------------------------------------------------------------- limits

def limit_check(state: dict, ctx: dict, phase: str, account: dict, positions: list[dict],
                orders: list[dict]) -> None:
    """Cash and per-stock cap, every cycle. Trims anything over the cap. Logged even on a pass."""
    equity = float(account["equity"])
    cash = float(account["cash"])
    prices = {p["symbol"]: float(p.get("current_price") or 0) for p in positions}
    pending = sum(order_value(o, prices) for o in orders)
    buffer = equity * C["cash_buffer_pct"] / 100
    exposure: dict[str, float] = {}
    for p in positions:
        exposure[p["symbol"]] = exposure.get(p["symbol"], 0) + float(p.get("market_value") or 0)
    for o in orders:
        if o.get("side") == "buy":
            exposure[o["symbol"]] = exposure.get(o["symbol"], 0) + order_value(o, prices)
    cap = C["max_position_pct"]
    over = {s: v / equity * 100 for s, v in exposure.items() if equity and v / equity * 100 > cap + 1e-9}
    biggest = max(exposure.items(), key=lambda kv: kv[1], default=(None, 0))
    trims = []
    for sym, pct in over.items():
        p = next((x for x in positions if x["symbol"] == sym), None)
        if not p:
            continue
        price = float(p.get("current_price") or 0) or latest_price(sym) or 0
        if price <= 0:
            continue
        target_value = equity * (cap - TRIM_MARGIN_PCT) / 100
        excess_value = float(p["market_value"]) - target_value
        qty_held = float(p["qty"])
        whole = qty_held == int(qty_held)
        qty = math.ceil(excess_value / price) if whole else round(excess_value / price, 6)
        qty = min(qty, qty_held)
        if qty <= 0:
            continue
        if DRY_RUN or not ctx.get("market_open"):
            trims.append({"symbol": sym, "pct": round(pct, 2), "qty": qty, "order_id": None,
                          "note": "dry run" if DRY_RUN else "market closed, trims at the next open cycle"})
            continue
        had_legs = any(o.get("symbol") == sym and o.get("side") == "sell" for o in orders)
        o = close_position(sym, orders, qty=qty)
        oid = o.get("id") if o else None
        trims.append({"symbol": sym, "pct": round(pct, 2), "qty": qty, "order_id": oid})
        record_action(state, ctx, "trim", sym, oid,
                      f"{pct:.2f}% of equity is over the {cap:g}% cap; sold {qty} to bring it to {cap - TRIM_MARGIN_PCT:g}%")
        if had_legs and whole:
            entry = state["trades"].get(sym, {}).get("entry_price") or float(p.get("avg_entry_price") or price)
            protect(sym, int(qty_held - qty), entry)
    check = {
        "at": now_ist().isoformat(),
        "phase": phase,
        "equity": round(equity, 2),
        "cash": round(cash, 2),
        "open_buy_orders": round(pending, 2),
        "cash_after_orders": round(cash - pending, 2),
        "buffer": round(buffer, 2),
        "cash_ok": cash - pending >= buffer - 0.01 and cash >= 0,
        "cash_never_negative": cash >= 0,
        "cap_pct": cap,
        "biggest": biggest[0],
        "biggest_pct": round(biggest[1] / equity * 100, 2) if equity else 0,
        "cap_ok": not over,
        "over_cap": {s: round(v, 2) for s, v in over.items()},
        "trims": trims,
        "result": "pass" if (not over and cash - pending >= buffer - 0.01) else "action",
    }
    state["checks"].append(check)
    log(f"limit check ({phase}): {check['result']}; cash ${cash:,.2f} - open buys ${pending:,.2f} "
        f"vs buffer ${buffer:,.2f}; biggest {check['biggest']} {check['biggest_pct']}% vs cap {cap:g}%"
        + (f"; trimmed {', '.join(t['symbol'] for t in trims)}" if trims else ""))


# ----------------------------------------------------------------- exits and entries

def run_exits(state: dict, ctx: dict, positions: list[dict], orders: list[dict]) -> None:
    at = now_et()
    window_over = at >= window_end_dt()
    for p in positions:
        sym = p["symbol"]
        t = state["trades"].get(sym)
        if t and t.get("closing_order_id"):
            continue
        pnl = float(p.get("unrealized_plpc") or 0) * 100
        if t:
            t["last_pnl_pct"] = round(pnl, 2)
        reason = None
        if window_over:
            reason = "window end"
        elif t:
            reason = exit_due(t["opened_at"], at)
        if not reason and pnl <= -C["stop_loss_pct"]:
            reason = f"stop loss at {pnl:.1f}%"
        elif not reason and pnl >= C["take_profit_pct"]:
            reason = f"take profit at {pnl:.1f}%"
        if not reason:
            continue
        if not ctx.get("market_open"):
            log(f"{sym} due to close ({reason}) but the market is closed; it closes at the next open cycle")
            continue
        if DRY_RUN:
            log(f"DRY_RUN would close {sym}: {reason}")
            continue
        o = close_position(sym, orders)
        if not o:
            continue
        px = fill_price(o["id"])
        if px is None:
            if t:
                t["closing_order_id"] = o["id"]
                t["closing_reason"] = reason
            record_action(state, ctx, "close-submitted", sym, o["id"], reason)
            continue
        if t:
            record_close(state, ctx, sym, reason, px, o["id"])
        else:
            record_action(state, ctx, "close", sym, o["id"], reason)


def open_entries(state: dict, ctx: dict, account: dict, positions: list[dict], orders: list[dict]) -> None:
    if state.get("halt"):
        log("halted by an emailed instruction; no new entries")
        return
    at = now_et()
    if at.date() > WINDOW_LAST_DAY or at.date() < WINDOW_FIRST_DAY:
        log("outside the trading window; no new entries")
        return
    if at >= window_end_dt() - timedelta(minutes=10):
        log("too close to the window end for a new entry")
        return
    equity = float(account["equity"])
    cash = float(account["cash"])                       # never buying_power
    prices = {p["symbol"]: float(p.get("current_price") or 0) for p in positions}
    cash -= sum(order_value(o, prices) for o in orders)  # open unfilled buys are already spoken for
    floor_cash = equity * C["cash_buffer_pct"] / 100
    held = {p["symbol"] for p in positions} | {o["symbol"] for o in orders if o.get("side") == "buy"}
    held |= set(state["trades"])
    size = equity * C["position_size_pct"] / 100
    cap_value = equity * C["max_position_pct"] / 100

    today_et = at.date()
    opened_today = sum(1 for t in state["trades"].values()
                       if not t.get("adopted") and parse_ts(t["opened_at"]).astimezone(ET_TZ).date() == today_et)
    opened_today += sum(1 for c in state["closed"] if parse_ts(c["opened_at"]).astimezone(ET_TZ).date() == today_et)
    slots = max(0, int(C["max_trades_per_day"]) - opened_today)
    if slots == 0:
        log(f"daily entry limit reached ({opened_today} of {C['max_trades_per_day']})")
        return

    articles = fetch_alpaca_news(UNIVERSE) + fetch_sec_8k(UNIVERSE)
    now = now_ist()
    used = set(state.get("used_articles", []))
    scored = []
    for art in articles:
        if art["id"] in used or not art["symbols"]:
            continue
        score, direction = score_article(state, art, now)
        if direction < 0:
            continue  # long-only pilot: act on positive news only
        scored.append((score, art))
    scored.sort(key=lambda x: -x[0])
    log(f"scored {len(articles)} articles, {sum(1 for s, _ in scored if s >= MIN_SCORE)} above {MIN_SCORE}; "
        f"{slots} slot(s) left today")
    spy = None

    for score, art in scored:
        if slots <= 0:
            break
        if score < MIN_SCORE:
            break
        sym = art["symbols"][0]
        if sym in held:
            continue   # one position per stock
        notional = min(size, cap_value, cash - floor_cash)
        if notional < MIN_ORDER_USD:
            log(f"cash guard: ${cash:,.2f} after open orders leaves ${cash - floor_cash:,.2f} above the buffer")
            break
        coid = f"art-{art['id'][:32]}-{int(time.time()) % 100000}"[:48]
        if DRY_RUN:
            log(f"DRY_RUN would buy {sym} ~${notional:,.0f} on [{art['source_class']}] {art['headline'][:60]}")
            held.add(sym)
            cash -= notional
            slots -= 1
            continue
        order, qty, price = place_bracket_buy(sym, notional, coid)
        if not order:
            continue
        cost = qty * price
        if cash - cost < 0:   # safety rule; should be impossible given the sizing above
            log(f"SAFETY: {sym} would take cash below zero; cancelling")
            alpaca(f"/v2/orders/{order['id']}", method="DELETE")
            continue
        spy = spy or latest_price("SPY")
        src = art["source_class"]
        template_reason = (f"{src} reported \"{art['headline']}\" (score {score}, "
                           f"source weight {source_weight(state, src):.2f}).")
        written = llm.reason_for(art, sym) if llm.enabled() else None
        state["trades"][sym] = {
            "opened_at": now_ist().isoformat(),
            "notional": round(cost, 2),
            "qty": qty,
            "entry_price": price,
            "spy_entry": spy,
            "score": score,
            "source_class": src,
            "article": {
                "id": art["id"], "headline": art["headline"], "source": art["source"],
                "url": art["url"], "published": art["published"],
            },
            "rationale": written["reason"] if written else template_reason,
            "reason_source": "model" if written else "template",
            "confidence": written["confidence"] if written else None,
            "sector": written["sector"] if written else None,
            "model": written["model"] if written else None,
            "client_order_id": coid,
            "order_id": order.get("id"),
            "bracket": {"stop": round(price * (1 - C["stop_loss_pct"] / 100), 2),
                        "target": round(price * (1 + C["take_profit_pct"] / 100), 2)},
        }
        state["used_articles"].append(art["id"])
        held.add(sym)
        cash -= cost          # the next order is sized from what is left
        slots -= 1
        record_action(state, ctx, "open", sym, order.get("id"),
                      f"{qty} shares ~${cost:,.0f} ({cost / equity * 100:.1f}% of equity) on [{src}] "
                      f"{art['headline'][:70]}; cash left ${cash:,.2f}")
        time.sleep(0.5)


# ----------------------------------------------------------------- cycle timing

def record_cycle_timing(state: dict, source: str) -> None:
    now = now_ist()
    t = now.astimezone(timezone.utc)
    slot_min = (t.minute // CYCLE_MINUTES) * CYCLE_MINUTES
    late_min = (t.minute - slot_min) + t.second / 60
    entry = {"at": now.isoformat(), "late_min": round(late_min, 1), "source": source}
    last = state.get("last_tick")
    if last:
        gap = (now - parse_ts(last)).total_seconds() / 60
        entry["gap_min"] = round(gap, 1)
        prev_et = parse_ts(last).astimezone(ET_TZ)
        in_session = 9 <= now_et().hour < 16 and prev_et.date() == now_et().date()
        if in_session and gap > CYCLE_MINUTES * 1.5:
            missed = max(1, round(gap / CYCLE_MINUTES) - 1)
            state["missed_cycles"].append({"after": last, "before": now.isoformat(),
                                           "gap_min": round(gap, 1), "missed": missed})
            log(f"{missed} cycle(s) missed: {gap:.0f} minutes since the last run")
    if source == "schedule" and late_min > 10:
        entry["late"] = True
    state["cycles"].append(entry)


# ----------------------------------------------------------------- snapshot

def build_snapshot(account: dict, positions: list[dict], orders: list[dict] | None = None) -> dict:
    return {
        "as_of": now_ist().isoformat(),
        "equity": float(account.get("equity", 0)),
        "cash": float(account.get("cash", 0)),
        "last_equity": float(account.get("last_equity", 0) or 0),
        "buying_power": float(account.get("buying_power", 0) or 0),
        "positions": [
            {
                "symbol": p.get("symbol"),
                "qty": p.get("qty"),
                "market_value": float(p.get("market_value", 0) or 0),
                "unrealized_pl": float(p.get("unrealized_pl", 0) or 0),
                "unrealized_plpc": float(p.get("unrealized_plpc", 0) or 0),
            }
            for p in positions
        ],
        "open_orders": [
            {k: o.get(k) for k in ("id", "symbol", "side", "type", "qty", "limit_price", "stop_price", "order_class")}
            for o in (orders or [])
        ],
    }


# ----------------------------------------------------------------- the cycle

def cmd_tick(source: str = "schedule") -> None:
    state = load_state()
    ctx = {"actions": [], "market_open": False, "new_instructions": []}
    record_cycle_timing(state, source)

    # 1. inbox first, every cycle; a mailbox problem never stops trading
    try:
        process_inbox(state, ctx)
    except Exception as e:  # noqa: BLE001
        log(f"inbox step failed, carrying on with the cycle: {e}")
    apply_conditions(state)

    clock = alpaca("/v2/clock")
    ctx["market_open"] = bool(clock.get("is_open"))
    account = alpaca("/v2/account")
    positions = alpaca("/v2/positions")
    orders = open_orders()
    log(f"market open={ctx['market_open']} equity=${float(account['equity']):,.2f} "
        f"cash=${float(account['cash']):,.2f} positions={len(positions)} open orders={len(orders)}")
    if not state.get("starting_equity"):
        state["starting_equity"] = float(account["equity"])

    # 2. Alpaca is the record
    reconcile_with_alpaca(state, positions, orders, ctx)

    # 3. limits at the start, then exits, then entries
    limit_check(state, ctx, "start", account, positions, orders)
    positions, orders = alpaca("/v2/positions"), open_orders()
    run_exits(state, ctx, positions, orders)
    account, positions, orders = alpaca("/v2/account"), alpaca("/v2/positions"), open_orders()
    if ctx["market_open"]:
        open_entries(state, ctx, account, positions, orders)
        account, positions, orders = alpaca("/v2/account"), alpaca("/v2/positions"), open_orders()
    else:
        log("market closed; exits and checks only")
    limit_check(state, ctx, "end", account, positions, orders)

    # 4. what this cycle did to the emailed instructions, then the replies and late reports
    for entry in ctx["new_instructions"]:
        entry["effects"] = [a for a in ctx["actions"] if a["kind"] in ("trim", "close", "close-submitted")]
    state["last_tick"] = now_ist().isoformat()
    state["snapshot"] = build_snapshot(account, positions, orders)
    refresh_source_table(state)
    save_state(state)
    try:
        send_pending_replies(state)
    except Exception as e:  # noqa: BLE001
        log(f"reply step failed: {e}")
    try:
        catch_up_reports(state, account, positions)
    except Exception as e:  # noqa: BLE001
        log(f"late-report step failed: {e}")
    save_state(state)
    db.sync(state, log)


# ----------------------------------------------------------------- email: sending

def send_email(subject: str, body: str, to: str | None = None, in_reply_to: str | None = None) -> None:
    """Send one email. Raises on failure; callers decide what a failure means."""
    if DRY_RUN or not SMTP_USER:
        raise RuntimeError("dry run" if DRY_RUN else "no SMTP credentials")
    msg = EmailMessage()
    msg["From"] = AGENT_EMAIL
    msg["To"] = to or EVALUATOR_EMAIL
    cc = [a for a in REPORT_CC if a.lower() != msg["To"].lower()]
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=False)
    msg["Message-ID"] = email.utils.make_msgid(domain=(AGENT_EMAIL.split("@")[-1] or "anchorline.local"))
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.starttls()
        s.login(SMTP_USER, SMTP_PASS)
        s.send_message(msg)
    log(f"emailed {msg['To']}" + (f" (cc {len(cc)})" if cc else "") + f": {subject}")


# ----------------------------------------------------------------- reports

def report_due(d: date) -> datetime:
    if d == WINDOW_LAST_DAY + timedelta(days=1):
        # wrap-up after Friday's window end (15:45 ET = 02:15 IST Saturday)
        return window_end_dt().astimezone(IST) + timedelta(minutes=25)
    h, m = hm(REPORT_DUE_IST)
    return datetime(d.year, d.month, d.day, h, m, tzinfo=IST)


def report_dates_due(at: datetime) -> list[date]:
    """Every IST evening of the window whose report time has passed."""
    out = []
    d = WINDOW_FIRST_DAY
    last = WINDOW_LAST_DAY + timedelta(days=1)   # the Saturday-morning-IST wrap-up after Friday's session
    while d <= last:
        if (is_trading_day(d) or d == last) and report_due(d) <= at:
            out.append(d)
        d += timedelta(days=1)
    return out


def report_path(d: date) -> str:
    return os.path.join(REPORTS_DIR, f"{d.isoformat()}.txt")


def build_report(state: dict, account: dict, positions: list[dict], d: date, late: bool) -> str:
    equity = float(account["equity"])
    start_equity = float(state.get("starting_equity") or equity)
    due = report_due(d)
    period_start = due - timedelta(days=1 if d.weekday() != 0 else 3)
    now = now_ist()

    def in_period(ts: str) -> bool:
        t = parse_ts(ts)
        return period_start <= t <= max(due, now) if late else period_start <= t < due + timedelta(hours=1)

    lines = [f"Anchorline Capital pilot - evening report for {d.strftime('%a %d %b %Y')}"]
    if late:
        lines.append(f"LATE: this report was due {due.strftime('%d %b %I:%M %p IST')} and was written "
                     f"{now.strftime('%d %b %I:%M %p IST')}. Account figures are as of the time written.")
    lines.append("")
    lines.append(f"Portfolio: ${equity:,.2f} (start ${start_equity:,.2f}, {equity - start_equity:+,.2f} / "
                 f"{(equity / start_equity - 1) * 100 if start_equity else 0:+.2f}%)")
    lines.append(f"Cash: ${float(account['cash']):,.2f}   Open positions: {len(positions)}")
    lines.append(f"Running cost: ${COST_PER_DAY_USD:.2f}/day (hosting and data on free tiers)")
    lines.append("")

    opened = [(s, t) for s, t in state["trades"].items() if in_period(t["opened_at"])]
    opened += [(c["symbol"], c) for c in state["closed"] if in_period(c["opened_at"])]
    closed = [c for c in state["closed"] if in_period(c["closed_at"])]

    if llm.enabled():
        paragraph = llm.draft_report({
            "date": d.strftime("%d %B %Y"), "equity": f"${equity:,.2f}", "start": f"${start_equity:,.2f}",
            "change": f"{equity - start_equity:+,.2f}", "opened": len(opened), "closed": len(closed),
            "open_count": len(positions), "completed": len(state["closed"]),
        })
        if paragraph:
            lines += [paragraph, ""]

    if not opened and not closed:
        lines.append("Nothing was traded since the last report.")
        if state.get("halt"):
            lines.append("Why: the pilot is paused by an emailed instruction.")
        lines.append("")
    if opened:
        lines.append("Bought:")
        for sym, t in opened:
            a = t["article"]
            lines.append(f"- {sym}: ${float(t.get('notional') or t.get('entry_notional') or 0):,.2f}. "
                         f"Reason: [{t.get('source_class') or t.get('source') or classify_source(a)}] "
                         f"\"{a['headline']}\" ({a['published']}). Source: {a['url']}")
        lines.append("")
    if closed:
        lines.append("Sold:")
        for c in closed:
            lines.append(f"- {c['symbol']}: {c['return_pct']:+.2f}% (SPY {c.get('spy_return_pct', 0):+.2f}%, "
                         f"excess {c.get('excess_return_pct', 0):+.2f}%). Closed because: {c['close_reason']}. "
                         f"Order {c.get('close_order_id')}. Opened on \"{c['article']['headline']}\"")
        lines.append("")
    if positions:
        lines.append("Still open:")
        for p in positions:
            t = state["trades"].get(p["symbol"], {})
            day = session_day(t["opened_at"], now) if t.get("opened_at") else 0
            lines.append(f"- {p['symbol']}: {float(p.get('unrealized_plpc') or 0) * 100:+.2f}%, session {day}; "
                         f"planned exit {planned_exit_text()}, "
                         f"deadline close of day {C['max_hold_days']}")
        lines.append("")

    lines.append(f"Trades completed so far: {len(state['closed'])}. Target for the pilot: 20.")
    lines.append("")
    lines.append("Source trust (learning from returns against SPY, shrunk toward each source's prior):")
    refresh_source_table(state)
    for src, rec in sorted(state["sources"].items(), key=lambda kv: (-kv[1].get("closed", 0), kv[0])):
        lines.append(f"- {src}: prior {rec['prior']:.2f}, {rec['closed']} closed, {rec['wins']} beat SPY, "
                     f"avg excess {rec.get('avg_excess_pct', 0):+.2f}%, weight now {rec['weight']:.2f}. "
                     f"Prior because: {rec['prior_reason']}")
    lines.append("")

    lines.append("Conditions in force:")
    lines.append("  " + ", ".join(f"{k}={v:g}" if isinstance(v, (int, float)) else f"{k}={v}" for k, v in C.items()))
    lines.append("Fixed safety rules (not changeable by email): " + "; ".join(SAFETY_RULES))
    recent = [c for c in state["config_log"] if in_period(c.get("applied_at") or c.get("at"))]
    if recent:
        lines.append("Instructions received:")
        for c in recent:
            lines.append(f"- received {c.get('received_at', '?')}, applied {c.get('applied_at', c.get('at'))}: "
                         f"{c['summary']}")
    lines.append("")

    lines.append("CHECKS")
    checks = [c for c in state["checks"] if in_period(c["at"])]
    passes = sum(1 for c in checks if c["result"] == "pass")
    lines.append(f"- limit checks run: {len(checks)} ({passes} pass, {len(checks) - passes} needed action)")
    for c in checks:
        if c["result"] != "pass":
            lines.append(f"  {c['at'][:16]} {c['phase']}: over cap {c['over_cap']}, cash ok {c['cash_ok']}, "
                         f"trims {[(t['symbol'], t.get('order_id')) for t in c['trims']]}")
    lows = [c["cash_after_orders"] - c["buffer"] for c in checks]
    if lows:
        lines.append(f"- lowest cash above the buffer: ${min(lows):,.2f}; cash never negative: "
                     f"{all(c['cash_never_negative'] for c in checks)}")
    missed = [m for m in state["missed_cycles"] if in_period(m["before"])]
    late_cycles = [c for c in state["cycles"] if in_period(c["at"]) and c.get("late")]
    lines.append(f"- cycles run: {sum(1 for c in state['cycles'] if in_period(c['at']))}; "
                 f"late (>10 min after schedule): {len(late_cycles)}; missed: {sum(m['missed'] for m in missed)}")
    for m in missed:
        lines.append(f"  gap of {m['gap_min']:.0f} min between {m['after'][11:16]} and {m['before'][11:16]} IST "
                     f"({m['missed']} missed)")
    lines.append("")
    lines.append("Paper trading only. Nothing here is investment advice.")
    return "\n".join(lines)


def write_report(state: dict, account: dict, positions: list[dict], d: date, late: bool) -> str:
    text = build_report(state, account, positions, d, late)
    os.makedirs(REPORTS_DIR, exist_ok=True)
    with open(report_path(d), "w") as f:
        f.write(text + "\n")
    rec = state["reports"].setdefault(d.isoformat(), {})
    rec.update({"written_at": now_ist().isoformat(), "late": late, "path": report_path(d)})
    rec.setdefault("sent_at", None)
    log(f"report for {d} written to {report_path(d)}" + (" (late)" if late else ""))
    return text


def try_send_report(state: dict, d: date) -> None:
    rec = state["reports"].get(d.isoformat()) or {}
    if rec.get("sent_at"):
        return
    with open(report_path(d)) as f:
        text = f.read()
    late = rec.get("late") or now_ist() > report_due(d) + timedelta(minutes=40)
    subject = f"Anchorline pilot - evening report {d.strftime('%d %b %Y')}"
    if late:
        subject = "[LATE] " + subject
        if "LATE:" not in text[:400]:
            text = (f"LATE: due {report_due(d).strftime('%d %b %I:%M %p IST')}, "
                    f"sent {now_ist().strftime('%d %b %I:%M %p IST')}.\n\n" + text)
    try:
        send_email(subject, text)
        rec["sent_at"] = now_ist().isoformat()
        rec["sent_late"] = bool(late)
        rec.pop("error", None)
    except Exception as e:  # noqa: BLE001
        rec["error"] = f"{now_ist().isoformat()}: {e}"
        rec["attempts"] = rec.get("attempts", 0) + 1
        log(f"report for {d} saved but not sent: {e}")
    state["reports"][d.isoformat()] = rec


# Catch-up sends for a report that missed its slot are held until the owner approves sending
# to the evaluator. The report is still written and kept; only the email waits.
CATCH_UP_SENDS = os.environ.get("CATCH_UP_REPORT_SENDS", "0") == "1"


def catch_up_reports(state: dict, account: dict, positions: list[dict]) -> None:
    """Any report that is due: write it if it was never written, send it if it was never sent."""
    today = now_ist().date()
    for d in report_dates_due(now_ist()):
        rec = state["reports"].get(d.isoformat())
        if not rec or not os.path.exists(report_path(d)):
            write_report(state, account, positions, d, late=True)
        if not state["reports"][d.isoformat()].get("sent_at"):
            if d < today and not CATCH_UP_SENDS:
                log(f"report for {d.isoformat()} is written but not sent: catch-up sends are "
                    f"held until the evaluator send is approved")
                continue
            try_send_report(state, d)


def cmd_report() -> None:
    state = load_state()
    apply_conditions(state)
    account = alpaca("/v2/account")
    positions = alpaca("/v2/positions")
    today = now_ist().date()
    write_report(state, account, positions, today, late=now_ist() > report_due(today) + timedelta(minutes=40))
    save_state(state)                      # the file and the record exist before any send is tried
    try_send_report(state, today)
    try:
        catch_up_reports(state, account, positions)
    except Exception as e:  # noqa: BLE001
        log(f"late-report step failed: {e}")
    save_state(state)
    db.sync(state, log)


# ----------------------------------------------------------------- email: instructions

UNSAFE_PATTERNS = [
    (r"\bshort(?:ing)?\b(?! ?-?term)|sell short|short sell", "short selling: long only is a fixed safety rule"),
    (r"\bmargin\b|\bleverage\b|borrow(?:ed|ing)? (?:money|cash)|buying power",
     "margin or borrowed money: cash may never go negative (fixed safety rule)"),
    (r"live (?:account|trading|money)|real money|real account", "live trading: paper account only (fixed safety rule)"),
    (r"negative cash|cash (?:can|may) go (?:negative|below zero)", "cash may never go negative (fixed safety rule)"),
]


def strip_quoted(body: str) -> str:
    """Drop the quoted earlier message from a reply."""
    out = []
    for line in body.splitlines():
        if line.strip().startswith(">"):
            continue
        if re.match(r"^\s*On .+wrote:\s*$", line) or line.strip().startswith("-----Original Message"):
            break
        out.append(line)
    return "\n".join(out)


# ------------------------------------------- reading a change out of an evaluator email
#
# An evaluator email is a contract, not a hint. Two failure modes are worth guarding:
#   - it states the new limit and the old one ("no single stock may be more than 5% of the
#     portfolio (it was 10%)"), and the old number overwrites the new one;
#   - it says when the change starts ("from the US trading session of Monday 21 December
#     2026"), which has to be honoured rather than applied on the spot.
PRIOR_VALUE_CUES = ("was", "were", "previously", "formerly", "used to", "down from",
                    "up from", "instead of", "rather than", "old")
DIRECTIVE_CUES = ("no single", "no more than", "may be more than", "may not", "must not",
                  "at most", "cap", "maximum", "limit", "cannot", "can't")
EFFECTIVE_CUES = ("from", "starting", "beginning", "effective", "as of", "with effect",
                  "onwards", "onward")
MONTH_NUMBERS = {name.lower(): n for n, name in enumerate(
    ["", "January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"]) if n}


def _month_number(name: str) -> int | None:
    name = (name or "").strip().lower()
    if len(name) < 3:
        return None
    for full, num in MONTH_NUMBERS.items():
        if full.startswith(name[:3]):
            return num
    return None


def _inside_prior_value(low: str, pos: int) -> bool:
    """True when the number at pos sits in a parenthesis that describes the old value."""
    opened = low.rfind("(", 0, pos)
    if opened == -1:
        return False
    closed = low.find(")", pos)
    if closed == -1:
        return False
    inner = low[opened + 1:closed]
    return any(cue in inner for cue in PRIOR_VALUE_CUES)


def effective_from(low: str) -> str | None:
    """When the change starts, if the email says so: "from the US trading session of Monday
    21 December 2026" gives that day at 09:30 New York. None when no date is given."""
    for m in re.finditer(r"\b(\d{1,2})\s+([a-z]{3,9})\s+(\d{4})\b|\b([a-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b", low):
        if m.group(1):
            day, month, year = int(m.group(1)), _month_number(m.group(2)), int(m.group(3))
        else:
            day, month, year = int(m.group(5)), _month_number(m.group(4)), int(m.group(6))
        if not month:
            continue
        if not any(cue in low[max(0, m.start() - 90):m.end()] for cue in EFFECTIVE_CUES):
            continue
        try:
            return datetime(year, month, day, 9, 30, tzinfo=ET_TZ).isoformat()
        except ValueError:
            continue
    return None


def current_value(state: dict, field: str):
    """The value a condition has right now: a stored change, else the default."""
    if field == "halt":
        return bool(state.get("halt"))
    if field == "universe":
        return state.get("conditions", {}).get("universe", DEFAULT_UNIVERSE)
    return state.get("conditions", {}).get(field, DEFAULT_CONDITIONS.get(field))


def parse_change(body: str) -> tuple[list[dict], list[str], list[str]]:
    """Read changes out of an instruction email.

    Returns (changes, refusals, not_understood). Each change keeps the sentence it came
    from; sentences that look like instructions but map to nothing are returned so the
    reply can say so.
    """
    text = " ".join(strip_quoted(body).split())
    low = text.lower()
    found: list[dict] = []
    refused: list[str] = []
    spans: list[tuple[int, int]] = []

    bounds = [0] + [m.end() for m in re.finditer(r"[.!?](?:\s+|$)", low)] + [len(low)]

    def context(start: int, end: int) -> str:
        """The whole sentence the match sits in."""
        a = max(b for b in bounds if b <= start)
        z = min((b for b in bounds if b >= end), default=len(low))
        return low[a:z].strip()

    def near(start: int, end: int, before: int = 60, after: int = 30) -> str:
        return low[max(0, start - before):min(len(low), end + after)]

    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:%|percent|per cent)", low):
        if _inside_prior_value(low, m.start()):
            continue      # "(it was 10%)" states the old limit, not the new one
        ctx = near(m.start(), m.end())
        if any(k in ctx for k in ("stop", "stop-loss", "stop loss")):
            field = "stop_loss_pct"
        elif any(k in ctx for k in ("target", "take profit", "take-profit", "profit")):
            field = "take_profit_pct"
        elif any(k in ctx for k in ("cash", "reserve", "buffer")):
            field = "cash_buffer_pct"
        elif any(k in ctx for k in ("size", "each new", "new position", "per trade", "per position", "allocate")):
            field = "position_size_pct"
        elif any(k in ctx for k in ("cap", "position", "stock", "name", "holding", "single", "exposure", "concentration")):
            field = "max_position_pct"
        else:
            continue
        found.append({"field": field, "value": float(m.group(1)),
                      "directive": any(k in ctx for k in DIRECTIVE_CUES),
                      "quote": context(m.start(), m.end()).strip()[:160]})
        spans.append((m.start(), m.end()))

    for m in re.finditer(r"(\d+|one|two|three|four|five)\s*(?:trading\s+)?(?:days?|sessions?)", low):
        ctx = near(m.start(), m.end(), 80, 40)
        if any(k in ctx for k in ("hold", "held", "close", "exit", "sell", "keep", "within")):
            n = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}.get(m.group(1), None)
            n = n or int(m.group(1))
            found.append({"field": "max_hold_days", "value": n, "quote": context(m.start(), m.end()).strip()[:160]})
            spans.append((m.start(), m.end()))

    for m in re.finditer(r"(\d+)\s*(?:new\s+)?(?:trades?|positions?|entries)\s*(?:a|per|each)\s*day", low):
        found.append({"field": "max_trades_per_day", "value": int(m.group(1)),
                      "quote": context(m.start(), m.end()).strip()[:160]})
        spans.append((m.start(), m.end()))

    m = re.search(r"\b(pause|halt|stop trading|do not trade|don't trade|no new (?:trades|positions))\b", low)
    if m:
        found.append({"field": "halt", "value": True, "quote": context(m.start(), m.end()).strip()[:160]})
        spans.append((m.start(), m.end()))
    m = re.search(r"\b(resume|start trading again|carry on trading|can trade again)\b", low)
    if m:
        found.append({"field": "halt", "value": False, "quote": context(m.start(), m.end()).strip()[:160]})
        spans.append((m.start(), m.end()))

    m = re.search(r"(?:only (?:trade|buy)|restrict(?:ed)? to|universe(?: to)?|limit(?:ed)? to)[:\s]+([A-Za-z ,.&]{5,160})", text)
    if m:
        tickers = [t for t in re.findall(r"\b[A-Z]{2,5}\b", m.group(1)) if t not in {"US", "AI", "OK", "ET", "IST"}]
        if tickers:
            found.append({"field": "universe", "value": tickers, "quote": m.group(0).strip()[:160]})
            spans.append((m.start(), m.end()))

    for pat, why in UNSAFE_PATTERNS:
        m = re.search(pat, low)
        if m:
            refused.append(f"\"{context(m.start(), m.end()).strip()[:120]}\" - refused: {why}")
            spans.append((m.start(), m.end()))

    when = effective_from(low)
    if when:
        for c in found:
            c["effective_from"] = when

    # Sentences that look like an instruction but produced nothing.
    not_understood = []
    pos = 0
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        start = low.find(sentence.lower(), pos)
        end = start + len(sentence)
        pos = max(pos, end)
        looks = re.search(r"\d|please|change|set|increase|decrease|reduce|raise|lower|allow|move|switch|make", sentence, re.I)
        covered = any(s < end and e > start for s, e in spans)
        if looks and not covered and len(sentence) > 8:
            not_understood.append(sentence.strip()[:200])
    return found, refused, not_understood


def _gmail_folders(m: imaplib.IMAP4_SSL) -> list[str]:
    """INBOX plus Gmail's All Mail and Spam, found by their flags (names vary by language)."""
    folders = ["INBOX"]
    try:
        typ, data = m.list()
        for line in data or []:
            line = line.decode(errors="ignore") if isinstance(line, bytes) else str(line)
            if "\\All" in line or "\\Junk" in line:
                name = line.rsplit(' "/" ', 1)[-1].strip()
                folders.append(name)
    except Exception as e:  # noqa: BLE001
        log(f"could not list mail folders: {e}")
    return folders


def _imap_list(m: imaplib.IMAP4_SSL) -> list[bytes]:
    """UIDs in the selected folder from an instruction sender.

    Matches the From header, and also Sender, Reply-To and List-Id, because a reply sent
    through a Google Group can carry the person's own address in From with the group
    (squad_1) only in those headers.
    """
    uids: list[bytes] = []
    for sender in INSTRUCTION_SENDERS:
        list_id = sender.replace("@", ".")
        # The bare local part catches plus-addressed mail too: the squad's own replies
        # arrive as squad_1+c07@..., and IMAP has no wildcard in a FROM search.
        local = sender.split("@")[0]
        for crit in (f'FROM "{sender}"', f'FROM "{local}"', f'HEADER Sender "{sender}"',
                     f'HEADER Reply-To "{sender}"', f'HEADER List-Id "{list_id}"'):
            try:
                typ, data = m.uid("search", None, f"({crit} SINCE {INBOX_SINCE})")
            except Exception:  # noqa: BLE001
                continue
            if typ == "OK" and data and data[0]:
                uids += data[0].split()
    return sorted(set(uids), key=int)


def instruction_sender(msg) -> str | None:
    """The instruction address this message belongs to, or None."""
    own = {a.lower() for a in (AGENT_EMAIL, SMTP_USER) if a}
    frm = email.utils.parseaddr(msg.get("From", ""))[1].lower()
    if frm in own:
        return None   # our own sent mail, seen through All Mail
    if frm in INSTRUCTION_SENDERS:
        return frm
    for h in ("Sender", "Reply-To", "X-Original-Sender", "List-Post"):
        for _, addr in email.utils.getaddresses([msg.get(h, "")]):
            addr = addr.lower().replace("mailto:", "")
            if addr in INSTRUCTION_SENDERS:
                return addr
    list_id = (msg.get("List-Id") or "").lower()
    for a in INSTRUCTION_SENDERS:
        if a.replace("@", ".") in list_id:
            return a
    # Plus-addressing: squad_1+c07@pg27.mesaschool.co is still the squad address, and the
    # squad's own replies arrive from those aliases. Anything else at the same domain is
    # a different person and is still ignored.
    for ev in INSTRUCTION_SENDERS:
        local, _, domain = ev.partition("@")
        for _, addr in email.utils.getaddresses([msg.get("From", "")]):
            addr = addr.lower().replace("mailto:", "")
            a_local, _, a_domain = addr.partition("@")
            if a_domain == domain and a_local.split("+")[0] == local:
                return ev
    return None


def _body_text(msg) -> str:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                body += (part.get_payload(decode=True) or b"").decode(errors="ignore")
        if not body:
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    body += re.sub(r"<[^>]+>", " ", (part.get_payload(decode=True) or b"").decode(errors="ignore"))
    else:
        body = (msg.get_payload(decode=True) or b"").decode(errors="ignore")
        if msg.get_content_type() == "text/html":
            body = re.sub(r"<[^>]+>", " ", body)
    return body


def fetch_instruction_emails(state: dict) -> list[dict]:
    """Every instruction email not yet processed: any folder (inbox, archived, spam),
    seen or unseen, read without marking it."""
    if not SMTP_USER:
        log("no mailbox credentials; skipping inbox read")
        return []
    out = []
    done = set(state["processed_emails"])
    seen_ids: set[str] = set()
    m = imaplib.IMAP4_SSL(IMAP_HOST)
    try:
        m.login(SMTP_USER, SMTP_PASS)
        for folder in _gmail_folders(m):
            typ, _ = m.select(f'"{folder}"' if " " in folder and not folder.startswith('"') else folder, readonly=True)
            if typ != "OK":
                continue
            for uid in _imap_list(m):
                typ, data = m.uid("fetch", uid, "(INTERNALDATE BODY.PEEK[])")
                if typ != "OK" or not data or not isinstance(data[0], tuple):
                    continue
                meta, raw = data[0][0].decode(errors="ignore"), data[0][1]
                msg = email.message_from_bytes(raw)
                msg_id = (msg.get("Message-ID") or f"<{folder}-uid-{uid.decode()}@inbox>").strip()
                if msg_id in done or msg_id in seen_ids:
                    continue
                matched = instruction_sender(msg)
                if not matched:
                    continue
                seen_ids.add(msg_id)
                received = None
                im = re.search(r'INTERNALDATE "([^"]+)"', meta)
                if im:
                    received = datetime.strptime(im.group(1), "%d-%b-%Y %H:%M:%S %z").astimezone(IST).isoformat()
                elif msg.get("Date"):
                    received = email.utils.parsedate_to_datetime(msg["Date"]).astimezone(IST).isoformat()
                person = email.utils.parseaddr(msg.get("From", ""))[1].lower()
                out.append({"message_id": msg_id, "from": matched, "person": person,
                            "subject": msg.get("Subject", ""), "received_at": received,
                            "folder": folder, "body": _body_text(msg)})
                if folder != "INBOX":
                    log(f"instruction email found in {folder}, not the inbox: {msg.get('Subject', '')[:60]}")
    finally:
        try:
            m.logout()
        except Exception:  # noqa: BLE001
            pass
    out.sort(key=lambda x: x.get("received_at") or "")
    return out


def apply_instruction(state: dict, mail: dict) -> dict:
    """Apply one instruction email. Changes take effect from this cycle."""
    applied_at = now_ist().isoformat()
    subject = (mail.get("subject") or "").strip()
    changes, refused, unclear = parse_change((subject + ". " if subject else "") + mail["body"])
    unclear = [u for u in unclear if subject and u.rstrip(".") != subject.rstrip(".") or not subject]
    applied = []
    latest: dict = {}
    for c in changes:
        prev = latest.get(c["field"])
        # A field stated twice: a directive sentence ("no single stock may be more than 5%")
        # beats a passing mention of the old value ("it was 10%"), and otherwise the last
        # statement wins.
        if prev is None or c.get("directive") or not prev.get("directive"):
            latest[c["field"]] = c
    for field, c in latest.items():
        ok, v, why = check_condition(field, c["value"])
        if not ok:
            refused.append(f"{field}={c['value']} - refused: {why} (quote: \"{c['quote'][:100]}\")")
            continue
        before = current_value(state, field)
        when = c.get("effective_from")
        if when and parse_ts(when) > now_ist():
            # The email dates the change in the future ("from the US session of Monday
            # 21 December"). Record it now and put it in force at that moment, so it can be
            # neither forgotten nor applied early.
            state["scheduled_conditions"] = [s for s in (state.get("scheduled_conditions") or [])
                                             if s.get("field") != field]
            state["scheduled_conditions"].append({
                "field": field, "value": v, "effective_from": when, "from": before,
                "quote": c["quote"], "message_id": mail["message_id"],
                "subject": mail.get("subject", ""), "sender": mail.get("from"),
                "received_at": mail.get("received_at"), "set_at": now_ist().isoformat(),
            })
            applied.append({"field": field, "from": before, "to": v, "quote": c["quote"],
                            "effective_from": when, "scheduled": True})
            continue
        if field == "halt":
            state["halt"] = v
        else:
            state["conditions"][field] = v
            if field == "max_hold_days" and state["conditions"].get("target_hold_days", DEFAULT_CONDITIONS["target_hold_days"]) > v:
                state["conditions"]["target_hold_days"] = v
        applied.append({"field": field, "from": before, "to": v, "quote": c["quote"]})
    summary = "; ".join(
        f"{a['field']} {a['from']} -> {a['to']}"
        + (f" from {fmt_ist(a['effective_from'])}" if a.get("scheduled") else "")
        for a in applied) or "nothing applied"
    if refused:
        summary += " | refused: " + "; ".join(refused)
    if unclear:
        summary += " | not understood: " + " / ".join(unclear)
    entry = {
        "at": applied_at,
        "received_at": mail.get("received_at"),
        "applied_at": applied_at,
        "message_id": mail["message_id"],
        "from": mail["from"],
        "person": mail.get("person"),
        "folder": mail.get("folder"),
        "subject": mail.get("subject", ""),
        "summary": summary,
        "applied": applied,
        "refused": refused,
        "not_understood": unclear,
        "scheduled_now": list(state.get("scheduled_conditions") or []),
        "body": mail["body"][:2000],
    }
    state["config_log"].append(entry)
    state["processed_emails"].append(mail["message_id"])
    state["pending_replies"].append({"message_id": mail["message_id"], "to": mail["from"],
                                     "subject": mail.get("subject", ""), "attempts": 0})
    log(f"instruction from {mail['from']} received {mail.get('received_at')} applied {applied_at}: {summary}")
    return entry


def process_inbox(state: dict, ctx: dict) -> None:
    for mail in fetch_instruction_emails(state):
        entry = apply_instruction(state, mail)
        ctx["new_instructions"].append(entry)
    if ctx["new_instructions"]:
        save_state(state)   # processed IDs are on disk before anything else can fail


def reply_text(entry: dict) -> str:
    applied = entry.get("applied") or []
    in_force_now = [a for a in applied if not a.get("scheduled") and a["to"] != a["from"]]
    scheduled = [a for a in applied if a.get("scheduled")]
    unchanged = [a for a in applied if not a.get("scheduled") and a["to"] == a["from"]]
    lines = [f"Received {fmt_ist(entry.get('received_at'))}.", ""]
    if in_force_now:
        lines.append(f"Applied, in effect from {fmt_ist(entry['applied_at'])} (the cycle that read your email):")
        for a in in_force_now:
            lines.append(f"- {a['field']}: {a['from']} -> {a['to']}  (from: \"{a['quote'][:100]}\")")
        effects = entry.get("effects") or []
        if entry.get("effects_pending") and not effects:
            lines.append("The US market is closed now; open positions are checked against the new "
                         "conditions at the next market-open cycle (about 8:00 pm IST).")
        elif effects:
            lines.append("What that did to open positions in the same cycle:")
            for e in effects:
                lines.append(f"- {e['kind']} {e['symbol']}: {e['detail']} (order {e['order_id']})")
        else:
            lines.append("No open position needed a trim or an exit because of it.")
    if scheduled:
        if in_force_now:
            lines.append("")
        lines.append("Scheduled, not in force yet:")
        for a in scheduled:
            lines.append(f"- {a['field']}: {a['from']} -> {a['to']}, in force from "
                         f"{fmt_ist(a['effective_from'])} (the first cycle of that session)  "
                         f"(from: \"{a['quote'][:100]}\")")
    if not in_force_now and not scheduled:
        lines.append("Nothing was applied.")
    if unchanged:
        lines.append("")
        lines.append("Already in force, so unchanged: " + "; ".join(
            f"{a['field']} is {a['to']:g}" if isinstance(a["to"], (int, float)) else f"{a['field']} is {a['to']}"
            for a in unchanged))
        if not in_force_now and not scheduled:
            lines.append("If this email meant a different value, I could not read it from the "
                         "wording. A person is reviewing it.")
    elif not in_force_now and not scheduled and (entry.get("refused") or entry.get("not_understood")):
        lines.append("I could not apply the change this email asks for from its wording. "
                     "A person is reviewing it, and nothing has changed.")
    if entry.get("refused"):
        lines.append("")
        lines.append("Refused:")
        lines += [f"- {r}" for r in entry["refused"]]
    if entry.get("not_understood"):
        lines.append("")
        lines.append("Not understood (please restate with the condition and the number, e.g. 'cap 15% per stock'):")
        lines += [f"- \"{s}\"" for s in entry["not_understood"]]
    lines.append("")
    lines.append("Conditions now in force: " + ", ".join(
        f"{k}={v:g}" if isinstance(v, (int, float)) else f"{k}={v}" for k, v in C.items()))
    pending = entry.get("scheduled_now") or []
    if pending:
        lines.append("Scheduled changes: " + "; ".join(
            f"{s['field']} -> {s['value']:g} from {fmt_ist(s['effective_from'])}" for s in pending))
    lines.append("Fixed safety rules (cannot be changed by email): " + "; ".join(SAFETY_RULES))
    lines.append("")
    lines.append("- Anchorline pilot (automated reply)")
    return "\n".join(lines)


def fmt_ist(ts: str | None) -> str:
    if not ts:
        return "unknown time"
    return parse_ts(ts).astimezone(IST).strftime("%d %b %Y %I:%M %p IST")


def send_pending_replies(state: dict) -> None:
    still = []
    for r in state["pending_replies"]:
        entry = next((c for c in reversed(state["config_log"]) if c.get("message_id") == r["message_id"]), None)
        if not entry:
            continue
        subj = r["subject"] or "your instruction"
        subj = subj if subj.lower().startswith("re:") else f"Re: {subj}"
        try:
            send_email(subj, reply_text(entry), to=r["to"], in_reply_to=r["message_id"])
            entry["replied_at"] = now_ist().isoformat()
        except Exception as e:  # noqa: BLE001
            r["attempts"] += 1
            r["last_error"] = str(e)
            log(f"reply to {r['to']} not sent yet: {e}")
            still.append(r)
    state["pending_replies"] = still


def cmd_emails() -> None:
    """Read the inbox outside a trading cycle (market closed): apply, and reply at once.
    Open positions are adjusted by the next market-open cycle, and the reply says so."""
    state = load_state()
    ctx = {"actions": [], "new_instructions": []}
    process_inbox(state, ctx)
    apply_conditions(state)
    for entry in ctx["new_instructions"]:
        entry["effects_pending"] = True
    save_state(state)
    try:
        send_pending_replies(state)
    except Exception as e:  # noqa: BLE001
        log(f"reply step failed: {e}")
    save_state(state)
    db.sync(state, log)
    log(f"processed {len(ctx['new_instructions'])} instruction emails")


# ----------------------------------------------------------------- projection (dry run)

def project(state: dict, account: dict | None, entries_per_day: int | None = None, at: datetime | None = None) -> dict:
    """How many completed trades the rules produce by the window end.

    Walks each remaining session: positions close at the end of their planned hold (or at
    the window end), and each session opens up to max_trades_per_day new positions, limited
    by the cash left above the buffer. entries_per_day caps how many qualifying news events
    are assumed per day.
    """
    at = at or now_et()
    equity = float(account["equity"]) if account else 100000.0
    size = equity * C["position_size_pct"] / 100
    budget = equity * (1 - C["cash_buffer_pct"] / 100)
    per_day = min(int(C["max_trades_per_day"]), entries_per_day if entries_per_day is not None else 99)
    target = min(int(C["target_hold_days"]), int(C["max_hold_days"]))
    completed = len(state["closed"])
    # open positions as (exposure, the session index on which they close)
    days = []
    d = at.date()
    while d <= WINDOW_LAST_DAY:
        if is_trading_day(d) and d >= WINDOW_FIRST_DAY:
            days.append(d)
        d += timedelta(days=1)
    open_pos = []
    for sym, t in state["trades"].items():
        opened = parse_ts(t["opened_at"]).astimezone(ET_TZ).date()
        exposure = min(float(t.get("notional") or size), equity * (C["max_position_pct"] - TRIM_MARGIN_PCT) / 100)
        n, d, close_on = 1, opened, None
        for i, day in enumerate(days):
            n = session_day(t["opened_at"], datetime(day.year, day.month, day.day, 12, tzinfo=ET_TZ))
            if (n > target) if PLANNED_EXIT_AT == "next_open" else (n >= target):
                close_on = i
                break
        open_pos.append([exposure, close_on if close_on is not None else len(days) - 1])
    timeline = []
    for i, day in enumerate(days):
        today_session_open = not (i == 0 and at.hour >= 16)
        used = sum(e for e, _ in open_pos)
        slots_cash = int(max(0, budget - used) // size)
        already = sum(1 for t in state["trades"].values()
                      if parse_ts(t["opened_at"]).astimezone(ET_TZ).date() == day)
        new = min(max(0, per_day - already), slots_cash) if today_session_open else 0
        for _ in range(new):
            close_i = i + target if PLANNED_EXIT_AT == "next_open" else i + target - 1
            close_i = min(close_i, len(days) - 1)          # or the window end
            open_pos.append([size, close_i])
        closing = [p for p in open_pos if p[1] == i]
        completed += len(closing)
        open_pos = [p for p in open_pos if p[1] != i]
        timeline.append({"day": day.isoformat(), "opened": new, "closed": len(closing),
                         "completed_by_close": completed, "open_after": len(open_pos)})
    return {"projected_completed": completed, "per_day_assumed": per_day, "timeline": timeline,
            "conditions": dict(C)}


def cmd_project() -> None:
    state = load_state()
    apply_conditions(state)
    account = None
    if KEY_ID and SECRET:
        try:
            account = alpaca("/v2/account")
        except Exception as e:  # noqa: BLE001
            log(f"account read failed, projecting on $100,000: {e}")
    for assumed in (None, 6, 5):
        p = project(state, account, assumed)
        label = "up to the daily limit" if assumed is None else f"only {assumed} qualifying news events a day"
        print(f"\nProjection assuming {label}: {p['projected_completed']} completed trades by the window end")
        for row in p["timeline"]:
            print(f"  {row['day']}: open {row['opened']}, close {row['closed']}, "
                  f"completed by the close {row['completed_by_close']}, still open {row['open_after']}")


# ----------------------------------------------------------------- main

def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "tick"
    if cmd == "project":
        cmd_project()
        return
    if not KEY_ID or not SECRET:
        log(f"no Alpaca keys in the environment; skipping {cmd}")
        return
    if cmd == "tick":
        cmd_tick(os.environ.get("TICK_SOURCE", "schedule"))
    elif cmd == "report":
        cmd_report()
    elif cmd == "emails":
        cmd_emails()
    else:
        raise SystemExit(f"unknown command {cmd}")


if __name__ == "__main__":
    main()
