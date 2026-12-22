import io
import shutil
import stat
import zipfile
from dataclasses import replace
from email.message import EmailMessage

import pytest
from conftest import make_message
from weasyprint import HTML

from mailabruf import mailtext, results, search
from mailabruf.cli import main
from mailabruf.config import load_config
from mailabruf.fetcher import fetch_account, reindex_account
from mailabruf.search import MARK_END, MARK_START, Filters, SearchError, SearchIndex
from test_cli import setup_config

needs_pdftotext = pytest.mark.skipif(not shutil.which("pdftotext"), reason="pdftotext missing")


def office_file(members: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


DOCX = office_file({
    "word/document.xml": '<w:document xmlns:w="w"><w:p><w:r><w:t>Liefer</w:t></w:r><w:r><w:t>vertrag'
    "</w:t></w:r></w:p><w:p><w:r><w:t>Milch</w:t></w:r></w:p></w:document>",
    "word/styles.xml": '<w:styles xmlns:w="w"><w:t>unsichtbar</w:t></w:styles>',
})
XLSX = office_file({
    "xl/workbook.xml": '<workbook xmlns="x"><sheets><sheet name="Inventar"/></sheets></workbook>',
    "xl/sharedStrings.xml": '<sst xmlns="x"><si><r><t>Kühl</t></r><r><t>regal</t></r></si></sst>',
    "xl/worksheets/sheet1.xml": '<worksheet xmlns="x"><c t="s"><v>7777</v></c><c><v>1234.5</v></c>'
    '<c t="inlineStr"><is><t>Tomaten</t></is></c></worksheet>',
})


def mail(subject="Betreff", body="Text", html=None, attachments=(), message_id="<a@example.org>"):
    message = EmailMessage()
    message["From"] = "Jürgen Müller <jm@example.org>"
    message["To"] = "bob@example.org"
    message["Subject"] = subject
    message["Date"] = "Fri, 16 Oct 2026 10:30:00 +0200"
    message["Message-ID"] = message_id
    message.set_content(body)
    if html:
        message.add_alternative(html, subtype="html")
    for name, data in attachments:
        message.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return message.as_bytes()


def plain(marked: str) -> str:
    return marked.replace(MARK_START, "").replace(MARK_END, "")


@pytest.fixture
def find(account, server, out, tmp_path):
    """Fetch the messages added to the server, then search."""

    def run(query, filters=Filters(), limit=20):
        fetch_account(account, tmp_path / "state", out, connection_factory=server.connect)
        with SearchIndex(tmp_path / "state" / search.INDEX_NAME) as index:
            return index.search(query, filters, limit)

    return run


# --- text extraction ---


def test_normalize():
    assert mailtext.normalize("Ku\u0308hl\u00adtheke\u200b\n\t \x02x\x1b[31m") == "Kühltheke x [31m"
    assert mailtext.normalize("a\udc80b") == "a?b"


def test_html_to_text():
    text = mailtext.html_to_text(
        "<title>T</title><style>p{color:red}</style><p>St<b>ro</b>m</p><p>K&uuml;che</p>"
        "<script>var geheim</script>Ende"
    )
    assert mailtext.normalize(text) == "Strom Küche Ende"


def test_html_version_is_preferred_unless_empty():
    assert mailtext.extract(mail(body="nur text", html="<p>nur html</p>")).body == "nur html"
    assert mailtext.extract(mail(body="nur text", html="<p> </p>")).body == "nur text"


def test_unknown_charset():
    data = make_message("x", body="Grüße").replace(
        b"\r\n\r\n", b"\r\nContent-Type: text/plain; charset=nonsense\r\n\r\n", 1
    )
    assert mailtext.extract(data).body == "Grüße"


def test_forwarded_message_is_included():
    inner = EmailMessage()
    inner["Subject"] = "Weitergeleitet"
    inner["From"] = "carol@example.org"
    inner.set_content("innerer Text")
    outer = EmailMessage()
    outer.set_content("siehe unten")
    outer.add_attachment(inner)
    body = mailtext.extract(outer.as_bytes()).body
    assert body == "siehe unten Weitergeleitet carol@example.org innerer Text"


def test_office_attachments():
    result = mailtext.extract(mail(attachments=[("a.docx", DOCX), ("b.xlsx", XLSX)]))
    assert [a.text for a in result.attachments] == [
        "Liefervertrag Milch", "Inventar Kühlregal 1234.5 Tomaten",
    ]
    assert result.problems == []


def test_large_workbook_is_cut_off_after_the_strings(monkeypatch):
    monkeypatch.setattr(mailtext, "MAX_TEXT_CHARS", 20)
    assert mailtext.normalize(mailtext.office_to_text(XLSX, ".xlsx")) == "Inventar Kühlregal 1234.5"


def test_damaged_attachment_is_reported_but_kept():
    result = mailtext.extract(mail(attachments=[("kaputt.docx", b"no zip"), ("bild.png", b"x")]))
    assert [(a.name, a.text) for a in result.attachments] == [("kaputt.docx", ""), ("bild.png", "")]
    assert len(result.problems) == 1 and "kaputt.docx" in result.problems[0]


@needs_pdftotext
def test_pdf_attachment():
    pdf = HTML(string="<p>Angebot Kühltheke</p>").write_pdf()
    result = mailtext.extract(mail(attachments=[("angebot.pdf", pdf)]))
    assert result.attachments[0].text == "Angebot Kühltheke"


@needs_pdftotext
def test_damaged_pdf_is_reported():
    assert len(mailtext.extract(mail(attachments=[("x.pdf", b"broken")])).problems) == 1


# --- index and search ---


def test_finds_parts_of_words_without_case_and_accents(server, find):
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail("Stromrechnung", "Die neue KÜHLTHEKE"))
    for query in ("rechnung", "kühltheke", "kuhlth", "strom theke", '"neue kühl"', "Müller"):
        assert find(query).total == 1, query
    for query in ("strom gas", '"kühltheke neue"'):
        assert find(query).total == 0, query


def test_special_characters_are_no_query_syntax(server, find):
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail(body="Preis (netto): 100* NOT body:x"))
    for query in ("(netto):", "100*", "NOT", "body:x", "preis AND"):
        find(query)
    assert find("(netto):").total == 1
    assert find("100*").total == 1
    assert find('"unclosed').total == 0


def test_short_terms(server, find):
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail("Dorfladen eG"))
    result = find("eG Dorfladen")
    assert (result.total, result.ignored_terms) == (1, ["eG"])
    with pytest.raises(SearchError, match="at least 3"):
        find("eG")


def test_subject_ranks_first_and_limit(server, find):
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail("Anderes", "Inventur", message_id="<1@x>"))
    server.add_message("INBOX", 2, mail("Inventur", "Anderes", message_id="<2@x>"))
    result = find("inventur", limit=1)
    assert result.total == 2
    assert [plain(h.subject) for h in result.hits] == ["Inventur"]
    assert result.hits[0].subject == f"{MARK_START}Inventur{MARK_END}"


def test_filters(server, find):
    server.add_folder("Bestellungen")
    server.add_folder("Bestellungen/Zendure")
    server.add_folder("BestellungenAlt")
    for uid, folder in enumerate(server.folders, 1):
        server.add_message(folder, uid, mail("Akku", message_id=f"<{uid}@x>"))
    assert find("akku", Filters(folder="bestellungen")).total == 2
    assert find("akku", Filters(folder="Bestellungen/Zendure")).total == 1
    assert find("akku", Filters(sender="JURGEN")).total == 3
    assert find("akku", Filters(sender="alice")).total == 0
    assert find("akku", Filters(account="test")).total == 3
    assert find("akku", Filters(account="other")).total == 0
    day = f"{find('akku').hits[0].received:%Y-%m-%d}"
    assert find("akku", Filters(since=day, until=day)).total == 3
    assert find("akku", Filters(since="2999-01-01")).total == 0
    assert find("akku", Filters(until="1999-01-01")).total == 0


def test_attachment_hit_names_the_file(server, find):
    server.add_folder("INBOX")
    server.add_message(
        "INBOX", 1, mail(attachments=[("a.docx", DOCX), ("Bestand.xlsx", XLSX)])
    )
    hit = find("kühlregal").hits[0]
    assert hit.attachment == "Bestand.xlsx"
    assert f"{MARK_START}Kühlregal{MARK_END}" in hit.snippet
    assert plain(find("bestand").hits[0].attachment) == "Bestand.xlsx"


def test_snippet_shows_passage_with_most_terms():
    def m(word):
        return f"{MARK_START}{word}{MARK_END}"

    text = f"{m('eins')} {'x ' * 300}{m('eins')} und {m('zwei')} {'y ' * 300}"
    snippet = search.make_snippet(text)
    assert f"{m('eins')} und {m('zwei')}" in snippet
    assert snippet.startswith("…") and snippet.endswith("…")
    assert snippet.count(MARK_START) == snippet.count(MARK_END)


def test_index_is_incremental_private_and_drops_deleted(account, server, out, tmp_path, monkeypatch):
    def fetch():
        return fetch_account(account, tmp_path / "state", out, connection_factory=server.connect)

    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail("eins", message_id="<1@x>"))
    server.add_message("INBOX", 2, mail("zwei", message_id="<2@x>"))
    assert fetch().indexed == 2
    assert fetch().indexed == 0
    path = tmp_path / "state" / search.INDEX_NAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    next(account.target_dir.rglob("*_1.eml")).unlink()
    fetch()
    with SearchIndex(path) as index:
        assert index.count() == 1
        assert index.search("eins").total == 0

    # A new schema version discards the old index, the next run fills it again.
    monkeypatch.setattr(search, "_SCHEMA_VERSION", 99)
    assert fetch().indexed == 1


def test_reindex_keeps_other_accounts(account, server, out, tmp_path):
    state_dir = tmp_path / "state"
    other = replace(account, name="other", target_dir=tmp_path / "other")
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail())
    for a in (account, other):
        fetch_account(a, state_dir, out, connection_factory=server.connect)
    assert reindex_account(account, state_dir, out).indexed == 1
    with SearchIndex(state_dir / search.INDEX_NAME) as index:
        assert index.search("betreff").total == 2


def test_missing_pdftotext_is_reported(account, server, out, tmp_path, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("pdftotext")

    monkeypatch.setattr(mailtext.subprocess, "run", missing)
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail(attachments=[("x.pdf", b"%PDF")]))
    result = fetch_account(account, tmp_path / "state", out, connection_factory=server.connect)
    assert result.indexed == 1 and not result.error
    assert "pdftotext not found" in out._stderr.getvalue()


def test_failed_extraction_keeps_message_findable(server, find, out, monkeypatch):
    def broken(data):
        raise RuntimeError("boom")

    monkeypatch.setattr(mailtext, "extract", broken)
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail("Stromrechnung"))
    assert find("rechnung").total == 1
    assert "RuntimeError: boom" in out._stderr.getvalue()


# --- output and command line ---


def test_page_escapes_content(server, find):
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail("<script>alert(1)</script>"))
    page = results.render_page("<b>", find("alert"))
    assert "<script>" not in page and "<b>" not in page
    assert "&lt;script&gt;<mark>alert</mark>(1)" in page


def test_command_line(tmp_path, server, out, capsys, monkeypatch):
    config_dir = setup_config(tmp_path)

    def run(*args):
        code = main(["--config-dir", str(config_dir), *args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    code, _, err = run("search", "rechnung")
    assert code == 1 and "mailabruf reindex" in err

    config = load_config(config_dir)
    server.add_folder("INBOX")
    server.add_message("INBOX", 1, mail("Stromrechnung"))
    fetch_account(config.accounts["test"], config.state_dir, out, connection_factory=server.connect)
    assert run("reindex")[1].startswith("[test] search index: 1 messages")

    code, stdout, _ = run("search", "rechnung", "--konto", "test", "--ordner", "INBOX", "--von", "jm@")
    assert code == 0
    assert "Stromrechnung" in stdout and stdout.endswith("\n1 match\n")
    assert MARK_START not in stdout
    assert run("search", "rechnung", "--bis", "31.12.1999")[1] == "0 matches\n"
    assert run("search", "ab")[0] == 2
    assert run("search", "rechnung", "--konto", "nope")[0] == 2
    with pytest.raises(SystemExit):
        run("search", "rechnung", "--seit", "gestern")

    monkeypatch.setattr(results, "open_page", lambda path: False)
    stdout = run("search", "rechnung", "--open")[1]
    page = config.state_dir / results.PAGE_NAME
    assert str(page) in stdout
    assert "<mark>rechnung</mark>" in page.read_text()
    assert stat.S_IMODE(page.stat().st_mode) == 0o600
