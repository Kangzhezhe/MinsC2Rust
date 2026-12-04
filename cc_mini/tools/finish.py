"""Finish tool for explicitly completing an agent task."""

from __future__ import annotations

import json

from .base import Tool, ToolResult


class FinishTool(Tool):
    @property
    def name(self) -> str:
        return "finish"

    @property
    def description(self) -> str:
        return "Call this tool when you have completed all tasks and are ready to provide the final answer to the user."

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "final_answer": {
                    "type": "string",
                    "description": "The final answer or result to present to the user.",
                }
            },
            "required": ["final_answer"],
        }

    def execute(self, **kwargs) -> ToolResult:
        # The engine normally intercepts this tool, but direct execution remains supported.
        final_answer = kwargs.get("final_answer", "")
        if not isinstance(final_answer, str):
            final_answer = json.dumps(final_answer, ensure_ascii=False, default=str)
        return ToolResult(content=f"Task finished with answer: {final_answer}")
