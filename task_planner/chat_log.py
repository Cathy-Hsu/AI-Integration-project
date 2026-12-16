"""聊天紀錄：讓使用者重新整理、換裝置、伺服器重開後還看得到之前的對話，方便追溯。

只是存資料，不會多用 AI：送給 LLM 的背景仍然只取最近 HISTORY_MESSAGES 則（每則截 200 字）。
保留最近 KEEP 則、DAYS 天內；使用者可以在設定頁一鍵清除。

- ChatLog：介面＋記憶體版（自動測試、沒有資料檔時用）
- FileChatLog：本機模式，存成 JSON Lines（資料檔旁邊的 chat_log.jsonl）
- SupabaseChatLog：雲端模式，存在 chat_log 表（RLS、只有後端能讀寫，一律帶 user_id 篩選）
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

KEEP = 200   # 最多保留幾則
DAYS = 30    # 最多保留幾天
TEXT_MAX = 2000


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def entry(role: str, text: str) -> dict[str, Any]:
    if role not in ("user", "bot"):
        raise ValueError("role 必須是 user 或 bot")
    return {"role": role, "text": str(text or "")[:TEXT_MAX], "time": now()}


def fresh(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只留 DAYS 天內、最近 KEEP 則。"""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=DAYS)).isoformat(timespec="seconds")
    return [e for e in items if str(e.get("time", "")) >= cutoff][-KEEP:]


class ChatLog:
    """記憶體版：重開就沒了。子類別覆寫 _write／load／_clear 就能換儲存方式。"""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, role: str, text: str) -> None:
        if not str(text or "").strip():
            return
        e = entry(role, text)
        self.items = fresh(self.items + [e])
        self._write(e)

    def _write(self, e: dict[str, Any]) -> None:
        pass

    async def load(self) -> list[dict[str, Any]]:
        self.items = fresh(self.items)
        return list(self.items)

    async def clear(self) -> None:
        self.items = []
        await self._clear()

    async def _clear(self) -> None:
        pass

    def background(self, n: int) -> list[dict[str, str]]:
        """給 LLM 的背景（PlannerHost.chat_history 的格式）：最近 n 則。"""
        return [{"role": "user" if e["role"] == "user" else "assistant", "content": e["text"][:1000]}
                for e in self.items[-n:]]


class FileChatLog(ChatLog):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = Path(path)
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
            self.items = fresh([json.loads(x) for x in lines if x.strip()])
        except (OSError, ValueError):
            self.items = []

    def _write(self, e: dict[str, Any]) -> None:
        try:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
            if len(self.items) >= KEEP:  # 檔案太長就整理一次（只留 fresh 的部分）
                self.path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in self.items),
                                     encoding="utf-8")
        except OSError as exc:
            print(f"[chat_log] 寫入失敗（{type(exc).__name__}），這則只留在記憶體")

    async def _clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


class SupabaseChatLog(ChatLog):
    """雲端模式。寫入在背景進行，不拖慢回覆；表不存在或連線失敗時只印訊息，聊天照常。"""

    def __init__(self, user_id: str, url: str, headers: dict[str, str]) -> None:
        super().__init__()
        self.user_id, self.url, self.headers = user_id, url.rstrip("/") + "/rest/v1/chat_log", headers
        self.tasks: set[asyncio.Task] = set()

    def _write(self, e: dict[str, Any]) -> None:
        try:
            task = asyncio.get_running_loop().create_task(self._post(e))
        except RuntimeError:
            return
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _post(self, e: dict[str, Any]) -> None:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(self.url, headers={**self.headers, "Prefer": "return=minimal"},
                                      json={"user_id": self.user_id, "role": e["role"], "text": e["text"],
                                            "created_at": e["time"]})
                r.raise_for_status()
        except Exception as exc:
            print(f"[chat_log] 寫入 Supabase 失敗（{type(exc).__name__}）")

    async def load(self) -> list[dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=DAYS)).isoformat(timespec="seconds")
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                # 順便刪掉超過保留天數的舊紀錄
                await client.delete(self.url, headers=self.headers,
                                    params={"user_id": f"eq.{self.user_id}", "created_at": f"lt.{cutoff}"})
                r = await client.get(self.url, headers=self.headers, params={
                    "user_id": f"eq.{self.user_id}", "created_at": f"gte.{cutoff}", "order": "created_at.desc",
                    "limit": str(KEEP), "select": "role,text,created_at"})
                r.raise_for_status()
            self.items = [{"role": x["role"], "text": x["text"], "time": x["created_at"][:19]} for x in reversed(r.json())]
        except Exception as exc:
            print(f"[chat_log] 讀取 Supabase 失敗（{type(exc).__name__}），先顯示這次開機後的對話")
        return await super().load()

    async def _clear(self) -> None:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.delete(self.url, headers=self.headers, params={"user_id": f"eq.{self.user_id}"})
                r.raise_for_status()
        except Exception as exc:
            print(f"[chat_log] 清除 Supabase 失敗（{type(exc).__name__}）")
