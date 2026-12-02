import os
from dataclasses import dataclass


ZHIPU_MODEL = "glm-4-flash-250414"
ZHIPU_FALLBACK = "glm-4.7-flash"
ZHIPU_ENDPOINT = "https://open.bigmodel.cn/api/paas/v4/chat/completions"


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    name: str
    model: str
    endpoint: str
    key_env: str
    fallback_model: str | None = None


def get_model_config():
    provider = os.getenv("LLM_PROVIDER", "zhipu").strip().lower()
    if provider == "zhipu":
        return ModelConfig("zhipu", "智谱", ZHIPU_MODEL, ZHIPU_ENDPOINT, "ZHIPU_API_KEY", ZHIPU_FALLBACK)
    if provider == "deepseek":
        model = os.getenv("DEEPSEEK_MODEL", "deepseek-flash").strip()
        if model not in {"deepseek-flash", "deepseek-v4-pro"}:
            raise ValueError("DEEPSEEK_MODEL 请填写 deepseek-flash 或 deepseek-v4-pro。")
        return ModelConfig("deepseek", "DeepSeek", model, "https://api.deepseek.com/chat/completions", "DEEPSEEK_API_KEY")
    raise ValueError("LLM_PROVIDER 请填写 zhipu 或 deepseek。")
