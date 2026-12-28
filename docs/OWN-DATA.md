# Your own data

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

Outside of your own machine it needs the settings in [HOSTING.md](HOSTING.md).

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
