"""把「週五」「下週三」「後天」「11/20」這類日期說法換算成實際日期。

LLM 抽字很準，但自己推算星期幾常常算錯（評估時「週五」被算成週三、「下週三」被算成下下週一），
所以 NLU 只負責把原話抄進 date_expr，換算交給這裡。看不懂的說法回傳 None，讓呼叫端退回 LLM 自己填的 date。
"""
import re
from datetime import date, timedelta

_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
            "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6}
_EN_WEEKDAY = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_OFFSET = {"今天": 0, "今日": 0, "今晚": 0, "明天": 1, "明日": 1, "明晚": 1, "後天": 2, "大後天": 3,
           "today": 0, "tonight": 0, "tomorrow": 1}
# 一個日期過了多久還當作今年（例如 11 月說「10/30」比較可能是講錯，不是明年）
_PAST_GRACE_DAYS = 30


def resolve(expr: str, today: date) -> date | None:
    text = re.sub(r"\s+", "", str(expr)).lower()
    if not text:
        return None

    # 「大後天」要先比，不然會被「後天」吃掉
    for word in sorted(_OFFSET, key=len, reverse=True):
        if text.startswith(word):
            return today + timedelta(days=_OFFSET[word])

    m = re.fullmatch(r"(這|本|下下|下)?(?:個)?(?:週|周|禮拜|星期)([一二三四五六日天1-7])", text)
    if m:
        return _weekday(today, _WEEKDAY[m[2]], m[1])

    m = re.fullmatch(r"(this|next)?(mon|tue|wed|thu|fri|sat|sun)[a-z]*", text)
    if m:
        return _weekday(today, _EN_WEEKDAY[m[2]], {"this": "這", "next": "下"}.get(m[1]))

    m = re.fullmatch(r"(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})[日號号]?", text)
    if m:
        try:
            year = int(m[1]) if m[1] else today.year
            result = date(year, int(m[2]), int(m[3]))
        except ValueError:
            return None
        if not m[1] and result < today - timedelta(days=_PAST_GRACE_DAYS):
            result = result.replace(year=year + 1)
        return result

    return None


def _weekday(today: date, weekday: int, prefix: str | None) -> date:
    this_monday = today - timedelta(days=today.weekday())
    if prefix in ("這", "本"):
        return this_monday + timedelta(days=weekday)
    if prefix == "下":
        return this_monday + timedelta(days=7 + weekday)
    if prefix == "下下":
        return this_monday + timedelta(days=14 + weekday)
    # 沒加「這／下」：今天之後（含今天）最近的那一天
    return today + timedelta(days=(weekday - today.weekday()) % 7)
