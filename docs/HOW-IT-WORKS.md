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
users --< sessions, uploads         attempts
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
| period_locks | one locked month | month is unique |
| audit_records | one decision, with its hash | previous_hash is unique: the chain cannot fork |
| sessions | one signed-in browser: the hash of its cookie and when it ends | the hash is unique |
| uploads | a file between choosing it and importing it | belongs to one user |
| attempts | one password try or one upload, kept for an hour to count them | |

A match goes from `suggested` (by a rule) to `proposed` (by a person) to `posted`. It can end as
`rejected`, `superseded` (another answer was chosen) or `undone`.

`invoices.open_minor` and `bank_lines.match_id` repeat what the ledger knows already. They make
the lists fast. `check_ledger` compares them with the ledger, and the tests run that check after
every step.

## Why append-only

`journal_entries`, `postings` and `audit_records` are only ever added to. An undo adds the mirror
image of the entry. Reasons:

- The past can be explained: "matched on 3 November, undone on 5 November by Ana".
- A report for a closed month gives the same numbers next year.
- A mistake in the program can add a wrong entry, but it cannot destroy a right one.

Triggers in the database refuse UPDATE and DELETE on these tables. Somebody with full access to
the database can remove the triggers. For that case there is the hash chain: every audit record
holds a hash of itself and of the record before it, and `audit_log.verify` finds the first one
that does not fit. A person who can rewrite the whole chain and `audit_head` can still cheat. To
stop that, copy the last hash to a place outside the database, for example into the PDF report.
This copy is not built.

## What a transaction protects

A transaction is a group of changes that is stored completely or not at all. One matching run is
one transaction, and so is one approval. Two things follow.

**A crash leaves nothing half done.** An approval changes the match, the bank line, the invoice,
the ledger and the audit trail. If the power fails after the third step, the database takes all of
them back. The test kills the process in the middle of a run and then looks at the database.

**Two people cannot take the same line.** `Database.writing` lets one writer in at a time. SQLite
does this with `BEGIN IMMEDIATE`. PostgreSQL does it by locking the row in `audit_head`. The
second person waits a moment, then sees that the line is taken, and gets the message "already
decided". There is a second guard, because a page can be old: every change says what it expects,
for example `UPDATE bank_lines SET match_id = 7 WHERE id = 3 AND match_id IS NULL`. If no row
changes, somebody was faster, and everything is rolled back.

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

Locking a month locks everything before it as well, for all bank accounts, and there is no unlock.
Work on an old line is still possible, but the entry is dated in an open month. The locked report
keeps its numbers.

## Known limits

- The same line imported once as CSV and once as XML may have different texts, and so different
  fingerprints. The closing balance check then refuses the second file. It is not stored twice.
- Two statements for parts of the same day are refused, because balances are checked per day.
- Short lists such as "INV-20543/44" are not read as two invoices.
- Several payments without any invoice number are not added up for one invoice.
