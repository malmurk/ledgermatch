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
Every visitor gets books of their own, which go 60 minutes after the last click. Choosing another person
keeps the books. Ctrl+C stops the demo. Its passwords are public on purpose.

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
python scripts/measure_demo.py    40 visitors in the demo at once: pages, memory, disk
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

Outside of your own machine it needs the settings under "Put it on a server".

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

## Put it on a server

The server speaks plain HTTP and belongs behind a proxy with HTTPS. The settings below hold for `demo` and
for `serve`:

| Setting | Value | Without it |
|---|---|---|
| `--https` or `LEDGERMATCH_HTTPS=1` | always, once the site has HTTPS | the cookie also travels over plain HTTP |
| `--proxy` or `LEDGERMATCH_PROXY` | the exact address or network of the proxy, such as `127.0.0.1` or `10.0.0.0/8` | all visitors count as one address and share its limits; a warning says so at the start |
| `--host` | `0.0.0.0` only if the proxy is on another machine | only this machine can connect |
| `--minutes` (demo) | 60 | books go after 60 minutes without a click |

The program refuses `--proxy *`, because then everybody could choose their own address.

What the proxy must do:

1. Overwrite `X-Forwarded-For` with the address of the visitor, not add to it.
2. Pass the `Host` header on.
3. Refuse a request body above 3 MB for the demo, and above 21 MB for `serve`.
4. End every request after 60 seconds. This one is required: the program itself waits for ever, and a
   request that never ends keeps its demo books.
5. Limit one address to 20 requests a second, with 40 in a burst, and to 20 at once. A first visit loads
   one page and five files. The program answers at most 10 requests at once in the same demo books.

Give the site an IPv4 address only, no AAAA record. That is a recommendation. The limits below count a /56
of IPv6 as one address, but some providers hand out a /48, which is 256 of them.

What the host must do:

1. Run one process. The limits and the demo books are in its memory.
2. Allow 2 GB of memory and restart the program when it ends. Up to three files are read at once, each in
   a process with at most 300 MB in the demo and 1,000 MB in `serve`. For `serve` allow 4 GB.
3. Allow the demo 4 GB in the temporary folder: 60 visitors with 20 MB each, twice that for a moment.
4. Stop it with SIGTERM, and give it 10 seconds. The demo then removes its files. After a hard stop the
   next start removes them, if it has the same temporary folder.
5. For `serve`: make a backup of the database. The program does not make one.

With Docker, for a proxy in the network 172.17.0.0/16:

```
docker run -d --restart unless-stopped --memory 2g -p 127.0.0.1:4320:4320 \
  -e LEDGERMATCH_HTTPS=1 -e LEDGERMATCH_PROXY=172.17.0.0/16 ledgermatch
```

What one address may do in an hour in the demo: 20 new books, 60 sign-ins, 30 uploads, 60 readings of a
file, 60 matching runs, 40 reports. There is no total for all addresses, because a stranger could use it up
for everybody. One address has 8 of the 60 places at most. When all are taken, the address with the most
gives one up, down to two.

With 40 visitors who all came in the same second and clicked twice a second, nothing was refused. The server
took 339 MB, the disk 71 MB. A typical request took 138 ms, 95 of 100 were under 4.2 s, the slowest took
6.1 s: all 40 signed in and opened their files at once and stood in line. The full output is in `docs/DEMO-LOAD.txt`.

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

The full run with import, matching and posting took 5.17 s (median of five, worst 5.23 s). The
target is 10 s.

Both sets are generated or written for this project, none of it is real bank data. The held-out cases in
`ledgermatch/bench/heldout_cases.json` were written before the rules and the generator, as the git
history shows, and were not changed afterwards. They were written by the same author as the rules, so
they are not an independent test.

On the same 10,000 lines the slowest page is month-end: 104 ms in the middle, 95 of 100 requests under
160 ms, the worst 188 ms. The target is 95 of 100 under 200 ms. On a machine that is busy with other
work this page can miss it. All pages and query plans: `docs/PAGES.txt`.

## What it does not do, and what is not proven

- camt.053 was tested only on a sample file written for this project, not on a file from a bank.
- The Docker image was not built on the machine where this was written. The CI file builds it.
- One process and one database. Limits other than wrong passwords are in the memory of the process and
  start again with it.
- The deploy settings above were not tried on a hosting service yet.

## Safety

- Passwords are stored with scrypt. The cookie holds a random secret, the database only its hash.
- Every page except the sign-in needs a session. Every form carries a secret and must come from this
  site. The services check the role again, so a hidden button is not the protection.
- Five wrong passwords in 15 minutes for one name and address, then a wait.
- Nobody approves their own proposal, or a match on an invoice that they imported. The page names who
  can. People are managed by an administrator who cannot approve.
- "Check now" on the history page compares the data with the audit trail. What it cannot notice is in
  `docs/HOW-IT-WORKS.md`.
- The browser gets a strict content policy: no script and no style inside the page.
- Files are read in a process of their own with a limit on time and memory. The demo takes files up to
  2 MB and 2,000 rows, and the program opens no connections by itself.
- Matching, reports and file reading stand in line, and one address counts as one, a /56 of IPv6 too.
- `pip-audit` on 2026-12-22 names one known hole: Pillow 13.0.0, CVE-2026-137940. There is no fixed version
  yet. Pillow comes with reportlab for the PDF. The program never opens a picture from a visitor with it.

`scripts/prove_traps.py` removes these protections one by one and shows that a test fails each time.

## Read more

- `docs/HOW-IT-WORKS.md`: data model, the path of one bank line, why Decimal, why append-only
- `docs/SERVICE.md`: every operation, its errors, and who may call it
- `docs/screens`: every screen at 390, 768, 1280, 1440 and 1920 pixels

Not written here: htmx (`ledgermatch/web/static/HTMX-LICENSE`), the font Schibsted Grotesk
(`ledgermatch/web/static/fonts/schibsted-grotesk-OFL.txt`), and DejaVu Sans in the PDF
(`ledgermatch/exports/fonts/LICENSE_DEJAVU`).
