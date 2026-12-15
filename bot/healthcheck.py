"""Check every service the pilot depends on. Places no orders and sends no mail.

    python bot/healthcheck.py

Each line says OK, FAIL or SKIP (key not in this environment). Exit code 1 if anything failed.
"""

from __future__ import annotations

import imaplib
import json
import os
import smtplib
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402
import llm  # noqa: E402
import pilot  # noqa: E402

DASHBOARD = os.environ.get("DASHBOARD_URL", "https://anchorline-pilot-dashboard-alpha.vercel.app")
results: list[tuple[str, str, str]] = []


def check(name, fn, needs=()):
    missing = [k for k in needs if not os.environ.get(k)]
    if missing:
        results.append(("SKIP", name, f"{', '.join(missing)} not set here"))
        return
    try:
        results.append(("OK", name, str(fn())[:160]))
    except Exception as e:  # noqa: BLE001
        results.append(("FAIL", name, f"{type(e).__name__}: {str(e)[:160]}"))


def alpaca_account():
    a = pilot.alpaca("/v2/account")
    if a.get("status") != "ACTIVE":
        raise RuntimeError(f"account status {a.get('status')}")
    return f"paper account ACTIVE, equity ${float(a['equity']):,.2f}, cash ${float(a['cash']):,.2f}"


def alpaca_orders():
    return f"{len(pilot.open_orders())} open orders, {len(pilot.alpaca('/v2/positions'))} positions"


def alpaca_news():
    n = pilot.fetch_alpaca_news(pilot.UNIVERSE[:10])
    if not n:
        raise RuntimeError("no news returned")
    return f"{len(n)} articles; classes {sorted({a['source_class'] for a in n})}"


def alpaca_price():
    p = pilot.latest_price("SPY")
    if not p:
        raise RuntimeError("no SPY price")
    return f"SPY ${p:.2f}"


def gemini():
    out = llm._call("Reply with the single word: ready", max_tokens=10)
    if not out:
        raise RuntimeError(f"no reply from model {llm.MODEL}")
    return f"model {llm.MODEL} replied {out.strip()[:20]!r}"


def imap():
    m = imaplib.IMAP4_SSL(pilot.IMAP_HOST)
    m.login(pilot.SMTP_USER, pilot.SMTP_PASS)
    m.select("INBOX", readonly=True)
    n = len(pilot._imap_list(m))
    m.logout()
    return f"signed in; {n} message(s) from the instruction senders since {pilot.INBOX_SINCE}"


def smtp():
    with smtplib.SMTP(pilot.SMTP_HOST, pilot.SMTP_PORT, timeout=20) as s:
        s.starttls()
        s.login(pilot.SMTP_USER, pilot.SMTP_PASS)
    return "signed in (nothing sent)"


def sec():
    got = pilot.fetch_sec_8k(["AAPL", "MSFT", "NVDA"], hours=24 * 60)
    if not got:
        raise RuntimeError("no 8-K filings returned for AAPL/MSFT/NVDA in 60 days; the feed is probably failing")
    latest = max(got, key=lambda a: a["published"])
    return f"{len(got)} 8-K filings in 60 days; latest {latest['headline'][:70]}"


def wires():
    url = "https://www.prnewswire.com/rss/news-releases-list.rss"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "anchorline-pilot/2.0"}), timeout=15) as r:
        return f"PR Newswire RSS HTTP {r.status}"


def dashboard():
    with urllib.request.urlopen(DASHBOARD + "/api/data", timeout=20) as r:
        d = json.loads(r.read())
    if d.get("error"):
        raise RuntimeError(d["error"])
    return f"/api/data from {d.get('source', 'live')}, as of {d.get('as_of')}"


def main() -> int:
    check("Alpaca paper account", alpaca_account, ["ALPACA_KEY_ID", "ALPACA_SECRET"])
    check("Alpaca orders/positions", alpaca_orders, ["ALPACA_KEY_ID", "ALPACA_SECRET"])
    check("Alpaca news (Benzinga)", alpaca_news, ["ALPACA_KEY_ID", "ALPACA_SECRET"])
    check("Alpaca market data", alpaca_price, ["ALPACA_KEY_ID", "ALPACA_SECRET"])
    check("Gemini", gemini, ["GEMINI_API_KEY"])
    check("Neon Postgres", db.ping, ["DATABASE_URL"])
    check("Gmail IMAP (read inbox)", imap, ["SMTP_USER", "SMTP_PASS"])
    check("Gmail SMTP (send)", smtp, ["SMTP_USER", "SMTP_PASS"])
    check("SEC EDGAR 8-K feed", sec)
    check("Press wire RSS", wires)
    check("Vercel dashboard", dashboard)
    width = max(len(n) for _, n, _ in results)
    for status, name, detail in results:
        print(f"{status:<5} {name:<{width}}  {detail}")
    return 1 if any(s == "FAIL" for s, _, _ in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
