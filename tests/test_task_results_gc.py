from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import core.task_runner as task_runner_module


def test_cleanup_orphan_task_results_keeps_referenced_and_recent_files(tmp_path, monkeypatch):
    results_dir = tmp_path / "batch_results"
    database = tmp_path / "tc_studio.sqlite3"
    results_dir.mkdir()
    task_runner_module.SqliteTaskStore(str(database)).create_batch_task(
        {
            "task_id": "kept",
            "api_id": "test_api",
            "status": "COMPLETED",
            "total": 1,
        }
    )
    monkeypatch.setattr(task_runner_module, "IDEMPOTENCY_DB_PATH", str(database))
    monkeypatch.setattr(task_runner_module, "RESULTS_DIR", str(results_dir))

    kept = results_dir / "task_kept.jsonl"
    orphan = results_dir / "task_orphan.jsonl"
    recent = results_dir / "task_recent.jsonl"
    for path in (kept, orphan, recent):
        path.write_text("{}\n", encoding="utf-8")
    old = time.time() - 31 * 24 * 60 * 60
    os.utime(kept, (old, old))
    os.utime(orphan, (old, old))

    assert task_runner_module.cleanup_orphan_task_results() == 1
    assert kept.exists()
    assert not orphan.exists()
    assert recent.exists()
