"""Would tolerance bands (hysteresis) on the four input signals cut noise
trades and help the Hybrid (QLD/XLE), Daily variant?

A band makes a signal sticky: instead of flipping the moment the input
crosses its threshold, it only flips once the input crosses the FAR edge of
a band around it (MaxAlpha's design). This re-runs the Hybrid Daily
backtest in memory with bands on each signal, alone and combined, and
reports trades/year, CAGR, Sharpe, max drawdown, and CAGR net of a
per-switch trading cost (noise trades are free in the plain backtest, which
is exactly where they flatter it).

  Growth    S&P 500 vs its 200-day average, band = +/- x% of the average
  Level     5y breakeven vs 2.0%, band = +/- x percentage points
  Momentum  5y breakeven minus its value 60 days ago, band = +/- x points
  Sector    cyclicals/defensives 60-day slope, band = +/- x * median |slope|

Reuses perturbation_test.Harness (nothing is written to the database).

Usage: .venv/Scripts/python.exe backtest/hysteresis_test.py
"""
import itertools
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from perturbation_test import BASE, REPORT_START, SPLIT, Harness, cagr  # noqa: E402
from _levered_common import perf_stats  # noqa: E402

COSTS_BPS = (0, 10, 25)  # cost per holding switch, as bps of the portfolio


def sticky(x: np.ndarray, up: np.ndarray, down: np.ndarray) -> np.ndarray:
    """True once x > up, False once x < down, otherwise the previous state."""
    out = np.full(len(x), np.nan)
    state = None
    for i, xi in enumerate(x):
        if np.isnan(xi) or np.isnan(up[i]) or np.isnan(down[i]):
            continue
        if state is None:
            state = xi > (up[i] + down[i]) / 2.0
        elif xi > up[i]:
            state = True
        elif xi < down[i]:
            state = False
        out[i] = state
    return out


def signal(x, up, down, band) -> np.ndarray:
    """Plain comparison when there's no band (so band=0 reproduces the
    baseline exactly, ties included), hysteresis otherwise."""
    if band == 0:
        return np.where(np.isnan(x) | np.isnan(up), np.nan, (x > up).astype(float))
    return sticky(x, up, down)


class BandHarness(Harness):
    def __init__(self) -> None:
        super().__init__()
        win, xle = BASE["win"], BASE["xle"]
        infl = self._inflation(win).reindex(self.idx)
        basket = self._basket_df(xle, win).reindex(self.idx)
        close = self.gspc_close
        self.close = close.reindex(self.idx).to_numpy(float)
        self.sma = close.rolling(BASE["sma"], min_periods=BASE["sma"]).mean().reindex(self.idx).to_numpy(float)
        self.level = infl["inflation_level"].to_numpy(float)
        self.mom_diff = (infl["inflation_level"] - infl["inflation_level"].shift(win)).to_numpy(float)
        self.slope = basket["sector_basket_slope_60d"].to_numpy(float)
        self.slope_scale = float(np.nanmedian(np.abs(self.slope)))

    def raw_flags(self, bg=0.0, bl=0.0, bm=0.0, bs=0.0) -> dict:
        t = BASE["target"]
        zeros = np.zeros(len(self.idx))
        return {
            "growth": signal(self.close, self.sma * (1 + bg), self.sma * (1 - bg), bg),
            "level": signal(self.level, np.full(len(zeros), t + bl), np.full(len(zeros), t - bl), bl),
            "momentum": signal(self.mom_diff, zeros + bm, zeros - bm, bm),
            "sector": signal(self.slope, zeros + bs * self.slope_scale, zeros - bs * self.slope_scale, bs),
        }

    def code(self, **bands) -> np.ndarray:
        f = self.raw_flags(**bands)
        g, lv, m, s = (np.nan_to_num(f[k]).astype(bool) for k in ("growth", "level", "momentum", "sector"))
        inflation_on = lv & (m | s)
        code = np.where(g & inflation_on, 0, np.where(g & ~inflation_on, 1, np.where(~g & inflation_on, 2, 3))).astype(float)
        code[np.isnan(f["growth"])] = np.nan
        return code

    def run_bands(self, **bands) -> tuple[pd.Series, pd.Series]:
        """(daily returns, per-day switch flag) for the daily-signal Hybrid."""
        code = pd.Series(self.code(**bands), index=self.idx)
        hold = code.shift(1)
        pid = (hold != hold.shift(1)).cumsum()
        ret = self._returns(hold, pid)
        switch = ((hold != hold.shift(1)) & hold.notna() & hold.shift(1).notna()).astype(float)
        keep = (ret.index >= REPORT_START) & hold.notna()
        return ret[keep].dropna(), switch[ret[keep].dropna().index]


def evaluate(h: BandHarness, **bands) -> dict:
    ret, sw = h.run_bands(**bands)
    years = len(ret) / 252.0
    out = {"trades_yr": sw.sum() / years}
    for bps in COSTS_BPS:
        net = ret - sw * bps / 1e4
        out[f"CAGR@{bps}bp"] = cagr(net)
    s = perf_stats(ret)
    out.update({"Sharpe": s["Sharpe"], "MaxDD": s["MaxDrawdown"],
                "pre2003": cagr(ret[ret.index < SPLIT]), "post2003": cagr(ret[ret.index >= SPLIT])})
    return out


def fmt(label: str, r: dict) -> str:
    return (f"{label:34s} {r['trades_yr']:5.1f}/yr | CAGR {r['CAGR@0bp']:.1%} -> {r['CAGR@10bp']:.1%} (10bp) "
            f"-> {r['CAGR@25bp']:.1%} (25bp) | Sharpe {r['Sharpe']:.2f} | MaxDD {r['MaxDD']:.1%} "
            f"| pre-03 {r['pre2003']:.1%} post-03 {r['post2003']:.1%}")


def main() -> None:
    h = BandHarness()
    base = evaluate(h)
    print("Reconstructed baseline (no bands); dashboard shows 28.8% CAGR / 1.07 Sharpe / -45.7% MaxDD, 11.5 trades/yr")
    print(fmt("no bands", base))
    print()

    ref = h.raw_flags()
    years = len(h.idx[h.idx >= REPORT_START]) / 252.0
    mask = h.idx >= REPORT_START
    print("How often each raw signal flips (per year, no bands):")
    for k, v in ref.items():
        s = pd.Series(v)[mask]
        s = s.dropna()
        print(f"  {k:9s} {(s != s.shift()).sum() / years:5.1f} flips/yr")
    print()

    sweeps = {
        "bg": ("Growth band (+/- % of 200d avg)", [0.005, 0.01, 0.02, 0.03, 0.05]),
        "bl": ("Level band (+/- pts of breakeven)", [0.05, 0.10, 0.15, 0.20]),
        "bm": ("Momentum band (+/- pts)", [0.02, 0.05, 0.10, 0.15]),
        "bs": ("Sector band (x median |slope|)", [0.25, 0.5, 1.0, 2.0]),
    }
    print("=== one signal at a time ===")
    for key, (name, values) in sweeps.items():
        for v in values:
            print(fmt(f"{name.split(' (')[0]} band {v}", evaluate(h, **{key: v})))
        print()

    print("=== combined bands (grid, 54 combos) ===")
    combos = []
    for bg, bl, bm, bs in itertools.product([0, 0.01, 0.02], [0, 0.05, 0.10], [0, 0.05, 0.10], [0, 0.5, 1.0]):
        if (bg, bl, bm, bs) == (0, 0, 0, 0):
            continue
        r = evaluate(h, bg=bg, bl=bl, bm=bm, bs=bs)
        combos.append({"bg": bg, "bl": bl, "bm": bm, "bs": bs, **r})
    df = pd.DataFrame(combos)
    print(f"trades/yr: baseline {base['trades_yr']:.1f}; combined median {df['trades_yr'].median():.1f} "
          f"(range {df['trades_yr'].min():.1f}-{df['trades_yr'].max():.1f})")
    for col, label in (("CAGR@0bp", "gross CAGR"), ("CAGR@10bp", "CAGR net of 10bp/switch"),
                       ("CAGR@25bp", "CAGR net of 25bp/switch"), ("Sharpe", "Sharpe"), ("MaxDD", "MaxDD")):
        b = base[col]
        better = (df[col] > b).mean() if col != "MaxDD" else (df[col] > b).mean()
        q = df[col].quantile([0.1, 0.5, 0.9])
        f = (lambda v: f"{v:.1%}") if col != "Sharpe" else (lambda v: f"{v:.2f}")
        print(f"  {label:26s} baseline {f(b)} | combos p10 {f(q.iloc[0])}  median {f(q.iloc[1])}  p90 {f(q.iloc[2])} "
              f"| {better:.0%} of combos beat baseline")
    print()
    for col in ("bg", "bl", "bm", "bs"):
        g = df.groupby(col)[["trades_yr", "CAGR@0bp", "CAGR@10bp", "Sharpe", "MaxDD"]].median()
        print(f"median by {col} setting (other bands vary):")
        print(g.to_string(float_format=lambda v: f"{v:.3f}"))
        print()
    df.to_csv(Path(sys.argv[1]) / "hysteresis_combos.csv" if len(sys.argv) > 1 else Path("hysteresis_combos.csv"), index=False)


if __name__ == "__main__":
    main()
