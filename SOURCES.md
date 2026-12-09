# LiquidityGuard AI — 規則依據、資料來源與自訂假設清單 (`SOURCES.md`)

本文件集中管理系統中每一項公式、門檻與參數之依據，明確區分「IBKR 官方規範」、「歷史資料計算值」與「本專案自訂警戒門檻／假設值」。

---

## 1. IBKR 官方規範與定義（已查證）

| 項目 | 內容與公式 | 官方說明連結 |
| :--- | :--- | :--- |
| **超額流動性 (`Excess Liquidity`)** | 證券帳戶公式：`Equity with Loan Value (ELV) - Maintenance Margin Requirement (MMR)`。代表帳戶高於維持保證金要求的緩衝金額。 | https://www.ibkrcampus.com/campus/glossary/excess-liquidity/ |
| **盤中即時自動平倉（無傳統追繳寬限期）** | IBKR 不發放給予數日補錢期限的傳統保證金追繳通知 (Margin Call)；一旦 `Excess Liquidity < 0`，帳戶即屬保證金違規，系統可隨時自動以市價單平倉至恢復合規。 | https://www.interactivebrokers.com/en/trading/margin-requirements.php |
| **系統禮貌性提醒 (`Cushion < 10%`)** | 當 `Excess Liquidity` 低於淨清算價值 (`NLV`) 約 `10%` 時，IBKR 訊息中心會發送自動提醒；官方聲明此僅為禮貌性通知 (Courtesy Alert)，不構成追繳寬限期保證。 | https://www.interactivebrokers.com/en/trading/margin-requirements.php |
| **報價資料類型 (`MarketDataType`)** | TWS API `reqMarketDataType`：`1` = 即時 (Live)、`2` = 凍結 (Frozen，休市收盤快照)、`3` = 延遲 15~20 分鐘 (Delayed)、`4` = 延遲凍結 (Delayed-Frozen)。 | https://interactivebrokers.github.io/tws-api/market_data_type.html |
| **跨幣別換匯與外幣負餘額利息** | 非基準幣別正現金折算保證金抵押時會依幣別波動度扣減折價 (Haircut)；負現金餘額按 IBKR Benchmark 加減點差計收融資利息。 | https://www.interactivebrokers.com/en/accounts/fees/pricing-interest-rates.php |

---

## 2. 本專案自訂警戒門檻與指標（非 IBKR 官方強平規則）

| 指標／門檻 | 設定值 | 說明 |
| :--- | :--- | :--- |
| **Cushion 紅黃綠燈門檻** | 綠燈 `>= 15%`、黃燈 `10% ~ 15%`、紅燈 `< 10%` | **本專案自訂警戒門檻**（其中 `10%` 參考 IBKR 禮貌性提醒線；IBKR 實際觸發自動平倉門檻為 `Excess Liquidity < 0`）。 |
| **等效維持率 (`ELV ÷ MMR`)** | `EquityWithLoanValue / MaintMarginReq × 100%` | **本專案自訂輔助指標**，分子與 IBKR 官方 `Excess Liquidity = ELV - MMR` 一致，方便習慣看維持率百分比的台灣操盤人直覺對照（`100%` 對應 `Excess Liquidity = 0`）。 |
| **組合 Beta 加權槓桿上限（多頭簡化模型）** | 警戒 `> 2.2x`、攔截 `> 2.75x` | **本專案自訂風控門檻**，公式為 `Σ(持倉市值 × Beta) / NLV`（**不取絕對值**，保留多空方向；含空頭或加權 Beta `< 0` 時標示「超出多頭簡化模型」且不輸出下跌破線距離），只加總有實際 Beta 的股票並同步顯示涵蓋率。 |
| **單筆停損風險預算** | 警戒 `> 2.0% NLV`、攔截 `> 3.5% NLV` | **本專案自訂風控門檻**，預設停損距離為 `2 × ATR(14)`（簡單平均真實波幅）。 |
| **報價新鮮度時效** | `<= 60 秒` | **使用者核准之本專案防呆規則**（`received_at` 為本程式收到報價時間，並搭配 IBKR `marketDataType` 與 `liquidHours` 交易時段共同判定）。 |
| **限價偏離防呆檢查** | 買價高於 Ask `> 1%` 或賣價低於 Bid `< -1%` | **本專案自訂防呆門檻**，觸發時要求二次勾選確認，防止打錯小數點。 |

---

## 3. 風險參數計算方法與缺資料處理

| 欄位 | 本機聯網模式 (`live`) | 示範模式 (`demo`) | 自訂模式 (`custom`) | 缺資料時之處理 (`missing`) |
| :--- | :--- | :--- | :--- | :--- |
| **Beta** | Yahoo 5 年月還原股價 (`adjclose`) 對 `SPY` 迴歸（**剔除尚未結束的當月**，至少 24 個完整月） | 內建示範清單（表外代號為 `missing`） | 使用者手動輸入 | 不補預設值；壓力測試以下限 `0.0`（假設不為負，不塞 `1.0`）與**樣本內參考上限 $\sigma_i / \sigma_{\text{SPY}}$**（滿 12 個月優先採月線標準差比，否則採 20～60 日標準差比；僅界住該段歷史樣本，非未來保證）跑兩次給出區間，下單守門與減倉排序依較差端警示。 |
| **ATR(14)** | 近 14 日真實波幅簡單平均 (SMA of True Range) | 內建示範清單 | 使用者手動輸入 | `None`；停損風險與最大安全股數顯示「無法評估」。 |
| **20 日均成交額 (`ADV`)** | 近 20 日 `收盤價 × 成交量` 平均 | 內建示範清單 | 使用者手動輸入 | `None`；市場流動性評級顯示「無法評估」。 |
| **買賣價差 (`spread_bps`)** | 即時報價 `(Ask - Bid) / 中間價` | 內建示範清單 | 使用者手動輸入 | `None`（不再依成交量分三級猜測）。 |
| **單檔初始／維持保證金率** | 標示為 `假設值`（IBKR 無單檔公開查詢 API） | 標示為 `假設值` | 標示為 `自訂` | 帳戶總維持保證金直接採用 IBKR 官方 `MaintMarginReq`，壓力測試取「加法基準」與「比例基準」較大者，絕不反推竄改單檔比率。 |
| **外幣匯率／折減率／利率** | 匯率取 IBKR `ExchangeRate`；折減率與利率不填預設值 | 內建示範清單（標示 `示範資料`） | 使用者手動輸入 | 缺匯率顯示「缺匯率」；未填折減率或利率顯示「未設定」。 |

---

## 4. 五大總經支柱與未來事件日曆資料來源

| 項目 | 聯網模式 (`live`) 公開端點 | 示範模式 (`demo`) | 官方出處連結 |
| :--- | :--- | :--- | :--- |
| **聯邦有效基金利率 (`EFFR`) 與估算 IBKR 融資利率** | 紐約聯準會官方 Markets Data API (`last/2.json`，備援 FRED `EFFR`)；IBKR Tier-1 參考加碼 `+1.50%` | 標示 `示範資料` | https://markets.newyorkfed.org/api/rates/unsecured/effr/last/2.json |
| **美國 CPI / 失業率 / 10Y-2Y 利差 / HY 信用利差 / Fed 資產負債表** | 聖路易聯準會 FRED 公開 CSV（`CPIAUCSL`、`UNRATE`、`T10Y2Y`、`BAMLH0A0HYM2`、`WALCL`） | 標示 `示範資料` | https://fred.stlouisfed.org/ |
| **CBOE VIX / 美國 10 年公債殖利率 / 美元指數 DXY** | Yahoo Finance 公開圖表端點（`^VIX`、`^TNX`、`DX-Y.NYB`） | 標示 `示範資料` | https://finance.yahoo.com/ |
| **FOMC 利率決議排程** | 依據聯準會官方 FOMC 年度會議排程人工核對維護（如 2026-12-09、2027-01-27） | 標示 `官方排程參考` | https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm |
| **美國 CPI / 非農就業 (NFP) 排程** | 依據美國勞工統計局 (BLS) 官方發布時程維護（如 2026-12-10、2027-01-08、2027-01-13、2027-02-05、2027-02-11） | 標示 `官方排程參考` | https://www.bls.gov/schedule/news_release/cpi.htm ｜ https://www.bls.gov/schedule/news_release/empsit.htm |
| **美國核心 PCE 排程** | 依據美國經濟分析局 (BEA) 官方發布時程維護（如 2026-12-23） | 標示 `官方排程參考` | https://www.bea.gov/news/schedule |
| **日本央行 (BOJ) 利率決議排程** | 依據日本銀行官方貨幣政策會議排程維護（如 2026-12-18） | 標示 `官方排程參考` | https://www.boj.or.jp/en/mopo/mpmsche_minu/ |
| **持倉個股季度財報日曆** | Nasdaq 公開財報日曆 API（`/api/analyst/{SYMBOL}/earnings-date`，同 UTC 日快取；未公告或 ETF 不虛構） | 內建 4 檔示範標的並明確標註「往年慣例預估・示範」 | https://www.nasdaq.com/market-activity/earnings |
