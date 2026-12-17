"""從聊天文字擷取有明確時間的行程。"""
import re
import unicodedata
from datetime import date, timedelta
from typing import Any


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text)).translate(str.maketrans("读书会礼记帮请个时两点", "讀書會禮記幫請個時兩點"))


MEMORY = re.compile(r"^(?:(?:可以|能不能|麻煩|請|幫我|替我|你|先)\s*)*(?:記住|記得|記下)(?:一下)?[\s:：]*")
VERBATIM_NOTE_TAG = "source-verbatim"
CALENDAR_OPT_OUT = re.compile(r"不(?:要|用|必|需要).{0,10}(?:新增|安排|排進|加入|放進|同步|登記)|只(?:要)?(?:記|存)")
NOTE_ONLY = re.compile(rf"{CALENDAR_OPT_OUT.pattern}|不想|不再|取消|沒有|不要記")
WEEKDAY = re.compile(r"每(?:一)?(?:個)?(?:禮拜|星期|週|周)([一二三四五六日天1-7])")
NUM = r"(?:\d{1,2}|[零〇一二兩三四五六七八九十]{1,3})"
PERIOD = r"(?:上午|早上|中午|下午|晚上|凌晨|傍晚)"
SPAN = re.compile(rf"(?P<p1>{PERIOD})?\s*(?P<h1>{NUM})(?:(?:[:：.]|點|時)(?P<m1>\d{{1,2}}|半))?(?:[.點時])?\s*"
                  rf"(?:到|至|[-~～–—])\s*(?P<p2>{PERIOD})?\s*(?P<h2>{NUM})(?:(?:[:：.]|點|時)(?P<m2>\d{{1,2}}|半))?(?:[.點時])?(?![\d:：])")
DATED_EVENT = re.compile(
    r"(?:(?P<request>(?:請\s*)?(?:幫我\s*)?(?:新增|加入|安排|登記))[\s:：,，]*)?我?\s*"
    r"(?:(?P<day>今天|明天|後天)|(?P<week>下|這|本)(?:禮拜|星期|週|周)\s*(?P<weekday>[一二三四五六日天]))"
    rf"\s*{SPAN.pattern}"
    r"\s*(?P<verb>要(?:去|參加)?|有(?:個)?|會去|會參加)?\s*(?P<title>\S.*)"
)
ATTENDEES = re.compile(r"(?:[,，]\s*|\s+)(?:跟|和|與|同)\s*([^\s,，、。！？?!]{1,12}"
                       r"(?:\s*[,，、]\s*[^\s,，、。！？?!]{1,12})+)$")
WITH = re.compile(r"(?:跟|和|與|同)\s*([^\s，,。:：]{1,30}?)\s*(?:一起|一同)")
NAME_SPLIT = re.compile(r"[、,，/]|和|跟|與|及|還有")
NOT_NAME = {"我", "自己", "大家", "我們", "他們", "她們", "別人", "同學", "朋友"}


def people(raw: Any) -> list[str]:
    """整理參與者名單：字串或清單都收，去重、最多 10 人、每個名字最多 12 字。"""
    items = NAME_SPLIT.split(raw) if isinstance(raw, str) else raw if isinstance(raw, list) else []
    out: list[str] = []
    for x in items:
        name = re.sub(r"\s+", "", str(x or ""))[:12]
        if name and name not in NOT_NAME and name not in out:
            out.append(name)
    return out[:10]


def is_memory_request(text: str) -> bool:
    text = normalize(text).strip()
    return bool(MEMORY.match(text)) and not text.startswith("你記得")


def note_text(text: str) -> str:
    return re.sub(r"^我(?=每)", "", MEMORY.sub("", normalize(text).strip())).strip()


def verbatim_note(message: str, proposed: object) -> str | None:
    """只存這次訊息中的完整原句，或「記住」後面明確交代的內容。"""
    if not isinstance(proposed, str):
        return None
    target = proposed.strip().rstrip("。！!？?").strip()
    if not target:
        return None
    text = message.strip()
    parts = [text, *re.split(r"(?<=[。！!？?])\s*|\n+", text)]
    for part in parts:
        source = part.strip()
        if is_memory_request(source) and (prefix := MEMORY.match(source)):
            source = source[prefix.end():].lstrip(" ，,：:")
        if (1 <= len(source) <= 300 and not source.endswith(("？", "?"))
                and source.rstrip("。！!").strip() == target):
            return source
    return None


def verified_note(note: dict) -> bool:
    return VERBATIM_NOTE_TAG in (note.get("tags") or []) or note.get("calendar_sync") is True


def parse_dated_event(text: str, today: date) -> dict | None:
    text = normalize(text).strip()
    remember = is_memory_request(text)
    if remember:
        text = note_text(text)
    match = DATED_EVENT.fullmatch(text)
    if not match or NOTE_ONLY.search(text) or re.search(r"[?？]|嗎[。.]?$", text):
        return None
    if not (remember or match["request"] or match["verb"]):
        return None
    times = _span_times(match)
    if times is None:
        return None
    start, end = times
    title = match["title"].strip(" ，,。.!！")
    attendees = WITH.search(title) or ATTENDEES.search(title)
    participants = people(attendees[1]) if attendees else []
    if participants:
        title = (title[:attendees.start()] + " " + title[attendees.end():]).strip(" ，,")
    if not title or len(title) > 40:
        return None
    if re.match(r"什麼|誰|哪|怎麼|如何|是否|不要|不用|不必|不去|改期|改到|延後|提前|刪除", title):
        return None
    if match["day"]:
        offset = ("今天", "明天", "後天").index(match["day"])
    else:
        weekday = "一二三四五六日".index(match["weekday"].replace("天", "日"))
        offset = weekday - today.weekday() + (7 if match["week"] == "下" else 0)
    result = {"title": title, "date": (today + timedelta(days=offset)).isoformat(), "start": start, "end": end}
    return {**result, "participants": participants} if participants else result


def _number(text: str) -> int:
    if text.isdigit():
        return int(text)
    digits = {c: i for i, c in enumerate("零一二三四五六七八九")}
    digits.update({"〇": 0, "兩": 2})
    if "十" in text:
        a, b = text.split("十", 1)
        return digits.get(a, 1) * 10 + digits.get(b, 0)
    return digits[text]


def _span_times(span: re.Match) -> tuple[str, str] | None:
    try:
        hours = [_number(span["h1"]), _number(span["h2"])]
    except (KeyError, ValueError):
        return None
    periods = [span["p1"], span["p2"] or span["p1"]]
    if not any(periods) and any(0 < h < 12 for h in hours):
        # 3–5 點不能擅自猜上午或下午；完整 15:00–17:00 則沒有歧義。
        return None
    values = []
    for i, hour in enumerate(hours):
        minute = 30 if span[f"m{i+1}"] == "半" else int(span[f"m{i+1}"] or 0)
        if periods[i] in ("下午", "晚上", "傍晚") and hour < 12:
            hour += 12
        elif periods[i] in ("上午", "早上", "凌晨") and hour == 12:
            hour = 0
        elif periods[i] == "中午" and hour < 11:
            hour += 12
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            return None
        values.append(hour * 60 + minute)
    if values[1] <= values[0]:
        return None
    start, end = values
    return f"{start // 60:02}:{start % 60:02}", f"{end // 60:02}:{end % 60:02}"


def parse_weekly_event(text: str) -> dict | None:
    text = note_text(text)
    if NOTE_ONLY.search(text):
        return None
    wd = WEEKDAY.search(text)
    if not wd:
        return None
    tail = text[wd.end():].lstrip(" 的，,：:")
    span = SPAN.match(tail)
    times = _span_times(span) if span else None
    if times is None:
        return None
    start, end = times
    title = re.sub(r"^(?:我)?(?:固定)?(?:都)?(?:有(?:個)?|會去|會參加|要(?:去|參加)?|去|參加|是|的)", "", tail[span.end():].strip()).strip(" ，,。.!！?？")
    if not title:
        title = text[:wd.start()].strip(" 我，,：:")
    if not title or len(title) > 40:
        return None
    day = "一二三四五六日".find(wd[1].replace("天", "日")) if not wd[1].isdigit() else int(wd[1]) - 1
    return {"title": title, "kind": "event", "repeat": "weekly", "weekday": day, "start": start, "end": end}
