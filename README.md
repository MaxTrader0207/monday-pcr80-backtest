# 週一買進 × P/C 百分位 ≥80%｜回測 Dashboard（每日自動更新）

台指期「週一開盤買、週二收盤賣」策略的回測頁面。條件為進場前一交易日的臺指選擇權未平倉 Put/Call Ratio，在過去 250 個交易日中百分位 ≥80%。

頁面每個交易日傍晚由 GitHub Actions 自動抓取臺灣期貨交易所資料、重算全部統計，並顯示最新的條件狀態（下週一是否進場）。

> 本專案為歷史資料的回測研究，不構成投資建議。期貨為高槓桿商品，損失可能超過保證金；過去績效不代表未來結果。

## 架構

| 路徑 | 說明 |
|---|---|
| `docs/index.html` | Dashboard 前端（GitHub Pages 發布來源），讀取同目錄的 `data.json` |
| `docs/data.json` | 回測結果與最新條件狀態，由程式產生，請勿手動編輯 |
| `scripts/update.py` | 抓取期交所資料 → 更新 `data/*.csv` → 重算回測 → 輸出 `data.json` |
| `data/pcr_daily.csv` | 每日未平倉 Put/Call Ratio（自 2016-12 起） |
| `data/tx_daily.csv` | 台指期近月日盤開高低收（自 2016-12 起） |
| `.github/workflows/update.yml` | 排程：週一至週五 臺北時間 17:40 與 21:10 |

## 第一次設定（只需做一次）

1. **開啟 GitHub Pages**：Settings → Pages → Source 選「Deploy from a branch」→ Branch 選 `main`、資料夾選 `/docs` → Save。
2. **確認 Actions 可寫入**：Settings → Actions → General → Workflow permissions 選「Read and write permissions」→ Save。
3. **手動跑一次**：Actions → 「每日更新」→ Run workflow，確認成功並產生新的 commit。
4. 約 1 分鐘後開啟 `https://<帳號>.github.io/<repo 名稱>/`。

## 本機執行

```bash
pip install -r requirements.txt
python scripts/update.py            # 抓新資料並重算
python scripts/update.py --offline  # 不連網，只用現有 CSV 重算
cd docs && python -m http.server    # 瀏覽 http://localhost:8000
```

直接用檔案總管開啟 `index.html` 會因瀏覽器限制而讀不到 `data.json`，請用上面的方式或 GitHub Pages。

## 計算方式

- **P/C Ratio**：賣權未平倉量 ÷ 買權未平倉量，TXO 週選與各月份合併、一般交易時段、不含當日到期契約（與期交所公布的買賣權未平倉量比率定義相同）。
- **百分位**：前一交易日的 P/C Ratio 在其過去 250 個交易日（含當日）中，小於等於它的比例。
- **交易**：只計週一且下一交易日為週二者；週一開盤價進場、週二收盤價出場。
- **成本**：小台來回滑價 2 點＋手續費 1.4 點（70 元）＋期交稅十萬分之二 × 2。可在 `scripts/update.py` 開頭調整。
- **條件狀態**：以最新資料日判斷；「週一前最後一個平日」不含國定假日判斷，遇連假請自行確認。

## 注意事項

- 每次排程會回補最近一週的資料，以涵蓋期交所事後更正。
- 若期交所網站無法連線，工作會失敗且不提交任何變更，下次排程會自動補上。
- GitHub 會在 repo 連續 60 天沒有活動時停用排程；本專案每天都有自動提交，通常不受影響。
