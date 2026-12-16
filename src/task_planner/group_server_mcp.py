#!/usr/bin/env python3
"""Group MCP server: 跟其他人協調時間——產生改期訊息草稿、統計大家的回覆。

和 planner-server 分開的第二個 MCP server：
- 不維護「組員名單」，也不存任何人的忙碌時段：別人有沒有空，問本人最準。
  Bloomly 只從使用者自己的行事曆挑時段，寫好訊息讓對方選，再把回覆貼回來統計。
- 訊息只產生草稿與 LINE 分享連結，由使用者自己按下送出，server 不會代發。
- 沒有資料檔：每次呼叫都是純函式，不保存別人的回覆。

LOCAL CLASSROOM DEMO ONLY (stdio transport).
"""
import argparse
import json
import logging
import re
from typing import Any
from urllib.parse import quote

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import Annotations

import planner_core as core

mcp = MCPServer("group-coordination", instructions="Draft reschedule messages that let other people pick from the "
                                                   "user's free slots, and tally their replies. Never sends anything.")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
WD = "一二三四五六日"
MARKS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
PRIVACY_TEXT = """# 協調訊息隱私原則
- 不建立組員名單，不記錄任何人的行程或忙碌時段。
- 訊息只放使用者自己可以的時段，讓對方回覆編號；回覆只在統計時使用，不會保存。
- 訊息只產生草稿，由使用者確認內容後自己傳送；系統不會代替使用者發訊息。
"""


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def label(iso: str, start: str, end: str) -> str:
    try:
        d = core.parse_date(iso)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    return f"{d.month}/{d.day}（{WD[d.weekday()]}）{start}–{end}"


def draft_option_lines(options: list[dict[str, str]]) -> list[str]:
    """同一連續空檔在草稿中只占一個編號。"""
    lines = []
    for index, group in enumerate(core.reschedule_option_groups(options[:len(MARKS)])):
        slots = [options[number - 1] for number in group]
        windows = [core.reschedule_window(slot) for slot in slots]
        span = label(slots[0]["date"], min(start for start, _ in windows), max(end for _, end in windows))
        if len(slots) == 1 and not core.flexible_reschedule_slot(slots[0]):
            lines.append(f"{MARKS[index]} {span}")
        else:
            lines.append(f"{MARKS[index]}{span} 都有空")
    return lines


# ---------- tools ----------

@mcp.tool()
def draft_reschedule_message(title: str, original: dict[str, str], options: list[dict[str, str]],
                             names: list[str] | None = None, reason: str = "") -> str:
    """產生改期訊息草稿與 LINE 分享連結（line.me/R/share）：列出使用者自己可以的時段，請對方回覆編號。
    names 是行程上一起參加的人（只用來稱呼）。不會傳送，由使用者確認後自己按送出。
    reason 是改期單的內部備註，不會放入分享草稿。
    original 與 options 的格式為 {date, start_time, end_time}。"""
    if not options:
        raise ToolError("至少需要一個候選時段。")
    who = "、".join(str(n).strip()[:20] for n in (names or [])[:10] if str(n).strip()) or "大家"
    original_time = label(original["date"], original["start_time"], original["end_time"])
    lines = [f"嗨 {who} 👋",
             f"「{str(title)[:40]}」原本在 {original_time}，想改個時間。",
             "以下是我其他有空的時段，你哪個方便?"]
    lines.extend(draft_option_lines(options))
    lines.append("都不行的話也跟我說，我再找別的時間。謝謝！🙏")
    text = "\n".join(lines)
    return dumps({"text": text, "line_url": "https://line.me/R/share?text=" + quote(text),
                  "note": "草稿尚未送出，請使用者確認內容後自己傳送。"})


CN_NUM = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5}


@mcp.tool()
def tally_replies(option_count: int, replies: str, members: list[str] | None = None) -> str:
    """統計大家的回覆：replies 是使用者貼上的回覆文字（一行一個人，例如「阿哲：1 3」「小美 都不行」）。
    回傳每個時段幾個人可以、最多人可以的時段。提供 members 時，只預填名單內格式明確的回覆。"""
    n = max(1, min(int(option_count), 5))
    rows = [r.strip() for r in str(replies)[:2000].splitlines() if r.strip()]
    if not rows:
        raise ToolError("請貼上大家的回覆，一行一個人。")
    if members is not None:
        return dumps(_preview_replies(n, rows, members))
    counts, people, unclear = [0] * n, [], []
    for row in rows:
        m = re.match(r"^\s*([^:：\s\d]{1,10})\s*[:：]?\s*(.*)$", row)
        who, body = (m.group(1), m.group(2)) if m else ("", row)
        if re.search(r"都不行|都不可以|都沒空|不行|沒辦法", body) and not re.search(r"\d|[一二三四五]", body):
            people.append({"name": who, "ok": []})
            continue
        if re.search(r"都可以|都行|都ok|全部可以", body, re.I):
            counts = [c + 1 for c in counts]
            people.append({"name": who, "ok": list(range(1, n + 1))})
            continue
        picks = sorted({int(x) for x in re.findall(r"[1-5]", body) if int(x) <= n}
                       | {CN_NUM[x] for x in re.findall(r"[一二兩三四五]", body) if CN_NUM[x] <= n})
        if not picks:
            unclear.append(row[:40])
            continue
        for k in picks:
            counts[k - 1] += 1
        people.append({"name": who, "ok": picks})
    best = max(range(n), key=lambda i: (counts[i], -i)) if any(counts) else None
    everyone = best is not None and counts[best] == len(people)
    return dumps({"counts": counts, "people": people, "unclear": unclear,
                  "best": None if best is None else best + 1, "everyone_ok": everyone})


def _preview_replies(option_count: int, rows: list[str], members: list[str]) -> dict:
    """從短格式回覆產生預填建議，交由使用者核對後儲存。"""
    choices: dict[str, list[int]] = {}
    seen: set[str] = set()
    unclear = []
    names = sorted(set(members), key=len, reverse=True)
    for row in rows:
        for name in names:
            match = re.fullmatch(re.escape(name) + r"(?:\s*[:：]\s*|\s+)(.+)", row)
            if match:
                break
        else:
            unclear.append(row[:80])
            continue
        if name in seen:
            choices.pop(name, None)
            unclear.append(f"{name} 有多筆回覆，請手動勾選。")
            continue
        seen.add(name)
        body = match[1].strip()
        if body in ("都不行", "都沒空", "都不可以"):
            choices[name] = []
        elif body in ("都可以", "都行", "全部可以"):
            choices[name] = list(range(1, option_count + 1))
        elif re.fullmatch(r"[1-5一二兩三四五](?:[、,，\s]+[1-5一二兩三四五])*", body):
            picks = {int(t) if t.isascii() else CN_NUM[t] for t in re.split(r"[、,，\s]+", body)}
            if max(picks) <= option_count:
                choices[name] = sorted(picks)
            else:
                unclear.append(row[:80])
        else:
            unclear.append(row[:80])
    return {"people": [{"name": name, "ok": options} for name, options in choices.items()], "unclear": unclear}


# ---------- resources ----------

@mcp.resource("group://privacy", name="privacy", mime_type="text/markdown",
              annotations=Annotations(audience=["user", "assistant"], priority=1.0),
              description="協調訊息的隱私原則")
def res_privacy() -> str:
    return PRIVACY_TEXT


def main() -> None:
    parser = argparse.ArgumentParser(description="Classroom group-coordination MCP server")
    parser.add_argument("--transport", choices=("stdio",), default="stdio")
    parser.parse_args()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
