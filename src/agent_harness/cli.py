"""Command line entry point: `harness acp | run | eval | mcp | plugin | scope | trace`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import threading
from types import FrameType

from dotenv import load_dotenv

from agent_harness.bundle import BundleError, load_bundle
from agent_harness.permissions import PolicyError


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bundle", help="bundle directory (default: the repository's harness/)")
    parser.add_argument(
        "--profile", help="model set from models.yaml: NAME for `models_NAME` (default: `models`)"
    )


def _container_options(parser: argparse.ArgumentParser) -> None:
    from agent_harness.permissions.scope import CONTAINER_RUNTIMES

    parser.add_argument("--container", action="store_true", help="use the configured container")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--container-image", metavar="IMAGE", help="run in a container from IMAGE")
    source.add_argument("--compose-file", metavar="PATH", help="use the workspace's Compose stack")
    source.add_argument("--devcontainer", metavar="PATH", help="use the workspace's devcontainer")
    parser.add_argument("--container-runtime", choices=CONTAINER_RUNTIMES, help="container runtime")
    parser.add_argument("--container-service", metavar="NAME", help="Compose application service")


def _container_override(args: argparse.Namespace) -> dict[str, str] | None:
    options = {
        "image": args.container_image,
        "compose_file": args.compose_file,
        "devcontainer": args.devcontainer,
        "runtime": args.container_runtime,
        "service": args.container_service,
    }
    configured = {key: value for key, value in options.items() if value is not None}
    return configured if args.container or configured else None


def _end(signum: int, frame: FrameType | None) -> None:
    """Remove the containers, then end by the signal as if nobody had caught it."""
    signal.signal(signum, signal.SIG_DFL)
    # Without the module there is no container, and importing it would take a while.
    container = sys.modules.get("agent_harness.runtime.container")
    try:
        if container is not None:
            container.abandon_all()
    finally:
        os.kill(os.getpid(), signum)


def _handle_signals() -> None:
    # Python ends at these without `atexit` and `finally`, and containers would stay behind.
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(signum) is signal.SIG_DFL:  # `nohup` ignores SIGHUP
                signal.signal(signum, _end)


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
    _container_options(acp)
    acp.add_argument(
        "--scope", help="permission scope YAML file (default: ~/.config/agent-harness/scope.yaml)"
    )
    acp.add_argument(
        "--inspect-permissions",
        action="store_true",
        help="print the effective service scope and CLI plugins for the current directory as JSON",
    )

    run = commands.add_parser("run", help="run one task without a client and print the result")
    _common(run)
    _container_options(run)
    run.add_argument("task", help="the task text, or @FILE to read it from a file")
    run.add_argument("--cwd", default=".", help="workspace directory (default: current)")
    run.add_argument(
        "--scope", help="permission scope YAML file (applied on top of defaults for this run)"
    )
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
        "--copy-workspace",
        action="store_true",
        help="use a disposable workspace copy for this container run",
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
    evaluate.add_argument(
        "--container-image", metavar="IMAGE", help="run each task in a disposable container"
    )
    evaluate.add_argument(
        "--container-runtime", choices=["auto", "docker", "podman"], help="container runtime"
    )
    evaluate.add_argument("--role-model", action="append", metavar="ROLE=MODEL")
    evaluate.add_argument("--resume", metavar="RUN_DIR", help="continue an interrupted run")
    evaluate.add_argument("--experiments", default="experiments", help="experiment store root")

    mcp = commands.add_parser("mcp", help="manage the MCP servers whose tools the agents get")
    mcp_commands = mcp.add_subparsers(dest="mcp_command", required=True)
    add = mcp_commands.add_parser(
        "add",
        help="add or replace a server",
        usage="harness mcp add NAME [--env KEY=VALUE] -- COMMAND [ARG ...]\n"
        "       harness mcp add NAME --url URL [--header KEY=VALUE] [--bearer-token-env-var VAR]\n"
        "                       [--oauth-scope SCOPES] [--oauth-callback-port PORT]\n"
        "                       [--oauth-client-id ID --oauth-issuer URL "
        "[--oauth-client-secret SECRET]]",
        epilog="Values may contain ${VARIABLE}, which is filled in when the server is started.",
    )
    add.add_argument("name")
    add.add_argument("--env", action="append", metavar="KEY=VALUE", help="for a command")
    add.add_argument("--url", help="address of a streamable HTTP server")
    add.add_argument("--header", action="append", metavar="KEY=VALUE", help="for a URL")
    add.add_argument("--bearer-token-env-var", metavar="VAR", help="variable with the token")
    add.add_argument("--oauth-scope", metavar="SCOPES", help="rights to ask for, by spaces")
    add.add_argument("--oauth-callback-port", metavar="PORT", help="fixed port for the sign-in")
    add.add_argument("--oauth-client-id", metavar="ID", help="a client you registered by hand")
    add.add_argument(
        "--oauth-issuer", metavar="URL", help="the authorization server of that client"
    )
    add.add_argument("--oauth-client-secret", metavar="SECRET", help="best as '${VARIABLE}'")
    login = mcp_commands.add_parser("login", help="sign in to a remote server in the browser")
    login.add_argument("name")
    login.add_argument("--scope", metavar="SCOPES", help="rights to ask for in addition")
    logout = mcp_commands.add_parser("logout", help="sign out of a remote server")
    logout.add_argument("name")
    remove = mcp_commands.add_parser("remove", help="remove a server")
    remove.add_argument("name")
    listing = mcp_commands.add_parser("list", help="connect to the servers and list their tools")
    listing.add_argument("--cwd", default=".", help="directory the servers are started in")

    plugin = commands.add_parser(
        "plugin", help="what the harness knows about programs such as gh, and what it lets run"
    )
    plugin_commands = plugin.add_subparsers(dest="plugin_command", required=True)
    plugin_commands.add_parser("list", help="list the plugins")
    show = plugin_commands.add_parser("show", help="show what runs without a question")
    show.add_argument("name", help="name of a plugin, or its directory")
    check = plugin_commands.add_parser(
        "check", help="try the examples, and hostile variants made from them"
    )
    check.add_argument("name", nargs="*", help="names or directories (default: all)")
    build = plugin_commands.add_parser(
        "build", help="run plugin.py once in the sandbox, check the result and store it"
    )
    build.add_argument("name", help="name of a plugin, or its directory")
    build.add_argument(
        "--no-sandbox",
        action="store_true",
        help="run plugin.py directly: only for a plugin that you wrote or have read",
    )

    scope = commands.add_parser(
        "scope", help="inspect and test the effective permission scope (`scope.yaml`)"
    )
    scope_commands = scope.add_subparsers(dest="scope_command", required=True)
    scope_show = scope_commands.add_parser("show", help="print the effective merged scope")
    scope_show.add_argument("--cwd", default=".", help="workspace directory (default: current)")
    scope_show.add_argument("--scope", help="explicit scope YAML file")
    scope_show.add_argument("--json", action="store_true", help="output as JSON")
    scope_check = scope_commands.add_parser(
        "check", help="evaluate one shell command against the effective scope"
    )
    scope_check.add_argument("shell_command", help="shell command line to evaluate")
    scope_check.add_argument("--cwd", default=".", help="workspace directory (default: current)")
    scope_check.add_argument("--scope", help="explicit scope YAML file")
    scope_check.add_argument(
        "--mode",
        default="accept_edits",
        choices=["ask", "accept_edits", "auto", "strict", "liberal"],
        help="policy mode to evaluate under (default: accept_edits)",
    )
    scope_check.add_argument("--json", action="store_true", help="output as JSON")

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
    permissions.add_argument(
        "--effects",
        action="store_true",
        help="also ask effect_interpreter about each script and list where it differs",
    )
    scrub = trace_commands.add_parser(
        "scrub", help="replace credentials in traces, handoffs and logs from before the filter"
    )
    scrub.add_argument("--apply", action="store_true", help="change the files (default: only list)")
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
    argv = sys.argv[1:] if argv is None else argv
    program: list[str] = []
    if argv[:2] == ["mcp", "add"] and "--" in argv:
        # The rest is the server's command line, options included.
        split = argv.index("--")
        argv, program = argv[:split], argv[split + 1 :]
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

            return permissions_command(
                args.sessions, limit=args.limit, reads=args.reads, effects=args.effects
            )

        if args.trace_command == "scrub":
            from agent_harness.trace.scrub import scrub_command

            return scrub_command(apply=args.apply)

    if args.command == "plugin":
        from agent_harness.plugins.command import plugin_command

        # Before the keys of the harness are loaded: `build` runs a program.
        try:
            return plugin_command(args)
        except PolicyError as exc:
            print(f"harness: permission policy: {exc}", file=sys.stderr)
            return 2

    if args.command == "scope":
        from agent_harness.permissions.scope_command import scope_command

        try:
            return scope_command(args)
        except PolicyError as exc:
            print(f"harness: permission policy: {exc}", file=sys.stderr)
            return 2

    from agent_harness.models import env_file

    # Variables already in the environment win over the file.
    load_dotenv(env_file())

    if args.command == "acp" and args.inspect_permissions:
        from pathlib import Path

        from agent_harness.permissions.scope_command import inspect_permissions

        try:
            scope_file = Path(args.scope).expanduser() if args.scope else None
            return inspect_permissions(scope_file, _container_override(args))
        except PolicyError as exc:
            print(f"harness: permission policy: {exc}", file=sys.stderr)
            return 2

    if args.command == "mcp":
        from agent_harness.capabilities.command import mcp_command

        try:
            return asyncio.run(mcp_command(args, program))
        except KeyboardInterrupt:
            return 130

    try:
        bundle = load_bundle(args.bundle)
        bundle.profile(args.profile)
    except BundleError as exc:
        print(f"harness: {exc}", file=sys.stderr)
        return 2

    _handle_signals()
    try:
        if args.command == "acp":
            from pathlib import Path

            from agent_harness.acp.server import serve

            scope_file = Path(args.scope).expanduser() if args.scope else None
            container = _container_override(args)
            if container is None:
                asyncio.run(serve(bundle, args.profile, scope_file=scope_file))
            else:
                asyncio.run(
                    serve(bundle, args.profile, scope_file=scope_file, container_override=container)
                )
            return 0
        if args.command == "run":
            from agent_harness.headless import run_command

            args.container_override = _container_override(args)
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
