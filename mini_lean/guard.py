"""Fixed-statement check for a candidate proof, without Comparator.

The checker appends a Lean command to a copy of the file that lists every non-internal
declaration of the file: its kind, a hash of its elaborated type, a hash of its value for
definitions, and the axioms it depends on. A task's expected fingerprint is that listing for
the original statement file, recorded once when the task is prepared. A candidate passes when
it compiles, every expected declaration has the same kind, type and (for definitions) value,
no declaration depends on `sorryAx`, and the target theorem uses no axiom beyond Lean's
standard three (`native_decide` adds one). The listing goes to a file named by a fresh random
marker, so the file being checked cannot leave a passing listing of its own, and compiler
output that fills the 32 KB capture cannot hide it.

It is not Comparator: a file that redefines Lean's own commands could still fool it, so a
candidate also fails when its code (outside comments and strings) uses `sorry`, `admit`,
`native_decide`, an `axiom`, `unsafe`/`extern`/`implemented_by`, or a metaprogramming command.

A prove-or-disprove task has one fingerprint per branch (the same file with another target
theorem, e.g. the conjecture and its negation). The candidate must declare exactly one of the
targets and is checked against that branch's fingerprint.
"""

import re
import secrets

PERMITTED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
FORBIDDEN = re.compile(
    r"\b(sorry|admit|sorryAx|axiom|native_decide|unsafe|implemented_by|extern|run_cmd|run_elab|"
    r"run_meta|elab|elab_rules|macro|macro_rules|syntax)\b"
)

SNIPPET = """

open Lean Elab Command in
run_cmd do
  let env ← getEnv
  let mut rows : Array String := #[]
  for (n, ci) in env.constants.map₂.toList do
    if n.isInternalDetail then continue
    let kind := match ci with
      | .thmInfo _ => "theorem" | .defnInfo _ => "def" | .axiomInfo _ => "axiom"
      | .opaqueInfo _ => "opaque" | .quotInfo _ => "quot" | .inductInfo _ => "inductive"
      | .ctorInfo _ => "ctor" | .recInfo _ => "rec"
    let value := match ci with
      | .defnInfo d => toString (hash (toString d.value))
      | _ => "-"
    let axioms ← collectAxioms n
    let axioms := ",".intercalate (axioms.toList.map toString)
    rows := rows.push s!"{n}\\t{kind}\\t{hash (toString ci.type)}\\t{value}\\t{axioms}"
  let sorted := (rows.qsort (· < ·)).toList
  IO.FS.writeFile "MARKER.txt" ("\\n".intercalate sorted ++ s!"\\nMARKER-END {sorted.length}\\n")
"""


def code(source):
    """`source` with comments (nested `/- -/`, `--`) and string literals blanked out."""
    out, i, depth, string = [], 0, 0, False
    while i < len(source):
        if depth:
            if source.startswith("/-", i):
                depth, i = depth + 1, i + 2
            elif source.startswith("-/", i):
                depth, i = depth - 1, i + 2
            else:
                i += 1
        elif string:
            if source[i] == "\\":
                i += 2
            else:
                string, i = source[i] != '"', i + 1
        elif source.startswith("/-", i):
            depth, i = 1, i + 2
            out.append(" ")
        elif source.startswith("--", i):
            end = source.find("\n", i)
            i = len(source) if end < 0 else end
            out.append(" ")
        elif source[i] == '"':
            string, i = True, i + 1
            out.append(" ")
        else:
            out.append(source[i])
            i += 1
    return "".join(out)


def forbidden(source):
    """Sorted forbidden tokens in the code of `source` (see the module docstring)."""
    return sorted(set(FORBIDDEN.findall(code(source))))


def snippet():
    """(Lean text to append, marker) with a marker the checked file cannot know."""
    marker = "guard-" + secrets.token_hex(16)
    return SNIPPET.replace("MARKER", marker), marker


def parse(text, marker):
    """{name: {kind, type, value, axioms}} from a listing file, or None if it is incomplete."""
    rows, end = {}, None
    for line in text.splitlines():
        if line.startswith(marker + "-END "):
            end = int(line.split()[1])
        elif line:
            fields = line.split("\t")
            if len(fields) != 5:
                return None
            name, kind, type_hash, value, axioms = fields
            rows[name] = {
                "kind": kind,
                "type": type_hash,
                "value": None if value == "-" else value,
                "axioms": sorted(a for a in axioms.split(",") if a),
            }
    return rows if end is not None and end == len(rows) else None


def fingerprint(listing, declaration):
    """Expected fingerprint of an original statement file: every declaration but the proof."""
    return {
        "declaration": declaration,
        "declarations": {
            name: {"kind": row["kind"], "type": row["type"], "value": row["value"]}
            for name, row in sorted(listing.items())
        },
    }


def compare(expected, listing):
    """List of reasons the candidate's listing fails the expected fingerprint (empty: pass)."""
    if listing is None:
        return ["the check command did not run to completion"]
    reasons = []
    for name, want in expected["declarations"].items():
        got = listing.get(name)
        if got is None:
            reasons.append(f"{name}: missing")
            continue
        for field in ("kind", "type", "value"):
            if got[field] != want[field]:
                reasons.append(f"{name}: {field} changed")
    sorried = sorted(name for name, row in listing.items() if "sorryAx" in row["axioms"])
    if sorried:
        reasons.append(f"uses sorry: {', '.join(sorried)}")
    target = listing.get(expected["declaration"])
    if target is not None:
        extra = sorted(set(target["axioms"]) - PERMITTED_AXIOMS - {"sorryAx"})
        if extra:
            reasons.append(f"{expected['declaration']}: uses axioms {', '.join(extra)}")
    return reasons


def choose(fingerprints, listing):
    """(fingerprint, reasons): the branch whose target the candidate declares. With one
    fingerprint, or without a listing, the first is returned and `compare` reports the rest."""
    if len(fingerprints) == 1 or listing is None:
        return fingerprints[0], []
    declared = [f for f in fingerprints if f["declaration"] in listing]
    if len(declared) == 1:
        return declared[0], []
    names = " or ".join(f["declaration"] for f in fingerprints)
    return (declared or fingerprints)[0], [f"declares {len(declared)} of {names}, not one"]


def run_listing(environment, source, *, timeout, flags=""):
    """Compile `source` + the listing command in `environment`, whose task_dir is writable.

    Returns (lean result, listing or None). `flags` are extra `lean` options.
    """
    text, marker = snippet()
    directory = environment.task_dir
    (directory / "Check.lean").write_text(source + text)
    command = " ".join(part for part in ("lean -j1", flags, "Check.lean") if part)
    result = environment.run(command, timeout=timeout)
    path = directory / f"{marker}.txt"
    listing = parse(path.read_text(), marker) if path.is_file() else None
    path.unlink(missing_ok=True)
    return result, listing


def explain(reason):
    """One reason of `check` in words the agent can act on."""
    name, _, what = reason.partition(": ")
    if what == "missing":
        return (
            f"`{name}` is not declared in Main.lean: keep the original declaration under its name."
        )
    if what in ("kind changed", "type changed"):
        return (
            f"the statement of `{name}` is not the original one: restore it exactly as given and "
            "change only the proof."
        )
    if what == "value changed":
        return f"the definition `{name}` was changed: restore it exactly as given."
    if name == "uses sorry":
        return f"{what} still depend on `sorry`."
    if what.startswith("uses axioms "):
        axioms = what.removeprefix("uses axioms ")
        return (
            f"`{name}` depends on {axioms}; only propext, Classical.choice and Quot.sound are "
            "allowed (`native_decide` adds an axiom)."
        )
    if name == "forbidden":
        return (
            f"Main.lean uses {what}, which the check does not accept (sorry, admit, native_decide, "
            "axiom, unsafe, implemented_by, extern and metaprogramming commands are rejected)."
        )
    if reason.startswith("lean exited"):
        return f"Main.lean does not compile ({reason})."
    if reason.startswith("declares ") and reason.endswith(", not one"):
        count, _, names = (
            reason.removeprefix("declares ").removesuffix(", not one").partition(" of ")
        )
        names = " or ".join(f"`{n}`" for n in names.split(" or "))
        return f"Main.lean declares {count} of {names}: keep exactly one, the one for your verdict."
    return reason + "."


def feedback(reasons, either=False):
    """The tool output for a submission that `check` rejected (mini_lean/run.py --check-feedback).
    `either`: the task is prove-or-disprove (its guard has alternatives)."""
    listed = "\n".join(f"- {explain(r)}" for r in reasons)
    keep = (
        "it must end with exactly one of the theorems the task allows, stated exactly as given; "
        "only proofs may change"
        if either
        else "the theorem statement must stay exactly as given; only the proof may change"
    )
    return (
        f"The final check rejected this submission, so the task is not finished:\n{listed}\n"
        f"Fix Main.lean ({keep}), check that it compiles without errors, then submit again with "
        "`echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT`."
    )


def check(environment, source, expected, *, timeout, alternatives=()):
    """JSON-able report on whether `source` proves the fingerprinted statement (`ok`).

    `alternatives` are the other branches of a prove-or-disprove task; `declaration` in the
    report names the branch the candidate was checked against."""
    result, listing = run_listing(environment, source, timeout=timeout)
    reasons = [] if result["returncode"] == 0 else [f"lean exited {result['returncode']}"]
    chosen, choice = choose([expected, *alternatives], listing)
    reasons += choice + compare(chosen, listing)
    if tokens := forbidden(source):
        reasons.append(f"forbidden: {', '.join(tokens)}")
    return {
        "ok": not reasons,
        "declaration": chosen["declaration"],
        "reasons": reasons,
        "returncode": result["returncode"],
        "output": result["output"][-8000:],
    }
