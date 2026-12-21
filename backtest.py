#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XT Futures: New York first-4H-close range -> 5m breakout/re-entry backtest.

Timezone is deliberately FIXED UTC-5 (no DST), as requested.
The first standard UTC-aligned 4H candle that CLOSES on a New York calendar
day is 23:00 previous day -> 03:00 current day in fixed UTC-5.
It is reconstructed from 48 consecutive 5m candles to avoid 4H alignment
ambiguities in exchange responses.

Rules:
- Range: high/low of the 48 x 5m bars from prior-day 23:00 through 02:55 NY.
- After 03:00 NY, a breakout requires a 5m CLOSE outside the range (wick alone
  does not count).
- After breakout, wait for a later 5m candle to CLOSE back inside the range.
  Enter at that candle close, fading the breakout.
- Long after downside breakout/re-entry; short after upside breakout/re-entry.
- Stop: breakout candle's low (downside breakout) / high (upside breakout).
- Target: 2R.
- Risk sizing: 2% of equity at entry, compounded.
- Portfolio daily loss guard: stop new entries at -4% of start-of-day equity
  or after two losing trades that day. Open risk is reserved against the same
  4% daily risk budget.
- One attempt per symbol per NY day; one open position per symbol.
- If SL and TP are both touched in the same 5m candle, SL is assumed first
  (conservative; no look-ahead).
- Positions are force-closed on the last 5m candle of the NY day.
- Fees and slippage are configurable. Defaults: 0.06% fee/side and 0.01%
  slippage/side. These are assumptions, not a claim about your current XT tier.

XT API documentation:
https://doc.xt.com/docs/futures/MarketData/get-trading-pair-information-of-kline
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

BASE_URL = "https://fapi.xt.com/future/market/v1/public/q/kline"
SYMBOLS = ["btc_usdt", "eth_usdt", "sol_usdt", "bnb_usdt", "xrp_usdt", "ada_usdt"]

NY_TZ = timezone(timedelta(hours=-5), name="UTC-5")
UTC = timezone.utc
INTERVAL_MS = 5 * 60 * 1000
PAGE_LIMIT = 1500

INITIAL_EQUITY = 200.0
RISK_PCT = 0.02
DAILY_MAX_LOSS_PCT = 0.04
MAX_DAILY_LOSSES = 2
RR = 2.0
FEE_RATE = 0.0006       # 0.06% per side
SLIPPAGE_RATE = 0.0001  # 0.01% per side

DATA_DIR = Path("data")
OUTPUT_DIR = Path("output")


@dataclass
class Candle:
    ts: int  # candle open timestamp in milliseconds
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class Trade:
    symbol: str
    ny_date: str
    direction: str
    breakout_time_utc: str
    entry_time_utc: str
    exit_time_utc: str
    range_high: float
    range_low: float
    breakout_high: float
    breakout_low: float
    entry_price: float
    stop_price: float
    target_price: float
    exit_price: float
    qty: float
    risk_usd: float
    gross_pnl: float
    fees: float
    net_pnl: float
    result_r: float
    exit_reason: str
    equity_before: float
    equity_after: float


@dataclass
class Position:
    symbol: str
    ny_date: str
    direction: str
    entry_ts: int
    entry_price: float
    stop_price: float
    target_price: float
    qty: float
    risk_usd: float
    entry_fee: float
    breakout_ts: int
    range_high: float
    range_low: float
    breakout_high: float
    breakout_low: float
    equity_before: float


def utc_iso(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, UTC).isoformat()


def ny_dt(ts_ms: int) -> datetime:
    return datetime.fromtimestamp(ts_ms / 1000, UTC).astimezone(NY_TZ)


def parse_candle(row: dict) -> Candle:
    # XT documented keys: t,o,h,l,c,a,v. t is milliseconds in current API.
    ts = int(float(row["t"]))
    if ts < 10**12:  # tolerate seconds if API ever returns seconds
        ts *= 1000
    vals = [float(row[k]) for k in ("o", "h", "l", "c")]
    if not all(math.isfinite(x) for x in vals):
        raise ValueError("Non-finite OHLC value in XT response")
    o, h, l, c = vals
    if h < max(o, c, l) or l > min(o, c, h):
        raise ValueError(f"Invalid OHLC candle at {ts}: {row}")
    return Candle(ts, o, h, l, c, float(row.get("a", 0) or 0))


def fetch_page(session: requests.Session, symbol: str, start_ms: int,
               end_ms: int, limit: int = PAGE_LIMIT) -> List[Candle]:
    params = {
        "symbol": symbol,
        "interval": "5m",
        "startTime": start_ms,
        "endTime": end_ms,
        "limit": limit,
    }
    last_error = None
    for attempt in range(6):
        try:
            response = session.get(BASE_URL, params=params, timeout=30)
            if response.status_code == 429:
                time.sleep(min(2 ** attempt, 20))
                continue
            response.raise_for_status()
            payload = response.json()
            if payload.get("returnCode", 0) not in (0, "0", None):
                raise RuntimeError(f"XT returnCode={payload.get('returnCode')}: {payload}")
            if payload.get("error") and payload["error"].get("code"):
                raise RuntimeError(f"XT API error: {payload['error']}")
            rows = payload.get("result")
            if not isinstance(rows, list):
                raise RuntimeError(f"Unexpected XT response shape: {payload}")
            candles = [parse_candle(r) for r in rows]
            candles.sort(key=lambda x: x.ts)
            return candles
        except Exception as exc:
            last_error = exc
            if attempt == 5:
                break
            time.sleep(min(2 ** attempt, 15))
    raise RuntimeError(f"Failed fetching {symbol}: {last_error}") from last_error


def fetch_history(symbol: str, start_ms: int, end_ms: int) -> List[Candle]:
    session = requests.Session()
    session.headers.update({"User-Agent": "XT-NY-4H-Reentry-Backtester/1.0"})
    all_rows: Dict[int, Candle] = {}
    # Use fixed time windows no larger than the API page limit. This avoids
    # relying on whether XT returns kline arrays oldest-first or newest-first.
    window_ms = PAGE_LIMIT * INTERVAL_MS
    cursor = start_ms
    page_no = 0

    while cursor < end_ms:
        page_no += 1
        window_end = min(cursor + window_ms, end_ms)
        batch = fetch_page(session, symbol, cursor, window_end)
        fresh = 0
        for candle in batch:
            if cursor <= candle.ts < window_end and candle.ts not in all_rows:
                all_rows[candle.ts] = candle
                fresh += 1

        print(f"  {symbol}: window {page_no}, received={len(batch)}, new={fresh}, "
              f"window_start={utc_iso(cursor)}, window_end={utc_iso(window_end)}")
        cursor = window_end
        time.sleep(0.12)

    session.close()
    candles = sorted(all_rows.values(), key=lambda x: x.ts)
    if not candles:
        raise RuntimeError(f"No 5m candles returned for {symbol}. Check symbol/API/date range.")
    return candles


def load_or_fetch(symbol: str, start_ms: int, end_ms: int, refresh: bool) -> List[Candle]:
    DATA_DIR.mkdir(exist_ok=True)
    path = DATA_DIR / f"{symbol}_5m_{start_ms}_{end_ms}.csv"
    if path.exists() and not refresh:
        out = []
        with path.open("r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                out.append(Candle(int(row["ts"]), float(row["open"]),
                                  float(row["high"]), float(row["low"]),
                                  float(row["close"]), float(row["volume"])))
        if out:
            print(f"  {symbol}: loaded {len(out):,} cached candles")
            return out

    print(f"Downloading {symbol} ...")
    candles = fetch_history(symbol, start_ms, end_ms)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["ts", "open", "high", "low", "close", "volume"])
        for c in candles:
            writer.writerow([c.ts, c.open, c.high, c.low, c.close, c.volume])
    return candles


def day_start_utc_ms(ny_day: date) -> int:
    return int(datetime(ny_day.year, ny_day.month, ny_day.day, 0, 0, tzinfo=NY_TZ)
               .astimezone(UTC).timestamp() * 1000)


def get_range_for_day(candles_by_ts: Dict[int, Candle], ny_day: date) -> Optional[Tuple[float, float]]:
    # First 4H candle that closes on this NY date:
    # previous date 23:00 NY -> current date 03:00 NY.
    start_local = datetime(ny_day.year, ny_day.month, ny_day.day, 0, 0, tzinfo=NY_TZ) - timedelta(hours=1)
    start_ms = int(start_local.astimezone(UTC).timestamp() * 1000)
    expected = [start_ms + i * INTERVAL_MS for i in range(48)]
    bars = [candles_by_ts.get(ts) for ts in expected]
    if any(b is None for b in bars):
        return None
    return max(b.high for b in bars), min(b.low for b in bars)


def fee(notional: float, fee_rate: float) -> float:
    return abs(notional) * fee_rate


def adverse_entry(raw: float, direction: str, slip: float) -> float:
    return raw * (1 + slip) if direction == "LONG" else raw * (1 - slip)


def adverse_exit(raw: float, direction: str, slip: float) -> float:
    return raw * (1 - slip) if direction == "LONG" else raw * (1 + slip)


def close_position(pos: Position, candle: Candle, raw_exit: float, reason: str,
                   equity: float, fee_rate: float, slip: float) -> Tuple[Trade, float]:
    exit_fill = adverse_exit(raw_exit, pos.direction, slip)
    if pos.direction == "LONG":
        gross = (exit_fill - pos.entry_price) * pos.qty
    else:
        gross = (pos.entry_price - exit_fill) * pos.qty
    exit_fee = fee(abs(exit_fill * pos.qty), fee_rate)
    total_fees = pos.entry_fee + exit_fee
    net = gross - total_fees
    new_equity = equity + net
    risk_dist = abs(pos.entry_price - pos.stop_price)
    r_multiple = (net / pos.risk_usd) if pos.risk_usd else 0.0
    trade = Trade(
        symbol=pos.symbol, ny_date=pos.ny_date, direction=pos.direction,
        breakout_time_utc=utc_iso(pos.breakout_ts),
        entry_time_utc=utc_iso(pos.entry_ts), exit_time_utc=utc_iso(candle.ts + INTERVAL_MS),
        range_high=pos.range_high, range_low=pos.range_low,
        breakout_high=pos.breakout_high, breakout_low=pos.breakout_low,
        entry_price=pos.entry_price, stop_price=pos.stop_price,
        target_price=pos.target_price, exit_price=exit_fill, qty=pos.qty,
        risk_usd=pos.risk_usd, gross_pnl=gross, fees=total_fees, net_pnl=net,
        result_r=r_multiple, exit_reason=reason,
        equity_before=pos.equity_before, equity_after=new_equity,
    )
    return trade, new_equity


def simulate(all_data: Dict[str, List[Candle]], start_day: date, end_day: date,
             initial_equity: float, risk_pct: float, rr: float,
             fee_rate: float, slippage: float, daily_loss_pct: float,
             max_daily_losses: int) -> Tuple[List[Trade], dict]:
    # Build a timestamp index for synchronized portfolio processing.
    by_symbol = {s: {c.ts: c for c in rows} for s, rows in all_data.items()}
    all_timestamps = sorted({ts for d in by_symbol.values() for ts in d})
    symbols = list(all_data.keys())

    equity = initial_equity
    trades: List[Trade] = []
    positions: Dict[str, Position] = {}
    setup_state: Dict[Tuple[str, date], dict] = {}
    used_today: set = set()
    daily_realized: Dict[str, float] = {}
    daily_losses: Dict[str, int] = {}
    daily_start_equity: Dict[str, float] = {}
    daily_stats: Dict[str, dict] = {}

    for ts in all_timestamps:
        local = ny_dt(ts)
        d = local.date()
        if d < start_day or d > end_day:
            continue
        dkey = d.isoformat()
        if dkey not in daily_start_equity:
            daily_start_equity[dkey] = equity
            daily_realized[dkey] = 0.0
            daily_losses[dkey] = 0
            daily_stats[dkey] = {"date": dkey, "range_symbols": 0, "breakouts": 0,
                                 "entries": 0, "missing_range": 0}

        # First manage open positions on this 5m candle. Entry bars are not
        # checked because positions are created only after this block.
        for symbol in list(positions.keys()):
            candle = by_symbol[symbol].get(ts)
            if candle is None:
                continue
            pos = positions[symbol]
            if pos.ny_date != dkey:
                # Defensive overnight close at the first available candle of next NY day.
                trade, equity = close_position(pos, candle, candle.open, "DAY_ROLLOVER",
                                               equity, fee_rate, slippage)
                trades.append(trade)
                daily_realized[pos.ny_date] = daily_realized.get(pos.ny_date, 0.0) + trade.net_pnl
                del positions[symbol]
                continue

            hit_sl = (candle.low <= pos.stop_price) if pos.direction == "LONG" else (candle.high >= pos.stop_price)
            hit_tp = (candle.high >= pos.target_price) if pos.direction == "LONG" else (candle.low <= pos.target_price)
            if hit_sl or hit_tp:
                if hit_sl:  # SL-first when both levels are touched in one 5m candle.
                    raw_exit = min(candle.open, pos.stop_price) if pos.direction == "LONG" else max(candle.open, pos.stop_price)
                    reason = "SL"
                else:
                    raw_exit = max(candle.open, pos.target_price) if pos.direction == "LONG" else min(candle.open, pos.target_price)
                    reason = "TP"
                trade, equity = close_position(pos, candle, raw_exit, reason, equity,
                                               fee_rate, slippage)
                trades.append(trade)
                daily_realized[dkey] = daily_realized.get(dkey, 0.0) + trade.net_pnl
                if trade.net_pnl < 0:
                    daily_losses[dkey] = daily_losses.get(dkey, 0) + 1
                del positions[symbol]
                continue

            # Force close at the last 5m bar of NY day.
            next_local = ny_dt(ts + INTERVAL_MS)
            if next_local.date() != d:
                trade, equity = close_position(pos, candle, candle.close, "END_OF_DAY",
                                               equity, fee_rate, slippage)
                trades.append(trade)
                daily_realized[dkey] = daily_realized.get(dkey, 0.0) + trade.net_pnl
                if trade.net_pnl < 0:
                    daily_losses[dkey] = daily_losses.get(dkey, 0) + 1
                del positions[symbol]

        # Update setup state and create signals from bars closing at ts+5m.
        for symbol in symbols:
            candle = by_symbol[symbol].get(ts)
            if candle is None or symbol in positions:
                continue
            # Candle open timestamp ts; decision is made at its close.
            close_ts = ts + INTERVAL_MS
            close_local = ny_dt(close_ts)
            if close_local.date() != d or close_local.hour < 3:
                continue
            key = (symbol, d)
            if key in used_today:
                continue

            range_data = get_range_for_day(by_symbol[symbol], d)
            if range_data is None:
                daily_stats[dkey]["missing_range"] += 1
                used_today.add(key)  # do not keep retrying the same missing range
                continue
            range_high, range_low = range_data
            if key not in setup_state:
                daily_stats[dkey]["range_symbols"] += 1
                setup_state[key] = {"state": "WAIT_BREAKOUT", "range_high": range_high,
                                    "range_low": range_low}
            st = setup_state[key]

            if st["state"] == "WAIT_BREAKOUT":
                # Body close outside the zone; wick-only excursions are ignored.
                if candle.close > range_high:
                    st.update({"state": "WAIT_REENTRY", "breakout_dir": "UP",
                               "breakout_ts": ts, "breakout_high": candle.high,
                               "breakout_low": candle.low})
                    daily_stats[dkey]["breakouts"] += 1
                elif candle.close < range_low:
                    st.update({"state": "WAIT_REENTRY", "breakout_dir": "DOWN",
                               "breakout_ts": ts, "breakout_high": candle.high,
                               "breakout_low": candle.low})
                    daily_stats[dkey]["breakouts"] += 1

            elif st["state"] == "WAIT_REENTRY":
                direction = "SHORT" if st["breakout_dir"] == "UP" else "LONG"
                invalidated = (candle.high >= st["breakout_high"]) if st["breakout_dir"] == "UP" else (candle.low <= st["breakout_low"])
                inside = range_low <= candle.close <= range_high

                if invalidated:
                    st["state"] = "INVALID"
                    used_today.add(key)
                elif inside:
                    raw_entry = candle.close
                    stop = st["breakout_high"] if direction == "SHORT" else st["breakout_low"]
                    entry = adverse_entry(raw_entry, direction, slippage)
                    stop_distance = abs(entry - stop)
                    if stop_distance <= 0 or not math.isfinite(stop_distance):
                        st["state"] = "INVALID"
                        used_today.add(key)
                        continue

                    day_loss_limit = daily_start_equity[dkey] * daily_loss_pct
                    realized_loss_used = max(0.0, -daily_realized[dkey])
                    open_risk_used = sum(p.risk_usd for p in positions.values() if p.ny_date == dkey)
                    risk_budget_left = day_loss_limit - realized_loss_used - open_risk_used
                    if daily_losses[dkey] >= max_daily_losses or risk_budget_left + 1e-9 < equity * risk_pct:
                        st["state"] = "BLOCKED"
                        used_today.add(key)
                        continue

                    risk_usd = equity * risk_pct
                    qty = risk_usd / stop_distance
                    target = entry - rr * stop_distance if direction == "SHORT" else entry + rr * stop_distance
                    entry_fee = fee(abs(entry * qty), fee_rate)
                    pos = Position(
                        symbol=symbol, ny_date=dkey, direction=direction,
                        entry_ts=close_ts, entry_price=entry, stop_price=stop,
                        target_price=target, qty=qty, risk_usd=risk_usd,
                        entry_fee=entry_fee, breakout_ts=st["breakout_ts"],
                        range_high=range_high, range_low=range_low,
                        breakout_high=st["breakout_high"], breakout_low=st["breakout_low"],
                        equity_before=equity,
                    )
                    positions[symbol] = pos
                    daily_stats[dkey]["entries"] += 1
                    st["state"] = "ENTERED"
                    used_today.add(key)

    # Close any residual open positions at last available candle close.
    for symbol, pos in list(positions.items()):
        last = by_symbol[symbol][max(by_symbol[symbol])]
        trade, equity = close_position(pos, last, last.close, "DATA_END",
                                       equity, fee_rate, slippage)
        trades.append(trade)
        positions.pop(symbol, None)

    wins = sum(t.net_pnl > 0 for t in trades)
    losses = sum(t.net_pnl < 0 for t in trades)
    gross_profit = sum(max(0.0, t.net_pnl) for t in trades)
    gross_loss = -sum(min(0.0, t.net_pnl) for t in trades)
    peak = initial_equity
    max_dd = 0.0
    curve = initial_equity
    for t in trades:
        curve += t.net_pnl
        peak = max(peak, curve)
        if peak > 0:
            max_dd = max(max_dd, (peak - curve) / peak * 100.0)

    summary = {
        "initial_equity": initial_equity,
        "final_equity": equity,
        "net_pnl": equity - initial_equity,
        "return_pct": (equity / initial_equity - 1) * 100 if initial_equity else 0,
        "trades": len(trades), "wins": wins, "losses": losses,
        "win_rate_pct": wins / len(trades) * 100 if trades else 0,
        "profit_factor": gross_profit / gross_loss if gross_loss > 0 else None,
        "max_closed_trade_drawdown_pct": max_dd,
        "rr": rr, "risk_pct": risk_pct * 100,
        "fee_per_side_pct": fee_rate * 100,
        "slippage_per_side_pct": slippage * 100,
        "timezone": "UTC-5 fixed (no DST)",
        "range_candle_ny": "previous day 23:00 -> current day 03:00",
        "daily_max_loss_pct": daily_loss_pct * 100,
        "max_daily_losing_trades": max_daily_losses,
        "daily": list(daily_stats.values()),
    }
    return trades, summary


def write_outputs(trades: List[Trade], summary: dict) -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)
    trade_path = OUTPUT_DIR / "trades.csv"
    if trades:
        with trade_path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=list(asdict(trades[0]).keys()))
            writer.writeheader()
            for t in trades:
                writer.writerow(asdict(t))
    else:
        trade_path.write_text("No trades\n", encoding="utf-8")

    (OUTPUT_DIR / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    daily_path = OUTPUT_DIR / "daily_stats.csv"
    daily_rows = summary.pop("daily", [])
    if daily_rows:
        with daily_path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=list(daily_rows[0].keys()))
            writer.writeheader()
            writer.writerows(daily_rows)
    summary["daily"] = daily_rows

    with (OUTPUT_DIR / "summary.txt").open("w", encoding="utf-8") as f:
        for k, v in summary.items():
            if k != "daily":
                f.write(f"{k}: {v}\n")
        f.write("\nDaily diagnostics are in daily_stats.csv\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="XT NY 4H range breakout/re-entry backtest")
    parser.add_argument("--start-date", default=(date.today() - timedelta(days=180)).isoformat(),
                        help="First New York date, YYYY-MM-DD (default: 180 days ago)")
    parser.add_argument("--end-date", default=(date.today() - timedelta(days=1)).isoformat(),
                        help="Last New York date, YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--symbols", default=",".join(SYMBOLS),
                        help="Comma-separated XT symbols, e.g. btc_usdt,sol_usdt")
    parser.add_argument("--equity", type=float, default=INITIAL_EQUITY)
    parser.add_argument("--risk", type=float, default=RISK_PCT,
                        help="Risk fraction per trade; default 0.02")
    parser.add_argument("--rr", type=float, default=RR)
    parser.add_argument("--fee", type=float, default=FEE_RATE,
                        help="Fee fraction per side; default 0.0006")
    parser.add_argument("--slippage", type=float, default=SLIPPAGE_RATE,
                        help="Slippage fraction per side; default 0.0001")
    parser.add_argument("--daily-loss", type=float, default=DAILY_MAX_LOSS_PCT)
    parser.add_argument("--max-daily-losses", type=int, default=MAX_DAILY_LOSSES)
    parser.add_argument("--refresh", action="store_true", help="Ignore local candle cache and download again")
    args = parser.parse_args()

    try:
        start_day = date.fromisoformat(args.start_date)
        end_day = date.fromisoformat(args.end_date)
        if end_day < start_day:
            raise ValueError("--end-date must be on/after --start-date")
        if args.equity <= 0 or not (0 < args.risk < 1) or args.rr <= 0:
            raise ValueError("Equity, risk and RR must be positive; risk must be below 1.")
        if args.fee < 0 or args.slippage < 0 or args.daily_loss <= 0:
            raise ValueError("Fee/slippage cannot be negative and daily-loss must be positive.")
        symbols = [s.strip().lower() for s in args.symbols.split(",") if s.strip()]
        if not symbols:
            raise ValueError("No symbols provided.")

        # Include the previous local day so that the 23:00-03:00 range exists.
        start_ms = day_start_utc_ms(start_day - timedelta(days=1))
        end_ms = day_start_utc_ms(end_day + timedelta(days=1))
        print(f"Period (NY fixed UTC-5): {start_day} through {end_day}")
        print(f"Symbols: {', '.join(symbols)}")
        print(f"Equity=${args.equity:.2f} | Risk={args.risk*100:.2f}% | RR={args.rr:.2f}")
        print(f"Fees={args.fee*100:.4f}%/side | Slippage={args.slippage*100:.4f}%/side")
        print("Range candle: previous day 23:00 -> current day 03:00 NY (fixed UTC-5)")
        all_data = {}
        for symbol in symbols:
            all_data[symbol] = load_or_fetch(symbol, start_ms, end_ms, args.refresh)

        trades, summary = simulate(
            all_data, start_day, end_day, args.equity, args.risk, args.rr,
            args.fee, args.slippage, args.daily_loss, args.max_daily_losses
        )
        write_outputs(trades, summary)
        print("\n========== BACKTEST SUMMARY ==========")
        for k, v in summary.items():
            if k != "daily":
                print(f"{k}: {v}")
        print("\nFiles saved:")
        print("  output/trades.csv")
        print("  output/summary.txt")
        print("  output/summary.json")
        print("  output/daily_stats.csv")
        print("\nIMPORTANT: Same-5m SL/TP collision is conservatively counted as SL.")
        return 0
    except KeyboardInterrupt:
        print("\nStopped by user.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"\nFATAL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
