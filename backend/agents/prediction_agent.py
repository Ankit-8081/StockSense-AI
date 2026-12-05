"""Prediction = a statistical model's call (services/quant_model.py), checked by a backtest.

News sentiment and the written explanation are optional extras from an LLM. They never change the
direction, because only the quant model has been validated against history.
"""
import json
import logging
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from services.quant_model import forecast
from services.stock_data import get_quote

log = logging.getLogger("stocksense.predict")
HORIZON_DAYS = {"intraday": 1, "delivery": 5}

EXPLAIN_PROMPT = """You explain a statistical stock forecast to a retail investor in plain English.
You receive the model's output including its backtest. Write JSON with keys:
- reasoning: 3 short sentences. Say what the model sees, and state its historical accuracy honestly.
  If the backtest verdict is "no_edge" say clearly that the model has not beaten guessing for this stock.
- key_risks: list of 2-3 short risks
Never promise returns. Do not contradict the numbers. Respond ONLY with the JSON object."""


def _template(q: dict, name: str) -> tuple[str, list]:
    b = q["backtest"]
    d = {"UP": "higher", "DOWN": "lower", "NEUTRAL": "no clear direction"}[q["direction"]]
    days = q["horizon_days"]
    if q["direction"] == "NEUTRAL":
        head = f"The model sees no clear direction for {name} over the next {days} trading day{'s' if days > 1 else ''}."
    else:
        head = f"The model leans {d} for {name} over the next {days} trading day{'s' if days > 1 else ''} (about {q['p_up'] * 100:.0f}% chance of closing up)."
    verdict = {
        "some_edge": f"On {b['n_tests']} past tests it was right {b['accuracy'] * 100:.0f}% of the time versus {b['baseline'] * 100:.0f}% for always guessing the common outcome.",
        "weak_edge": f"On past tests it was right {b['accuracy'] * 100:.0f}% of the time, only slightly better than guessing, so treat it as a weak lean.",
        "no_edge": f"On past tests it did not beat simple guessing ({b['accuracy'] * 100:.0f}% vs {b['baseline'] * 100:.0f}%), so this stock is hard to call from price patterns.",
    }[b["verdict"]]
    return f"{head} {verdict}", ["Unexpected news or results can move the price far beyond the expected range", "Past patterns may not repeat"]


_pool = ThreadPoolExecutor(max_workers=4)
EXTRAS_TIMEOUT = 15  # seconds. The forecast never waits longer than this for the LLM extras


def _llm_extras(symbol, market, quote, q, tavily_key, groq_key, google_key):
    """Sentiment and wording from an LLM, capped in time. The forecast is returned even if this fails."""
    fut = _pool.submit(_llm_extras_inner, symbol, market, quote, q, tavily_key, groq_key, google_key)
    try:
        return fut.result(timeout=EXTRAS_TIMEOUT)
    except (FutTimeout, Exception) as e:
        log.info("LLM extras skipped: %s", type(e).__name__)
        return {"sentiment": {"score": None, "label": None, "key_themes": [], "summary": ""}, "news_count": 0,
                "reasoning": None, "key_risks": None}


def _llm_extras_inner(symbol, market, quote, q, tavily_key, groq_key, google_key):
    out = {"sentiment": {"score": None, "label": None, "key_themes": [], "summary": ""}, "news_count": 0,
           "reasoning": None, "key_risks": None}
    if not (groq_key or google_key):
        return out
    try:
        from services.news_service import fetch_stock_news
        from agents.sentiment_agent import analyze_sentiment
        articles = fetch_stock_news(symbol, quote.get("name", symbol), api_key=tavily_key, market=market)
        s = analyze_sentiment(symbol, articles, groq_key=groq_key, google_key=google_key)
        out["news_count"] = len(articles)
        out["sentiment"] = {"score": s.get("sentiment_score"), "label": s.get("sentiment_label"),
                            "key_themes": s.get("key_themes", []), "summary": s.get("summary", "")}
    except Exception as e:  # news or LLM down is fine
        log.info("sentiment skipped: %s", type(e).__name__)
    try:
        from langchain.schema import SystemMessage, HumanMessage
        from services.llm import ask_json
        ctx = {"symbol": symbol, "direction": q["direction"], "p_up": q["p_up"], "horizon_days": q["horizon_days"],
               "backtest": q["backtest"], "drivers": q["drivers"], "expected_move_pct": q["expected_move_pct"],
               "news_sentiment": out["sentiment"].get("label"), "news_summary": out["sentiment"].get("summary")}
        r = ask_json([SystemMessage(content=EXPLAIN_PROMPT), HumanMessage(content=json.dumps(ctx))],
                     groq_key=groq_key, google_key=google_key, temperature=0.2)
        if isinstance(r.get("reasoning"), str):
            out["reasoning"] = r["reasoning"][:1200]
        if isinstance(r.get("key_risks"), list):
            out["key_risks"] = [str(x)[:200] for x in r["key_risks"][:4]]
    except Exception as e:
        log.info("explanation skipped: %s", type(e).__name__)
    return out


def predict(symbol: str, market: str, prediction_type: str = "delivery",
            groq_key: str = None, tavily_key: str = None, google_key: str = None) -> dict:
    horizon = HORIZON_DAYS.get(prediction_type, 5)
    quote = get_quote(symbol, market)
    q = forecast(symbol, market, horizon)
    base = {"symbol": symbol.upper(), "market": market.upper(), "prediction_type": prediction_type,
            "horizon_days": horizon, "current_price": quote.get("price"), "currency": quote.get("currency", "INR")}
    if not q.get("available"):
        return {**base, "available": False, "direction": "NEUTRAL", "confidence": 0.0,
                "reasoning": q.get("reason", "Not enough data to build a forecast."), "key_risks": [],
                "target_range": {}, "combined_score": 0, "sentiment": {"score": None, "label": None, "key_themes": [], "summary": ""},
                "technical": {"score": None, "signals": {}}, "news_count": 0, "quant": None}

    # Groq only (free, fails fast). Gemini retries for minutes when quota runs out, and extras are optional anyway.
    extras = _llm_extras(symbol, market, quote, q, tavily_key, groq_key, None)
    reasoning, risks = _template(q, quote.get("name") or symbol.upper())
    reasoning = extras["reasoning"] or reasoning
    risks = extras["key_risks"] or risks

    technical = {"score": None, "signals": {}}
    try:
        from agents.technical_agent import compute_technical_score
        t = compute_technical_score(symbol, market)
        technical = {"score": t.get("technical_score"), "signals": t.get("signals", {})}
    except Exception:
        pass

    p = q["p_up"]
    prob_dir = p if q["direction"] == "UP" else (1 - p if q["direction"] == "DOWN" else 0.5)
    mv = q["expected_move_pct"]
    return {
        **base, "available": True,
        "current_price": base["current_price"] or q["price_range"]["low"],
        "direction": q["direction"],
        "confidence": round(prob_dir, 2),        # probability the model gives to its call
        "reasoning": reasoning, "key_risks": risks,
        "target_range": {"low": -mv, "high": mv},  # 1-sigma move implied by recent volatility
        "combined_score": round((p - 0.5) * 2, 3),
        "sentiment": extras["sentiment"], "technical": technical, "news_count": extras["news_count"],
        "quant": {k: q[k] for k in ("p_up", "calibrated", "backtest", "drivers", "n_train", "as_of", "expected_move_pct", "price_range")},
    }
