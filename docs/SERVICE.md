# The operations

Everything a page or a command may do is one function in `ledgermatch/services`. The web pages
and the command line call these functions and nothing else.

## How to call one

```python
database = Database("sqlite:///ledgermatch.db")
settings = load_settings(Path("ledgermatch.toml"))

with database.writing() as conn:          # use database.reading() for lists and reports
    actor = users.get_actor(conn, name)   # name comes from the session, never from the form
    review.approve(conn, actor, match_id, settings.approval_limit)
```

- One request is one `with` block. If an operation raises, let the error leave the block, so that
  everything is rolled back. Catch it outside.
- Every operation that takes an `actor` checks the role itself. Hiding a button is only a courtesy.
- All refusals are a `LedgermatchError`, and `str(error)` is written for the user.

## Errors

| Error | Meaning | Suggested HTTP status |
|---|---|---|
| NotAllowed | the role does not permit it, or it is the person's own proposal above the limit | 403 |
| NotFound | no such match, line, invoice, account, profile or user | 404 |
| AlreadyDecided | somebody was faster, or the match has another status now; reload the page | 409 |
| PeriodLocked | the date is in a locked month | 409 |
| TooManyAttempts | too many passwords or files in a short time | 429 |
| StatementRefused | the statement does not add up or does not continue the books | 422 |
| ImportRefused | the file cannot be read, is too large, or contradicts what is stored | 422 |
| InvalidRequest | the input makes no sense, for example parts that do not add up | 422 |

Every operation with an actor can raise NotAllowed. The tables below list the others.

## Operations

V is viewer, P is preparer, A is approver.

### People: `services/users.py`

| Operation | Who | Errors |
|---|---|---|
| `add_first_approver(conn, name)` | nobody is signed in yet; works only while there are no users | NotAllowed, InvalidRequest |
| `get_actor(conn, name)` | the program itself | NotFound |
| `list_users(conn, actor)` | A | |
| `add_user(conn, actor, name, role)` | A | InvalidRequest |

### Files: `importers/`, then `services/imports.py`

The importers take bytes and need no actor: `read_csv_statement`, `read_camt053` (returns a list)
and `read_invoices`. They raise ImportRefused. Check the file size before (`settings.max_file_bytes`)
and pass `settings.max_rows`.

| Operation | Who | Errors |
|---|---|---|
| `add_bank_account(conn, actor, name, identifier, currency)` | P A | InvalidRequest |
| `list_bank_accounts(conn, actor)` | V P A | |
| `save_profile(conn, actor, name, profile)` | P A | |
| `get_profile(conn, actor, name)`, `list_profiles(conn, actor)` | V P A | NotFound |
| `import_statement(conn, actor, account_name, statement, source)` | P A | NotFound, ImportRefused, StatementRefused, PeriodLocked |
| `import_invoices(conn, actor, new, source)` | P A | ImportRefused, PeriodLocked |

Both imports return `ImportResult(new, already_there)`.

### Matching: `services/matching.py`

| Operation | Who | Errors |
|---|---|---|
| `run_matching(conn, actor, account_name, settings.matching)` | P A | NotFound |

Returns `RunResult(automatic, review, exceptions)`, counted in bank lines. It can be repeated at
any time. Suggestions that still hold keep their id.

### Review: `services/review.py`

| Operation | Who | Errors |
|---|---|---|
| `list_queue(conn, actor, account_name, limit=, offset=)` | V P A | |
| `list_exceptions(conn, actor, account_name, limit=, offset=)` | V P A | |
| `get_match(conn, actor, match_id)` | V P A | NotFound |
| `put_forward(conn, actor, match_id)` | P A | NotFound, AlreadyDecided |
| `propose(conn, actor, line_ids, parts, note, replaces=)` | P A | NotFound, InvalidRequest, AlreadyDecided |
| `reject(conn, actor, match_id, reason)` | P A | NotFound, AlreadyDecided |
| `approve(conn, actor, match_id, limit, posted_on=)` | A | NotFound, AlreadyDecided, PeriodLocked, InvalidRequest |
| `undo(conn, actor, match_id, reason, posted_on=)` | A | NotFound, AlreadyDecided, PeriodLocked, InvalidRequest |

- "Accept" on the page is `put_forward` for a preparer and `approve` for an approver.
- "Edit" is `propose` with `replaces=` the id of the old proposal.
- Options for the same bank line stand next to each other in the queue. Group them by line.
- `parts` are `PartRequest(account, amount, invoice_number)`. The accounts are `receivables`,
  `payment_fees`, `differences`, `customer_credit` and `refunds`. The amounts must add up to the
  bank lines: 97.00 received for an invoice of 100.00 is receivables 100.00, payment_fees -3.00.
- Own proposals: `approve` refuses them above `limit`. The size is the larger of the bank lines and
  the parts, added up without signs, so a small line cannot hide a large write-off. Putting a
  rule's suggestion forward makes it your own proposal.
- If the month of the bank line is locked, pass `posted_on` with a day in an open month.

### Ledger, month-end, audit

| Operation | Who | Errors |
|---|---|---|
| `ledger.check_ledger(conn, actor)` | V P A | |
| `month_end.build_report(conn, actor, account_name, Month.parse("2026-11"))` | V P A | NotFound, InvalidRequest |
| `month_end.lock_month(conn, actor, month)` | A | PeriodLocked, InvalidRequest |
| `audit_log.read(conn, actor, subject=, limit=, offset=)` | V P A | |
| `audit_log.verify(conn, actor)` | V P A | |

`check_ledger` returns the totals and a list of problems, empty if all is well. `verify` returns
None or the first problem. Audit subjects look like `match 7`. `exports/pdf.py` and
`exports/xlsx.py` turn a report into bytes.

### Signing in: `services/sign_in.py`

| Operation | Who | Errors |
|---|---|---|
| `sign_in(database, name, password, address)` | anybody; returns the secret for the cookie or None | TooManyAttempts |
| `find_session(conn, token)` | the web layer, on every request; returns a `Session` or None | |
| `sign_out(conn, token)` | the web layer | |
| `set_password(conn, actor, name, password)` | own password, or A for everybody | NotAllowed, NotFound, InvalidRequest |
| `count_attempt(conn, key, most, minutes)` | the web layer, for uploads | TooManyAttempts |
| `choose_account(conn, token, account_name)` | the web layer | NotFound |

`sign_in` takes the database and not a connection: the try is counted in a transaction of its own,
and the slow password check runs without holding the database. A new password ends all sessions of
that person. TooManyAttempts is HTTP status 429.

### Files between two pages: `services/uploads.py`

`keep`, `get`, `set_options` and `forget`, for P and A. A file belongs to the person who sent it, and
its id cannot be guessed. The preview runs the real import and then rolls it back, so it shows exactly
what the import will do.

### Lists for the pages: `services/lists.py`

`status_totals`, `list_lines`, `get_line`, `place_in_queue`, `list_invoices`, `open_invoices_for_payer`,
`recent_statements` and a few smaller ones. All of them only read, for V, P and A.
