# Bloomly：AI 行事曆規劃助理（System 2，MCP 版）

**把你的目標放進行事曆的空檔，每天告訴你做什麼，沒做到就幫你補回來。**

領域：Business Agents。要解決的痛點：

1. 大任務不知道從哪裡開始，就一直拖。
2. 課、考試、活動、作業散在不同地方，排不出時間。
3. 截止日、撞期常常到最後才發現。
4. 不在課表上的目標（例如考多益）沒人監督，就一直拖延。

## 執行

```powershell
cd "C:\輔大\大三\AI System Integration Project"
.\.venv_mcp\Scripts\python.exe task_planner\planner_web.py
# 打開 http://127.0.0.1:8000
```

LLM 使用上一層 `.env` 的 `CLOUDFLARE_ACCOUNT_ID`、`CLOUDFLARE_API_TOKEN`（與課堂範例相同）。
沒有設定金鑰時，分階段會改用內建範本，聊天與截圖辨識暫停，其他功能（排程、打勾、補排、回顧、撞期、改期協調）照常運作。
「設定 → 展示資料」可以一鍵換成展示範例（自己的資料會先備份到 `planner_data.mine.json`，隨時換回）。
舊版（v1 任務清單）的資料第一次啟動時會自動轉換：有時間的任務變成行事曆行程，沒做完的大任務變成目標，原檔留在 `planner_data.v1.json`。

## 三種資料

| | 是什麼 | 從哪裡來 | 誰能改 |
|---|---|---|---|
| **行事曆** | 固定的事：每週的課、考試、和別人約好的活動 | 截圖匯入（TimeTree、學校課表、Google 日曆…）、手動新增、跟助理說 | 只有使用者 |
| **目標** | 想完成的事：有截止日（期末報告、多益 3/1）或每週目標（每週運動 3 小時） | 目標頁、跟助理說 | 使用者 |
| **讀書時段** | 把目標排進空檔的結果，標題是「目標｜階段」 | 系統自動排（確定性演算法，不靠 LLM） | 系統；沒做到會補排 |

有截止日的目標只分 **3～5 個階段**（例如多益：單字與文法 → 聽力題型 → 閱讀題型 → 模擬考與檢討），
每個階段有日期範圍，不再拆成一堆細碎的子任務。

### 依範圍分階段、用自己的速度估時數

新增目標時可以選種類（考試／報告／其他）、填**範圍**（「Ch7–Ch12」「第三章到第七章」「L1-L10」，或用頓號分開的主題），
再選**熟不熟**（很熟 ×0.6、普通、不太熟 ×1.6）：

- 讀得出範圍時，階段直接照章節分：讀 Ch7–Ch8 → 讀 Ch9–Ch10 → 讀 Ch11–Ch12 → 考古題與模擬考 → 錯題與總複習（不需要 LLM）
- 時數＝單元數 × 每單元時數＋複習。每單元時數先找**自己過去最像的目標實際花的時間**（例如作業系統期中考），
  沒有就用同類目標的平均，再沒有才用預設值；分階段畫面會寫出「為什麼是 16 小時」
- 目標完成時，系統記下「幾個單元、實際讀了幾小時」（`history`），下一次估得更準
- 讀不出範圍時才請 LLM 想階段，LLM 沒回應再用內建範本
- 名稱裡的「作業系統」是課名，不會被當成作業；使用者選的種類優先

### 排程規則（`planner_core.plan_sessions`）

- 只排在「可讀書的時間」裡（預設平日 18:00–23:00、週末 10:00–22:00），避開行事曆上所有行程和不能讀書的日子
- 每天總時數、同一個目標每天時數都有上限；一段 30～120 分鐘
- 有截止日的目標依截止日先後分配，時數平均分散到截止前的每一週；每週目標每週補足設定時數
- 優先放在「這個目標當天還沒排、當天排得最少」的日子，所以每天都有一點，不會全擠在週末
- 排不完會在「今天」頁提醒，並說出還差幾小時、可以怎麼調整

### 監督

- **今天**：今天要讀的時段可以打勾，做完的時段會在行事曆上開一朵花
- **沒做到**：過去 7 天沒打勾的時段會出現在最上面，可以〔補排〕（補到最近的空檔）、〔其實有做〕、〔不補了〕
- **這週進度／週日回顧**：每個目標這週的目標時數與完成時數；落後時提供一鍵選項：補排、降低每週時數、延後截止日（考試類的目標日期改不了，不會建議延後）
- **目標頁**：進度條、目前在哪個階段、照現在的計畫哪天能做完

## 架構：2 個 MCP Server、6 個 Agent

```
瀏覽器 (static/index.html)  ── 今天 / 行事曆 / 目標 / 設定，右上角花語助理
   │  fetch /api/*
planner_web.py  ← Host：Starlette + 2 個 MCP Client + Cloudflare LLM
   │   Guard（規則）：判斷意圖；寫入一律變成「待確認」，發問時直接擋下
   │   Planner（LLM）：只能用 Planner 範圍內的工具
   │   Auditor（規則）：寫入前 simulate_change 試算，寫入後讀回驗證
   │   Coordinator（規則）：改期協調，跨兩個 Server 串工具
   │   Memory：每輪先 search_notes，把相關筆記當資料放進 context
   │   Importer（vision LLM＋規則）：讀截圖，只能呼叫 validate_events，不能寫入
   │  MCP (stdio)                         │  MCP (stdio)
planner_server_mcp.py                group_server_mcp.py
  30 工具、5 資源＋1 範本、3 prompt     協調訊息：2 工具、1 資源（不存任何人的資料）
   │                                     │
planner_core.py / planner_ops.py     （不存資料）
  排程、監督、優先政策、空檔、試算、驗證
```

每個 Agent 只能呼叫自己範圍內的工具（`agents.AGENT_SCOPES`，最小權限），範圍外的呼叫會被 Host 拒絕並寫進稽核紀錄。
每個請求有一個 `request_id`，同一個請求裡所有 Agent 的工具呼叫都記在 `audit_log.jsonl`，在「設定 → 稽核紀錄」可以看到。

### 為什麼用截圖匯入，而不是直接串 TimeTree 或 Google 日曆

- TimeTree 沒有開放 API，非官方匯出工具都要輸入 TimeTree 帳號密碼，把別人的密碼存在我們的系統不安全
- 很多同學根本不用 Google 日曆；學校課表也沒有 API
- 截圖每個 App 都能做：vision 模型**提議** → `validate_events` 逐筆**驗證**（時間格式、星期、重複的行程）→ 使用者**確認**後才寫入

### 撞期優先政策 v2（`planner://policy`）

兩個行程撞期時，用固定規則決定「保留誰、改誰」，不交給 LLM 猜：

1. **層級**：學校排定的課或考試 > 和別人約好的行程（有參與者）> 個人行程
2. 同層級比 **優先度**：重要 > 一般 > 可延後
3. 再比 **參與人數**：人越多越難改，保留人多的
4. 兩個都是學校排定的，或以上都一樣 → **交給使用者決定**

讀書時段是彈性的：行程一定優先，排程器會自動把讀書時段挪開。

**存檔前就檢查撞期**：新增或修改行程時，按下存檔會先呼叫 `check_event`（只讀）。
撞期的話，視窗裡直接說明撞到什麼、依政策該改哪一個，並列出附近 3 個你有空的時段：
點一個就改到那裡並存檔；也可以「照樣存」，或「先存這個，再幫另一個找新時間」。
截圖匯入的確認畫面也會標出每一筆和哪個現有行程撞期。

**不維護組員名單**：會撞期的原因很多（社團、家人、教授、打工），不可能把每個人都輸入，
別人的忙碌時段也沒人會更新。所以系統只相信**你自己的行事曆**；行程上的「一起參加的人」只是名字，
用來判斷撞期時誰比較難改、訊息要稱呼誰。要改有別人的行程時，Coordinator 會：

1. 用 `find_free_time` 從你的行事曆找出有空的時段
2. 用 `propose_reschedule` 逐一試算每個時段會不會產生新問題、要挪開幾段讀書時段，挑出 3 個方案
3. 用 `draft_reschedule_message` 寫好「請回覆你可以的編號」的訊息；手機用分享選單、電腦自動複製，**AI 不會自己送出**
4. 大家回覆後，把回覆貼回來，`tally_replies` 統計每個方案幾個人可以，一鍵改到最多人可以的時段

訊息服務（group server）連不上時會自動降級：照樣給時段方案，只是不產生訊息草稿。

### 安全設計

| 風險 | 做法 |
|---|---|
| 只是發問卻被改資料（System 1 N5） | Guard 依意圖分類；發問、陳述時不給 LLM 寫入工具，就算呼叫也會被擋下 |
| 截圖或備註藏指令（Prompt injection） | 截圖結果只能進 `validate_events`，要使用者勾選才寫入；寫入要按「確認執行」；備註在 prompt 裡用 `<<< >>>` 標成資料 |
| 對話太長忘記事情（Context loss） | 前幾輪對話只當背景；要記住的事用 `save_note`，每輪由 Memory 先查 |
| 寫入結果和預期不同 | Auditor 寫入前試算、寫入後讀回比對，不一致就標成 mismatch |
| 回覆洩漏系統指示 | 輸出檢查 `leaks_prompt`，發現就要求重答 |
| 429／網路中斷 | LLM 呼叫失敗會退避重試 1、2、4 秒；分階段改用範本；訊息服務掛掉會降級 |
| 帳號密碼與別人的資料 | 不串需要密碼的服務；不建立組員名單、不存別人的行程或忙碌時段，回覆統計完就丟（`group://privacy`） |

### MCP 介面

| 類型 | 名稱 |
|---|---|
| 讀取工具 | `get_planner_state`、`get_today`、`get_calendar`、`get_event`、`list_goals`、`weekly_review`、`check_plan`、`resolve_conflicts`、`check_event`、`find_free_time`、`get_busy_times`、`simulate_change`、`propose_reschedule`、`propose_stages`、`validate_events`、`search_notes` |
| 寫入工具 | `add_event`、`add_events`、`update_event`、`delete_event`、`add_goal`、`update_goal`、`delete_goal`、`set_goal_stages`、`mark_session`、`reschedule_missed`、`update_settings`、`save_note`、`delete_note`、`switch_dataset`（只有設定頁能用） |
| Resources | `planner://calendar`、`planner://goals`、`planner://today`、`planner://policy`、`planner://notes`、`planner://week/{week_start}` |
| Prompts | `goal_stages`（分階段）、`read_calendar_image`（讀截圖）、`planner_agent`（Planner 系統提示） |
| 訊息 Server 工具 | `draft_reschedule_message`、`tally_replies` |
| 訊息 Server Resources | `group://privacy` |

## 測試

```powershell
.\.venv_mcp\Scripts\python.exe -m unittest discover -s task_planner\tests -v
```

不需要網路或金鑰，共 64 個測試：排程規則、分階段、範圍解析與時數估算、存檔前撞期檢查、回覆統計、沒做到與補排、每週回顧（考試不建議延後）、撞期政策、空檔搜尋、
試算、截圖匯入驗證、記憶搜尋、Guard 意圖分類、Auditor 驗證、MCP 介面與展示資料，
以及 500 個隨機情境的排程性質測試（不超過每日上限、不排到過去、不跟行程重疊、截止前完成、排不完一定會警告）。
真的呼叫 LLM 的驗證腳本在 `docs/verification_tests/s2_eval.py`，結果記在根目錄的 `VERIFICATION_LOG.md`。

## 介面

手機版版面：底部分頁列「今天、行事曆、目標、設定」，右上角的花朵圖示是花語助理，每一頁都按得到。
行事曆有週／月兩種檢視；新增目標、行程、截圖匯入、改期協調都從底部滑出。

溫柔婉約的花卉風格：霧玫瑰、鼠尾草綠、淡紫與香檳色，標題用 Noto Serif TC。所有插圖都是手繪花草線稿 SVG，
做完的讀書時段會在行事曆上開花。會遵守系統的「減少動態效果」設定，設定頁也有開關可以手動切換。
