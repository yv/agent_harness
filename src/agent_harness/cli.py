"""Command line entry point: `harness acp | run | eval | trace`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from dotenv import load_dotenv

from agent_harness.bundle import BundleError, load_bundle
from agent_harness.permissions import PolicyError


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bundle", help="bundle directory (default: the repository's harness/)")
    parser.add_argument(
        "--profile", help="model set from models.yaml: NAME for `models_NAME` (default: `models`)"
    )


def _role_models(values: list[str] | None) -> dict[str, str]:
    out = {}
    for value in values or []:
        role, sep, model = value.partition("=")
        if not sep or ":" not in model:
            raise SystemExit(f"harness: --role-model takes ROLE=provider:model, got '{value}'")
        out[role] = model
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harness", description="Research coding agent harness")
    commands = parser.add_subparsers(dest="command", required=True)

    acp = commands.add_parser("acp", help="serve the agent to an ACP client over stdio")
    _common(acp)

    run = commands.add_parser("run", help="run one task without a client and print the result")
    _common(run)
    run.add_argument("task", help="the task text, or @FILE to read it from a file")
    run.add_argument("--cwd", default=".", help="workspace directory (default: current)")
    run.add_argument(
        "--subagent",
        help="run this subagent directly on the task instead of the orchestrator",
    )
    run.add_argument(
        "--kind", default="locate", help="explorer task kind (with --subagent explorer)"
    )
    run.add_argument(
        "--permissions",
        choices=["strict", "liberal"],
        help="what the orchestrator's shell may do, since nobody can be asked: 'strict' "
        "refuses commands the policy cannot classify and destructive ones; 'liberal' runs "
        "and records them, inside a sandbox only (default: liberal in the sandbox)",
    )
    run.add_argument(
        "--no-sandbox",
        action="store_true",
        help="run shell commands without a sandbox, under 'strict' permissions",
    )
    run.add_argument(
        "--network",
        action="store_true",
        help="let sandboxed shell commands use the network (default: off)",
    )
    run.add_argument("--role-model", action="append", metavar="ROLE=MODEL")
    run.add_argument("--json", action="store_true", help="print the full result as JSON")

    evaluate = commands.add_parser("eval", help="run a benchmark suite and store the results")
    _common(evaluate)
    evaluate.add_argument("suite", choices=["loc"])
    evaluate.add_argument("--split", default="dev", choices=["dev", "holdout"])
    evaluate.add_argument("--limit", type=int, help="run only the first N tasks of the split")
    evaluate.add_argument("--tasks", help="comma-separated task ids to run instead of a split")
    evaluate.add_argument("--repeats", type=int, default=1)
    evaluate.add_argument("--parallel", type=int, default=4)
    evaluate.add_argument("--role-model", action="append", metavar="ROLE=MODEL")
    evaluate.add_argument("--resume", metavar="RUN_DIR", help="continue an interrupted run")
    evaluate.add_argument("--experiments", default="experiments", help="experiment store root")

    trace = commands.add_parser("trace", help="inspect recorded sessions")
    trace_commands = trace.add_subparsers(dest="trace_command", required=True)
    trace_commands.add_parser("list", help="list recorded sessions, newest first")
    show = trace_commands.add_parser("show", help="summarize one session")
    show.add_argument("session", help="session id, a unique prefix of one, or a directory")
    show.add_argument("--events", action="store_true", help="also print the event timeline")
    permissions = trace_commands.add_parser(
        "permissions", help="replay the permission policy over recorded shell commands"
    )
    permissions.add_argument("sessions", nargs="*", help="sessions to use (default: all)")
    permissions.add_argument("--limit", type=int, default=25, help="length of the lists")
    permissions.add_argument(
        "--reads", action="store_true", help="also print every command classified as read"
    )
    replay = trace_commands.add_parser(
        "replay", help="run a subagent again on the task of a recorded handoff"
    )
    _common(replay)
    replay.add_argument("handoff", help="handoff id (h_...) or path to its JSON file")
    replay.add_argument("--cwd", help="workspace to run in (default: the recorded one)")
    replay.add_argument("--role-model", action="append", metavar="ROLE=MODEL")
    replay.add_argument("--json", action="store_true", help="print the full result as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    # stdout carries the protocol in `acp`, so diagnostics go to stderr only.
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

    if args.command == "trace":
        from agent_harness.trace.show import list_sessions, show_session

        if args.trace_command == "list":
            return list_sessions()
        if args.trace_command == "show":
            return show_session(args.session, events=args.events)
        if args.trace_command == "permissions":
            from agent_harness.trace.permissions import permissions_command

            return permissions_command(args.sessions, limit=args.limit, reads=args.reads)

    from agent_harness.models import env_file

    # Variables already in the environment win over the file.
    load_dotenv(env_file())

    try:
        bundle = load_bundle(args.bundle)
        bundle.profile(args.profile)
    except BundleError as exc:
        print(f"harness: {exc}", file=sys.stderr)
        return 2

    try:
        if args.command == "acp":
            from agent_harness.acp.server import serve

            asyncio.run(serve(bundle, args.profile))
            return 0
        if args.command == "run":
            from agent_harness.headless import run_command

            return asyncio.run(run_command(bundle, args, _role_models(args.role_model)))
        if args.command == "trace":
            from agent_harness.headless import replay_command

            return asyncio.run(replay_command(bundle, args, _role_models(args.role_model)))
        if args.command == "eval":
            from agent_harness.eval.runner import eval_command

            return asyncio.run(eval_command(bundle, args, _role_models(args.role_model)))
    except PolicyError as exc:
        print(f"harness: permission policy: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
