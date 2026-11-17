"""Request-scoped live context telemetry. No shared conversation across customers.

The web viewer reads immutable snapshots while assessment threads continue running.
Only the latest 24 runs are retained in memory (30 minute TTL after completion).
"""
from __future__ import annotations

import copy
import shutil
import threading
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Any

CURRENT_RUN: ContextVar["ContextRun | None"] = ContextVar("live_context_run", default=None)
RUNTIME_DIR = Path(__file__).resolve().parents[1] / ".runtime-tmp" / "live_context"


class ContextRun:
    def __init__(self, run_id: str, endpoint: str, mode: str = "auto"):
        self.id = run_id
        self.mode = mode
        self.lock = threading.RLock()
        self.path = RUNTIME_DIR / run_id
        self.state: dict[str, Any] = {
            "id": run_id, "endpoint": endpoint, "mode": mode,
            "status": "running", "started_at": time.time(), "updated_at": time.time(),
            "revision": 0, "events": [], "batches": {}, "model_calls": 0,
            "context_model_calls": 0,
        }
        self.publish("started", "开始判定，正在校验输入")

    def publish(self, kind: str, message: str, *, batch: str | None = None, **data):
        with self.lock:
            self.state["revision"] += 1
            self.state["updated_at"] = time.time()
            event = {"revision": self.state["revision"], "time": time.time(),
                     "kind": kind, "message": message, "batch": batch, **data}
            self.state["events"].append(event)
            self.state["events"] = self.state["events"][-160:]

    def snapshot_batch(self, batch: str, **data):
        with self.lock:
            self.state["batches"].setdefault(batch, {"id": batch}).update(copy.deepcopy(data))

    def count_call(self, *, management: bool = False):
        with self.lock:
            self.state["model_calls"] += 1
            self.state["context_model_calls"] += int(management)

    def finish(self, status: str):
        with self.lock:
            self.state["status"] = status
            self.publish("finished", "判定完成" if status == "completed" else "判定失败，请查看错误信息")

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.state)


class ContextRegistry:
    def __init__(self, max_runs: int = 24, ttl: int = 1800):
        self.lock = threading.RLock()
        self.runs: dict[str, ContextRun] = {}
        self.max_runs = max_runs
        self.ttl = ttl

    def _prune(self):
        now = time.time()
        for key, run in list(self.runs.items()):
            if run.state["status"] != "running" and now - run.state["updated_at"] > self.ttl:
                del self.runs[key]
                shutil.rmtree(run.path, ignore_errors=True)

    def start(self, run_id: str | None, endpoint: str, mode: str = "auto"):
        # IDs also become directory names. Accept only canonical UUIDs.
        key = str(uuid.UUID(run_id)) if run_id else str(uuid.uuid4())
        with self.lock:
            self._prune()
            if key in self.runs:
                raise ValueError("上下文运行ID已存在，请重新发起判定")
            if len(self.runs) >= self.max_runs:
                finished = next((k for k, r in self.runs.items() if r.state["status"] != "running"), None)
                if finished is None:
                    raise ValueError("正在运行的上下文过多，请稍后重试")
                old = self.runs.pop(finished)
                shutil.rmtree(old.path, ignore_errors=True)
            run = ContextRun(key, endpoint, mode)
            self.runs[key] = run
            return run

    def get(self, key: str):
        with self.lock:
            self._prune()
            return self.runs.get(key)


registry = ContextRegistry()


def emit(kind: str, message: str, **data):
    run = CURRENT_RUN.get()
    if run:
        run.publish(kind, message, **data)
