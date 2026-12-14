import { useState, useEffect, useMemo } from "react";
import { ComposedChart, Area, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, ReferenceLine } from "recharts";
import { RefreshCw } from "lucide-react";
import { stocksAPI } from "../services/api";
import { theme } from "../theme";
import { symbolOf, Segmented } from "./ui";

const PERIODS = [
  { value: "1D", label: "1D", period: "1d",  interval: "5m" },
  { value: "1W", label: "1W", period: "5d",  interval: "15m" },
  { value: "1M", label: "1M", period: "1mo", interval: "30m" },
  { value: "3M", label: "3M", period: "3mo", interval: "60m" },
  { value: "6M", label: "6M", period: "6mo", interval: "1d" },
  { value: "1Y", label: "1Y", period: "1y",  interval: "1d" },
];

const TYPES = [{ value: "line", label: "Line" }, { value: "candle", label: "Candles" }];
const loadType = () => { try { return localStorage.getItem("chartType") === "candle" ? "candle" : "line"; } catch { return "line"; } };

// One candle: thin wick from low to high, body from open to close. Recharts gives us the
// low-to-high bar box, so prices map linearly onto it.
function Candle({ x, y, width, height, payload }) {
  const { open, close, high, low } = payload;
  if (open == null || close == null || !(width > 0)) return null;
  const up = close >= open;
  const color = up ? theme.up : theme.down;
  const range = high - low;
  const py = (v) => (range > 0 ? y + ((high - v) / range) * height : y + height / 2);
  const bodyW = Math.max(1, width * 0.7);
  const cx = x + width / 2;
  const top = py(Math.max(open, close));
  const bodyH = Math.max(1, py(Math.min(open, close)) - top);
  return (
    <g>
      <line x1={cx} x2={cx} y1={y} y2={y + height} stroke={color} strokeWidth={1} />
      <rect x={cx - bodyW / 2} y={top} width={bodyW} height={bodyH} fill={color} />
    </g>
  );
}

// The 1D/1W feeds are near-tick data (open = high = low = close), which draws as dots.
// Group rows into real candles, capped so each one stays wide enough to read.
const MAX_CANDLES = 150;
function resample(rows) {
  const g = Math.ceil(rows.length / MAX_CANDLES);
  if (g <= 1) return rows;
  const out = [];
  for (let i = 0; i < rows.length; i += g) {
    const b = rows.slice(i, i + g);
    out.push({
      time: b[0].time, open: b[0].open, close: b[b.length - 1].close,
      high: Math.max(...b.map((r) => r.high)), low: Math.min(...b.map((r) => r.low)),
      volume: b.reduce((n, r) => n + (r.volume || 0), 0),
    });
  }
  return out;
}

const parse = (t) => new Date(String(t).replace(" ", "T"));
const fmtTime = (d) => d.toLocaleTimeString("en-IN", { hour: "numeric", minute: "2-digit", hour12: true });
const fmtDay = (d) => d.toLocaleDateString("en-IN", { weekday: "short", day: "numeric" });
const fmtDate = (d) => d.toLocaleDateString("en-IN", { day: "numeric", month: "short" });
const fmtMonth = (d) => d.toLocaleDateString("en-IN", { month: "short", year: "2-digit" });

function buildTicks(data, key) {
  const real = data.filter((d) => d.close != null);
  if (!real.length) return [];
  if (key === "1W") {
    const seen = new Set();
    return real.filter((d) => { const k = d.time.slice(0, 10); if (seen.has(k)) return false; seen.add(k); return true; })
      .map((d) => d.time);
  }
  const n = 6;
  const step = Math.max(1, Math.floor((real.length - 1) / (n - 1)));
  const ticks = [];
  for (let i = 0; i < real.length; i += step) ticks.push(real[i].time);
  return ticks;
}

function ChartTooltip({ active, payload, label, currency }) {
  if (!active || !payload?.length) return null;
  const d = payload[0].payload;
  if (d.close == null) return null;
  const dt = parse(d.time);
  const stamp = d.time.length > 10 ? `${fmtDate(dt)}, ${fmtTime(dt)}` : dt.toLocaleDateString("en-IN", { weekday: "short", day: "numeric", month: "short", year: "numeric" });
  const s = symbolOf(currency);
  return (
    <div style={{ background: theme.panel, border: `1px solid ${theme.rule}`, borderRadius: 6, padding: "10px 12px", fontSize: 12 }}>
      <div style={{ color: theme.mute }}>{stamp}</div>
      <div style={{ fontWeight: 600, fontSize: 15, margin: "2px 0 4px" }}>{s}{d.close?.toLocaleString()}</div>
      {d.open != null && (
        <div style={{ color: theme.mute }}>Open {s}{d.open.toLocaleString()}</div>
      )}
      <div style={{ color: theme.mute }}>
        High {s}{d.high?.toLocaleString()} · Low {s}{d.low?.toLocaleString()}
      </div>
      <div style={{ color: theme.mute }}>Volume {d.volume?.toLocaleString()}</div>
    </div>
  );
}

// Edge labels are anchored inward so the first and last never get clipped.
function XTick({ x, y, payload, fmt, ticks, last }) {
  const i = ticks.indexOf(payload.value);
  const anchor = i === 0 ? "start" : i === last ? "end" : "middle";
  return (
    <text x={x} y={y + 14} textAnchor={anchor} fontSize={11} fill={theme.mute}>{fmt(payload.value)}</text>
  );
}

export default function PriceChart({ symbol, market, currency = "INR", fetchHistory = stocksAPI.history }) {
  const [selected, setSelected] = useState("1M");
  const [candles, setCandles] = useState([]);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [chartType, setChartType] = useState(loadType);
  const changeType = (v) => { setChartType(v); try { localStorage.setItem("chartType", v); } catch { /* private mode */ } };

  const period = PERIODS.find((p) => p.value === selected);

  const load = async (p = period) => {
    setLoading(true);
    setFailed(false);
    try {
      const res = await fetchHistory(symbol, market, p.period, p.interval);
      setCandles((res.data.candles || []).filter((c) => c.close > 0));
    } catch {
      setCandles([]);
      setFailed(true);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { load(); }, [symbol, market, selected]);

  const isUp = candles.length > 1 && candles[candles.length - 1]?.close >= candles[0]?.close;
  const color = isUp ? theme.up : theme.down;

  const data = useMemo(() => {
    const rows = candles.map((c) => {
      const high = c.high ?? c.close, low = c.low ?? c.close;
      return { ...c, open: c.open ?? c.close, high: Math.max(high, c.close), low: Math.min(low, c.close) };
    });
    return (chartType === "candle" ? resample(rows) : rows).map((c) => ({ ...c, range: [c.low, c.high] }));
  }, [candles, chartType]);
  const ticks = useMemo(() => buildTicks(data, selected), [data, selected]);

  const formatX = (val) => {
    if (!val || String(val).startsWith("gap")) return "";
    const d = parse(val);
    if (selected === "1D") return fmtTime(d);
    if (selected === "1W") return fmtDay(d);
    if (selected === "1Y") return fmtMonth(d);
    return fmtDate(d);
  };

  return (
    <section className="panel" aria-label={`${symbol} price chart`}>
      <div className="panel-head">
        <h2 className="panel-title">Price</h2>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", justifyContent: "flex-end" }}>
          <Segmented value={chartType} onChange={changeType} options={TYPES} label="Chart type" />
          <Segmented value={selected} onChange={setSelected} options={PERIODS} label="Chart period" />
        </div>
      </div>
      <div className="panel-body" style={{ paddingLeft: 4 }}>
        {loading ? (
          <div className="skel" style={{ height: 300, margin: "0 12px" }} aria-label="Loading chart" />
        ) : candles.length === 0 ? (
          <div className="empty" style={{ height: 300, display: "grid", alignContent: "center" }}>
            <h3>{failed ? "Couldn't load the chart" : "No price history for this period"}</h3>
            <p>The price source may be busy or blocking requests. Try again in a minute.</p>
            <div><button className="btn" onClick={() => load()}><RefreshCw size={14} /> Retry</button></div>
          </div>
        ) : (
          <ResponsiveContainer width="100%" height={300}>
            <ComposedChart data={data} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
              <defs>
                <linearGradient id="fillPrice" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor={color} stopOpacity={0.22} />
                  <stop offset="100%" stopColor={color} stopOpacity={0} />
                </linearGradient>
              </defs>
              <CartesianGrid stroke={theme.ruleSoft} vertical={false} />
              <XAxis dataKey="time" tick={<XTick fmt={formatX} last={ticks.length - 1} ticks={ticks} />}
                tickLine={false} axisLine={{ stroke: theme.rule }} ticks={ticks} interval={0} minTickGap={24} />
              <YAxis domain={["auto", "auto"]} orientation="right" width={68} tick={{ fontSize: 11, fill: theme.mute }}
                tickLine={false} axisLine={false}
                tickFormatter={(v) => `${symbolOf(currency)}${v.toLocaleString()}`} />
              <Tooltip isAnimationActive={false} content={<ChartTooltip currency={currency} />} cursor={{ stroke: theme.mute, strokeDasharray: "3 3" }} />
              <ReferenceLine y={candles[0]?.close} stroke={theme.mute} strokeDasharray="4 4" strokeOpacity={0.5} />
              {chartType === "candle"
                ? <Bar dataKey="range" shape={<Candle />} isAnimationActive={false} />
                : <Area type="linear" dataKey="close" stroke={color} strokeWidth={2} fill="url(#fillPrice)"
                    connectNulls={false} dot={false} activeDot={{ r: 4, fill: color, stroke: theme.ink }} />}
            </ComposedChart>
          </ResponsiveContainer>
        )}
      </div>
    </section>
  );
}
