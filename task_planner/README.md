# 小日子任務簿：AI 任務規劃與截止日期檢查助理

領域：Business Agents。使用者輸入報告、考試、活動等任務，AI 拆解步驟並安排時程，再透過 MCP 工具檢查截止日、依賴與時間衝突。

## 執行

```powershell
cd "C:\輔大\大三\AI System Integration Project"
.\.venv_mcp\Scripts\python.exe task_planner\planner_web.py
# 打開 http://127.0.0.1:8000
```

LLM 使用上一層 `.env` 的 `CLOUDFLARE_ACCOUNT_ID`、`CLOUDFLARE_API_TOKEN`（與課堂範例相同）。
沒有設定金鑰時，拆解會改用內建範本，聊天功能則會暫停，其他功能照常運作。
刪除 `planner_data.json` 可以把資料重設回範例任務。

## 架構

```
瀏覽器 (static/index.html)
   │  fetch /api/*
planner_web.py   ← Host：Starlette + MCP Client + Cloudflare LLM（拆解、工具呼叫迴圈）
   │  MCP (stdio)
planner_server_mcp.py ← MCP Server：12 個工具，資料存在 planner_data.json
   │
planner_core.py  ← 純邏輯：拆解範本、EDF 排程、三種檢查
```

| 功能 | 做法 |
|---|---|
| 拆解任務 | LLM 產生 JSON 步驟，再交給 `suggest_breakdown` 正規化並配上里程碑截止日；LLM 失敗時改用範本 |
| 每週規劃 | `build_schedule`：依每日可用時數，以「最早截止優先」排程，同時遵守依賴順序和單一任務每日上限 |
| 截止檢查 | 逾期、3 天內到期、預計完成日晚於截止日、緩衝不足、子任務截止日晚於上層任務 |
| 依賴檢查 | 不存在的前置任務、依賴自己、循環依賴、前置任務截止日比較晚、前置任務拖累後續 |
| 衝突檢查 | 固定行程時間重疊、行程落在不可用日、截止日撞期、截止前累積工時超過可用時數 |
| 修改後重排 | 每個修改工具執行後都會重新計算排程與檢查（UI 表單或聊天都可以觸發） |

MCP 工具：`get_planner_state`、`list_tasks`、`get_weekly_plan`、`check_deadlines`、`check_dependencies`、
`check_conflicts`、`suggest_breakdown`、`add_task`、`update_task`、`delete_task`、`set_subtasks`、`update_settings`

## 介面

手機版版面：底部分頁列切換「任務、週曆、檢查、小熊、設定」五個分頁（網址 `#tasks`、`#week`…，手機返回鍵可回上一個分頁）。
新增任務與編輯、拆解視窗在手機上會從底部滑出；週曆是一排 7 天，點某天會在下方列出當天行程。

溫柔婉約的花卉風格：霧玫瑰、鼠尾草綠、淡紫與香檳色，標題用 Noto Serif TC。所有插圖都是手繪花草線稿 SVG（花瓶、花束、花苞、葉子），花朵會輕輕搖曳、花瓣緩緩飄落。
會遵守系統的「減少動態效果」設定，頁首也有開關可以手動切換。
