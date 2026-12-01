from collections import defaultdict
from datetime import date, datetime


def _expired(value, now):
    if len(value) == 10:
        return date.fromisoformat(value) < now.date()
    return datetime.fromisoformat(value) < now


def plan_deletion(tasks, titles, expired, now):
    """Resolve all requested targets before changing any of them."""
    labels = {}
    selected = set()
    for task_id, task in tasks.items():
        title = task["title"]
        parent = (task_id, None)
        labels[parent] = title
        deadlines = task.get("deadlines", [])
        for i, item in enumerate(deadlines):
            key = (task_id, i)
            labels[key] = title + " / " + item["title"]
            if expired and _expired(item["due_at"], now):
                selected.add(key)
        main_dates = [value for value in (task.get("event_at"), task.get("due_at")) if value]
        if expired and main_dates and all(_expired(value, now) for value in main_dates):
            if all((task_id, i) in selected for i in range(len(deadlines))):
                selected.add(parent)

    for title in titles:
        exact = [key for key, label in labels.items() if title in (label, label.split(" / ")[-1])]
        matches = exact or [key for key, label in labels.items() if title in label.split(" / ")[-1]]
        if not matches:
            return {}, f"没找到“{title}”，这次没有删除。"
        if len(matches) > 1:
            options = "、".join(labels[key] for key in matches[:4])
            return {}, f"“{title}”匹配到多项：{options}。请指明具体事项，这次没有删除。"
        selected.add(matches[0])

    changes = defaultdict(set)
    names = []
    for (task_id, index), label in labels.items():
        if (task_id, index) not in selected:
            continue
        if index is not None and (task_id, None) in selected:
            continue
        changes[task_id].add(index)
        names.append(label)
    if not names:
        return {}, "当前没有需要清理的过期事项。"
    summary = "、".join(names[:12])
    if len(names) > 12:
        summary += f"等 {len(names)} 项"
    return changes, "已删除：" + summary + "。"
