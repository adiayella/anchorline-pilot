"""The one place the pilot uses a language model.

Two jobs, both of which a marker can check against a source:
  reason_for()   read one news item and write the stored one-line reason for the trade,
                 with a confidence and a sector tag
  draft_report() turn the day's state into the opening paragraph of the evening email

Everything else - order sizing, the 10% cap, the cash floor, the three-day exit, the
paper-endpoint check, the hard limits on emailed changes - stays deterministic. If the
model is unavailable, slow, or returns nonsense, both functions return None and the
caller falls back to the template text, so a model outage never stops a trade or a report.

The key is read from the environment only. It is never logged, never written to a file
in the repo, and never sent anywhere except the Gemini endpoint.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip()
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
TIMEOUT = float(os.environ.get("GEMINI_TIMEOUT", "20"))


def enabled() -> bool:
    return bool(API_KEY)


def _call(prompt: str, max_tokens: int = 300, temperature: float = 0.2) -> str | None:
    """One generateContent call. Returns the text, or None on any failure."""
    if not API_KEY:
        return None
    url = ENDPOINT.format(model=MODEL) + "?key=" + urllib.parse.quote(API_KEY, safe="")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    for _attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                payload = json.loads(r.read().decode())
            cands = payload.get("candidates") or []
            if not cands:
                return None
            parts = (cands[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts).strip()
            return text or None
        except (urllib.error.URLError, TimeoutError, ValueError):
            continue
        except Exception:  # noqa: BLE001 - a model problem must never break a trade
            return None
    return None


def _json_from(text: str) -> dict | None:
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            return json.loads(m.group(0))
        except ValueError:
            return None


REASON_PROMPT = """You are the analyst for a paper-trading pilot. A rule-based system has
already decided to buy {symbol} because of the news item below. Your job is to write the
one line that will be stored as the reason for this trade, so that a person can check it
later against the source.

Headline: {headline}
Source: {source}
Summary: {summary}
Published: {published}

Answer with JSON only, no prose, in this shape:
{{"reason": "one sentence, at most 30 words, stating what happened and why it justifies buying {symbol}", "confidence": 0.0-1.0, "sector": "short sector tag such as semiconductors, software, retail, energy, healthcare"}}

Rules: do not invent facts that are not in the headline or summary. If the item does not
actually justify a purchase, say so plainly and set confidence below 0.3."""


def reason_for(article: dict, symbol: str) -> dict | None:
    """Return {reason, confidence, sector, model} or None to use the template reason."""
    text = _call(
        REASON_PROMPT.format(
            symbol=symbol,
            headline=article.get("headline", ""),
            source=article.get("source", ""),
            summary=(article.get("summary") or "")[:800],
            published=article.get("published", ""),
        ),
        max_tokens=200,
    )
    data = _json_from(text or "")
    if not data or not isinstance(data.get("reason"), str) or not data["reason"].strip():
        return None
    try:
        conf = float(data.get("confidence", 0))
    except (TypeError, ValueError):
        conf = 0.0
    return {
        "reason": data["reason"].strip()[:400],
        "confidence": max(0.0, min(1.0, conf)),
        "sector": str(data.get("sector", "")).strip()[:40],
        "model": MODEL,
    }


REPORT_PROMPT = """Write the opening paragraph of a daily report to the investment head of a
family office about a paper-trading pilot. Plain, factual, no hype, no advice, at most four
sentences. Use only these facts:

Date: {date}
Portfolio: {equity} (started at {start}, change {change})
Trades opened today: {opened}
Trades closed today: {closed}
Positions still open: {open_count}
Completed trades so far: {completed} of a 20-trade target

If nothing was traded, say that plainly and give the reason the system recorded.
Answer with the paragraph only."""


def draft_report(facts: dict) -> str | None:
    text = _call(REPORT_PROMPT.format(**facts), max_tokens=300, temperature=0.3)
    if not text:
        return None
    text = text.strip()
    if len(text) < 20 or len(text) > 1200:
        return None
    return text
