import os
import csv
import json
import time
import math
import logging
from datetime import datetime, timezone, timedelta

import numpy as np
import pandas as pd
import requests
import yfinance as yf

def load_env_file(path="bot_secrets.env"):
    """Script ke saath rakhi bot_secrets.env se KEY=VALUE padhta hai (environment me pehle se ho to wahi chalega)."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    if not os.path.exists(p):
        return
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env_file()

# ------------------------- CONFIG -------------------------
BOT_TOKEN = os.getenv("TELEGRAM_TOKEN", "9129289068:AAGZaRSJkVKZaijXTyOZOok0OCVdZCNjzxk").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "8614440597").strip()
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5").strip()

MIN_PREMIUM = 5.5
MAX_PREMIUM = 20.5
MIN_OI_LOTS = 1500           # NSE OI lots me deta hai
MIN_SCORE = 10.0             # 13 me se
MIN_T2_GAIN_POINTS = 8.0
MIN_T2_GAIN_PCT = 0.80
MIN_RR = 1.5
MAX_SL_PCT = 0.40
MIN_ROOM_ATR = 1.5
MAX_SIGNALS_PER_DAY = 3
COOLDOWN_MIN = 15
TRADE_START = (9, 30)
TRADE_END = (14, 45)
RISK_FREE = 0.07
MAX_DATA_AGE_MIN = 5         # spot data isse purana ho to signal nahi

TARGET_ATR_MULT = (1.5, 2.5, 4.0)
TARGET_MINUTES = (15, 25, 40)
SL_ATR_MULT = 1.0

SCAN_INTERVAL_SEC = 20
MAX_SESSION_SEC = int(os.getenv("MAX_SESSION_SEC", "0"))   # 0 = market close tak
LOG_FILE = "signals_log.csv"
IST = timezone(timedelta(hours=5, minutes=30))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


# ------------------------- HELPERS -------------------------
def now_ist():
    return datetime.now(IST)


def is_market_hours(t):
    if t.weekday() >= 5:
        return False
    m = t.hour * 60 + t.minute
    return (9 * 60 + 15) <= m <= (15 * 60 + 30)


def in_trade_window(t):
    m = t.hour * 60 + t.minute
    return (TRADE_START[0] * 60 + TRADE_START[1]) <= m <= (TRADE_END[0] * 60 + TRADE_END[1])


def send_telegram(msg):
    print(msg)
    if not BOT_TOKEN or not CHAT_ID:
        return
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                          json={"chat_id": CHAT_ID, "text": msg, "parse_mode": "HTML"}, timeout=10)
        logging.info("Telegram status: %s", r.status_code)
    except Exception as e:
        logging.error("Telegram error: %s", e)


def log_row(row):
    new = not os.path.exists(LOG_FILE)
    try:
        with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "event", "symbol", "entry", "t1", "t2", "t3", "sl", "score", "note"])
            w.writerow(row)
    except Exception as e:
        logging.warning("Log write error: %s", e)


# ------------------------- DATA: SPOT (yfinance) -------------------------
def _clean(df):
    df = df.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
    df = df.reset_index().rename(columns={df.index.name or "index": "time"})
    df.columns = ["time", "open", "high", "low", "close", "volume"]
    return df


def fetch_spot_candles():
    """Return (df3, df15, last_1m_time) — 1-min data se resample. Last bar abhi chal rahi hoti hai."""
    try:
        raw = yf.Ticker("^NSEI").history(interval="1m", period="5d", auto_adjust=False)
    except Exception as e:
        logging.warning("yfinance error: %s", e)
        return None, None, None
    if raw is None or raw.empty:
        return None, None, None
    raw = raw.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
    if raw.index.tz is None:
        raw.index = raw.index.tz_localize("UTC")
    raw.index = raw.index.tz_convert("Asia/Kolkata")
    last_time = raw.index[-1].to_pydatetime()

    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    out = []
    for rule in ("3min", "15min"):
        r = raw.resample(rule).agg(agg).dropna()
        r = r.reset_index()
        r.columns = ["time", "open", "high", "low", "close", "volume"]
        out.append(r)
    return out[0], out[1], last_time


def fetch_daily():
    try:
        d = yf.Ticker("^NSEI").history(interval="1d", period="1mo", auto_adjust=False)
        d = d.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna().reset_index()
        d.columns = ["time", "open", "high", "low", "close", "volume"]
        return d
    except Exception as e:
        logging.warning("Daily fetch error: %s", e)
        return None


def get_vix():
    try:
        h = yf.Ticker("^INDIAVIX").history(interval="1d", period="5d")
        return round(float(h["Close"].dropna().iloc[-1]), 2)
    except Exception:
        return None


# ------------------------- DATA: OPTION CHAIN (NSE public) -------------------------
class NSEChain:
    URL = "https://www.nseindia.com/api/option-chain-indices?symbol=NIFTY"
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/option-chain",
    }

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update(self.HEADERS)
        self.cache, self.cache_ts = None, 0.0
        self._warm()

    def _warm(self):
        try:
            self.s.get("https://www.nseindia.com", timeout=15)
        except Exception as e:
            logging.warning("NSE warm-up error: %s", e)

    def get(self, max_age=20):
        """Return (chain_dict, expiry_dt) ya (None, None). chain key = 'STRIKE+CE/PE'."""
        if self.cache and time.time() - self.cache_ts < max_age:
            return self.cache
        for attempt in range(3):
            try:
                r = self.s.get(self.URL, timeout=15)
                if r.status_code in (401, 403):
                    self._warm()
                    time.sleep(1.5)
                    continue
                recs = r.json()["records"]
                break
            except Exception as e:
                logging.warning("NSE chain error (%s): %s", attempt + 1, e)
                self._warm()
                time.sleep(1.5)
        else:
            return None, None

        today = now_ist().date()
        exps = []
        for e in recs.get("expiryDates", []):
            try:
                d = datetime.strptime(e, "%d-%b-%Y").date()
                if d >= today:
                    exps.append((d, e))
            except ValueError:
                pass
        if not exps:
            return None, None
        exp_d, exp_s = min(exps)
        expiry_dt = datetime(exp_d.year, exp_d.month, exp_d.day, 15, 30, tzinfo=IST)

        chain = {}
        for row in recs.get("data", []):
            if row.get("expiryDate") != exp_s:
                continue
            k = int(row["strikePrice"])
            for opt in ("CE", "PE"):
                x = row.get(opt)
                if not x:
                    continue
                key = f"{k}{opt}"
                chain[key] = {"token": key, "strike": float(k), "opt": opt,
                              "symbol": f"NIFTY {exp_d.strftime('%d%b%Y').upper()} {k} {opt}",
                              "ltp": float(x.get("lastPrice") or 0),
                              "oi": float(x.get("openInterest") or 0)}
        self.cache, self.cache_ts = (chain, expiry_dt), time.time()
        return self.cache


def calc_pcr(chain, spot):
    atm = round(spot / 50) * 50
    ce = sum(v["oi"] for v in chain.values() if v["opt"] == "CE" and abs(v["strike"] - atm) <= 500)
    pe = sum(v["oi"] for v in chain.values() if v["opt"] == "PE" and abs(v["strike"] - atm) <= 500)
    return round(pe / ce, 2) if ce > 0 else None


# ------------------------- INDICATORS -------------------------
def rma(s, n):
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def add_indicators(df):
    c, h, l = df["close"], df["high"], df["low"]
    df["ema8"] = c.ewm(span=8, adjust=False).mean()
    df["ema20"] = c.ewm(span=20, adjust=False).mean()
    df["ema50"] = c.ewm(span=50, adjust=False).mean()
    df["ema200"] = c.ewm(span=200, adjust=False).mean()

    # Bollinger Bands (20, 2) + bandwidth (squeeze pehchanne ke liye)
    sma20 = c.rolling(20).mean()
    sd20 = c.rolling(20).std(ddof=0)
    df["bb_up"] = sma20 + 2 * sd20
    df["bb_lo"] = sma20 - 2 * sd20
    df["bb_w"] = (df["bb_up"] - df["bb_lo"]) / sma20

    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    df["hist"] = macd - macd.ewm(span=9, adjust=False).mean()

    d = c.diff()
    rs = rma(d.clip(lower=0), 14) / rma((-d.clip(upper=0)), 14).replace(0, np.nan)
    df["rsi"] = 100 - 100 / (1 + rs)

    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    df["atr"] = rma(tr, 14)

    up, dn = h.diff(), -l.diff()
    pdm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    mdm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    pdi = 100 * rma(pdm, 14) / df["atr"].replace(0, np.nan)
    mdi = 100 * rma(mdm, 14) / df["atr"].replace(0, np.nan)
    df["adx"] = rma(100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan), 14)

    df["res"] = h.rolling(10).max().shift(1)
    df["sup"] = l.rolling(10).min().shift(1)

    atr10 = rma(tr, 10)
    hl2 = (h + l) / 2
    ub, lb = (hl2 + 3 * atr10).values, (hl2 - 3 * atr10).values
    cl = c.values
    fu, fl = ub.copy(), lb.copy()
    st = np.ones(len(df))
    for i in range(1, len(df)):
        fu[i] = ub[i] if (ub[i] < fu[i - 1] or cl[i - 1] > fu[i - 1]) else fu[i - 1]
        fl[i] = lb[i] if (lb[i] > fl[i - 1] or cl[i - 1] < fl[i - 1]) else fl[i - 1]
        if st[i - 1] == 1:
            st[i] = -1 if cl[i] < fl[i] else 1
        else:
            st[i] = 1 if cl[i] > fu[i] else -1
    df["st"] = st
    return df


# ------------------------- SUPPORT / RESISTANCE -------------------------
def build_levels(df_day, df15, spot):
    levels = []
    today = now_ist().strftime("%Y-%m-%d")
    if df_day is not None and len(df_day) >= 2:
        prev = df_day.iloc[-2] if str(df_day.iloc[-1]["time"])[:10] == today else df_day.iloc[-1]
        H, L, C = prev["high"], prev["low"], prev["close"]
        P = (H + L + C) / 3
        levels += [(H, "PDH", True), (L, "PDL", True), (C, "PDC", False), (P, "Pivot", True),
                   (2 * P - L, "R1", True), (2 * P - H, "S1", True),
                   (P + (H - L), "R2", True), (P - (H - L), "S2", True)]
    if df15 is not None and len(df15) > 20:
        d = df15.iloc[-120:].reset_index(drop=True)
        for i in range(3, len(d) - 3):
            w = d.iloc[i - 3:i + 4]
            if d.loc[i, "high"] == w["high"].max():
                levels.append((d.loc[i, "high"], "Swing High", True))
            if d.loc[i, "low"] == w["low"].min():
                levels.append((d.loc[i, "low"], "Swing Low", True))
    base = int(spot // 100) * 100
    for k in range(-4, 6):
        levels.append((float(base + k * 100), "Round", False))
    return sorted(levels, key=lambda x: x[0])


def nearest_level(levels, spot, d):
    pool = [(p, n) for p, n, s in levels if s]
    if d == 1:
        c = [(p, n) for p, n in pool if p > spot + 1]
        return min(c, key=lambda x: x[0]) if c else (None, None)
    c = [(p, n) for p, n in pool if p < spot - 1]
    return max(c, key=lambda x: x[0]) if c else (None, None)


# ------------------------- SIGNAL SCORE -------------------------
def triggers(df, d):
    c, p = df.iloc[-1], df.iloc[-2]
    s = []
    bull, bear = c["close"] > c["open"], c["close"] < c["open"]
    pb, cb = abs(p["close"] - p["open"]), abs(c["close"] - c["open"])
    if d == 1:
        if c["close"] > c["res"] and p["close"] <= p["res"]:
            s.append("10-bar Breakout")
        if c["low"] < c["sup"] and c["close"] > c["sup"] and bull:
            s.append("Liquidity Sweep")
        if p["close"] < p["open"] and bull and c["open"] <= p["close"] and c["close"] >= p["open"] and cb >= 1.1 * pb:
            s.append("Bull Engulfing")
        if c["ema8"] > c["ema20"] and c["close"] > c["ema8"] and p["close"] <= p["ema8"]:
            s.append("EMA8 Push")
    else:
        if c["close"] < c["sup"] and p["close"] >= p["sup"]:
            s.append("10-bar Breakdown")
        if c["high"] > c["res"] and c["close"] < c["res"] and bear:
            s.append("Liquidity Sweep")
        if p["close"] > p["open"] and bear and c["open"] >= p["close"] and c["close"] <= p["open"] and cb >= 1.1 * pb:
            s.append("Bear Engulfing")
        if c["ema8"] < c["ema20"] and c["close"] < c["ema8"] and p["close"] >= p["ema8"]:
            s.append("EMA8 Push")
    return s


def evaluate(df3, df15, pcr, levels, spot):
    c, p, h = df3.iloc[-1], df3.iloc[-2], df15.iloc[-1]
    if any(pd.isna(c[k]) for k in ["ema50", "ema200", "hist", "rsi", "atr", "adx", "res", "sup", "bb_up", "bb_lo", "bb_w"]) or pd.isna(h["ema20"]):
        return None
    rng, body = c["high"] - c["low"], abs(c["close"] - c["open"])
    if rng <= 0 or body / rng < 0.40 or body > 2.0 * c["atr"] or c["adx"] < 18:
        return None
    if abs(c["close"] - c["ema20"]) > 2.5 * c["atr"]:
        return None

    # Bollinger squeeze release: pichle 5 candle me band tang tha aur ab khul raha hai
    w = df3["bb_w"]
    squeeze_release = bool(w.iloc[-6:-1].min() <= w.iloc[-50:].quantile(0.25) and c["bb_w"] > p["bb_w"])

    best = None
    for d in (1, -1):
        if not ((d * (h["ema8"] - h["ema20"]) > 0) and (h["st"] == d)):
            continue
        if (d == 1 and c["close"] <= c["open"]) or (d == -1 and c["close"] >= c["open"]):
            continue
        # 200 EMA bada trend: upar ho to sirf CE, neeche ho to sirf PE
        if (d == 1 and c["close"] <= c["ema200"]) or (d == -1 and c["close"] >= c["ema200"]):
            continue
        # Price Bollinger band ke bahar ho (chase) to skip, jab tak squeeze release na ho
        if ((d == 1 and c["close"] > c["bb_up"]) or (d == -1 and c["close"] < c["bb_lo"])) and not squeeze_release:
            continue
        trg = triggers(df3, d)
        if not trg:
            continue
        lvl_price, lvl_name = nearest_level(levels, spot, d)
        room = abs(lvl_price - spot) if lvl_price is not None else 9999.0
        if room < MIN_ROOM_ATR * c["atr"]:
            continue

        score = 2.0
        score += 1.0 if c["st"] == d else 0
        score += 1.0 if (d * (c["ema8"] - c["ema20"]) > 0 and d * (c["close"] - c["ema50"]) > 0) else 0
        score += 1.0 if (d * c["hist"] > 0 and d * (c["hist"] - p["hist"]) > 0) else 0
        score += 1.0 if ((50 < c["rsi"] < 72) if d == 1 else (28 < c["rsi"] < 50)) else 0
        score += 1.0 if (c["adx"] >= 20 and c["adx"] >= p["adx"]) else 0
        score += 2.0 if len(trg) >= 2 else 1.0
        if pcr is not None:
            aligned = (pcr >= 1.1) if d == 1 else (pcr <= 0.9)
            opposed = (pcr <= 0.8) if d == 1 else (pcr >= 1.2)
            score += 1.0 if aligned else (-1.0 if opposed else 0)
        score += 1.0 if room >= 3 * c["atr"] else 0
        score += 1.0 if squeeze_release else 0

        if score >= MIN_SCORE and (best is None or score > best["score"]):
            best = {"dir": d, "opt": "CE" if d == 1 else "PE", "score": round(min(score, 13), 1),
                    "triggers": trg + (["BB Squeeze Release"] if squeeze_release else []), "atr": float(c["atr"]), "adx": round(float(c["adx"]), 1),
                    "rsi": round(float(c["rsi"]), 1), "spot": float(spot), "pcr": pcr,
                    "room": None if lvl_price is None else round(room, 1),
                    "next_level": None if lvl_price is None else f"{lvl_name} {round(lvl_price)}"}
    return best


# ------------------------- OPTION MODEL -------------------------
def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(S, K, T, sigma, opt):
    if T <= 0 or sigma <= 0:
        return max(0.0, (S - K) if opt == "CE" else (K - S))
    d1 = (math.log(S / K) + (RISK_FREE + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if opt == "CE":
        return S * _ncdf(d1) - K * math.exp(-RISK_FREE * T) * _ncdf(d2)
    return K * math.exp(-RISK_FREE * T) * _ncdf(-d2) - S * _ncdf(-d1)


def implied_vol(price, S, K, T, opt):
    lo, hi = 0.03, 3.0
    if bs_price(S, K, T, hi, opt) < price or bs_price(S, K, T, lo, opt) > price:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs_price(S, K, T, mid, opt) < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def project_trade(q, sig, expiry_dt):
    S, K, d, atr, opt = sig["spot"], q["strike"], sig["dir"], sig["atr"], q["opt"]
    yr = 365 * 24 * 3600
    T_now = max((expiry_dt - now_ist()).total_seconds(), 60) / yr
    iv = implied_vol(q["ltp"], S, K, T_now, opt)
    if iv is None:
        return None
    room = sig["room"]
    targets = []
    for mult, mins in zip(TARGET_ATR_MULT, TARGET_MINUTES):
        move = mult * atr
        if room is not None:
            move = min(move, room * 0.95)
        targets.append(round(bs_price(S + d * move, K, max(T_now - mins * 60 / yr, 1e-6), iv, opt), 2))

    sl_model = bs_price(S - d * SL_ATR_MULT * atr, K, max(T_now - 600 / yr, 1e-6), iv, opt)
    entry = q["ltp"]
    sl = round(max(sl_model, entry * (1 - MAX_SL_PCT), 1.0), 2)
    gain2, risk = targets[1] - entry, max(entry - sl, 0.5)
    if gain2 < MIN_T2_GAIN_POINTS or gain2 / entry < MIN_T2_GAIN_PCT or gain2 / risk < MIN_RR:
        return None
    if not (targets[0] < targets[1] <= targets[2]):
        return None
    return {"entry": entry, "t1": targets[0], "t2": targets[1], "t3": targets[2], "sl": sl,
            "iv": round(iv * 100, 1), "rr": round(gain2 / risk, 2), "symbol": q["symbol"],
            "token": q["token"], "oi": int(q["oi"]), "strike": int(K)}


def pick_strike(chain, sig, expiry_dt):
    cands = []
    for q in chain.values():
        if q["opt"] != sig["opt"]:
            continue
        if not (MIN_PREMIUM <= q["ltp"] <= MAX_PREMIUM) or q["oi"] < MIN_OI_LOTS:
            continue
        if (sig["opt"] == "CE" and q["strike"] <= sig["spot"]) or (sig["opt"] == "PE" and q["strike"] >= sig["spot"]):
            continue
        tr = project_trade(q, sig, expiry_dt)
        if tr:
            cands.append(tr)
    if not cands:
        return None
    cands.sort(key=lambda x: (x["t2"] - x["entry"]) / x["entry"], reverse=True)
    return cands[0]


# ------------------------- ATM / ITM EXTRA STRIKES -------------------------
ITM_STEP_POINTS = 100        # ITM = ATM se itne points andar (Nifty strike gap 50)


def project_simple(q, sig, expiry_dt):
    """Low-premium filters ke bina wahi model: entry -> T1/T2/T3/SL (ATM/ITM dikhane ke liye)."""
    S, K, d, atr, opt = sig["spot"], q["strike"], sig["dir"], sig["atr"], q["opt"]
    yr = 365 * 24 * 3600
    T_now = max((expiry_dt - now_ist()).total_seconds(), 60) / yr
    iv = implied_vol(q["ltp"], S, K, T_now, opt)
    if iv is None:
        return None
    room = sig["room"]
    targets = []
    for mult, mins in zip(TARGET_ATR_MULT, TARGET_MINUTES):
        move = mult * atr
        if room is not None:
            move = min(move, room * 0.95)
        targets.append(round(bs_price(S + d * move, K, max(T_now - mins * 60 / yr, 1e-6), iv, opt), 2))
    sl_model = bs_price(S - d * SL_ATR_MULT * atr, K, max(T_now - 600 / yr, 1e-6), iv, opt)
    entry = q["ltp"]
    sl = round(max(sl_model, entry * (1 - MAX_SL_PCT), 1.0), 2)
    return {"entry": entry, "t1": targets[0], "t2": targets[1], "t3": targets[2], "sl": sl,
            "symbol": q["symbol"], "oi": int(q["oi"]), "strike": int(K)}


def pick_extra_strikes(chain, sig, expiry_dt):
    """ATM aur ITM strike (same direction) ke liye entry/targets/SL. Error ho to khali list."""
    try:
        atm = int(round(sig["spot"] / 50) * 50)
        itm = atm - ITM_STEP_POINTS if sig["opt"] == "CE" else atm + ITM_STEP_POINTS
        out = []
        for label, strike in (("ATM", atm), ("ITM", itm)):
            q = chain.get(f"{strike}{sig['opt']}")
            if not q or q["ltp"] <= 0:
                continue
            tr = project_simple(q, sig, expiry_dt)
            if tr:
                tr["label"] = label
                out.append(tr)
        return out
    except Exception as e:
        logging.warning("Extra strikes error: %s", e)
        return []


# ------------------------- AI REVIEW (Claude) -------------------------
AI_SYSTEM = (
    "You are a strict, experienced NSE Nifty intraday options analyst reviewing an algorithmic "
    "BUY-only signal for a low-premium (Rs 5-20) option. Be skeptical: low premium options "
    "often decay to zero. Reply with ONLY compact JSON: "
    '{"decision":"TRADE"|"SKIP","confidence":0-10,"reason":"max 25 words"}. '
    "Choose SKIP if momentum is weak, a major level is close, expiry/time decay risk is high, "
    "OI/PCR conflicts, or the risk-reward is not convincing."
)


def ai_review(sig, tr, vix, t):
    if not ANTHROPIC_KEY:
        return "NO_AI", None, ""
    payload = {
        "time_ist": t.strftime("%H:%M"), "weekday": t.strftime("%A"), "side": sig["opt"],
        "nifty_spot": round(sig["spot"], 1), "score_of_13": sig["score"], "triggers": sig["triggers"],
        "adx": sig["adx"], "rsi": sig["rsi"], "pcr": sig["pcr"], "india_vix": vix,
        "atr_3min": round(sig["atr"], 1), "next_strong_level": sig["next_level"],
        "room_to_level_pts": sig["room"], "option": tr["symbol"], "entry": tr["entry"],
        "t1": tr["t1"], "t2": tr["t2"], "t3": tr["t3"], "sl": tr["sl"], "rr_t2": tr["rr"],
        "iv_pct": tr["iv"], "oi_lots": tr["oi"],
    }
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": ANTHROPIC_MODEL, "max_tokens": 300, "system": AI_SYSTEM,
                  "messages": [{"role": "user", "content": json.dumps(payload)}]},
            timeout=30)
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json().get("content", []))
        out = json.loads(text.replace("```json", "").replace("```", "").strip())
        return str(out.get("decision", "SKIP")).upper(), out.get("confidence"), str(out.get("reason", ""))[:200]
    except Exception as e:
        logging.error("AI review error: %s", e)
        return "AI_ERROR", None, ""


# ------------------------- MESSAGE + TRACKER -------------------------
def build_message(sig, tr, expiry_dt, vix, ai, extras=None):
    icon = "🟢" if sig["opt"] == "CE" else "🔴"
    side = "BUY CALL (CE)" if sig["opt"] == "CE" else "BUY PUT (PE)"
    e = tr["entry"]
    f = lambda x: f"Rs {x} (+{round(x - e, 1)} pts, +{round((x - e) / e * 100)}%)"
    lines = [
        f"{icon} <b>NIFTY SNIPER v3 — Score {sig['score']}/13</b>",
        f"📊 <b>{side}</b> | Spot {round(sig['spot'], 1)}",
        f"📌 <code>{tr['symbol']}</code>",
        "",
        f"💰 <b>Entry: Rs {e}</b> (limit order)",
        f"🎯 T1: {f(tr['t1'])}",
        f"🎯 T2: {f(tr['t2'])}",
        f"🎯 T3: {f(tr['t3'])}",
        f"🛡️ SL: Rs {tr['sl']} (-{round(e - tr['sl'], 1)} pts) | RR {tr['rr']}",
        "",
        f"📐 Setup: {' + '.join(sig['triggers'])}",
        f"🧱 Next level: {sig['next_level']} ({sig['room']} pts door)",
        f"📈 ADX {sig['adx']} | RSI {sig['rsi']} | PCR {sig['pcr']} | VIX {vix} | IV {tr['iv']}% | OI {tr['oi']:,} lots",
    ]
    if extras:
        lines += ["", "📋 <b>Dusre options (OTM upar hai, ye ATM/ITM):</b>"]
        for x in extras:
            lines.append(f"🔹 <b>{x['label']}</b> <code>{x['symbol']}</code>")
            lines.append(f"   Entry Rs {x['entry']} | T1 {x['t1']} | T2 {x['t2']} | T3 {x['t3']} | SL {x['sl']}")
        lines.append("ℹ️ ATM/ITM mehnge hote hain, lot ki value zyada lagti hai.")
    if ai[0] == "TRADE":
        lines.append(f"🧠 AI: TRADE ({ai[1]}/10) — {ai[2]}")
    lines += [f"⏰ {now_ist().strftime('%d-%b %I:%M:%S %p IST')} | Expiry {expiry_dt.strftime('%d-%b')}",
              "", "⚠️ Data free source se hai (thoda delay ho sakta hai). Targets model-estimate hain, guarantee nahi."]
    return "\n".join(lines)


def monitor_trades(nse, active):
    if not active:
        return
    res = nse.get(max_age=15)
    if not res or not res[0]:
        return
    chain = res[0]
    for a in list(active):
        q = chain.get(a["token"])
        if not q or q["ltp"] <= 0:
            continue
        p, done = q["ltp"], False
        if p <= a["sl"]:
            send_telegram(f"🛑 <b>SL HIT</b> <code>{a['symbol']}</code> @ Rs {p} (entry {a['entry']})")
            log_row([now_ist().isoformat(), "SL", a["symbol"], a["entry"], "", "", "", a["sl"], "", p])
            done = True
        else:
            for i, key in enumerate(["t1", "t2", "t3"], start=1):
                if p >= a[key] and i > a["hit"]:
                    a["hit"] = i
                    tip = {1: "Aadha book karein, SL cost par lagayein.",
                           2: "Aur book karein, trailing SL T1 par.", 3: "Full exit karein."}[i]
                    send_telegram(f"✅ <b>T{i} HIT</b> <code>{a['symbol']}</code> @ Rs {p}\n{tip}")
                    log_row([now_ist().isoformat(), f"T{i}", a["symbol"], a["entry"], "", "", "", a["sl"], "", p])
                    if i == 1:
                        a["sl"] = max(a["sl"], a["entry"])
                    if i == 2:
                        a["sl"] = max(a["sl"], a["t1"])
                    if i == 3:
                        done = True
        if done:
            active.remove(a)


# ------------------------- MAIN LOOP -------------------------
def run_bot():
    if not is_market_hours(now_ist()):
        logging.info("Market band hai (09:15-15:30 Mon-Fri IST).")
        return
    if not ANTHROPIC_KEY:
        logging.warning("ANTHROPIC_API_KEY nahi hai — AI review band rahega.")

    nse = NSEChain()
    df_day = fetch_daily()
    start = time.time()
    last_candle, last_signal_ts, signals_today = None, 0.0, 0
    active = []

    while True:
        t = now_ist()
        if not is_market_hours(t):
            break
        if MAX_SESSION_SEC and (time.time() - start) > MAX_SESSION_SEC:
            break

        try:
            monitor_trades(nse, active)

            raw3, raw15, last_1m = fetch_spot_candles()
            if raw3 is None or len(raw3) < 210 or len(raw15) < 40:
                time.sleep(SCAN_INTERVAL_SEC)
                continue
            if (t - last_1m).total_seconds() > MAX_DATA_AGE_MIN * 60:
                logging.info("Spot data purana hai (%s) — skip", last_1m.strftime("%H:%M"))
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            closed_time = str(raw3.iloc[-2]["time"])
            if closed_time == last_candle:
                time.sleep(SCAN_INTERVAL_SEC)
                continue
            last_candle = closed_time

            if not in_trade_window(t) or signals_today >= MAX_SIGNALS_PER_DAY \
                    or time.time() - last_signal_ts < COOLDOWN_MIN * 60:
                continue

            df3 = add_indicators(raw3.iloc[:-1].reset_index(drop=True))
            df15 = add_indicators(raw15.iloc[:-1].reset_index(drop=True))
            spot = float(raw3.iloc[-1]["close"])
            levels = build_levels(df_day, df15, spot)

            chain, expiry_dt = nse.get(max_age=10)
            if not chain:
                logging.info("NSE option chain nahi mila — is round skip")
                continue
            pcr = calc_pcr(chain, spot)

            sig = evaluate(df3, df15, pcr, levels, spot)
            if not sig:
                logging.info("Spot %.1f | koi high-score setup nahi (PCR %s)", spot, pcr)
                continue

            tr = pick_strike(chain, sig, expiry_dt)
            if not tr:
                logging.info("Setup mila (%s, %s/13) par strike filters pass nahi hue", sig["opt"], sig["score"])
                continue

            vix = get_vix()
            ai = ai_review(sig, tr, vix, t)
            if ai[0] in ("SKIP", "AI_ERROR"):
                logging.info("AI ne signal roka: %s | %s", ai[0], ai[2])
                log_row([t.isoformat(), f"AI_{ai[0]}", tr["symbol"], tr["entry"], tr["t1"], tr["t2"],
                         tr["t3"], tr["sl"], sig["score"], ai[2]])
                continue

            extras = pick_extra_strikes(chain, sig, expiry_dt)
            send_telegram(build_message(sig, tr, expiry_dt, vix, ai, extras))
            log_row([t.isoformat(), "SIGNAL", tr["symbol"], tr["entry"], tr["t1"], tr["t2"],
                     tr["t3"], tr["sl"], sig["score"], ai[2]])
            active.append({**tr, "hit": 0})
            last_signal_ts = time.time()
            signals_today += 1

        except Exception as e:
            logging.error("Loop error: %s", e)
            time.sleep(3)

        time.sleep(SCAN_INTERVAL_SEC)

    logging.info("Session khatam.")


if __name__ == "__main__":
    run_bot()
