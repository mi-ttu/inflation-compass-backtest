"""Hybrid (QLD goldilocks / XLE reflation), Daily, cash in disinflation, with a
+/-2% tolerance band on the growth signal: the live variant since 2026-12-30.
NOT part of Varadi's published rules.

The band makes growth sticky. It turns on only when the S&P 500 closes more
than 2% above its 200-day average, turns off only when it closes more than 2%
below, and in between keeps its last state. The other three signals, the
regime -> holding map, cash in disinflation and the 1-day implementation lag
are identical to simulate_hybrid_qld_goldilocks_xle_reflation_daily_signal_cash.py.

Why: the user's choice on 2026-12-30, to cut whipsaw trades around the average.
Band widths were compared in hysteresis_test.py; the dependable gain is ~40%
fewer trades, and the differences in CAGR between nearby widths are mostly noise.

Usage: .venv/Scripts/python.exe backtest/simulate_hybrid_qld_goldilocks_xle_reflation_daily_signal_cash_band2.py
"""
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from _levered_common import perf_stats
from simulate_extended_levered_monthly import spliced_series_unlevered
from simulate_extended_monthly import load_real_total_return
from simulate_hybrid_qld_goldilocks_xle_reflation import build_qld_extended
from simulate_hybrid_qld_goldilocks_xle_reflation_daily_signal import REGIME_MAP, REPORT_START, SUBSTITUTION
from simulate_hybrid_qld_goldilocks_xle_reflation_daily_signal_cash import CASH, REPLACED, load_tbill_daily

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "curated.duckdb"
OUT_NAME = "hybrid_qld_goldilocks_xle_reflation_daily_signal_cash_band2_returns.csv"
GROWTH_BAND = 0.02


def banded_growth(close, sma, band: float) -> list[bool]:
    """Growth state per day: on above sma*(1+band), off below sma*(1-band),
    otherwise unchanged. Starts from the plain comparison; False while the
    average is still warming up, like the plain signal. band=0 IS the plain signal."""
    out, state = [], None
    for c, s in zip(close, sma, strict=True):
        if np.isfinite(c) and np.isfinite(s):
            if state is None or band == 0:
                state = bool(c > s)
            elif c > s * (1 + band):
                state = True
            elif c < s * (1 - band):
                state = False
        out.append(bool(state))
    return out


def simulate(con: duckdb.DuckDBPyConnection, band: float = GROWTH_BAND) -> pd.DataFrame:
    sig = con.execute(
        "SELECT trading_date, spy_close, spy_sma_200, inflation_on FROM signals_daily_extended ORDER BY trading_date"
    ).df()
    sig["trading_date"] = pd.to_datetime(sig["trading_date"])
    growth = banded_growth(sig["spy_close"].to_numpy(float), sig["spy_sma_200"].to_numpy(float), band)
    live = {**SUBSTITUTION, REPLACED: CASH}
    held = [REGIME_MAP[(g, bool(i))][1] for g, i in zip(growth, sig["inflation_on"], strict=True)]
    sig["traded_holding"] = pd.Series([live.get(h, h) for h in held]).shift(1)  # 1-day implementation lag
    sig = sig[sig["traded_holding"].notna() & (sig["trading_date"] >= REPORT_START)].reset_index(drop=True)

    dates = pd.DatetimeIndex(sig["trading_date"])
    returns = {
        "QLD": build_qld_extended(con).reindex(dates),
        "XLE": spliced_series_unlevered(con, "XLE").reindex(dates),
        "XLU": spliced_series_unlevered(con, "XLU").reindex(dates),
        CASH: load_tbill_daily(con, dates),
    }
    model = np.full(len(sig), np.nan)
    for holding, r in returns.items():
        mask = (sig["traded_holding"] == holding).to_numpy()
        model[mask] = r.to_numpy()[mask]
    return pd.DataFrame({
        "trading_date": dates, "traded_holding": sig["traded_holding"], "model_return": model,
        "spy_return": load_real_total_return(con, "^GSPC").reindex(dates).to_numpy(),
    })


def main() -> None:
    con = duckdb.connect(str(DB_PATH), read_only=True)
    daily = simulate(con)
    con.close()
    n_switches = int((daily["traded_holding"] != daily["traded_holding"].shift(1)).sum())
    print(f"Hybrid (QLD/XLE), Daily, cash in disinflation, +/-{GROWTH_BAND:.0%} growth band: {len(daily)} trading days, "
          f"{daily['trading_date'].min().date()} -> {daily['trading_date'].max().date()}, "
          f"{n_switches / (len(daily) / 252):.1f} holding changes per year")
    print(pd.Series(perf_stats(daily["model_return"], daily["trading_date"])).to_string())
    out_path = PROJECT_ROOT / "backtest" / OUT_NAME
    daily.to_csv(out_path, index=False)
    print(f"\nSaved to {out_path}")


if __name__ == "__main__":
    main()
