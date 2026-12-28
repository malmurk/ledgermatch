# Safety

- Passwords are stored with scrypt. The cookie holds a random secret, the database only its hash.
- Every page except the sign-in needs a session. Every form carries a secret and must come from this
  site. The services check the role again, so a hidden button is not the protection.
- Five wrong passwords in 15 minutes for one name and address, then a wait.
- Nobody approves their own proposal, or a match on an invoice that they imported. The page names who
  can. People are managed by an administrator who cannot approve.
- "Check now" on the history page compares the data with the audit trail. What it cannot notice is in
  [HOW-IT-WORKS.md](HOW-IT-WORKS.md).
- The browser gets a strict content policy: no script and no style inside the page.
- Files are read in a process of their own with a limit on time and memory. The demo takes files up to
  2 MB and 2,000 rows, and the program opens no connections by itself.
- Matching, reports and file reading stand in line, and one address counts as one, a /56 of IPv6 too.
- A workbook with a chart sheet (a sheet that holds only a chart) is refused before it is read. openpyxl
  would open the pictures on such a sheet with Pillow. Pictures and charts on an ordinary sheet are ignored.
  So the program never opens a picture from a visitor.
- `pip-audit` on 2026-12-28 names one known hole: Pillow 13.0.0, CVE-2026-137940, in the divide and modulo of
  its ImageMath module. There is no fixed version yet. Pillow comes with reportlab for the PDF. The hole does
  not reach this program: nothing here calls ImageMath. CI ignores this one hole and no other.

`scripts/prove_traps.py` removes these protections one by one and shows that a test fails each time.
