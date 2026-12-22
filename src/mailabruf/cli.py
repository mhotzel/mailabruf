# SPDX-License-Identifier: GPL-2.0-or-later
"""Command line interface."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from mailabruf import __version__, results, search, storage
from mailabruf.config import Config, ConfigError, default_config_dir, load_config
from mailabruf.fetcher import (
    AccountResult,
    fetch_account,
    format_counts,
    rebuild_account,
    reindex_account,
)
from mailabruf.imap_client import Connection, ImapError
from mailabruf.output import Output
from mailabruf.state import State

EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_CONFIG = 2
EXIT_INTERRUPTED = 130


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mailabruf",
        description="Download all messages of IMAP mailboxes into local .eml files.",
        epilog="Exit codes: 0 = ok, 1 = some messages, folders or accounts failed, "
        "2 = configuration or usage error.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config-dir",
        type=Path,
        metavar="DIR",
        help=f"configuration directory (default: {default_config_dir()})",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-q", "--quiet", action="store_true", help="print errors only")
    verbosity.add_argument("-v", "--verbose", action="store_true", help="print every message")

    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    fetch = commands.add_parser("fetch", help="download new messages")
    fetch.add_argument("accounts", nargs="*", metavar="ACCOUNT", help="default: all enabled accounts")
    fetch.add_argument("--dry-run", action="store_true", help="only count new messages, save nothing")
    fetch.add_argument(
        "--recheck-inbox",
        action="store_true",
        help="also move spam that is already archived but still in the inbox (needs move_spam)",
    )
    fetch.set_defaults(func=cmd_fetch)

    folders = commands.add_parser("folders", help="list the folders on the server")
    folders.add_argument("account", metavar="ACCOUNT")
    folders.set_defaults(func=cmd_folders)

    render = commands.add_parser(
        "render", help="offline: create missing or failed PDFs, update index.html and search index"
    )
    render.add_argument("accounts", nargs="*", metavar="ACCOUNT", help="default: all enabled accounts")
    render.add_argument("--force", action="store_true", help="re-create all PDFs")
    render.set_defaults(func=cmd_render)

    find = commands.add_parser(
        "search",
        help="full-text search over all saved messages and their attachments",
        description="Finds messages that contain all WORDs, also as part of longer words. "
        "Use '\"two words\"' (with both kinds of quotes) for a phrase.",
    )
    find.add_argument("query", nargs="+", metavar="WORD", help="at least 3 characters")
    find.add_argument("--account", "--konto", metavar="ACCOUNT", help="only this account")
    find.add_argument("--folder", "--ordner", metavar="FOLDER", help="only this folder and its subfolders")
    find.add_argument("--from", "--von", dest="sender", metavar="TEXT", help="sender contains TEXT")
    find.add_argument("--since", "--seit", type=_day, metavar="DAY", help="YYYY-MM-DD or DD.MM.YYYY")
    find.add_argument("--until", "--bis", type=_day, metavar="DAY", help="up to and including DAY")
    find.add_argument("--suspicious", "--verdacht", action="store_true", help="only suspicious messages")
    find.add_argument("--limit", type=_positive, default=20, metavar="N", help="default: %(default)s")
    find.add_argument("--open", action="store_true", help="show the matches in the browser")
    find.set_defaults(func=cmd_search)

    reindex = commands.add_parser("reindex", help="offline: rebuild the search index")
    reindex.add_argument("accounts", nargs="*", metavar="ACCOUNT", help="default: all enabled accounts")
    reindex.set_defaults(func=cmd_reindex)

    spam = commands.add_parser("spam", help="list the messages moved to the spam folder")
    spam.add_argument("accounts", nargs="*", metavar="ACCOUNT", help="default: all enabled accounts")
    spam.set_defaults(func=cmd_spam)

    status = commands.add_parser("status", help="show what has been downloaded so far")
    status.add_argument("accounts", nargs="*", metavar="ACCOUNT", help="default: all enabled accounts")
    status.set_defaults(func=cmd_status)

    check = commands.add_parser("check", help="validate the configuration and test the login")
    check.add_argument("accounts", nargs="*", metavar="ACCOUNT", help="default: all enabled accounts")
    check.set_defaults(func=cmd_check)
    return parser


def _day(text: str) -> str:
    for pattern in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return f"{datetime.strptime(text, pattern):%Y-%m-%d}"
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f"not a date (YYYY-MM-DD or DD.MM.YYYY): {text}")


def _positive(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a positive number: {text}")
    return int(text)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out = Output(quiet=args.quiet, verbose=args.verbose)
    try:
        config = load_config(args.config_dir)
        for warning in config.warnings:
            out.warning(warning)
        return args.func(config, args, out)
    except ConfigError as exc:
        out.error(str(exc))
        return EXIT_CONFIG
    except KeyboardInterrupt:
        out.error("interrupted")
        return EXIT_INTERRUPTED


def cmd_fetch(config: Config, args: argparse.Namespace, out: Output) -> int:
    accounts = config.select(args.accounts)
    if not accounts:
        out.warning("no enabled accounts")
        return EXIT_OK
    failed = False
    suffix = " [dry run]" if args.dry_run else ""
    for account in accounts:
        result = fetch_account(
            account, config.state_dir, out,
            dry_run=args.dry_run, recheck_inbox=args.recheck_inbox,
        )
        if result.locked:
            out.warning(f"[{account.name}] skipped: another mailabruf run is active for this account")
            continue
        if result.error:
            out.error(f"[{account.name}] {result.error}")
            failed = True
            if not result.folders:
                continue
        failed = failed or result.failed
        out.info(
            f"[{account.name}] total: "
            f"{format_counts(result)} "
            f"in {len(result.folders)} folders ({result.seconds:.1f}s){suffix}"
        )
        if result.quarantined:
            out.info(
                f"[{account.name}] {result.quarantined} messages from the spam folder "
                "taken out of the archive"
            )
        _report_archive(result, out)
    return EXIT_PARTIAL if failed else EXIT_OK


def cmd_spam(config: Config, args: argparse.Namespace, out: Output) -> int:
    for account in config.select(args.accounts):
        db_path = config.state_dir / f"{account.name}.sqlite3"
        if not db_path.exists():
            out.info(f"[{account.name}] nothing downloaded yet")
            continue
        with State(db_path) as state:
            moves = state.spam_moves()
            in_quarantine = state.quarantine_size()
        for move in moves:
            moved_at = f"{datetime.fromisoformat(move.moved_at).astimezone():%Y-%m-%d %H:%M}"
            note = "" if move.confirmed else " (unconfirmed)"
            out.info(
                f"[{account.name}] {moved_at}{note}  {storage.printable(move.sender)}\n"
                f"    {storage.printable(move.subject) or '(no subject)'}\n"
                f"    {move.reasons}"
            )
        out.info(
            f"[{account.name}] {len(moves)} messages moved to the spam folder, "
            f"{in_quarantine} in the local quarantine"
        )
    return EXIT_OK


def cmd_render(config: Config, args: argparse.Namespace, out: Output) -> int:
    failed = False
    for account in config.select(args.accounts):
        if not (config.state_dir / f"{account.name}.sqlite3").exists():
            out.info(f"[{account.name}] nothing downloaded yet")
            continue
        result = rebuild_account(account, config.state_dir, out, force=args.force)
        if result.locked:
            out.warning(f"[{account.name}] skipped: another mailabruf run is active for this account")
            continue
        if result.error:
            out.error(f"[{account.name}] {result.error}")
        failed = failed or result.failed
        _report_archive(result, out, always=True)
    return EXIT_PARTIAL if failed else EXIT_OK


def cmd_reindex(config: Config, args: argparse.Namespace, out: Output) -> int:
    failed = False
    for account in config.select(args.accounts):
        if not (config.state_dir / f"{account.name}.sqlite3").exists():
            out.info(f"[{account.name}] nothing downloaded yet")
            continue
        result = reindex_account(account, config.state_dir, out)
        if result.locked:
            out.warning(f"[{account.name}] skipped: another mailabruf run is active for this account")
            continue
        if result.error:
            out.error(f"[{account.name}] {result.error}")
            failed = True
            continue
        out.info(f"[{account.name}] search index: {result.indexed} messages ({result.seconds:.1f}s)")
    return EXIT_PARTIAL if failed else EXIT_OK


def cmd_search(config: Config, args: argparse.Namespace, out: Output) -> int:
    if args.account:
        config.select([args.account])  # reject unknown names
    path = config.state_dir / search.INDEX_NAME
    if not path.exists():
        out.error("no search index yet, create it with: mailabruf reindex")
        return EXIT_PARTIAL
    query = " ".join(args.query)
    filters = search.Filters(
        args.account, args.folder, args.sender, args.since, args.until, args.suspicious
    )
    try:
        with search.SearchIndex(path) as index:
            if not index.count():
                out.error("the search index is empty, fill it with: mailabruf reindex")
                return EXIT_PARTIAL
            result = index.search(query, filters, args.limit)
    except search.SearchError as exc:
        out.error(str(exc))
        return EXIT_CONFIG
    except sqlite3.Error as exc:
        out.error(f"search index: {exc}")
        return EXIT_PARTIAL
    if result.ignored_terms:
        out.warning(
            f"ignored, shorter than {search.MIN_TERM_LENGTH} characters: "
            f"{', '.join(result.ignored_terms)}"
        )

    color = sys.stdout.isatty()
    for number, hit in enumerate(result.hits, 1):
        out.info(results.format_hit(number, hit, color) + "\n")
    out.info(results.count_line(result))
    if args.open and result.hits:
        page = results.write_page(config.state_dir, query, result)
        opened = results.open_page(page)
        out.info(f"{'opened' if opened else 'no browser available, open this file'}: {page}")
    return EXIT_OK


def _report_archive(result: AccountResult, out: Output, always: bool = False) -> None:
    archive = result.archive
    if archive is None:
        return
    if archive.pdf_unavailable:
        out.error(f"[{result.name}] {archive.pdf_skipped} PDFs skipped: {archive.pdf_unavailable}")
    line = (
        f"[{result.name}] PDF: {archive.pdf_created} created, {archive.pdf_failed} failed; "
        f"index: {archive.index}"
    )
    if always or archive.pdf_created or archive.pdf_failed:
        out.info(line)
    else:
        out.detail(line)


def cmd_folders(config: Config, args: argparse.Namespace, out: Output) -> int:
    (account,) = config.select([args.account])
    try:
        with Connection(account) as conn:
            folders = conn.list_folders()
    except ImapError as exc:
        out.error(f"[{account.name}] {exc}")
        return EXIT_PARTIAL
    excluded = set(account.exclude_folders)
    for folder in folders:
        display = storage.display_name(folder.name)
        notes = []
        if display != folder.name:
            notes.append(f"raw: {folder.name}")
        if not folder.selectable:
            notes.append("not selectable")
        if folder.name in excluded or display in excluded:
            notes.append("excluded")
        out.info(display + (f"  ({', '.join(notes)})" if notes else ""))
    return EXIT_OK


def cmd_status(config: Config, args: argparse.Namespace, out: Output) -> int:
    for account in config.select(args.accounts):
        db_path = config.state_dir / f"{account.name}.sqlite3"
        if not db_path.exists():
            out.info(f"[{account.name}] nothing downloaded yet (target: {account.target_dir})")
            continue
        with State(db_path) as state:
            rows = state.summary()
        for row in rows:
            out.info(
                f"[{account.name}] {storage.display_name(row.folder)}: {row.saved} saved, "
                f"{row.duplicate} duplicate, last {row.last_fetched}"
            )
        saved = sum(r.saved for r in rows)
        duplicate = sum(r.duplicate for r in rows)
        last = max((r.last_fetched for r in rows if r.last_fetched), default="never")
        out.info(
            f"[{account.name}] total: {saved} saved, {duplicate} duplicate in {len(rows)} folders, "
            f"last {last} (target: {account.target_dir})"
        )
    return EXIT_OK


def cmd_check(config: Config, args: argparse.Namespace, out: Output) -> int:
    failed = False
    for account in config.select(args.accounts):
        try:
            with Connection(account) as conn:
                count = len(conn.list_folders())
        except ImapError as exc:
            out.error(f"[{account.name}] {exc}")
            failed = True
            continue
        out.info(
            f"[{account.name}] ok: logged in to {account.host}:{account.port} as "
            f"{account.username}, {count} folders, target {account.target_dir}"
        )
    return EXIT_PARTIAL if failed else EXIT_OK
