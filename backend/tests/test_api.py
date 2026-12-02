"""FastAPI 接口级冒烟测试（TestClient）。"""
import os
import tempfile
from pathlib import Path

import pytest

# 必须在导入应用前指定工作区
_tmp = tempfile.mkdtemp()
os.environ["APP_WORKSPACE"] = str(Path(_tmp) / "workspace")
os.environ["APP_STATIC_DIR"] = str(Path(_tmp) / "no-static")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "demo", "password": "demo1234"})
        assert r.status_code == 200
        c.headers.update({"Authorization": f"Bearer {r.json()['token']}"})
        yield c


def test_login_required_without_token():
    with TestClient(app) as c:
        r = c.get("/api/jobs")
        assert r.status_code == 401
        r = c.post("/api/auth/login", json={"username": "demo", "password": "wrong"})
        assert r.status_code == 401


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_full_api_lifecycle(client):
    # 1) 样本归档与隔离目标
    r = client.post("/api/samples/archive?kind=standard")
    assert r.status_code == 200
    r = client.post("/api/archives/register-sample?kind=standard")
    assert r.status_code == 200
    archive = r.json()
    assert archive["file_count"] >= 7

    r = client.post("/api/samples/target", json={"target_id": "demo"})
    assert r.status_code == 200
    tree = r.json()["tree"]
    assert any(n["rel_path"] == "big/unchanged.bin" for n in tree)

    # 2) 坏格式被明确拒绝
    for kind in ("encrypted", "zip64", "bzip2", "multivolume"):
        r = client.post(f"/api/archives/register-bad?kind={kind}")
        assert r.status_code == 422
        assert r.json()["rejected"] is True

    # 3) 建作业、规划（重名改名）
    r = client.post("/api/jobs", json={"archive_id": archive["archive_id"],
                                       "target_id": "demo"})
    assert r.status_code == 200
    job_id = r.json()["id"]

    seen, decisions = {}, {}
    for e in archive["entries"]:
        if e["is_dir"]:
            continue
        c = seen.get(e["name"], 0)
        seen[e["name"]] = c + 1
        decisions[str(e["seq"])] = (
            {"action": "overwrite"} if c == 0
            else {"action": "rename", "rename_to": f"renamed/dup-{e['seq']}.txt"}
        )
    r = client.post(f"/api/jobs/{job_id}/plan",
                    json={"selected_seqs": [e["seq"] for e in archive["entries"]],
                          "decisions": decisions})
    assert r.status_code == 200
    assert r.json()["plan_json"]["valid"]

    # 4) 暂存并轮询
    r = client.post(f"/api/jobs/{job_id}/stage")
    assert r.status_code == 200
    phase = ""
    import time
    for _ in range(100):
        phase = client.get(f"/api/jobs/{job_id}").json()["phase"]
        if phase in ("staged", "failed", "cancelled"):
            break
        time.sleep(0.02)
    assert phase == "staged"

    # 5) 故障注入：首次正式替换后失败 -> 回滚
    client.post(f"/api/jobs/{job_id}/fail-inject", json={"after": 7})
    client.post(f"/api/jobs/{job_id}/commit")
    for _ in range(100):
        phase = client.get(f"/api/jobs/{job_id}").json()["phase"]
        if phase in ("rolled_back", "needs_manual_recovery", "committed", "failed"):
            break
        time.sleep(0.02)
    assert phase == "rolled_back"

    # 6) 重新暂存并成功提交，再按清单核验
    client.post(f"/api/jobs/{job_id}/stage")
    for _ in range(100):
        phase = client.get(f"/api/jobs/{job_id}").json()["phase"]
        if phase in ("staged", "failed"):
            break
        time.sleep(0.02)
    assert phase == "staged"
    client.post(f"/api/jobs/{job_id}/commit")
    for _ in range(100):
        phase = client.get(f"/api/jobs/{job_id}").json()["phase"]
        if phase in ("committed", "failed", "rolled_back"):
            break
        time.sleep(0.02)
    assert phase == "committed"

    r = client.get(f"/api/jobs/{job_id}/verify")
    assert r.status_code == 200
    assert r.json()["all_ok"]

    # 重复提交被拒绝，不产生第二份覆盖
    r = client.post(f"/api/jobs/{job_id}/commit")
    assert r.status_code == 409


def test_upload_rejects_unsupported_zip(client):
    client.post("/api/samples/bad-archive?kind=zip64")
    path = Path(os.environ["APP_WORKSPACE"]) / "samples" / "bad-zip64.zip"
    r = client.post(
        "/api/archives/upload",
        files={"file": ("bad.zip", path.read_bytes(), "application/zip")},
    )
    assert r.status_code == 422
    assert r.json()["error"] == "unsupported_zip"


def test_tgz_channel_api_lifecycle(client):
    # 1) 标准样包导入并建立范围索引
    r = client.post("/api/tgz/samples/standard")
    assert r.status_code == 200
    session = r.json()
    sid = session["session_id"]
    assert session["index"]["link_count"] == 5
    assert session["staged_bytes"] == 0
    by_path = {m["path"]: m for m in session["members"]}
    # 前端可区分的状态：已索引 / 链接未决
    assert "已索引" in by_path["alias/to-head.txt"]["states"]

    # 2) 预览：头尾往返与别名回到同一内容源
    head = by_path["head/first.txt"]["seq"]
    tail = by_path["tail/last.txt"]["seq"]
    alias = by_path["alias/to-head.txt"]["seq"]
    p1 = client.post(f"/api/tgz/{sid}/preview", json={"seq": head}).json()
    p2 = client.post(f"/api/tgz/{sid}/preview", json={"seq": tail}).json()
    p3 = client.post(f"/api/tgz/{sid}/preview", json={"seq": alias}).json()
    assert p1["decoded_bytes_this_preview"] > 0
    assert p2["decoded_bytes_this_preview"] > p1["decoded_bytes_this_preview"]
    assert p3["cache_hit"] is True and p3["source_seq"] == head
    assert p3["text"] == p1["text"]

    # 3) 导出：别名选中但目标未选，产物仍含目标内容
    r = client.post(f"/api/tgz/{sid}/export",
                    json={"selected_seqs": [alias, tail]})
    assert r.status_code == 200
    exp = r.json()
    assert exp["ok"] and exp["file_count"] == 2
    assert all(f["ok"] for f in exp["files"])

    # 4) 下载产物并复核内容
    r = client.get(f"/api/tgz/{sid}/exports/{exp['export_id']}/download")
    assert r.status_code == 200
    import io
    import zipfile
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.read("alias/to-head.txt") == p1["text"].encode()

    # 5) 登记进 ZIP 通道
    r = client.post(f"/api/tgz/{sid}/exports/{exp['export_id']}/register")
    assert r.status_code == 200
    assert r.json()["file_count"] == 2

    # 6) 取消会话：临时资源删除，受管原包保留
    r = client.delete(f"/api/tgz/{sid}")
    assert r.status_code == 200 and r.json()["archive_kept"] is True
    r = client.get(f"/api/tgz/{sid}")
    assert r.status_code == 409


def test_tgz_bad_samples_rejected(client):
    for kind in ("truncated", "bad-header", "bad-padding", "symlink", "pax"):
        r = client.post(f"/api/tgz/samples/{kind}")
        assert r.status_code == 422, kind
        assert r.json()["error"] == "unsupported_tgz"
        assert r.json()["rejected"] is True


def test_tgz_export_with_broken_link_is_422(client):
    r = client.post("/api/tgz/samples/bad-links")
    assert r.status_code == 200
    session = r.json()
    sid = session["session_id"]
    by_path = {m["path"]: m for m in session["members"]}
    # 链接未决状态可见
    assert "链接未决" in by_path["loop/x.txt"]["states"]
    assert "链接未决" in by_path["dangling.txt"]["states"]
    # 坏链接随选择一起导出 -> 422 且逐条列明
    r = client.post(f"/api/tgz/{sid}/export",
                    json={"selected_seqs": [by_path["loop/x.txt"]["seq"],
                                            by_path["ok/alias.txt"]["seq"]]})
    assert r.status_code == 422
    assert r.json()["error"] == "export_rejected"
    assert any("loop/x.txt" in p for p in r.json()["problems"])
    # 目录递归导出正常
    r = client.post(f"/api/tgz/{sid}/export",
                    json={"selected_seqs": [by_path["ok"]["seq"]]})
    assert r.status_code == 200
    assert {f["path"] for f in r.json()["files"]} == {"ok/real.txt", "ok/alias.txt"}
