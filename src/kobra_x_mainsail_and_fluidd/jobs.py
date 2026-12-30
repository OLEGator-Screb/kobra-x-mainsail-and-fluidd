"""Small persistent print-history store (Moonraker /server/history/list shape)."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any


class JobStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.jobs: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("jobs"), list):
                self.jobs = raw["jobs"]
        except Exception:  # noqa: BLE001
            self.jobs = []
        # Any job left in_progress while the bridge was down is closed as error.
        changed = False
        now = time.time()
        for job in self.jobs:
            if job.get("status") == "in_progress":
                job["status"] = "error"
                job["ended_at"] = now
                changed = True
        if changed:
            self._save()

    def _save(self) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".jobs-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"jobs": self.jobs}, f, indent=1)
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    def active_job(self) -> dict[str, Any] | None:
        for job in reversed(self.jobs):
            if job.get("status") == "in_progress":
                return job
        return None

    def begin(self, filename: str, estimated_time: float | None = None) -> str:
        active = self.active_job()
        if active:
            return str(active["job_id"])
        next_id = 1 + max((int(j.get("job_id", 0)) for j in self.jobs), default=0)
        job = {
            "job_id": next_id,
            "filename": filename,
            "status": "in_progress",
            "started_at": time.time(),
            "ended_at": None,
            "duration_sec": 0.0,
            "filament_used": 0.0,
            "estimated_time": estimated_time,
            "paused_sec": 0.0,
        }
        self.jobs.append(job)
        self._save()
        return str(next_id)

    def update_active(self, *, duration_sec: float | None = None, filament_used: float | None = None) -> None:
        job = self.active_job()
        if not job:
            return
        changed = False
        if duration_sec is not None and duration_sec > job.get("duration_sec", 0):
            job["duration_sec"] = float(duration_sec)
            changed = True
        if filament_used is not None and filament_used > job.get("filament_used", 0):
            job["filament_used"] = float(filament_used)
            changed = True
        if changed:
            job["paused_sec"] = 0.0
            self._save()

    def finish_active(self, status: str, duration_sec: float | None = None, filament_used: float | None = None) -> None:
        job = self.active_job()
        if not job:
            return
        job["status"] = status
        job["ended_at"] = time.time()
        if duration_sec is not None:
            job["duration_sec"] = float(duration_sec)
        if filament_used is not None:
            job["filament_used"] = float(filament_used)
        self._save()

    def list(self, limit: int = 50) -> dict[str, Any]:
        jobs = list(reversed(self.jobs[-limit:])) if limit else list(reversed(self.jobs))
        out: list[dict[str, Any]] = []
        for j in jobs:
            status = j.get("status", "error")
            out.append(
                {
                    "job_id": str(j.get("job_id")),
                    "exists": True,
                    "filename": j.get("filename", ""),
                    "status": "in_progress" if status == "in_progress" else status,
                    "completion": 100.0 if status == "completed" else 0.0,
                    "print_duration": float(j.get("duration_sec") or 0),
                    "total_duration": float(j.get("duration_sec") or 0),
                    "filament_used": float(j.get("filament_used") or 0),
                    "start_time": j.get("started_at"),
                    "end_time": j.get("ended_at"),
                    "metadata": {"estimated_time": j.get("estimated_time")},
                }
            )
        return {"count": len(self.jobs), "jobs": out}

    def totals(self) -> dict[str, Any]:
        finished = [j for j in self.jobs if j.get("status") == "completed"]
        total_time = sum(float(j.get("duration_sec") or 0) for j in finished)
        return {
            "total_jobs": len(self.jobs),
            "total_time": total_time,
            "total_print_time": total_time,
            "total_filament_used": sum(float(j.get("filament_used") or 0) for j in finished),
            "longest_job": max((float(j.get("duration_sec") or 0) for j in finished), default=0.0),
            "longest_print": max((float(j.get("duration_sec") or 0) for j in finished), default=0.0),
        }
