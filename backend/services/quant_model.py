"""Statistical forecast of whether a stock closes higher over the next 1 or 5 trading days.

Trains on the stock's own daily history (plus the market index), checks itself with a
walk-forward backtest, and reports the result honestly. No AI model is involved here.
"""
import math
import threading
import time
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler, FunctionTransformer

from services.stock_data import get_history, _yf_v8_history, _cache_get, _cache_set

INDEX_TICKER = {"NSE": "%5ENSEI", "BSE": "%5EBSESN", "NYSE": "%5EGSPC", "NASDAQ": "%5EGSPC", "US": "%5EGSPC"}
FEATURES = ["ret_1", "ret_5", "ret_10", "ret_20", "vol_10", "vol_20", "vol_ratio", "rsi", "macd_hist",
            "dist_sma20", "dist_sma50", "dist_sma200", "bb_pos", "atr", "vol_rel", "range_pos",
            "idx_ret_5", "idx_ret_20", "idx_dist_sma50", "rel_str_20"]
LABELS = {
    "ret_1": ("1-day return", "pct"), "ret_5": ("5-day return", "pct"), "ret_10": ("10-day return", "pct"),
    "ret_20": ("20-day return", "pct"), "vol_10": ("10-day volatility", "pct"), "vol_20": ("20-day volatility", "pct"),
    "vol_ratio": ("Short vs long volatility", "x"), "rsi": ("RSI (14)", "rsi"), "macd_hist": ("MACD momentum", "pct"),
    "dist_sma20": ("Price vs 20-day average", "pct"), "dist_sma50": ("Price vs 50-day average", "pct"),
    "dist_sma200": ("Price vs 200-day average", "pct"), "bb_pos": ("Position in Bollinger bands", "x"),
    "atr": ("Average daily range", "pct"), "vol_rel": ("Volume vs 20-day average", "x"),
    "range_pos": ("Position in 1-year range", "pct"), "idx_ret_5": ("Market 5-day return", "pct"),
    "idx_ret_20": ("Market 20-day return", "pct"), "idx_dist_sma50": ("Market vs its 50-day average", "pct"),
    "rel_str_20": ("20-day return vs market", "pct"),
}
MIN_TRAIN = 400          # trading days before the first backtest block
STEP = 42                # retrain every ~2 months
_slots = threading.BoundedSemaphore(2)   # training is CPU heavy: at most 2 at once


# ── features ────────────────────────────────────────────────────────────────
def _rsi(c: pd.Series, n: int = 14) -> pd.Series:
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def build_features(candles: list, index_candles: list | None = None) -> pd.DataFrame:
    df = pd.DataFrame(candles)
    df = df[df["close"] > 0].drop_duplicates("time").sort_values("time").reset_index(drop=True)
    c, h, l, v = (df[k].astype(float) for k in ("close", "high", "low", "volume"))
    lc = np.log(c)
    lr = lc.diff()
    f = pd.DataFrame({"time": df["time"], "close": c})
    for n in (1, 5, 10, 20):
        f[f"ret_{n}"] = lc.diff(n)
    f["vol_10"], f["vol_20"] = lr.rolling(10).std(), lr.rolling(20).std()
    f["vol_ratio"] = f["vol_10"] / lr.rolling(60).std()
    f["rsi"] = (_rsi(c) - 50) / 50
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    f["macd_hist"] = (macd - macd.ewm(span=9, adjust=False).mean()) / c
    for n in (20, 50, 200):
        f[f"dist_sma{n}"] = c / c.rolling(n).mean() - 1
    f["bb_pos"] = (c - c.rolling(20).mean()) / (2 * c.rolling(20).std())
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    f["atr"] = tr.rolling(14).mean() / c
    vs = v.shift(1)   # yesterday's volume: today's bar may still be forming
    f["vol_rel"] = np.log(vs / vs.rolling(20).mean()).replace([np.inf, -np.inf], np.nan).clip(-2, 2)
    lo, hi = c.rolling(252, min_periods=60).min(), c.rolling(252, min_periods=60).max()
    f["range_pos"] = (c - lo) / (hi - lo).replace(0, np.nan)

    if index_candles:
        ix = pd.DataFrame(index_candles).drop_duplicates("time").set_index("time")["close"].astype(float)
        ic = ix.reindex(f["time"]).ffill().reset_index(drop=True)
        ilc = np.log(ic)
        f["idx_ret_5"], f["idx_ret_20"] = ilc.diff(5), ilc.diff(20)
        f["idx_dist_sma50"] = ic / ic.rolling(50).mean() - 1
        f["rel_str_20"] = f["ret_20"] - f["idx_ret_20"]
    else:
        for k in ("idx_ret_5", "idx_ret_20", "idx_dist_sma50", "rel_str_20"):
            f[k] = 0.0
    return f.replace([np.inf, -np.inf], np.nan)


# ── models ──────────────────────────────────────────────────────────────────
_clip = FunctionTransformer(lambda x: np.clip(x, -4, 4))


def _fit(X, y):
    if len(set(y)) < 2:
        return None
    lr = make_pipeline(StandardScaler(), _clip, LogisticRegression(C=0.05, max_iter=500))
    gb = HistGradientBoostingClassifier(max_depth=3, learning_rate=0.05, max_iter=80, min_samples_leaf=40,
                                        l2_regularization=5.0, random_state=0)
    lr.fit(X, y)
    gb.fit(X, y)
    return lr, gb


def _proba(models, X):
    lr, gb = models
    return 0.5 * lr.predict_proba(X)[:, 1] + 0.5 * gb.predict_proba(X)[:, 1]


def _logit(p):
    p = np.clip(p, 1e-4, 1 - 1e-4)
    return np.log(p / (1 - p))


def _fmt(kind, v):
    if kind == "pct":
        return f"{v * 100:+.1f}%"
    if kind == "rsi":
        return f"{50 + 50 * v:.0f}"
    return f"{v:+.2f}" if kind == "x" else f"{v:.2f}"


# ── forecast ────────────────────────────────────────────────────────────────
def backtest(X: np.ndarray, y: np.ndarray, h: int):
    """Expanding-window walk-forward. Labels look h days ahead, so training stops h days before each test block."""
    preds, labels = [], []
    s = MIN_TRAIN
    while s < len(X):
        e = min(s + STEP, len(X))
        tr = slice(0, s - h)
        m = _fit(X[tr], y[tr])
        if m is not None:
            preds.append(_proba(m, X[s:e]))
            labels.append(y[s:e])
        s = e
    if not preds:
        return None
    return np.concatenate(preds), np.concatenate(labels)


def evaluate(p: np.ndarray, y: np.ndarray, h: int) -> dict:
    n = len(y)
    up = float(y.mean())
    acc = float(((p > 0.5) == (y == 1)).mean())
    baseline = max(up, 1 - up)                         # best constant guess, chosen with hindsight
    brier = float(((p - y) ** 2).mean())
    brier_const = float(((up - y) ** 2).mean())
    skill = 1 - brier / brier_const if brier_const > 0 else 0.0
    n_eff = max(n / h, 1)                               # overlapping labels carry less independent evidence
    z = (acc - baseline) / math.sqrt(max(baseline * (1 - baseline), 1e-6) / n_eff)
    conf = np.abs(p - 0.5) >= 0.08
    conf_acc = float(((p[conf] > 0.5) == (y[conf] == 1)).mean()) if conf.sum() >= 20 else None
    edge = acc - baseline
    if edge >= 0.02 and z >= 1.5 and skill > 0:
        verdict = "some_edge"
    elif edge > 0 and skill > 0:
        verdict = "weak_edge"
    else:
        verdict = "no_edge"
    return {"n_tests": n, "accuracy": round(acc, 4), "baseline": round(baseline, 4), "edge": round(edge, 4),
            "z": round(z, 2), "brier_skill": round(skill, 4), "confident_accuracy": None if conf_acc is None else round(conf_acc, 4),
            "confident_calls": int(conf.sum()), "up_rate": round(up, 4), "verdict": verdict}


def _calibrator(p: np.ndarray, y: np.ndarray):
    cal = LogisticRegression(C=1.0)
    cal.fit(_logit(p).reshape(-1, 1), y)
    slope = float(cal.coef_[0][0])
    return cal if slope > 0.05 else None


def forecast(symbol: str, market: str, horizon: int = 5) -> dict:
    """Returns the model's view, or {"available": False, "reason": ...}."""
    key = f"quant_{symbol.upper()}_{market.upper()}_{horizon}"
    hit = _cache_get(key)
    if hit:
        return hit
    candles = get_history(symbol, market, "5y", "1d")
    if len(candles) < MIN_TRAIN + 250:
        return {"available": False, "reason": "Not enough price history (needs about 2.5 years)."}
    ik = INDEX_TICKER.get(market.upper())
    idx = _cache_get(f"qidx_{ik}")
    if idx is None and ik:
        idx = _yf_v8_history(ik, "5y", "1d")
        if idx:
            _cache_set(f"qidx_{ik}", idx, ttl=3600)
    f = build_features(candles, idx or None)
    f["y"] = (f["close"].shift(-horizon) / f["close"] - 1 > 0).astype(float).where(f["close"].shift(-horizon).notna())
    valid = f.dropna(subset=FEATURES)
    if len(valid) < MIN_TRAIN + 150:
        return {"available": False, "reason": "Not enough usable history after warm-up."}
    labeled = valid.dropna(subset=["y"])
    X, y = labeled[FEATURES].to_numpy(), labeled["y"].to_numpy().astype(int)
    x_now = valid[FEATURES].iloc[[-1]].to_numpy()

    if not _slots.acquire(timeout=20):
        return {"available": False, "reason": "The model is busy. Try again in a moment."}
    try:
        bt = backtest(X, y, horizon)
        if bt is None:
            return {"available": False, "reason": "Could not run the backtest."}
        p_oos, y_oos = bt
        stats = evaluate(p_oos, y_oos, horizon)
        cal = _calibrator(p_oos, y_oos)
        final = _fit(X[: len(X) - 0], y)
        if final is None:
            return {"available": False, "reason": "Not enough variety in past moves."}
        p_raw = float(_proba(final, x_now)[0])
    finally:
        _slots.release()

    base_up = float(y.mean())
    p_up = float(cal.predict_proba(_logit(np.array([p_raw])).reshape(-1, 1))[0][1]) if cal is not None else base_up
    if stats["verdict"] == "no_edge":
        direction = "NEUTRAL"
    elif p_up >= 0.55:
        direction = "UP"
    elif p_up <= 0.45:
        direction = "DOWN"
    else:
        direction = "NEUTRAL"

    # What pushed the forecast (from the linear part, which is easy to explain)
    lr = final[0]
    z = np.clip(lr[0].transform(x_now)[0], -4, 4)
    contrib = lr[-1].coef_[0] * z
    drivers = []
    for i in np.argsort(-np.abs(contrib))[:4]:
        name, kind = LABELS[FEATURES[i]]
        drivers.append({"name": name, "value": _fmt(kind, float(x_now[0][i])),
                        "pushes": "up" if contrib[i] > 0 else "down"})

    daily = np.log(valid["close"]).diff().tail(60).std()
    sigma = float(daily * math.sqrt(horizon))
    price = float(valid["close"].iloc[-1])
    result = {
        "available": True, "horizon_days": horizon, "p_up": round(p_up, 4), "p_raw": round(p_raw, 4),
        "direction": direction, "calibrated": cal is not None, "backtest": stats, "drivers": drivers,
        "n_train": int(len(X)), "as_of": str(valid["time"].iloc[-1]),
        "expected_move_pct": round(sigma * 100, 2),
        "price_range": {"low": round(price * math.exp(-sigma), 2), "high": round(price * math.exp(sigma), 2)},
    }
    _cache_set(key, result, ttl=6 * 3600)
    return result
