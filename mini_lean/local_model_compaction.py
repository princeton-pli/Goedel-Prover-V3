"""DropForcedThinkingModel that compacts the conversation before it outgrows the context window.

When the previous request (prompt plus reply, from the server's `usage`) reached `compact_at`
tokens (COMPACT_AT, 180,000), the turns so far are folded: from then on each request is the system message, the task
message, one user note in place of the folded turns, and the turns after the fold. The agent's
own history is never changed, so the saved trajectory keeps every turn, and the first assistant
message after a fold records the event under `extra["compaction"]`. A later fold replaces the
note and everything after it, so a second summary summarizes the first one plus the newer turns.
The files in /work are untouched by a fold; they are the agent's lasting memory.

One extra request, the current conversation plus SUMMARY_REQUEST, asks the model for a summary
(SummaryModel); the note is RESUME_NOTE with that summary. The request extends the conversation
just sent, so the server's prefix cache covers it. A reply without a summary, or a summary request
past the context window, falls back to RESET_NOTE, which only says that the context was cleared.

`Folding` is the fold logic itself, apart from the model client.

The threshold leaves room in the 262,144-token window for one more observation, a 32,768-token
reply and its 8,192-token forced close, or for the summary request. The summary reply gets
SUMMARY_MAX_TOKENS (16,384) tokens: Qwen3.8-27B thinks for 1-6k tokens before a 5-18k-character
summary, so 8,192 tokens cut a quarter of the summaries short; a summary cut off before
`</summary>` is kept and closed.

"""

import logging
import re

from minisweagent.exceptions import FormatError, LimitsExceeded
from minisweagent.models.utils.retry import retry

from mini_lean.local_model_forced_close import DropForcedThinkingModel, ForcedCloseModelConfig

logger = logging.getLogger("local_model_compaction")

COMPACT_AT = 180_000
"""Fold once the previous request's prompt plus reply reached this many tokens."""
SUMMARY_MAX_TOKENS = 16384
"""Tokens for the summary reply, thinking included."""

RESET_NOTE = """\
[Context reset] Your earlier work on this task (steps 1–{steps}) was removed from the conversation
because the context window was nearly full. Nothing in /work was changed: Main.lean still holds
your latest edit, and any scratch files you created are still there. The task above is unchanged.
Start by reading Main.lean and re-running the check command to see where the proof stands, then
continue."""
SUMMARY_REQUEST = """\
Your context window is nearly full. Your conversation so far will be replaced by the summary you
write now; it will be your only memory of this work. Files in /work are kept. Do not call any tools.

Write the summary from what is explicitly in the conversation. Do not guess, infer, or describe
anything as working unless Lean's output above shows it. Be dense. Use exactly this format:

<summary>
<proof_status>What Main.lean contains now and what the last check reported (errors, remaining
`sorry`s, or success).</proof_status>
<verified_lemmas>Every auxiliary lemma or `have` block that a check above compiled without errors,
copied verbatim with its file name. Omit anything not confirmed by a check.</verified_lemmas>
<useful_facts>Mathlib or project declarations confirmed to exist, with their signatures as Lean
printed them; tactics or rewrites that worked.</useful_facts>
<failed_approaches>One line per approach that failed: what was tried, and the key error message
verbatim.</failed_approaches>
<current_work>What you were doing in the last few steps, including the open goal state verbatim
if one was shown.</current_work>
</summary>"""
RESUME_NOTE = """\
[Context compacted] Your earlier work on this task (steps 1–{steps}) was replaced by the summary
below, which you wrote. Nothing in /work was changed: Main.lean still holds your latest edit. The
summary may be incomplete: trust the files and Lean's output over it, and re-run the check command
before relying on a lemma it lists as verified.

{summary}

Continue the task from where you left off. Do not restate the summary."""
SUMMARY = re.compile(r"<summary>.*?</summary>", re.S)


class CompactionModelConfig(ForcedCloseModelConfig):
    compact_at: int = COMPACT_AT
    summary_max_tokens: int = SUMMARY_MAX_TOKENS


def context_tokens(response):
    usage = (response or {}).get("usage") or {}
    return (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)


def reply_tokens(message):
    """Context size after a saved assistant message: the count its model folded on
    (`extra["context_tokens"]`, if its client recorded one), else the server's usage."""
    extra = message.get("extra") or {}
    if extra.get("context_tokens") is not None:
        return extra["context_tokens"]
    return context_tokens(extra.get("response"))


def extract_summary(content):
    """The last `<summary>` block of a reply, closed if the reply was cut off inside it, the whole
    reply if it has none, or None."""
    content = content or ""
    blocks = SUMMARY.findall(content)
    start = content.rfind("<summary>")
    if blocks and content.rfind("</summary>") > start:
        return blocks[-1]
    text = (content[start + len("<summary>") :] if start >= 0 else content).strip()
    return f"<summary>\n{text}\n</summary>" if text else None


class Folding:
    """The fold logic, mixed into a model class whose config has `compact_at` and
    `summary_max_tokens`; `_start_folding` sets up its state."""

    compaction = "summary"
    """Recorded as each fold's `mode`."""

    def _start_folding(self):
        self._fold = None  # index of the first agent message after the latest fold
        self._note = None  # the user message that stands in for the folded turns
        self._context = 0  # prompt plus reply tokens of the previous request
        self._calls = 0  # agent steps so far; a format error leaves no assistant message

    def _view(self, messages):
        """What the server sees: the agent's messages with the folded turns replaced."""
        if self._fold is None:
            return messages
        return [*messages[:2], self._note, *messages[self._fold :]]

    def query(self, messages, **kwargs):
        event = self._compact(messages) if self._context >= self.config.compact_at else None
        self._calls += 1
        view = self._view(messages)
        try:
            message = super().query(view, **kwargs)
        except FormatError as e:
            self._record(e.messages[0], event, view)
            raise
        self._record(message, event, view)
        return message

    def _reply_tokens(self, view, message):
        """Context size after `message`, the reply to `view`: the server's count."""
        return context_tokens((message.get("extra") or {}).get("response"))

    def _record(self, message, event, view):
        extra = message.setdefault("extra", {})
        self._context = self._reply_tokens(view, message)
        if event:
            extra["compaction"] = event

    def _compact(self, messages):
        if [m.get("role") for m in messages[:2]] != ["system", "user"]:
            raise ValueError("compaction expects the system and task messages first")
        steps = self._calls
        event = {
            "mode": self.compaction,
            "step": steps,
            "context_tokens": self._context,
            "folded_messages": len(messages),
        }
        content = RESET_NOTE.format(steps=steps)
        summary = self._summarize(messages, event)
        if summary is not None:
            content = RESUME_NOTE.format(steps=steps, summary=summary)
        event["note"] = content
        self._fold, self._note = len(messages), {"role": "user", "content": content}
        logger.info("compacted %s at step %d (%d tokens)", self.compaction, steps, self._context)
        return event

    def _summarize(self, messages, event):
        return request_summary(self, self._view(messages), event, self.config.summary_max_tokens)


class SummaryModel(Folding, DropForcedThinkingModel):
    """The model loop of every local-model run: forced close, drop-forced thinking and summary
    compaction."""

    def __init__(self, **kwargs):
        self.config = CompactionModelConfig(**kwargs)
        self._api_url = self.config.api_base.rstrip("/") + "/chat/completions"
        self._start_folding()


def request_summary(model, conversation, event, max_tokens):
    """`model`'s summary of `conversation` (the request view), or None (recorded in `event`) to
    fall back to the reset note."""
    request = model._prepare_messages_for_api(
        [*conversation, {"role": "user", "content": SUMMARY_REQUEST}]
    )
    try:
        for attempt in retry(logger=logger, abort_exceptions=model.abort_exceptions):
            with attempt:
                response = model._query(request, max_tokens=max_tokens, tool_choice="none")
    except LimitsExceeded as e:
        event["summary_error"] = e.messages[0]["extra"]["exit_status"]
        return None
    choice = response["choices"][0]
    message = choice["message"]
    event["summary_response"] = response
    event["summary_truncated"] = choice.get("finish_reason") == "length"
    summary = extract_summary(message.get("content"))
    if summary is None:
        event["summary_error"] = "EmptySummary"
    event["summary"] = summary
    return summary
