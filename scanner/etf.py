"""ETF 專區：分類、配息整理、輸出網頁用資料。"""
import datetime as dt
import math

from . import analyze, config as C

OVERSEA = ("美國", "美股", "日本", "日經", "中國", "滬深", "上証", "全球", "標普", "S&P", "那斯達克", "NASDAQ",
           "費城", "歐洲", "印度", "越南", "韓國", "香港", "恒生", "道瓊", "MSCI全球", "新興", "東協", "德國",
           "世界", "深証", "深100", "中証", "上證", "A股", "納斯達克", "亞洲")
HIGH_DIV = ("高股息", "高息", "股息", "股利", "優息", "息收", "收益", "月月", "填息")
THEME = ("半導體", "科技", "電子", "5G", "AI", "IC", "網通", "晶片", "晶圓", "創新", "電動車", "未來車", "智能車",
         "雲端", "資安", "機器人", "太空", "衛星", "數位", "數據", "電力", "電池", "儲能", "能源", "元宇宙",
         "基因", "生技", "醫療", "金融", "REITs", "工業", "綠能")
MARKET = ("台灣50", "臺灣50", "台50", "中型100", "TOP50", "旗艦50", "市值", "加權", "台灣領袖", "富櫃50",
          "MSCI台灣", "摩台", "台灣大", "臺灣大", "公司治理", "ESG", "藍籌", "龍頭", "中小", "精彩50", "智慧50", "優選50")
CATS = ["市值型", "高股息", "產業主題", "主動式", "海外", "債券", "槓桿反向", "其他"]


def classify(code, name, info):
    t = (info or {}).get("type", "")
    tags = (info or {}).get("tags", [])
    if code[-1] in "LR" or "槓反" in t or "正2" in name or "反1" in name:
        return "槓桿反向"
    if code[-1] in "BD" or "債" in t or "債" in name or "非投" in name or "投等" in name:
        return "債券"
    if code.endswith("A") or "主動" in name or "主動" in t:
        return "主動式"
    if "國外" in t or any(k in name for k in OVERSEA):
        return "海外"
    if "高股息" in tags or any(k in name for k in HIGH_DIV):
        return "高股息"
    if any(k in name for k in THEME) or any(k in "".join(tags) for k in ("科技", "半導體", "產業")):
        return "產業主題"
    if any(k in name for k in MARKET) or any(k in "".join(tags) for k in ("市值",)):
        return "市值型"
    return "其他"


def dividend_summary(rows, close, today):
    """rows: [[除息日, 發放日, 金額], ...] 由新到舊"""
    if not rows:
        return None
    today_s = today.isoformat()
    paid = [r for r in rows if r[1] is not None and r[2] is not None and r[0] and r[0] <= today_s]
    upcoming = [r for r in rows if r[0] and r[0] > today_s]
    year_ago = (today - dt.timedelta(days=365)).isoformat()
    ttm_rows = [r for r in paid if r[0] > year_ago]
    ttm = round(sum(r[2] for r in ttm_rows), 4)
    n = len(ttm_rows)
    freq = "月配" if n >= 10 else "雙月配" if n >= 5 else "季配" if n >= 3 else "半年配" if n == 2 else "年配" if n == 1 else None
    by_year = {}
    for r in rows:
        if r[2] is not None and r[0]:
            by_year.setdefault(r[0][:4], []).append({"ex": r[0], "pay": r[1], "amt": r[2]})
    years = [{"year": y, "total": round(sum(x["amt"] for x in v), 4), "items": v}
             for y, v in sorted(by_year.items(), reverse=True)]
    nxt = upcoming[-1] if upcoming else None      # 最接近的一次未來除息
    est = None
    if not nxt and len(paid) >= 2:
        gaps = sorted((dt.date.fromisoformat(paid[i][0]) - dt.date.fromisoformat(paid[i + 1][0])).days
                      for i in range(min(len(paid) - 1, 6)))
        guess = dt.date.fromisoformat(paid[0][0]) + dt.timedelta(days=gaps[len(gaps) // 2])
        est = f"{guess.year}-{guess.month:02d}"
    return {
        "last": {"ex": paid[0][0], "pay": paid[0][1], "amt": paid[0][2]} if paid else None,
        "next": {"ex": nxt[0], "pay": nxt[1], "amt": nxt[2]} if nxt else None,
        "next_est_month": est,
        "ttm": ttm, "ttm_count": n, "freq": freq,
        "yield_ttm": round(ttm / close * 100, 2) if close and ttm else None,
        "years": years,
    }


def build(ind, today_df, info_db, div_db, insti_hist, today):
    """回傳 (etf.json 內容, etf_detail.json 內容, 需要畫 K 線的代號)"""
    last = today_df.set_index("code")
    names = last["name"].to_dict()
    markets = last["market"].to_dict()
    cats = {c: classify(c, names.get(c, ""), info_db.get(c)) for c in last.index}

    close = ind["raw_close"].iloc[-1]
    prev = ind["close"].iloc[-2]
    vol5 = ind["vol5"].iloc[-1]
    lst = []
    for c in last.index:
        cl = close.get(c)
        if cl is None or math.isnan(cl):
            continue
        p = prev.get(c)
        chg = (cl / p - 1) * 100 if p and not math.isnan(p) else None
        lst.append({"code": c, "name": names[c], "market": markets[c], "cat": cats[c],
                    "close": analyze._f(cl), "chg": analyze._f(chg),
                    "vol": analyze._f(last.at[c, "vol"], 0), "value": analyze._f(last.at[c, "value"] / 1e8, 2),
                    "vol5": analyze._f(vol5.get(c), 0)})
    lst.sort(key=lambda x: -(x["value"] or 0))

    eligible = {c for c in last.index if cats[c] not in C.ETF_EXCLUDE_NEAR}
    near = analyze.analyze_report(ind, names, markets, {}, insti_hist, [],
                                  min_vol=C.ETF_MIN_AVG_VOL, is_etf=True, codes=eligible)
    for it in near:
        it["cat"] = cats[it["code"]]

    detail = {}
    for x in lst:
        c = x["code"]
        inf = info_db.get(c) or {}
        detail[c] = {
            "info": {k: inf.get(k) for k in ("type", "issuer", "manager", "index", "aum", "holders", "tags", "returns")
                     if inf.get(k) not in (None, "", [], {})},
            "info_date": inf.get("fetched"),
            "div": dividend_summary(div_db.get(c, []), x["close"], today),
        }
    etf_json = {
        "date": today.isoformat(), "cats": CATS,
        "min_vol": C.ETF_MIN_AVG_VOL, "exclude_near": list(C.ETF_EXCLUDE_NEAR),
        "near": near, "list": lst,
        "note": "分類依證交所 e添富 類別、主題與 ETF 名稱自動判斷，可能有少數歸類不精確。非投資建議。",
    }
    return etf_json, detail, [x["code"] for x in lst]
