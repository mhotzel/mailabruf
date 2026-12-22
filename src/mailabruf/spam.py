# SPDX-License-Identifier: GPL-2.0-or-later
"""Spam handling: move spam on the server, take spam out of the local archive.

Moving (``move_spam``) is the only thing mailabruf ever changes on the server.
Nothing is deleted there.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path

from mailabruf import storage
from mailabruf.config import Account
from mailabruf.imap_client import Connection, ConnectionLost, Folder, HeaderInfo, ImapError
from mailabruf.mailinfo import header_text, read_header_bytes
from mailabruf.output import Output
from mailabruf.state import State
from mailabruf.suspicion import Verdict, assess, sender

QUARANTINE_DIR = ".spam"
QUARANTINE_DAYS = 30


def find_spam_folder(account: Account, folders: list[Folder]) -> Folder | None:
    """The configured folder, else the one marked as such by the server, else by name."""
    usable = [f for f in folders if f.selectable]
    if account.spam_folder:
        wanted = account.spam_folder
        return next(
            (f for f in usable if wanted in (f.name, storage.display_name(f.name))), None
        )
    for folder in usable:
        if "\\junk" in {flag.lower() for flag in folder.flags}:
            return folder
    return next((f for f in usable if f.name.lower() in ("spam", "junk")), None)


def move_spam(
    conn: Connection,
    state: State,
    account: Account,
    folder: Folder,
    uidvalidity: int,
    headers: dict[int, HeaderInfo],
    spam_folder: Folder,
    out: Output,
    *,
    dry_run: bool = False,
    include_archived: bool = False,
) -> set[int]:
    """Move messages that are certainly spam; return their UIDs.

    Messages that came back after having been moved are never touched again, nor
    are, unless ``include_archived``, any messages that are already known.
    """
    kept_by_user = state.moved_ids()
    found: dict[int, tuple[HeaderInfo, Verdict]] = {}
    for uid, info in headers.items():
        # Without a Message-ID a message that was moved back could not be recognized.
        if not info.message_id or info.message_id in kept_by_user:
            continue
        if not include_archived and state.has_message_id(info.message_id):
            continue
        verdict = assess(info.raw, account)
        if verdict.certain:
            found[uid] = (info, verdict)
    if not found:
        return set()

    target = storage.display_name(spam_folder.name)
    if dry_run:
        for info, verdict in found.values():
            out.info(f"[{account.name}] would move to {target}: {_describe(info, verdict)}")
        return set(found)

    for info, verdict in found.values():
        message = BytesHeaderParser(policy=policy.default).parsebytes(info.raw)
        state.begin_move(
            info.message_id,
            header_text(message, "From"), header_text(message, "Subject"), verdict.text,
        )
    problem = None
    try:
        conn.move(folder.name, uidvalidity, sorted(found), spam_folder.name)
    except ConnectionLost:
        raise  # outcome unknown: the entries stay unconfirmed and the next run tries again
    except ImapError as exc:
        problem = str(exc)
    conn.examine(folder.name)  # read-only again
    remaining = set(conn.search_uids()) & set(found)
    moved = set(found) - remaining
    for uid, (info, verdict) in found.items():
        if uid in moved:
            state.confirm_move(info.message_id)
            out.info(f"[{account.name}] moved to {target}: {_describe(info, verdict)}")
        else:
            state.cancel_move(info.message_id)
    if remaining:
        out.warning(
            f"[{account.name}] {len(remaining)} spam messages could not be moved to {target}: "
            f"{problem or 'still in the folder'}"
        )
    return moved


def _describe(info: HeaderInfo, verdict: Verdict) -> str:
    message = BytesHeaderParser(policy=policy.default).parsebytes(info.raw)
    return (
        f"{storage.printable(header_text(message, 'From'))} | "
        f"{storage.printable(header_text(message, 'Subject'))} ({verdict.text})"
    )


def quarantine_spam(
    conn: Connection,
    state: State,
    account: Account,
    folders: list[Folder],
    spam_folder: Folder,
    out: Output,
) -> int:
    """Take archived messages out of the archive that are now in the spam folder."""
    conn.examine(spam_folder.name)
    headers = conn.fetch_headers(conn.search_uids())
    names = {f.name for f in folders if f.selectable}
    on_server: dict[str, tuple[int, set[int]]] = {}

    def still_elsewhere(message_id: str) -> bool:
        """A second copy, e.g. sent to two addresses, may be spam while the first is not."""
        for folder, uidvalidity, uid in state.locations(message_id):
            if folder == spam_folder.name or folder not in names:
                continue
            if folder not in on_server:
                validity, _ = conn.examine(folder)
                on_server[folder] = (validity, set(conn.search_uids()))
            current_validity, uids = on_server[folder]
            if current_validity == uidvalidity and uid in uids:
                return True
        return False

    count = 0
    for info in headers.values():
        if not info.message_id:
            continue
        for key, path in state.archived(info.message_id):
            eml = Path(path)
            if not eml.exists() or not _same_mail(eml, info.raw):
                continue
            if still_elsewhere(info.message_id):
                continue
            target = storage.unique_path(_quarantine_path(account, eml))
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(eml, target)
            eml.with_suffix(".pdf").unlink(missing_ok=True)
            state.quarantine(key, str(target))
            count += 1
            out.detail(f"[{account.name}] quarantined {target}")
    return count


def _quarantine_path(account: Account, eml: Path) -> Path:
    try:
        relative = eml.relative_to(account.target_dir)
    except ValueError:
        relative = Path(eml.name)
    return account.target_dir / QUARANTINE_DIR / relative


def _same_mail(eml: Path, header: bytes) -> bool:
    """The Message-ID can be forged, so sender and date have to match as well."""
    parser = BytesHeaderParser(policy=policy.default)
    ours, theirs = parser.parsebytes(read_header_bytes(eml)), parser.parsebytes(header)
    return sender(ours) == sender(theirs) and (
        header_text(ours, "Date") == header_text(theirs, "Date")
    )


def release(state: State, message_id: str) -> bool:
    """Forget a quarantined message, because it is downloaded again."""
    rows = state.quarantined(message_id)
    for key, path in rows:
        if path:
            Path(path).unlink(missing_ok=True)
        state.release(key)
    return bool(rows)


def purge_quarantine(state: State, now: datetime | None = None) -> int:
    limit = (now or datetime.now(timezone.utc)) - timedelta(days=QUARANTINE_DAYS)
    expired = state.expired_quarantine(limit)
    for key, path in expired:
        Path(path).unlink(missing_ok=True)
        state.clear_path(key)
    return len(expired)
