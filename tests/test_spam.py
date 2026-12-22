from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from conftest import make_message
from pypdf import PdfReader

from mailabruf import search, spam
from mailabruf.cli import main
from mailabruf.config import ConfigError, load_config
from mailabruf.fetcher import fetch_account, rebuild_account
from mailabruf.imap_client import Connection, ConnectionLost, Folder, ImapError
from mailabruf.pdf import render_pdf
from mailabruf.search import Filters, SearchIndex
from mailabruf.state import State
from mailabruf.suspicion import assess
from test_cli import setup_config

PASSED = "strato.com; dmarc=pass header.from=\"x.de\"; dkim=pass header.d=\"x.de\"; spf=pass"
NONE = "strato.com; dmarc=none header.from=\"x.de\"; arc=none; dkim=none; dkim-adsp=nxdomain; spf=none"


def mail(sender, uid=1, auth=PASSED, extra="", body="Hello", subject="Test") -> bytes:
    head = f"From: {sender}\r\nTo: bob@example.org\r\nSubject: {subject}\r\n"
    head += f"Date: Fri, 16 Oct 2026 10:30:00 +0200\r\nMessage-ID: <{uid}@example.org>\r\n"
    if auth:
        head += f"Authentication-Results: {auth}\r\n"
    return (head + extra + "\r\n" + body + "\r\n").encode()


PHISH = "STRATO.DE <rechnung@hostingrechnungdrp916108705.de>"


@pytest.fixture
def strato(account):
    return replace(
        account, host="imap.strato.de", move_spam=True, sync_spam=True, exclude_folders=("Spam",)
    )


@pytest.fixture
def mailbox(server):
    server.add_folder("INBOX")
    server.add_folder("Spam")
    return server


@pytest.fixture
def fetch(server, out, tmp_path):
    def run(account, **kwargs):
        return fetch_account(
            account, tmp_path / "state", out, connection_factory=server.connect, **kwargs
        )

    return run


@pytest.fixture
def state(tmp_path):
    def open_state():
        return State(tmp_path / "state" / "test.sqlite3")

    return open_state


def uids(server, folder):
    return sorted(server.folders[folder]["messages"])


def emls(account):
    return sorted(p.relative_to(account.target_dir).as_posix() for p in account.target_dir.rglob("*.eml"))


def user_moves(server, source, uid, target, new_uid):
    server.add_message(target, new_uid, server.folders[source]["messages"].pop(uid))


# --- rules ---


@pytest.mark.parametrize(
    "sender, auth, extra, certain, reason",
    [
        ("Bob <bob@x.de>", PASSED, "", False, ""),
        ("Bob <bob@x.de>", None, "", False, ""),
        ("Bob <bob@x.de>", NONE, "", False, "not authenticated"),
        (PHISH, PASSED, "", True, "long number"),
        ("Shop <a@em1234567.shop.de>", PASSED, "", False, ""),
        ("DHL Paket <x@gmail.com>", PASSED, "", True, "company name"),
        ("DHL <x@dhl.de>", PASSED, "", False, ""),
        ("Dipl.-Ing. Hermes Elster <x@gmail.com>", PASSED, "", False, ""),
        ("=?utf-8?q?AD=D0=90C?= <a@x.de>", PASSED, "", True, "disguised"),
        ("=?utf-8?q?Str=E2=80=8Bato?= <a@x.de>", PASSED, "", True, "disguised"),
        ("=?utf-8?b?0JjQstCw0L0=?= <a@x.de>", PASSED, "", False, ""),
        ("=?utf-8?q?Team_=F0=9F=91=A9=E2=80=8D=F0=9F=92=BB?= <a@x.de>", PASSED, "", False, ""),
        ("Bob <bob@x.de>", PASSED, "X-GEM-Spam-Flag: YES\r\n", True, "provider"),
        ("Bob <bob@x.de>", PASSED, "X-GEM-Spam-Flag: NO\r\n", False, ""),
        ("Bob <bob@x.de>", PASSED, "X-RZG-Expurgate: dangerous/iframe\r\n", True, "provider"),
        ("Bob <bob@x.de>", PASSED, "X-RZG-Expurgate: suspect/normal\r\n", False, ""),
        ("", None, "", False, ""),
    ],
)
def test_rules(strato, sender, auth, extra, certain, reason):
    verdict = assess(mail(sender, auth=auth, extra=extra), strato)
    assert verdict.certain is certain
    assert (reason in verdict.text) if reason else verdict.text == ""


def test_only_results_of_the_provider_count(strato):
    forged = f"Authentication-Results: {PASSED}\r\n"
    assert "not authenticated" in assess(mail("a@x.de", auth=NONE, extra=forged), strato).text
    injected = 'strato.com; dmarc=none; dkim=none; spf=none smtp.mailfrom="; spf=pass; dkim=pass"'
    assert "not authenticated" in assess(mail("a@x.de", auth=injected), strato).text
    foreign = NONE.replace("strato.com", "mx.other.com")
    assert assess(mail("a@x.de", auth=foreign), strato).text == ""


def test_trusted_senders(strato):
    message = mail("DHL <Me@gmail.com>", auth=NONE)
    assert assess(message, replace(strato, trusted_senders=("me@GMAIL.com",))).text == ""
    assert assess(message, replace(strato, trusted_senders=("@gmail.com",))).text == ""
    assert assess(message, replace(strato, trusted_senders=("e@gmail.com",))).certain


def test_config(tmp_path):
    config_dir = setup_config(tmp_path)
    path = config_dir / "accounts" / "test.toml"
    base = path.read_text()
    account = load_config(config_dir).accounts["test"]
    assert not account.move_spam and not account.sync_spam
    path.write_text(base + 'move_spam = true\ntrusted_senders = ["a@b.de", "@c.de"]\n')
    account = load_config(config_dir).accounts["test"]
    assert account.move_spam and account.trusted_senders == ("a@b.de", "@c.de")
    path.write_text(base + 'trusted_senders = ["b.de"]\n')
    with pytest.raises(ConfigError, match="trusted_senders"):
        load_config(config_dir)


# --- moving on the server ---


def test_new_spam_is_moved_without_being_downloaded(strato, mailbox, fetch, state):
    mailbox.add_message("INBOX", 1, mail(PHISH, 1))
    mailbox.add_message("INBOX", 2, mail("bob@x.de", 2))
    result = fetch(strato)
    assert (result.new, result.spam, result.error) == (1, 1, None)
    assert mailbox.fetched == [("INBOX", 2)]
    assert uids(mailbox, "INBOX") == [2] and len(uids(mailbox, "Spam")) == 1
    with state() as s:
        (move,) = s.spam_moves()
    assert move.confirmed and "STRATO" in move.sender and "long number" in move.reasons


def test_uncertain_cases_other_folders_and_missing_ids_stay(strato, mailbox, fetch):
    mailbox.add_folder("Archiv")
    mailbox.add_message("Archiv", 1, mail(PHISH, 1))
    mailbox.add_message("INBOX", 2, mail("bob@x.de", 2, auth=NONE))
    mailbox.add_message("INBOX", 3, mail(PHISH, 3).replace(b"Message-ID: <3@example.org>\r\n", b""))
    result = fetch(strato)
    assert (result.new, result.spam) == (3, 0)
    assert mailbox.moves == []


def test_nothing_is_changed_unless_configured(strato, mailbox, fetch):
    mailbox.add_message("INBOX", 1, mail(PHISH))
    assert fetch(replace(strato, move_spam=False), dry_run=True).spam == 0
    assert fetch(strato, dry_run=True).spam == 1
    assert fetch(replace(strato, move_spam=False)).new == 1
    assert mailbox.moves == [] and uids(mailbox, "INBOX") == [1]


def test_message_moved_back_is_kept_forever(strato, mailbox, fetch):
    mailbox.add_message("INBOX", 1, mail(PHISH))
    fetch(strato)
    (spam_uid,) = uids(mailbox, "Spam")
    user_moves(mailbox, "Spam", spam_uid, "INBOX", 5)
    result = fetch(strato)
    assert (result.new, result.spam) == (1, 0)
    assert fetch(strato, recheck_inbox=True).spam == 0
    assert uids(mailbox, "INBOX") == [5] and len(emls(strato)) == 1
    assert "data-suspicious>" not in (strato.target_dir / "index.html").read_text()


def test_failed_move_archives_the_message(strato, mailbox, fetch, out, state):
    mailbox.add_message("INBOX", 1, mail(PHISH))
    mailbox.move_error = ImapError("no MOVE")
    result = fetch(strato)
    assert (result.new, result.spam) == (1, 0)
    assert "could not be moved to Spam: no MOVE" in out._stderr.getvalue()
    with state() as s:
        assert s.spam_moves() == []


def test_lost_connection_during_move_is_repeated(strato, mailbox, fetch, state):
    mailbox.add_message("INBOX", 1, mail(PHISH))
    mailbox.move_error = ConnectionLost("reset")
    assert fetch(strato).error == "reset"
    with state() as s:
        assert [m.confirmed for m in s.spam_moves()] == [False]
    mailbox.move_error = None
    assert fetch(strato).spam == 1
    with state() as s:
        assert [m.confirmed for m in s.spam_moves()] == [True]


def test_recheck_moves_archived_spam_and_quarantines_it(strato, mailbox, fetch, tmp_path):
    mailbox.add_message("INBOX", 1, mail(PHISH, 1))
    mailbox.add_message("INBOX", 2, mail("bob@x.de", 2))
    fetch(replace(strato, move_spam=False))
    assert fetch(strato).spam == 0  # already known: left alone by the regular run
    assert fetch(strato, recheck_inbox=True, dry_run=True).spam == 1
    assert uids(mailbox, "INBOX") == [1, 2]

    result = fetch(strato, recheck_inbox=True)
    assert (result.spam, result.quarantined, result.new) == (1, 1, 0)
    assert uids(mailbox, "INBOX") == [2]
    assert [n.startswith(".spam/INBOX/") for n in emls(strato)] == [True, False]


def test_spam_folder_has_to_exist_and_be_excluded(strato, server, fetch, out):
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail(PHISH))
    assert fetch(strato).new == 1
    assert "no spam folder found" in out._stderr.getvalue()
    server.add_folder("Spam")
    fetch(replace(strato, exclude_folders=()))
    assert "add 'Spam' to 'exclude_folders'" in out._stderr.getvalue()


def test_find_spam_folder(strato):
    inbox, by_name = Folder("INBOX", "/", frozenset()), Folder("Spam", "/", frozenset())
    by_flag = Folder("Werbung", "/", frozenset(["\\Junk"]))
    assert spam.find_spam_folder(strato, [inbox, by_name, by_flag]) is by_flag
    assert spam.find_spam_folder(strato, [inbox, by_name]) is by_name
    assert spam.find_spam_folder(replace(strato, spam_folder="INBOX"), [inbox, by_name]) is inbox
    assert spam.find_spam_folder(replace(strato, spam_folder="x"), [inbox, by_name]) is None


class FakeImap:
    capabilities = ("IMAP4REV1", "MOVE")

    def __init__(self):
        self.calls = []

    def select(self, folder, readonly):
        self.calls.append(("select", folder, readonly))
        return "OK", [b"3"]

    def response(self, name):
        return name, [b"7"]

    def uid(self, *args):
        self.calls.append(args)
        return "OK", [None]


def test_move_commands(strato):
    conn = Connection(strato)
    conn._imap = imap = FakeImap()
    conn.move("INBOX", 7, [1, 5], "Spam")
    assert imap.calls == [("select", '"INBOX"', False), ("MOVE", "1,5", '"Spam"')]
    imap.calls.clear()
    with pytest.raises(ImapError, match="UIDVALIDITY"):
        conn.move("INBOX", 8, [1], "Spam")
    assert len(imap.calls) == 1
    imap.capabilities = ("IMAP4REV1",)
    with pytest.raises(ImapError, match="does not support"):
        conn.move("INBOX", 7, [1], "Spam")


# --- quarantine of archived messages ---


def test_message_moved_to_spam_by_the_user_leaves_the_archive(strato, mailbox, fetch, tmp_path, state):
    mailbox.add_message("INBOX", 1, mail("bob@x.de", body="Kaffeefahrt"))
    fetch(strato)
    user_moves(mailbox, "INBOX", 1, "Spam", 9)
    assert fetch(strato).quarantined == 1
    assert fetch(strato).quarantined == 0
    assert [n.split("/")[0] for n in emls(strato)] == [".spam"]
    assert not list(strato.target_dir.rglob("*.pdf"))
    assert "0 messages" in (strato.target_dir / "index.html").read_text()
    with SearchIndex(tmp_path / "state" / search.INDEX_NAME) as index:
        assert index.search("Kaffeefahrt").total == 0
    with state() as s:
        assert s.quarantine_size() == 1 and s.summary()[0].saved == 0

    user_moves(mailbox, "Spam", 9, "INBOX", 2)
    assert fetch(strato).new == 1
    assert [n.split("/")[0] for n in emls(strato)] == ["INBOX"]
    with SearchIndex(tmp_path / "state" / search.INDEX_NAME) as index:
        assert index.search("Kaffeefahrt").total == 1


def test_quarantine_expires_and_message_can_still_return(strato, mailbox, fetch, state):
    mailbox.add_message("INBOX", 1, mail("bob@x.de"))
    fetch(strato)
    user_moves(mailbox, "INBOX", 1, "Spam", 9)
    fetch(strato)
    now = datetime.now(timezone.utc)
    with state() as s:
        assert spam.purge_quarantine(s, now + timedelta(days=29)) == 0
        assert spam.purge_quarantine(s, now + timedelta(days=31)) == 1
    assert emls(strato) == []
    fetch(strato)
    user_moves(mailbox, "Spam", 9, "INBOX", 2)
    assert fetch(strato).new == 1


@pytest.mark.parametrize(
    "in_spam",
    [mail("evil@x.de"), mail("bob@x.de").replace(b"10:30:00", b"11:00:00")],
    ids=["other sender", "other date"],
)
def test_forged_message_id_removes_nothing(strato, mailbox, fetch, in_spam):
    mailbox.add_message("INBOX", 1, mail("bob@x.de"))
    fetch(strato)
    mailbox.folders["INBOX"]["messages"].clear()
    mailbox.add_message("Spam", 1, in_spam)
    assert fetch(strato).quarantined == 0 and len(emls(strato)) == 1


def test_second_copy_in_spam_removes_nothing(strato, mailbox, fetch):
    mailbox.add_message("INBOX", 1, mail("bob@x.de"))
    mailbox.add_message("Spam", 1, mail("bob@x.de"))
    fetch(strato)
    assert fetch(strato).quarantined == 0 and len(emls(strato)) == 1


def test_no_quarantine_unless_configured(strato, mailbox, fetch):
    mailbox.add_message("INBOX", 1, mail("bob@x.de"))
    fetch(strato)
    user_moves(mailbox, "INBOX", 1, "Spam", 9)
    fetch(replace(strato, sync_spam=False))
    assert [n.split("/")[0] for n in emls(strato)] == ["INBOX"]


# --- warnings ---


def test_warning_in_index_search_and_pdf(strato, mailbox, fetch, out, tmp_path):
    html = '<a href="https://evil.example">Zur Zahlung</a>'
    extra = "Content-Type: text/html\r\n"
    mailbox.add_message("INBOX", 1, mail("a@x.de", 1, NONE, extra, html))
    mailbox.add_message("INBOX", 2, mail("b@x.de", 2, PASSED, extra, html))
    fetch(strato)

    def links():
        result = {}
        for path in strato.target_dir.rglob("*.pdf"):
            reader = PdfReader(path)
            text = reader.pages[0].extract_text()
            result[path.stem[-1]] = ("Suspicious message" in text, "/Annots" in reader.pages[0])
        return result

    assert links() == {"1": (True, False), "2": (False, True)}
    assert (strato.target_dir / "index.html").read_text().count("data-suspicious>") == 1

    def hits(**filters):
        with SearchIndex(tmp_path / "state" / search.INDEX_NAME) as index:
            return index.search("Zahlung", Filters(**filters)).total

    assert (hits(), hits(suspicious=True)) == (2, 1)

    # A change of the trusted senders updates everything that is already archived.
    trusting = replace(strato, trusted_senders=("a@x.de",))
    assert rebuild_account(trusting, tmp_path / "state", out).archive.pdf_created == 1
    assert links() == {"1": (False, True), "2": (False, True)}
    assert hits(suspicious=True) == 0


def test_links_cannot_be_forced_by_styles(tmp_path):
    body = (
        "<style>p { -weasy-link: url(https://evil.example) !important }</style>"
        '<p style="-weasy-link: url(https://evil.example) !important">Klick</p>'
        '<svg xmlns:xlink="http://www.w3.org/1999/xlink"><a xlink:href="https://evil.example"><text y="9">x</text></a></svg>'
    )
    target = tmp_path / "x.pdf"
    render_pdf(mail("a@x.de", extra="Content-Type: text/html\r\n", body=body), target, "reason")
    assert b"evil.example" not in target.read_bytes()
    assert "/Annots" not in PdfReader(target).pages[0]


def test_command_line(tmp_path, server, out, capsys):
    config_dir = setup_config(tmp_path)
    path = config_dir / "accounts" / "test.toml"
    path.write_text(path.read_text() + 'move_spam = true\nexclude_folders = ["Spam"]\n')
    assert main(["--config-dir", str(config_dir), "spam"]) == 0
    server.add_folder("INBOX")
    server.add_folder("Spam")
    server.add_message("INBOX", 1, mail(PHISH, subject="Sperrung"))
    config = load_config(config_dir)
    fetch_account(config.accounts["test"], config.state_dir, out, connection_factory=server.connect)
    capsys.readouterr()
    assert main(["--config-dir", str(config_dir), "spam"]) == 0
    stdout = capsys.readouterr().out
    assert "Sperrung" in stdout and "long number" in stdout
    assert "1 messages moved to the spam folder, 0 in the local quarantine" in stdout


def test_dry_run_shows_what_would_be_moved(strato, mailbox, fetch, out):
    mailbox.add_message("INBOX", 1, make_message("x", "<n@x>"))
    mailbox.add_message("INBOX", 2, mail(PHISH, 2, subject="Sperrung"))
    result = fetch(strato, dry_run=True)
    assert (result.new, result.spam) == (1, 1)
    assert 'would move to Spam: "STRATO.DE"' in out._stdout.getvalue()
