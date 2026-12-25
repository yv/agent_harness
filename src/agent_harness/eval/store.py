"""The experiment store: results laid out as plain files, readable with grep.

experiments/<bundle_hash>/
  bundle/                       copy of the bundle that produced the results
  <suite>-<split>-<stamp>-<profile>/
    run.json                    how the run was configured
    scores.json                 aggregate and per-task scores
    summary.md                  digest with failures grouped by cause
    tasks/<task_id>[.rN]/       result.json, events.jsonl, meta.json
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_harness.bundle import Bundle


def experiment_dir(root: Path, bundle: Bundle) -> Path:
    directory = root / bundle.hash
    if not (directory / "bundle").is_dir():
        directory.mkdir(parents=True, exist_ok=True)
        shutil.copytree(bundle.path, directory / "bundle")
    return directory


def new_run_dir(root: Path, bundle: Bundle, suite: str, split: str, profile: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    directory = experiment_dir(root, bundle) / f"{suite}-{split}-{stamp}-{profile}"
    (directory / "tasks").mkdir(parents=True)
    return directory


def task_dir(run_dir: Path, task_id: str, repeat: int) -> Path:
    name = task_id if repeat == 0 else f"{task_id}.r{repeat}"
    return run_dir / "tasks" / name


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def read_results(run_dir: Path) -> list[dict[str, Any]]:
    return [read_json(file) for file in sorted((run_dir / "tasks").glob("*/result.json"))]
