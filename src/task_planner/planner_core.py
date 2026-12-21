"""Bloomly v2 核心邏輯：行事曆（固定）、目標（要完成的）、讀書時段（AI 排進空檔）。

全部是確定性的純函式，不呼叫 LLM：同樣的輸入永遠得到同樣的排程與檢查結果，可以寫測試驗證。
LLM 只負責理解使用者的話、提議目標的階段名稱，數字和日期都由這裡計算。
"""
from __future__ import annotations

import copy
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

EVENT_KINDS = {"class": "課", "exam": "考試", "event": "活動"}
GOAL_TYPES = {"deadline": "有截止日", "weekly": "每週目標"}
PRIORITIES = {"high": "重要", "normal": "一般", "low": "可延後"}
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
WEEKDAYS = "一二三四五六日"
DEFAULT_SETTINGS: dict[str, Any] = {
    "today": None,
    "weekday_window": ["18:00", "23:00"],   # 平日可以讀書的時間範圍
    "weekend_window": ["10:00", "22:00"],   # 週末可以讀書的時間範圍
    "weekday_windows": None,               # 多段空檔；None 沿用舊的單段設定，[] 表示沒有空檔。
    "weekend_windows": None,
    "weekday_hours": 3.0,                   # 平日每天最多排幾小時
    "weekend_hours": 5.0,
    "max_goal_hours_per_day": 2.0,          # 同一個目標一天最多幾小時
    "session_minutes": 90,                  # 一段讀書時段的長度
    "blocked_dates": [],
    "blocked_ranges": None,                # 含可選行程名稱的不可讀書日期區間。
    "checkin_time": "21:00",                # 晚上幾點跳出「今天做得怎麼樣」回報
}
HORIZON_DAYS = 120        # 有截止日的目標最多往後排幾天
WEEKLY_HORIZON_DAYS = 27  # 每週目標往後排幾天（含本週共約 4 週）
STEP = 30                 # 時段以 30 分鐘為單位
MAX_SESSION = 120         # 一段最長 2 小時；同一目標相鄰的時段在這個長度內合併成一段
MISSED_LOOKBACK = 7       # 「沒做到」只看最近 7 天
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

STAGE_TEMPLATES = {
    "exam": [("整理重點", 3), ("題型練習", 3), ("模擬考", 2), ("錯題檢討", 2)],
    "report": [("確認題目、找資料", 3), ("整理大綱", 2), ("寫初稿", 4), ("修改與定稿", 2)],
    "demo": [("把要展示的功能做完", 5), ("排練、準備講稿", 2), ("最後檢查", 1)],
    "default": [("準備", 2), ("主要進行", 5), ("收尾檢查", 2)],
}
EXAM_WORDS = re.compile(r"考|測驗|期中|期末|多益|toeic|ielts|托福|toefl|檢定|證照|日檢|jlpt|全民英檢|gept|國考|"
                        r"exam|midterm|final|quiz|test", re.I)
# 「作業系統」是課名不是作業；「期末報告」是報告不是考試 → 報告關鍵字先比
REPORT_WORDS = re.compile(r"報告|作業(?!系統)|專題|論文|企劃|簡報|心得|project|paper|report|essay|homework", re.I)
# Demo、驗收、發表、面試這類「到時要上台展示」的事（只從名稱猜；比報告、考試優先）
DEMO_WORDS = re.compile(r"demo|驗收|發表|口試|面試|答辯|比賽|競賽|上台|展演|成果展|pitch", re.I)
KIND_FLAVOR = {"exam": "exam", "report": "report", "other": "default"}
FAMILIARITY = {"good": 0.6, "normal": 1.0, "weak": 1.6}  # 很熟／普通／不太熟 → 每單元時數倍率
FAMILIARITY_LABEL = {"good": "很熟", "normal": "普通", "weak": "不太熟"}
MISS_REASONS = {"tired": "太累", "busy": "臨時有事", "underestimated": "時間估太少"}  # 沒做到的原因
UNIT_RATE = {"exam": 1.5, "report": 2.0, "demo": 2.0, "default": 1.5}  # 沒有紀錄時，每章／每單元的預設時數
DEFAULT_TOTAL = {"exam": 20.0, "report": 12.0, "demo": 8.0, "default": 10.0}


# ---------- 基本工具 ----------

def parse_date(value: Any) -> date:
    text = str(value or "").strip()
    if not DATE_RE.match(text):
        raise ValueError(f"日期格式要是 YYYY-MM-DD：{value!r}")
    return date.fromisoformat(text)


def check_time(value: Any) -> str:
    text = str(value or "").strip()
    if not TIME_RE.match(text):
        raise ValueError(f"時間格式要是 HH:MM（24 小時制）：{value!r}")
    return text


def minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def hhmm(total: int) -> str:
    return f"{total // 60:02d}:{total % 60:02d}"


def deadline_end(goal: dict, day: str) -> int:
    """最晚可讀到的分鐘；舊資料預設在截止日一開始到期。"""
    due = goal.get("due")
    if not due or day < due:
        return 1440
    return minutes(goal.get("due_time") or "00:00") if day == due else 0


def get_today(settings: dict[str, Any]) -> date:
    return parse_date(settings["today"]) if settings.get("today") else date.today()


def md(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）"


def round_half(hours: float) -> float:
    return math.ceil(hours * 2 - 1e-9) / 2


def session_hours(s: dict) -> float:
    return (minutes(s["end"]) - minutes(s["start"])) / 60


def credit(s: dict) -> float:
    """這段實際算進進度的時數：做完算整段，做了一部分（partial）算回報的分鐘數，其他不算。"""
    if s["status"] == "done":
        return session_hours(s)
    if s["status"] == "partial":
        return min(session_hours(s), max(0, int(s.get("done_minutes") or 0)) / 60)
    return 0.0


def is_measured(h: dict) -> bool:
    """這筆過去紀錄是不是大部分來自使用者回報的實際時間（舊紀錄沒有 measured，當作排定時數）。"""
    return float(h.get("measured") or 0) >= 0.5


def actual_total(sessions: list[dict], extra_hours: float = 0.0) -> tuple[float, float]:
    """一個目標實際花的總時數，與其中有實際紀錄的比例。

    進度（credit）算的是「排定內容完成多少」，跟真的花多久是兩回事。沒回報實際時間的時段，
    用有回報的時段算出的「實際 ÷ 排定」比例推估；extra_hours 是在時段外做完的階段時數，也照比例推估。"""
    known = guess = planned = actual = 0.0
    for s in sessions:
        h = credit(s)
        if s["status"] in ("done", "partial") and s.get("actual_minutes"):
            known += s["actual_minutes"] / 60
            planned, actual = planned + h, actual + s["actual_minutes"] / 60
        elif s["status"] == "partial" and s.get("progress_percent") is None:
            known += h  # 直接回報「做了幾分鐘」，本身就是實際時間
        else:
            guess += h
    total = known + (guess + extra_hours) * (actual / planned if planned else 1.0)
    return total, known / total if total else 0.0


def report_insights(sessions: list[dict]) -> dict:
    """從回報整理出「時間估得準不準」與「為什麼沒做到」；只算使用者真的填過的，不推測。"""
    timed = [s for s in sessions if s["status"] in ("done", "partial") and s.get("actual_minutes")]
    reasons: dict[str, int] = {}
    for s in sessions:
        if s["status"] == "missed" and s.get("miss_reason") in MISS_REASONS:
            reasons[s["miss_reason"]] = reasons.get(s["miss_reason"], 0) + 1
    return {"timed": len(timed), "planned_hours": round(sum(credit(s) for s in timed), 1),
            "actual_hours": round(sum(s["actual_minutes"] for s in timed) / 60, 1),
            "reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1]))}


def planning_credit(s: dict) -> float:
    """補排時以新估算為準，學習回顧仍按回報進度計算。"""
    if s["status"] == "partial" and s.get("remaining_minutes") is not None:
        return session_hours(s) - s["remaining_minutes"] / 60
    return credit(s)


def goal_flavor(title: str, kind: str | None = None) -> str:
    """目標種類：使用者選的 kind 優先；沒選才從名稱猜。"""
    if kind in (None, "", "other") and DEMO_WORDS.search(title):
        return "demo"  # 「其他」類裡的 Demo、驗收、面試：用展示專用的階段
    if kind in KIND_FLAVOR:
        return KIND_FLAVOR[kind]
    if REPORT_WORDS.search(title):
        return "report"
    if EXAM_WORDS.search(title):
        return "exam"
    return "default"


def guess_kind(title: str) -> str:
    return {"exam": "exam", "report": "report"}.get(goal_flavor(title), "other")


# ---------- 範圍與時數估算 ----------

CN_DIGITS = {"零": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_N = r"(\d{1,3}|[一二兩三四五六七八九十]{1,3})"
_PRE = r"(ch(?:apter)?|chap|第|lesson|l|unit|u|lec(?:ture)?|week|w)"
_SUF = r"(章|課|講|回|單元|週)?"
UNIT_RANGE = re.compile(_PRE + r"\s*\.?\s*" + _N + r"\s*" + _SUF + r"\s*(?:-|–|—|~|～|至|到|to)\s*"
                        + _PRE + r"?\s*\.?\s*" + _N + r"\s*" + _SUF, re.I)
UNIT_ONE = re.compile(_PRE + r"\s*\.?\s*" + _N + r"\s*" + _SUF, re.I)


def _cn_int(text: str) -> int:
    if text.isdigit():
        return int(text)
    if "十" in text:
        left, _, right = text.partition("十")
        return CN_DIGITS.get(left, 1) * 10 + CN_DIGITS.get(right, 0)
    return CN_DIGITS.get(text, 0)


def _unit_label(prefix: str, suffix: str | None, n: int) -> str:
    p, s = (prefix or "").lower(), suffix or ""
    if p in ("lesson", "l") or s == "課":
        return f"L{n}"
    if p in ("unit", "u") or s == "單元":
        return f"Unit {n}"
    if p.startswith("lec") or s in ("講", "回"):
        return f"第{n}講"
    if p in ("week", "w") or s == "週":
        return f"W{n}"
    return f"Ch{n}"


SCOPE_LIST_TAIL = re.compile(r"(?i)(?<![a-z])(ch(?:apter)?\s*|unit\s*|l|w)(\d+)((?:\s*[、,，]\s*\d+(?![\d章課]))+)")


def parse_scope(text: str) -> list[str]:
    """把考試範圍讀成單元清單：「Ch1-Ch6」「第1~5章」「第三章到第七章」「L1-L10」「Unit 3, 5」，
    或用頓號／逗號分開的主題（「行程、執行緒、死結」）。讀不出來就回空清單。"""
    text = str(text or "")[:500]
    # 「CH7、8、9、10、16」：後面只寫數字的沿用前面的 CH，展開成 CH7、CH8…
    text = SCOPE_LIST_TAIL.sub(lambda m: "、".join(f"{m.group(1)}{n}" for n in [m.group(2), *re.findall(r"\d+", m.group(3))]), text)
    units: list[str] = []
    taken: list[tuple[int, int]] = []
    for m in UNIT_RANGE.finditer(text):
        a, b = _cn_int(m.group(2)), _cn_int(m.group(5))
        if 0 < a <= b and b - a < 40:
            units += [_unit_label(m.group(1), m.group(3) or m.group(6), n) for n in range(a, b + 1)]
            taken.append(m.span())
    for m in UNIT_ONE.finditer(text):
        if any(lo <= m.start() < hi for lo, hi in taken):
            continue
        if m.group(1).lower() in ("l", "u", "w") and not m.group(3) and not re.match(r"[lLuUwW]\d", m.group(0)):
            continue
        n = _cn_int(m.group(2))
        if 0 < n < 100 and (m.group(3) or m.group(1) != "第"):
            units.append(_unit_label(m.group(1), m.group(3), n))
    if not units:
        parts = [x.strip() for x in re.split(r"[、,，;；\n/]+", text) if x.strip()]
        if len(parts) >= 2:
            units = [p[:20] for p in parts]
    return list(dict.fromkeys(units))[:40]


def group_label(units: list[str]) -> str:
    if len(units) == 1:
        return units[0]
    nums = [re.fullmatch(r"(Ch|L|W|Unit )(\d+)", u) for u in units]
    if all(nums) and len({m.group(1) for m in nums}) == 1:
        return f"{units[0]}–{nums[-1].group(1)}{nums[-1].group(2)}"
    return "、".join(units) if len(units) <= 3 else f"{units[0]}…{units[-1]}"


def estimate_hours(history: list[dict], title: str, kind: str, units: list[str],
                   familiarity: str = "normal") -> dict | None:
    """依範圍估總時數。依據的優先順序：有實際時間紀錄的相似目標 → 有實際時間紀錄的同類目標
    → 只有排定時數的紀錄（同樣先相似、再同類）→ 預設值。回傳 {hours, per_unit, study, review, units, basis}；沒有範圍就回 None。

    過去紀錄的時數已經包含複習，所以估出來的是「總時數」，再從裡面切出複習，不能另外再加一次。
    過去紀錄也含當時的熟悉程度，先除掉當時的倍率、再乘這次的，才不會重複調整。"""
    if not units:
        return None
    flavor = goal_flavor(title, kind)
    mult = FAMILIARITY.get(familiarity, 1.0)
    share, floor = (0.3, 1.0) if flavor == "exam" else (0.15, 0.5)  # 複習佔閱讀時數的比例、至少幾小時
    rows = [h for h in history or [] if h.get("units") and h.get("hours")]
    q = text_grams(title)

    def then(h: dict) -> float:
        return FAMILIARITY.get(h.get("familiarity") or "normal", 1.0)

    def similarity(h: dict) -> float:
        g = text_grams(h["title"])
        return len(q & g) / len(q | g) if q | g else 0

    total, basis = None, ""
    for measured in (True, False):
        pool = [h for h in rows if is_measured(h) == measured]
        best = max(pool, key=similarity, default=None)
        same = [h for h in pool if goal_flavor(h["title"], h.get("kind")) == flavor]
        verb = "實際花了" if measured else "排了"
        if best and similarity(best) >= 0.15:
            rate = best["hours"] / best["units"] / then(best)
            basis = (f"你上次「{best['title']}」{best['units']} 個單元{verb} {best['hours']:g} 小時"
                     f"（每單元約 {best['hours'] / best['units']:.1f} 小時，含複習）")
            if then(best) != mult:
                was = FAMILIARITY_LABEL.get(best.get("familiarity") or "normal", "普通")
                basis += f"；上次是「{was}」，這次是「{FAMILIARITY_LABEL[familiarity]}」，已換算"
        elif same:
            rate = sum(h["hours"] / then(h) for h in same) / sum(h["units"] for h in same)
            basis = f"你過去 {len(same)} 個同類目標平均每單元{verb} {rate:.1f} 小時（含複習）"
            if familiarity != "normal":
                basis += f"；你選了「{FAMILIARITY_LABEL[familiarity]}」，乘上 {mult:g}"
        else:
            continue
        if not measured:
            basis += "；這是排定的時數，回報時填實際時間會更準"
        total = len(units) * rate * mult
        break
    if total is None:
        rate = UNIT_RATE[flavor]
        basis = f"預設每單元 {rate:g} 小時，再加複習（還沒有你自己的紀錄）"
        if familiarity != "normal":
            basis += f"；你選了「{FAMILIARITY_LABEL[familiarity]}」，乘上 {mult:g}"
        study = len(units) * rate * mult
    else:
        study = total / (1 + share)
    # 先各自取整，說明裡的數字加起來才會等於總數
    review = max(floor, round_half(study * share))
    study = round_half(study) if total is None else max(0.5, round_half(total) - review)
    return {"hours": study + review, "per_unit": round(study / len(units), 2), "study": study,
            "review": review, "units": len(units), "basis": basis}


def stages_from_units(title: str, kind: str | None, units: list[str], est: dict) -> list[dict]:
    """有範圍時直接依章節分組成階段（最多 3 組閱讀＋複習），不需要 LLM，也講得出每段在讀什麼。"""
    flavor = goal_flavor(title, kind)
    n = len(units)
    groups = 1 if n <= 2 else 2 if n <= 5 else 3
    size = math.ceil(n / groups)
    chunks = [units[i:i + size] for i in range(0, n, size)]
    verb = {"exam": "讀", "report": "完成", "default": ""}[flavor]
    out = [{"title": f"{verb} {group_label(c)}".strip(), "hours": round_half(len(c) * est["per_unit"])} for c in chunks]
    if flavor == "exam":
        out += [{"title": "考古題與模擬考", "hours": round_half(est["review"] * 0.6)},
                {"title": "錯題與總複習", "hours": max(0.5, round_half(est["review"] * 0.4))}]
    else:
        out.append({"title": "整理與收尾" if flavor == "default" else "修改與定稿", "hours": est["review"]})
    return out[:5]


# ---------- 行事曆 ----------

def is_weekly(e: dict) -> bool:
    return e["kind"] == "class" or e.get("repeat") == "weekly"


def occurs_on(e: dict, d: date) -> bool:
    iso = d.isoformat()
    if e.get("all_day") and e.get("end_date"):
        return e["date"] <= iso <= e["end_date"]
    if is_weekly(e):
        return (e.get("weekday") == d.weekday() and (not e.get("from") or e["from"] <= iso)
                and (not e.get("until") or iso <= e["until"]))
    return e.get("date") == iso


def events_on(events: list[dict], d: date) -> list[dict]:
    return sorted((e for e in events if occurs_on(e, d)), key=lambda e: e["start"])


def normalize_windows(value: Any) -> list[list[str]]:
    """驗證、排序並合併相接／重疊的空檔；結束時間可用 24:00。"""
    if not isinstance(value, list) or len(value) > 48:
        raise ValueError("可讀書時間需是最多 48 段的時間清單。")
    ranges = []
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("每段時間需有開始與結束時間。")
        lo = minutes(check_time(pair[0]))
        hi = 1440 if pair[1] == "24:00" else minutes(check_time(pair[1]))
        if hi <= lo:
            raise ValueError("結束時間需晚於開始時間，跨日請分成兩段選取。")
        ranges.append((lo, hi))
    merged = []
    for lo, hi in sorted(ranges):
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(hi, merged[-1][1])
        else:
            merged.append([lo, hi])
    return [[hhmm(lo), hhmm(hi)] for lo, hi in merged]


def study_windows(settings: dict, d: date) -> list[tuple[int, int]]:
    key = "weekend" if d.weekday() >= 5 else "weekday"
    value = settings.get(f"{key}_windows")
    if value is None:
        value = [settings[f"{key}_window"]]
    return [(minutes(lo), minutes(hi)) for lo, hi in normalize_windows(value)]


def window(settings: dict, d: date) -> tuple[int, int]:
    ranges = study_windows(settings, d)
    return (ranges[0][0], ranges[-1][1]) if ranges else (0, 0)


def within_study_window(settings: dict, d: date, start: int, end: int) -> bool:
    return any(lo <= start and end <= hi for lo, hi in study_windows(settings, d))


def capacity_minutes(settings: dict, d: date) -> int:
    if d.isoformat() in settings.get("blocked_dates", []):
        return 0
    return min(int(float(settings["weekend_hours" if d.weekday() >= 5 else "weekday_hours"]) * 60),
               sum(hi - lo for lo, hi in study_windows(settings, d)))


def day_busy(data: dict, d: date, exclude_event: str | None = None, include_study_windows: bool = False) -> list[tuple[int, int]]:
    if d.isoformat() in data["settings"].get("blocked_dates", []):
        return [(0, 24 * 60)]
    occupied = []
    for e in events_on(data["events"], d):
        if e["id"] != exclude_event and not e.get("time_pending"):
            occupied.append((minutes(e["start"]), min(1440, minutes(e["end"]) + e.get("buffer_minutes", 0))))
    previous = d - timedelta(days=1)
    for e in data["events"]:
        if e["id"] == exclude_event or not e.get("buffer_minutes") or not occurs_on(e, previous):
            continue
        carry = minutes(e["end"]) + e["buffer_minutes"] - 1440
        if carry > 0:
            occupied.append((0, carry))
    if not include_study_windows:
        return occupied
    # 把空檔以外的時間視為不可排，讓所有排程與補排共用相同限制，也不會跨過兩段空檔之間的休息時間。
    cursor = 0
    for lo, hi in study_windows(data["settings"], d):
        if cursor < lo:
            occupied.append((cursor, lo))
        cursor = hi
    if cursor < 1440:
        occupied.append((cursor, 1440))
    return occupied


def first_fit(lo: int, hi: int, occupied: list[tuple[int, int]], length: int) -> int | None:
    t = math.ceil(lo / STEP) * STEP
    while t + length <= hi:
        end = t + length
        clash = [e for s, e in occupied if s < end and t < e]
        if not clash:
            return t
        t = max(t + STEP, math.ceil(max(clash) / STEP) * STEP)
    return None


# ---------- 目標的階段 ----------

def propose_stages(title: str, goal_type: str, due: str | None, total_hours: float | None, today: date,
                   steps: list[Any] | None = None, kind: str | None = None) -> list[dict]:
    """把目標拆成 3～5 個階段，依時數比例分配日期。steps 是 LLM 或使用者給的階段（標題＋權重），沒有就用範本。
    每週目標不分階段（回傳空陣列）。"""
    if goal_type == "weekly":
        return []
    due_d = parse_date(due)
    if due_d <= today:
        raise ValueError("截止日要在今天之後。")
    first, last = today + timedelta(days=1), due_d - timedelta(days=1)
    if last < first:
        first = last = today
    items: list[tuple[str, float]] = []
    for s in steps or []:
        if isinstance(s, str):
            name, weight = s, 1.0
        elif isinstance(s, dict):
            name = s.get("title")
            weight = s.get("hours") or s.get("weight") or 1.0
        else:
            continue
        name = re.sub(r"\s+", " ", str(name or "")).strip()[:30]
        try:
            weight = max(0.1, float(weight))
        except (TypeError, ValueError):
            weight = 1.0
        if name:
            items.append((name, weight))
    if not items:
        items = list(STAGE_TEMPLATES[goal_flavor(title, kind)])
    items = items[:5]
    total = float(total_hours or DEFAULT_TOTAL[goal_flavor(title, kind)])
    weights = sum(w for _, w in items)
    hours = [max(0.5, round_half(total * w / weights)) for _, w in items]
    hours[-1] = round(total - sum(hours[:-1]), 1)
    while hours[-1] < 0.5 and len(hours) > 1:  # 前面四捨五入多拿了：從最大的階段扣回來，加總才等於總時數
        big = max(range(len(hours) - 1), key=lambda i: hours[i])
        if hours[big] <= 0.5:
            break
        hours[big] -= 0.5
        hours[-1] += 0.5
    hours[-1] = max(0.5, hours[-1])
    span = (last - first).days + 1
    stages, done_h, prev_end = [], 0.0, first - timedelta(days=1)
    for (name, _), h in zip(items, hours):
        start = max(first + timedelta(days=int(span * done_h / total)), prev_end + timedelta(days=1))
        done_h += h
        end = first + timedelta(days=max(0, int(span * done_h / total) - 1))
        start, end = min(start, last), min(max(end, start), last)
        stages.append({"title": name, "hours": h, "start": start.isoformat(), "end": end.isoformat()})
        prev_end = end
    stages[-1]["end"] = last.isoformat()
    return stages


def credited_hours(goal: dict) -> float:
    """階段打勾「提早做完」、但沒有在讀書時段裡做的時數：算成已完成，不再排。"""
    return sum(float(st.get("credited") or 0) for st in goal.get("stages") or [] if st.get("done"))


def stage_for(goal: dict, iso: str) -> str | None:
    stages = goal.get("stages") or []
    if not stages:
        return None
    i = next((k for k, s in enumerate(stages) if s["start"] <= iso <= s["end"]),
             0 if iso < stages[0]["start"] else len(stages) - 1)
    while stages[i].get("done") and i < len(stages) - 1:  # 這個階段提早做完了 → 排下一個階段的內容
        i += 1
    return stages[i]["title"]


def align_stages(data: dict, goal: dict, today: date) -> None:
    """讓階段跟行事曆的時段切塊一致：未來的讀書時段依先後，照各階段「還沒做完的時數」依序分給階段
    （以時段中點落在哪個階段的時數區間為準），再用分到的時段日期更新階段的起訖日。
    這樣每一段時段都知道要讀哪個階段，階段的日期也就是它實際排到的日子。"""
    stages = goal.get("stages") or []
    if not stages:
        return
    t_iso = today.isoformat()
    mine = sorted((s for s in data["sessions"] if s["goal_id"] == goal["id"]), key=lambda s: (s["date"], s["start"]))
    future = [s for s in mine if s["status"] == "planned" and s["date"] >= t_iso]
    titles = [st["title"] for st in stages]
    # 補排的時段（from）是補某個階段沒做到的內容，保留原本的階段，時數也先從那個階段扣
    fixed = [s for s in future if s.get("from") and s.get("stage")]
    free = [s for s in future if s not in fixed]
    # 各階段還剩幾小時：階段時數扣掉已完成與補排的時數；打勾完成的階段不再分
    bounds, acc = [], 0.0
    for st in stages:
        used = sum(credit(s) for s in mine if s.get("stage") == st["title"] and s["status"] in ("done", "partial")) \
            + sum(session_hours(s) for s in fixed if s["stage"] == st["title"])
        acc += 0.0 if st.get("done") else max(0.0, float(st.get("hours") or 0) - used)
        bounds.append(acc)
    open_idx = [i for i, st in enumerate(stages) if not st.get("done")] or [len(stages) - 1]
    cursor, k, got = 0.0, 0, set()
    for j, s in enumerate(free):
        h = session_hours(s)
        # 這個階段的時數用完了，或已經分到時段、剩下不到半段：換下一個階段（還沒分到時段的階段至少先拿一段）；
        # 剩下的時段數只夠後面每個階段各一段時，也直接換，讓每個階段都排得到時段
        while k < len(open_idx) - 1:
            rem = bounds[open_idx[k]] - cursor
            later = sum(1 for i in open_idx[k + 1:] if bounds[i] - bounds[i - 1] > 0.01)
            if rem <= 0.01 or (open_idx[k] in got and (rem < h / 2 or len(free) - j <= later)):
                k += 1
                continue
            break
        s["stage"] = titles[open_idx[k]]
        got.add(open_idx[k])
        cursor = max(cursor, bounds[open_idx[k - 1]] if k else 0.0) + h
    # 階段日期＝分到的時段（含已做完的）第一天到最後一天；沒分到時段的階段夾在前後階段之間，順序不會亂
    spans: list[tuple[str, str] | None] = []
    for st in stages:
        days = [s["date"] for s in mine if s.get("stage") == st["title"] and s["status"] in ("planned", "done", "partial")]
        spans.append((min(days), max(days)) if days else None)
    prev_end = ""
    for i, st in enumerate(stages):
        if spans[i]:
            st["start"], st["end"] = spans[i]
        else:
            nxt = next((sp[0] for sp in spans[i + 1:] if sp), None)
            d = max(st.get("start") or prev_end, prev_end)
            d = min(d, nxt) if nxt else d
            st["start"] = st["end"] = d
        prev_end = max(prev_end, st["end"])


# ---------- 排程：把目標放進空檔 ----------

def plan_sessions(data: dict, stable: bool = True) -> dict:
    """重新排未來的讀書時段，回傳排程摘要。

    stable=True（預設）：已經排好、而且還合規則的時段原地不動，只把「被行程擋到、超出可讀書時間、
    超過每日上限、時數變少用不到」的拿掉，再把缺的時數補進空檔。使用者不會看到整份計畫被洗牌。
    如果這樣排會有目標排不完，才改用完整重排（把沒固定的未來時段全部重新分配），挑排得比較完整的結果。
    排程規則：只排在可讀書的時間範圍內、避開所有行程與不可用日、每天總時數與單一目標每日時數有上限；
    有截止日的目標依截止日先後（EDF）分配，時數平均分散在到期前的每一週；每週目標每週補足設定的時數。
    """
    if not stable:
        return _plan(data, stable=False)
    original, next_n = copy.deepcopy(data["sessions"]), data.get("next_session", 1)
    plan = _plan(data, stable=True)
    if not plan["shortfall"]:
        return plan
    trial = {**data, "sessions": original, "next_session": next_n}
    full = _plan(trial, stable=False)
    if sum(full["shortfall"].values()) < sum(plan["shortfall"].values()) - 0.25:
        data["sessions"], data["next_session"], data["plan"] = trial["sessions"], trial["next_session"], full
        return full
    return plan


def _plan(data: dict, stable: bool) -> dict:
    st = data["settings"]
    today = get_today(st)
    t_iso = today.isoformat()
    goals = {g["id"]: g for g in data["goals"]}
    active = [g for g in data["goals"] if not g.get("done") and not g.get("reminder_only")]
    end = today + timedelta(days=WEEKLY_HORIZON_DAYS)
    for g in active:
        if g["type"] == "deadline" and g.get("due"):
            due = parse_date(g["due"])
            end = max(end, due if deadline_end(g, g["due"]) else due - timedelta(days=1))
    end = min(end, today + timedelta(days=HORIZON_DAYS))

    # 舊資料中，從今天或日後搬走的時段也屬於同日拆排，漏做補排的原日是過去。
    moves = [s for s in data["sessions"] if s["status"] == "moved" and s.get("makeup_ids")
             and (s.get("split_same_day") or s["date"] >= t_iso)]
    separated = {(s["goal_id"], s["date"]) for s in moves}
    moved_ids = {sid for s in moves for sid in s["makeup_ids"]}
    separated.update((s["goal_id"], s["date"]) for s in data["sessions"] if s["id"] in moved_ids)

    kept = []
    for s in data["sessions"]:
        g = goals.get(s["goal_id"])
        if not g:
            continue
        future_plan = s["status"] == "planned" and s["date"] >= t_iso
        if future_plan and (g.get("done") or g.get("reminder_only") or (not stable and s["date"] > t_iso and not s.get("pinned"))):
            continue
        if future_plan:
            d = date.fromisoformat(s["date"])
            lo, hi = minutes(s["start"]), minutes(s["end"])
            if (g.get("due_time") or g.get("exam_event_id")) and hi > deadline_end(g, s["date"]):
                continue
            if any(b_lo < hi and lo < b_hi for b_lo, b_hi in day_busy(data, d, include_study_windows=True)):
                continue  # 行程後來加在這段時間（或改期移過來）：讀書時段讓開，重新排
            if s["date"] > t_iso and not s.get("pinned"):
                w_lo, w_hi = window(st, d)
                late = hi > deadline_end(g, s["date"])
                if lo < w_lo or hi > w_hi or late or d > end:
                    continue  # 可讀書時間或截止日改了，這段已經不在範圍裡
        kept.append(s)

    if stable:
        kept = _trim_kept(data, kept, goals, today)
    for s in kept:  # 階段可能改過（或提早完成），未來時段的標籤跟著更新
        if s["status"] == "planned" and s["date"] >= t_iso and not s.get("from"):
            s["stage"] = stage_for(goals[s["goal_id"]], s["date"])

    occ: dict[str, list[tuple[int, int]]] = defaultdict(list)
    used: dict[str, int] = defaultdict(int)
    goal_day: dict[tuple[str, str], int] = defaultdict(int)
    busy_cache: dict[str, bool] = {}

    def ensure_day(d: date) -> str:
        iso = d.isoformat()
        if iso not in busy_cache:
            occ[iso].extend(day_busy(data, d, include_study_windows=True))
            busy_cache[iso] = True
        return iso

    for s in kept:
        if s["status"] in ("planned", "done", "partial"):
            iso = ensure_day(date.fromisoformat(s["date"]))
            length = minutes(s["end"]) - minutes(s["start"])
            occ[iso].append((minutes(s["start"]), minutes(s["end"])))
            used[iso] += length
            goal_day[(s["goal_id"], iso)] += length

    new: list[dict] = []
    next_n = int(data.get("next_session", 1))
    cap_goal = int(float(st["max_goal_hours_per_day"]) * 60)
    pref = max(STEP, int(st.get("session_minutes", 90)) // STEP * STEP)
    now = now_minute(st)

    # 今天回報過「沒做」：今天就不再排新的（剩下的從明天開始）；回報過做完／做一部分：只排在那段之後
    reported = [s for s in kept if s["date"] == t_iso and s["status"] in ("missed", "partial", "done") and s.get("pinned")]
    today_floor = 24 * 60 if any(s["status"] == "missed" for s in reported) else \
        max((minutes(s["end"]) for s in reported), default=0)

    def place(g: dict, need_h: float, days: list[date]) -> float:
        nonlocal next_n
        need = int(round(need_h * 2)) * STEP
        placed = 0
        exhausted: set[str] = set()
        while need - placed >= STEP:
            cands = []
            for d in days:
                iso = ensure_day(d)
                if iso in exhausted:
                    continue
                key = (g["id"], iso)
                if key in separated and goal_day[key]:
                    continue
                room = min(capacity_minutes(st, d) - used[iso], cap_goal - goal_day[(g["id"], iso)])
                if room < STEP:
                    exhausted.add(iso)
                    continue
                # 優先：這個目標當天還沒排、當天排得最少的日子、越早越好 → 每天都有一點，不會全擠在週末
                cands.append((goal_day[(g["id"], iso)] > 0, used[iso] // 60, iso, d, room))
            if not cands:
                break
            cands.sort()
            _, _, iso, d, room = cands[0]
            left = need - placed
            length = min(pref, left, room)
            if 0 < left - length < STEP * 2:  # 不要留下太零碎的尾巴
                length = min(left, room, pref + STEP * 2)
            length = length // STEP * STEP
            lo, hi = window(st, d)
            hi = min(hi, deadline_end(g, iso))
            if d == today and now is not None:
                lo = max(lo, now)  # 今天只排還沒過去的時間
            if d == today:
                lo = max(lo, today_floor)  # 回報過的時段之前不再塞新的
            stage = stage_for(g, iso)
            mine = [s for s in new if s["goal_id"] == g["id"] and s["date"] == iso]
            # 同一目標當天已有時段：前後各留 30 分鐘，避免排出「18:00–19:30、19:30–20:00」這種黏在一起的兩段
            spaced = occ[iso] + [(minutes(s["start"]) - STEP, minutes(s["end"]) + STEP) for s in mine]
            start, joined = None, None
            while length >= STEP:
                start = first_fit(lo, hi, occ[iso], length)
                if start is None:
                    length -= STEP
                    continue
                joined = next((s for s in mine if s["stage"] == stage and minutes(s["end"]) - minutes(s["start"]) + length <= MAX_SESSION
                               and start in (minutes(s["end"]), minutes(s["start"]) - length)), None)
                if not joined and any(start in (minutes(s["end"]), minutes(s["start"]) - length) for s in mine):
                    start = first_fit(lo, hi, spaced, length) or start  # 合併不了：另找有間隔的位置，找不到才相鄰
                break
            if start is None:
                exhausted.add(iso)
                continue
            if joined:  # 接在同目標同階段的時段前後：直接延長那一段
                if start == minutes(joined["end"]):
                    joined["end"] = hhmm(start + length)
                else:
                    joined["start"] = hhmm(start)
            else:
                s = {"id": f"s{next_n}", "goal_id": g["id"], "date": iso, "start": hhmm(start), "end": hhmm(start + length),
                     "stage": stage, "status": "planned", "pinned": False}
                next_n += 1
                new.append(s)
            occ[iso].append((start, start + length))
            used[iso] += length
            goal_day[(g["id"], iso)] += length
            placed += length
        return placed / 60

    def fits(g: dict, d: date, length: int) -> bool:
        """這天放得下一整段 length 分鐘嗎（每天上限、單一目標上限、要有連續的空檔）。"""
        iso = ensure_day(d)
        if min(capacity_minutes(st, d) - used[iso], cap_goal - goal_day[(g["id"], iso)]) < length:
            return False
        lo, hi = window(st, d)
        hi = min(hi, deadline_end(g, iso))
        if d == today:
            lo = max(lo, today_floor, now if now is not None else lo)
        return first_fit(lo, hi, occ[iso], length) is not None

    def hours_where(gid: str, cond) -> float:
        return sum(session_hours(s) for s in kept + new if s["goal_id"] == gid and cond(s))

    def done_where(gid: str, cond) -> float:
        return sum(planning_credit(s) for s in kept + new if s["goal_id"] == gid and cond(s))

    shortfall: dict[str, float] = {}
    deadline_goals = sorted((g for g in active if g["type"] == "deadline"),
                            key=lambda g: (g["due"], g.get("due_time") or "00:00", PRIORITY_RANK.get(g.get("priority", "normal"), 1)))
    weekly_goals = sorted((g for g in active if g["type"] == "weekly"),
                          key=lambda g: PRIORITY_RANK.get(g.get("priority", "normal"), 1))
    for g in deadline_goals:
        due = parse_date(g["due"])
        last = min(due if deadline_end(g, g["due"]) else due - timedelta(days=1), end)
        done_h = done_where(g["id"], lambda s: True)
        kept_h = hours_where(g["id"], lambda s: s["status"] == "planned" and s["date"] >= t_iso)
        remaining = float(g["total_hours"]) - done_h - credited_hours(g) - kept_h
        if remaining < 0.5:
            continue
        days = [today + timedelta(days=i) for i in range(0, (last - today).days + 1)]
        left = remaining
        for i in range(0, len(days), 7):
            block = days[i:i + 7]
            share = round_half(left * len(block) / (len(days) - i))
            left -= place(g, min(share, left), block)
        if left >= 0.5:
            left -= place(g, left, days)
        if left >= 0.5:
            shortfall[g["id"]] = round(left, 1)

    week0 = today - timedelta(days=today.weekday())
    for g in weekly_goals:
        for w in range(0, WEEKLY_HORIZON_DAYS // 7 + 1):
            ws = week0 + timedelta(days=7 * w)
            days = [ws + timedelta(days=i) for i in range(7) if today <= ws + timedelta(days=i) <= end]
            if not days:
                continue
            in_week = lambda s: session_week(s) == ws.isoformat()  # noqa: E731
            already = done_where(g["id"], in_week) + hours_where(
                g["id"], lambda s: in_week(s) and s["status"] == "planned" and s["date"] >= t_iso)
            need = float(g["weekly_hours"]) - already
            if g.get("days_per_week"):
                # 「每週 N 天、每次 M 分鐘」：一天最多一段，沒排過的日子平均挑，不會全擠在週末
                per = per_day_hours(g)
                have = {s["date"] for s in kept + new if s["goal_id"] == g["id"] and in_week(s)
                        and s["status"] in ("planned", "done", "partial")}
                free = [d for d in days if d.isoformat() not in have]
                # 這週已經過去的日子補不回來：最多排到剩下的天數，不算「空檔不夠」
                want = min(int(g["days_per_week"]) - len(have), round(need / per) if need >= 0.5 else 0, len(free))
                ok = [d for d in free if fits(g, d, int(round(per * 60)))]  # 放得下一整段的日子才排，不留零碎段
                taken = {date.fromisoformat(x) for x in have}
                got = 0
                for d in spread(ok, want):
                    if place(g, per, [d]) >= per - 0.01:
                        got += 1
                        taken.add(d)
                while got < want:  # 平均挑的日子臨時排不下：從剩下的日子挑離已排日子最遠的
                    rest = [d for d in ok if d not in taken]
                    if not rest:
                        break
                    d = max(rest, key=lambda x: (min((abs((x - y).days) for y in taken), default=7), -x.toordinal()))
                    taken.add(d)
                    if place(g, per, [d]) >= per - 0.01:
                        got += 1
                if got < want and w == 0:
                    shortfall[g["id"]] = round((want - got) * per, 1)
            elif need >= 0.5:
                short = need - place(g, need, days)
                if short >= 0.5 and w == 0:
                    shortfall[g["id"]] = round(short, 1)

    data["sessions"] = sorted(kept + new, key=lambda s: (s["date"], s["start"]))
    data["next_session"] = next_n
    for g in deadline_goals:  # 排完再把階段對齊到實際的時段
        align_stages(data, g, today)
    data["plan"] = {"planned_on": t_iso, "horizon_end": end.isoformat(), "shortfall": shortfall}
    return data["plan"]


def _trim_kept(data: dict, kept: list[dict], goals: dict, today: date) -> list[dict]:
    """保留模式的整理：未來沒固定的時段，超過每天上限、或目標用不到那麼多時數的，從最晚的開始拿掉。"""
    st = data["settings"]
    t_iso = today.isoformat()
    movable = lambda s: s["status"] == "planned" and s["date"] > t_iso and not s.get("pinned")  # noqa: E731
    drop: set[str] = set()
    # 每天上限、單一目標每日上限（設定可能剛改小）
    used: dict[str, int] = defaultdict(int)
    goal_day: dict[tuple[str, str], int] = defaultdict(int)
    cap_goal = int(float(st["max_goal_hours_per_day"]) * 60)
    for s in sorted(kept, key=lambda s: (movable(s), s["date"], s["start"])):
        if s["status"] not in ("planned", "done", "partial"):
            continue
        length = minutes(s["end"]) - minutes(s["start"])
        d = date.fromisoformat(s["date"])
        if movable(s) and (used[s["date"]] + length > capacity_minutes(st, d)
                           or goal_day[(s["goal_id"], s["date"])] + length > cap_goal):
            drop.add(s["id"])
            continue
        used[s["date"]] += length
        goal_day[(s["goal_id"], s["date"])] += length
    # 時數變少（總時數改小、階段提早完成、每週時數改小）：多出來的從最晚的拿掉
    for g in goals.values():
        if g.get("done"):
            continue
        mine = [s for s in kept if s["goal_id"] == g["id"] and s["id"] not in drop]
        future = sorted((s for s in mine if s["status"] == "planned" and s["date"] >= t_iso),
                        key=lambda s: (s["date"], s["start"]), reverse=True)
        if g["type"] == "deadline":
            extra = (sum(planning_credit(s) for s in mine) + credited_hours(g) + sum(session_hours(s) for s in future)
                     - float(g["total_hours"]))
            # 用不到的時數：從最晚的開始拿掉（今天還沒回報的也算，例如階段打勾提早做完），拿整段太多就縮短最後一段
            spare = lambda s: s["status"] == "planned" and s["date"] >= t_iso and not s.get("pinned")  # noqa: E731
            for s in future:
                if extra < 0.5:
                    break
                if not spare(s):
                    continue
                h = session_hours(s)
                if h <= extra + 0.25:
                    drop.add(s["id"])
                    extra -= h
                else:
                    cut = int(extra * 2) / 2
                    s["end"] = hhmm(minutes(s["start"]) + int(round((h - cut) * 60)))
                    extra -= cut
        else:
            for wk in {session_week(s) for s in future}:
                in_wk = [s for s in mine if session_week(s) == wk]
                fut = [s for s in future if session_week(s) == wk]
                extra = (sum(planning_credit(s) for s in in_wk) + sum(session_hours(s) for s in fut)
                         - float(g["weekly_hours"]))
                for s in fut:
                    if extra < 0.5:
                        break
                    if movable(s) and session_hours(s) <= extra + 0.25:
                        drop.add(s["id"])
                        extra -= session_hours(s)
    return [s for s in kept if s["id"] not in drop]


# ---------- 排程變動：告訴使用者「哪一段挪到哪裡」 ----------

def diff_sessions(before: list[dict], after: list[dict], goals: list[dict], today: date) -> dict:
    """比較重排前後「今天起還沒做的讀書時段」，整理成：挪動（原本→現在）、新增、取消。
    同一個目標的時段依時間先後一一配對；時間完全相同的不算變動。"""
    t_iso = today.isoformat()
    titles = {g["id"]: g["title"] for g in goals}

    def future(ss: list[dict]) -> dict[str, dict]:
        return {s["id"]: s for s in ss if s["status"] == "planned" and s["date"] >= t_iso}

    fb, fa = future(before), future(after)
    removed = [s for k, s in fb.items() if k not in fa or (fa[k]["date"], fa[k]["start"], fa[k]["end"]) !=
               (s["date"], s["start"], s["end"])]
    added = [s for k, s in fa.items() if k not in fb or (fb[k]["date"], fb[k]["start"], fb[k]["end"]) !=
             (s["date"], s["start"], s["end"])]
    slot = lambda s: (s["goal_id"], s["date"], s["start"], s["end"])  # noqa: E731
    same = {slot(s) for s in removed} & {slot(s) for s in added}  # 完整重排時 id 變了但時間沒變
    removed = sorted((s for s in removed if slot(s) not in same), key=lambda s: (s["date"], s["start"]))
    added = sorted((s for s in added if slot(s) not in same), key=lambda s: (s["date"], s["start"]))

    def brief(s: dict) -> dict:
        return {"id": s["id"], "goal_id": s["goal_id"], "goal": titles.get(s["goal_id"], ""), "stage": s.get("stage"),
                "date": s["date"], "start": s["start"], "end": s["end"]}

    def planned_hours(ss: dict[str, dict], gid: str) -> float:
        return sum(session_hours(s) for s in ss.values() if s["goal_id"] == gid)

    moves, new, cancelled = [], [], []
    for gid in dict.fromkeys(s["goal_id"] for s in removed + added):
        r = [s for s in removed if s["goal_id"] == gid]
        a = [s for s in added if s["goal_id"] == gid]
        for x, y in zip(r, a):
            moves.append({"from": brief(x), "to": brief(y)})
        # 拿掉的時段要說清楚時數去哪了：這個目標之後排的總時數沒變少＝併到其他時段；變少＝少排了這麼多
        lost = round(planned_hours(fb, gid) - planned_hours(fa, gid), 1)
        cancelled += [{**brief(x), "lost_hours": max(lost, 0.0)} for x in r[len(a):]]
        new += [brief(y) for y in a[len(r):]]
    return {"moves": moves, "added": new, "removed": cancelled}


def slot_text(s: dict) -> str:
    return f"{md(s['date'])} {s['start']}–{s['end']}"


def describe_changes(ch: dict, focus_goal: str | None = None, limit: int = 4) -> str:
    """把排程變動寫成一句話。focus_goal 是這次操作本身的目標（新增目標時排的時段是預期中的，只報數量）。"""
    parts = []
    for m in ch["moves"][:limit]:
        f, t = m["from"], m["to"]
        parts.append(f"「{f['goal']}」{slot_text(f)} → {slot_text(t)}")
    if len(ch["moves"]) > limit:
        parts.append(f"另外 {len(ch['moves']) - limit} 段也挪了")
    mine = [s for s in ch["added"] if s["goal_id"] == focus_goal]
    others = [s for s in ch["added"] if s["goal_id"] != focus_goal]
    if mine:
        parts.append(f"排了 {len(mine)} 段新的時段，第一段在 {slot_text(mine[0])}")
    for s in others[:limit]:
        parts.append(f"「{s['goal']}」加了一段 {slot_text(s)}")
    for s in ch["removed"][:limit]:
        why = f"（少排了 {s['lost_hours']:g} 小時）" if s.get("lost_hours") else "（時數併到其他時段）"
        parts.append(f"「{s['goal']}」{slot_text(s)} 這段拿掉了{why}")
    return "；".join(parts)


def earliest_slot(data: dict, length: int, d_from: date, d_to: date, after_minute: int | None = None) -> dict | None:
    """補排用：在 d_from～d_to 之間找最早、放得下 length 分鐘的空檔（遵守可讀書範圍與每日上限）。"""
    st = data["settings"]
    d = d_from
    while d <= d_to:
        iso = d.isoformat()
        occupied = day_busy(data, d, include_study_windows=True)
        used = 0
        for s in data["sessions"]:
            if s["date"] == iso and s["status"] in ("planned", "done", "partial"):
                occupied.append((minutes(s["start"]), minutes(s["end"])))
                used += minutes(s["end"]) - minutes(s["start"])
        lo, hi = window(st, d)
        if d == d_from and after_minute is not None:
            lo = max(lo, after_minute)
        if capacity_minutes(st, d) - used >= length:
            start = first_fit(lo, hi, occupied, length)
            if start is not None:
                return {"date": iso, "start": hhmm(start), "end": hhmm(start + length)}
        d += timedelta(days=1)
    return None


# ---------- 進度、今天、每週回顧 ----------

def week_range(d: date) -> tuple[str, str]:
    ws = d - timedelta(days=d.weekday())
    return ws.isoformat(), (ws + timedelta(days=6)).isoformat()


def session_week(s: dict) -> str:
    return s.get("makeup_week") or week_range(date.fromisoformat(s["date"]))[0]


def missed_sessions(data: dict, today: date) -> list[dict]:
    lo = (today - timedelta(days=MISSED_LOOKBACK)).isoformat()
    goals = {g["id"]: g for g in data["goals"] if not g.get("done")}
    return [s for s in data["sessions"]
            if s["status"] == "planned" and lo <= s["date"] < today.isoformat() and s["goal_id"] in goals]


def repeated_sessions(data: dict, today: date) -> list[dict]:
    """同一天同一目標排兩段以上就提醒，階段不同也算；已完成的時段不移動。"""
    goals = {g["id"]: g for g in data["goals"] if not g.get("done")}
    groups = defaultdict(list)
    for s in data["sessions"]:
        if s["date"] >= today.isoformat() and s["status"] in ("planned", "done", "partial") and s["goal_id"] in goals:
            groups[(s["date"], s["goal_id"])].append(s)
    result = []
    for (day, gid), sessions in sorted(groups.items()):
        if len(sessions) < 2:
            continue
        sessions.sort(key=lambda s: (s["start"], s["id"]))
        planned = [s for s in sessions if s["status"] == "planned"]
        extra = planned if len(planned) < len(sessions) else planned[1:]
        if extra:
            result.append({"date": day, "goal_id": gid, "goal": goals[gid]["title"], "count": len(sessions),
                           "session_ids": [s["id"] for s in extra]})
    return result


def goal_progress(data: dict, g: dict, today: date) -> dict:
    t_iso = today.isoformat()
    ss = [s for s in data["sessions"] if s["goal_id"] == g["id"] and s["status"] in ("planned", "done", "partial")]
    done_h = sum(credit(s) for s in ss) + credited_hours(g)  # 含打勾提早做完的階段
    planned_h = sum(session_hours(s) for s in ss if s["status"] == "planned" and s["date"] >= t_iso)
    missed = [s for s in missed_sessions(data, today) if s["goal_id"] == g["id"]]
    missed_h = sum(session_hours(s) for s in missed)
    ws, we = week_range(today)
    in_week = [s for s in ss if ws <= s["date"] <= we]
    week_done = sum(credit(s) for s in in_week)
    week_target = float(g["weekly_hours"]) if g["type"] == "weekly" else sum(session_hours(s) for s in in_week)
    week_missed = sum(session_hours(s) for s in in_week if s["status"] == "planned" and s["date"] < t_iso)
    shortfall = (data.get("plan") or {}).get("shortfall", {}).get(g["id"], 0)
    future = [s["date"] for s in ss if s["status"] == "planned" and s["date"] >= t_iso]
    out = {"done_hours": round(done_h, 1), "planned_hours": round(planned_h, 1), "missed_hours": round(missed_h, 1),
           "missed_ids": [s["id"] for s in missed], "shortfall": shortfall,
           "week": {"start": ws, "target": round(week_target, 1), "done": round(week_done, 1),
                    "missed": round(week_missed, 1)},
           # 現在的階段＝下一段要讀的時段排的階段（跟行事曆一致）；沒有時段才照日期推算
           "current_stage": next((s.get("stage") for s in sorted(ss, key=lambda s: (s["date"], s["start"]))
                                  if s["status"] == "planned" and s["date"] >= t_iso and s.get("stage")),
                                 None) or stage_for(g, t_iso), "finish": max(future) if future else None}
    if g["type"] == "deadline":
        total = float(g["total_hours"])
        out["total_hours"] = total
        out["percent"] = min(100, round(done_h / total * 100)) if total else 0
        days_left = (parse_date(g["due"]) - today).days
        out["days_left"] = days_left
        if g.get("done"):
            out["forecast"] = "已完成 🌸"
        elif days_left < 0:
            out["forecast"] = f"已經過了截止日（{md(g['due'])}）"
        elif g.get("reminder_only"):
            out["forecast"] = "只記截止"
        elif shortfall:
            out["forecast"] = f"照現在的空檔，截止前還差 {shortfall:g} 小時"
        elif out["finish"]:
            early = (parse_date(g["due"]) - date.fromisoformat(out["finish"])).days
            out["forecast"] = f"照計畫 {md(out['finish'])} 做完，比截止早 {early} 天"
        else:
            out["forecast"] = "時數都排好了"
        out["status"] = "risk" if shortfall or days_left < 0 else "behind" if missed_h else "ok"
    else:
        out["percent"] = min(100, round(week_done / week_target * 100)) if week_target else 0
        out["forecast"] = f"這週 {week_done:g} / {week_target:g} 小時"
        if g.get("days_per_week"):
            n = int(g["days_per_week"])
            done_days = len({s["date"] for s in in_week if s["status"] in ("done", "partial")})
            out["week"]["days_target"], out["week"]["days_done"] = n, done_days
            out["percent"] = min(100, round(done_days / n * 100))
            out["forecast"] = f"這週 {done_days} / {n} 天（每次 {per_day_hours(g) * 60:g} 分鐘）"
        out["status"] = "risk" if shortfall else "behind" if week_missed else "ok"
    return out


SHOWN = ("planned", "done", "partial", "missed")  # 回顧與統計保留「沒做」的歷史紀錄。
CALENDAR_STATUSES = ("planned", "done", "partial")


def per_day_hours(g: dict) -> float:
    """每週 N 天的目標，每次要排多久（以 30 分鐘為單位）。"""
    return max(0.5, round_half(float(g["weekly_hours"]) / int(g["days_per_week"])))


def spread(days: list[date], k: int) -> list[date]:
    """從 days 平均挑 k 天（例如 7 天挑 3 天 → 一、三、五／六），挑剩的不回傳。"""
    if k <= 0 or not days:
        return []
    if k >= len(days):
        return list(days)
    return [days[min(len(days) - 1, round(i * len(days) / k))] for i in range(k)]


def calendar_sessions(data: dict, day: date) -> list[dict]:
    """行事曆只保留仍有效的安排或實際完成部分，已沒做／移走的時段不占日期標記。"""
    sessions = []
    for s in data["sessions"]:
        if s["date"] != day.isoformat() or s["status"] not in CALENDAR_STATUSES:
            continue
        shown = dict(s)
        if s["status"] == "partial":
            done = int(round(credit(s) * 60))
            if not done:
                continue
            shown["end"] = hhmm(minutes(s["start"]) + done)
        sessions.append(shown)
    return sorted(sessions, key=lambda s: (s["start"], s["id"]))


def today_view(data: dict, today: date) -> dict:
    t_iso = today.isoformat()
    goals = {g["id"]: g for g in data["goals"]}

    def with_goal(s: dict) -> dict:
        return {**s, "goal_title": goals[s["goal_id"]]["title"], "hours": session_hours(s)}

    return {"date": t_iso, "weekday": WEEKDAYS[today.weekday()],
            "events": events_on(data["events"], today),
            "sessions": [with_goal(s) for s in calendar_sessions(data, today)],
            "missed": [with_goal(s) for s in missed_sessions(data, today)]}


def weekly_review(data: dict, today: date, week_start: date | None = None) -> dict:
    """每週回顧：每個目標這週做了多少、沒做到多少，落後時提供可以一鍵執行的選項。"""
    ws = week_start or (today - timedelta(days=today.weekday()))
    we = ws + timedelta(days=6)
    rows = []
    for g in data["goals"]:
        if g.get("done"):
            continue
        ss = [s for s in data["sessions"] if s["goal_id"] == g["id"] and ws.isoformat() <= s["date"] <= we.isoformat()
              and s["status"] in ("planned", "done", "partial")]
        done_h = sum(credit(s) for s in ss)
        missed = [s for s in ss if s["status"] == "planned" and s["date"] < today.isoformat()]
        missed_h = sum(session_hours(s) for s in missed)
        target = float(g["weekly_hours"]) if g["type"] == "weekly" else sum(session_hours(s) for s in ss)
        status = "done" if target and done_h >= target else "behind" if missed_h else "on_track"
        options = []
        if missed_h:
            options.append({"kind": "makeup", "label": f"把沒做的 {missed_h:g} 小時補到最近的空檔",
                            "tool": "reschedule_missed", "args": {"goal_id": g["id"]}})
            if g["type"] == "weekly" and float(g["weekly_hours"]) > 0.5:
                lower = max(0.5, round_half(float(g["weekly_hours"]) - missed_h))
                options.append({"kind": "lower", "label": f"每週目標改成 {lower:g} 小時",
                                "tool": "update_goal", "args": {"goal_id": g["id"], "weekly_hours": lower}})
            if g["type"] == "deadline" and not g.get("fixed_due"):
                new_due = (parse_date(g["due"]) + timedelta(days=7)).isoformat()
                options.append({"kind": "extend", "label": f"截止日延後一週到 {md(new_due)}",
                                "tool": "update_goal", "args": {"goal_id": g["id"], "due": new_due}})
        rows.append({"goal_id": g["id"], "title": g["title"], "type": g["type"], "target": round(target, 1),
                     "done": round(done_h, 1), "missed": round(missed_h, 1), "status": status, "options": options})
    return {"week_start": ws.isoformat(), "week_end": we.isoformat(), "goals": rows}


# ---------- 數據、日報、週報 ----------

def stats(data: dict, today: date) -> dict:
    """今天、這週的完成數據與每日長條圖資料；全部由程式計算。"""
    t_iso = today.isoformat()
    goals = {g["id"]: g for g in data["goals"]}
    ss = [s for s in data["sessions"] if s["goal_id"] in goals]
    todays = calendar_sessions({"sessions": ss}, today)
    ws, we = week_range(today)
    week = [s for s in ss if ws <= s["date"] <= we and s["status"] in SHOWN]
    days = []
    for i in range(7):
        iso = (date.fromisoformat(ws) + timedelta(days=i)).isoformat()
        mine = [s for s in week if s["date"] == iso]
        days.append({"date": iso, "done": round(sum(credit(s) for s in mine), 1),
                     "planned": round(sum(session_hours(s) for s in mine), 1)})
    lw_s, lw_e = week_range(today - timedelta(days=7))
    last_week = sum(credit(s) for s in ss if lw_s <= s["date"] <= lw_e)
    streak, d = 0, today
    if not any(s["date"] == t_iso and credit(s) > 0 for s in ss):
        d = today - timedelta(days=1)  # 今天還沒做不算斷，從昨天往回數
    while any(s["date"] == d.isoformat() and credit(s) > 0 for s in ss):
        streak += 1
        d -= timedelta(days=1)
    past_week = [s for s in week if s["date"] <= t_iso]
    finished = [s for s in past_week if s["status"] in ("done", "partial")]
    return {
        "today": {"total": len(todays), "done": sum(s["status"] == "done" for s in todays),
                  "partial": sum(s["status"] == "partial" for s in todays),
                  "left": sum(s["status"] == "planned" for s in todays),
                  "done_hours": round(sum(credit(s) for s in todays), 1),
                  "left_hours": round(sum(session_hours(s) for s in todays if s["status"] == "planned"), 1)},
        "week": {"start": ws, "end": we, "total": len(week), "done": sum(s["status"] == "done" for s in week),
                 "partial": sum(s["status"] == "partial" for s in week),
                 "missed": sum(s["status"] in ("missed",) or (s["status"] == "planned" and s["date"] < t_iso)
                               for s in week),
                 "left": sum(s["status"] == "planned" and s["date"] >= t_iso for s in week),
                 "done_hours": round(sum(credit(s) for s in week), 1),
                 "planned_hours": round(sum(session_hours(s) for s in week), 1),
                 "rate": round(len(finished) / len(past_week) * 100) if past_week else None,
                 "last_week_hours": round(last_week, 1)},
        "days": days, "streak": streak}


def _session_line(s: dict, goals: dict) -> str:
    mark = {"done": "✓", "partial": "◐", "missed": "✕", "planned": "○", "skipped": "－"}.get(s["status"], "·")
    stage = f"｜{s['stage']}" if s.get("stage") else ""
    extra = ""
    if s["status"] == "partial":
        extra = (f"（約完成 {s['progress_percent']}%）" if s.get("progress_percent") is not None
                 else f"（做了 {credit(s) * 60:.0f} 分鐘）")
    if s["status"] in ("done", "partial") and s.get("actual_minutes"):
        extra += f"（實際花了 {s['actual_minutes']} 分鐘）"
    if s["status"] == "missed" and s.get("miss_reason") in MISS_REASONS:
        extra += f"（{MISS_REASONS[s['miss_reason']]}）"
    if s.get("note"):
        extra += f"：{s['note']}"
    return f"{mark} {s['start']}–{s['end']} {goals[s['goal_id']]['title']}{stage}{extra}"


def daily_report(data: dict, day: date) -> dict:
    """日報：今天做了什麼、沒做到什麼、做到哪、明天要做什麼。純文字，可以直接複製。"""
    iso = day.isoformat()
    goals = {g["id"]: g for g in data["goals"]}
    ss = sorted((s for s in data["sessions"] if s["date"] == iso and s["goal_id"] in goals and s["status"] in
                 SHOWN + ("skipped",)), key=lambda s: s["start"])
    done_h = sum(credit(s) for s in ss)
    plan_h = sum(session_hours(s) for s in ss)
    tomorrow = day + timedelta(days=1)
    nxt = sorted((s for s in data["sessions"] if s["date"] == tomorrow.isoformat() and s["status"] == "planned"
                  and s["goal_id"] in goals), key=lambda s: s["start"])
    evs = events_on(data["events"], day)
    t_iso = get_today(data["settings"]).isoformat()
    future = iso > t_iso  # 還沒到的日子：只是預告，不能說「沒做到」
    lines = [f"Bloomly 日報 {md(iso)}" + ("（預告）" if future else ""), ""]
    lines.append(f"讀書：預計 {plan_h:g} 小時" if future else
                 f"讀書：完成 {done_h:g} / {plan_h:g} 小時" + (f"（{round(done_h / plan_h * 100)}%）" if plan_h else ""))
    lines += ["  " + _session_line(s, goals) for s in ss] or ["  這天沒有排讀書"]
    if evs:
        lines += ["", "行程："] + [f"  {e['start']}–{e['end']} {e['title']}" for e in evs]
    notes = [s for s in ss if s.get("note")]
    if notes:
        lines += ["", "做到哪："] + [f"  {goals[s['goal_id']]['title']}：{s['note']}" for s in notes]
    missed = [s for s in ss if s["status"] == "missed" or s["status"] == "planned" and iso < t_iso]
    waiting = [s for s in ss if s["status"] == "planned" and iso == t_iso]
    if missed:
        hours = sum(session_hours(s) for s in missed)
        lines += ["", f"有 {len(missed)} 段沒做到（{hours:g} 小時），Bloomly 會自動補排到之後的空檔。"]
    if waiting:
        lines += ["", f"還有 {len(waiting)} 段還沒回報，做完記得按「已完成」。"]
    lines += ["", f"明天 {md(tomorrow.isoformat())}："]
    lines += [f"  ○ {s['start']}–{s['end']} {goals[s['goal_id']]['title']}" + (f"｜{s['stage']}" if s.get("stage") else "")
              for s in nxt] or ["  沒有排讀書"]
    return {"kind": "daily", "date": iso, "done_hours": round(done_h, 1), "planned_hours": round(plan_h, 1),
            "text": "\n".join(lines)}


def weekly_report(data: dict, today: date, week_start: date | None = None) -> dict:
    """週報：每個目標這週的完成度、做到哪、下週計畫、接下來兩週的考試與截止日、需要注意的問題。"""
    ws = week_start or (today - timedelta(days=today.weekday()))
    we = ws + timedelta(days=6)
    review = weekly_review(data, today, ws)
    goals = {g["id"]: g for g in data["goals"]}
    ss = [s for s in data["sessions"] if ws.isoformat() <= s["date"] <= we.isoformat() and s["goal_id"] in goals]
    by_day = defaultdict(float)
    for s in ss:
        by_day[s["date"]] += credit(s)
    total = sum(by_day.values())
    target = sum(r["target"] for r in review["goals"])
    lines = [f"Bloomly 週報 {md(ws.isoformat())}–{md(we.isoformat())}", "",
             f"這週讀了 {total:g} 小時" + (f"，計畫 {target:g} 小時（{round(total / target * 100)}%）" if target else "")]
    lw = sum(credit(s) for s in data["sessions"] if (ws - timedelta(days=7)).isoformat() <= s["date"] < ws.isoformat())
    if lw:
        lines.append(f"上週 {lw:g} 小時，" + ("多了" if total >= lw else "少了") + f" {abs(total - lw):g} 小時")
    if by_day:
        best = max(by_day, key=by_day.get)
        if by_day[best]:
            lines.append(f"讀最多的一天：{md(best)}（{by_day[best]:g} 小時）")
    ins = report_insights(ss)
    if ins["timed"]:
        diff = ins["actual_hours"] - ins["planned_hours"]
        lines.append(f"估時準不準：{ins['timed']} 段有記實際時間，排定 {ins['planned_hours']:g} 小時、實際 {ins['actual_hours']:g} 小時"
                     + (f"（{'多' if diff > 0 else '少'}花 {abs(diff):.1f} 小時）" if abs(diff) >= 0.05 else "（剛剛好）"))
    if ins["reasons"]:
        lines.append("沒做到的原因：" + "、".join(f"{MISS_REASONS[k]} {n} 次" for k, n in ins["reasons"].items()))
    lines += ["", "各目標："]
    for r in review["goals"]:
        word = {"done": "✓ 達成", "behind": f"沒做到 {r['missed']:g} 小時", "on_track": "進行中"}[r["status"]]
        lines.append(f"  {r['title']}：{r['done']:g} / {r['target']:g} 小時，{word}")
        g = goals[r["goal_id"]]
        if g["type"] == "deadline":
            p = goal_progress(data, g, today)
            lines.append(f"    總進度 {p['percent']}%，現在在「{p['current_stage'] or '—'}」；{p['forecast']}")
        for s in [x for x in ss if x["goal_id"] == g["id"] and x.get("note")][-2:]:
            lines.append(f"    做到哪（{md(s['date'])}）：{s['note']}")
    ns, ne = we + timedelta(days=1), we + timedelta(days=7)
    nxt = defaultdict(float)
    for s in data["sessions"]:
        if ns.isoformat() <= s["date"] <= ne.isoformat() and s["status"] == "planned" and s["goal_id"] in goals:
            nxt[goals[s["goal_id"]]["title"]] += session_hours(s)
    lines += ["", f"下週 {md(ns.isoformat())}–{md(ne.isoformat())} 計畫："]
    lines += [f"  {k}：{v:g} 小時" for k, v in nxt.items()] or ["  還沒有排"]
    soon = [e for e in data["events"] if e["kind"] == "exam" and e.get("date") and
            today.isoformat() <= e["date"] <= (today + timedelta(days=14)).isoformat()]
    dues = [g for g in data["goals"] if g["type"] == "deadline" and not g.get("done") and
            today.isoformat() <= g["due"] <= (today + timedelta(days=14)).isoformat()]
    if soon or dues:
        lines += ["", "接下來兩週："]
        lines += [f"  {md(e['date'])} {e['title']}（考試）" for e in soon]
        exam_ids = {e["id"] for e in soon}
        lines += [f"  {md(g['due'])} {g.get('due_time') or ''} {g['title']} 截止" for g in dues
                  if g.get("exam_event_id") not in exam_ids and g["title"] not in {e["title"] for e in soon}]
    risks = [i["message"] for i in run_checks(data) if i["level"] == "error"]
    if risks:
        lines += ["", "要注意："] + [f"  ⚠ {m}" for m in risks[:4]]
    return {"kind": "weekly", "week_start": ws.isoformat(), "done_hours": round(total, 1),
            "planned_hours": round(target, 1), "text": "\n".join(lines)}


# ---------- 檢查 ----------

def _issue(level: str, category: str, ref: str | None, message: str, **extra: Any) -> dict:
    return {"level": level, "category": category, "ref": ref, "message": message, **extra}


def overlaps_ok(a: dict, b: dict) -> bool:
    """這兩個行程時間重疊也不算撞期：同名的課（課表匯入重複的同一門課）、考試排在上課時間（通常就是取代那堂課）、
    標成「在課堂上進行」的活動（例如上課時要報告）跟課重疊。
    不同的課互相重疊就是衝堂，要標撞期；conflict_decision 會請使用者向學校確認，不會自動挪動。"""
    kinds = {a["kind"], b["kind"]}
    if kinds == {"class"}:
        return " ".join(str(a.get("title", "")).split()) == " ".join(str(b.get("title", "")).split())
    if kinds == {"class", "exam"}:
        return True
    return "class" in kinds and (a.get("in_class") or b.get("in_class"))


def overlapping_events(data: dict, d: date) -> list[tuple[dict, dict]]:
    evs = [e for e in events_on(data["events"], d) if not e.get("time_pending")]
    pairs = []
    for i, a in enumerate(evs):
        for b in evs[i + 1:]:
            if overlaps_ok(a, b):
                continue
            if minutes(a["start"]) < minutes(b["end"]) and minutes(b["start"]) < minutes(a["end"]):
                pairs.append((a, b))
    return pairs


def run_checks(data: dict, days: int = 30) -> list[dict]:
    today = get_today(data["settings"])
    issues: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for i in range(days + 1):
        d = today + timedelta(days=i)
        for a, b in overlapping_events(data, d):
            key = tuple(sorted((a["id"], b["id"])))
            if key in seen:
                continue
            seen.add(key)
            decision = conflict_decision(a, b)
            msg = (f"{md(d.isoformat())}「{a['title']}」{a['start']}–{a['end']} 和「{b['title']}」"
                   f"{b['start']}–{b['end']} 時間重疊。{decision['advice']}")
            issues.append(_issue("error", "conflict", decision["move"] or b["id"], msg, date=d.isoformat(),
                                 event_ids=[a["id"], b["id"]], policy=decision))
        if d.isoformat() in data["settings"].get("blocked_dates", []):
            for e in events_on(data["events"], d):
                if e["kind"] != "class":
                    issues.append(_issue("warn", "conflict", e["id"],
                                         f"「{e['title']}」在你設為不可用的 {md(d.isoformat())}。"))
    shortfall = (data.get("plan") or {}).get("shortfall", {})
    for g in data["goals"]:
        if g.get("done"):
            continue
        if g["type"] == "deadline" and g["due"] < today.isoformat():
            issues.append(_issue("warn", "goal", g["id"], f"「{g['title']}」已經過了截止日 {md(g['due'])}，做完了嗎？"))
        elif g["id"] in shortfall:
            if g["type"] == "deadline":
                fix = "可以增加每天可讀書的時數、" + ("降低總時數" if g.get("fixed_due") else "延後截止日或降低總時數")
                issues.append(_issue("error", "goal", g["id"],
                                     f"「{g['title']}」照現在的空檔，截止前還差 {shortfall[g['id']]:g} 小時。{fix}。"))
            else:
                issues.append(_issue("warn", "goal", g["id"],
                                     f"「{g['title']}」這週的空檔不夠，還差 {shortfall[g['id']]:g} 小時。"))
        missed = [s for s in missed_sessions(data, today) if s["goal_id"] == g["id"]]
        if missed:
            hours = sum(session_hours(s) for s in missed)
            issues.append(_issue("warn", "missed", g["id"],
                                 f"「{g['title']}」最近有 {len(missed)} 段沒做（共 {hours:g} 小時），可以一鍵補排。",
                                 session_ids=[s["id"] for s in missed]))
    order = {"error": 0, "warn": 1, "info": 2}
    return sorted(issues, key=lambda x: order[x["level"]])


# ---------- 撞期優先政策 ----------
# 規則寫成程式而不是交給 LLM 判斷，同樣的輸入永遠得到同樣的結論，也能寫測試驗證。

TIER_LABEL = {1: "學校排定的課或考試", 2: "和別人約好的行程", 3: "個人行程"}
POLICY_TEXT = """# 撞期與重複預約的優先政策 v2

兩個行事曆上的行程時間重疊時，依序比較下列條件，決定「保留」哪一個、建議「移動」哪一個：

1. **層級**：學校排定的課或考試（不能改） > 和別人約好的行程（有參與者） > 個人行程。
2. **優先度**：使用者設定的 重要 > 一般 > 可延後。
3. **影響人數**：參與者較多的保留，因為改它要聯絡更多人。

例外（系統不自動決定，交給使用者）：
- 兩個都是學校排定的：請向學校或老師確認。
- 三個條件全部相同：請使用者決定。

其他規則：
- AI 排的讀書時段是彈性的，行事曆上的行程一定優先，排程器會自動把讀書時段挪到其他空檔。
- 要移動的行程如果有參與者，系統只會提出候選時段並產生訊息草稿，由使用者自己傳給組員；AI 不會代發訊息。
- 任何修改都要經過使用者確認才寫入。
"""


def policy_tier(e: dict) -> int:
    if e.get("kind") in ("exam", "class"):
        return 1
    return 2 if e.get("participants") else 3


def policy_key(e: dict) -> tuple[int, int, int]:
    return (policy_tier(e), PRIORITY_RANK.get(e.get("priority") or "normal", 1), -len(e.get("participants") or []))


def conflict_decision(a: dict, b: dict) -> dict[str, Any]:
    """依優先政策決定兩個重疊行程誰保留、誰移動；無法自動判斷時 needs_user=True。"""
    ka, kb = policy_key(a), policy_key(b)
    base = {"keep": None, "move": None, "needs_user": True, "contact_others": False}
    if ka[0] == 1 and kb[0] == 1:
        reason = "兩個都是學校排定的課或考試，系統不能替你改，請向學校或老師確認。"
        return {**base, "reason": reason, "advice": f"依優先政策：{reason}"}
    if ka == kb:
        reason = f"兩者都是{TIER_LABEL[ka[0]]}、優先度與人數都相同，請你決定要改哪一個。"
        return {**base, "reason": reason, "advice": f"依優先政策：{reason}"}
    keep, move = (a, b) if ka < kb else (b, a)
    kk, km = policy_key(keep), policy_key(move)
    if kk[0] != km[0]:
        reason = f"「{keep['title']}」是{TIER_LABEL[kk[0]]}，優先於{TIER_LABEL[km[0]]}「{move['title']}」"
    elif kk[1] != km[1]:
        reason = (f"「{keep['title']}」優先度為「{PRIORITIES[keep.get('priority') or 'normal']}」，"
                  f"高於「{move['title']}」的「{PRIORITIES[move.get('priority') or 'normal']}」")
    else:
        reason = f"「{keep['title']}」有 {-kk[2]} 位參與者，改它會影響比較多人"
    contact = bool(move.get("participants"))
    advice = f"建議保留「{keep['title']}」，改「{move['title']}」的時間（{reason}）。"
    if contact:
        advice += "這個行程有其他人，按「幫我找新時間」會從你的空檔挑幾個時段，寫好訊息讓他們選。"
    return {"keep": keep["id"], "move": move["id"], "needs_user": False, "contact_others": contact,
            "reason": reason, "advice": advice}


# ---------- 忙碌時段與空檔（改期協調用） ----------

def reschedule_window(slot: dict[str, str]) -> tuple[str, str]:
    return slot.get("available_from", slot["start_time"]), slot.get("available_until", slot["end_time"])


def flexible_reschedule_slot(slot: dict[str, str]) -> bool:
    return reschedule_window(slot) != (slot["start_time"], slot["end_time"])


def reschedule_option_groups(options: list[dict[str, str]]) -> list[list[int]]:
    """依序回傳分享區間所含的原方案編號（從 1 開始）。"""
    ordered = sorted(enumerate(options, 1), key=lambda item: (item[1]["date"], reschedule_window(item[1])[0]))
    groups: list[list[tuple[int, dict[str, str]]]] = []
    for index, slot in ordered:
        if (groups and groups[-1][0][1]["date"] == slot["date"]
                and reschedule_window(slot)[0] <= max(reschedule_window(other)[1] for _, other in groups[-1])):
            groups[-1].append((index, slot))
        else:
            groups.append([(index, slot)])
    return sorted(sorted(index for index, _ in group) for group in groups)


def busy_intervals(data: dict, date_from: date, date_to: date, exclude_event: str | None = None) -> list[dict]:
    """使用者自己在期間內的忙碌時段（行程＋不可用日整天）。只回傳時間，不含內容。讀書時段是彈性的，不算忙碌。"""
    out = []
    d = date_from
    while d <= date_to:
        for s, e in day_busy(data, d, exclude_event, include_study_windows=False):
            out.append({"date": d.isoformat(), "start": hhmm(s), "end": hhmm(min(e, 23 * 60 + 59))})
        d += timedelta(days=1)
    return out


def find_free_slots(busy: list[dict], duration_min: int, date_from: date, date_to: date,
                    earliest: str = "09:00", latest: str = "22:00", step: int = 30,
                    per_day: int = 2, limit: int = 8, weekday_earliest: str | None = None) -> list[dict]:
    """在所有人都沒有忙碌的時間裡找出長度足夠的時段；每天最多 per_day 個，讓候選分散在不同天。
    weekday_earliest：平日白天通常要上課，可以讓平日從較晚的時間開始找。"""
    if duration_min <= 0:
        raise ValueError("duration_min 需大於 0")
    by_day: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for b in busy:
        by_day[b["date"]].append((minutes(b["start"]), minutes(b["end"])))
    lo, hi = minutes(earliest), minutes(latest)
    slots = []
    d = date_from
    while d <= date_to and len(slots) < limit:
        iso = d.isoformat()
        taken = by_day.get(iso, [])
        found = 0
        t = minutes(weekday_earliest) if weekday_earliest and d.weekday() < 5 else lo
        while t + duration_min <= hi and found < per_day and len(slots) < limit:
            end = t + duration_min
            if all(end <= s or t >= e for s, e in taken):
                slots.append({"date": iso, "start_time": hhmm(t), "end_time": hhmm(end)})
                found += 1
                t = end
            else:
                t += step
        d += timedelta(days=1)
    return slots


# ---------- 記憶筆記搜尋（雙字 Jaccard，對應 W12 的檢索方法） ----------

STOP_GRAMS = {"什麼", "怎麼", "哪裡", "時候", "我是", "我的", "一下", "可以", "請問", "是不", "不是", "我們", "你們", "這個", "那個"}


def text_grams(text: str) -> set[str]:
    s = re.sub(r"\s+", "", str(text).lower())
    words = set(re.findall(r"[a-z0-9]{2,}", s))
    cjk = "".join(re.findall(r"[一-鿿]", s))
    grams = {cjk[i:i + 2] for i in range(len(cjk) - 1)} - STOP_GRAMS
    return grams | words


def search_notes(notes: list[dict], query: str, limit: int = 3, threshold: float = 0.06) -> list[dict]:
    q = text_grams(query)
    hits = []
    for n in notes:
        g = text_grams(n["text"] + " " + " ".join(n.get("tags", [])))
        union = q | g
        score = len(q & g) / len(union) if union else 0.0
        if score >= threshold:
            hits.append({**n, "score": round(score, 3)})
    return sorted(hits, key=lambda h: -h["score"])[:limit]


def now_minute(settings: dict) -> int | None:
    """真實今天時回傳現在幾點（分鐘），模擬今天時不限制。"""
    if settings.get("today"):
        return None
    now = datetime.now()
    return now.hour * 60 + now.minute
