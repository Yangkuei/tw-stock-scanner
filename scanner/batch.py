"""盤後批次：補歷史 → 抓今日 → 算指標 → 輸出 public/data/pool.json、report.json

用法：
  python -m scanner.batch                 # 跑台北時間今天
  python -m scanner.batch --date 2026-11-30
  python -m scanner.batch --offline       # 不抓資料，只用已存的資料重算（測試用）
"""
import argparse
import datetime as dt
import json
import logging
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import analyze, config as C, fetch

TPE = ZoneInfo("Asia/Taipei")
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DAILY = DATA / "daily"
INSTI = DATA / "insti"
OUT = ROOT / "public" / "data"
ARCHIVE = OUT / "archive"
STATUS = DATA / "status.json"

log = logging.getLogger("batch")


# ---------------------------------------------------------------- 存取
def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def save_json(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def stored_dates(folder):
    return sorted(dt.datetime.strptime(p.stem, "%Y%m%d").date() for p in folder.glob("*.csv"))


def save_day(d, rows, tpex_rows, taiex, status):
    df = pd.DataFrame(rows + (tpex_rows or []))
    DAILY.mkdir(parents=True, exist_ok=True)
    df.to_csv(DAILY / f"{d:%Y%m%d}.csv", index=False)
    mk = status.setdefault("taiex", {})
    if taiex:
        mk[d.isoformat()] = taiex
    miss = set(status.get("tpex_missing", []))
    if tpex_rows:
        miss.discard(d.isoformat())
    else:
        miss.add(d.isoformat())
    status["tpex_missing"] = sorted(miss)


_tpex_fails = 0          # 櫃買連續失敗次數；達 3 次就本次執行不再抓櫃買，避免拖到逾時


def tpex_ok():
    return _tpex_fails < 3


def get_tpex(d):
    global _tpex_fails
    if not tpex_ok():
        return None
    rows = fetch.tpex_daily(d)
    _tpex_fails = 0 if rows else _tpex_fails + 1
    if not tpex_ok():
        log.error("櫃買連續 3 天抓不到（可能擋 GitHub 主機），本次跳過上櫃，下次再試")
    return rows


def fetch_day(d, status):
    """抓一天的上市＋上櫃。回傳 True=有資料、False=休市、None=失敗"""
    res = fetch.twse_daily(d)
    if res is None or res is False:
        return res
    rows, taiex = res
    tpex_rows = get_tpex(d)
    if not tpex_rows:
        log.warning("%s 上櫃資料抓不到，先存上市，之後重試", d)
    save_day(d, rows, tpex_rows, taiex, status)
    log.info("%s 上市 %d 檔、上櫃 %d 檔", d, len(rows), len(tpex_rows or []))
    return True


def retry_tpex(status, limit=10):
    for ds in list(status.get("tpex_missing", []))[-limit:]:
        d = dt.date.fromisoformat(ds)
        tpex_rows = get_tpex(d)
        if tpex_rows:
            path = DAILY / f"{d:%Y%m%d}.csv"
            df = pd.read_csv(path, dtype={"code": str})
            df = pd.concat([df[df.market != "上櫃"], pd.DataFrame(tpex_rows)])
            df.to_csv(path, index=False)
            status["tpex_missing"].remove(ds)
            log.info("%s 上櫃補抓成功", d)


def backfill(today, status, max_calendar_days=260):
    have = set(stored_dates(DAILY))
    holidays = set(status.get("holidays", []))
    need = C.HISTORY_DAYS
    d = today
    fails = 0
    while len([x for x in have if x <= today]) < need and (today - d).days < max_calendar_days:
        d -= dt.timedelta(days=1)
        if d.weekday() >= 5 or d in have or d.isoformat() in holidays:
            continue
        r = fetch_day(d, status)
        if r is True:
            have.add(d)
            fails = 0
        elif r is False:
            holidays.add(d.isoformat())
        else:
            fails += 1
            if fails >= 5:
                log.error("連續 5 次抓不到，可能被擋，先停止回補，下次再繼續")
                break
        if len(have) % 10 == 0:
            status["holidays"] = sorted(holidays)
            save_json(STATUS, status)       # 中途存檔，被中斷也不用重來
    status["holidays"] = sorted(holidays)


def ensure_insti(trading_days):
    """法人資料檔格式 {"twse": {...}|null, "tpex": {...}|null}，缺的部分下次再補"""
    out = []
    for d in sorted(trading_days, reverse=True)[: C.INSTI_DAYS]:
        path = INSTI / f"{d:%Y%m%d}.json"
        saved = load_json(path, {"twse": None, "tpex": None})
        changed = False
        for mk, fn in (("twse", fetch.twse_insti), ("tpex", fetch.tpex_insti)):
            if mk == "tpex" and not tpex_ok():
                continue
            if not saved.get(mk):
                saved[mk] = fn(d)
                changed = changed or bool(saved[mk])
                if not saved[mk]:
                    log.warning("%s %s 法人資料抓不到", d, "上市" if mk == "twse" else "上櫃")
        if changed:
            save_json(path, saved)
        out.append(merge_insti(saved))
    return out          # 由新到舊


def merge_insti(saved):
    data = {}
    for mk in ("twse", "tpex"):
        data.update(saved.get(mk) or {})
    return data


def prune(trading_days):
    keep = set(sorted(trading_days)[-C.HISTORY_DAYS - 5:])
    for p in DAILY.glob("*.csv"):
        if dt.datetime.strptime(p.stem, "%Y%m%d").date() not in keep:
            p.unlink()
    keep_i = set(sorted(trading_days)[-C.INSTI_DAYS - 2:])
    for p in INSTI.glob("*.json"):
        if dt.datetime.strptime(p.stem, "%Y%m%d").date() not in keep_i:
            p.unlink()
    arch = sorted(ARCHIVE.glob("report_*.json"))
    for p in arch[:-30]:
        p.unlink()


# ---------------------------------------------------------------- 驗證昨天的分類
def check_previous(report_items, ind, today):
    prev_files = sorted(p for p in ARCHIVE.glob("report_*.json") if p.stem[-8:] < f"{today:%Y%m%d}")
    if not prev_files:
        return None
    prev = load_json(prev_files[-1], {})
    close = ind["raw_close"].iloc[-1]
    high = ind["high"].iloc[-1]
    result = {"date": prev.get("date"), "groups": {}}
    for g in ("優質觀察", "警報"):
        rows = []
        for it in prev.get("items", []):
            if it["group"] != g or it["code"] not in close.index:
                continue
            c = close[it["code"]]
            if pd.isna(c):
                continue
            rows.append({"code": it["code"], "name": it["name"],
                         "chg": round((c / it["close"] - 1) * 100, 2),
                         "broke": bool(c > it["high60_prev"]),
                         "touched": bool(high[it["code"]] >= it["high60_prev"])})
        n = len(rows)
        result["groups"][g] = {
            "count": n,
            "close_above_high": sum(r["broke"] for r in rows),
            "avg_chg": round(sum(r["chg"] for r in rows) / n, 2) if n else None,
            "stocks": rows,
        }
    return result


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    now = dt.datetime.now(TPE)
    today = dt.date.fromisoformat(args.date) if args.date else now.date()
    status = load_json(STATUS, {})
    run_info = {"run_at": now.isoformat(timespec="seconds"), "warnings": []}

    if not args.offline:
        if today not in stored_dates(DAILY):
            r = fetch_day(today, status)
            if r is not True:
                log.info("%s 沒有今日行情（休市、尚未公布或連線失敗：%s），本次不更新", today, r)
                save_json(STATUS, status)
                return 0
        backfill(today, status)
        retry_tpex(status)
        save_json(STATUS, status)

    days = [d for d in stored_dates(DAILY) if d <= today]
    if not days or days[-1] != today and not args.offline:
        log.error("沒有 %s 的資料", today)
        return 1
    today = days[-1]
    if len(days) < C.HIGH_LOOKBACK + 2:
        log.error("歷史資料只有 %d 天，不足 %d 天，無法計算", len(days), C.HIGH_LOOKBACK + 2)
        return 1

    insti_hist = [] if args.offline else ensure_insti(days)
    if args.offline:
        insti_hist = [merge_insti(load_json(INSTI / f"{d:%Y%m%d}.json", {}))
                      for d in sorted(days, reverse=True)[: C.INSTI_DAYS]]

    # 問題股、重大訊息：只有「今天」的 OpenAPI 資料，所以只在跑當天時抓
    if not args.offline and today == now.date():
        problems, failed = fetch.problem_stocks()
        save_json(DATA / "problems.json", {"date": today.isoformat(), "stocks": problems})
        news_new, failed2 = fetch.material_news()
        failed += failed2
        news = load_json(DATA / "news.json", [])
        seen = {(n["code"], n["date"], n["title"]) for n in news}
        for n in news_new:
            if (n["code"], n["date"], n["title"]) not in seen:
                n["fetched"] = today.isoformat()
                news.append(n)
        cutoff = sorted({n.get("fetched", "") for n in news})[-C.NEWS_DAYS:]
        news = [n for n in news if n.get("fetched", "") in cutoff]
        save_json(DATA / "news.json", news)
        if failed:
            run_info["warnings"].append("部分問題股／重大訊息來源抓不到：" + "、".join(failed))
    else:
        problems = load_json(DATA / "problems.json", {}).get("stocks", {})
        news = load_json(DATA / "news.json", [])

    frames = []
    for d in days:
        df = pd.read_csv(DAILY / f"{d:%Y%m%d}.csv", dtype={"code": str})
        df["date"] = pd.Timestamp(d)
        frames.append(df)
    daily = pd.concat(frames, ignore_index=True)
    last = daily[daily.date == daily.date.max()]
    names = dict(zip(last.code, last.name))
    markets = dict(zip(last.code, last.market))
    ind = analyze.build_panel(daily)

    taiex = pd.Series({pd.Timestamp(k): v for k, v in status.get("taiex", {}).items()}).sort_index()
    taiex = taiex[taiex.index <= pd.Timestamp(today)]

    pool = analyze.make_pool(ind, names, markets, problems, insti_hist, news)
    items = analyze.analyze_report(ind, names, markets, problems, insti_hist, news)
    market = analyze.market_summary(ind, taiex)

    if today.isoformat() in status.get("tpex_missing", []):
        run_info["warnings"].append("今日上櫃行情抓不到，報告只含上市股票")
    if not insti_hist or not insti_hist[0]:
        run_info["warnings"].append("今日法人資料尚未取得")

    rules = {k: getattr(C, k) for k in dir(C) if k.isupper()}
    OUT.mkdir(parents=True, exist_ok=True)
    save_json(OUT / "pool.json", {
        "date": today.isoformat(), **run_info, "count": len(pool), "stocks": pool,
    })
    groups = {g: sum(1 for i in items if i["group"] == g) for g in ("優質觀察", "警報", "待觀察")}
    report = {
        "date": today.isoformat(), **run_info, "market": market, "counts": groups,
        "previous_check": check_previous(items, ind, today),
        "items": items, "rules": rules,
        "note": "本報告為公開資料的程式篩選結果，非投資建議。",
    }
    save_json(OUT / "report.json", report)
    bars = analyze.bars_for(ind, {i["code"] for i in items} | {s["code"] for s in pool})
    (OUT / "bars.json").write_text(json.dumps(bars, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    save_json(ARCHIVE / f"report_{today:%Y%m%d}.json", {k: report[k] for k in ("date", "items")})
    if not args.offline:
        prune(days)
    log.info("完成：候選池 %d 檔；盤後分析 %s", len(pool), groups)
    return 0


if __name__ == "__main__":
    sys.exit(main())
