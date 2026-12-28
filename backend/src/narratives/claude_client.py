"""The one place that calls Claude for the narrative modules."""

import json
from typing import Any

from anthropic import Anthropic

DEFAULT_MODEL = "claude-sonnet-5-6"

#: Room for the model's thinking as well as the answer; both count.
MAX_TOKENS = 16000


class ClaudeResponseError(RuntimeError):
    """Claude did not return a complete answer."""


def ask(client: Anthropic, model: str, prompt: str, effort: str = "medium") -> str:
    """Send one prompt and return the text of the answer.

    Raises:
        ClaudeResponseError: If the answer was declined or cut off
    """
    response = client.messages.create(
        model=model,
        max_tokens=MAX_TOKENS,
        # A plain dict: the SDK's type for this differs between versions
        output_config={"effort": effort},  # type: ignore
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason in ("refusal", "max_tokens"):
        raise ClaudeResponseError(f"Claude stopped without an answer: {response.stop_reason}")
    # Thinking blocks may come before the text
    return "".join(block.text for block in response.content if block.type == "text")


def parse_json(text: str) -> Any:
    """Read the JSON in an answer, with or without a Markdown fence around it."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return json.loads(text)
