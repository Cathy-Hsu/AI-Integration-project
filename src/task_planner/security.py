"""Host 端的防濫用措施（對應 W9 代理人系統安全、W10 效能：限流、預算、異常偵測、優雅降級）。

LLM 每呼叫一次都要花 token（錢），所以「被人狂按、被別的網站偷打、被迴圈卡住」都會燒掉額度。這裡分四層擋：

1. 來源檢查（RequestGuard）：只接受本機網址（Host 必須是 127.0.0.1／localhost，防 DNS rebinding）；
   部署到雲端時，用 ALLOWED_HOSTS 加上自己的網域（例如 bloomly.onrender.com），其他網域一樣擋；
   POST 必須是 JSON，且 Origin 要是自己 → 其他網站的網頁不能偷偷叫你的 API 燒 token（CSRF）。
   請求內容有大小上限（截圖 9 MB，其他 64 KB）。
2. 頻率限制（LlmBudget.check）：每分鐘最多幾次 LLM 呼叫、同一時間只處理一個 AI 請求（連按不會排隊燒 token）；
   10 秒內爆量就冷卻 60 秒（異常偵測）。
3. 每日預算：每天最多幾次呼叫、最多多少 token；用完就降級（排程、打勾、回報、報告照常，只有 AI 暫停到明天）。
4. 每次呼叫都有 max_tokens 上限；相同的截圖、相同的報告不重複呼叫（快取）。
所有被擋下的請求都寫進稽核紀錄。上限可以用 .env 調整（見 README）。
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from collections import deque
from datetime import date
from pathlib import Path
from typing import Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, default)))
    except ValueError:
        return default


class BudgetExceeded(Exception):
    """AI 額度或頻率超過上限。message 是要給使用者看的話。"""


class LlmBudget:
    def __init__(self, per_minute: int | None = None, per_day: int | None = None, tokens_per_day: int | None = None,
                 burst: int = 5, burst_window: float = 10.0, cooldown: float = 60.0, clock=time.monotonic,
                 usage_path: Path | None = None, store: Any = None):
        self.per_minute = per_minute if per_minute is not None else _env_int("LLM_PER_MINUTE", 20)
        self.per_day = per_day if per_day is not None else _env_int("LLM_CALLS_PER_DAY", 200)
        self.tokens_per_day = tokens_per_day if tokens_per_day is not None else _env_int("LLM_TOKENS_PER_DAY", 300_000)
        self.burst, self.burst_window, self.cooldown = burst, burst_window, cooldown
        self.clock = clock
        self.recent: deque[float] = deque()      # 最近的「AI 請求」時間（使用者按下去的次數）
        self.calls: deque[float] = deque()       # 最近一分鐘的 LLM 呼叫
        self.blocked_until = 0.0
        self.day = date.today().isoformat()
        self.blocked = 0
        self.busy = asyncio.Lock()
        self.store = store  # 雲端模式：cloud.UsageStore（存在 Supabase）；本機模式：下面的 sqlite
        self._usage = sqlite3.connect(usage_path if usage_path is not None else ":memory:")
        self._usage.execute("""CREATE TABLE IF NOT EXISTS daily_usage (
            day TEXT PRIMARY KEY, calls INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0,
            earlier_usage_missing INTEGER NOT NULL DEFAULT 0
        )""")

    def close(self) -> None:
        self._usage.close()

    def _totals(self, day: str) -> tuple[int, int, int]:
        if self.store:
            return (*self.store.totals("global", day), 0)
        return self._usage.execute(
            "SELECT calls, tokens, earlier_usage_missing FROM daily_usage WHERE day = ?", (day,)
        ).fetchone() or (0, 0, 0)

    @property
    def day_calls(self) -> int:
        return self._totals(date.today().isoformat())[0]

    @property
    def day_tokens(self) -> int:
        return self._totals(date.today().isoformat())[1]

    def _roll_day(self) -> None:
        today = date.today().isoformat()
        if today != self.day:
            self.day, self.blocked = today, 0

    def admit(self) -> None:
        """使用者送出一個會用到 AI 的請求時呼叫：爆量偵測＋冷卻。"""
        self._roll_day()
        now = self.clock()
        if now < self.blocked_until:
            self.blocked += 1
            raise BudgetExceeded(f"AI 請求太頻繁，先休息 {int(self.blocked_until - now) + 1} 秒再試。")
        while self.recent and now - self.recent[0] > self.burst_window:
            self.recent.popleft()
        self.recent.append(now)
        if len(self.recent) > self.burst:
            self.blocked_until = now + self.cooldown
            self.recent.clear()
            self.blocked += 1
            raise BudgetExceeded(f"{int(self.burst_window)} 秒內按了太多次，AI 暫停 {int(self.cooldown)} 秒（防止誤觸燒掉額度）。")

    def check(self) -> str:
        """每一次真的要呼叫 LLM 之前：每分鐘次數、每日次數、每日 token。"""
        self._roll_day()
        now = self.clock()
        while self.calls and now - self.calls[0] > 60:
            self.calls.popleft()
        if self.per_minute and len(self.calls) >= self.per_minute:
            self.blocked += 1
            raise BudgetExceeded("這一分鐘 AI 用得太多次了，請等一下再試。")
        if self.store:
            self._check_day_limits(*self._totals(self.day)[:2])
            self.store.add("global", self.day, calls=1)
        else:
            with self._usage:
                self._usage.execute("BEGIN IMMEDIATE")
                self._check_day_limits(*self._totals(self.day)[:2])
                self._usage.execute("""INSERT INTO daily_usage (day, calls) VALUES (?, 1)
                    ON CONFLICT(day) DO UPDATE SET calls = calls + 1""", (self.day,))
        self.calls.append(now)
        return self.day

    def _check_day_limits(self, calls: int, tokens: int) -> None:
        if self.per_day and calls >= self.per_day:
            self.blocked += 1
            raise BudgetExceeded(f"今天的 AI 次數（{self.per_day} 次）用完了，明天會恢復；排程、打勾、回報、報告都還能用。")
        if self.tokens_per_day and tokens >= self.tokens_per_day:
            self.blocked += 1
            raise BudgetExceeded("今天的 AI 額度用完了，明天會恢復；排程、打勾、回報、報告都還能用。")

    def charge(self, completion: Any, prompt_chars: int = 0, *, day: str | None = None) -> int:
        """記下這次用掉的 token；模型沒有回報用量時用字數估計（中文約 1 字 1 token）。"""
        usage = getattr(completion, "usage", None)
        used = int(getattr(usage, "total_tokens", 0) or 0)
        if not used:
            text = ""
            try:
                text = completion.choices[0].message.content or ""
            except (AttributeError, IndexError):
                pass
            used = prompt_chars + len(text)
        if self.store:
            self.store.add("global", day or date.today().isoformat(), tokens=used)
            return used
        with self._usage:
            self._usage.execute("""INSERT INTO daily_usage (day, tokens) VALUES (?, ?)
                ON CONFLICT(day) DO UPDATE SET tokens = tokens + excluded.tokens""",
                (day or date.today().isoformat(), used))
        return used

    def snapshot(self) -> dict[str, Any]:
        self._roll_day()
        calls, tokens, earlier_usage_missing = self._totals(self.day)
        return {"day": self.day, "calls": calls, "calls_limit": self.per_day, "tokens": tokens,
                "earlier_usage_missing": bool(earlier_usage_missing),
                "tokens_limit": self.tokens_per_day, "per_minute": self.per_minute, "blocked": self.blocked,
                "cooling": max(0, int(self.blocked_until - self.clock()))}


LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def allowed_hosts() -> tuple[str, ...]:
    """本機三個名稱，加上 .env 的 ALLOWED_HOSTS（逗號分隔，部署後的網域）。
    在 Render 上會自動加入 Render 給的網址（RENDER_EXTERNAL_HOSTNAME），不用手動設定。"""
    names = os.getenv("ALLOWED_HOSTS", "").split(",") + [os.getenv("RENDER_EXTERNAL_HOSTNAME", "")]
    extra = tuple(h.strip().lower() for h in names if h.strip())
    return LOCAL_HOSTS + extra


class RequestGuard:
    """ASGI middleware：只收本機（或 ALLOWED_HOSTS）來的請求、POST 必須是 JSON 而且來自自己的網頁、限制大小。"""

    def __init__(self, app: ASGIApp, big_paths: tuple[str, ...] = ("/api/import_image",),
                 small_limit: int = 64 * 1024, big_limit: int = 9 * 1024 * 1024, on_block=None):
        self.app, self.big_paths = app, big_paths
        self.small_limit, self.big_limit = small_limit, big_limit
        self.on_block = on_block
        self.hosts = allowed_hosts()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        problem = self.problem(scope, headers)
        if problem:
            status, message = problem
            if self.on_block:
                self.on_block(scope.get("path", ""), message)
            return await JSONResponse({"ok": False, "result": message}, status_code=status)(scope, receive, send)
        limit = self.big_limit if scope.get("path") in self.big_paths else self.small_limit
        received = 0

        async def limited() -> dict:  # 沒有 Content-Length（chunked）時邊收邊數
            nonlocal received
            msg = await receive()
            if msg["type"] == "http.request":
                received += len(msg.get("body", b""))
                if received > limit:
                    raise ValueError("request body too large")
            return msg

        try:
            await self.app(scope, limited, send)
        except ValueError as exc:
            if str(exc) != "request body too large":
                raise
            await JSONResponse({"ok": False, "result": "內容太大"}, status_code=413)(scope, receive, send)

    def problem(self, scope: Scope, headers: dict[str, str]) -> tuple[int, str] | None:
        host = headers.get("host", "").rsplit(":", 1)[0] if not headers.get("host", "").startswith("[") \
            else headers.get("host", "").split("]")[0] + "]"
        if host.lower() not in self.hosts:
            return 403, "不接受這個網址的請求"
        if scope.get("method") != "POST":
            return None
        origin = headers.get("origin")
        if origin and origin.split("://", 1)[-1].rsplit(":", 1)[0].lower() not in self.hosts:
            return 403, "不接受其他網站送來的請求"
        if "application/json" not in headers.get("content-type", ""):
            return 415, "請求格式需為 JSON"
        limit = self.big_limit if scope.get("path") in self.big_paths else self.small_limit
        try:
            if int(headers.get("content-length", "0")) > limit:
                return 413, "內容太大" + ("，請把截圖裁小一點" if scope.get("path") in self.big_paths else "")
        except ValueError:
            return 400, "Content-Length 格式錯誤"
        return None
