"""Direct, unindexed browsing for the configured working directories."""

from __future__ import annotations

import os
import shutil
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config.settings import get_config


DIRECTORY_KEYS = {
    "input_path": "待处理目录",
    "processed_archives_path": "已处理压缩包目录",
    "temp_path": "临时目录",
}


def _configured_root(key: str) -> Path:
    field = DIRECTORY_KEYS.get(str(key or "").strip())
    if not field:
        raise ValueError("不支持管理此目录")
    raw_path = getattr(get_config().storage, key, "")
    if not str(raw_path or "").strip():
        raise ValueError(f"{field}未配置")
    try:
        root = Path(raw_path).expanduser().resolve(strict=True)
    except OSError as exc:
        raise FileNotFoundError(f"{field}不存在或不可访问") from exc
    if not root.is_dir():
        raise NotADirectoryError(f"{field}不是有效目录")
    return root


def _resolve_inside(root: Path, raw_path: str, *, allow_root: bool) -> Path:
    if not raw_path:
        if allow_root:
            return root
        raise ValueError("不能删除配置目录本身")
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        lexical = Path(os.path.abspath(candidate))
        relative = lexical.relative_to(root)
        cursor = root
        for part in relative.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise PermissionError("不支持操作符号链接")
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
    except PermissionError:
        raise
    except (OSError, ValueError) as exc:
        raise PermissionError("操作路径必须位于对应配置目录内") from exc
    if resolved == root and not allow_root:
        raise PermissionError("不能删除配置目录本身")
    return resolved


def _entry_payload(entry: os.DirEntry[str], index: int) -> dict[str, Any] | None:
    try:
        info = entry.stat(follow_symlinks=False)
        is_directory = stat.S_ISDIR(info.st_mode)
        if not (is_directory or stat.S_ISREG(info.st_mode)):
            return None
        # The configured root and browsed target are already resolved. Avoid a
        # second filesystem lookup per entry just to canonicalize its child path.
        path = os.path.abspath(entry.path)
    except OSError:
        return None
    return {
        "id": f"storage:{index}:{path}",
        "name": entry.name,
        "path": path,
        "relative_path": entry.name,
        "type": "dir" if is_directory else "file",
        "is_directory": is_directory,
        "size": None if is_directory else int(info.st_size),
        "modified_time": datetime.fromtimestamp(info.st_mtime).isoformat(),
        "has_children": is_directory,
        "children_loaded": not is_directory,
        "file_count": None,
        "folder_count": None,
        "size_status": "pending" if is_directory else "ready",
    }


def list_storage_directory(key: str, path: str = "") -> dict[str, Any]:
    root = _configured_root(key)
    target = _resolve_inside(root, str(path or ""), allow_root=True)
    if not target.is_dir():
        raise NotADirectoryError("目标路径不是目录")

    items = []
    total_size = 0
    file_count = 0
    folder_count = 0
    with os.scandir(target) as entries:
        for index, entry in enumerate(entries):
            item = _entry_payload(entry, index)
            if item is None:
                continue
            if item["type"] == "dir":
                folder_count += 1
            else:
                file_count += 1
                total_size += int(item["size"] or 0)
            items.append(item)

    directory_paths = [Path(item["path"]) for item in items if item["type"] == "dir"]
    directory_summaries = _measure_items(directory_paths, known_directories=True)
    directory_size_complete = all(not summary["size_disabled"] for summary in directory_summaries.values())
    directory_size = total_size + sum(
        int(summary["size"] or 0) for summary in directory_summaries.values()
    )
    for item in items:
        if item["type"] == "dir":
            summary = directory_summaries[Path(item["path"])]
            item.update(
                file_count=summary["file_count"],
                folder_count=max(0, summary["folder_count"] - 1),
                size=summary["size"],
                size_status="partial" if summary["size_disabled"] else "ready",
                count_partial=summary["size_disabled"],
                has_children=summary["file_count"] > 0 or summary["folder_count"] > 1,
            )

    items.sort(key=lambda item: (item["type"] != "dir", item["name"].casefold(), item["name"]))
    return {
        "folder_name": target.name or DIRECTORY_KEYS[key],
        "folder_path": str(target),
        "root_path": str(root),
        "total_files": file_count,
        "total_folder_count": folder_count,
        "total_size": total_size,
        "directory_size": directory_size if directory_size_complete else None,
        "directory_size_complete": directory_size_complete,
        "configured_path": str(getattr(get_config().storage, key, "") or ""),
        "items": items,
        "recursive": False,
        "via_index": False,
    }


def _measure_items(paths: list[Path], *, known_directories: bool = False) -> dict[Path, dict[str, Any]]:
    summaries: dict[Path, dict[str, Any]] = {}
    pending: list[tuple[Path, Path]] = []
    for path in paths:
        if known_directories:
            summaries[path] = {"file_count": 0, "folder_count": 1, "size": 0, "size_disabled": False}
            pending.append((path, path))
            continue
        try:
            info = path.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                summaries[path] = {
                    "file_count": 1,
                    "folder_count": 0,
                    "size": int(info.st_size),
                    "size_disabled": False,
                }
            elif stat.S_ISDIR(info.st_mode):
                summaries[path] = {"file_count": 0, "folder_count": 1, "size": 0, "size_disabled": False}
                pending.append((path, path))
            else:
                summaries[path] = {"file_count": 0, "folder_count": 0, "size": 0, "size_disabled": False}
        except OSError:
            summaries[path] = {"file_count": 0, "folder_count": 0, "size": None, "size_disabled": True}

    while pending:
        root, current = pending.pop()
        summary = summaries[root]
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            summary["folder_count"] += 1
                            pending.append((root, Path(entry.path)))
                        elif stat.S_ISREG(info.st_mode):
                            summary["file_count"] += 1
                            summary["size"] += int(info.st_size)
                    except OSError:
                        summary["size_disabled"] = True
        except OSError:
            summary["size_disabled"] = True

    for summary in summaries.values():
        if summary["size_disabled"]:
            summary["size"] = None
    return summaries


def delete_storage_items(key: str, paths: list[str], *, confirmed: bool = False) -> dict[str, Any]:
    root = _configured_root(key)
    targets = []
    seen: set[Path] = set()
    for raw_path in paths:
        target = _resolve_inside(root, str(raw_path or ""), allow_root=False)
        if target in seen:
            continue
        if any(parent in seen for parent in target.parents):
            continue
        seen.add(target)
        targets.append(target)
    if not targets:
        raise ValueError("请选择要删除的文件或目录")

    measures_by_path = _measure_items(targets)
    measures = [measures_by_path[target] for target in targets]
    preview = {
        "total_count": len(targets),
        "total_file_count": sum(item["file_count"] for item in measures),
        "total_folder_count": sum(item["folder_count"] for item in measures),
        "total_size": None if any(item["size_disabled"] for item in measures) else sum(item["size"] for item in measures),
        "size_disabled": any(item["size_disabled"] for item in measures),
    }
    if not confirmed:
        return preview

    success_paths = []
    failed_paths = []
    for target in targets:
        try:
            current = _resolve_inside(root, str(target), allow_root=False)
            if current.is_dir():
                shutil.rmtree(current)
            else:
                current.unlink()
            success_paths.append(str(target))
        except Exception as exc:
            failed_paths.append({"path": str(target), "error": str(exc)})
    return {
        **preview,
        "success_count": len(success_paths),
        "failed_paths": failed_paths,
        "success_paths": success_paths,
    }
