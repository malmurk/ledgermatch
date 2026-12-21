# Ledgermatch

Bank lines matched to invoices, exceptions explained. For bookkeeping firms, online shops with card
payouts, and finance teams at month-end.

A self-initiated product demo, built with AI coding agents under Catalin Friptu's direction. All data
is made up by a generator. It has no bank connections, does no tax, and is not an accounting system.

![The review screen](docs/screens/review-1280.png)

## Run it

Python 3.12 or newer. One command, on Windows and on Linux:

```
python scripts/start.py
```

It makes a virtual environment in `.venv`, installs the program there, and starts the demo on
http://127.0.0.1:4320. Choose a person on the first page. Ana and Bo approve, Pat prepares, Vic reads,
Kim manages the people.
The demo starts over every 60 minutes, and Ctrl+C stops it. Its passwords are public on purpose.

Things to try:

1. Review: accept with A, change with C, reject with R, move with the arrow keys.
2. Accept a line as Pat, then sign in as Ana: Pat's proposal waits for an approver.
3. Import: download the December sample files there, import them, run the matching.
4. Month-end: the report as PDF or XLSX, the lock, and reopening it with two approvers.

With Docker: `docker build -t ledgermatch .` and `docker run --rm -p 4320:4320 ledgermatch`.

## Test it

```
python scripts/start.py --test    installs the test tools, then type check and all tests
python scripts/test_postgres.py   the PostgreSQL tests on a server of their own, stopped afterwards
python scripts/prove_traps.py     removes each protection and shows that its test fails
python scripts/measure_pages.py   page times and query plans on 10,000 bank lines
ledgermatch bench                 the benchmark
pip-audit --skip-editable         known holes in the packages
```

`test_postgres.py` needs `pip install -e ".[dev,pgtest]"`, or a PostgreSQL on the PATH. Without a
server the PostgreSQL tests are skipped, and pytest says so. The CI file has jobs for all of this. It
has not run yet, because this repository has no remote.

## Your own data

```
ledgermatch init Kim
ledgermatch --as Kim set-password
ledgermatch serve
```

Kim is the administrator: she adds the others on the page People and gives each a link to choose a
password. She cannot match or approve. A database from an earlier version gets its administrator with the
same `init`. Approvers can no longer add people there.

The line about made-up data is only in the demo. The database is `ledgermatch.db` in the current
folder. For PostgreSQL install `.[postgres]` and set
`LEDGERMATCH_DATABASE_URL=postgresql+psycopg://...`. Settings: see `ledgermatch.example.toml`.

The server speaks plain HTTP. Outside of your own machine put it behind a proxy with HTTPS and start it
with `--https`, which marks the cookie as secure. The proxy must pass the `Host` header on.
Password tries are counted for each address. Behind a proxy that is the address of the proxy, until you
name it with `--proxy 127.0.0.1`. The proxy must then overwrite `X-Forwarded-For`, not add to it.

The same steps work without web pages:

```
ledgermatch --as Kim add-user Ana approver
ledgermatch --as Kim add-user Pat preparer
ledgermatch --as Pat add-account Main "DE00 1234 0000 5678" EUR
ledgermatch --as Pat import-invoices samples/invoices.csv
ledgermatch --as Pat import-statement Main samples/statement.xml
ledgermatch --as Ana match Main
ledgermatch --as Ana exceptions Main
ledgermatch --as Ana report Main 2026-11 --pdf report.pdf --xlsx report.xlsx
```

The command line trusts `--as`, because whoever can run it can open the database file anyway.

## Benchmark

`ledgermatch bench` makes 10,000 bank lines and 10,000 invoices with a known truth and runs the held-out
cases separately. The full output with date and machine is in `docs/BENCHMARK.txt`:

| | Generated set | Held-out set |
|---|---|---|
| Bank lines | 10,000 | 54 |
| Matched automatically | 7,673 (76.7%) | 26 (48.1%) |
| Wrong automatic matches | 0 | 0 |
| Sent to a person | 1,423 | 22 |
| Exceptions with a reason | 904 | 6 |

The full run with import, matching and posting took 6.63 s (median of five, worst 7.28 s). The
target is 10 s.

Both sets are generated or written for this project, none of it is real bank data. The held-out cases in
`ledgermatch/bench/heldout_cases.json` were written before the rules and the generator, as the git
history shows, and were not changed afterwards. They were written by the same author as the rules, so
they are not an independent test.

On the same 10,000 lines the slowest page is month-end: 126 ms in the middle, 95 of 100 requests under
152 ms, the worst 261 ms. The target is 95 of 100 under 200 ms. On a machine that was busy with other
work one run in five missed it, with 236 ms. All pages and query plans: `docs/PAGES.txt`.

## What it does not do, and what is not proven

- camt.053 was tested only on a sample file written for this project, not on a file from a bank.
- The Docker image was not built on the machine where this was written. The CI file builds it.
- One process and one database. The limits for password tries and uploads are in the database, but the
  demo with its reset is made for one process.

## Safety

- Passwords are stored with scrypt. The cookie holds a random secret, the database only its hash.
- Every page except the sign-in needs a session. Every form carries a secret and must come from this
  site. The services check the role again, so a hidden button is not the protection.
- Five wrong passwords in 15 minutes for one name and address, then a wait.
- Nobody approves their own proposal, and people are managed by an administrator who cannot approve.
- "Check now" on the history page compares the data with the audit trail. What it cannot notice is in
  `docs/HOW-IT-WORKS.md`.
- The browser gets a strict content policy: no script and no style inside the page.
- The demo takes files up to 2 MB and 2,000 rows, and the program opens no connections by itself.
- `pip-audit` found no known holes on 2026-12-21.

`scripts/prove_traps.py` removes these protections one by one and shows that a test fails each time.

## Read more

- `docs/HOW-IT-WORKS.md`: data model, the path of one bank line, why Decimal, why append-only
- `docs/SERVICE.md`: every operation, its errors, and who may call it
- `docs/screens`: every screen at 390, 768, 1280 and 1920 pixels

Not written here: htmx (`ledgermatch/web/static/HTMX-LICENSE`), the font Schibsted Grotesk
(`ledgermatch/web/static/fonts/schibsted-grotesk-OFL.txt`), and DejaVu Sans in the PDF
(`ledgermatch/exports/fonts/LICENSE_DEJAVU`).
