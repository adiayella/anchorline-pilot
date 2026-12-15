# Anchorline Capital - news-driven paper-trading pilot

The Term 2 AI end-term build (AI with Mihirr Sose). A family office, $100,000 of pretend
money, US stocks, and a system that has to trade on its own from 14 to 18 December 2026,
explain every trade with the news that caused it, learn which sources deserve trust, take a
change of conditions by email, and send a report every evening.

Everything here runs on free tiers. No real money is involved anywhere.

## How it is put together

```
bot/pilot.py                     one program, three commands: tick, report, emails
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
`tick.yml` keeps its cron and shares the same concurrency group, so if GitHub's scheduler
ever starts working the two never run at the same time.

## What the system does on every tick

1. Reads the evaluator inbox. Only mail from the evaluator address is treated as an
   instruction; anything else that arrives that week is ignored.
2. Checks the clock. Outside market hours it only manages exits.
3. Closes anything that has held a full US session, plus anything that has hit the stop or
   the target. A position is never closed in the session it was opened in, so every buy and
   its sell land in two different sessions; the close reason records both timestamps.
4. Fetches news for the universe from Alpaca's news feed, falling back to Google News RSS.
   Each article is scored by source weight, impact words, recency and breadth.
5. Opens a position for the best few articles: at most 10% of equity per stock, always
   leaving a cash buffer, never more than eight new trades in a session, long only.
6. Writes the headline, source, link and a one-line rationale into `state.json` so the trade
   can be explained later, and shows it on the dashboard and in the evening email.

## How a source earns or loses trust

Every closed trade is attributed to the source that triggered it. A source whose trades
average +2% carries a weight of about 1.2x, one averaging -2% about 0.8x, clamped between
0.4x and 1.6x. The weight feeds straight back into scoring, so the same source counts for less
the next time. The scoreboard is on the dashboard and in every email.

## How an emailed change of conditions is applied

`bot/pilot.py emails` reads unread mail from the evaluator address and parses the change:
position cap, cash buffer, holding period, trades per day, stop loss, a restricted universe, or
a pause/resume instruction. Each change is logged with the sender, subject and the exact
sentence it came from, applied to the running configuration, and reported in that evening's
email. A change it cannot parse is logged and reported rather than silently ignored.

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
- position cap 10% of equity
- cash buffer 5% of equity, never zero
- closed within 3 trading days of opening: the pilot exits in the next session, measured
  on New York dates so a buy at 8 pm IST and a sell at midnight IST are not two days
- at least 20 completed trades by the end of the pilot: up to 8 new positions a session,
  which keeps every entry under the 10% cap and leaves the cash floor intact
- paper account only: the base URL is hard-coded to `paper-api.alpaca.markets`

This is a learning exercise. Nothing here is investment advice.
