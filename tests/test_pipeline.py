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
    v = rng.lognormal(7, 0.8) * 1000
    return {"code": code, "name": f"測試{code}", "market": market,
            "open": round(o, 2), "high": round(h, 2), "low": round(l, 2),
            "close": round(c, 2), "vol": round(v / 1000), "value": v * c}


def fake_twse(d):
    if d == HOLIDAY:
        return False
    return [quote(c, d, "上市") for c in CODES[:200]], 20000 + idx(d) * 10.0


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
    fetch.twse_daily = fake_twse
    fetch.tpex_daily = fake_tpex
    fetch.twse_insti = fake_insti
    fetch.tpex_insti = lambda d: None          # 模擬上櫃法人抓不到
    fetch.problem_stocks = lambda: ({CODES[5]: ["處置股"]}, [])
    fetch.material_news = lambda: ([{"code": CODES[6], "date": "1151130", "title": "公告本公司減資"}], [])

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
    print("OK", tmp)


if __name__ == "__main__":
    main()
