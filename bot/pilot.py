"""Anchorline Capital news-driven paper-trading pilot.

Commands:
  tick     one trading cycle: reconcile exits, then open news-driven entries
  report   send the evening email report
  emails   read the evaluator inbox and apply any change to the pilot's conditions

State lives in state.json and is committed back to the repo by the workflow,
so the whole pilot is auditable from git history.
"""

from __future__ import annotations

import email
import imaplib
import json
import os
import re
import smtplib
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import llm
from email.message import EmailMessage

IST = timezone(timedelta(hours=5, minutes=30))
# The exchange's own clock decides what counts as a session: a buy at 8:07 pm IST and a
# sell at 12:05 am IST are the same US session, so the hold rule has to be measured in
# New York dates, not Indian ones.
US_EAST = ZoneInfo("America/New_York")

ALPACA_BASE = os.environ.get("ALPACA_BASE", "https://paper-api.alpaca.markets")
DATA_BASE = os.environ.get("ALPACA_DATA_BASE", "https://data.alpaca.markets")
KEY_ID = os.environ.get("ALPACA_KEY_ID", "")
SECRET = os.environ.get("ALPACA_SECRET", "")

STATE_PATH = os.environ.get("STATE_PATH", "state.json")

UNIVERSE = [s.strip().upper() for s in os.environ.get(
    "UNIVERSE",
    "AAPL,MSFT,NVDA,AMZN,GOOGL,META,TSLA,AMD,AVGO,NFLX,CRM,ORCL,ADBE,INTC,"
    "QCOM,MU,PLTR,UBER,SHOP,COIN,SNOW,NET,CRWD,PANW,DDOG,ABNB,PYPL,BABA,"
    "JPM,GS,XOM,CVX,PFE,MRNA,LLY,UNH,WMT,COST,DIS,NKE",
).split(",") if s.strip()]

# Hard limits. An emailed change can move a parameter inside these bounds and never
# outside them: the brief's rules (paper only, 10% cap, cash buffer, 3-day exit, long
# only) are not negotiable by email.
DEFAULT_UNIVERSE = list(UNIVERSE)
HARD_LIMITS = {
    "max_position_pct": (0.5, 10.0),
    "cash_buffer_pct": (0.0, 50.0),
    "max_hold_days": (1, 3),
    "max_trades_per_day": (0, 10),
    "stop_loss_pct": (0.5, 10.0),
}


def check_change(field: str, value):
    """A parsed change is only accepted inside the hard limits."""
    if field == "halt":
        return True, ""
    if field == "universe":
        tickers = [t for t in value if t in DEFAULT_UNIVERSE]
        if not tickers:
            return False, "no ticker from the traded universe"
        return True, ""
    limits = HARD_LIMITS.get(field)
    if not limits:
        return False, f"unknown parameter {field}"
    lo, hi = limits
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False, "not a number"
    if v < lo or v > hi:
        return False, f"{v} is outside the hard limits {lo}-{hi}"
    return True, ""


MAX_POSITION_PCT = float(os.environ.get("MAX_POSITION_PCT", "10"))
CASH_BUFFER_PCT = float(os.environ.get("CASH_BUFFER_PCT", "5"))
MAX_HOLD_TRADING_DAYS = int(os.environ.get("MAX_HOLD_TRADING_DAYS", "1"))
MAX_NEW_TRADES_PER_DAY = int(os.environ.get("MAX_NEW_TRADES_PER_DAY", "8"))
STOP_LOSS_PCT = float(os.environ.get("STOP_LOSS_PCT", "5"))
TAKE_PROFIT_PCT = float(os.environ.get("TAKE_PROFIT_PCT", "8"))
MIN_SCORE = float(os.environ.get("MIN_SCORE", "0.9"))

# The pilot has to complete at least this many round trips before it ends on 18 Dec.
TRADE_TARGET = int(os.environ.get("TRADE_TARGET", "20"))

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
IMAP_HOST = os.environ.get("IMAP_HOST", "imap.gmail.com")
AGENT_EMAIL = os.environ.get("AGENT_EMAIL", SMTP_USER)
EVALUATOR_EMAIL = os.environ.get("EVALUATOR_EMAIL", "squad_1@pg27.mesaschool.co")
COST_PER_DAY_USD = float(os.environ.get("COST_PER_DAY_USD", "0"))
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"

# Sources we can rank. Anything unseen starts neutral.
SOURCE_PRIOR = {
    "benzinga": 1.0,
    "reuters": 1.15,
    "bloomberg": 1.15,
    "associated press": 1.1,
    "cnbc": 1.0,
    "marketwatch": 0.95,
    "barrons": 1.0,
    "seekingalpha": 0.8,
    "zacks": 0.8,
    "investopedia": 0.85,
    "google news": 0.7,
}

IMPACT_WORDS = {
    "earnings": 1.4, "guidance": 1.4, "raises": 1.3, "cuts": 1.3, "beats": 1.4,
    "misses": 1.4, "upgrade": 1.2, "downgrade": 1.2, "contract": 1.2, "wins": 1.2,
    "acquisition": 1.5, "merger": 1.5, "buyback": 1.2, "dividend": 1.1, "fda": 1.5,
    "approval": 1.3, "recall": 1.4, "lawsuit": 1.2, "investigation": 1.2,
    "ceo": 1.2, "layoffs": 1.2, "partnership": 1.1, "launch": 1.0, "outage": 1.2,
    "bankruptcy": 1.6, "downgraded": 1.2, "upgraded": 1.2, "price target": 1.1,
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
}


# ---------------------------------------------------------------- http helpers

def _req(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    h = {
        "APCA-API-KEY-ID": KEY_ID,
        "APCA-API-SECRET-KEY": SECRET,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "anchorline-pilot/1.0",
    }
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode()
    return json.loads(raw) if raw.strip() else {}


def alpaca(path: str, method: str = "GET", body: dict | None = None):
    return _req(f"{ALPACA_BASE}{path}", method, body)


# ---------------------------------------------------------------- state

def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            return json.load(f)
    return {
        "created_at": now_ist().isoformat(),
        "trades": {},
        "closed": [],
        "sources": {},
        "used_articles": [],
        "config_log": [],
        "halt": False,
        "notes": [],
    }


def save_state(state: dict) -> None:
    state["updated_at"] = now_ist().isoformat()
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def now_ist() -> datetime:
    return datetime.now(IST)


def log(msg: str) -> None:
    print(f"[{now_ist().strftime('%Y-%m-%d %H:%M:%S IST')}] {msg}")


# ---------------------------------------------------------------- news

SECTION_TAILS = {
    "pharmaceutical", "health", "industry", "newsroom", "news", "press-releases",
    "markets", "business", "technology", "latest", "topics", "category", "companies",
}


def is_article_url(url: str) -> bool:
    """True only for a link that points at one story, not at a publisher's section index.

    The news feed sometimes hands back a channel page instead of the story itself
    (Business Wire's Pharmaceutical News index, for example). A trade recorded against
    that link cannot be checked later, so those items are dropped.
    """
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
        url = n.get("url", "")
        if not is_article_url(url):
            log(f"dropped a story whose link is a section index: {url[:90]}")
            continue
        parsed.append({
            "id": str(n.get("id")),
            "headline": n.get("headline", ""),
            "summary": (n.get("summary") or "")[:600],
            "source": (n.get("source") or "unknown").lower(),
            "url": url,
            "published": n.get("created_at") or n.get("updated_at"),
            "symbols": [s for s in (n.get("symbols") or []) if s in UNIVERSE],
        })
    if parsed:
        return parsed
    return fetch_rss_news(symbols)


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
        req = urllib.request.Request(url, headers={"User-Agent": "anchorline-pilot/1.0"})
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
        items.append({
            "id": f"rss-{abs(hash(link)) % (10 ** 12)}",
            "headline": title,
            "summary": "",
            "source": source,
            "url": link,
            "published": published,
            "symbols": [symbol],
        })
    return items


def source_weight(state: dict, source: str) -> float:
    rec = state["sources"].get(source)
    if not rec or rec.get("closed", 0) < 2:
        return SOURCE_PRIOR.get(source, 0.9)
    avg = rec.get("avg_return_pct", 0.0)
    # A source whose trades average +2% earns ~1.2x, one averaging -2% drops to ~0.8x.
    return max(0.4, min(1.6, 1.0 + avg / 10.0))


def score_article(state: dict, art: dict, now: datetime) -> float:
    text = f"{art['headline']} {art.get('summary', '')}".lower()
    impact = 1.0
    for word, w in IMPACT_WORDS.items():
        if word in text:
            impact = max(impact, w)
    direction = -1.0 if any(w in text for w in NEGATIVE_WORDS) else 1.0
    weight = source_weight(state, art["source"])
    try:
        pub = datetime.fromisoformat(art["published"].replace("Z", "+00:00"))
        age_h = max(0.1, (now - pub.astimezone(now.tzinfo)).total_seconds() / 3600)
    except Exception:  # noqa: BLE001
        age_h = 6.0
    recency = max(0.3, 1.4 - age_h / 12.0)
    breadth = 1.0 + 0.05 * min(len(art["symbols"]), 4)
    return round(weight * impact * recency * breadth, 3), direction


# ---------------------------------------------------------------- trading

def trading_days_between(start: datetime, end: datetime) -> int:
    """US trading days (Mon-Fri) between two dates; the window has no US holidays."""
    d = start.date()
    n = 0
    while d < end.date():
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def us_session_date(ts: datetime) -> "date":
    """The New York calendar date of a timestamp: which US session it belongs to."""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=IST)
    return ts.astimezone(US_EAST).date()


def sessions_held(opened_at: str, now: datetime) -> int:
    """Whole US trading sessions between the open and now. Zero means the same session.

    Weekends do not count, and a position opened on Friday is one session old on Monday.
    """
    try:
        start = us_session_date(datetime.fromisoformat(opened_at))
    except (TypeError, ValueError):
        return 0
    end = us_session_date(now)
    held = 0
    day = start
    while day < end:
        day += timedelta(days=1)
        if day.weekday() < 5:
            held += 1
    return held


def position_pnl_pct(pos: dict) -> float:
    try:
        return float(pos.get("unrealized_plpc", 0)) * 100
    except Exception:  # noqa: BLE001
        return 0.0


def latest_price(symbol: str) -> float | None:
    """Last trade price, used only when a notional order is refused."""
    try:
        out = _req(f"{DATA_BASE}/v2/stocks/{symbol}/trades/latest")
        return float(out["trade"]["p"])
    except Exception as e:  # noqa: BLE001
        log(f"price lookup failed for {symbol}: {e}")
        return None


def place_buy(symbol: str, notional: float, client_order_id: str) -> bool:
    """Buy with a notional order; fall back to whole shares if fractional is refused."""
    try:
        alpaca("/v2/orders", method="POST", body={
            "symbol": symbol,
            "notional": round(notional, 2),
            "side": "buy",
            "type": "market",
            "time_in_force": "day",
            "client_order_id": client_order_id,
        })
        return True
    except Exception as e:  # noqa: BLE001
        log(f"notional order refused for {symbol} ({e}); trying whole shares")
    price = latest_price(symbol)
    if not price:
        return False
    qty = int(notional // price)
    if qty < 1:
        log(f"not enough cash to buy one share of {symbol} at ${price:.2f}")
        return False
    try:
        alpaca("/v2/orders", method="POST", body={
            "symbol": symbol,
            "qty": str(qty),
            "side": "buy",
            "type": "market",
            "time_in_force": "day",
            "client_order_id": client_order_id,
        })
        return True
    except Exception as e:  # noqa: BLE001
        log(f"share order failed for {symbol}: {e}")
        return False


def reconcile(state: dict, positions: list[dict], clock: dict) -> None:
    """Close positions that have held a full session, hit the stop, or hit the target.

    A position is never closed in the session it was opened in. It has to survive at
    least one full US session, so the buy and the sell always land in two different
    sessions. The stop and the target still fire in any session; those are risk and
    opportunity exits, not the holding rule.
    """
    now = now_ist()
    for pos in positions:
        sym = pos["symbol"]
        entry = state["trades"].get(sym)
        held = sessions_held(entry["opened_at"], now) if entry else 0
        pnl = position_pnl_pct(pos)
        reason = None
        if pnl <= -STOP_LOSS_PCT:
            reason = f"stop loss at {pnl:.1f}%"
        elif pnl >= TAKE_PROFIT_PCT:
            reason = f"take profit at {pnl:.1f}%"
        elif entry and held >= MAX_HOLD_TRADING_DAYS:
            opened = datetime.fromisoformat(entry["opened_at"]).strftime("%d %b %H:%M IST")
            reason = (f"closed in the next session: opened {opened}, "
                      f"closed {now.strftime('%d %b %H:%M IST')} "
                      f"({held} full session{'' if held == 1 else 's'} held)")
        if not reason:
            continue
        if DRY_RUN:
            log(f"DRY_RUN would close {sym}: {reason}")
            continue
        try:
            alpaca(f"/v2/positions/{sym}", method="DELETE")
            log(f"closed {sym}: {reason}")
        except Exception as e:  # noqa: BLE001
            log(f"close failed for {sym}: {e}")
            continue
        record_close(state, sym, reason, pnl)


def record_close(state: dict, sym: str, reason: str, pnl_pct: float) -> None:
    entry = state["trades"].pop(sym, None)
    if not entry:
        return
    closed = {
        "symbol": sym,
        "opened_at": entry["opened_at"],
        "closed_at": now_ist().isoformat(),
        "entry_notional": entry["notional"],
        "return_pct": round(pnl_pct, 2),
        "close_reason": reason,
        "article": entry["article"],
        "source": entry["article"]["source"],
    }
    state["closed"].append(closed)
    src = closed["source"]
    rec = state["sources"].setdefault(src, {"closed": 0, "wins": 0, "total_return_pct": 0.0,
                                            "avg_return_pct": 0.0})
    rec["closed"] += 1
    rec["wins"] += 1 if pnl_pct > 0 else 0
    rec["total_return_pct"] = round(rec["total_return_pct"] + pnl_pct, 2)
    rec["avg_return_pct"] = round(rec["total_return_pct"] / rec["closed"], 2)
    log(f"recorded close {sym} {pnl_pct:+.2f}% from source {src}")


def open_entries(state: dict, account: dict, positions: list[dict], clock: dict) -> None:
    if state.get("halt"):
        log("halted by an emailed condition change; no new entries")
        return
    equity = float(account["equity"])
    cash = float(account["cash"])
    held = {p["symbol"] for p in positions}
    per_name = equity * MAX_POSITION_PCT / 100.0
    floor_cash = equity * CASH_BUFFER_PCT / 100.0

    # Count entries per US session, from the record itself: what is still open plus what
    # was already closed, so closing a batch never frees a fresh slot in the same session.
    session = us_session_date(now_ist()).isoformat()
    entries_this_session = sum(
        1 for t in state["trades"].values()
        if us_session_date(datetime.fromisoformat(t["opened_at"])).isoformat() == session
    ) + sum(
        1 for c in state["closed"]
        if us_session_date(datetime.fromisoformat(c["opened_at"])).isoformat() == session
    )
    slots = max(0, MAX_NEW_TRADES_PER_DAY - entries_this_session)
    if slots == 0:
        log("daily entry limit reached")
        return

    articles = fetch_alpaca_news(UNIVERSE)
    log(f"scored {len(articles)} articles")
    now = now_ist()
    scored = []
    used = set(state.get("used_articles", []))
    for art in articles:
        if art["id"] in used or not art["symbols"]:
            continue
        score, direction = score_article(state, art, now)
        if direction < 0:
            continue  # long-only pilot: we act on positive news
        scored.append((score, art))
    scored.sort(key=lambda x: -x[0])

    for score, art in scored:
        if slots <= 0:
            break
        if score < MIN_SCORE:
            continue
        sym = art["symbols"][0]
        if sym in held:
            continue
        notional = min(per_name, cash - floor_cash)
        if notional < 500:
            log("cash guard: not enough free cash for another position")
            break
        coid = f"art-{art['id'][:32]}"[:48]
        if DRY_RUN:
            log(f"DRY_RUN would buy {sym} ${notional:.0f} on {art['headline'][:60]}")
            held.add(sym)
            cash -= notional
            slots -= 1
            continue
        if not place_buy(sym, notional, coid):
            continue
        template_reason = (
            f"{art['source']} reported \"{art['headline']}\" "
            f"(score {score}, source weight {source_weight(state, art['source'])})."
        )
        written = llm.reason_for(art, sym) if llm.enabled() else None
        state["trades"][sym] = {
            "opened_at": now_ist().isoformat(),
            "notional": round(notional, 2),
            "score": score,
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
        }
        state["used_articles"].append(art["id"])
        held.add(sym)
        cash -= notional
        slots -= 1
        log(f"opened {sym} ${notional:.0f} on {art['headline'][:70]}")
        time.sleep(0.5)


def build_snapshot(account: dict, positions: list[dict]) -> dict:
    """The account as the dashboard needs it, so the dashboard never needs the keys."""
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
    }


def cmd_tick() -> None:
    state = load_state()
    clock = alpaca("/v2/clock")
    account = alpaca("/v2/account")
    positions = alpaca("/v2/positions")
    log(f"market open={clock.get('is_open')} equity=${float(account['equity']):,.2f} cash=${float(account['cash']):,.2f}")
    if not state.get("starting_equity"):
        state["starting_equity"] = float(account["equity"])
    if positions:
        reconcile(state, positions, clock)
        positions = alpaca("/v2/positions")
        account = alpaca("/v2/account")
    if clock.get("is_open"):
        open_entries(state, account, positions, clock)
    else:
        log("market closed; exits checked only")
    state["last_tick"] = now_ist().isoformat()
    state["snapshot"] = build_snapshot(account, positions)
    save_state(state)


# ---------------------------------------------------------------- email

def send_email(subject: str, body: str) -> None:
    if DRY_RUN or not SMTP_USER:
        log("email not sent (dry run or missing SMTP credentials)")
        print(body)
        return
    msg = EmailMessage()
    msg["From"] = AGENT_EMAIL
    msg["To"] = EVALUATOR_EMAIL
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.starttls()
        s.login(SMTP_USER, SMTP_PASS)
        s.send_message(msg)
    log(f"report emailed to {EVALUATOR_EMAIL}")


def cmd_report() -> None:
    state = load_state()
    account = alpaca("/v2/account")
    positions = alpaca("/v2/positions")
    equity = float(account["equity"])
    start_equity = float(state.get("starting_equity") or equity)
    today = now_ist().date().isoformat()

    lines = [f"Anchorline Capital pilot - daily report, {now_ist().strftime('%d %b %Y, %I:%M %p IST')}", ""]
    lines.append(f"Portfolio: ${equity:,.2f} (start ${start_equity:,.2f}, {equity - start_equity:+,.2f} / "
                 f"{(equity / start_equity - 1) * 100 if start_equity else 0:+.2f}%)")
    lines.append(f"Cash: ${float(account['cash']):,.2f}   Positions: {len(positions)}")
    lines.append(f"Running cost: ${COST_PER_DAY_USD:.2f}/day (hosting and data on free tiers)")
    lines.append("")

    opened_count = sum(1 for t in state["trades"].values() if t["opened_at"][:10] == today)
    closed_count = sum(1 for c in state["closed"] if c["closed_at"][:10] == today)
    if llm.enabled():
        paragraph = llm.draft_report({
            "date": now_ist().strftime("%d %B %Y"),
            "equity": f"${equity:,.2f}",
            "start": f"${start_equity:,.2f}",
            "change": f"{equity - start_equity:+,.2f}",
            "opened": opened_count,
            "closed": closed_count,
            "open_count": len(positions),
            "completed": len(state["closed"]),
        })
        if paragraph:
            lines.append(paragraph)
            lines.append("")

    todays = [(s, t) for s, t in state["trades"].items() if t["opened_at"][:10] == today]
    closed_today = [c for c in state["closed"] if c["closed_at"][:10] == today]

    if not todays and not closed_today:
        lines.append("Nothing was traded today.")
        reasons = []
        if state.get("halt"):
            reasons.append("the pilot is paused by a condition change that arrived by email")
        if not state.get("used_articles"):
            reasons.append("no qualifying news event cleared the score threshold")
        if len(positions) >= int(100 // MAX_POSITION_PCT):
            reasons.append("the portfolio was already at its position limit")
        lines.append("Why: " + ("; ".join(reasons) if reasons else
                                  "no news event cleared the score threshold, and the rules do not allow a trade without one") + ".")
        lines.append("")

    if todays:
        lines.append("Bought today:")
        for sym, t in todays:
            a = t["article"]
            lines.append(f"- {sym}: ${t['notional']:,.2f}. Reason: {a['source']} reported \"{a['headline']}\" "
                         f"({a['published']}). Source: {a['url']}")
        lines.append("")

    if closed_today:
        lines.append("Sold today:")
        for c in closed_today:
            lines.append(f"- {c['symbol']}: {c['return_pct']:+.2f}% ({c['close_reason']}). "
                         f"Opened on \"{c['article']['headline']}\" - {c['article']['url']}")
        lines.append("")

    if positions:
        lines.append("Still open:")
        for p in positions:
            entry = state["trades"].get(p["symbol"], {})
            held = trading_days_between(datetime.fromisoformat(entry["opened_at"]), now_ist()) if entry else 0
            lines.append(f"- {p['symbol']}: {position_pnl_pct(p):+.2f}%, day {held + 1} of {MAX_HOLD_TRADING_DAYS}")
        lines.append("")

    done = len(state["closed"])
    lines.append(f"Trades completed so far: {done}. Target for the pilot: 20.")
    lines.append("")
    lines.append("Source scoreboard (weight moves with the results of the trades it triggered):")
    for src, rec in sorted(state["sources"].items(), key=lambda kv: -kv[1]["closed"]):
        lines.append(f"- {src}: {rec['closed']} closed, {rec['wins']} winners, "
                     f"avg {rec['avg_return_pct']:+.2f}%, weight {source_weight(state, src):.2f}")
    if state.get("config_log"):
        lines.append("")
        lines.append("Condition changes received and applied:")
        for c in state["config_log"][-5:]:
            lines.append(f"- {c['at']}: {c['summary']}")
    lines.append("")
    lines.append("Dashboard: see the live link. This is a paper-trading exercise; nothing here is investment advice.")
    send_email(f"Anchorline pilot - daily report {now_ist().strftime('%d %b %Y')}", "\n".join(lines))


def parse_change(body: str) -> list[dict]:
    """Read a change of conditions out of an evaluator email.

    Deliberately context-based rather than a single regex: Karthik writes in prose,
    and every parsed change keeps the sentence it came from so it can be checked.
    """
    text = " ".join(body.split())
    low = text.lower()
    found: list[dict] = []

    def context(start: int, end: int) -> str:
        return low[max(0, start - 100):min(len(low), end + 100)]

    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:%|percent|per cent)", low):
        ctx = context(m.start(), m.end())
        if any(k in ctx for k in ("stop", "stop-loss", "stop loss")):
            field = "stop_loss_pct"
        elif any(k in ctx for k in ("cash", "reserve")):
            field = "cash_buffer_pct"
        elif any(k in ctx for k in ("position", "stock", "name", "holding", "allocation", "single", "exposure")):
            field = "max_position_pct"
        else:
            continue
        found.append({"field": field, "value": float(m.group(1)), "quote": ctx.strip()[:160]})

    for m in re.finditer(r"(\d+)\s*(?:trading\s+)?days?", low):
        ctx = context(m.start(), m.end())
        if any(k in ctx for k in ("hold", "held", "close", "exit", "sell", "keep")):
            found.append({"field": "max_hold_days", "value": int(m.group(1)), "quote": ctx.strip()[:160]})

    for m in re.finditer(r"(\d+)\s*(?:new\s+)?(?:trades?|positions?)\s*(?:a|per|each)\s*day", low):
        found.append({"field": "max_trades_per_day", "value": int(m.group(1)),
                      "quote": context(m.start(), m.end()).strip()[:160]})

    if re.search(r"\b(pause|halt|stop trading|do not trade|no new (?:trades|positions))\b", low):
        found.append({"field": "halt", "value": True, "quote": "pause/halt instruction"})
    if re.search(r"\b(resume|start trading again|carry on trading|can trade again)\b", low):
        found.append({"field": "halt", "value": False, "quote": "resume instruction"})

    m = re.search(r"(?:only (?:trade|buy)|restrict(?:ed)? to|universe(?: to)?|limit(?:ed)? to)[:\s]+([A-Za-z ,.&]{5,160})", text)
    if m:
        tickers = [t for t in re.findall(r"\b[A-Z]{2,5}\b", m.group(1)) if t not in {"US", "AI", "OK"}]
        if tickers:
            found.append({"field": "universe", "value": tickers, "quote": m.group(0).strip()[:160]})

    return found


def cmd_emails() -> None:
    state = load_state()
    if not SMTP_USER:
        log("no mailbox credentials; skipping inbox read")
        return
    processed = 0
    try:
        m = imaplib.IMAP4_SSL(IMAP_HOST)
        m.login(SMTP_USER, SMTP_PASS)
        m.select("INBOX")
        typ, data = m.search(None, f'(UNSEEN FROM "{EVALUATOR_EMAIL}")')
        ids = data[0].split()
        for num in ids:
            typ, msg_data = m.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(msg_data[0][1])
            body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain":
                        body += part.get_payload(decode=True).decode(errors="ignore")
            else:
                body = msg.get_payload(decode=True).decode(errors="ignore")
            changes = parse_change(body)
            applied, rejected = [], []
            for c in changes:
                ok, why = check_change(c["field"], c["value"])
                if ok:
                    applied.append(c)
                else:
                    rejected.append(f"{c['field']}={c['value']} ({why})")
            summary = "; ".join(f"{c['field']}={c['value']}" for c in applied) or "no machine-readable change found"
            if rejected:
                summary += " | rejected: " + "; ".join(rejected)
            state["config_log"].append({
                "at": now_ist().isoformat(),
                "from": msg.get("From", ""),
                "subject": msg.get("Subject", ""),
                "summary": summary,
                "applied": [{"field": c["field"], "value": c["value"], "quote": c["quote"]} for c in applied],
                "rejected": rejected,
                "body": body[:2000],
            })
            latest = {}
            for c in applied:
                latest[c["field"]] = c["value"]
            for field, value in latest.items():
                if field == "halt":
                    state["halt"] = bool(value)
                elif field == "max_position_pct":
                    state["override_max_position_pct"] = value
                elif field == "cash_buffer_pct":
                    state["override_cash_buffer_pct"] = value
                elif field == "max_hold_days":
                    state["override_max_hold_days"] = int(value)
                elif field == "max_trades_per_day":
                    state["override_max_trades_per_day"] = int(value)
                elif field == "stop_loss_pct":
                    state["override_stop_loss_pct"] = value
                elif field == "universe":
                    state["override_universe"] = value
            m.store(num, "+FLAGS", "\\Seen")
            processed += 1
        m.logout()
    except Exception as e:  # noqa: BLE001
        log(f"inbox read failed: {e}")
    save_state(state)
    log(f"processed {processed} evaluator emails")


def apply_overrides() -> None:
    """Load emailed changes, re-checking every one against the hard limits."""
    global MAX_POSITION_PCT, CASH_BUFFER_PCT, MAX_HOLD_TRADING_DAYS, MAX_NEW_TRADES_PER_DAY, STOP_LOSS_PCT, UNIVERSE
    state = load_state()
    stored = {
        "max_position_pct": ("override_max_position_pct", MAX_POSITION_PCT),
        "cash_buffer_pct": ("override_cash_buffer_pct", CASH_BUFFER_PCT),
        "max_hold_days": ("override_max_hold_days", MAX_HOLD_TRADING_DAYS),
        "max_trades_per_day": ("override_max_trades_per_day", MAX_NEW_TRADES_PER_DAY),
        "stop_loss_pct": ("override_stop_loss_pct", STOP_LOSS_PCT),
    }
    accepted = {}
    for field, (key, current) in stored.items():
        if key not in state:
            continue
        ok, why = check_change(field, state[key])
        if not ok:
            log(f"ignoring stored {field}={state[key]}: {why}")
            continue
        accepted[field] = state[key]

    MAX_POSITION_PCT = accepted.get("max_position_pct", MAX_POSITION_PCT)
    CASH_BUFFER_PCT = accepted.get("cash_buffer_pct", CASH_BUFFER_PCT)
    MAX_HOLD_TRADING_DAYS = int(accepted.get("max_hold_days", MAX_HOLD_TRADING_DAYS))
    MAX_NEW_TRADES_PER_DAY = int(accepted.get("max_trades_per_day", MAX_NEW_TRADES_PER_DAY))
    STOP_LOSS_PCT = accepted.get("stop_loss_pct", STOP_LOSS_PCT)
    if state.get("override_universe"):
        ok, why = check_change("universe", state["override_universe"])
        if ok:
            UNIVERSE = [s for s in state["override_universe"] if s in DEFAULT_UNIVERSE]
        else:
            log(f"ignoring stored universe override: {why}")
    if MAX_POSITION_PCT > 10:
        MAX_POSITION_PCT = 10.0


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "tick"
    if not KEY_ID or not SECRET:
        # No keys yet: exit quietly instead of failing every scheduled run.
        log(f"no Alpaca keys in the environment; skipping {cmd}")
        return
    apply_overrides()
    if cmd == "tick":
        cmd_tick()
    elif cmd == "report":
        cmd_report()
    elif cmd == "emails":
        cmd_emails()
    else:
        raise SystemExit(f"unknown command {cmd}")


if __name__ == "__main__":
    main()
