# btcterm: BTC treasury market terminal

A terminal for analyzing **MSTR, BTC, STRC, STRD, STRK, STRF, ASST, SATA, SATS** and their options
chains. It brings valuation, income, volatility and portfolio risk into one view, so you can spot
opportunities and manage positioning.

```
pip install -e .          # Python 3.10+
btcterm                   # interactive TUI (live data)
btcterm --demo            # same, with synthetic offline data
```

## What it shows

| Tab / command | What you get |
|---|---|
| **Dashboard** (`btcterm dash`) | Quotes, 1W/1M/3M returns, realized vol, β and correlation to BTC, distance from 200-day average, RSI, drawdown, plus every panel below in summary |
| **Treasury & Prefs** (`mnav`, `prefs`) | **mNAV** (market cap ÷ BTC NAV), EV-mNAV, sats per share, the BTC price at which mNAV = 1, unrealized BTC P&L and BTC coverage of debt + preferreds. For each preferred: current and compounded yield, spread over the risk-free rate, discount to par, 1-year total return if it reverts to par, and STRK's conversion value and premium |
| **Options** (`chain`, `term`, `unusual`) | Straddle-style chain with IV and delta, ATM IV, 1σ expected move, 25Δ skew, put/call OI and volume, max pain, put and call walls, net dealer gamma (GEX) and the gamma-flip level, IV term structure, and unusual activity (volume ≫ OI) |
| **Screener** (`screen`) | Covered calls and cash-secured puts ranked by annualized yield at the bid, with breakeven, cushion and probability of profit |
| **Scanner** (`scan`) | Ranked opportunities (+2 to −2) with a written rationale: mNAV discount or premium, stock/BTC ratio z-score, IV vs realized vol, skew, variable-rate preferreds below par, seniority inversions, thin non-cumulative pickup, trend and RSI |
| **Portfolio** (`portfolio --scenario`) | Holdings marked to market with P&L, $-delta, BTC-beta-adjusted exposure, aggregate Γ/Θ/vega, dividend income, allocation drift vs targets, assignment and decay alerts, positioning notes tied to the scanner, and a BTC ±50% scenario grid with options repriced and an optional vol shift |

Keys in the TUI: `1`–`6` switch tabs, `r` refreshes (auto-refresh every 5 minutes), `q` quits.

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
`btcterm/default_config.yaml`. Override them in `./config.yaml` (or `~/.btcterm/config.yaml`), and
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
btcterm init-portfolio    # writes an example portfolio.yaml
btcterm portfolio --scenario --iv-shift 0.10 --days 7
```

```yaml
cash: 25000
positions:
  - {symbol: MSTR, qty: 200, cost: 310}
  - {symbol: BTC,  qty: 0.5, cost: 62000}
  - {symbol: STRC, qty: 300, cost: 97.5}
  - {symbol: MSTR, type: call, strike: 250, expiry: "2027-01-15", qty: -2, cost: 9.5}
targets: {MSTR: 0.30, BTC: 0.30, income: 0.30}   # "income" = all preferreds
limits:  {max_single_name: 0.40, max_btc_beta_exposure: 1.25}
```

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
