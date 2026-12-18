"""OpenAI 兼容 API 的模型差异适配（低风险、无 I/O）。

背景（2026-12-18，来自 ref167-sakuramediabe `99fcf2b`）：
  部分"推理模型"不接受 temperature 参数，或对非默认 temperature 直接报错
  （如 DeepSeek-R1 / reasoning 系列、OpenAI o1/o3 系列）。我方 README 声明
  支持 DeepSeek、Ollama、Gemini，存在实际触发面。

用法：
  param = temperature_for_model(model, 0.3)
  if param is not None:
      kwargs["temperature"] = param
  # 或构造请求体时：
  payload = {"model": model, ...}
  t = temperature_for_model(model, 0.3)
  if t is not None:
      payload["temperature"] = t
"""
from __future__ import annotations

import re
from typing import Optional

# 推理模型特征：命中即在请求中省略 temperature。
# 用小写规范化后做子串/前缀匹配，覆盖常见 OpenAI 兼容服务商命名。
_REASONING_PATTERNS = [
    re.compile(r"o[13](-[a-z0-9]+)*$"),      # o1 / o1-mini / o3 / o3-mini
    re.compile(r"reasoner"),                  # deepseek-reasoner 等
    re.compile(r"-r1(?:$|[-.])"),             # deepseek-r1 / xxx-r1-...
    re.compile(r"\breasoning\b"),             # 名称里显式含 reasoning
]


def is_reasoning_model(model: Optional[str]) -> bool:
    """模型名是否属于"不接受 fixed temperature 的推理模型"。"""
    if not model:
        return False
    name = model.strip().lower()
    return any(p.search(name) for p in _REASONING_PATTERNS)


def temperature_for_model(model: Optional[str], temperature: Optional[float]) -> Optional[float]:
    """返回该模型实际应使用的 temperature；None 表示请求中应**省略**该参数。

    - 推理模型 → 永远 None（省略）；
    - temperature 显式为 None → None（省略，允许调用方禁用）；
    - 其它 → 原值（默认值 0.3 保持不变，向后兼容）。
    """
    if is_reasoning_model(model):
        return None
    return temperature
