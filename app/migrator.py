"""迁移核心：把源目录的内容移动或复制到目标目录，同名子目录自动递归合并。

语义说明：
- 目标不存在同名目录时，按任务模式移动或复制整个条目；
- 目标已存在同名目录时，递归进入合并内部文件与子目录，源侧合并后留下的空子目录不清理；
- 隐藏文件（.xxx）同样会被处理，软链接按文件处理（只移动链接本身，不跟随）；
- 冲突策略（skip / overwrite / rename）作用于同名文件或文件与目录类型冲突。
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import tempfile
from pathlib import Path

logger = logging.getLogger("dirmover.migrator")

CONFLICTS = ("skip", "overwrite", "rename")
PREVIEW_LIMIT = 200


class PathValidationError(ValueError):
    """路径不合法：不存在、不可读、目标位于源内部等。"""


def normalize_path(value: str) -> Path:
    """展开 ~ 并转成绝对路径。"""
    return Path(os.path.abspath(os.path.expanduser(str(value).strip())))


def _resolved(path: Path) -> Path:
    # 用 realpath 跟随已存在的软链接，防止通过软链接绕过“目标不能在源内部”的检查
    return Path(os.path.realpath(str(path)))


def validate_paths(source: str, target: str, *, copy_only: bool = False) -> tuple[Path, Path]:
    """校验源/目标路径，返回解析后的绝对路径。"""
    if not str(source).strip():
        raise PathValidationError("源目录不能为空")
    if not str(target).strip():
        raise PathValidationError("目标目录不能为空")

    src = _resolved(normalize_path(source))
    tgt = _resolved(normalize_path(target))

    if not src.exists():
        raise PathValidationError(f"源目录不存在：{src}")
    if not src.is_dir():
        raise PathValidationError(f"源路径不是目录：{src}")

    # 真正尝试列一次目录，比 os.access 更可靠
    try:
        with os.scandir(src) as it:
            next(it, None)
    except PermissionError as exc:
        raise PathValidationError(f"源目录不可读：{src}") from exc
    except OSError as exc:
        raise PathValidationError(f"无法访问源目录：{src}（{exc.strerror or exc}）") from exc

    if tgt.exists() and not tgt.is_dir():
        raise PathValidationError(f"目标路径已存在且不是目录：{tgt}")
    if src == tgt:
        raise PathValidationError("目标目录不能与源目录相同")
    if src in tgt.parents:
        # 例如 src=/data/inbox，tgt=/data/inbox/archive，会导致无限递归
        raise PathValidationError(f"目标目录不能位于源目录内部：{tgt}")
    if copy_only and tgt in src.parents:
        raise PathValidationError("仅复制时目标目录不能是源目录的上级目录，以免覆盖源文件")
    return src, tgt


def _rel_label(prefix: str, name: str) -> str:
    return f"{prefix}/{name}" if prefix else name


def _unique_name(
    target_dir: Path,
    name: str,
    is_dir: bool = False,
    planned: dict[Path, bool] | None = None,
) -> Path:
    """生成不冲突的新名字：a.txt -> a_1.txt，.env -> .env_1，目录直接追加 _1。"""
    base, suffix = name, ""
    dot = name.rfind(".")
    if not is_dir and dot > 0:  # 隐藏文件（.env）和目录不拆后缀
        base, suffix = name[:dot], name[dot:]
    index = 1
    while True:
        candidate = target_dir / f"{base}_{index}{suffix}"
        if not os.path.lexists(candidate) and (planned is None or candidate not in planned):
            return candidate
        index += 1


def _count_entry(path: Path, is_dir: bool) -> tuple[int, int]:
    """返回 (文件数, 目录数)；目录数包含被移动的顶层目录本身。"""
    if not is_dir:
        return 1, 0
    files, dirs = 0, 1
    for _root, dirnames, filenames in os.walk(path, followlinks=False):
        files += len(filenames)
        dirs += len(dirnames)
    return files, dirs


def _is_cross_device(exc: OSError) -> bool:
    return exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17


def _move_file_overwrite(src_path: Path, dest: Path) -> None:
    """用源文件/软链接覆盖目标非目录项，优先原子替换以防失败时损坏目标文件。"""
    try:
        os.replace(src_path, dest)
        return
    except OSError as exc:
        if not _is_cross_device(exc):
            if os.name == "nt" and exc.errno == errno.EACCES:
                dest.unlink(missing_ok=True)
                shutil.move(str(src_path), str(dest))
                return
            raise

    _copy_file_atomic(src_path, dest)
    src_path.unlink()


def _copy_file_atomic(src_path: Path, dest: Path) -> None:
    # 在目标目录暂存，避免复制中断时留下残缺文件或写穿目标链接。
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        if src_path.is_symlink():
            tmp_path.unlink(missing_ok=True)
            os.symlink(os.readlink(src_path), tmp_path)
        else:
            shutil.copy2(str(src_path), str(tmp_path))
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _execute_copy(src_path: Path, dest: Path, is_dir: bool, overwrite: bool) -> None:
    if not is_dir:
        _copy_file_atomic(src_path, dest)
        return
    # 先复制完整目录，再发布；失败后重试不会跳过半成品。
    with tempfile.TemporaryDirectory(dir=dest.parent) as staging:
        tree = Path(staging) / "tree"
        shutil.copytree(src_path, tree, symlinks=True)
        if overwrite:  # 同名目录已由上层合并，此处仅替换目标非目录项
            dest.unlink(missing_ok=True)
        os.replace(tree, dest)


def _execute_move(src_path: Path, dest: Path, is_dir: bool, overwrite: bool) -> None:
    """执行单条移动（或覆盖）。"""
    if not overwrite:
        # shutil.move 支持跨磁盘/分区（内部先复制再删除），目录层级原样保留
        shutil.move(str(src_path), str(dest))
        return
    if is_dir:
        # 仅当目标是非目录项（文件或软链接）时才会走到目录覆盖；绝不整棵删除已有目录
        dest.unlink(missing_ok=True)
        shutil.move(str(src_path), str(dest))
        return
    _move_file_overwrite(src_path, dest)


def _add_item(items: list[dict], name: str, is_dir: bool, action: str, target_name: str, limit: int) -> None:
    if len(items) < limit:
        items.append(
            {
                "name": name,
                "type": "目录" if is_dir else "文件",
                "action": action,
                "target_name": target_name,
            }
        )


def migrate(
    source: str,
    target: str,
    conflict: str = "skip",
    dry_run: bool = False,
    preview_limit: int = PREVIEW_LIMIT,
    copy_only: bool = False,
) -> dict:
    """执行一次迁移（或试运行），返回统计结果，不抛移动异常（逐项记录失败）。"""
    if conflict not in CONFLICTS:
        raise ValueError(f"未知的冲突策略：{conflict}")

    src, tgt = validate_paths(source, target, copy_only=copy_only)
    execute = _execute_copy if copy_only else _execute_move
    verb = "复制" if copy_only else "移动"

    # 试运行不创建目标目录，避免“只看一眼”也改动文件系统
    if not dry_run:
        tgt.mkdir(parents=True, exist_ok=True)

    stats: dict = {
        "dry_run": dry_run,
        "copy_only": copy_only,
        "source": str(src),
        "target": str(tgt),
        "moved_entries": 0,  # 传输条目数，保留旧字段名（文件 + 新增目录）
        "files": 0,  # 递归文件数
        "dirs": 0,  # 递归目录数
        "skipped": 0,
        "overwritten": 0,
        "renamed": 0,
        "failures": [],
        "warnings": [],
    }
    items: list[dict] = []
    total_items = 0
    # 试运行期间记录已规划的目标路径，确保同批次多次 rename 预览与实际一致
    planned_dests: dict[Path, bool] = {}

    def _record_item(name: str, is_dir: bool, action: str, target_name: str) -> None:
        nonlocal total_items
        total_items += 1
        _add_item(items, name, is_dir, action, target_name, preview_limit)

    def _walk_dir(src_dir: Path, tgt_dir: Path, prefix: str) -> None:
        try:
            with os.scandir(src_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            reason = exc.strerror or str(exc)
            label = prefix or str(src_dir)
            stats["failures"].append({"name": label, "error": reason})
            logger.error("[%s] 扫描目录失败 %s：%s", src, src_dir, reason)
            return

        for entry in entries:
            name = entry.name
            rel = _rel_label(prefix, name)
            src_path = Path(entry.path)
            is_dir = entry.is_dir(follow_symlinks=False)  # 软链接按“文件”处理，只移链接本身
            dest = tgt_dir / name

            on_disk = os.path.lexists(dest)
            in_planned = dest in planned_dests
            dest_exists = on_disk or in_planned
            dest_is_dir = (
                (dest.is_dir() and not dest.is_symlink()) if on_disk else planned_dests.get(dest, False)
            )

            # 同名目录始终递归合并，合并后留下的源空子目录不清理
            if is_dir and dest_is_dir:
                _walk_dir(src_path, dest, rel)
                continue

            action = "copy" if copy_only else "move"
            target_rel = rel

            if dest_exists:
                if conflict == "skip":
                    stats["skipped"] += 1
                    if is_dir and not dest_is_dir:
                        message = f"目标已存在同名非目录项，已跳过：{rel}"
                    elif not is_dir and dest_is_dir:
                        message = f"目标已存在同名目录，已跳过：{rel}"
                    else:
                        message = f"目标已存在同名项，已跳过：{rel}"
                    stats["warnings"].append(message)
                    logger.warning("[%s] %s", src, message)
                    _record_item(rel, is_dir, "skip", rel)
                    continue

                if conflict == "overwrite":
                    if not is_dir and dest_is_dir:
                        reason = "目标已存在同名目录，无法用文件覆盖"
                        stats["failures"].append({"name": rel, "error": reason})
                        logger.error("[%s] %s失败 %s -> %s：%s", src, verb, src_path, dest, reason)
                        continue
                    action = "overwrite"
                else:  # rename
                    dest = _unique_name(tgt_dir, name, is_dir=is_dir, planned=planned_dests)
                    action = "rename"
                    target_rel = _rel_label(prefix, dest.name)

            files, dirs = _count_entry(src_path, is_dir)

            if not dry_run:
                try:
                    execute(src_path, dest, is_dir=is_dir, overwrite=(action == "overwrite"))
                except OSError as exc:
                    reason = exc.strerror or str(exc)
                    stats["failures"].append({"name": rel, "error": reason})
                    logger.error("[%s] %s失败 %s -> %s：%s", src, verb, src_path, dest, reason)
                    continue
            else:
                planned_dests[dest] = is_dir

            if action == "overwrite":
                stats["overwritten"] += 1
            elif action == "rename":
                stats["renamed"] += 1

            stats["moved_entries"] += 1
            stats["files"] += files
            stats["dirs"] += dirs
            _record_item(rel, is_dir, action, target_rel)

    _walk_dir(src, tgt, "")

    stats["items"] = items
    stats["items_truncated"] = total_items > len(items)

    if dry_run:
        logger.info(
            "[试运行] %s -> %s：将%s %s 项（%s 文件 / %s 目录），跳过 %s，覆盖 %s，重命名 %s",
            src, tgt, verb, stats["moved_entries"], stats["files"], stats["dirs"],
            stats["skipped"], stats["overwritten"], stats["renamed"],
        )
    else:
        logger.info(
            "%s -> %s：%s %s 项（%s 文件 / %s 目录），跳过 %s，覆盖 %s，重命名 %s，失败 %s",
            src, tgt, verb, stats["moved_entries"], stats["files"], stats["dirs"],
            stats["skipped"], stats["overwritten"], stats["renamed"], len(stats["failures"]),
        )
    return stats
