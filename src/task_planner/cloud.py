"""Supabase 雲端模式：登入（Supabase Auth）與每個人的資料（Supabase Postgres）。

只有在 .env 同時設了 SUPABASE_URL、SUPABASE_PUBLISHABLE_KEY、SUPABASE_SECRET_KEY 時才啟用；
沒設就跟以前一樣：本機單人、資料存 planner_data.json、不用登入（課堂測試與自動測試都走這條）。

金鑰分工：
- publishable key：只拿來呼叫 Auth（註冊、登入、換新 token、登出），本來就可以公開。
- secret key：只在後端用來讀寫資料表。資料表開了 RLS 而且沒有任何 policy，所以瀏覽器拿 publishable key
  也讀不到；後端每次都帶 user_id 篩選，每個人只碰得到自己那一列。
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

import httpx

TIMEOUT = 10.0


def config() -> tuple[str, str, str]:
    return (os.getenv("SUPABASE_URL", "").strip().rstrip("/"), os.getenv("SUPABASE_PUBLISHABLE_KEY", "").strip(),
            os.getenv("SUPABASE_SECRET_KEY", "").strip())


def enabled() -> bool:
    """BLOOMLY_MODE=local 可以強制用本機模式（例如在自己電腦上用自己的 JSON 資料）。"""
    return all(config()) and os.getenv("BLOOMLY_MODE", "").strip().lower() != "local"


def admin_emails() -> set[str]:
    return {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}


def _service_headers() -> dict[str, str]:
    secret = config()[2]
    # 新版 sb_secret_ 金鑰與舊版 service_role JWT 都放在 apikey 與 Authorization（兩個要一樣）
    return {"apikey": secret, "Authorization": f"Bearer {secret}", "Content-Type": "application/json"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- 給 planner MCP server（同步）：讀寫這個使用者的整份資料 ----------

def load_user_data(user_id: str) -> dict[str, Any] | None:
    """讀這個使用者的資料；新帳號還沒有資料時回 None。"""
    url = config()[0]
    r = httpx.get(f"{url}/rest/v1/planner_data", headers=_service_headers(), timeout=TIMEOUT,
                  params={"user_id": f"eq.{user_id}", "select": "data"})
    r.raise_for_status()
    rows = r.json()
    return rows[0]["data"] if rows else None


def save_user_data(user_id: str, data: dict[str, Any]) -> None:
    """整份覆寫（upsert）；同一個帳號只會有一個 planner server 在寫，所以不會互相蓋掉。"""
    url = config()[0]
    r = httpx.post(f"{url}/rest/v1/planner_data", timeout=TIMEOUT, params={"on_conflict": "user_id"},
                   headers={**_service_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
                   json={"user_id": user_id, "data": data, "updated_at": _now()})
    r.raise_for_status()


# ---------- 給 host（非同步）：稽核紀錄 ----------

class AuditSink:
    """稽核紀錄送到 Supabase：record() 只放進佇列、立刻返回，背景每秒批次寫入，不拖慢工具呼叫。"""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=5000)
        self.task: asyncio.Task | None = None

    def put(self, user_id: str, entry: dict[str, Any]) -> None:
        row = {"user_id": user_id, "request_id": entry["request_id"], "agent": entry["agent"],
               "action": entry["action"], "decision": entry["decision"], "detail": entry.get("detail", ""),
               "args": entry.get("args"), "ms": entry.get("ms"), "user_prompt": entry.get("user_prompt")}
        try:
            self.queue.put_nowait(row)
        except asyncio.QueueFull:
            pass  # 寫不進去就丟掉，不能讓稽核拖垮主要功能（本機記憶體裡仍有最近紀錄）

    def start(self) -> None:
        self.task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
        await self._flush()

    async def _flush(self) -> None:
        rows = []
        while not self.queue.empty() and len(rows) < 200:
            rows.append(self.queue.get_nowait())
        if not rows:
            return
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                r = await client.post(f"{config()[0]}/rest/v1/audit_log", json=rows,
                                      headers={**_service_headers(), "Prefer": "return=minimal"})
                r.raise_for_status()
        except Exception as exc:
            print(f"[audit] 寫入 Supabase 失敗（{type(exc).__name__}），這批 {len(rows)} 筆略過")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            await self._flush()


async def recent_audit(user_id: str, limit: int = 40) -> list[dict[str, Any]]:
    """重新開機後先把這個人最近的稽核紀錄讀回來，畫面上才不會是空的。"""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.get(f"{config()[0]}/rest/v1/audit_log", headers=_service_headers(), params={
                "user_id": f"eq.{user_id}", "order": "created_at.desc", "limit": str(limit),
                "select": "created_at,request_id,agent,action,decision,detail,args,ms,user_prompt"})
            r.raise_for_status()
    except Exception:
        return []
    out = []
    for row in reversed(r.json()):
        entry = {"time": row["created_at"][:19], "request_id": row["request_id"], "agent": row["agent"],
                 "action": row["action"], "decision": row["decision"], "detail": row["detail"] or ""}
        for key in ("args", "ms", "user_prompt"):
            if row.get(key) is not None:
                entry[key] = row[key]
        out.append(entry)
    return out


# ---------- AI 用量（ai_usage 表） ----------

class UsageStore:
    """AI 用量存在 Supabase 的 ai_usage 表，伺服器重開後額度不會歸零。
    只有一個後端 process，所以記憶體裡的數字是準的：檢查額度直接看記憶體（不用等網路），
    每次增加都非同步呼叫 bump_ai_usage 原子遞增寫回；開機或使用者第一次登入時把今天的數字讀回來。
    scope：'global'（全站 LLM 呼叫與 token）或使用者 id（這個帳號的 AI 請求與 token）。"""

    def __init__(self) -> None:
        self.cache: dict[tuple[str, str], list[int]] = {}
        self.tasks: set[asyncio.Task] = set()

    def totals(self, scope: str, day: str) -> tuple[int, int]:
        calls, tokens = self.cache.get((day, scope), (0, 0))
        return calls, tokens

    async def preload(self, scope: str, day: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                r = await client.get(f"{config()[0]}/rest/v1/ai_usage", headers=_service_headers(), params={
                    "day": f"eq.{day}", "scope": f"eq.{scope}", "select": "calls,tokens"})
                r.raise_for_status()
        except Exception as exc:
            print(f"[usage] 讀取今天的 AI 用量失敗（{type(exc).__name__}），先從 0 開始算")
            return
        rows = r.json()
        if rows:
            current = self.cache.setdefault((day, scope), [0, 0])
            # 讀回來之前若已經有新的用量（極少見），兩者取大的，寧可多算不要少算
            current[0], current[1] = max(current[0], rows[0]["calls"]), max(current[1], rows[0]["tokens"])

    def add(self, scope: str, day: str, calls: int = 0, tokens: int = 0) -> None:
        current = self.cache.setdefault((day, scope), [0, 0])
        current[0] += calls
        current[1] += tokens
        if len(self.cache) > 2000:  # 只留今天的
            for key in [k for k in self.cache if k[0] != day]:
                del self.cache[key]
        try:
            task = asyncio.get_running_loop().create_task(self._bump(scope, day, calls, tokens))
        except RuntimeError:
            return  # 沒有 event loop（單元測試直接呼叫）就只記在記憶體
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _bump(self, scope: str, day: str, calls: int, tokens: int) -> None:
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                r = await client.post(f"{config()[0]}/rest/v1/rpc/bump_ai_usage", headers=_service_headers(), json={
                    "p_day": day, "p_scope": scope, "p_calls": calls, "p_tokens": tokens})
                r.raise_for_status()
        except Exception as exc:
            print(f"[usage] 寫入 AI 用量失敗（{type(exc).__name__}），記憶體裡的數字仍有效")

    async def close(self) -> None:
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=10)


# ---------- 登入（Supabase Auth；用 publishable key） ----------

class AuthError(Exception):
    """要給使用者看的登入錯誤訊息。"""


def _auth_headers(token: str | None = None) -> dict[str, str]:
    pub = config()[1]
    return {"apikey": pub, "Authorization": f"Bearer {token or pub}", "Content-Type": "application/json"}


def _friendly(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        body = {}
    code = str(body.get("error_code") or body.get("code") or body.get("error") or "")
    text = str(body.get("msg") or body.get("error_description") or body.get("message") or "")
    if "invalid_credentials" in code or "Invalid login" in text:
        return "Email 或密碼不正確。"
    if code == "current_password_mismatch":
        return "目前的密碼不正確。"
    if code == "same_password":
        return "新密碼必須和目前的密碼不同。"
    if "email_not_confirmed" in code:
        return "這個帳號還沒完成 Email 驗證。"
    if "user_already_exists" in code or "already registered" in text:
        return "這個 Email 已經註冊過了，請直接登入。"
    if "weak_password" in code or "Password should" in text:
        return "密碼太短或太簡單，請至少 8 個字元。"
    if "email_address_invalid" in code or "invalid format" in text.lower():
        return "Email 格式不正確。"
    if "over_email_send_rate_limit" in code or "email rate limit" in text.lower():
        return "註冊確認信寄太多了（Supabase 免費版每小時只能寄 2 封），請稍後再試或請管理員關閉 Email 驗證。"
    if r.status_code == 429 or "rate_limit" in code:
        return "嘗試太多次了，請稍等一下再試。"
    return "登入服務暫時無法使用，請稍後再試。"


async def _auth_post(path: str, payload: dict[str, Any], token: str | None = None) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.post(f"{config()[0]}/auth/v1/{path}", json=payload, headers=_auth_headers(token))
    if r.status_code >= 400:
        raise AuthError(_friendly(r))
    return r.json() if r.content else {}


async def sign_in(email: str, password: str) -> dict[str, Any]:
    return await _auth_post("token?grant_type=password", {"email": email, "password": password})


async def sign_up(email: str, password: str) -> dict[str, Any]:
    """如果 Supabase 開著「Confirm email」，回傳不會有 access_token（要先去信箱點連結）。"""
    return await _auth_post("signup", {"email": email, "password": password})


async def change_password(user: dict[str, Any], current_password: str, new_password: str) -> dict[str, Any]:
    """用現有密碼重新驗證同一個帳號，再用新的登入工作階段更新密碼。"""
    session = await sign_in(user["email"], current_password)
    token = session.get("access_token")
    if not token:
        raise AuthError("無法驗證目前的密碼，請重新登入後再試。")
    try:
        if (session.get("user") or {}).get("id") != user["id"]:
            raise AuthError("無法確認帳號，請重新登入後再試。")
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.put(f"{config()[0]}/auth/v1/user", headers=_auth_headers(token),
                                        json={"current_password": current_password, "password": new_password})
        if response.status_code >= 400:
            raise AuthError(_friendly(response))
    except (AuthError, httpx.HTTPError):
        with suppress(AuthError, httpx.HTTPError):
            await _auth_post("logout?scope=local", {}, token=token)
        raise
    return session


async def refresh(refresh_token: str) -> dict[str, Any]:
    return await _auth_post("token?grant_type=refresh_token", {"refresh_token": refresh_token})


async def sign_out(access_token: str) -> None:
    try:
        await _auth_post("logout", {}, token=access_token)
    except AuthError:
        pass


_user_cache: dict[str, tuple[float, dict[str, Any]]] = {}


async def get_user(access_token: str) -> dict[str, Any] | None:
    """向 Supabase 確認 token 有效並取得使用者；同一個 token 60 秒內不重複查。"""
    key = hashlib.sha256(access_token.encode()).hexdigest()
    hit = _user_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.get(f"{config()[0]}/auth/v1/user", headers=_auth_headers(access_token))
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    data = r.json()
    email = str(data.get("email") or "")
    user = {"id": data["id"], "email": email, "admin": email.lower() in admin_emails()}
    if len(_user_cache) > 500:
        _user_cache.clear()
    _user_cache[key] = (time.time() + 60, user)
    return user
