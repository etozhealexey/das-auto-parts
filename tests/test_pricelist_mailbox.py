"""Gmail IMAP: команды к почтовому ящику заменены в памяти."""

import re
import ssl
from email import policy
from email.message import EmailMessage

import pytest

from app.services.pricelist import mailbox
from tests.pricelist_samples import CSV_NAME, csv_bytes, zip_bytes

SENDER = "delivery@supplier.example"
WAREHOUSE = "Sankt-Peterburg_CS"
MX = "mx.google.com"
AUTH = f"{MX}; dkim=pass header.i=@supplier.example"
TRACE = f"from relay.supplier.example (relay.supplier.example. [192.0.2.1]) by {MX} with ESMTPS id xyz; Mon, 7 Dec 2026 10:11:12 +0300"


def letter(*, sender=SENDER, auth=AUTH, after_trace=False, attachments=(), body="Выгрузка"):
    msg = EmailMessage(policy=policy.SMTP)
    msg["Received"] = (
        "by 2002:a17:1234:5678:b0:100:100:100 with SMTP id abc; Mon, 7 Dec 2026 10:11:12 +0300"
    )
    msg["ARC-Authentication-Results"] = f"i=1; {MX}; dmarc=pass header.from=supplier.example"
    msg["Received"] = TRACE
    if after_trace:
        msg["Received"] = "from mail.external.example by gateway.external.example with SMTP"
    if auth:
        msg["Authentication-Results"] = auth
    msg["From"] = sender
    msg.set_content(body)
    for name, data in attachments:
        msg.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return msg.as_bytes()


class Folder:
    def __init__(self):
        self.messages = {}
        self.body_uids = []
        self.size = None
        self.uidnext = 91
        self.selected = None
        self.logged_out = False
        self.searches = []
        self.credentials_error = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.logged_out = True

    def login(self, username, password):
        if self.credentials_error:
            raise self.credentials_error
        return "OK", []

    def select(self, mailbox, readonly):
        self.selected = (mailbox, readonly)
        return "OK", [b"90"]

    def response(self, code):
        return code, [{"UIDVALIDITY": b"567", "UIDNEXT": str(self.uidnext).encode()}[code]]

    def uid(self, operation, *args):
        if operation.upper() == "SEARCH":
            self.searches.append(args)
            return "OK", [b" ".join(str(k).encode() for k in sorted(self.messages))]
        assert operation.upper() == "FETCH"
        uid, query = args
        uid = int(uid)
        raw = self.messages[uid]
        prefix = f"22 (UID {uid} RFC822.SIZE {self.size or len(raw)} ".encode()
        if "HEADER.FIELDS" in query:
            literal = raw.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
        else:
            assert "BODY.PEEK[]" in query
            assert re.search(r"<0\.\d+>", query)
            self.body_uids.append(uid)
            literal = raw
        return "OK", [(prefix + b"BODY[]<0> {999}", literal), b")"]


@pytest.fixture
def folder(monkeypatch):
    folder = Folder()

    def connect(host, port, *, ssl_context, timeout):
        assert (host, port) == ("imap.gmail.com", 993)
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED and ssl_context.check_hostname
        assert timeout > 0
        return folder

    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", connect)
    return folder


def fetch(**kwargs):
    return mailbox.fetch_mail_price_list(
        username="reader@example.net",
        password="fake-app-key",
        sender=SENDER,
        warehouse_code=WAREHOUSE,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("attachment", "suffix"),
    [
        ((CSV_NAME, csv_bytes()), "csv"),
        (("report.zip", zip_bytes()), "zip"),
    ],
)
def test_latest_same_sender_without_exposing_name_or_marking_seen(folder, attachment, suffix):
    folder.messages = {
        7: letter(attachments=[attachment]),
        30: letter(sender="Поставщик <Delivery@Supplier.Example>", attachments=[attachment]),
        88: letter(sender="other-delivery@supplier.example", attachments=[attachment]),
    }
    result = fetch(previous="imap:567:7")
    assert folder.selected == ("INBOX", True) and folder.logged_out
    assert result.etag == "imap:567:30"
    assert result.file_name == f"pricelist_2026-10-27_14-42-24.{suffix}"
    assert result.content == attachment[1]
    assert folder.body_uids == [30]
    assert folder.searches and "FROM" in " ".join(str(x) for x in folder.searches[0]).upper()


@pytest.mark.parametrize(
    "auth",
    [
        f"{MX}; dmarc=pass header.from=supplier.example",
        f"{MX}; dkim=pass header.d=supplier.example",
    ],
)
def test_aligned_receiver_result(folder, auth):
    folder.messages = {12: letter(auth=auth, attachments=[(CSV_NAME, csv_bytes())])}
    assert fetch().etag == "imap:567:12"


@pytest.mark.parametrize(
    ("auth", "after_trace"),
    [
        (None, False),
        (AUTH, True),
        ("mx.attacker.example; dkim=pass header.i=@supplier.example", False),
        (f"{MX}; dkim=fail header.i=@supplier.example; spf=pass smtp.mailfrom={SENDER}", False),
        (f"{MX}; dkim=pass header.d=attacker.example (header.d=supplier.example)", False),
        (f'{MX}; dkim=pass reason="header.d=supplier.example" header.i=@attacker.example', False),
    ],
)
def test_spoof_cannot_supply_a_newer_price(folder, auth, after_trace):
    item = [(CSV_NAME, csv_bytes())]
    folder.messages = {
        4: letter(attachments=item),
        54: letter(auth=auth, after_trace=after_trace, attachments=item),
    }
    with pytest.raises(mailbox.MailboxError) as error:
        fetch(previous="imap:567:4")
    assert error.value.etag == "imap:567:54"
    assert folder.body_uids == []


def test_deleted_or_unchanged_message_never_rolls_back(folder):
    folder.messages = {9: letter(attachments=[(CSV_NAME, csv_bytes())])}
    for previous in ("imap:567:9", "imap:567:15"):
        assert fetch(previous=previous) is None
    assert not folder.body_uids
    assert fetch(previous="imap:566:80").etag == "imap:567:9"


@pytest.mark.parametrize(
    "attachments",
    [
        [],
        [("logo.png", b"no price")],
        [("ordinary.csv", csv_bytes())],
        [("report.zip", zip_bytes(CSV_NAME.replace(WAREHOUSE, "Other_Warehouse")))],
        [(CSV_NAME, csv_bytes()), ("report.zip", zip_bytes())],
        [("report.zip", b"private-archive-content")],
    ],
)
def test_new_supplier_notice_preserves_catalog_and_reports_without_private_details(
    folder, attachments
):
    folder.messages = {
        4: letter(attachments=[(CSV_NAME, csv_bytes())]),
        60: letter(attachments=attachments, body="https://private.example/download"),
    }
    with pytest.raises(mailbox.MailboxError) as error:
        fetch(previous="imap:567:4")
    assert error.value.etag == "imap:567:60"
    assert folder.body_uids == [60]
    message = str(error.value)
    for private in (SENDER, "private", "ordinary", "report.zip", CSV_NAME):
        assert private not in message


def test_rejects_large_announced_message_before_body(folder):
    folder.messages = {45: letter(attachments=[("price.zip", zip_bytes())])}
    folder.size = 999_000_000
    with pytest.raises(mailbox.MailboxError, match="размер"):
        fetch()
    assert not folder.body_uids


def test_rejects_large_decoded_file(folder):
    folder.messages = {45: letter(attachments=[(CSV_NAME, b"x" * 1500)])}
    with pytest.raises(mailbox.MailboxError, match="размер"):
        fetch(max_bytes=1000)


def test_cleanup_after_auth_failure_keeps_server_text_private(folder):
    folder.credentials_error = mailbox.imaplib.IMAP4.error("fake-app-key for reader@example.net")
    with pytest.raises(mailbox.MailboxError) as error:
        fetch()
    assert folder.logged_out
    assert "fake-app-key" not in str(error.value) and "reader@" not in str(error.value)


def test_delayed_resend_cannot_hide_a_newer_price_generated_in_an_earlier_uid(folder):
    fresh = CSV_NAME.replace("2026-10-27", "2026-12-07")
    folder.messages = {
        20: letter(attachments=[(fresh, csv_bytes())]),
        30: letter(attachments=[(CSV_NAME, csv_bytes())]),
    }
    first = fetch(previous="imap:567:10")
    assert first.etag == "imap:567:20" and "2026-12-07" in first.file_name
    assert fetch(previous=first.etag).etag == "imap:567:30"


def test_permanent_error_allows_later_valid_mail_and_socket_error_is_retried(folder):
    folder.messages = {20: letter(), 24: letter(attachments=[(CSV_NAME, csv_bytes())])}
    with pytest.raises(mailbox.MailboxError) as rejected:
        fetch(previous="imap:567:10")
    assert rejected.value.etag == "imap:567:20"
    folder.credentials_error = TimeoutError("private")
    with pytest.raises(mailbox.MailboxError) as transient:
        fetch(previous=rejected.value.etag)
    assert transient.value.etag is None
    folder.credentials_error = None
    assert fetch(previous=rejected.value.etag).etag == "imap:567:24"


def test_gmail_utf8smtps_trace_and_regular_dmarc(folder):
    raw = letter(
        auth=f"{MX}; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=supplier.example",
        attachments=[(CSV_NAME, csv_bytes())],
    )
    folder.messages = {5: raw.replace(b"ESMTPS", b"UTF8SMTPS")}
    assert fetch().etag == "imap:567:5"


def test_incomplete_multipart_is_a_permanent_error(folder):
    raw = letter(attachments=[(CSV_NAME, csv_bytes())])
    folder.messages = {5: raw.rsplit(b"\r\n--", 1)[0]}
    with pytest.raises(mailbox.MailboxError) as error:
        fetch()
    assert error.value.etag == "imap:567:5"


def test_substring_search_does_not_accept_many_senders_or_forged_gmail_trace(folder):
    raw = letter(attachments=[(CSV_NAME, csv_bytes())])
    folder.messages = {
        2: raw.replace(b"From:", b"From: intruder@supplier.example\r\nFrom:"),
        3: raw.replace(b"mx.google.com with", b"mx.google.com.evil.example with"),
    }
    with pytest.raises(mailbox.MailboxError) as error:
        fetch()
    assert error.value.etag == "imap:567:3"
    assert not folder.body_uids


def test_nested_arc_pass_does_not_override_outer_dmarc_fail(folder):
    auth = (
        f"{MX}; arc=pass (i=1 dkim=pass header.i=@supplier.example; "
        "dmarc=pass header.from=supplier.example); dmarc=fail header.from=supplier.example"
    )
    folder.messages = {5: letter(auth=auth, attachments=[(CSV_NAME, csv_bytes())])}
    with pytest.raises(mailbox.MailboxError) as error:
        fetch()
    assert error.value.etag == "imap:567:5"
    assert not folder.body_uids


def test_persisted_cursor_reads_queue_across_initial_history_window(folder):
    folder.uidnext = 150_000
    item = letter(attachments=[(CSV_NAME, csv_bytes())])
    folder.messages = {20: item, 74_000: item, 149_999: item}
    assert fetch(previous="imap:567:19").etag == "imap:567:20"
    assert fetch(previous="imap:567:20").etag == "imap:567:74000"
    assert fetch().etag == "imap:567:149999"


def test_invalid_sender_batch_has_a_checkpoint_to_reach_next_valid_message(folder):
    invalid = letter(sender="other-delivery@supplier.example")
    folder.messages = {uid: invalid for uid in range(2, 52)}
    folder.messages[52] = letter(attachments=[(CSV_NAME, csv_bytes())])
    with pytest.raises(mailbox.MailboxError) as batch:
        fetch(previous="imap:567:1")
    assert batch.value.etag == "imap:567:51"
    assert fetch(previous=batch.value.etag).etag == "imap:567:52"


def test_mime_envelope_limits_checked_before_decoding(folder):
    raw = letter(attachments=[(CSV_NAME, csv_bytes())])
    folder.messages = {8: raw + b"\r\n--bogus" * 140}
    with pytest.raises(mailbox.MailboxError, match="структур") as complex_mail:
        fetch()
    assert complex_mail.value.etag == "imap:567:8"
    folder.messages = {8: raw.replace(b"Received: by", b"Received: by " + 33_000 * b"a")}
    folder.body_uids.clear()
    with pytest.raises(mailbox.MailboxError, match="Заголовки") as large_headers:
        fetch()
    assert large_headers.value.etag == "imap:567:8"
    assert not folder.body_uids
