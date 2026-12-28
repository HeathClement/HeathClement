# btcterm: BTC Treasury Desk

An app for analyzing **MSTR, BTC, STRC, STRD, STRK, STRF, ASST, SATA, SATS** and their options
chains. It turns valuation, income, volatility and your own portfolio into **ranked suggested
moves**, and "Keep cash" and "Do nothing" are always among them.

```
pip install -e .          # Python 3.10+
btcterm                   # opens the app in your browser (live data)
btcterm --demo            # same, with synthetic offline data
```

The app runs locally at http://127.0.0.1:8765 and is not exposed to your network. Stop it with Ctrl+C.

### Pin it to the Windows taskbar

From the folder that holds your `portfolio.yaml`, run:

```
python -m btcterm install-shortcut
```

This adds **BTC Treasury Desk** to the Start menu and the desktop. Press the Windows key, type
*BTC Treasury Desk*, right-click it and choose **Pin to taskbar**. Clicking it opens the app in its
own window with no console. Closing the window leaves the app running quietly in the background, so
it reopens instantly; use **Quit app** at the bottom of the sidebar to stop it.

## Pages

| Page | What you get |
|---|---|
| **Overview** | Headline tiles (BTC, MSTR, mNAV, STRC yield, your NAV and BTC exposure), the top 3 moves, 1-year performance of MSTR/BTC/ASST, market regime and signals |
| **Suggested moves** | Ranked actions with a 0–100 conviction score, suggested size, payoff, horizon, reasons, risks, and what would make it the wrong move. Filter by Accumulate, Income, Options, Rebalance, Hedge or Hold |
| **Markets** | Watchlist with sparklines, returns, vol and β to BTC, MSTR/ASST treasury cards (mNAV, sats/share, BTC price at mNAV = 1), and options positioning |
| **Income** | Preferred yields, spreads, discount to par, return-to-par, STRK conversion premium, a yield chart and income ideas |
| **Options** | Volatility smile, term structure vs realized vol, chain with greeks, covered-call / cash-secured-put screener, unusual activity |
| **Portfolio** | Add and edit holdings in the app. Shows allocation vs targets, P&L, greeks, dividend income, a BTC −50%…+50% scenario chart, alerts and positioning notes |
| **Settings** | Update BTC holdings, dividend rates, debt/preferred amounts and feed tickers without touching YAML |

Light and dark themes; the data refreshes every 5 minutes or when you press Refresh.

### How the suggested moves work

Each candidate move is scored from the same signals the scanner uses, and sized to your portfolio
when you've entered one:

* **Accumulate**: buy MSTR when it trades below its BTC NAV, or buy BTC directly when MSTR's
  premium is rich. Penalized in a BTC downtrend or when you're over your BTC-beta limit.
* **Options**: sell cash-secured puts or covered calls when implied vol is well above realized
  (a specific contract is picked from the screener), or buy call spreads when vol is cheap.
* **Income**: buy preferreds with the best risk-adjusted yield. This favors variable-rate
  issues below par and penalizes non-cumulative ones, thin BTC coverage, and an income sleeve
  that's already full.
* **Rebalance / hedge**: trim positions over target, swap down-the-stack preferreds for
  senior ones when the yield gap is thin, and suggest puts or collars when BTC exposure
  exceeds your limit in a downtrend.
* **Keep cash / Do nothing**: always scored. They rise when no other move is strong, BTC is in
  a downtrend, volatility is high, inputs are stale, your cash is below its reserve, or your
  allocation is already on target.

Conviction is a heuristic for ranking, not a probability. Sizes are computed independently.

### Command line

The terminal views are still there: `btcterm tui`, `btcterm dash`, `btcterm scan`,
`btcterm chain MSTR`, `btcterm screen MSTR`, `btcterm portfolio --scenario`. See `btcterm -h`.

## Goals

Open **Portfolio → Edit holdings & goals** and set your main goal (maximum income, growth,
accumulating bitcoin exposure, or balanced), a monthly income target, a risk tolerance and notes in
your own words. You can also just tell the AI analyst, for example "my goal is maximum income,
$3,000 a month", and it saves them. With **maximum income**, the suggested moves rank income first.
New moves include a preferred income ladder for spare cash, an income-gap tracker against your
target, swapping part of your MSTR into STRK, and pointing your monthly surplus at income. Growth
buys rank lower.

## ✦ AI analyst

Click **✦ Ask AI** (or press `/`) on any page to open a chat panel. The analyst runs on Claude and
looks things up before answering: live prices, mNAV, preferred yields, option chains and the premium
screener, your portfolio and scenarios, the suggested moves, and, if Era is linked, your bank accounts,
cash flow, spending and recurring charges. It only reads; it can't trade or change anything. Each
suggested move also has an **Ask the analyst about this** button.

**Set up:** run `ant auth login` once on your computer, or paste an Anthropic API key on
**Settings → AI analyst**. Usage is billed to your Anthropic API account, separately from a
Claude.ai subscription.

## Era link (bank cash, cash flow, brokerage holdings)

The app connects to [Era](https://era.app), the service behind the Era Context connector, in both directions:

* **From Era:** checking and savings cash, card balances, 90-day cash flow (monthly spending and
  surplus) and any brokerage holdings you've connected in Era. Era holdings are added to your
  portfolio tagged **Era**. New moves use this: *Build reserve* when bank cash covers fewer months
  than your target, *Deploy cash* for cash above the reserve, and *Invest monthly* to split your
  surplus by your targets.
* **To Era:** a manual brokerage account, "Investment terminal (btcterm)", whose balance is your
  terminal cash plus the positions Era doesn't already see. Also a saved note with your positions and
  top moves. A Claude chat using the Era connector can then review your portfolio next to your
  cash flow.

**Set up:** create an API key in the Era dashboard, then open **Settings → Era link**, paste it and
click **Test connection** and **Sync now**. The key is stored only on your computer in
`~/.btcterm/secrets.json`, or you can set the `ERA_API_KEY` environment variable instead. Once set
up, the portfolio is shared to Era every time you save holdings, which you can turn off. To have
brokerage positions sync on their own, connect your brokerage in Era: Era app → connect → Investments.

## Treasury data (BTC held, debt, preferreds, cash)

MSTR and ASST fundamentals are fetched **daily from SEC EDGAR** (and on demand with **Refresh data**
on the Markets page, or `python -m btcterm fundamentals --refresh`). Each field keeps its source,
the date it applies to, and when it was fetched. Set your SEC contact first, in
**Settings → General** (e.g. `Jane Doe jane@example.com`); the SEC requires it.

| Field | Strategy (MSTR) | Strive (ASST) |
|---|---|---|
| BTC held | weekly 8-K (10-Q backstop) | weekly 8-K table |
| Shares outstanding | price feed | weekly 8-K (Class A + B) |
| Debt | 10-Q: convertible notes' principal | 10-Q balance sheet |
| Cash / reserve | weekly 8-K: USD Reserve + USD Cash | weekly 8-K |
| Preferreds by series | STRC from 10-Q text; STRF/STRK/STRD/STRE from dividends paid ÷ coupon | weekly 8-K (SATA, SATS) |
| Variable rates | STRC rate 8-K | SATA rate 8-K |

If a fetch fails, the last good value is kept and shown with its age. Missing values stay
"missing" and are never treated as $0. Warnings appear when BTC holdings are more than 7 days old
or balance-sheet figures more than 100 days old. To fix a value by hand, add an `overrides:` entry
under the instrument in `config.yaml` (see `default_config.yaml`); it's labelled manual everywhere.

Coverage shown in the treasury cards, the preferreds table and the moves engine:
- BTC ÷ (debt + preferreds), and preferreds covered after debt is paid.
- Years of preferred dividends covered by cash plus reserve.
- The same coverage at BTC −20 / −35 / −50%, flagged below 1.0×.

## Data sources

* **Yahoo Finance** (via `yfinance`): equities, preferreds, BTC-USD spot, and listed options chains
  (MSTR, ASST, and any preferred that has listed options).
* **Deribit public API**: BTC options, premiums converted to USD, 1 BTC per contract. Set
  `btc_options_source: ibit` to use IBIT ETF options as a BTC proxy instead.
* `--demo`: deterministic synthetic data, so you can explore the UI offline.

Yahoo data is delayed and sometimes patchy for thinly traded preferreds. Treat the terminal as an
analysis tool, not an execution feed.

## Configuration: keep this current

Company-level facts can't be pulled reliably from a price feed, so they live in
`btcterm/default_config.yaml`. Edit them on the **Settings** page, or override them in `./config.yaml` (or `~/.btcterm/config.yaml`), and
only include the keys you're changing:

```yaml
instruments:
  MSTR:
    btc_holdings: 860000
    debt_usd: 8200000000
    preferred_notional_usd: 20000000000
    as_of: "2026-12-22"
  STRC:
    rate: 0.1225
    as_of: "2026-12-22"
```

The terminal flags any entry whose `as_of` is more than 14 days old. **Values to update:**

* `btc_holdings` for MSTR and ASST change weekly (8-K filings).
* STRC and SATA rates are reset by the issuers' boards.
* `debt_usd` and `preferred_notional_usd` are unset by default. EV-mNAV and BTC coverage stay
  blank until you fill them in.
* **SATS**: the ticker resolves to whatever your feed maps `SATS` to. The terminal warns when the
  feed's security name doesn't contain "Strive". If it maps to another company, set `yahoo:` to
  the right symbol.

The defaults reflect public reports as of mid-December 2026: 853,500 BTC for MSTR, about 44,210 BTC
for ASST, STRC at 12%, SATA at 13%, and SATS 15% fixed. Check them against the filings.

## Portfolio file

```
btcterm init-portfolio    # or use Portfolio → Add holdings in the app
btcterm portfolio --scenario --iv-shift 0.10 --days 7
```

```yaml
cash: 25000
positions:
  - {symbol: MSTR, qty: 200, cost: 310}
  - {symbol: BTC,  qty: 0.5, cost: 62000}
  - {symbol: STRC, qty: 300, cost: 97.5}
  - {symbol: MSTR, type: call, strike: 250, expiry: "2027-01-15", qty: -2, cost: 9.5}
targets: {MSTR: 0.30, BTC: null, income: 0.30}   # "income" = all preferreds; null = no target
limits:  {max_single_name: 0.40, max_btc_beta_exposure: 1.25, min_cash_pct: 0.05}
```

Every target and limit is optional. A sleeve with no target (blank or `null`) is never
rebalanced: no trim suggestions, no drift, no "over target" notes. Buy ideas are then sized from
your goals and spare cash. A limit that isn't set isn't checked, and with no `min_cash_pct` there's
no cash reserve. Older files stored blanks as `0`, so a bare `0` is read as "not set". A real 0%
target ("sell all of it") is saved as `{value: 0, explicit_zero: true}`, which is what the editor
writes after you confirm a 0.

`portfolio.yaml` is git-ignored.

## Method notes

* Greeks come from Black-Scholes using the feed's IV when it's sane, otherwise IV solved from the mid.
* The expected move is ATM straddle ÷ 0.798, which gives a 1σ move.
* GEX assumes dealers are long calls and short puts. It's a positioning heuristic, not observed data.
* Scenarios move each holding by its 120-day β to BTC. Preferreds are capped at 110% of par, and
  options are fully repriced.
* Screener yields assume a fill at the bid. Puts are cash-secured at the strike, calls covered at
  spot, and expiries under 5 days are excluded so annualized yields don't explode.

## Development

```
pip install -e '.[dev]'
pytest
```

---
*Analytics only, not investment advice.*
