"""Получение вложения Автоевро из INBOX Gmail без изменения писем."""

import imaplib
import io
import re
import ssl
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import BytesHeaderParser, BytesParser
from itertools import islice

_HEADER_BYTES = 32 * 1024
_UID_WINDOW = 4096
_MAX_CANDIDATES = 50
_MAX_MIME_MARKERS = 128
_HEADER_FETCH = f"(UID RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM RECEIVED AUTHENTICATION-RESULTS)]<0.{_HEADER_BYTES + 1}>)"


class MailboxError(Exception):
    """Непустой etag обозначает окончательный отказ для неизменяемого письма."""

    def __init__(self, message: str, *, etag: str | None = None):
        super().__init__(message)
        self.etag = etag


@dataclass(frozen=True, slots=True)
class MailPrice:
    content: bytes = field(repr=False)
    file_name: str
    etag: str


def _ok(reply):
    status, data = reply
    if status != "OK":
        raise MailboxError("Почтовый сервер отклонил запрос прайса")
    return data


def _number(client, name):
    _, values = client.response(name)
    if not values or not values[0] or not re.fullmatch(rb"[0-9]{1,10}", values[0]):
        raise MailboxError("Почтовый сервер не сообщил параметры папки")
    return int(values[0])


def _candidates(client, sender, previous, validity):
    last = _number(client, "UIDNEXT") - 1
    cursor = re.fullmatch(r"imap:([0-9]{1,10}):([0-9]{1,10})", previous or "")
    resumed = cursor is not None and int(cursor[1]) == validity
    start = int(cursor[2]) + 1 if resumed else max(1, last - _UID_WINDOW + 1)
    # Каждый ответ SEARCH помещается в лимит строки imaplib (даже при сплошных 10-значных UID).
    for first in range(start, last + 1, 65536):
        end = min(first + 65535, last)
        found = _ok(client.uid("SEARCH", None, "UID", f"{first}:{end}", "FROM", f'"{sender}"'))
        matches = sorted({int(x) for x in found[0].split() if first <= int(x) <= end})
        if matches:
            yield from (matches if resumed else matches[-_MAX_CANDIDATES:])


def _literal(client, uid, query):
    data = _ok(client.uid("FETCH", str(uid), query))
    pairs = [part for part in data if isinstance(part, tuple)]
    if not pairs and data in ([], [None]):
        raise MailboxError("Письмо исчезло во время чтения, повторите проверку")
    metadata = b" ".join(part[0] if isinstance(part, tuple) else part for part in data)
    if len(pairs) != 1 or not re.search(rb"\bUID " + str(uid).encode() + rb"\b", metadata):
        raise MailboxError("Некорректный ответ при чтении почты")
    return metadata, pairs[0][1]


def _without_comments(value):
    # Данные внутри комментария или quoted-string не могут быть свойствами проверки домена.
    clean = re.sub(r'"(?:\\.|[^"\\])*"', " ", value)
    for _ in range(8):
        if "(" not in clean:
            break
        clean = re.sub(r"\((?:\\.|[^()\\])*\)", " ", clean)
    return "" if any(c in clean for c in '()"') else clean


def _aligned(value, receiver, domain):
    authserv, *checks = _without_comments(value.lower()).split(";")
    if authserv.strip() != receiver:
        return False
    for check in checks:
        fields = check.split()
        if not fields:
            continue
        props = dict(s.split("=", 1) for s in fields[1:] if "=" in s)
        if fields[0] == "dmarc=pass" and props.get("header.from") == domain:
            return True
        if fields[0] == "dkim=pass":
            if "header.d" in props:
                if props["header.d"] == domain:
                    return True
            elif props.get("header.i", "").rpartition("@")[1:] == ("@", domain):
                return True
    return False


def _authenticated(headers, domain):
    # Gmail ставит свой Authentication-Results сразу за входным Received и Received-SPF.
    # Внутренние Received "by 2002:..." могут стоять выше. На первом внешнем хопе
    # останавливаемся: более старые Received/A-R и ARC мог добавить отправитель.
    at_ingress = False
    result = None
    for header, raw in headers.raw_items():
        header = header.lower()
        value = " ".join(raw.lower().split())
        if header == "received":
            if at_ingress:
                break
            if re.match(r"by [0-9a-f:]+ with smtp ", value):
                continue
            if not re.match(
                r"from [^ ()]+ (?:\([^()]*\) )?by mx\.google\.com with (?:utf8|e)?smtps?a?[ ;]",
                value,
            ):
                return False
            at_ingress = True
        elif at_ingress:
            if header == "from":
                break
            if header == "authentication-results":
                if result is not None:
                    return False
                result = value
    return result is not None and _aligned(result, "mx.google.com", domain)


def _sender(headers, sender):
    addresses = headers.get_all("From", [])
    if len(addresses) != 1 or addresses[0].defects:
        return False
    mailboxes = addresses[0].addresses
    return len(mailboxes) == 1 and mailboxes[0].addr_spec.casefold() == sender


def _attachment(message):
    if message.get_content_maintype() == "multipart":
        for part in message.iter_parts():
            yield from _attachment(part)
    elif message.get_content_maintype() != "message":
        name = message.get_filename() or ""
        if name.lower().endswith((".zip", ".csv")):
            yield name, message


def _file_name(name, content, warehouse):
    suffix = "csv"
    if name.lower().endswith(".zip"):
        suffix = "zip"
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                files = [
                    info for info in archive.infolist() if info.filename.lower().endswith(".csv")
                ]
                if len(files) != 1:
                    raise MailboxError("Архив почтового прайса должен содержать один CSV")
                name = files[0].filename
        except zipfile.BadZipFile:
            raise MailboxError("Повреждён ZIP почтового прайса") from None
    elif zipfile.is_zipfile(io.BytesIO(content)):
        raise MailboxError("Содержимое почтового вложения не соответствует формату CSV")
    match = re.fullmatch(
        rf"PriceAE_[0-9]+_{re.escape(warehouse)}_([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}_[0-9]{{2}}-[0-9]{{2}}-[0-9]{{2}})\.csv",
        name,
        re.ASCII | re.IGNORECASE,
    )
    if not match:
        raise MailboxError("Имя CSV не подтверждает прайс выбранного склада и дату выгрузки")
    try:
        datetime.strptime(match[1], "%Y-%m-%d_%H-%M-%S")
    except ValueError:
        raise MailboxError("Некорректная дата формирования почтового прайса") from None
    return f"pricelist_{match[1]}.{suffix}"


def _read_price(raw, warehouse, etag, max_bytes):
    # Ограничиваем число частей и вложенных message/rfc822 до выделения дерева email.message.
    markers = re.finditer(rb"(?im)^(?:--|content-type:)", raw)
    if next(islice(markers, _MAX_MIME_MARKERS, None), None) is not None:
        raise MailboxError("Слишком сложная структура письма с прайсом")
    msg = BytesParser(policy=policy.default).parse(io.BytesIO(raw))
    if any(part.defects for part in msg.walk()):
        raise MailboxError("Повреждена MIME-структура письма с прайсом")
    files = list(_attachment(msg))
    if not files:
        raise MailboxError("В письме нет вложения ZIP или CSV. Ссылки из писем не загружаются")
    if len(files) != 1:
        raise MailboxError("В письме несколько вложений ZIP или CSV, нужен прайс одного склада")
    name, part = files[0]
    transfer = str(part.get("Content-Transfer-Encoding", "7bit")).lower().strip()
    if transfer not in {"base64", "quoted-printable", "7bit", "8bit", "binary"}:
        raise MailboxError("Неизвестная кодировка почтового вложения")
    payload = part.get_payload()
    if transfer == "base64":
        encoded_size = len(payload) - sum(payload.count(c) for c in " \n\t\r")
        if encoded_size > 4 * ((max_bytes + 2) // 3):
            raise MailboxError("Вложение превышает допустимый размер прайса")
    elif transfer != "quoted-printable" and len(payload) > max_bytes:
        raise MailboxError("Вложение превышает допустимый размер прайса")
    content = part.get_payload(decode=True)
    if not content or part.defects:
        raise MailboxError("Повреждено почтовое вложение с прайсом")
    if len(content) > max_bytes:
        raise MailboxError("Вложение превышает допустимый размер прайса")
    return MailPrice(content, _file_name(name, content, warehouse), etag)


def _latest(client, sender, warehouse, previous, max_bytes):
    validity = _number(client, "UIDVALIDITY")
    for index, uid in enumerate(_candidates(client, sender, previous, validity), 1):
        etag = f"imap:{validity}:{uid}"
        metadata, raw_headers = _literal(client, uid, _HEADER_FETCH)
        if len(raw_headers) > _HEADER_BYTES:
            raise MailboxError("Заголовки письма превышают допустимый размер", etag=etag)
        headers = BytesHeaderParser(policy=policy.default).parsebytes(raw_headers)
        if not _sender(headers, sender):
            if index >= _MAX_CANDIDATES:
                raise MailboxError(
                    "В проверенных письмах не совпадает точный отправитель", etag=etag
                )
            continue
        if not _authenticated(headers, sender.rsplit("@", 1)[1]):
            raise MailboxError("Gmail не подтвердил домен отправителя прайса", etag=etag)
        size_field = re.search(rb"\bRFC822\.SIZE (\d{1,12})\b", metadata)
        if not size_field:
            raise MailboxError("Почтовый сервер не сообщил размер письма")
        size = int(size_field[1])
        encoded = 4 * ((max_bytes + 2) // 3)
        if size > encoded + 2 * ((encoded + 75) // 76) + 256 * 1024:
            raise MailboxError("Письмо превышает допустимый размер прайса", etag=etag)
        _, raw = _literal(client, uid, f"(UID BODY.PEEK[]<0.{size + 1}>)")
        if len(raw) != size:
            raise MailboxError("Размер письма отличается от объявленного сервером")
        try:
            return _read_price(raw, warehouse, etag, max_bytes)
        except MailboxError as exc:
            raise MailboxError(str(exc), etag=etag) from None
        except (ValueError, KeyError, IndexError, UnicodeError, RecursionError):
            raise MailboxError("Повреждено письмо с почтовым прайсом", etag=etag) from None

    return None


def fetch_mail_price_list(
    *,
    username: str,
    password: str,
    sender: str,
    warehouse_code: str,
    previous: str | None = None,
    timeout: float = 120,
    max_bytes: int = 64 * 1024 * 1024,
) -> MailPrice | None:
    """Прочитать следующее письмо по UID после подтверждённого результата previous."""
    sender = sender.strip().lower()
    if not re.fullmatch(r"[a-z0-9_.+%-]+@[a-z0-9.-]+\.[a-z]{2,63}", sender, re.ASCII):
        raise MailboxError("Укажите один адрес отправителя прайса")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", warehouse_code):
        raise MailboxError("Укажите код склада из имени CSV поставщика")
    try:
        with imaplib.IMAP4_SSL(
            "imap.gmail.com", 993, ssl_context=ssl.create_default_context(), timeout=timeout
        ) as client:
            _ok(client.login(username, password))
            _ok(client.select("INBOX", readonly=True))
            return _latest(client, sender, warehouse_code, previous, max_bytes)
    except MailboxError:
        raise
    except Exception:  # noqa: BLE001 — сообщения библиотек могут раскрывать данные доступа
        # Ответы LOGIN/FETCH, имена вложений и ошибки MIME могут содержать частные данные.
        raise MailboxError(
            "Не удалось получить прайс по IMAP, проверьте доступ и формат письма"
        ) from None
