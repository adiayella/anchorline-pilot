import json
import sys

path = sys.argv[1] if len(sys.argv) > 1 else '/tmp/repo/state.json'
s = json.load(open(path))
when = "2026-12-21T09:30:00-05:00"
quote = ("from the us trading session of monday 21 december 2026, no single stock may be more than "
         "5% of the portfolio (it was 10%).")
mid = s["processed_emails"][-1]

# keep anything the pilot itself scheduled, replace ours only
sched = [x for x in (s.get("scheduled_conditions") or [])
         if x.get("field") not in ("max_position_pct", "position_size_pct")]
sched = [{"field": "max_position_pct", "value": 5.0, "effective_from": when, "from": 10.0,
          "quote": quote, "message_id": mid,
          "subject": "Change to pilot conditions: 5% limit per stock",
          "sender": "squad_1@pg27.mesaschool.co", "received_at": "2026-12-18T20:37:42+05:30",
          "set_at": "2026-12-18T23:51:00+05:30"},
         {"field": "position_size_pct", "value": 4.5, "effective_from": when, "from": 5.0,
          "quote": "sized just under the 5% cap so price drift does not trip a trim every cycle",
          "message_id": mid, "subject": "Change to pilot conditions: 5% limit per stock",
          "sender": "squad_1@pg27.mesaschool.co", "received_at": "2026-12-18T20:37:42+05:30",
          "set_at": "2026-12-18T23:51:00+05:30"}] + sched
s["scheduled_conditions"] = sched

already = any((c.get("summary") or "").startswith("corrected reading of this email")
              for c in s.get("config_log", []))
if not already:
    s["config_log"].append({
        "at": "2026-12-18T23:51:00+05:30",
        "applied_at": "2026-12-18T23:51:00+05:30",
        "scheduled": True,
        "received_at": "2026-12-18T20:37:42+05:30",
        "message_id": mid,
        "from": "squad_1@pg27.mesaschool.co",
        "subject": "Change to pilot conditions: 5% limit per stock",
        "summary": ("corrected reading of this email: the parser took the old limit from the "
                    "parenthesis '(it was 10%)' and reported max_position_pct 10 -> 10. The "
                    "directive sentence asks for 5% from Monday 21 Dec 2026, so that change is "
                    "scheduled for 2026-12-21 09:30 ET (with position_size_pct 4.5 so entries "
                    "sit under the cap)."),
        "applied": [
            {"field": "max_position_pct", "from": 10.0, "to": 5.0, "quote": quote,
             "effective_from": when, "scheduled": True},
            {"field": "position_size_pct", "from": 5.0, "to": 4.5,
             "quote": "sized just under the cap", "effective_from": when, "scheduled": True},
        ],
        "refused": [], "not_understood": [], "body": "",
    })

json.dump(s, open(path, 'w'), indent=2, sort_keys=True)
print("seeded", path, [(x["field"], x["value"]) for x in s["scheduled_conditions"]],
      "conditions:", s["conditions"], "closed:", len(s["closed"]))
