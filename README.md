# 台股掃描（tw-stock-scanner）

盤中抓「快突破 60 日前高」的股票，盤後檢查突破品質。程式只做資料篩選與整理，非投資建議。

網頁：https://tw-stock-scanner.kuei1031.workers.dev

## 三段架構

| 段 | 跑在哪 | 做什麼 | 狀態 |
|---|---|---|---|
| 1 盤後批次 | GitHub Actions（平日 15:10、17:00） | 補 130 個交易日歷史、算指標，輸出 `public/data/pool.json`（明天盤中候選池）與 `public/data/report.json`（今日盤後分析） | ✅ 完成 |
| 2 網頁 | Cloudflare Pages（發布 `public/`） | 盤後報告（三組分類、昨日驗證、K 線＋前高線）＋候選池列表 | ✅ 完成 |
| 3 盤中報價中繼 | Cloudflare Worker | 每 3 分鐘用 MIS 抓候選池報價，亮燈推 Telegram | 待做 |

另外現有的 Claude 排程「台股盤後日報」之後改成讀 `report.json` 再補題材、利空、大盤解讀。

## 資料來源（全部按日期抓全市場，不逐檔抓）

- 上市行情：證交所 `MI_INDEX`（含加權指數）
- 上櫃行情：櫃買新版 `afterTrading/otc`，失敗改用舊版 `stk_quote_result.php`
- 三大法人：證交所 `T86`、櫃買 `insti/dailyTrade`（舊版備援）
- 注意股、處置股、變更交易（全額交割）、暫停交易、重大訊息：證交所／櫃買 OpenAPI（只有當天，所以每天累積存檔）

## 規則（全部在 `scanner/config.py`）

- 前高：近 60 個交易日最高價（盤後分析用「不含今天」的 60 日高）
- 流動性：5 日均量 ≥ 500 張
- 候選池：收盤距前高 8% 內（盤中再用 3% 篩）、未跌破季線、非高價飆股（≥300 元且 20 日漲 ≥30%）、非注意／處置／全額交割、外資＋投信未連 3 日賣超、近期重大訊息無利空關鍵字
- 盤後分析：收盤距前高 5% 內（含已突破），分成
  - **優質觀察**：好訊號 ≥ 3 個（增量 ≥1.5 倍、法人買超、RSI 正交叉／走平向上、MACD 轉強、型態佳、站上月季線），且 RSI 未過熱
  - **警報**：有嚴重訊號（縮量突破／試壓、RSI 或 MACD 頂背離、法人連續賣超、利空、問題股），或一般警訊 ≥ 2 個
  - **待觀察**：其他
- 報告會回頭檢查「上一個交易日」的優質／警報名單今天有沒有真的站上前高（`previous_check`），用來校正規則

## 手動執行

GitHub → Actions → 盤後批次 → Run workflow（可填日期）。第一次會回補約 130 個交易日，大約 20～30 分鐘。

本機：`pip install -r requirements.txt && python -m scanner.batch`
假資料測試：`python -m tests.test_pipeline`
