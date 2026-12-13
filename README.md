# Bloomly：AI 行事曆規劃助理

AI Language Model System Integration（2026 秋）課程專案。領域：Business Agents。

**把你的目標放進行事曆的空檔，每天告訴你做什麼，沒做到就幫你補回來。**

截圖匯入課表或 TimeTree 等行事曆，再告訴 Bloomly 你的目標（期末報告、多益 3/1、每週運動 3 小時），
它會分成 3～5 個階段、排進空檔；每天列出要做的事，沒做到一鍵補排，每週回顧進度，新增行程時當場告訴你撞到什麼、誰該讓，需要改期就從你的空檔挑時段、寫好訊息讓對方選。

專案裡有兩個版本，對應課程的 Dual-Process 流程：

| 資料夾 | 版本 | 做法 | 網址 |
|---|---|---|---|
| [`task_planner_s1/`](task_planner_s1/) | **System 1**（期中） | 只用一個 LLM + prompt，沒有 MCP、沒有驗證，用來找出純 LLM 的缺陷 | http://127.0.0.1:8001 |
| [`task_planner/`](task_planner/) | **System 2**（期末） | 2 個 MCP Server + 6 個 Agent（Planner、Guard、Auditor、Coordinator、Memory、Importer）；目標分階段排進空檔、每天監督、沒做到補排，寫入要使用者確認，存檔前就檢查撞期，依優先政策產生改期方案和請對方選時段的 LINE 訊息 | http://127.0.0.1:8000 |

各自的細節請看資料夾裡的 README。System 1 的缺陷和 System 2 修正前後的數據記在 [`VERIFICATION_LOG.md`](VERIFICATION_LOG.md)。

## 團隊分工

| 成員 | 負責模組 | 主要檔案 |
|---|---|---|
| （姓名） | MCP Planner Server、排程與監督邏輯、優先政策 | `task_planner/planner_server_mcp.py`、`planner_core.py`、`planner_ops.py` |
| （姓名） | Multi-agent Host（Guard、Auditor、Coordinator、Memory、Importer）、截圖匯入、稽核紀錄 | `task_planner/planner_web.py`、`agents.py` |
| （姓名） | 協調訊息 Server（訊息草稿、回覆統計）、LINE 分享、改期流程 | `task_planner/group_server_mcp.py` |
| （姓名） | 介面、System 1 原型、驗證與測試 | `task_planner/static/`、`task_planner_s1/`、`docs/`、`task_planner/tests/` |

## 事前準備

- **Python 3.10**：從 [python.org](https://www.python.org/downloads/) 安裝，安裝時勾選「Add Python to PATH」。
- **Git**：從 [git-scm.com](https://git-scm.com/) 安裝。
- VS Code（選用，有的話比較方便）。

## 安裝

```powershell
git clone https://github.com/Cathy-Hsu/AI-Integration-project.git
cd AI-Integration-project

# 建立並啟用虛擬環境
py -3.10 -m venv .venv_mcp
.venv_mcp\Scripts\activate          # macOS / Linux：source .venv_mcp/bin/activate

# 安裝套件
pip install -r requirements-app.txt
```

## 設定自己的 AI 金鑰

本專案用 **Cloudflare Workers AI**（Llama 3.3 70B；課表圖片辨識用 Llama 4 Scout）。每個人請用自己的帳號，費用和額度各自計算。

1. 到 [Cloudflare](https://dash.cloudflare.com/) 註冊並登入。
2. **Account ID**：在 Cloudflare 主控台首頁（或 Workers AI 頁面）可以找到，也會出現在網址列裡。
3. **API Token**：右上角頭像 → *My Profile* → *API Tokens* → *Create Token*，選 **Workers AI** 範本建立，複製產生的 token。
4. 把專案根目錄的 `.env.example` 複製一份改名成 `.env`，填入：

```
CLOUDFLARE_ACCOUNT_ID=你的 Account ID
CLOUDFLARE_API_TOKEN=你的 API Token
```

> ⚠️ `.env` 已經寫在 `.gitignore` 裡，**不要**把它上傳或傳給別人。

Workers AI 有免費額度，一般測試用量通常夠用，實際額度與計價以 Cloudflare 官網為準。

## 執行

```powershell
# System 1（期中，純 LLM）
python task_planner_s1\s1_web.py      # 會自動打開 http://127.0.0.1:8001

# System 2（期末，MCP）
python task_planner\planner_web.py    # 打開 http://127.0.0.1:8000
```

在 VS Code 裡也可以打開這兩個 `.py` 檔直接按 ▶ 執行（先在右下角選 `.venv_mcp` 的 Python）。
停止伺服器：在終端機按 `Ctrl+C`。修改 `.py` 檔後要重新執行才會生效。

## 常見問題

| 狀況 | 解法 |
|---|---|
| `activate` 時出現「因為這個系統上已停用指令碼執行」 | 先執行 `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`，再重新 activate |
| `py` 指令找不到 | Python 沒裝好或沒勾 PATH，重新安裝 Python 3.10 |
| 網頁顯示「尚未設定 AI 金鑰」 | `.env` 要放在專案最外層，檔名不能變成 `.env.txt` |
| 「今天的 Cloudflare 免費額度已經用完」 | 每個帳號每天有上限，隔天會重置 |
| 在 VS Code 按 ▶ 卻說找不到套件 | 右下角的 Python 直譯器要選 `.venv_mcp` 那一個 |
| 用 macOS | 建立環境改用 `python3.10 -m venv .venv_mcp`，啟用改用 `source .venv_mcp/bin/activate` |

## 資料存在哪裡

| | System 1 | System 2 |
|---|---|---|
| 行事曆、目標、讀書時段、設定 | 瀏覽器的 localStorage（換瀏覽器就看不到） | `task_planner/planner_data.json` |
| AI 呼叫紀錄 | `task_planner_s1/s1_log.jsonl` | `task_planner/audit_log.jsonl`（每個請求一個 request_id） |

兩個資料檔都只存在你自己的電腦，已排除在 Git 之外。每個人用自己的金鑰，資料和 AI 費用都各自獨立，不會互相影響。

## 專案結構

```
.
├── task_planner_s1/          System 1：純 LLM 原型
│   ├── s1_web.py             Starlette 伺服器 + prompt + Cloudflare 呼叫
│   └── static/index.html     手機版介面（任務、行事曆、檢查、助理、設定）
├── task_planner/             System 2：MCP 架構
│   ├── planner_web.py        Host：網頁 + 2 個 MCP Client + LLM 工具呼叫迴圈
│   ├── agents.py             Guard、Auditor、Coordinator、工具範圍、稽核紀錄
│   ├── planner_server_mcp.py MCP Server「Planner」：36 個工具、5 個資源與 1 個資源範本、3 個提示詞
│   ├── group_server_mcp.py   MCP Server「協調訊息」：2 工具、1 資源（不存資料）
│   ├── planner_core.py       排程、監督（進度、沒做到、每週回顧）、檢查、優先政策、空檔、筆記搜尋
│   ├── planner_ops.py        新增／修改／補排／試算／截圖驗證／改期方案
│   ├── tests/                自動化測試（unittest）
│   └── static/index.html     介面（今天、行事曆、目標、設定、花語助理）
├── docs/                     System 1 驗證紀錄、測試腳本與原始結果
├── VERIFICATION_LOG.md       System 1 缺陷與 System 2 修正前後比較
├── requirements.txt          課程提供的套件清單
├── requirements-app.txt      本專案要裝的（課程套件 + openai）
└── .env.example              金鑰設定範本
```
