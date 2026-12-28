# SEC fixtures

**Synthetic.** These were written by hand, modelled on the documented layout of the SEC
`data.sec.gov` submissions and XBRL companyfacts JSON and on the wording Strategy and Strive
use in their 8-Ks and 10-Qs. The development sandbox couldn't reach sec.gov when they were made.

Replace them with captured responses (and keep the tests passing) once real responses are
available:

    python -m btcterm fundamentals --refresh   # with settings.sec_user_agent set

Numbers here are illustrative, not real company figures.
