"""Command line entry point: `harness acp`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from dotenv import load_dotenv

from agent_harness.bundle import BundleError, load_bundle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harness", description="Research coding agent harness")
    commands = parser.add_subparsers(dest="command", required=True)
    acp = commands.add_parser("acp", help="serve the agent to an ACP client over stdio")
    acp.add_argument("--bundle", help="bundle directory (default: the repository's harness/)")
    acp.add_argument("--profile", help="model profile from models.yaml (default: its default)")
    args = parser.parse_args(argv)

    # stdout carries the protocol, so diagnostics go to stderr only.
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

    from agent_harness.acp_server import env_file, serve

    # Variables already in the environment win over the file.
    load_dotenv(env_file())

    try:
        bundle = load_bundle(args.bundle)
        bundle.profile(args.profile)
    except BundleError as exc:
        print(f"harness: {exc}", file=sys.stderr)
        return 2

    try:
        asyncio.run(serve(bundle, args.profile))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
