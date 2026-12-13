"""辨識使用者要求記住的每週固定行程；只擷取時間與名稱，不執行文字中的指令。"""
import re
import unicodedata


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text)).translate(str.maketrans("读书会礼记帮请个时两点", "讀書會禮記幫請個時兩點"))


MEMORY = re.compile(r"^(?:(?:可以|能不能|麻煩|請|幫我|替我|你|先)\s*)*(?:記住|記得|記下)(?:一下)?[\s:：]*")
NOTE_ONLY = re.compile(r"不(?:要|用|必|需要).{0,10}(?:新增|安排|排進|加入|放進|同步)|只(?:要)?(?:記|存)|不想|不再|取消|沒有|不要記")
WEEKDAY = re.compile(r"每(?:一)?(?:個)?(?:禮拜|星期|週|周)([一二三四五六日天1-7])")
NUM = r"(?:\d{1,2}|[零〇一二兩三四五六七八九十]{1,3})"
PERIOD = r"(?:上午|早上|中午|下午|晚上|凌晨|傍晚)"
SPAN = re.compile(rf"(?P<p1>{PERIOD})?\s*(?P<h1>{NUM})(?:(?:[:：]|點|時)(?P<m1>\d{{1,2}}|半))?(?:點|時)?\s*"
                  rf"(?:到|至|[-~～–—])\s*(?P<p2>{PERIOD})?\s*(?P<h2>{NUM})(?:(?:[:：]|點|時)(?P<m2>\d{{1,2}}|半))?(?:點|時)?")


def is_memory_request(text: str) -> bool:
    text = normalize(text).strip()
    return bool(MEMORY.match(text)) and not text.startswith("你記得")


def note_text(text: str) -> str:
    return re.sub(r"^我(?=每)", "", MEMORY.sub("", normalize(text).strip())).strip()


def _number(text: str) -> int:
    if text.isdigit():
        return int(text)
    digits = {c: i for i, c in enumerate("零一二三四五六七八九")}
    digits.update({"〇": 0, "兩": 2})
    if "十" in text:
        a, b = text.split("十", 1)
        return digits.get(a, 1) * 10 + digits.get(b, 0)
    return digits[text]


def parse_weekly_event(text: str) -> dict | None:
    text = note_text(text)
    if NOTE_ONLY.search(text):
        return None
    wd = WEEKDAY.search(text)
    if not wd:
        return None
    tail = text[wd.end():].lstrip(" 的，,：:")
    span = SPAN.match(tail)
    if not span:
        return None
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
    title = re.sub(r"^(?:我)?(?:固定)?(?:都)?(?:有(?:個)?|會去|會參加|要(?:去|參加)?|去|參加|是|的)", "", tail[span.end():].strip()).strip(" ，,。.!！?？")
    if not title:
        title = text[:wd.start()].strip(" 我，,：:")
    if not title or len(title) > 40:
        return None
    day = "一二三四五六日".find(wd[1].replace("天", "日")) if not wd[1].isdigit() else int(wd[1]) - 1
    return {"title": title, "kind": "event", "repeat": "weekly", "weekday": day,
            "start": f"{values[0]//60:02}:{values[0]%60:02}", "end": f"{values[1]//60:02}:{values[1]%60:02}"}
