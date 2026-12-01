"""抓證交所 / 櫃買資料。全部「按日期抓全市場」，不逐檔抓，避免被擋。"""
import math
import re
import time
import logging

import requests

log = logging.getLogger("fetch")

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9",
})

# 每個網站兩次請求之間至少間隔幾秒（證交所約 5 秒 3 次就會擋）
MIN_GAP = {"twse": 3.5, "tpex": 2.5, "openapi": 1.0}
_last_call = {}

STOCK_CODE = re.compile(r"^[1-9]\d{3}$")   # 只要 4 碼普通股，排除 ETF、權證、特別股


def get_json(url, host, params=None, tries=3, referer=None):
    for attempt in range(tries):
        wait = _last_call.get(host, 0) + MIN_GAP.get(host, 1.0) - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            headers = {"Referer": referer} if referer else None
            r = SESSION.get(url, params=params, timeout=30, headers=headers)
            _last_call[host] = time.time()
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError:
                    log.warning("非 JSON 回應 %s（可能被擋）: %s", url, r.text[:120])
            else:
                log.warning("HTTP %s %s", r.status_code, url)
        except requests.RequestException as e:
            _last_call[host] = time.time()
            log.warning("連線失敗 %s: %s", url, e)
        time.sleep(5 * (attempt + 1))
    return None


def num(s):
    """'1,234.5' / '<p>+</p>' / '--' → float 或 nan"""
    if s is None:
        return math.nan
    if isinstance(s, (int, float)):
        return float(s)
    s = re.sub(r"<[^>]+>", "", str(s)).replace(",", "").strip()
    if s in ("", "-", "--", "---", "----", "X", "N/A"):
        return math.nan
    try:
        return float(s)
    except ValueError:
        return math.nan


def _clean(name):
    return re.sub(r"\s+", "", str(name))


def _field_index(fields, *keywords, exclude=()):
    """找第一個同時包含所有 keywords、且不含 exclude 的欄位位置"""
    for i, f in enumerate(fields):
        f = _clean(f)
        if all(k in f for k in keywords) and not any(x in f for x in exclude):
            return i
    return None


def roc(d):
    return f"{d.year - 1911}/{d.month:02d}/{d.day:02d}"


# ---------------------------------------------------------------- 上市行情
def twse_daily(d):
    """回傳 (rows, taiex)；休市（證交所明確回覆沒資料）回傳 False；連線失敗回傳 None"""
    js = get_json("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX", "twse",
                  params={"date": d.strftime("%Y%m%d"), "type": "ALLBUT0999", "response": "json"})
    if not js:
        return None
    if js.get("stat") != "OK":
        return False
    if js.get("date") and js["date"] != d.strftime("%Y%m%d"):
        return False
    tables = js.get("tables") or []
    qt = next((t for t in tables
               if "證券代號" in (t.get("fields") or []) and "收盤價" in t["fields"] and t.get("data")), None)
    if qt is None:
        return None
    f = qt["fields"]
    ix = {k: f.index(k) for k in ("證券代號", "證券名稱", "成交股數", "成交金額",
                                   "開盤價", "最高價", "最低價", "收盤價")}
    rows = []
    for r in qt["data"]:
        code = str(r[ix["證券代號"]]).strip()
        if not STOCK_CODE.match(code):
            continue
        rows.append({
            "code": code, "name": str(r[ix["證券名稱"]]).strip(), "market": "上市",
            "open": num(r[ix["開盤價"]]), "high": num(r[ix["最高價"]]),
            "low": num(r[ix["最低價"]]), "close": num(r[ix["收盤價"]]),
            "vol": num(r[ix["成交股數"]]) / 1000, "value": num(r[ix["成交金額"]]),
        })
    taiex = None
    for t in tables:
        if "收盤指數" in (t.get("fields") or []):
            for r in t.get("data") or []:
                if _clean(r[0]) == "發行量加權股價指數":
                    taiex = num(r[1])
    return rows, taiex


# ---------------------------------------------------------------- 上櫃行情
def tpex_daily(d):
    """新版網站優先，失敗再用舊版網址。回傳 rows 或 None"""
    js = get_json("https://www.tpex.org.tw/www/zh-tw/afterTrading/otc", "tpex",
                  params={"date": d.strftime("%Y/%m/%d"), "type": "EW", "response": "json"},
                  referer="https://www.tpex.org.tw/zh-tw/mainboard/trading/info/pricing.html")
    rows = _parse_tpex_new(js, d) if js else None
    if rows:
        return rows
    js = get_json("https://www.tpex.org.tw/web/stock/aftertrading/daily_close_quotes/stk_quote_result.php",
                  "tpex", params={"l": "zh-tw", "d": roc(d), "o": "json"})
    return _parse_tpex_old(js, d) if js else None


def _parse_tpex_new(js, d):
    for t in js.get("tables") or []:
        f = t.get("fields") or []
        data = t.get("data") or []
        if not data:
            continue
        i_code = _field_index(f, "代號")
        i_close = _field_index(f, "收盤")
        if i_code is None or i_close is None:
            continue
        tdate = str(t.get("date") or js.get("date") or "").replace("/", "")
        if tdate and tdate not in (d.strftime("%Y%m%d"), roc(d).replace("/", "")):
            log.warning("櫃買回傳日期 %s 與要求 %s 不符", tdate, d)
            return None
        ix = {"name": _field_index(f, "名稱"), "open": _field_index(f, "開盤"),
              "high": _field_index(f, "最高"), "low": _field_index(f, "最低"),
              "vol": _field_index(f, "成交股數"), "value": _field_index(f, "成交金額")}
        if None in ix.values():
            continue
        return _tpex_rows(data, i_code, i_close, ix)
    return None


def _parse_tpex_old(js, d):
    data = js.get("aaData") if isinstance(js, dict) else None
    if not data:
        return None
    rdate = str(js.get("reportDate", "")).strip()
    if rdate and rdate != roc(d):
        return None
    ix = {"name": 1, "open": 4, "high": 5, "low": 6, "vol": 8, "value": 9}
    return _tpex_rows(data, 0, 2, ix)


def _tpex_rows(data, i_code, i_close, ix):
    rows = []
    for r in data:
        code = str(r[i_code]).strip()
        if not STOCK_CODE.match(code):
            continue
        rows.append({
            "code": code, "name": str(r[ix["name"]]).strip(), "market": "上櫃",
            "open": num(r[ix["open"]]), "high": num(r[ix["high"]]), "low": num(r[ix["low"]]),
            "close": num(r[i_close]), "vol": num(r[ix["vol"]]) / 1000, "value": num(r[ix["value"]]),
        })
    return rows or None


# ---------------------------------------------------------------- 三大法人（單位：張）
def twse_insti(d):
    js = get_json("https://www.twse.com.tw/rwd/zh/fund/T86", "twse",
                  params={"date": d.strftime("%Y%m%d"), "selectType": "ALLBUT0999", "response": "json"})
    if not js or js.get("stat") != "OK" or not js.get("data"):
        return None
    f = js["fields"]
    i_code = f.index("證券代號")
    i_for = _field_index(f, "外陸資買賣超", "不含")
    i_trust = _field_index(f, "投信買賣超")
    i_dealer = _field_index(f, "自營商買賣超股數", exclude=("外資", "自行", "避險"))
    return _insti_rows(js["data"], i_code, i_for, i_trust, i_dealer)


def tpex_insti(d):
    js = get_json("https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade", "tpex",
                  params={"type": "Daily", "sect": "EW", "date": d.strftime("%Y/%m/%d"), "response": "json"},
                  referer="https://www.tpex.org.tw/zh-tw/mainboard/trading/major-institutional/detail/day.html")
    if js:
        for t in js.get("tables") or []:
            f = t.get("fields") or []
            if not t.get("data"):
                continue
            i_code = _field_index(f, "代號")
            i_for = _field_index(f, "外資", "不含", "買賣超")
            if i_for is None:
                i_for = _field_index(f, "外資", "買賣超", exclude=("自營", "合計"))
            i_trust = _field_index(f, "投信", "買賣超")
            i_dealer = _field_index(f, "自營商", "買賣超", exclude=("外資", "自行", "避險"))
            if None not in (i_code, i_for, i_trust):
                return _insti_rows(t["data"], i_code, i_for, i_trust, i_dealer)
            # 櫃買欄位名稱只寫「買賣超股數」，看不出是誰 → 依固定位置：
            # 4 外資(不含自營商)、7 外資自營商、10 外資合計、13 投信、16/19 自營(自行/避險)、22 自營合計、23 三大合計
            if i_code == 0 and len(f) >= 24 and "合計" in _clean(f[-1]):
                return _insti_rows(t["data"], 0, 4, 13, 22)
    js = get_json("https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php",
                  "tpex", params={"l": "zh-tw", "se": "EW", "t": "D", "d": roc(d), "o": "json"})
    if js and js.get("aaData"):
        return _insti_rows(js["aaData"], 0, 4, 13, 22)
    return None


def _insti_rows(data, i_code, i_for, i_trust, i_dealer):
    out = {}
    for r in data:
        code = str(r[i_code]).strip()
        if not STOCK_CODE.match(code):
            continue
        out[code] = {
            "foreign": round(num(r[i_for]) / 1000),
            "trust": round(num(r[i_trust]) / 1000) if i_trust is not None else 0,
            "dealer": round(num(r[i_dealer]) / 1000) if i_dealer is not None and i_dealer < len(r) else 0,
        }
    return out or None


# ---------------------------------------------------------------- 問題股、重大訊息（只有當天）
CODE_KEYS = ("Code", "SecuritiesCompanyCode", "證券代號", "公司代號", "股票代號", "代號")


def _codes_from_list(js):
    codes = set()
    if not isinstance(js, list):
        return codes
    for item in js:
        if not isinstance(item, dict):
            continue
        for k in CODE_KEYS:
            if k in item and STOCK_CODE.match(str(item[k]).strip()):
                codes.add(str(item[k]).strip())
                break
    return codes


def problem_stocks():
    """注意股、處置股、變更交易（全額交割）、暫停交易。抓不到的來源略過並記錄。"""
    sources = {
        "注意股": ["https://openapi.twse.com.tw/v1/announcement/notice",
                 "https://www.tpex.org.tw/openapi/v1/tpex_trading_warning_information"],
        "處置股": ["https://openapi.twse.com.tw/v1/announcement/punish",
                 "https://www.tpex.org.tw/openapi/v1/tpex_disposal_information"],
        "全額交割": ["https://openapi.twse.com.tw/v1/exchangeReport/TWT85U"],
        "暫停交易": ["https://openapi.twse.com.tw/v1/exchangeReport/TWTAWU"],
    }
    result, failed = {}, []
    for label, urls in sources.items():
        for url in urls:
            js = get_json(url, "openapi", tries=2)
            if js is None:
                failed.append(url)
                continue
            for c in _codes_from_list(js):
                result.setdefault(c, []).append(label)
    return result, failed


def material_news():
    """上市 + 上櫃 當日重大訊息 → [{code, date, title}]"""
    out, failed = [], []
    for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap04_L",
                "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O"):
        js = get_json(url, "openapi", tries=2)
        if not isinstance(js, list):
            failed.append(url)
            continue
        for item in js:
            code = next((str(item[k]).strip() for k in CODE_KEYS if k in item), "")
            title = next((v for k, v in item.items() if "主旨" in k), "")
            date = next((str(v) for k, v in item.items() if "發言日期" in k), "")
            if STOCK_CODE.match(code):
                out.append({"code": code, "date": date, "title": str(title).strip()})
    return out, failed
