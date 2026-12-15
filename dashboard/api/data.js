// Vercel serverless function: one read-only snapshot for the dashboard.
//
// Two ways to get the numbers, in this order:
//   1. straight from Alpaca, if ALPACA_KEY_ID / ALPACA_SECRET are set here
//   2. from the snapshot the pilot writes into state.json on every cycle
// The second means the dashboard needs no keys at all, only the state file.
const ALPACA = "https://paper-api.alpaca.markets";

async function alpaca(path, keyId, secret) {
  const r = await fetch(ALPACA + path, {
    headers: {
      "APCA-API-KEY-ID": keyId,
      "APCA-API-SECRET-KEY": secret,
      Accept: "application/json",
    },
  });
  if (!r.ok) throw new Error(`${path} -> ${r.status} ${await r.text()}`);
  return r.json();
}

module.exports = async function handler(req, res) {
  const keyId = process.env.ALPACA_KEY_ID;
  const secret = process.env.ALPACA_SECRET;
  // Default to the pilot's own state file: the repo is public and holds no secrets,
  // so the dashboard works with no configuration at all.
  const stateUrl =
    process.env.STATE_URL ||
    "https://raw.githubusercontent.com/adiayella/anchorline-pilot/main/state.json";

  let state = {};
  if (stateUrl) {
    try {
      // raw.githubusercontent caches for five minutes; a per-request query string is a
      // different URL, so the dashboard always reads the snapshot the last tick wrote.
      const sep = stateUrl.includes("?") ? "&" : "?";
      const r = await fetch(stateUrl + sep + "t=" + Date.now(), { cache: "no-store" });
      if (r.ok) state = await r.json();
    } catch (e) {
      state = {};
    }
  }

  const base = {
    state,
    cost_per_day_usd: Number(process.env.COST_PER_DAY_USD || 0),
    evaluator_email: process.env.EVALUATOR_EMAIL || "squad_1@pg27.mesaschool.co",
  };

  // 1. live from Alpaca when keys exist here
  if (keyId && secret) {
    try {
      const [account, positions] = await Promise.all([
        alpaca("/v2/account", keyId, secret),
        alpaca("/v2/positions", keyId, secret),
      ]);
      res.setHeader("Cache-Control", "s-maxage=60, stale-while-revalidate=120");
      res.status(200).json({
        ...base,
        source: "alpaca",
        as_of: new Date().toISOString(),
        account: {
          equity: Number(account.equity),
          cash: Number(account.cash),
          last_equity: Number(account.last_equity),
          buying_power: Number(account.buying_power),
        },
        positions,
      });
      return;
    } catch (e) {
      // fall through to the snapshot rather than showing nothing
    }
  }

  // 2. the snapshot the pilot wrote
  const snap = state.snapshot;
  if (!snap) {
    res.status(503).json({
      ...base,
      error:
        "No snapshot yet. The pilot writes one on every cycle; the next run fills this in.",
    });
    return;
  }
  res.setHeader("Cache-Control", "s-maxage=60, stale-while-revalidate=120");
  res.status(200).json({
    ...base,
    source: "snapshot",
    as_of: snap.as_of,
    account: {
      equity: snap.equity,
      cash: snap.cash,
      last_equity: snap.last_equity,
      buying_power: snap.buying_power,
    },
    positions: snap.positions || [],
  });
};
