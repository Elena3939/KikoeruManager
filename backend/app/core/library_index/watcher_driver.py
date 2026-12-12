"""本地库存 watcher：回调只写 dirty set，后台去抖后生成 reconcile ledger。"""

from __future__ import annotations

import errno
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from watchdog.events import FileSystemEventHandler
from watchdog.events import (
    DirCreatedEvent,
    DirDeletedEvent,
    DirMovedEvent,
    FileClosedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileMovedEvent,
)
from watchdog.observers import Observer

from ..download_temporary_paths import aria2_payload_path, is_download_temporary_file_name
from ..redis_service import get_redis_service
from ._helpers import should_skip_name, should_skip_relative_path
from .mutation_service import get_library_index_mutation_service

logger = logging.getLogger(__name__)

QUIET_SECONDS = 0.75
COMPLETED_QUIET_SECONDS = 0.1
MAX_WAIT_SECONDS = 5.0
MAX_DIRTY_PATHS = 20000
SCRUB_INTERVAL_SECONDS = 300.0
SCRUB_MAX_DIRECTORIES = 200
SCRUB_MAX_SECONDS = 2.0
GENERATION_RECOVERY_DEBOUNCE_SECONDS = 5.0
MAX_WATCH_DEPTH = 2
_WATCHER_EVENT_FILTER = [
    DirCreatedEvent,
    DirDeletedEvent,
    DirMovedEvent,
    FileClosedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileMovedEvent,
]
_INOTIFY_LIMIT_PATHS = {
    "max_user_watches": "/proc/sys/fs/inotify/max_user_watches",
    "max_user_instances": "/proc/sys/fs/inotify/max_user_instances",
}


@dataclass(slots=True)
class _DirtyPath:
    first_at: float
    last_at: float
    completed: bool = False


def _compress_paths(paths: list[str]) -> list[str]:
    candidates = {os.path.normpath(path) for path in paths}
    keys = {os.path.normcase(path) for path in candidates}
    result: list[str] = []
    emitted: set[str] = set()
    for path in sorted(candidates, key=lambda value: (len(value), value.casefold(), value)):
        key = os.path.normcase(path)
        if key in emitted:
            continue
        ancestor = os.path.dirname(key)
        while ancestor and ancestor != key:
            if ancestor in keys:
                break
            key, ancestor = ancestor, os.path.dirname(ancestor)
        else:
            result.append(path)
            emitted.add(os.path.normcase(path))
    return result


def _is_inotify_capacity_error(exc: BaseException) -> bool:
    current: Optional[BaseException] = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, OSError) and current.errno in {
            errno.ENOSPC,
            errno.EMFILE,
            errno.ENFILE,
        }:
            return True
        message = str(current).lower()
        if "inotify" in message and ("limit" in message or "too many open files" in message):
            return True
        current = current.__cause__ or current.__context__
    return False


def _read_inotify_limits() -> dict[str, Optional[int]]:
    limits: dict[str, Optional[int]] = {}
    for name, path in _INOTIFY_LIMIT_PATHS.items():
        try:
            with open(path, "r", encoding="ascii") as file:
                limits[name] = int(file.read().strip())
        except (OSError, TypeError, ValueError):
            limits[name] = None
    return limits


class _InventoryEventHandler(FileSystemEventHandler):
    def __init__(self, owner: "LibraryIndexWatcherDriver", library_id: str, root_path: str) -> None:
        super().__init__()
        self.owner = owner
        self.library_id = library_id
        self.root_path = root_path

    def on_any_event(self, event) -> None:
        event_type = getattr(event, "event_type", "")
        if event_type in {"opened", "closed_no_write"}:
            return
        # watchdog 为目录创建/移动合成后代事件；父目录事件已覆盖整棵子树。
        if getattr(event, "is_synthetic", False) and getattr(event, "event_type", "") in {
            "created", "moved",
        }:
            return
        # 子项创建、删除、移动会附带父目录 modified；递归监听已收到子项事件，
        # 不能再把父目录归并成 subtree，否则移动一个作品会重扫整个社团。
        if (
            getattr(event, "event_type", "") == "modified"
            and getattr(event, "is_directory", False)
        ):
            return
        is_directory = getattr(event, "is_directory", False)
        source = getattr(event, "src_path", None)
        target = getattr(event, "dest_path", None)
        completed = event_type == "closed" or (event_type == "moved" and bool(source and target))
        paths = [source, target]
        if not is_directory and event_type == "deleted" and source:
            if payload := aria2_payload_path(str(source)):
                paths.append(payload)
                completed = True
        for path in paths:
            if path and (is_directory or not is_download_temporary_file_name(os.path.basename(path))):
                self.owner.mark_dirty(
                    self.library_id,
                    self.root_path,
                    str(path),
                    coalesce=not is_directory,
                    completed=completed,
                )

    def on_error(self, _event) -> None:
        self.owner.request_generation_recovery(
            self.library_id,
            self.root_path,
            reason="watcher_error",
        )


class LibraryIndexWatcherDriver:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._startup_thread: Optional[threading.Thread] = None
        self._startup_done = threading.Event()
        self._startup_done.set()
        self._startup_state = "stopped"
        self._dirty: dict[str, dict[str, _DirtyPath]] = {}
        self._roots: dict[str, str] = {}
        self._observers: list[Observer] = []
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._overflow_count = 0
        self._dispatched_count = 0
        self._scrubbed_directories = 0
        self._scrub_elapsed_ms = 0
        self._scrub_cursor: dict[str, int] = {}
        self._scrub_signatures: dict[tuple[str, str], tuple] = {}
        self._generation_recovery_requested: dict[str, tuple[str, float]] = {}
        self._generation_recovery_running: set[str] = set()
        self._generation_recovery_count = 0
        self._watcher_mode = "stopped"
        self._last_start_error: Optional[str] = None
        self._last_start_errno: Optional[int] = None
        self._inotify_limits = _read_inotify_limits()

    def start(self, *, background: bool = False) -> None:
        with self._lifecycle_lock:
            if not self._startup_done.is_set() or (self._thread and self._thread.is_alive()):
                return
            self._stop_event.clear()
            self._startup_done.clear()
            self._startup_state = "starting"
            if background:
                self._startup_thread = threading.Thread(
                    target=self._initialize_background,
                    name="library-index-watcher-startup",
                    daemon=True,
                )
                try:
                    self._startup_thread.start()
                except Exception as exc:
                    self._startup_state = "failed"
                    self._watcher_mode = "start_failed"
                    self._last_start_error = str(exc)
                    self._last_start_errno = getattr(exc, "errno", None)
                    self._startup_done.set()
                    raise
                return
        self._initialize()

    def _initialize_background(self) -> None:
        try:
            self._initialize()
        except Exception:
            logger.exception("[索引 watcher] 后台初始化失败")

    def _initialize(self) -> None:
        try:
            self._initialize_observers()
        except Exception as exc:
            self._stop_observers(self._observers)
            self._observers = []
            self._startup_state = "failed" if not self._stop_event.is_set() else "stopped"
            self._watcher_mode = "start_failed" if not self._stop_event.is_set() else "stopped"
            self._last_start_error = str(exc)
            self._last_start_errno = getattr(exc, "errno", None)
            raise
        finally:
            self._startup_done.set()

    def _initialize_observers(self) -> None:
        from ..library_manager import get_library_manager

        self._watcher_mode = "watchdog"
        self._last_start_error = None
        self._last_start_errno = None
        self._inotify_limits = _read_inotify_limits()
        with self._lock:
            self._roots.clear()
        manager = get_library_manager()
        observers: list[Observer] = []
        try:
            for item in manager.list_libraries():
                if self._stop_event.is_set():
                    break
                if str(item.get("type") or "") != "local":
                    continue
                library_id = str(item.get("id") or "")
                root_path = os.path.abspath(str(item.get("root_path") or item.get("path") or ""))
                if not library_id or not os.path.isdir(root_path):
                    continue
                with self._lock:
                    self._roots[library_id] = root_path
                self._restore_redis_dirty(library_id, root_path)
                if self._stop_event.is_set():
                    break
                observer = Observer()
                handler = _InventoryEventHandler(self, library_id, root_path)
                # 一个库存只创建一个 inotify emitter；逐目录 schedule 会为每个目录
                # 创建独立 inotify 实例，目录多时会直接撞上 max_user_instances。
                observers.append(observer)
                observer.schedule(
                    handler,
                    root_path,
                    recursive=True,
                    event_filter=_WATCHER_EVENT_FILTER,
                )
                observer.start()
        except Exception as exc:
            self._stop_observers(observers)
            if not _is_inotify_capacity_error(exc):
                self._watcher_mode = "start_failed"
                self._last_start_error = str(exc)
                self._last_start_errno = getattr(exc, "errno", None)
                raise
            self._watcher_mode = "inotify_limit"
            self._last_start_error = str(exc)
            self._last_start_errno = getattr(exc, "errno", None)
            logger.error(
                "[索引 watcher] inotify 容量不足，已关闭实时 observer 并降级为轻量巡检: "
                "errno=%s limits=%s error=%s",
                self._last_start_errno,
                self._inotify_limits,
                self._last_start_error,
            )
            observers = []
        with self._lifecycle_lock:
            cancelled = self._stop_event.is_set()
            if not cancelled:
                self._observers = observers
                self._thread = threading.Thread(
                    target=self._run,
                    name="library-index-watcher-dispatch",
                    daemon=True,
                )
                self._thread.start()
                self._startup_state = "ready"
        if cancelled:
            # observer.start 可能仍在系统调用内；它返回后必须回收，不能重新发布。
            self._stop_observers(observers)
            self._watcher_mode = "stopped"
            self._startup_state = "stopped"
            return
        logger.info(
            "[索引 watcher] 已启动 mode=%s local_libraries=%s observed_libraries=%s",
            self._watcher_mode,
            len(self._observers),
            len(self._roots),
        )

    @staticmethod
    def _stop_observers(observers: list[Observer], timeout: float = 5.0) -> None:
        for observer in observers:
            try:
                observer.stop()
            except Exception:
                logger.debug("[索引 watcher] observer.stop 失败", exc_info=True)
        for observer in observers:
            try:
                observer.join(timeout=max(0.1, timeout))
            except Exception:
                logger.debug("[索引 watcher] observer.join 失败", exc_info=True)

    def stop(self, timeout: float = 5.0) -> None:
        with self._lifecycle_lock:
            self._stop_event.set()
            self._wake_event.set()
            self._startup_state = "stopping"
            observers = self._observers
            self._observers = []
            thread = self._thread
        self._stop_observers(observers, timeout=timeout)
        self._startup_done.wait(timeout=max(0.1, timeout))
        if thread and thread.is_alive():
            thread.join(timeout=max(0.1, timeout))
        with self._lifecycle_lock:
            if self._stop_event.is_set() and self._startup_done.is_set() and not (thread and thread.is_alive()):
                self._watcher_mode = "stopped"
                self._startup_state = "stopped"

    @staticmethod
    def _iter_shallow_directories(root_path: str) -> list[str]:
        result = [root_path]
        frontier = [root_path]
        for _depth in range(MAX_WATCH_DEPTH):
            next_frontier: list[str] = []
            for parent in frontier:
                try:
                    children = [
                        entry.path
                        for entry in os.scandir(parent)
                        if not should_skip_name(entry.name) and entry.is_dir(follow_symlinks=False)
                    ]
                except OSError:
                    continue
                result.extend(children)
                next_frontier.extend(children)
            frontier = next_frontier
            if not frontier:
                break
        return result

    @staticmethod
    def _coalesce_event_path(root_path: str, absolute_path: str) -> str:
        """保留事件的真实范围；同批重复及父子路径由 _compress_paths 合并。"""
        return os.path.abspath(absolute_path)

    @staticmethod
    def _is_hidden_dirty_path(relative_path: str, absolute_path: str) -> bool:
        if should_skip_relative_path(relative_path):
            return True
        if not is_download_temporary_file_name(os.path.basename(absolute_path)):
            return False
        if os.path.isdir(absolute_path):
            return False
        if os.path.lexists(absolute_path):
            return True
        return False

    @classmethod
    def _filter_hidden_dirty_paths(
        cls,
        library_id: str,
        root_path: str,
        relative_absolute_pairs: list[tuple[str, str]],
    ) -> tuple[list[tuple[str, str]], list[str]]:
        visible = []
        hidden = []
        missing_suffix_paths = []
        for relative_path, absolute_path in relative_absolute_pairs:
            if cls._is_hidden_dirty_path(relative_path, absolute_path):
                hidden.append(relative_path)
            elif (
                not os.path.lexists(absolute_path)
                and is_download_temporary_file_name(os.path.basename(absolute_path))
            ):
                missing_suffix_paths.append((relative_path, absolute_path))
            else:
                visible.append((relative_path, absolute_path))
        if not missing_suffix_paths:
            return visible, hidden

        try:
            from .snapshot_store import get_snapshot_store

            indexed_entries = get_snapshot_store().get_entries(
                library_id,
                [relative_path for relative_path, _absolute_path in missing_suffix_paths],
            )
        except Exception:
            logger.debug("[索引 watcher] 批量核对历史后缀目录失败", exc_info=True)
            indexed_entries = None
        for relative_path, absolute_path in missing_suffix_paths:
            indexed = indexed_entries.get(relative_path) if indexed_entries is not None else None
            if indexed is not None and indexed.entry_type == "dir":
                visible.append((relative_path, absolute_path))
            elif indexed_entries is not None:
                hidden.append(relative_path)
            else:
                # 存储暂时不可读时保留提示，之后重试，避免静默丢失删除 reconcile。
                visible.append((relative_path, absolute_path))
        return visible, hidden

    def _restore_redis_dirty(self, library_id: str, root_path: str) -> None:
        try:
            rows = get_redis_service().read_library_index_dirty_paths_sync(library_id)
        except Exception:
            logger.debug("[索引 watcher] Redis dirty 启动恢复失败", exc_info=True)
            return
        if not rows:
            return
        now = time.monotonic()
        candidates = []
        for relative_path, _score in rows:
            normalized_relative = str(relative_path or "").strip().replace("\\", "/").strip("/")
            if any(part == ".." for part in normalized_relative.split("/")):
                continue
            absolute_path = os.path.abspath(os.path.join(root_path, *normalized_relative.split("/")))
            try:
                if os.path.normcase(os.path.commonpath([root_path, absolute_path])) != os.path.normcase(root_path):
                    continue
            except Exception:
                logger.debug("[索引 watcher] 无法判定恢复路径，保留待核对", exc_info=True)
            candidates.append((normalized_relative, absolute_path))
        visible, hidden = self._filter_hidden_dirty_paths(library_id, root_path, candidates)
        with self._lock:
            bucket = self._dirty.setdefault(library_id, {})
            for _relative_path, absolute_path in visible:
                bucket.setdefault(absolute_path, _DirtyPath(first_at=now, last_at=now))
            self._roots[library_id] = root_path
        if hidden:
            # 各自使用恢复时读到的 score，避免删除并发写入的较新提示。
            scores_by_path = {
                str(path or "").strip().replace("\\", "/").strip("/"): score
                for path, score in rows
            }
            for relative_path in hidden:
                try:
                    get_redis_service().remove_library_index_dirty_paths_sync(
                        library_id,
                        [relative_path],
                        max_score_ms=scores_by_path.get(relative_path),
                    )
                except Exception:
                    logger.debug("[索引 watcher] 清理历史临时 dirty 失败", exc_info=True)

    def mark_dirty(
        self,
        library_id: str,
        root_path: str,
        absolute_path: str,
        *,
        coalesce: bool = False,
        completed: bool = False,
    ) -> None:
        """watchdog 回调入口：不 stat、不扫盘、不触碰数据库。"""
        relative_path = ""
        try:
            normalized = os.path.abspath(absolute_path)
            if os.path.normcase(os.path.commonpath([root_path, normalized])) != os.path.normcase(root_path):
                return
        except ValueError:
            return
        if os.path.normcase(normalized) == os.path.normcase(root_path):
            self.request_generation_recovery(
                library_id,
                root_path,
                reason="root_structure_changed",
            )
            return
        try:
            relative_path = os.path.relpath(normalized, root_path).replace("\\", "/")
            if relative_path == ".":
                relative_path = ""
            if should_skip_relative_path(relative_path):
                return
            if get_library_index_mutation_service().should_suppress_watcher(
                library_id,
                relative_path,
            ):
                return
        except Exception:
            logger.debug("[索引 watcher] prepared scope 判定失败", exc_info=True)
        # 先按真实路径识别应用自身的变更，再合并外部文件事件；
        # 目录事件保留实际子树，避免遮罩和重扫无关兄弟目录。
        if coalesce:
            normalized = self._coalesce_event_path(root_path, normalized)
            relative_path = os.path.relpath(normalized, root_path).replace("\\", "/")
        now = time.monotonic()
        overflowed = False
        with self._lock:
            bucket = self._dirty.setdefault(library_id, {})
            if normalized not in bucket and len(bucket) >= MAX_DIRTY_PATHS:
                bucket.clear()
                self._overflow_count += 1
                overflowed = True
            else:
                row = bucket.get(normalized)
                if row is None:
                    bucket[normalized] = _DirtyPath(first_at=now, last_at=now, completed=completed)
                else:
                    row.last_at = now
                    row.completed = completed
            self._roots[library_id] = root_path
        try:
            redis = get_redis_service()
            if overflowed:
                self.request_generation_recovery(
                    library_id,
                    root_path,
                    reason="dirty_overflow",
                )
            else:
                redis.upsert_library_index_dirty_paths_sync(
                    library_id,
                    [relative_path],
                    score_ms=time.time() * 1000,
                )
        except Exception:
            logger.debug("[索引 watcher] Redis dirty 热提示失败", exc_info=True)
        self._wake_event.set()

    def request_generation_recovery(
        self,
        library_id: str,
        root_path: str,
        *,
        reason: str,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            self._roots[library_id] = root_path
            self._dirty.pop(library_id, None)
            current = self._generation_recovery_requested.get(library_id)
            first_at = current[1] if current else now
            self._generation_recovery_requested[library_id] = (
                str(reason or "watcher"),
                first_at,
            )
        try:
            get_redis_service().remove_library_index_dirty_paths_sync(
                library_id,
                [""],
                include_descendants=True,
            )
        except Exception:
            logger.debug("[索引 watcher] recovery 清理 Redis dirty 失败", exc_info=True)
        self._wake_event.set()

    def _take_generation_recoveries(self) -> list[tuple[str, str, str]]:
        now = time.monotonic()
        selected: list[tuple[str, str, str]] = []
        with self._lock:
            for library_id, (reason, first_at) in list(
                self._generation_recovery_requested.items()
            ):
                if library_id in self._generation_recovery_running:
                    continue
                if now - first_at < GENERATION_RECOVERY_DEBOUNCE_SECONDS:
                    continue
                root_path = self._roots.get(library_id)
                if not root_path:
                    self._generation_recovery_requested.pop(library_id, None)
                    continue
                self._generation_recovery_requested.pop(library_id, None)
                self._generation_recovery_running.add(library_id)
                selected.append((library_id, root_path, reason))
        return selected

    def _start_generation_recovery(
        self,
        library_id: str,
        root_path: str,
        reason: str,
    ) -> None:
        def run() -> None:
            try:
                from .service import get_library_index_service

                get_library_index_service().rebuild_local_generation(
                    library_id,
                    root_path,
                )
                self._generation_recovery_count += 1
                logger.info(
                    "[索引 watcher] generation recovery 完成 library=%s reason=%s",
                    library_id,
                    reason,
                )
            except Exception:
                logger.exception(
                    "[索引 watcher] generation recovery 失败 library=%s reason=%s",
                    library_id,
                    reason,
                )
                with self._lock:
                    self._generation_recovery_requested[library_id] = (
                        reason,
                        time.monotonic(),
                    )
            finally:
                with self._lock:
                    self._generation_recovery_running.discard(library_id)
                self._wake_event.set()

        threading.Thread(
            target=run,
            name=f"library-index-generation-recovery-{library_id}",
            daemon=True,
        ).start()

    def _requeue(self, library_id: str, absolute_paths: list[str]) -> None:
        now = time.monotonic()
        root_path = self._roots.get(library_id)
        if root_path:
            visible_paths = []
            for path in absolute_paths:
                try:
                    relative = os.path.relpath(path, root_path)
                except ValueError:
                    continue
                if not should_skip_relative_path(relative):
                    visible_paths.append(path)
            absolute_paths = visible_paths
        with self._lock:
            bucket = self._dirty.setdefault(library_id, {})
            for absolute_path in absolute_paths:
                row = bucket.get(absolute_path)
                if row is None:
                    bucket[absolute_path] = _DirtyPath(first_at=now, last_at=now)
                else:
                    row.last_at = now
                    row.completed = False
        if root_path:
            relative_paths = []
            for absolute_path in absolute_paths:
                try:
                    relative_path = os.path.relpath(absolute_path, root_path).replace("\\", "/")
                except ValueError:
                    continue
                relative_paths.append("" if relative_path == "." else relative_path)
            if relative_paths:
                try:
                    get_redis_service().upsert_library_index_dirty_paths_sync(
                        library_id,
                        relative_paths,
                        score_ms=time.time() * 1000,
                    )
                except Exception:
                    logger.debug("[索引 watcher] 重试写入 Redis dirty 失败", exc_info=True)
        self._wake_event.set()

    def _take_due(self) -> dict[str, list[str]]:
        now = time.monotonic()
        due: dict[str, list[str]] = {}
        with self._lock:
            for library_id, bucket in list(self._dirty.items()):
                selected = [
                    path
                    for path, row in bucket.items()
                    if now - row.last_at >= (
                        COMPLETED_QUIET_SECONDS if row.completed else QUIET_SECONDS
                    ) or now - row.first_at >= MAX_WAIT_SECONDS
                ]
                if not selected:
                    continue
                for path in selected:
                    bucket.pop(path, None)
                if not bucket:
                    self._dirty.pop(library_id, None)
                due[library_id] = selected
        return {library_id: _compress_paths(paths) for library_id, paths in due.items()}

    def _next_flush_delay(self) -> float:
        now = time.monotonic()
        with self._lock:
            deadline = min((
                min(
                    row.first_at + MAX_WAIT_SECONDS,
                    row.last_at + (COMPLETED_QUIET_SECONDS if row.completed else QUIET_SECONDS),
                )
                for bucket in self._dirty.values() for row in bucket.values()
            ), default=now + 0.25)
        return max(0.0, min(0.25, deadline - now))

    def _dispatch(
        self, library_id: str, absolute_paths: list[str], *, dispatch_cutoff_ms: Optional[float] = None,
    ) -> None:
        if dispatch_cutoff_ms is None:
            dispatch_cutoff_ms = time.time() * 1000
        root_path = self._roots.get(library_id)
        if not root_path:
            return
        effects = []
        candidates = []
        for absolute_path in absolute_paths:
            try:
                relative_path = os.path.relpath(absolute_path, root_path).replace("\\", "/")
            except ValueError:
                continue
            if relative_path == ".":
                relative_path = ""
            candidates.append((relative_path, absolute_path))
        visible, hidden = self._filter_hidden_dirty_paths(library_id, root_path, candidates)
        if hidden:
            try:
                get_redis_service().remove_library_index_dirty_paths_sync(
                    library_id,
                    hidden,
                    include_descendants=True,
                    max_score_ms=dispatch_cutoff_ms,
                )
            except Exception:
                logger.debug("[索引 watcher] 清理历史内部路径失败", exc_info=True)
        for relative_path, absolute_path in visible:
            effects.append({
                "kind": "reconcile",
                "relative_path": relative_path,
                "scope": "subtree" if os.path.isdir(absolute_path) or not os.path.exists(absolute_path) else "exact",
            })
        if not effects:
            return
        service = get_library_index_mutation_service()
        idempotency_key = f"watcher:{library_id}:{uuid.uuid4()}"
        prepared = service.prepare(
            kind="watcher_reconcile",
            effects_by_library={library_id: effects},
            idempotency_key=idempotency_key,
        )
        try:
            service.mark_filesystem_started(prepared.operation_id)
            service.finalize(
                prepared.operation_id,
                actual_effects_by_library={library_id: effects},
                actual_result={"source": "watcher", "path_count": len(effects)},
            )
        except Exception as exc:
            try:
                service.mark_reconcile_required(prepared.operation_id, exc)
            except Exception:
                logger.debug("[索引 watcher] 标记 reconcile_required 失败", exc_info=True)
            raise
        relative_paths = [str(effect["relative_path"] or "") for effect in effects]
        try:
            if relative_paths:
                get_redis_service().remove_library_index_dirty_paths_sync(
                    library_id,
                    relative_paths,
                    include_descendants=True,
                    max_score_ms=dispatch_cutoff_ms,
                )
        except Exception:
            logger.debug("[索引 watcher] Redis dirty 清理失败", exc_info=True)
        self._dispatched_count += len(effects)

    def _run(self) -> None:
        next_scrub_at = time.monotonic() + SCRUB_INTERVAL_SECONDS
        while not self._stop_event.is_set():
            self._wake_event.wait(self._next_flush_delay())
            self._wake_event.clear()
            for library_id, root_path, reason in self._take_generation_recoveries():
                self._start_generation_recovery(library_id, root_path, reason)
            dispatch_cutoff_ms = time.time() * 1000
            for library_id, paths in self._take_due().items():
                try:
                    self._dispatch(library_id, paths, dispatch_cutoff_ms=dispatch_cutoff_ms)
                except Exception:
                    logger.exception("[索引 watcher] reconcile 入账失败 library=%s", library_id)
                    self._requeue(library_id, paths)
            if self._watcher_mode == "inotify_limit" and time.monotonic() >= next_scrub_at:
                try:
                    self._scrub_once()
                except Exception:
                    logger.exception("[索引 watcher] 低优先级巡检失败")
                next_scrub_at = time.monotonic() + SCRUB_INTERVAL_SECONDS

    @staticmethod
    def _direct_signature(
        directory: str,
        *,
        ignore_directory_stats: bool = False,
    ) -> tuple:
        rows = []
        with os.scandir(directory) as iterator:
            for entry in iterator:
                if should_skip_name(entry.name):
                    continue
                try:
                    stat_result = entry.stat(follow_symlinks=False)
                    is_dir = bool(entry.is_dir(follow_symlinks=False))
                    if not is_dir and is_download_temporary_file_name(entry.name):
                        continue
                    rows.append((
                        entry.name,
                        is_dir,
                        None if is_dir and ignore_directory_stats else int(stat_result.st_size or 0),
                        None if is_dir and ignore_directory_stats else int(stat_result.st_mtime_ns or 0),
                        int(getattr(stat_result, "st_dev", 0) or 0),
                        int(getattr(stat_result, "st_ino", 0) or 0),
                    ))
                except OSError:
                    rows.append((entry.name, None, None, None, None, None))
        return tuple(sorted(rows, key=lambda item: str(item[0]).casefold()))

    def _scrub_once(self) -> None:
        started = time.monotonic()
        visited = 0
        for library_id, root_path in sorted(self._roots.items()):
            if visited >= SCRUB_MAX_DIRECTORIES or time.monotonic() - started >= SCRUB_MAX_SECONDS:
                break
            try:
                directories = self._iter_shallow_directories(root_path)
            except OSError:
                self.request_generation_recovery(
                    library_id,
                    root_path,
                    reason="root_scan_error",
                )
                continue
            cursor = int(self._scrub_cursor.get(library_id, 0) or 0) % max(len(directories), 1)
            for offset in range(len(directories)):
                if visited >= SCRUB_MAX_DIRECTORIES or time.monotonic() - started >= SCRUB_MAX_SECONDS:
                    self._scrub_cursor[library_id] = (cursor + offset) % len(directories)
                    break
                directory = directories[(cursor + offset) % len(directories)]
                visited += 1
                key = (library_id, os.path.normcase(directory))
                try:
                    signature = self._direct_signature(
                        directory,
                        ignore_directory_stats=(
                            os.path.normcase(directory) == os.path.normcase(root_path)
                        ),
                    )
                except OSError:
                    signature = ()
                previous = self._scrub_signatures.get(key)
                self._scrub_signatures[key] = signature
                if previous is not None and previous != signature:
                    self.mark_dirty(library_id, root_path, directory)
            else:
                self._scrub_cursor[library_id] = 0
        self._scrubbed_directories += visited
        self._scrub_elapsed_ms = int((time.monotonic() - started) * 1000)

    def diagnostics(self) -> dict[str, object]:
        with self._lock:
            dirty = {library_id: len(paths) for library_id, paths in self._dirty.items()}
            observed_libraries = sorted(self._roots)
            recovery_running = sorted(self._generation_recovery_running)
            recovery_pending = sorted(self._generation_recovery_requested)
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "watcher_mode": self._watcher_mode,
            "startup_state": self._startup_state,
            "live_events_available": bool(self._observers),
            "scrub_fallback_running": bool(
                self._watcher_mode == "inotify_limit"
                and self._thread
                and self._thread.is_alive()
            ),
            "start_error": self._last_start_error,
            "start_errno": self._last_start_errno,
            "inotify_limits": dict(self._inotify_limits),
            "observed_libraries": observed_libraries,
            "dirty_paths": dirty,
            "overflow_count": self._overflow_count,
            "generation_recovery_count": self._generation_recovery_count,
            "generation_recovery_running": recovery_running,
            "generation_recovery_pending": recovery_pending,
            "dispatched_count": self._dispatched_count,
            "scrubbed_directories": self._scrubbed_directories,
            "last_scrub_elapsed_ms": self._scrub_elapsed_ms,
        }


_watcher_driver: Optional[LibraryIndexWatcherDriver] = None
_watcher_lock = threading.Lock()


def get_library_index_watcher_driver() -> LibraryIndexWatcherDriver:
    global _watcher_driver
    if _watcher_driver is None:
        with _watcher_lock:
            if _watcher_driver is None:
                _watcher_driver = LibraryIndexWatcherDriver()
    return _watcher_driver


def start_library_index_watcher_driver() -> None:
    get_library_index_watcher_driver().start(background=True)


def stop_library_index_watcher_driver() -> None:
    driver = _watcher_driver
    if driver is not None:
        driver.stop()
