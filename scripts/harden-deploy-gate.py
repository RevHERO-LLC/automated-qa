#!/usr/bin/env python3
"""
harden-deploy-gate.py - harden the prod-deploy QA gate that every RevHero service repo
carries inline in `.github/workflows/deploy-prod.yml`.

Why: the gate only blocked on a critical FAIL, so an old report, a test that never ran
(NOT_EXEC) and every high-severity failure sailed through, and 5 repos filtered the report
by an id prefix that matches nothing in the registry, so their gate could never block at
all. This script rewrites the gate text in all 23 repos that have a deploy-prod.yml.

What it does to each file (a pure text splice; everything outside the gate is untouched,
and line endings, indentation and non-ASCII text are kept byte for byte):

  1. qa-gate job, 3 steps -> 4 steps. Inserts "Block on a stale QA report" (the report's
     summary.finished_at must be at most MAX_AGE_HOURS = 36 h old, compared in seconds) and
     replaces "Block on CRITICAL failures" with "Block on CRITICAL/HIGH failures or NOT_EXEC":
     a FAIL or NOT_EXEC of a critical/high registry entry blocks. So does a critical/high
     registry entry that is ABSENT from the report's results altogether: a runner that dies
     early still writes a summary, and what it never got to is "not executed" too (listed as
     "not executed (absent from the report)"; an empty `results: []` blocks). The one
     exception, for both, is an entry the registry marks `gated` (a soak/paid test that only
     runs with an env switch, so it is NOT_EXEC in every scheduled run); a FAIL of a gated
     entry still blocks. The job's display name becomes "QA gate (block on critical/high
     fails, not-executed and stale)".
  2. The 5 vacuous id filters (`| grep -E '^IA-'` and friends) are dropped, so those repos
     gate on the full report like the other 18. Each filter is first PROVEN vacuous against
     the registry (it must match 0 of its ids); a filter that matches anything is left alone
     and reported as a mismatch. The proof is printed.
  3. Repos with no gate at all (leadgen-service, partner-portal) get the same qa-gate job as
     their first job, and `needs: qa-gate` on their deploy job.
  4. FU-224: `PR_TITLE_FIRST=$(printf '%s' "$PR_TITLE" | head -n1 | cut -c1-120)` loses a
     SIGPIPE race under `set -o pipefail` and turns the Slack notify step red after a good
     deploy. It becomes a pipe-free pair of parameter expansions.

It is idempotent: a file that already carries all of it is reported "already-patched".

SOURCE. Each repo's file is read with `git -C <repo> show <ref>:.github/workflows/deploy-prod.yml`
(--ref, default origin/staging), never from the working tree: the local clones sit on
arbitrary branches. The script never writes to a repo unless --apply is given, and then only
when --ref is the clone's checked-out HEAD and the file is clean. It never runs a git command
that changes anything, and never stages, commits or pushes.

ROLLOUT ORDER (important). The new block step reads `gated` from registry.json on automated-qa
`main`. Until that file carries `gated` on the 10 soak/paid ids (FE-AUTH-021..023,
FE-REG-014..020), the new gate blocks on their NOT_EXEC (FE-AUTH-021 is critical), i.e. on
every deploy. Merge the automated-qa change that adds `gated` BEFORE any service repo gets
the patched workflow. --self-test replays the real registry to show this.

The same file is the list of what must have run: a critical/high, ungated entry added to
registry.json before its test exists is "absent from the report" in every run and blocks every
deploy until the test lands (or the entry is marked `gated`). Today all 210 such entries are in
every report.

Usage:
    python scripts/harden-deploy-gate.py --out-dir <dir>                 # dry run, all 23 repos
    python scripts/harden-deploy-gate.py --out-dir <dir> --only RevHero-campaign-service,RevHero-leadgen-service
    python scripts/harden-deploy-gate.py --out-dir <dir> --diff-for RevHero-sms-service
    python scripts/harden-deploy-gate.py --apply --ref staging           # human use only: writes the clones
    python scripts/harden-deploy-gate.py --self-test                     # needs bash+jq, or docker

Refresh the refs first if they may be old (read-only: touches .git only):
    for d in RevHero-*; do git -C "$d" fetch origin --no-tags; done
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import yaml  # PyYAML: structural validation of every patched file, and step extraction in --self-test

    HAVE_YAML = True
except ImportError:  # pragma: no cover - reported, never fatal for a dry run
    HAVE_YAML = False


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_REGISTRY = SCRIPT_DIR.parent / "registry.json"
DEFAULT_BASE = Path.home()
DEFAULT_OUT_DIR = Path(tempfile.gettempdir()) / "harden-deploy-gate-out"
DEFAULT_REF = "origin/staging"
DEFAULT_SELFTEST_IMAGE = os.environ.get("GATE_SELFTEST_IMAGE", "public.ecr.aws/sam/build-python3.10:latest")

WORKFLOW_PATH = ".github/workflows/deploy-prod.yml"

MAX_AGE_HOURS = 36

JOB_NAME_OLD = "QA gate (block on CRITICAL fails)"
JOB_NAME_NEW = "QA gate (block on critical/high fails, not-executed and stale)"

STEP_FETCH_LATEST = "Fetch latest QA report from automated-qa runner"
STEP_STALE = "Block on a stale QA report"
STEP_FETCH_REGISTRY = "Fetch QA registry (severity map)"
STEP_BLOCK_OLD = "Block on CRITICAL failures"
STEP_BLOCK_NEW = "Block on CRITICAL/HIGH failures or NOT_EXEC"
STEPS_OLD = [STEP_FETCH_LATEST, STEP_FETCH_REGISTRY, STEP_BLOCK_OLD]
STEPS_NEW = [STEP_FETCH_LATEST, STEP_STALE, STEP_FETCH_REGISTRY, STEP_BLOCK_NEW]

# (clone directory name, the id filter the live file is DOCUMENTED to carry, or None).
# The filter is a cross-check only: the patcher trusts the file it reads, and warns on drift.
# RevHero-calendar-service is the booking-service repo (GitHub renamed it; the clone kept the old name).
REPOS: List[Tuple[str, Optional[str]]] = [
    ("RevHero-users-service", None),
    ("RevHero-user-fe-backend", None),
    ("RevHero-FE-New", None),
    ("RevHERO-Super-Admin-Portal", r"^(IA-|SUPER-ADMIN-)"),
    ("RevHero-campaign-service", None),
    ("RevHero-deals-actions-service", r"^(IA-|DEALS-)"),
    ("RevHero-dealmover-v3", None),
    ("Revhero-Generic-Ai-Agent", r"^(IA-|GENERIC-AI-|AI-AGENT-)"),
    ("RevHero-cloud-documents-service", None),
    ("RevHero-Activity-service", None),
    ("RevHero-pipedrive-v3", None),
    ("RevHero-email-ingress", None),
    ("RevHero-sms-service", r"^(IA-|SMS-)"),
    ("RevHero-hubspot-service", None),
    ("RevHero-calendar-service", None),
    ("RevHero-swarm-service", None),
    ("RevHero-swarm-dealmover", None),
    ("RevHero-analytics-service", r"^IA-"),
    ("RevHero-judy-service", None),
    ("RevHero-optimization-service", None),
    ("RevHero-inbox-service", None),
    ("RevHero-leadgen-service", None),
    ("RevHero-partner-portal", None),
]

SPOTLIGHT_DIFF_REPOS = ["RevHero-campaign-service", "RevHero-deals-actions-service", "RevHero-leadgen-service"]


# ---------------------------------------------------------------------------
# The generated gate text. Every step is a list of lines at its final indentation
# (steps at 6 spaces, `run: |` at 8, the script at 10), no trailing newline.
# ---------------------------------------------------------------------------

STEP_FETCH_LATEST_LINES = r"""
      - name: Fetch latest QA report from automated-qa runner
        run: |
          curl -fsSLk --retry 3 https://qa-reports.test.revhero.io/latest.json -o /tmp/latest.json || {
            echo "::error::QA report unreachable - automated-qa runner may be down. Blocking deploy."
            exit 1
          }
""".strip("\n").split("\n")

STEP_FETCH_REGISTRY_LINES = r"""
      - name: Fetch QA registry (severity map)
        run: |
          curl -fsSL --retry 3 https://raw.githubusercontent.com/RevHERO-LLC/automated-qa/main/registry.json -o /tmp/registry.json
""".strip("\n").split("\n")

_STALE_SCRIPT = r"""
MAX_AGE_HOURS=__MAX_AGE_HOURS__
finished_at=$(jq -r '.summary.finished_at // empty' /tmp/latest.json)
if [[ -z "$finished_at" ]]; then
  echo "::error::latest.json has no summary.finished_at - treating as stale. Blocking deploy."
  exit 1
fi
finished_epoch=$(date -d "$finished_at" +%s) || { echo "::error::Could not parse finished_at='$finished_at'. Blocking."; exit 1; }
age_seconds=$(( $(date -u +%s) - finished_epoch ))
echo "QA report finished_at=$finished_at ($(( age_seconds / 3600 ))h old, threshold=${MAX_AGE_HOURS}h)"
if (( age_seconds > MAX_AGE_HOURS * 3600 )); then
  echo "::error::QA report is $(( age_seconds / 3600 ))h old (> ${MAX_AGE_HOURS}h) - stale run cannot gate this deploy. Blocking."
  exit 1
fi
""".replace("__MAX_AGE_HOURS__", str(MAX_AGE_HOURS)).strip("\n").split("\n")

# The one line that lets a gated NOT_EXEC through. --self-test deletes exactly this line to show the
# gated-NOT_EXEC cases then block (the RED), so the cases cannot pass without it.
GATED_SKIP_LINE = (
    r'if [[ "$status" == "NOT_EXEC" && -n "$gated" ]]; then '
    r'echo "    not blocking: $gated-gated test, NOT_EXEC is expected"; continue; fi'
)

# The absent-id check, which --self-test deletes (these lines, exactly) to show that an empty report then passes (the
# RED): a second jq command that appends one ABSENT row for every critical/high, ungated registry entry the report does
# not mention at all, and the one line that words those rows. A runner that dies early still writes a summary, so what it
# never got to is "not executed" just like a NOT_EXEC; without this an empty `results: []` would pass.
ABSENT_JQ_LINES = r"""
# A critical/high registry entry the report does not mention at all never ran (a runner that dies early still writes a
# summary): it counts as NOT_EXEC, unless the registry marks it `gated`.
jq -r --slurpfile reg /tmp/registry.json '
  ((.summary.results // []) | map(select((.id | type) == "string") | {(.id): true}) | add // {}) as $seen
  | ($reg[0].entries // [])[]
  | select(.severity == "critical" or .severity == "high")
  | select((.gated // "") == "" and $seen[.id] == null)
  | [.id, "ABSENT", .severity, ""]
  | @tsv
' /tmp/latest.json >> /tmp/blocking.tsv
""".strip("\n").split("\n")
ABSENT_STATUS_LINE = r'if [[ "$status" == "ABSENT" ]]; then status="not executed (absent from the report)"; fi'

_BLOCK_HEAD = r"""
# Gate on the whole report: a FAIL or NOT_EXEC of a critical/high registry entry blocks the deploy.
# One exception: a NOT_EXEC of an entry the registry marks `gated` (a soak/paid test that only runs with
# an env switch, so it is NOT_EXEC in every scheduled run) is expected and does not block. A FAIL of it still does.
jq -r --slurpfile reg /tmp/registry.json '
  ($reg[0].entries | map({(.id): .}) | add // {}) as $by
  | (.summary.results // [])[]
  | select(.status == "FAIL" or .status == "NOT_EXEC")
  | [.id, .status, ($by[.id].severity // "unknown"), ($by[.id].gated // "")]
  | @tsv
' /tmp/latest.json > /tmp/blocking.tsv
""".strip("\n").split("\n")

_BLOCK_LOOP_OPEN = r"""
if [[ ! -s /tmp/blocking.tsv ]]; then echo "No FAIL, NOT_EXEC or absent results. Proceeding."; exit 0; fi
blocking=0
while IFS=$'\t' read -r id status sev gated; do
  [[ -z "$id" ]] && continue
""".strip("\n").split("\n")

_BLOCK_LOOP_CLOSE = r"""
  if [[ "$sev" == "critical" || "$sev" == "high" ]]; then
    echo "::error::$sev QA $status blocking deploy: $id"; blocking=$((blocking+1))
  fi
done < /tmp/blocking.tsv
if [[ $blocking -gt 0 ]]; then echo "::error::$blocking CRITICAL/HIGH test(s) FAILing, NOT_EXEC or absent from the report - deploy blocked. See https://qa-reports.test.revhero.io/latest.md"; exit 1; fi
echo "No blocking results (a non-critical fail or a gated NOT_EXEC does not block) - deploy may proceed."
""".strip("\n").split("\n")

_BLOCK_SCRIPT = (
    _BLOCK_HEAD
    + ABSENT_JQ_LINES
    + _BLOCK_LOOP_OPEN
    + ["  " + ABSENT_STATUS_LINE]
    + [r'  echo "  $id (status=$status, severity=$sev${gated:+, gated=$gated})"']
    + ["  " + GATED_SKIP_LINE]
    + _BLOCK_LOOP_CLOSE
)

PR_TITLE_OLD_RE = re.compile(
    r"""^([ \t]*)PR_TITLE_FIRST=\$\(printf '%s' "\$PR_TITLE" \| head -n1 \| cut -c1-120\)[ \t]*$"""
)
PR_TITLE_NEW_LINES = [
    r'''PR_TITLE_FIRST="${PR_TITLE%%$'\n'*}"''',
    r'''PR_TITLE_FIRST="${PR_TITLE_FIRST:0:120}"''',
]


def _step(name: str, script: List[str]) -> List[str]:
    return [f"      - name: {name}", "        run: |"] + [("          " + l) if l else "" for l in script]


def stale_step_lines() -> List[str]:
    return _step(STEP_STALE, _STALE_SCRIPT)


def block_step_lines() -> List[str]:
    return _step(STEP_BLOCK_NEW, _BLOCK_SCRIPT)


def qa_gate_job_lines() -> List[str]:
    """The whole qa-gate job, used for repos that have none. Identical to a patched standard repo's job."""
    return (
        ["  qa-gate:", "    runs-on: self-hosted", f"    name: {JOB_NAME_NEW}", "    steps:"]
        + STEP_FETCH_LATEST_LINES
        + stale_step_lines()
        + STEP_FETCH_REGISTRY_LINES
        + block_step_lines()
    )


# ---------------------------------------------------------------------------
# Locating things in a workflow, line by line.
# ---------------------------------------------------------------------------

class GateMismatch(Exception):
    """The file is not shaped the way this script understands: leave it for a human."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass
class Job:
    name: str
    start: int  # index of the `  name:` header line
    end: int  # one past the job's last line (up to the next job header)


JOB_HEAD_RE = re.compile(r"^  ([A-Za-z_][A-Za-z0-9_-]*):[ \t]*(?:#.*)?$")
STEP_HEAD_RE = re.compile(r"^      - name: (.*?)[ \t]*$")
GREP_FILTER_RE = re.compile(r"\|\s*grep -E '([^']*)'")


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def locate_jobs(lines: List[str]) -> Tuple[int, List[Job]]:
    starts = [i for i, l in enumerate(lines) if l.rstrip(" \t") == "jobs:"]
    if len(starts) != 1:
        raise GateMismatch("jobs", f"expected exactly one top-level 'jobs:' line, found {len(starts)}")
    jobs_line = starts[0]
    end = len(lines)
    for i in range(jobs_line + 1, len(lines)):
        l = lines[i]
        if l.strip() and not l.startswith((" ", "\t", "#")):
            end = i
            break
    heads = []
    for i in range(jobs_line + 1, end):
        m = JOB_HEAD_RE.match(lines[i])
        if m:
            heads.append((m.group(1), i))
    if not heads:
        raise GateMismatch("jobs", "no jobs found under 'jobs:'")
    jobs = []
    for k, (name, start) in enumerate(heads):
        jobs.append(Job(name, start, heads[k + 1][1] if k + 1 < len(heads) else end))
    return jobs_line, jobs


def step_spans(lines: List[str], start: int, end: int) -> List[Tuple[str, int, int]]:
    """(name, first line, one past the last line) of every `      - name:` step in lines[start:end]."""
    heads = [i for i in range(start, end) if STEP_HEAD_RE.match(lines[i])]
    spans = []
    for h in heads:
        e = h + 1
        while e < end:
            if lines[e].strip() and indent_of(lines[e]) <= 6:
                break
            e += 1
        while e > h + 1 and not lines[e - 1].strip():
            e -= 1
        spans.append((STEP_HEAD_RE.match(lines[h]).group(1), h, e))  # type: ignore[union-attr]
    return spans


# ---------------------------------------------------------------------------
# Outcome of patching one file.
# ---------------------------------------------------------------------------

@dataclass
class Outcome:
    status: str  # patched | already-patched | mismatch
    reason: str = ""
    changes: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    filter: Optional[str] = None
    filter_matches: Optional[int] = None
    new_text: Optional[str] = None
    yaml: str = ""


_ERE_SAFE = re.compile(r"^[\^$()|A-Za-z0-9_\-*+?.\[\]]+$")


def filter_match_count(pattern: str, ids: List[str]) -> int:
    """How many registry ids `grep -E <pattern>` would keep. The pattern is restricted to constructs that mean the
    same in POSIX ERE and in Python's re, so counting with re is counting with grep."""
    if not _ERE_SAFE.match(pattern):
        raise GateMismatch("filter-unsafe", f"filter {pattern!r} uses syntax this script will not evaluate")
    rx = re.compile(pattern)
    return sum(1 for i in ids if rx.search(i))


def harden_gate(lines: List[str], gate: Job, ids: List[str], legacy_filter: Optional[str], out: Outcome) -> None:
    steps = step_spans(lines, gate.start, gate.end)
    names = [n for n, _, _ in steps]

    # The job's display name sits between the header and `steps:`.
    first_step = steps[0][1] if steps else gate.end
    name_idx = next((i for i in range(gate.start + 1, first_step) if lines[i].startswith("    name:")), None)
    if name_idx is None:
        raise GateMismatch("job-name", "the qa-gate job has no `name:` line to rename")
    name_value = lines[name_idx][len("    name:"):].strip()

    if names == STEPS_NEW:
        wants = {STEP_STALE: stale_step_lines(), STEP_BLOCK_NEW: block_step_lines()}
        for n, s, e in steps:
            if n in wants and lines[s:e] != wants[n]:
                raise GateMismatch("partial-gate", f"step {n!r} differs from this version's text; hand-check")
        if name_value != JOB_NAME_NEW:
            raise GateMismatch("partial-gate", f"hardened steps but job name is {name_value!r}")
        return

    if names != STEPS_OLD:
        raise GateMismatch("gate-shape", f"qa-gate steps are {names!r}, expected {STEPS_OLD!r}")
    if name_value != JOB_NAME_OLD:
        raise GateMismatch("job-name", f"qa-gate job name is {name_value!r}, expected {JOB_NAME_OLD!r}")

    _, reg_s, _ = steps[1]
    _, blk_s, blk_e = steps[2]
    if blk_s + 1 >= blk_e or lines[blk_s + 1] != "        run: |":
        raise GateMismatch("block-step", "no `run: |` right under the block step's name")

    # Detect (never assume) the id filter the old block step carried, and prove it vacuous before dropping it.
    old_body = "\n".join(lines[blk_s + 2:blk_e])
    fm = GREP_FILTER_RE.search(old_body)
    detected = fm.group(1) if fm else None
    out.filter = detected
    if detected is not None:
        out.filter_matches = filter_match_count(detected, ids)
        if out.filter_matches:
            raise GateMismatch(
                "filter-not-vacuous",
                f"filter {detected!r} matches {out.filter_matches} registry id(s); dropping it would widen the gate. Decide by hand",
            )
        out.changes.append(f"filter-dropped {detected}")
    if legacy_filter is not None and detected != legacy_filter:
        out.warnings.append(f"filter drift vs. documentation: documented={legacy_filter!r} actual={detected!r}")
    if legacy_filter is None and detected is not None:
        out.warnings.append(f"undocumented filter {detected!r} found in the file")

    # Bottom-up, so the indices computed above stay valid.
    lines[blk_s:blk_e] = block_step_lines()
    insert_at = reg_s
    while insert_at > 0 and lines[insert_at - 1].startswith("      #"):
        insert_at -= 1  # keep a step's own comment attached to it
    lines[insert_at:insert_at] = stale_step_lines()
    lines[name_idx] = f"    name: {JOB_NAME_NEW}"
    out.changes.insert(0, "gate-hardened")


def insert_gate(lines: List[str], jobs_line: int, jobs: List[Job], out: Outcome) -> None:
    first = jobs[0]
    body = lines[first.start:first.end]
    if any(l.startswith("    needs:") for l in body):
        raise GateMismatch("needs", f"job {first.name!r} already has a `needs:`; wire qa-gate in by hand")
    runs_on = next((i for i in range(first.start, first.end) if lines[i].startswith("    runs-on:")), None)
    if runs_on is None:
        raise GateMismatch("runs-on", f"job {first.name!r} has no `runs-on:` line to hang `needs:` under")
    lines.insert(runs_on + 1, "    needs: qa-gate")  # same place the 14 standard repos carry it
    lines[jobs_line + 1:jobs_line + 1] = qa_gate_job_lines() + [""]
    out.changes.append("gate-inserted")


def fix_pr_title(lines: List[str], out: Outcome) -> None:
    fixed = 0
    i = 0
    while i < len(lines):
        m = PR_TITLE_OLD_RE.match(lines[i])
        if m:
            indent = m.group(1)
            lines[i:i + 1] = [indent + l for l in PR_TITLE_NEW_LINES]
            i += len(PR_TITLE_NEW_LINES)
            fixed += 1
        else:
            i += 1
    if fixed:
        out.changes.append("pr-title-fixed" if fixed == 1 else f"pr-title-fixed x{fixed}")
        return
    text = "\n".join(lines)
    if "PR_TITLE_FIRST=" in text and PR_TITLE_NEW_LINES[0] not in text:
        out.warnings.append("PR_TITLE_FIRST is assigned in a form this script does not recognise (left as is)")


# ---------------------------------------------------------------------------
# YAML validation: the patched file parses, the gate has the expected shape, and nothing outside it changed.
# ---------------------------------------------------------------------------

def _load_yaml(text: str):
    try:
        return yaml.safe_load(text), None
    except Exception as e:  # PyYAML raises several types
        return None, str(e)


def validate_yaml(old_work: str, new_work: str, inserted: bool) -> str:
    if not HAVE_YAML:
        return "skipped (PyYAML not installed)"
    new, new_err = _load_yaml(new_work)
    if new_err:
        _, old_err = _load_yaml(old_work)
        if old_err:
            return f"warning: parse error already in the source file ({new_err.splitlines()[0]})"
        return f"FAIL: patched file is not valid YAML ({new_err.splitlines()[0]})"
    jobs = (new or {}).get("jobs") or {}
    gate = jobs.get("qa-gate")
    if gate is None:
        return "FAIL: no jobs.qa-gate after patching"
    if gate.get("runs-on") != "self-hosted":
        return f"FAIL: qa-gate runs-on is {gate.get('runs-on')!r}"
    if gate.get("name") != JOB_NAME_NEW:
        return f"FAIL: qa-gate name is {gate.get('name')!r}"
    names = [s.get("name") for s in gate.get("steps") or []]
    if names != STEPS_NEW:
        return f"FAIL: qa-gate step names are {names!r}"
    stale_run = (gate["steps"][1].get("run") or "")
    if f"MAX_AGE_HOURS={MAX_AGE_HOURS}\n" not in stale_run:
        return f"FAIL: stale step does not set MAX_AGE_HOURS={MAX_AGE_HOURS}"

    # Everything that is not the gate must be what it was (apart from the PR title lines and the new `needs`).
    old_lines = old_work.split("\n")
    fix_pr_title(old_lines, Outcome("x"))
    old, old_err = _load_yaml("\n".join(old_lines))
    if old_err:
        return "ok (outside-the-gate comparison skipped: the source file does not parse)"
    old_jobs = dict((old or {}).get("jobs") or {})
    old_jobs.pop("qa-gate", None)
    new_jobs = dict(jobs)
    new_jobs.pop("qa-gate", None)
    if inserted:
        first = next(iter(old_jobs))
        old_jobs[first] = dict(old_jobs[first], needs="qa-gate")
    if old_jobs != new_jobs:
        changed = sorted(k for k in set(old_jobs) | set(new_jobs) if old_jobs.get(k) != new_jobs.get(k))
        return f"FAIL: jobs outside qa-gate changed: {changed}"
    if inserted and new_jobs and not any(j.get("needs") == "qa-gate" for j in new_jobs.values()):
        return "FAIL: no job needs qa-gate"
    return "ok"


# ---------------------------------------------------------------------------
# Patching one file's text.
# ---------------------------------------------------------------------------

def patch_text(text: str, legacy_filter: Optional[str], ids: List[str]) -> Outcome:
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    if crlf and lf:
        return Outcome("mismatch", "mixed-eol", warnings=[f"{crlf} CRLF and {lf} LF line endings"])
    eol = "\r\n" if crlf else "\n"
    work = text.replace("\r\n", "\n")
    lines = work.split("\n")
    out = Outcome("patched")
    inserted = False
    try:
        jobs_line, jobs = locate_jobs(lines)
        gate = next((j for j in jobs if j.name == "qa-gate"), None)
        if gate is None:
            insert_gate(lines, jobs_line, jobs, out)
            inserted = True
        else:
            harden_gate(lines, gate, ids, legacy_filter, out)
        fix_pr_title(lines, out)
    except GateMismatch as e:
        out.status, out.reason = "mismatch", e.reason
        out.warnings.append(e.detail or e.reason)
        return out

    new_work = "\n".join(lines)
    out.new_text = new_work.replace("\n", eol)
    if new_work == work:
        out.status = "already-patched"
    out.yaml = validate_yaml(work, new_work, inserted)
    if out.yaml.startswith("FAIL"):
        out.status, out.reason = "mismatch", "yaml"
    return out


# ---------------------------------------------------------------------------
# Reading a repo at a ref.
# ---------------------------------------------------------------------------

def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    # Bytes in, bytes out: no newline translation, so what is read is what is in the blob.
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True)


def rev_parse(repo: Path, rev: str) -> Optional[str]:
    r = git(repo, "rev-parse", "--verify", "--quiet", rev)
    return r.stdout.decode().strip() if r.returncode == 0 and r.stdout.strip() else None


def load_registry(path: Path) -> Tuple[List[str], List[Dict]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data["entries"]
    return [e["id"] for e in entries], entries


@dataclass
class Row:
    name: str
    status: str  # patched | already-patched | skip:<why> | mismatch:<why>
    sha: str = ""
    changes: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    filter: Optional[str] = None
    filter_matches: Optional[int] = None
    yaml: str = "-"
    old_text: str = ""
    new_text: str = ""
    diff: List[str] = field(default_factory=list)
    detail: str = ""


def process_repo(name: str, legacy_filter: Optional[str], args: argparse.Namespace, ids: List[str]) -> Row:
    repo = args.base / name
    if not (repo / ".git").exists():
        return Row(name, "skip:missing-repo", detail=f"no clone at {repo}")
    sha = rev_parse(repo, f"{args.ref}^{{commit}}")
    if sha is None:
        return Row(name, "skip:ref-not-found", detail=f"{args.ref} does not exist in {repo}")
    r = git(repo, "show", f"{args.ref}:{WORKFLOW_PATH}")
    if r.returncode != 0:
        return Row(name, "skip:missing-file", sha=sha[:8], detail=f"{WORKFLOW_PATH} is not in {args.ref}")
    try:
        text = r.stdout.decode("utf-8")
    except UnicodeDecodeError as e:
        return Row(name, "skip:decode-error", sha=sha[:8], detail=str(e))

    out = patch_text(text, legacy_filter, ids)
    row = Row(
        name,
        out.status if out.status != "mismatch" else f"mismatch:{out.reason}",
        sha=sha[:8],
        changes=out.changes,
        warnings=out.warnings,
        filter=out.filter,
        filter_matches=out.filter_matches,
        yaml=out.yaml or "-",
        old_text=text,
        new_text=out.new_text or "",
    )
    if out.status == "patched":
        row.diff = list(
            difflib.unified_diff(
                text.splitlines(keepends=True),
                row.new_text.splitlines(keepends=True),
                fromfile=f"a/{name}/{WORKFLOW_PATH} ({args.ref} {sha[:8]})",
                tofile=f"b/{name}/{WORKFLOW_PATH}",
            )
        )
    return row


def apply_to_clone(name: str, row: Row, args: argparse.Namespace) -> Optional[str]:
    """Write the patched file into the clone. Returns a refusal reason, or None when written."""
    repo = args.base / name
    head = rev_parse(repo, "HEAD")
    want = rev_parse(repo, f"{args.ref}^{{commit}}")
    if head != want:
        return f"--ref {args.ref} ({(want or '?')[:8]}) is not the checked-out HEAD ({(head or '?')[:8]})"
    dirty = git(repo, "status", "--porcelain", "--", WORKFLOW_PATH).stdout.strip()
    if dirty:
        return f"{WORKFLOW_PATH} has uncommitted changes in the clone"
    (repo / WORKFLOW_PATH).write_bytes(row.new_text.encode("utf-8"))
    return None


# ---------------------------------------------------------------------------
# --self-test: run the generated steps for real, against fixture reports.
# ---------------------------------------------------------------------------

_FX_HEAD = r"""name: Deploy to Production
on:
  push:
    branches: [main]

permissions:
  contents: read
  packages: write

jobs:
"""

_FX_GATE_STANDARD = r"""  qa-gate:
    runs-on: self-hosted
    name: QA gate (block on CRITICAL fails)
    steps:
      - name: Fetch latest QA report from automated-qa runner
        run: |
          curl -fsSLk --retry 3 https://qa-reports.test.revhero.io/latest.json -o /tmp/latest.json || {
            echo "::error::QA report unreachable - automated-qa runner may be down. Blocking deploy."
            exit 1
          }
      - name: Fetch QA registry (severity map)
        run: |
          curl -fsSL --retry 3 https://raw.githubusercontent.com/RevHERO-LLC/automated-qa/main/registry.json -o /tmp/registry.json
      - name: Block on CRITICAL failures
        run: |
          jq -r '.summary.results[] | select(.status == "FAIL") | .id' /tmp/latest.json > /tmp/failed_ids.txt
          if [[ ! -s /tmp/failed_ids.txt ]]; then
            echo "No QA failures. Proceeding."
            exit 0
          fi
          critical=0
          while IFS= read -r id; do
            [[ -z "$id" ]] && continue
            sev=$(jq -r --arg id "$id" '.entries[] | select(.id == $id) | .severity' /tmp/registry.json)
            echo "  $id (severity=$sev)"
            if [[ "$sev" == "critical" ]]; then
              echo "::error::CRITICAL QA fail blocking deploy: $id"
              critical=$((critical+1))
            fi
          done < /tmp/failed_ids.txt
          if [[ $critical -gt 0 ]]; then
            echo "::error::$critical CRITICAL test(s) failing - deploy blocked. See https://qa-reports.test.revhero.io/latest.md"
            exit 1
          fi
          echo "Non-CRITICAL fails only - deploy may proceed."

"""

# The shape the five filtered repos carry (sms-service), as it is in the live files.
_FX_GATE_FILTERED = (
    _FX_GATE_STANDARD.replace(
        """          jq -r '.summary.results[] | select(.status == "FAIL") | .id' /tmp/latest.json > /tmp/failed_ids.txt\n""",
        """          jq -r '.summary.results[] | select(.status == "FAIL") | .id' /tmp/latest.json \\\n"""
        """            | grep -E '^(IA-|SMS-)' > /tmp/failed_ids.txt || true\n""",
    )
    .replace('echo "No QA failures. Proceeding."', 'echo "No IA-*/SMS-* QA failures. Proceeding."')
)

_FX_BUILD_WITH_NEEDS = r"""  build-and-deploy:
    runs-on: self-hosted
    needs: qa-gate
    steps:
      - name: Checkout
        uses: actions/checkout@v4

"""

_FX_BUILD_NO_NEEDS = r"""  build-and-deploy:
    # A comment between the header and runs-on, as in leadgen-service.
    runs-on: self-hosted
    env:
      REG: ${{ vars.IMAGE_REGISTRY_PROD || 'ghcr.io' }}
    steps:
      - name: Checkout
        uses: actions/checkout@v4

"""

_FX_NOTIFY = r"""  notify:
    needs: [build-and-deploy]
    if: always()
    runs-on: self-hosted
    steps:
      - name: Post deploy outcome to Slack
        env:
          PR_TITLE: ${{ github.event.head_commit.message }}
        run: |
          set -euo pipefail
          PR_TITLE_FIRST=$(printf '%s' "$PR_TITLE" | head -n1 | cut -c1-120)
          echo "$PR_TITLE_FIRST"
"""

FX_STANDARD = _FX_HEAD + _FX_GATE_STANDARD + _FX_BUILD_WITH_NEEDS + _FX_NOTIFY
FX_FILTERED = _FX_HEAD + _FX_GATE_FILTERED + _FX_BUILD_WITH_NEEDS + _FX_NOTIFY
FX_NO_GATE = _FX_HEAD + _FX_BUILD_NO_NEEDS.rstrip("\n") + "\n\n" + _FX_NOTIFY

# What `registry.json` looks like to the gate, reduced to what the gate reads.
ST_REGISTRY = {
    "version": 1,
    "entries": [
        {"id": "T-CRIT-001", "severity": "critical"},
        {"id": "T-CRIT-002", "severity": "critical"},
        {"id": "T-HIGH-001", "severity": "high"},
        {"id": "T-MED-001", "severity": "medium"},
        {"id": "T-LOW-001", "severity": "low"},
        {"id": "T-GCRIT-001", "severity": "critical", "gated": "soak"},
        {"id": "T-GHIGH-001", "severity": "high", "gated": "paid"},
        {"id": "T-GMED-001", "severity": "medium", "gated": "paid"},
    ],
}

_RUN_CASES_SH = r"""#!/usr/bin/env bash
# Generated by harden-deploy-gate.py --self-test. One RESULT line per case and shell mode.
W="${CASE_ROOT:-/w}"
mkdir -p "$W/out"
for dir in "$W"/cases/*/; do
  name=$(basename "$dir")
  for opts in "-e" "-eo pipefail"; do
    tag="${opts// /_}"
    cp "$dir/latest.json" /tmp/latest.json
    cp "$dir/registry.json" /tmp/registry.json
    rm -f /tmp/blocking.tsv
    bash --noprofile --norc $opts "$W/stale.sh" >"$W/out/$name.$tag.stale.log" 2>&1; rc_stale=$?
    rm -f /tmp/blocking.tsv
    bash --noprofile --norc $opts "$W/block.sh" >"$W/out/$name.$tag.block.log" 2>&1; rc_block=$?
    rm -f /tmp/blocking.tsv
    bash --noprofile --norc $opts "$W/block_red.sh" >"$W/out/$name.$tag.red.log" 2>&1; rc_red=$?
    rm -f /tmp/blocking.tsv
    bash --noprofile --norc $opts "$W/block_red_absent.sh" >"$W/out/$name.$tag.redabs.log" 2>&1; rc_red_abs=$?
    printf 'RESULT\t%s\t%s\t%s\t%s\t%s\t%s\n' "$name" "$opts" "$rc_stale" "$rc_block" "$rc_red" "$rc_red_abs"
  done
done
long=$(printf 'x%.0s' $(seq 1 300))
# ~105 KB: past the 64 KB pipe buffer (so the old pipeline can lose its race) yet under the 128 KB cap on one env string.
big=$(printf 'line of a very long commit message body %.0s\n' $(seq 1 2500))
t1="short title"
t2=$'first line\nsecond line'
t3="$long"
t4=""
t5=$'multi\nline '"$long"
for n in 1 2 3 4 5; do
  var="t$n"; title="${!var}"
  out=$(PR_TITLE="$title" bash --noprofile --norc -euo pipefail "$W/pr_title_fix.sh" 2>&1); rc=$?
  printf 'PRTITLE\tnew\t%s\t%s\t%s\n' "$n" "$rc" "$out"
done
out=$(PR_TITLE="$big" bash --noprofile --norc -euo pipefail "$W/pr_title_old.sh" 2>&1); rc=$?
printf 'PRTITLE\told-big\t0\t%s\t\n' "$rc"
out=$(PR_TITLE="$big" bash --noprofile --norc -euo pipefail "$W/pr_title_fix.sh" 2>&1); rc=$?
printf 'PRTITLE\tnew-big\t0\t%s\t%s\n' "$rc" "${out:0:30}"
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _report(results: Dict[str, str], hours_ago: float = 1.0, finished_at="auto", extra: Optional[List[Dict]] = None) -> Dict:
    summary: Dict = {"run_id": "selftest", "total": len(results)}
    if finished_at == "auto":
        summary["finished_at"] = _stamp(_now() - timedelta(hours=hours_ago))
    elif finished_at is not None:
        summary["finished_at"] = finished_at
    rows = [{"id": i, "status": s, "duration_ms": 1} for i, s in results.items()] + (extra or [])
    summary["results"] = rows
    return {"summary": summary, "results": rows}


def _self_test_cases(real_entries: List[Dict]) -> List[Dict]:
    base = {e["id"]: "PASS" for e in ST_REGISTRY["entries"]}

    def st(**changes: str) -> Dict[str, str]:
        out = dict(base)
        for k, v in changes.items():
            out["T-" + k.replace("_", "-").upper()] = v
        return out

    cases: List[Dict] = []

    # red_ok: does the step WITHOUT the gated exclusion pass? red_abs_ok: does it pass WITHOUT the absent-id check?
    # Both default to the real step's outcome, since most cases have neither a gated NOT_EXEC nor a missing id.
    def add(name: str, report: Dict, stale_ok: bool, block_ok: bool, red_ok: Optional[bool] = None,
            registry: Optional[Dict] = None, note: str = "", red_abs_ok: Optional[bool] = None) -> None:
        cases.append({
            "name": name, "report": report, "registry": registry or ST_REGISTRY,
            "stale_ok": stale_ok, "block_ok": block_ok,
            "red_ok": block_ok if red_ok is None else red_ok,
            "red_abs_ok": block_ok if red_abs_ok is None else red_abs_ok, "note": note,
        })

    def without(results: Dict[str, str], *ids: str) -> Dict[str, str]:
        return {k: v for k, v in results.items() if k not in ids}

    def no_results_field() -> Dict:
        rep = _report(base)
        del rep["summary"]["results"]
        del rep["results"]
        return rep

    add("clean-fresh", _report(base), True, True, note="a fresh clean report passes")
    add("critical-fail", _report(st(CRIT_001="FAIL")), True, False, note="a critical FAIL blocks")
    add("high-fail", _report(st(HIGH_001="FAIL")), True, False, note="a high FAIL blocks")
    add("critical-notexec", _report(st(CRIT_002="NOT_EXEC")), True, False, note="an ungated critical NOT_EXEC blocks")
    add("high-notexec", _report(st(HIGH_001="NOT_EXEC")), True, False, note="an ungated high NOT_EXEC blocks")
    add("medium-low-fail", _report(st(MED_001="FAIL", LOW_001="FAIL")), True, True, note="a medium or low FAIL alone passes")
    add("medium-notexec", _report(st(MED_001="NOT_EXEC")), True, True, note="a medium NOT_EXEC passes")
    add("gated-notexec", _report(st(GCRIT_001="NOT_EXEC", GHIGH_001="NOT_EXEC")), True, True, False,
        note="a gated NOT_EXEC passes (the RED: without the exclusion it blocks)")
    add("gated-notexec-medium-fail", _report(st(GCRIT_001="NOT_EXEC", GHIGH_001="NOT_EXEC", MED_001="FAIL")), True, True, False,
        note="gated NOT_EXEC + a medium FAIL passes")
    add("gated-notexec-critical-fail", _report(st(GCRIT_001="NOT_EXEC", CRIT_001="FAIL")), True, False,
        note="a gated NOT_EXEC does not hide a real critical FAIL")
    add("gated-critical-fail", _report(st(GCRIT_001="FAIL")), True, False, note="a FAIL of a gated critical id blocks")
    add("gated-high-fail", _report(st(GHIGH_001="FAIL")), True, False, note="a FAIL of a gated high id blocks")
    add("gated-medium-fail", _report(st(GMED_001="FAIL")), True, True, note="a gated MEDIUM id's FAIL is still only medium")
    add("unknown-id-fail", _report(base, extra=[{"id": "UNKNOWN-abc123", "status": "FAIL", "duration_ms": 1}]), True, True,
        note="an id the registry does not hold has no severity and does not block (today's behaviour, pinned)")
    add("stale-40h", _report(base, hours_ago=40), False, True, note="a report 40 h old blocks (stale step)")
    add("stale-36h30m", _report(base, hours_ago=36.5), False, True, note="36.5 h old blocks: the cutoff is exact, not whole hours")
    add("fresh-35h30m", _report(base, hours_ago=35.5), True, True, note="35.5 h old passes")
    add("stale-no-finished-at", _report(base, finished_at=None), False, True, note="no summary.finished_at blocks")
    add("stale-garbage-finished-at", _report(base, finished_at="not-a-date"), False, True, note="an unparseable finished_at blocks")

    # A report that does not mention a registry entry at all: the runner never got to it (a runner that dies early still
    # writes a summary). Critical/high ungated entries must be in the report; medium/low and gated ones need not be.
    add("empty-results", _report({}), True, False, red_abs_ok=True,
        note="a fresh report with `results: []` blocks: nothing ran (the RED: without the absent-id check it passes)")
    add("no-results-field", no_results_field(), True, False, red_abs_ok=True, note="a fresh summary with no `results` at all blocks")
    add("missing-critical-id", _report(without(base, "T-CRIT-002")), True, False, red_abs_ok=True,
        note="a fresh report missing one critical ungated id blocks")
    add("missing-high-id", _report(without(base, "T-HIGH-001")), True, False, red_abs_ok=True,
        note="a fresh report missing one high ungated id blocks")
    add("missing-gated-ids-only", _report(without(base, "T-GCRIT-001", "T-GHIGH-001")), True, True,
        note="a fresh report missing only gated ids passes")
    add("missing-medium-low-only", _report(without(base, "T-MED-001", "T-LOW-001", "T-GMED-001")), True, True,
        note="medium and low ids need not be in the report")
    add("gated-notexec-missing-critical",
        _report(without(st(GCRIT_001="NOT_EXEC", GHIGH_001="NOT_EXEC"), "T-CRIT-001")), True, False, red_ok=False, red_abs_ok=True,
        note="a gated NOT_EXEC does not hide a missing critical id")

    # The real registry, the way a scheduled run reports it: every test PASS, the gated ones NOT_EXEC.
    real_gated = [e["id"] for e in real_entries if e.get("gated")]
    real_results = {e["id"]: ("NOT_EXEC" if e.get("gated") else "PASS") for e in real_entries}
    real_report = _report(real_results, extra=[{"id": "UNKNOWN-unit01", "status": "PASS", "duration_ms": 1}])
    real_registry = {"version": 1, "entries": real_entries}
    stripped = {"version": 1, "entries": [{k: v for k, v in e.items() if k != "gated"} for e in real_entries]}
    add("real-registry-replay", real_report, True, True, False, registry=real_registry,
        note=f"the real registry ({len(real_entries)} ids, {len(real_gated)} gated) in the shape of a scheduled run passes")
    add("real-registry-without-gated", real_report, True, False, registry=stripped,
        note="the same report against a registry WITHOUT `gated` blocks: land registry.json first")
    unknown = [{"id": "UNKNOWN-unit01", "status": "PASS", "duration_ms": 1}]
    required = [e["id"] for e in real_entries if e["severity"] in ("critical", "high") and not e.get("gated")]
    add("real-registry-empty-report", _report({}), True, False, registry=real_registry, red_abs_ok=True,
        note=f"the real registry with `results: []` blocks: {len(required)} critical/high ungated ids never ran")
    first_critical = next(e["id"] for e in real_entries if e["severity"] == "critical" and not e.get("gated"))
    add("real-registry-one-critical-missing", _report(without(real_results, first_critical), extra=unknown), True, False,
        registry=real_registry, red_abs_ok=True, note=f"the real scheduled-run report minus {first_critical} blocks")
    add("real-registry-gated-ids-missing", _report(without(real_results, *real_gated), extra=unknown), True, True,
        registry=real_registry, note="the real report without the gated ids at all passes")
    return cases


def _extract_steps(patched_text: str) -> Dict[str, str]:
    data = yaml.safe_load(patched_text)
    steps = {s["name"]: s.get("run", "") for s in data["jobs"]["qa-gate"]["steps"]}
    return steps


def _run_in_shell(workdir: Path, args: argparse.Namespace) -> Tuple[Optional[str], str]:
    """Run run-cases.sh with bash+jq here, or in a container. Returns (stdout, how)."""
    native_ok = False
    if shutil.which("bash") and shutil.which("jq") and not args.self_test_docker:
        d = subprocess.run(["bash", "-c", 'date -d "2026-01-01T00:00:00Z" +%s'], capture_output=True)
        native_ok = d.returncode == 0
    if native_ok:
        env = dict(os.environ, CASE_ROOT=str(workdir).replace("\\", "/"))
        r = subprocess.run(["bash", str(workdir / "run-cases.sh")], capture_output=True, text=True, encoding="utf-8", env=env)
        return r.stdout, "native bash+jq (the steps write /tmp/latest.json, /tmp/registry.json, /tmp/blocking.tsv)"
    docker = shutil.which("docker")
    if not docker:
        return None, "neither bash+jq (with GNU date) nor docker is available here"
    cmd = [docker, "run", "--rm", "--network", "none", "--mount", f"type=bind,source={workdir},target=/w",
           args.self_test_image, "bash", "/w/run-cases.sh"]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0 and "RESULT" not in r.stdout:
        return None, f"docker run failed ({r.returncode}): {(r.stderr or r.stdout).strip()[:300]}"
    return r.stdout, "docker run --rm --network none --mount type=bind,source=<dir>,target=/w " + args.self_test_image + " bash /w/run-cases.sh"


def self_test(args: argparse.Namespace) -> int:
    if not HAVE_YAML:
        print("--self-test needs PyYAML (pip install pyyaml)")
        return 2
    print("== harden-deploy-gate --self-test ==")
    results: List[Tuple[bool, str]] = []

    def check(ok: bool, what: str) -> None:
        results.append((ok, what))
        print(f"  [{'ok' if ok else 'FAIL'}] {what}")

    ids, real_entries = load_registry(args.registry)
    fixture_ids = [e["id"] for e in ST_REGISTRY["entries"]]

    print("\n-- patcher, on fixture workflows")
    std = patch_text(FX_STANDARD, None, fixture_ids)
    check(std.status == "patched" and std.yaml == "ok", f"standard repo patches and validates (status={std.status}, yaml={std.yaml})")
    check(std.changes == ["gate-hardened", "pr-title-fixed"], f"changes are gate-hardened + pr-title-fixed (got {std.changes})")
    again = patch_text(std.new_text or "", None, fixture_ids)
    check(again.status == "already-patched" and again.new_text == std.new_text, "second run changes nothing (idempotent)")
    check("PR_TITLE_FIRST=$(printf" not in (std.new_text or "") and PR_TITLE_NEW_LINES[0] in (std.new_text or ""),
          "FU-224: the pipeline is gone, the pipe-free pair is in")
    check(f"MAX_AGE_HOURS={MAX_AGE_HOURS}\n" in (std.new_text or ""), f"MAX_AGE_HOURS={MAX_AGE_HOURS}")

    crlf = patch_text(FX_STANDARD.replace("\n", "\r\n"), None, fixture_ids)
    check(crlf.status == "patched" and (crlf.new_text or "").count("\n") == (crlf.new_text or "").count("\r\n"),
          "a CRLF file stays CRLF throughout")
    check((crlf.new_text or "").replace("\r\n", "\n") == std.new_text, "CRLF and LF input give the same patch")
    mixed = patch_text(FX_STANDARD.replace("\n", "\r\n", 3), None, fixture_ids)
    check(mixed.status == "mismatch" and mixed.reason == "mixed-eol", "mixed line endings are refused, not normalised")

    filt = patch_text(FX_FILTERED, r"^(IA-|SMS-)", fixture_ids)
    check(filt.status == "patched" and filt.filter == "^(IA-|SMS-)" and filt.filter_matches == 0 and "grep -E" not in (filt.new_text or ""),
          f"a vacuous id filter is detected, proven to match 0 ids, and dropped (matches={filt.filter_matches})")
    hit = patch_text(FX_FILTERED, r"^(IA-|SMS-)", fixture_ids + ["SMS-001"])
    check(hit.status == "mismatch" and hit.reason == "filter-not-vacuous", "a filter that DOES match a registry id is not dropped")

    nog = patch_text(FX_NO_GATE, None, fixture_ids)
    check(nog.status == "patched" and nog.changes[0] == "gate-inserted" and nog.yaml == "ok", f"a gate-less file gets the job and needs: qa-gate (yaml={nog.yaml})")
    job_std = _job_text(std.new_text or "", "qa-gate")
    job_nog = _job_text(nog.new_text or "", "qa-gate")
    check(job_std == job_nog and job_std != "", "the inserted qa-gate job is byte-identical to a patched standard repo's")
    check(patch_text(nog.new_text or "", None, fixture_ids).status == "already-patched", "the gate-less patch is idempotent too")
    check(patch_text(FX_NO_GATE.replace("    runs-on: self-hosted\n", "    runs-on: self-hosted\n    needs: other\n", 1), None, fixture_ids).reason == "needs",
          "a gate-less job that already has `needs:` is left for a human")

    print("\n-- the generated steps, run for real (bash + jq) against fixture reports")
    steps = _extract_steps(std.new_text or "")
    stale_run, block_run = steps[STEP_STALE], steps[STEP_BLOCK_NEW]
    red_lines = [l for l in block_run.splitlines(keepends=True) if GATED_SKIP_LINE not in l.strip()]
    check(len(red_lines) == len(block_run.splitlines(keepends=True)) - 1, "the gated exclusion is exactly one line of the block step")
    check(block_run == "\n".join(l[10:] for l in block_step_lines()[2:]) + "\n", "the block step YAML-parses to the script this tool generated")
    red_run = "".join(red_lines)
    block_script_lines = block_run.splitlines()
    no_absent = _remove_block(block_script_lines, ABSENT_JQ_LINES)
    no_absent = _remove_block(no_absent, ["  " + ABSENT_STATUS_LINE]) if no_absent is not None else None
    absent_len = len(ABSENT_JQ_LINES) + 1
    check(no_absent is not None and len(block_script_lines) - len(no_absent) == absent_len,
          f"the absent-id check is exactly {absent_len} lines of the block step (one jq command, and the line that words its rows)")
    red_abs_run = "\n".join(no_absent or []) + "\n"

    fix_lines = [l.strip() for l in (std.new_text or "").splitlines() if l.strip().startswith("PR_TITLE_FIRST=")]
    old_pr = "set -euo pipefail\nPR_TITLE_FIRST=$(printf '%s' \"$PR_TITLE\" | head -n1 | cut -c1-120)\nprintf '%s' \"$PR_TITLE_FIRST\"\n"

    cases = _self_test_cases(real_entries)
    workdir = Path(tempfile.mkdtemp(prefix="gate-selftest-"))
    try:
        (workdir / "stale.sh").write_text(stale_run, encoding="utf-8", newline="\n")
        (workdir / "block.sh").write_text(block_run, encoding="utf-8", newline="\n")
        (workdir / "block_red.sh").write_text(red_run, encoding="utf-8", newline="\n")
        (workdir / "block_red_absent.sh").write_text(red_abs_run, encoding="utf-8", newline="\n")
        (workdir / "pr_title_fix.sh").write_text(
            "\n".join(fix_lines) + "\nprintf '%s' \"$PR_TITLE_FIRST\"\n", encoding="utf-8", newline="\n")
        (workdir / "pr_title_old.sh").write_text(old_pr, encoding="utf-8", newline="\n")
        (workdir / "run-cases.sh").write_text(_RUN_CASES_SH, encoding="utf-8", newline="\n")
        for c in cases:
            d = workdir / "cases" / c["name"]
            d.mkdir(parents=True)
            (d / "latest.json").write_text(json.dumps(c["report"]), encoding="utf-8", newline="\n")
            (d / "registry.json").write_text(json.dumps(c["registry"]), encoding="utf-8", newline="\n")
        stdout, how = _run_in_shell(workdir, args)
        print(f"  runner: {how}")
        if stdout is None:
            check(False, "could not run the shell steps: " + how)
        else:
            got: Dict[Tuple[str, str], Tuple[int, int, int, int]] = {}
            pr: Dict[str, Tuple[str, str, str]] = {}
            for line in stdout.splitlines():
                parts = line.split("\t")
                if parts[0] == "RESULT" and len(parts) == 7:
                    got[(parts[1], parts[2])] = (int(parts[3]), int(parts[4]), int(parts[5]), int(parts[6]))
                elif parts[0] == "PRTITLE" and len(parts) >= 4:
                    pr[parts[1] + ":" + parts[2]] = (parts[3], parts[4] if len(parts) > 4 else "", parts[5] if len(parts) > 5 else "")
            for c in cases:
                modes = {m: got.get((c["name"], m)) for m in ("-e", "-eo pipefail")}
                if None in modes.values():
                    check(False, f"{c['name']}: no result from the runner")
                    continue
                if modes["-e"] != modes["-eo pipefail"]:
                    check(False, f"{c['name']}: `bash -e` and `bash -eo pipefail` disagree: {modes}")
                    continue
                rc_stale, rc_block, rc_red, rc_red_abs = modes["-e"]  # type: ignore[misc]
                ok = ((rc_stale == 0) == c["stale_ok"] and (rc_block == 0) == c["block_ok"]
                      and (rc_red == 0) == c["red_ok"] and (rc_red_abs == 0) == c["red_abs_ok"])
                verdict = "deploy PASSES" if rc_stale == 0 and rc_block == 0 else "deploy BLOCKED"
                check(ok, f"{c['name']:<36} {verdict:<15} (stale rc={rc_stale}, block rc={rc_block}, "
                          f"w/o gated-exclusion rc={rc_red}, w/o absent-check rc={rc_red_abs})  {c['note']}")
            # The REDs, stated on their own.
            for name in ("gated-notexec", "real-registry-replay"):
                rc = got.get((name, "-e"), (0, 0, 0, 0))
                check(rc[1] == 0 and rc[2] != 0, f"RED {name}: with the gated exclusion the step passes (rc={rc[1]}); without it, it blocks (rc={rc[2]})")
            for name in ("empty-results", "real-registry-empty-report"):
                rc = got.get((name, "-e"), (0, 0, 0, 0))
                check(rc[1] != 0 and rc[3] == 0,
                      f"RED {name}: with the absent-id check the step blocks (rc={rc[1]}); without it, the empty report passes (rc={rc[3]})")
            # What the log says about an absent id.
            absent_msg = "not executed (absent from the report)"

            def block_log(case: str) -> str:
                p = workdir / "out" / f"{case}.-e.block.log"
                return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""

            log = block_log("missing-critical-id")
            check(f"::error::critical QA {absent_msg} blocking deploy: T-CRIT-002" in log and log.count(absent_msg) == 2
                  and "1 CRITICAL/HIGH test(s) FAILing, NOT_EXEC or absent from the report" in log,
                  f"missing-critical-id: the log lists T-CRIT-002 as \"{absent_msg}\" and counts it in the block message")
            log = block_log("empty-results")
            check(all(f"::error::{sev} QA {absent_msg} blocking deploy: {i}" in log
                      for sev, i in (("critical", "T-CRIT-001"), ("critical", "T-CRIT-002"), ("high", "T-HIGH-001")))
                  and "T-GCRIT-001" not in log and "3 CRITICAL/HIGH test(s)" in log,
                  "empty-results: the log lists the 3 critical/high ungated ids as absent, and no gated id")
            # FU-224.
            for n, want in (("1", "short title"), ("2", "first line"), ("3", "x" * 120), ("4", ""), ("5", "multi")):
                r = pr.get("new:" + n)
                check(r is not None and r[0] == "0" and r[1] == want, f"FU-224 title #{n}: pipe-free expansion gives {want[:20]!r}{'...' if len(want) > 20 else ''} (rc={r[0] if r else '?'})")
            old_big, new_big = pr.get("old-big:0"), pr.get("new-big:0")
            check(new_big is not None and new_big[0] == "0", "FU-224: a 105 KB multi-line title is fine with the new lines")
            print(f"  info: the OLD printf|head|cut pipeline on that same title exits {old_big[0] if old_big else '?'} under pipefail (141 = SIGPIPE)")
            for name in ("gated-notexec", "missing-critical-id"):
                sample = workdir / "out" / f"{name}.-e.block.log"
                if sample.exists():
                    print(f"\n  block step log for `{name}`:")
                    for l in sample.read_text(encoding="utf-8", errors="replace").splitlines():
                        print("    " + l)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    bad = [w for ok, w in results if not ok]
    print(f"\n{len(results) - len(bad)} of {len(results)} checks passed" + ("" if not bad else f"; FAILED: {len(bad)}"))
    return 1 if bad else 0


def _remove_block(lines: List[str], block: List[str]) -> Optional[List[str]]:
    """`lines` without the one run of lines equal to `block`; None unless it occurs exactly once."""
    hits = [i for i in range(len(lines) - len(block) + 1) if lines[i:i + len(block)] == block]
    if len(hits) != 1:
        return None
    return lines[:hits[0]] + lines[hits[0] + len(block):]


def _job_text(text: str, job: str) -> str:
    lines = text.replace("\r\n", "\n").split("\n")
    _, jobs = locate_jobs(lines)
    j = next((j for j in jobs if j.name == job), None)
    if j is None:
        return ""
    end = j.end
    while end > j.start and not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[j.start:end])


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ref", default=DEFAULT_REF, help=f"git ref to read each repo's workflow from (default {DEFAULT_REF})")
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR,
                    help="dry-run output: <dir>/<repo>/.github/workflows/deploy-prod.yml, a .diff, SUMMARY.txt (ignored with --apply)")
    ap.add_argument("--base", type=Path, default=DEFAULT_BASE, help="directory that holds the clones (default: your home)")
    ap.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY, help="registry.json the id filters are proven against")
    ap.add_argument("--only", default=None, help="comma-separated subset of clone directory names")
    ap.add_argument("--diff-for", default=",".join(SPOTLIGHT_DIFF_REPOS), help="comma-separated repos to print a full diff for")
    ap.add_argument("--apply", action="store_true",
                    help="write the patched file into the clone's working tree instead of --out-dir. Refused unless --ref is the "
                         "clone's checked-out HEAD and the file is clean. Never stages or commits. Human use only.")
    ap.add_argument("--self-test", action="store_true", help="run the generated gate steps against fixture reports (bash+jq, or docker)")
    ap.add_argument("--self-test-docker", action="store_true", help="with --self-test: use the container even when bash+jq exist here")
    ap.add_argument("--self-test-image", default=DEFAULT_SELFTEST_IMAGE,
                    help="with --self-test: image with bash, jq and GNU date, used when they are missing here "
                         f"(default {DEFAULT_SELFTEST_IMAGE}; env GATE_SELFTEST_IMAGE)")
    args = ap.parse_args()

    if args.self_test:
        sys.exit(self_test(args))

    ids, _ = load_registry(args.registry)
    repos = REPOS
    if args.only:
        wanted = {r.strip() for r in args.only.split(",") if r.strip()}
        unknown = wanted - {n for n, _ in REPOS}
        if unknown:
            print(f"WARNING: --only names unknown repos (ignored): {sorted(unknown)}")
        repos = [r for r in REPOS if r[0] in wanted]
    spotlight = {r.strip() for r in args.diff_for.split(",") if r.strip()}

    print(("MODE: --apply -> writing clone working trees (no git add/commit)" if args.apply
           else f"MODE: dry run -> patched copies under {args.out_dir}; no repo is touched"))
    print(f"REF: {args.ref}   BASE: {args.base}   REGISTRY: {args.registry} ({len(ids)} ids)")
    if not HAVE_YAML:
        print("NOTE: PyYAML is not installed: patched files are NOT being validated.")
    print()

    rows: List[Row] = []
    for name, legacy in repos:
        row = process_repo(name, legacy, args, ids)
        if row.status == "patched":
            if args.apply:
                refusal = apply_to_clone(name, row, args)
                if refusal:
                    row.status, row.detail = "skip:apply-refused", refusal
            else:
                dest = args.out_dir / name / WORKFLOW_PATH
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(row.new_text.encode("utf-8"))
                (args.out_dir / name / "deploy-prod.yml.diff").write_text("".join(row.diff), encoding="utf-8", newline="")
        rows.append(row)
        extra = f"  [{'; '.join(row.warnings)}]" if row.warnings else ""
        what = ", ".join(row.changes) if row.changes else "-"
        why = f"  -- {row.detail}" if row.detail else ""
        print(f"[{row.status}] {name} @ {row.sha or '-'}  {what}  yaml={row.yaml}{extra}{why}")

    patched = [r for r in rows if r.status == "patched"]
    already = [r for r in rows if r.status == "already-patched"]
    skipped = [r for r in rows if r.status.startswith("skip")]
    mism = [r for r in rows if r.status.startswith("mismatch")]
    yaml_fail = [r for r in rows if r.yaml.startswith("FAIL")]

    print("\n--- Summary ---")
    print(f"patched:         {len(patched)}")
    print(f"already patched: {len(already)}")
    print(f"skipped:         {len(skipped)}" + "".join(f"\n  - {r.name}: {r.status} ({r.detail})" for r in skipped))
    print(f"mismatch:        {len(mism)}" + "".join(f"\n  ! {r.name}: {r.status}: {'; '.join(r.warnings)}" for r in mism))
    if HAVE_YAML:
        checked = [r for r in rows if r.yaml not in ("-", "")]
        print(f"PyYAML:          {sum(1 for r in checked if r.yaml.startswith('ok'))} of {len(checked)} validated files ok, {len(yaml_fail)} failed")

    proven = [r for r in rows if r.filter is not None]
    print(f"\n--- Id-filter vacuity proof ({len(ids)} ids in {args.registry}) ---")
    if proven:
        prefixes: Dict[str, int] = {}
        for i in ids:
            p = re.sub(r"-\d{3}$", "", i).split("-")[0]
            prefixes[p] = prefixes.get(p, 0) + 1
        for r in proven:
            verdict = "VACUOUS: the gate could never block; dropped" if r.filter_matches == 0 else "NOT vacuous: left in place"
            print(f"  {r.name:<32} grep -E '{r.filter}'  keeps {r.filter_matches} of {len(ids)} registry ids -> {verdict}")
        print("  registry id prefixes: " + ", ".join(f"{k} x{v}" for k, v in sorted(prefixes.items(), key=lambda kv: -kv[1])))
    else:
        print("  no id filter found in any file read")

    for r in patched:
        if r.name in spotlight:
            print(f"\n=== unified diff: {r.name} ===")
            sys.stdout.write("".join(r.diff))
            print(f"=== end diff: {r.name} ===")

    if not args.apply:
        args.out_dir.mkdir(parents=True, exist_ok=True)
        with (args.out_dir / "SUMMARY.txt").open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(f"{r.status:30s} {r.name:34s} sha={r.sha or '-':8s} yaml={r.yaml}  changes={', '.join(r.changes) or '-'}"
                         f"  filter={r.filter or '-'}  warnings={'; '.join(r.warnings) or '-'}\n")
        print(f"\nWrote {args.out_dir / 'SUMMARY.txt'}")

    sys.exit(1 if mism or yaml_fail else 0)


if __name__ == "__main__":
    main()
