# XT NY 4H Range -> 5m Breakout/Re-entry Backtest

## Setup

Python 3.10+ is recommended.

```bash
python -m pip install -r requirements.txt
```

## Run

Default run: six symbols, $200 starting equity, 2% risk/trade, 2R target,
fixed UTC-5, last 180 complete New York dates.

```bash
python backtest.py
```

Choose dates:

```bash
python backtest.py --start-date 2026-06-01 --end-date 2026-12-20
```

Test one or two symbols first:

```bash
python backtest.py --symbols btc_usdt,sol_usdt --start-date 2026-10-01 --end-date 2026-12-20
```

Force a fresh download (otherwise local CSV cache is reused):

```bash
python backtest.py --refresh
```

## Strategy definition

- The first standard UTC-aligned 4-hour candle that closes on each New York
  calendar date, with fixed UTC-5, is 23:00 on the prior date to 03:00 on
  the current date.
- Its high/low is reconstructed from 48 consecutive 5-minute candles.
- After 03:00, a 5m close above the high is an upside breakout; a close below
  the low is a downside breakout. Wicks alone are ignored.
- Wait for a later 5m candle to close back inside the range.
- Re-entry after upside breakout: SHORT. Re-entry after downside breakout: LONG.
- Stop is the breakout candle high/low. Target is 2R.
- The first attempted setup per symbol/day is used.
- If a later candle hits the breakout extreme before re-entry, the setup is
  invalidated.
- If SL and TP are both touched in one 5m bar, SL is assumed first.
- At most two losing trades per NY day and a 4% start-of-day equity loss guard.
  Open risk is reserved against the same daily risk budget.
- One position per symbol at a time; positions are closed at NY day-end.

## Output

- `output/trades.csv`: individual trades
- `output/summary.txt` and `output/summary.json`: aggregate metrics
- `output/daily_stats.csv`: daily range/signal/entry diagnostics
- `data/`: downloaded candle cache

## Important assumptions

- Timezone is fixed UTC-5 all year, intentionally ignoring US daylight saving.
- XT public kline API returns timestamps and OHLC values. The script handles
  timestamps in seconds or milliseconds.
- Fees default to 0.06% per side and slippage to 0.01% per side. Adjust these
  to match your actual account and execution.
- A 5m OHLC backtest cannot know the exact order of intrabar events. SL-first
  handling for same-bar stop/target touches is conservative.
- This is a research backtest, not a guarantee of live results.
