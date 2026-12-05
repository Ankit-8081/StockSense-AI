"""Compare prediction models on REAL data. Run from backend/:  python -m tools.benchmark [--h 5] [--market NSE]

Variants (same walk-forward rules, same metrics):
  own     one model per stock, trained on that stock only (what the app does now)
  pooled  one model trained on many stocks at once, predicting each stock
Reports mean accuracy edge over baseline, AUC and Brier skill. Prefer whatever wins on AUC and Brier skill.
"""
import argparse, math, pickle, os, sys
import numpy as np, pandas as pd
from sklearn.metrics import roc_auc_score
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services import quant_model as q

UNIVERSE = {
    "NSE": "RELIANCE TCS HDFCBANK INFY ICICIBANK HINDUNILVR ITC SBIN BHARTIARTL KOTAKBANK LT AXISBANK ASIANPAINT MARUTI SUNPHARMA TITAN BAJFINANCE WIPRO ULTRACEMCO NESTLEIND ONGC NTPC POWERGRID TATAMOTORS TATASTEEL M&M HCLTECH TECHM COALINDIA ADANIPORTS".split(),
    "US": "AAPL MSFT AMZN GOOGL META NVDA JPM JNJ V PG XOM HD KO PEP WMT BAC CSCO ORCL MRK ABT CVX COST MCD NKE INTC AMD DIS T VZ PFE".split(),
}


def load(market, cache):
    if os.path.exists(cache):
        return pickle.load(open(cache, "rb"))
    from services.stock_data import _yf_v8_history
    suf = ".NS" if market == "NSE" else ""
    idx = _yf_v8_history(q.INDEX_TICKER[market], "5y", "1d")
    data = {}
    for s in UNIVERSE[market]:
        try:
            c = _yf_v8_history(s + suf, "5y", "1d")
            if c and len(c) > 900:
                data[s] = c
                print("loaded", s, len(c))
        except Exception as e:
            print("skip", s, e)
    pickle.dump((data, idx), open(cache, "wb"))
    return data, idx


def dataset(data, idx, h):
    rows = []
    for s, c in data.items():
        f = q.build_features(c, idx)
        fut = f["close"].shift(-h)
        f["y"] = (fut / f["close"] - 1 > 0).astype(float).where(fut.notna())
        f["sym"] = s
        rows.append(f.dropna(subset=q.FEATURES + ["y"]))
    return pd.concat(rows, ignore_index=True)


def run(df, h, pooled):
    """Walk-forward by calendar date. Returns DataFrame sym, p, y for out-of-sample rows."""
    dates = sorted(df["time"].unique())
    start = dates[q.MIN_TRAIN]
    out, i = [], q.MIN_TRAIN
    while i < len(dates):
        j = min(i + q.STEP, len(dates))
        cut = dates[max(i - h, 0)]                       # embargo: labels of training rows end before test starts
        test = df[(df["time"] >= dates[i]) & (df["time"] < (dates[j] if j < len(dates) else "9999"))]
        if pooled:
            tr = df[df["time"] < cut]
            m = q._fit(tr[q.FEATURES].to_numpy(), tr["y"].to_numpy().astype(int))
            if m is not None and len(test):
                out.append(pd.DataFrame({"sym": test["sym"], "p": q._proba(m, test[q.FEATURES].to_numpy()), "y": test["y"]}))
        else:
            for s, g in test.groupby("sym"):
                tr = df[(df["sym"] == s) & (df["time"] < cut)]
                m = q._fit(tr[q.FEATURES].to_numpy(), tr["y"].to_numpy().astype(int)) if len(tr) > 200 else None
                if m is not None:
                    out.append(pd.DataFrame({"sym": g["sym"], "p": q._proba(m, g[q.FEATURES].to_numpy()), "y": g["y"]}))
        i = j
    return pd.concat(out, ignore_index=True)


def summarize(name, r, h):
    rows = []
    for s, g in r.groupby("sym"):
        if g["y"].nunique() < 2:
            continue
        e = q.evaluate(g["p"].to_numpy(), g["y"].to_numpy().astype(int), h)
        rows.append({"sym": s, "auc": roc_auc_score(g["y"], g["p"]), **e})
    t = pd.DataFrame(rows)
    allauc = roc_auc_score(r["y"], r["p"])
    print(f"\n== {name} ==")
    print(f"stocks {len(t)} | mean AUC {t.auc.mean():.4f} | pooled AUC {allauc:.4f} | mean acc edge {t.edge.mean() * 100:+.2f} pts "
          f"| mean Brier skill {t.brier_skill.mean() * 100:+.2f}% | stocks with 'some_edge' {(t.verdict == 'some_edge').sum()} | with no_edge {(t.verdict == 'no_edge').sum()}")
    return t


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=int, default=5)
    ap.add_argument("--market", default="NSE")
    a = ap.parse_args()
    data, idx = load(a.market, f"bench_{a.market}.pkl")
    df = dataset(data, idx, a.h)
    print(f"{len(data)} stocks, {len(df)} rows, horizon {a.h}d")
    summarize("own (current)", run(df, a.h, False), a.h)
    summarize("pooled", run(df, a.h, True), a.h)
