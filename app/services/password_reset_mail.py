"""Доставка одноразовой ссылки восстановления пароля через SMTP магазина."""

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from urllib.parse import quote

from app.config import Settings, get_settings, is_single_mailbox


def _send(settings: Settings, email: str, token: str) -> bool:
    origin = settings.password_reset_public_origin.rstrip("/")
    url = f"{origin}/reset-password#token={quote(token, safe='')}"
    sender = settings.password_reset_from_email
    message = EmailMessage()
    message["From"] = sender
    message["To"] = email
    message["Subject"] = "Восстановление пароля Das-Auto-Parts"
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[1])
    message.set_content(
        f"Чтобы задать новый пароль для входа в Das-Auto-Parts, перейдите по ссылке:\n\n{url}\n\n"
        "Если вы не запрашивали восстановление пароля, просто проигнорируйте это письмо."
    )
    context = ssl.create_default_context()
    host, port = settings.password_reset_smtp_host, settings.password_reset_smtp_port
    if settings.password_reset_smtp_security == "ssl":
        connection = smtplib.SMTP_SSL(host, port, timeout=10, context=context)
    else:
        connection = smtplib.SMTP(host, port, timeout=10)
    with connection as smtp:
        if settings.password_reset_smtp_security == "starttls":
            smtp.starttls(context=context)
        smtp.login(
            settings.password_reset_smtp_user,
            settings.password_reset_smtp_password.get_secret_value(),
        )
        refused = smtp.send_message(message, from_addr=sender, to_addrs=[email])
    return not refused


async def send_password_reset_email(email: str, token: str) -> bool:
    settings = get_settings()
    if not settings.password_reset_enabled or not is_single_mailbox(email):
        return False
    try:
        return await asyncio.to_thread(_send, settings, email, token)
    except (OSError, ValueError):
        # SMTP-ответы могут содержать адрес, учётные данные или содержимое письма.
        return False
