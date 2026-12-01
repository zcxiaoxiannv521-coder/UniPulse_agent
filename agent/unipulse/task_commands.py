"""Conservative fast paths. Other phrasing and multi-step requests still use the model."""
import re


def mutation_blocked(text, action):
    """Block explicit negation/hypotheses; semantic tool choice handles other wording."""
    if re.search(r"如果|假如|假设|举例|怎么|如何", text):
        return True
    if action == "complete":
        return bool(re.search(r"还没|尚未|没有.*(?:完成|做完|交|提交|复习完)|没.*完|不要.*(?:完成|标记)|别.*标记|是不是|是否|有没有|完成了吗|做完了吗|复习完了吗|交了吗", text))
    return bool(re.search(r"不要.*(?:删|清理|移除)|别.*(?:删|清理|移除)|不想.*(?:删|移除)", text))


def completion_signal(text):
    return bool(re.search(r"完成|做完|交了|提交了|(?:复习|看|学|写|读|背|弄|搞|交)完|搞定|已交", text))


def deletion_signal(text):
    return bool(re.search(r"删|清理|清除|移除|去掉|划掉|划去|不用.*了|不需要.*了|不用保留", text))


def explicit_task_command(text):
    text = text.strip().rstrip("。！!")
    if re.search(r"[?？\n；;，,]|不要|别|如果|假如|怎么|如何|能不能|是否|还没|没有|不想", text):
        return None
    deletion = re.fullmatch(r"(?:请)?(?:帮我)?(?:删除|删掉|移除|去掉)\s*[：:]?\s*(.+)", text)
    if not deletion:
        deletion = re.fullmatch(r"(?:请)?(?:帮我)?把(.+?)(?:从待办(?:列表)?(?:里|中)?)(?:删除|删掉|移除)", text)
    if deletion:
        title = deletion.group(1).strip()
        if title and not re.search(r"然后|再|并且|所有|全部|过期|[、和与]", title):
            return "delete", title
    completion = re.fullmatch(r"(?:我)?(?:已经|已)?(?:完成了|做完了|交了|提交了)\s*(.+?)(?:了)?", text)
    if not completion:
        completion = re.fullmatch(r"(?:我)?(?:的)?(.+?)(?:已经|已)?(?:完成了|做完了|交了|提交了)", text)
    # "我复习完机器学习第三章了" -> "复习机器学习第三章".
    natural = re.fullmatch(r"(?:我)?(?:已经|已)?(复习|看|学|写|读|背)完(?:了)?(.+?)(?:了)?", text)
    if natural:
        title = natural.group(1) + natural.group(2)
        if not re.search(r"然后|再|并且|所有|全部|[、和与]", title):
            return "complete", title
    if not completion:
        completion = re.fullmatch(r"(?:我)?把(.+?)(?:已经|已)?(?:复习|看|学|写|读|背|做|提交)完了", text)
    if completion:
        title = completion.group(1).strip()
        if title and not re.search(r"然后|再|并且|所有|全部|[、和与]", title):
            return "complete", title
    return None
