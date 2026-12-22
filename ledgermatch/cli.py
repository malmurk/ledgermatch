"""The command line: the same operations as the web pages, for scripts and for month-end jobs."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import signal
import sys
import threading
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import Connection

from ledgermatch.database import Database
from ledgermatch.domain.errors import ImportRefused, LedgermatchError
from ledgermatch.domain.month_end import Month
from ledgermatch.domain.roles import Actor, Role
from ledgermatch.importers.camt053 import read_camt053
from ledgermatch.importers.csv_statement import ColumnProfile, read_csv_statement
from ledgermatch.importers.invoices import read_invoices
from ledgermatch.services import (
    imports,
    ledger,
    matching,
    month_end,
    proof,
    review,
    sign_in,
    users,
)
from ledgermatch.settings import Settings, load_settings

if TYPE_CHECKING:
    from ledgermatch.web.site import Site

type Command = Callable[[Connection, Actor, argparse.Namespace, Settings], None]


def _read_file(path: Path, settings: Settings) -> bytes:
    if not path.is_file():
        raise ImportRefused(f"There is no file {path}")
    if path.stat().st_size > settings.max_file_bytes:
        raise ImportRefused(f"{path.name} is larger than {settings.max_file_bytes:,} bytes")
    return path.read_bytes()


# One function per command


def add_user(conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings) -> None:
    users.add_user(conn, actor, args.name, Role(args.role))
    print(f"Added {args.name} as {args.role}")


def add_account(
    conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings
) -> None:
    imports.add_bank_account(conn, actor, args.name, args.number, args.currency)
    print(f"Added bank account {args.name}")


def save_profile(
    conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings
) -> None:
    raw = json.loads(_read_file(args.file, settings))
    try:
        profile = ColumnProfile(**raw)
    except TypeError as error:
        raise ImportRefused(f"The profile is not complete: {error}") from None
    imports.save_profile(conn, actor, args.name, profile)
    print(f"Saved column profile {args.name}")


def import_statement(
    conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings
) -> None:
    data = _read_file(args.file, settings)
    if args.file.suffix.lower() == ".xml":
        statements = read_camt053(data, max_rows=settings.max_rows)
    else:
        if not args.profile:
            raise ImportRefused("A CSV statement needs --profile")
        account = imports.find_bank_account(conn, args.account)
        profile = imports.get_profile(conn, actor, args.profile)
        statements = [
            read_csv_statement(
                data, profile, account.currency, max_rows=settings.max_rows,
                opening=args.opening, closing=args.closing,
            )
        ]  # fmt: skip
    for statement in statements:
        done = imports.import_statement(conn, actor, args.account, statement, args.file.name)
        print(f"{done.new} new lines, {done.already_there} were there already")
        print(f"Checked: opens at {statement.opening}, closes at {statement.closing}")


def import_invoices(
    conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings
) -> None:
    rows = read_invoices(
        _read_file(args.file, settings), args.file.name, max_rows=settings.max_rows
    )
    done = imports.import_invoices(conn, actor, rows, args.file.name)
    print(f"{done.new} new invoices, {done.already_there} were there already")


def match(database: Database, args: argparse.Namespace, settings: Settings) -> None:
    with database.reading() as conn:
        actor = users.get_actor(conn, args.user)
    done = matching.run_matching(database, actor, args.account, settings.matching)
    print(f"{done.automatic} lines matched automatically")
    print(f"{done.review} lines wait for a person, see: queue")
    print(f"{done.exceptions} lines have no answer, see: exceptions")


def queue(conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings) -> None:
    for item in review.list_queue(conn, actor, args.account, limit=args.limit):
        amounts = ", ".join(f"{x.booked_on} {x.amount} {x.payer}" for x in item.lines)
        print(f"#{item.id} [{item.status}, {item.confidence}] {item.rule}: {amounts}")
        for part in item.allocations:
            number = item.invoice_numbers.get(part.invoice_id or 0, "")
            print(f"    {part.amount} to {part.account.value} {number}".rstrip())
        for note in item.evidence:
            print(f"    - {note}")


def exceptions(
    conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings
) -> None:
    for item in review.list_exceptions(conn, actor, args.account, limit=args.limit):
        line = item.line
        print(f"line {line.id}: {line.booked_on} {line.amount} {line.payer} {line.text}".rstrip())
        print(f"    {item.reason} {item.next_step}")


def put_forward(
    conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings
) -> None:
    review.put_forward(conn, actor, args.match)
    print(f"Match {args.match} waits for an approver")


def approve(conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings) -> None:
    review.approve(conn, actor, args.match)
    print(f"Match {args.match} is in the ledger")


def reject(conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings) -> None:
    review.reject(conn, actor, args.match, args.reason)
    print(f"Match {args.match} is rejected")


def undo(conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings) -> None:
    review.undo(conn, actor, args.match, args.reason)
    print(f"Match {args.match} is undone with a reversal")


def check(conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings) -> None:
    result = ledger.check_ledger(conn, actor)
    for debits, credits in result.totals.values():
        print(f"Debits {debits}, credits {credits}")
    problems = result.problems + proof.check_against_audit(conn, actor)
    if problems:
        raise LedgermatchError("; ".join(problems))
    print("The ledger balances and the audit trail is intact")


def report(conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings) -> None:
    from ledgermatch.exports.pdf import report_to_pdf
    from ledgermatch.exports.xlsx import report_to_xlsx

    result = month_end.build_report(conn, actor, args.account, Month.parse(args.month))
    for words, amount in result.rows():
        print(f"{words:34}{amount!s:>20}")
    print(f"{len(result.unmatched_items)} unmatched lines")
    print("; ".join(result.problems()) or "The report balances")
    if args.pdf:
        args.pdf.write_bytes(report_to_pdf(result))
    if args.xlsx:
        args.xlsx.write_bytes(report_to_xlsx(result))


def lock(conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings) -> None:
    month_end.lock_month(conn, actor, Month.parse(args.month))
    print(f"{args.month} is locked")


def ask_to_reopen(
    conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings
) -> None:
    month_end.ask_to_reopen(conn, actor, Month.parse(args.month), args.reason)
    print(f"{args.month} stays locked until another approver confirms with: reopen")


def reopen(conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings) -> None:
    month_end.reopen_month(conn, actor, Month.parse(args.month))
    print(f"{args.month} is open again")


def reset_password(
    conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings
) -> None:
    link = sign_in.reset_password(conn, actor, args.name)
    print(
        f"Give {args.name} this address on your site. It works once, for {sign_in.LINK_HOURS} hours:"
    )
    print(f"/set-password?link={link}")


def set_password(
    conn: Connection, actor: Actor, args: argparse.Namespace, settings: Settings
) -> None:
    password = os.environ.get("LEDGERMATCH_NEW_PASSWORD") or getpass.getpass("New password: ")
    sign_in.set_password(conn, actor, password)
    print(f"{actor.name} can sign in with the new password")


# The web pages


def run_demo(args: argparse.Namespace) -> int:
    from ledgermatch.demo import Demo, demo_folder

    if args.minutes < 1:
        raise LedgermatchError("--minutes is at least 1")
    with demo_folder() as folder:
        demo = Demo(folder, args.minutes, secure=args.https)
        stop = threading.Event()
        threading.Thread(target=demo.keep_fresh, args=(stop,), daemon=True).start()
        try:
            return _run_site(demo.site, args)
        finally:
            stop.set()
            demo.close()


def serve(args: argparse.Namespace, database: Database) -> int:
    from ledgermatch.web.site import Site

    database.upgrade()
    return _run_site(Site(database, load_settings(args.settings), secure=args.https), args)


def _run_site(site: Site, args: argparse.Namespace) -> int:
    import uvicorn

    from ledgermatch.web.app import create_app

    if "*" in args.proxy:
        raise LedgermatchError(
            "--proxy * would believe everybody about their address. Name the proxy itself"
        )
    print(f"Ledgermatch is on http://{args.host}:{args.port}  (Ctrl+C stops it)", flush=True)
    if not args.proxy:
        print(
            "Warning: --proxy is not set. That is right if browsers connect to this program "
            "directly. Behind a proxy all visitors would count as one address and share its "
            "limits: set --proxy (or LEDGERMATCH_PROXY) to the address of the proxy.",
            file=sys.stderr, flush=True,
        )  # fmt: skip
    # Without this a stop by the host ends the program before the demo removed its files.
    before = signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        uvicorn.run(
            create_app(site), host=args.host, port=args.port, log_level="warning",
            server_header=False, proxy_headers=bool(args.proxy),
            forwarded_allow_ips=args.proxy or None,
        )  # fmt: skip
    finally:
        signal.signal(signal.SIGTERM, before)
        site.database.engine.dispose()
    return 0


# The parser


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ledgermatch", description=__doc__)
    default_url = os.environ.get("LEDGERMATCH_DATABASE_URL", "sqlite:///ledgermatch.db")
    parser.add_argument("--database", default=default_url, help="SQLite or PostgreSQL URL")
    parser.add_argument("--settings", type=Path, default=Path("ledgermatch.toml"))
    parser.add_argument("--as", dest="user", default=os.environ.get("LEDGERMATCH_USER", ""))
    commands = parser.add_subparsers(dest="command", required=True)

    def command(
        run: Command, name: str, help_text: str, *arguments: str
    ) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        for argument in arguments:
            sub.add_argument(argument)
        sub.set_defaults(run=run)
        return sub

    init = commands.add_parser("init", help="create the tables and the first administrator")
    init.add_argument("administrator")
    bench = commands.add_parser("bench", help="run the benchmark")
    bench.add_argument("--seed", type=int, default=7)
    bench.add_argument("--size", type=int, default=10_000)

    user = command(add_user, "add-user", "add a person", "name")
    user.add_argument("role", choices=[role.value for role in Role])
    command(add_account, "add-account", "add a bank account", "name", "number", "currency")
    profile = command(save_profile, "save-profile", "store a CSV column profile", "name")
    profile.add_argument("file", type=Path)
    statement = command(import_statement, "import-statement", "import CSV or camt.053", "account")
    statement.add_argument("file", type=Path)
    statement.add_argument("--profile")
    statement.add_argument("--opening", type=Decimal)
    statement.add_argument("--closing", type=Decimal)
    invoice = command(import_invoices, "import-invoices", "import CSV or XLSX")
    invoice.add_argument("file", type=Path)
    commands.add_parser("match", help="run the rules over all waiting lines").add_argument(
        "account"
    )
    for run, name, help_text in (
        (queue, "queue", "proposals that wait for a person"),
        (exceptions, "exceptions", "lines without an answer, with the reason"),
    ):
        command(run, name, help_text, "account").add_argument("--limit", type=int, default=50)
    for run, name, help_text in (
        (put_forward, "put-forward", "pass a suggestion on to an approver"),
        (approve, "approve", "post a proposal to the ledger"),
        (reject, "reject", "say no to a proposal"),
        (undo, "undo", "cancel a posted match"),
    ):
        sub = command(run, name, help_text)
        sub.add_argument("match", type=int)
        if name in ("reject", "undo"):
            sub.add_argument("reason")
    command(check, "check", "prove the ledger and the audit trail")
    month = command(report, "report", "the month-end report", "account", "month")
    month.add_argument("--pdf", type=Path)
    month.add_argument("--xlsx", type=Path)
    command(lock, "lock", "close a month", "month")
    command(ask_to_reopen, "ask-to-reopen", "first step: say why", "month", "reason")
    command(reopen, "reopen", "second step, by another approver", "month")
    command(set_password, "set-password", "set your own password for the web pages")
    command(reset_password, "reset-password", "make a link to choose a password", "name")
    for name, help_text in (
        ("demo", "start the web pages with made-up data"),
        ("serve", "start the web pages on your own database"),
    ):
        web = commands.add_parser(name, help=help_text)
        web.add_argument("--host", default="127.0.0.1")
        web.add_argument("--port", type=int, default=4320)
        web.add_argument(
            "--https", action="store_true", default=bool(os.environ.get("LEDGERMATCH_HTTPS")),
            help="the pages stand behind HTTPS, so send the cookie only there",
        )  # fmt: skip
        web.add_argument(
            "--proxy", default=os.environ.get("LEDGERMATCH_PROXY", ""),
            help="address of the proxy whose X-Forwarded-For header is believed",
        )  # fmt: skip
        if name == "demo":
            web.add_argument(
                "--minutes",
                type=int,
                default=60,
                help="books of a visitor go after so long without a click",
            )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Returns 0 if everything went well, 1 if the operation was refused."""
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    args = _build_parser().parse_args(argv)
    if args.command == "bench":
        from ledgermatch.bench.run import print_benchmark

        return print_benchmark(args.seed, args.size)
    if args.command == "demo":
        try:
            return run_demo(args)
        except LedgermatchError as error:
            print(f"Refused: {error}", file=sys.stderr)
            return 1
    database = Database(args.database)
    try:
        if args.command == "serve":
            return serve(args, database)
        if args.command == "init":
            database.upgrade()
            with database.writing() as conn:
                users.add_first_administrator(conn, args.administrator)
            print(f"Ready. {args.administrator} is the first administrator")
            return 0
        settings = load_settings(args.settings)
        if args.command == "match":
            match(database, args, settings)
            return 0
        with database.writing() as conn:
            args.run(conn, users.get_actor(conn, args.user), args, settings)
        return 0
    except LedgermatchError as error:
        print(f"Refused: {error}", file=sys.stderr)
        return 1
    finally:
        database.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
