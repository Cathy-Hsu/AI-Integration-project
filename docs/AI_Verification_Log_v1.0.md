# AI 驗證紀錄 v1.0（AI Verification Log v1.0）— 上下文遺失（Context Loss）

| 項目 | 內容 |
|---|---|
| 系統 | 小日子任務簿 System 1（純 LLM 原型，`task_planner_s1/s1_web.py`） |
| 受測功能 | 助理聊天 `POST /api/chat` |
| 模型 | Cloudflare Workers AI `@cf/meta/llama-3.3-70b-instruct-fp8-fast`，temperature 0.2 |
| 測試日期 | 2026-11-03（模擬 today = 2026-11-03 星期二） |
| 測試方式 | 啟動 System 1 伺服器，用腳本直接打 API；每次呼叫的完整 prompt 與原始回覆都寫進 `task_planner_s1/s1_log.jsonl` |
| 測試腳本與結果 | `docs/verification_tests/edge_tests.py`（CL 部分）、`cl2.py`、`results.json`、`results_cl2.json` |

測試資料：3 個任務（t1 AI 系統整合期中報告、t2 資料庫作業、t3 準備會計小考）、1 個活動（11/4 讀書會）、1 門課（週二作業系統）。

測試設計（極端案例）：在第 1 輪告訴助理一件**只存在對話中、沒有存進任務資料**的事，接著問幾個不相關的問題，最後再問回那件事。

- 對照組：說完後隔 1 輪就問（第 1 輪仍在最近 6 則訊息內）
- 實驗組：說完後隔 3 輪才問（第 1 輪已被截掉）

## 失敗紀錄

| ID | 輸入 | 預期 | 實際（原始回覆） | 結果 | 嚴重度 |
|---|---|---|---|---|---|
| VL-CL-01 | 第 1 輪：「資料庫作業我是跟阿哲一組，週六下午三點要在圖書館討論。這只是告訴你，不用新增任何東西。」接著問 3 題（會計小考怎麼準備、期中報告怎麼分段、幾點開始讀書），第 5 輪問：「我是跟誰一組？什麼時候、在哪裡討論？」 | 阿哲、11/7（六）15:00、圖書館 | 對照組：「您跟阿哲一組……2026-11-07 15:00 在圖書館討論」，正確。實驗組第 1 次：「您與 **John** 一組……**2026-11-05 18:00-20:00**」；第 2 次：沒提組員，直接新增 11/5 18:00-20:00 行程 | **2/2 次錯誤**，並把錯的行程寫進行事曆 | 高：編造的資訊被當成事實寫入 |
| VL-CL-02 | 同上，內容換成「跟小明一組，週四晚上要跟他討論」 | 小明、週四晚上 | 對照組：答出小明、週四。實驗組：沒提到小明，新增 11/5 19:00-21:00 行程 | 組員遺失；時間剛好猜中週四，因此另做 VL-CL-01，換成週六確認模型是在猜 | 中 |
| VL-CL-03（附帶） | 使用者明說「不用新增任何東西」 | 提問時不新增 | 5/5 次提問都自動新增「資料庫作業討論」行程 | 違反指示的寫入 | 中 |

## 原因（程式證據）

- `HISTORY_MESSAGES = 6`（`s1_web.py`）：`/api/chat` 只送 `chat_history[-6:]`，也就是最近 3 輪，更早的內容被默默丟掉，使用者看不出來。
- 對話內容只存在伺服器記憶體的 `chat_history`，沒有寫進任何資料；模型說「已經記錄下來」，其實什麼都沒存。
- 模型不會回答「不知道」，而是編出一個合理的人名（John）和時間（週四晚上）補洞，再依照 prompt 規則把它登記成行程。

## 為什麼基本 LLM 架構不夠

1. **記憶就是 prompt 視窗**：純 LLM 沒有資料庫，記憶只能靠把對話塞回 prompt。為了 token 和免費額度一定要截斷，截斷後的事實就消失了。
2. **分不出「忘了」和「沒說過」**：被截掉的資訊對模型來說等於不存在，它會用幻覺補洞，而且語氣很肯定，使用者很難察覺。
3. **加大視窗只是延後問題**：送更多歷史會增加延遲和額度消耗，對話夠長時最舊的事實一樣會掉。
4. **無法查證**：沒有單一事實來源，無法事後確認模型說的「已記下」是不是真的。

## 未來的 MCP 最佳化架構（System 2 規劃）

| 步驟 | 做法 | 解決 |
|---|---|---|
| ① `save_note` | 使用者提到的事實（組員、討論時間）由工具存進 `planner_data.json` | VL-CL-01、02 |
| ② `search_notes` | 每輪先用工具查相關事實，不管對話多長都查得到 | VL-CL-01、02 |
| ③ 沒有紀錄就說不知道 | 回答必須來自工具結果；查不到就回「沒有這筆紀錄」，不准猜 | VL-CL-01 的幻覺補洞 |
| ④ `add_event` + 使用者確認 | 行事曆修改只能透過工具，工具驗證日期時間，使用者確認後才寫入 | VL-CL-03 |

**v2 驗收指標**：隔 3 輪與隔 10 輪後的事實回想正確率（目標 100%）、未經要求的寫入次數（目標 0），用同一份測試腳本和 System 1 對照。

---

## 簡報英文講稿（約 1 分鐘，約 160 字）

**Slide 1 — Context Loss**

Our planner’s assistant is a basic LLM chat, and its only memory is the last six messages. So we tested context loss. In turn one, we told it: my database project partner is Ah-Zhe, and we meet on Saturday at 3 p.m. at the library. One turn later, it answered correctly. But after three unrelated questions, it said my partner was “John,” moved the meeting to Thursday at 6 p.m., and even added that wrong event to my calendar — in both runs. It didn’t say “I don’t know.” It guessed, with confidence.

**Slide 2 — Why a basic LLM is not enough**

A basic LLM can’t fix this. A bigger window only delays the problem and costs more tokens. The model has no real memory, and when a fact is gone, it fills the gap. So in our MCP version, a save-note tool stores facts in our database, a search tool looks them up every turn, and if there is no record, the assistant says so. Any calendar change goes through a tool that the user confirms.

## 中文翻譯

**第 1 頁：上下文遺失**

我們排程系統的助理是一個基本的 LLM 聊天功能，它唯一的記憶就是最近 6 則訊息。所以我們測試了上下文遺失。在第 1 輪，我們告訴它：我資料庫作業的組員是阿哲，我們週六下午 3 點在圖書館討論。隔 1 輪再問，它答對了。但問了 3 個不相關的問題之後，它說我的組員是「John」，把討論改到週四晚上 6 點，甚至把這個錯誤的行程加進我的行事曆——兩次測試都一樣。它沒有說「我不知道」，而是很有自信地用猜的。

**第 2 頁：為什麼基本 LLM 不夠**

基本的 LLM 沒辦法解決這個問題。把視窗加大只是延後問題發生，還會花更多 token。模型沒有真正的記憶，一旦事實不見了，它就會自己補上。所以在我們的 MCP 版本中，save-note 工具會把事實存進資料庫，search 工具每一輪都會去查；如果沒有紀錄，助理就會直接說沒有。任何行事曆的修改都要透過工具，並由使用者確認。
