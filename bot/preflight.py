"""Check the pilot's wiring before the window matters.

Run with the paper keys in the environment:

    ALPACA_KEY_ID=... ALPACA_SECRET=... python bot/preflight.py

It prints the account, the clock, the first few scored news items, and whether
the mailbox can be reached. It places no orders.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pilot  # noqa: E402


def main() -> int:
    problems = []
    if not pilot.KEY_ID or not pilot.SECRET:
        problems.append("ALPACA_KEY_ID / ALPACA_SECRET are not set")
    else:
        try:
            acct = pilot.alpaca("/v2/account")
            clock = pilot.alpaca("/v2/clock")
            print(f"account: {acct.get('account_number')} status={acct.get('status')} "
                  f"equity=${float(acct.get('equity', 0)):,.2f} cash=${float(acct.get('cash', 0)):,.2f}")
            print(f"market open now: {clock.get('is_open')} (next open {clock.get('next_open')})")
            if acct.get("status") not in ("ACTIVE",):
                problems.append(f"account status is {acct.get('status')}")
            if pilot.ALPACA_BASE.find("paper-api") < 0:
                problems.append("ALPACA_BASE is not the paper endpoint")
        except Exception as e:  # noqa: BLE001
            problems.append(f"account call failed: {e}")

        try:
            news = pilot.fetch_alpaca_news(pilot.UNIVERSE[:10])
            print(f"news items fetched: {len(news)}")
            state = pilot.load_state()
            scored = sorted(((pilot.score_article(state, a, pilot.now_ist())[0], a) for a in news if a["symbols"]),
                            key=lambda x: -x[0])[:5]
            for score, a in scored:
                print(f"  {score:>5}  {a['source']:<14} {a['headline'][:70]}")
            if not news:
                problems.append("no news returned from either feed")
        except Exception as e:  # noqa: BLE001
            problems.append(f"news fetch failed: {e}")

    if pilot.SMTP_USER:
        try:
            import imaplib
            m = imaplib.IMAP4_SSL(pilot.IMAP_HOST)
            m.login(pilot.SMTP_USER, pilot.SMTP_PASS)
            m.select("INBOX")
            m.logout()
            print(f"mailbox: {pilot.SMTP_USER} reachable, evaluator address {pilot.EVALUATOR_EMAIL}")
        except Exception as e:  # noqa: BLE001
            problems.append(f"mailbox login failed: {e}")
    else:
        problems.append("SMTP_USER / SMTP_PASS are not set, so reports cannot be sent")

    print()
    if problems:
        print("NOT READY:")
        for p in problems:
            print(f" - {p}")
        return 1
    print("READY: the pilot can trade, report and read its inbox.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
