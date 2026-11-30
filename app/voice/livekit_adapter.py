"""LiveKit Agents glue (MODE A: local simulation). Only imported by the agent
worker, so the API container does not need livekit installed.

Verified against livekit-agents 1.9.0:
  * ``function_tool(handler, raw_schema=...)`` -> handler receives
    ``raw_arguments: dict`` (a ``RunContext`` param is optional; unused here).
  * ``openai.realtime.RealtimeModel(model, voice, temperature, turn_detection,
    input_audio_noise_reduction, ...)``; turn detection types come from
    ``openai.types.realtime.realtime_audio_input_turn_detection``.
"""

import json
from collections.abc import Callable
from typing import Any

from livekit.agents import FunctionTool, function_tool
from livekit.plugins import openai as lk_openai
from openai.types.realtime.realtime_audio_input_turn_detection import SemanticVad, ServerVad

from app.agents.campaign_context import CallContext
from app.agents.tools import TOOL_SPECS, RecruiterToolkit
from app.core.config import get_settings


def build_realtime_model(ctx: CallContext) -> "lk_openai.realtime.RealtimeModel":
    s = get_settings()
    if s.openai_turn_detection == "semantic_vad":
        turn = SemanticVad(type="semantic_vad", eagerness="auto", create_response=True, interrupt_response=True)
    else:
        turn = ServerVad(type="server_vad", threshold=0.5, prefix_padding_ms=300,
                         silence_duration_ms=s.openai_vad_silence_ms, create_response=True, interrupt_response=True)
    return lk_openai.realtime.RealtimeModel(
        model=ctx.llm_model,
        voice=ctx.voice,
        # plugin docs: valid range 0.6-1.2
        temperature=min(1.2, max(0.6, ctx.temperature)),
        turn_detection=turn,
        input_audio_noise_reduction="near_field",
        api_key=s.openai_api_key.get_secret_value() if s.openai_api_key else None,
    )


def build_livekit_tools(toolkit: RecruiterToolkit, on_result: Callable[[str, dict], Any] | None = None) -> list[FunctionTool]:
    """Expose every RecruiterToolkit tool to LiveKit with its JSON schema."""
    tools = []
    for spec in TOOL_SPECS:
        name = spec["name"]

        async def handler(raw_arguments: dict[str, object], _tool_name: str = name) -> str:
            result = await toolkit.dispatch(_tool_name, dict(raw_arguments))
            if on_result:
                on_result(_tool_name, result)
            return json.dumps(result, default=str)

        tools.append(
            function_tool(
                handler,
                raw_schema={"name": name, "description": spec["description"], "parameters": spec["parameters"]},
            )
        )
    return tools
