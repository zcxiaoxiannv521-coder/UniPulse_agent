import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch


@unittest.skipUnless(importlib.util.find_spec("langchain_deepseek"), "optional LangChain dependencies")
class LangChainIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_then_recommend(self):
        from langchain_core.messages import AIMessage, ToolMessage
        from langchain_deepseek import ChatDeepSeek
        from langchain_core.outputs import ChatGeneration, ChatResult
        from agent_tools import AgentHarness
        from langchain_runtime import LangChainRuntime
        from model_config import ModelConfig
        from task_store import TaskStore

        config = ModelConfig("deepseek", "DeepSeek", "deepseek-v4-pro",
                             "https://api.deepseek.com/chat/completions", "DEEPSEEK_API_KEY")
        runtime = LangChainRuntime.from_config(config, "test-key")
        rounds = []

        async def answer(messages, **kwargs):
            rounds.append(messages[-1])
            if len(rounds) == 1:
                self.assertIn("delete_tasks", [tool["function"]["name"] for tool in kwargs["tools"]])
                msg = AIMessage(content="", tool_calls=[{"name": "delete_tasks", "args": {"expired": True}, "id": "d"}])
            elif len(rounds) == 2:
                self.assertIsInstance(messages[-1], ToolMessage)
                self.assertIn("已删除：旧报告", messages[-1].content)
                msg = AIMessage(content="", tool_calls=[{"name": "list_tasks", "args": {}, "id": "q"}])
            else:
                self.assertIn("新报告", messages[-1].content)
                self.assertNotIn("旧报告", messages[-1].content)
                msg = AIMessage(content="建议先写新报告。")
            return ChatResult(generations=[ChatGeneration(message=msg)])

        with tempfile.TemporaryDirectory() as directory:
            store = TaskStore(Path(directory) / "tasks.db")
            agent = AgentHarness(store, runtime=runtime)
            tasks = [{"title": "旧报告", "due_at": "2000-01-01"}, {"title": "新报告", "due_at": "2099-01-01"}]
            store.save("mine", "seed", tasks, "")
            store.save("other", "seed", tasks, "")
            with patch.object(ChatDeepSeek, "_agenerate", new=AsyncMock(side_effect=answer)):
                reply = await agent.handle("清理过期任务，再推荐下一件事", "test-key", "mine", "one", [])
            self.assertEqual(len(rounds), 3)
            self.assertIn("已删除：旧报告", reply.text)
            self.assertIn("建议先写新报告", reply.text)
            self.assertEqual(store.list_tasks("other")["total"], 2)
