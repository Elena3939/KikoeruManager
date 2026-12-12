from __future__ import annotations

import asyncio
import logging
import re
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from sqlalchemy import any_, bindparam, or_, text
from sqlalchemy.dialects.postgresql import ARRAY, insert as pg_insert
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from ..config.settings import BonusProbeConfig, get_config
from .release_dates import is_unreleased
from ..models.database import (
    CircleCatalog,
    CircleExternalIdentity,
    CircleWork,
    DLsiteBonusProbeCache,
    DLsiteBonusProbeDate,
    DLsiteBonusOriginalProbeState,
    DLsiteBonusProbeHitIndex,
    engine,
    SessionLocal,
    WorkCanonicalLink,
    WorkMetadata,
)
from .dlsite_service import (
    DLsiteProductProbeFeature,
    get_dlsite_service,
    normalize_product_probe_feature_classification,
)
from .resource_budget_service import get_resource_budget_service
from .circle_image_cache_service import get_circle_image_cache_service
from . import dlsite_edition_bonus as edition_bonus

logger = logging.getLogger(__name__)
_POSTGRES_BIGINT_MAX = 9223372036854775807


class DLsiteBonusProbeService:
    """DLsite 官方数据源隐藏特典探测服务。"""

    DEFAULT_GAP_LIMIT = 500
    DEFAULT_EDGE_WINDOW = 80
    DEFAULT_CIRCLE_EDGE_WINDOW = 2000
    DEFAULT_DATE_RANGE_LIMIT = 80000
    DEFAULT_BATCH_SIZE = 100
    DEFAULT_CONCURRENCY = 1
    DEFAULT_MAX_DATE_WORKERS = 6
    DEFAULT_PRODUCT_INFO_CONCURRENCY = 6
    DEFAULT_CACHE_LOOKUP_BATCH_SIZE = 1000
    DEFAULT_CACHE_WRITE_BATCH_SIZE = 100
    PROBE_STRATEGY_VERSION = "date-range-v6"

    def __init__(self) -> None:
        self.dlsite_service = get_dlsite_service()
        self._active_probe_rjcodes: set[str] = set()
        self._active_probe_lock = asyncio.Lock()
        self._active_job_semaphore: Optional[asyncio.Semaphore] = None
        self._active_job_limit = 0
        self._cache_flush_task: Optional[asyncio.Task] = None
        self._cache_flush_stop_event: Optional[asyncio.Event] = None

    def _bonus_probe_config(self) -> BonusProbeConfig:
        try:
            return getattr(get_config(), "bonus_probe", BonusProbeConfig()) or BonusProbeConfig()
        except Exception:
            return BonusProbeConfig()

    def resolve_probe_runtime_limits(
        self,
        *,
        mode: str = "normal",
        batch_size: Optional[int] = None,
        concurrency: Optional[int] = None,
    ) -> Dict[str, int]:
        cfg = self._bonus_probe_config()
        mode_key = str(mode or "normal").strip().lower() or "normal"
        if mode_key == "deep":
            default_batch_size = int(cfg.deep_batch_size)
            default_concurrency = int(cfg.deep_concurrency)
        elif mode_key == "new_release":
            default_batch_size = int(cfg.new_release_batch_size)
            default_concurrency = int(cfg.new_release_concurrency)
        else:
            default_batch_size = int(cfg.normal_batch_size)
            default_concurrency = int(cfg.normal_concurrency)
        max_concurrency = min(max(1, int(cfg.max_concurrency or self.DEFAULT_MAX_DATE_WORKERS)), self.DEFAULT_MAX_DATE_WORKERS)
        # 特典探测的日期 worker 会在网络请求前后并行执行缓存查询、批量写回和状态落库。
        # 生产环境可能把连接池调得很小；如果仍按 HTTP 并发运行，会把安全网关等普通请求
        # 一起挤进 QueuePool，最终触发 QueuePool timeout。保留两个连接给普通 API 和 dirty
        # buffer flush，只有低容量连接池才降低日期 worker 并发，默认 10+20 不受影响。
        try:
            pool = getattr(engine, "pool", None)
            pool_capacity = int(pool.size()) + int(pool._max_overflow) if pool is not None else 0
        except Exception:
            pool_capacity = 0
        if pool_capacity > 0:
            reserved_connections = 2
            db_worker_limit = max(1, pool_capacity - reserved_connections)
            if db_worker_limit < max_concurrency:
                logger.warning(
                    "[DLsite特典探测] 按数据库连接池容量限制日期并发: pool_capacity=%s reserved=%s configured=%s effective=%s",
                    pool_capacity,
                    reserved_connections,
                    max_concurrency,
                    db_worker_limit,
                )
                max_concurrency = db_worker_limit
        date_concurrency = min(max(1, int(concurrency or default_concurrency)), max_concurrency)
        return {
            "batch_size": min(max(1, int(batch_size or default_batch_size)), int(cfg.max_batch_size)),
            "concurrency": date_concurrency,
            "product_info_concurrency": self._product_info_concurrency_for_workers(date_concurrency),
            "max_active_jobs": max(1, int(cfg.max_active_jobs or 1)),
            "cache_lookup_batch_size": min(
                max(100, int(cfg.cache_lookup_batch_size or self.DEFAULT_CACHE_LOOKUP_BATCH_SIZE)),
                3000,
            ),
            "cache_write_batch_size": min(
                max(20, int(cfg.cache_write_batch_size or self.DEFAULT_CACHE_WRITE_BATCH_SIZE)),
                self.DEFAULT_CACHE_WRITE_BATCH_SIZE,
            ),
        }

    def _cache_lookup_batch_size(self) -> int:
        return int(self.resolve_probe_runtime_limits()["cache_lookup_batch_size"])

    def _cache_write_batch_size(self) -> int:
        return int(self.resolve_probe_runtime_limits()["cache_write_batch_size"])

    def _product_info_total_concurrency(self) -> int:
        cfg = self._bonus_probe_config()
        return max(1, min(int(getattr(cfg, "product_info_total_concurrency", self.DEFAULT_PRODUCT_INFO_CONCURRENCY) or 1), 12))

    def _product_info_concurrency_for_workers(self, worker_count: int) -> int:
        total_concurrency = self._product_info_total_concurrency()
        workers = max(1, int(worker_count or 1))
        return max(1, min(total_concurrency, (total_concurrency + workers - 1) // workers))

    def _active_job_slot(self) -> asyncio.Semaphore:
        max_active_jobs = int(self.resolve_probe_runtime_limits()["max_active_jobs"])
        semaphore = getattr(self, "_active_job_semaphore", None)
        if semaphore is None or int(getattr(self, "_active_job_limit", 0) or 0) != max_active_jobs:
            semaphore = asyncio.Semaphore(max_active_jobs)
            self._active_job_semaphore = semaphore
            self._active_job_limit = max_active_jobs
        return semaphore

    @asynccontextmanager
    async def _acquire_active_job_slot(self, job_id: str = ""):
        semaphore = self._active_job_slot()
        await semaphore.acquire()
        try:
            yield
        finally:
            semaphore.release()

    def normalize_rjcode(self, value: Any) -> str:
        text = str(value or "").strip().upper()
        match = re.search(r"RJ(\d{6}|\d{8})(?!\d)", text, re.IGNORECASE)
        return f"RJ{match.group(1)}" if match else text

    def normalize_date(self, value: Any) -> str:
        return self.dlsite_service._normalize_date_text(value)

    def _full_release_date(self, value: Any) -> str:
        normalized = str(self.normalize_date(value) or "").strip()
        return normalized if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", normalized) else ""

    def _persist_precise_release_dates(
        self,
        *,
        rjcodes: Sequence[str],
        maker_id: str,
        release_date: str,
        circle_id: str = "",
    ) -> None:
        normalized_date = self._full_release_date(release_date)
        normalized_rjcodes = self._dedupe(rjcodes)
        normalized_maker = str(maker_id or "").strip().upper()
        if not normalized_date or not normalized_rjcodes:
            return

        db = SessionLocal()
        try:
            existing_rows = {
                self.normalize_rjcode(row.rjcode): row
                for row in db.query(WorkMetadata)
                .filter(WorkMetadata.rjcode.in_(normalized_rjcodes))
                .all()
            }
            has_changes = False
            changed_rjcodes: List[str] = []
            now = datetime.now()
            for rjcode in normalized_rjcodes:
                row = existing_rows.get(rjcode)
                if row is None:
                    row = WorkMetadata(rjcode=rjcode)
                    db.add(row)
                    has_changes = True
                if normalized_maker and not str(row.maker_id or "").strip():
                    row.maker_id = normalized_maker
                    has_changes = True
                if str(row.release_date or "").strip() != normalized_date:
                    row.release_date = normalized_date
                    row.cached_at = now
                    has_changes = True
                    changed_rjcodes.append(rjcode)
            if has_changes:
                db.commit()
            if changed_rjcodes:
                try:
                    from .circle_completion_service import get_circle_completion_service

                    circle_service = get_circle_completion_service()
                    if circle_id:
                        circle_service.invalidate_completion_view_cache(circle_id)
                    for rjcode in changed_rjcodes:
                        circle_service._metadata_cache.pop(rjcode, None)
                except Exception:
                    logger.debug(
                        "[DLsite特典探测] 精确发售日写回后清理社团补全缓存失败 circle=%s rjcodes=%s",
                        circle_id,
                        changed_rjcodes[:10],
                        exc_info=True,
                    )
        except Exception:
            db.rollback()
            logger.debug(
                "[DLsite特典探测] 写回作品精确发售日失败 maker=%s date=%s rjcodes=%s",
                normalized_maker,
                normalized_date,
                normalized_rjcodes[:10],
                exc_info=True,
            )
        finally:
            db.close()

    def _rj_number(self, rjcode: Any) -> Optional[Tuple[int, int]]:
        normalized = self.normalize_rjcode(rjcode)
        match = re.fullmatch(r"RJ(\d{6}|\d{8})", normalized)
        if not match:
            return None
        digits = match.group(1)
        return int(digits), len(digits)

    def _dedupe(self, values: Iterable[Any]) -> List[str]:
        result: List[str] = []
        seen: set[str] = set()
        for value in values or []:
            normalized = self.normalize_rjcode(value)
            if normalized and normalized not in seen:
                seen.add(normalized)
                result.append(normalized)
        return result

    def _public_original_worknos_from_rows(self, rows: Iterable[CircleWork]) -> List[str]:
        return self._dedupe(
            row.canonical_rjcode
            for row in rows or []
            if not bool(row.is_bonus_work) and row.canonical_rjcode
        )

    def _completed_original_state_map(
        self,
        db,
        circle_id: str,
        rjcodes: Sequence[str],
        *,
        release_date: str = "",
    ) -> Dict[str, str]:
        normalized = self._dedupe(rjcodes)
        if not circle_id or not normalized:
            return {}
        query = (
            db.query(DLsiteBonusOriginalProbeState)
            .filter(
                DLsiteBonusOriginalProbeState.circle_id == circle_id,
                DLsiteBonusOriginalProbeState.original_rjcode.in_(normalized),
                DLsiteBonusOriginalProbeState.strategy_version == self.PROBE_STRATEGY_VERSION,
                DLsiteBonusOriginalProbeState.status.in_(("no_bonus", "has_bonus")),
            )
        )
        normalized_date = self.normalize_date(release_date)
        if normalized_date:
            query = query.filter(DLsiteBonusOriginalProbeState.release_date == normalized_date)
        rows = query.all()
        return {
            self.normalize_rjcode(row.original_rjcode): str(row.status or "").strip()
            for row in rows
        }

    def _upsert_original_probe_state(
        self,
        db,
        *,
        circle_id: str,
        maker_id: str,
        original_rjcode: str,
        release_date: str,
        status: str,
    ) -> None:
        normalized_original = self.normalize_rjcode(original_rjcode)
        normalized_status = str(status or "").strip()
        if not circle_id or not normalized_original or normalized_status not in {"no_bonus", "has_bonus"}:
            return
        row = next(
            (
                pending
                for pending in db.new
                if isinstance(pending, DLsiteBonusOriginalProbeState)
                and str(pending.circle_id or "") == circle_id
                and self.normalize_rjcode(pending.original_rjcode) == normalized_original
            ),
            None,
        )
        if row is None:
            row = (
                db.query(DLsiteBonusOriginalProbeState)
                .filter(
                    DLsiteBonusOriginalProbeState.circle_id == circle_id,
                    DLsiteBonusOriginalProbeState.original_rjcode == normalized_original,
                )
                .first()
            )
        if row is None:
            row = DLsiteBonusOriginalProbeState(
                circle_id=circle_id,
                original_rjcode=normalized_original,
            )
            db.add(row)
        row.maker_id = str(maker_id or "").strip().upper()
        row.release_date = self.normalize_date(release_date)
        row.status = normalized_status
        row.strategy_version = self.PROBE_STRATEGY_VERSION
        row.checked_at = datetime.now()
        row.updated_at = datetime.now()

    def _upsert_bonus_hit_index(
        self,
        db,
        *,
        circle_id: str,
        maker_id: str,
        release_date: str,
        bonus_rjcode: str,
    ) -> None:
        normalized_bonus = self.normalize_rjcode(bonus_rjcode)
        normalized_maker = str(maker_id or "").strip().upper()
        if not normalized_maker or not normalized_bonus:
            return
        row = (
            db.query(DLsiteBonusProbeHitIndex)
            .filter(
                DLsiteBonusProbeHitIndex.maker_id == normalized_maker,
                DLsiteBonusProbeHitIndex.bonus_rjcode == normalized_bonus,
            )
            .first()
        )
        if row is None:
            row = DLsiteBonusProbeHitIndex(
                maker_id=normalized_maker,
                bonus_rjcode=normalized_bonus,
            )
            db.add(row)
        row.circle_id = circle_id or row.circle_id or ""
        row.release_date = self.normalize_date(release_date)
        row.updated_at = datetime.now()

    def _build_gap_candidates(
        self,
        public_worknos: Sequence[str],
        gap_limit: int,
        *,
        include_edges: bool = True,
        edge_window_limit: Optional[int] = None,
    ) -> Tuple[List[str], int, bool]:
        parsed: List[Tuple[int, int, str]] = []
        seen: set[str] = set()
        for workno in public_worknos or []:
            normalized = self.normalize_rjcode(workno)
            if not normalized or normalized in seen:
                continue
            number = self._rj_number(normalized)
            if not number:
                continue
            seen.add(normalized)
            parsed.append((number[0], number[1], normalized))
        parsed.sort(key=lambda item: item[0])

        safe_limit = max(1, int(gap_limit or self.DEFAULT_GAP_LIMIT))
        edge_window = min(safe_limit, self.DEFAULT_EDGE_WINDOW)
        if edge_window_limit is not None:
            edge_window = max(1, int(edge_window_limit or 1))
        candidates_by_number: Dict[int, str] = {}
        public_numbers = {item[0] for item in parsed}

        def add_candidate(number: int, width: int) -> None:
            if number <= 0 or number in public_numbers:
                return
            candidates_by_number.setdefault(number, f"RJ{number:0{width}d}")

        gap_count = 0
        budget_reached = False
        for left, right in zip(parsed, parsed[1:]):
            left_number, left_width, _ = left
            right_number, right_width, _ = right
            gap_size = right_number - left_number - 1
            if gap_size <= 0:
                continue
            if gap_size > safe_limit:
                budget_reached = True
                continue
            gap_count += 1
            width = max(left_width, right_width)
            for number in range(left_number + 1, right_number):
                add_candidate(number, width)

        if include_edges:
            # 很多社团一天只发一个公开 RJ，或者公开 RJ 彼此相邻；旧逻辑只探“两个公开
            # RJ 之间”的缺口，这两种现场会直接产生 0 个候选。隐藏特典通常和公开作品
            # 注册号相邻，因此补一个受限边缘窗口，避免单作品日期永远探不到。
            for number, width, _ in parsed:
                for offset in range(1, edge_window + 1):
                    add_candidate(number - offset, width)
                    add_candidate(number + offset, width)

        candidates = [candidates_by_number[number] for number in sorted(candidates_by_number)]
        return candidates, gap_count, budget_reached

    def _build_range_candidates(
        self,
        public_worknos: Sequence[str],
        *,
        range_limit: Optional[int] = None,
        enforce_limit: bool = True,
    ) -> Tuple[List[str], int, bool]:
        parsed: List[Tuple[int, int, str]] = []
        seen: set[str] = set()
        for workno in public_worknos or []:
            normalized = self.normalize_rjcode(workno)
            if not normalized or normalized in seen:
                continue
            number = self._rj_number(normalized)
            if not number:
                continue
            seen.add(normalized)
            parsed.append((number[0], number[1], normalized))
        if len(parsed) < 2:
            return [], 0, False
        parsed.sort(key=lambda item: item[0])
        left_number, left_width, _ = parsed[0]
        right_number, right_width, _ = parsed[-1]
        range_count = max(0, right_number - left_number - 1)
        safe_limit = max(1, int(range_limit if range_limit is not None else self.DEFAULT_DATE_RANGE_LIMIT))
        if enforce_limit and range_count > safe_limit:
            return [], range_count, True
        public_numbers = {item[0] for item in parsed}
        width = max(left_width, right_width)
        candidates = [
            f"RJ{number:0{width}d}"
            for number in range(left_number + 1, right_number)
            if number not in public_numbers
        ]
        return candidates, range_count, False

    def _build_anchor_edge_candidates(
        self,
        anchor_worknos: Sequence[str],
        *,
        edge_window_limit: int,
    ) -> List[str]:
        parsed: List[Tuple[int, int, str]] = []
        seen: set[str] = set()
        for workno in anchor_worknos or []:
            normalized = self.normalize_rjcode(workno)
            if not normalized or normalized in seen:
                continue
            number = self._rj_number(normalized)
            if not number:
                continue
            seen.add(normalized)
            parsed.append((number[0], number[1], normalized))
        if not parsed:
            return []

        edge_window = max(1, int(edge_window_limit or self.DEFAULT_CIRCLE_EDGE_WINDOW))
        anchor_numbers = {item[0] for item in parsed}
        candidates_by_number: Dict[int, str] = {}
        for anchor_number, width, _ in parsed:
            for offset in range(1, edge_window + 1):
                for candidate_number in (anchor_number - offset, anchor_number + offset):
                    if candidate_number <= 0 or candidate_number in anchor_numbers:
                        continue
                    candidates_by_number.setdefault(candidate_number, f"RJ{candidate_number:0{width}d}")
        return [candidates_by_number[number] for number in sorted(candidates_by_number)]

    def _build_selected_release_date_range_candidates(
        self,
        target_rjcodes: Sequence[str],
        *,
        current_date_worknos: Sequence[str],
        next_date_worknos: Sequence[str],
    ) -> Tuple[List[str], int, bool]:
        targets = []
        for rjcode in self._dedupe(target_rjcodes):
            number = self._rj_number(rjcode)
            if not number or number[1] < 8:
                continue
            targets.append((number[0], number[1], rjcode))
        if not targets:
            return [], 0, False

        current_numbers: Dict[int, set[int]] = {}
        for rjcode in self._dedupe(current_date_worknos):
            number = self._rj_number(rjcode)
            if not number or number[1] < 8:
                continue
            current_numbers.setdefault(number[1], set()).add(number[0])

        next_numbers: Dict[int, List[int]] = {}
        for rjcode in self._dedupe(next_date_worknos):
            number = self._rj_number(rjcode)
            if not number or number[1] < 8:
                continue
            next_numbers.setdefault(number[1], []).append(number[0])
        for values in next_numbers.values():
            values.sort()

        candidates_by_number: Dict[int, str] = {}
        range_count = 0
        missing_boundary = False
        for target_number, width, _ in targets:
            current_right = max(
                (number for number in current_numbers.get(width, set()) if number > target_number),
                default=None,
            )
            if current_right is None:
                missing_boundary = True
                continue
            right_boundary = next(
                (number for number in next_numbers.get(width, []) if number > current_right),
                current_right,
            )
            range_count += max(0, right_boundary - target_number - 1)
            public_numbers = current_numbers.get(width, set())
            for number in range(target_number + 1, right_boundary):
                if number in public_numbers:
                    continue
                candidates_by_number.setdefault(number, f"RJ{number:0{width}d}")

        candidates = [candidates_by_number[number] for number in sorted(candidates_by_number)]
        return candidates, range_count, missing_boundary

    def _build_circle_neighbor_range_candidates(
        self,
        *,
        circle_id: str,
        maker_id: str,
        anchor_worknos: Sequence[str],
    ) -> Tuple[List[str], int]:
        normalized_circle = str(circle_id or "").strip()
        normalized_maker = str(maker_id or "").strip().upper()
        anchors = self._dedupe(anchor_worknos)
        if not normalized_circle or not normalized_maker or not anchors:
            return [], 0

        db = SessionLocal()
        try:
            rows = db.query(CircleWork).filter(CircleWork.circle_id == normalized_circle).all()
            worknos = self._public_original_worknos_from_rows(rows)
            if not worknos:
                return [], 0
            metadata_rows = (
                db.query(WorkMetadata)
                .filter(WorkMetadata.rjcode.in_(worknos))
                .all()
            )
            public_numbers: List[Tuple[int, int, str]] = []
            for metadata in metadata_rows:
                if bool(metadata.is_bonus_work):
                    continue
                if str(metadata.maker_id or "").strip().upper() != normalized_maker:
                    continue
                number = self._rj_number(metadata.rjcode)
                if not number:
                    continue
                public_numbers.append((number[0], number[1], self.normalize_rjcode(metadata.rjcode)))
            public_numbers.sort(key=lambda item: item[0])
        finally:
            db.close()

        if len(public_numbers) < 2:
            return [], 0

        candidates_by_number: Dict[int, str] = {}
        range_count = 0
        public_number_set = {item[0] for item in public_numbers}
        for anchor in anchors:
            anchor_number = self._rj_number(anchor)
            if not anchor_number:
                continue
            left = None
            right = None
            for item in public_numbers:
                if item[0] < anchor_number[0]:
                    left = item
                    continue
                if item[0] > anchor_number[0]:
                    right = item
                    break
            if left is None or right is None:
                continue
            width = max(left[1], right[1], anchor_number[1])
            range_count += max(0, right[0] - left[0] - 1)
            for number in range(left[0] + 1, right[0]):
                if number in public_number_set:
                    continue
                candidates_by_number.setdefault(number, f"RJ{number:0{width}d}")

        return [candidates_by_number[number] for number in sorted(candidates_by_number)], range_count

    def _chunk(self, values: Sequence[str], size: int) -> Iterable[List[str]]:
        safe_size = max(1, int(size or self.DEFAULT_BATCH_SIZE))
        for index in range(0, len(values), safe_size):
            yield list(values[index:index + safe_size])

    def _cache_rows_by_rjcodes_sync(self, db, rjcodes: Sequence[str]) -> List[DLsiteBonusProbeCache]:
        normalized = self._dedupe(rjcodes)
        if not normalized:
            return []
        rows: List[DLsiteBonusProbeCache] = []
        column = DLsiteBonusProbeCache.rjcode
        predicate = column == any_(bindparam("probe_rjcodes", type_=ARRAY(column.type)))
        query = db.query(DLsiteBonusProbeCache).filter(predicate)
        for batch in self._chunk(normalized, self._cache_lookup_batch_size()):
            rows.extend(query.params(probe_rjcodes=batch).all())
        return rows

    def _candidate_shard_key(self, rjcode: Any) -> int:
        number = self._rj_number(rjcode)
        return number[0] if number else 0

    def _split_candidate_shards(self, candidates: Sequence[str], shard_size: int) -> List[Dict[str, Any]]:
        ordered = sorted(self._dedupe(candidates), key=lambda item: (self._candidate_shard_key(item), item))
        shards: List[Dict[str, Any]] = []
        for index, values in enumerate(self._chunk(ordered, shard_size), start=1):
            if not values:
                continue
            shards.append({
                "index": index,
                "rjcodes": values,
                "start_rjcode": values[0],
                "end_rjcode": values[-1],
                "count": len(values),
                "range_key": f"{values[0]}:{values[-1]}",
            })
        return shards

    def _exclude_unprobeable_candidates(
        self,
        candidates: Sequence[str],
        *,
        active_rjcodes: Optional[Iterable[str]] = None,
        cached_features: Optional[Dict[str, DLsiteProductProbeFeature]] = None,
    ) -> Tuple[List[str], Dict[str, int]]:
        normalized = self._dedupe(candidates)
        stats = {"input": len(normalized), "cached": 0, "active": 0, "cooldown": 0, "selected": 0}
        if not normalized:
            return [], stats

        active_set = {self.normalize_rjcode(value) for value in (active_rjcodes or []) if self.normalize_rjcode(value)}
        cached = cached_features if cached_features is not None else self._load_cached_features_sync(normalized)
        selected: List[str] = []
        for rjcode in normalized:
            feature = cached.get(rjcode)
            if feature is not None and str(feature.probe_status or "").strip() in {"ok", "missing"} and not self._needs_dl_count_refresh(feature):
                stats["cached"] += 1
                continue
            if rjcode in active_set:
                stats["active"] += 1
                continue
            if feature is not None and str(feature.probe_status or "").strip() == "error":
                stats["cooldown"] += 1
                continue
            selected.append(rjcode)
        stats["selected"] = len(selected)
        return selected, stats

    def _merge_candidate_shards(self, shards: Sequence[Dict[str, Any]]) -> List[str]:
        merged: List[str] = []
        seen: set[str] = set()
        for shard in shards or []:
            for rjcode in list((shard or {}).get("rjcodes") or []):
                normalized = self.normalize_rjcode(rjcode)
                if normalized and normalized not in seen:
                    seen.add(normalized)
                    merged.append(normalized)
        return merged

    def _ensure_active_probe_state(self) -> None:
        if not hasattr(self, "_active_probe_results"):
            self._active_probe_results = {}
        if not hasattr(self, "_active_probe_rjcodes"):
            self._active_probe_rjcodes = set()
        if not hasattr(self, "_active_probe_lock"):
            self._active_probe_lock = asyncio.Lock()

    async def _lease_candidate_shards(
        self,
        candidates: Sequence[str],
        *,
        shard_size: int,
        cached_features: Optional[Dict[str, DLsiteProductProbeFeature]] = None,
        waiters: Optional[Dict[str, asyncio.Future]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        self._ensure_active_probe_state()
        async with self._active_probe_lock:
            if waiters is not None:
                waiters.update({code: self._active_probe_results[code] for code in candidates
                                if code in self._active_probe_results})
            selected, stats = await asyncio.to_thread(
                self._exclude_unprobeable_candidates,
                candidates,
                active_rjcodes=set(self._active_probe_rjcodes),
                cached_features=cached_features,
            )
            shards = self._split_candidate_shards(selected, shard_size)
            leased = self._merge_candidate_shards(shards)
            self._active_probe_rjcodes.update(leased)
            for code in leased:
                self._active_probe_results[code] = asyncio.get_running_loop().create_future()
            stats["leased"] = len(leased)
            return shards, stats

    async def _release_candidate_shards(self, shards: Sequence[Dict[str, Any]]) -> None:
        self._ensure_active_probe_state()
        leased = set(self._merge_candidate_shards(shards))
        if not leased:
            return
        async with self._active_probe_lock:
            self._active_probe_rjcodes.difference_update(leased)
            for code in leased:
                future = self._active_probe_results.pop(code, None)
                if future is not None and not future.done():
                    future.set_result(None)

    def _publish_candidate_features(self, features: Dict[str, DLsiteProductProbeFeature]) -> None:
        """先发布结果再释放租约，让重叠日期复用同一批实际请求。"""
        self._ensure_active_probe_state()
        for code, feature in features.items():
            future = self._active_probe_results.get(code)
            if future is not None and not future.done():
                future.set_result(feature)

    def _feature_from_cache_row(self, row: DLsiteBonusProbeCache) -> DLsiteProductProbeFeature:
        raw_summary = dict(row.raw_summary_json or {})
        feature = DLsiteProductProbeFeature(
            workno=self.normalize_rjcode(row.rjcode),
            exists=bool(row.exists),
            probe_status=row.probe_status or "missing",
            maker_id=row.maker_id or "",
            release_date=row.release_date or "",
            work_type=row.work_type or "",
            price=int(row.price or 0),
            is_sale=bool(row.is_sale),
            is_free=bool(row.is_free),
            is_oly=bool(row.is_oly),
            wishlist_count=int(row.wishlist_count or 0),
            dl_count=self._cached_dl_count(raw_summary),
            is_hidden_bonus_audio=bool(row.is_hidden_bonus_audio),
            title=row.title or "",
            language=str(raw_summary.get("own_language") or ""),
            raw_summary_json=raw_summary,
            error_message=row.error_message or "",
        )
        return normalize_product_probe_feature_classification(feature)

    def _cache_bool(self, value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _cache_int(self, value: Any) -> int:
        try:
            return int(value or 0)
        except Exception:
            return 0

    def _cached_dl_count(self, raw_summary: Dict[str, Any]) -> Optional[int]:
        value = raw_summary.get("raw_dl_count", raw_summary.get("dl_count_total", raw_summary.get("dl_count")))
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _cache_datetime(self, value: Any) -> datetime:
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            text = value.strip()
            if text:
                try:
                    if text.endswith("Z"):
                        text = f"{text[:-1]}+00:00"
                    return datetime.fromisoformat(text)
                except ValueError:
                    pass
        return datetime.now()

    def _feature_from_cache_payload(self, payload: Dict[str, Any]) -> DLsiteProductProbeFeature:
        raw_summary = dict(payload.get("raw_summary_json") or {})
        feature = DLsiteProductProbeFeature(
            workno=self.normalize_rjcode(payload.get("rjcode") or payload.get("workno")),
            exists=self._cache_bool(payload.get("exists")),
            probe_status=str(payload.get("probe_status") or "missing"),
            maker_id=str(payload.get("maker_id") or ""),
            release_date=str(payload.get("release_date") or ""),
            work_type=str(payload.get("work_type") or ""),
            price=self._cache_int(payload.get("price")),
            is_sale=self._cache_bool(payload.get("is_sale")),
            is_free=self._cache_bool(payload.get("is_free")),
            is_oly=self._cache_bool(payload.get("is_oly")),
            wishlist_count=self._cache_int(payload.get("wishlist_count")),
            dl_count=self._cached_dl_count(raw_summary),
            is_hidden_bonus_audio=self._cache_bool(payload.get("is_hidden_bonus_audio")),
            title=str(payload.get("title") or ""),
            language=str(payload.get("language") or raw_summary.get("own_language") or ""),
            raw_summary_json=raw_summary,
            error_message=str(payload.get("error_message") or ""),
        )
        return normalize_product_probe_feature_classification(feature)

    def _upsert_cache_row(self, db, feature: DLsiteProductProbeFeature) -> None:
        workno = self.normalize_rjcode(feature.workno)
        if not workno:
            return
        row = db.query(DLsiteBonusProbeCache).filter(DLsiteBonusProbeCache.rjcode == workno).first()
        if row is None:
            row = DLsiteBonusProbeCache(rjcode=workno)
            db.add(row)
        row.exists = bool(feature.exists)
        row.probe_status = feature.probe_status or "missing"
        row.maker_id = feature.maker_id or ""
        row.release_date = feature.release_date or ""
        row.work_type = feature.work_type or ""
        row.price = self._safe_cache_int(feature.price, field="price", workno=feature.workno)
        row.is_sale = bool(feature.is_sale)
        row.is_free = bool(feature.is_free)
        row.is_oly = bool(feature.is_oly)
        row.wishlist_count = self._safe_cache_int(feature.wishlist_count, field="wishlist_count", workno=feature.workno)
        row.is_hidden_bonus_audio = bool(feature.is_hidden_bonus_audio)
        row.title = feature.title or ""
        row.raw_summary_json = dict(feature.raw_summary_json or {})
        row.error_message = feature.error_message or None
        row.checked_at = datetime.now()
        row.updated_at = datetime.now()

    def _load_cached_features_sync(
        self, normalized: Sequence[str], *, force_refresh: bool = False,
    ) -> Dict[str, DLsiteProductProbeFeature]:
        features: Dict[str, DLsiteProductProbeFeature] = {}
        if not normalized:
            return features
        try:
            from .redis_service import get_redis_service

            redis_rows = get_redis_service().read_bonus_probe_cache_rows_sync(normalized)
            for rjcode, payload in redis_rows.items():
                normalized_rjcode = self.normalize_rjcode(rjcode)
                if normalized_rjcode and self._cache_result_reusable(
                    payload.get("probe_status"), payload.get("checked_at"), force_refresh=force_refresh,
                ):
                    features[normalized_rjcode] = self._feature_from_cache_payload(payload)
        except Exception:
            logger.debug("[DLsite特典探测] 读取 Redis 缓存 overlay 失败", exc_info=True)

        missing = [
            workno for workno in normalized
            if workno not in features or self._needs_dl_count_refresh(features[workno])
        ]
        if not missing:
            return features
        db = SessionLocal()
        try:
            for row in self._cache_rows_by_rjcodes_sync(db, missing):
                if self._cache_result_reusable(row.probe_status, row.checked_at, force_refresh=force_refresh):
                    features[self.normalize_rjcode(row.rjcode)] = self._feature_from_cache_row(row)
        finally:
            db.close()
        return features

    def _cache_result_reusable(
        self, status: Any, checked_at: Any = None, *, force_refresh: bool = False,
    ) -> bool:
        # 稳定结果永久复用；只有显式重查或策略升级才绕过负缓存。
        return status == "ok" or (status == "missing" and not force_refresh)

    def _cache_values_from_feature(self, feature: DLsiteProductProbeFeature) -> Dict[str, Any]:
        now = datetime.now()
        return {
            "rjcode": self.normalize_rjcode(feature.workno),
            "exists": bool(feature.exists),
            "probe_status": feature.probe_status or "missing",
            "maker_id": feature.maker_id or "",
            "release_date": feature.release_date or "",
            "work_type": feature.work_type or "",
            "price": self._safe_cache_int(feature.price, field="price", workno=feature.workno),
            "is_sale": bool(feature.is_sale),
            "is_free": bool(feature.is_free),
            "is_oly": bool(feature.is_oly),
            "wishlist_count": self._safe_cache_int(feature.wishlist_count, field="wishlist_count", workno=feature.workno),
            "is_hidden_bonus_audio": bool(feature.is_hidden_bonus_audio),
            "title": feature.title or "",
            "raw_summary_json": dict(feature.raw_summary_json or {}),
            "error_message": feature.error_message or None,
            "checked_at": now,
            "created_at": now,
            "updated_at": now,
        }

    def _safe_cache_int(self, value: Any, *, field: str, workno: str) -> int:
        if value is None or isinstance(value, bool):
            return 0
        try:
            number = int(value)
        except Exception:
            logger.debug("[DLsite特典探测] 缓存数值字段无法解析 workno=%s field=%s value=%r", workno, field, value)
            return 0
        if number < 0:
            return 0
        if number > _POSTGRES_BIGINT_MAX:
            logger.warning(
                "[DLsite特典探测] 缓存数值字段超过 PostgreSQL BIGINT 范围，已按 0 处理 workno=%s field=%s value=%s",
                workno,
                field,
                value,
            )
            return 0
        return number

    def _is_fatal_probe_exception(self, exc: BaseException) -> bool:
        if isinstance(exc, (asyncio.CancelledError, SQLAlchemyError, DBAPIError)):
            return True
        text = str(exc or "").lower()
        fatal_markers = (
            "integer out of range",
            "numericvalueoutofrange",
            "stringdatarighttruncation",
            "value too long for type",
            "transaction is aborted",
            "connection is closed",
            "database is closed",
            "deadlock detected",
        )
        return any(marker in text for marker in fatal_markers)

    def _failed_date_result(self, *, circle_id: str, maker_id: str, release_date: str, exc: BaseException) -> Dict[str, Any]:
        message = str(exc or exc.__class__.__name__).strip() or exc.__class__.__name__
        return {
            "circle_id": circle_id,
            "maker_id": maker_id,
            "release_date": release_date,
            "parse_status": "failed",
            "public_count": 0,
            "date_page_public_count": 0,
            "sou_public_count": 0,
            "gap_count": 0,
            "circle_gap_count": 0,
            "date_page_range_count": 0,
            "probe_count": 0,
            "cached_hit_count": 0,
            "request_count": 0,
            "hit_count": 0,
            "inserted_count": 0,
            "budget_reached": False,
            "failed": True,
            "incomplete": True,
            "error_message": message[:2000],
        }

    def _normalize_cache_value_row(self, value: Dict[str, Any]) -> Dict[str, Any]:
        row = dict(value or {})
        rjcode = self.normalize_rjcode(row.get("rjcode") or row.get("workno"))
        if not rjcode:
            return {}
        return {
            "rjcode": rjcode,
            "exists": self._cache_bool(row.get("exists")),
            "probe_status": str(row.get("probe_status") or "missing"),
            "maker_id": str(row.get("maker_id") or ""),
            "release_date": str(row.get("release_date") or ""),
            "work_type": str(row.get("work_type") or ""),
            "price": self._safe_cache_int(row.get("price"), field="price", workno=rjcode),
            "is_sale": self._cache_bool(row.get("is_sale")),
            "is_free": self._cache_bool(row.get("is_free")),
            "is_oly": self._cache_bool(row.get("is_oly")),
            "wishlist_count": self._safe_cache_int(row.get("wishlist_count"), field="wishlist_count", workno=rjcode),
            "is_hidden_bonus_audio": self._cache_bool(row.get("is_hidden_bonus_audio")),
            "title": str(row.get("title") or ""),
            "raw_summary_json": dict(row.get("raw_summary_json") or {}),
            "error_message": str(row.get("error_message") or "") or None,
            "checked_at": self._cache_datetime(row.get("checked_at")),
            "created_at": self._cache_datetime(row.get("created_at")),
            "updated_at": self._cache_datetime(row.get("updated_at")),
        }

    def _upsert_cache_values_sync(self, values: Sequence[Dict[str, Any]]) -> None:
        rows_by_rjcode: Dict[str, Dict[str, Any]] = {}
        for value in values or []:
            row = self._normalize_cache_value_row(value)
            if row:
                rows_by_rjcode[row["rjcode"]] = row
        rows = list(rows_by_rjcode.values())
        if not rows:
            return
        db = SessionLocal()
        try:
            with get_resource_budget_service().acquire_sync(
                "bonus_probe_database_write",
                reason="dlsite_bonus_probe.cache_upsert",
            ):
                table = DLsiteBonusProbeCache.__table__
                for batch in self._chunk(rows, self._cache_write_batch_size()):
                    stmt = pg_insert(table).values(batch)
                    update_columns = {
                        column.name: getattr(stmt.excluded, column.name)
                        for column in table.columns
                        if column.name not in {"rjcode", "created_at"}
                    }
                    changed_columns = [
                        column.name
                        for column in table.columns
                        if column.name not in {"rjcode", "created_at", "checked_at", "updated_at"}
                    ]
                    db.execute(stmt.on_conflict_do_update(
                        index_elements=[table.c.rjcode],
                        set_=update_columns,
                        where=or_(*[
                            table.c[column_name].is_distinct_from(getattr(stmt.excluded, column_name))
                            for column_name in changed_columns
                        ]),
                    ))
                db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _upsert_cache_features_sync(self, features: Sequence[DLsiteProductProbeFeature]) -> None:
        values = [
            self._cache_values_from_feature(feature)
            for feature in features or []
            if self.normalize_rjcode(feature.workno)
        ]
        if not values:
            return
        try:
            from .redis_service import get_redis_service

            written = get_redis_service().write_bonus_probe_cache_dirty_sync(values)
            if written == len(values):
                return
            logger.warning(
                "[DLsite特典探测] Redis dirty buffer 写入不完整，回退 PostgreSQL 同步写入 written=%s total=%s",
                written,
                len(values),
            )
        except Exception:
            logger.warning("[DLsite特典探测] Redis dirty buffer 写入失败，回退 PostgreSQL 同步写入", exc_info=True)
        self._upsert_cache_values_sync(values)

    def flush_bonus_probe_cache_dirty_once(self, *, limit: int = 500, block_ms: int = 0) -> Dict[str, int]:
        try:
            from .redis_service import get_redis_service

            redis_service = get_redis_service()
            messages = redis_service.read_bonus_probe_cache_dirty_sync(
                count=max(1, int(limit or self._cache_write_batch_size())),
                block_ms=max(0, int(block_ms or 0)),
            )
        except Exception:
            logger.debug("[DLsite特典探测] 读取 Redis dirty buffer 失败", exc_info=True)
            return {"read": 0, "written": 0, "acked": 0}
        if not messages:
            return {"read": 0, "written": 0, "acked": 0}

        latest_by_rjcode: Dict[str, Dict[str, Any]] = {}
        message_ids: List[str] = []
        for message_id, payload in messages:
            message_ids.append(message_id)
            if not isinstance(payload, dict):
                continue
            rjcode = self.normalize_rjcode(payload.get("rjcode") or payload.get("workno"))
            if not rjcode:
                continue
            row = dict(payload)
            row["rjcode"] = rjcode
            row.pop("dirty_at", None)
            latest_by_rjcode[rjcode] = row
        if not latest_by_rjcode:
            acked = redis_service.ack_bonus_probe_cache_dirty_sync(message_ids)
            return {"read": len(messages), "written": 0, "acked": acked}

        rows = list(latest_by_rjcode.values())
        try:
            self._upsert_cache_values_sync(rows)
            acked = redis_service.ack_bonus_probe_cache_dirty_sync(message_ids)
            return {"read": len(messages), "written": len(rows), "acked": acked}
        except Exception as exc:
            logger.warning(
                "[DLsite特典探测] Redis dirty buffer 回写失败，保留 pending 等待重试 read=%s rows=%s error=%s",
                len(messages),
                len(rows),
                exc.__class__.__name__,
            )
            return {"read": len(messages), "written": 0, "acked": 0, "failed": len(rows)}

    async def _bonus_probe_cache_flush_loop(self) -> None:
        stop_event = getattr(self, "_cache_flush_stop_event", None)
        if stop_event is None:
            return
        while not stop_event.is_set():
            try:
                result = await asyncio.to_thread(
                    self.flush_bonus_probe_cache_dirty_once,
                    limit=self._cache_write_batch_size(),
                    block_ms=1000,
                )
                if not int((result or {}).get("read") or 0):
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[DLsite特典探测] Redis dirty buffer 回写 PostgreSQL 异常: %s",
                    exc.__class__.__name__,
                )
                await asyncio.sleep(2)

    def start_cache_flush_worker(self) -> None:
        task = getattr(self, "_cache_flush_task", None)
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._cache_flush_stop_event = asyncio.Event()
        self._cache_flush_task = loop.create_task(
            self._bonus_probe_cache_flush_loop(),
            name="dlsite-bonus-probe-cache-flush",
        )

    async def stop_cache_flush_worker(self) -> None:
        stop_event = getattr(self, "_cache_flush_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        task = getattr(self, "_cache_flush_task", None)
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._cache_flush_task = None
        self._cache_flush_stop_event = None
        await asyncio.to_thread(self.flush_bonus_probe_cache_dirty_once, limit=self._cache_write_batch_size(), block_ms=0)

    async def _load_or_probe_features(
        self,
        rjcodes: Sequence[str],
        *,
        batch_size: int,
        concurrency: int,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        force_refresh: bool = False,
        expected_release_date: str = "",
    ) -> Tuple[Dict[str, DLsiteProductProbeFeature], int, int]:
        normalized = self._dedupe(rjcodes)
        if not normalized:
            return {}, 0, 0

        cache_options = {"force_refresh": True} if force_refresh else {}
        features = await asyncio.to_thread(self._load_cached_features_sync, normalized, **cache_options)

        normalized_expected_date = (
            self.normalize_date(expected_release_date) if expected_release_date else ""
        )
        missing = [
            workno for workno in normalized
            if (
                workno not in features
                or self._needs_dl_count_refresh(features[workno])
                or (
                    features[workno].is_hidden_bonus_audio
                    and not str(features[workno].language or "").strip()
                )
                or (
                    normalized_expected_date
                    and self.normalize_date(features[workno].release_date)
                    and self.normalize_date(features[workno].release_date) != normalized_expected_date
                )
            )
        ]
        request_count = 0
        checked_count = len(normalized) - len(missing)
        cached_count = checked_count
        if progress_callback:
            progress_callback(cached_count, len(normalized))
        for batch in self._chunk(missing, batch_size):
            probed = await self.dlsite_service.probe_product_info_features(batch, concurrency=concurrency)
            request_count += 1
            checked_count += sum(feature.probe_status in {"ok", "missing"} for feature in probed.values())
            for workno, feature in probed.items():
                normalized_workno = self.normalize_rjcode(workno)
                features[normalized_workno] = feature
            confirmed = [feature for feature in probed.values() if feature.probe_status in {"ok", "missing"}]
            if confirmed:
                await asyncio.to_thread(self._upsert_cache_features_sync, confirmed)
            if progress_callback:
                progress_callback(min(len(normalized), checked_count), len(normalized))
            if any(feature.probe_status == "error" for feature in probed.values()):
                break
            await asyncio.sleep(0)
        return features, len(normalized) - len(missing), request_count

    def _needs_dl_count_refresh(self, feature: DLsiteProductProbeFeature) -> bool:
        return bool(
            feature.exists
            and feature.probe_status == "ok"
            and feature.price == 0
            and not feature.is_sale
            and feature.is_free
            and feature.dl_count is None
        )

    def _hidden_bonus_matches(
        self,
        feature: DLsiteProductProbeFeature,
        *,
        maker_id: str,
        release_date: str,
        confirmed_hit: bool = False,
    ) -> bool:
        # 调用方已经把范围收紧到当前发售日的隐藏候选区间；这里不能再依赖
        # 全局缓存分类的 is_hidden_bonus_audio / is_oly，否则 DLsite 返回
        # is_oly=false 的真实特典会被二次漏掉。
        return bool(
            feature.exists
            and str(feature.probe_status or "").strip() == "ok"
            and feature.maker_id == maker_id
            and int(feature.price or 0) == 0
            and not bool(feature.is_sale)
            and bool(feature.is_free)
            and (confirmed_hit or feature.dl_count == 0)
            and get_circle_image_cache_service().cover_facts([feature.workno]).get(feature.workno) is not False
        )

    def _selected_hidden_hit_matches_release_date(
        self,
        feature: DLsiteProductProbeFeature,
        *,
        release_date: str,
    ) -> bool:
        normalized_date = self.normalize_date(release_date)
        feature_date = self.normalize_date(feature.release_date)
        return bool(normalized_date and (not feature_date or feature_date == normalized_date))

    def _public_sou_matches(self, feature: DLsiteProductProbeFeature, *, maker_id: str, release_date: str) -> bool:
        return bool(
            feature.exists
            and feature.maker_id == maker_id
            and feature.release_date == release_date
            and feature.work_type == "SOU"
            and not feature.is_hidden_bonus_audio
        )

    def _parse_status_blocks_conclusion(self, parse_status: str) -> bool:
        return str(parse_status or "").strip() in {"date_page_error", "http_error", "html_decode_failed"}

    def _probe_features_block_conclusion(self, features: Iterable[DLsiteProductProbeFeature]) -> Tuple[bool, List[str]]:
        errors: List[str] = []
        for feature in features or []:
            if str(feature.probe_status or "").strip() != "error":
                continue
            workno = self.normalize_rjcode(feature.workno)
            message = str(feature.error_message or "").strip()
            errors.append(f"{workno}: {message}" if message else workno)
        return bool(errors), errors[:5]

    def _release_date_original_state_summary(
        self,
        db,
        *,
        circle_id: str,
        maker_id: str,
        release_date: str,
        target_original_rjcodes: Optional[Sequence[str]] = None,
    ) -> Dict[str, int]:
        normalized_circle = str(circle_id or "").strip()
        normalized_maker = str(maker_id or "").strip().upper()
        normalized_date = self.normalize_date(release_date)
        target_set = set(self._dedupe(target_original_rjcodes or []))
        if not normalized_circle or not normalized_date:
            return {
                "original_count": 0,
                "concluded_count": 0,
                "pending_count": 0,
                "has_bonus_count": 0,
                "no_bonus_count": 0,
            }

        original_rows = (
            db.query(CircleWork)
            .filter(CircleWork.circle_id == normalized_circle, CircleWork.is_bonus_work == False)  # noqa: E712
            .all()
        )
        original_rjcodes = self._dedupe(row.canonical_rjcode for row in original_rows)
        if not original_rjcodes:
            return {
                "original_count": 0,
                "concluded_count": 0,
                "pending_count": 0,
                "has_bonus_count": 0,
                "no_bonus_count": 0,
            }

        metadata_by_rj = {
            self.normalize_rjcode(metadata.rjcode): metadata
            for metadata in db.query(WorkMetadata)
            .filter(WorkMetadata.rjcode.in_(original_rjcodes))
            .all()
        }
        same_date_originals: List[str] = []
        for row in original_rows:
            canonical = self.normalize_rjcode(row.canonical_rjcode)
            metadata = metadata_by_rj.get(canonical)
            if metadata is None or bool(metadata.is_bonus_work):
                continue
            if normalized_maker and str(metadata.maker_id or "").strip().upper() != normalized_maker:
                continue
            if target_set and canonical in target_set:
                same_date_originals.append(canonical)
                continue
            if target_set and canonical not in target_set:
                continue
            if self.normalize_date(metadata.release_date) != normalized_date:
                continue
            same_date_originals.append(canonical)

        state_map = self._completed_original_state_map(
            db,
            normalized_circle,
            same_date_originals,
            release_date=normalized_date,
        )
        has_bonus_count = sum(1 for value in state_map.values() if value == "has_bonus")
        no_bonus_count = sum(1 for value in state_map.values() if value == "no_bonus")
        concluded_count = has_bonus_count + no_bonus_count
        original_count = len(same_date_originals)
        return {
            "original_count": original_count,
            "concluded_count": concluded_count,
            "pending_count": max(0, original_count - concluded_count),
            "has_bonus_count": has_bonus_count,
            "no_bonus_count": no_bonus_count,
        }

    def _date_all_originals_completed(self, *, circle_id: str, maker_id: str, release_date: str) -> bool:
        db = SessionLocal()
        try:
            summary = self._release_date_original_state_summary(
                db,
                circle_id=circle_id,
                maker_id=maker_id,
                release_date=release_date,
            )
            return summary["original_count"] > 0 and summary["pending_count"] == 0
        finally:
            db.close()

    def _load_indexed_public_worknos(
        self,
        circle_id: str,
        maker_id: str,
        release_date: str,
        *,
        include_checked: bool = True,
    ) -> List[str]:
        db = SessionLocal()
        try:
            rows = db.query(CircleWork).filter(CircleWork.circle_id == circle_id).all()
            worknos = self._public_original_worknos_from_rows(rows)
            if not worknos:
                return []
            state_map = (
                {}
                if include_checked
                else self._completed_original_state_map(
                    db,
                    circle_id,
                    worknos,
                    release_date=release_date,
                )
            )
            metadata_rows = (
                db.query(WorkMetadata)
                .filter(WorkMetadata.rjcode.in_(worknos))
                .all()
            )
            matched = []
            for metadata in metadata_rows:
                if bool(metadata.is_bonus_work):
                    continue
                if maker_id and str(metadata.maker_id or "").strip().upper() != maker_id:
                    continue
                if release_date and self.normalize_date(metadata.release_date) != release_date:
                    continue
                if state_map.get(self.normalize_rjcode(metadata.rjcode)) in {"no_bonus", "has_bonus"}:
                    continue
                matched.append(metadata.rjcode)
            return self._dedupe(matched)
        finally:
            db.close()

    async def _load_public_worknos_for_date(
        self,
        circle_id: str,
        maker_id: str,
        release_date: str,
    ) -> Tuple[List[str], List[str], List[str], str]:
        worknos = await asyncio.to_thread(
            self._load_indexed_public_worknos, circle_id, maker_id, release_date,
        )
        date_page_worknos: List[str] = []
        date_page_boundary_worknos: List[str] = []
        parse_status = "not_requested"
        try:
            summaries, parse_status = await self.dlsite_service.list_new_work_summaries_by_date(release_date, max_pages=20)
            for summary in summaries:
                summary_date = self.normalize_date(summary.release_date)
                if summary_date and summary_date != release_date:
                    continue
                if summary.workno:
                    date_page_boundary_worknos.append(summary.workno)
                    if str(summary.maker_id or "").strip().upper() == maker_id:
                        date_page_worknos.append(summary.workno)
                        worknos.append(summary.workno)
        except Exception as exc:
            parse_status = "date_page_error"
            logger.warning("[DLsite特典探测] 日期页公开作品抓取失败 date=%s maker=%s error=%s", release_date, maker_id, exc)
        return self._dedupe(worknos), self._dedupe(date_page_worknos), self._dedupe(date_page_boundary_worknos), parse_status

    async def _load_date_page_boundary_worknos(self, release_date: str) -> Tuple[List[str], str]:
        normalized_date = self.normalize_date(release_date)
        if not normalized_date:
            return [], "not_requested"
        try:
            summaries, parse_status = await self.dlsite_service.list_new_work_summaries_by_date(normalized_date, max_pages=20)
            worknos = []
            for summary in summaries:
                summary_date = self.normalize_date(summary.release_date)
                if summary_date and summary_date != normalized_date:
                    continue
                if summary.workno:
                    worknos.append(summary.workno)
            return self._dedupe(worknos), parse_status
        except Exception as exc:
            logger.warning("[DLsite特典探测] 次日日期页公开作品抓取失败 date=%s error=%s", normalized_date, exc)
            return [], "date_page_error"

    def _upsert_date_row(self, db, *, maker_id: str, circle_id: str, release_date: str, gap_limit: int) -> DLsiteBonusProbeDate:
        row = (
            db.query(DLsiteBonusProbeDate)
            .filter(
                DLsiteBonusProbeDate.maker_id == maker_id,
                DLsiteBonusProbeDate.release_date == release_date,
                DLsiteBonusProbeDate.gap_limit == int(gap_limit),
            )
            .first()
        )
        if row is None:
            row = DLsiteBonusProbeDate(maker_id=maker_id, release_date=release_date, gap_limit=int(gap_limit))
            db.add(row)
        row.circle_id = circle_id or row.circle_id or ""
        row.updated_at = datetime.now()
        return row

    def _mode_key(self, mode: str) -> str:
        normalized_mode = str(mode or "normal").strip() or "normal"
        if self.PROBE_STRATEGY_VERSION in normalized_mode:
            return normalized_mode
        return f"{normalized_mode}:{self.PROBE_STRATEGY_VERSION}"

    def _can_reuse_completed_date_row(self, row: Optional[DLsiteBonusProbeDate], *, mode: str) -> bool:
        if row is None or str(row.status or "") != "completed":
            return False
        row_mode = str(row.mode or "").strip()
        if row_mode == self._mode_key(mode):
            return True
        if row_mode != (str(mode or "normal").strip() or "normal"):
            return False

        # v5 要求重叠区间也取得完整稳定结果；旧版本可能在其它 worker
        # 尚未返回时提前完成，不能复用旧完成记录。
        return False

    def _completed_date_row_result(
        self,
        row: DLsiteBonusProbeDate,
        *,
        circle_id: str,
        maker_id: str,
        release_date: str,
        mode: str,
    ) -> Dict[str, Any]:
        return {
            "circle_id": circle_id,
            "maker_id": maker_id,
            "release_date": release_date,
            "parse_status": "cached_completed",
            "public_count": int(row.public_count or 0),
            "date_page_public_count": 0,
            "sou_public_count": int(row.sou_public_count or 0),
            "gap_count": int(row.gap_count or 0),
            "circle_gap_count": 0,
            "date_page_range_count": 0,
            "date_page_range_limit": self.DEFAULT_DATE_RANGE_LIMIT,
            "probe_count": int(row.probe_count or 0),
            "cached_hit_count": int(row.cached_hit_count or 0),
            "request_count": 0,
            "hit_count": int(row.hit_count or 0),
            "inserted_count": 0,
            "budget_reached": bool(row.budget_reached),
            "hit_rjcodes": [],
            "skipped": True,
            "skip_reason": f"completed:{self._mode_key(mode)}",
        }

    def _finish_probe_date_result(
        self,
        *,
        circle_id: str,
        maker_id: str,
        release_date: str,
        gap_limit: int,
        mode_key: str,
        hidden_hits: Sequence[DLsiteProductProbeFeature],
        target_original_rjcodes: Optional[Sequence[str]],
        result: Dict[str, Any],
    ) -> Dict[str, Any]:
        hidden_hits = self._exclude_coverless_bonus_features(hidden_hits)
        result["hit_count"] = len(hidden_hits)
        result["hit_rjcodes"] = [feature.workno for feature in hidden_hits]
        inserted_count = int(result.get("inserted_count") or 0)
        inserted_count += self._upsert_bonus_works(
            circle_id,
            maker_id,
            hidden_hits,
            probe_release_date=release_date,
            target_original_rjcodes=target_original_rjcodes,
        )
        result["inserted_count"] = inserted_count

        if not bool(result.get("budget_reached") or result.get("incomplete")):
            self._mark_original_probe_states_after_scan(
                circle_id=circle_id,
                maker_id=maker_id,
                release_date=release_date,
                hidden_hits=hidden_hits,
                target_original_rjcodes=target_original_rjcodes,
            )

        db = SessionLocal()
        try:
            original_summary = self._release_date_original_state_summary(
                db,
                circle_id=circle_id,
                maker_id=maker_id,
                release_date=release_date,
                target_original_rjcodes=target_original_rjcodes,
            )
        finally:
            db.close()

        result.update({
            "original_count": original_summary["original_count"],
            "original_concluded_count": original_summary["concluded_count"],
            "original_pending_count": original_summary["pending_count"],
            "original_has_bonus_count": original_summary["has_bonus_count"],
            "original_no_bonus_count": original_summary["no_bonus_count"],
        })
        if result.get("budget_reached"):
            result["incomplete"] = True
            result["error_message"] = (
                f"发售日 {release_date} 的 RJ 探测范围超出预算，已沉淀命中线索但不产出无特典结论"
            )
        elif result.get("incomplete"):
            result["error_message"] = result.get("error_message") or (
                "候选 RJ 未全部取得稳定结果，保留命中线索但不产出无特典结论"
            )
        elif original_summary["pending_count"] != 0:
            raise RuntimeError(
                f"发售日 {release_date} 仍有 {original_summary['pending_count']} 个原作未形成特典结论"
            )

        db = SessionLocal()
        try:
            date_row = self._upsert_date_row(
                db,
                maker_id=maker_id,
                circle_id=circle_id,
                release_date=release_date,
                gap_limit=gap_limit,
            )
            if not result.get("incomplete") or not date_row.mode:
                date_row.mode = mode_key
            date_row.status = "incomplete" if result.get("incomplete") else "completed"
            date_row.public_count = int(result.get("public_count") or 0)
            date_row.sou_public_count = int(result.get("sou_public_count") or 0)
            date_row.gap_count = int(result.get("gap_count") or 0)
            date_row.probe_count = int(result.get("probe_count") or 0)
            date_row.cached_hit_count = int(result.get("cached_hit_count") or 0)
            date_row.request_count = int(result.get("request_count") or 0)
            date_row.hit_count = int(result.get("hit_count") or 0)
            date_row.inserted_count = int(result.get("inserted_count") or 0)
            date_row.budget_reached = bool(result.get("budget_reached"))
            date_row.error_message = str(result.get("error_message") or "")[:2000]
            date_row.finished_at = datetime.now()
            db.commit()
        finally:
            db.close()
        return result

    def reusable_completed_release_dates(
        self,
        *,
        maker_id: str,
        release_dates: Sequence[str],
        mode: str = "normal",
        gap_limit: int = DEFAULT_GAP_LIMIT,
        circle_id: str = "",
    ) -> List[str]:
        normalized_maker_id = str(maker_id or "").strip().upper()
        normalized_circle_id = str(circle_id or "").strip()
        normalized_dates = [self.normalize_date(value) for value in release_dates or []]
        normalized_dates = [value for value in normalized_dates if value]
        if not normalized_maker_id or not normalized_dates:
            return []

        completed: List[str] = []
        db = SessionLocal()
        try:
            rows = (
                db.query(DLsiteBonusProbeDate)
                .filter(
                    DLsiteBonusProbeDate.maker_id == normalized_maker_id,
                    DLsiteBonusProbeDate.release_date.in_(normalized_dates),
                    DLsiteBonusProbeDate.gap_limit == int(gap_limit),
                )
                .all()
            )
            rows_by_date = {
                self.normalize_date(row.release_date): row
                for row in rows
            }
            for release_date in normalized_dates:
                if not self._can_reuse_completed_date_row(rows_by_date.get(release_date), mode=mode):
                    continue
                if normalized_circle_id and not self._date_all_originals_completed(
                    circle_id=normalized_circle_id,
                    maker_id=normalized_maker_id,
                    release_date=release_date,
                ):
                    continue
                completed.append(release_date)
            return completed
        finally:
            db.close()

    def split_reusable_release_dates(
        self,
        *,
        maker_id: str,
        release_dates: Sequence[str],
        mode: str = "normal",
        gap_limit: int = DEFAULT_GAP_LIMIT,
        circle_id: str = "",
    ) -> Tuple[List[str], List[str]]:
        normalized_dates: List[str] = []
        for value in release_dates or []:
            normalized = self.normalize_date(value)
            if normalized and normalized not in normalized_dates:
                normalized_dates.append(normalized)
        completed = set(self.reusable_completed_release_dates(
            maker_id=maker_id,
            release_dates=normalized_dates,
            mode=mode,
            gap_limit=gap_limit,
            circle_id=circle_id,
        ))
        pending = [release_date for release_date in normalized_dates if release_date not in completed]
        skipped = [release_date for release_date in normalized_dates if release_date in completed]
        return pending, skipped

    def _merge_rjcodes(self, values: Iterable[Any], *extra_values: Any) -> List[str]:
        merged: List[str] = []
        for value in [*(values or []), *extra_values]:
            normalized = self.normalize_rjcode(value)
            if normalized and normalized not in merged:
                merged.append(normalized)
        return merged

    def _select_original_work_for_bonus(
        self,
        rows: Iterable[CircleWork],
        metadata_by_rj: Dict[str, WorkMetadata],
        *,
        bonus_rjcode: str,
        maker_id: str,
        release_date: str,
        trust_request_release_date: bool = False,
        explicit_original_rjcodes: Optional[Iterable[str]] = None,
    ) -> Optional[CircleWork]:
        normalized_bonus = self.normalize_rjcode(bonus_rjcode)
        normalized_maker = str(maker_id or "").strip().upper()
        normalized_date = self.normalize_date(release_date)
        explicit_originals = set(self._dedupe(explicit_original_rjcodes or []))
        candidates = {}
        for row in rows or []:
            if bool(getattr(row, "is_bonus_work", False)):
                continue
            canonical = self.normalize_rjcode(getattr(row, "canonical_rjcode", ""))
            if not canonical or canonical == normalized_bonus:
                continue
            metadata = metadata_by_rj.get(canonical)
            if metadata is None or bool(getattr(metadata, "is_bonus_work", False)):
                continue
            if normalized_maker and str(getattr(metadata, "maker_id", "") or "").strip().upper() != normalized_maker:
                continue
            if explicit_originals and canonical not in explicit_originals:
                continue
            # 特典只能挂到同一发售日的原作。指定目标作品时也不能跳过日期校验，
            # 否则会在同社团跨日期作品中按 RJ 数字距离误选最近项。
            if normalized_date and self.normalize_date(getattr(metadata, "release_date", "")) != normalized_date:
                continue
            candidates[canonical] = row
        return next(iter(candidates.values())) if len(candidates) == 1 else None

    def _explicit_bonus_original_rjcodes_sync(self, db, *, circle_id: str, bonus_rjcode: str) -> set[str]:
        normalized_circle = str(circle_id or "").strip()
        normalized_bonus = self.normalize_rjcode(bonus_rjcode)
        if not normalized_bonus:
            return set()

        originals: set[str] = set()
        for row in (
            db.query(WorkCanonicalLink)
            .filter(
                WorkCanonicalLink.evidence_status == "verified",
                WorkCanonicalLink.linked_rjcode == normalized_bonus,
                WorkCanonicalLink.link_type == "bonus",
            )
            .all()
        ):
            original = self.normalize_rjcode(row.canonical_rjcode)
            if original and original != normalized_bonus:
                originals.add(original)

        if not normalized_circle:
            return originals

        bonus_row = (
            db.query(CircleWork)
            .filter(
                CircleWork.circle_id == normalized_circle,
                CircleWork.canonical_rjcode == normalized_bonus,
            )
            .first()
        )
        for linked in list((bonus_row.linked_rjcodes if bonus_row else []) or []):
            original = self.normalize_rjcode(linked)
            if original and original != normalized_bonus:
                originals.add(original)

        original_rows = (
            db.query(CircleWork)
            .filter(CircleWork.circle_id == normalized_circle, CircleWork.is_bonus_work == False)  # noqa: E712
            .all()
        )
        for row in original_rows:
            linked_rjcodes = {self.normalize_rjcode(value) for value in list(row.linked_rjcodes or [])}
            if normalized_bonus not in linked_rjcodes:
                continue
            original = self.normalize_rjcode(row.canonical_rjcode)
            if original and original != normalized_bonus:
                originals.add(original)
        return originals

    def _filter_hidden_hits_for_target_links_sync(
        self,
        db,
        *,
        circle_id: str,
        hidden_hits: Sequence[DLsiteProductProbeFeature],
        target_original_rjcodes: Sequence[str],
        release_date: str = "",
        selected_anchor_candidates: Optional[Iterable[str]] = None,
    ) -> List[DLsiteProductProbeFeature]:
        target_set = set(self._dedupe(target_original_rjcodes))
        if not target_set:
            return list(hidden_hits or [])
        filtered: List[DLsiteProductProbeFeature] = []
        for feature in hidden_hits or []:
            if not self._selected_hidden_hit_matches_release_date(
                feature,
                release_date=release_date,
            ):
                continue
            linked_originals = self._explicit_bonus_original_rjcodes_sync(
                db,
                circle_id=circle_id,
                bonus_rjcode=feature.workno,
            )
            if linked_originals:
                if linked_originals & target_set:
                    filtered.append(feature)
                continue
            filtered.append(feature)
        return filtered

    def _load_reusable_hidden_bonus_features(
        self,
        *,
        circle_id: str,
        maker_id: str,
        release_date: str,
        target_original_rjcodes: Optional[Sequence[str]] = None,
        selected_anchor_candidates: Optional[Iterable[str]] = None,
    ) -> List[DLsiteProductProbeFeature]:
        normalized_maker = str(maker_id or "").strip().upper()
        normalized_date = self.normalize_date(release_date)
        if not normalized_maker or not normalized_date:
            return []
        db = SessionLocal()
        try:
            hit_rows = (
                db.query(DLsiteBonusProbeHitIndex)
                .filter(
                    DLsiteBonusProbeHitIndex.maker_id == normalized_maker,
                    DLsiteBonusProbeHitIndex.release_date == normalized_date,
                )
                .all()
            )
            hit_rjcodes = self._dedupe(
                row.bonus_rjcode
                for row in hit_rows
                if not circle_id or str(row.circle_id or "") in {"", circle_id}
            )
            features_by_rjcode: Dict[str, DLsiteProductProbeFeature] = {}
            cache_rows = []
            if hit_rjcodes:
                cache_rows.extend(self._cache_rows_by_rjcodes_sync(db, hit_rjcodes))
            cache_rows.extend(
                db.query(DLsiteBonusProbeCache)
                .filter(
                    DLsiteBonusProbeCache.maker_id == normalized_maker,
                    DLsiteBonusProbeCache.release_date == normalized_date,
                    DLsiteBonusProbeCache.is_hidden_bonus_audio == True,  # noqa: E712
                )
                .all()
            )
            for row in cache_rows:
                feature = self._feature_from_cache_row(row)
                if self._hidden_bonus_matches(
                    feature,
                    maker_id=normalized_maker,
                    release_date=normalized_date,
                    confirmed_hit=self.normalize_rjcode(feature.workno) in hit_rjcodes,
                ):
                    normalized_workno = self.normalize_rjcode(feature.workno)
                    if normalized_workno:
                        features_by_rjcode[normalized_workno] = feature
            features = [
                features_by_rjcode[rjcode]
                for rjcode in sorted(features_by_rjcode, key=lambda item: (self._candidate_shard_key(item), item))
            ]
            return self._filter_hidden_hits_for_target_links_sync(
                db,
                circle_id=circle_id,
                hidden_hits=features,
                target_original_rjcodes=target_original_rjcodes or [],
                release_date=normalized_date,
                selected_anchor_candidates=selected_anchor_candidates,
            )
        finally:
            db.close()

    def _selected_targets_with_bonus_hits(
        self,
        *,
        circle_id: str,
        maker_id: str,
        release_date: str,
        target_rjcodes: Sequence[str],
        hidden_hits: Sequence[DLsiteProductProbeFeature],
        selected_anchor_candidates: Optional[Iterable[str]] = None,
    ) -> set[str]:
        normalized_targets = set(self._dedupe(target_rjcodes))
        if not circle_id or not normalized_targets or not hidden_hits:
            return set()
        normalized_maker = str(maker_id or "").strip().upper()
        normalized_date = self.normalize_date(release_date)
        db = SessionLocal()
        try:
            target_rows = (
                db.query(CircleWork)
                .filter(
                    CircleWork.circle_id == circle_id,
                    CircleWork.is_bonus_work == False,  # noqa: E712
                    CircleWork.canonical_rjcode.in_(list(normalized_targets)),
                )
                .all()
            )
            target_rjcodes = self._dedupe(row.canonical_rjcode for row in target_rows)
            if not target_rjcodes:
                return set()
            covered: set[str] = set()
            for feature in hidden_hits or []:
                if not self._selected_hidden_hit_matches_release_date(
                    feature,
                    release_date=normalized_date,
                ):
                    continue
                if not self._hidden_bonus_matches(
                    feature,
                    maker_id=normalized_maker,
                    release_date=normalized_date,
                ):
                    continue
                linked_originals = self._explicit_bonus_original_rjcodes_sync(
                    db,
                    circle_id=circle_id,
                    bonus_rjcode=feature.workno,
                )
                explicit_targets = linked_originals & normalized_targets
                if explicit_targets:
                    covered.update(explicit_targets)
                    continue
                if linked_originals:
                    continue
                covered.update(normalized_targets)
            return covered
        finally:
            db.close()

    def _mark_original_probe_states_after_scan(
        self,
        *,
        circle_id: str,
        maker_id: str,
        release_date: str,
        hidden_hits: Sequence[DLsiteProductProbeFeature],
        target_original_rjcodes: Optional[Sequence[str]] = None,
    ) -> None:
        if not circle_id:
            return
        hidden_hits = self._exclude_coverless_bonus_features(hidden_hits)
        normalized_maker = str(maker_id or "").strip().upper()
        normalized_date = self.normalize_date(release_date)
        db = SessionLocal()
        try:
            original_rows = (
                db.query(CircleWork)
                .filter(CircleWork.circle_id == circle_id, CircleWork.is_bonus_work == False)  # noqa: E712
                .all()
            )
            target_set = set(self._dedupe(target_original_rjcodes or []))
            if target_set:
                original_rows = [
                    row
                    for row in original_rows
                    if self.normalize_rjcode(row.canonical_rjcode) in target_set
                ]
            original_rjcodes = self._dedupe(row.canonical_rjcode for row in original_rows)
            if not original_rjcodes:
                return
            metadata_by_rj = {
                self.normalize_rjcode(metadata.rjcode): metadata
                for metadata in db.query(WorkMetadata)
                .filter(WorkMetadata.rjcode.in_(original_rjcodes))
                .all()
            }
            same_date_originals = []
            for row in original_rows:
                canonical = self.normalize_rjcode(row.canonical_rjcode)
                metadata = metadata_by_rj.get(canonical)
                if metadata is None or bool(metadata.is_bonus_work):
                    continue
                if normalized_maker and str(metadata.maker_id or "").strip().upper() != normalized_maker:
                    continue
                if (
                    not target_set
                    and normalized_date
                    and self.normalize_date(metadata.release_date) != normalized_date
                ):
                    continue
                same_date_originals.append(row)

            has_bonus_rjcodes: set[str] = set()
            for feature in hidden_hits or []:
                self._upsert_bonus_hit_index(
                    db,
                    circle_id=circle_id,
                    maker_id=normalized_maker,
                    release_date=feature.release_date or normalized_date,
                    bonus_rjcode=feature.workno,
                )
                original_row = self._select_original_work_for_bonus(
                    same_date_originals,
                    metadata_by_rj,
                    bonus_rjcode=feature.workno,
                    maker_id=normalized_maker,
                    release_date=feature.release_date or normalized_date,
                    trust_request_release_date=bool(target_set),
                    explicit_original_rjcodes=self._explicit_bonus_original_rjcodes_sync(
                        db,
                        circle_id=circle_id,
                        bonus_rjcode=feature.workno,
                    ),
                )
                if original_row is not None:
                    has_bonus_rjcodes.add(self.normalize_rjcode(original_row.canonical_rjcode))

            for row in same_date_originals:
                canonical = self.normalize_rjcode(row.canonical_rjcode)
                status = "has_bonus" if canonical in has_bonus_rjcodes or bool(row.has_bonus) else "no_bonus"
                self._upsert_original_probe_state(
                    db,
                    circle_id=circle_id,
                    maker_id=normalized_maker,
                    original_rjcode=canonical,
                    release_date=normalized_date,
                    status=status,
                )
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("[DLsite特典探测] 写入原作特典探测状态失败 circle=%s date=%s", circle_id, release_date, exc_info=True)
        finally:
            db.close()

    def _upsert_bonus_canonical_link(
        self, db, *, original_rjcode: str, bonus_rjcode: str, evidence_source: str = "dlsite_bonus_probe",
    ) -> None:
        original = self.normalize_rjcode(original_rjcode)
        bonus = self.normalize_rjcode(bonus_rjcode)
        if not original or not bonus or original == bonus:
            return
        row = (
            db.query(WorkCanonicalLink)
            .filter(
                WorkCanonicalLink.canonical_rjcode == original,
                WorkCanonicalLink.linked_rjcode == bonus,
            )
            .first()
        )
        if row is None:
            row = WorkCanonicalLink(
                id=str(uuid.uuid4()),
                canonical_rjcode=original,
                linked_rjcode=bonus,
            )
            db.add(row)
        row.link_type = "bonus"
        row.lang = ""
        row.evidence_source = evidence_source
        row.evidence_status = "verified"
        row.cached_at = datetime.now()
        row.updated_at = datetime.now()

    def _lock_bonus_probe_circle(self, db, circle_id: str) -> None:
        bind = db.get_bind()
        if bind.dialect.name != "postgresql":
            return
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"dlsite-bonus-probe:{circle_id}"},
        )

    def _exclude_coverless_bonus_features(
        self, features: Sequence[DLsiteProductProbeFeature]
    ) -> List[DLsiteProductProbeFeature]:
        if not features:
            return []
        facts = get_circle_image_cache_service().cover_facts(
            [self.normalize_rjcode(feature.workno) for feature in features]
        )
        return [
            feature for feature in features
            if facts.get(self.normalize_rjcode(feature.workno)) is True
        ]

    async def _ensure_bonus_hit_covers(
        self, features: Sequence[DLsiteProductProbeFeature]
    ) -> List[DLsiteProductProbeFeature]:
        """只有本地确认存在有效封面的探测结果才作为特典命中。"""
        if not features:
            return []
        cache = get_circle_image_cache_service()
        codes = self._dedupe(feature.workno for feature in features)
        facts = cache.cover_facts(codes)
        pending = [code for code in codes if facts.get(code) is None]
        gate = asyncio.Semaphore(6)

        async def ensure_cover(code: str) -> None:
            async with gate:
                await cache.ensure_local_for_filename(f"{code}.jpg", log_failure=False)

        if pending:
            await asyncio.gather(*(ensure_cover(code) for code in pending))
        return await asyncio.to_thread(self._exclude_coverless_bonus_features, features)

    def remove_coverless_bonus_works(self, rjcodes: Sequence[str]) -> int:
        """删除已确认无图的特典业务记录，保留无图标记作为后续探测的排除依据。"""
        codes = self._dedupe(rjcodes)
        facts = get_circle_image_cache_service().cover_facts(codes)
        excluded = {code for code in codes if facts.get(code) is False}
        if not excluded:
            return 0
        db = SessionLocal()
        affected_circles = set()
        affected_codes = set(excluded)
        removed = 0
        try:
            links = db.query(WorkCanonicalLink).filter(or_(
                WorkCanonicalLink.canonical_rjcode.in_(excluded),
                WorkCanonicalLink.linked_rjcode.in_(excluded),
            )).all()
            parents = {
                link.canonical_rjcode for link in links
                if link.link_type == "bonus" and link.canonical_rjcode not in excluded
            }
            affected_codes.update(link.canonical_rjcode for link in links)
            affected_codes.update(link.linked_rjcode for link in links)
            rows = db.query(CircleWork).filter(or_(
                CircleWork.canonical_rjcode.in_(affected_codes),
                CircleWork.display_rjcode.in_(excluded),
            )).all()
            affected_circles.update(row.circle_id for row in rows)
            for circle in sorted(affected_circles):
                self._lock_bonus_probe_circle(db, circle)
            for link in links:
                db.delete(link)
            db.query(DLsiteBonusProbeHitIndex).filter(
                DLsiteBonusProbeHitIndex.bonus_rjcode.in_(excluded)
            ).delete(synchronize_session=False)
            db.query(DLsiteBonusProbeCache).filter(
                DLsiteBonusProbeCache.rjcode.in_(excluded)
            ).update({DLsiteBonusProbeCache.is_hidden_bonus_audio: False}, synchronize_session=False)
            db.query(WorkMetadata).filter(
                WorkMetadata.rjcode.in_(excluded),
                WorkMetadata.is_bonus_work == True,  # noqa: E712
            ).delete(synchronize_session=False)
            db.flush()
            remaining_parents = {
                link.canonical_rjcode for link in db.query(WorkCanonicalLink).filter(
                    WorkCanonicalLink.canonical_rjcode.in_(parents),
                    WorkCanonicalLink.link_type == "bonus",
                    WorkCanonicalLink.evidence_status == "verified",
                ).all()
            } if parents else set()
            cleared_parents = parents - remaining_parents
            for row in rows:
                if row.canonical_rjcode in excluded and row.is_bonus_work:
                    db.delete(row)
                    removed += 1
                    continue
                row.linked_rjcodes = [
                    code for code in row.linked_rjcodes or [] if code not in excluded
                ]
                if row.display_rjcode in excluded:
                    row.display_rjcode = row.canonical_rjcode
                    metadata = db.query(WorkMetadata).filter_by(rjcode=row.canonical_rjcode).first()
                    row.title = (metadata.work_name if metadata else "") or row.canonical_rjcode
                if row.canonical_rjcode in cleared_parents:
                    row.has_bonus = False
            if cleared_parents:
                db.query(WorkMetadata).filter(WorkMetadata.rjcode.in_(cleared_parents)).update(
                    {WorkMetadata.has_bonus: False}, synchronize_session=False
                )
                # 删除命中不等于已完成整个日期扫描，回到待确认而不是直接写 no_bonus。
                db.query(DLsiteBonusOriginalProbeState).filter(
                    DLsiteBonusOriginalProbeState.original_rjcode.in_(cleared_parents),
                    DLsiteBonusOriginalProbeState.status == "has_bonus",
                ).delete(synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
        from .circle_completion_service import get_circle_completion_service

        circle_service = get_circle_completion_service()
        for code in affected_codes:
            circle_service._metadata_cache.pop(code, None)
        for circle in affected_circles:
            circle_service.invalidate_completion_view_cache(circle)
        return removed

    def _upsert_bonus_works(
        self,
        circle_id: str,
        maker_id: str,
        features: Sequence[DLsiteProductProbeFeature],
        *,
        probe_release_date: str = "",
        target_original_rjcodes: Optional[Sequence[str]] = None,
        exact_parents: Optional[Dict[str, str]] = None,
        edition_anchors: Optional[Dict[str, Any]] = None,
        evidence_source: str = "dlsite_bonus_probe",
        db_session=None,
    ) -> int:
        if not circle_id or not features:
            return 0
        # 语言是通用作品元数据，与是否满足特典展示封面条件无关。
        # 对已存在的特典行先补齐其自身语言，不能因后续的封面筛选而丢弃。
        language_features = {
            self.normalize_rjcode(feature.workno): str(feature.language or "").strip()
            for feature in features
            if self.normalize_rjcode(feature.workno) and str(feature.language or "").strip()
        }
        if language_features:
            language_db = db_session if db_session is not None else SessionLocal()
            should_close_language_db = db_session is None
            try:
                existing_rows = language_db.query(CircleWork).filter(
                    CircleWork.circle_id == circle_id,
                    CircleWork.canonical_rjcode.in_(list(language_features)),
                    CircleWork.is_bonus_work == True,  # noqa: E712
                ).all()
                changed = False
                changed_codes = []
                for row in existing_rows:
                    language = language_features.get(self.normalize_rjcode(row.canonical_rjcode))
                    if not language:
                        continue
                    facts = list(row.edition_facts or [])
                    own_fact = next((
                        fact for fact in facts
                        if fact.get("bonus") and self.normalize_rjcode(fact.get("rjcode")) == row.canonical_rjcode
                    ), None)
                    if own_fact and str(own_fact.get("lang") or "").strip() == language:
                        continue
                    facts = [
                        fact for fact in facts
                        if not (fact.get("bonus") and self.normalize_rjcode(fact.get("rjcode")) == row.canonical_rjcode)
                    ]
                    facts.append({"bonus": True, "rjcode": row.canonical_rjcode, "lang": language})
                    row.edition_facts = facts
                    row.updated_at = datetime.now()
                    changed = True
                    changed_codes.append(row.canonical_rjcode)
                if changed:
                    if should_close_language_db:
                        language_db.commit()
                    else:
                        language_db.flush()
                    from .circle_completion_service import get_circle_completion_service
                    circle_service = get_circle_completion_service()
                    for code in changed_codes:
                        circle_service._metadata_cache.pop(code, None)
                    circle_service.invalidate_completion_view_cache(circle_id)
            except Exception:
                language_db.rollback()
                raise
            finally:
                if should_close_language_db:
                    language_db.close()
        features = self._exclude_coverless_bonus_features(features)
        if not features:
            return 0
        normalized_probe_date = self.normalize_date(probe_release_date)
        db = db_session if db_session is not None else SessionLocal()
        inserted_or_updated = 0
        try:
            # 同一社团的日期 worker 可能命中相同 RJ；锁住整个事务，避免查后插入竞态。
            self._lock_bonus_probe_circle(db, circle_id)
            catalog = db.query(CircleCatalog).filter(CircleCatalog.circle_id == circle_id).first()
            maker_name = str((catalog.circle_name if catalog else "") or "").strip()
            if catalog:
                flags = {item for item in str(catalog.source_mask or "").split(",") if item}
                flags.add("dlsite")
                flags.add("dlsite_bonus_probe")
                catalog.source_mask = ",".join(sorted(flags))
                catalog.updated_at = datetime.now()

            originals = db.query(CircleWork).filter(
                CircleWork.circle_id == circle_id, CircleWork.is_bonus_work == False,  # noqa: E712
            )
            if exact_parents is not None:
                originals = originals.filter(CircleWork.canonical_rjcode.in_({
                    edition_anchors[parent]["canonical"] for parent in exact_parents.values()
                }))
            original_rows = originals.all()
            originals_by_code = {row.canonical_rjcode: row for row in original_rows}
            target_set = set(self._dedupe(target_original_rjcodes or []))
            if target_set:
                original_rows = [
                    row
                    for row in original_rows
                    if self.normalize_rjcode(row.canonical_rjcode) in target_set
                ]
            original_rjcodes = self._dedupe(row.canonical_rjcode for row in original_rows)
            metadata_by_rj: Dict[str, WorkMetadata] = {}
            if original_rjcodes:
                metadata_by_rj = {
                    self.normalize_rjcode(metadata.rjcode): metadata
                    for metadata in db.query(WorkMetadata)
                    .filter(WorkMetadata.rjcode.in_(original_rjcodes))
                    .all()
                }

            for feature in features:
                rjcode = self.normalize_rjcode(feature.workno)
                if not rjcode:
                    continue
                effective_release_date = self.normalize_date(feature.release_date) or normalized_probe_date
                self._upsert_bonus_hit_index(
                    db,
                    circle_id=circle_id,
                    maker_id=maker_id,
                    release_date=effective_release_date,
                    bonus_rjcode=rjcode,
                )
                exact_parent = ""
                if exact_parents is not None:
                    exact_parent = exact_parents[rjcode]
                    original_row = originals_by_code.get(edition_anchors[exact_parent]["canonical"])
                    official_aliases = set()
                    if original_row is not None:
                        for fact in original_row.edition_facts or []:
                            languages = fact.get("language_members") or {}
                            if not fact.get("bonus") and languages.get("JPN") == original_row.canonical_rjcode:
                                official_aliases.update(languages.values())
                    if original_row is None or exact_parent not in {
                        original_row.canonical_rjcode, *(original_row.linked_rjcodes or []), *official_aliases,
                    }:
                        raise ValueError("候选主作的发行关系已变更，请重新探测")
                else:
                    original_row = self._select_original_work_for_bonus(
                        original_rows,
                        metadata_by_rj,
                        bonus_rjcode=rjcode,
                        maker_id=maker_id,
                        release_date=effective_release_date,
                        trust_request_release_date=bool(target_set),
                        explicit_original_rjcodes=self._explicit_bonus_original_rjcodes_sync(
                            db, circle_id=circle_id, bonus_rjcode=rjcode,
                        ),
                    )
                original_rjcode = self.normalize_rjcode(original_row.canonical_rjcode) if original_row else ""
                metadata = db.query(WorkMetadata).filter(WorkMetadata.rjcode == rjcode).first()
                if metadata is None:
                    metadata = WorkMetadata(rjcode=rjcode)
                    db.add(metadata)
                metadata.work_name = feature.title or metadata.work_name or rjcode
                metadata.maker_id = maker_id or metadata.maker_id or ""
                metadata.maker_name = maker_name or metadata.maker_name or ""
                metadata.release_date = feature.release_date or effective_release_date or metadata.release_date or ""
                metadata.price_text = "0"
                metadata.is_bonus_work = True
                metadata.has_bonus = False
                metadata.bonus_info_checked_at = datetime.now()
                metadata.cached_at = datetime.now()
                metadata.expires_at = None

                row = (
                    db.query(CircleWork)
                    .filter(CircleWork.circle_id == circle_id, CircleWork.canonical_rjcode == rjcode)
                    .first()
                )
                if row is None:
                    row = CircleWork(id=str(uuid.uuid4()), circle_id=circle_id, canonical_rjcode=rjcode)
                    db.add(row)
                row.display_rjcode = rjcode
                row.title = feature.title or row.title or rjcode
                row.maker_id = maker_id or row.maker_id or ""
                row.maker_name = maker_name or row.maker_name or ""
                row.price_text = "0"
                row.is_bonus_work = True
                row.has_bonus = False
                row.has_dlsite = True
                row.has_asmr_one = False
                own_language = str(feature.language or "").strip()
                if own_language:
                    row.edition_facts = [{
                        "bonus": True,
                        "rjcode": rjcode,
                        "lang": own_language,
                    }]
                row.linked_rjcodes = self._merge_rjcodes([], exact_parent or original_rjcode, rjcode)
                flags = {item for item in str(row.source_mask or "").split(",") if item}
                if exact_parent:
                    flags.discard(edition_bonus.PENDING)
                flags.add("dlsite")
                flags.add("dlsite_bonus_probe")
                row.source_mask = ",".join(sorted(flags))
                row.dlsite_cached_at = datetime.now()
                row.updated_at = datetime.now()

                if original_row is not None and original_rjcode:
                    if not exact_parent:
                        original_row.linked_rjcodes = self._merge_rjcodes(
                            original_row.linked_rjcodes or [original_row.display_rjcode or original_rjcode],
                            original_rjcode,
                            rjcode,
                        )
                    original_row.has_bonus = True
                    original_flags = {item for item in str(original_row.source_mask or "").split(",") if item}
                    original_flags.add("dlsite_bonus_probe")
                    original_row.source_mask = ",".join(sorted(original_flags))
                    original_row.updated_at = datetime.now()
                    original_metadata = metadata_by_rj.get(original_rjcode)
                    if original_metadata is not None:
                        original_metadata.has_bonus = True
                        original_metadata.cached_at = datetime.now()
                    self._upsert_original_probe_state(
                        db,
                        circle_id=circle_id,
                        maker_id=maker_id,
                        original_rjcode=original_rjcode,
                        release_date=effective_release_date,
                        status="has_bonus",
                    )
                    self._upsert_bonus_canonical_link(
                        db,
                        original_rjcode=exact_parent or original_rjcode,
                        bonus_rjcode=rjcode,
                        evidence_source=evidence_source,
                    )
                inserted_or_updated += 1
            if db_session is None:
                db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            if db_session is None:
                db.close()

        if db_session is None:
            self._invalidate_bonus_writes(circle_id, [feature.workno for feature in features])
        return inserted_or_updated

    def _invalidate_bonus_writes(self, circle_id, codes):
        try:
            from .circle_completion_service import get_circle_completion_service

            circle_service = get_circle_completion_service()
            circle_service.invalidate_completion_view_cache(circle_id)
            for code in codes:
                circle_service._metadata_cache.pop(self.normalize_rjcode(code), None)
        except Exception:
            logger.debug("[DLsite特典探测] 失效社团补全缓存失败 circle_id=%s", circle_id, exc_info=True)

    def resolve_circle_context(self, circle_id: str, maker_id: str = "") -> Dict[str, str]:
        normalized_circle_id = str(circle_id or "").strip()
        normalized_maker_id = str(maker_id or "").strip().upper()
        db = SessionLocal()
        try:
            catalog = db.query(CircleCatalog).filter(CircleCatalog.circle_id == normalized_circle_id).first()
            if catalog and not normalized_maker_id:
                identity = (
                    db.query(CircleExternalIdentity)
                    .filter(CircleExternalIdentity.circle_name_normalized == catalog.circle_name_normalized)
                    .first()
                )
                normalized_maker_id = str((identity.maker_id if identity else "") or "").strip().upper()
            if not normalized_maker_id:
                row = (
                    db.query(CircleWork)
                    .filter(CircleWork.circle_id == normalized_circle_id, CircleWork.maker_id != "")
                    .first()
                )
                normalized_maker_id = str((row.maker_id if row else "") or "").strip().upper()
            return {
                "circle_id": normalized_circle_id,
                "circle_name": str((catalog.circle_name if catalog else "") or "").strip(),
                "maker_id": normalized_maker_id,
            }
        finally:
            db.close()

    def list_indexed_release_dates(self, circle_id: str, maker_id: str = "", *, mode: str = "normal") -> List[str]:
        context = self.resolve_circle_context(circle_id, maker_id)
        normalized_maker_id = context["maker_id"]
        normalized_circle_id = context["circle_id"]
        db = SessionLocal()
        try:
            rows = db.query(CircleWork).filter(CircleWork.circle_id == normalized_circle_id).all()
            worknos = self._public_original_worknos_from_rows(rows)
            if not worknos:
                return []
            query = db.query(WorkMetadata).filter(WorkMetadata.rjcode.in_(worknos), WorkMetadata.release_date != None)  # noqa: E711
            if normalized_maker_id:
                query = query.filter(WorkMetadata.maker_id == normalized_maker_id)
            completed_states = {
                (
                    self.normalize_rjcode(row.original_rjcode),
                    self.normalize_date(row.release_date),
                )
                for row in db.query(DLsiteBonusOriginalProbeState)
                .filter(
                    DLsiteBonusOriginalProbeState.circle_id == normalized_circle_id,
                    DLsiteBonusOriginalProbeState.original_rjcode.in_(worknos),
                    DLsiteBonusOriginalProbeState.strategy_version == self.PROBE_STRATEGY_VERSION,
                    DLsiteBonusOriginalProbeState.status.in_(("no_bonus", "has_bonus")),
                )
                .all()
            }
            dates = []
            for row in query.all():
                if bool(row.is_bonus_work) or is_unreleased(row.release_date):
                    continue
                normalized_date = self.normalize_date(row.release_date)
                if not normalized_date:
                    continue
                if (self.normalize_rjcode(row.rjcode), normalized_date) in completed_states:
                    continue
                if normalized_date not in dates:
                    dates.append(normalized_date)
            dates.sort(reverse=True)
            if str(mode or "normal") != "deep":
                dates = dates[:10]
            return dates
        finally:
            db.close()

    def _release_date_min_rj_map(self, *, circle_id: str, maker_id: str, dates: Sequence[str]) -> Dict[str, int]:
        normalized_circle_id = str(circle_id or "").strip()
        normalized_maker_id = str(maker_id or "").strip().upper()
        normalized_dates = [self.normalize_date(value) for value in dates or []]
        normalized_dates = [value for value in normalized_dates if value]
        if not normalized_circle_id or not normalized_dates:
            return {}

        db = SessionLocal()
        try:
            rows = db.query(CircleWork).filter(CircleWork.circle_id == normalized_circle_id).all()
            worknos = self._public_original_worknos_from_rows(rows)
            if not worknos:
                return {}
            query = db.query(WorkMetadata).filter(
                WorkMetadata.rjcode.in_(worknos),
                WorkMetadata.release_date.in_(normalized_dates),
            )
            if normalized_maker_id:
                query = query.filter(WorkMetadata.maker_id == normalized_maker_id)

            min_by_date: Dict[str, int] = {}
            for row in query.all():
                if bool(row.is_bonus_work):
                    continue
                release_date = self.normalize_date(row.release_date)
                number = self._rj_number(row.rjcode)
                if not release_date or not number:
                    continue
                current = min_by_date.get(release_date)
                if current is None or number[0] < current:
                    min_by_date[release_date] = number[0]
            return min_by_date
        finally:
            db.close()

    def _order_probe_release_dates(self, *, circle_id: str, maker_id: str, dates: Sequence[str]) -> List[str]:
        normalized_dates = [self.normalize_date(value) for value in dates or []]
        normalized_dates = [value for value in normalized_dates if value]
        deduped = self._dedupe(normalized_dates)
        min_rj_by_date = self._release_date_min_rj_map(
            circle_id=circle_id,
            maker_id=maker_id,
            dates=deduped,
        )
        return sorted(
            deduped,
            key=lambda release_date: (
                min_rj_by_date.get(release_date, 10**18),
                release_date,
            ),
        )

    def _start_probe_date_sync(
        self, *, circle_id, maker_id, release_date, gap_limit, mode, job_id, target_rjcodes,
        force_refresh=False,
    ) -> Optional[Dict[str, Any]]:
        """数据库会话只在工作线程内创建、提交和关闭。"""
        if target_rjcodes:
            self._persist_precise_release_dates(
                rjcodes=target_rjcodes, maker_id=maker_id, release_date=release_date,
            )
        db = SessionLocal()
        try:
            date_row = (
                db.query(DLsiteBonusProbeDate)
                .filter(
                    DLsiteBonusProbeDate.maker_id == maker_id,
                    DLsiteBonusProbeDate.release_date == release_date,
                    DLsiteBonusProbeDate.gap_limit == int(gap_limit),
                ).first()
            )
            if target_rjcodes and not force_refresh:
                states = self._completed_original_state_map(
                    db,
                    circle_id,
                    target_rjcodes,
                    release_date=release_date,
                )
                if set(target_rjcodes).issubset(states):
                    return {
                        "circle_id": circle_id, "maker_id": maker_id,
                        "release_date": release_date, "parse_status": "cached_completed",
                        "original_count": len(states), "original_concluded_count": len(states),
                        "original_pending_count": 0, "request_count": 0, "probe_count": 0,
                        "hit_count": 0, "inserted_count": 0,
                    }
            if not force_refresh and not target_rjcodes and self._can_reuse_completed_date_row(date_row, mode=mode):
                result = self._completed_date_row_result(
                    date_row, circle_id=circle_id, maker_id=maker_id,
                    release_date=release_date, mode=mode,
                )
                date_row.circle_id = circle_id or date_row.circle_id or ""
                date_row.mode = self._mode_key(mode)
                date_row.job_id = str(job_id or date_row.job_id or "")
                date_row.updated_at = datetime.now()
                db.commit()
                return result
            if date_row is None:
                date_row = DLsiteBonusProbeDate(
                    maker_id=maker_id, release_date=release_date, gap_limit=int(gap_limit),
                )
                db.add(date_row)
            date_row.circle_id = circle_id or date_row.circle_id or ""
            if not date_row.mode:
                date_row.mode = self._mode_key(mode)
            date_row.status = "processing"
            date_row.job_id = str(job_id or "")
            date_row.started_at = datetime.now()
            date_row.finished_at = None
            date_row.error_message = None
            db.commit()
            return None
        finally:
            db.close()

    def _requires_strategy_refresh_sync(
        self, *, circle_id, maker_id, release_date, gap_limit, mode, target_rjcodes,
    ) -> bool:
        db = SessionLocal()
        try:
            query = db.query(DLsiteBonusOriginalProbeState).filter(
                DLsiteBonusOriginalProbeState.circle_id == circle_id,
                DLsiteBonusOriginalProbeState.maker_id == maker_id,
            )
            if target_rjcodes:
                query = query.filter(DLsiteBonusOriginalProbeState.original_rjcode.in_(target_rjcodes))
                query = query.filter(DLsiteBonusOriginalProbeState.release_date == release_date)
            else:
                query = query.filter(DLsiteBonusOriginalProbeState.release_date == release_date)
            states = query.all()
            if states:
                return any(row.strategy_version != self.PROBE_STRATEGY_VERSION for row in states)
            row = db.query(DLsiteBonusProbeDate).filter(
                DLsiteBonusProbeDate.maker_id == maker_id,
                DLsiteBonusProbeDate.release_date == release_date,
                DLsiteBonusProbeDate.gap_limit == int(gap_limit),
            ).first()
            return row is not None and str(row.mode or "") != self._mode_key(mode)
        finally:
            db.close()

    def _filter_released_targets_sync(self, rjcodes: Sequence[str]) -> List[str]:
        db = SessionLocal()
        try:
            unreleased = {
                self.normalize_rjcode(row.rjcode)
                for row in db.query(WorkMetadata).filter(WorkMetadata.rjcode.in_(rjcodes)).all()
                if is_unreleased(row.release_date)
            }
            return [code for code in rjcodes if code not in unreleased]
        finally:
            db.close()

    def _filter_probe_date_hidden_hits_sync(self, **kwargs):
        db = SessionLocal()
        try:
            return self._filter_hidden_hits_for_target_links_sync(db, **kwargs)
        finally:
            db.close()

    def _fail_probe_date_sync(
        self, *, circle_id, maker_id, release_date, gap_limit, mode_key, error,
    ) -> None:
        db = SessionLocal()
        try:
            date_row = self._upsert_date_row(
                db, maker_id=maker_id, circle_id=circle_id,
                release_date=release_date, gap_limit=gap_limit,
            )
            if not date_row.mode:
                date_row.mode = mode_key
            date_row.status = "failed"
            date_row.error_message = str(error)[:2000]
            date_row.finished_at = datetime.now()
            db.commit()
        finally:
            db.close()

    async def _probe_edition_bonus_date(
        self, circle_id, maker_id, release_date, anchors, *, gap_limit, mode, batch_size,
        concurrency, force_refresh, progress_callback,
    ):
        codes = set(anchors)
        for anchor in anchors:
            number, width = self._rj_number(anchor)
            codes.update(f"RJ{n:0{width}d}" for n in range(number + 1, number + edition_bonus.WINDOW + 1))
        ordered = sorted(codes, key=lambda code: self._rj_number(code)[0])
        features, cached, requests = await self._load_or_probe_features(
            ordered, batch_size=batch_size, concurrency=concurrency, force_refresh=force_refresh,
            progress_callback=(
                (lambda checked, total: progress_callback({
                    "release_date": release_date, "checked_probe_count": checked, "probe_count": total,
                })) if progress_callback else None
            ),
        )
        result = {
            "circle_id": circle_id, "maker_id": maker_id, "release_date": release_date,
            "probe_count": len(ordered) - cached, "candidate_count": len(ordered),
            "cached_hit_count": cached, "request_count": requests, "public_count": len(anchors),
        }
        incomplete = any(code not in features or features[code].probe_status not in {"ok", "missing"}
                         for code in ordered)
        for code, anchor in anchors.items():
            feature = features.get(code)
            if not feature or not feature.exists or feature.maker_id != maker_id or (
                self.normalize_date(feature.release_date) != release_date
            ) or feature.price <= 0:
                incomplete = True
            else:
                anchor["title"] = feature.title
        result["incomplete"] = incomplete
        if incomplete:
            return {**result, "error_message": "发行组主作或候选区间未取得完整结果"}

        candidates = {
            code: feature for code, feature in features.items()
            if code not in anchors and self._selected_hidden_hit_matches_release_date(feature, release_date=release_date)
            and self._hidden_bonus_matches(feature, maker_id=maker_id, release_date=release_date)
        }
        cache = get_circle_image_cache_service()
        gate = asyncio.Semaphore(6)

        async def cover(code):
            async with gate:
                return await cache.ensure_local_for_filename(f"{code}.jpg", log_failure=False)

        facts = cache.cover_facts(candidates)
        unknown = [code for code in candidates if facts.get(code) is not False]
        await asyncio.gather(*(cover(code) for code in unknown))
        facts = cache.cover_facts(candidates)
        if any(facts.get(code) is None for code in candidates) or any(
            self._needs_dl_count_refresh(feature)
            and feature.maker_id == maker_id
            and self._selected_hidden_hit_matches_release_date(feature, release_date=release_date)
            for feature in features.values()
        ):
            return {**result, "incomplete": True, "error_message": "仍有特典候选未确认封面或下载数"}
        confirmed = {code: feature for code, feature in candidates.items() if facts.get(code) is True}
        # 窗口内同 maker 的付费商品（含其它发售日）都是编号前驱的边界。
        products = {
            code for code, feature in features.items()
            if feature.exists and feature.maker_id == maker_id and code not in candidates
            and (int(feature.price or 0) > 0 or bool(feature.is_sale))
        }
        return await asyncio.to_thread(
            edition_bonus.persist_scan, self, circle_id, maker_id, release_date, gap_limit, mode, anchors,
            confirmed, result, products,
        )

    async def probe_date(
        self,
        *,
        circle_id: str,
        maker_id: str,
        release_date: str,
        gap_limit: int = DEFAULT_GAP_LIMIT,
        batch_size: int = DEFAULT_BATCH_SIZE,
        concurrency: int = DEFAULT_CONCURRENCY,
        mode: str = "normal",
        job_id: str = "",
        target_rjcodes: Optional[Sequence[str]] = None,
        probe_progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        normalized_circle_id = str(circle_id or "").strip()
        normalized_maker_id = str(maker_id or "").strip().upper()
        normalized_date = self.normalize_date(release_date)
        if not normalized_circle_id:
            raise ValueError("缺少社团 ID")
        if not normalized_maker_id:
            raise ValueError("缺少 DLsite maker_id")
        if not normalized_date:
            raise ValueError("缺少发售日")
        if is_unreleased(release_date):
            return {
                "circle_id": normalized_circle_id, "maker_id": normalized_maker_id,
                "release_date": normalized_date, "skipped": True,
                "skip_reason": "unreleased", "hit_count": 0, "request_count": 0,
            }
        normalized_target_rjcodes = self._dedupe([
            normalized
            for normalized in (self.normalize_rjcode(value) for value in (target_rjcodes or []))
            if normalized
        ])
        if normalized_target_rjcodes:
            normalized_target_rjcodes = await asyncio.to_thread(
                self._filter_released_targets_sync, normalized_target_rjcodes,
            )
            if not normalized_target_rjcodes:
                return {
                    "circle_id": normalized_circle_id, "maker_id": normalized_maker_id,
                    "release_date": normalized_date, "skipped": True,
                    "skip_reason": "unreleased", "hit_count": 0, "request_count": 0,
                }
        if force_refresh and not normalized_target_rjcodes:
            raise ValueError("强制重查必须指定选中原作")
        anchors = await asyncio.to_thread(
            edition_bonus.indexed_family, self, normalized_circle_id, normalized_maker_id,
            normalized_date, normalized_target_rjcodes,
        )
        if anchors:
            return await self._probe_edition_bonus_date(
                normalized_circle_id, normalized_maker_id, normalized_date, anchors,
                gap_limit=gap_limit, mode=mode, batch_size=batch_size, concurrency=concurrency,
                force_refresh=force_refresh, progress_callback=probe_progress_callback,
            )
        refresh_negative = force_refresh or await asyncio.to_thread(
            self._requires_strategy_refresh_sync,
            circle_id=normalized_circle_id, maker_id=normalized_maker_id,
            release_date=normalized_date, gap_limit=gap_limit, mode=mode,
            target_rjcodes=normalized_target_rjcodes,
        )
        cache_options = {"force_refresh": True} if refresh_negative else {}
        mode_key = self._mode_key(mode)
        reused_result = await asyncio.to_thread(
            self._start_probe_date_sync,
            circle_id=normalized_circle_id, maker_id=normalized_maker_id,
            release_date=normalized_date, gap_limit=gap_limit, mode=mode,
            job_id=job_id, target_rjcodes=normalized_target_rjcodes,
            force_refresh=force_refresh,
        )
        if reused_result is not None:
            return reused_result

        request_count = 0
        cached_hit_count = 0
        inserted_count = 0
        selected_scope = bool(normalized_target_rjcodes)
        circle_edge_window = max(
            int(gap_limit or self.DEFAULT_GAP_LIMIT),
            self.DEFAULT_CIRCLE_EDGE_WINDOW,
        )
        selected_anchor_candidates: set[str] = set()
        hidden_hits_by_rjcode: Dict[str, DLsiteProductProbeFeature] = {}

        def remember_hidden_hits(
            features: Iterable[DLsiteProductProbeFeature],
            *,
            enforce_selected_relevance: bool = False,
        ) -> None:
            for feature in features or []:
                if not self._hidden_bonus_matches(feature, maker_id=normalized_maker_id, release_date=normalized_date):
                    continue
                if enforce_selected_relevance and selected_scope and not self._selected_hidden_hit_matches_release_date(
                    feature,
                    release_date=normalized_date,
                ):
                    continue
                normalized_workno = self.normalize_rjcode(feature.workno)
                if not normalized_workno:
                    continue
                hidden_hits_by_rjcode[normalized_workno] = feature

        try:
            reusable_hidden_hits = await asyncio.to_thread(
                self._load_reusable_hidden_bonus_features,
                circle_id=normalized_circle_id,
                maker_id=normalized_maker_id,
                release_date=normalized_date,
                target_original_rjcodes=normalized_target_rjcodes if selected_scope else None,
                selected_anchor_candidates=selected_anchor_candidates,
            )
            if reusable_hidden_hits:
                cached_hit_count += len(reusable_hidden_hits)
                remember_hidden_hits(reusable_hidden_hits)

            selected_cache_covered = False
            selected_probe_stopped_on_hit = False
            if selected_scope and hidden_hits_by_rjcode:
                confirmed_hits = await self._ensure_bonus_hit_covers(
                    list(hidden_hits_by_rjcode.values())
                )
                hidden_hits_by_rjcode = {
                    self.normalize_rjcode(feature.workno): feature for feature in confirmed_hits
                }
            if selected_scope and hidden_hits_by_rjcode:
                covered_targets = await asyncio.to_thread(
                    self._selected_targets_with_bonus_hits,
                    circle_id=normalized_circle_id,
                    maker_id=normalized_maker_id,
                    release_date=normalized_date,
                    target_rjcodes=normalized_target_rjcodes,
                    hidden_hits=list(hidden_hits_by_rjcode.values()),
                    selected_anchor_candidates=selected_anchor_candidates,
                )
                selected_cache_covered = set(normalized_target_rjcodes).issubset(covered_targets)

            public_worknos, date_page_worknos, date_page_boundary_worknos, parse_status = await self._load_public_worknos_for_date(
                normalized_circle_id,
                normalized_maker_id,
                normalized_date,
            )
            await asyncio.to_thread(
                self._persist_precise_release_dates,
                rjcodes=public_worknos,
                maker_id=normalized_maker_id,
                release_date=normalized_date,
            )
            if self._parse_status_blocks_conclusion(parse_status):
                error_message = f"DLsite 日期页解析异常，未产出特典结论：{normalized_date} ({parse_status})"
                # 日期页异常只阻止整日结论，不能丢弃此前已确认的缓存特典。
                if hidden_hits_by_rjcode:
                    confirmed_hits = await self._ensure_bonus_hit_covers(
                        list(hidden_hits_by_rjcode.values())
                    )
                    return await asyncio.to_thread(
                        self._finish_probe_date_result,
                        circle_id=normalized_circle_id,
                        maker_id=normalized_maker_id,
                        release_date=normalized_date,
                        gap_limit=gap_limit,
                        mode_key=mode_key,
                        hidden_hits=confirmed_hits,
                        target_original_rjcodes=normalized_target_rjcodes if selected_scope else None,
                        result={
                            "circle_id": normalized_circle_id,
                            "maker_id": normalized_maker_id,
                            "release_date": normalized_date,
                            "parse_status": parse_status,
                            "public_count": len(public_worknos),
                            "date_page_public_count": len(date_page_worknos),
                            "cached_hit_count": cached_hit_count,
                            "request_count": request_count,
                            "probe_count": 0,
                            "inserted_count": inserted_count,
                            "incomplete": True,
                            "error_message": error_message,
                            "reused_hit_index": True,
                        },
                    )
                raise RuntimeError(error_message)
            public_features, cached_hits, requests = await self._load_or_probe_features(
                public_worknos,
                batch_size=batch_size,
                concurrency=concurrency,
                expected_release_date=normalized_date,
                **cache_options,
            )
            cached_hit_count += cached_hits
            request_count += requests
            has_errors, error_samples = self._probe_features_block_conclusion(public_features.values())
            if has_errors:
                raise RuntimeError(f"DLsite 公开作品确认异常，未产出特典结论：{'; '.join(error_samples)}")
            sou_public = [
                workno
                for workno, feature in public_features.items()
                if self._public_sou_matches(feature, maker_id=normalized_maker_id, release_date=normalized_date)
            ]
            if selected_scope:
                circle_candidates = []
                circle_gap_count = 0
                circle_budget_reached = False
                next_date = (datetime.strptime(normalized_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                next_date_page_worknos, next_parse_status = await self._load_date_page_boundary_worknos(next_date)
                if self._parse_status_blocks_conclusion(next_parse_status):
                    raise RuntimeError(f"DLsite 次日日期页解析异常，未产出特典结论：{next_date} ({next_parse_status})")
                date_page_candidates, date_page_range_count, missing_date_boundary = self._build_selected_release_date_range_candidates(
                    normalized_target_rjcodes,
                    current_date_worknos=date_page_boundary_worknos,
                    next_date_worknos=next_date_page_worknos,
                )
                date_page_budget_reached = bool(missing_date_boundary)
                if not date_page_candidates:
                    selected_anchor_candidates = set(
                        self._build_anchor_edge_candidates(
                            normalized_target_rjcodes,
                            edge_window_limit=circle_edge_window,
                        )
                    )
                    circle_candidates = list(selected_anchor_candidates)
                    date_page_candidates, date_page_range_count = await asyncio.to_thread(
                        self._build_circle_neighbor_range_candidates,
                        circle_id=normalized_circle_id,
                        maker_id=normalized_maker_id,
                        anchor_worknos=normalized_target_rjcodes,
                    )
                    date_page_budget_reached = bool(missing_date_boundary and not date_page_candidates)
            else:
                circle_candidates, circle_gap_count, circle_budget_reached = self._build_gap_candidates(
                    sou_public,
                    gap_limit,
                    include_edges=True,
                    edge_window_limit=circle_edge_window,
                )
                date_page_candidates, date_page_range_count, date_page_budget_reached = self._build_range_candidates(
                    date_page_worknos,
                    range_limit=self.DEFAULT_DATE_RANGE_LIMIT,
                )
            raw_probe_candidates = self._dedupe([*circle_candidates, *date_page_candidates])
            cached_candidate_features = await asyncio.to_thread(
                self._load_cached_features_sync,
                raw_probe_candidates,
                **cache_options,
            )
            gap_count = circle_gap_count
            budget_reached = bool(circle_budget_reached or date_page_budget_reached)

            remember_hidden_hits(cached_candidate_features.values(), enforce_selected_relevance=True)
            if selected_scope and hidden_hits_by_rjcode:
                confirmed_hits = await self._ensure_bonus_hit_covers(
                    list(hidden_hits_by_rjcode.values())
                )
                hidden_hits_by_rjcode = {
                    self.normalize_rjcode(feature.workno): feature for feature in confirmed_hits
                }
            if selected_scope and hidden_hits_by_rjcode:
                covered_targets = await asyncio.to_thread(
                    self._selected_targets_with_bonus_hits,
                    circle_id=normalized_circle_id,
                    maker_id=normalized_maker_id,
                    release_date=normalized_date,
                    target_rjcodes=normalized_target_rjcodes,
                    hidden_hits=list(hidden_hits_by_rjcode.values()),
                    selected_anchor_candidates=selected_anchor_candidates,
                )
                selected_cache_covered = set(normalized_target_rjcodes).issubset(covered_targets)

            def emit_probe_progress(checked_count: int, total_count: int) -> None:
                if not probe_progress_callback:
                    return
                probe_progress_callback({
                    "release_date": normalized_date,
                    "checked_probe_count": int(checked_count or 0),
                    "probe_count": int(total_count or 0),
                })

            candidate_features: Dict[str, DLsiteProductProbeFeature] = dict(cached_candidate_features)
            candidate_waiters: Dict[str, asyncio.Future] = {}
            cached_hits = 0
            requests = 0
            candidate_shards: List[Dict[str, Any]] = []
            candidate_filter_stats = {"input": 0, "cached": 0, "active": 0, "cooldown": 0, "selected": 0, "leased": 0}
            leased_probe_candidates: List[str] = []
            should_probe_candidates = bool(selected_scope or not selected_cache_covered)
            if should_probe_candidates:
                candidate_shards, candidate_filter_stats = await self._lease_candidate_shards(
                    raw_probe_candidates,
                    shard_size=batch_size,
                    cached_features=cached_candidate_features,
                    waiters=candidate_waiters,
                )
                leased_probe_candidates = self._merge_candidate_shards(candidate_shards)
                emit_probe_progress(0, len(leased_probe_candidates))
                checked_before = 0
                try:
                    for shard in candidate_shards:
                        shard_candidates = list(shard.get("rjcodes") or [])
                        if not shard_candidates:
                            continue
                        shard_features, shard_cached_hits, shard_requests = await self._load_or_probe_features(
                            shard_candidates,
                            batch_size=batch_size,
                            concurrency=concurrency,
                            expected_release_date=normalized_date,
                            **cache_options,
                            progress_callback=lambda checked, total, offset=checked_before: emit_probe_progress(
                                offset + checked,
                                len(leased_probe_candidates),
                            ),
                        )
                        candidate_features.update(shard_features)
                        self._publish_candidate_features(shard_features)
                        cached_hits += shard_cached_hits
                        requests += shard_requests
                        remember_hidden_hits(shard_features.values(), enforce_selected_relevance=True)
                        if any(feature.probe_status == "error" for feature in shard_features.values()):
                            break
                        checked_before += len(shard_candidates)
                finally:
                    await self._release_candidate_shards(candidate_shards)
                # 必须先释放自己领取的全部区间，再等待其它日期，避免交叉等待死锁。
                if candidate_waiters:
                    try:
                        shared = await asyncio.wait_for(asyncio.gather(
                            *(asyncio.shield(future) for future in candidate_waiters.values())
                        ), timeout=600)
                        candidate_features.update({code: feature for code, feature in
                            zip(candidate_waiters, shared) if feature is not None})
                    except asyncio.TimeoutError:
                        pass
                    remember_hidden_hits(candidate_features.values(), enforce_selected_relevance=True)
            uncovered = [code for code in raw_probe_candidates if
                code not in candidate_features or
                candidate_features[code].probe_status not in {"ok", "missing"} or
                self._needs_dl_count_refresh(candidate_features[code])]
            cached_hit_count += cached_hits
            request_count += requests
            has_errors, error_samples = self._probe_features_block_conclusion(candidate_features.values())
            if has_errors:
                raise RuntimeError(f"DLsite RJ 探测异常，未产出特典结论：{'; '.join(error_samples)}")
            hidden_hits = list(hidden_hits_by_rjcode.values())
            if selected_scope:
                hidden_hits = await asyncio.to_thread(
                    self._filter_probe_date_hidden_hits_sync,
                    circle_id=normalized_circle_id,
                    hidden_hits=hidden_hits,
                    target_original_rjcodes=normalized_target_rjcodes,
                    release_date=normalized_date,
                    selected_anchor_candidates=selected_anchor_candidates,
                )
            hidden_hits = await self._ensure_bonus_hit_covers(hidden_hits)
            result = {
                "circle_id": normalized_circle_id,
                "maker_id": normalized_maker_id,
                "release_date": normalized_date,
                "parse_status": parse_status,
                "public_count": len(public_worknos),
                "date_page_public_count": len(date_page_worknos),
                "sou_public_count": len(sou_public),
                "gap_count": gap_count,
                "circle_gap_count": circle_gap_count,
                "circle_edge_window": circle_edge_window,
                "date_page_range_count": date_page_range_count,
                "date_page_range_limit": None if selected_scope else self.DEFAULT_DATE_RANGE_LIMIT,
                "date_page_range_unbounded": bool(selected_scope),
                "selected_scope": selected_scope,
                "target_rjcodes": normalized_target_rjcodes,
                "probe_count": len(leased_probe_candidates),
                "candidate_count": len(raw_probe_candidates),
                "raw_probe_count": len(raw_probe_candidates),
                "cached_candidate_count": int(candidate_filter_stats.get("cached") or 0),
                "candidate_filter_stats": candidate_filter_stats,
                "candidate_shard_count": len(candidate_shards),
                "selected_cache_covered": bool(selected_cache_covered),
                "selected_probe_stopped_on_hit": bool(selected_probe_stopped_on_hit),
                "candidate_shards": [
                    {key: shard[key] for key in ("index", "start_rjcode", "end_rjcode", "count")}
                    for shard in candidate_shards
                ],
                "cached_hit_count": cached_hit_count,
                "request_count": request_count,
                "hit_count": len(hidden_hits),
                "inserted_count": inserted_count,
                "budget_reached": bool(budget_reached),
                "incomplete": bool(should_probe_candidates and uncovered),
                "uncovered_candidate_count": len(uncovered),
                "hit_rjcodes": [feature.workno for feature in hidden_hits],
                "reused_hit_index": bool(reusable_hidden_hits),
            }
            return await asyncio.to_thread(
                self._finish_probe_date_result,
                circle_id=normalized_circle_id,
                maker_id=normalized_maker_id,
                release_date=normalized_date,
                gap_limit=gap_limit,
                mode_key=mode_key,
                hidden_hits=hidden_hits,
                target_original_rjcodes=normalized_target_rjcodes if selected_scope else None,
                result=result,
            )
        except Exception as exc:
            await asyncio.to_thread(
                self._fail_probe_date_sync,
                maker_id=normalized_maker_id, circle_id=normalized_circle_id,
                release_date=normalized_date, gap_limit=gap_limit,
                mode_key=mode_key, error=exc,
            )
            raise

    async def probe_circle_dates(
        self,
        *,
        circle_id: str,
        maker_id: str = "",
        release_dates: Optional[List[str]] = None,
        mode: str = "normal",
        gap_limit: int = DEFAULT_GAP_LIMIT,
        batch_size: int = DEFAULT_BATCH_SIZE,
        concurrency: int = DEFAULT_CONCURRENCY,
        job_id: str = "",
        selected_rjcodes_by_date: Optional[Dict[str, Sequence[str]]] = None,
        progress_callback: Optional[Callable[[int, str, Dict[str, Any]], None]] = None,
        cancel_callback: Optional[Callable[[], bool]] = None,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        limits = self.resolve_probe_runtime_limits(mode=mode, batch_size=batch_size, concurrency=concurrency)
        batch_size = int(limits["batch_size"])
        concurrency = int(limits["concurrency"])
        context = await asyncio.to_thread(self.resolve_circle_context, circle_id, maker_id)
        normalized_circle_id = context["circle_id"]
        normalized_maker_id = context["maker_id"]
        if not normalized_maker_id:
            raise ValueError("未找到该社团的 DLsite maker_id，请先建立社团索引")
        requested_dates = release_dates or (
            list(selected_rjcodes_by_date or {}) if force_refresh else []
        )
        dates = [self.normalize_date(value) for value in requested_dates]
        dates = [value for value in dates if value]
        if not dates:
            dates = await asyncio.to_thread(
                self.list_indexed_release_dates, normalized_circle_id, normalized_maker_id, mode=mode,
            )
        if not dates:
            raise ValueError("没有可探测的已索引发售日")
        dates = await asyncio.to_thread(
            self._order_probe_release_dates,
            circle_id=normalized_circle_id,
            maker_id=normalized_maker_id,
            dates=dates,
        )
        normalized_selected_by_date: Dict[str, List[str]] = {}
        for raw_date, raw_codes in dict(selected_rjcodes_by_date or {}).items():
            normalized_date = self.normalize_date(raw_date)
            if not normalized_date:
                continue
            normalized_codes = self._dedupe([
                normalized
                for normalized in (self.normalize_rjcode(value) for value in (raw_codes or []))
                if normalized
            ])
            if normalized_codes:
                normalized_selected_by_date[normalized_date] = normalized_codes
        if force_refresh:
            if not normalized_selected_by_date or any(date not in normalized_selected_by_date for date in dates):
                raise ValueError("强制重查必须为每个发售日指定选中原作")

        async with self._acquire_active_job_slot(job_id):
            return await self._probe_circle_dates_locked(
                context=context,
                dates=dates,
                mode=mode,
                gap_limit=gap_limit,
                batch_size=batch_size,
                concurrency=concurrency,
                job_id=job_id,
                selected_rjcodes_by_date=normalized_selected_by_date,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
                force_refresh=force_refresh,
            )

    async def _probe_circle_dates_locked(
        self,
        *,
        context: Dict[str, str],
        dates: List[str],
        mode: str,
        gap_limit: int,
        batch_size: int,
        concurrency: int,
        job_id: str = "",
        selected_rjcodes_by_date: Optional[Dict[str, Sequence[str]]] = None,
        progress_callback: Optional[Callable[[int, str, Dict[str, Any]], None]] = None,
        cancel_callback: Optional[Callable[[], bool]] = None,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        normalized_circle_id = context["circle_id"]
        normalized_maker_id = context["maker_id"]
        normalized_selected_by_date = dict(selected_rjcodes_by_date or {})
        results: List[Dict[str, Any]] = []
        total = len(dates)
        date_order = {release_date: index for index, release_date in enumerate(dates)}
        worker_count = max(1, min(int(concurrency or self.DEFAULT_CONCURRENCY), total))
        product_info_concurrency = self._product_info_concurrency_for_workers(worker_count)
        queue: asyncio.Queue[Tuple[int, str]] = asyncio.Queue()
        result_lock = asyncio.Lock()
        stop_event = asyncio.Event()
        for index, release_date in enumerate(dates, start=1):
            queue.put_nowait((index, release_date))

        async def append_result(result: Dict[str, Any]) -> int:
            async with result_lock:
                results.append(result)
                return sum(int(item.get("probe_count") or 0) for item in results)

        def completed_probe_count_snapshot() -> int:
            return sum(int(item.get("probe_count") or 0) for item in results)

        async def probe_worker(worker_index: int) -> None:
            worker_label = f"并发 {worker_index}/{worker_count}"
            while True:
                if stop_event.is_set():
                    return
                if cancel_callback and cancel_callback():
                    stop_event.set()
                    raise asyncio.CancelledError()
                try:
                    index, release_date = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return

                completed_probe_count = completed_probe_count_snapshot()
                if progress_callback:
                    progress_callback(
                        max(1, int(((index - 1) / max(total, 1)) * 100)),
                        f"{worker_label} 探测 {release_date} 的 RJ 缺口",
                        {
                            "release_date": release_date,
                            "batch_index": index,
                            "batch_total": total,
                            "worker_index": worker_index,
                            "worker_total": worker_count,
                            "checked_probe_count": completed_probe_count,
                            "probe_count": completed_probe_count,
                        },
                    )

                def emit_date_probe_progress(meta: Dict[str, Any]) -> None:
                    if not progress_callback:
                        return
                    current_total = max(0, int((meta or {}).get("probe_count") or 0))
                    current_checked = max(0, int((meta or {}).get("checked_probe_count") or 0))
                    current_checked = min(current_checked, current_total) if current_total else current_checked
                    date_fraction = (current_checked / current_total) if current_total else 0
                    pct = max(1, min(99, int(((index - 1 + date_fraction) / max(total, 1)) * 100)))
                    latest_completed_probe_count = completed_probe_count_snapshot()
                    progress_callback(
                        pct,
                        f"{worker_label} 探测 {release_date} 的 RJ 缺口：{current_checked}/{current_total}",
                        {
                            "release_date": release_date,
                            "batch_index": index,
                            "batch_total": total,
                            "worker_index": worker_index,
                            "worker_total": worker_count,
                            "current_probe_checked_count": current_checked,
                            "current_probe_total_count": current_total,
                            "checked_probe_count": latest_completed_probe_count + current_checked,
                            "probe_count": latest_completed_probe_count + current_total,
                        },
                    )

                try:
                    result = await self.probe_date(
                        circle_id=normalized_circle_id,
                        maker_id=normalized_maker_id,
                        release_date=release_date,
                        gap_limit=gap_limit,
                        batch_size=batch_size,
                        concurrency=product_info_concurrency,
                        mode=mode,
                        job_id=job_id,
                        target_rjcodes=normalized_selected_by_date.get(release_date) or [],
                        probe_progress_callback=emit_date_probe_progress,
                        **({"force_refresh": True} if force_refresh else {}),
                    )
                except asyncio.CancelledError:
                    stop_event.set()
                    raise
                except Exception as exc:
                    if self._is_fatal_probe_exception(exc):
                        stop_event.set()
                        logger.error(
                            "[DLsite特典探测] 致命错误，停止剩余 worker job_id=%s worker=%s release_date=%s error=%s",
                            job_id,
                            worker_index,
                            release_date,
                            exc,
                            exc_info=True,
                        )
                        raise
                    result = self._failed_date_result(
                        circle_id=normalized_circle_id,
                        maker_id=normalized_maker_id,
                        release_date=release_date,
                        exc=exc,
                    )
                    logger.warning(
                        "[DLsite特典探测] 发售日局部失败，继续剩余 worker job_id=%s worker=%s release_date=%s error=%s",
                        job_id,
                        worker_index,
                        release_date,
                        exc,
                    )
                finally:
                    queue.task_done()

                completed_probe_count = await append_result(result)
                if progress_callback:
                    message = (
                        f"{worker_label} 探测失败 {release_date}：{str(result.get('error_message') or '')[:80]}"
                        if result.get("failed")
                        else f"{worker_label} 完成 {release_date}：命中 {result.get('hit_count', 0)} 个"
                    )
                    progress_callback(
                        min(99, int((len(results) / max(total, 1)) * 100)),
                        message,
                        {
                            "release_date": release_date,
                            "batch_index": index,
                            "batch_total": total,
                            "worker_index": worker_index,
                            "worker_total": worker_count,
                            "checked_probe_count": completed_probe_count,
                            "probe_count": completed_probe_count,
                            "last_result": result,
                        },
                    )

        worker_tasks = [asyncio.create_task(probe_worker(index)) for index in range(1, worker_count + 1)]
        try:
            await asyncio.gather(*worker_tasks)
        except asyncio.CancelledError:
            stop_event.set()
            for worker_task in worker_tasks:
                if not worker_task.done():
                    worker_task.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)
            raise
        except Exception:
            stop_event.set()
            for worker_task in worker_tasks:
                if not worker_task.done():
                    worker_task.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)
            raise
        results.sort(key=lambda item: date_order.get(str(item.get("release_date") or ""), total))
        failed_dates = [str(item.get("release_date") or "") for item in results if bool(item.get("failed"))]

        summary = {
            "circle_id": normalized_circle_id,
            "circle_name": context.get("circle_name") or "",
            "maker_id": normalized_maker_id,
            "mode": mode or "normal",
            "gap_limit": int(gap_limit or self.DEFAULT_GAP_LIMIT),
            "date_count": len(results),
            "public_count": sum(int(item.get("public_count") or 0) for item in results),
            "date_page_public_count": sum(int(item.get("date_page_public_count") or 0) for item in results),
            "sou_public_count": sum(int(item.get("sou_public_count") or 0) for item in results),
            "gap_count": sum(int(item.get("gap_count") or 0) for item in results),
            "circle_gap_count": sum(int(item.get("circle_gap_count") or 0) for item in results),
            "date_page_range_count": sum(int(item.get("date_page_range_count") or 0) for item in results),
            "probe_count": sum(int(item.get("probe_count") or 0) for item in results),
            "candidate_count": sum(int(item.get("candidate_count") or item.get("raw_probe_count") or 0) for item in results),
            "raw_probe_count": sum(int(item.get("raw_probe_count") or item.get("candidate_count") or 0) for item in results),
            "cached_candidate_count": sum(int(item.get("cached_candidate_count") or 0) for item in results),
            "cached_hit_count": sum(int(item.get("cached_hit_count") or 0) for item in results),
            "request_count": sum(int(item.get("request_count") or 0) for item in results),
            "hit_count": sum(int(item.get("hit_count") or 0) for item in results),
            "inserted_count": sum(int(item.get("inserted_count") or 0) for item in results),
            "original_count": sum(int(item.get("original_count") or 0) for item in results),
            "original_concluded_count": sum(int(item.get("original_concluded_count") or 0) for item in results),
            "original_pending_count": sum(int(item.get("original_pending_count") or 0) for item in results),
            "original_has_bonus_count": sum(int(item.get("original_has_bonus_count") or 0) for item in results),
            "original_no_bonus_count": sum(int(item.get("original_no_bonus_count") or 0) for item in results),
            "skipped_count": sum(1 for item in results if bool(item.get("skipped"))),
            "incomplete_count": sum(1 for item in results if bool(item.get("incomplete"))),
            "failed_count": len(failed_dates),
            "failed_dates": failed_dates,
            "budget_reached": any(bool(item.get("budget_reached")) for item in results),
            "dates": results,
        }
        return summary

    def get_circle_status(self, circle_id: str, limit: int = 20) -> Dict[str, Any]:
        normalized_circle_id = str(circle_id or "").strip()
        db = SessionLocal()
        try:
            rows = (
                db.query(DLsiteBonusProbeDate)
                .filter(DLsiteBonusProbeDate.circle_id == normalized_circle_id)
                .order_by(DLsiteBonusProbeDate.updated_at.desc())
                .limit(max(1, int(limit or 20)))
                .all()
            )
            return {
                "circle_id": normalized_circle_id,
                "items": [row.to_dict() for row in rows],
                "total": len(rows),
                "latest": rows[0].to_dict() if rows else None,
            }
        finally:
            db.close()


_dlsite_bonus_probe_service: Optional[DLsiteBonusProbeService] = None


def get_dlsite_bonus_probe_service() -> DLsiteBonusProbeService:
    global _dlsite_bonus_probe_service
    if _dlsite_bonus_probe_service is None:
        _dlsite_bonus_probe_service = DLsiteBonusProbeService()
    return _dlsite_bonus_probe_service
