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
BOT_TOKEN = (os.getenv("TELEGRAM_TOKEN") or "9129289068:AAGZaRSJkVKZaijXTyOZOok0OCVdZCNjzxk").strip()   # GitHub Secret ho to wahi chalega, nahi to ye purana
CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or "8614440597").strip()
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5").strip()

MIN_PREMIUM = 5.5
MAX_PREMIUM = 20.5
MIN_OI_LOTS = 1500           # NSE OI lots me deta hai
MAX_SCORE = 16               # 14 purane + 2 naye (VWAP, OI-change bias)
MIN_SCORE = 12.0             # 16 me se
EVENT_DATES = [x.strip() for x in os.getenv("EVENT_DATES", "").split(",") if x.strip()]  # "2026-12-10,2026-12-18" — RBI/budget/result jaise bade event din, in din bot trade nahi karega
MAX_VIX = float(os.getenv("MAX_VIX") or "25")      # VIX isse upar ho to signal nahi (market ulta-pulta)
TIME_STOP_MIN = 25           # buy ke itni der baad bhi T1 nahi aur premium chala nahi -> exit alert
TIME_STOP_MIN_GAIN = 0.10    # time-stop tab hi jab premium entry se 10% bhi upar nahi
TRAIL_LOCK = 0.40            # T1 ke baad SL = entry + 40% of peak profit (profit lock)
EOD_EXIT = (15, 0)           # 3:15 PM tak sab open trade band karne ka alert
CAPITAL = float(os.getenv("CAPITAL") or "0")       # total trading capital Rs (0 = lot size nahi dikhega)
RISK_PCT = float(os.getenv("RISK_PCT") or "1")     # ek trade me capital ka max risk %
IV_FILE = "iv_history.json"
IV_MAX_RANK = 0.90           # IV rank isse upar (bahut mehnga option) to signal nahi
IV_MIN_SAMPLES = 50          # itne samples ke baad hi IV rank use hoga
EXPIRY_STOP = (14, 15)       # expiry wale din is time ke baad naya signal nahi (gamma risk)
MIN_T2_GAIN_POINTS = 8.0
MIN_T2_GAIN_PCT = 0.80
MIN_RR = 1.5
MAX_SL_PCT = 0.40
MIN_ROOM_ATR = 1.5
MAX_SIGNALS_PER_DAY = 5      # pehle 3 tha
COOLDOWN_MIN = 9             # pehle 15 tha (3 candle)
MAX_SL_HITS_PER_DAY = 2      # 2 SL lag gaye to aaj aur signal nahi (fake streak se bachav)
STATS = {"sl": 0}
COUNTERS = {"scans": 0, "signals": 0, "no_data": 0, "stale": 0, "no_chain": 0, "iv_skip": 0,
            "no_setup": 0, "strike_fail": 0, "vix_skip": 0, "ai_skip": 0}
LAST = {"spot": None}
HEARTBEAT_MIN = int(os.getenv("HEARTBEAT_MIN") or "60")   # itne minute me Telegram par "bot zinda hai" status
TRADE_START = (9, 30)
TRADE_END = (14, 45)
RISK_FREE = 0.07
MAX_DATA_AGE_MIN = 5         # spot data isse purana ho to signal nahi

TARGET_ATR_MULT = (1.5, 2.5, 4.0)
TARGET_MINUTES = (15, 25, 40)
SL_ATR_MULT = 1.0

SCAN_INTERVAL_SEC = 20
MAX_SESSION_SEC = int(os.getenv("MAX_SESSION_SEC") or "0")   # 0 = market close tak
LOG_FILE = "signals_log.csv"
IST = timezone(timedelta(hours=5, minutes=30))

# --- SMC settings (FVG / BOS / CHoCH / Order Block / Premium-Discount) ---
SMC_LOOKBACK = 120           # 3-min candles (~6 ghante) structure ke liye
SMC_SWING_N = 3              # swing high/low = dono taraf 3 candle
FVG_MIN_ATR = 0.30           # gap kam se kam 0.3 ATR ka ho
FVG_MAX_AGE = 40             # itni candle tak purana gap valid
OB_MIN_DISP_ATR = 1.5        # OB ke baad move kam se kam 1.5 ATR ka ho
OB_MAX_AGE = 60              # itni candle tak purana OB valid
PD_MIN_RANGE_ATR = 2.0       # range kam se kam 2 ATR ki ho tab hi premium/discount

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
        if r.status_code != 200:
            logging.error("Telegram jawab: %s", r.text[:300])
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
                              "oi": float(x.get("openInterest") or 0),
                              "oi_chg": float(x.get("changeinOpenInterest") or 0)}
        self.cache, self.cache_ts = (chain, expiry_dt), time.time()
        return self.cache


def calc_pcr(chain, spot):
    atm = round(spot / 50) * 50
    ce = sum(v["oi"] for v in chain.values() if v["opt"] == "CE" and abs(v["strike"] - atm) <= 500)
    pe = sum(v["oi"] for v in chain.values() if v["opt"] == "PE" and abs(v["strike"] - atm) <= 500)
    return round(pe / ce, 2) if ce > 0 else None


def calc_oi_info(chain, spot):
    """OI change bias (+1 bullish / -1 bearish / 0), Call wall (resistance), Put wall (support), Max pain."""
    info = {"bias": 0, "ce_chg": 0.0, "pe_chg": 0.0, "call_wall": None, "put_wall": None, "max_pain": None}
    try:
        near = [v for v in chain.values() if abs(v["strike"] - spot) <= 500]
        ce_chg = sum(v["oi_chg"] for v in near if v["opt"] == "CE")
        pe_chg = sum(v["oi_chg"] for v in near if v["opt"] == "PE")
        tot = abs(ce_chg) + abs(pe_chg)
        if tot > 0:
            diff = (pe_chg - ce_chg) / tot
            info["bias"] = 1 if diff > 0.15 else (-1 if diff < -0.15 else 0)
        info["ce_chg"], info["pe_chg"] = round(ce_chg), round(pe_chg)
        ce_up = [v for v in near if v["opt"] == "CE" and v["strike"] > spot]
        pe_dn = [v for v in near if v["opt"] == "PE" and v["strike"] < spot]
        if ce_up:
            info["call_wall"] = int(max(ce_up, key=lambda v: v["oi"])["strike"])
        if pe_dn:
            info["put_wall"] = int(max(pe_dn, key=lambda v: v["oi"])["strike"])
        strikes = sorted({v["strike"] for v in chain.values()})
        best, best_k = None, None
        for K in strikes:
            pay = sum(max(0.0, K - v["strike"]) * v["oi"] for v in chain.values() if v["opt"] == "CE") + \
                  sum(max(0.0, v["strike"] - K) * v["oi"] for v in chain.values() if v["opt"] == "PE")
            if best is None or pay < best:
                best, best_k = pay, K
        info["max_pain"] = int(best_k) if best_k is not None else None
    except Exception as e:
        logging.warning("OI info error: %s", e)
    return info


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

    # VWAP (din ke hisaab se reset). Yahoo par index ka volume aksar 0 hota hai, tab time-weighted average use hota hai.
    try:
        tp = (h + l + c) / 3
        v = df["volume"].astype(float)
        day = pd.to_datetime(df["time"]).dt.date
        if (v > 0).mean() > 0.9:
            df["vwap"] = (tp * v).groupby(day).cumsum() / v.groupby(day).cumsum().replace(0, np.nan)
        else:
            df["vwap"] = tp.groupby(day).cumsum() / (tp.groupby(day).cumcount() + 1)
    except Exception:
        df["vwap"] = np.nan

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


# ------------------------- SMC: FVG / BOS / CHoCH / ORDER BLOCK / PREMIUM-DISCOUNT -------------------------
def _swings(h, l, n=SMC_SWING_N):
    """Confirmed swing high/low (dono taraf n candle). Return ([(idx, price)], [(idx, price)])."""
    sh, sl = [], []
    for i in range(n, len(h) - n):
        if h[i] == h[i - n:i + n + 1].max():
            sh.append((i, float(h[i])))
        if l[i] == l[i - n:i + n + 1].min():
            sl.append((i, float(l[i])))
    return sh, sl


def smc_analysis(df, d):
    """
    Closed 3-min candles par SMC check. d = +1 (CE) ya -1 (PE).
    Return: {"tags": [...], "pd_ok": bool, "pd_bad": bool, "zone": str, "pos": float|None}
    tags me: BOS / CHoCH / FVG Retest / Order Block Retest
    """
    out = {"tags": [], "pd_ok": False, "pd_bad": False, "zone": "NA", "pos": None}
    try:
        d_ = df.iloc[-SMC_LOOKBACK:].reset_index(drop=True)
        if len(d_) < 30:
            return out
        o, h, l, c = (d_[k].values.astype(float) for k in ("open", "high", "low", "close"))
        atr = d_["atr"].values.astype(float)
        last = len(d_) - 1
        a = float(atr[last]) if not np.isnan(atr[last]) else 0.0
        if a <= 0:
            return out

        sh, sl = _swings(h, l)

        # ---- BOS / CHoCH (fresh structure break) ----
        if len(sh) >= 2 and len(sl) >= 2:
            if sh[-1][1] > sh[-2][1] and sl[-1][1] > sl[-2][1]:
                trend = 1
            elif sh[-1][1] < sh[-2][1] and sl[-1][1] < sl[-2][1]:
                trend = -1
            else:
                trend = 0
            if d == 1:
                lvl = sh[-1][1]
                if c[last] > lvl and c[last - 1] <= lvl:
                    out["tags"].append("CHoCH Bull" if trend == -1 else "BOS Bull")
            else:
                lvl = sl[-1][1]
                if c[last] < lvl and c[last - 1] >= lvl:
                    out["tags"].append("CHoCH Bear" if trend == 1 else "BOS Bear")

        # ---- FVG retest (sabse nayi unfilled gap me wapas aana) ----
        fvg_found = False
        for k in range(last - 3, max(last - FVG_MAX_AGE, 0), -1):
            if d == 1:
                top, bot = l[k + 2], h[k]            # bullish gap: low[k+2] > high[k]
                if top - bot < FVG_MIN_ATR * a:
                    continue
                if k + 3 <= last and c[k + 3:last].size and c[k + 3:last].min() < bot:
                    continue                          # gap fill/invalid ho chuka
                if l[last] <= top and c[last] > bot and c[last] > o[last]:
                    fvg_found = True
                    break
            else:
                top, bot = l[k], h[k + 2]            # bearish gap: high[k+2] < low[k]
                if top - bot < FVG_MIN_ATR * a:
                    continue
                if k + 3 <= last and c[k + 3:last].size and c[k + 3:last].max() > top:
                    continue
                if h[last] >= bot and c[last] < top and c[last] < o[last]:
                    fvg_found = True
                    break
        if fvg_found:
            out["tags"].append("FVG Retest")

        # ---- Order Block retest (move se pehle ki aakhri opposite candle) ----
        ob_found = False
        for j in range(last - 4, max(last - OB_MAX_AGE, 11), -1):
            aj = float(atr[j]) if not np.isnan(atr[j]) else a
            if d == 1 and c[j] < o[j]:                # bearish candle -> bullish OB
                if c[j + 1:j + 4].max() - l[j] < OB_MIN_DISP_ATR * aj:
                    continue
                if c[j + 1:j + 4].max() <= h[j - 10:j].max():
                    continue                          # structure break nahi hua
                if c[j + 4:last].size and c[j + 4:last].min() < l[j]:
                    continue                          # OB toot gaya
                if l[last] <= h[j] and c[last] > l[j]:
                    ob_found = True
                    break
            elif d == -1 and c[j] > o[j]:             # bullish candle -> bearish OB
                if h[j] - c[j + 1:j + 4].min() < OB_MIN_DISP_ATR * aj:
                    continue
                if c[j + 1:j + 4].min() >= l[j - 10:j].min():
                    continue
                if c[j + 4:last].size and c[j + 4:last].max() > h[j]:
                    continue
                if h[last] >= l[j] and c[last] < h[j]:
                    ob_found = True
                    break
        if ob_found:
            out["tags"].append("Order Block Retest")

        # ---- Premium / Discount (range ka 50% = equilibrium) ----
        hi, lo = float(h.max()), float(l.min())
        if sh and sl:
            hi = max(x[1] for x in sh[-3:])
            lo = min(x[1] for x in sl[-3:])
        if hi - lo >= PD_MIN_RANGE_ATR * a:
            pos = (float(c[last]) - lo) / (hi - lo)
            out["pos"] = round(pos, 2)
            out["zone"] = "Discount" if pos < 0.45 else ("Premium" if pos > 0.55 else "Equilibrium")
            if d == 1:
                out["pd_ok"], out["pd_bad"] = pos <= 0.5, pos > 0.75
            else:
                out["pd_ok"], out["pd_bad"] = pos >= 0.5, pos < 0.25
    except Exception as e:
        logging.warning("SMC error: %s", e)
    return out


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


def evaluate(df3, df15, pcr, levels, spot, oi_info=None):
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
        smc = smc_analysis(df3, d)
        trg = triggers(df3, d) + smc["tags"]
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
        # --- naye SMC points ---
        score += 1.0 if smc["pd_ok"] else (-1.0 if smc["pd_bad"] else 0)      # CE discount me / PE premium me
        score += 1.0 if len(smc["tags"]) >= 2 else 0                          # 2+ SMC confluence
        vw = c["vwap"] if "vwap" in c.index else np.nan
        if not pd.isna(vw):
            score += 1.0 if d * (c["close"] - vw) > 0 else -1.0                # CE: VWAP ke upar / PE: VWAP ke neeche
        if oi_info:
            score += 1.0 if oi_info["bias"] == d else (-1.0 if oi_info["bias"] == -d else 0)   # OI change (writers) ki disha

        if score >= MIN_SCORE and (best is None or score > best["score"]):
            best = {"dir": d, "opt": "CE" if d == 1 else "PE", "score": round(min(score, MAX_SCORE), 1),
                    "triggers": trg + (["BB Squeeze Release"] if squeeze_release else []), "atr": float(c["atr"]), "adx": round(float(c["adx"]), 1),
                    "rsi": round(float(c["rsi"]), 1), "spot": float(spot), "pcr": pcr,
                    "room": None if lvl_price is None else round(room, 1),
                    "next_level": None if lvl_price is None else f"{lvl_name} {round(lvl_price)}",
                    "zone": smc["zone"], "zone_pos": smc["pos"], "smc": smc["tags"],
                    "vwap": None if pd.isna(vw) else round(float(vw), 1),
                    "oi_bias": None if not oi_info else {1: "Bullish", -1: "Bearish", 0: "Neutral"}[oi_info["bias"]],
                    "call_wall": None if not oi_info else oi_info["call_wall"],
                    "put_wall": None if not oi_info else oi_info["put_wall"],
                    "max_pain": None if not oi_info else oi_info["max_pain"]}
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


def option_greeks(S, K, T, iv, opt):
    """Gamma, theta (Rs/ghanta) aur vega (Rs per 1% IV) — finite difference se."""
    p0 = bs_price(S, K, T, iv, opt)
    gamma = bs_price(S + 1, K, T, iv, opt) - 2 * p0 + bs_price(S - 1, K, T, iv, opt)
    theta = bs_price(S, K, max(T - 3600 / (365 * 24 * 3600), 1e-6), iv, opt) - p0
    vega = bs_price(S, K, T, iv + 0.01, opt) - p0
    return {"gamma": round(gamma, 4), "theta_hr": round(abs(theta), 2), "vega": round(vega, 2)}


def lots_for(x):
    """CAPITAL aur RISK_PCT ke hisaab se kitne lot (risk = entry-SL)."""
    if CAPITAL <= 0:
        return None
    risk_lot = max(x["entry"] - x["sl"], 0.5) * LOT_SIZE
    by_risk = int((CAPITAL * RISK_PCT / 100) // risk_lot)
    by_cap = int(CAPITAL // (x["entry"] * LOT_SIZE))
    return max(0, min(by_risk, by_cap))


def update_iv_history(chain, spot, expiry_dt):
    """ATM IV nikalta hai, iv_history.json me jodta hai, IV rank (0-1) lautata hai. (iv%, rank)"""
    try:
        atm = int(round(spot / 50) * 50)
        T = max((expiry_dt - now_ist()).total_seconds(), 60) / (365 * 24 * 3600)
        ivs = []
        for opt in ("CE", "PE"):
            q = chain.get(f"{atm}{opt}")
            if q and q["ltp"] > 0:
                v = implied_vol(q["ltp"], spot, q["strike"], T, opt)
                if v:
                    ivs.append(v)
        if not ivs:
            return None, None
        iv = sum(ivs) / len(ivs)
        hist = []
        if os.path.exists(IV_FILE):
            with open(IV_FILE, encoding="utf-8") as f:
                hist = json.load(f)
        rank = round(sum(1 for x in hist if x < iv) / len(hist), 2) if len(hist) >= IV_MIN_SAMPLES else None
        hist = (hist + [round(iv, 4)])[-3000:]
        with open(IV_FILE, "w", encoding="utf-8") as f:
            json.dump(hist, f)
        return round(iv * 100, 1), rank
    except Exception as e:
        logging.warning("IV history error: %s", e)
        return None, None


def _delta_and_moves(sig, q, iv, T_now):
    """Option delta (Nifty 1 point = option kitne point) aur T1/T2/T3 ke liye Nifty ko kitna chalna hai."""
    S, K, opt, atr, room = sig["spot"], q["strike"], q["opt"], sig["atr"], sig["room"]
    delta = (bs_price(S + 1, K, T_now, iv, opt) - bs_price(S - 1, K, T_now, iv, opt)) / 2
    moves = []
    for mult in TARGET_ATR_MULT:
        mv = mult * atr
        if room is not None:
            mv = min(mv, room * 0.95)
        moves.append(round(mv, 1))
    return round(abs(delta), 2), moves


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
            "token": q["token"], "oi": int(q["oi"]), "strike": int(K),
            "delta": _delta_and_moves(sig, q, iv, T_now)[0], "moves": _delta_and_moves(sig, q, iv, T_now)[1],
            **option_greeks(S, K, T_now, iv, opt)}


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
LOT_SIZE = int(os.getenv("LOT_SIZE") or "65")   # Nifty lot size — apne broker se confirm karein, galat ho to .env me LOT_SIZE daalein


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
    dl, mv = _delta_and_moves(sig, q, iv, T_now)
    return {"entry": entry, "t1": targets[0], "t2": targets[1], "t3": targets[2], "sl": sl,
            "symbol": q["symbol"], "token": q["token"], "oi": int(q["oi"]), "strike": int(K), "delta": dl, "moves": mv,
            **option_greeks(S, K, T_now, iv, opt)}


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
    "You are a strict, experienced NSE Nifty intraday options analyst reviewing an algorithmic BUY-only signal "
    "for a low-premium (Rs 5-20) OTM option. Be skeptical: low premium options often decay to zero.\n"
    "OPTIONS RULEBOOK:\n"
    "1) OTM Rs5-20: delta about 0.1-0.25. It gains only if Nifty moves fast and far in the right direction; "
    "otherwise theta kills it. ATM delta about 0.5, ITM 0.6+ moves almost point-for-point and decays less.\n"
    "2) Theta: decay speeds up in the last 2 hours and on expiry day. If theta_hr is above about 20% of the premium, be skeptical.\n"
    "3) Gamma: big near expiry for ATM/near strikes - fast moves both ways, whipsaws. Vega: expensive IV (high iv_rank) "
    "hurts buyers; IV crush after events can lose money even when direction is right.\n"
    "4) Levels: call_wall is resistance and put_wall is support from OI. If a wall or next_strong_level sits inside the target "
    "path, targets are unrealistic. max_pain tends to pull price on expiry day.\n"
    "5) PCR and oi_bias must not conflict with the side. VWAP should support the side. price_zone: CE is better in Discount, PE in Premium. "
    "smc_tags (BOS/CHoCH/FVG/Order Block) add confidence.\n"
    "6) Plan: T1 book half and move SL to cost, T2 book more and trail, T3 full exit. If T1 does not come within about 25 minutes, exit (time-stop).\n"
    "7) Be extra careful on expiry day after 14:00, high VIX, gap days, and event days. ATM/ITM alternatives are given; "
    "if even they look weak the move itself is weak -> SKIP.\n"
    "Reply with ONLY compact JSON: "
    '{"decision":"TRADE"|"SKIP","confidence":0-10,"reason":"max 25 words"}. '
    "Choose SKIP if momentum is weak, a major level is close, time decay risk is high, OI/PCR conflicts, or risk-reward is not convincing."
)


def ai_review(sig, tr, vix, t, extras=None):
    if not ANTHROPIC_KEY:
        return "NO_AI", None, ""
    payload = {
        "time_ist": t.strftime("%H:%M"), "weekday": t.strftime("%A"), "side": sig["opt"],
        "nifty_spot": round(sig["spot"], 1), "score_of": MAX_SCORE, "score": sig["score"], "triggers": sig["triggers"],
        "smc_tags": sig.get("smc"), "price_zone": sig.get("zone"), "vwap": sig.get("vwap"), "oi_bias": sig.get("oi_bias"),
        "call_wall": sig.get("call_wall"), "put_wall": sig.get("put_wall"), "max_pain": sig.get("max_pain"),
        "iv_rank": sig.get("iv_rank"), "atm_iv_pct": sig.get("iv_atm"), "theta_hr_otm": tr.get("theta_hr"),
        "gamma_otm": tr.get("gamma"), "vega_otm": tr.get("vega"),
        "adx": sig["adx"], "rsi": sig["rsi"], "pcr": sig["pcr"], "india_vix": vix,
        "atr_3min": round(sig["atr"], 1), "next_strong_level": sig["next_level"],
        "room_to_level_pts": sig["room"], "option": tr["symbol"], "entry": tr["entry"],
        "t1": tr["t1"], "t2": tr["t2"], "t3": tr["t3"], "sl": tr["sl"], "rr_t2": tr["rr"],
        "iv_pct": tr["iv"], "oi_lots": tr["oi"], "delta_otm": tr.get("delta"), "nifty_moves_t1_t2_t3": tr.get("moves"),
        "atm_itm": [{"type": x["label"], "entry": x["entry"], "t1": x["t1"], "t2": x["t2"], "t3": x["t3"],
                     "sl": x["sl"], "delta": x.get("delta")} for x in (extras or [])],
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
        f"{icon} <b>NIFTY SNIPER v3 — Score {sig['score']}/{MAX_SCORE}</b>",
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
        f"🧭 Zone: {sig.get('zone', 'NA')} ({sig.get('zone_pos')})",
        f"📊 VWAP {sig.get('vwap')} | OI bias {sig.get('oi_bias')} | Call wall {sig.get('call_wall')} | Put wall {sig.get('put_wall')} | Max pain {sig.get('max_pain')}",
        f"🌡️ IV rank {sig.get('iv_rank')} (ATM IV {sig.get('iv_atm')}%) | Theta OTM Rs {tr.get('theta_hr')}/hr",
        f"🧱 Next level: {sig['next_level']} ({sig['room']} pts door)",
        f"📈 ADX {sig['adx']} | RSI {sig['rsi']} | PCR {sig['pcr']} | VIX {vix} | IV {tr['iv']}% | OI {tr['oi']:,} lots",
    ]
    if extras:
        mv = tr.get("moves") or [0, 0, 0]
        lines += ["", "📋 <b>STRIKE COMPARISON — OTM vs ATM vs ITM</b>",
                  f"📏 Nifty ko chalna hai: T1 +{mv[0]} | T2 +{mv[1]} | T3 +{mv[2]} pts",
                  f"🛡️ Nifty SL level: {round(sig['spot'] - sig['dir'] * SL_ATR_MULT * sig['atr'], 1)} (ye toota to teeno ka SL pakka)",
                  "🔔 Bot teeno (OTM/ATM/ITM) ka SL aur targets track karke alert dega."]
        rows = [("OTM (low premium)", tr)] + [(x["label"], x) for x in extras]
        for lab, x in rows:
            g = lambda v: f"+{round(v - x['entry'], 1)}"
            lines.append(f"🔹 <b>{lab}</b> <code>{x['symbol']}</code>")
            lines.append(f"   Entry Rs {x['entry']} | T1 {g(x['t1'])} | T2 {g(x['t2'])} | T3 {g(x['t3'])} | SL -{round(x['entry'] - x['sl'], 1)}")
            lines.append(f"   Delta {x.get('delta')} (Nifty 1pt = option {x.get('delta')} pt) | 1 lot capital Rs {round(x['entry'] * LOT_SIZE):,} | T2 profit/lot Rs {round((x['t2'] - x['entry']) * LOT_SIZE):,}")
            th = x.get("theta_hr") or 0
            lines.append(f"   Theta -Rs {th}/hr ({round(th / x['entry'] * 100)}% of premium) | Gamma {x.get('gamma')} | Vega {x.get('vega')}/1% IV")
            lt = lots_for(x)
            lines.append(f"   Lots: {lt} (risk {RISK_PCT}% of Rs {CAPITAL:,.0f})" if lt is not None
                         else "   Lots: .env me CAPITAL daalein to lot size bataunga")
        lines.append("ℹ️ OTM: sasta, % return zyada par jaldi zero ho sakta hai. ATM: balanced. ITM: mehnga, delta zyada, time-decay kam, safe.")
    lines += ["", "🚪 <b>EXIT PLAN</b>",
              "T1: aadha book + SL cost par | T2: aur book, SL T1 par | T3: full exit",
              f"T1 ke baad trailing SL khud upar jayega (profit ka {int(TRAIL_LOCK * 100)}% lock)",
              f"⏱️ {TIME_STOP_MIN} min me T1 nahi aur premium chala nahi to nikal jao (time-stop)",
              f"🔔 {EOD_EXIT[0]}:{EOD_EXIT[1]:02d} tak sab band"]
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
    t = now_ist()
    eod = (t.hour * 60 + t.minute) >= EOD_EXIT[0] * 60 + EOD_EXIT[1]
    for a in list(active):
        q = chain.get(a["token"])
        if not q or q["ltp"] <= 0:
            continue
        p, done, lab = round(q["ltp"], 2), False, a.get("label", "OTM")
        a["peak"] = max(a.get("peak", a["entry"]), p)
        if p <= a["sl"]:
            title = "🔒 TRAIL SL HIT (profit lock)" if a["hit"] >= 1 else "🛑 SL HIT"
            send_telegram(f"{title} [{lab}] <code>{a['symbol']}</code> @ Rs {p} (entry {a['entry']})")
            log_row([now_ist().isoformat(), "SL", a["symbol"], a["entry"], "", "", "", a["sl"], "", p])
            if lab == "OTM" and a["hit"] == 0:
                STATS["sl"] += 1
            done = True
        else:
            for i, key in enumerate(["t1", "t2", "t3"], start=1):
                if p >= a[key] and i > a["hit"]:
                    a["hit"] = i
                    tip = {1: "Aadha book karein, SL cost par (trailing SL bot khud track karega).",
                           2: "Aur book karein, trailing SL T1 par.", 3: "Full exit karein."}[i]
                    send_telegram(f"✅ <b>T{i} HIT [{lab}]</b> <code>{a['symbol']}</code> @ Rs {p}\n{tip}")
                    log_row([now_ist().isoformat(), f"T{i}", a["symbol"], a["entry"], "", "", "", a["sl"], "", p])
                    if i == 1:
                        a["sl"] = max(a["sl"], a["entry"])
                    if i == 2:
                        a["sl"] = max(a["sl"], a["t1"])
                    if i == 3:
                        done = True
            if not done and a["hit"] >= 1:
                a["sl"] = max(a["sl"], round(a["entry"] + TRAIL_LOCK * (a["peak"] - a["entry"]), 2))
            if not done and a["hit"] == 0 and time.time() - a.get("t0", time.time()) > TIME_STOP_MIN * 60 \
                    and p < a["entry"] * (1 + TIME_STOP_MIN_GAIN):
                send_telegram(f"⏱️ <b>TIME-STOP [{lab}]</b> <code>{a['symbol']}</code> @ Rs {p} (entry {a['entry']})\n"
                              f"{TIME_STOP_MIN} min me option chala nahi — nikal jao, theta khayega.")
                log_row([now_ist().isoformat(), "TIME_STOP", a["symbol"], a["entry"], "", "", "", a["sl"], "", p])
                done = True
        if not done and eod:
            send_telegram(f"🔔 <b>EOD EXIT [{lab}]</b> <code>{a['symbol']}</code> @ Rs {p} — market band hone se pehle nikal jao.")
            log_row([now_ist().isoformat(), "EOD_EXIT", a["symbol"], a["entry"], "", "", "", a["sl"], "", p])
            done = True
        if done:
            active.remove(a)


# ------------------------- STATS (paper-trade hit-rate) -------------------------
def build_stats(only_today=False):
    """signals_log.csv se OTM/ATM/ITM ka hit-rate. python script.py --stats"""
    if not os.path.exists(LOG_FILE):
        return "signals_log.csv abhi nahi bana."
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    except Exception as e:
        return f"Log padhne me error: {e}"
    today = now_ist().strftime("%Y-%m-%d")
    sigs = {}
    for r in rows:
        d, ev = (r.get("time") or "")[:10], r.get("event") or ""
        if only_today and d != today:
            continue
        if ev.startswith("SIGNAL"):
            sigs[(d, r["symbol"])] = {"kind": ev.split("_", 1)[1] if "_" in ev else "OTM", "t": 0, "sl": False, "ts": False}
    for r in rows:
        k, ev = ((r.get("time") or "")[:10], r.get("symbol")), r.get("event") or ""
        if k in sigs:
            if ev == "SL":
                sigs[k]["sl"] = True
            elif ev == "TIME_STOP":
                sigs[k]["ts"] = True
            elif ev in ("T1", "T2", "T3"):
                sigs[k]["t"] = max(sigs[k]["t"], int(ev[1]))
    lines = ["📒 <b>STATS (" + ("aaj" if only_today else "sab din") + ")</b>"]
    for kind in ("OTM", "ATM", "ITM"):
        g = [v for v in sigs.values() if v["kind"] == kind]
        if not g:
            continue
        n = len(g)
        t1, t2, t3 = (sum(1 for v in g if v["t"] >= i) for i in (1, 2, 3))
        sl = sum(1 for v in g if v["t"] == 0 and v["sl"])
        ts = sum(1 for v in g if v["t"] == 0 and v["ts"] and not v["sl"])
        op = n - t1 - sl - ts
        lines.append(f"{kind}: {n} signal | T1 {t1} ({round(t1 / n * 100)}%) | T2 {t2} | T3 {t3} | SL {sl} | TimeStop {ts} | open/expire {op}")
    if len(lines) == 1:
        lines.append("Abhi koi signal nahi.")
    return "\n".join(lines)


def heartbeat_text():
    c = COUNTERS
    lines = [f"💓 <b>Bot zinda hai</b> — {now_ist().strftime('%H:%M')} IST | Nifty {LAST['spot'] and round(LAST['spot'], 1)}",
             f"Candle checks {c['scans']} | Signals {c['signals']}",
             f"Setup nahi mila {c['no_setup']} | Strike filter fail {c['strike_fail']} | AI skip {c['ai_skip']} | "
             f"IV skip {c['iv_skip']} | VIX skip {c['vix_skip']}",
             f"Spot data issue {c['no_data'] + c['stale']} | NSE chain nahi mila {c['no_chain']}"]
    if c["no_chain"] >= 5 and c["scans"] == 0:
        lines.append("⚠️ NSE option chain baar-baar fail ho raha hai — GitHub server ka IP NSE ne block kiya ho sakta hai.")
    if c["no_data"] + c["stale"] >= 5 and c["scans"] == 0:
        lines.append("⚠️ Nifty spot data nahi aa raha (yfinance) — baad me phir dekhna.")
    if c["scans"] > 0 and c["signals"] == 0:
        lines.append("ℹ️ Bot kaam kar raha hai, bas abhi koi pakka setup nahi bana. Filters jaan-boojhkar strict hain.")
    return "\n".join(lines)


# ------------------------- MAIN LOOP -------------------------
def run_bot():
    if not is_market_hours(now_ist()):
        logging.info("Market band hai (09:15-15:30 Mon-Fri IST).")
        return
    if now_ist().strftime("%Y-%m-%d") in EVENT_DATES:
        send_telegram("📅 Aaj bada event din hai (EVENT_DATES) — bot aaj trade signal nahi dega.")
        return
    if not ANTHROPIC_KEY:
        logging.warning("ANTHROPIC_API_KEY nahi hai — AI review band rahega.")

    send_telegram(f"🤖 Nifty Sniper chalu hua ({now_ist().strftime('%d-%b %H:%M')} IST). Signal aate hi yahin aayega.")
    nse = NSEChain()
    df_day = fetch_daily()
    start = time.time()
    last_hb = time.time()
    last_candle, last_signal_ts, signals_today = None, 0.0, 0
    active = []

    while True:
        t = now_ist()
        if not is_market_hours(t):
            break
        if MAX_SESSION_SEC and (time.time() - start) > MAX_SESSION_SEC:
            break
        if HEARTBEAT_MIN and time.time() - last_hb > HEARTBEAT_MIN * 60:
            send_telegram(heartbeat_text())
            last_hb = time.time()

        try:
            monitor_trades(nse, active)

            raw3, raw15, last_1m = fetch_spot_candles()
            if raw3 is None or len(raw3) < 210 or len(raw15) < 40:
                COUNTERS["no_data"] += 1
                time.sleep(SCAN_INTERVAL_SEC)
                continue
            if (t - last_1m).total_seconds() > MAX_DATA_AGE_MIN * 60:
                COUNTERS["stale"] += 1
                logging.info("Spot data purana hai (%s) — skip", last_1m.strftime("%H:%M"))
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            LAST["spot"] = float(raw3.iloc[-1]["close"])
            closed_time = str(raw3.iloc[-2]["time"])
            if closed_time == last_candle:
                time.sleep(SCAN_INTERVAL_SEC)
                continue
            last_candle = closed_time

            if STATS["sl"] >= MAX_SL_HITS_PER_DAY:
                logging.info("Aaj %s SL lag chuke — aaj aur signal nahi", STATS["sl"])
                continue
            if not in_trade_window(t) or signals_today >= MAX_SIGNALS_PER_DAY \
                    or time.time() - last_signal_ts < COOLDOWN_MIN * 60:
                continue

            df3 = add_indicators(raw3.iloc[:-1].reset_index(drop=True))
            df15 = add_indicators(raw15.iloc[:-1].reset_index(drop=True))
            spot = float(raw3.iloc[-1]["close"])
            levels = build_levels(df_day, df15, spot)

            chain, expiry_dt = nse.get(max_age=10)
            if not chain:
                COUNTERS["no_chain"] += 1
                logging.info("NSE option chain nahi mila — is round skip")
                continue
            pcr = calc_pcr(chain, spot)

            iv_atm, iv_rank = update_iv_history(chain, spot, expiry_dt)
            if iv_rank is not None and iv_rank > IV_MAX_RANK:
                COUNTERS["iv_skip"] += 1
                logging.info("IV rank %.2f > %.2f — option bahut mehnga, skip", iv_rank, IV_MAX_RANK)
                continue
            if expiry_dt.date() == t.date() and (t.hour * 60 + t.minute) >= EXPIRY_STOP[0] * 60 + EXPIRY_STOP[1]:
                logging.info("Expiry din, %02d:%02d ke baad naya signal nahi", *EXPIRY_STOP)
                continue
            oi_info = calc_oi_info(chain, spot)
            if oi_info["call_wall"]:
                levels.append((float(oi_info["call_wall"]), "Call OI Wall", True))
            if oi_info["put_wall"]:
                levels.append((float(oi_info["put_wall"]), "Put OI Wall", True))
            levels.sort(key=lambda x: x[0])

            COUNTERS["scans"] += 1
            sig = evaluate(df3, df15, pcr, levels, spot, oi_info)
            if not sig:
                COUNTERS["no_setup"] += 1
                logging.info("Spot %.1f | koi high-score setup nahi (PCR %s)", spot, pcr)
                continue

            sig["iv_rank"], sig["iv_atm"] = iv_rank, iv_atm
            tr = pick_strike(chain, sig, expiry_dt)
            if not tr:
                COUNTERS["strike_fail"] += 1
                logging.info("Setup mila (%s, %s/%s) par strike filters pass nahi hue", sig["opt"], sig["score"], MAX_SCORE)
                continue

            vix = get_vix()
            if vix is not None and vix > MAX_VIX:
                COUNTERS["vix_skip"] += 1
                logging.info("VIX %s > %s — signal skip", vix, MAX_VIX)
                continue
            extras = pick_extra_strikes(chain, sig, expiry_dt)
            ai = ai_review(sig, tr, vix, t, extras)
            if ai[0] in ("SKIP", "AI_ERROR"):
                COUNTERS["ai_skip"] += 1
                logging.info("AI ne signal roka: %s | %s", ai[0], ai[2])
                log_row([t.isoformat(), f"AI_{ai[0]}", tr["symbol"], tr["entry"], tr["t1"], tr["t2"],
                         tr["t3"], tr["sl"], sig["score"], ai[2]])
                continue

            send_telegram(build_message(sig, tr, expiry_dt, vix, ai, extras))
            log_row([t.isoformat(), "SIGNAL", tr["symbol"], tr["entry"], tr["t1"], tr["t2"],
                     tr["t3"], tr["sl"], sig["score"], ai[2]])
            tr["label"] = "OTM"
            for x in extras or []:
                log_row([t.isoformat(), f"SIGNAL_{x['label']}", x["symbol"], x["entry"], x["t1"], x["t2"],
                         x["t3"], x["sl"], sig["score"], ""])
            for x in [tr] + list(extras or []):
                active.append({**x, "hit": 0, "t0": time.time()})
            last_signal_ts = time.time()
            signals_today += 1
            COUNTERS["signals"] += 1

        except Exception as e:
            logging.error("Loop error: %s", e)
            time.sleep(3)

        time.sleep(SCAN_INTERVAL_SEC)

    logging.info("Session khatam.")
    send_telegram(build_stats(only_today=True))


if __name__ == "__main__":
    import sys
    if "--test" in sys.argv or os.getenv("TEST_TELEGRAM") == "1":
        send_telegram("✅ Test message — Telegram connection sahi hai. Market ke time bot signal yahin bhejega.")
    elif "--stats" in sys.argv:
        print(build_stats())
    elif "--rules" in sys.argv:
        print(AI_SYSTEM)
    else:
        run_bot()
