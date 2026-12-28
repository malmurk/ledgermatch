# How Ledgermatch works

Read this next to the code. The part to know by heart is `ledgermatch/domain`: plain Python,
no database, no web framework. Start with `rules.py`, then `matcher.py`, then `journal.py`.

## The path of one bank line

A customer, Fern Books, pays 99.96 for invoice INV-20519 of 100.00. Four cents are missing.

1. **Read.** `importers/csv_statement.py` or `importers/camt053.py` turns the file into a
   `Statement`: opening balance, closing balance, lines. Nothing is stored yet.
2. **Check.** `check_adds_up` tests opening + lines = closing. If one cent is off, the import
   is refused and the difference is shown.
3. **Recognise.** `fingerprints` gives the line an identity: a hash of date, amount, payer, text
   and the bank's own number, plus a counter for identical lines. Known fingerprints are skipped.
   So the same file twice adds nothing, and two real payments of 3.50 on one day stay two.
4. **Continue the books.** The statement must open where the stored lines end, and after the
   import the ledger must show the closing balance of the statement. A missing statement in
   between is noticed here.
5. **First ledger entry.** Bank +99.96, unmatched -99.96. The bank account in the ledger equals
   the real bank account from this moment on, although nobody knows yet what the money is.
6. **Match.** `match_lines` asks the nine rules in their order. Rules 1 to 6 have no answer.
   Rule 7, small difference, has exactly one, and it is certain because the text names the invoice.
7. **Second ledger entry.** Unmatched +99.96, differences +0.04, receivables -100.00. The sum is
   zero. The invoice has 0.00 open.
8. **Audit record.** Rule, time, open amount before and after, and the hash of the record before.

If two answers had fitted, or the only one had a doubt, step 7 would wait for a person in the
review queue. If no rule had an answer, the line would be on the exceptions list with a reason.

![Unmatched lines, each with a reason and what to do next](screens/lines-unmatched-1280.png)

## The rules and their order

| | Rule | Matches by itself when | Otherwise |
|---|---|---|---|
| 1 | Exact reference and amount | the text names one open invoice with exactly this amount | a person, if the payer is another known customer |
| 2 | Amount and customer name | no number in the text, same name, one invoice fits, no group of invoices fits too, no equal payment in the last 10 days | a person |
| 3 | Reference with a typo | same name and amount, and the slip is swapped, missing, extra or look-alike characters | one wrong digit goes to a person: it may be an invoice nobody imported yet |
| 4 | One payment for several invoices | the text names all of them and the sum is exact | a sum found by searching is only proposed |
| 5 | Several payments for one invoice | all name the invoice and the sum is exact | one part alone is proposed as a part payment |
| 6 | Payout net of fee | the text names the payout and the fee is the agreed one | another fee goes to a person |
| 7 | Small difference | the text names the invoice, at most 0.50 and at most 1 % | a person |
| 8 | Duplicate payment | never | proposed as customer credit |
| 9 | Refund or chargeback | never | a refund closes the matter, a chargeback opens the invoice again |

The matcher runs rule 1 over all lines, then rule 2 over the lines that are left, and so on. So
a line with a number takes its invoice before a line that only has a name.

Three safety steps are in the matcher and not in the rules:

- Two answers for one line: both are shown, none is picked.
- Two lines want one invoice: neither is certain any more. Rule 1 is the exception. If two lines
  name the same invoice, the earlier one pays it, and rule 8 looks at the later one.
- A person rejected or undid a match of this line: from then on the program only proposes.

## Subset-sum, and how it is bounded

"Which of these invoices add up to 405.20?" With n invoices there are 2^n groups. With 25
invoices that is 33 million, so trying everything is not an option.

`find_subsets` goes through the amounts from large to small. For each one it tries "take it" and
"leave it". It stops a branch when more is left to find than everything that remains.
Four limits keep it short:

- at most 25 invoices, the oldest open ones of this customer
- at most 8 invoices in one group
- at most 3 answers, because two already mean that a person must choose
- at most 20,000 steps, whatever the amounts are

The last limit is the one that always holds. The bad case is many equal amounts: 25 invoices of
50.00 and a payment of 399.99 has no answer and more than 700,000 ways to find that out. When a
limit is reached the result says `complete=False`, the proposal says so too, and nothing is
matched by itself.

## Why Decimal, and why cents in the database

`0.1 + 0.2` as float is `0.30000000000000004`. In a ledger this makes debits and credits differ
by nothing you can see. `Money` accepts only `Decimal`, refuses fractions of a cent, and carries
its currency. Adding EUR to USD raises an error and never gives a number.

The database stores whole cents as integers. SQLite has no exact decimal type, and `SUM` over
integers is exact in SQLite and in PostgreSQL. `Money.to_minor` and `Money.from_minor` are the
only two places where the change happens.

## The tables

```
users            bank_accounts --< statements --< bank_lines >-- match_id --+
column_profiles        |                              |                     |
                       |                         match_lines                |
                       |                              |                     |
                       +---------------------------< matches <--------------+
                       |                              |
                       |                         match_parts >-- invoices
                       |                              |             |
                       +--< journal_entries >-- match_id            |
                                 |  \-- reverses_id (another entry) |
                                 +--< postings >--------------------+

period_locks     audit_records     audit_head (one row)
users --< sessions, uploads, password_links         attempts
```

`--<` means one to many. Every table has a number as primary key.

| Table | What one row is | Important keys |
|---|---|---|
| bank_accounts | one account at a bank, in one currency | name and identifier are unique |
| statements | one imported statement with its balances | |
| bank_lines | one line of a statement | (account, fingerprint) is unique; match_id is the posted match or empty |
| invoices | one invoice; `open_minor` is what is still owed | number is unique; 0 <= open <= total is checked by the database |
| matches | one answer for one or more lines, with its status | |
| match_lines | which bank lines a match covers | (match, line) is the primary key |
| match_parts | where the money goes: account, amount, invoice | |
| journal_entries | one ledger entry | reverses_id is unique: an entry is reversed once at most |
| postings | one side of an entry; debit is positive, credit is negative | |
| period_locks | one locked month with its report, and who asked to open it again and who did | |
| password_links | the hash of a link to choose a password, and when it ends | the hash is unique |
| audit_records | one decision, with its hash | previous_hash is unique: the chain cannot fork |
| sessions | one signed-in browser: the hash of its cookie and when it ends | the hash is unique |
| uploads | a file between choosing it and importing it | belongs to one user |
| attempts | one password try or one upload, kept for an hour to count them | |

A match goes from `suggested` (by a rule) to `proposed` (by a person) to `posted`. It can end as
`rejected`, `superseded` (another answer was chosen) or `undone`.

`invoices.open_minor` and `bank_lines.match_id` repeat what the ledger knows already. They make
the lists fast. `check_ledger` compares them with the ledger, and the tests run that check after
every step.

## Why append-only, and what a change past the program looks like

The program only ever adds to `journal_entries`, `postings` and `audit_records`. An undo adds the
mirror image of the entry. So the past can be explained: "matched on 3 November, undone on
5 November by Ana". Triggers in the database refuse UPDATE and DELETE on these tables, and in SQLite
also INSERT OR REPLACE.

Triggers do not stop a person who can open the database file: they can be removed. So changes are
also made visible. Every import, posting and lock writes a hash of what it stored into its audit
record ("sealed"), and every audit record holds a hash of itself and of the record before it.
"Check now" on the history page and `ledgermatch check` compare everything with these hashes.

**Noticed**, each with a test in `tests/test_attacks.py`: a changed, added, removed or replaced ledger
entry or posting; a changed statement, bank line or invoice; a removed or changed month lock, or the
reason to open it again; a match whose status, rule or people differ from the audit trail; a posted match
with other parts, or a bank line that was given to another match; a changed audit record.

**Not noticed:**

- Somebody rewrites the whole chain together with the data. The hashes have no secret in them. To
  stop that, copy the last hash to a place outside of the database. This copy is not built.
- Changes in the evidence of a match, posted or not, in the parts and the rule of a match that still waits
  for a person, in the reason and next step of an open line, in column profiles, and in people, roles and passwords.
- Changes made before the database was upgraded to this version. The first record after the upgrade
  seals the old entries as they are then. Old statements and invoices stay unsealed.

## What a transaction protects

A transaction is a group of changes that is stored completely or not at all. One matching run stores
its answer in one transaction, and so does one approval. Three things follow.

**A crash leaves nothing half done.** An approval changes the match, the bank line, the invoice,
the ledger and the audit trail. If the power fails after the third step, the database takes all of
them back. The test kills the process in the middle of a run and then looks at the database.

**Two people cannot take the same line.** `Database.writing` lets one writer in at a time. SQLite
does this with `BEGIN IMMEDIATE`. PostgreSQL does it by locking the row in `audit_head`. The
second person waits a moment, then sees that the line is taken, and gets the message "already
decided". There is a second guard, because a page can be old: every change says what it expects,
for example `UPDATE bank_lines SET match_id = 7 WHERE id = 3 AND match_id IS NULL`. If no row
changes, somebody was faster, and everything is rolled back.

**The rules think outside of it.** A run reads, thinks, and only then takes the lock to store its
answer. If anybody changed something in the meantime, the answer is thrown away and the run starts
again. So nobody waits for the thinking. A sign-in waits only for the storing, up to 60 seconds.

The price is that writers queue. One firm with a handful of people does not notice. A bank with
thousands of writers would lock single accounts instead of everything.

## One request

A click on "Accept match" sends a form to `/matches/7/accept`. In order:

1. `web/app.py` refuses a body that is too large and adds the security headers to the answer.
2. `web/site.py` looks up the cookie. No session: off to the sign-in page. Then it checks that the form
   comes from this site and carries the secret of this session.
3. `web/pages_review.py` opens one transaction and calls `review.approve`. The role and the rule about
   own proposals are checked there, not on the page.
4. If the operation raises an error, everything is rolled back and the page shows its text.
5. Otherwise the browser goes on to the next line of the queue.

The page works without JavaScript. `app.js` adds the keys, and htmx swaps the page without a reload.

## Month-end

The report goes from the opening to the closing balance: matched, fees, differences, credit,
refunds, change in unmatched money. The rows come from the ledger, the stated closing balance
comes from the bank statement, so comparing them proves something.

Only a month that has ended can be locked, and only the next one in order. The first is the month of the
earliest statement. The lock is for all bank accounts. The page says how many lines are still open and
which account has no statement up to the last day, because files for that time are refused afterwards.
Work on an old line is still possible, but the entry is dated in an open month and never in the future.

The latest locked month can be opened again by two approvers: one asks with a reason, another one
confirms. Both steps are in the audit trail. The report is stored when the month is locked, so the
closed report from before can still be downloaded after that.

## Who may do what alone

An administrator adds people and resets passwords, and can neither propose nor approve. Nobody approves a
match that they put forward, whatever the amount. Nobody approves a match on an invoice that they
imported, also if a rule or a colleague put the match forward. The page says why and names who can. A reset gives a link that works once, for the person
who gets it. An administrator could keep the link and use it. The person then cannot sign in with
the old password any more, and the reset is in the audit trail with the name of the administrator.

An invented invoice looks like a real one to the rules. So a match that is certain still waits for an
approver if one of its invoices was imported

- by the person who runs the matching, or
- by a preparer, after the payment was in the books, or
- by a preparer, and no approver runs the matching.

What this leaves open: a certain match on an invoice from an approver posts by itself when a colleague
runs the matching, and nobody looks at it before. And a preparer who guesses a payment before the bank
file is there can prepare an invoice for it, which posts when an approver runs the matching. The history
names who imported the invoice and who ran the matching.

## What keeps the server standing

- **Files** are read in a process of their own (`importers/reader.py`). The operating system limits its
  time and memory, so a file built to do harm is refused and nothing else happens. File and answer go
  through pipes, not over the disk.
- **Matching** counts its steps (`domain/effort.py`). A line that needs too many goes to the exceptions with
  the reason, and so does the rest of a run that needs too many. Nothing such a line might have wanted is
  matched by itself. The steps are counted and not timed, so the result is the same on every machine.
  Every part of an answer counts too, because a payout can have thousands. A step takes about a millionth
  of a second: the worst books that were built against it took 4 s for the 3 million steps of the demo.
  10,000 generated lines need 0.7 million. If the books change during a run it starts again, but all tries
  together take twice the steps of one run at most.
- **Heavy work stands in line** (`web/limits.py`): three files, two matching runs and one report at a time.
  Visitors take turns, and one visitor has one place at work.
- **Limits count networks**: a whole /56 for IPv6, which is what many homes get. There is no total for all
  addresses together, because one stranger could use it up for everybody.
- **Text from outside** is short where it is repeated: 8,000 bytes for a form field, 500 characters for a
  message, 60 columns on the page where columns are chosen.
- **The demo** gives every visitor a copy of the books (`web/shelf.py`). At most 60 copies, 8 for one
  address, 20 MB each. A copy goes after an hour without a click, or after 10 minutes if others wait. If
  nobody was away that long, the address with the most copies gives up the one that was idle the longest,
  as long as it has more than two. Only a page of a signed-in person counts as a click. A copy answers 10
  requests at once, and keeps the last file it read, so loading a preview again does not read the file again.

## Known limits

- A statement with a day after today is refused. The program uses the date in UTC.
- A PDF holds the first 300 rows of each list. The XLSX holds all of them.

- The same line imported once as CSV and once as XML may have different texts, and so different
  fingerprints. The closing balance check then refuses the second file. It is not stored twice.
- Texts longer than 1,000 characters and names longer than 255 are cut, and marked with [...].
- Files are refused above 50,000 rows, empty rows included. An amount may have 10,000,000,000 at most.
- Two statements for parts of the same day are refused, because balances are checked per day.
- Short lists such as "INV-20543/44" are not read as two invoices.
- Several payments without any invoice number are not added up for one invoice.
