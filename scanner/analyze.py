"""指標計算與篩選。輸入是全市場日資料面板（index=日期, columns=股票代號）。"""
import math

import numpy as np
import pandas as pd

from . import config as C


# ---------------------------------------------------------------- 指標
def wilder(series_df, n):
    return series_df.ewm(alpha=1 / n, adjust=False).mean()


def rsi_parts(close, n):
    diff = close.diff()
    ag = wilder(diff.clip(lower=0), n)
    al = wilder((-diff).clip(lower=0), n)
    rsi = 100 * ag / (ag + al)
    return rsi, ag, al


def tick(p):
    if p < 10:
        return 0.01
    if p < 50:
        return 0.05
    if p < 100:
        return 0.1
    if p < 500:
        return 0.5
    if p < 1000:
        return 1
    return 5


def limit_up(prev_close):
    raw = prev_close * 1.1
    t = tick(raw)
    return round(math.floor(raw / t + 1e-9) * t, 2)


def build_panel(daily):
    """daily: DataFrame(date, code, name, market, open, high, low, close, vol)"""
    p = {k: daily.pivot(index="date", columns="code", values=k).sort_index()
         for k in ("open", "high", "low", "close", "vol")}
    close = p["close"].ffill()          # 停牌日用前一日收盤補，指標才算得下去
    ind = {"close": close, "raw_close": p["close"], "open": p["open"], "high": p["high"],
           "low": p["low"], "vol": p["vol"].fillna(0)}
    for n in (5, 10, 20, 60):
        ind[f"ma{n}"] = close.rolling(n, min_periods=n).mean()
    v = ind["vol"]
    ind["vol5_prev"] = v.shift(1).rolling(5, min_periods=5).mean()
    ind["vol10_prev"] = v.shift(1).rolling(10, min_periods=10).mean()
    ind["vol5"] = v.rolling(5, min_periods=5).mean()
    ind["high60_prev"] = p["high"].shift(1).rolling(C.HIGH_LOOKBACK, min_periods=C.HIGH_LOOKBACK).max()
    ind["high60"] = p["high"].rolling(C.HIGH_LOOKBACK, min_periods=C.HIGH_LOOKBACK).max()
    ind["ret20"] = close / close.shift(20) - 1
    for n in (C.RSI_FAST, C.RSI_SLOW):
        ind[f"rsi{n}"], ind[f"ag{n}"], ind[f"al{n}"] = rsi_parts(close, n)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    ind["dif"] = ema12 - ema26
    ind["dea"] = ind["dif"].ewm(span=9, adjust=False).mean()
    ind["osc"] = ind["dif"] - ind["dea"]
    ind["n_days"] = p["close"].notna().cumsum()
    return ind


def _f(x, nd=2):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return None
    return round(float(x), nd)


# ---------------------------------------------------------------- 共用判斷
def rsi_cross(ind, code, at):
    """近 N 日內 RSI6 上穿 RSI12，且交叉當下 RSI6 < 50 → '低檔正交叉'；
    其他上穿 → '正交叉'；RSI6 走平向上 → '走平向上'；否則 None"""
    r6 = ind[f"rsi{C.RSI_FAST}"][code].iloc[: at + 1]
    r12 = ind[f"rsi{C.RSI_SLOW}"][code].iloc[: at + 1]
    for k in range(C.RSI_CROSS_LOOKBACK):
        i = len(r6) - 1 - k
        if i < 1:
            break
        if r6.iloc[i - 1] <= r12.iloc[i - 1] and r6.iloc[i] > r12.iloc[i]:
            return "低檔正交叉" if r6.iloc[i] < C.RSI_CROSS_MAX else "正交叉"
    if len(r6) >= 2 and r6.iloc[-1] >= r6.iloc[-2] - 0.5 and r6.iloc[-1] > r12.iloc[-1] - 3:
        return "走平向上"
    return None


def insti_streak(insti_hist, code):
    """外資＋投信合計連續賣超天數（insti_hist 由新到舊）"""
    n = 0
    for day in insti_hist:
        x = day.get(code)
        if x is None:
            break
        if x["foreign"] + x["trust"] < 0:
            n += 1
        else:
            break
    return n


def bad_news(news, code):
    return [n["title"] for n in news
            if n["code"] == code and any(k in n["title"] for k in C.BAD_NEWS_KEYWORDS)
            and not any(x in n["title"] for x in C.BAD_NEWS_EXCLUDE)]


# ---------------------------------------------------------------- 盤中候選池
def make_pool(ind, names, markets, problems, insti_hist, news):
    t = -1
    out = []
    close = ind["close"].iloc[t]
    for code in close.index:
        c = close[code]
        h = ind["high60"][code].iloc[t]
        vol5 = ind["vol5"][code].iloc[t]
        if any(map(lambda x: x is None or np.isnan(x), (c, h, vol5))) or np.isnan(ind["raw_close"][code].iloc[t]):
            continue
        dist = (h - c) / h
        if dist > C.POOL_MAX_DIST or vol5 < C.MIN_AVG_VOL:
            continue
        reasons = []
        ma60 = ind["ma60"][code].iloc[t]
        if not np.isnan(ma60) and c < ma60:
            reasons.append("跌破季線")
        if c >= C.HOT_PRICE and ind["ret20"][code].iloc[t] >= C.HOT_RET20:
            reasons.append("高價飆股")
        if code in problems:
            reasons += problems[code]
        if insti_streak(insti_hist, code) >= C.INSTI_SELL_STREAK:
            reasons.append("法人連續賣超")
        if bad_news(news, code):
            reasons.append("利空公告")
        if reasons:
            continue
        ma20 = ind["ma20"][code].iloc[t]
        out.append({
            "code": code, "name": names.get(code, ""), "market": markets.get(code, ""),
            "close": _f(c), "high60": _f(h), "dist": _f(dist * 100),
            "ma5": _f(ind["ma5"][code].iloc[t]), "ma20": _f(ma20), "ma60": _f(ma60),
            "vol5": _f(vol5, 0), "vol_today": _f(ind["vol"][code].iloc[t], 0),
            "rsi6": _f(ind[f"rsi{C.RSI_FAST}"][code].iloc[t], 1),
            "rsi12": _f(ind[f"rsi{C.RSI_SLOW}"][code].iloc[t], 1),
            # 盤中用：拿即時價接續算 RSI（Wilder 平滑）
            "rsi_seed": {str(n): {"ag": _f(ind[f"ag{n}"][code].iloc[t], 6),
                                  "al": _f(ind[f"al{n}"][code].iloc[t], 6)}
                         for n in (C.RSI_FAST, C.RSI_SLOW)},
            "limit_up": limit_up(c),
            "open_last": _f(ind["open"][code].iloc[t]), "high_last": _f(ind["high"][code].iloc[t]),
            "below_ma20": bool(not np.isnan(ma20) and c < ma20),
        })
    out.sort(key=lambda x: x["dist"])
    return out[: C.POOL_MAX_SIZE]


# ---------------------------------------------------------------- 盤後分析
def analyze_report(ind, names, markets, problems, insti_hist, news, min_vol=None, is_etf=False, codes=None,
                   market_weak=False):
    min_vol = C.MIN_AVG_VOL if min_vol is None else min_vol
    t = len(ind["close"]) - 1
    dates = ind["close"].index
    items = []
    today_insti = insti_hist[0] if insti_hist else {}
    for code in ind["close"].columns:
        if codes is not None and code not in codes:
            continue
        c = ind["raw_close"][code].iloc[t]
        hp = ind["high60_prev"][code].iloc[t]
        if np.isnan(c) or np.isnan(hp) or c < hp * (1 - C.REPORT_MAX_DIST):
            continue
        vol5p = ind["vol5_prev"][code].iloc[t]
        if np.isnan(vol5p) or vol5p < min_vol:
            continue
        o, h, l = (ind[k][code].iloc[t] for k in ("open", "high", "low"))
        v = ind["vol"][code].iloc[t]
        prev = ind["close"][code].iloc[t - 1]
        chg = c / prev - 1
        vol10p = ind["vol10_prev"][code].iloc[t]
        r5 = v / vol5p if vol5p else np.nan
        r10 = v / vol10p if vol10p else np.nan
        rng = h - l
        body = abs(c - o)
        upper = h - max(o, c)

        # 狀態
        if c > hp:
            state = "突破收盤"
        elif h >= hp:
            state = "觸壓回落"
        else:
            state = "即將挑戰"

        # K 線型態
        patterns = []
        if chg >= C.LONG_RED_CHG and c > o and rng > 0 and body >= 0.6 * rng:
            patterns.append("長紅試壓" if state != "突破收盤" else "長紅突破")
        if rng > 0 and upper >= max(body, 0.4 * rng) and h >= hp * 0.98:
            patterns.append("帶上影線測壓")
        hi_p = ind["high"][code].iloc[t - C.PLATFORM_DAYS:t].max()
        lo_p = ind["low"][code].iloc[t - C.PLATFORM_DAYS:t].min()
        if lo_p > 0 and hi_p / lo_p - 1 <= C.PLATFORM_RANGE:
            patterns.append("平台整理")
        lows = ind["low"][code]
        l1, l2, l3 = (lows.iloc[t - 9:t + 1].min(), lows.iloc[t - 19:t - 9].min(), lows.iloc[t - 29:t - 19].min())
        if l1 > l2 > l3:
            patterns.append("底部墊高")

        # 指標
        r6 = ind[f"rsi{C.RSI_FAST}"][code].iloc[t]
        r12 = ind[f"rsi{C.RSI_SLOW}"][code].iloc[t]
        cross = rsi_cross(ind, code, t)
        dif, dea, osc = (ind[k][code].iloc[t] for k in ("dif", "dea", "osc"))
        osc_prev = ind["osc"][code].iloc[t - 1]
        if osc > 0 and osc >= osc_prev:
            macd_state = "紅柱放大"
        elif osc > 0:
            macd_state = "紅柱縮小"
        elif osc >= osc_prev:
            macd_state = "綠柱縮小"
        else:
            macd_state = "綠柱放大"
        if dif > 0 and dea > 0:
            macd_state += "（零軸上）"

        # 背離：價格來到前高附近，但 RSI / DIF 比前高那天弱
        window = ind["high"][code].iloc[t - C.HIGH_LOOKBACK:t]
        hi_day = window.idxmax()
        divergence = []
        if c >= hp * 0.97:
            if r12 < ind[f"rsi{C.RSI_SLOW}"][code].loc[hi_day] - 5:
                divergence.append("RSI頂背離")
            if dif < ind["dif"][code].loc[hi_day]:
                divergence.append("MACD頂背離")

        # 籌碼
        ins = today_insti.get(code)
        foreign = ins["foreign"] if ins else None
        trust = ins["trust"] if ins else None
        streak = insti_streak(insti_hist, code)
        insti3 = None
        if len(insti_hist) >= 3 and all(code in d for d in insti_hist[:3]):
            insti3 = sum(d[code]["foreign"] + d[code]["trust"] for d in insti_hist[:3])

        ma20 = ind["ma20"][code].iloc[t]
        ma60 = ind["ma60"][code].iloc[t]
        news_bad = bad_news(news, code)
        hot = not is_etf and c >= C.HOT_PRICE and ind["ret20"][code].iloc[t] >= C.HOT_RET20
        locked = c >= limit_up(prev) and c == h

        dist = (hp - c) / hp
        insti_today = (foreign + trust) if ins else None
        # 法人標籤看強度：合計太小（例如 +27 張）不標買超，避免誤導
        insti_buy = bool(insti_today is not None and insti_today >= C.INSTI_BUY_MIN
                         and v > 0 and insti_today / v >= C.INSTI_BUY_VOL_RATIO)
        positives, yellow, red = [], [], []
        if r5 >= C.VOL_BREAKOUT_RATIO:
            positives.append(f"增量 {r5:.1f} 倍")
        if insti_buy:
            positives.append("法人買超")
        if r6 < C.RSI_OVERBOUGHT and cross:
            positives.append(f"RSI {cross}")
        if macd_state.startswith("紅柱放大") or macd_state.startswith("綠柱縮小"):
            positives.append(f"MACD {macd_state}")
        if any(p in patterns for p in ("平台整理", "底部墊高", "長紅試壓", "長紅突破")):
            positives.append("型態佳")
        if not np.isnan(ma60) and c > ma20 > ma60:
            positives.append("站上月季線")

        # 紅色警報：真的危險（問題股、利空、縮量突破／試壓、法人連賣、RSI 極高）
        # 黃色留意：要小心但不至於直接排除（背離、長上影、RSI 偏高、單日法人賣超等）
        if r5 < C.VOL_SHRINK_RATIO and state != "即將挑戰":
            red.append("縮量" + ("突破" if state == "突破收盤" else "試壓"))
        yellow += divergence
        if r6 >= C.RSI_SEVERE or r12 >= C.RSI_SEVERE:
            red.append("RSI 過熱")
        elif r6 >= C.RSI_OVERBOUGHT or r12 >= C.RSI_OVERBOUGHT:
            yellow.append("RSI 過熱")
        if state == "觸壓回落" and "帶上影線測壓" in patterns:
            yellow.append("長上影回落")
        if streak >= C.INSTI_SELL_STREAK:
            red.append(f"法人連 {streak} 日賣超")
        elif insti_today is not None and insti_today < 0:
            yellow.append("外資＋投信賣超")
        if not np.isnan(ma20) and c < ma20:
            yellow.append("跌破月線" + ("、季線" if not np.isnan(ma60) and c < ma60 else ""))
        if hot:
            yellow.append("高價飆股")
        if locked:
            yellow.append("漲停鎖死")
        if news_bad:
            red.append("利空公告")
        if code in problems:
            red += problems[code]
        warnings = red + yellow

        if red:
            group = "紅色警報"
        elif (dist <= C.QUALITY_MAX_DIST and len(positives) >= 3
              and r6 < C.RSI_OVERBOUGHT and r12 < C.RSI_OVERBOUGHT
              and r5 >= C.VOL_SHRINK_RATIO and not yellow):
            group = "優質觀察"
        elif yellow:
            group = "黃色留意"
        else:
            group = "待觀察"

        # 評分 0–100：距前高 25＋量能 20＋法人 20＋趨勢型態 20＋RSI 健康 15，再扣警訊
        def clamp(x, lo, hi):
            return max(lo, min(hi, x))
        trend_pos = [p for p in positives if not p.startswith("增量") and p != "法人買超"]
        insti_ref = insti3 if insti3 is not None else insti_today
        rsi_max = max(r6, r12)
        breakdown = {
            "距前高": round(clamp(25 * (1 - dist / C.REPORT_MAX_DIST), 0, 25), 1),
            "量能": round(clamp((r5 or 0) * 10, 0, 20), 1),
            "法人": round(clamp(10 + (insti_ref / v * 10 if insti_ref is not None and v > 0 else 0), 0, 20), 1),
            "趨勢型態": round(min(20, len(trend_pos) * 5), 1),
            "RSI健康": round(15 if rsi_max < 50 else
                             clamp(15 - (rsi_max - 50) * 0.35, 0, 15) if rsi_max < C.RSI_SEVERE else 0, 1),
            "警訊扣分": -min(30, len(red) * 8) - min(12, len(yellow) * 4),
        }
        score = int(round(clamp(sum(breakdown.values()), 0, 100)))

        missing = []
        if group != "優質觀察":
            if dist > C.QUALITY_MAX_DIST:
                missing.append("距前高超過 3%")
            if r5 < C.VOL_SHRINK_RATIO:
                missing.append("量比未達 1")
            if len(positives) < 3:
                missing.append("好訊號不足 3 個")
            if r6 >= C.RSI_OVERBOUGHT or r12 >= C.RSI_OVERBOUGHT:
                missing.append("RSI 過熱")
            if red:
                missing.append("有紅色警報")
            elif yellow:
                missing.append("有黃色留意")
        else:
            missing.append("收盤站上前高" if dist > 0 else "隔日量能確認")

        items.append({
            "code": code, "name": names.get(code, ""), "market": markets.get(code, ""),
            "group": group, "state": state,
            "close": _f(c), "chg": _f(chg * 100), "high60_prev": _f(hp),
            "dist": _f(dist * 100),
            "score": score, "score_breakdown": breakdown, "missing": missing,
            "counter_trend": bool(market_weak and group == "優質觀察"),
            "vol": _f(v, 0), "vol_r5": _f(r5), "vol_r10": _f(r10),
            "patterns": patterns,
            "foreign": foreign, "trust": trust, "insti3": insti3,
            "rsi6": _f(r6, 1), "rsi12": _f(r12, 1), "rsi_cross": cross,
            "macd": {"dif": _f(dif, 3), "dea": _f(dea, 3), "osc": _f(osc, 3), "state": macd_state},
            "divergence": divergence,
            "ma20": _f(ma20), "ma60": _f(ma60),
            "prev_high_date": hi_day.strftime("%Y-%m-%d") if hasattr(hi_day, "strftime") else str(hi_day),
            "positives": positives, "warnings": warnings,
            "red_warnings": red, "yellow_warnings": yellow,
            "news": news_bad[:3],
        })
    order = {"優質觀察": 0, "紅色警報": 1, "黃色留意": 2, "待觀察": 3}
    items.sort(key=lambda x: (order[x["group"]], -x["score"], x["dist"]))
    return items


def bars_for(ind, codes, n=60):
    """網頁 K 線圖用：最近 n 天 [開, 高, 低, 收, 量] ＋ MA20 ＋ 前高"""
    dates = ind["close"].index[-n:]
    out = {"dates": [d.strftime("%m/%d") for d in dates], "stocks": {}}
    for code in sorted(codes):
        rows = []
        for k in ("open", "high", "low", "raw_close", "vol", "ma20"):
            rows.append([_f(x, 0 if k == "vol" else 2) for x in ind[k][code].iloc[-n:]])
        out["stocks"][code] = {"o": rows[0], "h": rows[1], "l": rows[2], "c": rows[3], "v": rows[4],
                               "ma20": rows[5], "high60_prev": _f(ind["high60_prev"][code].iloc[-1])}
    return out


def market_summary(ind, taiex_series):
    t = -1
    close = ind["raw_close"].iloc[t]
    prev = ind["close"].iloc[t - 1]
    chg = (close / prev - 1).dropna()
    s = {"up": int((chg > 0).sum()), "down": int((chg < 0).sum()), "flat": int((chg == 0).sum())}
    if taiex_series is not None and len(taiex_series.dropna()) >= 2:
        tx = taiex_series.dropna()
        s["taiex"] = _f(tx.iloc[-1])
        s["taiex_chg"] = _f((tx.iloc[-1] / tx.iloc[-2] - 1) * 100)
        for n in (5, 20, 60):
            if len(tx) >= n:
                s[f"taiex_ma{n}"] = _f(tx.iloc[-n:].mean())
        above = [n for n in (5, 20, 60) if s.get(f"taiex_ma{n}") and tx.iloc[-1] > s[f"taiex_ma{n}"]]
        if len(above) == 3:
            s["trend"] = "加權站上 5、20、60 日線，多方格局，突破股較容易延續"
        elif 20 in above:
            s["trend"] = "加權在月線之上但短線轉弱，突破股宜看隔日量能確認"
        else:
            s["trend"] = "加權跌破月線，大盤偏弱，突破失敗機率較高，宜保守"
    return s
