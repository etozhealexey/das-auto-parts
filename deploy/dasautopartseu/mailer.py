"""Fixed recipient for the website's PHP mail() handler."""

import json
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path


def send(data):
    _, sep, body = data.replace(b"\r\n", b"\n").partition(b"\n\n")
    if not sep or not body.strip() or len(data) > 65536:
        return False
    settings = json.loads(Path("/etc/daseu/smtp.json").read_text())
    sender = parseaddr(settings["sender"])[1]
    receiver = "Dasparts1@yandex.ru"
    msg = EmailMessage()
    msg["From"] = settings["sender"]
    msg["To"] = receiver
    msg["Subject"] = "Заявка с сайта dasautopartseu.ru"
    msg.set_content(body.decode("utf-8"))
    ctx = ssl.create_default_context()
    host, port = settings["host"], settings["port"]
    if settings["security"] == "ssl":
        conn = smtplib.SMTP_SSL(host, port, timeout=12, context=ctx)
    else:
        conn = smtplib.SMTP(host, port, timeout=12)
    with conn:
        if settings["security"] == "starttls":
            conn.starttls(context=ctx)
        conn.login(settings["user"], settings["password"])
        return not conn.send_message(msg, from_addr=sender, to_addrs=[receiver])


if __name__ == "__main__":
    try:
        ok = send(sys.stdin.buffer.read(65537))
    except (OSError, ValueError, KeyError, smtplib.SMTPException):
        ok = False
    sys.exit(0 if ok else 1)
