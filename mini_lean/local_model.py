"""mini-SWE-agent's native chat-completions client (`OpenRouterModel`), pointed at any
OpenAI-compatible server, e.g. vLLM.

That client sends assistant messages back unchanged, so vLLM's `reasoning` field survives into
the next prompt (Qwen chat templates preserve past thinking); LiteLLM's hosted_vllm provider
strips it. Trajectories store `reasoning` beside `content` and `tool_calls`.

Every request's completion tokens are counted (`completion_tokens`, from the attempt's start;
mini_lean/continuation.py sets it for a continued attempt), and each saved reply records the
count after it as `extra["total_completion_tokens"]`. With `token_budget` the count is a hard
limit: each request asks for at most the tokens left, and a request with none left ends the run
with exit status TokenBudget. The agent is not told about it.
"""

import json
from typing import Literal

import requests
from minisweagent.exceptions import FormatError, LimitsExceeded
from minisweagent.models.openrouter_model import (
    OpenRouterAPIError,
    OpenRouterAuthenticationError,
    OpenRouterModel,
    OpenRouterModelConfig,
    OpenRouterRateLimitError,
)
from minisweagent.models.utils.actions_toolcall import BASH_TOOL

TOTAL = "total_completion_tokens"


class LocalModelConfig(OpenRouterModelConfig):
    api_base: str
    """Server root including /v1, e.g. http://127.0.0.1:8000/v1"""
    request_timeout: float = 1800
    """Seconds per completion; upstream's 60 s is too short for long local generations."""
    cost_tracking: Literal["default", "ignore_errors"] = "ignore_errors"
    token_budget: int = 0
    """Completion tokens for all of the attempt's requests together; 0: no limit."""


def budget_exit(tokens):
    return {
        "role": "exit",
        "content": "TokenBudget",
        "extra": {"exit_status": "TokenBudget", "submission": "", TOTAL: tokens},
    }


class LocalModel(OpenRouterModel):
    # A conversation past the server's context window cannot be retried into fitting.
    abort_exceptions = [*OpenRouterModel.abort_exceptions, LimitsExceeded]
    request_extras = {}
    completion_tokens = 0
    """Completion tokens of the attempt's requests so far."""

    def __init__(self, **kwargs):
        self.config = LocalModelConfig(**kwargs)
        self._api_url = self.config.api_base.rstrip("/") + "/chat/completions"

    def request_headers(self):
        return {"Content-Type": "application/json"}

    def query(self, messages, **kwargs):
        try:
            message = super().query(messages, **kwargs)
        except FormatError as e:
            e.messages[0]["extra"][TOTAL] = self.completion_tokens
            raise
        message["extra"][TOTAL] = self.completion_tokens
        return message

    def _query(self, messages, **kwargs):
        if budget := self.config.token_budget:
            left = budget - self.completion_tokens
            if left <= 0:
                raise LimitsExceeded(budget_exit(self.completion_tokens))
            cap = kwargs.get("max_tokens", self.config.model_kwargs.get("max_tokens"))
            kwargs = kwargs | {"max_tokens": left if cap is None else min(cap, left)}
        payload = {
            "model": self.config.model_name,
            "messages": messages,
            "tools": [BASH_TOOL],
            **self.request_extras,
            **(self.config.model_kwargs | kwargs),
        }
        try:
            response = requests.post(
                self._api_url,
                headers=self.request_headers(),
                data=json.dumps(payload),
                timeout=self.config.request_timeout,
            )
            response.raise_for_status()
            result = response.json()
        except requests.exceptions.HTTPError as e:
            if response.status_code == 401:
                raise OpenRouterAuthenticationError("Authentication failed") from e
            if response.status_code == 429:
                raise OpenRouterRateLimitError("Rate limit exceeded") from e
            if response.status_code == 400 and "maximum context length" in response.text:
                # Ends the run like the step limit; the controller still checks Main.lean.
                raise LimitsExceeded(
                    {
                        "role": "exit",
                        "content": "ContextExceeded",
                        "extra": {
                            "exit_status": "ContextExceeded",
                            "submission": "",
                            "server_message": response.text[:1000],
                        },
                    }
                ) from e
            raise OpenRouterAPIError(f"HTTP {response.status_code}: {response.text}") from e
        except requests.exceptions.RequestException as e:
            raise OpenRouterAPIError(f"Request failed: {e}") from e
        self.completion_tokens += (result.get("usage") or {}).get("completion_tokens") or 0
        return result
