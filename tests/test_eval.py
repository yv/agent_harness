"""Localization scoring and the eval runner, with a scripted model and the fixture repo."""

import asyncio
import json
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import replace

from fakes import FIXTURE_REPO, ScriptedModel, call

from agent_harness.bundle import load_bundle
from agent_harness.eval import store, swebench
from agent_harness.eval.runner import run_suite
from agent_harness.eval.suites.loc import LocSuite, categorize, issue_task, score
from agent_harness.eval.workspace import copy_workspace, task_resource
from agent_harness.models import ModelSet

PATCH = """\
diff --git a/pkg/pricing.py b/pkg/pricing.py
--- a/pkg/pricing.py
+++ b/pkg/pricing.py
@@ -5,4 +5,4 @@ def apply_discount(amount, code):
     if code is None:
         return amount
     rate = DISCOUNTS.get(code, 0)
-    return amount * (1 + rate)  # seeded bug: should subtract
+    return amount * (1 - rate)
diff --git a/pkg/cart.py b/pkg/cart.py
--- a/pkg/cart.py
+++ b/pkg/cart.py
@@ -19,4 +19,5 @@ async def checkout(cart, code=None):
     amount = cart.total(code)
+    amount = round(amount, 2)
     if amount < 0:
         raise ValueError("negative total")
     return amount
diff --git a/pkg/new_module.py b/pkg/new_module.py
--- /dev/null
+++ b/pkg/new_module.py
@@ -0,0 +1,2 @@
+def helper():
+    pass
"""
INSTANCE = swebench.Instance(
    instance_id="fixture__cart-1",
    repo="fixture/cart",
    base_commit="0" * 40,
    problem_statement="SAVE10 increases the total.\n\nTraceback (most recent call last):\n"
    '  File "pkg/cart.py", line 19, in checkout\n    amount = cart.total(code)\nValueError: x\n',
    patch=PATCH,
)


def loc(path, start, end):
    return {"path": path, "start_line": start, "end_line": end}


def test_changed_lines_use_base_numbering_and_skip_new_files():
    assert swebench.changed_lines(PATCH) == {"pkg/pricing.py": [8], "pkg/cart.py": [19]}


def test_gold_locations_map_lines_to_enclosing_functions():
    gold = swebench.gold_locations(PATCH, FIXTURE_REPO)
    assert gold.files == ("pkg/cart.py", "pkg/pricing.py")
    assert [(f, q) for f, q, _, _ in gold.functions] == [
        ("pkg/cart.py", "checkout"),
        ("pkg/pricing.py", "apply_discount"),
    ]


def test_score_measures_files_functions_and_lines():
    gold = swebench.gold_locations(PATCH, FIXTURE_REPO)
    perfect = score(gold, [loc("pkg/pricing.py", 4, 8), loc("pkg/cart.py", 18, 22)])
    assert perfect["file_recall@1"] == 0.5 and perfect["file_recall@3"] == 1.0
    assert perfect["file_all"] == perfect["func_recall"] == perfect["line_recall"] == 1.0
    assert perfect["cited_lines"] == 10

    # Right file, but a span that misses the changed function.
    near = score(gold, [loc("pkg/pricing.py", 1, 1), loc("app.ts", 1, 5)])
    assert near["file_recall@5"] == 0.5 and near["file_all"] == 0.0
    assert near["func_recall"] == 0.0 and near["line_recall"] == 0.0

    empty = swebench.gold_locations(PATCH.split("diff --git a/pkg/new_module.py")[1], FIXTURE_REPO)
    assert score(empty, [])["file_all"] is None


def test_issue_task_extracts_the_traceback():
    task = issue_task(INSTANCE)
    assert task.kind == "edit_localization"
    assert task.stacktrace.startswith("Traceback (most recent call last):")
    assert "--- ISSUE ---" in task.question


def test_eval_copy_preserves_internal_links_and_excludes_host_files(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("secret")
    (checkout / ".env").write_text("TOKEN=secret")
    (checkout / ".git").mkdir()
    (checkout / ".git" / "config").write_text("[core]")
    (checkout / "code.py").write_text("pass")
    (checkout / "linked-code").symlink_to("code.py")
    (checkout / "absolute").symlink_to(outside)
    (checkout / "relative").symlink_to("../outside")
    (checkout / "link-to-env").symlink_to(".env")
    (checkout / "link-to-config").symlink_to(".git/config")
    (checkout / "loop").symlink_to("loop")

    copied = tmp_path / "copied"
    copy_workspace(checkout, copied)

    assert {path.name for path in copied.iterdir()} == {"code.py", "linked-code"}
    assert (copied / "linked-code").readlink().as_posix() == "code.py"
    (copied / "code.py").write_text("changed")
    assert (checkout / "code.py").read_text() == "pass"


async def test_resource_cancelled_during_setup_waits_for_release():
    opening = threading.Event()
    ready = threading.Event()
    closed = threading.Event()

    @contextmanager
    def resource():
        opening.set()
        assert ready.wait(2)
        try:
            yield
        finally:
            closed.set()

    async def use_resource():
        async with task_resource(resource()):
            raise AssertionError("cancelled task entered its resource")

    using = asyncio.create_task(use_resource())
    assert await asyncio.to_thread(opening.wait, 2)
    using.cancel()
    await asyncio.sleep(0)
    ready.set()
    await asyncio.gather(using, return_exceptions=True)
    assert using.cancelled()
    assert closed.is_set()


def test_repeated_checkouts_are_leased_independently(tmp_path, monkeypatch):
    monkeypatch.setattr(swebench, "cache_dir", lambda: tmp_path)
    mirror = tmp_path / "repos" / "fixture__cart"
    mirror.mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(["git", "-C", str(mirror), *args], text=True)

    git("init", "-q")
    (mirror / "code.py").write_text("pass")
    git("add", "code.py")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "base",
    )
    instance = replace(INSTANCE, base_commit=git("rev-parse", "HEAD").strip())

    first = swebench.checkout(instance)
    second = swebench.checkout(instance)
    assert first != second
    swebench.release(instance, first)
    assert not first.exists() and (second / "code.py").read_text() == "pass"
    swebench.release(instance, second)
    assert not second.exists()


async def test_run_suite_writes_scores_summary_and_traces(tmp_path):
    bundle = load_bundle()
    explorer = ScriptedModel(
        replies=[
            call("read_span", path="pkg/pricing.py", start=1, end=8),
            call(
                "submit_report",
                answer="apply_discount adds the rate.",
                locations=[
                    {**loc("pkg/pricing.py", 4, 8), "role": "edit_site", "why": "wrong sign"}
                ],
            ),
        ]
    )
    released = []
    suite = LocSuite(
        instances={INSTANCE.instance_id: INSTANCE},
        checkout=lambda instance: FIXTURE_REPO,
        release=released.append,
    )
    run_dir = store.new_run_dir(tmp_path, bundle, "loc", "dev", "default")
    models = ModelSet(bundle, bundle.profile(None), instances={"explorer": explorer})
    lines = []

    scores = await run_suite(
        suite, bundle, models, run_dir, [INSTANCE.instance_id], log=lines.append
    )

    assert released == [INSTANCE]
    overall = scores["overall"]
    assert overall["tasks"] == 1
    assert overall["file_recall@5"] == 0.5 and overall["func_recall"] == 0.5
    assert overall["categories"] == {"missed_file": 1}
    assert "missed_file" in lines[-1]

    task_dir = run_dir / "tasks" / INSTANCE.instance_id
    result = json.loads((task_dir / "result.json").read_text())
    assert result["gold"]["functions"] == [
        "pkg/cart.py::checkout",
        "pkg/pricing.py::apply_discount",
    ]
    assert result["predicted"] == ["pkg/pricing.py:4-8 (apply_discount)"]
    # A stack trace in the issue selects the failure strategy.
    assert result["strategies"] == ["from_failure"]
    assert (task_dir / "events.jsonl").is_file() and (task_dir / "meta.json").is_file()
    assert len(list(task_dir.glob("h_*.json"))) == 1
    assert (run_dir.parent / "bundle" / "harness.yaml").is_file()
    summary = (run_dir / "summary.md").read_text()
    assert "## missed_file" in summary and "pkg/cart.py::checkout" in summary

    # Running again does no work: the finished task is skipped.
    again = await run_suite(
        suite, bundle, models, run_dir, [INSTANCE.instance_id], log=lines.append
    )
    assert again["overall"]["tasks"] == 1 and "resuming: 1 of 1" in lines[-1]


async def test_checkout_failure_is_recorded_not_raised(tmp_path):
    bundle = load_bundle()

    def broken(instance):
        raise RuntimeError("clone failed")

    suite = LocSuite(instances={INSTANCE.instance_id: INSTANCE}, checkout=broken)
    run_dir = store.new_run_dir(tmp_path, bundle, "loc", "dev", "default")
    models = ModelSet(
        bundle, bundle.profile(None), instances={"explorer": ScriptedModel(replies=[])}
    )
    scores = await run_suite(
        suite, bundle, models, run_dir, [INSTANCE.instance_id], log=lambda line: None
    )
    assert scores["overall"]["tasks"] == 0
    assert scores["overall"]["categories"] == {"infrastructure": 1}
    assert categorize(None, {}) == "infrastructure"
