"""Hybrid (QLD goldilocks / XLE reflation), Daily, cash in disinflation: the
plain daily-signal variant with the disinflationary-slowdown holding (50/50
XLP+IEF) replaced by cash earning the 3-month T-bill rate. NOT part of
Varadi's published rules.

Everything else -- signals (signals_daily_extended), the regime -> holding
map, QLD substitution, 1-day implementation lag -- is identical to
simulate_hybrid_qld_goldilocks_xle_reflation_daily_signal.py, so this reuses
its simulate() and only swaps the disinflation days' returns.

Cash return: FRED DTB3 (3-month T-bill, secondary-market discount rate, in
percent), calendar-aligned and forward-filled in fred_series, accrued as
rate / 100 / 252 per trading day -- a stand-in for a T-bill ETF or money
market fund, before fees.

Why: the user's choice on 2026-12-11, for simplicity. Disinflation is ~12% of
days (~2 stints a year, ~15 days each); in the backtest cash costs ~1.6 pts of
CAGR vs 50/50 since 2003, about evenly matched since 2021.

Usage: .venv/Scripts/python.exe backtest/simulate_hybrid_qld_goldilocks_xle_reflation_daily_signal_cash.py
"""
from pathlib import Path

import duckdb
import pandas as pd

from _levered_common import perf_stats
from simulate_hybrid_qld_goldilocks_xle_reflation_daily_signal import simulate as simulate_daily

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "curated.duckdb"
CASH = "CASH"
REPLACED = "XLP+IEF_5050"


def load_tbill_daily(con: duckdb.DuckDBPyConnection, dates: pd.DatetimeIndex) -> pd.Series:
    """Daily cash return on `dates` from the 3-month T-bill rate."""
    tb = con.execute(
        "SELECT observation_date, value FROM fred_series WHERE series_id = 'DTB3' AND value IS NOT NULL "
        "ORDER BY observation_date"
    ).df()
    if tb.empty:
        raise RuntimeError("DTB3 (3-month T-bill) is missing from fred_series -- run ingest/fetch_fred.py first")
    rate = tb.set_index(pd.to_datetime(tb["observation_date"]))["value"]
    rate = rate.reindex(dates.union(rate.index)).ffill().reindex(dates)
    if rate.isna().any():
        raise RuntimeError(f"No T-bill rate on or before {rate[rate.isna()].index[0].date()}")
    return rate / 100.0 / 252.0


def simulate(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    daily = simulate_daily(con)
    dates = pd.DatetimeIndex(daily["trading_date"])
    cash = load_tbill_daily(con, dates).to_numpy()
    dis = (daily["traded_holding"] == REPLACED).to_numpy()
    daily.loc[dis, "model_return"] = cash[dis]
    daily.loc[dis, "traded_holding"] = CASH
    return daily


def main() -> None:
    con = duckdb.connect(str(DB_PATH), read_only=True)
    daily = simulate(con)
    con.close()
    n_switches = int((daily["traded_holding"] != daily["traded_holding"].shift(1)).sum())
    print(f"Hybrid (QLD/XLE), Daily, cash in disinflation: {len(daily)} trading days, "
          f"{daily['trading_date'].min().date()} -> {daily['trading_date'].max().date()}, "
          f"{n_switches / (len(daily) / 252):.1f} holding changes per year, "
          f"{(daily['traded_holding'] == CASH).mean():.1%} of days in cash")
    print(pd.Series(perf_stats(daily["model_return"], daily["trading_date"])).to_string())
    out_path = PROJECT_ROOT / "backtest" / "hybrid_qld_goldilocks_xle_reflation_daily_signal_cash_returns.csv"
    daily.to_csv(out_path, index=False)
    print(f"\nSaved to {out_path}")


if __name__ == "__main__":
    main()
