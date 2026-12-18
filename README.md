# Anchorline Capital - news-driven paper-trading pilot

The Term 2 AI end-term build (AI with Mihirr Sose). A family office, $100,000 of pretend
money, US stocks, and a system that has to trade on its own from 14 to 18 December 2026,
explain every trade with the news that caused it, learn which sources deserve trust, take a
change of conditions by email, and send a report every evening.

Everything here runs on free tiers. No real money is involved anywhere.

## How it is put together

```
bot/pilot.py                     one program: tick, report, emails, project
bot/db.py                        mirrors state into Neon Postgres (DATABASE_URL)
bot/healthcheck.py               checks Alpaca, Gemini, Neon, Gmail, SEC, wires, dashboard
state.json                       the pilot's memory: open trades, closed trades, reasons,
                                 source scoreboard, emailed condition changes
.github/workflows/tick.yml       every 20 minutes through the US session: read email, then tick
.github/workflows/driver.yml     keeps the pilot ticking when GitHub's own scheduler does not
.github/workflows/daily-report.yml  about 7:50 pm IST: read email, then send the evening report
dashboard/                       the live dashboard, deployed on Vercel
dashboard/api/data.js            server-side snapshot: Alpaca account, positions, orders, state
```

The trading loop runs on GitHub Actions rather than a server, so nothing has to stay awake.
Each run commits `state.json` back to the repo, which means the whole pilot can be audited
trade by trade from the commit history.

## Why the pilot drives itself

GitHub's scheduled triggers never fired once for this repository: three runs, all manual,
with the workflow active and the cron valid. Rather than trust a scheduler that had not
run, `driver.yml` does the scheduling itself. One manual dispatch starts a job that ticks
every 20 minutes while the US market is open, sends the 7:50 pm IST report once, commits
`state.json`, and then starts the next job; the chain stops on its own after 18 December.

The driver is the only clock. `tick.yml` and `daily-report.yml` are manual-only now: their
crons were removed once it was clear that a second scheduler bought nothing and queued runs
behind the driver. All three workflows still share one concurrency group, so a manual run
can never overlap a driver tick.

## What the system does on every tick

1. Records whether the cycle is late (>10 min after its :00/:20/:40 slot) or follows missed ones.
2. Reads the inbox (seen or unseen mail from the evaluator address). Each Message-ID is stored,
   so no email is applied twice. A mailbox failure is logged and the cycle carries on.
3. Matches state.json to Alpaca's positions and orders. Alpaca wins: a stop or target that
   filled at Alpaca between runs is recorded as a close; an unknown position is adopted.
4. Limit check (start): cash minus open buy orders against the buffer (never buying power), and
   each stock's share of equity against the cap. Anything over the cap is trimmed back to cap - 0.5.
5. Exits: everything from 15:35 ET Friday 18 Dec ("window end"); the planned exit at the first cycle of the
   next session; the day-3 deadline at the first cycle of day 3 (entry day = day 1, US Eastern dates);
   the software stop/target for positions without broker-side legs. A position is never sold in
   the session it was bought in: the planned exit is the first cycle of the next US session
   (`PLANNED_EXIT_AT=next_open`, `TARGET_HOLD_DAYS=1`).
6. Entries: whole-share market buys with a bracket held at Alpaca (stop -5%, target +8%, GTC),
   5% of equity each, up to 12 a session, one position per stock, each order subtracted from cash
   before the next is sized.
7. Limit check (end), replies to instruction emails, and any due report that was never written or
   never sent (sent marked "late"). Every check is logged in state.json, passes included.

## How a source earns or loses trust

Sources: SEC 8-K filings (EDGAR), the press wires (Business Wire, GlobeNewswire, PR Newswire, by
link domain), and Alpaca's Benzinga feed split into analyst notes and other coverage. Each starts
at a written prior (`SOURCE_PRIORS` in `bot/pilot.py`). Learning uses each trade's return minus
SPY's return over the same hold, shrunk toward the prior:

    raw    = clamp(1 + avg_excess_pct / 10, 0.4, 1.6)
    weight = prior + n / (n + 4) * (raw - prior)

## How an emailed change is applied

Fixed safety rules, never changeable by email: paper account only, cash never negative, long only.
Pilot conditions can move within wider ranges (cap up to 20%, hold up to 5 days, see
`CONDITION_RANGES`); only what is unsafe or out of range is refused. A change takes effect in the
cycle that reads it, open positions are trimmed or closed in that same cycle, and the log entry
records the received time, applied time and order IDs. Every instruction email gets a reply saying
what was applied, refused and not understood, and from when.

Three rules keep the reading honest:

- A number in a parenthesis that describes the old limit ("no single stock may be more than 5% of
  the portfolio (it was 10%)") is the old value, not the new one. When a field is stated twice, the
  directive sentence wins over a passing mention.
- A change the email dates ("from the US trading session of Monday 21 December 2026") is stored in
  `scheduled_conditions` and goes into force at 09:30 New York that day, on the first cycle, before
  any purchase. The reply says it is scheduled, not applied.
- A reply never says "Applied" for a value that did not change. If the email asks for a change the
  parser could not read, the reply says so and says a person is reviewing it.

Every email to the evaluator is copied to REPORT_CC. Replies from squad_1 are found in any
Gmail folder (inbox, archived, spam) and through group headers (Sender, Reply-To, List-Id).

Evening reports are saved to `reports/YYYY-MM-DD.txt` before any send is tried.

`python bot/pilot.py project` prints the projected completed-trade count by the window end.
`python -m unittest discover -s tests` runs the offline tests (fake Alpaca, fake mailbox).

## Setting it up (once the accounts exist)

1. Alpaca paper account: sign up at alpaca.markets, choose the paper account, and copy the
   paper API key ID and secret.
2. A mailbox for the agent, for example a fresh Gmail with 2-step verification and an app
   password. That address goes in the submission form.
3. GitHub: push this folder as a repository. Add repository secrets `ALPACA_KEY_ID`,
   `ALPACA_SECRET`, `SMTP_USER`, `SMTP_PASS`, `AGENT_EMAIL`, and repository variables
   `EVALUATOR_EMAIL` (the squad address the brief gives) and `COST_PER_DAY_USD`.
4. Vercel: import the repo with `dashboard` as the root directory. Add environment variables
   `ALPACA_KEY_ID`, `ALPACA_SECRET`, `STATE_URL` (the raw URL of `state.json` on the default
   branch), `EVALUATOR_EMAIL`, `COST_PER_DAY_USD`. Deploy and open the link.
5. Run `python bot/pilot.py tick` once by hand with `DRY_RUN=1` to see the scoring before
   anything is placed.

## Submission form fields

- Your Name
- Email address your system sends from and reads
- Alpaca paper-trading API key ID
- Alpaca paper-trading API secret key
- Vercel link of the dashboard, deployed and tested
- Link to the GitHub repo

## Rules the code enforces

- one news event per position, recorded with its link
- new positions 5% of equity; cap 10% per stock, checked and trimmed every cycle
- cash buffer 5% of equity; cash never negative
- planned exit at the first cycle of the next US session (never sold the same session);
  must close before the close of day 3, counted on New York dates
- up to 12 new positions a session; everything closed at 15:45 ET on Friday 18 December
- paper account only: calls are refused unless the base URL is `paper-api.alpaca.markets`

This is a learning exercise. Nothing here is investment advice.
