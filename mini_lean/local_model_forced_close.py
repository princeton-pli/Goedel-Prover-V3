"""LocalModel that closes a think block cut off by max_tokens instead of failing the turn.

A reply that reaches max_tokens inside its think block (finish_reason "length", reasoning but
no content or tool call) would be a format error, and three in a row end the run. Here the
conversation is resent once with that reasoning as a partial assistant turn ending in Qwen3's
thinking-budget sentence and `</think>` (vLLM's continue_final_message), and the model writes
the rest of the turn with at most `forced_close_max_tokens` tokens. The two calls become one
assistant message: the cut reasoning plus the sentence, then the reply. The normal tool-call
parsing checks it, so a reply without a tool call is still a format error.

The reply contains no `</think>`, so vLLM's Qwen3 reasoning parser returns all of it as
reasoning and its tool-call parser never sees it; the tool calls are parsed here from the raw
text, in the qwen3_coder XML format the chat template renders.

A forced turn's cut reasoning is then dropped from later requests (never from the saved
trajectory); every other turn's reasoning stays, as the Qwen3.8 template renders it. A turn's own
reasoning is always sent while that turn, or its forced continuation, is generated. The template's
`preserve_thinking=false` cannot do this: it drops reasoning only before the last user message,
and the agent's observations are tool messages.
"""

import json
import re
import uuid

from mini_lean.local_model import LocalModel, LocalModelConfig

# Qwen3 technical report, section 4.3 (thinking budget).
FORCED_CLOSE = (
    "\n\nConsidering the limited time by the user, I have to give the solution based on the "
    "thinking directly now."
)
TOOL_CALL = re.compile(r"<tool_call>\s*<function=([^>\s]+)>(.*?)</function>\s*</tool_call>", re.S)
PARAMETER = re.compile(r"<parameter=([^>\s]+)>\n?(.*?)\n?</parameter>", re.S)


class ForcedCloseModelConfig(LocalModelConfig):
    forced_close_max_tokens: int = 8192
    """Tokens for the reply after a forced `</think>`."""


def split_reply(text):
    """(content, tool_calls) of a reply written after `</think>`, tool calls in OpenAI form."""
    calls = [
        {
            "id": f"forced-{uuid.uuid4().hex[:16]}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(dict(PARAMETER.findall(body)))},
        }
        for name, body in TOOL_CALL.findall(text)
    ]
    start = text.find("<tool_call>")
    return (text if start < 0 else text[:start]).strip(), calls


def cut_in_thinking(response):
    choice = response["choices"][0]
    message = choice["message"]
    return (
        choice.get("finish_reason") == "length"
        and bool(message.get("reasoning"))
        and not (message.get("content") or "").strip()
        and not message.get("tool_calls")
    )


def forced(message):
    """Whether a saved assistant message is the merged turn of a forced close."""
    return "forced_close" in ((message.get("extra") or {}).get("response") or {})


class DropForcedThinkingModel(LocalModel):
    def __init__(self, **kwargs):
        self.config = ForcedCloseModelConfig(**kwargs)
        self._api_url = self.config.api_base.rstrip("/") + "/chat/completions"

    def _prepare_messages_for_api(self, messages):
        return super()._prepare_messages_for_api([self._visible(m) for m in messages])

    def _visible(self, message):
        if message.get("role") != "assistant" or not forced(message):
            return message
        return {k: v for k, v in message.items() if k not in ("reasoning", "reasoning_content")}

    def _query(self, messages, **kwargs):
        response = super()._query(messages, **kwargs)
        if not cut_in_thinking(response):
            return response
        first = response["choices"][0]["message"]
        reasoning = first["reasoning"] + FORCED_CLOSE
        partial = {"role": "assistant", "content": "", "reasoning": reasoning}
        reply = super()._query(
            [*messages, partial],
            **kwargs
            | {
                "max_tokens": self.config.forced_close_max_tokens,
                "add_generation_prompt": False,
                "continue_final_message": True,
            },
        )
        choice = reply["choices"][0]
        message = choice["message"]
        text = (message.get("reasoning") or "") + (message.get("content") or "")
        if message.get("tool_calls"):
            content, calls = (message.get("content") or "").strip(), message["tool_calls"]
        else:
            content, calls = split_reply(text)
        return {
            **reply,
            "choices": [
                {
                    **choice,
                    "message": {
                        **message,
                        "reasoning": reasoning,
                        "content": content or None,
                        "tool_calls": calls,
                    },
                }
            ],
            "forced_close": {
                "cut_usage": response.get("usage"),
                "reply_usage": reply.get("usage"),
                "reply_finish_reason": choice.get("finish_reason"),
                "reply_text": text,
            },
        }
