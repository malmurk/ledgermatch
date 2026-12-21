# Ledgermatch

Bank lines matched to invoices, exceptions explained. For bookkeeping firms, online shops with card
payouts, and finance teams at month-end.

A self-initiated product demo, built with AI coding agents under Catalin Friptu's direction. All data
is synthetic. It has no bank connections, does no tax, and is not an accounting system.

This version has the matching core, the ledger, the importers and the command line. There are no web
pages yet.

## Run it

Python 3.12 or newer.

```
python -m venv .venv
.venv\Scripts\activate            (Windows)
source .venv/bin/activate         (Linux)
pip install -e ".[dev]"

ledgermatch init Ana
ledgermatch --as Ana add-account Main "DE00 1234 0000 5678" EUR
ledgermatch --as Ana import-invoices samples/invoices.csv
ledgermatch --as Ana import-statement Main samples/statement.xml
ledgermatch --as Ana match Main
ledgermatch --as Ana exceptions Main
ledgermatch --as Ana report Main 2026-11 --pdf report.pdf --xlsx report.xlsx
```

The command line trusts `--as`, because whoever can run it can open the database file anyway.

The database is `ledgermatch.db` in the current folder. For PostgreSQL install `.[postgres]` and set
`LEDGERMATCH_DATABASE_URL=postgresql+psycopg://...`. Settings: see `ledgermatch.example.toml`.

## Test it

```
pytest                            all tests
mypy                              strict type check
python scripts/prove_traps.py     removes each protection and shows that its test fails
ledgermatch bench                 the benchmark
```

## Benchmark

`ledgermatch bench` makes 10,000 bank lines and 10,000 invoices with a known truth (seed 7) and runs
the held-out cases separately. See `docs/BENCHMARK.txt` for a full output with the date and machine.

Results on 2026-12-21, five seeds: about 77 % matched automatically, no wrong automatic match, matching
alone 0.5 to 1.8 seconds. The full run with import and storing took 6.5 to 10.3 seconds on a desktop
that was busy with other work, so it is at the edge of its 10 second target. On the held-out cases,
which are mostly hard ones, 26 of 54 lines matched automatically, none of them wrong.

The held-out cases in `ledgermatch/bench/heldout_cases.json` were written before the rules and the
generator, as the git history shows, and were not changed afterwards. They were written by the same
author as the rules, so they are not an independent test.

## Read more

- `docs/HOW-IT-WORKS.md`: data model, the path of one bank line, why Decimal, why append-only
- `docs/SERVICE.md`: every operation, its errors, and who may call it

The font in the PDF report is DejaVu Sans, see `ledgermatch/exports/fonts/LICENSE_DEJAVU`.
