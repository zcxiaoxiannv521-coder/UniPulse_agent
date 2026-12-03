import re
from datetime import timedelta


DAY_OFFSETS = {"前天": -2, "昨天": -1, "今天": 0, "明天": 1, "后天": 2, "大后天": 3}
WEEKDAYS = "一二三四五六日"
RELATIVE_DAY = re.compile(r"大后天|前天|昨天|今天|明天|后天|(?:上|下下|下|这|本)(?:个)?(?:周|星期|礼拜)[一二三四五六日天]")


def resolve_day(word, today):
    if word in DAY_OFFSETS:
        return today + timedelta(days=DAY_OFFSETS[word])
    monday = today - timedelta(days=today.weekday())
    weeks = 2 if word.startswith("下下") else {"上": -1, "下": 1}.get(word[0], 0)
    weekday = WEEKDAYS.index(word[-1].replace("天", "日"))
    return monday + timedelta(weeks=weeks, days=weekday)


def day_label(day, today):
    prefix = f"{day.year}." if day.year != today.year else ""
    delta = (day - today).days
    relative = next((word for word, offset in DAY_OFFSETS.items() if offset == delta), None)
    if relative is None:
        week = (delta + today.weekday()) // 7
        relative = {-1: "上周", 0: "本周", 1: "下周"}.get(week, "周") + WEEKDAYS[day.weekday()]
    return f"{prefix}{day.month}.{day.day}（{relative}）"


def simple_errand(text, today):
    # Only handle self-contained errands. Questions, changes and compound requests go to the model.
    match = re.fullmatch(
        rf"(?:帮我记一下|帮我记下|记一下)?({RELATIVE_DAY.pattern})"
        r"(早上|上午|中午|下午|傍晚|晚上)?(?:去)?(拿外卖|取外卖|取快递|拿快递|还书)[。！!]?", text.strip(),
    )
    if match:
        word, period, title = match.groups()
        return {"title": title, "event_at": resolve_day(word, today).isoformat(), "due_at": None, "notes": period or ""}
    return None
