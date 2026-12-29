"""Run a benchmark suite over a split and write the results to the experiment store."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any, Protocol

from agent_harness.acp.server import base_meta
from agent_harness.bundle import Bundle
from agent_harness.eval import store
from agent_harness.eval.suites.loc import HEADLINE, LocSuite
from agent_harness.eval.workspace import container_workspace, task_resource
from agent_harness.models import ModelSet
from agent_harness.permissions.scope import Scope, ScopeError, load_scope
from agent_harness.runtime import HarnessContext
from agent_harness.trace import TraceRecorder


class Suite(Protocol):
    name: str

    def task_ids(self, split: str) -> list[str]: ...

    async def run_task(
        self,
        task_id: str,
        repeat: int,
        make_ctx: Callable[[Path], AbstractAsyncContextManager[HarnessContext]],
        directory: Path,
    ) -> dict[str, Any]: ...

    def aggregate(self, results: list[dict[str, Any]]) -> dict[str, Any]: ...

    def summary(self, results: list[dict[str, Any]], scores: dict[str, Any]) -> str: ...


SUITES: dict[str, type] = {"loc": LocSuite}


async def run_suite(
    suite: Suite,
    bundle: Bundle,
    models: ModelSet,
    run_dir: Path,
    task_ids: list[str],
    *,
    repeats: int = 1,
    parallel: int = 4,
    container_scope: Scope | None = None,
    log=lambda line: print(line, file=sys.stderr, flush=True),
) -> dict[str, Any]:
    """Run every task not already finished in `run_dir`, then write scores and summary."""
    recorder = TraceRecorder(
        root=run_dir / "tasks",
        prices=bundle.prices,
        base_meta={**base_meta(bundle), "run": run_dir.name},
    )

    @asynccontextmanager
    async def make_ctx(cwd: Path) -> AsyncIterator[HarnessContext]:
        if container_scope is None:
            yield HarnessContext(bundle=bundle, models=models, cwd=cwd, recorder=recorder)
        else:
            async with task_resource(container_workspace(cwd, container_scope)) as (copy, sandbox):
                yield HarnessContext(
                    bundle=bundle,
                    models=models,
                    cwd=copy,
                    recorder=recorder,
                    scope=container_scope,
                    sandbox=sandbox,
                )

    jobs = [(task_id, repeat) for repeat in range(repeats) for task_id in task_ids]
    pending = [job for job in jobs if not (store.task_dir(run_dir, *job) / "result.json").is_file()]
    if len(pending) < len(jobs):
        log(f"resuming: {len(jobs) - len(pending)} of {len(jobs)} already done")
    semaphore = asyncio.Semaphore(max(1, parallel))
    done = len(jobs) - len(pending)
    started = time.monotonic()

    async def one(task_id: str, repeat: int) -> None:
        nonlocal done
        directory = store.task_dir(run_dir, task_id, repeat)
        async with semaphore:
            result = await suite.run_task(task_id, repeat, make_ctx, directory)
        store.write_json(directory / "result.json", result)
        done += 1
        metrics = result.get("metrics") or {}
        shown = " ".join(
            f"{name.replace('_recall', '')}={metrics[name]:.2f}"
            for name in ("file_recall@5", "func_recall")
            if metrics.get(name) is not None
        )
        cost = result.get("usage", {}).get("cost_usd", 0.0)
        log(
            f"[{done}/{len(jobs)}] {task_id}{f'.r{repeat}' if repeat else ''}  "
            f"{result['category']:14} {shown}  ${cost:.4f}"
        )

    try:
        async with asyncio.TaskGroup() as tasks:
            for job in pending:
                tasks.create_task(one(*job))
    finally:
        recorder.close()

    results = store.read_results(run_dir)
    scores = suite.aggregate(results)
    scores["wall_seconds"] = round(time.monotonic() - started, 1)
    store.write_json(run_dir / "scores.json", {**scores, "tasks": results})
    (run_dir / "summary.md").write_text(suite.summary(results, scores), encoding="utf-8")
    return scores


async def eval_command(bundle: Bundle, args: Any, role_models: dict[str, str]) -> int:
    suite: Suite = SUITES[args.suite]()
    root = Path(args.experiments).expanduser().resolve()
    container_options = {
        key: value
        for key in ("image", "runtime")
        if (value := getattr(args, f"container_{key}", None)) is not None
    }

    if args.resume:
        run_dir = Path(args.resume).expanduser().resolve()
        config = store.read_json(run_dir / "run.json")
        if config["bundle_hash"] != bundle.hash:
            print(
                f"harness: {run_dir.name} was started with bundle {config['bundle_hash']}, "
                f"but the current bundle is {bundle.hash}. Pass the original with --bundle "
                f"{run_dir.parent / 'bundle'}",
                file=sys.stderr,
            )
            return 2
        task_ids, repeats = config["task_ids"], config["repeats"]
        profile = bundle.profile(config["profile"])
        role_models = config["role_models"]
        recorded_options = config.get("container", {})
        comparison = {"runtime": "auto", **recorded_options} if recorded_options else {}
        if any(comparison.get(key) != value for key, value in container_options.items()):
            print("harness: container options must match the resumed run", file=sys.stderr)
            return 2
        container_options = recorded_options
    else:
        if args.tasks:
            task_ids = [t.strip() for t in args.tasks.split(",") if t.strip()]
        else:
            task_ids = suite.task_ids(args.split)[: args.limit]
        repeats = args.repeats
        profile = bundle.profile(args.profile)

    if container_options and "image" not in container_options:
        print("harness: --container-runtime requires --container-image", file=sys.stderr)
        return 2
    container_scope = None
    if container_options:
        try:
            container_scope = load_scope(
                Path.cwd(), include_workspace_file=False, container_override=container_options
            )
        except ScopeError as exc:
            print(f"harness: permission scope: {exc}", file=sys.stderr)
            return 2

    models = ModelSet(bundle, profile, role_models=role_models)
    missing = models.missing_api_keys()
    if missing:
        print(f"harness: {' and '.join(missing)} not set", file=sys.stderr)
        return 2

    if not args.resume:
        run_dir = store.new_run_dir(root, bundle, suite.name, args.split, profile.name)
        store.write_json(
            run_dir / "run.json",
            {
                **base_meta(bundle),
                "suite": suite.name,
                "split": args.split if not args.tasks else "custom",
                "profile": profile.name,
                "role_models": role_models,
                "models": models.describe(),
                "task_ids": task_ids,
                "repeats": repeats,
                **({"container": container_options} if container_options else {}),
            },
        )
    print(f"{len(task_ids)} task(s) x {repeats} -> {run_dir}", file=sys.stderr)

    scores = await run_suite(
        suite,
        bundle,
        models,
        run_dir,
        task_ids,
        repeats=repeats,
        parallel=args.parallel,
        container_scope=container_scope,
    )
    overall = scores["overall"]
    print(f"\n{suite.name} {profile.name}: {overall['tasks']} scored task(s)")
    for metric in HEADLINE:
        value = overall[metric]
        print(f"  {metric:14} {'-' if value is None else f'{value:.3f}'}")
    print(
        f"  cost           ${overall['total_cost_usd']:.4f} (${(overall['mean_cost_usd'] or 0):.4f}/task)"
    )
    print(f"  outcomes       {overall['categories']}")
    print(f"\n{run_dir / 'summary.md'}")
    if (
        container_scope is not None
        and not overall["tasks"]
        and overall["categories"].get("infrastructure")
    ):
        return 2
    return 0
