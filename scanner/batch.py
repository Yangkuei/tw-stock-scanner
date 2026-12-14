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

from . import analyze, config as C, etf, fetch

TPE = ZoneInfo("Asia/Taipei")
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DAILY = DATA / "daily"
ETF_DAILY = DATA / "etf_daily"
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


COLS = ["code", "name", "market", "open", "high", "low", "close", "vol", "value"]


def split_kind(rows):
    df = pd.DataFrame(rows)
    if "kind" not in df:
        df["kind"] = "stock"
    return df[df.kind == "stock"][COLS], df[df.kind == "etf"][COLS]


def save_etf_day(d, rows):
    ETF_DAILY.mkdir(parents=True, exist_ok=True)
    split_kind(rows)[1].to_csv(ETF_DAILY / f"{d:%Y%m%d}.csv", index=False)


def save_day(d, rows, tpex_rows, taiex, status):
    all_rows = rows + (tpex_rows or [])
    stocks, _ = split_kind(all_rows)
    DAILY.mkdir(parents=True, exist_ok=True)
    stocks.to_csv(DAILY / f"{d:%Y%m%d}.csv", index=False)
    save_etf_day(d, all_rows)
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
            tp_stock, tp_etf = split_kind(tpex_rows)
            pd.concat([df[df.market != "上櫃"], tp_stock]).to_csv(path, index=False)
            epath = ETF_DAILY / f"{d:%Y%m%d}.csv"
            if epath.exists():
                edf = pd.read_csv(epath, dtype={"code": str})
                pd.concat([edf[edf.market != "上櫃"], tp_etf]).to_csv(epath, index=False)
            status["tpex_missing"].remove(ds)
            log.info("%s 上櫃補抓成功", d)


def fill_gaps(today, status, lookback=14):
    """最近兩週內，平日卻沒有資料、也不是已知休市的日子 → 補抓（處理某天排程漏跑）"""
    have = set(stored_dates(DAILY))
    holidays = set(status.get("holidays", []))
    for k in range(1, lookback + 1):
        d = today - dt.timedelta(days=k)
        if d.weekday() >= 5 or d in have or d.isoformat() in holidays:
            continue
        r = fetch_day(d, status)
        if r is True:
            log.info("%s 補上漏掉的交易日", d)
        elif r is False:
            holidays.add(d.isoformat())
    status["holidays"] = sorted(holidays)


def backfill(today, status, max_calendar_days=260):
    fill_gaps(today, status)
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


def ensure_insti(trading_days, refresh_latest=False):
    """法人資料檔格式 {"twse": {...}|null, "tpex": {...}|null}，缺的部分下次再補。
    refresh_latest：17:10 補跑班次重抓最新一天法人（15:25 抓到的可能是未齊的版本），
    抓到新資料才覆蓋，抓不到保留舊的。"""
    out = []
    for i, d in enumerate(sorted(trading_days, reverse=True)[: C.INSTI_DAYS]):
        path = INSTI / f"{d:%Y%m%d}.json"
        saved = load_json(path, {"twse": None, "tpex": None})
        changed = False
        if saved.get("v") != 2:             # v2 起含 ETF 法人資料，舊檔重抓一次
            saved = {"v": 2, "twse": None, "tpex": None}
            changed = True
        for mk, fn in (("twse", fetch.twse_insti), ("tpex", fetch.tpex_insti)):
            if mk == "tpex" and not tpex_ok():
                continue
            if not saved.get(mk) or (refresh_latest and i == 0):
                got = fn(d)
                if got:
                    saved[mk] = got
                    changed = True
                elif not saved.get(mk):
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
    for p in ETF_DAILY.glob("*.csv"):
        if dt.datetime.strptime(p.stem, "%Y%m%d").date() not in keep:
            p.unlink()
    keep_i = set(sorted(trading_days)[-C.INSTI_DAYS - 2:])
    for p in INSTI.glob("*.json"):
        if dt.datetime.strptime(p.stem, "%Y%m%d").date() not in keep_i:
            p.unlink()
    arch = sorted(ARCHIVE.glob("report_*.json"))
    for p in arch[:-30]:
        p.unlink()


# ---------------------------------------------------------------- ETF
def backfill_etf(days):
    """股票歷史已有、但 ETF 歷史還沒有的日子，重抓一次全市場只存 ETF"""
    have = set(stored_dates(ETF_DAILY))
    fails = 0
    for d in sorted(days, reverse=True)[: C.HISTORY_DAYS]:
        if d in have:
            continue
        res = fetch.twse_daily(d)
        if not res:
            fails += 1
            if fails >= 5:
                log.error("ETF 回補連續失敗，先停止，下次再繼續")
                break
            continue
        fails = 0
        rows, _ = res
        save_etf_day(d, rows + (get_tpex(d) or []))
        log.info("%s ETF 歷史補齊", d)


def refresh_etf_meta(today, etf_today):
    """配息：每週重抓一次；基本資料：每次最多更新 N 檔（缺的、成交值大的優先）"""
    div = load_json(DATA / "etf_div.json", {})
    fetched = div.get("fetched")
    if not fetched or (today - dt.date.fromisoformat(fetched)).days >= C.ETF_DIV_REFRESH_DAYS:
        rows = fetch.etf_dividends(dt.date.fromisoformat(C.ETF_DIV_START), today + dt.timedelta(days=180))
        if rows:
            div = {"fetched": today.isoformat(), "rows": rows}
            save_json(DATA / "etf_div.json", div)
            log.info("ETF 配息資料更新：%d 檔", len(rows))
        else:
            log.warning("ETF 配息資料抓不到，沿用舊資料")

    info = load_json(DATA / "etf_info.json", {})
    order = etf_today.sort_values("value", ascending=False)
    todo = []
    for _, r in order.iterrows():
        if r.market != "上市":
            continue                    # e添富 只有上市 ETF
        old = info.get(r.code)
        if old is None:
            todo.append((0, r.code))
        elif (today - dt.date.fromisoformat(old.get("fetched", "2000-01-01"))).days >= C.ETF_INFO_REFRESH_DAYS:
            todo.append((1, r.code))
    todo.sort(key=lambda x: x[0])
    n = 0
    for _, code in todo[: C.ETF_INFO_PER_RUN]:
        got = fetch.etf_info(code)
        if got:
            got["fetched"] = today.isoformat()
            info[code] = got
            n += 1
        else:
            info.setdefault(code, {})["fetched"] = today.isoformat()   # 抓不到也記一下，避免每次重試
    if todo:
        save_json(DATA / "etf_info.json", info)
        log.info("e添富 基本資料更新 %d/%d 檔（尚待更新 %d 檔）", n, min(len(todo), C.ETF_INFO_PER_RUN),
                 max(0, len(todo) - C.ETF_INFO_PER_RUN))
    return info, div.get("rows", {})


def run_etf(days, today, insti_hist, offline):
    edays = [d for d in stored_dates(ETF_DAILY) if d <= today]
    if len(edays) < C.HIGH_LOOKBACK + 2:
        log.warning("ETF 歷史只有 %d 天，先不產生 ETF 專區", len(edays))
        return
    frames = []
    for d in edays[-C.HISTORY_DAYS:]:
        df = pd.read_csv(ETF_DAILY / f"{d:%Y%m%d}.csv", dtype={"code": str})
        df["date"] = pd.Timestamp(d)
        frames.append(df)
    daily = pd.concat(frames, ignore_index=True)
    today_df = daily[daily.date == pd.Timestamp(edays[-1])]
    if offline:
        info = load_json(DATA / "etf_info.json", {})
        div = load_json(DATA / "etf_div.json", {}).get("rows", {})
    else:
        info, div = refresh_etf_meta(today, today_df)
    ind = analyze.build_panel(daily)
    etf_json, detail, codes = etf.build(ind, today_df, info, div, insti_hist, edays[-1])
    save_json(OUT / "etf.json", etf_json)
    (OUT / "etf_detail.json").write_text(json.dumps(detail, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    bars = analyze.bars_for(ind, set(codes))
    (OUT / "etf_bars.json").write_text(json.dumps(bars, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log.info("ETF 專區：%d 檔，接近前高 %d 檔", len(codes), len(etf_json["near"]))


# ---------------------------------------------------------------- 驗證昨天的分類
def check_previous(report_items, ind, today):
    prev_files = sorted(p for p in ARCHIVE.glob("report_*.json") if p.stem[-8:] < f"{today:%Y%m%d}")
    if not prev_files:
        return None
    prev = load_json(prev_files[-1], {})
    close = ind["raw_close"].iloc[-1]
    high = ind["high"].iloc[-1]
    result = {"date": prev.get("date"), "groups": {}}
    # 新分類四組；舊 archive 的「警報」也一併驗證，過渡期不漏
    for g in ("優質觀察", "紅色警報", "黃色留意", "警報"):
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


def validation_stats(ind):
    """累計驗證：歷次 archive 名單在 1／5／10 個交易日後，站上前高比例與平均漲跌。
    只用已發生的行情；天數未到的名單不計。舊分類期間的優質定義與新版不同，介面會註明累積中。"""
    dates = list(ind["close"].index)
    pos = {d.strftime("%Y-%m-%d"): i for i, d in enumerate(dates)}
    close = ind["raw_close"]
    horizons = (1, 5, 10)
    agg = {g: {h: {"n": 0, "broke": 0, "chg_sum": 0.0} for h in horizons}
           for g in ("優質觀察", "紅色警報")}
    reports = 0
    for p in sorted(ARCHIVE.glob("report_*.json")):
        rep = load_json(p, {})
        i0 = pos.get(rep.get("date", ""))
        if i0 is None:
            continue
        reports += 1
        for it in rep.get("items", []):
            g = it.get("group")
            if g == "警報":
                g = "紅色警報"          # 舊分類警報併入紅色警報統計（過渡期）
            if g not in agg or it["code"] not in close.columns:
                continue
            for h in horizons:
                j = i0 + h
                if j >= len(dates):
                    continue
                c = close[it["code"]].iloc[j]
                if pd.isna(c) or not it.get("close"):
                    continue
                a = agg[g][h]
                a["n"] += 1
                a["broke"] += int(c > it["high60_prev"])
                a["chg_sum"] += (c / it["close"] - 1) * 100
    out = {"reports": reports, "groups": {}}
    for g, hs in agg.items():
        out["groups"][g] = {str(h): {
            "count": a["n"],
            "broke_rate": round(a["broke"] / a["n"] * 100, 1) if a["n"] else None,
            "avg_chg": round(a["chg_sum"] / a["n"], 2) if a["n"] else None,
        } for h, a in hs.items()}
    return out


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
        before = set(stored_dates(DAILY))
        if today not in before:
            r = fetch_day(today, status)
            if r is not True:
                log.info("%s 沒有今日行情（休市、尚未公布或連線失敗：%s），改為補齊之前漏掉的日子", today, r)
        backfill(today, status)            # 不管何時被叫起來，都把漏掉的交易日補齊
        retry_tpex(status)
        save_json(STATUS, status)
        added = set(stored_dates(DAILY)) - before
        latest = max(stored_dates(DAILY), default=None)
        published_rep = load_json(OUT / "report.json", {})
        published = published_rep.get("date")
        # 提前結束只適用於重複班次：17:00 前已發布可跳過；17:10 補跑班次一定要重算
        # （補較晚公布的法人等資料），今天已在 17:00 後跑過的，之後保險班次才跳過。
        # 否則 15:25 寫入當日資料後，17:10 會命中「已是最新」而空跑。
        try:
            last_run = dt.datetime.fromisoformat(published_rep.get("run_at", ""))
        except ValueError:
            last_run = None
        evening_done = bool(last_run and last_run.date() == today and last_run.hour >= 17)
        if (not added and latest and published == latest.isoformat() and not args.date
                and (now.hour < 17 or evening_done)):
            log.info("資料已是最新（%s），不用重算", latest)
            return 0

    days = [d for d in stored_dates(DAILY) if d <= today]
    if not days:
        log.error("沒有任何行情資料")
        return 1
    today = days[-1]
    if len(days) < C.HIGH_LOOKBACK + 2:
        log.error("歷史資料只有 %d 天，不足 %d 天，無法計算", len(days), C.HIGH_LOOKBACK + 2)
        return 1

    insti_hist = [] if args.offline else ensure_insti(days, refresh_latest=now.hour >= 17)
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
    market = analyze.market_summary(ind, taiex)
    market_weak = bool(market.get("taiex") and market.get("taiex_ma20")
                       and market["taiex"] < market["taiex_ma20"])
    items = analyze.analyze_report(ind, names, markets, problems, insti_hist, news,
                                   market_weak=market_weak)

    if today.isoformat() in status.get("tpex_missing", []):
        run_info["warnings"].append("今日上櫃行情抓不到，報告只含上市股票")
    if not insti_hist or not insti_hist[0]:
        run_info["warnings"].append("今日法人資料尚未取得")

    rules = {k: getattr(C, k) for k in dir(C) if k.isupper()}
    OUT.mkdir(parents=True, exist_ok=True)
    save_json(OUT / "pool.json", {
        "date": today.isoformat(), **run_info, "count": len(pool), "stocks": pool,
    })
    groups = {g: sum(1 for i in items if i["group"] == g)
              for g in ("優質觀察", "紅色警報", "黃色留意", "待觀察")}
    report = {
        "date": today.isoformat(), **run_info, "market": market, "counts": groups,
        "previous_check": check_previous(items, ind, today),
        "validation": validation_stats(ind),
        "items": items, "rules": rules,
        "note": "本報告為公開資料的程式篩選結果，非投資建議。",
    }
    save_json(OUT / "report.json", report)
    bars = analyze.bars_for(ind, {i["code"] for i in items} | {s["code"] for s in pool})
    (OUT / "bars.json").write_text(json.dumps(bars, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    if not args.offline:
        backfill_etf(days)
    try:
        run_etf(days, today, insti_hist, args.offline)
    except Exception:
        log.exception("ETF 專區產生失敗（不影響個股報告）")
        run_info["warnings"].append("ETF 專區今日更新失敗")
        save_json(OUT / "report.json", report)
    save_json(ARCHIVE / f"report_{today:%Y%m%d}.json", {k: report[k] for k in ("date", "items")})
    if not args.offline:
        prune(days)
    log.info("完成：候選池 %d 檔；盤後分析 %s", len(pool), groups)
    return 0


if __name__ == "__main__":
    sys.exit(main())
