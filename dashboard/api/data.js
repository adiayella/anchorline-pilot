// Vercel serverless function: one read-only snapshot for the dashboard.
// Keys live in Vercel env vars; the browser never sees them.
const ALPACA = "https://paper-api.alpaca.markets";

async function alpaca(path, keyId, secret) {
  const r = await fetch(ALPACA + path, {
    headers: {
      "APCA-API-KEY-ID": keyId,
      "APCA-API-SECRET-KEY": secret,
      "Accept": "application/json",
    },
  });
  if (!r.ok) throw new Error(`${path} -> ${r.status} ${await r.text()}`);
  return r.json();
}

module.exports = async function handler(req, res) {
  const keyId = process.env.ALPACA_KEY_ID;
  const secret = process.env.ALPACA_SECRET;
  const stateUrl = process.env.STATE_URL;
  if (!keyId || !secret) {
    res.status(500).json({ error: "ALPACA_KEY_ID / ALPACA_SECRET not set" });
    return;
  }
  try {
    const [account, positions, closed, open, state] = await Promise.all([
      alpaca("/v2/account", keyId, secret),
      alpaca("/v2/positions", keyId, secret),
      alpaca("/v2/orders?status=closed&limit=100&direction=desc", keyId, secret),
      alpaca("/v2/orders?status=open&limit=100", keyId, secret),
      stateUrl
        ? fetch(stateUrl, { cache: "no-store" }).then((r) => (r.ok ? r.json() : {}))
        : Promise.resolve({}),
    ]);
    res.setHeader("Cache-Control", "s-maxage=60, stale-while-revalidate=120");
    res.status(200).json({
      as_of: new Date().toISOString(),
      account: {
        equity: Number(account.equity),
        cash: Number(account.cash),
        last_equity: Number(account.last_equity),
        buying_power: Number(account.buying_power),
      },
      positions,
      closed_orders: closed.slice(0, 50),
      open_orders: open,
      state,
      cost_per_day_usd: Number(process.env.COST_PER_DAY_USD || 0),
      evaluator_email: process.env.EVALUATOR_EMAIL || "squad_1@pg27.mesaschool.co",
    });
  } catch (e) {
    res.status(502).json({ error: String(e.message || e) });
  }
}
