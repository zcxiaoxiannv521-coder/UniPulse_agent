"""School's 11-period display grid. Never changes stored course timestamps."""
from datetime import datetime, time, timedelta
from html import escape

from web.client import TZ, parse_time

WEB_VERSION = "2026.12.03-11节课"
PERIODS = (
    ("08:00", "08:45"), ("08:55", "09:40"),
    ("10:10", "10:55"), ("11:05", "11:50"),
    ("14:20", "15:05"), ("15:15", "16:00"),
    ("16:30", "17:15"), ("17:25", "18:10"),
    ("19:00", "19:45"), ("19:55", "20:40"),
    ("20:50", "21:35"),
)
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _card(course):
    start, end = (parse_time(course[k]).astimezone(TZ) for k in ("start_at", "end_at"))
    return (f'<div class="course">{escape(course["course"])}'
            f'<small>{start:%H:%M}—{end:%H:%M}<br>'
            f'{escape(course.get("location") or "未提供地点")}</small></div>')


def week_grid(classes, monday, today):
    days = [monday + timedelta(days=i) for i in range(7)]
    headers = '<th scope="col">节次 / 时间</th>' + ''.join(
        f'<th scope="col" class="{"today" if day == today else ""}">{WEEKDAYS[i]}<br>{day:%m.%d}</th>'
        for i, day in enumerate(days))
    daily_cells, extras = [], []
    for day in days:
        slots = [(datetime.combine(day, time.fromisoformat(a), TZ),
                  datetime.combine(day, time.fromisoformat(b), TZ)) for a, b in PERIODS]
        segments, other = [], []
        for course in classes:
            start, end = (parse_time(course[k]).astimezone(TZ) for k in ("start_at", "end_at"))
            if not start < datetime.combine(day + timedelta(days=1), time.min, TZ) or end <= datetime.combine(day, time.min, TZ):
                continue
            hits = [i for i, (a, b) in enumerate(slots) if start < b and end > a]
            if hits:
                segments.append((hits[0], hits[-1], course))
            else:
                other.append(course)
        # A merged cell may contain overlapping courses; none may hide another.
        groups = []
        for first, last, course in sorted(segments, key=lambda row: (row[0], row[2]["start_at"])):
            if groups and first <= groups[-1][1]:
                groups[-1][1] = max(groups[-1][1], last)
                groups[-1][2].append(course)
            else:
                groups.append([first, last, [course]])
        cells = {}
        for first, last, courses in groups:
            cells[first] = f'<td rowspan="{last-first+1}">' + ''.join(_card(c) for c in courses) + '</td>'
            for i in range(first+1, last+1):
                cells[i] = ''
        daily_cells.append(cells)
        extras.append(other)
    rows = []
    for i, (start, end) in enumerate(PERIODS):
        css = ' class="period-break"' if i in (2, 4, 6, 8) else ''
        label = f'<th scope="row" class="slot">第{i+1}节<small>{start}<br>— {end}</small></th>'
        row = ''.join(cells.get(i, '<td><span class="empty">—</span></td>') for cells in daily_cells)
        rows.append(f'<tr{css}>{label}{row}</tr>')
    if any(extras):
        rows.append('<tr><th scope="row" class="slot">其他时段</th>' + ''.join(
            '<td>' + (''.join(_card(c) for c in courses) or '<span class="empty">—</span>') + '</td>'
            for courses in extras) + '</tr>')
    return '<div class="week-wrap"><table class="week"><thead><tr>'+headers+'</tr></thead><tbody>'+''.join(rows)+'</tbody></table></div>'
