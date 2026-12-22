"""Shows that the tests notice when a protection is missing.

For each protection: copy the project to a temporary folder, remove the protection there,
run its test, and expect the test to fail. The project itself is never changed.

    python scripts/prove_traps.py            all of them
    python scripts/prove_traps.py ledger     only those with this word in the title
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent

type Change = tuple[str, str, str]  # file, text to remove, text to put there

BALANCE_CHECK = (
    "domain/journal.py",
    "        if not difference.is_zero():\n            raise UnbalancedEntry",
    "        if False:\n            raise UnbalancedEntry",
)
SPLIT_TRANSACTION = (
    "services/matching.py",
    "    opens = _take_invoice_amounts(conn, ready)\n",
    '    conn.exec_driver_sql("COMMIT")\n    conn.exec_driver_sql("BEGIN IMMEDIATE")\n'
    "    opens = _take_invoice_amounts(conn, ready)\n",
)

# (what is protected, the test, the changes that remove the protection)
CASES: list[tuple[str, str, list[Change]]] = [
    ("HOST matching: a line has a bounded cost", "test_a_line_that_needs_too_much_work",
     [("domain/effort.py", "        if self.line_steps > self.per_line:", "        if False:")]),
    ("HOST matching: a run has a bounded cost", "test_a_run_that_reaches_its_limit",
     [("domain/effort.py", "        if self.run_steps > self.per_run:", "        if False:")]),
    ("HOST matching: a line given up makes no other certain", "test_giving_up_on_one_line",
     [("domain/matcher.py", " and book.may_be_wanted_by_others(options[0]):", " and False:")]),
    ("HOST own invoice: an approver does not accept it", "test_an_approver_does_not_accept_a_match",
     [("services/review.py", "    if why:\n        raise NotAllowed", "    if False:\n        raise NotAllowed")]),
    ("HOST lock: no false alarm after a reopening", "test_a_question_to_reopen_an_earlier_month",
     [("services/proof.py", "            for lock in expected:\n", "            for lock in expected[-1:]:\n")]),
    ("HOST changed match parts are noticed", "test_a_changed_part_of_a_posted_match",
     [("services/proof.py", "parts.get(row.id) != posted[row.id]", "False")]),
    ("HOST files: a limit on time", "test_a_file_that_takes_too_long",
     [("importers/reader.py", "            timeout=limits.seconds, check=False,", "            check=False,"),
      ("importers/reader.py", "    limit_this_process(limits)\n    try:", "    try:")]),
    ("HOST files: a monster format is refused first", "test_a_monster_number_format",
     [("importers/invoices.py", "                if any(len(piece) > longest for piece in pieces):", "                if False:")]),
    ("HOST demo: books of one's own", "test_nobody_sees_what_another_visitor_writes",
     [("web/shelf.py", "            books = self._books.get(token)\n", "            books = next(iter(self._books.values()), None)\n")]),
    ("HOST demo: the books cookie is protected", "test_the_cookie_of_the_books_is_protected",
     [("web/pages_people.py", "3600,\n            httponly=True, ", "3600,\n            ")]),
    ("HOST demo: one address does not take all places", "test_one_address_cannot_take_all_places",
     [("web/shelf.py", "            if len(theirs) >= self.most_each and", "            if False and")]),
    ("HOST limits: IPv6 counts by network", "test_sign_ins_from_one_ipv6_network",
     [("web/limits.py", "ip_network((found, 64), strict=False)", "found")]),
    ("HOST limits: turns are fair", "test_visitors_take_turns_with_heavy_work",
     [("web/limits.py", "            self._waiting.move_to_end(who)  # the others come first now\n", "")]),
    ("HOST limits: few password checks at once", "test_password_checks_at_once_are_few",
     [("services/sign_in.py", "    with _FEW_AT_ONCE:\n", "    if True:\n")]),
    ("HOST start: leftovers of a killed demo go", "test_a_new_start_removes",
     [("demo.py", "            shutil.rmtree(lock.parent)\n", "            pass\n")]),
    ("TRAP money: no mixed currencies", "test_currencies_never_mix",
     [("domain/money.py", "        if self.currency != other.currency:", "        if False:")]),
    ("TRAP money: Decimal, never float", "test_money_refuses_floats",
     [("domain/money.py", "        if not isinstance(self.amount, Decimal):", "        if False:")]),
    ("TRAP subset-sum stays bounded", "test_subset_sum_on_many_equal_amounts_stays_bounded",
     [("domain/subset_sum.py", "        if steps >= max_steps:", "        if False:")]),
    ("TRAP two reviewers at once: write lock", "test_two_reviewers_accept_the_same_line_at_once",
     [("database.py", '"BEGIN" if reading else "BEGIN IMMEDIATE"', '"BEGIN"')]),
    ("TRAP two reviewers: old page, same proposal", "test_a_decision_on_an_old_page_is_refused",
     [("services/matching.py", '    .where(matches.c.status == bindparam("old_status"))\n', ""),
      ("services/matching.py", "    .where(bank_lines.c.match_id.is_(None))\n    .values(match_id=bindparam", "    .values(match_id=bindparam"),
      ("services/matching.py", "_OPEN_AFTERWARDS >= 0, _OPEN_AFTERWARDS <= invoices", "_OPEN_AFTERWARDS <= invoices")]),
    ("TRAP two reviewers: two answers, one line", "test_two_answers_for_one_line_cannot_both_be_posted",
     [("services/matching.py", "    .where(bank_lines.c.match_id.is_(None))\n    .values(match_id=bindparam", "    .values(match_id=bindparam")]),
    ("TRAP crash leaves nothing half-posted", "test_a_crash_in_the_middle", [SPLIT_TRANSACTION]),
    ("TRAP ledger always balances: entries", "TestAnySequenceOfOperations",
     [BALANCE_CHECK, ("domain/journal.py", "for p in entry.postings)\n    return Entry(EntryKind.REVERSAL",
                      "for p in entry.postings[:-1])\n    return Entry(EntryKind.REVERSAL")]),
    ("TRAP ledger always balances: open amounts", "TestAnySequenceOfOperations",
     [("services/review.py", "            _give_back(conn, part.invoice_id, part.amount.to_minor())", "            pass")]),
    ("TRAP XML entity attack", "test_xml_entity_attack_is_refused",
     [("importers/camt053.py", "from defusedxml import ElementTree\n", "from xml.etree import ElementTree\n"),
      ("importers/camt053.py", "fromstring(data, forbid_dtd=True)", "fromstring(data)")]),
    ("TRAP undo frees the bank line", "test_a_match_posts_balanced_entries_and_an_undo",
     [("services/review.py", ".values(match_id=None)", ".values(match_id=match_id)")]),
    ("TRAP undo frees the invoice", "test_a_match_posts_balanced_entries_and_an_undo",
     [("services/review.py", "            _give_back(conn, part.invoice_id, part.amount.to_minor())", "            pass")]),
    ("two identical payments on one day", "test_overlapping_statements_add_only_the_new_lines",
     [("domain/statement.py", 'f"{content}#{seen[content]}"', "content")]),
    ("the same file twice", "test_the_same_file_twice_adds_nothing",
     [("services/imports.py", "strict=True) if m not in known]", "strict=True)]")]),
    ("statement must add up", "test_a_statement_that_does_not_add_up",
     [("services/imports.py", "    check_adds_up(statement)\n", ""),
      ("services/imports.py", "entries)\n    _check_closing(conn, account, statement)\n", "entries)\n")]),
    ("two equal answers are never picked", "test_two_answers_that_fit_equally_well",
     [("domain/matcher.py", "len(options) == 1 and options[0]", "options[0]")]),
    ("own proposal above the limit", "test_nobody_approves_their_own_proposal",
     [("services/review.py", "    if match.proposed_by == actor.name:", "    if False:"),
      ("services/review.py", "    check_four_eyes(", "    (lambda *a: None)(")]),
    ("role check", "test_every_operation_checks_the_role",
     [("domain/roles.py", "    if permission not in _ALLOWED[role]:", "    if False:")]),
    ("locked month", "test_a_locked_month_rejects_changes",
     [("services/ledger.py", "locked is not None and item.posted_on <= locked", "False")]),
    ("edited audit record", "test_tampering_with_the_audit_trail_is_noticed",
     [("domain/audit.py", "        if record.hash != computed:", "        if False:")]),
    ("append-only tables", "test_the_database_refuses_to_change_the_ledger",
     [("migrations/versions/0001_first_tables.py", "        _forbid_changes(table)\n", "        pass\n")]),
    ("formulas in exports", "test_exports_hold_the_numbers_and_no_formulas",
     [("exports/xlsx.py", 'return "\'" + text if text.startswith(_FORMULA_STARTS) else text', "return text")]),
    ("WEB a session for every page", "test_every_page_needs_a_session",
     [("web/site.py", "    if not token:\n        raise SignInNeeded\n", ""),
      ("web/site.py", "        if session is None:\n            raise SignInNeeded\n",
       "        if session is None:\n            session = Session(Actor('Ana', Role.APPROVER), 1, None)\n")]),
    ("WEB a secret in every form", "test_every_form_needs_its_secret",
     [("web/site.py", "if not isinstance(sent, str) or not hmac", "if False and not hmac")]),
    ("WEB forms from other websites", "test_a_form_from_another_website",
     [("web/site.py", "    if not _from_this_site(request):", "    if False:")]),
    ("WEB limited password tries", "test_wrong_passwords_are_limited",
     [("services/sign_in.py", "    if recent >= most:", "    if False:")]),
    ("WEB cookie flags", "test_the_cookie_is_protected",
     [("web/pages_people.py", "3600,\n        httponly=True, ", "3600,\n        ")]),
    ("WEB sessions stored as hashes", "test_passwords_and_sessions_are_stored",
     [("services/sign_in.py", "    return hashlib.sha256(token.encode()).hexdigest()", "    return token")]),
    ("WEB sessions end", "test_a_session_ends_after_its_hours",
     [("services/sign_in.py", ", sessions.c.expires_at >= _time()", "")]),
    ("WEB no redirect to other sites", "test_sign_in_stays_on_this_site",
     [("web/site.py", "    return path if is_ours else otherwise", "    return path")]),
    ("WEB strict content policy", "test_security_headers_and_no_inline_code",
     [("web/app.py", "script-src 'self'; ", "script-src 'self' 'unsafe-inline'; ")]),
    ("WEB bank text is escaped", "test_bank_text_is_shown_as_text",
     [("web/templates/lines.html", "<span>{{ line.text }}</span>", "<span>{{ line.text|safe }}</span>")]),
    ("WEB an upload has one owner", "test_an_upload_belongs_to_one_person",
     [("services/uploads.py", "    mine = (uploads.c.id == upload_id, uploads.c.user_id == who.user_id)\n    row", "    mine = (uploads.c.id == upload_id,)\n    row")]),
    ("WEB upload size, rows and number", "test_uploads_have_limits",
     [("web/app.py", "            if seen > most:", "            if False:")]),
    ("WEB lock needs the month typed", "test_the_lock_says_what_it_does",
     [("web/pages_books.py", '    if text(form, "confirm") != str(wanted):', "    if False:")]),
    ("ATTACK lock a month that has not ended", "test_only_the_next_month_that_has_ended",
     [("services/month_end.py", "    if refusal:\n", "    if False:\n")]),
    ("ATTACK reopen a month alone", "test_a_locked_month_is_reopened_by_two",
     [("services/month_end.py", "    check_four_eyes(lock.asked_by", "    (lambda *a: None)(lock.asked_by")]),
    ("ATTACK approver manages accounts", "test_an_approver_cannot_become_somebody_else",
     [("domain/roles.py", "Permission.UNDO, Permission.LOCK}", "Permission.UNDO, Permission.LOCK, Permission.MANAGE_USERS}")]),
    ("ATTACK password link used twice", "test_a_reset_gives_a_link_that_works_once",
     [("services/sign_in.py", "    conn.execute(delete(password_links).where(password_links.c.user_id == user_id))\n    audit_log", "    audit_log")]),
    ("ATTACK workbook of empty rows", "test_empty_rows_and_cells_count_too",
     [("importers/csv_statement.py", "            if number > max_rows:", "            if False:")]),
    ("ATTACK workbook of many cells", "test_empty_rows_and_cells_count_too",
     [("importers/invoices.py", "                if tags > most:", "                if False:")]),
    ("ATTACK one long bank text", "test_a_long_text_costs_little",
     [("domain/text.py", "    return single[: longest - len(_CUT)] + _CUT if is_cut else single", "    return text")]),
    ("ATTACK old answer after a change", "test_a_decision_during_the_thinking",
     [("services/matching.py", "            if _newest_change(conn) == seen:", "            if True:")]),
    ("ATTACK shut a person out", "test_right_passwords_do_not_use_up",
     [("services/sign_in.py", " | (attempts.c.id == try_id)", "")]),
    ("ATTACK forged address", "test_a_forwarded_address_counts_only",
     [("cli.py", "proxy_headers=bool(args.proxy)", "proxy_headers=True")]),
    ("ATTACK preparer invents an invoice", "test_an_invoice_made_for_a_payment",
     [("services/matching.py", "        if not doubt:\n", "        if True:\n")]),
    ("ATTACK huge amounts", "test_huge_amounts_are_refused",
     [("domain/money.py", "        if abs(amount.to_minor()) > _LARGEST_MINOR:", "        if False:")]),
    ("ATTACK odd text breaks the PDF", "test_odd_bank_texts_do_not_break",
     [("exports/pdf.py", "clean_text(text, _LONGEST_CELL)", "text")]),
    ("ATTACK match dated in the future", "test_a_match_cannot_be_dated_in_the_future",
     [("services/review.py", "    if wished > audit_log.today():", "    if False:")]),
    ("ATTACK INSERT OR REPLACE", "test_insert_or_replace_cannot_rewrite",
     [("migrations/versions/0003_review.py", '    if op.get_bind().dialect.name == "sqlite":', "    if False:")]),
    ("ATTACK edited database file", "test_an_edited_database_is_noticed",
     [("services/proof.py", "        *_check_entries(conn, records),\n", "")]),
    ("ATTACK deleted lock", "test_an_edited_database_is_noticed",
     [("services/proof.py", "        *_check_locks(conn, records),\n", "")]),
]  # fmt: skip


def run_test(folder: Path, test: str) -> tuple[int, str]:
    """Run one test on the code in the folder. Returns 0 if it passed, 1 if it failed, and why."""
    environment = {
        **os.environ,
        "PYTHONPATH": str(folder),
        "PYTHONDONTWRITEBYTECODE": "1",
        "COLUMNS": "400",
    }
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-x",
        "--tb=line",
        "-p",
        "no:cacheprovider",
        "-k",
        test,
    ]
    done = subprocess.run(command, cwd=folder, env=environment, capture_output=True, text=True)
    lines = [x for x in done.stdout.splitlines() if x.strip()]
    failures = [x.partition(" - ")[2] for x in lines if x.startswith("FAILED")]
    return done.returncode, (failures or lines or [done.stderr[-200:]])[-1]


def main() -> int:
    all_noticed = True
    print(f"{'protection':46}{'with it':10}{'without it':12}test")
    word = sys.argv[1] if len(sys.argv) > 1 else ""
    for title, test, changes in [case for case in CASES if word in case[0]]:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            folder = Path(temporary)
            skip = shutil.ignore_patterns("__pycache__")
            for name in ("ledgermatch", "tests", "samples"):
                shutil.copytree(ROOT / name, folder / name, ignore=skip)
            for name in ("pyproject.toml", "ledgermatch.example.toml"):
                shutil.copy(ROOT / name, folder / name)
            with_it, summary = run_test(folder, test)
            for file, old, new in changes:
                path = folder / "ledgermatch" / file
                code = path.read_text(encoding="utf-8")
                if code.count(old) != 1:
                    raise SystemExit(f"{title}: the text to change is not there once in {file}")
                path.write_text(code.replace(old, new), encoding="utf-8")
            without_it, broken_summary = run_test(folder, test)
        noticed = with_it == 0 and without_it == 1
        all_noticed &= noticed
        words = {0: "passes", 1: "fails"}
        print(
            f"{title:46}{words.get(with_it, 'error'):10}{words.get(without_it, 'error'):12}{test}"
        )
        print(f"    {broken_summary[:150]}")
        sys.stdout.flush()
        if not noticed:
            print(f"    NOT PROVEN: {summary}")
    return 0 if all_noticed else 1


if __name__ == "__main__":
    raise SystemExit(main())
