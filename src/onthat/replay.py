"""`onthat replay sessions`: discover, parse, plan calls, guard, draft, check, write.

Prints counts, ids, reasons and account metadata only; never prompt or transcript text.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from onthat.bursts import merge_same_line, split_efforts, transcript_of
from onthat.cache import DraftCache, draft_key
from onthat.codex_call import CODEX_MODEL, codex_login_problem, resolve_codex_binary, run_codex
from onthat.digest import build_digest
from onthat.discover import discover
from onthat.guard import (
    HeadlessAccount,
    headless_problem,
    mask_email,
    read_headless_account,
    resolve_claude_binary,
    session_problem,
    session_route_problem,
    signature_problem,
    terms_problem,
)
from onthat.lines import group_of, load_groups
from onthat.output import write_outputs
from onthat.parse_claude import parse_claude
from onthat.parse_codex import load_thread_names, parse_codex
from onthat.project import (
    PROJECT_PROMPT,
    PROJECT_SCHEMA_JSON,
    draft_project,
    project_input,
    project_key,
    usable_project,
    validate_project,
)
from onthat.record import build_record
from onthat.session import Session
from onthat.summarize import (
    CALL_TIMEOUT_S,
    GOAL_SCHEMA_JSON,
    KILL_GRACE_S,
    SYSTEM_PROMPT,
    CallResult,
    run_claude_summary,
    workdir_problem,
)

CONFIRM_ABOVE_CALLS = 20  # above this, --yes is required (20 x the $0.05 API-equivalent cap)
EST_COST_PER_CALL = 0.002  # an estimate, without the harness's own overhead
MAX_COST_PER_CALL = 0.05  # the --max-budget-usd cap on every call
STOP_AFTER_FAILURES = 3  # consecutive failed calls end the calling
# A failed call is tried once more (its first attempt counts toward usage either way). Not
# retried: a timeout (slow again is likely), a call that could not start, or an interrupt.
RETRYABLE = frozenset({"exit_nonzero", "is_error", "not_success", "bad_json", "schema"})
EXIT_NEEDS_YES = 3
EXIT_INTERRUPTED = 130  # 128 + SIGINT, the shell's code for a Ctrl-C

Echo = Callable[[str], None]


@dataclass
class Options:
    claude_dir: Path | None
    codex_home: Path | None
    out_root: Path
    workdir: Path  # ~/.onthat/summarizer: the empty directory the CLI runs in
    home: Path
    config_dir: Path | None = None  # CLAUDE_CONFIG_DIR for the child; None = the CLI default
    days: int = 30
    limit: int | None = None
    yes: bool = False
    seed_only: bool = False
    assert_same_account: bool = False
    allow_consumer_plan: bool = False  # by default consumer plans get seed lines
    claude_bin: Path | None = None
    codex_bin: Path | None = None
    cache_path: Path | None = None  # drafts kept for unchanged digests; None = always call
    verify_signature: bool = True  # tests run an unsigned stub; the CLI always verifies
    timeout_s: float = CALL_TIMEOUT_S
    grace_s: float = KILL_GRACE_S


def _call(
    vendor: str, digest: str, binary: Path | None, codex_bin: Path | None, opts: Options
) -> CallResult:
    """One draft through the session's own vendor: Claude's CLI or Codex's."""
    if vendor == "codex":
        return run_codex(
            digest,
            codex_bin=codex_bin,
            workdir=opts.workdir,
            instructions=SYSTEM_PROMPT,
            schema_name="codex-schema.json",
            schema_json=GOAL_SCHEMA_JSON,
            timeout_s=opts.timeout_s,
            grace_s=opts.grace_s,
        )
    return run_claude_summary(
        digest,
        claude_bin=binary,
        workdir=opts.workdir,
        config_dir=opts.config_dir,
        timeout_s=opts.timeout_s,
        grace_s=opts.grace_s,
    )


def _sum(a: float | None, b: float | None) -> float | None:
    return None if a is None and b is None else (a or 0) + (b or 0)


def _under(path: str | None, root: Path) -> bool:
    return bool(path) and Path(path).resolve().is_relative_to(root.resolve())


def load_sessions(opts: Options, now: datetime, echo: Echo) -> list[Session]:
    names = load_thread_names(opts.codex_home) if opts.codex_home else {}
    sessions: list[Session] = []
    unused: Counter[str] = Counter()
    for vendor, path in discover(opts.claude_dir, opts.codex_home, now, opts.days):
        try:
            s = parse_claude(path) if vendor == "claude" else parse_codex(path, names)
        except Exception as exc:  # report the type only: a message could quote content
            unused[f"{vendor}:parse_error:{type(exc).__name__}"] += 1
            continue
        if s is None:
            unused[f"{vendor}:no_human_prompt_or_subthread"] += 1
        elif _under(s.cwd, opts.workdir):
            unused[f"{vendor}:summarizer_dir"] += 1  # an Onthat call's own session (recursion)
        else:
            for effort in split_efforts(s):  # a months-long session is many efforts
                if (now - effort.last_ts).days >= opts.days:
                    unused[f"{vendor}:outside_window"] += 1
                else:
                    sessions.append(effort)
    sessions.sort(key=lambda s: s.last_ts, reverse=True)
    by_vendor = Counter(s.vendor for s in sessions)
    echo(
        f"efforts in the last {opts.days} days: claude={by_vendor['claude']} "
        f"codex={by_vendor['codex']}; not used: {dict(unused) or 'none'}"
    )
    return sessions


def login_problem(h: HeadlessAccount, opts: Options) -> str | None:
    return headless_problem(h) or terms_problem(h, allow_consumer=opts.allow_consumer_plan)


def check_claude_cli(
    opts: Options, echo: Echo
) -> tuple[Path | None, HeadlessAccount | None, str | None]:
    """The printed check: binary identity, then the login the calls would use."""
    binary = resolve_claude_binary(opts.claude_bin)
    if binary is None:
        echo("claude CLI: not found at a known absolute path (pass --claude-bin)")
        return None, None, "claude_cli_not_found"
    if opts.verify_signature and (problem := signature_problem(binary)):
        echo(f"claude CLI: {binary} refused ({problem})")
        return binary, None, problem
    h = read_headless_account(
        binary, workdir=opts.workdir, config_dir=opts.config_dir, home=opts.home
    )
    problem = login_problem(h, opts) or workdir_problem(opts.workdir)
    echo(
        f"claude CLI: {binary} | loggedIn={h.logged_in} authMethod={h.auth_method} "
        f"apiProvider={h.api_provider} apiKeySource={'yes' if h.api_key_source else 'no'}"
    )
    echo(
        f"claude login: account={(h.account_uuid or '?')[:8]} org={(h.org_uuid or '?')[:8]} "
        f"email={mask_email(h.email)} organizationType={h.organization_type} "
        f"billingType={h.billing_type} -> {problem or 'usable'}"
    )
    return binary, h, problem


def check_codex_cli(opts: Options, echo: Echo) -> tuple[Path | None, str | None]:
    """The printed check for Codex: a known binary and a ChatGPT login."""
    binary = resolve_codex_binary(opts.codex_bin)
    if binary is None:
        echo("codex CLI: not found at a known absolute path (pass --codex-bin)")
        return None, "codex_cli_not_found"
    problem = codex_login_problem(binary, opts.workdir) or workdir_problem(opts.workdir)
    echo(f"codex CLI: {binary} -> {problem or 'usable (ChatGPT login)'}")
    return binary, problem


def plan_calls(
    sessions: list[Session],
    opts: Options,
    now: datetime,
    h: HeadlessAccount | None,
    cli_problem: str | None,
    codex_problem: str | None = "codex_cli_unchecked",
) -> list[str | None]:
    """Per session: None (a call is planned) or the reason it gets no call."""
    plan: list[str | None] = []
    for s in sessions:
        if opts.seed_only:
            reason = "seed_only_mode"
        elif s.vendor == "codex":
            # Codex rollouts record no account: a call needs a ChatGPT login and the user's
            # word that it is the one the sessions ran on.
            if build_digest(s, now) is None:
                reason = "older_than_30_days"
            elif codex_problem:
                reason = codex_problem
            elif not opts.assert_same_account:
                reason = "session_account_unknown"
            else:
                reason = None
        elif build_digest(s, now) is None:
            reason = "older_than_30_days"
        elif cli_problem or h is None:
            reason = cli_problem or "claude_cli_unchecked"
        else:
            reason = session_problem(s, h, assert_same=opts.assert_same_account)
            reason = reason or session_route_problem(s)
        if reason is None and opts.limit is not None and plan.count(None) >= opts.limit:
            reason = "over_limit"
        plan.append(reason)
    return plan


def account_basis(s: Session, h: HeadlessAccount | None, opts: Options) -> str | None:
    """How the session's account was matched to the login: "verified" (its own recorded
    account), "asserted" (none recorded, --assert-same-account) or None (no match)."""
    if s.vendor == "codex":
        return "asserted" if opts.assert_same_account else None
    if h is None:
        return None
    if session_problem(s, h, assert_same=False) is None:
        return "verified"
    if opts.assert_same_account and session_problem(s, h, assert_same=True) is None:
        return "asserted"
    return None


def add_project_lines(
    records: list[dict],
    *,
    can_call: dict[str, bool],
    binary: Path | None,
    codex_bin: Path | None,
    opts: Options,
    cache: DraftCache | None,
) -> tuple[dict[str, int], float]:
    """Give every record its session's project line (str or None), drafted from the session's
    effort lines, title and repos through the session's own vendor, or reused from the cache."""
    counts: Counter[str] = Counter()
    cost = 0.0
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in records:
        r["project"] = None
        groups.setdefault((r["vendor"], r["session_id"].split("#", 1)[0]), []).append(r)
    for (vendor, _), group in groups.items():
        if not can_call.get(vendor):
            continue
        if not any(r["call"]["status"] in ("ok", "failed") for r in group):
            continue  # no call was allowed for this session's account
        group.sort(key=lambda r: r["first_active_hour"])
        title = next((r["seed"]["text"] for r in group if r["seed"]), None)
        efforts = [(r["display_line"], r["repo"], r["written_paths"]) for r in group]
        text = project_input(title, efforts)
        key = project_key(text)
        project = cache.get_text(key) if cache else None
        if project:
            counts["reused"] += 1
        else:
            result = _project_call(vendor, text, binary, codex_bin, opts)
            if result.status == "failed" and result.reason in RETRYABLE:
                result = _project_call(vendor, text, binary, codex_bin, opts)  # one retry
            cost += result.cost_usd or 0
            project = usable_project(result)
            counts["drafted" if project else "failed"] += 1
            if project and cache:
                cache.put_text(key, project)
        for r in group:
            r["project"] = project
    return dict(counts), cost


def _project_call(
    vendor: str, text: str, binary: Path | None, codex_bin: Path | None, opts: Options
) -> CallResult:
    if vendor == "codex":
        return run_codex(
            text,
            codex_bin=codex_bin,
            workdir=opts.workdir,
            instructions=PROJECT_PROMPT,
            schema_name="codex-project-schema.json",
            schema_json=PROJECT_SCHEMA_JSON,
            validate=validate_project,
            timeout_s=opts.timeout_s,
            grace_s=opts.grace_s,
        )
    return draft_project(
        text,
        claude_bin=binary,
        workdir=opts.workdir,
        config_dir=opts.config_dir,
        timeout_s=opts.timeout_s,
        grace_s=opts.grace_s,
    )


def run_replay(opts: Options, *, now: datetime, echo: Echo = print) -> int:
    sessions = load_sessions(opts, now, echo)
    binary, h, cli_problem = None, None, None
    if not opts.seed_only and any(s.vendor == "claude" for s in sessions):
        binary, h, cli_problem = check_claude_cli(opts, echo)
    codex_bin, codex_problem = None, "codex_cli_unchecked"
    if not opts.seed_only and any(s.vendor == "codex" for s in sessions):
        codex_bin, codex_problem = check_codex_cli(opts, echo)
    plan = plan_calls(sessions, opts, now, h, cli_problem, codex_problem)
    no_call = Counter(r for r in plan if r is not None)
    planned = [i for i, reason in enumerate(plan) if reason is None]
    echo(f"no call: {dict(no_call) or 'none'}")
    results: dict[int, CallResult] = {}
    cache = DraftCache(opts.cache_path) if opts.cache_path else None
    keys = {i: draft_key(build_digest(sessions[i], now) or "") for i in planned}
    if cache:
        for i in list(planned):
            if hit := cache.get(keys[i]):  # unchanged since its last draft: keep that line
                draft, model = hit
                results[i] = CallResult("ok", None, draft, 0.0, model, 0.0, "reused", 0)
                planned.remove(i)
        if results:
            echo(f"reused unchanged drafts: {len(results)} (no call)")
    if no_call["session_account_unknown"]:
        echo(
            f"{no_call['session_account_unknown']} claude sessions record no account. If they "
            "all ran on the login above, re-run with --assert-same-account."
        )
    echo(
        f"planned calls: {len(planned)} (claude -p, haiku; codex exec, {CODEX_MODEL}); estimate "
        f"${len(planned) * EST_COST_PER_CALL:.2f} plus unmeasured harness overhead; "
        f"ceiling ${len(planned) * MAX_COST_PER_CALL:.2f}"
    )
    if len(planned) > CONFIRM_ABOVE_CALLS and not opts.yes:
        echo(f"more than {CONFIRM_ABOVE_CALLS} calls: re-run with --yes, or cap with --limit N")
        return EXIT_NEEDS_YES

    failures_in_a_row = 0
    in_flight: int | None = None
    interrupted = False
    try:
        for n, i in enumerate(planned, 1):
            if failures_in_a_row >= STOP_AFTER_FAILURES:
                plan[i] = "stopped_after_failures"
                continue
            # The headless side is checked again immediately before each call.
            vendor = sessions[i].vendor
            if vendor == "codex":
                problem = codex_login_problem(codex_bin, opts.workdir)
                same = True
            else:
                again = read_headless_account(
                    binary, workdir=opts.workdir, config_dir=opts.config_dir, home=opts.home
                )
                same = (again.account_uuid, again.org_uuid) == (h.account_uuid, h.org_uuid)
                problem = login_problem(again, opts)
            problem = problem or workdir_problem(opts.workdir)
            if problem or not same:
                plan[i] = problem or "cli_login_changed"
                echo(f"call {n}/{len(planned)} {sessions[i].session_id[:8]} skipped ({plan[i]})")
                continue
            in_flight = i
            digest = build_digest(sessions[i], now)
            result = _call(vendor, digest, binary, codex_bin, opts)
            if result.status == "failed" and result.reason in RETRYABLE:
                first, result = result, _call(vendor, digest, binary, codex_bin, opts)
                result = replace(
                    result,
                    cost_usd=_sum(first.cost_usd, result.cost_usd),
                    seconds=_sum(first.seconds, result.seconds),
                    attempts=2,
                )
            results[i] = result
            failures_in_a_row = 0 if result.status == "ok" else failures_in_a_row + 1
            status = (
                "ok after retry"
                if result.status == "ok" and result.attempts == 2
                else result.status
            )
            echo(
                f"call {n}/{len(planned)} {sessions[i].session_id[:8]} {status}"
                + (
                    f" ({result.reason}{f': {result.detail}' if result.detail else ''})"
                    if result.reason
                    else ""
                )
            )
            if failures_in_a_row == STOP_AFTER_FAILURES:
                echo(f"{STOP_AFTER_FAILURES} failed calls in a row: no more calls this run")
    except KeyboardInterrupt:  # stop calling, but keep what the finished calls returned
        interrupted = True
        if in_flight is not None and in_flight not in results:
            results[in_flight] = CallResult("failed", "interrupted")  # its child was killed
        for i in planned:
            if i not in results and plan[i] is None:
                plan[i] = "interrupted"
        echo("interrupted: no more calls this run; writing the records gathered so far")

    new_drafts = {
        i: r for i, r in results.items() if r.status == "ok" and r.detail != "reused" and r.draft
    }
    if cache:
        for i, r in new_drafts.items():
            cache.put(keys[i], r.draft, r.model)
    # Neighbouring efforts of one session that got the same line are one effort after all.
    order = sorted(
        range(len(sessions)), key=lambda i: (transcript_of(sessions[i]), sessions[i].first_ts)
    )
    items = merge_same_line([(sessions[i], results.get(i), plan[i]) for i in order])
    items.sort(key=lambda item: item[0].last_ts, reverse=True)
    records = [build_record(s, r, why, account_basis(s, h, opts)) for s, r, why in items]

    live = not opts.seed_only and not interrupted
    claude_ok = live and binary is not None and h is not None and cli_problem is None
    if claude_ok:  # the login is checked again before the project calls too
        again = read_headless_account(
            binary, workdir=opts.workdir, config_dir=opts.config_dir, home=opts.home
        )
        same = (again.account_uuid, again.org_uuid) == (h.account_uuid, h.org_uuid)
        claude_ok = same and not (login_problem(again, opts) or workdir_problem(opts.workdir))
    codex_ok = live and codex_bin is not None and codex_problem is None
    codex_ok = codex_ok and not codex_login_problem(codex_bin, opts.workdir)
    try:
        project_counts, project_cost = add_project_lines(
            records,
            can_call={"claude": claude_ok, "codex": codex_ok},
            binary=binary,
            codex_bin=codex_bin,
            opts=opts,
            cache=cache,
        )
    except KeyboardInterrupt:
        interrupted, project_counts, project_cost = True, {"interrupted": 1}, 0.0
    groups = load_groups(opts.home / ".onthat" / "groups.json")  # saved by the user's agent
    for r in records:
        r["project_group"] = group_of(groups, r.get("project"))
    if cache and (new_drafts or project_counts.get("drafted")):
        cache.save()  # a run that drafted nothing writes nothing under ~/.onthat

    summary = {
        "run_at": now.strftime("%Y-%m-%dT%H:%MZ"),
        "lookback_days": opts.days,
        "records": len(records),
        "line_sources": dict(Counter(r["line_source"] for r in records)),
        "would_share": dict(Counter(r["would_share"] for r in records)),
        "held": sum(r["held"] for r in records),
        "calls": dict(Counter(r.status for r in results.values() if r.detail != "reused")),
        "reused": sum(r.detail == "reused" for r in results.values()),
        "project_lines": project_counts,
        "call_cost_usd": round(sum(r.cost_usd or 0 for r in results.values()) + project_cost, 4),
        "no_call_reasons": dict(
            Counter(r["call"]["reason"] for r in records if r["call"]["status"] == "skipped")
        ),
        "account_basis_by_surface": dict(
            Counter(f"{r['vendor']}/{r['surface']}/{r['account_basis']}" for r in records)
        ),
    }
    if interrupted:
        summary["interrupted"] = True
    run_dir = write_outputs(records, summary, opts.out_root, now)
    for key, value in summary.items():
        echo(f"{key}: {value}")
    echo(f"wrote {run_dir}/ records.jsonl, review.md, labels.csv (mode 600)")
    return EXIT_INTERRUPTED if interrupted else 0
