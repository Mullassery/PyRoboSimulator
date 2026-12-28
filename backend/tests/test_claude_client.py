"""Requests to Claude: what is sent, and how answers are read."""

from types import SimpleNamespace as NS

import pytest

from src.narratives import AgentBehaviorInterpreter, NarrativeConverter
from src.narratives.claude_client import ClaudeResponseError, ask, parse_json


class FakeClient:
    def __init__(self, text="{}", stop_reason="end_turn"):
        self.messages = self
        self.sent = []
        self.answer = NS(
            stop_reason=stop_reason,
            content=[NS(type="thinking", thinking=""), NS(type="text", text=text)],
        )

    def create(self, **kwargs):
        self.sent.append(kwargs)
        return self.answer


def test_thinking_is_skipped_and_retired_settings_are_not_sent():
    client = FakeClient("hello")
    assert ask(client, "m", "hi", effort="low") == "hello"
    sent = client.sent[0]
    assert sent["output_config"] == {"effort": "low"}
    assert sent["max_tokens"] >= 16000  # thinking counts too
    assert not {"thinking", "temperature", "top_p", "top_k"} & set(sent)


@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
def test_incomplete_answers_are_errors(reason):
    with pytest.raises(ClaudeResponseError, match=reason):
        ask(FakeClient(stop_reason=reason), "m", "hi")


@pytest.mark.parametrize("text", ["[1, 2]", "```json\n[1, 2]\n```", "```\n[1, 2]\n```\n"])
def test_json_with_and_without_a_fence(text):
    assert parse_json(text) == [1, 2]


def test_callers_use_a_current_model():
    for cls in (NarrativeConverter, AgentBehaviorInterpreter):
        assert cls(api_key="x")._model == "claude-sonnet-5-6"
        assert cls(api_key="x", model="other")._model == "other"


def test_converter_and_interpreter_read_answers():
    converter = NarrativeConverter(api_key="x")
    converter._client = FakeClient('```json\n{"title": "T"}\n```')
    assert converter._extract_metadata("story") == {"title": "T"}
    interpreter = AgentBehaviorInterpreter(api_key="x")
    interpreter._client = FakeClient(" Pick\n")
    assert interpreter._classify_action("grab it", "manipulator") == "pick"
