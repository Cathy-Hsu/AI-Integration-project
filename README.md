# 小日子任務簿：AI 任務規劃與截止日期檢查助理

AI Language Model System Integration（2026 秋）課程專案。領域：Business Agents。

輸入報告、作業、考試準備等有截止日的任務，再放進課表、活動等固定行程，
AI 會拆解步驟、在空檔排出每週／每月計畫，並檢查截止日、先後順序和撞期。

專案裡有兩個版本，對應課程的 Dual-Process 流程：

| 資料夾 | 版本 | 做法 | 網址 |
|---|---|---|---|
| [`task_planner_s1/`](task_planner_s1/) | **System 1**（期中） | 只用一個 LLM + prompt，沒有 MCP、沒有驗證，用來找出純 LLM 的缺陷 | http://127.0.0.1:8001 |
| [`task_planner/`](task_planner/) | **System 2**（期末） | MCP Server 包住排程與檢查邏輯，LLM 只能透過工具讀寫資料 | http://127.0.0.1:8000 |

各自的細節請看資料夾裡的 README。目前課表、活動、圖片匯入課表和月檢視只在 System 1 有，System 2 之後會補上。

## 事前準備

- 這個 repo 是 **Private**：請先請 repo 擁有者在 *Settings → Collaborators* 邀請你的 GitHub 帳號，接受邀請後才能下載。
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
| 任務、課表、設定 | 瀏覽器的 localStorage（換瀏覽器就看不到） | `task_planner/planner_data.json` |
| AI 呼叫紀錄 | `task_planner_s1/s1_log.jsonl` | 終端機輸出 |

兩個資料檔都只存在你自己的電腦，已排除在 Git 之外。每個人用自己的金鑰，資料和 AI 費用都各自獨立，不會互相影響。

## 專案結構

```
.
├── task_planner_s1/          System 1：純 LLM 原型
│   ├── s1_web.py             Starlette 伺服器 + prompt + Cloudflare 呼叫
│   └── static/index.html     手機版介面（任務、行事曆、檢查、助理、設定）
├── task_planner/             System 2：MCP 架構
│   ├── planner_web.py        Host：網頁 + MCP Client + LLM 工具呼叫迴圈
│   ├── planner_server_mcp.py MCP Server：12 個工具
│   ├── planner_core.py       排程與檢查的純邏輯
│   └── static/index.html     介面
├── requirements.txt          課程提供的套件清單
├── requirements-app.txt      本專案要裝的（課程套件 + openai）
└── .env.example              金鑰設定範本
```
