"""Parameter perturbation test for the Hybrid (QLD/XLE) variants of the
Original/Extended Inflation Compass signal.

Instead of trusting the single published parameter set (200-day SMA, 2.0%
breakeven target, 60-day momentum windows, XLE=50% of the positive basket),
this re-runs the whole signal -> regime -> Hybrid backtest under many nearby
settings, entirely in memory (nothing is written to the database), and looks
at the DISTRIBUTION of outcomes. A robust edge looks like a broad plateau;
an overfit one looks like a single sharp peak at the published settings.

Reuses the project's own signal builders (transform/build_signals_extended.py,
by overriding its module-level constants) and execution-leg builders
(simulate_* helpers), so the baseline cell reproduces the dashboard.

Usage: .venv/Scripts/python.exe backtest/perturbation_test.py [out_dir]
"""
import sys
import time
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "transform"))
sys.path.insert(0, str(ROOT / "backtest"))

import build_signals_extended as bse  # noqa: E402
from _levered_common import perf_stats  # noqa: E402
from simulate_extended_levered_monthly import spliced_series_unlevered  # noqa: E402
from simulate_extended_monthly import load_real_total_return  # noqa: E402
from simulate_hybrid_qld_goldilocks_xle_reflation import build_qld_extended  # noqa: E402

DB_PATH = ROOT / "data" / "curated.duckdb"
REPORT_START = pd.Timestamp("1990-01-01")
SPLIT = pd.Timestamp("2003-01-01")  # real T5YIE / SPDR era starts here
BASE = dict(sma=200, target=2.0, win=60, xle=0.5)


def fast_slope(series: pd.Series, window: int) -> pd.Series:
    """Same OLS slope as bse.rolling_slope, without a Python call per window."""
    y = series.to_numpy(dtype=float)
    x = np.arange(window) - (window - 1) / 2.0
    out = np.full(len(y), np.nan)
    if len(y) >= window:
        out[window - 1:] = sliding_window_view(y, window) @ x / (x ** 2).sum()
    return pd.Series(out, index=series.index)


bse.rolling_slope = fast_slope


class Harness:
    def __init__(self) -> None:
        con = duckdb.connect(str(DB_PATH), read_only=True)
        self.gspc_close = bse.load_growth(con).set_index("trading_date")["spy_close"]
        self.exec_ret = {
            "QLD": build_qld_extended(con),
            "XLE": spliced_series_unlevered(con, "XLE"),
            "XLU": spliced_series_unlevered(con, "XLU"),
            "XLP": spliced_series_unlevered(con, "XLP"),
            "IEF": spliced_series_unlevered(con, "IEF"),
        }
        self.gspc_ret = load_real_total_return(con, "^GSPC")
        self.con = con
        self._infl: dict[int, pd.DataFrame] = {}
        self._basket: dict[tuple, pd.DataFrame] = {}
        base_infl = self._inflation(BASE["win"])
        base_basket = self._basket_df(BASE["xle"], BASE["win"])
        self.idx = self.gspc_close.index.intersection(base_infl.index).intersection(base_basket.index)
        self.idx = self.idx[self.idx >= pd.Timestamp("1988-01-01")]
        self.R = {k: v.reindex(self.idx) for k, v in self.exec_ret.items()}
        self.bench = self.gspc_ret.reindex(self.idx)
        is_me = pd.Series(self.idx, index=self.idx).groupby(self.idx.to_period("M")).transform("max") == self.idx
        self.is_month_end = is_me.to_numpy()

    def _inflation(self, win: int) -> pd.DataFrame:
        if win not in self._infl:
            bse.MOMENTUM_WINDOW_DAYS = win
            bse.MOMENTUM_WINDOW_MONTHS = max(1, round(win / 20))
            self._infl[win] = bse.load_inflation_spliced(self.con).set_index("trading_date")
        return self._infl[win]

    def _basket_df(self, xle: float, win: int) -> pd.DataFrame:
        key = (xle, win)
        if key not in self._basket:
            rest = (1.0 - xle) / 3.0
            bse.POSITIVE_BASKET = {"XLE": xle, "XLI": rest, "XLF": rest, "XLB": rest}
            bse.MOMENTUM_WINDOW_DAYS = win
            self._basket[key] = bse.load_sector_basket_spliced(self.con).set_index("trading_date")
        return self._basket[key]

    def holdings(self, sma: int, target: float, win: int, xle: float) -> np.ndarray:
        """Per-day traded holding code on self.idx: 0=XLE 1=QLD 2=XLU 3=XLP+IEF."""
        close = self.gspc_close
        growth = (close > close.rolling(sma, min_periods=sma).mean()).reindex(self.idx)
        infl = self._inflation(win).reindex(self.idx)
        basket = self._basket_df(xle, win).reindex(self.idx)
        above = infl["inflation_level"] > target
        mom = infl["breakeven_momentum_up"].fillna(False).astype(bool)
        inflation_on = above & (mom | basket["asset_momentum_up"].fillna(False).astype(bool))
        g = growth.to_numpy(dtype=bool)
        i = inflation_on.to_numpy(dtype=bool)
        code = np.where(g & i, 0, np.where(g & ~i, 1, np.where(~g & i, 2, 3)))
        code = code.astype(float)
        code[growth.isna().to_numpy()] = np.nan
        return code

    def _returns(self, hold: pd.Series, pid: pd.Series) -> pd.Series:
        lx = (1.0 + self.R["XLP"]).groupby(pid).cumprod()
        li = (1.0 + self.R["IEF"]).groupby(pid).cumprod()
        nav = 0.5 * lx + 0.5 * li
        blend = nav / nav.groupby(pid).shift(1).fillna(1.0) - 1.0
        ret = np.select(
            [hold == 0, hold == 1, hold == 2, hold == 3],
            [self.R["XLE"], self.R["QLD"], self.R["XLU"], blend],
            default=np.nan,
        )
        return pd.Series(ret, index=self.idx)

    def run(self, mode: str, **p) -> pd.Series:
        code = pd.Series(self.holdings(**p), index=self.idx)
        if mode == "daily":
            hold = code.shift(1)
            pid = (hold != hold.shift(1)).cumsum()
        else:
            dec = code.where(self.is_month_end)
            hold = dec.ffill().shift(1)
            pid = pd.Series(self.is_month_end, index=self.idx).shift(1, fill_value=False).cumsum()
        ret = self._returns(hold, pid)
        ret = ret[(ret.index >= REPORT_START) & hold.notna()].dropna()
        return ret


def cagr(r: pd.Series) -> float:
    if len(r) < 20:
        return np.nan
    return float((1.0 + r).prod() ** (252.0 / len(r)) - 1.0)


def stats(r: pd.Series) -> dict:
    s = perf_stats(r)
    return {
        "CAGR": s["CAGR"], "Sharpe": s["Sharpe"], "MaxDD": s["MaxDrawdown"], "Calmar": s["Calmar"],
        "CAGR_pre2003": cagr(r[r.index < SPLIT]), "CAGR_post2003": cagr(r[r.index >= SPLIT]),
    }


def main() -> None:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "backtest"
    t0 = time.time()
    h = Harness()
    print(f"harness ready in {time.time() - t0:.1f}s; {len(h.idx)} signal days "
          f"{h.idx.min().date()} -> {h.idx.max().date()}")

    bench = h.bench[h.bench.index >= REPORT_START].dropna()
    bench_cagr = cagr(bench)
    print(f"S&P 500 (^GSPC) CAGR over the same window: {bench_cagr:.1%}\n")

    # ---- baseline reproduction check -------------------------------------
    for mode, expected in (("daily", "28.8% / 1.07 / -45.7%"), ("monthly", "30.6% / 1.11 / -41.0%")):
        s = stats(h.run(mode, **BASE))
        print(f"baseline {mode:7s}: CAGR {s['CAGR']:.1%}  Sharpe {s['Sharpe']:.2f}  MaxDD {s['MaxDD']:.1%}"
              f"   (dashboard: {expected})")
    print()

    # ---- one-at-a-time sweeps --------------------------------------------
    sweeps = {
        "sma": [100, 125, 150, 175, 200, 225, 250, 275, 300],
        "target": [1.5, 1.7, 1.8, 1.9, 2.0, 2.1, 2.2, 2.3, 2.5],
        "win": [20, 30, 40, 50, 60, 70, 80, 100, 120],
        "xle": [0.25, 0.35, 0.5, 0.65, 0.75],
    }
    sweep_rows = []
    for name, values in sweeps.items():
        for v in values:
            p = {**BASE, name: v}
            for mode in ("daily", "monthly"):
                sweep_rows.append({"param": name, "value": v, "mode": mode, **stats(h.run(mode, **p))})
    sweep = pd.DataFrame(sweep_rows)
    for mode in ("daily", "monthly"):
        print(f"=== one-at-a-time sweep, Hybrid {mode} (CAGR / Sharpe / MaxDD) ===")
        for name in sweeps:
            sub = sweep[(sweep["param"] == name) & (sweep["mode"] == mode)]
            cells = [
                f"{row.value}{'*' if row.value == BASE[name] else ''}: {row.CAGR:.0%}/{row.Sharpe:.2f}/{row.MaxDD:.0%}"
                for row in sub.itertuples()
            ]
            print(f"  {name:6s} " + " | ".join(cells))
        print()

    # ---- joint random perturbation ---------------------------------------
    rng = np.random.default_rng(7)
    grid = dict(sma=[150, 175, 200, 225, 250], target=[1.8, 1.9, 2.0, 2.1, 2.2],
                win=[40, 50, 60, 70, 80], xle=[0.35, 0.5, 0.65])
    n = 400
    joint_rows = []
    for _ in range(n):
        p = {k: rng.choice(v).item() for k, v in grid.items()}
        for mode in ("daily", "monthly"):
            joint_rows.append({**p, "mode": mode, **stats(h.run(mode, **p))})
    joint = pd.DataFrame(joint_rows)

    for mode in ("daily", "monthly"):
        j = joint[joint["mode"] == mode]
        base_s = stats(h.run(mode, **BASE))
        print(f"=== joint perturbation, Hybrid {mode}: {len(j)} random combos "
              f"(sma 150-250, target 1.8-2.2, window 40-80, XLE weight 35-65%) ===")
        for col, fmt in (("CAGR", "{:.1%}"), ("Sharpe", "{:.2f}"), ("MaxDD", "{:.1%}"),
                         ("CAGR_pre2003", "{:.1%}"), ("CAGR_post2003", "{:.1%}")):
            q = j[col].quantile([0.05, 0.25, 0.5, 0.75, 0.95])
            rank = (j[col] < base_s[col]).mean()
            print(f"  {col:14s} p5 {fmt.format(q.iloc[0])}  p25 {fmt.format(q.iloc[1])}  "
                  f"median {fmt.format(q.iloc[2])}  p75 {fmt.format(q.iloc[3])}  p95 {fmt.format(q.iloc[4])}"
                  f"   | published settings rank at {rank:.0%} percentile")
        print(f"  share of combos with CAGR > S&P ({bench_cagr:.1%}): {(j['CAGR'] > bench_cagr).mean():.0%}"
              f"   | Sharpe > 0.8: {(j['Sharpe'] > 0.8).mean():.0%}"
              f"   | worst-case CAGR {j['CAGR'].min():.1%}, worst Sharpe {j['Sharpe'].min():.2f}")
        print()

    sweep.to_csv(out_dir / "perturbation_sweep.csv", index=False)
    joint.to_csv(out_dir / "perturbation_joint.csv", index=False)

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        fig, axes = plt.subplots(1, 3, figsize=(13, 3.8))
        for ax, (col, label) in zip(axes, (("CAGR", "CAGR"), ("Sharpe", "Sharpe"), ("MaxDD", "Max drawdown"))):
            for mode, color in (("daily", "#d6336c"), ("monthly", "#9552d4")):
                j = joint[joint["mode"] == mode]
                ax.hist(j[col], bins=25, alpha=0.55, color=color, label=f"Hybrid {mode}")
                ax.axvline(stats(h.run(mode, **BASE))[col], color=color, lw=2, ls="--")
            ax.set_title(f"{label} across {n} perturbed settings")
            ax.legend(frameon=False, fontsize=8)
        fig.suptitle("Dashed lines = published parameter set", fontsize=10)
        fig.tight_layout()
        fig.savefig(out_dir / "perturbation_hist.png", dpi=130)
        print(f"saved {out_dir / 'perturbation_hist.png'}")
    except Exception as exc:  # plotting is optional
        print(f"(skipped chart: {exc})")

    print(f"done in {time.time() - t0:.0f}s; CSVs in {out_dir}")


if __name__ == "__main__":
    main()
