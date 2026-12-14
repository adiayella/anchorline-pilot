"""Check the pilot mailbox without sending anything.

    SMTP_USER=... SMTP_PASS=... python bot/mailtest.py

It signs in, reads the inbox read-only and reports what it can see. It does not
send mail: the only thing that sends is the evening report, when it runs.

Add --send only when a test message is actually wanted, and it goes to the same
address, never to the school.
"""

import os
import sys

IMAP_HOST = os.environ.get("IMAP_HOST", "imap.gmail.com")
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
USER = os.environ.get("SMTP_USER", "")
PASS = os.environ.get("SMTP_PASS", "")
EVALUATOR = os.environ.get("EVALUATOR_EMAIL", "squad_1@pg27.mesaschool.co")


def main() -> int:
    if not USER or not PASS:
        print("SMTP_USER / SMTP_PASS are not set")
        return 1

    try:
        import imaplib
        m = imaplib.IMAP4_SSL(IMAP_HOST)
        m.login(USER, PASS)
        typ, data = m.select("INBOX", readonly=True)
        typ, all_ids = m.search(None, "ALL")
        total = len(all_ids[0].split())
        typ, from_eval = m.search(None, f'(FROM "{EVALUATOR}")')
        from_eval_count = len(from_eval[0].split()) if from_eval and from_eval[0] else 0
        print(f"mailbox readable read-only: {USER}")
        print(f"  inbox messages: {total}")
        print(f"  messages from {EVALUATOR}: {from_eval_count}")
        m.logout()
    except Exception as e:  # noqa: BLE001
        print(f"mailbox read failed: {e}")
        return 1

    if "--send" in sys.argv:
        try:
            import smtplib
            from email.message import EmailMessage
            msg = EmailMessage()
            msg["From"] = USER
            msg["To"] = USER
            msg["Subject"] = "Anchorline pilot mailbox test"
            msg.set_content("If this arrived, the pilot can send its evening reports.")
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
                s.starttls()
                s.login(USER, PASS)
                s.send_message(msg)
            print(f"send works: test message accepted for {USER}")
        except Exception as e:  # noqa: BLE001
            print(f"send failed: {e}")
            return 1
    else:
        print("nothing was sent: the evening report is the only sender")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
