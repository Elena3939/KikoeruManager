import errno
import logging
import os
import re
import stat
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config.settings import get_config
from .fs_utils import (
    MoveCleanupPending, copy_file_publish_sync, move_path_sync, move_path_replacing_sync,
)
from .merge_plan import ComparedItems, build_plan, populate_plan
from .staged_file_move import snapshot

logger = logging.getLogger(__name__)


class FolderCompareService:
    """本地文件夹对比与合并服务"""

    @staticmethod
    def _same_content(left, right):
        # 每次预览重新比较，不复用按 stat 缓存的跨会话结论。
        if left["size"] != right["size"]:
            return False
        with open(left["path"], "rb") as first, open(right["path"], "rb") as second:
            while True:
                chunk = first.read(1024 * 1024)
                if chunk != second.read(1024 * 1024):
                    return False
                if not chunk:
                    return True

    def build_compare_items(self, new_root: str, existing_root: str, *, filter_source=False) -> List[dict[str, Any]]:
        source_manifest, existing_manifest = snapshot(new_root), snapshot(existing_root)
        new_map = self._manifest_entries(new_root, source_manifest, filter_source)
        existing_map = self._manifest_entries(existing_root, existing_manifest)
        aliases = self._relocated_pairs(new_map, existing_map)

        compare_items: List[dict[str, Any]] = []
        all_paths = sorted((new_map.keys() | existing_map.keys()) - set(aliases.values()), key=self._natural_key)

        for relative_path in all_paths:
            if relative_path in aliases:
                source = aliases[relative_path]
                item = self._build_compare_item(relative_path, new_map[source], existing_map[relative_path],
                                                verified_equal=True)
                item.update(new_relative_path=source, matched_by="content")
            else:
                item = self._build_compare_item(relative_path, new_map.get(relative_path), existing_map.get(relative_path))
            compare_items.append(item)

        if snapshot(new_root) != source_manifest or snapshot(existing_root) != existing_manifest:
            raise ValueError("比较期间目录已变化，请刷新差异")
        return ComparedItems(compare_items, source_manifest, existing_manifest)

    @staticmethod
    def _natural_key(path):
        parts = re.split(r"([0-9]+)", path)
        return tuple(int(part) if index % 2 else part.casefold()
                     for index, part in enumerate(parts)), path

    @staticmethod
    def _manifest_entries(root, manifest, filter_source=False):
        entries = {
            relative: {"type": "dir" if stat.S_ISDIR(row["mode"]) else "file",
                       "path": os.path.join(root, *relative.split("/")),
                       "size": row["size"] if stat.S_ISREG(row["mode"]) else 0,
                       "mtime": row["mtime_ns"] // 1_000_000_000}
            for relative, row in manifest.items()
            if relative and (stat.S_ISREG(row["mode"]) or stat.S_ISDIR(row["mode"]))
        }
        if filter_source:
            from .filter_service import FilterService
            return FilterService().preview_entries(entries)
        return entries

    def _relocated_pairs(self, new_map, old_map):
        # 只配对双方唯一的候选，保留多音轨版本中有歧义的路径。
        def groups(entries, other):
            result = {}
            for path in entries.keys() - other.keys():
                item = entries[path]
                if item["type"] == "file":
                    result.setdefault((path.rsplit("/", 1)[-1], item["size"]), []).append(path)
            return result

        new_groups, old_groups = groups(new_map, old_map), groups(old_map, new_map)
        return {old[0]: new[0] for key, new in new_groups.items()
                if len(new) == 1 and len(old := old_groups.get(key, ())) == 1
                and self._same_content(new_map[new[0]], old_map[old[0]])}

    def build_compare_items_from_listing(
        self,
        new_root: str,
        existing_items: List[dict[str, Any]],
        existing_root: str,
        *,
        filter_source=False,
    ) -> List[dict[str, Any]]:
        new_map = self._manifest_entries(new_root, snapshot(new_root), filter_source)
        existing_map = self._collect_entries_from_listing(existing_items, existing_root)

        compare_items: List[dict[str, Any]] = []
        all_paths = sorted(new_map.keys() | existing_map.keys(), key=self._natural_key)
        for relative_path in all_paths:
            new_entry = new_map.get(relative_path)
            existing_entry = existing_map.get(relative_path)
            compare_items.append(
                self._build_compare_item(
                    relative_path,
                    new_entry,
                    existing_entry,
                    allow_exact_compare=bool(new_entry and existing_entry and existing_entry.get("local", False)),
                )
            )
        return compare_items

    def build_default_decisions(self, compare_items: List[dict[str, Any]]) -> Dict[str, str]:
        decisions: Dict[str, str] = {}
        for item in compare_items:
            if item.get("type") != "file":
                continue
            status = str(item.get("status") or "")
            relative_path = str(item.get("relative_path") or "")
            if status == "new_only":
                decisions[relative_path] = "use_new"
            elif status == "old_only":
                decisions[relative_path] = "use_old"
            elif status == "modified":
                decisions[relative_path] = "use_new"
            elif status in {"unchanged", "unverified"}:
                decisions[relative_path] = "use_old"
        return decisions

    def normalize_decisions(self, compare_items: List[dict[str, Any]], decisions: Dict[str, str]) -> Dict[str, str]:
        normalized: Dict[str, str] = {}
        for item in compare_items:
            if item.get("type") != "file":
                continue
            relative_path = str(item.get("relative_path") or "")
            requested = str((decisions or {}).get(relative_path) or "").strip().lower()
            if requested not in {"use_new", "use_old", "delete"}:
                requested = self._default_decision_for_status(str(item.get("status") or ""))
            if requested == "use_old" and not item.get("old_path"):
                requested = "use_new" if item.get("new_path") else "delete"
            if requested == "use_new" and not item.get("new_path"):
                requested = "use_old" if item.get("old_path") else "delete"
            normalized[relative_path] = requested
        return normalized

    def build_summary(self, compare_items: List[dict[str, Any]]) -> dict[str, int]:
        summary = {
            "new_only": 0,
            "old_only": 0,
            "modified": 0,
            "unchanged": 0,
            "unverified": 0,
            "total_files": 0,
            "total_dirs": 0,
        }
        for item in compare_items:
            if item.get("type") == "dir":
                summary["total_dirs"] += 1
                continue
            if item.get("type") != "file":
                continue
            summary["total_files"] += 1
            status = str(item.get("status") or "")
            if status in summary:
                summary[status] += 1
        return summary

    def apply_merge(
        self,
        new_root: str,
        existing_root: str,
        decisions: Dict[str, str],
        target_path: str,
        plan=None,
    ) -> str:
        from .merge_execution_service import merge_progress
        progress = merge_progress.get()
        if progress:
            progress("重新核对源目录与库存目录", 5)
        compare_items = self.build_compare_items(new_root, existing_root) if plan is None else []
        if plan is None:
            plan = build_plan(new_root, existing_root, compare_items, self.normalize_decisions(compare_items, decisions),
                              compare_items.source_manifest, compare_items.existing_manifest)
        plan.validate()
        if plan.unchanged:
            return target_path
        summary = self.build_summary(compare_items)
        decision_counts: Dict[str, int] = {}
        for value in decisions.values():
            key = str(value or "default")
            decision_counts[key] = decision_counts.get(key, 0) + 1
        logger.info(
            "冲突合并开始: target=%s items=%s files=%s dirs=%s summary=%s decisions=%s",
            target_path,
            len(compare_items),
            summary.get("total_files", 0),
            summary.get("total_dirs", 0),
            summary,
            decision_counts,
        )
        merged_dir = tempfile.mkdtemp(prefix=".kikoerumanager-merge-", dir=os.path.dirname(os.path.abspath(target_path)))
        populate_plan(plan, merged_dir, lambda done, total, size, byte_total, name: progress(
            f"生成合并目录：{done}/{total} · {size}/{byte_total} 字节 · {name}",
            10 + int(75 * done / max(1, total))) if progress else None)
        try:
            if progress:
                progress("替换目标目录并清理旧目录备份", 90)
            return self.safe_replace_directory(merged_dir, target_path)
        except MoveCleanupPending:
            raise
        except Exception:
            # 统一替换记录可能引用这个来源或暂存，保留完整现场供恢复。
            logger.exception("合并提交失败，保留生成目录及移动记录: %s", merged_dir)
            raise

    def safe_replace_directory(self, source_dir: str, target_path: str) -> str:
        source_dir = os.path.abspath(source_dir)
        target_path = os.path.abspath(target_path)

        if not os.path.isdir(source_dir):
            raise RuntimeError("待写入目录不存在")

        target_parent = os.path.dirname(target_path)
        os.makedirs(target_parent, exist_ok=True)

        move_path_replacing_sync(source_dir, target_path)
        logger.info("冲突替换写入完成: %s", target_path)
        return target_path

    @staticmethod
    def _move_directory_atomic(source_dir: str, target_path: str) -> None:
        """旧目标已经备份；新目录经独占暂存发布后才清理来源。"""
        move_path_sync(source_dir, target_path)

    def _build_merged_directory(
        self,
        new_root: str,
        existing_root: str,
        compare_items: List[dict[str, Any]],
        decisions: Dict[str, str],
    ) -> str:
        temp_root = get_config().storage.temp_path
        os.makedirs(temp_root, exist_ok=True)
        merge_root = tempfile.mkdtemp(prefix="existing_folder_merge_", dir=temp_root)
        try:
            return self._populate_merged_directory(merge_root, compare_items, decisions)
        except BaseException:
            # 写入失败只清理未提交的合并目录，保留库存和已解压来源供重试。
            shutil.rmtree(merge_root, ignore_errors=True)
            raise

    def _populate_merged_directory(self, merge_root, compare_items, decisions) -> str:
        from .merge_execution_service import merge_progress
        progress = merge_progress.get()
        total_files = sum(item.get("type") == "file" for item in compare_items)
        processed_files = 0

        for item in compare_items:
            if item.get("type") != "dir":
                continue
            status = str(item.get("status") or "")
            relative_path = str(item.get("relative_path") or "")
            if status == "old_only" and decisions.get(relative_path) == "delete":
                continue
            target_dir = os.path.join(merge_root, relative_path) if relative_path else merge_root
            os.makedirs(target_dir, exist_ok=True)

        for item in compare_items:
            if item.get("type") != "file":
                continue
            processed_files += 1
            if progress:
                progress(f"生成合并目录：{processed_files}/{total_files} · {item.get('relative_path', '')}",
                         10 + int(75 * processed_files / max(1, total_files)))
            relative_path = str(item.get("relative_path") or "")
            decision = decisions.get(relative_path) or self._default_decision_for_status(str(item.get("status") or ""))
            if decision == "delete":
                continue
            source_path = item.get("new_path") if decision == "use_new" else item.get("old_path")
            if not source_path or not os.path.isfile(source_path):
                continue
            target_file = os.path.join(merge_root, relative_path)
            os.makedirs(os.path.dirname(target_file), exist_ok=True)
            copy_file_publish_sync(source_path, target_file)

        return merge_root

    def _default_decision_for_status(self, status: str) -> str:
        if status in {"old_only", "unchanged", "unverified"}:
            return "use_old"
        return "use_new"

    def _collect_entries_from_listing(self, items: List[dict[str, Any]], existing_root: str) -> Dict[str, dict[str, Any]]:
        result: Dict[str, dict[str, Any]] = {}
        normalized_root = str(existing_root or "")
        for item in items or []:
            relative_path = str(item.get("relative_path") or "").replace("\\", "/").strip("/")
            if not relative_path:
                continue
            item_path = str(item.get("path") or "")
            result[relative_path] = {
                "type": "dir" if item.get("is_directory") else "file",
                "path": item_path or f"{normalized_root}/{relative_path}".rstrip("/"),
                "size": int(item.get("size") or 0),
                "mtime": self._parse_timestamp(item.get("modified_time")),
                "local": False,
            }
            parent_parts = relative_path.split("/")[:-1]
            for index in range(len(parent_parts)):
                parent_relative = "/".join(parent_parts[: index + 1])
                result.setdefault(
                    parent_relative,
                    {
                        "type": "dir",
                        "path": f"{normalized_root}/{parent_relative}".rstrip("/"),
                        "size": 0,
                        "mtime": self._parse_timestamp(item.get("modified_time")),
                        "local": False,
                    },
                )
        return result

    def _parse_timestamp(self, value: Any) -> Optional[int]:
        if value in (None, ""):
            return None
        if isinstance(value, (int, float)):
            return int(value)
        try:
            from datetime import datetime

            return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
        except Exception:
            return None

    def _collect_entries(self, root: Path) -> Dict[str, dict[str, Any]]:
        result: Dict[str, dict[str, Any]] = {}
        if not root.exists():
            return result

        for current_root, dirs, files in os.walk(root):
            current_path = Path(current_root)
            relative_root = current_path.relative_to(root)
            relative_root_str = "" if str(relative_root) == "." else relative_root.as_posix()

            for dirname in sorted(dirs):
                path = current_path / dirname
                relative_path = f"{relative_root_str}/{dirname}" if relative_root_str else dirname
                stat = path.stat()
                result[relative_path] = {
                    "type": "dir",
                    "path": str(path),
                    "size": 0,
                    "mtime": int(stat.st_mtime),
                    "local": True,
                }

            for filename in sorted(files):
                path = current_path / filename
                relative_path = f"{relative_root_str}/{filename}" if relative_root_str else filename
                stat = path.stat()
                result[relative_path] = {
                    "type": "file",
                    "path": str(path),
                    "size": int(stat.st_size),
                    "mtime": int(stat.st_mtime),
                    "local": True,
                }

        return result

    def _build_compare_item(
        self,
        relative_path: str,
        new_entry: Optional[dict[str, Any]],
        existing_entry: Optional[dict[str, Any]],
        allow_exact_compare: bool = True,
        verified_equal: bool = False,
    ) -> dict[str, Any]:
        item_type = (new_entry or existing_entry or {}).get("type", "file")
        status = "unchanged"
        source = "both"
        exact_match = False

        if new_entry and not existing_entry:
            status = "new_only"
            source = "new"
        elif existing_entry and not new_entry:
            status = "old_only"
            source = "old"
        elif new_entry and existing_entry:
            if new_entry.get("type") != existing_entry.get("type"):
                status = "modified"
                source = "both"
            elif item_type == "dir":
                status = "unchanged"
                exact_match = True
            else:
                if verified_equal:
                    exact_match = True
                elif allow_exact_compare and new_entry.get("path") and existing_entry.get("path"):
                    exact_match = self._same_content(new_entry, existing_entry)
                status = ("unchanged" if exact_match else "unverified"
                          if not allow_exact_compare and new_entry["size"] == existing_entry["size"]
                          else "modified")

        return {
            "id": f"{item_type}:{relative_path}",
            "relative_path": relative_path,
            "name": os.path.basename(relative_path) if relative_path else os.path.basename(new_entry["path"] if new_entry else existing_entry["path"]),
            "type": item_type,
            "source": source,
            "status": status,
            "compare_exact": exact_match,
            "new_path": str(new_entry["path"]) if new_entry else None,
            "old_path": str(existing_entry["path"]) if existing_entry else None,
            "new_size": int(new_entry["size"]) if new_entry else None,
            "old_size": int(existing_entry["size"]) if existing_entry else None,
            "new_mtime": new_entry["mtime"] if new_entry else None,
            "old_mtime": existing_entry["mtime"] if existing_entry else None,
            "compare_basis": "content" if allow_exact_compare else "metadata",
        }


_folder_compare_service: Optional[FolderCompareService] = None


def get_folder_compare_service() -> FolderCompareService:
    global _folder_compare_service
    if _folder_compare_service is None:
        _folder_compare_service = FolderCompareService()
    return _folder_compare_service
