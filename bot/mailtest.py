"""Check the pilot mailbox: can it read the inbox and can it send?

    SMTP_USER=... SMTP_PASS=... python bot/mailtest.py

It sends one test message to the same address, so nothing reaches the school.
"""

import os
import smtplib
import sys
from email.message import EmailMessage

HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
PORT = int(os.environ.get("SMTP_PORT", "587"))
IMAP_HOST = os.environ.get("IMAP_HOST", "imap.gmail.com")
USER = os.environ.get("SMTP_USER", "")
PASS = os.environ.get("SMTP_PASS", "")


def main() -> int:
    if not USER or not PASS:
        print("SMTP_USER / SMTP_PASS are not set")
        return 1
    ok = True
    try:
        import imaplib
        m = imaplib.IMAP4_SSL(IMAP_HOST)
        m.login(USER, PASS)
        m.select("INBOX")
        typ, data = m.search(None, "ALL")
        print(f"inbox readable: {len(data[0].split())} messages in {USER}")
        m.logout()
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"inbox read failed: {e}")

    try:
        msg = EmailMessage()
        msg["From"] = USER
        msg["To"] = USER
        msg["Subject"] = "Anchorline pilot mailbox test"
        msg.set_content("If this arrived, the pilot can send its evening reports.")
        with smtplib.SMTP(HOST, PORT, timeout=30) as s:
            s.starttls()
            s.login(USER, PASS)
            s.send_message(msg)
        print(f"send works: test message accepted for {USER}")
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"send failed: {e}")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
