# SPDX-License-Identifier: GPL-2.0-or-later
"""Plain text of a message and its attachments for the full-text search."""

from __future__ import annotations

import io
import re
import subprocess
import unicodedata
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from email import policy
from email.message import Message
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import PurePath
from typing import IO
from xml.etree import ElementTree

from mailabruf.mailinfo import address_text, header_text

# Upper limits, so that a single odd attachment cannot blow up index or memory.
MAX_TEXT_CHARS = 5_000_000
_MAX_XML_BYTES = 500 * 1024 * 1024
_PDFTOTEXT_TIMEOUT = 60

# Soft hyphens, zero-width characters, byte order mark: would split words invisibly.
_INVISIBLE = re.compile("[\u00ad\u034f\u200b-\u200f\u2060\ufeff]")
_SPACE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")

_BLOCK_TAGS = frozenset(
    "address article blockquote br dd div dl dt footer h1 h2 h3 h4 h5 h6 header hr li "
    "ol option p pre section table td th title tr ul".split()
)
_HIDDEN_TAGS = frozenset(("script", "style", "title"))

# Members of Office files that contain text.
_OFFICE_MEMBERS = {
    ".docx": re.compile(r"word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml"),
    ".xlsx": re.compile(r"xl/(workbook|sharedStrings|worksheets/[^/]+)\.xml"),
    ".pptx": re.compile(r"ppt/(slides|notesSlides)/[^/]+\.xml"),
}
_OFFICE_MEMBERS[".docm"] = _OFFICE_MEMBERS[".docx"]
_OFFICE_MEMBERS[".xlsm"] = _OFFICE_MEMBERS[".xlsx"]
_OFFICE_MEMBERS[".pptm"] = _OFFICE_MEMBERS[".pptx"]
_OFFICE_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
}


class PdfToTextMissing(Exception):
    """The program pdftotext (Poppler) is not installed."""


@dataclass(frozen=True)
class Attachment:
    name: str
    text: str


@dataclass
class MailText:
    body: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    # Attachments whose text could not be read, with the reason.
    problems: list[str] = field(default_factory=list)
    pdftotext_missing: bool = False


def normalize(text: str) -> str:
    """Single line, composed umlauts, no control or invisible characters."""
    text = unicodedata.normalize("NFKC", _INVISIBLE.sub("", text))
    text = _SPACE.sub(" ", text).strip()
    return text.encode("utf-8", "replace").decode("utf-8")


def extract(data: bytes) -> MailText:
    message = BytesParser(policy=policy.default).parsebytes(data)
    result = MailText()
    body: list[str] = []
    for part in _leaf_parts(message, body):
        name = _filename(part)
        content_type = part.get_content_type()
        is_attachment = name or part.get_content_disposition() == "attachment"
        if not is_attachment:
            if content_type in ("text/plain", "text/html"):
                body.append(_part_text(part))
            continue
        name = normalize(name) or "(unnamed)"
        try:
            text = _attachment_text(name, part)
        except PdfToTextMissing:
            result.pdftotext_missing = True
            text = ""
        except Exception as exc:  # damaged or encrypted files, unexpected structures
            result.problems.append(f"{name}: {type(exc).__name__}: {exc}")
            text = ""
        result.attachments.append(Attachment(name, normalize(text[:MAX_TEXT_CHARS])))
    result.body = normalize("\n".join(body)[:MAX_TEXT_CHARS])
    return result


def _leaf_parts(message: Message, body: list[str]) -> Iterator[Message]:
    """All parts with content; of multipart/alternative only the best version.

    Headers of forwarded messages are added to ``body``.
    """
    if not message.is_multipart():
        yield message
        return
    parts = [p for p in message.get_payload() if isinstance(p, Message)]
    if message.get_content_type() == "message/rfc822":
        for part in parts:
            body.append(header_text(part, "Subject"))
            body.append(address_text(part, "From", "To", "Cc"))
    elif message.get_content_type() == "multipart/alternative":
        parts = _best_alternative(parts)
    for part in parts:
        yield from _leaf_parts(part, body)


def _best_alternative(parts: list[Message]) -> list[Message]:
    """Drop the plain text version if there is another one that contains text."""
    others = [p for p in parts if p.get_content_type() != "text/plain"]
    for part in others:
        for leaf in part.walk():
            if leaf.get_content_type() == "text/html" and normalize(_part_text(leaf)):
                return others
    return parts


def _filename(part: Message) -> str:
    try:
        return part.get_filename() or ""
    except Exception:  # malformed headers can make the email package raise
        return ""


def _payload(part: Message) -> bytes:
    return part.get_payload(decode=True) or b""


def _part_text(part: Message) -> str:
    text = _decode(_payload(part), part.get_content_charset())
    return html_to_text(text) if part.get_content_type() == "text/html" else text


def _decode(data: bytes, charset: str | None) -> str:
    for candidate in (charset, "utf-8"):
        if candidate:
            try:
                return data.decode(candidate)
            except (LookupError, UnicodeError):
                continue
    return data.decode("cp1252", "replace")


class _TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self._hidden: str | None = None

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = tag
        if tag in _BLOCK_TAGS:
            self.chunks.append(" ")

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        if tag in _BLOCK_TAGS:
            self.chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == self._hidden:
            self._hidden = None
        if tag in _BLOCK_TAGS:
            self.chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._hidden is None:
            self.chunks.append(data)


def html_to_text(document: str) -> str:
    collector = _TextCollector()
    collector.feed(document)
    collector.close()
    return "".join(collector.chunks)


def _attachment_text(name: str, part: Message) -> str:
    content_type = part.get_content_type()
    suffix = PurePath(name).suffix.lower()
    if suffix == ".pdf" or content_type == "application/pdf":
        return pdf_to_text(_payload(part))
    office = suffix if suffix in _OFFICE_MEMBERS else _OFFICE_TYPES.get(content_type)
    if office:
        return office_to_text(_payload(part), office)
    if content_type in ("text/html", "text/plain", "text/csv", "text/calendar"):
        return _part_text(part)
    if suffix in (".txt", ".csv", ".md", ".ics"):
        return _decode(_payload(part), part.get_content_charset())
    return ""


def pdf_to_text(data: bytes) -> str:
    """Text layer of a PDF; empty for scans without one."""
    try:
        process = subprocess.run(
            ["pdftotext", "-q", "-enc", "UTF-8", "-", "-"],
            input=data, capture_output=True, timeout=_PDFTOTEXT_TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise PdfToTextMissing from exc
    if process.returncode != 0 and not process.stdout:
        raise ValueError(f"pdftotext failed with exit code {process.returncode}")
    return process.stdout.decode("utf-8", "replace")


def office_to_text(data: bytes, suffix: str) -> str:
    """Text of a Word, Excel or PowerPoint file (Office Open XML).

    Large workbooks unpack to hundreds of megabytes. The files are therefore read
    as a stream, and only until there is enough text.
    """
    is_excel = suffix.startswith(".xls")
    chunks: list[str] = []
    length = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = [i for i in archive.infolist() if _OFFICE_MEMBERS[suffix].fullmatch(i.filename)]
        # Excel: sheet names and strings first, they matter more than the numbers in the sheets.
        members.sort(key=lambda i: i.filename.startswith("xl/worksheets/"))
        for info in members:
            if info.file_size > _MAX_XML_BYTES:
                raise ValueError(f"{info.filename} is too large")
            with archive.open(info) as stream:
                for chunk in _xlsx_text(stream) if is_excel else _runs_text(stream):
                    chunks.append(chunk)
                    length += len(chunk)
                    if length >= MAX_TEXT_CHARS:
                        return "".join(chunks)
    return "".join(chunks)


def _elements(stream: IO[bytes]) -> Iterator[tuple[str, ElementTree.Element]]:
    """Completely read elements with their local names."""
    for _, element in ElementTree.iterparse(stream):
        yield element.tag.rpartition("}")[2], element


def _runs_text(stream: IO[bytes]) -> Iterator[str]:
    """Word and PowerPoint: words can be split over several runs of a paragraph."""
    for tag, element in _elements(stream):
        if tag == "t":
            yield element.text or ""
        elif tag in ("p", "tab", "br", "tc"):
            yield " "
            element.clear()


def _xlsx_text(stream: IO[bytes]) -> Iterator[str]:
    """Sheet names, strings and numbers; references into the string table are skipped."""
    text: list[str] = []
    for tag, element in _elements(stream):
        if tag == "sheet":
            yield " " + element.get("name", "")
        elif tag == "t":
            text.append(element.text or "")
        elif tag in ("si", "is"):  # may consist of several runs
            yield " " + "".join(text)
            text.clear()
            element.clear()
        elif tag == "c" and element.get("t") != "s":
            yield from (" " + (v.text or "") for v in element if v.tag.endswith("}v"))
        elif tag == "row":
            element.clear()
