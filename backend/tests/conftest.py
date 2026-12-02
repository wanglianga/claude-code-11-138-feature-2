import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.manager import JobManager  # noqa: E402
from app.samples import build_bad_zip, build_sample_zip, build_target_sample  # noqa: E402


@pytest.fixture()
def ws(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


@pytest.fixture()
def manager(ws: Path) -> JobManager:
    mgr = JobManager(ws)
    yield mgr
    mgr.db.close()


@pytest.fixture()
def standard_archive(ws: Path, manager: JobManager) -> dict:
    path = ws / "samples" / "sample-standard.zip"
    build_sample_zip(path, "standard")
    return manager.save_archive(path.name, path.read_bytes())


@pytest.fixture()
def populated_target(ws: Path) -> Path:
    root = ws / "targets" / "demo-target"
    build_target_sample(root)
    return root


def wait_phase(mgr: JobManager, job_id: str, expected: set[str], timeout: float = 10.0) -> dict:
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = mgr.get_job(job_id)
        if job["phase"] in expected:
            return job
        time.sleep(0.02)
    raise AssertionError(f"作业未进入 {expected}，当前 {mgr.get_job(job_id)['phase']}")
