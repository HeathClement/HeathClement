# SEC fixtures

`real/` holds **real SEC EDGAR responses**, captured 2026-12-28 from data.sec.gov and
www.sec.gov (public filings by Strategy Inc, CIK 1050446, and Strive, Inc., CIK 1920406):

- `companyfacts_*.json`: XBRL companyfacts, trimmed to the concepts the parser reads
  (structure unchanged).
- `submissions_*.json`: the filing index, trimmed to the 40 most recent filings.
- `*_8k_*.txt`, `*_10q_*.txt`: filing text after `fundamentals.html_to_text()`. The 10-Qs are
  trimmed to the sections the parsers read: balance sheet, convertible notes, dividends paid, and
  preferred shares outstanding.

To refresh them, re-download with a User-Agent that includes a contact email, and keep the tests
passing.
