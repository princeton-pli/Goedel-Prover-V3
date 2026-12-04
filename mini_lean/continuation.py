"""Continue an unfinished attempt with the same local model, as if its budget had been larger.

`mini_lean/run.py --continue-from <trajectory.traj.json>` (with --api-base) starts the agent from
a saved attempt instead of new system and task messages. The agent is never told its step, wall
or token budget, so an attempt that the wall clock or the step limit stopped, continued, is the
attempt it would have been with a larger budget:

- History: every saved message, without a closing `exit` message (RESUMABLE statuses only) and
  without a last step whose commands never returned (the wall clock stopped it mid-command). The
  next query is the one the attempt was about to make. With --check-feedback, an attempt whose
  submission the final check rejected is continued after that submission, whose output is then
  the check's reasons (mini_lean/guard.py feedback), as if the guard had turned it back.
- Model state: `replay_model` feeds the saved replies back through the model's own query logic
  without a server, so the fold point and note, the context size, the call count and the
  completion-token count are the ones the attempt had. `check_setup` refuses another model class
  or other model settings (threshold, max_tokens, temperature, templates, ...) or command timeout
  (a memory cap may differ: it only stops commands that would take that much memory),
  and the replay refuses replies that do not reproduce a saved message or compaction event.
- Agent state: the call count (the step limit counts the attempt's earlier steps) and the run of
  consecutive format errors.
- /work: a copy of the attempt's work/, its /work when it stopped. After a step stopped
  mid-command /work may hold part of that step, so it is rebuilt instead: from the latest saved
  copy at or before the kept history (`work-<mode><n>/`, `mark-<s>s/`, `work-continued/`; else
  the task's files) by rerunning the later commands (`replay`), whose outputs are compared with
  the saved ones.

Saved copies of /work: mini_lean/run.py installs `snapshot` on every run, which copies /work beside
the trajectory each time a reply reaches the compaction threshold after one below it:
`work-<mode><n>/` and `work-<mode><n>.json` for the n-th such crossing, where mode is the model's
compaction ("summary", saved just before that fold). Only the newest crossing's folder is kept
(every `.json` stays). `snapshot` also saves /work at budget marks
(MINI_LEAN_MARKS="<seconds>:<steps>,...", none by default): `mark-<seconds>s/` and `.json` at the
first query once the run has used that many seconds or that many steps, so a run with a long budget
can also be scored as if it had stopped at a shorter one. The agent is never told its budget, so
the run up to a mark is a run with that budget.

The new trajectory keeps the whole history. result.json and the trajectory's info record
`continuation`: the source, the messages and model calls kept, the completion tokens so far, how
/work was restored, and the source's own continuation chain. /work at the start is saved as
`work-continued/`, so an attempt that stops again can be continued in turn.

Not reproduced: the sampling seed, a reply or summary that was in flight when the attempt stopped
(it is asked again), and times seen in the container (file dates, `date`).
"""

import copy
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from minisweagent.exceptions import FormatError, LimitsExceeded

from mini_lean.local_model import TOTAL
from mini_lean.local_model_compaction import COMPACT_AT, reply_tokens

logger = logging.getLogger("continuation")

RESUMABLE = ("LimitsExceeded", "TimeExceeded", "TokenBudget")
"""Exit statuses that a larger budget would have continued past (a wall-clock stop has none)."""
START = "work-continued"
# Model settings that may differ between an attempt and its continuation.
LOCAL_SETTINGS = {"api_base", "request_timeout", "token_budget"}
AGENT_SETTINGS = ("system_template", "instance_template", "max_consecutive_format_errors")
ENVIRONMENT_SETTINGS = ("timeout",)
EVENT = ("mode", "step", "context_tokens", "folded_messages", "note")
SYSTEM_INFORMATION = re.compile(r"<system_information>.*?</system_information>", re.S)


def threshold_of(model):
    """The model's compaction threshold in tokens."""
    return getattr(getattr(model, "config", None), "compact_at", COMPACT_AT)


def crossed(messages, threshold=COMPACT_AT):
    """Whether the last reply reached `threshold` tokens and the reply before it did not."""
    replies = [m for m in messages if m.get("role") == "assistant"][-2:]
    tokens = [reply_tokens(m) for m in replies]
    return bool(tokens) and tokens[-1] >= threshold and (len(tokens) == 1 or tokens[0] < threshold)


def marks():
    """[(seconds, steps or None)] from MINI_LEAN_MARKS ("<seconds>:<steps>,..."; empty: none)."""
    out = []
    for part in filter(None, os.environ.get("MINI_LEAN_MARKS", "").replace(" ", "").split(",")):
        seconds, _, steps = part.partition(":")
        out.append((int(seconds), int(steps) if steps else None))
    return out


def snapshot(agent, work, run_dir, crossings=0):
    """Wrap agent.model.query to copy /work to run_dir/work-<mode><n>/ at the n-th crossing
    (a continued attempt counts its `crossings` earlier ones), removing the earlier crossings'
    copies once it is saved, and to run_dir/mark-<seconds>s/ at each budget mark. A failed copy
    is logged and never ends the run."""
    query, threshold = agent.model.query, threshold_of(agent.model)
    mode, count = getattr(agent.model, "compaction", None) or "cut", [crossings]
    pending, start = marks(), time.time()

    def save(name, messages, steps):
        try:
            shutil.copytree(
                work, run_dir / name, symlinks=True, ignore=shutil.ignore_patterns(".lake")
            )
            last = next(m for m in reversed(messages) if m.get("role") == "assistant")
            cut = {
                "messages": len(messages),
                "steps": steps,
                "context_tokens": reply_tokens(last),
                "time": time.time(),
                "elapsed": time.time() - start,
            }
            (run_dir / f"{name}.json").write_text(json.dumps(cut) + "\n")
        except Exception:
            logger.exception("could not save /work as %s", name)
            return False
        return True

    def query_after_snapshot(messages, **kwargs):
        steps = sum(m.get("role") == "assistant" for m in messages)
        if crossed(messages, threshold):
            count[0] += 1
            if save(f"work-{mode}{count[0]}", messages, steps):
                for n in range(1, count[0]):
                    shutil.rmtree(run_dir / f"work-{mode}{n}", ignore_errors=True)
        for mark in list(pending):
            seconds, limit = mark
            if time.time() - start >= seconds or (limit is not None and steps >= limit):
                pending.remove(mark)
                save(f"mark-{seconds}s", messages, steps)
        return query(messages, **kwargs)

    agent.model.query = query_after_snapshot


def same_output(result, recorded):
    """Whether a rerun command's result matches its recorded observation (JSON, with the output
    split into head and tail past 10,000 characters)."""
    try:
        observation = json.loads(recorded)
    except (TypeError, ValueError):
        return False
    output = result.get("output", "")
    if observation.get("returncode") != result.get("returncode"):
        return False
    if "output" in observation:
        return observation["output"] == output
    head, tail = observation.get("output_head", ""), observation.get("output_tail", "")
    return output.startswith(head) and output.endswith(tail)


def replay(environment, messages):
    """Rerun the commands in `messages` in `environment`; counts and the mismatching commands. A
    submission among them (one the final check turned back, mini_lean/run.py --check-feedback)
    reruns without being checked or compared."""
    from minisweagent.exceptions import Submitted

    recorded = {
        m.get("tool_call_id"): m.get("content") for m in messages if m.get("role") == "tool"
    }
    started, step, commands, mismatched = time.monotonic(), 0, 0, []
    for message in messages:
        if message.get("role") != "assistant":
            continue
        step += 1
        for action in (message.get("extra") or {}).get("actions") or []:
            commands += 1
            try:
                result = environment.execute(action)
            except Submitted:
                continue
            if not same_output(result, recorded.get(action.get("tool_call_id"))):
                mismatched.append({"step": step, "command": action.get("command", "")[:300]})
    return {
        "commands": commands,
        "mismatched": mismatched,
        "seconds": round(time.monotonic() - started, 1),
    }


def response_tokens(response):
    """Completion tokens of one saved reply, both requests of a forced close included."""
    response = response or {}
    forced = response.get("forced_close")
    usages = (
        (forced.get("cut_usage"), forced.get("reply_usage")) if forced else (response.get("usage"),)
    )
    return sum((usage or {}).get("completion_tokens") or 0 for usage in usages)


def is_query(message):
    """Whether a saved message is what a model query returned: a reply or a format error."""
    role = message.get("role")
    return role == "assistant" or (
        role == "user" and (message.get("extra") or {}).get("interrupt_type") == "FormatError"
    )


def query_tokens(message):
    """Completion tokens of the query behind a saved message, the summary before it included."""
    extra = message.get("extra") or {}
    summary = (extra.get("compaction") or {}).get("summary_response")
    return response_tokens(extra.get("response")) + response_tokens(summary)


def completion_tokens(messages):
    """Completion tokens of every model request behind the saved `messages`."""
    return sum(query_tokens(m) for m in messages if is_query(m))


def history(messages, submitted=False):
    """(n, None) if an attempt with these saved messages can be continued after its first n,
    else (None, the reason). With `submitted`, an attempt that ended with a submission is
    continued after the reply that submitted."""
    n = len(messages)
    if n and messages[-1].get("role") == "exit":
        status = (messages[-1].get("extra") or {}).get("exit_status")
        if submitted and status == "Submitted":
            last = messages[-2] if n > 1 else {}
            if last.get("role") != "assistant" or len((last.get("extra") or {}).get("actions") or []) != 1:  # fmt: skip
                return None, "its submission is not a reply with one command"
            n -= 1
            if n < 3 or [m.get("role") for m in messages[:2]] != ["system", "user"]:
                return None, "it does not start with the system and task messages"
            return n, None
        if status not in RESUMABLE:
            return None, f"it ended with {status}"
        n -= 1
    if n < 2 or [m.get("role") for m in messages[:2]] != ["system", "user"]:
        return None, "it does not start with the system and task messages"
    if any(m.get("role") == "exit" for m in messages[:n]):
        return None, "it has an exit message before its end"
    replies = [i for i in range(n) if messages[i].get("role") == "assistant"]
    if replies:
        last = replies[-1]
        seen = {m.get("tool_call_id") for m in messages[last + 1 : n] if m.get("role") == "tool"}
        actions = (messages[last].get("extra") or {}).get("actions") or []
        if any(action.get("tool_call_id") not in seen for action in actions):
            n = last  # stopped mid-command
    return n, None


def load(path, submitted=False):
    """The saved trajectory at `path`; ValueError if it cannot be continued."""
    data = json.loads(Path(path).read_text())
    _, reason = history(data["messages"], submitted)
    if reason:
        raise ValueError(f"{path} cannot be continued: {reason}")
    return data


def check_setup(agent, info):
    """ValueError unless `agent` has the model class and settings of the attempt saved with
    `info`, and its command timeout."""
    config = info.get("config") or {}
    differ = []
    model_type = f"{type(agent.model).__module__}.{type(agent.model).__name__}"
    if config.get("model_type") != model_type:
        differ.append(f"model class {config.get('model_type')} != {model_type}")
    saved, current = config.get("model") or {}, agent.model.config.model_dump(mode="json")
    differ += [
        f"model {k}" for k in sorted(set(saved) - LOCAL_SETTINGS) if saved[k] != current.get(k)
    ]
    saved = config.get("agent") or {}
    differ += [f"agent {k}" for k in AGENT_SETTINGS if saved.get(k) != getattr(agent.config, k)]
    saved = config.get("environment") or {}
    differ += [
        f"environment {k}"
        for k in ENVIRONMENT_SETTINGS
        if k in saved and saved[k] != getattr(agent.env, k, None)
    ]
    if differ:
        raise ValueError("the attempt ran with another setup: " + "; ".join(differ))


def check_task(agent, messages, instruction):
    """ValueError unless `agent` would render the attempt's system and task messages (the host
    description in <system_information> aside); the saved ones are what the model sees."""
    agent.extra_template_vars |= {"task": instruction}
    templates = (agent.config.system_template, agent.config.instance_template)
    rendered = [agent._render_template(t) for t in templates]
    saved = [m.get("content") or "" for m in messages[:2]]
    if [SYSTEM_INFORMATION.sub("", t) for t in rendered] != [
        SYSTEM_INFORMATION.sub("", t) for t in saved
    ]:
        raise ValueError("the attempt's task message differs from this task's (another --task?)")


class ReplayMismatch(Exception):
    """The saved replies do not reproduce the saved attempt."""


def differences(message, saved):
    """What differs between a replayed message and the saved one."""
    differ = [
        key for key in ("role", "content", "tool_calls") if message.get(key) != saved.get(key)
    ]
    extra, saved_extra = message.get("extra") or {}, saved.get("extra") or {}
    if extra.get("actions") != saved_extra.get("actions"):
        differ.append("actions")
    if TOTAL in saved_extra and extra.get(TOTAL) != saved_extra[TOTAL]:
        differ.append(TOTAL)
    event, saved_event = extra.get("compaction"), saved_extra.get("compaction")
    if (event is None) != (saved_event is None) or (
        event and any(event.get(k) != saved_event.get(k) for k in EVENT)
    ):
        differ.append("compaction")
    return differ


def replay_model(model, messages):
    """Bring `model` to the state its attempt had after the saved `messages`: their queries run
    through the model's own query logic, each server request answered by its saved reply.
    ValueError if the replies do not reproduce the saved messages."""
    pending = []
    for message in filter(is_query, messages):
        extra = message.get("extra") or {}
        event = extra.get("compaction") or {}
        if "summary_response" in event or "summary_error" in event:
            pending.append(("summary", event))
        pending.append(("reply", extra.get("response")))

    def saved_reply(request, **kwargs):
        if not pending:
            raise ReplayMismatch("a request past the saved replies")
        kind, saved = pending.pop(0)
        if (kind == "summary") != (kwargs.get("tool_choice") == "none"):
            raise ReplayMismatch(f"another request where the attempt made a {kind} request")
        if kind == "summary":
            if "summary_response" not in saved:  # the summary request was refused
                status = saved["summary_error"]
                raise LimitsExceeded(
                    {"role": "exit", "content": status, "extra": {"exit_status": status}}
                )
            saved = saved["summary_response"]
        model.completion_tokens += response_tokens(saved)
        return copy.deepcopy(saved)

    aborts = model.abort_exceptions
    model._query = saved_reply  # shadows the class's request method: no server call
    model.abort_exceptions = [*aborts, ReplayMismatch]
    try:
        for index, saved in enumerate(messages):
            if not is_query(saved):
                continue
            try:
                message = type(model).query(model, messages[:index])
            except FormatError as e:
                message = e.messages[0]
            if differ := differences(message, saved):
                raise ReplayMismatch(f"message {index} differs in {', '.join(differ)}")
        if pending:
            raise ReplayMismatch(f"{len(pending)} saved replies left over")
    except ReplayMismatch as e:
        raise ValueError(f"the saved replies do not reproduce the attempt: {e}") from None
    finally:
        del model._query
        model.abort_exceptions = aborts


def snapshots(run_dir):
    """[(messages, directory)]: the saved copies of /work in `run_dir`, each with the number of
    messages before it."""
    found = []
    for meta in run_dir.glob("*.json"):
        saved = meta.with_suffix("")
        if meta.name.startswith(("work-", "mark-")) and saved.is_dir():
            try:
                found.append((json.loads(meta.read_text())["messages"], saved))
            except (OSError, ValueError, KeyError):
                continue
    return sorted(found)


def replace(work, saved):
    for path in work.iterdir():
        shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
    shutil.copytree(saved, work, symlinks=True, dirs_exist_ok=True)


def restore_work(source, messages, n, work, environment):
    """Make `work` hold /work as it was after the first n saved `messages` of the trajectory file
    `source`: its work/ if the attempt stopped there, else rebuilt from the latest earlier copy."""
    run_dir = Path(source).parent
    if not any(m.get("role") == "assistant" for m in messages[n:]):
        if not (run_dir / "work").is_dir():
            raise ValueError(f"{run_dir / 'work'} is missing")
        replace(work, run_dir / "work")
        return {"work": "work"}
    start, saved = max(((k, p) for k, p in snapshots(run_dir) if k <= n), default=(2, None))
    if saved:
        replace(work, saved)
    return {
        "work": saved.name if saved else "task",
        "replay": replay(environment, messages[start:n]),
    }


def install(agent, prefix):
    """Make agent.run() start from `prefix`, with the call count and the run of format errors it
    had there; its wall clock starts now."""
    agent._start_time = time.time()  # rebuilding /work is not the agent's time
    queries = [m for m in prefix if is_query(m)]
    agent.n_calls = len(queries)
    agent.cost = sum((m.get("extra") or {}).get("cost") or 0.0 for m in queries)
    replies = [i for i, m in enumerate(prefix) if m.get("role") == "assistant"]
    agent.n_consecutive_format_errors = sum(
        is_query(m) for m in prefix[replies[-1] + 1 if replies else 0 :]
    )
    add = agent.add_messages

    def add_history(*messages):  # in place of run()'s new system and task messages
        agent.add_messages = add
        return add(*copy.deepcopy(prefix))

    agent.add_messages = add_history


def rejection(agent, source, reply):
    """(observation of the submitting `reply`, the reasons) for an attempt `source` whose
    submission the final check rejected (its result.json)."""
    from mini_lean.guard import feedback

    result = json.loads((Path(source).parent / "result.json").read_text())
    reasons = (result.get("guard") or {}).get("reasons")
    if result.get("proved") or not reasons:
        raise ValueError(f"{source} cannot be continued: the final check did not reject it")
    either = bool((result.get("task") or {}).get("alternatives"))
    output = {"output": feedback(reasons, either), "returncode": 1, "exception_info": ""}
    return agent.model.format_observation_messages(
        reply, [output], agent.get_template_vars()
    ), reasons


def start(agent, source, work, environment, run_dir, instruction, submitted=False):
    """Set `agent` up to continue the saved attempt `source` (trajectory file) with /work in
    `work`; its `continuation` record. With `submitted`, an attempt the final check rejected is
    continued after its submission (`rejected` in the record: the check's reasons).
    `rejected_submissions` in the record: the reasons for each submission of the attempt that was
    turned back or rejected so far, for mini_lean/run.py to count on."""
    data = load(source, submitted)
    messages, info = data["messages"], data.get("info") or {}
    n, _ = history(messages, submitted)
    prefix = messages[:n]
    check_setup(agent, info)
    check_task(agent, prefix, instruction)
    replay_model(agent.model, prefix)
    queries = [i for i, m in enumerate(prefix) if is_query(m)]
    record = {
        "source": str(source),
        "messages": n,
        "dropped": [m.get("role") for m in messages[n:]],
        "model_calls": len(queries),
        TOTAL: agent.model.completion_tokens,
        "crossings": sum(crossed(prefix[:i], threshold_of(agent.model)) for i in queries),
    }
    record |= restore_work(source, messages, n, work, environment)
    shutil.copytree(work, run_dir / START, symlinks=True, ignore=shutil.ignore_patterns(".lake"))
    meta = {"messages": n, "steps": sum(m.get("role") == "assistant" for m in prefix)}
    (run_dir / f"{START}.json").write_text(json.dumps(meta) + "\n")
    if earlier := (info.get("run") or {}).get("continuation"):
        record["chain"] = [
            *earlier.get("chain", []),
            {k: v for k, v in earlier.items() if k != "chain"},
        ]
    record["rejected_submissions"] = list((info.get("run") or {}).get("rejected_submissions") or [])  # fmt: skip
    if (messages[-1].get("extra") or {}).get("exit_status") == "Submitted":
        observation, record["rejected"] = rejection(agent, source, prefix[-1])
        record["rejected_submissions"].append(record["rejected"])
        prefix = [*prefix, *observation]
    install(agent, prefix)
    return record
