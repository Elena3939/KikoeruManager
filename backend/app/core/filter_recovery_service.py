from __future__ import annotations

from .fs_utils import MoveCleanupPending, copy_path_exclusive_sync, move_path_sync, publish_path, run_file_operation_async
from .file_move_protocol import fsync_directory, identity
from .host_file_move_client import HostMoveClient

import asyncio
import errno
import json
import logging
import os
import shutil
import stat
import threading
import time
import uuid
import functools
import copy
import re
from collections import OrderedDict
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Optional

from ..config.settings import get_config, get_config_file_path


logger = logging.getLogger(__name__)

_MANIFEST_VERSION = 2
_MANIFEST_NAME = "manifest.json"


class FilterRecoveryError(RuntimeError):
    pass


class FilterRecoveryConflictError(FilterRecoveryError):
    pass


def task_exclusive(method):
    @functools.wraps(method)
    def wrapped(self, task_id, *args, **kwargs):
        with self._task_lock(task_id):
            return method(self, task_id, *args, **kwargs)
    return wrapped


class FilterRecoveryService:
    """持久化保存过滤项，并负责把它们安全写回最终库存。"""

    def __init__(self, recovery_root: Optional[str] = None) -> None:
        self._recovery_root_override = recovery_root
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._restore_jobs = {}
        self._restore_queues = {}
        self._serialized_items = OrderedDict()
        self._summary_cache = {}
        self._transfer = threading.local()

    @property
    def _verify_hashes(self) -> bool:
        return get_config().file_move.filter_verify_hashes

    def recovery_root(self) -> Path:
        if self._recovery_root_override:
            return Path(self._recovery_root_override).resolve()
        data_path = str(os.environ.get("DATA_PATH") or "").strip()
        if data_path:
            return (Path(data_path).resolve() / "filter-recovery")

        config_path = Path(get_config_file_path()).resolve()
        if config_path.parent.name.lower() == "config":
            parent = config_path.parent.parent
            data_root = parent if parent.name.lower() == "data" else parent / "data"
        else:
            data_root = config_path.parent / "data"
        return data_root / "filter-recovery"

    @task_exclusive
    def prepare_archive_storage(self, task_id, *, rjcode="", source_path="", processed_root=None):
        """索引留在数据区，实际过滤内容随归档目录保存；旧任务首次接入时迁移。"""
        if self._recovery_root_override and processed_root is None:
            return
        header = self._ensure_store(task_id)
        if not header.get("archive_storage"):
            configured = processed_root if processed_root is not None else get_config().storage.processed_archives_path
            if not str(configured or "").strip():
                raise FilterRecoveryError("未配置归档压缩包目录，不能保存过滤文件")
            match = re.search(r"RJ\d+", str(rjcode or source_path), re.IGNORECASE)
            name = match.group().upper() if match else "无RJ"
            directory = Path(configured).resolve() / f"{name}_过滤文件" / self._validate_token(task_id, "任务 ID")
            header["archive_storage"] = {"directory": str(directory), "source_path": str(source_path or "")}
            # 先记录意图，搬运中断后可通过原位置或 .part 继续核对。
            self._write_header(task_id, header)
        self._finish_archive_storage(task_id, header)

    def _finish_archive_storage(self, task_id, header):
        storage = header.get("archive_storage") or {}
        if not storage:
            return
        destination = self._archive_directory(task_id, storage) / "payload"
        source = self._task_root(task_id) / "payload"
        staged = destination.with_name("payload.part")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if staged.exists():
                raise FilterRecoveryError("过滤归档存在多个副本，保留现场等待核对")
            if source.exists():
                # 只有统一移动持久化记录能证明已发布目标归属，不能凭同名目录删源。
                from .file_move_recovery import records
                pending = [row for row in records()
                           if row["source"] == str(source.absolute())
                           and row["destination"] == str(destination.absolute())]
                if len(pending) != 1:
                    raise FilterRecoveryError("过滤归档存在来源和目标但无唯一移动记录，保留现场等待核对")
                move_path_sync(source, destination, verify_hashes=self._verify_hashes)
            return
        if staged.exists():
            raise FilterRecoveryError("旧版过滤归档暂存缺少完整校验记录，保留现场等待核对")
        if source.exists():
            self._transfer.checkpoint = None
            self._transfer.progress = None
            move_path_sync(source, destination, verify_hashes=self._verify_hashes)

    @staticmethod
    def _archive_directory(task_id, storage):
        directory = Path(storage["directory"])
        if not directory.is_absolute() or directory.name != task_id or not directory.parent.name.endswith("_过滤文件"):
            raise FilterRecoveryError("过滤归档目录无效")
        if directory.is_symlink() or directory.parent.is_symlink():
            raise FilterRecoveryError("过滤归档目录不能是符号链接")
        return directory

    def _payload_root(self, task_id):
        header_path = self._task_root(task_id) / "task.json"
        if header_path.exists():
            header = json.loads(header_path.read_text(encoding="utf-8"))
            if header.get("archive_storage"):
                return self._archive_directory(task_id, header["archive_storage"]) / "payload"
        return self._task_root(task_id) / "payload"

    def cleanup_archive(self, archive):
        """仅清理确属该压缩包的恢复内容，不按 RJ 扩大删除范围。"""
        root = self.recovery_root()
        if not root.exists():
            return
        for directory in root.iterdir():
            header_path = directory / "task.json"
            if directory.is_symlink() or not header_path.is_file():
                continue
            header = json.loads(header_path.read_text(encoding="utf-8"))
            if directory.name == archive.get("task_id") or str(header.get("archive_id") or "") == str(archive.get("id") or "缺失归档ID"):
                self.cleanup_task(directory.name, purge_archived=True)

    @task_exclusive
    def bind_archive(self, task_id, archive_id):
        """用归档记录 ID 关联，避免同 RJ 或相同下载文件名被再次使用时误删。"""
        if not task_id or not (self._task_root(task_id) / "task.json").exists():
            return
        header = self._ensure_store(task_id)
        header["archive_id"] = str(archive_id)
        self._write_header(task_id, header)

    def reconcile_all(self) -> Dict[str, str]:
        """启动时在线程中核对各任务中断记录，异常任务保留现场并单独报告。"""
        root = self.recovery_root()
        failures = {}
        if not root.exists():
            return failures
        for directory in root.iterdir():
            if not directory.is_dir() or directory.is_symlink():
                continue
            try:
                task_id = self._validate_token(directory.name, "任务 ID")
                # 旧数据按原任务的 RJ 和当前归档设置迁移，不改任务恢复入口。
                if not self._recovery_root_override:
                    from ..models.database import SessionLocal, Task as TaskRecord, ProcessedArchive

                    with SessionLocal() as db:
                        record = db.query(TaskRecord).filter(TaskRecord.id == task_id).first()
                        archive = db.query(ProcessedArchive).filter(ProcessedArchive.task_id == task_id).first()
                        source_path = str(record.source_path or "") if record is not None else ""
                        metadata = dict(record.task_metadata or {}) if record is not None else {}
                        if archive is None and source_path:
                            archive = db.query(ProcessedArchive).filter(ProcessedArchive.current_path == source_path).first()
                        rjcode = str(getattr(archive, "rjcode", "") or metadata.get("rjcode") or metadata.get("inferred_rjcode") or "")
                        archive_id = str(archive.id) if archive is not None else ""
                    if record is not None or archive_id:
                        self.prepare_archive_storage(task_id, rjcode=rjcode, source_path=source_path)
                        if archive_id:
                            self.bind_archive(task_id, archive_id)
                with self._task_lock(task_id):
                    if not (directory / "task.json").exists() and not (directory / _MANIFEST_NAME).exists():
                        continue
                    header = self._ensure_store(task_id)
                    self._finish_archive_storage(task_id, header)
                    self._reconcile(task_id)
            except Exception as exc:
                failures[directory.name] = str(exc)
                logger.exception("启动核对过滤恢复区失败，已保留现场: %s", directory)
        return failures

    @task_exclusive
    def capture_item(
        self,
        task_id: str,
        source_path: str,
        *,
        relative_path: str,
        entry_type: str,
        size: int,
        checkpoint=None,
        progress=None,
    ) -> Dict[str, Any]:
        normalized_task_id = self._validate_token(task_id, "任务 ID")
        self._transfer.checkpoint = checkpoint
        self._transfer.progress = progress
        self._transfer.copied = 0
        source = Path(source_path)
        if not source.exists():
            raise FilterRecoveryError(f"过滤来源不存在: {source_path}")

        safe_relative = self._normalize_relative_path(relative_path)
        recovery_id = uuid.uuid4().hex
        item_root = self._payload_root(normalized_task_id) / recovery_id
        payload = item_root / source.name
        staged = item_root.with_name(f"{item_root.name}.part")
        item_root.parent.mkdir(parents=True, exist_ok=True)
        self._remove_path(staged, missing_ok=True)

        header = self._ensure_store(normalized_task_id)
        batch_id = header.get("active_batch") or uuid.uuid4().hex
        if not header.get("active_batch"):
            header["active_batch"] = batch_id
            header.setdefault("batches", {})[batch_id] = {"target": {}}
            self._write_header(normalized_task_id, header)
        item = {
            "recovery_id": recovery_id, "batch_id": batch_id,
            "relative_path": safe_relative, "restore_relative_path": safe_relative,
            "name": source.name, "type": "dir" if entry_type == "dir" else "file",
            "size": max(0, int(size or 0)), "recovery_status": "preparing",
            "source_path": str(source.resolve()), "restored_at": "", "restored_path": "",
        }
        # 必须先持久化归属，再移动内容；中断后能定位 .part 与已发布 payload。
        self._write_item(normalized_task_id, item)
        try:
            staged.mkdir(parents=True, exist_ok=False)
            staged_payload = staged / source.name
            self._move_to_recovery(source, staged_payload, expected_size=max(0, int(size or 0)))
            os.replace(staged, item_root)
        except MoveCleanupPending:
            raise
        except Exception:
            staged_payload = staged / source.name
            keep_staged = False
            if staged_payload.exists() and not source.exists():
                try:
                    source.parent.mkdir(parents=True, exist_ok=True)
                    self._move_to_recovery(staged_payload, source, expected_size=max(0, int(size or 0)))
                except Exception:
                    keep_staged = True
                    logger.error(
                        "恢复区发布失败且无法回滚过滤来源: task_id=%s source=%s staged=%s",
                        normalized_task_id,
                        source,
                        staged_payload,
                        exc_info=True,
                    )
            if not keep_staged:
                self._remove_path(staged, missing_ok=True)
            else:
                raise FilterRecoveryError(f"恢复区发布失败，回滚未完成，内容实际位于: {staged_payload}")
            raise

        try:
            item["recovery_status"] = "available"
            self._write_item(normalized_task_id, item)
        except Exception:
            keep_item_root = False
            try:
                source.parent.mkdir(parents=True, exist_ok=True)
                self._move_to_recovery(payload, source, expected_size=max(0, int(size or 0)))
            except Exception:
                keep_item_root = True
                logger.error(
                    "恢复清单写入失败且无法回滚过滤来源: task_id=%s source=%s payload=%s",
                    normalized_task_id,
                    source,
                    payload,
                    exc_info=True,
                )
            if not keep_item_root:
                self._remove_path(item_root, missing_ok=True)
            else:
                raise FilterRecoveryError(f"恢复记录写入失败，回滚未完成，内容实际位于: {payload}")
            raise
        return dict(item)

    def capture_host_client(self, task_id):
        return self._rename_host_for_paths(self._payload_root(task_id))

    @staticmethod
    def _rename_host_for_paths(*paths):
        config = get_config().file_move
        if not config.host_enabled or os.name != "posix":
            return None
        client = HostMoveClient(config.socket_path, config.request_timeout_seconds)
        health = client.request("health")
        if "rename_batch_v1" not in health.get("capabilities", ()):
            return None
        mappings = tuple(row["path"].rstrip("/") for row in health["mappings"] if row["available"])
        if not all(any(path.as_posix().startswith(root + "/") for root in mappings) for path in paths):
            return None
        return client, health["mapping_version"], mappings

    @staticmethod
    def _same_capture_identity(path, expected):
        try:
            observed = identity(path)
        except FileNotFoundError:
            return False
        # 重命名可能改变 ctime，其余身份字段必须一致。
        return all(observed[key] == value for key, value in expected.items() if key != "ctime_ns")

    @task_exclusive
    def capture_host_batch(self, task_id, selected, host):
        """返回已提交项和明确未执行项；回包不明时保留恢复意图。"""
        client, mapping_version, mappings = host
        header = self._ensure_store(task_id)
        batch_id = header["active_batch"]
        root = self._payload_root(task_id)
        root.mkdir(parents=True, exist_ok=True)
        # 先持久化新增目录链，防止掉电后已移动的内容失去入口。
        for directory in (root.parent.parent, root.parent):
            fsync_directory(directory)
        prepared, result = [], [None] * len(selected)
        for index, row in enumerate(selected):
            source = Path(os.path.abspath(row["path"]))
            if not any(source.as_posix().startswith(mapping + "/") for mapping in mappings):
                continue
            try:
                source_identity = identity(source)
                mode = source_identity["mode"]
                if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                    continue
                relative = self._normalize_relative_path(row["relative_path"])
                recovery_id = uuid.uuid4().hex
                staging = root / (recovery_id + ".part")
                payload = root / recovery_id / source.name
                moved = staging / source.name
                item = {
                    "recovery_id": recovery_id, "batch_id": batch_id,
                    "relative_path": relative, "restore_relative_path": relative,
                    "name": source.name, "type": row["type"], "size": int(row.get("size") or 0),
                    "recovery_status": "preparing", "source_path": str(source),
                    "source_identity": source_identity, "restored_at": "", "restored_path": "",
                }
                staging.mkdir()
                self._write_item(task_id, item)
                prepared.append((index, item, source, moved, payload))
            except Exception as exc:
                result[index] = exc
        if not prepared:
            return result
        entries = self._task_root(task_id) / "entries"
        fsync_directory(entries.parent)
        fsync_directory(entries)
        fsync_directory(root)
        outcomes = client.rename_batch([
            {"source": str(source), "destination": str(moved), "source_identity": item["source_identity"]}
            for _, item, source, moved, _ in prepared
        ], mapping_version)
        if len(outcomes) != len(prepared):
            raise FilterRecoveryError("宿主重命名回包不完整，保留过滤恢复意图")
        published = []
        for (index, item, source, moved, payload), outcome in zip(prepared, outcomes):
            if outcome["state"] == "renamed":
                if os.path.lexists(source) or not self._same_capture_identity(moved, item["source_identity"]):
                    result[index] = FilterRecoveryError("宿主重命名后来源或恢复副本身份发生变化")
                    continue
                try:
                    publish_path(moved.parent, payload.parent)
                except OSError as exc:
                    result[index] = exc
                else:
                    published.append((index, item))
            elif outcome["state"] in ("cross_device", "failed"):
                # 明确失败的项没有移动；只允许真正 EXDEV 回到跨设备事务。
                try:
                    moved.parent.rmdir()
                except OSError as exc:
                    result[index] = exc
                    continue
                entry = entries / (item["recovery_id"] + ".json")
                entry.unlink()
                self._serialized_items.pop((task_id, item["recovery_id"]), None)
                self._summary_cache.pop(task_id, None)
                if outcome["state"] == "failed":
                    result[index] = FilterRecoveryError(outcome.get("error") or "宿主重命名失败")
            else:
                result[index] = FilterRecoveryError("宿主重命名结果未知，保留恢复意图")
        fsync_directory(root)
        for index, item in published:
            item["recovery_status"] = "available"
            self._write_item(task_id, item)
            result[index] = dict(item)
        fsync_directory(entries)
        if published:
            logger.info("过滤恢复宿主原子重命名: 任务=%s 完成=%s", task_id, len(published))
        return result

    @task_exclusive
    def begin_capture(self, task_id: str) -> None:
        """每次执行独立批次，不删除历史恢复内容。"""
        header = self._ensure_store(task_id)
        self._finish_archive_storage(task_id, header)
        self._reconcile(task_id)
        batch = uuid.uuid4().hex
        header["active_batch"] = batch
        header.setdefault("batches", {})[batch] = {"target": {}}
        self._write_header(task_id, header)

    @task_exclusive
    def finalize_task(
        self,
        task_id: str,
        *,
        final_root: str,
        library_id: str = "",
        path_transforms: Optional[list[dict[str, str]]] = None,
    ) -> list[Dict[str, Any]]:
        normalized_task_id = self._validate_token(task_id, "任务 ID")
        manifest = self._read_manifest(normalized_task_id, required=False)
        if not manifest.get("items"):
            return []

        transforms = list(path_transforms or [])
        for item in manifest["items"]:
            if item.get("batch_id") != manifest.get("active_batch"):
                continue
            item["restore_relative_path"] = self.apply_path_transforms(
                str(item.get("relative_path") or ""),
                transforms,
            )
        manifest["target"] = {
            "ready": bool(str(final_root or "").strip()),
            "root": str(final_root or "").strip(),
            "library_id": str(library_id or "").strip(),
        }
        manifest.setdefault("batches", {}).setdefault(manifest.get("active_batch", "legacy"), {})["target"] = dict(manifest["target"])
        self._write_manifest(normalized_task_id, manifest)
        return [dict(item) for item in manifest["items"]]

    @staticmethod
    def apply_path_transforms(relative_path: str, transforms: list[dict[str, str]]) -> str:
        current = FilterRecoveryService._normalize_relative_path(relative_path)
        for transform in transforms:
            parent = FilterRecoveryService._normalize_optional_relative_path(
                str(transform.get("parent_relative_path") or "")
            )
            removed = str(transform.get("removed_segment") or "").strip().replace("\\", "/")
            if not removed or "/" in removed or removed in {".", ".."}:
                continue
            prefix = f"{parent}/{removed}" if parent else removed
            if current == prefix:
                current = parent
            elif current.startswith(f"{prefix}/"):
                suffix = current[len(prefix) + 1:]
                current = f"{parent}/{suffix}" if parent else suffix
        return FilterRecoveryService._normalize_relative_path(current)

    async def restore_item(
        self,
        item_id: str,
        recovery_id: str,
        *,
        relative_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        task_id = self._task_id_from_item_id(item_id)
        normalized_recovery_id = self._validate_token(recovery_id, "恢复 ID")
        normalized_relative_path = (
            self._normalize_relative_path(relative_path)
            if str(relative_path or "").strip()
            else ""
        )
        key = (normalized_recovery_id, normalized_relative_path)
        jobs = self._restore_jobs.setdefault(task_id, {})
        if key not in jobs:
            queue = self._restore_queues.setdefault(task_id, asyncio.Lock())
            job = asyncio.create_task(self._run_queued_restore(task_id, key, queue))
            # 客户端断开后仍提交已排队的操作，并取出异常以免留下未观测的 Task。
            job.add_done_callback(lambda finished: None if finished.cancelled() else finished.exception())
            jobs[key] = job
        return await asyncio.shield(jobs[key])

    async def _run_queued_restore(self, task_id, key, queue):
        queued_at = time.monotonic()
        try:
            async with queue:
                lock = self._task_lock(task_id)
                # 捕获和清理也使用这把锁；等待时不占用文件 I/O 线程。
                while not lock.acquire(False):
                    await asyncio.sleep(0.05)
                started_at = time.monotonic()
                try:
                    result = await self._restore_item_locked(task_id, key[0], relative_path=key[1])
                    logger.info(
                        "过滤恢复完成: 任务=%s 恢复项=%s 排队=%.3fs 执行=%.3fs",
                        task_id, key[0], started_at - queued_at, time.monotonic() - started_at,
                    )
                    return result
                finally:
                    lock.release()
        finally:
            jobs = self._restore_jobs[task_id]
            jobs.pop(key)
            if not jobs:
                del self._restore_jobs[task_id]
                del self._restore_queues[task_id]

    async def _restore_item_locked(
        self,
        task_id: str,
        recovery_id: str,
        *,
        relative_path: str = "",
    ) -> Dict[str, Any]:
        from ..models.database import SessionLocal, Task as TaskRecord
        from .library_manager import get_library_manager
        from .task_engine import TaskStatus, get_task_engine

        engine = get_task_engine()
        live_task = engine.get_task(task_id)
        db = SessionLocal()
        activity_item: Dict[str, Any] = {"recovery_id": recovery_id}
        try:
            record = db.query(TaskRecord).filter(TaskRecord.id == task_id).first()
            if live_task is None and record is None:
                raise FilterRecoveryError("任务记录不存在")
            status = (
                live_task.status.value
                if live_task is not None and hasattr(live_task.status, "value")
                else str(getattr(record, "status", "") or "")
            )
            if status not in {TaskStatus.COMPLETED.value, TaskStatus.WAITING_MANUAL.value}:
                raise FilterRecoveryError("任务尚未完成，当前不能还原过滤项")

            header = await asyncio.to_thread(self._ensure_store, task_id)
            await run_file_operation_async(self._finish_archive_storage, task_id, header)
            manifest = await asyncio.to_thread(self._read_manifest, task_id)
            await asyncio.to_thread(self._reconcile, task_id, manifest)
            item = next(
                (entry for entry in manifest.get("items") or [] if entry.get("recovery_id") == recovery_id),
                None,
            )
            if item is None:
                raise FilterRecoveryError("恢复项不存在或不属于该任务")
            activity_item = item
            if item.get("recovery_status") == "restored":
                raise FilterRecoveryConflictError("该文件已经还原")

            if item.get("recovery_status") != "available" or item.get("pending_restore"):
                raise FilterRecoveryError("恢复项存在未完成事务，请核对恢复区和目标位置")

            restore_item = item
            if relative_path:
                if item.get("type") != "dir":
                    raise FilterRecoveryError("只有过滤目录支持按目录内文件还原")
                restored_files = list(item.get("restored_files") or [])
                if any(entry.get("relative_path") == relative_path for entry in restored_files):
                    raise FilterRecoveryConflictError("该文件已经还原")
                restore_item = {
                    **item,
                    "name": PurePosixPath(relative_path).name,
                    "type": "file",
                    "restore_relative_path": str(PurePosixPath(
                        str(item.get("restore_relative_path") or ""),
                        relative_path,
                    )),
                }
                activity_item = restore_item

            batch = manifest.get("batches", {}).get(item.get("batch_id"))
            target = dict(batch.get("target", {}) if batch is not None else manifest.get("target") or {})
            if not target.get("ready") or not str(target.get("root") or "").strip():
                raise FilterRecoveryError("任务尚未确定最终入库位置")

            payload_root = self._payload_path(task_id, item)
            payload = payload_root
            if relative_path:
                payload = (payload_root / Path(relative_path)).resolve()
                self._assert_inside(payload_root.resolve(), payload)
            if not payload.exists():
                if not relative_path:
                    item["recovery_status"] = "missing"
                    self._write_item(task_id, item)
                    self._sync_task_metadata(engine, live_task, record, db, manifest)
                raise FilterRecoveryError("恢复内容已经丢失")
            if relative_path and not payload.is_file():
                raise FilterRecoveryError("当前只支持按单个文件还原")

            manager = get_library_manager()
            library_id = str(target.get("library_id") or "").strip()
            library = manager.get_library_definition(library_id) if library_id else None
            target_root_text = str(target.get("root") or "").strip()
            target_is_local_staging = bool(target_root_text and os.path.exists(target_root_text))
            item["pending_restore"] = {
                "relative_path": relative_path,
                "target": dict(target),
                "restore_relative_path": restore_item["restore_relative_path"],
                "started_at": datetime.now().isoformat(),
            }
            await asyncio.to_thread(self._write_restore_intent, task_id, item)
            remote_restore = library is not None and library.type != "local" and not target_is_local_staging
            try:
                if remote_restore:
                    restored_path = await self._restore_remote(manager, library, payload, target, restore_item)
                else:
                    restored_path = await run_file_operation_async(self._restore_local, payload, target, restore_item)
            except FilterRecoveryConflictError:
                # 同名预检拒绝没有发布内容，不应留下无法再次尝试的事务。
                item.pop("pending_restore", None)
                await asyncio.to_thread(self._write_item, task_id, item)
                raise

            item.pop("pending_restore", None)
            restored_at = datetime.now().isoformat()
            if relative_path:
                item.setdefault("restored_files", []).append({
                    "relative_path": relative_path,
                    "restored_at": restored_at,
                    "restored_path": restored_path,
                })
            else:
                item["recovery_status"] = "restored"
                item["restored_at"] = restored_at
                item["restored_path"] = restored_path
            try:
                self._write_item(task_id, item)
                self._sync_task_metadata(engine, live_task, record, db, manifest)
            except Exception:
                if not remote_restore and not payload.exists():
                    try:
                        restored = Path(restored_path)
                        payload.parent.mkdir(parents=True, exist_ok=True)
                        await run_file_operation_async(self._move_restore_content, restored, payload)
                    except Exception:
                        logger.error(
                            "还原状态持久化失败且无法回滚本地内容: task_id=%s recovery_id=%s",
                            task_id,
                            recovery_id,
                            exc_info=True,
                        )
                rollback_ok = payload.exists() and not remote_restore
                if not rollback_ok:
                    item["pending_restore"] = {"restored_path": restored_path, "source_path": str(payload)}
                if relative_path:
                    item["restored_files"] = [
                        entry for entry in item.get("restored_files") or []
                        if entry.get("relative_path") != relative_path
                    ]
                else:
                    item["recovery_status"] = "available" if rollback_ok else "incomplete"
                    item["restored_at"] = ""
                    item["restored_path"] = ""
                try:
                    self._write_item(task_id, item)
                except Exception:
                    logger.error("回滚过滤恢复清单失败: task_id=%s", task_id, exc_info=True)
                raise
            try:
                if relative_path:
                    self._remove_path(payload, missing_ok=True)
                else:
                    self._remove_path(payload.parent, missing_ok=True)
            except Exception:
                logger.warning(
                    "还原成功后清理恢复 payload 失败: task_id=%s recovery_id=%s",
                    task_id,
                    recovery_id,
                    exc_info=True,
                )
            self._notify_library_index(manager, library, restored_path)
            self._write_activity(task_id, restore_item, restored_path, status="success")
            return {
                "success": True,
                "message": f"已还原 {restore_item.get('name') or '过滤项'}",
                "recovery_id": recovery_id,
                "relative_path": relative_path,
                "recovery_status": "restored",
                "restored_path": restored_path,
                "restored_at": restored_at,
            }
        except Exception as exc:
            self._write_activity(task_id, activity_item, "", status="error", error=str(exc))
            raise
        finally:
            db.close()

    @task_exclusive
    def cleanup_task(self, task_id: str, *, strict: bool = True, purge_archived: bool = False) -> bool:
        normalized_task_id = self._validate_token(task_id, "任务 ID")
        task_root = self._task_root(normalized_task_id)
        if not task_root.exists():
            return True
        try:
            header = self._read_manifest(task_id, required=False)
            storage = header.get("archive_storage")
            if storage:
                if not purge_archived:
                    return True
                archive_directory = self._archive_directory(task_id, storage)
                if archive_directory.exists():
                    shutil.rmtree(archive_directory)
                try:
                    archive_directory.parent.rmdir()
                except OSError:
                    pass
            shutil.rmtree(task_root)
            self._serialized_items = OrderedDict((key, value) for key, value in self._serialized_items.items() if key[0] != task_id)
            self._summary_cache.pop(task_id, None)
            return True
        except Exception as exc:
            logger.warning("清理过滤恢复数据失败: task_id=%s error=%s", task_id, exc, exc_info=True)
            if strict:
                raise FilterRecoveryError(f"清理任务恢复数据失败: {exc}") from exc
            return False

    def _restore_local(self, payload: Path, target: Dict[str, Any], item: Dict[str, Any]) -> str:
        self._transfer.checkpoint = None
        self._transfer.progress = None
        self._transfer.copied = 0
        root = Path(str(target.get("root") or "")).resolve()
        relative = self._normalize_relative_path(str(item.get("restore_relative_path") or ""))
        requested = root / Path(relative)
        destination = requested.parent.resolve() / requested.name
        self._assert_inside(root, destination)
        if os.path.lexists(destination):
            raise FilterRecoveryConflictError(f"目标已存在同名内容: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._move_restore_content(payload, destination)
        return str(destination)

    def _move_restore_content(self, source: Path, destination: Path) -> None:
        source_identity = identity(source)
        if (source_identity["device"] == destination.parent.stat().st_dev
                and (stat.S_ISREG(source_identity["mode"]) or stat.S_ISDIR(source_identity["mode"]))):
            host = self._rename_host_for_paths(source, destination)
            if host is not None:
                client, mapping_version, _ = host
                outcomes = client.rename_batch([{
                    "source": str(source),
                    "destination": str(destination),
                    "source_identity": source_identity,
                }], mapping_version)
                if len(outcomes) != 1:
                    raise FilterRecoveryError("宿主重命名回包不完整，保留还原事务")
                outcome = outcomes[0]
                if outcome["state"] == "renamed":
                    if os.path.lexists(source) or not self._same_capture_identity(destination, source_identity):
                        raise FilterRecoveryError("宿主重命名后来源或目标身份变化，保留还原事务")
                    return
                if outcome["state"] == "failed" and os.path.lexists(destination) and self._same_capture_identity(source, source_identity):
                    raise FilterRecoveryConflictError(f"目标已存在同名内容: {destination}")
                if outcome["state"] != "cross_device":
                    raise FilterRecoveryError(outcome.get("error") or "宿主重命名失败")
        try:
            move_path_sync(source, destination, verify_hashes=self._verify_hashes)
        except FileExistsError as exc:
            # 仅把明确的最终目标冲突转成可重试错误，暂存冲突保留事务。
            if exc.filename == str(destination) and os.path.lexists(source):
                raise FilterRecoveryConflictError(f"目标已存在同名内容: {destination}") from exc
            raise

    async def _restore_remote(self, manager: Any, library: Any, payload: Path, target: Dict[str, Any], item: Dict[str, Any]) -> str:
        relative = self._normalize_relative_path(str(item.get("restore_relative_path") or ""))
        remote_root = PurePosixPath(str(target.get("root") or "/"))
        destination = PurePosixPath(remote_root, relative)
        client = manager.get_cached_synology_client(library.synology)
        normalized_destination = manager._normalize_remote_path(str(destination))
        if await manager._remote_path_exists(client, normalized_destination):
            raise FilterRecoveryConflictError(f"目标已存在同名内容: {normalized_destination}")

        parent_relative = str(PurePosixPath(relative).parent)
        if parent_relative == ".":
            parent_relative = ""
        relative_target_dir = str(PurePosixPath(str(remote_root), parent_relative))
        library_relative_target = str(PurePosixPath(relative_target_dir).relative_to(PurePosixPath(library.root_path)))
        if library_relative_target == ".":
            library_relative_target = ""
        restored_path = await manager.upload_directory_to_library(
            library.id,
            str(payload),
            library_relative_target,
            delete_source_on_success=False,
        )
        return str(restored_path)

    def _sync_task_metadata(self, engine: Any, live_task: Any, record: Any, db: Any, manifest: Dict[str, Any]) -> None:
        def merge(metadata: Dict[str, Any]) -> Dict[str, Any]:
            updated = dict(metadata or {})
            by_id = {str(entry.get("recovery_id") or ""): entry for entry in manifest.get("items") or []}
            filtered_items = []
            for current in updated.get("filtered_items") or []:
                recovery = by_id.get(str(current.get("recovery_id") or ""))
                filtered_items.append({**current, **recovery} if recovery else current)
            updated["filtered_items"] = filtered_items
            updated["filter_recovery"] = self._public_summary(manifest)
            return updated

        if live_task is not None:
            live_task.task_metadata = merge(dict(live_task.task_metadata or {}))
            live_task.touch_metadata("filtered_item_restored")
            engine.persist_task_snapshot(live_task)
            return
        record.task_metadata = merge(dict(record.task_metadata or {}))
        updated_metadata = dict(record.task_metadata or {})
        try:
            from ..models.database import TaskCenterItem

            materialized = db.query(TaskCenterItem).filter(TaskCenterItem.engine_task_id == record.id).first()
            if materialized is not None:
                payload = dict(materialized.payload_json or {})
                details = dict(payload.get("details") or {})
                details["metadata"] = updated_metadata
                payload["details"] = details
                materialized.payload_json = payload
                materialized.updated_at = datetime.now()
        except Exception:
            logger.warning("更新过滤恢复任务物化快照失败: task_id=%s", record.id, exc_info=True)
        db.commit()
        try:
            from .realtime_event_service import broadcast_event

            broadcast_event({
                "type": "task.center.changed",
                "reason": "filtered_item_restored",
                "id": f"engine:{record.id}",
                "domain": "import",
                "status": str(record.status or ""),
                "progress": int(record.progress or 0),
                "current_step": str(record.current_step or ""),
                "payload": {"engine_task_id": record.id},
            })
        except Exception:
            logger.debug("广播过滤恢复任务变更失败: task_id=%s", record.id, exc_info=True)

    @staticmethod
    def _notify_library_index(manager: Any, library: Any, restored_path: str) -> None:
        if library is None:
            return
        try:
            manager._notify_index_self_mutation_upsert_subtree(library, restored_path)
        except Exception:
            logger.warning("还原后通知库存索引失败: path=%s", restored_path, exc_info=True)

    @staticmethod
    def _write_activity(task_id: str, item: Dict[str, Any], restored_path: str, *, status: str, error: str = "") -> None:
        try:
            from .activity_log_service import write_activity_log

            name = str(item.get("name") or item.get("recovery_id") or "过滤项")
            summary = f"还原过滤项：{name}" if status == "success" else f"还原过滤项失败：{name}"
            write_activity_log(
                category="auto_import",
                action="filtered_item_restore",
                status=status,
                summary=summary,
                detail={
                    "source_page": "tasks",
                    "source_action": "filtered_item_restore",
                    "recovery_id": item.get("recovery_id"),
                    "relative_path": item.get("restore_relative_path") or item.get("relative_path"),
                    "entry_type": item.get("type"),
                    "restored_path": restored_path,
                    "error": error,
                },
                task_id=task_id,
                source_path=restored_path or None,
            )
        except Exception:
            logger.warning("记录过滤项还原操作失败: task_id=%s", task_id, exc_info=True)

    def _copy_file(self, source, destination):
        base_copied = getattr(self._transfer, "copied", 0)

        def checkpoint():
            callback = getattr(self._transfer, "checkpoint", None)
            if callback:
                callback()

        def progress(done, _total):
            self._transfer.copied = base_copied + done
            callback = getattr(self._transfer, "progress", None)
            if callback:
                callback(self._transfer.copied)

        copy_path_exclusive_sync(source, destination, checkpoint=checkpoint, progress_cb=progress,
                                 verify_hashes=self._verify_hashes)
        return destination

    def _move_to_recovery(self, source: Path, destination: Path, *, expected_size: int) -> None:
        def cancelled():
            callback = getattr(self._transfer, "checkpoint", None)
            if callback:
                callback()
            return False

        def progress(done, _total):
            callback = getattr(self._transfer, "progress", None)
            if callback:
                callback(done)

        # 默认只校验身份、成员和大小；按配置额外校验内容哈希。
        move_path_sync(source, destination, verify_hashes=self._verify_hashes,
                       cancel_check=cancelled, progress_cb=progress)

    def _tree_fingerprint(self, root):
        """覆盖目录成员及身份，防止复制期间增删文件后误删整个来源。"""
        result = {}
        stack = [Path(root)]
        while stack:
            current = stack.pop()
            checkpoint = getattr(self._transfer, "checkpoint", None)
            if checkpoint:
                checkpoint()
            with os.scandir(current) as entries:
                for entry in entries:
                    stat = entry.stat(follow_symlinks=False)
                    result[os.path.relpath(entry.path, root)] = (
                        stat.st_dev, stat.st_ino, stat.st_mode, stat.st_size, stat.st_mtime_ns,
                    )
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
        return result

    @staticmethod
    def _atomic_json(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".tmp-{uuid.uuid4().hex}")
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _write_header(self, task_id, header):
        self._atomic_json(self._task_root(task_id) / "task.json", {k: v for k, v in header.items() if k != "items"})
        self._summary_cache.pop(task_id, None)

    def _write_item(self, task_id, item):
        token = self._validate_token(item["recovery_id"], "恢复 ID")
        serialized = json.dumps(item, ensure_ascii=False, sort_keys=True)
        key = (task_id, token)
        if self._serialized_items.get(key) == serialized:
            return
        self._atomic_json(self._task_root(task_id) / "entries" / f"{token}.json", item)
        self._serialized_items[key] = serialized
        self._serialized_items.move_to_end(key)
        while len(self._serialized_items) > 2048:
            self._serialized_items.popitem(last=False)
        self._summary_cache.pop(task_id, None)

    def _write_restore_intent(self, task_id, item):
        self._write_item(task_id, item)
        fsync_directory(self._task_root(task_id) / "entries")

    def _ensure_store(self, task_id):
        header_path = self._task_root(task_id) / "task.json"
        if header_path.exists():
            header = json.loads(header_path.read_text(encoding="utf-8"))
            if header.get("task_id") != task_id or header.get("version") != 2:
                raise FilterRecoveryError("恢复区任务元信息无效")
            return header
        legacy_path = self._manifest_path(task_id)
        legacy = json.loads(legacy_path.read_text(encoding="utf-8")) if legacy_path.exists() else {}
        if legacy and (legacy.get("task_id") != task_id or not isinstance(legacy.get("items"), list)):
            raise FilterRecoveryError("旧恢复清单格式无效，未迁移")
        header = {"version": 2, "task_id": task_id, "active_batch": "legacy",
                  "target": legacy.get("target", {}),
                  "batches": {"legacy": {"target": legacy.get("target", {})}}}
        for item in legacy.get("items", []):
            item = {**item, "batch_id": "legacy"}
            self._write_item(task_id, item)
            saved = json.loads((self._task_root(task_id) / "entries" / f"{item['recovery_id']}.json").read_text(encoding="utf-8"))
            if saved != item:
                raise FilterRecoveryError("旧恢复清单迁移校验失败")
        # 最后发布 v2 标记；迁移失败仍可按旧清单重试。
        self._write_header(task_id, header)
        return header

    def _reconcile(self, task_id, manifest=None):
        if manifest is None:
            manifest = self._read_manifest(task_id, required=False)
        for item in manifest["items"]:
            if item.get("pending_restore"):
                # 不能仅靠同名目的文件推断归属，保留事务与实际位置供核对。
                if item.get("recovery_status") != "incomplete":
                    item["recovery_status"] = "incomplete"
                    self._write_item(task_id, item)
                continue
            if item.get("recovery_status") != "preparing":
                continue
            payload = self._payload_path(task_id, item)
            staged = payload.parent.with_name(payload.parent.name + ".part") / payload.name
            source = Path(item["source_path"])
            expected = item.get("source_identity")
            if expected and os.path.lexists(source) and not (
                os.path.lexists(staged) or os.path.lexists(payload)
            ):
                # 宿主可能仍在处理已发送的请求；无目标时没有足够证据结案。
                continue
            if expected and os.path.lexists(source):
                item["recovery_status"] = "incomplete"
            elif expected and self._same_capture_identity(payload, expected) and not os.path.lexists(staged):
                fsync_directory(payload.parent.parent)
                item["recovery_status"] = "available"
            elif expected and self._same_capture_identity(staged, expected) and not os.path.lexists(payload.parent):
                fsync_directory(source.parent)
                fsync_directory(staged.parent)
                publish_path(staged.parent, payload.parent)
                fsync_directory(payload.parent.parent)
                item["recovery_status"] = "available"
            elif expected:
                item["recovery_status"] = "incomplete"
            elif payload.exists() and not source.exists():
                item["recovery_status"] = "available"
            elif staged.exists() and not source.exists() and not payload.exists():
                os.replace(staged.parent, payload.parent)
                item["recovery_status"] = "available"
            else:
                item["recovery_status"] = "incomplete"
            self._write_item(task_id, item)

    def _read_manifest(self, task_id: str, *, required: bool = True) -> Dict[str, Any]:
        header_path = self._task_root(task_id) / "task.json"
        if header_path.exists():
            manifest = self._ensure_store(task_id)
            manifest["items"] = [json.loads(path.read_text(encoding="utf-8"))
                                 for path in (self._task_root(task_id) / "entries").glob("*.json")]
            return manifest
        path = self._manifest_path(task_id)
        if not path.exists():
            if required:
                raise FilterRecoveryError("该任务没有可用的过滤恢复数据")
            return {"version": 2, "task_id": task_id, "target": {}, "items": []}
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("task_id") != task_id or not isinstance(payload.get("items"), list):
            raise FilterRecoveryError("过滤恢复清单格式无效")
        return payload

    def _write_manifest(self, task_id: str, manifest: Dict[str, Any]) -> None:
        header = self._ensure_store(task_id)
        header.update({k: v for k, v in manifest.items() if k not in ("items", "version")})
        for item in manifest.get("items", []):
            self._write_item(task_id, item)
        self._write_header(task_id, header)

    @task_exclusive
    def public_summary(self, task_id: str) -> Dict[str, Any]:
        if task_id in self._summary_cache:
            return copy.deepcopy(self._summary_cache[task_id])
        manifest = self._read_manifest(task_id, required=False)
        summary = self._public_summary(manifest)
        self._summary_cache[task_id] = summary
        return copy.deepcopy(summary)

    @staticmethod
    def _public_summary(manifest: Dict[str, Any]) -> Dict[str, Any]:
        items = list(manifest.get("items") or [])
        return {
            "version": _MANIFEST_VERSION,
            "target_ready": bool((manifest.get("target") or {}).get("ready")),
            "available_count": sum(1 for item in items if item.get("recovery_status") == "available"),
            "restored_count": sum(1 for item in items if item.get("recovery_status") == "restored"),
            "batches": manifest.get("batches", {}),
            "incomplete_count": sum(1 for item in items if item.get("recovery_status") in {"preparing", "incomplete"}),
            "pending_restore_count": sum(1 for item in items if item.get("pending_restore")),
            "missing_count": sum(1 for item in items if item.get("recovery_status") == "missing"),
        }

    def _payload_path(self, task_id: str, item: Dict[str, Any]) -> Path:
        recovery_id = self._validate_token(str(item.get("recovery_id") or ""), "恢复 ID")
        name = Path(str(item.get("name") or "")).name
        if not name:
            raise FilterRecoveryError("恢复项文件名无效")
        item_root = (self._payload_root(task_id) / recovery_id).resolve()
        payload = (item_root / name).resolve()
        self._assert_inside(item_root, payload)
        return payload

    def _task_root(self, task_id: str) -> Path:
        task_id = self._validate_token(task_id, "任务 ID")
        root = self.recovery_root()
        task_root = (root / task_id).resolve()
        self._assert_inside(root.resolve(), task_root)
        return task_root

    def _manifest_path(self, task_id: str) -> Path:
        return self._task_root(task_id) / _MANIFEST_NAME

    def _task_lock(self, task_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(task_id, threading.Lock())

    @staticmethod
    def _task_id_from_item_id(item_id: str) -> str:
        normalized = str(item_id or "").strip()
        if not normalized.startswith("engine:"):
            raise FilterRecoveryError("仅解压入库任务支持还原过滤项")
        return FilterRecoveryService._validate_token(normalized.split(":", 1)[1], "任务 ID")

    @staticmethod
    def _validate_token(value: str, label: str) -> str:
        normalized = str(value or "").strip()
        if not normalized or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for char in normalized):
            raise FilterRecoveryError(f"{label}无效")
        return normalized

    @staticmethod
    def _normalize_relative_path(value: str) -> str:
        normalized = str(value or "").replace("\\", "/").strip("/")
        parts = [part for part in normalized.split("/") if part not in {"", "."}]
        if not parts or any(part == ".." for part in parts):
            raise FilterRecoveryError("恢复相对路径无效")
        return "/".join(parts)

    @staticmethod
    def _normalize_optional_relative_path(value: str) -> str:
        normalized = str(value or "").replace("\\", "/").strip("/")
        if not normalized:
            return ""
        return FilterRecoveryService._normalize_relative_path(normalized)

    @staticmethod
    def _assert_inside(root: Path, target: Path) -> None:
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise FilterRecoveryError("恢复路径超出允许范围") from exc

    @staticmethod
    def _path_size(path: Path) -> int:
        if path.is_file():
            return int(path.stat().st_size)
        total = 0
        for root, _, files in os.walk(path):
            for file in files:
                total += int((Path(root) / file).stat().st_size)
        return total

    @staticmethod
    def _remove_path(path: Path, *, missing_ok: bool) -> None:
        if not path.exists():
            if missing_ok:
                return
            raise FileNotFoundError(path)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


_filter_recovery_service: Optional[FilterRecoveryService] = None


def get_filter_recovery_service() -> FilterRecoveryService:
    global _filter_recovery_service
    if _filter_recovery_service is None:
        _filter_recovery_service = FilterRecoveryService()
    return _filter_recovery_service
