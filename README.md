# 🛡️ LiquidityGuard AI — 以帳戶流動性為核心之盈透證券 (IBKR) 智能交易輔助 Agent

> **期末專題核心設計理念**  
> 市面上多數交易機器人與學生專題往往過度聚焦於「價格漲跌加速度（動能追高、均線突破、技術指標預測）」；然而在真實金融市場（特別是美股、外匯保證金與網格交易）中，**決定帳戶生死存亡的從來不是短線預測準確率，而是「帳戶資金流動性（Account Liquidity）、風險係數、維持率與停損紀律」**。  
> 本專題針對**盈透證券（Interactive Brokers, IBKR）無寬限期盤中即時強平機制（Real-Time Liquidation）**，打造結合確定性量化精算與 LLM 工具呼叫（Gemini 4 / Claude）之**首席風控官暨交易執行輔助系統（CRO & Execution Copilot）**。

---

## ✨ 為什麼以盈透證券 (IBKR) 資金流動性為核心？（簡報理論亮點）

| 比較維度 | 台灣傳統券商融資 | 盈透證券 (IBKR Reg-T / Portfolio Margin) | 本系統對應防護設計 |
| :--- | :--- | :--- | :--- |
| **強制平倉機制** | 收盤結算整戶維持率 `< 130%` 發出追繳，有 T+2 補錢寬限期 | **盤中即時監控、無傳統數日追繳寬限期**：一旦 `Excess Liquidity < $0`，系統可隨時自動以市價單平倉（[IBKR 官方說明](https://www.ibkrcampus.com/campus/glossary/excess-liquidity/)） | 監控官方 `Excess Liquidity` 與本專案自訂警戒門檻（`Cushion < 15%` 黃燈、`< 10%` 紅燈；等效維持率採 `ELV ÷ MMR`） |
| **槓桿與風險衡量** | 僅看融資成數，忽略個股波動差異 | 依標的波動與集中度動態調整保證金率（如 3x ETF 高達 75%） | 導入 **Beta 加權槓桿** 與 **14 日 ATR 波幅風險係數**，拒絕拿買公債的部位邏輯去買高 $\beta$ 妖股 |
| **網格交易陷阱** | 少見原生 API 網格壓力預演 | API 下單極快，若未試算「跌穿下界買滿倉」的保證金黑洞，會在觸及停損價前先被強平 | **網格逐格跌穿模擬器**：驗證跌至破網硬停損價前是否會先觸發 `Excess Liquidity <= 0` |
| **跨幣別資金管理** | 單一台幣交割帳戶 | 多幣別保證金帳本：入金台幣/日圓不換匯直接買美股會產生**負美元融資借款 + 外幣抵押 Haircut 折價 + 股匯雙殺風險** | **FX 跨幣別水位引擎**：精算非美抵押 Haircut、融資年化利差拖累與一键 `FXCONV` 換匯平帳 |

---

## 🏗️ 四大實務操盤模組與核心公式

1. **模組 1：下單前「風控守門員」（Pre-Trade Risk Gatekeeper + 報價時效閘門 + IB `whatIfOrder`）**
   - **報價類型與交易時段閘門**：依 IBKR `Ticker.marketDataType`（`1` 即時、`2` 凍結、`3` 延遲、`4` 延遲凍結）、`ContractDetails.liquidHours` 交易時段與 `60 秒` 時效檢查；模擬帳戶 (`D` 開頭) 與真實帳戶分流管理，真實帳戶預設鎖定所有送單按鈕，並內建 `±1%` 限價偏離防呆確認。
   - **帳戶流動性緩衝率**：$\text{Cushion} = \frac{\text{EquityWithLoan} - \text{MaintMarginReq}}{\text{NetLiquidation}}$；等效維持率定義為 $\text{ELV} \div \text{MMR}$（本專案自訂指標，詳見 [SOURCES.md](./SOURCES.md)）。
   - **風險係數調整後槓桿（多頭簡化模型）**：$\text{BetaLeverage} = \frac{\sum V_i \cdot \beta_i}{\text{NetLiquidation}}$（不取絕對值以保留多空正負方向，僅加總有實際 Beta 的部位並顯示市值涵蓋率；含空頭或加權 Beta 為負時標示「超出多頭簡化模型」）。
   - **標的市場流動性與滑價模型**：計算委託金額佔 20 日均成交額比例（$\text{Order} / \text{ADV}_{20}$）與平方根市場衝擊滑價；缺資料時明確標示「無法評估」，絕不偷偷填預設值。
   - **ATR 動態停損與安全部位反推**：依 $2 \times \text{ATR}_{14}$（14 日真實波幅簡單平均）設定停損距離，滿足自訂 `Post-Trade Cushion >= 15%` 與 `單筆最大停損折損 <= 2% NLV` 反推最大安全股數。

2. **模組 2：美股動態網格 + 破網停損壓力測試（Grid Cash-Burn Simulator）**
   - 依據標的 $\text{ATR}_{14}$ 自動規劃網格上下界與破網硬停損價 $P_{\text{stop}}$，逐格計算「累積投入本金 + 未實現虧損扣減淨值 + 新增維持保證金 + 既有持倉共伴回檔」，繪製**超額流動性壓力曲線**。

3. **模組 3：持倉壓力測試與最佳化減倉器（Stress Test & De-leveraging Optimizer）**
   - **官方保證金雙公式校準**：保留單檔假設保證金率不反推竄改，壓力後維持保證金同時計算「加法基準」與「比例基準」並取較大者，使跌 `0%`、倍數 `1x` 時精確等於 IBKR 官方 `MaintMarginReq`。
   - **缺 Beta 樣本內參考上限區間**：遇不滿 24 個完整月之股票，以下限 `0.0`（假設不為負）與**樣本內參考上限 $\sigma_i / \sigma_{\text{SPY}}$**（滿 12 個月採月線標準差比，否則採 20～60 日標準差比；非未來保證）跑兩次給出區間，並以較差端警示。
   - 依**「流動性釋放效率評分（保證金釋放率 × Beta 降險貢獻 ＋ 無停損裸奔優先 － 買賣價差滑價成本）」**排出最佳減倉清單。

4. **模組 4：外匯保證金與跨幣別資金水位管理（FX & Cross-Currency Collateral）**
   - 偵測正非美現金（`TWD` / `JPY` / `EUR`）抵押借入負美元（`Negative USD Cash`）之跨幣別錯配與「美股跌 8% + 非美貨幣貶 8%」股匯雙殺風險；真實模式下缺匯率或未設定折減率／利率時如實標示「缺匯率／未設定」，不填寫死預設值。

---

## 📦 三種風險參數與部署模式說明

| 模式 | 適用情境 | 說明 |
| :--- | :--- | :--- |
| **`demo` 內建示範資料** | Streamlit Community Cloud 公開展示／離線 Demo | 僅使用內建示範資料（畫面明確標示 `示範資料`），不抓取外部免費網頁個股資料；表外代號一律回傳 `缺資料`。 |
| **`custom` 手動自訂參數** | 公開雲端試算／自訂標的與外幣折減率 | 可於側欄自由新增或覆寫任意標的之價格、Beta、ATR、ADV、價差、保證金率與外幣匯率／Haircut／年利率（標示 `自訂`）。 |
| **`live` 本機聯網計算** | 本機 `127.0.0.1` 執行 | 透過 Yahoo 已結束完整月份還原股價計算對 SPY 迴歸 Beta（不滿 24 個月時計算樣本內參考上限 $\sigma_i/\sigma_{\text{SPY}}$），僅限本機執行。 |

---

## 🚀 快速啟動步驟

### 1. 安裝環境依賴
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```

### 2. 設定環境變數（選填）
複製 `.env.example` 為 `.env`，可填入 `GEMINI_API_KEY` 或 `ANTHROPIC_API_KEY`（亦可在網頁左側欄直接輸入；**即使未填寫 API Key 或教室斷網，系統亦內建「確定性量化風控推論引擎」可完整對話與展示所有功能！**）。

### 3. 啟動互動戰情室儀表板（相容 Windows 智慧型應用程式控制）
> 💡 Windows 11「智慧型應用程式控制 (Smart App Control)」預設會封鎖無數位簽章的 `.bat` 與 `streamlit.exe` 轉發檔；請直接使用具有 Python 官方數位簽章的 `python.exe -m` 指令啟動：
```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py
```

### 4. 執行自動化單元測試
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## 🔌 真實串接盈透證券 (IBKR TWS / IB Gateway) 指引

若想在 Demo 時切換至真實 IB Paper Trading 模擬帳號：
1. 開啟並登入 **IB Trader Workstation (TWS)**（選擇 Paper Trading 模擬交易模式）。
2. 點選選單 `File (檔案)` ➔ `Global Configuration (全域設定)` ➔ `API` ➔ `Settings`。
3. 勾選 **`Enable ActiveX and Socket Clients`**，確認 **`Socket port`** 為 `7497`（若欲在戰情室測試下單，取消勾選 `Read-Only API`）。
4. 在本系統網頁左側欄選擇 **「🔌 真實串接 IB TWS / Gateway」** 並點擊連線，系統即會即時讀取真實帳務並透過 IB 原生 `whatIfOrder()` 進行保證金衝擊試算！

---

## 🎤 期末專題上台 5 分鐘黃金 Demo 腳本建議

1. **開場破題（30 秒）**：指著頂部橫幅與 **IB Cushion 緩衝錶**，向老師說明：「IBKR 不發傳統數日追繳通知，`Excess Liquidity < 0` 系統就會自動平倉，因此本系統不看價格漲跌加速度追高，而是做下單前的流動性風控守門員，且所有數字都標明資料來源。」
2. **切換【劇本 B：高槓桿科技股滿倉警戒帳戶】（1.5 分鐘）**：
   - 展示帳面雖然賺錢，但因集中持有高 $\beta$ 股（`NVDA`, `TSLA`, `TQQQ`），**Beta 加權槓桿高達 ~5x**，Cushion 僅剩紅燈邊緣！
   - 在 AI 對話框點擊快捷鍵 **「🔥 追高反例：NVDA 急拉買 450 股」** ➔ 展示 Agent 呼叫量化工具**紅燈攔截**追高單，並給出減倉建議。
   - 切到 **Tab 4（壓力測試）** ➔ 點擊 **「⚡ 一鍵執行減倉計畫」**，讓老師親眼看到頂部超額流動性與 Cushion 瞬間回升至綠燈安全區！
3. **美股網格破網實測（1.5 分鐘）**：
   - 切到 **Tab 3（美股動態網格 + 破網停損）**，將每格股數調高（如 TSLA 每格 80 股），指著 Plotly 圖表紅虛線說明：「股價還沒跌到停損價，超額流動性就先跌破 \$0 被 IB 砍在阿呆谷！」再調回 CRO 建議的安全股數展示安全曲線。
4. **跨幣別股匯雙殺與換匯平帳（1.5 分鐘）**：
   - 切換左側 **【劇本 C：借美元買美股之股匯雙殺帳戶】**，切到 **Tab 5（外匯與跨幣別水位）**，展示台灣學生最常犯的「入金台幣日圓不換匯、直接借負美元買美股」造成的 Haircut 損失與股匯雙殺，最後點擊 **「💱 一鍵執行 FXCONV 換匯平帳」** 完美收尾！
