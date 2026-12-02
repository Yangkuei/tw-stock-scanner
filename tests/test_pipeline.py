"""用假資料把整條盤後流程跑一遍（不連網）。執行：python -m tests.test_pipeline"""
import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

import numpy as np

from scanner import batch, fetch

rng = np.random.default_rng(7)
N = 300
CODES = [str(1101 + i) for i in range(N)]
ETFS = ["0050", "0056", "00878", "00631L", "00679B", "00981A", "00646", "00891"]
ETF_NAMES = {"0050": "元大台灣50", "0056": "元大高股息", "00878": "國泰永續高股息", "00631L": "元大台灣50正2",
             "00679B": "元大美債20年", "00981A": "主動統一台股增長", "00646": "元大S&P500", "00891": "中信關鍵半導體"}
HOLIDAY = dt.date(2026, 10, 10)
_cache = {}


def series(code):
    if code not in _cache:
        days = 800
        drift = rng.normal(0.0008, 0.0015)
        r = rng.normal(drift, 0.022, days)
        base = rng.uniform(15, 400)
        close = base * np.exp(np.cumsum(r))
        _cache[code] = close
    return _cache[code]


def idx(d):
    return (d - dt.date(2025, 6, 1)).days


def quote(code, d, market):
    c = series(code)[idx(d)]
    p = series(code)[idx(d) - 1]
    o = p * (1 + rng.normal(0, 0.006))
    h = max(o, c) * (1 + abs(rng.normal(0, 0.008)))
    l = min(o, c) * (1 - abs(rng.normal(0, 0.008)))
    v = rng.lognormal(7, 0.8) * 1000 * (8 if code in ETFS else 1)
    return {"code": code, "name": ETF_NAMES.get(code, f"測試{code}"), "market": market,
            "kind": "etf" if code in ETFS else "stock",
            "open": round(o, 2), "high": round(h, 2), "low": round(l, 2),
            "close": round(c, 2), "vol": round(v / 1000), "value": v * c}


def fake_twse(d):
    if d == HOLIDAY:
        return False
    return [quote(c, d, "上市") for c in CODES[:200] + ETFS], 20000 + idx(d) * 10.0


def fake_tpex(d):
    return [quote(c, d, "上櫃") for c in CODES[200:]]


def fake_insti(d):
    return {c: {"foreign": int(rng.integers(-500, 500)), "trust": int(rng.integers(-50, 50)), "dealer": 0}
            for c in CODES}


def main():
    tmp = Path(tempfile.mkdtemp())
    batch.DATA = tmp / "data"
    batch.DAILY = batch.DATA / "daily"
    batch.INSTI = batch.DATA / "insti"
    batch.OUT = tmp / "public" / "data"
    batch.ARCHIVE = batch.OUT / "archive"
    batch.STATUS = batch.DATA / "status.json"
    batch.ETF_DAILY = batch.DATA / "etf_daily"
    fetch.twse_daily = fake_twse
    fetch.tpex_daily = fake_tpex
    fetch.twse_insti = fake_insti
    fetch.tpex_insti = lambda d: None          # 模擬上櫃法人抓不到
    fetch.problem_stocks = lambda: ({CODES[5]: ["處置股"]}, [])
    fetch.material_news = lambda: ([{"code": CODES[6], "date": "1151130", "title": "公告本公司減資"}], [])
    fetch.etf_dividends = lambda a, b: {"0056": [["2026-12-20", "2027-01-15", None], ["2026-10-22", "2026-11-11", 1.72],
                                                 ["2026-07-21", "2026-08-10", 1.35], ["2026-04-23", "2026-05-14", 1.0],
                                                 ["2026-01-20", "2026-02-10", 0.8], ["2025-10-22", "2025-11-11", 1.07]],
                                        "00878": [["2026-11-18", "2026-12-10", 0.4], ["2026-08-18", "2026-09-10", 0.4]]}
    fetch.etf_info = lambda c: {"type": "台股ETF", "issuer": "測試投信", "index": "測試指數", "aum": 1000.5,
                                "holders": 50.1, "tags": ["高股息"] if c == "0056" else [], "returns": {"一年": "10%"}}

    for day in ("2026-11-27", "2026-11-30"):
        sys.argv = ["batch", "--date", day]
        assert batch.main() == 0, day
        # 問題股／重大訊息只在「跑當天」才抓，測試改用預先寫好的檔案
        batch.save_json(batch.DATA / "problems.json", {"stocks": {CODES[5]: ["處置股"]}})
        batch.save_json(batch.DATA / "news.json",
                        [{"code": CODES[6], "date": "1151130", "title": "公告本公司減資"}])

    rep = json.loads((batch.OUT / "report.json").read_text(encoding="utf-8"))
    pool = json.loads((batch.OUT / "pool.json").read_text(encoding="utf-8"))
    days = sorted(p.stem for p in batch.DAILY.glob("*.csv"))
    print("交易日數", len(days), days[0], "~", days[-1])
    assert "20261010" not in days
    print("counts", rep["counts"], "pool", pool["count"])
    print("market", rep["market"])
    print("warnings", rep["warnings"])
    print("previous_check", {g: {k: v for k, v in x.items() if k != "stocks"}
                             for g, x in (rep["previous_check"] or {}).get("groups", {}).items()})
    for it in rep["items"][:3]:
        print(json.dumps(it, ensure_ascii=False)[:600])
    print(json.dumps(pool["stocks"][0], ensure_ascii=False))
    assert all(s["code"] != CODES[5] for s in pool["stocks"])
    assert all(s["code"] != CODES[6] for s in pool["stocks"])
    e = json.loads((batch.OUT / "etf.json").read_text(encoding="utf-8"))
    d = json.loads((batch.OUT / "etf_detail.json").read_text(encoding="utf-8"))
    print("ETF", [(x["code"], x["cat"]) for x in e["list"]])
    print("ETF near", [(x["code"], x["group"]) for x in e["near"]])
    print("0056 div", json.dumps(d["0056"]["div"], ensure_ascii=False)[:400])
    assert all(x["cat"] not in ("槓桿反向", "債券") for x in e["near"])
    assert all(len(c) == 4 and c[0] != "0" for c in json.loads((batch.OUT / "pool.json").read_text(encoding="utf-8")) and [s["code"] for s in pool["stocks"]])
    print("OK", tmp)


if __name__ == "__main__":
    main()
