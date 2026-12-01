import asyncio
import json
import re

from langchain.agents import create_agent
from langchain.agents.middleware import after_model
from langchain_core.tools import StructuredTool
from langchain_deepseek import ChatDeepSeek
from langgraph.errors import GraphRecursionError
from openai import APIError

from llm_client import ModelRequestError, build_prompt
from task_store import TaskValidationError


@after_model
def sequential_actions(state, runtime):
    calls = state["messages"][-1].tool_calls
    if len(calls) > 1 and any(c["name"] in {"delete_tasks", "save_tasks", "complete_task", "preview_exam_change", "record_task_progress", "record_task_time"} for c in calls):
        raise TaskValidationError("这次需要分步操作，请先指定要保存或删除的事项。")


class LangChainRuntime:
    def __init__(self, model):
        self.model = model

    @classmethod
    def from_config(cls, config, api_key):
        if config.provider != "deepseek":
            raise ValueError("LangChain 模式请设置 LLM_PROVIDER=deepseek。")
        return cls(ChatDeepSeek(
            model=config.model, api_key=api_key, api_base="https://api.deepseek.com",
            timeout=25, max_retries=1, max_tokens=1536, extra_body={"thinking": {"type": "disabled"}},
        ))

    async def run(self, text, history, schemas, draft, context, notice_mode, execute):
        receipts = {}

        def make_tool(schema):
            definition = schema["function"]
            name = definition["name"]

            async def invoke(**arguments):
                if name in receipts:
                    return "本轮已处理过这个操作：" + receipts[name]
                call = {"function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}
                result = await asyncio.to_thread(execute,[call])
                if name in {"save_tasks", "delete_tasks", "complete_task", "preview_exam_change", "record_task_progress", "record_task_time"}:
                    receipts[name] = result
                return result

            return StructuredTool.from_function(
                name=name, description=definition["description"], args_schema=definition["parameters"],
                coroutine=invoke, infer_schema=False,
                return_direct=(name in {"save_tasks", "delete_tasks", "complete_task", "preview_exam_change", "record_task_progress", "record_task_time"}
                               and not re.search(r"然后|之后|以后|再|顺便|并且|同时|建议|推荐|接着|[；;]", text)),
            )

        prompt = build_prompt(text, schemas, draft, context, notice_mode) + (
            "有先后关系的操作分轮调用；一次保存合并为一组，一次删除列齐目标。"
            "写入后如需推荐，请另行调用 list_tasks 获取最新记录。程序会显示保存或删除的回执，"
            "最终回答只补充剩余问题；仅查询清单时保留查询结果的日期、加粗标题和分项排版。"
        )
        agent = create_agent(self.model, [make_tool(s) for s in schemas], system_prompt=prompt,
                             middleware=[sequential_actions])
        try:
            async with asyncio.timeout(90):
                result = await agent.ainvoke(
                    {"messages": [*(history or []), {"role": "user", "content": text}]},
                    config={"recursion_limit": 16},
                )
            final = result["messages"][-1].text.strip()
        except (APIError, TimeoutError, GraphRecursionError, TaskValidationError) as error:
            if isinstance(error, TaskValidationError):
                final = str(error)
            elif getattr(error, "status_code", None) in {401, 402, 429}:
                status = error.status_code
                final = {401: "DeepSeek 密钥验证失败。", 402: "DeepSeek 账户余额不足。",
                         429: "DeepSeek 暂时限流，请稍后再试。"}[status]
            else:
                final = "本轮模型处理未完成。"
            if not receipts:
                raise ModelRequestError(final) from None
        parts = list(receipts.values())
        if final and final not in parts:
            parts.append(final)
        return "\n\n".join(parts) or "暂时没有得到回答，请再说一次。"
