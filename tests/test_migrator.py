"""迁移核心测试：移动语义、冲突策略、试运行、路径校验。"""

from __future__ import annotations

import pytest

from app.migrator import PathValidationError, migrate, validate_paths


def make_source(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("A", encoding="utf-8")
    (src / ".hidden").write_text("H", encoding="utf-8")
    nested = src / "sub" / "deep"
    nested.mkdir(parents=True)
    (nested / "b.txt").write_text("B", encoding="utf-8")
    return src


def test_moves_all_top_level_items_with_hidden_files(tmp_path):
    src = make_source(tmp_path)
    tgt = tmp_path / "tgt"

    result = migrate(str(src), str(tgt))

    assert result["failures"] == []
    assert result["moved_entries"] == 3  # a.txt / .hidden / sub
    assert result["files"] == 3
    assert result["dirs"] == 2  # sub + deep
    assert result["skipped"] == 0
    assert (tgt / "a.txt").read_text(encoding="utf-8") == "A"
    assert (tgt / ".hidden").read_text(encoding="utf-8") == "H"
    # 子目录内部层级保留
    assert (tgt / "sub" / "deep" / "b.txt").read_text(encoding="utf-8") == "B"
    assert list(src.iterdir()) == []


def test_creates_target_directory(tmp_path):
    src = make_source(tmp_path)
    tgt = tmp_path / "not" / "exists" / "yet"

    migrate(str(src), str(tgt))

    assert tgt.is_dir()


def test_conflict_skip_keeps_both(tmp_path):
    src = make_source(tmp_path)
    tgt = tmp_path / "tgt"
    tgt.mkdir()
    (tgt / "a.txt").write_text("OLD", encoding="utf-8")

    result = migrate(str(src), str(tgt), conflict="skip")

    assert result["skipped"] == 1
    assert result["moved_entries"] == 2
    assert result["warnings"]
    assert (tgt / "a.txt").read_text(encoding="utf-8") == "OLD"
    assert (src / "a.txt").exists()  # 源文件保留


def test_conflict_overwrite_replaces_target(tmp_path):
    src = make_source(tmp_path)
    tgt = tmp_path / "tgt"
    tgt.mkdir()
    (tgt / "a.txt").write_text("OLD", encoding="utf-8")
    (tgt / "sub" / "deep").mkdir(parents=True)
    (tgt / "sub" / "deep" / "existing.txt").write_text("KEEP", encoding="utf-8")

    result = migrate(str(src), str(tgt), conflict="overwrite")

    assert result["overwritten"] == 1
    assert result["failures"] == []
    assert (tgt / "a.txt").read_text(encoding="utf-8") == "A"
    assert (tgt / "sub" / "deep" / "existing.txt").read_text(encoding="utf-8") == "KEEP"
    assert (tgt / "sub" / "deep" / "b.txt").read_text(encoding="utf-8") == "B"
    assert (src / "sub" / "deep").is_dir()  # 合并后源侧空子目录不清理


def test_conflict_rename_uses_suffix(tmp_path):
    src = make_source(tmp_path)
    tgt = tmp_path / "tgt"
    tgt.mkdir()
    (tgt / "a.txt").write_text("OLD", encoding="utf-8")
    (tgt / "a_1.txt").write_text("OLD2", encoding="utf-8")

    result = migrate(str(src), str(tgt), conflict="rename")

    assert result["renamed"] == 1
    assert (tgt / "a.txt").read_text(encoding="utf-8") == "OLD"
    assert (tgt / "a_1.txt").read_text(encoding="utf-8") == "OLD2"
    assert (tgt / "a_2.txt").read_text(encoding="utf-8") == "A"


def test_dry_run_changes_nothing(tmp_path):
    src = make_source(tmp_path)
    tgt = tmp_path / "tgt"

    result = migrate(str(src), str(tgt), dry_run=True)

    assert result["dry_run"] is True
    assert result["moved_entries"] == 3
    assert result["files"] == 3
    assert not tgt.exists()  # 不创建目标目录
    assert (src / "a.txt").exists()
    assert len(result["items"]) == 3
    assert {item["action"] for item in result["items"]} == {"move"}


def test_target_inside_source_is_rejected(tmp_path):
    src = make_source(tmp_path)
    with pytest.raises(PathValidationError):
        validate_paths(str(src), str(src / "nested"))


def test_same_source_and_target_is_rejected(tmp_path):
    src = make_source(tmp_path)
    with pytest.raises(PathValidationError):
        validate_paths(str(src), str(src))


def test_missing_source_is_rejected(tmp_path):
    with pytest.raises(PathValidationError):
        validate_paths(str(tmp_path / "nope"), str(tmp_path / "tgt"))


def test_target_file_is_rejected(tmp_path):
    src = make_source(tmp_path)
    target_file = tmp_path / "file.txt"
    target_file.write_text("x", encoding="utf-8")
    with pytest.raises(PathValidationError):
        validate_paths(str(src), str(target_file))


def test_unknown_conflict_strategy(tmp_path):
    src = make_source(tmp_path)
    with pytest.raises(ValueError):
        migrate(str(src), str(tmp_path / "tgt"), conflict="nope")


def test_source_is_symlinked_target_check(tmp_path):
    """通过软链接指向源目录内部的路径也应被拒绝。"""
    src = make_source(tmp_path)
    link = tmp_path / "link"
    try:
        link.symlink_to(src, target_is_directory=True)
    except OSError:
        pytest.skip("当前环境不支持创建软链接")
    with pytest.raises(PathValidationError):
        validate_paths(str(src), str(link / "inside"))


@pytest.mark.parametrize("conflict", ["skip", "overwrite", "rename"])
def test_merges_nested_directories_preserving_existing_files_and_empty_src_dirs(tmp_path, conflict):
    """目标深层目录原有 3 个文件，源有 1 个文件，无论何种冲突策略合并后都应为 4 个文件，且源空子目录不清理。"""
    src = tmp_path / "src"
    tgt = tmp_path / "tgt"
    (src / "lvl1" / "lvl2").mkdir(parents=True)
    (src / "lvl1" / "lvl2" / "from_a.txt").write_text("A", encoding="utf-8")

    (tgt / "lvl1" / "lvl2").mkdir(parents=True)
    for idx in range(1, 4):
        (tgt / "lvl1" / "lvl2" / f"orig_{idx}.txt").write_text(str(idx), encoding="utf-8")

    result = migrate(str(src), str(tgt), conflict=conflict)

    assert result["failures"] == []
    assert result["moved_entries"] == 1
    assert result["files"] == 1
    assert result["dirs"] == 0
    merged_files = sorted(p.name for p in (tgt / "lvl1" / "lvl2").iterdir())
    assert merged_files == ["from_a.txt", "orig_1.txt", "orig_2.txt", "orig_3.txt"]
    assert (src / "lvl1" / "lvl2").is_dir()
    assert list((src / "lvl1" / "lvl2").iterdir()) == []


def test_merges_nested_file_conflicts(tmp_path):
    """同名目录合并时，冲突策略只作用于内部同名文件。"""
    def setup(case_dir):
        s = case_dir / "src"
        t = case_dir / "tgt"
        (s / "a" / "b").mkdir(parents=True)
        (s / "a" / "b" / "dup.txt").write_text("NEW", encoding="utf-8")
        (s / "a" / "b" / "extra.txt").write_text("EXTRA", encoding="utf-8")
        (t / "a" / "b").mkdir(parents=True)
        (t / "a" / "b" / "dup.txt").write_text("OLD", encoding="utf-8")
        (t / "a" / "b" / "keep.txt").write_text("KEEP", encoding="utf-8")
        return s, t

    # skip
    s, t = setup(tmp_path / "c_skip")
    res_skip = migrate(str(s), str(t), conflict="skip")
    assert res_skip["skipped"] == 1
    assert res_skip["moved_entries"] == 1
    assert (t / "a" / "b" / "dup.txt").read_text(encoding="utf-8") == "OLD"
    assert (t / "a" / "b" / "extra.txt").read_text(encoding="utf-8") == "EXTRA"
    assert (t / "a" / "b" / "keep.txt").read_text(encoding="utf-8") == "KEEP"
    assert (s / "a" / "b" / "dup.txt").exists()

    # overwrite
    s, t = setup(tmp_path / "c_overwrite")
    res_ovw = migrate(str(s), str(t), conflict="overwrite")
    assert res_ovw["overwritten"] == 1
    assert res_ovw["moved_entries"] == 2
    assert (t / "a" / "b" / "dup.txt").read_text(encoding="utf-8") == "NEW"
    assert (t / "a" / "b" / "extra.txt").read_text(encoding="utf-8") == "EXTRA"
    assert (t / "a" / "b" / "keep.txt").read_text(encoding="utf-8") == "KEEP"
    assert (s / "a" / "b").is_dir()

    # rename
    s, t = setup(tmp_path / "c_rename")
    res_ren = migrate(str(s), str(t), conflict="rename")
    assert res_ren["renamed"] == 1
    assert res_ren["moved_entries"] == 2
    assert (t / "a" / "b" / "dup.txt").read_text(encoding="utf-8") == "OLD"
    assert (t / "a" / "b" / "dup_1.txt").read_text(encoding="utf-8") == "NEW"
    assert (t / "a" / "b" / "extra.txt").read_text(encoding="utf-8") == "EXTRA"
    assert (t / "a" / "b" / "keep.txt").read_text(encoding="utf-8") == "KEEP"


def test_empty_source_subdir_matching_target_is_noop_and_preserved(tmp_path):
    """上次合并留下的空子目录再次运行时不重复计数，且仍保留在源目录。"""
    src = tmp_path / "src"
    tgt = tmp_path / "tgt"
    (src / "sub" / "deep").mkdir(parents=True)
    (tgt / "sub" / "deep").mkdir(parents=True)

    result = migrate(str(src), str(tgt))

    assert result["failures"] == []
    assert result["moved_entries"] == 0
    assert result["files"] == 0
    assert result["dirs"] == 0
    assert result["items"] == []
    assert (src / "sub" / "deep").is_dir()


def test_dry_run_nested_merge_and_sequential_rename(tmp_path):
    src = tmp_path / "src"
    tgt = tmp_path / "tgt"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "a.txt").write_text("1", encoding="utf-8")
    (src / "sub" / "a_1.txt").write_text("2", encoding="utf-8")
    (tgt / "sub").mkdir(parents=True)
    (tgt / "sub" / "a.txt").write_text("OLD", encoding="utf-8")

    result = migrate(str(src), str(tgt), conflict="rename", dry_run=True)

    assert result["renamed"] == 2
    assert result["moved_entries"] == 2
    assert [(i["name"], i["target_name"]) for i in result["items"]] == [
        ("sub/a.txt", "sub/a_1.txt"),
        ("sub/a_1.txt", "sub/a_1_1.txt"),
    ]
    assert not (tgt / "sub" / "a_1.txt").exists()
    assert (src / "sub" / "a.txt").exists()


def test_type_mismatch_file_vs_existing_dir(tmp_path):
    """源文件与目标已有同名目录冲突时，overwrite 不得删除目标目录。"""
    for conflict in ("skip", "overwrite", "rename"):
        base = tmp_path / conflict
        src = base / "src"
        tgt = base / "tgt"
        src.mkdir(parents=True)
        (src / "item").write_text("FILE", encoding="utf-8")
        (tgt / "item").mkdir(parents=True)
        (tgt / "item" / "keep.txt").write_text("KEEP", encoding="utf-8")

        result = migrate(str(src), str(tgt), conflict=conflict)

        assert (tgt / "item" / "keep.txt").read_text(encoding="utf-8") == "KEEP"
        if conflict == "skip":
            assert result["skipped"] == 1
            assert (src / "item").exists()
        elif conflict == "overwrite":
            assert len(result["failures"]) == 1
            assert result["overwritten"] == 0
            assert (src / "item").exists()
        else:
            assert result["renamed"] == 1
            assert (tgt / "item_1").read_text(encoding="utf-8") == "FILE"


def test_type_mismatch_dir_vs_existing_file(tmp_path):
    """源目录与目标已有同名文件冲突时，按 skip/overwrite/rename 正确处理。"""
    for conflict in ("skip", "overwrite", "rename"):
        base = tmp_path / conflict
        src = base / "src"
        tgt = base / "tgt"
        (src / "item").mkdir(parents=True)
        (src / "item" / "in.txt").write_text("IN", encoding="utf-8")
        tgt.mkdir(parents=True)
        (tgt / "item").write_text("OLD_FILE", encoding="utf-8")

        result = migrate(str(src), str(tgt), conflict=conflict)

        assert result["failures"] == []
        if conflict == "skip":
            assert result["skipped"] == 1
            assert (tgt / "item").read_text(encoding="utf-8") == "OLD_FILE"
        elif conflict == "overwrite":
            assert result["overwritten"] == 1
            assert (tgt / "item" / "in.txt").read_text(encoding="utf-8") == "IN"
        else:
            assert result["renamed"] == 1
            assert (tgt / "item").read_text(encoding="utf-8") == "OLD_FILE"
            assert (tgt / "item_1" / "in.txt").read_text(encoding="utf-8") == "IN"


@pytest.mark.parametrize('policy', ['skip', 'overwrite', 'rename'])
def test_copy_only_conflicts(tmp_path, policy):
    src = make_source(tmp_path)
    dst = tmp_path / 'dst'
    (dst / 'sub' / 'deep').mkdir(parents=True)
    existing = dst / 'sub' / 'deep' / 'b.txt'
    existing.write_text('old')
    result = migrate(str(src), str(dst), conflict=policy, copy_only=True)
    assert not result['failures']
    assert (src / 'sub' / 'deep' / 'b.txt').read_text() == 'B'
    assert (src / '.hidden').read_text() == (dst / '.hidden').read_text() == 'H'
    assert existing.read_text() == ('B' if policy == 'overwrite' else 'old')
    if policy == 'rename':
        assert existing.with_name('b_1.txt').read_text() == 'B'


def test_copy_only_rejects_parent_destination(tmp_path):
    src = make_source(tmp_path)
    with pytest.raises(PathValidationError):
        migrate(str(src), str(tmp_path), copy_only=True)
