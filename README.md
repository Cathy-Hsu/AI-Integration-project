# Bloomly：AI 行事曆規劃助理

AI Language Model System Integration（2026 秋）Group 08 · 領域：Business Agents

## 專題簡介與核心痛點

**目標使用者**：同時要兼顧上課、社團、打工和考試的大學生。

Bloomly 把使用者的目標（期末報告、多益考試、每週運動 3 小時）分成 3～5 個階段，排進行事曆的空檔；每天列出要做的事，沒做到就幫你補排，新增行程時當場告訴你撞到什麼、誰該讓。

| 現在的行事曆 App | Bloomly |
|---|---|
| 只記錄時間 | 把目標拆成階段 |
| 空檔要自己找 | 自動把目標排進空檔 |
| 新增行程後要自己重排 | 自動重排，並說明挪動了哪些時段 |
| 沒人檢查進度 | 每天確認進度，沒做到就補排 |

## MCP 模組架構說明

![Bloomly MCP 系統架構](docs/architecture.png)

| 模組 | 檔案 | 說明 |
|---|---|---|
| Web Host（MCP Client） | `src/task_planner/planner_web.py` | 手機版網頁與 `/api/*`；用 stdio 連接兩個 MCP Server（Planner Client、Messages Client），每個請求留下稽核紀錄 |
| Agent 協調 | `src/task_planner/agents.py` | **Guard**：判斷意圖，單純發問時擋下寫入<br>**Planner（LLM）**：對話並呼叫限定範圍的工具<br>**Auditor**：寫入前試算、寫入後讀回驗證<br>**Coordinator**：找可改期的時段、產生 LINE 訊息<br>**Memory**：查詢已存的筆記<br>**Importer（Vision）**：讀截圖並逐筆驗證 |
| Planner MCP Server（每位使用者一個） | `src/task_planner/planner_server_mcp.py` | 38 個工具、5 個資源、1 個資源範本、3 個提示詞，例如工具 `simulate_change`、資源 `planner://policy` |
| 排程與檢查核心 | `src/task_planner/planner_core.py`、`planner_ops.py` | 排程、撞期與截止檢查都由程式計算，不交給 LLM |
| Messages MCP Server（共用） | `src/task_planner/group_server_mcp.py` | 2 個工具、1 個資源：LINE 改期訊息草稿、回覆統計、`group://privacy` |
| 雲端模式 | `src/task_planner/cloud.py`、`supabase_schema.sql` | Supabase：Host 負責登入、稽核紀錄與 AI 用量；Planner Server 存取 Postgres 的規劃資料 |
| 外部 AI API | — | Cloudflare Workers AI：Llama 3.3 70B（對話與規劃）、Llama 4 Scout（截圖匯入）；額度用完時改用 ATP 備援 |

**透過聊天新增行程的流程**：Guard 判斷意圖 → Planner 提出變更 → Auditor 試算 → 使用者確認 → Planner Server 存檔 → Auditor 驗證存檔結果。

`src/task_planner_s1/` 是 System 1（只用一個 LLM 加上 prompt，沒有 MCP），作為 [`VERIFICATION_LOG.md`](VERIFICATION_LOG.md) 修正前的對照組。

## 環境安裝與執行步驟

需要 **Python 3.10** 與 **Git**。

**1. 下載專案並安裝套件**

```powershell
git clone https://github.com/Cathy-Hsu/AI-Integration-project.git
cd AI-Integration-project
py -3.10 -m venv .venv_mcp
.venv_mcp\Scripts\activate
pip install -r requirements-app.txt
```

macOS／Linux 改用 `python3.10 -m venv .venv_mcp` 與 `source .venv_mcp/bin/activate`。

**2. 設定金鑰**

把 `.env.example` 複製成 `.env`，至少填入 Cloudflare 的 `CLOUDFLARE_ACCOUNT_ID` 與 `CLOUDFLARE_API_TOKEN`（Cloudflare 主控台 → My Profile → API Tokens → 選 Workers AI 範本）。
Supabase 三個值都填了才會啟用雲端登入（需先在 Supabase 執行 `src/task_planner/supabase_schema.sql`）；沒填就是本機單人模式。

> `.env` 已列在 `.gitignore`，不會上傳到 GitHub。

**3. 執行**

```powershell
python src\task_planner\planner_web.py      # System 2（MCP）：http://127.0.0.1:8000
python src\task_planner_s1\s1_web.py        # System 1（對照組）：http://127.0.0.1:8001
```

## 部署到 Render Free

1. 若 Supabase 還沒初始化，在 Supabase SQL Editor 執行 [`supabase_schema.sql`](src/task_planner/supabase_schema.sql)。Render 上的 Bloomly 需要 Supabase 登入，才能讓每個帳號使用自己的資料。
2. 把含有 [`render.yaml`](render.yaml) 的分支推到 GitHub。在 [Render Dashboard](https://dashboard.render.com/) 選 **New → Blueprint**，連結這個 repo 和分支。確認預覽只建立 `bloomly` 這個 **Free** Web Service。如果帳號出現信用卡驗證畫面，可先停止建立流程。
3. 在 Render 填入 `SUPABASE_URL`、`SUPABASE_PUBLISHABLE_KEY`、`SUPABASE_SECRET_KEY`，以及 AI 功能用的 `CLOUDFLARE_ACCOUNT_ID` 和 `CLOUDFLARE_API_TOKEN`。如有需要，可在服務的 **Environment** 加入 `ADMIN_EMAILS` 和 `ATP_API_KEY`。金鑰只填在 Render 的環境變數，請勿提交 `.env`。
4. 部署成功後，開啟 Render 提供的 HTTPS 網址，測試登入、儲存一筆行程和 AI 對話。免費服務約 15 分鐘無流量會休眠，首次喚醒約需一分鐘。 [Render 免費方案](https://render.com/docs/free)

Blueprint 使用新加坡區域、Python 3.12 和台北時區。為了配合免費方案的記憶體，使用者的 Planner MCP 程序池預設保留 3 個程序，其他使用者再次操作時會按需啟動。

## 組員分工貢獻表

| 成員 | 負責內容 | 主要檔案 | 貢獻比例 |
|---|---|---|---|
| 黃品蓁 | 問題定義與目標使用者（Problem & Target User）、核心痛點與系統 KPI、介面與使用流程設計 | `src/task_planner/static/`、`README.md` | 20% |
| 蘇姵瑾 | System 1 原型、System 1 缺陷診斷（AI Flaw Diagnosis）、修正前後驗證與自動化測試 | `src/task_planner_s1/`、`src/task_planner/tests/`、`VERIFICATION_LOG.md` | 20% |
| 高伃嫻 | System 1 缺陷診斷（AI Flaw Diagnosis）、System 2 MCP 架構設計與架構圖、Messages MCP Server | `src/task_planner/group_server_mcp.py`、`docs/architecture.png` | 20% |
| 許祐惠 | MCP 架構、Planner MCP Server（工具、資源、提示詞）、排程與檢查核心 | `src/task_planner/planner_server_mcp.py`、`planner_core.py`、`planner_ops.py` | 20% |
| 徐子晴 | 專案統籌、Web Host 與 Agent 協調（Guard、Auditor、Coordinator、Memory、Importer）、Supabase 雲端模式與資安 | `src/task_planner/planner_web.py`、`agents.py`、`cloud.py`、`security.py` | 20% |
