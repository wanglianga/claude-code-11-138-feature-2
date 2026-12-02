"""路径安全与映射规划测试。"""
import pytest

from app.paths import portable_key, validate_rel_path, UnsafePathError
from app.planner import build_plan, expand_selection
from app.samples import build_sample_zip
from app.zipreader import read_archive


@pytest.mark.parametrize("bad", [
    "", "/a", "a/../b", "a//b", "a/./b", "a\\b", "C:/x",
    "a/\x00b", "NUL", "nul.txt", "COM1.log", "a/trail.",
    "a/space ", "LPT9", "a/b/../../c",
])
def test_validate_rejects(bad):
    with pytest.raises(UnsafePathError):
        validate_rel_path(bad)


@pytest.mark.parametrize("good", [
    "a", "a/b/c.txt", "docs/报告.md", "normal.file.name",
    "folder-1/x_y.z", "a/b/c",
])
def test_validate_accepts(good):
    assert validate_rel_path(good) == good


def test_portable_key_collision():
    assert portable_key("Report.TXT") == portable_key("report.txt")
    assert portable_key("café/ñ") == portable_key("café/ñ")


def test_dup_entries_get_distinct_seq(tmp_path):
    arc = read_archive(str(_zip(tmp_path, "standard")))
    selected = [e.seq for e in arc.entries]
    plan = build_plan(arc, selected, _all_overwrite(arc), set())
    # 两个 dup.txt 最终路径碰撞 -> 整份映射无效
    dup_items = [i for i in plan.items if i.source_name == "dup.txt"]
    assert len(dup_items) == 2
    assert not plan.valid
    assert any("碰撞" in e for e in plan.errors)


def test_rename_resolves_dup_collision(tmp_path):
    arc = read_archive(str(_zip(tmp_path, "standard")))
    dups = [e for e in arc.entries if e.name == "dup.txt"]
    decisions = _all_overwrite(arc)
    decisions[str(dups[1].seq)] = {"action": "rename", "rename_to": "dup-renamed.txt"}
    plan = build_plan(arc, [e.seq for e in arc.entries], decisions, set())
    assert plan.valid, plan.errors
    finals = {i.final_rel_path for i in plan.items if i.action != "skip"}
    assert "dup.txt" in finals and "dup-renamed.txt" in finals


def test_casefold_collision_sample(tmp_path):
    arc = read_archive(str(_zip(tmp_path, "collision")))
    plan = build_plan(arc, [e.seq for e in arc.entries], _all_overwrite(arc), set())
    assert not plan.valid
    assert any("碰撞" in e for e in plan.errors)


def test_file_and_descendant_conflict(tmp_path):
    arc = read_archive(str(_zip(tmp_path, "collision")))
    seqs = [e.seq for e in arc.entries if e.name in ("dir", "dir/child.txt")]
    plan = build_plan(arc, seqs, _all_overwrite(arc), set())
    assert not plan.valid
    assert any("后代" in e or "父文件" in e for e in plan.errors)


def test_existing_target_parent_file_blocks(tmp_path):
    arc = read_archive(str(_zip(tmp_path, "standard")))
    # 目标里已有文件 docs（本次还要写 docs/readme.txt）
    plan = build_plan(arc, [e.seq for e in arc.entries if e.name.startswith("docs/")],
                      _all_overwrite(arc), {"docs"})
    assert not plan.valid
    assert any("父路径" in e for e in plan.errors)


def test_directory_selection_expands_recursively(tmp_path):
    arc = read_archive(str(_zip(tmp_path, "standard")))
    data_dir = next(e for e in arc.entries if e.name == "data/")
    chosen = expand_selection(arc, [data_dir.seq])
    names = {e.name for e in chosen}
    assert "data/" in names and "data/nested/deep.bin" in names


def test_rename_unsafe_target_rejected(tmp_path):
    arc = read_archive(str(_zip(tmp_path, "standard")))
    first = arc.entries[0]
    decisions = {str(first.seq): {"action": "rename", "rename_to": "../escape.txt"}}
    plan = build_plan(arc, [first.seq], decisions, set())
    assert not plan.valid
    assert any("改名被拒绝" in e for e in plan.errors)


def _zip(tmp_path, kind: str):
    path = tmp_path / f"{kind}.zip"
    build_sample_zip(path, kind)
    return path


def _all_overwrite(arc):
    return {str(e.seq): {"action": "overwrite"} for e in arc.entries if not e.is_dir}
