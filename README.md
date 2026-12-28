# Ledgermatch

[![CI](https://github.com/malmurk/ledgermatch/actions/workflows/ci.yml/badge.svg)](https://github.com/malmurk/ledgermatch/actions/workflows/ci.yml)

Ledgermatch matches bank lines to invoices and says why, for bookkeeping firms, online shops with card payouts, and finance teams at month-end.

![The review screen: words in the bank text share a colour with the invoice they point to](docs/screens/review-1280.png)

## What is worth a look

1. A match is explained and never guessed. Nine rules run in a fixed order. A line is matched by itself only if one rule has exactly one certain answer. If two answers fit, both are shown and none is picked.
   Code: [`matcher.py`](ledgermatch/domain/matcher.py) and [`rules.py`](ledgermatch/domain/rules.py). Test: [`test_rules.py`](tests/test_rules.py), "two answers that fit equally well are both shown and none is picked".
2. Doubtful lines go to a person. A line with no answer gets a reason and a next step in plain words, and nobody can approve their own proposal.
   Code: [`explain.py`](ledgermatch/domain/explain.py) and [`review.py`](ledgermatch/services/review.py). Tests: "every exception has a reason and a next step" in [`test_rules.py`](tests/test_rules.py), "a small own proposal needs another approver too" in [`test_attacks.py`](tests/test_attacks.py).
3. The benchmark shows the weaker figure too. On generated data 76.7% of 10,000 lines are matched automatically. On 54 held-out cases, [committed before the rules](https://github.com/malmurk/ledgermatch/commit/bf9dacd4f018884e7042d1a032b6da1ca36baed6), it is 48.1%. Wrong automatic matches: 0 in both.
   Code: [`run.py`](ledgermatch/bench/run.py). Cases: [`heldout_cases.json`](ledgermatch/bench/heldout_cases.json). Output: [BENCHMARK.txt](docs/BENCHMARK.txt).
4. The ledger is only ever added to. An undo is a new entry, and a check compares the books with a chain of hashes, so a change made past the program can be noticed. [What it cannot notice](docs/HOW-IT-WORKS.md#why-append-only-and-what-a-change-past-the-program-looks-like) is written down.
   Code: [`proof.py`](ledgermatch/services/proof.py). Test: "an edited database is noticed" in [`test_attacks.py`](tests/test_attacks.py).

## Run it

Python 3.12 or newer, on Windows or Linux:

```
python scripts/start.py
```

It installs into `.venv` and starts the demo on http://127.0.0.1:4320. Choose Ana, who approves. Accept a line with A, change it with C, reject it with R. Then accept one as Pat, who only prepares: it waits for an approver.

## Test it

```
python scripts/start.py --test    type check and all tests
python scripts/test_postgres.py   the PostgreSQL tests, needs pip install -e ".[dev,pgtest]"
python scripts/prove_traps.py     takes each protection out and checks that its test fails
ledgermatch bench                 the benchmark
```

It is written in Python with FastAPI, SQLAlchemy and htmx, on SQLite or PostgreSQL.

## Limits

- The bank files are made up too. camt.053 was tested only on a sample written for this project, not on a file from a bank.
- The held-out cases were written by the same author as the rules, so they are not an independent test.
- It has no bank connections, does no tax, and is not an accounting system.
- It runs as one process with one database, and has not been tried on a hosting service yet.

## More

- [How it works](docs/HOW-IT-WORKS.md): the path of one bank line, the rules, the tables, known limits
- [Operations](docs/SERVICE.md): each one, its errors, and who may call it
- [Your own data](docs/OWN-DATA.md), [hosting](docs/HOSTING.md), [safety](docs/SAFETY.md)
- Measurements: [benchmark](docs/BENCHMARK.txt), [page times](docs/PAGES.txt), [40 visitors at once](docs/DEMO-LOAD.txt)

## How it was made

This is a self-initiated product demo with made-up data, not work for a client. I, Cătălin Friptu, designed and directed it. The code was written with AI coding agents (Claude Code).

## Licence

MIT, see [LICENSE](LICENSE). Not written here: [htmx](ledgermatch/web/static/HTMX-LICENSE), the font [Schibsted Grotesk](ledgermatch/web/static/fonts/schibsted-grotesk-OFL.txt), and [DejaVu Sans](ledgermatch/exports/fonts/LICENSE_DEJAVU) in the PDF.
