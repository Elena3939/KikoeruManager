from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

from sqlalchemy import func, or_

from ..config.settings import get_config
from ..models.database import (
    ASMRDownloadSession,
    ASMRResourceRecord,
    CircleExternalIdentity,
    ASMRWork,
    CircleCatalog,
    CircleWork,
    DLsiteBonusOriginalProbeState,
    DLsiteBonusProbeCache,
    DLsiteBonusProbeHitIndex,
    LibraryOwnedWork,
    LibrarySnapshot,
    SessionLocal,
    WorkCanonicalLink,
    WorkMetadata,
    get_local_now,
)
from .activity_log_service import log_circle_completion_event
from .asmr_download_service import (
    ASMR_PROBE_STATUS_AVAILABLE,
    ASMR_PROBE_STATUS_MISSING,
    ASMR_PROBE_STATUS_UNAVAILABLE,
    get_asmr_download_service,
)
from .asmr_resource_service import get_asmr_resource_service
from .circle_download_preview import CircleDownloadPreviewMixin
from .circle_dmm_bonus import dmm_bonus_parents, is_dmm_bonus_title
from .circle_editions import edition_fact, language_edition_codes, normalize_edition_fact, reciprocal
from .circle_image_cache_service import get_circle_image_cache_service
from .dlsite_service import (
    DLsiteWorkSummary, get_dlsite_service, listing_audio_work_type, listing_may_have_mixed_media,
    product_audio_work_type, product_may_have_mixed_media, with_dlsite_api_snapshot,
)
from .dlsite_bonus_probe_service import DLsiteBonusProbeService, get_dlsite_bonus_probe_service
from .metadata_service import MetadataService
from .preorder_release_refresh_service import load_due_preorder_works
from .release_dates import (
    is_unreleased,
    normalize_expected_release_date,
    release_date_end,
)
from .release_dates import is_unreleased as release_is_unreleased
from .ttl_cache import TTLCache

logger = logging.getLogger(__name__)


@dataclass
class CircleIndexPerfTracker:
    """单次社团索引的耗时 / 调用次数埋点收集器。

    设计目标：

    - **不引入新依赖**：纯 dataclass + ``time.monotonic()`` + 普通 dict 计数，
      不依赖 Prometheus / OpenTelemetry，避免冷启动复杂度。
    - **阶段维度记账**：以 ``with tracker.timed('candidate_collect')`` 标记阶段，
      自动写入 ``stage_ms``。``timed`` 支持 ``__enter__/__exit__`` 与 ``async with``。
    - **业务计数器维度记账**：``inc('kikoeru_search_calls')`` 风格，可在 P1-P8 各阶段
      累加；只对实际感兴趣的字段累加，未累加的字段不会进 detail，减少噪音。
    - **快照入日志**：``snapshot()`` 把 ``stage_ms`` / ``counters`` / ``total_ms``
      合成一份扁平 dict 写到 ``index_completed.detail['perf']``，方便后续基于
      操作历史导出。``snapshot()`` 可在任意阶段调用，方便 fail 时也能拿到部分数据。

    使用示例：

    ```python
    perf = CircleIndexPerfTracker()
    with perf.timed("phase1_external_snapshot"):
        await self._collect_external_snapshot(..., perf=perf)
    perf.inc("dlsite_summary_calls", 3)
    detail["perf"] = perf.snapshot()
    ```
    """
    stage_ms: Dict[str, float] = field(default_factory=dict)
    counters: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)
    started_at_monotonic: float = field(default_factory=time.monotonic)

    def inc(self, key: str, amount: int = 1) -> None:
        """累加业务计数器。``amount`` 可为负，但通常不应出现。"""
        if not key:
            return
        try:
            self.counters[key] += int(amount)
        except Exception:
            # counters 必须始终是 int → defaultdict(int) 的契约；
            # 任意上游写错类型时不要抛，记录后吞掉。
            logger.debug("[社团补全·perf] inc 类型异常 key=%s amount=%r", key, amount, exc_info=True)

    def add_stage(self, stage: str, duration_ms: float) -> None:
        """直接补登一段阶段耗时；``timed`` 内部就调它。"""
        if not stage:
            return
        try:
            ms = float(duration_ms)
        except Exception:
            return
        self.stage_ms[stage] = max(0.0, ms)

    def timed(self, stage: str) -> "_PerfStageScope":
        """上下文管理：``with perf.timed('phase'): ...``。"""
        return _PerfStageScope(self, stage)

    def add_diagnostics(self, entries: Any, *, limit: int = 20) -> None:
        """保留少量结构化诊断，避免把坏值或候选树无限写进任务详情。"""
        if not entries:
            return
        for entry in entries:
            if len(self.diagnostics) >= limit:
                break
            if isinstance(entry, dict):
                self.diagnostics.append(dict(entry))
            else:
                self.diagnostics.append({"reason": str(entry)[:120]})

    def snapshot(self) -> Dict[str, Any]:
        """打包写入 ``index_completed.detail['perf']``。``total_ms`` 是从 tracker 实例化
        起到 snapshot 调用为止的总耗时；和外层 ``index_circle_catalog`` 自己算的
        ``duration_ms`` 不必完全相同（外层覆盖 progress callback 等额外阶段）。
        """
        payload = {
            "total_ms": max(0, int((time.monotonic() - self.started_at_monotonic) * 1000)),
            "stage_ms": {k: int(round(v)) for k, v in self.stage_ms.items()},
            "counters": dict(self.counters),
        }
        if self.diagnostics:
            payload["diagnostics"] = self.diagnostics[:20]
        return payload


class _PerfStageScope:
    """``CircleIndexPerfTracker.timed`` 的上下文实现：进入时记 start、退出时算 ms。

    同时支持同步 ``with`` 和异步 ``async with``，因为阶段里既有同步聚合，
    也有 ``await asyncio.gather(...)`` 这种 awaitable。
    """

    __slots__ = ("_tracker", "_stage", "_started_at")

    def __init__(self, tracker: "CircleIndexPerfTracker", stage: str) -> None:
        self._tracker = tracker
        self._stage = stage
        self._started_at = 0.0

    def __enter__(self) -> "_PerfStageScope":
        self._started_at = time.monotonic()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._tracker.add_stage(self._stage, (time.monotonic() - self._started_at) * 1000)

    async def __aenter__(self) -> "_PerfStageScope":
        self._started_at = time.monotonic()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        self._tracker.add_stage(self._stage, (time.monotonic() - self._started_at) * 1000)


@dataclass
class CircleCompletionSnapshot:
    """社团补全任务的外部数据快照（Phase 1 一次性收集，Phase 2 纯本地查询不再触网）。

    设计要点：
    - **只显式持有"现有 TTL cache 没有"的数据**：ASMR.one 的 ``fetch_work_info`` /
      ``fetch_track_list`` 没有内部 cache，每次都打 HTTP，必须自建 snapshot。
    - **DLsite metadata / canonical** 走现有 ``_metadata_cache`` /
      ``_canonical_cache``。本地拥有态不在这里查远程服务，而是在聚合阶段由 ready
      库存索引投影到兼容字段。
    - ``candidate_rjcodes`` 是 Phase 1 的初始候选 RJ 列表（去重，含本地 /
      DLsite 等来源）；``all_rjcodes`` 是 candidate ∪ 全部 linked_rjcodes，是
      Phase 2 真正需要查 ASMR 的 RJ 全集。
    - ``canonical_rj_by_rj`` / ``chain_rjs_by_canonical`` 描述"作品链路"：
      同一部作品的原版 + 各语言翻译/重制版共享同一个 canonical RJ。

    用 ``contains_asmr(rj)`` / ``get_asmr_work_info(rj)`` / ``get_asmr_tracks(rj)``
    三个查询接口屏蔽内部 dict 结构，避免下游代码写 ``snapshot.asmr_work_info_by_rj.get()``
    再忘了 normalize。
    """
    candidate_rjcodes: List[str] = field(default_factory=list)
    all_rjcodes: List[str] = field(default_factory=list)
    asmr_work_info_by_rj: Dict[str, Optional[Dict[str, Any]]] = field(default_factory=dict)
    asmr_tracks_by_rj: Dict[str, Optional[List[Any]]] = field(default_factory=dict)
    # ★ 作品链路去重：rj -> 该 rj 所属的 canonical RJ（原版作品 RJ）。
    canonical_rj_by_rj: Dict[str, str] = field(default_factory=dict)
    # ★ 作品链路全集：canonical RJ -> 链上所有 RJ 的有序列表（含 canonical 自身、
    #   各语言翻译版、各重制版）。用于 ASMR 探测和库存索引命中归并。
    chain_rjs_by_canonical: Dict[str, List[str]] = field(default_factory=dict)
    # ★ canonical RJ -> canonical_info dict（含 ``linked_rjcodes`` / ``link_map``）。
    # Wave 2a 用 ``link_map`` 按"简中 > 繁中 > 原作 > 其他"语言优先级选 preferred，
    # 只对每条链路的 preferred 一条 RJ 探测 ASMR.one（命中即停 + miss 时按链上次序
    # fallback），把 ASMR.one HTTP 调用从"链上 N 条全量"压到 1-N 条按需。
    canonical_info_by_canonical: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def contains_asmr(self, rjcode: str) -> bool:
        """RJ 在 asmr.one 是否同时有 work_info + tracks（即可下载）。"""
        rj = (rjcode or "").upper()
        return bool(self.asmr_work_info_by_rj.get(rj)) and bool(self.asmr_tracks_by_rj.get(rj))

    def get_asmr_work_info(self, rjcode: str) -> Optional[Dict[str, Any]]:
        rj = (rjcode or "").upper()
        return self.asmr_work_info_by_rj.get(rj)

    def get_asmr_tracks(self, rjcode: str) -> Optional[List[Any]]:
        rj = (rjcode or "").upper()
        return self.asmr_tracks_by_rj.get(rj)

    def get_canonical_rj(self, rjcode: str) -> Optional[str]:
        """获取某个 RJ 所属作品链路的 canonical RJ；未知则返回 ``None``。"""
        rj = (rjcode or "").upper()
        return self.canonical_rj_by_rj.get(rj)

    def get_chain_rjs(self, canonical_rjcode: str) -> List[str]:
        """获取某个 canonical 链路上的全部 RJ（含 canonical 自身）。"""
        canonical = (canonical_rjcode or "").upper()
        return list(self.chain_rjs_by_canonical.get(canonical, ()))


class CircleCompletionService(CircleDownloadPreviewMixin):
    DL_SEARCH_URL = "https://www.dlsite.com/maniax/fsr/=/keyword/{keyword}"
    _COMPLETION_STATE_REDIS_TTL_SECONDS = 600
    _COMPLETION_PAGE_REDIS_TTL_SECONDS = 120
    _COMPLETION_SUMMARY_REDIS_TTL_SECONDS = 120
    _COMPLETION_CODES_REDIS_TTL_SECONDS = 120
    _COMPLETION_RECENT_REDIS_TTL_SECONDS = 30
    _COMPLETION_BUILD_LOCK_SECONDS = 12
    _COMPLETION_ALIAS_REDIS_TTL_SECONDS = 86400
    # 同名特典保留待验证候选，并按真实封面选择代表项；升级后重建历史视图缓存。
    _COMPLETION_CACHE_SCHEMA_VERSION = 30

    def __init__(self):
        self.metadata_service = MetadataService()
        self.dlsite_service = get_dlsite_service()
        self.asmr_service = get_asmr_download_service()
        self.asmr_resource_service = get_asmr_resource_service()
        # 长期运行下原裸 dict 会无界增长，全部换成 TTL+LRU 受控缓存：
        # 索引任务保留 24h，足够前端轮询；超 64 个并发任务才挤掉最老。
        self._index_jobs: TTLCache = TTLCache(max_size=64, ttl_seconds=86400, name="circle.index_jobs")
        # variant / probe 是 RJ × link_type × lang 维度，量大但单条小，给较大上限。
        self._public_variant_cache: TTLCache = TTLCache(max_size=4096, ttl_seconds=3600, name="circle.public_variant")
        self._asmr_probe_cache: TTLCache = TTLCache(max_size=2048, ttl_seconds=3600, name="circle.asmr_probe")
        self._mixed_media_audio_cache: TTLCache = TTLCache(
            max_size=8192, ttl_seconds=86400, name="circle.mixed_media_audio",
        )
        # metadata / canonical 单条体积大，限严些；1h TTL 足以覆盖一次社团补全流程。
        self._metadata_cache: TTLCache = TTLCache(max_size=512, ttl_seconds=3600, name="circle.metadata")
        self._completion_view_cache: TTLCache = TTLCache(max_size=128, ttl_seconds=600, name="circle.completion_view")
        self._completion_state_cache: TTLCache = TTLCache(max_size=128, ttl_seconds=180, name="circle.completion_state")
        self._completion_summary_cache: TTLCache = TTLCache(max_size=256, ttl_seconds=60, name="circle.completion_summary")
        self._completion_page_cache: TTLCache = TTLCache(max_size=512, ttl_seconds=60, name="circle.completion_page")
        self._completion_codes_cache: TTLCache = TTLCache(max_size=256, ttl_seconds=60, name="circle.completion_codes")
        self._completion_recent_cache: TTLCache = TTLCache(max_size=128, ttl_seconds=30, name="circle.completion_recent")
        self._inventory_translation_search_cache: TTLCache = TTLCache(
            max_size=2048,
            ttl_seconds=300,
            name="circle.inventory_translation_search",
        )
        self._completion_state_inflight: Dict[str, asyncio.Task] = {}
        self._completion_build_semaphore = asyncio.Semaphore(2)
        self._completion_scope_lock = asyncio.Lock()
        self._completion_scopes = TTLCache(max_size=512, ttl_seconds=180, name="circle.completion_scopes")
        self._completion_local_aliases: Dict[str, Set[str]] = {}
        self._completion_local_epoch = 0
        self._completion_local_versions: Dict[str, int] = {}
        self._completion_version_guard = threading.RLock()
        self._completion_pending_versions: Set[Tuple[Any, ...]] = set()
        self._completion_local_namespace = uuid.uuid4().hex
        self._completion_selection_cache = TTLCache(max_size=128, ttl_seconds=60, name="circle.completion_selection")
        self._completion_selection_locks = [threading.Lock() for _ in range(32)]
        self._completion_resource_locks = [threading.Lock() for _ in range(32)]
        self._completion_redis_lock_tokens: Dict[str, str] = {}
        self._completion_redis_lock_guard = threading.Lock()
        # ⚠ canonical cache 必须够大装下"大社团一次索引涉及的所有链路 RJ"：
        # 实测 RaRo（304 件）展开后涉及 ~1600 个 RJ，旧 max_size=1024 会触发 LRU 淘汰，
        # wave1 批量预热写进 1600 条但留下最后 1024 条，前 ~600 条全被踢出，
        # 导致 resolve_canonical_rj 仍然走 DB+HTTP 慢路径。
        self._canonical_cache: TTLCache = TTLCache(max_size=16384, ttl_seconds=3600, name="circle.canonical")
        self._download_preview_jobs: TTLCache = TTLCache(max_size=32, ttl_seconds=3600, name="circle.download_preview_jobs")
        # 下面两个原本就有 expires_at 字段，结构不变以兼容现有读写。
        self._kikoeru_circle_id_cache: Dict[str, tuple[str, float]] = {}
        self._local_download_fallback_cache: Dict[str, Any] = {"expires_at": 0.0, "data": {}}
        # P6 / P7：把"写库后才跑的耗时工作"挪到后台。同 circle_id 同时只跑一个，避免连续点击索引
        # 触发并发任务竞争 DLsite / 图片 CDN，并让上层任务真正能"用户点击 → 索引完成"快速返回。
        self._cover_cache_tasks: Dict[str, asyncio.Task] = {}
        self._cover_alias_restore_tasks: Dict[str, asyncio.Task] = {}
        self._cover_alias_restore_pending: Dict[str, Set[Tuple[str, str]]] = {}
        self._bonus_refresh_tasks: Dict[str, asyncio.Task] = {}
        # 本地拥有态全量快照只允许后台维护；单社团索引点击路径必须走当前社团局部核对。
        # 线上日志显示首次全量 await 会在 "同步本地拥有态索引" 卡 80s+，期间前端轮询和 SSE 都会被拖慢。
        self._local_owned_sync_state: Dict[str, Any] = {
            "last_completed_at": 0.0,
            "background_task": None,  # type: Optional[asyncio.Task]
        }
        # ⚠ 性能优化：wave1 批量写 WorkCanonicalLink 的 buffer。
        # ``resolve_canonical_rj`` 默认每次 RJ 解析完都立即 ``commit()``，wave1 阶段
        # 587 个 RJ 串行触发数据库写入，加上 SessionLocal/SELECT 同步阻塞
        # event loop，让 ``wave1_sem=20`` 实际退化为接近串行（实测 16-19 分）。
        # ``_canonical_buffered_writes()`` with 块期间设为 list，``resolve_canonical_rj``
        # 把待写 ``(canonical_rjcode, link_rows)`` append 到这里，with 退出时一次性
        # 批量 DELETE + INSERT + COMMIT。设为 ``None`` 表示走原直写路径。
        self._canonical_write_buffer: Optional[List[Tuple[str, List[Dict[str, Any]]]]] = None
        self._canonical_write_lock = threading.Lock()
        # ⚠ 性能修复：`_fetch_metadata_dict` 单飞锁。
        # 实测 322 件作品社团索引 ``stage_prepare_candidates`` 耗时 16 分钟，root cause 是
        # 278 个 candidate 并发 await 同一个 ~150 个 canonical 的 metadata，每个 canonical
        # 都被多个 candidate 同时打 → in-memory cache miss + DB miss + 触网，惊群效应。
        # 单飞锁保证同一 RJ 同一时刻只 await 一次真实 fetch，剩下的等结果。
        # **不**用 Lock，因为锁本身需要先取再释，重入会卡死；用 Future 字典 ``inflight[rj]``：
        #   - first arrival 创建 Future、跑 fetch、set_result
        #   - 后续 arrival 直接 await 现有 Future、零网络
        # Future 完成后立刻清出字典，让后续真正 refresh 的 path 仍能触网。
        self._metadata_inflight: Dict[str, asyncio.Future] = {}

    def _completion_view_cache_key(
        self,
        circle_id_or_query: str,
        *,
        only_missing: bool = False,
        only_downloadable: bool = False,
        include_dl_only: bool = True,
    ) -> str:
        return "|".join([
            str(circle_id_or_query or "").strip(),
            "missing=1" if only_missing else "missing=0",
            "downloadable=1" if only_downloadable else "downloadable=0",
            "dlonly=1" if include_dl_only else "dlonly=0",
        ])

    def _completion_cache_scope(self, value: Any) -> str:
        text = str(value or "").strip() or "_"
        text = re.sub(r"[\s\r\n\t|:]+", "-", text)
        return text[:160] or "_"

    def _completion_hash_payload(self, payload: Any) -> str:
        try:
            raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
        except Exception:
            raw = repr(payload)
        return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:24]

    def _completion_state_builder_overridden(self) -> bool:
        return "_build_completion_view_state" in self.__dict__

    def _completion_redis_service(self):
        try:
            from .redis_service import get_redis_service

            service = get_redis_service()
            if not service.is_enabled():
                return None
            return service
        except Exception:
            logger.debug("[社团补全·缓存] Redis service 获取失败", exc_info=True)
            return None

    def _completion_redis_get_json(self, type_name: str, item_id: str) -> Any:
        service = self._completion_redis_service()
        if service is None:
            return None
        try:
            return service.get_json("circle-completion", type_name, item_id)
        except Exception:
            logger.debug("[社团补全·缓存] Redis 读取失败 type=%s key=%s", type_name, item_id, exc_info=True)
            return None

    def _completion_redis_set_json(self, type_name: str, item_id: str, payload: Any, *, ttl_seconds: int) -> None:
        service = self._completion_redis_service()
        if service is None:
            return
        try:
            service.set_json("circle-completion", type_name, item_id, payload, ttl_seconds=ttl_seconds)
        except Exception:
            logger.debug("[社团补全·缓存] Redis 写入失败 type=%s key=%s", type_name, item_id, exc_info=True)

    def _completion_redis_client(self):
        service = self._completion_redis_service()
        if service is None:
            return None, None
        try:
            client = service.client(required=False)
            return service, client
        except Exception:
            logger.debug("[社团补全·缓存] Redis client 获取失败", exc_info=True)
            return service, None

    def _completion_redis_int(self, *parts: Any) -> int:
        service, client = self._completion_redis_client()
        if service is None or client is None:
            return 0
        try:
            raw = client.get(service.key("circle-completion", *parts))
            return max(0, int(raw or 0))
        except Exception:
            logger.debug("[社团补全·缓存] Redis 版本读取失败 parts=%s", parts, exc_info=True)
            return 0

    def _completion_redis_incr(self, *parts: Any) -> int:
        with self._completion_version_guard:
            self._completion_pending_versions.add(parts)
            service, client = self._completion_redis_client()
            if service is None or client is None:
                return 0
            try:
                value = int(client.incr(service.key("circle-completion", *parts)) or 0)
                self._completion_pending_versions.discard(parts)
                return value
            except Exception:
                logger.debug("[社团补全·缓存] Redis 版本递增失败 parts=%s", parts, exc_info=True)
                return 0

    def _completion_version_tag(self, circle_id_or_query: str) -> str:
        scope = self._completion_cache_scope(circle_id_or_query)
        with self._completion_version_guard:
            service, client = self._completion_redis_client()
            if service is not None and client is not None:
                try:
                    # 异常期间的失效先补发，再恢复跨实例共享的版本键。
                    for parts in list(self._completion_pending_versions):
                        client.incr(service.key("circle-completion", *parts))
                        self._completion_pending_versions.discard(parts)
                    raw_epoch, raw_version = client.mget([
                        service.key("circle-completion", "epoch", "global"),
                        service.key("circle-completion", "version", scope),
                    ])
                    epoch = max(0, int(raw_epoch or 0))
                    version = max(0, int(raw_version or 0))
                    return f"s{self._COMPLETION_CACHE_SCHEMA_VERSION}:d{date.today().isoformat()}:e{epoch}:v{version}"
                except Exception:
                    logger.debug("[社团补全·缓存] Redis 版本同步失败", exc_info=True)
            return f"s{self._COMPLETION_CACHE_SCHEMA_VERSION}:d{date.today().isoformat()}:local:{self._completion_local_namespace}:e{self._completion_local_epoch}:v{self._completion_local_versions.get(scope, 0)}"

    def _completion_resource_version_tag(self, scope):
        scope = self._completion_cache_scope(scope)
        from ..models.database import LibraryIndexStatus
        with SessionLocal() as db:
            index_rows = db.query(LibraryIndexStatus.library_id, LibraryIndexStatus.status,
                LibraryIndexStatus.active_generation, LibraryIndexStatus.materialized_seq,
                LibraryIndexStatus.accepted_seq, LibraryIndexStatus.view_revision).order_by(LibraryIndexStatus.library_id).all()
            from .circle_subtitle_repair_service import get_circle_subtitle_repair_service
            subtitle_version, _ = get_circle_subtitle_repair_service().target_index_version(db)
        index_tag = self._completion_hash_payload([[list(row) for row in index_rows], subtitle_version])
        service, client = self._completion_redis_client()
        if service is not None and client is not None:
            try:
                return str(client.get(service.key('circle-completion', 'resource-version', scope)) or 0) + ':i' + index_tag
            except Exception:
                logger.debug('读取资源覆盖层版本失败', exc_info=True)
        return str(self._completion_local_versions.get('resource:' + scope, 0)) + ':i' + index_tag

    def _completion_version_tags(self, scope):
        """一次线程派发读取基础版本和资源版本，保留两者独立语义。"""
        return (
            self._completion_version_tag(scope),
            self._completion_resource_version_tag(scope),
        )

    def invalidate_completion_resource_cache(self, circle_id):
        """来源变化不失效基础作品、元数据与特典关系。"""
        with self._completion_version_guard:
            scopes = self._completion_alias_scopes_for_invalidation(circle_id)
            for scope in scopes:
                key = 'resource:' + scope
                self._completion_local_versions[key] = self._completion_local_versions.get(key, 0) + 1
                self._completion_redis_incr('resource-version', scope)
            # 版本键阻止旧结果命中；同时释放本机旧代，避免每次探测留下一整社团副本。
            prefixes = tuple(f'{scope}|' for scope in scopes)
            for cache in (self._completion_selection_cache, self._completion_page_cache,
                          self._completion_summary_cache, self._completion_codes_cache):
                cache.invalidate_predicate(lambda key: isinstance(key, str) and key.startswith(prefixes))
            resource_prefixes = tuple(f'{scope}|resources|' for scope in scopes)
            self._completion_view_cache.invalidate_predicate(
                lambda key: isinstance(key, str) and key.startswith(resource_prefixes))
            self._completion_local_versions['recent'] = self._completion_local_versions.get('recent', 0) + 1
            self._completion_redis_incr('version', 'recent')
        return self._completion_resource_version_tag(circle_id)

    def _completion_items_with_resources(self, scope, state):
        if self._completion_state_builder_overridden():
            # 物化状态保存的是基础作品快照；妙蛙种子库 / YAAS 属于可变来源覆盖层，
            # 每次刷新或建立索引都必须从当前表状态重新装饰，不能直接返回裸 items。
            items = self._completion_prune_bonus_items(deepcopy(state['items']))
            from .resource_source_service import get_resource_source_service
            with SessionLocal() as db:
                get_resource_source_service().decorate_items(db, items)
                from .circle_subtitle_repair_service import get_circle_subtitle_repair_service
                get_circle_subtitle_repair_service().decorate_items(db, items)
            return items
        key = self._completion_query_cache_key('resources', scope, {})
        with self._completion_resource_locks[hash(key) % len(self._completion_resource_locks)]:
            cached = self._completion_l1_l2_get(self._completion_view_cache, 'resources', key, readonly=True)
            if cached is None:
                from .resource_source_service import get_resource_source_service
                items = self._completion_copy_resource_rows(state['items'])
                with SessionLocal() as db:
                    from .request_performance import measure_stage
                    with measure_stage("resource_decorate_ms"):
                        get_resource_source_service().decorate_items(db, items)
                    from .circle_subtitle_repair_service import get_circle_subtitle_repair_service
                    with measure_stage("subtitle_decorate_ms"):
                        get_circle_subtitle_repair_service().decorate_items(db, items)
                self._completion_l1_l2_set(self._completion_view_cache, 'resources', key, items,
                    ttl_seconds=self._COMPLETION_STATE_REDIS_TTL_SECONDS)
                cached = items
        return self._completion_copy_resource_rows(cached)

    @staticmethod
    def _completion_copy_resource_rows(rows):
        """只复制覆盖/归组会修改的容器；元数据只读共享，响应出口仍深拷贝隔离。"""
        return [{**row, 'bonus_works': CircleCompletionService._completion_copy_resource_rows(
            row.get('bonus_works') or [])} for row in rows]

    def _completion_state_cache_key(self, circle_id_or_query: str, version_tag: str) -> str:
        return f"{self._completion_cache_scope(circle_id_or_query)}|state|{version_tag}"

    def _completion_query_cache_key(self, kind: str, circle_id_or_query: str, params: Dict[str, Any], *, version_tag: Optional[str] = None, resource_version_tag: Optional[str] = None) -> str:
        payload = {"scope": self._completion_cache_scope(circle_id_or_query), "params": params}
        version = version_tag if version_tag is not None else self._completion_version_tag(circle_id_or_query)
        resource_version = resource_version_tag if resource_version_tag is not None else self._completion_resource_version_tag(circle_id_or_query)
        return f"{self._completion_cache_scope(circle_id_or_query)}|{kind}|{version}:r{resource_version}|{self._completion_hash_payload(payload)}"

    def _completion_recent_cache_key(self, keyword: str, limit: int) -> str:
        payload = {
            "keyword": self.normalize_circle_name(keyword),
            "limit": max(1, int(limit or 30)),
            "version": self._completion_version_tag("recent"),
        }
        return f"recent|{self._completion_hash_payload(payload)}"

    def _completion_alias_map_key(self, circle_scope: str) -> str:
        return f"{self._completion_cache_scope(circle_scope)}|aliases"

    def _completion_alias_cache_get(self, circle_scope: str) -> List[str]:
        payload = self._completion_redis_get_json("aliases", self._completion_alias_map_key(circle_scope))
        aliases = payload.get("aliases") if isinstance(payload, dict) else []
        result: List[str] = []
        for alias in aliases or []:
            scope = self._completion_cache_scope(alias)
            if scope and scope not in result:
                result.append(scope)
        return result

    def _completion_alias_cache_set(self, circle_scope: str, aliases: List[str]) -> None:
        normalized_circle = self._completion_cache_scope(circle_scope)
        normalized_aliases: List[str] = []
        for alias in [normalized_circle, *(aliases or [])]:
            scope = self._completion_cache_scope(alias)
            if scope and scope not in normalized_aliases:
                normalized_aliases.append(scope)
        self._completion_redis_set_json(
            "aliases",
            self._completion_alias_map_key(normalized_circle),
            {"circle_scope": normalized_circle, "aliases": normalized_aliases, "updated_at": datetime.now().isoformat()},
            ttl_seconds=self._COMPLETION_ALIAS_REDIS_TTL_SECONDS,
        )

    def _completion_register_aliases(self, circle_scope: str, aliases: List[str]) -> List[str]:
        normalized_circle = self._completion_cache_scope(circle_scope)
        merged = self._completion_alias_cache_get(normalized_circle)
        merged = list(dict.fromkeys([*merged, *self._completion_local_aliases.get(normalized_circle, set())]))
        for alias in [normalized_circle, *(aliases or [])]:
            scope = self._completion_cache_scope(alias)
            if scope and scope not in merged:
                merged.append(scope)
        self._completion_alias_cache_set(normalized_circle, merged)
        self._completion_local_aliases[normalized_circle] = set(merged)
        return merged

    def _completion_alias_scopes_for_invalidation(self, circle_id_or_query: str) -> List[str]:
        normalized_scope = self._completion_cache_scope(circle_id_or_query)
        aliases = self._completion_alias_cache_get(normalized_scope)
        aliases = list(dict.fromkeys([*aliases, *self._completion_local_aliases.get(normalized_scope, set())]))
        if normalized_scope not in aliases:
            aliases.insert(0, normalized_scope)
        return aliases

    def _completion_l1_l2_get(self, cache: TTLCache, redis_type: str, cache_key: str, *, readonly: bool = False) -> Optional[Any]:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached if readonly else deepcopy(cached)
        cached = self._completion_redis_get_json(redis_type, cache_key)
        if cached is not None:
            cache[cache_key] = cached
            return cached if readonly else deepcopy(cached)
        return None

    def _completion_l1_l2_set(
        self,
        cache: TTLCache,
        redis_type: str,
        cache_key: str,
        payload: Any,
        *,
        ttl_seconds: int,
    ) -> None:
        cache[cache_key] = deepcopy(payload)
        self._completion_redis_set_json(redis_type, cache_key, payload, ttl_seconds=ttl_seconds)

    def _completion_store_state_cache(self, requested_key: str, state: Dict[str, Any]) -> None:
        catalog = state.get("catalog") if isinstance(state, dict) else {}
        aliases = {self._completion_cache_scope(requested_key)}
        if isinstance(catalog, dict):
            circle_id = self._completion_cache_scope(catalog.get("circle_id"))
            if circle_id:
                aliases.add(circle_id)
                aliases.update(self._completion_register_aliases(circle_id, list(aliases)))
        for alias in aliases:
            cache_key = self._completion_state_cache_key(alias, self._completion_version_tag(alias))
            self._completion_l1_l2_set(
                self._completion_state_cache,
                "state",
                cache_key,
                state,
                ttl_seconds=self._COMPLETION_STATE_REDIS_TTL_SECONDS,
            )

    def _completion_try_acquire_build_lock(self, circle_id_or_query: str) -> Optional[str]:
        service, client = self._completion_redis_client()
        if service is None or client is None:
            return None
        scope = self._completion_cache_scope(circle_id_or_query)
        key = service.key("circle-completion", "build_lock", scope)
        token = uuid.uuid4().hex
        try:
            acquired = bool(client.set(key, token, nx=True, ex=self._COMPLETION_BUILD_LOCK_SECONDS))
        except Exception:
            logger.debug("[社团补全·缓存] Redis build lock 获取失败 circle=%s", circle_id_or_query, exc_info=True)
            return None
        if not acquired:
            return ""
        with self._completion_redis_lock_guard:
            self._completion_redis_lock_tokens[key] = token
        return key

    def _completion_release_build_lock(self, lock_key: Optional[str]) -> None:
        if not lock_key:
            return
        service, client = self._completion_redis_client()
        if service is None or client is None:
            return
        with self._completion_redis_lock_guard:
            token = self._completion_redis_lock_tokens.pop(lock_key, "")
        if not token:
            return
        try:
            client.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                1, lock_key, token,
            )
        except Exception:
            logger.debug("[社团补全·缓存] Redis build lock 释放失败 key=%s", lock_key, exc_info=True)

    async def _wait_for_completion_state_cache(self, cache_key: str) -> Optional[Dict[str, Any]]:
        for _ in range(20):
            await asyncio.sleep(0.06)
            cached = await asyncio.to_thread(self._completion_l1_l2_get, self._completion_state_cache, "state", cache_key, readonly=True)
            if isinstance(cached, dict):
                return cached
        return None

    def _resolve_completion_scope_sync(self, requested: str) -> str:
        db = SessionLocal()
        try:
            catalog = self._find_circle_catalog_for_view(db, requested)
            circle_id = str(catalog.circle_id)
        finally:
            db.close()
        self._completion_register_aliases(circle_id, [requested])
        self._completion_scopes[requested] = circle_id
        self._completion_scopes[circle_id] = circle_id
        return circle_id

    async def _resolve_completion_scope(self, requested: str) -> str:
        cached = self._completion_scopes.get(requested)
        if cached is not None:
            return cached
        # 只串行短暂的标识解析，不持有冷构建锁。
        async with self._completion_scope_lock:
            cached = self._completion_scopes.get(requested)
            if cached is not None:
                return cached
            return await asyncio.to_thread(self._resolve_completion_scope_sync, requested)

    async def _get_completion_view_state(self, circle_id_or_query: str, *, readonly: bool = False) -> Dict[str, Any]:
        state_key = str(circle_id_or_query or "").strip()
        if not state_key:
            raise ValueError("缺少社团标识")
        if self._completion_state_builder_overridden():
            return await asyncio.to_thread(lambda: deepcopy(self._build_completion_view_state(state_key)))
        state_key = await self._resolve_completion_scope(state_key)
        while True:
            version = await asyncio.to_thread(self._completion_version_tag, state_key)
            cache_key = self._completion_state_cache_key(state_key, version)
            cached = await asyncio.to_thread(
                self._completion_l1_l2_get, self._completion_state_cache, "state", cache_key, readonly=readonly,
            )
            if isinstance(cached, dict):
                self._schedule_completion_bonus_covers(state_key, cached)
                return cached

            task = self._completion_state_inflight.get(cache_key)
            if task is None:
                task = asyncio.create_task(self._build_completion_state_async(state_key, version, cache_key))
                self._completion_state_inflight[cache_key] = task

                def cleanup(done, key=cache_key):
                    if self._completion_state_inflight.get(key) is done:
                        self._completion_state_inflight.pop(key, None)
                    if not done.cancelled():
                        done.exception()

                task.add_done_callback(cleanup)
            state = await asyncio.shield(task)
            if state is not None:
                return state if readonly else await asyncio.to_thread(deepcopy, state)

    async def _build_completion_state_async(self, state_key: str, version: str, cache_key: str):
        # 任务本身持有限额；请求取消不会提前释放仍在运行的线程配额。
        async with self._completion_build_semaphore:
            lock_key = await asyncio.to_thread(self._completion_try_acquire_build_lock, cache_key)
            if lock_key == "":
                # 跨实例只等待约 1.2 秒共享结果；超时自行构建，并非跨实例严格单飞。
                cached = await self._wait_for_completion_state_cache(cache_key)
                if isinstance(cached, dict):
                    return cached
            try:
                state = await asyncio.to_thread(self._build_completion_view_state_uncached, state_key)
                if await asyncio.to_thread(self._completion_version_tag, state_key) != version:
                    return None
                # 固定写入构建开始时的版本键，失效并发发生也不会污染新版本。
                await asyncio.to_thread(
                    self._completion_l1_l2_set, self._completion_state_cache, "state", cache_key, state,
                    ttl_seconds=self._COMPLETION_STATE_REDIS_TTL_SECONDS,
                )
                self._schedule_completion_bonus_covers(state_key, state)
                return state
            finally:
                await asyncio.to_thread(self._completion_release_build_lock, lock_key)

    def invalidate_completion_view_cache(self, circle_id: str = "") -> int:
        normalized = str(circle_id or "").strip()
        self._completion_local_versions["recent"] = self._completion_local_versions.get("recent", 0) + 1
        self._completion_scopes.clear()
        if not normalized:
            self._completion_local_epoch += 1
            size = len(self._completion_view_cache)
            self._completion_view_cache.clear()
            self._completion_state_cache.clear()
            self._completion_summary_cache.clear()
            self._completion_page_cache.clear()
            self._completion_selection_cache.clear()
            self._completion_codes_cache.clear()
            self._completion_recent_cache.clear()
            self._completion_redis_incr("epoch", "global")
            self._completion_redis_incr("version", "recent")
            return size
        alias_scopes = self._completion_alias_scopes_for_invalidation(normalized)
        for scope in alias_scopes:
            self._completion_local_versions[scope] = self._completion_local_versions.get(scope, 0) + 1
        alias_scope_set = set(alias_scopes)
        self._completion_selection_cache.invalidate_predicate(
            lambda key: isinstance(key, str) and any(key.startswith(f"{scope}|") for scope in alias_scope_set)
        )
        view_removed = self._completion_view_cache.invalidate_predicate(
            lambda key: isinstance(key, str) and any(key.startswith(f"{scope}|") for scope in alias_scope_set)
        )
        state_removed = self._completion_state_cache.invalidate_predicate(
            lambda key: isinstance(key, str) and any(key.startswith(f"{scope}|state|") for scope in alias_scope_set)
        )
        summary_removed = self._completion_summary_cache.invalidate_predicate(
            lambda key: isinstance(key, str) and any(key.startswith(f"{scope}|summary|") for scope in alias_scope_set)
        )
        page_removed = self._completion_page_cache.invalidate_predicate(
            lambda key: isinstance(key, str) and any(
                key.startswith((f"{scope}|page|", f"{scope}|selection|")) for scope in alias_scope_set
            )
        )
        codes_removed = self._completion_codes_cache.invalidate_predicate(
            lambda key: isinstance(key, str) and any(key.startswith(f"{scope}|") for scope in alias_scope_set)
        )
        recent_removed = self._completion_recent_cache.invalidate_predicate(lambda key: isinstance(key, str) and key.startswith("recent|"))
        for scope in alias_scopes:
            self._completion_redis_incr("version", scope)
        self._completion_redis_incr("version", "recent")
        return view_removed + state_removed + summary_removed + page_removed + codes_removed + recent_removed

    def normalize_circle_name(self, value: Any) -> str:
        text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
        text = re.sub(r"\s+", " ", text)
        # 社团名里常混入 ○/●/☆/♡ 等装饰或规避符号；做匹配时去掉符号层差异，
        # 避免 J○大好き / J大好き / J●大好き 这类写法被误判为不同社团。
        text = "".join(
            ch for ch in text
            if not unicodedata.category(ch).startswith(("P", "S"))
        )
        text = re.sub(r"\s+", " ", text).strip()
        return text

    def _build_search_keyword_variants(self, keyword: Any) -> List[str]:
        """从原始 circle_query 派生若干变种关键字，按长度优先。

        Kikoeru 的 ``find_circle_id_by_keyword`` 和 ``search_circle_works``
        都是先按 ``works keyword`` 接口搜作品、再从命中作品里抽 ``circle.id``，
        不是直接按 circle 名搜社团实体。如果用户输入的是 Kikoeru 上的全名
        （比如 "悪女名鑑(常世常闇所々)"，前缀是系列名，圆括号内才是真实社团名），
        而作品标题通常不会重复整串 query，整条链路会一路 0 命中，于是
        ``index_circle_catalog`` 最后只能退回 DLsite 关键字搜索，作品就丢了。

        这里把括号内 / 外、以及常见全角分隔符两侧的 token 拆出来当备用关键字，
        让上游能用更精确的子串去 hit 真正属于该社团的作品。变种按"原 query 优先、
        然后越长越优先"排序，避免短 token 过早击中无关 circle。
        """
        raw = unicodedata.normalize("NFKC", str(keyword or "")).strip()
        if not raw:
            return []

        variants: List[str] = [raw]
        bracket_pairs = [("(", ")"), ("[", "]"), ("【", "】"), ("「", "」"), ("『", "』")]
        for left, right in bracket_pairs:
            if left not in raw or right not in raw:
                continue
            head, _, tail = raw.partition(left)
            inner, _, after = tail.partition(right)
            outer = (head + " " + after).strip()
            for part in (inner.strip(), outer):
                if part and part != raw and part not in variants:
                    variants.append(part)
        # 兜底再按全角/半角空格 / 分隔符拆一次，覆盖 "悪女名鑑 常世常闇所々" 这种
        # 不带括号的写法。token 长度 ≥ 2 才接受，避免抓到单字噪音。
        for token in re.split(r"[\s\u3000,，/／・·]+", raw):
            token = token.strip()
            if len(token) >= 2 and token not in variants:
                variants.append(token)
        # 按长度倒序，保留原 query 在最前
        head_keyword = variants[0]
        rest = sorted(variants[1:], key=lambda s: len(s), reverse=True)
        return [head_keyword, *rest]

    def _circle_name_loose_match(self, query: Any, candidate: Any) -> bool:
        """双向宽松匹配 query / candidate 是否同属一个社团。

        Kikoeru 上的社团名常带系列前缀（"悪女名鑑(常世常闇々)"），而 DLsite
        的 maker_name 通常只是核心社团名（"常世常闇々"）。如果只做单向
        ``query in candidate`` 检查，长 query 永远命中不了短 maker_name，
        会让 ``_resolve_seed_maker_id`` / ``fetch_candidate`` 把整社团作品
        误过滤成空。这里对齐 Kikoeru 的 ``find_circle_id_by_keyword``，
        允许双向 substring，并对较短一侧加最低长度阈值，防止
        2~3 字 maker_name 被任意 query 误命中。
        """
        normalized_query = self.normalize_circle_name(query)
        normalized_candidate = self.normalize_circle_name(candidate)
        if not normalized_query or not normalized_candidate:
            # 任意一侧拿不到名字时，让上层根据 maker_id 等更强信号自己决定，
            # 这里返回 True 表示"不要因为名字缺失就否决"。
            return True
        if normalized_query == normalized_candidate:
            return True
        if normalized_query in normalized_candidate:
            return True
        # 反向匹配仅在较短一侧达到最低长度时才接受，避免 "AB" 这种过短串
        # 在 "ABCDE" 系列名里产生大量误命中。CJK 信息密度高，3 字符即有
        # 充分区分度；如果未来遇到误匹配，可调高阈值或改成 token 级匹配。
        if len(normalized_candidate) >= 3 and normalized_candidate in normalized_query:
            return True
        return False

    def _build_circle_name_sql_terms(self, value: Any) -> List[str]:
        """构造数据库粗筛用的社团名片段。

        真正判定仍然走 ``_circle_name_loose_match``。这里的目标只是别在 SQL
        预筛阶段漏掉 ``Lilith [リリス]`` 这类带括号/装饰符的 maker_name。
        """
        raw = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
        normalized = self.normalize_circle_name(value)
        terms: List[str] = []
        for term in [raw, normalized, *self._build_search_keyword_variants(value)]:
            term = unicodedata.normalize("NFKC", str(term or "")).strip().lower()
            if len(term) >= 2 and term not in terms:
                terms.append(term)
        return terms

    def normalize_rjcode(self, value: Any) -> str:
        text = str(value or "").strip().upper()
        match = re.search(r"[RVB]J(\d{6}|\d{8})(?!\d)", text, re.IGNORECASE)
        return match.group(0).upper() if match else text

    def _normalize_lang_code(self, value: Any) -> str:
        normalized = str(value or "").strip().upper().replace("-", "_")
        # DLsite 的 language_editions 在原作行上可能写成
        # ``CHI_HANS,JPN``：它表示该原作同时有简中关联，不是“其他语言”。
        # 归一化前拆开复合值，并优先保留 JPN，避免原作被
        # ``_variant_group`` 判成 other 后从社团索引中丢失。
        if any(separator in normalized for separator in (",", ";", "|")):
            parts = [part.strip() for part in re.split(r"[,;|]", normalized) if part.strip()]
            if "JPN" in parts:
                normalized = "JPN"
            elif parts:
                normalized = parts[0]
        alias_map = {
            "CHN": "CHI_HANS",
            "CHI_SIMP": "CHI_HANS",
            "ZH": "CHI_HANS",
            "CN": "CHI_HANS",
            "TWN": "CHI_HANT",
            "CHI_TRAD": "CHI_HANT",
            "TW": "CHI_HANT",
        }
        return alias_map.get(normalized, normalized)

    def _normalize_maker_id(self, value: Any) -> str:
        return str(value or "").strip().upper()

    def _looks_like_non_chinese_translation_title(self, *values: Any) -> str:
        title = " ".join(str(value or "").strip().lower() for value in values if str(value or "").strip())
        if not title:
            return ""
        marker_map = {
            "KO_KR": ["[한국어판]", "한국어판", "韓国語版", "韩语版", "韓語版", "korean ver", "korean version"],
            "ENG": ["english ver", "english version", "英語版", "英文版"],
        }
        for lang, markers in marker_map.items():
            if any(marker in title for marker in markers):
                return lang
        return ""

    def _candidate_belongs_to_identity(
        self,
        *,
        circle_query: str,
        identity: Dict[str, str],
        item: Dict[str, Any],
        metadata: Dict[str, Any],
        canonical_metadata: Dict[str, Any],
    ) -> bool:
        target_maker_id = self._normalize_maker_id(identity.get("maker_id"))
        if target_maker_id:
            maker_ids = {
                self._normalize_maker_id(candidate)
                for candidate in (
                    canonical_metadata.get("maker_id"),
                    metadata.get("maker_id"),
                    item.get("maker_id"),
                )
                if self._normalize_maker_id(candidate)
            }
            if maker_ids:
                return target_maker_id in maker_ids

        target_name = self.normalize_circle_name(identity.get("circle_name") or circle_query)
        if not target_name:
            return True

        maker_name_candidates = [
            str(candidate or "").strip()
            for candidate in (
                canonical_metadata.get("maker_name"),
                metadata.get("maker_name"),
                item.get("maker_name"),
            )
            if str(candidate or "").strip()
        ]
        target_query = identity.get("circle_name") or circle_query
        return any(
            self._circle_name_loose_match(target_query, candidate)
            for candidate in maker_name_candidates
        )

    def _work_type_priority(self, work_type: Any) -> int:
        normalized = str(work_type or "").strip().lower()
        if normalized in {"translation", "child_translation"}:
            return 0
        if normalized == "self":
            return 1
        if normalized in {"original", "official_edition"}:
            return 2
        return 3

    def _lang_priority(self, lang: Any) -> int:
        normalized = self._normalize_lang_code(lang)
        if normalized in {"CHI_HANS", "ZH_HANS", "ZH_CN", "CHS", "SIMPLIFIED_CHINESE"}:
            return 0
        if normalized in {"CHI_HANT", "ZH_HANT", "ZH_TW", "CHT", "TRADITIONAL_CHINESE"}:
            return 1
        if normalized and normalized != "JPN":
            return 2
        if normalized == "JPN":
            return 3
        return 4

    def _sort_linked_variants(self, canonical_info: Dict[str, Any], fallback_rjcode: str) -> List[Dict[str, Any]]:
        link_map = dict(canonical_info.get("link_map") or {})
        variants = []
        identity_code = self.normalize_rjcode(canonical_info.get("canonical_rjcode") or fallback_rjcode)
        candidate_codes = set(canonical_info.get("linked_rjcodes") or [])
        if identity_code:
            candidate_codes.add(identity_code)
        for linked_rj in candidate_codes:
            normalized_rj = self.normalize_rjcode(linked_rj)
            if not normalized_rj:
                continue
            meta = link_map.get(normalized_rj) or {}
            # 父子关联不是同一作品的语言版本，不能参与展示、下载和库存排序。
            if str(meta.get("link_type") or "").strip().lower() == "bonus":
                continue
            variants.append({
                "rjcode": normalized_rj,
                "link_type": str(meta.get("link_type") or ("self" if normalized_rj == fallback_rjcode else "")).strip().lower() or "self",
                "lang": str(meta.get("lang") or "").strip() if self._is_official_language_link(meta)
                        else self._normalize_lang_code(meta.get("lang")),
                "display_order": int(meta["display_order"]) if meta.get("display_order") is not None else 10**9,
                "official_language": self._is_official_language_link(meta),
            })
        variants.sort(key=lambda item: (
            self._work_type_priority(item["link_type"]),
            self._lang_priority(item["lang"]),
            item.get("display_order", 10**9),
            item["rjcode"],
        ))
        return variants

    @staticmethod
    def _is_official_language_link(meta: Dict[str, Any]) -> bool:
        return meta.get("evidence_source") == "language_editions" and meta.get("evidence_status") == "verified"

    def _preferred_variant(self, canonical_info: Dict[str, Any], fallback_rjcode: str) -> Dict[str, Any]:
        variants = self._sort_linked_variants(canonical_info, fallback_rjcode)
        return variants[0] if variants else {
            "rjcode": self.normalize_rjcode(canonical_info.get("canonical_rjcode") or fallback_rjcode),
            "link_type": "self",
            "lang": "",
        }

    def _is_displayable_variant(self, link_type: Any, lang: Any) -> bool:
        if str(link_type or "").strip().lower() == "bonus":
            return False
        group_key = str(self._variant_group(link_type, lang).get("key") or "").strip()
        return group_key in {"simplified", "traditional", "original"}

    async def _is_public_catalog_variant(self, rjcode: str, *, link_type: Any, lang: Any) -> bool:
        normalized = self.normalize_rjcode(rjcode)
        if not normalized or not self._is_displayable_variant(link_type, lang):
            return False
        cache_key = f"{normalized}:{str(link_type or '').strip().lower()}:{self._normalize_lang_code(lang)}"
        cached = self._public_variant_cache.get(cache_key)
        if cached is not None:
            return cached
        group_key = str(self._variant_group(link_type, lang).get("key") or "").strip()
        # ★ 优化（C）：简繁中翻译版不再走 ``_is_public_work_available`` HTML probe。
        # 历史现场：一次 33 个候选作品的社团补全任务里，仅这条简繁体 HTML probe
        # 就触发了 698 次页面抓取、其中 580 次 fallback miss——因为 DLsite 公开匿名 API
        # 对 R18 翻译版会返 404，HTML 也不可见，但作品本身 Kikoeru 上能搜到。
        # ``test_dlsite_linkage_no_public_filter`` 已经在 ``get_linked_works`` 路径
        # 验证过：直接信父作品 API 给的 ``language_editions`` 列表才是正确做法。
        # 这里 variant 全部来自上游的 canonical link_map（DLsite 父作品给的关联链），
        # 信它即可，不再用同一个 R18 限制下不可访问的 API 反向验证。
        # 副作用：被默默过滤掉的 R18 翻译版会重新进入候选展示——这本来就是符合
        # Kikoeru 上"能查到 work 就该展示"的设计意图。
        if group_key in {"simplified", "traditional"}:
            result = True
        else:
            try:
                result = bool(await self.dlsite_service.get_product_info(normalized))
            except Exception:
                result = False
        self._public_variant_cache[cache_key] = result
        return result

    def _pick_display_variant(
        self,
        canonical_info: Dict[str, Any],
        fallback_rjcode: str,
        metadata_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        variants = self._sort_linked_variants(canonical_info, fallback_rjcode)
        allowed = [
            variant for variant in variants
            if variant["official_language"] or self._is_displayable_variant(variant.get("link_type"), variant.get("lang"))
        ]
        metadata_map = metadata_map or {}
        for variant in allowed:
            normalized = self.normalize_rjcode(variant.get("rjcode"))
            title = str((metadata_map.get(normalized) or {}).get("work_name") or "").strip()
            if title:
                return variant
        canonical_rjcode = self.normalize_rjcode(canonical_info.get("canonical_rjcode") or fallback_rjcode)
        for variant in allowed:
            normalized = self.normalize_rjcode(variant.get("rjcode"))
            if normalized == canonical_rjcode or self._variant_group(variant.get("link_type"), variant.get("lang")).get("key") == "original":
                return variant
        if allowed:
            return allowed[0]
        return self._preferred_variant(canonical_info, fallback_rjcode)

    async def _resolve_public_display_title(
        self,
        rjcode: str,
        *,
        link_type: Any,
        lang: Any,
        metadata_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> str:
        normalized = self.normalize_rjcode(rjcode)
        if not normalized or not self._is_displayable_variant(link_type, lang):
            return ""
        metadata_map = metadata_map or {}
        cached_title = str((metadata_map.get(normalized) or {}).get("work_name") or "").strip()
        group_key = str(self._variant_group(link_type, lang).get("key") or "").strip()
        if group_key in {"simplified", "traditional"}:
            # ★ 优化（C）：简繁中翻译版不再用 ``_resolve_translation_page_fallback`` HTML probe
            # 作为"可见性"门禁。变体来自父作品 ``language_editions``，DLsite 在父作品 API
            # 里给的就该信。
            # - cached_title 命中（来自上游 ``metadata_map``）→ 直接返回；
            # - 否则只走 ``get_product_info``（API，带 24h cache + inflight 去重，几乎零成本）
            #   抽 ``work_name``；
            # - API 也没抽到（典型 R18 翻译版匿名 API 404）→ 返回 cached_title（即使是空串），
            #   让上游用别的兜底字段渲染，**不再因为"DLsite 上 HTML probe 未命中"就强行返空串
            #   把翻译版整个挡掉**。
            if cached_title:
                return cached_title
            try:
                info = await self.dlsite_service.get_product_info(normalized)
            except Exception:
                info = None
            return str((((info or {}).get("product") or {}).get("work_name")) or "").strip()
        return cached_title

    async def _pick_public_display_variant_and_title(
        self,
        canonical_info: Dict[str, Any],
        fallback_rjcode: str,
        metadata_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> tuple[Dict[str, Any], str, List[Dict[str, Any]]]:
        metadata_map = metadata_map or {}
        allowed = await self._list_public_display_variants(
            canonical_info,
            fallback_rjcode,
            metadata_map,
        )
        # 并发获取 title，优先读 metadata_map 避免重复 DLsite 请求
        sem = asyncio.Semaphore(6)

        async def _resolve_title(variant: Dict[str, Any]) -> tuple[Dict[str, Any], str]:
            cached = str((metadata_map.get(self.normalize_rjcode(variant.get("rjcode"))) or {}).get("work_name") or "").strip()
            if cached:
                return variant, cached
            async with sem:
                title = await self._resolve_public_display_title(
                    str(variant.get("rjcode") or ""),
                    link_type=variant.get("link_type"),
                    lang=variant.get("lang"),
                    metadata_map=metadata_map,
                )
            return variant, title

        resolved = await asyncio.gather(*[_resolve_title(v) for v in allowed])
        for variant, title in resolved:
            if title:
                return variant, title, allowed
        canonical_rjcode = self.normalize_rjcode(canonical_info.get("canonical_rjcode") or fallback_rjcode)
        fallback_variant = next((
            variant for variant in allowed
            if self.normalize_rjcode(variant.get("rjcode")) == canonical_rjcode
            or str(self._variant_group(variant.get("link_type"), variant.get("lang")).get("key") or "").strip() == "original"
        ), None)
        if fallback_variant is None:
            fallback_variant = allowed[0] if allowed else {
                "rjcode": canonical_rjcode,
                "link_type": "original",
                "lang": "JPN",
            }
        fallback_title = str((metadata_map.get(self.normalize_rjcode(fallback_variant.get("rjcode"))) or {}).get("work_name") or "").strip()
        return fallback_variant, fallback_title, allowed

    async def _list_public_display_variants(
        self,
        canonical_info: Dict[str, Any],
        fallback_rjcode: str,
        metadata_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        metadata_map = metadata_map or {}
        variants = self._sort_linked_variants(canonical_info, fallback_rjcode)
        public_variants: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        original_variant: Optional[Dict[str, Any]] = None
        canonical_rjcode = self.normalize_rjcode(canonical_info.get("canonical_rjcode") or fallback_rjcode)

        title_probe_items: List[Dict[str, Any]] = []
        for variant in variants:
            normalized = self.normalize_rjcode(variant.get("rjcode"))
            if not normalized or normalized in seen:
                continue
            link_type = variant.get("link_type")
            lang = variant.get("lang")
            if variant["official_language"]:
                public_variants.append(variant)
                seen.add(normalized)
                continue
            if not self._is_displayable_variant(link_type, lang):
                continue
            normalized_variant = {
                "rjcode": normalized,
                "link_type": str(link_type or "").strip().lower() or "self",
                "lang": self._normalize_lang_code(lang),
            }
            group_key = str(self._variant_group(link_type, lang).get("key") or "").strip()
            if group_key == "original" or normalized == canonical_rjcode:
                if original_variant is None:
                    original_variant = normalized_variant
                continue
            title_probe_items.append({
                "variant": normalized_variant,
                "link_type": link_type,
                "lang": lang,
            })
            seen.add(normalized)

        # 并发解析非 original variant 的 title，减少串行 DLsite 请求
        sem = asyncio.Semaphore(6)

        async def _resolve_one(item: Dict[str, Any]) -> tuple[Dict[str, Any], str]:
            async with sem:
                title = await self._resolve_public_display_title(
                    item["variant"]["rjcode"],
                    link_type=item["link_type"],
                    lang=item["lang"],
                    metadata_map=metadata_map,
                )
            return item["variant"], title

        resolved = await asyncio.gather(*[_resolve_one(it) for it in title_probe_items])
        for variant, title in resolved:
            if title:
                public_variants.append(variant)

        seen = {self.normalize_rjcode(v.get("rjcode")) for v in public_variants}

        if original_variant is not None:
            original_code = self.normalize_rjcode(original_variant.get("rjcode"))
            if original_code and original_code not in seen:
                public_variants.append(original_variant)
                seen.add(original_code)
        elif canonical_rjcode and canonical_rjcode not in seen:
            public_variants.append({
                "rjcode": canonical_rjcode,
                "link_type": "original",
                "lang": "JPN",
            })
        return public_variants

    async def _build_public_download_probe_candidates(
        self,
        canonical_info: Dict[str, Any],
        fallback_rjcode: str,
        metadata_map: Optional[Dict[str, Dict[str, Any]]] = None,
        extra_candidates: Optional[List[Any]] = None,
    ) -> List[str]:
        metadata_map = metadata_map or {}
        candidates: List[str] = []
        seen: Set[str] = set()

        def append_candidate(value: Any) -> None:
            normalized = self.normalize_rjcode(value)
            metadata = metadata_map.get(normalized) or {}
            if normalized and normalized not in seen and not is_unreleased(metadata.get("release_date")):
                seen.add(normalized)
                candidates.append(normalized)

        public_variants = await self._list_public_display_variants(canonical_info, fallback_rjcode, metadata_map)
        sem = asyncio.Semaphore(6)

        async def _check_variant(variant: Dict[str, Any]) -> Optional[str]:
            normalized = self.normalize_rjcode(variant.get("rjcode"))
            if not normalized or is_unreleased((metadata_map.get(normalized) or {}).get("release_date")):
                return None
            if variant.get("official_language"):
                return normalized
            async with sem:
                ok = await self._is_public_catalog_variant(
                    normalized,
                    link_type=variant.get("link_type"),
                    lang=variant.get("lang"),
                )
            return normalized if ok else None

        checked = await asyncio.gather(*[_check_variant(v) for v in public_variants])
        for normalized in checked:
            if normalized:
                append_candidate(normalized)

        async def _check_extra(candidate: Any) -> Optional[str]:
            normalized = self.normalize_rjcode(candidate)
            if not normalized or is_unreleased((metadata_map.get(normalized) or {}).get("release_date")):
                return None
            variant = next((
                item for item in public_variants
                if self.normalize_rjcode(item.get("rjcode")) == normalized
            ), None)
            if variant is None:
                return None
            if variant.get("official_language"):
                return normalized
            async with sem:
                ok = await self._is_public_catalog_variant(
                    normalized,
                    link_type=variant.get("link_type"),
                    lang=variant.get("lang"),
                )
            return normalized if ok else None

        checked_extra = await asyncio.gather(*[_check_extra(c) for c in list(extra_candidates or [])])
        for normalized in checked_extra:
            if normalized:
                append_candidate(normalized)
        return candidates

    async def _fetch_asmr_work_info_with_status(
        self,
        rjcode: str,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        probe = getattr(self.asmr_service, "fetch_work_info_with_status", None)
        if callable(probe):
            try:
                return await probe(rjcode)
            except Exception:
                logger.debug("[社团补全·ASMR] 作品信息探测失败 rj=%s", rjcode, exc_info=True)
                return None, ASMR_PROBE_STATUS_UNAVAILABLE
        try:
            work_info = await self.asmr_service.fetch_work_info(rjcode)
        except Exception:
            return None, ASMR_PROBE_STATUS_UNAVAILABLE
        # 兼容旧的 ASMR stub / 外部实现：无法区分 None 是 404 还是网络失败时，
        # 宁可按临时不可用处理，避免把已有可下载状态误清掉。
        return (
            work_info,
            ASMR_PROBE_STATUS_AVAILABLE if work_info else ASMR_PROBE_STATUS_UNAVAILABLE,
        )

    async def _fetch_asmr_track_list_with_status(
        self,
        rjcode: str,
    ) -> Tuple[Optional[List[Any]], str]:
        probe = getattr(self.asmr_service, "fetch_track_list_with_status", None)
        if callable(probe):
            try:
                return await probe(rjcode)
            except Exception:
                logger.debug("[社团补全·ASMR] 文件列表探测失败 rj=%s", rjcode, exc_info=True)
                return None, ASMR_PROBE_STATUS_UNAVAILABLE
        try:
            tracks = await self.asmr_service.fetch_track_list(rjcode)
        except Exception:
            return None, ASMR_PROBE_STATUS_UNAVAILABLE
        return (
            tracks,
            ASMR_PROBE_STATUS_AVAILABLE if tracks else ASMR_PROBE_STATUS_UNAVAILABLE,
        )

    async def _find_public_downloadable_work_with_status(
        self,
        canonical_info: Dict[str, Any],
        fallback_rjcode: str,
        metadata_map: Optional[Dict[str, Dict[str, Any]]] = None,
        extra_candidates: Optional[List[Any]] = None,
        snapshot: Optional[CircleCompletionSnapshot] = None,
        bypass_cache: bool = False,
    ) -> tuple[str, Optional[Dict[str, Any]], str]:
        probe_candidates = await self._build_public_download_probe_candidates(
            canonical_info,
            fallback_rjcode,
            metadata_map=metadata_map,
            extra_candidates=extra_candidates,
        )
        cache_key = "|".join(probe_candidates)
        if cache_key and bypass_cache:
            self._asmr_probe_cache.pop(cache_key, None)
        elif cache_key:
            cached = self._asmr_probe_cache.get(cache_key)
            if cached is not None:
                if len(cached) == 3:
                    return cached
                # 兼容服务热更新前遗留的二元缓存值。
                cached_rjcode, cached_info = cached
                cached_status = ASMR_PROBE_STATUS_AVAILABLE if cached_rjcode else ASMR_PROBE_STATUS_MISSING
                return cached_rjcode, cached_info, cached_status
        unavailable_seen = False
        for probe_rjcode in probe_candidates:
            # ★ Phase 2 路径：snapshot 已包含全 RJ 的 work_info/tracks，直接查不打 HTTP。
            #   未传 snapshot（如老调用点 / 单 RJ 视图重建）时退回原 HTTP 行为。
            if snapshot is not None:
                work_info = snapshot.get_asmr_work_info(probe_rjcode)
                tracks = snapshot.get_asmr_tracks(probe_rjcode)
                work_status = ASMR_PROBE_STATUS_MISSING if not work_info else ASMR_PROBE_STATUS_AVAILABLE
                tracks_status = ASMR_PROBE_STATUS_MISSING if not tracks else ASMR_PROBE_STATUS_AVAILABLE
            else:
                work_info, work_status = await self._fetch_asmr_work_info_with_status(probe_rjcode)
                tracks = None
                if work_info:
                    tracks, tracks_status = await self._fetch_asmr_track_list_with_status(probe_rjcode)
                else:
                    tracks_status = ASMR_PROBE_STATUS_MISSING
            if work_status == ASMR_PROBE_STATUS_UNAVAILABLE or tracks_status == ASMR_PROBE_STATUS_UNAVAILABLE:
                unavailable_seen = True
            if not work_info:
                continue
            if tracks:
                result = (probe_rjcode, work_info)
                if cache_key:
                    self._asmr_probe_cache[cache_key] = (*result, ASMR_PROBE_STATUS_AVAILABLE)
                return (*result, ASMR_PROBE_STATUS_AVAILABLE)
        status = ASMR_PROBE_STATUS_UNAVAILABLE if unavailable_seen else ASMR_PROBE_STATUS_MISSING
        result = ("", None, status)
        if cache_key and status == ASMR_PROBE_STATUS_MISSING:
            self._asmr_probe_cache[cache_key] = result
        return result

    async def _find_public_downloadable_work(
        self,
        canonical_info: Dict[str, Any],
        fallback_rjcode: str,
        metadata_map: Optional[Dict[str, Dict[str, Any]]] = None,
        extra_candidates: Optional[List[Any]] = None,
        snapshot: Optional[CircleCompletionSnapshot] = None,
        bypass_cache: bool = False,
    ) -> tuple[str, Optional[Dict[str, Any]]]:
        actual_rjcode, work_info, _status = await self._find_public_downloadable_work_with_status(
            canonical_info,
            fallback_rjcode,
            metadata_map=metadata_map,
            extra_candidates=extra_candidates,
            snapshot=snapshot,
            bypass_cache=bypass_cache,
        )
        return actual_rjcode, work_info

    def _variant_label(self, link_type: Any, lang: Any) -> str:
        normalized_type = str(link_type or "").strip().lower()
        normalized_lang = self._normalize_lang_code(lang)
        lang_label_map = {
            "CHI_HANS": "简中",
            "ZH_HANS": "简中",
            "ZH_CN": "简中",
            "CHS": "简中",
            "SIMPLIFIED_CHINESE": "简中",
            "CHI_HANT": "繁中",
            "ZH_HANT": "繁中",
            "ZH_TW": "繁中",
            "CHT": "繁中",
            "TRADITIONAL_CHINESE": "繁中",
            "ENG": "英文",
            "EN": "英文",
            "JPN": "日文原版",
        }
        lang_label = lang_label_map.get(normalized_lang, normalized_lang or "未标记")
        if normalized_type == "official_edition":
            return f"翻译作 {lang_label}" if normalized_lang not in {"", "JPN"} else "原作"
        if normalized_type in {"translation", "child_translation"}:
            return f"优先版本 {lang_label}"
        if normalized_type == "original":
            return "优先版本 原版"
        return f"优先版本 {lang_label}"

    def _load_incremental_circle_members(self, circle_id: str) -> tuple[set[str], set[str], set[str]]:
        """批量读取增量索引可复用的作品及其已确认版本成员。"""
        db = SessionLocal()
        try:
            rows = db.query(CircleWork).filter(CircleWork.circle_id == circle_id).all()
            canonicals: set[str] = set()
            members: set[str] = set()
            repair: set[str] = set()
            for row in rows:
                canonical = self.normalize_rjcode(row.canonical_rjcode)
                if canonical:
                    canonicals.add(canonical)
                    members.add(canonical)
                for value in row.linked_rjcodes or []:
                    normalized = self.normalize_rjcode(value)
                    if normalized:
                        members.add(normalized)
            if canonicals:
                verified_links = (
                    db.query(WorkCanonicalLink.canonical_rjcode, WorkCanonicalLink.linked_rjcode,
                             WorkCanonicalLink.evidence_source)
                    .filter(
                        WorkCanonicalLink.evidence_status == "verified",
                        WorkCanonicalLink.link_type != "bonus",
                        WorkCanonicalLink.canonical_rjcode.in_(canonicals),
                    )
                    .all()
                )
                official_canonicals = {canonical for canonical, _, source in verified_links
                                       if source == "language_editions"}
                for canonical, linked, source in verified_links:
                    normalized_canonical = self.normalize_rjcode(canonical)
                    normalized_linked = self.normalize_rjcode(linked)
                    if normalized_canonical:
                        members.add(normalized_canonical)
                    if normalized_linked:
                        members.add(normalized_linked)
                    if normalized_canonical != normalized_linked and normalized_linked in canonicals:
                        repair.add(min(normalized_canonical, normalized_linked))
                    if (normalized_canonical and normalized_canonical != normalized_linked
                            and (source or "").startswith("link_sheet_match_")
                            and canonical not in official_canonicals):
                        repair.add(normalized_canonical)
            return canonicals, members - repair, repair
        finally:
            db.close()

    def _load_incremental_release_refresh_members(self, circle_id: str) -> set[str]:
        return set().union(*load_due_preorder_works(circle_id).values())

    @staticmethod
    def _legacy_preview_cover_variants(cache, row, cover_code, release_date):
        # 旧版可能已写入正式 URL，却没换掉发售前写入的图片。
        if not row.created_at or not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", release_date or ""):
            return
        released_on = release_date_end(release_date)
        if released_on is None or not row.created_at.date() < released_on <= date.today():
            return
        for variant in ("card", "list"):
            if cache.cached_before_release(cover_code, variant, released_on):
                yield variant

    def _released_cover_refresh_variants(
        self, cache, cover_code, released_card_url, released_list_url,
    ):
        return tuple(
            variant for variant in ("card", "list")
            if cache.has_preview_cover(cover_code, variant)
            or not cache.has_released_source(
                cover_code, variant, released_card_url if variant == "card" else released_list_url,
            )
        )

    def _variant_group(self, link_type: Any, lang: Any) -> Dict[str, str]:
        normalized_type = str(link_type or "").strip().lower()
        normalized_lang = self._normalize_lang_code(lang)
        if normalized_type == "bonus":
            return {"key": "bonus", "label": "特典", "short_label": "特典"}
        if normalized_lang in {"CHI_HANS", "ZH_HANS", "ZH_CN", "CHS", "SIMPLIFIED_CHINESE"}:
            return {"key": "simplified", "label": "简体优先", "short_label": "简中"}
        if normalized_lang in {"CHI_HANT", "ZH_HANT", "ZH_TW", "CHT", "TRADITIONAL_CHINESE"}:
            return {"key": "traditional", "label": "繁体优先", "short_label": "繁中"}
        if normalized_type == "original" or normalized_lang in {"", "JPN"}:
            return {"key": "original", "label": "原作优先", "short_label": "原作"}
        if normalized_type == "official_edition":
            return {"key": "other", "label": "翻译作", "short_label": normalized_lang}
        return {"key": "other", "label": "其他语言", "short_label": "其他"}

    def get_inventory_translation_search_relation(self, rjcode: str) -> Dict[str, Any]:
        """只把已验证的同作品、同语言版本展开为库存搜索别名。

        这里只读 PostgreSQL 的关联表和本地拥有态快照，不触发 DLsite HTTP，
        也不扫描库存目录。特典、未知语言和身份有歧义的关联保持精确搜索。
        """
        from sqlalchemy import or_ as sa_or

        normalized_rj = self.normalize_rjcode(rjcode)
        empty_result = {
            "query_rjcode": normalized_rj,
            "group_key": "",
            "group_label": "",
            "search_rjcodes": [normalized_rj] if normalized_rj else [],
            "related_rjcodes": [],
            "owned_locations": [],
        }
        if not re.fullmatch(r"RJ\d{4,12}", normalized_rj or "", re.IGNORECASE):
            return empty_result

        cached = self._inventory_translation_search_cache.get(normalized_rj)
        if cached is not None:
            return deepcopy(cached)

        db = SessionLocal()
        try:
            anchor_rows = (
                db.query(WorkCanonicalLink)
                .filter(
                    WorkCanonicalLink.evidence_status == "verified",
                    sa_or(
                        WorkCanonicalLink.linked_rjcode == normalized_rj,
                        WorkCanonicalLink.canonical_rjcode == normalized_rj,
                    )
                )
                .all()
            )
            version_types = {"original", "translation", "child_translation", "official_edition"}

            def search_language(row: Any) -> str:
                if str(row.link_type or "").strip().lower() not in version_types:
                    return ""
                raw_lang = str(row.lang or "").strip().upper().replace("-", "_")
                # 复合语言是发行信息，不能作为当前版本语言的证据。
                if not raw_lang or any(separator in raw_lang for separator in (",", ";", "|")):
                    return ""
                lang = self._normalize_lang_code(raw_lang)
                aliases = {
                    "ZH_HANS": "CHI_HANS", "ZH_CN": "CHI_HANS",
                    "CHS": "CHI_HANS", "SIMPLIFIED_CHINESE": "CHI_HANS",
                    "ZH_HANT": "CHI_HANT", "ZH_TW": "CHI_HANT",
                    "CHT": "CHI_HANT", "TRADITIONAL_CHINESE": "CHI_HANT",
                    "JA": "JPN", "JP": "JPN", "EN": "ENG",
                }
                lang = aliases.get(lang, lang)
                return "" if lang in {"UNKNOWN", "OTHER", "UND", "NONE"} else lang

            query_rows = [
                row for row in anchor_rows
                if self.normalize_rjcode(row.linked_rjcode) == normalized_rj
            ]
            query_languages = {search_language(row) for row in query_rows}
            canonical_rjcodes = sorted({
                self.normalize_rjcode(row.canonical_rjcode)
                for row in query_rows
                if self.normalize_rjcode(row.canonical_rjcode)
            })
            if len(canonical_rjcodes) != 1 or len(query_languages) != 1 or "" in query_languages:
                self._inventory_translation_search_cache[normalized_rj] = empty_result
                return deepcopy(empty_result)
            query_language = next(iter(query_languages))

            link_rows = (
                db.query(WorkCanonicalLink)
                .filter(
                    WorkCanonicalLink.evidence_status == "verified",
                    WorkCanonicalLink.canonical_rjcode.in_(canonical_rjcodes),
                )
                .all()
            )
            languages_by_rj: Dict[str, Set[str]] = {}
            for row in link_rows:
                linked_rjcode = self.normalize_rjcode(row.linked_rjcode)
                if not linked_rjcode:
                    continue
                languages_by_rj.setdefault(linked_rjcode, set()).add(search_language(row))

            query_link_type = next(
                (
                    str(row.link_type or "").strip().lower()
                    for row in query_rows
                    if str(row.link_type or "").strip().lower() in version_types
                ),
                "translation",
            )
            query_group = self._variant_group(query_link_type, query_language)
            owned_rows = (
                db.query(LibraryOwnedWork)
                .filter(LibraryOwnedWork.canonical_rjcode.in_(canonical_rjcodes))
                .all()
            )

            group_key = str(query_group.get("key") or "")
            related_rjcodes = sorted(
                code for code, languages in languages_by_rj.items()
                if languages == {query_language}
            )
            search_rjcodes = [normalized_rj, *[
                candidate for candidate in related_rjcodes if candidate != normalized_rj
            ]]

            owned_locations: List[Dict[str, Any]] = []
            related_set = set(search_rjcodes)
            for owned_row in owned_rows:
                actual_owned_rjcodes = {
                    self.normalize_rjcode(candidate)
                    for candidate in list(owned_row.owned_rjcodes or [])
                } & related_set
                paths = list(owned_row.owned_paths or [])
                primary_path = str(owned_row.primary_folder_path or "").strip()
                if primary_path and primary_path not in paths:
                    paths.insert(0, primary_path)
                for path_value in paths:
                    path = str(path_value or "").strip()
                    if not path:
                        continue
                    path_rjcodes = {
                        match.upper()
                        for match in re.findall(r"RJ\d{4,12}", path, re.IGNORECASE)
                    }
                    actual_rjcode = next(iter(sorted(path_rjcodes & related_set)), "")
                    if not path_rjcodes and len(actual_owned_rjcodes) == 1:
                        actual_rjcode = next(iter(actual_owned_rjcodes))
                    if not actual_rjcode:
                        continue
                    owned_locations.append({
                        "library_id": str(owned_row.library_id or "").strip(),
                        "path": path,
                        "actual_rjcode": actual_rjcode,
                    })

            result = {
                "query_rjcode": normalized_rj,
                "group_key": group_key,
                "group_label": str(query_group.get("short_label") or ""),
                "search_rjcodes": search_rjcodes,
                "related_rjcodes": [code for code in search_rjcodes if code != normalized_rj],
                "owned_locations": owned_locations,
            }
            self._inventory_translation_search_cache[normalized_rj] = result
            return deepcopy(result)
        finally:
            db.close()

    def _infer_variant_badge_from_metadata(self, rjcode: str, metadata_map: Dict[str, Dict[str, Any]]) -> str:
        metadata = metadata_map.get(rjcode) or {}
        title = str(metadata.get("work_name") or "").strip().lower()
        if not title:
            return ""
        simplified_markers = [
            "简体中文版",
            "簡体中文版",
            "简体中文",
            "簡体中文",
            "简中",
            "簡中",
            "chs",
            "chi_hans",
            "simplified chinese",
        ]
        traditional_markers = [
            "繁体中文版",
            "繁體中文版",
            "繁体中文",
            "繁體中文",
            "繁中",
            "cht",
            "chi_hant",
            "traditional chinese",
        ]
        if any(marker in title for marker in simplified_markers):
            return "简中"
        if any(marker in title for marker in traditional_markers):
            return "繁中"
        return ""

    def _is_usable_work_title(self, rjcode: Any, title: Any) -> bool:
        text = str(title or "").strip()
        if not text:
            return False
        normalized_rj = self.normalize_rjcode(rjcode)
        return not (normalized_rj and text.upper() == normalized_rj)

    # 历史上这里曾留过 ``_title_looks_like_bonus_work``：标题级特典兜底正则。
    # 已删——明确禁止用标题判定特典：很多正常作品标题里就含"特典"二字（"早期特典つき"
    # 这种"附带特典的作品本体"反而最容易误命中）。特典识别只走
    # ``DLsiteApiService._product_info_indicates_bonus_work`` 的结构化字段规则
    # （!is_sale && is_free && is_oly && dl_count==0）；已确认的探测命中另行保留。

    def _extract_text_values(self, value: Any) -> List[str]:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("[") or stripped.startswith("{"):
                try:
                    return self._extract_text_values(json.loads(stripped))
                except Exception:
                    return [stripped]
            return [stripped]
        if isinstance(value, dict):
            texts: List[str] = []
            for key in ("name", "label", "title", "value", "text", "work_category", "category", "type"):
                texts.extend(self._extract_text_values(value.get(key)))
            return texts
        if isinstance(value, (list, tuple, set)):
            texts: List[str] = []
            for item in value:
                texts.extend(self._extract_text_values(item))
            return texts
        return [str(value)]

    def _is_non_audio_package_text(self, text: str) -> bool:
        haystack = str(text or "").strip().lower()
        if not haystack:
            return False
        markers = [
            "cg・插画", "cg・イラスト", "cg イラスト", "cg集",
            "jpeg", "jpg", "png", "pdf",
            "漫画", "マンガ", "コミック", "comic",
            "ゲーム", "game", "アドベンチャー", "ノベル", "novel",
            "3dcg", "3d作品",
            # ★ 技术书 / 小说 / 解説書 这些纯文字作品（哪怕主题是"如何制作 ASMR"）
            # 也常会带 "ASMR" / "人头麦" 等 Kikoeru tag，导致 audio 检查误判为音声作品。
            # 这里补上中日双语的"书/小说"关键词，让非音声判定优先级把它们截掉。
            # 案例：RJ01268187《音声作品のつくりかた》(防鯖潤滑剤) 是 JPEG+PDF 技术书，
            # 但分类含 ASMR/双声道立体声/人头麦，社团补全曾把它当作品索引进来。
            "小说", "小説", "技术书", "技術書", "解説書", "解説本",
            "教本", "ハウツー", "ガイドブック",
        ]
        if any(marker in haystack for marker in markers):
            return True
        # RPG/ADV 只认独立词。对魔忍 RPGX 这类品牌词经常出现在 ASMR 标题里，
        # 如果按 substring 命中会把真实音声整批误杀。
        return bool(re.search(r"(?<![0-9a-z])(?:rpg|adv)(?![0-9a-z])", haystack, re.IGNORECASE))

    def _is_audio_package_text(self, text: str) -> bool:
        haystack = str(text or "").strip().lower()
        if not haystack:
            return False
        markers = [
            "sou", "audio", "voice", "asmr", "音声", "ボイス", "ボイス・asmr",
            "囁き", "ささやき", "耳かき", "耳舐め", "舐耳", "バイノーラル",
            "フォーリーサウンド", "フォーリー", "foley", "wav", "ku100",
            "音声・asmr", "双声道立体声", "人头麦", "舔耳", "低语",
            "拟声音效", "拟真音效", "耳语", "耳边",
        ]
        return any(marker in haystack for marker in markers)

    def _metadata_looks_like_asmr_work(self, metadata: Optional[Dict[str, Any]]) -> bool:
        metadata = metadata or {}
        title = str(metadata.get("work_name") or metadata.get("title") or "").strip().lower()

        # 标题中的 KU100/フォーリー/バイノーラル 等是音声作品的强信号
        # 即使 tags 中没有 "ASMR" 也能正确识别
        audio_title_markers = [
            "ku100", "フォーリー", "foley", "バイノーラル", "binaural",
            "拟声音效", "拟真音效", "両耳", "耳语", "耳边", "人头麦",
        ]
        if any(marker in title for marker in audio_title_markers):
            return True

        tags = self._extract_text_values(metadata.get("tags"))
        categories: List[str] = []
        for key in ("work_type", "work_category", "category", "category_name", "genre", "genre_name", "file_type", "file_format"):
            categories.extend(self._extract_text_values(metadata.get(key)))
        haystack = " ".join([title, *tags, *categories])
        # ★ 关键顺序：先判非音声标记，再判音声标记。
        # 一本"如何制作 ASMR"的技术书 / 小说同时会带 "ASMR" / "人头麦" 这种音声 tag
        # 和 "JPEG / PDF / 技术书" 这种非音声 tag。如果先看到音声 tag 就 return True，
        # 这类纯文字作品会被错误索引进社团补全。非音声信号（jpeg/pdf/小说/技术书等）
        # 是文件形态级别的强信号，优先级必须高于主题级别的音声 tag。
        # 案例：RJ01268187《音声作品のつくりかた》(防鯖潤滑剤)
        if self._is_non_audio_package_text(haystack):
            return False
        if self._is_audio_package_text(haystack):
            return True

        # 注意：这里**故意不**用"cvs 非空 → 视为音声"做兜底。
        # 反例：RJ154958《対魔忍ユキカゼ2》是 ADV 游戏（work_type=ADV，文件格式 EXE），
        # 但 DLsite 上有完整声优配音（氷室百合 / 佐藤遼佳 / 花南）。同时其 tags
        # 都是普通 genre（コスプレ / 制服 / 凌辱…），既不含音声 marker 也不含
        # 非音声 marker。如果仅凭 cvs 非空就 return True，这种游戏会直接被
        # 社团补全索引当成音声作品收进 ``circle_works``。
        # 社团索引最终用 DLsite ``product.work_type``
        # 做权威判定（白名单只接受 "SOU"）。
        return False

    def _build_dlsite_cover_url(self, rjcode: Any, is_unreleased: bool = False, resized: bool = False) -> str:
        normalized = self.normalize_rjcode(rjcode)
        match = re.match(r"RJ(\d{6}|\d{8})$", normalized)
        if not match:
            return ""
        number = int(match.group(1))
        folder_upper = ((number // 1000) + 1) * 1000
        folder = f"RJ{folder_upper:08d}" if len(match.group(1)) == 8 else f"RJ{folder_upper:06d}"
        path_type = "announce" if is_unreleased else "work"
        if resized:
            return f"https://img.dlsite.jp/resize/images2/{path_type}/doujin/{folder}/{normalized}_img_main_240x240.jpg"
        if is_unreleased:
            return f"https://img.dlsite.jp/modpub/images2/ana/doujin/{folder}/{normalized}_ana_img_main.jpg"
        return f"https://img.dlsite.jp/modpub/images2/{path_type}/doujin/{folder}/{normalized}_img_sam.jpg"

    def _normalize_dlsite_cover_url(self, url: Any, rjcode: Any, *, is_unreleased: bool = False) -> str:
        value = str(url or "").strip()
        if value.startswith("https:https://"):
            value = value.replace("https:https://", "https://", 1)
        elif value.startswith("https:http://"):
            value = value.replace("https:http://", "http://", 1)
        elif value.startswith("http:https://"):
            value = value.replace("http:https://", "https://", 1)
        elif value.startswith("//"):
            value = f"https:{value}"
        if value.startswith("https://"):
            if is_unreleased and "/modpub/images2/work/doujin/" in value:
                return self._build_dlsite_cover_url(rjcode, is_unreleased=True, resized=True) or value
            if "/modpub/images2/" in value and "_img_main.jpg" in value:
                return value.replace("https://img.dlsite.jp/modpub/images2/", "https://img.dlsite.jp/resize/images2/").replace("_img_main.jpg", "_img_main_240x240.jpg")
            return value
        return self._build_dlsite_cover_url(rjcode, is_unreleased=is_unreleased, resized=True)

    def _normalize_dlsite_thumb_url(self, url: Any, rjcode: Any, *, is_unreleased: bool = False) -> str:
        """返回列表模式用的小方图 URL。"""

        value = self._normalize_dlsite_cover_url(url, rjcode, is_unreleased=is_unreleased)
        if get_circle_image_cache_service().dlsite_cover_stage(value) == "preview":
            return value  # 预告图没有稳定的 _sam 路径，本地小图由卡片图生成。
        if value.startswith("https://img.dlsite.jp/resize/images2/") and "_img_main_240x240.jpg" in value:
            return value.replace("https://img.dlsite.jp/resize/images2/", "https://img.dlsite.jp/modpub/images2/").replace("_img_main_240x240.jpg", "_img_sam.jpg")
        if value.startswith("https://img.dlsite.jp/modpub/images2/") and "_img_main.jpg" in value:
            return value.replace("_img_main.jpg", "_img_sam.jpg")
        if value.startswith("https://img.dlsite.jp/modpub/images2/") and "_img_sam.jpg" in value:
            return value
        return self._build_dlsite_cover_url(rjcode, is_unreleased=False, resized=False) or value

    def _is_future_release_date(self, value: Any) -> bool:
        return is_unreleased(value)

    def _product_looks_like_asmr_work(self, product: Optional[Dict[str, Any]]) -> Optional[bool]:
        if not isinstance(product, dict) or not product:
            return None

        # DLsite work_type 代码白名单: SOU = Sound/音声
        # 其他 code 都是非音声形态：RPG/ADV/ACN/SLN/TBL/QIZ/DGT/MUS/ICG/MOV/COM/NRE/IMG/GAM...
        # 即便这些游戏 / CG 集 / 漫画 / 视频里有声优配音（ADV / RPG 经常配 voice_by），
        # 也不能被社团补全索引当作音声作品收进 ``circle_works``。这里把 work_type
        # 当成 DLsite 给出的权威分类信号：非空且非 SOU，直接判非音声，不再走下游
        # 的 voice_by 兜底（那条兜底只在 product 数据极度残缺、所有 category 字段
        # 全空时才有意义）。
        # 案例：RJ154958《対魔忍ユキカゼ2》(Lilith) work_type=ADV、文件 EXE、CV 完整，
        # 旧实现走到下面 voice_by 兜底被错认为 ASMR，整作品被错索引进 Lilith 社团页。
        work_type = str(product.get("work_type") or "").strip().upper()
        if work_type == "SOU":
            return True
        if work_type:
            return False

        # 标题强信号
        title = str(product.get("work_name") or "").strip().lower()
        audio_title_markers = [
            "ku100", "フォーリー", "foley", "バイノーラル", "binaural",
            "拟声音效", "拟真音效", "両耳", "耳语", "耳边", "人头麦",
        ]
        if any(marker in title for marker in audio_title_markers):
            return True

        category_values: List[str] = []
        category_keys = [
            "work_type",
            "work_category",
            "work_category_code",
            "category",
            "category_name",
            "genre",
            "genre_name",
            "work_format",
            "work_type_name",
        ]
        for key in category_keys:
            value = product.get(key)
            if value is None:
                continue
            if isinstance(value, dict):
                category_values.extend(str(v or "") for v in value.values())
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        category_values.extend(str(v or "") for v in item.values())
                    else:
                        category_values.append(str(item or ""))
            else:
                category_values.append(str(value or ""))

        category_text = " ".join(category_values).strip().lower()
        if self._is_non_audio_package_text(category_text):
            return False
        if self._is_audio_package_text(category_text):
            return True
        if category_text:
            return False

        creators = product.get("creaters") if isinstance(product.get("creaters"), dict) else {}
        voice_by = creators.get("voice_by") if isinstance(creators, dict) else []
        if voice_by:
            # 有明确声优配音信息 → 大概率是音声作品
            # (游戏/漫画等非音声作品已被 category 检查拦截)
            return True

        metadata_like = {
            "work_name": product.get("work_name") or "",
            "tags": [
                str((genre or {}).get("name") or "")
                for genre in list(product.get("genres") or [])
                if isinstance(genre, dict)
            ],
            "cvs": [],
        }
        return True if self._metadata_looks_like_asmr_work(metadata_like) else None

    @staticmethod
    def _circle_product_audio_type(product: Dict[str, Any]) -> Optional[bool]:
        return product_audio_work_type(product)

    async def _classify_asmr_work_candidate(self, rjcode: str, metadata: Optional[Dict[str, Any]] = None) -> Optional[bool]:
        """历史调用方可以传元数据，但标题、标签和声优不能替代商品分类。"""
        normalized = self.normalize_rjcode(rjcode)
        if not normalized:
            return False
        product = await self._get_circle_candidate_product(normalized)
        return self._circle_product_audio_type(product)

    async def _get_circle_candidate_product(self, rjcode: str, *, refresh: bool = False) -> Dict[str, Any]:
        try:
            info = await self.dlsite_service.get_product_info(rjcode, **({"refresh": True} if refresh else {}))
        except Exception:
            logger.debug("[社团补全] 商品类型核对失败 rj=%s", rjcode, exc_info=True)
            return {}
        product = (info or {}).get("product")
        if not isinstance(product, dict):
            return {}
        if product.get("workno") and self.normalize_rjcode(product["workno"]) != rjcode:
            return {}
        if info.get("fallback_used") and info.get("metadata_verification_status") != "verified":
            return {}
        return product

    def _circle_product_release_date(self, product: Dict[str, Any], rjcode: str) -> str:
        if self.normalize_rjcode(product.get("workno")) != rjcode:
            return ""
        release_date = self._completion_full_release_date(product.get("regist_date"))
        try:
            return date.fromisoformat(release_date).isoformat()
        except ValueError:
            return normalize_expected_release_date(product.get("expected_release_date"))

    async def _circle_edition_candidate(self, product):
        fact = edition_fact(product)
        if not fact.get("kind"):
            return {}
        if fact["work_type"] == "MOV":
            if fact["kind"] != "animation":
                return {}
            for member in fact["members"]:
                if member["kind"] not in {"asmr", "bundle"}:
                    continue
                sibling = await self._get_circle_candidate_product(member["rjcode"])
                if self._circle_product_audio_type(sibling) is True and reciprocal(fact, edition_fact(sibling)):
                    break
            else:
                return {}
        from .circle_editions import same_circle_release
        codes = language_edition_codes(product)
        issuers = await self.dlsite_service.language_issuers(product) if codes else {}
        official = {code for code, identity in issuers.items() if same_circle_release(fact["maker_id"], identity)}
        if codes and fact["rjcode"] not in official:
            fact["language_members"] = {}
            fact["language_codes"] = []
        else:
            fact["language_codes"] = [code for code in codes if code in official]
            fact["language_members"] = {lang: code for lang, code in fact["language_members"].items() if code in official}
        return fact

    async def _expand_circle_editions(self, candidates, excluded, *, refresh=False):
        facts = {fact["rjcode"]: fact for item in candidates
                 if (fact := item.get("_edition_fact")) and fact.get("group_id")}
        if not facts:
            return
        semaphore = asyncio.Semaphore(10)
        present = {item["rjcode"]: item for item in candidates}
        async def verify(code, anchors):
            async with semaphore:
                product = await self._get_circle_candidate_product(code, **({"refresh": True} if refresh else {}))
                fact = await self._circle_edition_candidate(product)
            if not fact or not any(
                reciprocal(anchor, fact) if same_language else (
                    anchor["kind"] == fact["kind"] and anchor["maker_id"] == fact["maker_id"]
                    and anchor["rjcode"] in fact["language_codes"]
                )
                for anchor, same_language in anchors
            ):
                return None
            item = {
                "rjcode": code, "title": product.get("work_name") or "", "maker_id": fact["maker_id"],
                "maker_name": product.get("maker_name"), "source": "dlsite",
                "_asmr_checked": True, "_edition_fact": fact,
            }
            if release_date := self._circle_product_release_date(product, code):
                item["release_date"] = release_date
            return item

        attempted = set(facts)
        frontier = list(facts.values())
        # 同语言兄弟与同形态翻译交叉展开；每个商品最多核验一次。
        for _ in range(3):
            groups = defaultdict(list)
            for fact in frontier:
                for entry in fact["members"]:
                    if entry["kind"] and entry["rjcode"] not in attempted:
                        groups[entry["rjcode"]].append((fact, True))
                for code in fact.get("language_codes", ()):
                    if code not in attempted:
                        groups[code].append((fact, False))
            if not groups:
                break
            attempted.update(groups)
            frontier = []
            for item in await asyncio.gather(*(verify(code, anchors) for code, anchors in groups.items())):
                if not item:
                    continue
                code = item["rjcode"]
                frontier.append(item["_edition_fact"])
                excluded.discard(code)
                if code in present:
                    present[code].update(item)
                else:
                    present[code] = item
                    candidates.append(item)

    def _load_cached_metadata_map(self, db, rjcodes: List[str], *, use_cache=True) -> Dict[str, Dict[str, Any]]:
        normalized_codes = []
        seen_codes = set()
        for code in rjcodes or []:
            normalized = self.normalize_rjcode(code)
            if normalized and normalized not in seen_codes:
                normalized_codes.append(normalized)
                seen_codes.add(normalized)
        if not normalized_codes:
            return {}
        cached_map = {
            code: self._metadata_cache[code]
            for code in normalized_codes
            if use_cache and code in self._metadata_cache
        }
        missing_codes = [code for code in normalized_codes if code not in cached_map]
        if not missing_codes:
            return cached_map
        rows = db.query(WorkMetadata).filter(WorkMetadata.rjcode.in_(missing_codes)).all()
        db_map = {
            str(row.rjcode or "").strip().upper(): row.to_dict()
            for row in rows
            if str(row.rjcode or "").strip()
        }
        if use_cache:
            self._metadata_cache.update(db_map)
        cached_map.update(db_map)
        return cached_map

    def _find_circle_catalog_for_view(self, db, circle_id_or_query: str) -> CircleCatalog:
        query = str(circle_id_or_query or "").strip()
        if not query:
            raise ValueError("缺少社团标识")
        catalog = db.query(CircleCatalog).filter(CircleCatalog.circle_id == query).first()
        if catalog is None:
            normalized = self.normalize_circle_name(query)
            catalog = db.query(CircleCatalog).filter(CircleCatalog.circle_name_normalized == normalized).first()
        if catalog is None:
            raise ValueError("社团索引不存在")
        return catalog

    def _completion_status_filters(self, value: Any) -> List[str]:
        allowed = {"repairable", "downloadable", "missing", "no_source", "has_early_bonus", "no_early_bonus"}
        raw_values = value
        if isinstance(raw_values, str):
            raw_values = re.split(r"[,，\s]+", raw_values)
        if not isinstance(raw_values, list):
            raw_values = []
        out: List[str] = []
        for item in raw_values:
            key = str(item or "").strip()
            if key in allowed and key not in out:
                out.append(key)
        return out

    def _completion_original_release_date(self, canonical_rjcode: Any, metadata_map_all: Dict[str, Dict[str, Any]]) -> str:
        metadata = metadata_map_all.get(self.normalize_rjcode(canonical_rjcode)) or {}
        return str((metadata or {}).get("release_date") or "").strip()

    def _completion_full_release_date(self, value: Any) -> str:
        normalized = str(self.dlsite_service._normalize_date_text(value) or "").strip()
        return normalized if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", normalized) else ""

    @staticmethod
    def _write_circle_index_release_dates(db, release_dates_by_rjcode: Dict[str, str]) -> None:
        from sqlalchemy.dialects.postgresql import insert

        rows = [
            {"rjcode": code, "release_date": release_date}
            for code, release_date in sorted(release_dates_by_rjcode.items())
        ]
        table = WorkMetadata.__table__
        for start in range(0, len(rows), 500):
            statement = insert(table).values(rows[start:start + 500])
            db.execute(statement.on_conflict_do_update(
                index_elements=[table.c.rjcode],
                set_={"release_date": statement.excluded.release_date},
                where=table.c.release_date.is_distinct_from(statement.excluded.release_date),
            ))

    def _completion_persist_precise_release_date(self, rjcode: Any, release_date: str) -> None:
        normalized_rj = self.normalize_rjcode(rjcode)
        normalized_date = self._completion_full_release_date(release_date)
        if not normalized_rj or not normalized_date:
            return
        cached = self._metadata_cache.get(normalized_rj)
        if isinstance(cached, dict) and str(cached.get("release_date") or "").strip() == normalized_date:
            return
        db = SessionLocal()
        try:
            row = db.query(WorkMetadata).filter(WorkMetadata.rjcode == normalized_rj).first()
            if row is None:
                row = WorkMetadata(rjcode=normalized_rj)
                db.add(row)
            if str(row.release_date or "").strip() == normalized_date:
                payload = row.to_dict()
                self._metadata_cache[normalized_rj] = payload
                return
            row.release_date = normalized_date
            row.cached_at = datetime.now()
            db.commit()
            self._metadata_cache[normalized_rj] = row.to_dict()
        except Exception:
            db.rollback()
            logger.debug("[社团补全] 写回作品精确发售日失败 rj=%s date=%s", normalized_rj, normalized_date, exc_info=True)
        finally:
            db.close()

    async def _completion_resolve_bonus_probe_release_date(
        self,
        item: Dict[str, Any],
        candidate_rjcodes: List[str],
    ) -> str:
        if item.get("is_unreleased") or is_unreleased(item.get("release_date")):
            return ""
        original_release_date = item.get("original_release_date")
        normalized_original_date = self._completion_full_release_date(original_release_date)
        if normalized_original_date:
            return normalized_original_date

        fallback_raw_values = [
            item.get("release_date"),
            item.get("date"),
            item.get("release_at"),
        ]
        probe_rjcodes: List[str] = []
        for value in [item.get("canonical_rjcode"), *(candidate_rjcodes or [])]:
            normalized = self.normalize_rjcode(value)
            if normalized and normalized not in probe_rjcodes:
                probe_rjcodes.append(normalized)

        for rjcode in probe_rjcodes:
            try:
                product_info = await self.dlsite_service.get_product_info(rjcode)
            except Exception:
                logger.debug("[社团补全] 补查作品精确发售日失败 rj=%s", rjcode, exc_info=True)
                continue
            product = (product_info or {}).get("product") if isinstance(product_info, dict) else None
            if not isinstance(product, dict):
                continue
            for key in ("regist_date", "release_date", "sales_date", "disp_start_date"):
                normalized = self._completion_full_release_date(product.get(key))
                if normalized:
                    await asyncio.to_thread(self._completion_persist_precise_release_date, rjcode, normalized)
                    return normalized

        for value in fallback_raw_values:
            normalized = self._completion_full_release_date(value)
            if normalized:
                return normalized

        raw_values = [original_release_date, *fallback_raw_values]
        return next((str(value or "").strip() for value in raw_values if str(value or "").strip()), "")

    def _completion_release_timestamp(self, item: Dict[str, Any]) -> int:
        unreleased = bool(item["is_unreleased"]) if "is_unreleased" in item else is_unreleased(item.get("release_date"))
        raw = str(
            (item.get("release_date") if unreleased else item.get("original_release_date"))
            or item.get("original_release_date")
            or item.get("release_date")
            or item.get("date")
            or item.get("release_at")
            or ""
        ).strip()
        placeholder = int(datetime(2099, 1, 1).timestamp())
        if not raw:
            return placeholder if item.get("is_unreleased") else 0

        end = release_date_end(raw)
        if end:
            return int(datetime.combine(end, datetime.min.time()).timestamp())

        return placeholder if item.get("is_unreleased") else 0

    def _completion_item_matches_status_filter(self, item: Dict[str, Any], key: str) -> bool:
        if key == "repairable":
            return bool(item.get("subtitle_repairable"))
        if key == "downloadable":
            return bool(item.get("has_downloadable_source", item.get("has_asmr_one"))) and not bool(item.get("is_unreleased"))
        if key == "missing":
            return not bool(item.get("owned"))
        if key == "no_source":
            return not bool(item.get("owned")) and not bool(item.get("has_downloadable_source", item.get("has_asmr_one")))
        if key == "has_early_bonus":
            return str(item.get("early_bonus_status") or "").strip() == "has_bonus"
        if key == "no_early_bonus":
            return str(item.get("early_bonus_status") or "").strip() == "no_bonus"
        return True

    def _completion_apply_status_filters(self, rows: List[Dict[str, Any]], status_filters: List[str]) -> List[Dict[str, Any]]:
        if not status_filters:
            return rows
        return [
            item for item in rows
            if any(self._completion_item_matches_status_filter(item, key) for key in status_filters)
        ]

    def _completion_variant_group_key(self, item: Dict[str, Any], owned: bool = False) -> str:
        payload = item.get("owned_variant" if owned else "preferred_variant")
        if not isinstance(payload, dict):
            payload = {}
        return str(payload.get("group_key") or "original").strip() or "original"

    def _completion_search_match(self, item: Dict[str, Any], keyword: str) -> bool:
        query = str(keyword or "").strip().lower()
        if not query:
            return True
        haystack = " ".join([
            str(item.get("canonical_rjcode") or ""),
            str(item.get("display_rjcode") or ""),
            str(item.get("title") or ""),
            *[str(code or "") for code in list(item.get("linked_rjcodes") or [])],
        ]).lower()
        return query in haystack

    def _completion_item_matches_rjcode(self, item: Dict[str, Any], rjcode: str) -> bool:
        target = self.normalize_rjcode(rjcode)
        if not target:
            return False
        candidates = [
            item.get("canonical_rjcode"),
            item.get("display_rjcode"),
            item.get("server_match_primary_rjcode"),
            item.get("asmr_available_rjcode"),
        ]
        for payload_key in ["download_plan", "owned_variant", "preferred_variant"]:
            payload = item.get(payload_key)
            if isinstance(payload, dict):
                candidates.append(payload.get("rjcode"))
        candidates.extend(item.get("linked_rjcodes") or [])
        return any(self.normalize_rjcode(candidate) == target for candidate in candidates)

    def _completion_item_codes(self, item: Dict[str, Any]) -> List[str]:
        codes: List[str] = []
        candidates = [
            item.get("canonical_rjcode"),
            item.get("display_rjcode"),
            item.get("asmr_available_rjcode"),
            item.get("server_match_primary_rjcode"),
        ]
        for payload_key in ["download_plan", "owned_variant", "preferred_variant"]:
            payload = item.get(payload_key)
            if isinstance(payload, dict):
                candidates.append(payload.get("rjcode"))
        candidates.extend(item.get("linked_rjcodes") or [])
        for candidate in candidates:
            normalized = self.normalize_rjcode(candidate)
            if normalized and normalized not in codes:
                codes.append(normalized)
        return codes

    def _completion_bonus_own_codes(self, item: Dict[str, Any]) -> Set[str]:
        candidates = [
            item.get("display_rjcode"),
            item.get("rjcode"),
        ]
        return {
            normalized
            for normalized in (self.normalize_rjcode(candidate) for candidate in candidates)
            if normalized
        }

    def _completion_bonus_display_rjcode(
        self,
        canonical_rjcode: Any,
        display_rjcode: Any,
        metadata_map: Dict[str, Dict[str, Any]],
    ) -> str:
        """特典行必须按自身 RJ 展示，不能沿用原作的翻译版。"""
        canonical = self.normalize_rjcode(canonical_rjcode)
        display = self.normalize_rjcode(display_rjcode)
        for candidate in [canonical, display]:
            if candidate and bool((metadata_map.get(candidate) or {}).get("is_bonus_work")):
                return candidate
        return canonical or display

    def _completion_bonus_parent_code(self, item: Dict[str, Any], available_codes: Set[str]) -> str:
        if not bool(item.get("is_bonus_work")):
            return ""
        own_codes = self._completion_bonus_own_codes(item)
        explicit_parent = self.normalize_rjcode(item.get("bonus_parent_rjcode"))
        if explicit_parent and explicit_parent not in own_codes and explicit_parent in available_codes:
            return explicit_parent
        canonical = self.normalize_rjcode(item.get("canonical_rjcode"))
        if canonical and canonical not in own_codes and canonical in available_codes:
            return canonical
        for candidate in item.get("linked_rjcodes") or []:
            normalized = self.normalize_rjcode(candidate)
            if normalized and normalized not in own_codes and normalized in available_codes:
                return normalized
        return ""

    @staticmethod
    def _completion_bonus_numbered_suffix(item: Dict[str, Any]) -> Optional[int]:
        if not bool(item.get("is_bonus_work")):
            return None
        title = str(item.get("title") or "").strip()
        match = re.search(r"[_＿]\s*([0-9０-９]+)\s*$", title)
        if not match:
            return None
        digits = match.group(1).translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        return int(digits)

    @classmethod
    def _completion_is_numbered_bonus_noise(cls, item: Dict[str, Any]) -> bool:
        """判断特典是否带编号后缀；是否保留由同组候选共同决定。"""
        return cls._completion_bonus_numbered_suffix(item) is not None

    @classmethod
    def _completion_select_bonus_variants(cls, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """优先使用已缓存的真实封面；未验证的同名 RJ 保留供后台验证。"""
        groups: Dict[Tuple[Optional[str], str], List[Dict[str, Any]]] = {}
        order: List[Tuple[Optional[str], str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            base_title = (item.get("bonus_kind"), re.sub(r"[_＿]\s*[0-9０-９]+\s*$", "", title).strip() or title)
            if base_title not in groups:
                groups[base_title] = []
                order.append(base_title)
            groups[base_title].append(item)

        selected: List[Dict[str, Any]] = []
        for base_title in order:
            candidates = groups[base_title]
            candidates_with_cover = [
                item for item in candidates
                if item.get("bonus_kind") == "dmm" or (
                    item.get("cover_available") is not False
                    and not bool(item.get("cover_confirmed_missing"))
                )
            ]
            confirmed = [item for item in candidates_with_cover if item.get("cover_confirmed_available") is True]
            pool = confirmed or candidates_with_cover
            if not pool:
                continue
            plain = [item for item in pool if cls._completion_bonus_numbered_suffix(item) is None]
            if plain:
                selected.extend(plain)
                continue
            min_suffix = min(
                cls._completion_bonus_numbered_suffix(item)
                for item in pool
                if cls._completion_bonus_numbered_suffix(item) is not None
            )
            selected.extend(
                item for item in pool
                if cls._completion_bonus_numbered_suffix(item) == min_suffix
            )
        return selected

    @staticmethod
    def _completion_is_numbered_bonus_noise_legacy(item: Dict[str, Any]) -> bool:
        """兼容旧调用：带编号的特典不再单独视为必须删除。"""
        if not bool(item.get("is_bonus_work")):
            return False
        title = str(item.get("title") or "").strip()
        return bool(re.search(r"[_＿]\s*\d+\s*$", title))

    @staticmethod
    def _completion_is_bonus_without_cover(item: Dict[str, Any]) -> bool:
        """过滤已确认不存在官方封面的特典记录。"""
        if not bool(item.get("is_bonus_work")) or item.get("bonus_kind") == "dmm":
            return False
        return bool(item.get("cover_confirmed_missing")) or item.get("dlsite_cover_available") is False

    def _completion_prune_bonus_items(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """从社团补全视图中移除重复编号项和官方无封面特典。"""
        parents = {
            code: item for item in items if not item.get("is_bonus_work")
            for code in self._completion_item_codes(item)
        }
        available_parent_codes = set(parents)
        for item in items:
            if not item.get("is_bonus_work"):
                continue
            parent = parents.get(self._completion_bonus_parent_code(item, available_parent_codes))
            if parent is not None:
                item["bonus_parent"] = {
                    key: parent.get(key) for key in (
                        "canonical_rjcode", "display_rjcode", "title", "owned", "circle_id", "circle_name",
                    )
                }
        visible_items: List[Dict[str, Any]] = []
        top_level_bonus_groups: Dict[str, List[Dict[str, Any]]] = {}
        for candidate in items:
            if not isinstance(candidate, dict) or not bool(candidate.get("is_bonus_work")):
                continue
            if self._completion_is_bonus_without_cover(candidate):
                continue
            parent_key = self.normalize_rjcode(candidate.get("bonus_parent_rjcode"))
            if not parent_key:
                parent_key = self.normalize_rjcode(candidate.get("canonical_rjcode")) or str(id(candidate))
            top_level_bonus_groups.setdefault(parent_key, []).append(candidate)
        selected_top_level_ids = {
            id(candidate)
            for group in top_level_bonus_groups.values()
            for candidate in self._completion_select_bonus_variants(group)
        }
        for item in items:
            if not isinstance(item, dict):
                continue
            bonuses = item.get("bonus_works")
            if isinstance(bonuses, list):
                clean_bonuses = [
                    bonus for bonus in bonuses
                    if isinstance(bonus, dict)
                    and not self._completion_is_bonus_without_cover(bonus)
                ]
                item["bonus_works"] = self._completion_select_bonus_variants(clean_bonuses)
            if self._completion_is_bonus_without_cover(item):
                continue
            if bool(item.get("is_bonus_work")) and id(item) not in selected_top_level_ids:
                continue
            visible_items.append(item)
        return visible_items

    def _completion_group_bonus_items(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        code_to_item: Dict[str, Dict[str, Any]] = {}
        for item in rows:
            for code in self._completion_item_codes(item):
                existing = code_to_item.get(code)
                if existing is None or (bool(existing.get("is_bonus_work")) and not bool(item.get("is_bonus_work"))):
                    code_to_item[code] = item

        available_codes = set(code_to_item.keys())
        hidden_ids: Set[int] = set()
        attached_codes = {}
        for item in rows:
            parent_code = self._completion_bonus_parent_code(item, available_codes)
            parent_item = code_to_item.get(parent_code) if parent_code else None
            if not parent_item or parent_item is item or bool(parent_item.get("is_bonus_work")):
                continue
            bonuses = parent_item.setdefault("bonus_works", [])
            seen = attached_codes.get(id(parent_item))
            if seen is None:
                seen = {self.normalize_rjcode(bonus.get('display_rjcode') or bonus.get('canonical_rjcode')) for bonus in bonuses}
                attached_codes[id(parent_item)] = seen
            code = self.normalize_rjcode(item.get('display_rjcode') or item.get('canonical_rjcode'))
            if code not in seen:
                bonuses.append(item)
                seen.add(code)
            hidden_ids.add(id(item))
        return [item for item in rows if id(item) not in hidden_ids]

    def _completion_group_members(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        members = [item]
        for bonus in item.get("bonus_works") or []:
            if isinstance(bonus, dict):
                members.append(bonus)
        return members

    def _completion_apply_card_dim_state(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        for item in rows:
            members = self._completion_group_members(item)
            group_has_owned = any(bool(member.get("owned")) for member in members)
            group_all_missing = not group_has_owned
            for member in members:
                member["completion_card_dimmed"] = bool(group_has_owned and not member.get("owned"))
                member["completion_card_mixed_group"] = bool(not group_all_missing)
        return rows

    def _filter_completion_items_for_card_tab(
        self,
        items: List[Dict[str, Any]],
        *,
        tab: str,
        include_dl_only: bool,
        status_filters: Optional[List[str]] = None,
        owned_filter: str = "all",
        search: str = "",
    ) -> List[Dict[str, Any]]:
        tab_key = str(tab or "missing").strip().lower()
        source_visible_items = [
            dict(item)
            for item in items
            if include_dl_only or item.get("owned") or item.get("has_downloadable_source", item.get("has_asmr_one"))
        ]
        if tab_key == "missing":
            grouped_rows = self._completion_group_bonus_items(source_visible_items)
            rows = []
            for group in grouped_rows:
                members = self._completion_group_members(group)
                missing_members = [
                    member for member in members
                    if not member.get("owned") and self._is_preferred_missing_completion_item(member)
                ]
                if not missing_members:
                    continue
                edition_parents = {member.get("bonus_parent_rjcode") for member in members[1:]} - {None, ""}
                if not group.get("owned") and len(edition_parents) > 1:
                    rows.append({**group, "bonus_works": [member for member in missing_members if member is not group]})
                elif group.get("owned"):
                    for member in missing_members:
                        member.pop("bonus_works", None)
                        rows.append(member)
                elif any(member.get("owned") for member in members):
                    for member in missing_members:
                        member.pop("bonus_works", None)
                        rows.append(member)
                else:
                    rows.append(group)
        else:
            rows = self._completion_group_bonus_items(source_visible_items)

        if tab_key == "owned":
            rows = [
                item for item in rows
                if any(bool(member.get("owned")) for member in self._completion_group_members(item))
            ]
            owned_filter = str(owned_filter or "all").strip().lower()
            if owned_filter != "all":
                def _owned_filter_match(member: Dict[str, Any]) -> bool:
                    if not bool(member.get("owned")):
                        return False
                    group_key = self._completion_variant_group_key(member, owned=True)
                    has_subtitle = group_key == "original" and bool(member.get("subtitle_present"))
                    if owned_filter == "original":
                        return group_key == "original" and not has_subtitle
                    if owned_filter == "simplified":
                        return group_key == "simplified"
                    if owned_filter == "traditional":
                        return group_key == "traditional"
                    if owned_filter == "subtitle":
                        return has_subtitle
                    if owned_filter == "bonus":
                        return bool(member.get("is_bonus_work"))
                    return True
                rows = [
                    item for item in rows
                    if any(_owned_filter_match(member) for member in self._completion_group_members(item))
                ]
        else:
            rows = [
                item for item in rows
                if any(
                    not bool(member.get("owned"))
                    and self._is_preferred_missing_completion_item(member)
                    for member in self._completion_group_members(item)
                )
            ]

        if status_filters:
            rows = [
                item for item in rows
                if any(
                    self._completion_item_matches_status_filter(member, key)
                    for member in self._completion_group_members(item)
                    for key in status_filters
                )
            ]
        if search:
            rows = [
                item for item in rows
                if any(self._completion_search_match(member, search) for member in self._completion_group_members(item))
            ]
        return self._completion_apply_card_dim_state(rows)

    def _completion_attach_bonus_parent_codes(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """仅复用实际保存的关联；同日、编号距离不能证明特典的归属。"""
        owners = defaultdict(set)
        for parent in items:
            if parent.get("is_bonus_work"):
                continue
            code = self.normalize_rjcode(parent.get("canonical_rjcode"))
            if code:
                for linked in parent.get("linked_rjcodes") or ():
                    owners[self.normalize_rjcode(linked)].add(code)
        for item in items:
            if not item.get("is_bonus_work") or item.get("bonus_parent_rjcode"):
                continue
            own = self._completion_bonus_own_codes(item)
            parents = {parent for code in own for parent in owners.get(code, ())} - own
            if len(parents) == 1:
                item["bonus_parent_rjcode"] = parents.pop()
        return items

    def _completion_apply_explicit_bonus_parent_codes(
        self,
        items: List[Dict[str, Any]],
        link_rows: Iterable[WorkCanonicalLink],
    ) -> List[Dict[str, Any]]:
        explicit_candidates: Dict[str, List[Tuple[int, datetime, str]]] = defaultdict(list)
        fallback_time = datetime.max
        for row in link_rows or []:
            if str(getattr(row, "link_type", "") or "").strip().lower() != "bonus":
                continue
            parent = self.normalize_rjcode(getattr(row, "canonical_rjcode", ""))
            bonus = self.normalize_rjcode(getattr(row, "linked_rjcode", ""))
            if not parent or not bonus or parent == bonus:
                continue
            created_at = getattr(row, "created_at", None)
            source = str(getattr(row, "evidence_source", "") or "")
            verified = getattr(row, "evidence_status", "") == "verified"
            curated = source.startswith("link_sheet_match_") or source in {
                "whisp_official_title", "dlsite_edition_bonus_order",
            }
            priority = 0 if verified and curated else 1 if verified else 2
            explicit_candidates[bonus].append((priority, created_at if isinstance(created_at, datetime) else fallback_time, parent))

        explicit_parents: Dict[str, str] = {}
        for bonus, candidates in explicit_candidates.items():
            candidates.sort()
            explicit_parents[bonus] = candidates[0][2]
            distinct_parents = {parent for _, _, parent in candidates}
            if len(distinct_parents) > 1:
                logger.warning(
                    "[社团补全] 特典存在多个显式父作品，按证据优先级展示 bonus=%s parents=%s selected=%s",
                    bonus,
                    sorted(distinct_parents),
                    explicit_parents[bonus],
                )

        for item in items:
            if not bool(item.get("is_bonus_work")):
                continue
            for candidate in [item.get("display_rjcode"), item.get("canonical_rjcode"), item.get("rjcode")]:
                bonus = self.normalize_rjcode(candidate)
                parent = explicit_parents.get(bonus)
                if parent:
                    item["bonus_parent_rjcode"] = parent
                    break
        return items

    def _completion_apply_early_bonus_status(
        self,
        items: List[Dict[str, Any]],
        original_state_map: Dict[str, str],
    ) -> None:
        bonus_parent_codes: Set[str] = set()
        for item in items:
            if not bool(item.get("is_bonus_work")) or item.get("bonus_kind") == "dmm":
                continue
            own_codes = self._completion_bonus_own_codes(item)
            explicit_parent = self.normalize_rjcode(item.get("bonus_parent_rjcode"))
            if explicit_parent and explicit_parent not in own_codes:
                bonus_parent_codes.add(explicit_parent)
            for candidate in item.get("linked_rjcodes") or []:
                normalized = self.normalize_rjcode(candidate)
                if normalized and normalized not in own_codes:
                    bonus_parent_codes.add(normalized)

        for item in items:
            item["early_bonus_status"] = ""
            if bool(item.get("is_bonus_work")):
                continue
            canonical = self.normalize_rjcode(item.get("canonical_rjcode"))
            state = str(original_state_map.get(canonical) or "").strip()
            if state == "has_bonus" or bool(item.get("has_bonus")) or canonical in bonus_parent_codes:
                item["early_bonus_status"] = "has_bonus"
            elif state == "no_bonus":
                item["early_bonus_status"] = "no_bonus"

    def _build_completion_item(
        self,
        *,
        catalog: CircleCatalog,
        row: CircleWork,
        owned_row: Optional[LibraryOwnedWork],
        link_map_by_canonical: Dict[str, Dict[str, Dict[str, Any]]],
        metadata_map_all: Dict[str, Dict[str, Any]],
        local_download_session_map: Optional[Dict[str, Dict[str, Any]]] = None,
        image_cache_service: Optional[Any] = None,
        check_cover_files: bool = True,
        include_source_compare: bool = False,
        include_heavy_fields: bool = False,
        now_local_for_view: Optional[datetime] = None,
        inventory_languages: Optional[Dict[str, str]] = None,
        matched_owned_codes: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        stored_display_rjcode = self.normalize_rjcode(row.display_rjcode) or self.normalize_rjcode(row.canonical_rjcode)
        linked_rjcodes = list(row.linked_rjcodes or [stored_display_rjcode or row.canonical_rjcode])
        facts = [normalize_edition_fact(fact) for fact in (getattr(row, "edition_facts", None) or [])
                 if not fact.get("bonus")]
        link_map = link_map_by_canonical.get(row.canonical_rjcode) or {}
        display_link = link_map.get(stored_display_rjcode) or {}
        use_original_display = (
            not row.is_bonus_work and stored_display_rjcode != row.canonical_rjcode
            and self._is_third_party_translation_link(display_link)
        )
        if use_original_display:
            stored_display_rjcode = row.canonical_rjcode
        official_fact = next((fact for fact in facts if fact.get("rjcode") == row.canonical_rjcode), {})
        languages = official_fact.get("language_members") or {}
        if inventory_languages is None and languages.get("JPN") == row.canonical_rjcode:
            inventory_languages = {code: lang for lang, code in languages.items()}
        if not row.is_bonus_work and inventory_languages:
            linked_rjcodes = list(dict.fromkeys([*linked_rjcodes, *inventory_languages]))
            link_map = {**link_map, **{
                code: {**(link_map.get(code) or {
                    "link_type": "original" if lang == "JPN" else "translation",
                    "evidence_source": "language_editions", "evidence_status": "verified",
                }), "lang": lang}
                for code, lang in inventory_languages.items() if lang
            }}
        canonical_info = {
            "canonical_rjcode": row.canonical_rjcode,
            "linked_rjcodes": linked_rjcodes,
            "link_map": link_map,
        }
        metadata_map = {
            code: metadata_map_all[code]
            for code in [
                *canonical_info["linked_rjcodes"],
                row.canonical_rjcode,
                stored_display_rjcode,
            ]
            if code in metadata_map_all
        }
        is_bonus_work = bool(getattr(row, "is_bonus_work", False))
        if is_bonus_work and owned_row is not None:
            # 特典不能因为同一 canonical 的主作品库存记录而继承“已收录”。
            # 只有库存快照真实记录了该特典 RJ（路径或 owned_rjcodes）才算命中。
            bonus_codes = {
                self.normalize_rjcode(row.canonical_rjcode),
                self.normalize_rjcode(row.display_rjcode),
            }
            bonus_codes.discard("")
            actual_owned_codes = set(self._actual_owned_rjcodes(owned_row))
            if not bonus_codes.intersection(actual_owned_codes):
                owned_row = None
        local_owned = owned_row is not None
        if is_bonus_work:
            stored_display_rjcode = self._completion_bonus_display_rjcode(
                row.canonical_rjcode,
                stored_display_rjcode,
                metadata_map,
            )
            if stored_display_rjcode and stored_display_rjcode not in linked_rjcodes:
                linked_rjcodes.append(stored_display_rjcode)
        title = "" if use_original_display else str(row.title or "").strip()
        if not title:
            title = str((metadata_map.get(stored_display_rjcode) or {}).get("work_name") or "").strip()
        release_date = str((metadata_map.get(stored_display_rjcode) or {}).get("release_date") or "").strip()
        if not release_date:
            for metadata in metadata_map.values():
                release_date = str((metadata or {}).get("release_date") or "").strip()
                if release_date:
                    break
        original_release_date = self._completion_original_release_date(row.canonical_rjcode, metadata_map_all)

        view_canonical_info = {
            **canonical_info,
            "linked_rjcodes": linked_rjcodes,
        }
        preferred_variant = next((
            variant
            for variant in self._sort_linked_variants(view_canonical_info, stored_display_rjcode or row.canonical_rjcode)
            if self.normalize_rjcode(variant.get("rjcode")) == stored_display_rjcode
        ), None)
        if preferred_variant is None:
            preferred_variant = self._pick_display_variant(
                view_canonical_info,
                stored_display_rjcode or row.canonical_rjcode,
                metadata_map,
            )
        preferred_group = self._variant_group(preferred_variant.get("link_type"), preferred_variant.get("lang"))
        local_owned_rjcodes = matched_owned_codes if matched_owned_codes is not None else self._actual_owned_rjcodes(owned_row)
        normalized_local_owned_rjcodes: List[str] = []
        for candidate in local_owned_rjcodes:
            normalized_candidate = self.normalize_rjcode(candidate)
            if normalized_candidate and normalized_candidate not in normalized_local_owned_rjcodes:
                normalized_local_owned_rjcodes.append(normalized_candidate)
        available_rjcode = self.normalize_rjcode(row.asmr_available_rjcode)
        if is_bonus_work and available_rjcode != stored_display_rjcode:
            available_rjcode = ""
        has_asmr_one = bool(row.has_asmr_one and available_rjcode)
        source_compare_seed = {
            "canonical_rjcode": row.canonical_rjcode,
            "display_rjcode": stored_display_rjcode,
            "asmr_available_rjcode": available_rjcode,
            "kikoeru_found_rjcodes": normalized_local_owned_rjcodes if local_owned else [],
            "kikoeru_subtitle_rjcodes": normalized_local_owned_rjcodes if bool(getattr(owned_row, "has_local_subtitles", False)) else [],
            "preferred_variant": {
                "rjcode": preferred_variant.get("rjcode"),
                "lang": preferred_variant.get("lang"),
                "link_type": preferred_variant.get("link_type"),
                "label": self._variant_label(preferred_variant.get("link_type"), preferred_variant.get("lang")),
                "group_key": preferred_group["key"],
                "group_label": preferred_group["label"],
                "group_short_label": preferred_group["short_label"],
            },
        }
        source_compare = self._build_source_compare(source_compare_seed, view_canonical_info, metadata_map)
        kikoeru_compare = source_compare.get("kikoeru") if isinstance(source_compare, dict) else {}
        asmr_compare = source_compare.get("asmr_one") if isinstance(source_compare, dict) else {}
        server_match_rjcodes = list((kikoeru_compare or {}).get("matched_rjcodes") or (kikoeru_compare or {}).get("all_rjcodes") or [])
        server_match_primary_rjcode = str(
            (kikoeru_compare or {}).get("matched_rjcode")
            or (kikoeru_compare or {}).get("primary_rjcode")
            or (server_match_rjcodes[0] if server_match_rjcodes else "")
        ).strip()
        local_subtitle_present = bool(getattr(owned_row, "has_local_subtitles", False)) if owned_row else False
        owned_primary_rjcode = self._pick_owned_primary_rjcode(
            view_canonical_info,
            server_match_primary_rjcode=server_match_primary_rjcode,
            local_owned_rjcodes=local_owned_rjcodes,
            local_subtitle_present=local_subtitle_present,
            subtitle_dir=str(getattr(owned_row, "subtitle_dir", "") or "") if owned_row else "",
            primary_folder_path=str(getattr(owned_row, "primary_folder_path", "") or "") if owned_row else "",
        )
        owned_variant = self._build_variant_payload_for_rjcode(
            view_canonical_info,
            owned_primary_rjcode,
            metadata_map,
        ) if owned_primary_rjcode else {
            "rjcode": "",
            "lang": "",
            "link_type": "",
            "group_key": "original",
            "group_label": "原作优先",
            "group_short_label": "原作",
        }
        now_local = now_local_for_view or get_local_now()
        is_unreleased = release_is_unreleased(
            release_date, today=now_local.date(),
        )
        row_tags = row.source_tags
        row_has_email_watcher = isinstance(row_tags, list) and "email_watcher" in row_tags
        row_anchor = row.email_watcher_first_seen_at or row.created_at
        is_new = False
        if row_has_email_watcher and row_anchor and hasattr(row_anchor, "timestamp"):
            age = now_local.timestamp() - row_anchor.timestamp()
            is_new = 0 <= age <= 48 * 60 * 60
        local_download = (local_download_session_map or {}).get(self.normalize_rjcode(row.canonical_rjcode)) or {}
        cover_source_url = row.image_url
        metadata_entry = metadata_map.get(stored_display_rjcode)
        metadata_cover_url = str((metadata_entry or {}).get("cover_url") or "").strip()
        dlsite_cover_available = None
        if is_bonus_work and isinstance(metadata_entry, dict):
            verification_status = str(metadata_entry.get("metadata_verification_status") or "").strip().lower()
            # 隐藏特典的 product/info 即便已验证，也可能不返回 cover_url；
            # 字段为空不能证明官方 CDN 无图，必须交给封面缓存实际验证。
            if verification_status == "verified":
                dlsite_cover_available = True if metadata_cover_url else None
        if is_bonus_work or use_original_display:
            # 历史索引会把原作封面残留在特典行；没有特典 cover_url 时由自身 RJ
            # 推导 CDN 地址，不能继续沿用原作图。
            cover_source_url = metadata_cover_url
        normalized_remote_cover = self._normalize_dlsite_cover_url(
            cover_source_url,
            stored_display_rjcode or row.canonical_rjcode,
            is_unreleased=is_unreleased,
        )
        local_cover_url = ""
        local_thumb_url = ""
        cover_confirmed_available = False
        cover_known_missing = False
        if image_cache_service is not None:
            cover_cache_rjcode = image_cache_service.cache_rjcode_for_url(
                normalized_remote_cover,
                stored_display_rjcode or row.canonical_rjcode,
            )
            if check_cover_files and cover_cache_rjcode and cover_cache_rjcode != stored_display_rjcode:
                # 兼容旧版本：它把翻译展示 RJ 当缓存文件名，当前读路径则按图片
                # URL 的真实 RJ 取文件。只复制本地旧文件，不在浏览路径触网。
                image_cache_service.restore_from_legacy_alias(
                    cover_cache_rjcode,
                    [stored_display_rjcode],
                    verify_target=False,
                )
                image_cache_service.restore_from_legacy_alias(
                    cover_cache_rjcode,
                    [stored_display_rjcode],
                    variant="list",
                    verify_target=False,
                )
            local_cover_url = image_cache_service.get_local_url(
                cover_cache_rjcode,
                allow_missing=True,
            )
            local_thumb_url = image_cache_service.get_local_url(
                cover_cache_rjcode,
                variant="list",
                allow_missing=True,
            )
            cover_confirmed_available = check_cover_files and is_bonus_work and bool(
                image_cache_service.get_local_url(cover_cache_rjcode)
                or image_cache_service.get_local_url(cover_cache_rjcode, variant="list")
            )
            cover_known_missing = check_cover_files and (
                image_cache_service.has_known_missing(cover_cache_rjcode)
                and image_cache_service.has_known_missing(cover_cache_rjcode, variant="list")
            )
        cvs = list((metadata_map.get(stored_display_rjcode) or {}).get("cvs") or [])
        if not cvs:
            for metadata in metadata_map.values():
                cvs = list((metadata or {}).get("cvs") or [])
                if cvs:
                    break
        if is_bonus_work:
            cvs = []
        cover_available = bool(local_cover_url or local_thumb_url) or (
            bool(metadata_cover_url)
            and not cover_known_missing
        )
        item = {
            "id": row.id,
            "circle_id": row.circle_id,
            "circle_name": catalog.circle_name,
            "canonical_rjcode": row.canonical_rjcode,
            "display_rjcode": stored_display_rjcode,
            "title": title or str(row.title or ""),
            "maker_id": row.maker_id,
            "maker_name": row.maker_name,
            "source_mask": row.source_mask or "",
            "linked_rjcodes": linked_rjcodes,
            "has_dlsite": True,
            "resource_probe_rjcodes": list(dict.fromkeys([
                row.canonical_rjcode,
                *[
                    variant["rjcode"]
                    for variant in self._sort_linked_variants(view_canonical_info, stored_display_rjcode)
                    if (variant["official_language"] or self._is_displayable_variant(
                        variant.get("link_type"), variant.get("lang")
                    ))
                    and self._variant_group(variant.get("link_type"), variant.get("lang"))["key"] != "original"
                    and str((metadata_map.get(variant["rjcode"]) or {}).get("work_name") or "").strip()
                ],
            ])),
            "has_asmr_one": has_asmr_one,
            "subtitle_translation_rjcodes": [
                variant["rjcode"] for variant in self._sort_linked_variants(view_canonical_info, stored_display_rjcode)
                if self._variant_group(variant.get("link_type"), variant.get("lang"))["key"] in {"simplified", "traditional"}
            ],
            "asmr_available_rjcode": available_rjcode,
            "image_url": local_cover_url or local_thumb_url or (normalized_remote_cover if cover_available else ""),
            "cover_available": cover_available,
            "cover_confirmed_available": cover_confirmed_available,
            "cover_confirmed_missing": bool(is_bonus_work and cover_known_missing),
            # 元数据缺字段保持未知；真实 CDN 的验证结果由独立字段表达。
            "dlsite_cover_available": dlsite_cover_available if is_bonus_work else True,
            "remote_image_url": normalized_remote_cover,
            "thumb_image_url": local_thumb_url or local_cover_url or (
                self._normalize_dlsite_thumb_url(
                    normalized_remote_cover,
                    stored_display_rjcode or row.canonical_rjcode,
                    is_unreleased=is_unreleased,
                ) if cover_available else ""
            ),
            "price_text": str(getattr(row, "price_text", "") or "").strip(),
            "release_date": release_date,
            "original_release_date": original_release_date,
            "is_unreleased": is_unreleased,
            "is_new_work": is_new,
            "is_bonus_work": is_bonus_work,
            "bonus_language": (
                str((inventory_languages or {}).get(row.canonical_rjcode) or "").strip()
                if is_bonus_work else ""
            ),
            "has_bonus": bool(getattr(row, "has_bonus", False)),
            "cvs": cvs,
            "local_owned": local_owned,
            "local_folder_size": int(getattr(owned_row, "folder_size", 0) or 0) if owned_row else 0,
            "local_file_count": int(getattr(owned_row, "file_count", 0) or 0) if owned_row else 0,
            "local_subtitle_present": local_subtitle_present,
            "subtitle_file_count": int(getattr(owned_row, "subtitle_file_count", 0) or 0) if owned_row else 0,
            "subtitle_dir": str(getattr(owned_row, "subtitle_dir", "") or "") if owned_row else "",
            "owned_rjcodes": local_owned_rjcodes,
            "primary_folder_path": owned_row.primary_folder_path if owned_row else "",
            "local_download_ready": bool(local_download),
            "local_download_session_id": str(local_download.get("session_id") or "").strip(),
            "local_download_root": str(local_download.get("download_root") or "").strip(),
            "local_downloaded_count": int(local_download.get("downloaded_count") or 0),
            "preferred_variant": source_compare_seed["preferred_variant"],
            "has_kikoeru": bool(local_owned),
            "kikoeru_found_rjcodes": normalized_local_owned_rjcodes if local_owned else [],
            "kikoeru_subtitle_rjcodes": normalized_local_owned_rjcodes if local_subtitle_present else [],
            "owned": bool(local_owned),
            "completion_owned": bool(local_owned),
            "server_owned": bool(local_owned),
            "server_match_rjcodes": server_match_rjcodes,
            "server_match_primary_rjcode": server_match_primary_rjcode,
            "owned_variant": owned_variant,
            "subtitle_present": local_subtitle_present,
            "subtitle_repairable": False,
            "status_tags": [
                *(["库存已收录"] if local_owned else []),
                *(["本地已下载"] if local_download else []),
                *(["已收录"] if local_owned else ["未收录"]),
                *(["可下载"] if has_asmr_one else ["暂不可下载"]),
            ],
            "download_plan": {"rjcode": available_rjcode or stored_display_rjcode} if has_asmr_one else None,
            "__release_timestamp": 0,
        }
        if is_bonus_work:
            item["resource_probe_rjcodes"] = [stored_display_rjcode]
        fact = next((value for value in facts if value.get("rjcode") == stored_display_rjcode), None) or next(iter(facts), {})
        if fact:
            item.update(edition_facts=facts, edition_kind=fact["kind"], edition_label=fact.get("label"),
                        edition_members=fact.get("members", []), work_type=fact["work_type"])
            if fact["work_type"] == "MOV":
                item.update(has_asmr_one=False, asmr_available_rjcode="", download_plan=None,
                            subtitle_translation_rjcodes=[], resource_probe_rjcodes=[])
        if not is_bonus_work:
            if fact:
                item["edition_variants"] = [
                    variant for variant in self._sort_linked_variants(view_canonical_info, stored_display_rjcode)
                    if variant["rjcode"] == row.canonical_rjcode or variant["official_language"]
                ]
            else:
                # 菜单只展示同社团发行的语言商品；一般翻译关系仅用于库存和资源匹配。
                translations = {
                    code: link for code, link in link_map.items()
                    if code != row.canonical_rjcode
                    and self._is_official_language_link(link)
                    and link.get("lang")
                }
                if translations:
                    canonical = row.canonical_rjcode
                    item["language_variants"] = self._sort_linked_variants({
                        "canonical_rjcode": canonical,
                        "linked_rjcodes": list(translations),
                        "link_map": {
                            canonical: {**link_map.get(canonical, {}), "link_type": "original"},
                            **translations,
                        },
                    }, stored_display_rjcode)
        item["__release_timestamp"] = self._completion_release_timestamp(item)
        if include_source_compare:
            item["source_compare"] = source_compare
        if include_heavy_fields:
            item["owned_paths"] = list((getattr(owned_row, "owned_paths", None) or []) if owned_row else [])
        return item

    def _build_completion_compare_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        yaas = next((source for source in item.get("resource_sources", []) if source.get("id") == "imoutoheaven"), {})
        link_sheet = next((source for source in item.get("resource_sources", []) if source.get("id") == "link_sheet"), {})
        source_compare = item.get("source_compare") if isinstance(item.get("source_compare"), dict) else {}
        kikoeru = source_compare.get("kikoeru") if isinstance(source_compare.get("kikoeru"), dict) else {}
        dlsite = source_compare.get("dlsite") if isinstance(source_compare.get("dlsite"), dict) else {}
        asmr_one = source_compare.get("asmr_one") if isinstance(source_compare.get("asmr_one"), dict) else {}
        status_key = "owned" if item.get("server_owned") else ("downloadable" if item.get("has_downloadable_source", item.get("has_asmr_one")) else "dl_only")
        return {
            "canonical_rjcode": item.get("canonical_rjcode"),
            "workRjcode": str(source_compare.get("work_rjcode") or item.get("canonical_rjcode") or "").strip(),
            "title": str(item.get("title") or "").strip(),
            "preferredVariantLabel": str((item.get("preferred_variant") or {}).get("group_short_label") or (item.get("preferred_variant") or {}).get("label") or "").strip(),
            "statusLabel": "库存已收录" if item.get("server_owned") else ("可下载" if item.get("has_downloadable_source", item.get("has_asmr_one")) else "暂无来源"),
            "statusKey": status_key,
            "__releaseTimestamp": int(item.get("__release_timestamp") or 0),
            "__releaseDate": str(item.get("release_date") or "").strip(),
            "sourceCompare": {
                "link_sheet": {"all_rjcodes": list(link_sheet.get("rjcodes") or [])},
                "yaas": {
                    "all_rjcodes": list(yaas.get("rjcodes") or []),
                    "status": item.get("yaas_probe_status") or "pending",
                },
                "kikoeru": {
                    "primary_rjcode": str(kikoeru.get("primary_rjcode") or "").strip(),
                    "primaryBadge": str(kikoeru.get("primary_badge") or "").strip(),
                    "variantBadges": list(kikoeru.get("variant_badges") or []),
                    "all_rjcodes": list(kikoeru.get("all_rjcodes") or []),
                    "tags": list(kikoeru.get("tags") or []),
                },
                "dlsite": {
                    "all_rjcodes": list(dlsite.get("all_rjcodes") or []),
                },
                "asmr_one": {
                    "primary_rjcode": str(asmr_one.get("primary_rjcode") or "").strip(),
                    "primaryBadge": str(asmr_one.get("primary_badge") or "").strip(),
                    "all_rjcodes": list(asmr_one.get("all_rjcodes") or []),
                },
            },
        }

    def _strip_completion_internal_fields(self, item: Dict[str, Any]) -> Dict[str, Any]:
        payload = dict(item)
        payload.pop("__release_timestamp", None)
        payload.pop("source_compare", None)
        if isinstance(payload.get("bonus_works"), list):
            payload["bonus_works"] = [
                self._strip_completion_internal_fields(bonus)
                for bonus in payload["bonus_works"]
                if isinstance(bonus, dict)
            ]
        return payload

    def _build_completion_view_state(self, circle_id_or_query: str) -> Dict[str, Any]:
        state_key = str(circle_id_or_query or "").strip()
        if not state_key:
            raise ValueError("缺少社团标识")
        cache_key = self._completion_state_cache_key(state_key, self._completion_version_tag(state_key))
        cached_state = self._completion_state_cache.get(cache_key)
        if cached_state is not None:
            return deepcopy(cached_state)
        state = self._build_completion_view_state_uncached(state_key)
        self._completion_store_state_cache(state_key, state)
        return deepcopy(state)

    def _completion_inventory_languages(self, row, links, *, is_bonus):
        canonical = row.canonical_rjcode
        if is_bonus:
            language_fact = next((
                fact for fact in (getattr(row, "edition_facts", None) or ())
                if fact.get("bonus") and fact.get("rjcode") == canonical
            ), {})
            language = str(language_fact.get("lang") or "").strip()
            return {canonical: language} if language else {canonical: ""}
        facts = {
            fact["rjcode"]: normalize_edition_fact(fact)
            for fact in (row.edition_facts or ()) if fact.get("rjcode") and not fact.get("bonus")
        }
        anchor = facts.get(canonical)
        siblings = {member["rjcode"] for member in (anchor or {}).get("members", ())
                    if member["rjcode"] != canonical}
        languages = {canonical: (anchor or {}).get("lang", "") if anchor else ""}
        for code, link in links.items():
            if (code not in siblings and link["link_type"] in {"translation", "child_translation"}
                    and (not anchor or code not in facts or facts[code].get("kind") == anchor.get("kind"))):
                languages[code] = link["lang"]
        if anchor:
            official = anchor.get("language_members") or {}
            if canonical in official.values():
                languages.update({code: lang for lang, code in official.items() if code not in siblings})
            # 旧快照只有 language_codes 时，用双方发行事实核对同一形态。
            for code in anchor.get("language_codes") or ():
                other = facts.get(code)
                if (other and code not in siblings and anchor.get("kind")
                        and other.get("kind") == anchor.get("kind")
                        and other.get("maker_id") == anchor.get("maker_id")
                        and canonical in (other.get("language_codes") or ())):
                    languages[code] = other.get("lang", "")
        return languages

    @staticmethod
    def _is_third_party_translation_link(link):
        return (link.get("link_type") in {"translation", "child_translation"}
                and link.get("evidence_status") == "verified"
                and link.get("evidence_source") == "translation_info")

    def _completion_duplicate_translation_codes(self, works, links, is_bonus):
        # 只折叠同一社团内有唯一已验证原作的译作行；不按标题、语言或库存目录猜关系。
        originals = {row.canonical_rjcode for row in works if not is_bonus[row.canonical_rjcode]}
        parents = defaultdict(set)
        for parent, variants in links.items():
            for code, link in variants.items():
                if code != parent and code in originals and self._is_third_party_translation_link(link):
                    parents[code].add(parent)
        return {code for code, candidates in parents.items()
                if len(candidates) == 1 and (parent := next(iter(candidates))) in originals and parent not in parents}

    def _build_completion_view_state_uncached(self, circle_id_or_query: str, *, db=None, as_of=None,
                                             source_codes=None, cover_facts=None, paid_bonus_parents=None) -> Dict[str, Any]:
        state_key = str(circle_id_or_query or "").strip()
        owns_session = db is None
        db = db if db is not None else SessionLocal()
        try:
            catalog = self._find_circle_catalog_for_view(db, circle_id_or_query)
            work_query = (
                db.query(CircleWork)
                .filter(CircleWork.circle_id == catalog.circle_id)
            )
            if source_codes is not None:
                work_query = work_query.filter(CircleWork.canonical_rjcode.in_(source_codes))
            works = work_query.order_by(CircleWork.updated_at.desc(), CircleWork.canonical_rjcode).all()
            if not owns_session:
                from types import SimpleNamespace
                works = [SimpleNamespace(**{column.key: getattr(row, column.key)
                                            for column in CircleWork.__table__.columns}) for row in works]
            work_canonical_rjcodes = [row.canonical_rjcode for row in works if str(row.canonical_rjcode or "").strip()]
            link_rows = (
                db.query(WorkCanonicalLink)
                .filter(
                    WorkCanonicalLink.evidence_status == "verified",
                    or_(
                        WorkCanonicalLink.canonical_rjcode.in_(work_canonical_rjcodes),
                        WorkCanonicalLink.link_type.in_(("bonus", "translation", "child_translation"))
                        & WorkCanonicalLink.linked_rjcode.in_(work_canonical_rjcodes),
                    ),
                )
                .all()
                if works else []
            )
            cached_bonus_languages: Dict[str, Set[str]] = defaultdict(set)
            if work_canonical_rjcodes:
                for work_rjcode, language in db.query(
                    ASMRResourceRecord.work_rjcode, ASMRResourceRecord.language,
                ).filter(
                    ASMRResourceRecord.work_rjcode.in_(work_canonical_rjcodes),
                    ASMRResourceRecord.language.isnot(None),
                    ASMRResourceRecord.language != "",
                ).all():
                    normalized_language = str(language or "").strip().upper().replace("-", "_")
                    if normalized_language:
                        cached_bonus_languages[self.normalize_rjcode(work_rjcode)].add(normalized_language)
            confirmed_bonus_rjcodes = self._confirmed_bonus_rjcodes(
                db, work_canonical_rjcodes, circle_id=catalog.circle_id,
            )
            early_bonus_state_map: Dict[str, str] = {}
            if work_canonical_rjcodes:
                state_rows = (
                    db.query(DLsiteBonusOriginalProbeState)
                    .filter(
                        DLsiteBonusOriginalProbeState.circle_id == catalog.circle_id,
                        DLsiteBonusOriginalProbeState.original_rjcode.in_(work_canonical_rjcodes),
                        DLsiteBonusOriginalProbeState.strategy_version == DLsiteBonusProbeService.PROBE_STRATEGY_VERSION,
                        DLsiteBonusOriginalProbeState.status.in_(("no_bonus", "has_bonus")),
                    )
                    .all()
                )
                early_bonus_state_map = {
                    normalized: str(row.status or "").strip()
                    for row in state_rows
                    for normalized in [self.normalize_rjcode(row.original_rjcode)]
                    if normalized
                }
            link_map_by_canonical: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
            for link_row in link_rows:
                if link_row.link_type == "bonus":
                    continue
                link_map_by_canonical[str(link_row.canonical_rjcode or "")][str(link_row.linked_rjcode or "")] = {
                    "link_type": str(link_row.link_type or ""),
                    "lang": str(link_row.lang or ""),
                    "evidence_source": link_row.evidence_source,
                    "evidence_status": link_row.evidence_status,
                }
            inventory_languages = {}
            is_bonus_by_work = {}
            paid_bonus_codes = {row.canonical_rjcode for row in works if is_dmm_bonus_title(row.title)}
            for row in works:
                is_bonus = (row.is_bonus_work or row.canonical_rjcode in paid_bonus_codes
                            or self.normalize_rjcode(row.canonical_rjcode) in confirmed_bonus_rjcodes)
                is_bonus_by_work[row.canonical_rjcode] = is_bonus
                inventory_languages[row.canonical_rjcode] = self._completion_inventory_languages(
                    row, link_map_by_canonical.get(row.canonical_rjcode, {}), is_bonus=is_bonus,
                )
                # 只读该 RJ 自己已缓存的 ASMR 资源语言；冲突值保持未知，不借父作品推断。
                own_languages = cached_bonus_languages.get(self.normalize_rjcode(row.canonical_rjcode), set())
                if is_bonus and len(own_languages) == 1:
                    inventory_languages[row.canonical_rjcode][row.canonical_rjcode] = next(iter(own_languages))
            duplicate_translations = self._completion_duplicate_translation_codes(works, link_map_by_canonical, is_bonus_by_work)

            # 库存快照是实际拥有版本的事实来源。旧数据可能没有把翻译 RJ
            # 写入 work_canonical_links / linked_rjcodes，但仍归属于同一个
            # canonical_rjcode；物化时必须把这些真实 RJ 纳入命中候选。
            owned_inventory_rows = (
                db.query(LibraryOwnedWork)
                .filter(LibraryOwnedWork.canonical_rjcode.in_(
                    [row.canonical_rjcode for row in works
                     if not is_bonus_by_work[row.canonical_rjcode]]
                ))
                .all()
                if works else []
            )
            for owned_row in owned_inventory_rows:
                canonical = self.normalize_rjcode(owned_row.canonical_rjcode)
                if not canonical or canonical not in inventory_languages:
                    continue
                for owned_code in self._actual_owned_rjcodes(owned_row):
                    normalized_owned = self.normalize_rjcode(owned_code)
                    if normalized_owned and normalized_owned != canonical:
                        inventory_languages[canonical].setdefault(normalized_owned, "")

            inventory_keys = {code for languages in inventory_languages.values() for code in languages}
            owned_rows = {
                owned.canonical_rjcode: (owned, self._actual_owned_rjcodes(owned))
                for owned in db.query(LibraryOwnedWork)
                .filter(LibraryOwnedWork.canonical_rjcode.in_(inventory_keys))
            } if inventory_keys else {}
            owned_by_work = {}
            for row in works:
                canonical = row.canonical_rjcode
                languages = inventory_languages[canonical]
                primary, matched = None, []
                for code in languages:
                    if code not in owned_rows:
                        continue
                    owned, actual = owned_rows[code]
                    matches = [actual_code for actual_code in actual if actual_code in languages]
                    if code == canonical and not matches and (is_bonus_by_work[canonical] or not actual):
                        # 特典沿用独立的精确校验；旧库存可能没有任何可解析的 RJ。
                        primary = owned
                    if matches:
                        primary = primary or owned
                        matched.extend(matches)
                owned_by_work[canonical] = (primary, list(dict.fromkeys(matched)))
            metadata_lookup_rjcodes: List[str] = []
            metadata_lookup_seen: Set[str] = set()
            for row in works:
                for candidate in [
                    row.canonical_rjcode,
                    row.display_rjcode,
                    *(row.linked_rjcodes or []),
                    *(link_map_by_canonical.get(str(row.canonical_rjcode or ""), {}).keys()),
                    *inventory_languages[row.canonical_rjcode],
                ]:
                    normalized_candidate = self.normalize_rjcode(candidate)
                    if normalized_candidate and normalized_candidate not in metadata_lookup_seen:
                        metadata_lookup_seen.add(normalized_candidate)
                        metadata_lookup_rjcodes.append(normalized_candidate)
            metadata_map_all = self._load_cached_metadata_map(db, metadata_lookup_rjcodes, use_cache=owns_session)
            local_download_session_map = self._build_local_download_session_map(db, works, link_map_by_canonical)
        finally:
            if owns_session:
                db.close()

        image_cache_service = get_circle_image_cache_service()
        now_local_for_view = as_of or get_local_now()
        for row in works:
            if is_bonus_by_work[row.canonical_rjcode]:
                row.is_bonus_work = True
        items = [
            self._build_completion_item(
                catalog=catalog,
                row=row,
                owned_row=owned_by_work[row.canonical_rjcode][0],
                matched_owned_codes=None if row.is_bonus_work else owned_by_work[row.canonical_rjcode][1],
                inventory_languages=inventory_languages[row.canonical_rjcode],
                link_map_by_canonical=link_map_by_canonical,
                metadata_map_all=metadata_map_all,
                local_download_session_map=local_download_session_map,
                image_cache_service=image_cache_service,
                check_cover_files=False,
                include_source_compare=True,
                include_heavy_fields=False,
                now_local_for_view=now_local_for_view,
            )
            for row in works
            if row.canonical_rjcode not in duplicate_translations
            and "dlsite_edition_bonus_review" not in (row.source_mask or "").split(",")
        ]
        items = self._completion_apply_explicit_bonus_parent_codes(items, link_rows)
        if paid_bonus_codes:
            if paid_bonus_parents is None:
                paid_bonus_parents = dmm_bonus_parents(works)
            for item in items:
                code = item["canonical_rjcode"]
                if code not in paid_bonus_codes:
                    continue
                item["bonus_kind"] = "dmm"
                if not item.get("bonus_parent_rjcode") and (parent := paid_bonus_parents.get(code)):
                    item["bonus_parent_rjcode"] = parent
                    item["bonus_parent_from_dmm_title"] = True
        items = self._completion_attach_bonus_parent_codes(items)
        bonus_codes = [item["display_rjcode"] for item in items if item.get("is_bonus_work")]
        if cover_facts is None:
            cover_facts = image_cache_service.cover_facts(bonus_codes, refresh=True) if bonus_codes else {}
        for item in items:
            if not item.get("is_bonus_work"):
                continue
            fact = cover_facts.get(item["display_rjcode"])
            item["cover_confirmed_available"] = fact is True
            item["cover_confirmed_missing"] = fact is False
            if fact is False:
                item["cover_available"] = False
        self._completion_apply_early_bonus_status(items, early_bonus_state_map)
        # 去重前仅保存探测需要的 RJ，避免在 Redis state 内重复序列化完整作品。
        bonus_cover_candidates = [
            {"display_rjcode": item["display_rjcode"], "is_bonus_work": True}
            for item in items if item.get("is_bonus_work")
        ]
        items = self._completion_prune_bonus_items(items)
        catalog_payload = {
            "circle_id": catalog.circle_id,
            "circle_name": catalog.circle_name,
            "source_mask": catalog.source_mask or "",
            "last_indexed_at": catalog.last_indexed_at.isoformat() if catalog.last_indexed_at else None,
        }
        state = {"catalog": catalog_payload, "items": items, "bonus_cover_candidates": bonus_cover_candidates}
        return state

    def _completion_summary_from_items(self, catalog: Any, items: List[Dict[str, Any]], *, visible_items: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        from .circle_completion_presentation import completion_bonus_inventory_scope

        visible = items if visible_items is None else visible_items
        hidden_bonuses, _ = completion_bonus_inventory_scope(items)
        scoped = [item for item in items if item.get("canonical_rjcode") not in hidden_bonuses]
        visible = [item for item in visible if item.get("canonical_rjcode") not in hidden_bonuses]
        owned_items = [item for item in scoped if item.get("owned")]
        compare_missing = [
            item for item in items
            if not item.get("server_owned") and not item.get("has_dlsite") and not item.get("has_downloadable_source", item.get("has_asmr_one"))
        ]
        circle_id = catalog.get("circle_id") if isinstance(catalog, dict) else catalog.circle_id
        circle_name = catalog.get("circle_name") if isinstance(catalog, dict) else catalog.circle_name
        source_mask = catalog.get("source_mask") if isinstance(catalog, dict) else (catalog.source_mask or "")
        last_indexed_at = (
            catalog.get("last_indexed_at")
            if isinstance(catalog, dict)
            else (catalog.last_indexed_at.isoformat() if catalog.last_indexed_at else None)
        )
        return {
            "circle_id": circle_id,
            "circle_name": circle_name,
            "source_mask": source_mask,
            "last_indexed_at": last_indexed_at,
            "local_owned_count": sum(1 for item in items if item.get("local_owned")),
            "server_owned_count": sum(1 for item in items if item.get("server_owned")),
            "owned_count": sum(1 for item in items if item.get("owned")),
            "missing_count": sum(1 for item in scoped if not item.get("owned")),
            "downloadable_count": sum(1 for item in scoped if not item.get("owned") and item.get("has_downloadable_source", item.get("has_asmr_one"))),
            "dl_only_count": sum(1 for item in scoped if not item.get("owned") and not item.get("has_downloadable_source", item.get("has_asmr_one"))),
            "dl_count": sum(1 for item in items if item.get("has_dlsite")),
            "filtered_count": len(visible),
            "total_works": len(items),
            "unreleased_count": sum(1 for item in items if not item.get("owned") and item.get("is_unreleased")),
            "new_works_count": sum(1 for item in items if item.get("is_new_work")),
            "bonus_works_count": sum(1 for item in items if item.get("is_bonus_work")),
            "owned_stats": {
                "total": len(owned_items),
                "original": sum(1 for item in owned_items if self._completion_variant_group_key(item, owned=True) == "original" and not item.get("subtitle_present")),
                "simplified": sum(1 for item in owned_items if self._completion_variant_group_key(item, owned=True) == "simplified"),
                "traditional": sum(1 for item in owned_items if self._completion_variant_group_key(item, owned=True) == "traditional"),
                "subtitle": sum(1 for item in owned_items if self._completion_variant_group_key(item, owned=True) == "original" and item.get("subtitle_present")),
                "bonus": sum(1 for item in owned_items if item.get("is_bonus_work")),
            },
            "compare_stats": {
                "total": len(items),
                "kikoeru": sum(1 for item in items if item.get("server_owned")),
                "dlsite": sum(1 for item in items if item.get("has_dlsite")),
                "asmr_one": sum(1 for item in items if item.get("has_asmr_one")),
                "yaas": sum(1 for item in items if any(source.get("id") == "imoutoheaven" for source in item.get("resource_sources", []))),
                "link_sheet": sum(1 for item in items if any(source.get("id") == "link_sheet" for source in item.get("resource_sources", []))),
                "missing": len(compare_missing),
            },
            "status_filter_counts": {
                "missing": {
                    key: sum(1 for item in scoped if self._is_preferred_missing_completion_item(item) and self._completion_item_matches_status_filter(item, key))
                    for key in ["repairable", "downloadable", "missing", "no_source", "has_early_bonus", "no_early_bonus"]
                },
                "owned": {
                    key: sum(1 for item in owned_items if self._completion_item_matches_status_filter(item, key))
                    for key in ["repairable", "downloadable", "missing", "no_source", "has_early_bonus", "no_early_bonus"]
                },
            },
        }

    def _is_preferred_missing_completion_item(self, item: Dict[str, Any]) -> bool:
        if item.get("owned"):
            return False
        # 没有任何可下载来源的缺失作品仍是用户需要处理的缺失项，
        # 不能因为版本分组为 other / 未标记就从列表中隐藏。
        if not item.get("has_downloadable_source", item.get("has_asmr_one")):
            return True
        preferred_variant = item.get("preferred_variant")
        if not isinstance(preferred_variant, dict):
            # 缺失作品没有可用版本时仍必须出现在“缺失作品”列表，
            # 否则 missing_count 会大于列表实际可见数量。
            return True
        group_key = str(preferred_variant.get("group_key") or "original").strip()
        return bool(item.get("edition_members") or preferred_variant.get("official_language")) or group_key in {
            "original", "simplified", "traditional", "",
        }

    def _filter_completion_items_for_tab(
        self,
        items: List[Dict[str, Any]],
        *,
        tab: str,
        include_dl_only: bool,
        status_filters: Optional[List[str]] = None,
        owned_filter: str = "all",
        compare_filter: str = "all",
        search: str = "",
    ) -> List[Dict[str, Any]]:
        tab_key = str(tab or "missing").strip().lower()
        source_visible_items = []
        for item in items:
            if not (include_dl_only or item.get("owned") or item.get("has_downloadable_source", item.get("has_asmr_one"))):
                continue
            bonuses = item.get("bonus_works")
            if isinstance(bonuses, list):
                item = {
                    **item,
                    "bonus_works": list(bonuses),
                }
            source_visible_items.append(item)
        if tab_key == "owned":
            rows = [item for item in source_visible_items if item.get("owned")]
            owned_filter = str(owned_filter or "all").strip().lower()
            if owned_filter != "all":
                def _owned_filter_match(item: Dict[str, Any]) -> bool:
                    group_key = self._completion_variant_group_key(item, owned=True)
                    has_subtitle = group_key == "original" and bool(item.get("subtitle_present"))
                    if owned_filter == "original":
                        return group_key == "original" and not has_subtitle
                    if owned_filter == "simplified":
                        return group_key == "simplified"
                    if owned_filter == "traditional":
                        return group_key == "traditional"
                    if owned_filter == "subtitle":
                        return has_subtitle
                    if owned_filter == "bonus":
                        return bool(item.get("is_bonus_work"))
                    return True
                rows = [item for item in rows if _owned_filter_match(item)]
        elif tab_key == "compare":
            rows = list(source_visible_items)
            compare_filter = str(compare_filter or "all").strip().lower()
            if compare_filter != "all":
                def _compare_match(item: Dict[str, Any]) -> bool:
                    source_compare = item.get("source_compare") if isinstance(item.get("source_compare"), dict) else {}
                    dlsite = source_compare.get("dlsite") if isinstance(source_compare.get("dlsite"), dict) else {}
                    asmr_one = source_compare.get("asmr_one") if isinstance(source_compare.get("asmr_one"), dict) else {}
                    if compare_filter == "kikoeru":
                        return bool(item.get("server_owned"))
                    if compare_filter == "dlsite":
                        return bool(dlsite.get("all_rjcodes"))
                    if compare_filter == "asmr_one":
                        return bool(asmr_one.get("primary_rjcode"))
                    if compare_filter == "yaas":
                        return any(source.get("id") == "imoutoheaven" for source in item.get("resource_sources", []))
                    if compare_filter == "link_sheet":
                        return any(source.get("id") == "link_sheet" for source in item.get("resource_sources", []))
                    if compare_filter == "missing":
                        return not item.get("server_owned") and not dlsite.get("all_rjcodes") and not item.get("has_downloadable_source", item.get("has_asmr_one"))
                    return True
                rows = [item for item in rows if _compare_match(item)]
        else:
            rows = [item for item in source_visible_items if self._is_preferred_missing_completion_item(item)]

        rows = self._completion_apply_status_filters(rows, status_filters or [])
        if search:
            rows = [item for item in rows if self._completion_search_match(item, search)]
        return rows

    def _sort_completion_items(self, rows: List[Dict[str, Any]], sort: str) -> List[Dict[str, Any]]:
        sort_key = str(sort or "updated_desc").strip().lower()
        if sort_key in {"release_asc", "release_desc"}:
            direction = 1 if sort_key == "release_asc" else -1
            return sorted(
                rows,
                key=lambda item: (
                    int(bool(item.get("is_unreleased")) or is_unreleased(item.get("release_date"))) * direction,
                    self._completion_release_timestamp(item) * direction,
                    str(item.get("title") or ""),
                ),
            )
        return rows

    async def build_circle_completion_summary(self, circle_id_or_query: str, *, include_dl_only: bool = True) -> Dict[str, Any]:

        if not self._completion_state_builder_overridden():
            scope = await self._resolve_completion_scope(circle_id_or_query)
            return await asyncio.to_thread(self._read_published_completion, scope, "summary", include_dl_only=include_dl_only)

        from .request_performance import measure_stage

        cache_enabled = not self._completion_state_builder_overridden()
        with measure_stage("circle_scope_ms"):
            scope = await self._resolve_completion_scope(circle_id_or_query) if cache_enabled else circle_id_or_query
        while True:
            version = await asyncio.to_thread(self._completion_version_tag, scope)
            state = await self._get_completion_view_state(scope, readonly=True)
            if not cache_enabled or version == await asyncio.to_thread(self._completion_version_tag, scope):
                break
        return await asyncio.to_thread(
            self._build_circle_completion_summary_sync, scope, state, version, include_dl_only=include_dl_only,
        )

    def _build_circle_completion_summary_sync(self, circle_id_or_query: str, state: Dict[str, Any], version: str, *, include_dl_only: bool = True) -> Dict[str, Any]:

        cache_key = self._completion_query_cache_key(
            "summary",
            circle_id_or_query,
            {"include_dl_only": bool(include_dl_only)},
            version_tag=version,
        )
        cache_enabled = not self._completion_state_builder_overridden()
        if cache_enabled:
            cached = self._completion_l1_l2_get(self._completion_summary_cache, "summary", cache_key)
            if isinstance(cached, dict):
                return cached

        catalog = state["catalog"]
        items = self._completion_items_with_resources(circle_id_or_query, state)
        visible_items = [
            item for item in items
            if include_dl_only or item.get("owned") or item.get("has_downloadable_source", item.get("has_asmr_one"))
        ]
        result = self._completion_summary_from_items(catalog, items, visible_items=visible_items)
        if cache_enabled:
            self._completion_l1_l2_set(
                self._completion_summary_cache,
                "summary",
                cache_key,
                result,
                ttl_seconds=self._COMPLETION_SUMMARY_REDIS_TTL_SECONDS,
            )
        return deepcopy(result)

    async def list_circle_completion_works(
        self,
        circle_id_or_query: str,
        *,
        tab: str = "missing",
        page: int = 1,
        page_size: int = 10,
        include_dl_only: bool = True,
        status_filters: Any = None,
        owned_filter: str = "all",
        compare_filter: str = "all",
        search: str = "",
        sort: str = "updated_desc",
        view_mode: str = "list",
    ) -> Dict[str, Any]:
        from .request_performance import measure_stage, run_sync_stage

        if not self._completion_state_builder_overridden():
            scope = await self._resolve_completion_scope(circle_id_or_query)
            result = await run_sync_stage("circle_published_page", self._read_published_completion,
                scope, "page", tab=tab, page=page, page_size=page_size, include_dl_only=include_dl_only,
                status_filters=status_filters, owned_filter=owned_filter, compare_filter=compare_filter,
                search=search, sort=sort, view_mode=view_mode)
            self._schedule_page_cover_alias_restores(scope, result.get("items") or [])
            return result

        cache_enabled = not self._completion_state_builder_overridden()
        with measure_stage("circle_scope"):
            scope = await self._resolve_completion_scope(circle_id_or_query) if cache_enabled else circle_id_or_query
        while True:
            version, resource_version = await run_sync_stage(
                "circle_versions", self._completion_version_tags, scope
            )
            query = dict(tab=tab, page=page, page_size=page_size, include_dl_only=include_dl_only,
                         status_filters=status_filters, owned_filter=owned_filter, compare_filter=compare_filter,
                         search=search, sort=sort, view_mode=view_mode, resource_version=resource_version)
            if cache_enabled:
                cached = await run_sync_stage("circle_page_lookup", self._list_circle_completion_works_sync, scope, None, version, **query)
                if cached is not None:
                    current_version, current_resource_version = await run_sync_stage(
                        "circle_versions_recheck", self._completion_version_tags, scope
                    )
                    if version == current_version and resource_version == current_resource_version:
                        self._schedule_page_cover_alias_restores(scope, cached.get("items") or [])
                        return cached
                    continue
            with measure_stage("circle_state_ms"):
                state = await self._get_completion_view_state(scope, readonly=True)
            result = await run_sync_stage("circle_page_build", self._list_circle_completion_works_sync, scope, state, version, **query)
            if cache_enabled:
                current_version, current_resource_version = await run_sync_stage(
                    "circle_versions_recheck", self._completion_version_tags, scope
                )
                versions_match = version == current_version and resource_version == current_resource_version
            else:
                versions_match = True
            if versions_match:
                self._schedule_page_cover_alias_restores(scope, result.get("items") or [])
                return result

    def _list_circle_completion_works_sync(
        self,
        circle_id_or_query: str,
        state: Optional[Dict[str, Any]],
        version: str,
        *,
        tab: str = "missing",
        page: int = 1,
        page_size: int = 10,
        include_dl_only: bool = True,
        status_filters: Any = None,
        owned_filter: str = "all",
        compare_filter: str = "all",
        search: str = "",
        sort: str = "updated_desc",
        view_mode: str = "list",
        resource_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        from .request_performance import measure_stage, request_metrics

        normalized_filters = self._completion_status_filters(status_filters)
        tab_key = str(tab or "missing").strip().lower()
        card_mode = str(view_mode or "").strip().lower() == "card"
        safe_page_size = max(1, min(200, int(page_size or 10)))
        safe_page_request = max(1, int(page or 1))
        query_cache_key = self._completion_query_cache_key(
            "selection",
            circle_id_or_query,
            {
                "tab": tab_key,
                "include_dl_only": bool(include_dl_only),
                "status_filters": normalized_filters,
                "owned_filter": str(owned_filter or "all").strip().lower(),
                "compare_filter": str(compare_filter or "all").strip().lower(),
                "search": str(search or "").strip(),
                "sort": str(sort or "updated_desc").strip().lower(),
                "view_mode": "card" if card_mode else "list",
            },
            version_tag=version,
            resource_version_tag=resource_version,
        )
        selection_key = query_cache_key
        query_cache_key = f"{selection_key}|page:{safe_page_request}:{safe_page_size}"
        cache_enabled = not self._completion_state_builder_overridden()
        if cache_enabled:
            with measure_stage("page_cache_get"):
                cached = self._completion_l1_l2_get(self._completion_page_cache, "page", query_cache_key)
            metrics = request_metrics.get()
            if metrics is not None:
                metrics["page_cache_hit"] = isinstance(cached, dict)
            if isinstance(cached, dict):
                return cached

        lock = self._completion_selection_locks[hash(selection_key) % len(self._completion_selection_locks)]
        with measure_stage("projection_selection_lock_wait_ms"):
            lock.acquire()
        try:
            selection = self._completion_selection_cache.get(selection_key) if cache_enabled else None
            projection_page = None
            if selection is None and cache_enabled and resource_version is not None:
                from .circle_completion_projection import build_projection_rows, publish_projection, read_projection_page
                projection_key = self._completion_query_cache_key(
                    "projection", circle_id_or_query, {}, version_tag=version, resource_version_tag=resource_version,
                )
                projection_query = dict(
                    tab=tab_key, include_dl_only=bool(include_dl_only), status_filters=normalized_filters,
                    owned_filter=str(owned_filter or "all").strip().lower(),
                    compare_filter=str(compare_filter or "all").strip().lower(), search=str(search or ""),
                    sort=str(sort or "updated_desc").strip().lower(), view_mode="card" if card_mode else "list",
                )
                with measure_stage("projection_read"):
                    projection_page = read_projection_page(
                        projection_key, safe_page_request, safe_page_size, session_factory=SessionLocal, **projection_query,
                    )
                # 卡片首屏优先返回；首次同步生成投影会为多种视图/筛选组合
                # 全量分类并写入数据库，耗时与当前页大小无关。
                if projection_page is None and state is not None and not card_mode:
                    items = self._completion_items_with_resources(circle_id_or_query, state)
                    summary = self._completion_summary_from_items(state["catalog"], items)
                    published = publish_projection(
                        projection_key, circle_id_or_query, f"{version}:r{resource_version}",
                        build_projection_rows(self, items), summary,
                        lambda: version == self._completion_version_tag(circle_id_or_query)
                        and resource_version == self._completion_resource_version_tag(circle_id_or_query),
                        session_factory=SessionLocal,
                    )
                    if not published:
                        return None
                    with measure_stage("projection_read"):
                        projection_page = read_projection_page(
                            projection_key, safe_page_request, safe_page_size, session_factory=SessionLocal, **projection_query,
                        )
            if selection is None:
                if projection_page is not None:
                    selection = {"rows": projection_page["rows"], "summary": projection_page["summary"]}
            if selection is None:
                if state is None:
                    return None
                catalog = state["catalog"]
                items = self._completion_items_with_resources(circle_id_or_query, state)
                from .circle_completion_presentation import completion_bonus_inventory_scope
                hidden_bonuses, bonus_options = completion_bonus_inventory_scope(items)
                candidates = [
                    {**item, "bonus_download_options": bonus_options[item["canonical_rjcode"]]}
                    if item["canonical_rjcode"] in bonus_options else item
                    for item in items
                    if tab_key == "compare" or item["canonical_rjcode"] not in hidden_bonuses
                ]
                if card_mode and tab_key in {"missing", "owned"}:
                    with measure_stage("filter_ms"):
                        grouped_filtered = self._filter_completion_items_for_card_tab(
                            candidates,
                            tab=tab_key,
                            include_dl_only=include_dl_only,
                            status_filters=normalized_filters,
                            owned_filter=owned_filter,
                            search=search,
                        )
                    with measure_stage("sort_ms"):
                        grouped_filtered = self._sort_completion_items(grouped_filtered, sort)
                    filtered = [
                        member
                        for item in grouped_filtered
                        for member in self._completion_group_members(item)
                    ]
                else:
                    with measure_stage("filter_ms"):
                        filtered = self._filter_completion_items_for_tab(
                            candidates,
                            tab=tab,
                            include_dl_only=include_dl_only,
                            status_filters=normalized_filters,
                            owned_filter=owned_filter,
                            compare_filter=compare_filter,
                            search=search,
                        )
                    with measure_stage("sort_ms"):
                        filtered = self._sort_completion_items(filtered, sort)
                    with measure_stage("group_ms"):
                        if tab_key in {"missing", "owned"}:
                            with measure_stage("bonus_state_ms"):
                                grouped_filtered = self._completion_group_bonus_items(
                                    [dict(item) for item in filtered]
                                )
                        else:
                            grouped_filtered = filtered
                summary = self._completion_summary_from_items(catalog, items, visible_items=filtered)
                if tab_key == "missing":
                    summary["missing_count"] = len(filtered)
                selection = {"rows": grouped_filtered, "summary": summary}
                if cache_enabled:
                    self._completion_selection_cache[selection_key] = selection
        finally:
            lock.release()
        grouped_filtered = selection["rows"]
        summary = selection["summary"]
        total = projection_page["total"] if projection_page is not None else len(grouped_filtered)
        page_count = max(1, (total + safe_page_size - 1) // safe_page_size)
        safe_page = max(1, min(page_count, safe_page_request))
        start = (safe_page - 1) * safe_page_size
        from .request_performance import measure_stage
        with measure_stage("copy_ms"):
            page_items = deepcopy(
                grouped_filtered if projection_page is not None
                else grouped_filtered[start:start + safe_page_size]
            )
        from .circle_completion_presentation import present_completion_rows
        with measure_stage("present"):
            present_completion_rows(self, page_items)
        if tab_key == "compare":
            with measure_stage("copy_ms"):
                payload_items = [self._build_completion_compare_item(item) for item in page_items]
        else:
            with measure_stage("copy_ms"):
                payload_items = [self._strip_completion_internal_fields(item) for item in page_items]
        result = {
            **summary,
            "tab": tab_key,
            "items": payload_items,
            "total": total,
            "page": safe_page,
            "page_size": safe_page_size,
            "page_count": page_count,
            "status_filters": normalized_filters,
            "data_version": f"{version}:r{resource_version or self._completion_resource_version_tag(circle_id_or_query)}",
        }
        if cache_enabled:
            with measure_stage("page_cache_set"):
                self._completion_l1_l2_set(
                    self._completion_page_cache,
                    "page",
                    query_cache_key,
                    result,
                    ttl_seconds=self._COMPLETION_PAGE_REDIS_TTL_SECONDS,
                )
        with measure_stage("copy_ms"):
            return deepcopy(result)

    async def list_circle_completion_work_codes(
        self,
        circle_id_or_query: str,
        *,
        tab: str = "missing",
        include_dl_only: bool = True,
        status_filters: Any = None,
        owned_filter: str = "all",
        compare_filter: str = "all",
        search: str = "",
        sort: str = "updated_desc",
        selection_only: bool = False,
    ) -> Dict[str, Any]:
        if not self._completion_state_builder_overridden():
            scope = await self._resolve_completion_scope(circle_id_or_query)
            return await asyncio.to_thread(self._read_published_completion, scope, "codes", tab=tab,
                include_dl_only=include_dl_only, status_filters=status_filters, owned_filter=owned_filter,
                compare_filter=compare_filter, search=search, sort=sort, selection_only=selection_only)
        scope = await self._resolve_completion_scope(circle_id_or_query)
        state = await self._get_completion_view_state(scope, readonly=True)
        result = await asyncio.to_thread(
            self._prepare_completion_work_codes, scope, state, tab=tab,
            include_dl_only=include_dl_only, status_filters=status_filters,
            owned_filter=owned_filter, compare_filter=compare_filter,
            search=search, sort=sort, selection_only=selection_only,
        )
        date_items = result.pop('_date_items', None)
        cache_key = result.pop('_cache_key', None)
        if date_items is None:
            return result
        limiter = asyncio.Semaphore(4)
        async def resolve_date(entry):
            code, item, candidates = entry
            if item.get("is_unreleased") or is_unreleased(item.get("release_date")):
                return code, ""
            async with limiter:
                return code, await self._completion_resolve_bonus_probe_release_date(item, candidates)
        dates = await asyncio.gather(*(resolve_date(entry) for entry in date_items))
        result['release_dates_by_rjcode'] = {code: date for code, date in dates if date}
        result['completed_bonus_probe_dates'] = await asyncio.to_thread(
            self._completion_completed_probe_dates, result['circle_id'], list(result['release_dates_by_rjcode'].values()))
        if cache_key:
            await asyncio.to_thread(self._completion_l1_l2_set, self._completion_codes_cache,
                'work-codes', cache_key, result, ttl_seconds=self._COMPLETION_CODES_REDIS_TTL_SECONDS)
        return result

    def _read_published_completion(self, scope, operation, **query):
        from .circle_completion_published import read_published
        return read_published(self, SessionLocal, scope, operation, **query)

    def _completion_completed_probe_dates(self, circle_id, dates):
        if not dates:
            return []
        from .dlsite_bonus_probe_service import get_dlsite_bonus_probe_service
        service = get_dlsite_bonus_probe_service()
        try:
            context = service.resolve_circle_context(circle_id)
            return service.reusable_completed_release_dates(
                maker_id=str(context.get('maker_id') or '').strip().upper(),
                release_dates=dates, mode='deep', gap_limit=500)
        except Exception:
            logger.debug('查询已完成特典探测日期失败 circle=%s', circle_id, exc_info=True)
            return []

    def _prepare_completion_work_codes(
        self,
        circle_id_or_query: str,
        state: Dict[str, Any],
        *,
        tab: str = "missing",
        include_dl_only: bool = True,
        status_filters: Any = None,
        owned_filter: str = "all",
        compare_filter: str = "all",
        search: str = "",
        sort: str = "updated_desc",
        selection_only: bool = False,
    ) -> Dict[str, Any]:
        normalized_filters = self._completion_status_filters(status_filters)
        tab_key = str(tab or "missing").strip().lower()
        query_cache_key = self._completion_query_cache_key(
            "work-codes",
            circle_id_or_query,
            {
                "tab": tab_key,
                "include_dl_only": bool(include_dl_only),
                "status_filters": normalized_filters,
                "owned_filter": str(owned_filter or "all").strip().lower(),
                "compare_filter": str(compare_filter or "all").strip().lower(),
                "search": str(search or "").strip(),
                "sort": str(sort or "updated_desc").strip().lower(),
                "selection_only": bool(selection_only),
            },
        )
        cache_enabled = not self._completion_state_builder_overridden()
        if cache_enabled:
            cached = self._completion_l1_l2_get(self._completion_codes_cache, "work-codes", query_cache_key)
            if isinstance(cached, dict):
                return cached

        catalog = state["catalog"]
        items = self._completion_items_with_resources(circle_id_or_query, state)
        filtered = self._filter_completion_items_for_tab(
            items,
            tab=tab,
            include_dl_only=include_dl_only,
            status_filters=normalized_filters,
            owned_filter=owned_filter,
            compare_filter=compare_filter,
            search=search,
        )
        filtered = self._sort_completion_items(filtered, sort)
        grouped_for_bonus = (
            self._completion_group_bonus_items([dict(item) for item in filtered])
            if tab_key in {"missing", "owned"}
            else [dict(item) for item in filtered]
        )
        canonical_rjcodes = [
            str(item.get("canonical_rjcode") or "").strip()
            for item in filtered
            if str(item.get("canonical_rjcode") or "").strip()
        ]
        downloadable_rjcodes = [
            str(item.get("canonical_rjcode") or "").strip()
            for item in filtered
            if str(item.get("canonical_rjcode") or "").strip() and item.get("has_downloadable_source", item.get("has_asmr_one"))
        ]
        if selection_only:
            result = {
                "circle_id": catalog.get("circle_id") if isinstance(catalog, dict) else catalog.circle_id,
                "circle_name": catalog.get("circle_name") if isinstance(catalog, dict) else catalog.circle_name,
                "canonical_rjcodes": canonical_rjcodes,
                "downloadable_rjcodes": downloadable_rjcodes,
                "total": len(canonical_rjcodes),
                "downloadable_count": len(downloadable_rjcodes),
            }
            if cache_enabled:
                self._completion_l1_l2_set(
                    self._completion_codes_cache,
                    "work-codes",
                    query_cache_key,
                    result,
                    ttl_seconds=self._COMPLETION_CODES_REDIS_TTL_SECONDS,
                )
            return deepcopy(result)
        bonus_rjcodes = [
            str(item.get("canonical_rjcode") or "").strip()
            for item in filtered
            if str(item.get("canonical_rjcode") or "").strip() and item.get("is_bonus_work")
        ]
        has_bonus_rjcodes = [
            str(item.get("canonical_rjcode") or "").strip()
            for item in grouped_for_bonus
            if (
                str(item.get("canonical_rjcode") or "").strip()
                and not item.get("is_bonus_work")
                and item.get("bonus_works")
            )
        ]
        no_bonus_rjcodes = []
        if canonical_rjcodes:
            db = SessionLocal()
            try:
                rows = (
                    db.query(DLsiteBonusOriginalProbeState)
                    .filter(
                        DLsiteBonusOriginalProbeState.circle_id == (
                            catalog.get("circle_id") if isinstance(catalog, dict) else catalog.circle_id
                        ),
                        DLsiteBonusOriginalProbeState.original_rjcode.in_(canonical_rjcodes),
                        DLsiteBonusOriginalProbeState.strategy_version == DLsiteBonusProbeService.PROBE_STRATEGY_VERSION,
                        DLsiteBonusOriginalProbeState.status == "no_bonus",
                    )
                    .all()
                )
                no_bonus_rjcodes = [
                    self.normalize_rjcode(row.original_rjcode)
                    for row in rows
                    if self.normalize_rjcode(row.original_rjcode)
                ]
            finally:
                db.close()
        requested_rjcodes = {}
        release_dates_by_rjcode = {}
        date_items = []
        for item in filtered:
            code = str(item.get("canonical_rjcode") or "").strip()
            if not code:
                continue
            candidates = []
            for candidate in [
                (item.get("download_plan") or {}).get("rjcode") if isinstance(item.get("download_plan"), dict) else "",
                item.get("asmr_available_rjcode"),
                item.get("display_rjcode"),
                item.get("canonical_rjcode"),
                *(item.get("linked_rjcodes") or []),
            ]:
                normalized = self.normalize_rjcode(candidate)
                if normalized and normalized not in candidates:
                    candidates.append(normalized)
            if candidates:
                requested_rjcodes[code] = [self.normalize_rjcode(item.get("display_rjcode")) or code]
            date_items.append((code, item, candidates))
        completed_bonus_probe_dates = []
        result = {
            "circle_id": catalog.get("circle_id") if isinstance(catalog, dict) else catalog.circle_id,
            "circle_name": catalog.get("circle_name") if isinstance(catalog, dict) else catalog.circle_name,
            "canonical_rjcodes": canonical_rjcodes,
            "downloadable_rjcodes": downloadable_rjcodes,
            "bonus_rjcodes": bonus_rjcodes,
            "has_bonus_rjcodes": has_bonus_rjcodes,
            "no_bonus_rjcodes": no_bonus_rjcodes,
            "requested_rjcodes": requested_rjcodes,
            "release_dates_by_rjcode": release_dates_by_rjcode,
            "completed_bonus_probe_dates": completed_bonus_probe_dates,
            "total": len(canonical_rjcodes),
            "downloadable_count": len(downloadable_rjcodes),
        }
        result['_date_items'] = date_items
        result['_cache_key'] = query_cache_key if cache_enabled else None
        return result

    async def list_circle_completion_bonus_work_codes(self, circle_id_or_query: str) -> Dict[str, Any]:
        if not self._completion_state_builder_overridden():
            scope = await self._resolve_completion_scope(circle_id_or_query)
            return await asyncio.to_thread(self._read_published_completion, scope, "bonus")
        state = await self._get_completion_view_state(circle_id_or_query, readonly=True)
        return await asyncio.to_thread(self._prepare_completion_bonus_work_codes, circle_id_or_query, state)

    def _prepare_completion_bonus_work_codes(self, circle_id_or_query, state):
        query_cache_key = self._completion_query_cache_key("bonus-work-codes", circle_id_or_query, {})
        cache_enabled = not self._completion_state_builder_overridden()
        if cache_enabled:
            cached = self._completion_l1_l2_get(self._completion_codes_cache, "bonus-work-codes", query_cache_key)
            if isinstance(cached, dict):
                return cached

        catalog = state["catalog"]
        items = state["items"]
        seen: Set[str] = set()
        bonus_items: List[Dict[str, Any]] = []

        def add_bonus_item(item: Dict[str, Any]) -> None:
            if not isinstance(item, dict) or not bool(item.get("is_bonus_work")):
                return
            canonical = self.normalize_rjcode(item.get("canonical_rjcode"))
            if not canonical or canonical in seen:
                return
            seen.add(canonical)
            bonus_items.append(item)

        for item in items:
            add_bonus_item(item)
            for bonus in item.get("bonus_works") or []:
                add_bonus_item(bonus)

        # 兼容展示层把特典挂到原作卡片下的聚合形态；只读内存副本，不污染缓存。
        for item in self._completion_group_bonus_items(deepcopy(items)):
            for bonus in item.get("bonus_works") or []:
                add_bonus_item(bonus)

        canonical_rjcodes = [self.normalize_rjcode(item.get("canonical_rjcode")) for item in bonus_items]
        canonical_rjcodes = [code for code in canonical_rjcodes if code]
        result = {
            "circle_id": catalog.get("circle_id") if isinstance(catalog, dict) else catalog.circle_id,
            "circle_name": catalog.get("circle_name") if isinstance(catalog, dict) else catalog.circle_name,
            "canonical_rjcodes": canonical_rjcodes,
            "total": len(canonical_rjcodes),
            "items": [
                {
                    "canonical_rjcode": self.normalize_rjcode(item.get("canonical_rjcode")),
                    "display_rjcode": self.normalize_rjcode(item.get("display_rjcode")),
                    "title": str(item.get("title") or "").strip(),
                    "owned": bool(item.get("owned")),
                    "local_owned": bool(item.get("local_owned")),
                    "server_owned": bool(item.get("server_owned")),
                }
                for item in bonus_items
            ],
        }
        if cache_enabled:
            self._completion_l1_l2_set(
                self._completion_codes_cache,
                "bonus-work-codes",
                query_cache_key,
                result,
                ttl_seconds=self._COMPLETION_CODES_REDIS_TTL_SECONDS,
            )
        return deepcopy(result)

    async def locate_circle_completion_work(
        self,
        circle_id_or_query: str,
        *,
        rjcode: str,
        tab: str = "missing",
        page_size: int = 10,
        include_dl_only: bool = True,
        status_filters: Any = None,
        owned_filter: str = "all",
        compare_filter: str = "all",
        search: str = "",
        sort: str = "updated_desc",
        view_mode: str = "list",
    ) -> Dict[str, Any]:
        if not self._completion_state_builder_overridden():
            scope = await self._resolve_completion_scope(circle_id_or_query)
            return await asyncio.to_thread(self._read_published_completion, scope, "locate", rjcode=rjcode,
                tab=tab, page_size=page_size, include_dl_only=include_dl_only, status_filters=status_filters,
                owned_filter=owned_filter, compare_filter=compare_filter, search=search, sort=sort, view_mode=view_mode)
        state = await self._get_completion_view_state(circle_id_or_query)
        catalog = state["catalog"]
        items = state["items"]
        tab_key = str(tab or "missing").strip().lower()
        normalized_filters = self._completion_status_filters(status_filters)
        if str(view_mode or "").strip().lower() == "card" and tab_key in {"missing", "owned"}:
            filtered = self._filter_completion_items_for_card_tab(
                items, tab=tab_key, include_dl_only=include_dl_only,
                status_filters=normalized_filters, owned_filter=owned_filter, search=search,
            )
            filtered = self._sort_completion_items(filtered, sort)
        else:
            filtered = self._filter_completion_items_for_tab(
                items, tab=tab_key, include_dl_only=include_dl_only,
                status_filters=normalized_filters, owned_filter=owned_filter,
                compare_filter=compare_filter, search=search,
            )
            filtered = self._sort_completion_items(filtered, sort)
            if tab_key in {"missing", "owned"}:
                filtered = self._completion_group_bonus_items([dict(item) for item in filtered])
        safe_page_size = max(1, min(200, int(page_size or 10)))
        matched_index = -1
        matched_item: Optional[Dict[str, Any]] = None
        matched_bonus: Optional[Dict[str, Any]] = None
        for index, item in enumerate(filtered):
            if self._completion_item_matches_rjcode(item, rjcode):
                matched_index = index
                matched_item = item
                break
            for bonus in item.get("bonus_works") or []:
                if isinstance(bonus, dict) and self._completion_item_matches_rjcode(bonus, rjcode):
                    matched_index = index
                    matched_item = item
                    matched_bonus = bonus
                    break
            if matched_item is not None:
                break
        matched = matched_index >= 0 and matched_item is not None
        page = (matched_index // safe_page_size) + 1 if matched else 1
        page_count = max(1, (len(filtered) + safe_page_size - 1) // safe_page_size)
        highlight_item = matched_bonus or matched_item
        return {
            "circle_id": catalog.get("circle_id") if isinstance(catalog, dict) else catalog.circle_id,
            "circle_name": catalog.get("circle_name") if isinstance(catalog, dict) else catalog.circle_name,
            "tab": tab_key,
            "rjcode": self.normalize_rjcode(rjcode),
            "matched": matched,
            "canonical_rjcode": self.normalize_rjcode((highlight_item or {}).get("canonical_rjcode")) if highlight_item else "",
            "display_rjcode": self.normalize_rjcode((highlight_item or {}).get("display_rjcode")) if highlight_item else "",
            "parent_canonical_rjcode": self.normalize_rjcode(matched_item.get("canonical_rjcode")) if matched_item else "",
            "page": max(1, min(page_count, page)),
            "page_size": safe_page_size,
            "page_count": page_count,
            "total": len(filtered),
            "index": matched_index,
        }

    async def search_circle_completion_works(self, keyword: str = "", limit: int = 20) -> List[Dict[str, Any]]:
        """按 RJ / 标题在已建立的社团索引里反查作品归属。

        这是社团补全页的定位搜索，只读本地索引表，不触发 DLsite / Kikoeru
        网络请求；用户输入 RJ 后用它找到所属社团，再跳转到该社团详情页。
        """
        from sqlalchemy import or_ as sa_or, text as sa_text

        raw_keyword = str(keyword or "").strip()
        if not raw_keyword:
            return []
        safe_limit = max(1, min(50, int(limit or 20)))
        normalized_rj = self.normalize_rjcode(raw_keyword)
        if not re.fullmatch(r"[RVB]J(?:\d{6}|\d{8})", normalized_rj):
            normalized_rj = ""
        lowered_keyword = raw_keyword.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")
        like_pattern = f"%{lowered_keyword}%"

        db = SessionLocal()
        try:
            query = (
                db.query(CircleWork, CircleCatalog, LibraryOwnedWork)
                .join(CircleCatalog, CircleCatalog.circle_id == CircleWork.circle_id)
                .outerjoin(LibraryOwnedWork, LibraryOwnedWork.canonical_rjcode == CircleWork.canonical_rjcode)
            )

            if normalized_rj:
                # RJ 定位走等值 / JSONB 包含查询，避免把 RJ 也降级成拼接字段 ILIKE。
                # 特典行可能复用本体 canonical，真正的特典号通常在 display / linked 中。
                filters = [
                    CircleWork.canonical_rjcode == normalized_rj,
                    CircleWork.display_rjcode == normalized_rj,
                    sa_text(
                        "circle_works.linked_rjcodes @> CAST(:linked_rjcode_json AS jsonb)"
                    ).bindparams(linked_rjcode_json=json.dumps([normalized_rj], ensure_ascii=True)),
                ]
                order_by = (
                    (CircleWork.display_rjcode == normalized_rj).desc(),
                    (CircleWork.canonical_rjcode == normalized_rj).desc(),
                    CircleCatalog.last_indexed_at.desc(),
                    CircleWork.updated_at.desc(),
                )
            else:
                filters = [
                    sa_text(
                        """
                        (COALESCE(circle_works.canonical_rjcode, '') || ' ' ||
                         COALESCE(circle_works.display_rjcode, '') || ' ' ||
                         COALESCE(circle_works.title, '')) ILIKE :circle_work_search_pattern ESCAPE '!'
                        """
                    ).bindparams(circle_work_search_pattern=like_pattern),
                    sa_text(
                        """
                        (COALESCE(circle_catalogs.circle_name_normalized, '') || ' ' ||
                         COALESCE(circle_catalogs.circle_name, '') || ' ' ||
                         COALESCE(circle_catalogs.circle_id, '')) ILIKE :circle_catalog_search_pattern ESCAPE '!'
                        """
                    ).bindparams(circle_catalog_search_pattern=like_pattern),
                ]
                order_by = (
                    CircleCatalog.last_indexed_at.desc(),
                    CircleWork.updated_at.desc(),
                )
            rows = (
                query
                .filter(sa_or(*filters))
                .order_by(*order_by)
                .limit(safe_limit)
                .all()
            )

            metadata_codes: List[str] = []
            for work, _, _ in rows:
                for candidate in [
                    work.canonical_rjcode,
                    work.display_rjcode,
                    *(work.linked_rjcodes or []),
                ]:
                    normalized = self.normalize_rjcode(candidate)
                    if normalized and normalized not in metadata_codes:
                        metadata_codes.append(normalized)
            metadata_map = self._load_cached_metadata_map(db, metadata_codes)
            image_cache_service = get_circle_image_cache_service()

            results: List[Dict[str, Any]] = []
            seen: Set[Tuple[str, str]] = set()
            for work, catalog, owned_row in rows:
                circle_id = str(work.circle_id or "").strip()
                canonical = self.normalize_rjcode(work.canonical_rjcode)
                if not circle_id or not canonical:
                    continue
                dedupe_key = (circle_id, canonical)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)

                indexed_display = self.normalize_rjcode(work.display_rjcode) or canonical
                is_bonus_work = bool(work.is_bonus_work)
                # 特典的关联编号可能是父作品，不能当成特典的展示版本。
                display_rjcode = normalized_rj if normalized_rj and not is_bonus_work else indexed_display
                metadata = metadata_map.get(display_rjcode) or {}
                title = str(work.title or "").strip()
                if display_rjcode != indexed_display:
                    title = str(metadata.get("work_name") or title).strip()
                if not title:
                    title = str(metadata.get("work_name") or (metadata_map.get(canonical) or {}).get("work_name") or "").strip()
                release_date = str((metadata_map.get(display_rjcode) or metadata_map.get(canonical) or {}).get("release_date") or "").strip()
                cvs = list((metadata_map.get(display_rjcode) or metadata_map.get(canonical) or {}).get("cvs") or [])
                normalized_cover = self._normalize_dlsite_cover_url(
                    work.image_url if display_rjcode == indexed_display else metadata.get("cover_url"),
                    display_rjcode or canonical,
                    is_unreleased=self._is_future_release_date(release_date),
                )
                cover_cache_rjcode = image_cache_service.cache_rjcode_for_url(
                    normalized_cover,
                    display_rjcode or canonical,
                )
                # 搜索接口只读已有缓存；别在键入 RJ 时同步做别名恢复/磁盘写入。
                # 需要补齐的封面由详情页的后台恢复流程处理。
                local_cover_url = image_cache_service.get_local_url(
                    cover_cache_rjcode,
                    allow_missing=True,
                )
                local_thumb_url = image_cache_service.get_local_url(
                    cover_cache_rjcode,
                    variant="list",
                    allow_missing=True,
                )

                actual_owned_codes = set(self._actual_owned_rjcodes(owned_row))
                if is_bonus_work or normalized_rj:
                    owned_codes = {display_rjcode}
                else:
                    owned_codes = {canonical, display_rjcode, *(work.linked_rjcodes or [])}
                owned = bool(actual_owned_codes.intersection(owned_codes))

                results.append({
                    "circle_id": circle_id,
                    "circle_name": catalog.circle_name or circle_id,
                    "canonical_rjcode": canonical,
                    "display_rjcode": display_rjcode,
                    "requested_rjcode": normalized_rj,
                    "title": title or display_rjcode or canonical,
                    "linked_rjcodes": list(work.linked_rjcodes or []),
                    "image_url": local_cover_url or normalized_cover,
                    "remote_image_url": normalized_cover,
                    "thumb_image_url": local_thumb_url or self._normalize_dlsite_thumb_url(
                        normalized_cover,
                        display_rjcode or canonical,
                        is_unreleased=self._is_future_release_date(release_date),
                    ),
                    "cvs": cvs,
                    "release_date": release_date,
                    "is_bonus_work": is_bonus_work,
                    "owned": owned,
                    "server_owned": owned,
                    "has_asmr_one": bool(work.has_asmr_one),
                    "asmr_available_rjcode": self.normalize_rjcode(work.asmr_available_rjcode),
                    "last_indexed_at": catalog.last_indexed_at.isoformat() if catalog.last_indexed_at else None,
                    "updated_at": work.updated_at.isoformat() if work.updated_at else None,
                })
                if len(results) >= safe_limit:
                    break
            return results
        finally:
            db.close()

    def _build_circle_index_log_detail(
        self,
        summary: Dict[str, Any],
        *,
        force_refresh: bool,
        include_dlsite: bool,
        include_kikoeru: bool,
    ) -> Dict[str, Any]:
        works = list(summary.get("works") or [])
        def source_items(item: Dict[str, Any]) -> List[Dict[str, Any]]:
            return [source for source in (item.get("resource_sources") or []) if isinstance(source, dict)]

        def has_link_sheet(item: Dict[str, Any]) -> bool:
            compare = item.get("source_compare") if isinstance(item.get("source_compare"), dict) else {}
            compare_source = compare.get("link_sheet") if isinstance(compare.get("link_sheet"), dict) else {}
            return bool(compare_source.get("all_rjcodes")) or any(
                source.get("id") == "link_sheet" and source.get("rjcodes")
                for source in source_items(item)
            )

        source_breakdown = [
            {"key": "kikoeru", "label": "库存已收录", "count": sum(1 for item in works if item.get("server_owned"))},
            {"key": "dlsite", "label": "DLsite", "count": sum(1 for item in works if item.get("has_dlsite"))},
            {"key": "asmr_one", "label": "asmr.one", "count": sum(1 for item in works if item.get("has_asmr_one"))},
            {"key": "yaas", "label": "YAAS", "count": sum(1 for item in works if any(source.get("id") == "imoutoheaven" for source in source_items(item)))},
            {"key": "link_sheet", "label": "妙蛙种子", "count": sum(1 for item in works if has_link_sheet(item))},
            {"key": "local_downloaded", "label": "本地已下载", "count": sum(1 for item in works if item.get("local_download_ready"))},
            {"key": "downloadable", "label": "可下载", "count": sum(1 for item in works if not item.get("server_owned") and item.get("has_downloadable_source", item.get("has_asmr_one")))},
            {"key": "dl_only", "label": "暂无来源", "count": sum(1 for item in works if not item.get("server_owned") and item.get("has_dlsite") and not item.get("has_downloadable_source", item.get("has_asmr_one")))},
        ]
        section_meta = {
            "simplified": {"label": "简体优先", "description": "优先命中简体中文版本"},
            "traditional": {"label": "繁体优先", "description": "未命中简体时回落到繁体版本"},
            "original": {"label": "原作优先", "description": "未命中翻译作时回落到原作版本"},
            "other": {"label": "其他语言", "description": "存在其他语言版本，但不属于简繁原作优先链"},
        }
        grouped_rows: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for item in works:
            preferred_variant = item.get("preferred_variant") if isinstance(item.get("preferred_variant"), dict) else {}
            group_key = str(preferred_variant.get("group_key") or "original")
            source_compare = item.get("source_compare") if isinstance(item.get("source_compare"), dict) else {}
            link_sheet_codes = list((source_compare.get("link_sheet") or {}).get("all_rjcodes") or [])
            if not link_sheet_codes:
                link_sheet_codes = next(
                    (list(source.get("rjcodes") or []) for source in source_items(item) if source.get("id") == "link_sheet"),
                    [],
                )
            source_compare = {**source_compare, "link_sheet": {"all_rjcodes": link_sheet_codes}}
            yaas_codes = next((list(source.get("rjcodes") or []) for source in source_items(item)
                               if source.get("id") == "imoutoheaven"), [])
            source_compare["yaas"] = {"all_rjcodes": yaas_codes,
                                      "status": item.get("yaas_probe_status") or "pending"}
            source_compare["link_sheet"]["status"] = "hit" if link_sheet_codes else "missing"
            grouped_rows[group_key].append({
                "canonical_rjcode": item.get("canonical_rjcode"),
                "work_rjcode": source_compare.get("work_rjcode") or item.get("canonical_rjcode"),
                "display_rjcode": item.get("display_rjcode"),
                "asmr_available_rjcode": item.get("asmr_available_rjcode"),
                "title": item.get("title"),
                "is_bonus_work": bool(item.get("is_bonus_work")),
                "has_bonus": bool(item.get("has_bonus")),
                "original_subtitle_present": bool(item.get("subtitle_present")),
                "preferred_variant_label": preferred_variant.get("label") or "优先版本 未标记",
                "status_label": "本地已下载" if item.get("local_download_ready") else ("库存已收录" if item.get("server_owned") else ("可下载" if item.get("has_downloadable_source", item.get("has_asmr_one")) else "暂无来源")),
                "status_key": "local" if item.get("local_download_ready") else ("owned" if item.get("server_owned") else ("downloadable" if item.get("has_downloadable_source", item.get("has_asmr_one")) else "dl_only")),
                "source_compare": source_compare,
            })
        work_sections = []
        for group_key in ["simplified", "traditional", "original", "other"]:
            rows = grouped_rows.get(group_key) or []
            if not rows:
                continue
            rows.sort(key=lambda item: (str(item.get("canonical_rjcode") or ""), str(item.get("title") or "")))
            work_sections.append({
                "key": group_key,
                "label": section_meta[group_key]["label"],
                "description": section_meta[group_key]["description"],
                "count": len(rows),
                "rows": rows,
            })
        return {
            "priority_rule": "简体 > 繁体 > 原作",
            "source_breakdown": source_breakdown,
            "work_sections": work_sections,
            "force_refresh": bool(force_refresh),
            "include_dlsite": bool(include_dlsite),
            "include_kikoeru": bool(include_kikoeru),
            "yaas_probe_counts": {status: sum(1 for item in works
                if (item.get("yaas_probe_status") or "pending") == status)
                for status in ("hit", "pending", "missing", "error")},
        }

    def _build_source_compare(
        self,
        item: Dict[str, Any],
        canonical_info: Dict[str, Any],
        metadata_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        original_rjcode = str(item.get("canonical_rjcode") or "").strip()
        preferred_variant = item.get("preferred_variant") if isinstance(item.get("preferred_variant"), dict) else {}
        preferred_rjcode = str(preferred_variant.get("rjcode") or item.get("display_rjcode") or original_rjcode).strip()
        kikoeru_found_rjcodes = []
        for code in list(item.get("kikoeru_found_rjcodes") or []):
            normalized = self.normalize_rjcode(code)
            if normalized and normalized not in kikoeru_found_rjcodes:
                kikoeru_found_rjcodes.append(normalized)
        kikoeru_subtitle_rjcodes = []
        for code in list(item.get("kikoeru_subtitle_rjcodes") or []):
            normalized = self.normalize_rjcode(code)
            if normalized and normalized not in kikoeru_subtitle_rjcodes:
                kikoeru_subtitle_rjcodes.append(normalized)
        linked_rjcodes = [
            variant["rjcode"]
            for variant in self._sort_linked_variants(canonical_info, preferred_rjcode or original_rjcode)
            if variant.get("rjcode")
        ]
        sorted_variants = self._sort_linked_variants(canonical_info, preferred_rjcode or original_rjcode)
        link_map = dict(canonical_info.get("link_map") or {})

        def resolve_variant_badge(rjcode: str) -> str:
            normalized = self.normalize_rjcode(rjcode)
            if not normalized or normalized == original_rjcode:
                return ""
            meta = link_map.get(normalized) or {}
            group = self._variant_group(meta.get("link_type"), meta.get("lang"))
            short_label = str(group.get("short_label") or "").strip()
            return short_label if short_label not in {"原作", "其他", ""} else ""

        def collect_variant_badges(rjcodes: List[str]) -> List[str]:
            badges: List[str] = []
            for code in rjcodes:
                badge = resolve_variant_badge(code)
                if not badge and metadata_map:
                    badge = self._infer_variant_badge_from_metadata(code, metadata_map)
                if badge and badge not in badges:
                    badges.append(badge)
            return badges

        asmr_available_rjcode = self.normalize_rjcode(item.get("asmr_available_rjcode"))
        kikoeru_primary = ""
        for variant in sorted_variants:
            candidate = self.normalize_rjcode(variant.get("rjcode"))
            if candidate and candidate in kikoeru_found_rjcodes:
                kikoeru_primary = candidate
                break
        if not kikoeru_primary:
            kikoeru_primary = original_rjcode if original_rjcode in kikoeru_found_rjcodes else (kikoeru_found_rjcodes[0] if kikoeru_found_rjcodes else "")
        kikoeru_variant_badges = collect_variant_badges(kikoeru_found_rjcodes)
        ordered_variant_badges: List[str] = []
        for badge in ["简中", "繁中"]:
            if badge in kikoeru_variant_badges and badge not in ordered_variant_badges:
                ordered_variant_badges.append(badge)
        kikoeru_tags: List[str] = []
        has_translation_variant = bool(ordered_variant_badges)
        if not has_translation_variant and kikoeru_subtitle_rjcodes:
            kikoeru_tags.append("字幕")
        matched_server_rjcodes = list(kikoeru_found_rjcodes)
        matched_server_primary = kikoeru_primary or (matched_server_rjcodes[0] if matched_server_rjcodes else "")
        subtitle_present = bool(kikoeru_subtitle_rjcodes)
        return {
            "work_rjcode": original_rjcode,
            "preferred_rjcode": preferred_rjcode,
            "kikoeru": {
                "primary_rjcode": matched_server_primary,
                "matched_rjcode": matched_server_primary,
                "matched_rjcodes": matched_server_rjcodes,
                "all_rjcodes": matched_server_rjcodes,
                "subtitle_rjcodes": kikoeru_subtitle_rjcodes,
                "subtitle_present": subtitle_present,
                "primary_badge": resolve_variant_badge(matched_server_primary),
                "variant_badges": ordered_variant_badges,
                "tags": kikoeru_tags,
                "status": "owned" if matched_server_rjcodes else "missing",
            },
            "dlsite": {
                "all_rjcodes": linked_rjcodes,
                "status": "available" if linked_rjcodes else "missing",
            },
            "asmr_one": {
                "primary_rjcode": asmr_available_rjcode,
                "all_rjcodes": [asmr_available_rjcode] if asmr_available_rjcode else [],
                "primary_badge": resolve_variant_badge(asmr_available_rjcode),
                "status": "available" if asmr_available_rjcode else "missing",
            },
        }

    def get_external_search_variants(
        self,
        circle_id: str,
        canonical_rjcodes: List[str],
    ) -> Dict[str, List[Dict[str, Any]]]:
        """读取当前页作品的关联 RJ 及语言分组，供外部搜索接口使用。"""
        normalized_codes = []
        for value in canonical_rjcodes or []:
            normalized = self.normalize_rjcode(value)
            if normalized and normalized not in normalized_codes:
                normalized_codes.append(normalized)
        if not normalized_codes:
            return {}

        db = SessionLocal()
        try:
            rows = db.query(CircleWork).filter(
                CircleWork.circle_id == str(circle_id or "").strip(),
                CircleWork.canonical_rjcode.in_(normalized_codes),
            ).all()
            if not rows:
                return {}
            links = db.query(WorkCanonicalLink).filter(
                WorkCanonicalLink.evidence_status == "verified",
                WorkCanonicalLink.canonical_rjcode.in_([row.canonical_rjcode for row in rows]),
            ).all()
            link_map_by_canonical: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
            lookup_codes = set()
            for link in links:
                if link.link_type == "bonus":
                    continue
                canonical = self.normalize_rjcode(link.canonical_rjcode)
                linked = self.normalize_rjcode(link.linked_rjcode)
                if not canonical or not linked:
                    continue
                link_map_by_canonical[canonical][linked] = {
                    "link_type": str(link.link_type or ""),
                    "lang": str(link.lang or ""),
                    "evidence_source": link.evidence_source,
                    "evidence_status": link.evidence_status,
                }
                lookup_codes.add(linked)
            for row in rows:
                lookup_codes.add(self.normalize_rjcode(row.canonical_rjcode))
                lookup_codes.add(self.normalize_rjcode(row.display_rjcode))
                lookup_codes.update(self.normalize_rjcode(code) for code in (row.linked_rjcodes or []))
            metadata_rows = db.query(WorkMetadata).filter(WorkMetadata.rjcode.in_(list(lookup_codes))).all()
            metadata_map = {self.normalize_rjcode(row.rjcode): row for row in metadata_rows}
            output: Dict[str, List[Dict[str, Any]]] = {}
            for row in rows:
                canonical = self.normalize_rjcode(row.canonical_rjcode)
                linked_codes = [self.normalize_rjcode(code) for code in (row.linked_rjcodes or []) if self.normalize_rjcode(code)]
                linked_codes.extend(link_map_by_canonical.get(canonical, {}).keys())
                if canonical not in linked_codes:
                    linked_codes.append(canonical)
                info = {
                    "canonical_rjcode": canonical,
                    "linked_rjcodes": list(dict.fromkeys(linked_codes)),
                    "link_map": link_map_by_canonical.get(canonical) or {},
                }
                variants = []
                seen_language_groups = set()
                for variant in self._sort_linked_variants(info, canonical):
                    rjcode = self.normalize_rjcode(variant.get("rjcode"))
                    if not rjcode:
                        continue
                    group = self._variant_group(variant.get("link_type"), variant.get("lang"))
                    group_key = str(group.get("key") or "other")
                    if group_key not in {"original", "simplified", "traditional"}:
                        continue
                    lang = self._normalize_lang_code(variant.get("lang"))
                    language_key = group_key
                    if language_key in seen_language_groups:
                        continue
                    seen_language_groups.add(language_key)
                    metadata = metadata_map.get(rjcode)
                    variants.append({
                        "rjcode": rjcode,
                        "title": str(getattr(metadata, "work_name", "") or row.title or "").strip(),
                        "lang": lang,
                        "group_key": group_key,
                        "group_label": str(group.get("label") or "其他语言"),
                        "group_short_label": str(group.get("short_label") or "其他"),
                    })
                output[canonical] = variants
            return output
        finally:
            db.close()

    def _build_variant_payload_for_rjcode(
        self,
        canonical_info: Dict[str, Any],
        rjcode: Any,
        metadata_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, str]:
        """按实际 RJ 号生成展示版本；用于已拥有态，不参与下载优先级选择。"""

        normalized = self.normalize_rjcode(rjcode)
        canonical = self.normalize_rjcode(canonical_info.get("canonical_rjcode"))
        link_map = dict(canonical_info.get("link_map") or {})
        meta = link_map.get(normalized) or {}
        if normalized and normalized == canonical and not meta:
            meta = {"link_type": "original", "lang": "JPN"}
        group = self._variant_group(meta.get("link_type"), meta.get("lang"))
        if group.get("key") == "other" and metadata_map:
            badge = self._infer_variant_badge_from_metadata(normalized, metadata_map)
            if badge == "简中":
                group = {"key": "simplified", "label": "简体优先", "short_label": "简中"}
            elif badge == "繁中":
                group = {"key": "traditional", "label": "繁体优先", "short_label": "繁中"}
        return {
            "rjcode": normalized,
            "lang": (str(meta.get("lang") or "").strip() if self._is_official_language_link(meta)
                     else self._normalize_lang_code(meta.get("lang"))),
            "link_type": str(meta.get("link_type") or ("original" if normalized == canonical else "")).strip().lower(),
            "group_key": group["key"],
            "group_label": group["label"],
            "group_short_label": group["short_label"],
        }

    def _pick_owned_primary_rjcode(
        self,
        canonical_info: Dict[str, Any],
        *,
        server_match_primary_rjcode: str = "",
        local_owned_rjcodes: Optional[List[str]] = None,
        local_subtitle_present: bool = False,
        subtitle_dir: str = "",
        primary_folder_path: str = "",
    ) -> str:
        canonical = self.normalize_rjcode(canonical_info.get("canonical_rjcode"))
        owned_rjcodes: List[str] = []
        for candidate in list(local_owned_rjcodes or []):
            normalized = self.normalize_rjcode(candidate)
            if normalized and normalized not in owned_rjcodes:
                owned_rjcodes.append(normalized)

        # 已收录态单独按真实落盘目录判定；未收录下载 / 展示仍保持 preferred_variant 的翻译优先。
        if local_subtitle_present and canonical:
            path_text = " ".join([str(subtitle_dir or ""), str(primary_folder_path or "")]).upper()
            if canonical in path_text:
                return canonical

        server_primary = self.normalize_rjcode(server_match_primary_rjcode)
        if server_primary:
            return server_primary
        if owned_rjcodes:
            return owned_rjcodes[0]
        return ""

    def _actual_owned_rjcodes(self, owned_row: Optional[LibraryOwnedWork]) -> List[str]:
        """优先从真实库存路径恢复 RJ，兼容旧快照曾把整条关联链写进 owned_rjcodes。"""
        if owned_row is None:
            return []
        path_rjcodes: List[str] = []
        paths = [
            *list(owned_row.owned_paths or []),
            owned_row.primary_folder_path,
            owned_row.subtitle_dir,
        ]
        for path_value in paths:
            for matched in re.findall(r"RJ\d{4,12}", str(path_value or ""), re.IGNORECASE):
                normalized = self.normalize_rjcode(matched)
                if normalized and normalized not in path_rjcodes:
                    path_rjcodes.append(normalized)
        if path_rjcodes:
            return path_rjcodes

        stored_rjcodes: List[str] = []
        for candidate in list(owned_row.owned_rjcodes or []):
            normalized = self.normalize_rjcode(candidate)
            if normalized and normalized not in stored_rjcodes:
                stored_rjcodes.append(normalized)
        return stored_rjcodes

    def _build_local_download_session_map(self, db, works: List[CircleWork], link_map_by_canonical: Dict[str, Dict[str, Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
        lookup_rjcodes: List[str] = []
        seen_lookup_codes = set()
        canonical_candidates: Dict[str, List[str]] = {}
        for row in works or []:
            canonical = self.normalize_rjcode(row.canonical_rjcode)
            linked_codes = [canonical]
            for code in list(row.linked_rjcodes or []):
                normalized = self.normalize_rjcode(code)
                if normalized and normalized not in linked_codes:
                    linked_codes.append(normalized)
            link_map = link_map_by_canonical.get(row.canonical_rjcode) or {}
            for code in link_map.keys():
                normalized = self.normalize_rjcode(code)
                if normalized and normalized not in linked_codes:
                    linked_codes.append(normalized)
            if bool(getattr(row, "is_bonus_work", False)):
                linked_codes = [canonical]
            else:
                linked_codes = [variant["rjcode"] for variant in self._sort_linked_variants({
                    "canonical_rjcode": canonical, "linked_rjcodes": linked_codes,
                    "link_map": link_map,
                }, canonical)]
            canonical_candidates[canonical] = [code for code in linked_codes if code]
            for code in linked_codes:
                if code and code not in seen_lookup_codes:
                    lookup_rjcodes.append(code)
                    seen_lookup_codes.add(code)

        if not lookup_rjcodes:
            return {}

        download_root = func.nullif(func.btrim(func.coalesce(
            func.nullif(ASMRDownloadSession.local_download_root, ""),
            ASMRDownloadSession.statistics["download_root"].astext,
        )), "")
        rows = (
            db.query(
                ASMRDownloadSession.id, ASMRDownloadSession.rjcode,
                download_root.label("download_root"), ASMRDownloadSession.local_downloaded_count,
                ASMRDownloadSession.updated_at,
            )
            .filter(
                ASMRDownloadSession.rjcode.in_(lookup_rjcodes),
                ASMRDownloadSession.local_download_ready.is_(True),
                download_root.isnot(None),
            )
            .distinct(ASMRDownloadSession.rjcode)
            .order_by(ASMRDownloadSession.rjcode, ASMRDownloadSession.updated_at.desc())
            .all()
        )
        session_by_rj: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            normalized_rj = self.normalize_rjcode(row.rjcode)
            if normalized_rj and normalized_rj not in session_by_rj:
                session_by_rj[normalized_rj] = {
                    "session_id": str(row.id or "").strip(),
                    "download_root": row.download_root,
                    "downloaded_count": int(row.local_downloaded_count or 0),
                    "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                }

        result: Dict[str, Dict[str, Any]] = {}
        for canonical, candidates in canonical_candidates.items():
            for code in candidates:
                matched = session_by_rj.get(code)
                if matched:
                    result[canonical] = matched
                    break
        return result

    def _scan_local_download_root_fallback(self) -> Dict[str, Dict[str, Any]]:
        cache_expires_at = float(self._local_download_fallback_cache.get("expires_at") or 0.0)
        if cache_expires_at > time.time():
            return dict(self._local_download_fallback_cache.get("data") or {})

        config = get_config()
        temp_root = os.path.join(str(config.storage.temp_path or "").strip(), "asmr_enhanced")
        if not temp_root or not os.path.isdir(temp_root):
            return {}
        result: Dict[str, Dict[str, Any]] = {}
        try:
            entries = list(os.scandir(temp_root))
        except Exception:
            return {}
        entries.sort(key=lambda entry: entry.stat().st_mtime if entry.is_dir() else 0, reverse=True)
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except Exception:
                continue
            rjcode = self.normalize_rjcode(entry.name)
            if not rjcode or rjcode in result:
                continue
            file_count = 0
            try:
                for _, _, files in os.walk(entry.path):
                    file_count += len(files)
                    if file_count > 0:
                        break
            except Exception:
                file_count = 0
            if file_count <= 0:
                continue
            result[rjcode] = {
                "session_id": "",
                "download_root": entry.path,
                "downloaded_count": file_count,
                "updated_at": datetime.fromtimestamp(entry.stat().st_mtime).isoformat() if entry.stat() else None,
            }
        self._local_download_fallback_cache = {
            "expires_at": time.time() + 30,
            "data": dict(result),
        }
        return result

    def _snapshot_job(self, job_id: str) -> Dict[str, Any]:
        job = self._index_jobs.get(job_id)
        if not job:
            raise ValueError("索引任务不存在")
        elapsed_seconds = 0.0
        if job.get("started_at"):
            end_time = job.get("finished_at") or datetime.now()
            elapsed_seconds = max(0.0, (end_time - job["started_at"]).total_seconds())
        return {
            "job_id": job_id,
            "status": job.get("status") or "pending",
            "progress": int(job.get("progress") or 0),
            "current_step": str(job.get("current_step") or "").strip() or "等待中",
            "circle_query": job.get("circle_query") or "",
            "circle_id": job.get("circle_id") or "",
            "started_at": job["started_at"].isoformat() if job.get("started_at") else None,
            "finished_at": job["finished_at"].isoformat() if job.get("finished_at") else None,
            "elapsed_seconds": round(elapsed_seconds, 1),
            "error_message": job.get("error_message"),
            "meta": dict(job.get("meta") or {}),
            "result": dict(job.get("result") or {}),
        }

    def _update_job(
        self,
        job_id: str,
        *,
        progress: Optional[int] = None,
        current_step: Optional[str] = None,
        status: Optional[str] = None,
        circle_id: Optional[str] = None,
        error_message: Optional[str] = None,
        meta_patch: Optional[Dict[str, Any]] = None,
        result: Optional[Dict[str, Any]] = None,
    ) -> None:
        job = self._index_jobs.get(job_id)
        if not job:
            return
        if progress is not None:
            job["progress"] = min(100, max(0, int(progress)))
        if current_step is not None:
            job["current_step"] = current_step
        if status is not None:
            job["status"] = status
            if status in {"completed", "failed"}:
                job["finished_at"] = datetime.now()
        if circle_id is not None:
            job["circle_id"] = circle_id
        if error_message is not None:
            job["error_message"] = error_message
        if meta_patch:
            meta = job.setdefault("meta", {})
            meta.update({key: value for key, value in meta_patch.items() if value is not None})
        if result is not None:
            job["result"] = dict(result)

    async def start_index_job(
        self,
        circle_query: str,
        *,
        force_refresh: bool = False,
        include_dlsite: bool = True,
        include_kikoeru: bool = True,
    ) -> Dict[str, Any]:
        circle_query = str(circle_query or "").strip()
        if not circle_query:
            raise ValueError("社团名不能为空")

        job_id = str(uuid.uuid4())
        self._index_jobs[job_id] = {
            "job_id": job_id,
            "status": "pending",
            "progress": 0,
            "current_step": "等待开始",
            "circle_query": circle_query,
            "circle_id": "",
            "started_at": datetime.now(),
            "finished_at": None,
            "error_message": None,
            "meta": {
                "force_refresh": bool(force_refresh),
                "include_dlsite": bool(include_dlsite),
                "include_kikoeru": bool(include_kikoeru),
            },
            "result": {},
        }

        async def runner():
            try:
                self._update_job(job_id, status="processing", progress=1, current_step="准备建立社团索引")

                def report(progress: int, step: str, **meta: Any):
                    self._update_job(job_id, progress=progress, current_step=step, meta_patch=meta)

                result = await self.index_circle_catalog(
                    circle_query,
                    force_refresh=force_refresh,
                    include_dlsite=include_dlsite,
                    include_kikoeru=include_kikoeru,
                    progress_callback=report,
                )
                self._update_job(
                    job_id,
                    status="completed",
                    progress=100,
                    current_step="社团索引完成",
                    circle_id=str(result.get("circle_id") or ""),
                    result=result,
                )
            except Exception as exc:
                logger.error("[社团补全] 索引作业失败 job_id=%s", job_id, exc_info=True)
                self._update_job(job_id, status="failed", current_step="社团索引失败", error_message=str(exc))

        asyncio.create_task(runner())
        return self._snapshot_job(job_id)

    def get_index_job(self, job_id: str) -> Dict[str, Any]:
        return self._snapshot_job(str(job_id or "").strip())

    def _guess_kikoeru_rjcode(self, work: Dict[str, Any]) -> str:
        try:
            work_id = int(work.get("id") or 0)
        except Exception:
            work_id = 0
        if 0 < work_id < 1_000_000:
            return f"RJ{work_id:06d}"
        if work_id > 0:
            return f"RJ{work_id:08d}"

        candidates = [
            work.get("sourceWorkno"),
            work.get("source_workno"),
            work.get("workno"),
            work.get("rjcode"),
            work.get("title"),
        ]
        for candidate in candidates:
            normalized = self.normalize_rjcode(candidate)
            if normalized and normalized.startswith(("RJ", "BJ", "VJ")):
                return normalized
        return ""

    def resolve_circle_identity(self, maker_id: Any = "", maker_name: Any = "", circle_name: Any = "") -> Dict[str, str]:
        resolved_name = str(maker_name or circle_name or "").strip()
        normalized_name = self.normalize_circle_name(resolved_name)
        resolved_maker_id = str(maker_id or "").strip()
        circle_id = resolved_maker_id or f"name:{normalized_name}" if normalized_name else ""

        return {
            "circle_id": circle_id,
            "circle_name": resolved_name,
            "circle_name_normalized": normalized_name,
            "maker_id": resolved_maker_id,
        }

    def _normalize_kikoeru_circle_id(self, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        return text if text.isdigit() else ""

    def _get_cached_kikoeru_circle_id(self, cache_key: Any) -> str:
        key = str(cache_key or "").strip()
        if not key:
            return ""
        payload = self._kikoeru_circle_id_cache.get(key)
        if not payload:
            return ""
        circle_id, expires_at = payload
        if float(expires_at or 0) <= time.time():
            self._kikoeru_circle_id_cache.pop(key, None)
            return ""
        return self._normalize_kikoeru_circle_id(circle_id)

    def _set_cached_kikoeru_circle_id(self, circle_id: Any, *cache_keys: Any, ttl_seconds: int = 21600) -> str:
        normalized_circle_id = self._normalize_kikoeru_circle_id(circle_id)
        if not normalized_circle_id:
            return ""
        expires_at = time.time() + max(int(ttl_seconds or 0), 300)
        for cache_key in cache_keys:
            key = str(cache_key or "").strip()
            if not key:
                continue
            self._kikoeru_circle_id_cache[key] = (normalized_circle_id, expires_at)
        return normalized_circle_id

    def _find_catalog_by_normalized_name(self, db, normalized_name: str) -> Optional[CircleCatalog]:
        normalized_name = str(normalized_name or "").strip()
        if not normalized_name:
            return None

        return (
            db.query(CircleCatalog)
            .filter(CircleCatalog.circle_name_normalized == normalized_name)
            .order_by(CircleCatalog.last_indexed_at.desc(), CircleCatalog.updated_at.desc(), CircleCatalog.created_at.desc())
            .first()
        )

    def _load_persisted_kikoeru_circle_id(self, db, normalized_name: str, maker_id: str = "") -> str:
        normalized_name = str(normalized_name or "").strip()
        normalized_maker_id = str(maker_id or "").strip().upper()

        if normalized_name:
            row = (
                db.query(CircleExternalIdentity)
                .filter(CircleExternalIdentity.circle_name_normalized == normalized_name)
                .order_by(CircleExternalIdentity.updated_at.desc(), CircleExternalIdentity.id.desc())
                .first()
            )
            if row:
                circle_id = self._normalize_kikoeru_circle_id(row.kikoeru_circle_id)
                if circle_id:
                    return circle_id

        if normalized_maker_id:
            row = (
                db.query(CircleExternalIdentity)
                .filter(CircleExternalIdentity.maker_id == normalized_maker_id)
                .order_by(CircleExternalIdentity.updated_at.desc(), CircleExternalIdentity.id.desc())
                .first()
            )
            if row:
                circle_id = self._normalize_kikoeru_circle_id(row.kikoeru_circle_id)
                if circle_id:
                    return circle_id

        return ""

    def _save_persisted_kikoeru_circle_id(self, normalized_name: str, circle_id: Any, maker_id: str = "") -> str:
        normalized_name = str(normalized_name or "").strip()
        normalized_circle_id = self._normalize_kikoeru_circle_id(circle_id)
        normalized_maker_id = str(maker_id or "").strip().upper()
        if not normalized_circle_id:
            return ""

        db = SessionLocal()
        try:
            row = None
            if normalized_name:
                row = db.query(CircleExternalIdentity).filter(CircleExternalIdentity.circle_name_normalized == normalized_name).first()
            if row is None and normalized_maker_id:
                row = db.query(CircleExternalIdentity).filter(CircleExternalIdentity.maker_id == normalized_maker_id).first()
            if row is None:
                row = CircleExternalIdentity()
                db.add(row)

            if normalized_name:
                row.circle_name_normalized = normalized_name
            if normalized_maker_id:
                row.maker_id = normalized_maker_id
            row.kikoeru_circle_id = normalized_circle_id
            row.updated_at = datetime.now()
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("[社团补全] 持久化 Kikoeru 社团ID失败 normalized_name=%s maker_id=%s", normalized_name, normalized_maker_id, exc_info=True)
        finally:
            db.close()

        return normalized_circle_id

    @contextlib.asynccontextmanager
    async def _canonical_buffered_writes(self, perf=None):
        """wave1 等批量 ``resolve_canonical_rj`` 场景里把"逐 RJ commit"合并为一次 bulk commit。

        ⚠ 性能优化（wave1 16-19 分 → 预期 < 5 分）：
        默认路径每个 RJ 都开一个 ``SessionLocal()`` 跑 ``DELETE + INSERT + COMMIT``，
        在 ``wave1_sem=20`` 协程下触发数据库写入串行化、同步代码独占 event loop，
        实际并发退化为接近串行。with 块期间所有 ``resolve_canonical_rj`` 内的 DB write
        全部 append 到 ``self._canonical_write_buffer``，with 退出时一次性 ``_flush_canonical_write_buffer``。
        Block 1（SELECT cached_rows，refresh=True 时反正不用）和 Block 2（SELECT overlap_codes，
        全量 INSERT 时也能自动覆盖）在 buffered 模式下都跳过，进一步消除 event loop 阻塞。

        with 块内 raise 时主动放弃 buffer（不 flush），下次索引会重新跑出来。
        """
        if self._canonical_write_buffer is not None:
            # 不支持嵌套（理论上不会发生），直接 yield 让外层管理
            yield
            return
        self._canonical_write_buffer = []
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            buffer = self._canonical_write_buffer or []
            self._canonical_write_buffer = None
            if succeeded and buffer:
                with perf.timed("stage_canonical_commit") if perf else contextlib.nullcontext():
                    result = await asyncio.to_thread(self._flush_canonical_write_buffer, buffer)
                if perf and isinstance(result, dict):
                    perf.inc("canonical_groups_committed", int(result.get("groups_committed") or 0))
                    perf.inc("canonical_rows_committed", int(result.get("rows_committed") or 0))
                    perf.inc("canonical_groups_rejected", int(result.get("groups_rejected") or 0))
                    perf.inc("canonical_rows_rejected", int(result.get("rows_rejected") or 0))
                    perf.add_diagnostics(result.get("rejected") or [])

    def _flush_canonical_write_buffer(
        self, buffer: List[Tuple[str, List[Dict[str, Any]]]]
    ) -> None:
        """把 ``_canonical_buffered_writes`` 收集的 ``(canonical, link_rows)`` 一次批量落库。

        语义跟 ``resolve_canonical_rj`` 内联的 Block 3 完全一致：先 DELETE 所有相关
        canonical / linked RJ 的旧行，再 INSERT 新的。整批进同一个 SessionLocal，
        一次 commit。数据库写入只串行 1 次而不是 587 次。
        """
        if not buffer:
            return
        def _sample(value: Any) -> str:
            text = repr(value)
            return text if len(text) <= 120 else text[:117] + "..."

        def _valid_rj(value: Any) -> bool:
            normalized = self.normalize_rjcode(value)
            return bool(re.fullmatch(r"[RVB]J(?:\d{6}|\d{8})", normalized))

        def _validate_group(canonical: Any, link_rows: Any) -> tuple[str, List[Dict[str, Any]], Optional[str]]:
            normalized_canonical = self.normalize_rjcode(canonical)
            if not _valid_rj(normalized_canonical):
                return "", [], f"canonical_rjcode 无效: {_sample(canonical)}"
            if not isinstance(link_rows, list) or not link_rows:
                return "", [], "关联组为空"
            validated: List[Dict[str, Any]] = []
            for index, raw in enumerate(link_rows):
                if not isinstance(raw, dict):
                    return "", [], f"第 {index} 行不是对象: {_sample(raw)}"
                linked = self.normalize_rjcode(raw.get("linked_rjcode"))
                if not _valid_rj(linked):
                    return "", [], f"linked_rjcode 无效: {_sample(raw.get('linked_rjcode'))}"
                fields = {
                    "link_type": (raw.get("link_type") or "linked", 20),
                    "lang": (raw.get("lang") or "", 20),
                    "evidence_source": (raw.get("evidence_source") or "unknown", 80),
                    "evidence_status": (raw.get("evidence_status") or "unverified", 30),
                }
                normalized_row = {
                    "linked_rjcode": linked,
                    "link_type": str(fields["link_type"][0]).strip(),
                    "lang": str(fields["lang"][0]).strip(),
                    "evidence_source": str(fields["evidence_source"][0]).strip(),
                    "evidence_status": str(fields["evidence_status"][0]).strip().lower(),
                }
                for field_name, (value, limit) in fields.items():
                    if len(str(value).strip()) > limit:
                        return "", [], (
                            f"{field_name} 超过 varchar({limit}): "
                            f"{_sample(value)}"
                        )
                validated.append(normalized_row)
            return normalized_canonical, validated, None

        # 去重：同一个 canonical_rjcode 可能被多个 RJ 解析出来，留最后一份覆盖
        latest_by_canonical: Dict[str, List[Dict[str, Any]]] = {}
        rejected_groups: List[Dict[str, Any]] = []
        rejected_rows = 0
        for canonical, link_rows in buffer:
            normalized_canonical, validated_rows, reason = _validate_group(canonical, link_rows)
            if reason:
                rejected_rows += len(link_rows) if isinstance(link_rows, list) else 1
                rejected_groups.append({
                    "canonical_rjcode": _sample(canonical),
                    "reason": reason,
                })
                continue
            latest_by_canonical[normalized_canonical] = validated_rows
        if not latest_by_canonical:
            # 所有组都坏时也不抛出“成功”，而是返回可观测的部分完成结果。
            # 这样已有可信关系不会被删除，任务详情能列出每个坏组的字段和值样本；
            # 数据库连接/事务错误仍在下方原样抛出，不能伪报成功。
            return {
                "groups_committed": 0,
                "rows_committed": 0,
                "groups_rejected": len(rejected_groups),
                "rows_rejected": rejected_rows,
                "rejected": rejected_groups[:20],
            }
        for rejected in rejected_groups:
            logger.error(
                "[社团补全·canonical_commit] 跳过坏作品组 canonical=%s reason=%s",
                rejected["canonical_rjcode"],
                rejected["reason"],
            )
        all_canonical_codes: Set[str] = set(latest_by_canonical.keys())
        all_linked_codes: Set[str] = set()
        for link_rows in latest_by_canonical.values():
            for row in link_rows:
                code = row.get("linked_rjcode")
                if code:
                    all_linked_codes.add(code)

        db = SessionLocal()
        try:
            # 一次性删除所有相关旧行：DELETE WHERE canonical IN (...) OR linked IN (...)
            db.query(WorkCanonicalLink).filter(
                WorkCanonicalLink.link_type != "bonus",
                (WorkCanonicalLink.canonical_rjcode.in_(all_canonical_codes))
                | (WorkCanonicalLink.linked_rjcode.in_(all_linked_codes))
            ).delete(synchronize_session=False)
            # 一次性 INSERT 新的
            now = datetime.now()
            for canonical, link_rows in latest_by_canonical.items():
                for row in link_rows:
                    linked = row.get("linked_rjcode")
                    if not linked:
                        continue
                    db.add(WorkCanonicalLink(
                        id=str(uuid.uuid4()),
                        canonical_rjcode=canonical,
                        linked_rjcode=linked,
                        link_type=row["link_type"],
                        lang=row["lang"],
                        evidence_source=row["evidence_source"],
                        evidence_status=row["evidence_status"],
                        cached_at=now,
                    ))
            from .circle_completion_changes import enqueue_canonical_link_changes
            enqueue_canonical_link_changes(
                db,
                all_canonical_codes | all_linked_codes,
            )
            db.commit()
            return {
                "groups_committed": len(latest_by_canonical),
                "rows_committed": sum(len(rows) for rows in latest_by_canonical.values()),
                "groups_rejected": len(rejected_groups),
                "rows_rejected": rejected_rows,
                "rejected": rejected_groups[:20],
            }
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _prewarm_canonical_cache_from_db(self, rjcodes: List[str]) -> int:
        """wave1 前一次性把 ``WorkCanonicalLink`` 里的关联链批量灌进 ``_canonical_cache``。

        ⚠ 性能优化（wave1 19.59 分钟 → 预期秒级）：
        旧实现里每个 RJ 都同步开 ``SessionLocal()`` 查 ``WorkCanonicalLink`` 然后调
        ``dlsite_service.get_linked_works``，587 RJ × ``wave1_sem=20`` 在 SQLAlchemy
        同步 IO 下退化为接近串行（实测 1175s ≈ 串行 2s × 587）。
        改为：一次 ``WHERE linked_rjcode IN (...) OR canonical_rjcode IN (...)``
        拉所有相关行（实测命中率 ~100%），按链路构造 payload 灌进 ``_canonical_cache``。
        wave1 内 ``resolve_canonical_rj`` 见 memory cache 命中直接 return，跳过 DB+HTTP。

        返回预热到 cache 的 RJ 数量（去重后）。
        """
        if not rjcodes:
            return 0
        normalized = list({self.normalize_rjcode(rj) for rj in rjcodes if self.normalize_rjcode(rj)})
        if not normalized:
            return 0

        def _rj_sort_key(value: Any) -> tuple[int, str]:
            v = self.normalize_rjcode(value)
            match = re.search(r"RJ(\d+)", v)
            return (int(match.group(1)) if match else 10**12, v)

        def _select_canonical(rows: List[Any], fallback_rj: str) -> str:
            candidates = []
            for row in rows:
                candidates.append({
                    "rjcode": self.normalize_rjcode(row.linked_rjcode),
                    "link_type": str(row.link_type or "").strip().lower(),
                    "lang": self._normalize_lang_code(str(row.lang or "")),
                })
            candidates = [c for c in candidates if c["rjcode"]]
            original = [c["rjcode"] for c in candidates if c["link_type"] == "original"]
            if original:
                return sorted(original, key=_rj_sort_key)[0]
            jpn = [c["rjcode"] for c in candidates if c["lang"] in {"JPN", "JA", "JP"}]
            if jpn:
                return sorted(jpn, key=_rj_sort_key)[0]
            return self.normalize_rjcode(fallback_rj)

        db = SessionLocal()
        try:
            all_rows = (
                db.query(WorkCanonicalLink)
                .filter(
                    WorkCanonicalLink.evidence_status == "verified",
                    WorkCanonicalLink.link_type != "bonus",
                    (WorkCanonicalLink.linked_rjcode.in_(normalized))
                    | (WorkCanonicalLink.canonical_rjcode.in_(normalized))
                )
                .all()
            )
        except Exception:
            logger.warning("[社团补全·snapshot] wave1 批量预热 WorkCanonicalLink 失败", exc_info=True)
            return 0
        finally:
            db.close()

        if not all_rows:
            return 0

        # 按 canonical_rjcode 分组，每条 canonical 对应链上所有 link rows
        rows_by_canonical: Dict[str, List[Any]] = {}
        for row in all_rows:
            canonical = self.normalize_rjcode(getattr(row, "canonical_rjcode", "") or "")
            if not canonical:
                continue
            rows_by_canonical.setdefault(canonical, []).append(row)

        warmed = 0
        for canonical, rows in rows_by_canonical.items():
            # 实际 canonical 可能因 link_type='original' 不在 canonical_rjcode 字段里
            # （DLsite 关联链解析存在 BUG 时段），用 _select_canonical 重新计算保持与
            # ``resolve_canonical_rj`` 完全一致的语义。
            actual_canonical = _select_canonical(rows, canonical)
            linked = sorted({
                self.normalize_rjcode(row.linked_rjcode) for row in rows
                if self.normalize_rjcode(row.linked_rjcode)
            }, key=_rj_sort_key)
            payload = {
                "canonical_rjcode": actual_canonical,
                "linked_rjcodes": linked,
                "link_map": {
                    self.normalize_rjcode(row.linked_rjcode): {
                        "link_type": row.link_type,
                        "lang": row.lang,
                        "evidence_source": row.evidence_source or "",
                        "evidence_status": row.evidence_status or "unverified",
                        "display_order": getattr(row, "display_order", None),
                    }
                    for row in rows
                    if self.normalize_rjcode(row.linked_rjcode)
                },
                "evidence_status": "verified",
            }
            # 链路上每个 RJ 共享同一份 payload（与 resolve_canonical_rj 写 cache 时一致）
            for linked_rj in linked or [actual_canonical]:
                if linked_rj and linked_rj not in self._canonical_cache:
                    self._canonical_cache[linked_rj] = payload
                    warmed += 1
        return warmed

    async def resolve_canonical_rj(self, rjcode: str, refresh: bool = False) -> Dict[str, Any]:
        normalized_rj = self.normalize_rjcode(rjcode)
        if not normalized_rj:
            return {
                "canonical_rjcode": "",
                "linked_rjcodes": [],
                "link_map": {},
            }
        if not refresh:
            cached_payload = self._canonical_cache.get(normalized_rj)
            if cached_payload is not None:
                return cached_payload

        def _rj_sort_key(value: Any) -> tuple[int, str]:
            normalized = self.normalize_rjcode(value)
            match = re.search(r"RJ(\d+)", normalized)
            return (int(match.group(1)) if match else 10**12, normalized)

        def _strict_link_rjcode(value: Any) -> str:
            normalized = self.normalize_rjcode(value)
            return normalized if re.fullmatch(r"[RVB]J(?:\d{6}|\d{8})", normalized) else ""

        def _select_canonical_from_link_rows(rows: List[Any], fallback_rj: str) -> str:
            """从一组关联链里选稳定 canonical。

            DLsite 关联链偶尔会把日文原作标成 ``translation/JPN``，只认
            ``link_type == original`` 会让同一作品的原作 / 简中 / 繁中拆成多条。
            选择顺序固定为：original > JPN > 最小 RJ，保证缺 original 标记时仍能
            全链路折到同一个 canonical。
            """
            normalized_fallback = _strict_link_rjcode(fallback_rj) or normalized_rj
            candidates = []
            for row in rows:
                if isinstance(row, dict):
                    linked_rjcode = row.get("linked_rjcode")
                    link_type = row.get("link_type")
                    lang = row.get("lang")
                else:
                    linked_rjcode = getattr(row, "linked_rjcode", "")
                    link_type = getattr(row, "link_type", "")
                    lang = getattr(row, "lang", "")
                candidates.append({
                    "rjcode": _strict_link_rjcode(linked_rjcode),
                    "link_type": str(link_type or "").strip().lower(),
                    "lang": self._normalize_lang_code(lang),
                })
            candidates = [item for item in candidates if item["rjcode"]]
            original = [
                item["rjcode"] for item in candidates
                if item["link_type"] == "original"
                or (item["link_type"] == "official_edition" and item["lang"] == "JPN")
            ]
            if original:
                original_jpn = [
                    item["rjcode"] for item in candidates
                    if item["link_type"] == "original" and item["lang"] in {"JPN", "JA", "JP"}
                ]
                if original_jpn:
                    return sorted(original_jpn, key=_rj_sort_key)[0]
                return sorted(original, key=_rj_sort_key)[0]
            jpn = [item["rjcode"] for item in candidates if item["lang"] in {"JPN", "JA", "JP"}]
            if jpn:
                return sorted(jpn, key=_rj_sort_key)[0]
            all_codes = [item["rjcode"] for item in candidates]
            if all_codes:
                return sorted(all_codes, key=_rj_sort_key)[0]
            return normalized_fallback

        def build_canonical_payload(rows: List[Any], fallback_rj: str) -> Dict[str, Any]:
            canonical = _select_canonical_from_link_rows(rows, fallback_rj)
            # 旧缓存可能只有翻译边，没有 canonical 自身那一行。
            anchors = {_strict_link_rjcode(row.canonical_rjcode) for row in rows}
            if len(anchors) == 1 and "" not in anchors and not any(
                row.link_type == "original" or self._normalize_lang_code(row.lang) == "JPN"
                for row in rows
            ):
                canonical = next(iter(anchors))
            linked = sorted({self.normalize_rjcode(row.linked_rjcode) for row in rows if self.normalize_rjcode(row.linked_rjcode)}, key=_rj_sort_key)
            return {
                "canonical_rjcode": canonical,
                "linked_rjcodes": linked,
                "link_map": {
                    self.normalize_rjcode(row.linked_rjcode): {
                        "link_type": row.link_type,
                        "lang": row.lang,
                        "evidence_source": row.evidence_source or "",
                        "evidence_status": row.evidence_status or "unverified",
                    }
                    for row in rows
                    if self.normalize_rjcode(row.linked_rjcode)
                },
                "evidence_status": "verified",
            }

        # ⚠ 性能优化：buffered 模式下（wave1 批量场景）跳过 Block 1 的 DB SELECT。
        # 进入 buffered 模式的调用方典型语义是"强刷场景，cached_rows 反正不用"或
        # "wave1 预热已经填好 memory cache"，多查一次 DB 只是同步阻塞 event loop。
        # 非 buffered 路径保持原行为：先看 DB cache，命中且非强刷时短路 return。
        def read_cached_payload():
            db = SessionLocal()
            try:
                cached_rows = (
                    db.query(WorkCanonicalLink)
                    .filter(
                        WorkCanonicalLink.evidence_status == "verified",
                        WorkCanonicalLink.link_type != "bonus",
                        (WorkCanonicalLink.linked_rjcode == normalized_rj)
                        | (WorkCanonicalLink.canonical_rjcode == normalized_rj)
                    )
                    .all()
                )
                if cached_rows and not refresh:
                    # 从翻译版 RJ 反查时，上面的条件通常只命中
                    # ``canonical=原作, linked=当前翻译版`` 这一行。若直接用这
                    # 一行构造 payload，会因为看不到原作自身的 JPN 行而把翻译版
                    # 自己误判成 canonical。先按已命中的 canonical 扩回完整关联链。
                    cached_canonicals = {
                        self.normalize_rjcode(row.canonical_rjcode)
                        for row in cached_rows
                        if self.normalize_rjcode(row.canonical_rjcode)
                    }
                    if cached_canonicals and any(
                        self.normalize_rjcode(row.canonical_rjcode) != normalized_rj
                        for row in cached_rows
                    ):
                        cached_rows = (
                            db.query(WorkCanonicalLink)
                            .filter(
                                WorkCanonicalLink.evidence_status == "verified",
                                WorkCanonicalLink.link_type != "bonus",
                                WorkCanonicalLink.canonical_rjcode.in_(cached_canonicals),
                            )
                            .all()
                        )
                    return build_canonical_payload(cached_rows, normalized_rj)
                return None
            finally:
                db.close()

        if self._canonical_write_buffer is None and not refresh:
            payload = await asyncio.to_thread(read_cached_payload)
            if payload is not None:
                for linked_rjcode in payload.get("linked_rjcodes") or [normalized_rj]:
                    normalized_linked = self.normalize_rjcode(linked_rjcode)
                    if normalized_linked:
                        self._canonical_cache[normalized_linked] = payload
                self._canonical_cache[normalized_rj] = payload
                return payload

        linked_map: Dict[str, Any] = {}
        try:
            # ★ 把 refresh 透传给 dlsite_service：``force_refresh=True`` 路径必须能
            # 绕开 dlsite_service 自己的 24h ``self.cache[linked_works:...]``，否则
            # 旧版本里因为 ``_get_direct_linked_works`` is_parent/is_child 分支的覆盖
            # BUG 写进去的关联链会持续误导 canonical 解析（24h 内同一 RJ 永远拿到
            # 错误的 link_map），用户感受不到代码修复。
            linked_map = await self.dlsite_service.get_linked_works(normalized_rj, refresh=refresh)
        except Exception as exc:
            logger.warning("[社团补全] 获取关联链失败 %s: %s", normalized_rj, exc)

        canonical_rjcode = normalized_rj
        link_rows: List[Dict[str, str]] = []
        if linked_map:
            for linked_rj, linked_work in linked_map.items():
                linked_rj_norm = _strict_link_rjcode(linked_rj)
                if not linked_rj_norm:
                    logger.warning(
                        "[社团补全] 跳过关联链中的无效 RJ: source=%s value=%r",
                        normalized_rj, linked_rj,
                    )
                    continue
                work_type = str(getattr(linked_work, "work_type", "") or "linked").strip() or "linked"
                lang = str(getattr(linked_work, "lang", "") or "").strip()
                evidence_source = str(
                    getattr(linked_work, "evidence_source", "") or "unknown"
                ).strip()
                evidence_status = str(
                    getattr(linked_work, "evidence_status", "") or "unverified"
                ).strip().lower()
                if evidence_status != "verified" or work_type.lower() == "bonus":
                    continue
                if work_type in {"original", "official_edition"} and self._normalize_lang_code(lang) == "JPN":
                    canonical_rjcode = linked_rj_norm
                link_rows.append({
                    "linked_rjcode": linked_rj_norm,
                    "link_type": work_type,
                    "lang": lang,
                    "display_order": int(getattr(linked_work, "display_order", 10**9)),
                    "evidence_source": evidence_source,
                    "evidence_status": evidence_status,
                })
            canonical_rjcode = _select_canonical_from_link_rows(link_rows, canonical_rjcode)
        degraded_refresh = bool(refresh and len(link_rows) <= 1 and canonical_rjcode == normalized_rj)
        if degraded_refresh and cached_rows:
            cached_payload = build_canonical_payload(cached_rows, normalized_rj)
            cached_canonical = self.normalize_rjcode(cached_payload.get("canonical_rjcode"))
            if cached_canonical and cached_canonical != normalized_rj:
                try:
                    # 走的是 force_refresh=True 兜底路径，DLsite 端 cache 也要一起强刷，
                    # 避免拿到旧 BUG 时段写入的 ``linked_works:`` 缓存。
                    recovered_linked_map = await self.dlsite_service.get_linked_works(cached_canonical, refresh=refresh)
                except Exception as exc:
                    logger.warning("[社团补全] 使用缓存 canonical 纠正关联链失败 %s -> %s: %s", normalized_rj, cached_canonical, exc)
                    recovered_linked_map = {}
                if recovered_linked_map:
                    recovered_rows: List[Dict[str, str]] = []
                    recovered_canonical = cached_canonical
                    for linked_rj, linked_work in recovered_linked_map.items():
                        linked_rj_norm = _strict_link_rjcode(linked_rj)
                        if not linked_rj_norm:
                            logger.warning(
                                "[社团补全] 跳过恢复关联链中的无效 RJ: source=%s value=%r",
                                normalized_rj, linked_rj,
                            )
                            continue
                        work_type = str(getattr(linked_work, "work_type", "") or "linked").strip() or "linked"
                        lang = str(getattr(linked_work, "lang", "") or "").strip()
                        evidence_source = str(
                            getattr(linked_work, "evidence_source", "") or "unknown"
                        ).strip()
                        evidence_status = str(
                            getattr(linked_work, "evidence_status", "") or "unverified"
                        ).strip().lower()
                        if evidence_status != "verified" or work_type.lower() == "bonus":
                            continue
                        if work_type in {"original", "official_edition"} and self._normalize_lang_code(lang) == "JPN":
                            recovered_canonical = linked_rj_norm
                        recovered_rows.append({
                            "linked_rjcode": linked_rj_norm,
                            "link_type": work_type,
                            "lang": lang,
                            "display_order": int(getattr(linked_work, "display_order", 10**9) or 10**9),
                            "evidence_source": evidence_source,
                            "evidence_status": evidence_status,
                        })
                    if recovered_rows:
                        link_rows = recovered_rows
                        canonical_rjcode = recovered_canonical
        if not link_rows:
            payload = {
                "canonical_rjcode": normalized_rj,
                "linked_rjcodes": [normalized_rj],
                "link_map": {
                    normalized_rj: {
                        "link_type": "self",
                        "lang": "",
                        "evidence_source": "unknown",
                        "evidence_status": "unverified",
                    }
                },
                "evidence_status": "unverified",
                "evidence_reason": "DLsite 关联链缺少已验证证据",
            }
            self._canonical_cache[normalized_rj] = payload
            return payload

        # ⚠ 性能优化：buffered 模式下跳过 Block 2 的 overlap SELECT。
        # 该 SELECT 的目的是"如果别的链路也包含这些 RJ，合并 link_rows 以避免误删"，
        # 但 buffered 模式下 ``_flush_canonical_write_buffer`` 一次性 DELETE 所有
        # 相关 canonical / linked，再统一 INSERT，逻辑上等价。同时 wave1 批量场景里
        # 多个 RJ 解析同一 chain 时本来就会算出一致的 link_rows，overlap 合并的收益微乎其微。
        def merge_overlapping_links(canonical_rjcode, link_rows):
            db = SessionLocal()
            try:
                overlap_codes = [row["linked_rjcode"] for row in link_rows if row.get("linked_rjcode")]
                if overlap_codes:
                    existing_overlap_rows = (
                        db.query(WorkCanonicalLink)
                        .filter(
                            WorkCanonicalLink.evidence_status == "verified",
                            WorkCanonicalLink.link_type != "bonus",
                            (WorkCanonicalLink.linked_rjcode.in_(overlap_codes))
                            | (WorkCanonicalLink.canonical_rjcode.in_(overlap_codes))
                        )
                        .all()
                    )
                    if existing_overlap_rows:
                        merged_by_rj: Dict[str, Dict[str, str]] = {
                            row["linked_rjcode"]: dict(row)
                            for row in link_rows
                            if row.get("linked_rjcode")
                        }
                        for existing in existing_overlap_rows:
                            linked = self.normalize_rjcode(existing.linked_rjcode)
                            if not linked:
                                continue
                            current = merged_by_rj.get(linked)
                            if current is None or current.get("link_type") in {"self", "unknown"}:
                                merged_by_rj[linked] = {
                                    "linked_rjcode": linked,
                                    "link_type": str(existing.link_type or ""),
                                    "lang": str(existing.lang or ""),
                                    "display_order": 10**9,
                                    "evidence_source": str(existing.evidence_source or ""),
                                    "evidence_status": str(existing.evidence_status or ""),
                                }
                        link_rows = list(merged_by_rj.values())
                        canonical_rjcode = _select_canonical_from_link_rows(link_rows, canonical_rjcode)
            finally:
                db.close()
            return canonical_rjcode, link_rows

        # ⚠ 性能优化：buffered 模式下把 Block 3 的 DELETE + INSERT + COMMIT
        # append 到 ``_canonical_write_buffer``，由 ``_flush_canonical_write_buffer``
        # 在 wave1 结束后一次批量落库。数据库写入只串行 1 次而不是 587 次，
        # 同时同步代码不再独占 event loop，wave1_sem=20 才能真正发挥 20 并发。
        if self._canonical_write_buffer is not None:
            self._canonical_write_buffer.append((canonical_rjcode, list(link_rows)))
        else:
            def persist_links():
                with self._canonical_write_lock:
                    merged_canonical, merged_rows = merge_overlapping_links(canonical_rjcode, link_rows)
                    write_links(merged_canonical, merged_rows)
                    return merged_canonical, merged_rows

            def write_links(canonical_rjcode, link_rows):
                db = SessionLocal()
                try:
                    db.query(WorkCanonicalLink).filter(
                        WorkCanonicalLink.link_type != "bonus",
                        (WorkCanonicalLink.canonical_rjcode == canonical_rjcode)
                        | (WorkCanonicalLink.linked_rjcode.in_([row["linked_rjcode"] for row in link_rows]))
                    ).delete(synchronize_session=False)
                    for row in link_rows:
                        db.add(WorkCanonicalLink(
                            id=str(uuid.uuid4()),
                            canonical_rjcode=canonical_rjcode,
                            linked_rjcode=row["linked_rjcode"],
                            link_type=row["link_type"],
                            lang=row["lang"],
                            evidence_source=row.get("evidence_source") or "unknown",
                            evidence_status=row.get("evidence_status") or "unverified",
                            cached_at=datetime.now(),
                        ))
                    from .circle_completion_changes import enqueue_canonical_link_changes
                    enqueue_canonical_link_changes(
                        db,
                        {canonical_rjcode, *(row["linked_rjcode"] for row in link_rows)},
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                    logger.warning("[社团补全] 写入 canonical 链失败 %s", normalized_rj, exc_info=True)
                    raise
                finally:
                    db.close()

            canonical_rjcode, link_rows = await asyncio.to_thread(persist_links)

        payload = {
            "canonical_rjcode": canonical_rjcode,
            "linked_rjcodes": sorted({row["linked_rjcode"] for row in link_rows}),
            "link_map": {
                row["linked_rjcode"]: {
                    "link_type": row["link_type"],
                    "lang": row["lang"],
                    "evidence_source": row.get("evidence_source") or "",
                    "evidence_status": row.get("evidence_status") or "unverified",
                    "display_order": row.get("display_order", 10**9),
                }
                for row in link_rows
            },
            "evidence_status": "verified",
        }
        for linked_rjcode in payload.get("linked_rjcodes") or [normalized_rj]:
            normalized_linked = self.normalize_rjcode(linked_rjcode)
            if normalized_linked:
                self._canonical_cache[normalized_linked] = payload
        self._canonical_cache[normalized_rj] = payload
        return payload

    async def _fetch_metadata_dict(self, rjcode: str, *, refresh: bool = False) -> Dict[str, Any]:
        normalized_rj = self.normalize_rjcode(rjcode)
        if not normalized_rj:
            return {}
        def _is_placeholder_metadata(payload: Any) -> bool:
            if not isinstance(payload, dict) or not payload:
                return True
            title = str(payload.get("work_name") or payload.get("title") or "").strip()
            if not title:
                return True
            tags = self._extract_text_values(payload.get("tags"))
            categories: List[str] = []
            for key in ("work_type", "work_category", "category", "category_name", "genre", "genre_name", "file_type", "file_format"):
                categories.extend(self._extract_text_values(payload.get(key)))
            title_lower = title.lower()
            looks_like_announce_stub = (
                ("予告作品" in title or "预告作品" in title or "announcement" in title_lower)
                and not str(payload.get("release_date") or "").strip()
                and not tags
                and not categories
            )
            return (
                (
                    title.upper() == normalized_rj
                    and not str(payload.get("maker_name") or "").strip()
                    and not str(payload.get("release_date") or "").strip()
                    and not str(payload.get("cover_url") or "").strip()
                )
                or looks_like_announce_stub
            )
        if refresh:
            self._metadata_cache.pop(normalized_rj, None)
        cached_metadata = self._metadata_cache.get(normalized_rj)
        if not refresh and cached_metadata is not None and not _is_placeholder_metadata(cached_metadata):
            return cached_metadata

        # ⚠ 性能修复：单飞锁。N 个 candidate 同时 await 同一个 canonical 的 metadata
        # 时，让首个进入的 task 负责真实 fetch，其他全部 await 同一份 Future。
        # 这是 ``stage_prepare_candidates`` 16 分钟降到 ~2 分钟的关键改动。
        # ``refresh=True`` 跳过 inflight 复用，因为调用方明确要求重新拉。
        if not refresh:
            existing = self._metadata_inflight.get(normalized_rj)
            if existing is not None and not existing.done():
                return await existing

        future: Optional[asyncio.Future] = None
        if not refresh:
            try:
                # ``_fetch_metadata_dict`` 一定在协程中被调用，``get_running_loop`` 永远可用，
                # 且避开 Python 3.12 ``get_event_loop`` 在无 running loop 时的 deprecation 警告。
                future = asyncio.get_running_loop().create_future()
                self._metadata_inflight[normalized_rj] = future
            except Exception:
                future = None

        try:
            if not refresh:
                def read_cached_metadata():
                    with SessionLocal() as db:
                        cached = db.query(WorkMetadata).filter(WorkMetadata.rjcode == normalized_rj).first()
                        return cached.to_dict() if cached else None

                payload = await asyncio.to_thread(read_cached_metadata)
                if not _is_placeholder_metadata(payload):
                    self._metadata_cache[normalized_rj] = payload
                    if future is not None and not future.done():
                        future.set_result(payload)
                    return payload
            fake_task = type("FakeTask", (), {"task_metadata": {"rjcode": normalized_rj}, "rjcode": normalized_rj, "update_progress": lambda *args, **kwargs: None})()
            payload = await self.metadata_service.fetch(normalized_rj, fake_task, force_refresh=refresh)
            self._metadata_cache[normalized_rj] = dict(payload or {})
            if future is not None and not future.done():
                future.set_result(self._metadata_cache[normalized_rj])
            return self._metadata_cache[normalized_rj]
        except Exception as exc:
            if future is not None and not future.done():
                future.set_exception(exc)
            raise
        finally:
            # 不管成功失败，立刻清出 inflight，让下一波调用可以重走 cache 检查路径。
            if future is not None and self._metadata_inflight.get(normalized_rj) is future:
                self._metadata_inflight.pop(normalized_rj, None)

    async def _collect_external_snapshot(
        self,
        candidate_rjcodes: List[str],
        *,
        maker_id: str = "",
        force_refresh: bool = False,
        enqueue_probes: bool = True,
        progress_callback: Optional[Callable[[int, str], None]] = None,
        cancel_callback: Optional[Callable[[], bool]] = None,
        perf: Optional[CircleIndexPerfTracker] = None,
        discovery_catalogs: Optional[Dict[str, Dict[str, Dict]]] = None,
        repair_members: Optional[Set[str]] = None,
        non_audio_codes: Optional[Set[str]] = None,
    ) -> CircleCompletionSnapshot:
        """Phase 1：一次性批量预取所有外部数据，Phase 2 纯本地聚合不再触网。

        分两波并发：

        - **Wave 1** —— DLsite 作品资料 + 作品链路（canonical）：
          ``self._fetch_metadata_dict(rj)`` + ``self.resolve_canonical_rj(rj)``
          覆盖所有候选 RJ。同时把每个候选的"原版 + 全部翻译/重制版 RJ"展开
          出来，得到 ``all_rjcodes``（候选 ∪ 链上其它语言版本）。

        - **Wave 2** —— **两组并发同时跑**：

          - **Wave 2a / ASMR.one 核对**：官方社团身份配合完整分页目录批量核对；
            身份未知或目录不完整时逐 RJ 查作品信息。命中仍逐作品查音轨，
            写入 ``snapshot.asmr_*_by_rj``。
          - 本地拥有 / 字幕状态由 ready 库存索引在聚合阶段批量投影，不在这里打
            Kikoeru HTTP，也不触发扫盘 fallback。

        关键参数：

        - ``force_refresh`` 透传给 DLsite / ASMR.one 刷新逻辑；库存索引始终是本地
          状态权威源，不受强刷影响。
        - ``progress_callback(percent, step)`` 用业务文案细粒度回报给主流程；
          不传则静默跑。
        - ``cancel_callback`` 在每轮 gather 之前轮询，用户主动取消时立刻 raise
          ``CancelledError``，避免 prefetch 跑完才退出。
        """
        snapshot = CircleCompletionSnapshot()
        non_audio_codes = non_audio_codes or set()

        def ensure_not_cancelled() -> None:
            if cancel_callback and cancel_callback():
                raise asyncio.CancelledError()

        def safe_progress(pct: int, step: str) -> None:
            if not progress_callback:
                return
            try:
                progress_callback(max(0, min(100, int(pct))), step)
            except Exception:
                logger.debug("[社团补全·snapshot] progress_callback 异常", exc_info=True)

        # 去重 candidate_rjcodes（保留输入顺序）
        seen: Set[str] = set()
        for rj in candidate_rjcodes or []:
            normalized = self.normalize_rjcode(rj)
            if normalized and normalized not in seen and normalized not in non_audio_codes:
                seen.add(normalized)
                snapshot.candidate_rjcodes.append(normalized)

        if not snapshot.candidate_rjcodes:
            snapshot.all_rjcodes = []
            return snapshot

        ensure_not_cancelled()

        # ============ Wave 1：解析作品链路 ============
        # ★ P2 优化：本阶段**只**解析关联链（``resolve_canonical_rj``，内部仅拉
        #   ``product.json`` API 拿 ``translation_info``），不再 prefetch
        #   完整 metadata（含 ``product/info/ajax`` 特典字段）。
        #
        # 历史现场：旧实现给每个 candidate 同时拉 ``_fetch_metadata_dict(candidate)``
        # 和 ``_fetch_metadata_dict(canonical)``，每次 metadata fetch 涉及
        # ``product.json`` + ``product/info/ajax`` 两次外部 API。一个简中翻译版被作为
        # candidate、原作 + 繁中也都进 candidate 池时，会对原作 metadata 拉 3 次（每个
        # candidate 都把它当 canonical 拉一遍），尽管 cache 命中也徒增 inflight 抖动。
        #
        # 新实现：candidate 自己 / canonical 的 metadata 都不在 wave 1 拉。
        # ``prepare_candidate`` 阶段按需对 **canonical + preferred** 两条 RJ 拉完整
        # metadata（candidate 本身的 metadata 完全不拉，``_classify_asmr_work_candidate``
        # 用 ``product.json`` cache 兜底，wave 1 已经热好；``_candidate_belongs_to_identity``
        # 用 canonical_metadata 的 maker_name 校验，依然有效）。这样翻译版只要不是 preferred，
        # 它的 ``product/info/ajax`` 一次都不会被打——和"只对最终保留的最优作品做完整爬取"
        # 的设计意图严格对齐。
        wave1_sem = asyncio.Semaphore(20)

        # ⚠ 性能优化 P1：wave1 启动前一次性批量预热 ``_canonical_cache``。
        # 旧实现 587 RJ 各自同步开 ``SessionLocal()`` 查 ``WorkCanonicalLink``，
        # 即使 force_refresh=True 也会跑 Block 1 SELECT 然后丢弃结果，纯属浪费。
        # 这里改为一次性 ``WHERE linked_rjcode IN (...) OR canonical_rjcode IN (...)``
        # 把所有相关行批量拉出来灌进 memory cache。新社团首次索引时 DB 空，方法返回 0 无副作用。
        # 强刷跳过数据库旧链预热，避免读取后又丢弃；同轮新链仍复用。
        prewarm_ctx = perf.timed("stage_snapshot_wave1_prewarm_canonical") if perf else contextlib.nullcontext()
        with prewarm_ctx:
            warmed = await asyncio.to_thread(
                self._prewarm_canonical_cache_from_db, snapshot.candidate_rjcodes
            ) if not force_refresh else 0
        if perf:
            perf.inc("wave1_canonical_cache_prewarmed", warmed)
        logger.info(
            "[社团补全·snapshot] wave1 批量预热 _canonical_cache: rj=%d cache_warmed=%d force_refresh=%s",
            len(snapshot.candidate_rjcodes), warmed, force_refresh,
        )
        repair_members = set(repair_members or ()) & set(snapshot.candidate_rjcodes)
        initial_payloads = {
            code: self._canonical_cache.get(code)
            for code in (snapshot.candidate_rjcodes if force_refresh else repair_members)
        }

        def reusable_chain(code):
            payload = self._canonical_cache.get(code)
            return payload if payload is not None and payload is not initial_payloads.get(code) else None

        async def prefetch_dlsite(rj: str) -> Tuple[str, str, Set[str], Dict[str, Any]]:
            """返回 ``(原始 rj, canonical rj, 链上所有 rj 的集合, canonical_info)``。

            内部把所有异常吞掉、回 fallback 值（canonical=rj 自身），保证
            上游聚合阶段不需要再处理 BaseException 分支。

            ★ 性能：进入 wave1_sem 之前先看 ``_canonical_cache``（预热已填）。
            memory 命中直接 return，跳过 sem 排队 + HTTP + DB IO。新社团首次索引时
            cache 是空的，这条 fast-path 不命中，正常进入 ``resolve_canonical_rj``
            走 DLsite HTTP；但 buffered 模式下 DB writes 已被合并，sem 真并发。
            """
            # 强刷只应作用于本次索引开始前的旧缓存；同一波首次索引里，
            # 前一个 RJ 刚解析出的关联链必须复用，否则翻译版/重复候选会
            # 在 force_refresh=True 下把同一条 DLsite 关系链重新请求多次。
            cached_payload = reusable_chain(rj)
            if cached_payload is not None:
                canonical = self.normalize_rjcode(cached_payload.get("canonical_rjcode")) or rj
                related: Set[str] = {rj, canonical}
                for code in cached_payload.get("linked_rjcodes") or []:
                    norm = self.normalize_rjcode(code)
                    if norm:
                        related.add(norm)
                if perf:
                    perf.inc("wave1_chain_memory_hits")
                return rj, canonical, related, cached_payload

            related = {rj}
            canonical = rj
            canonical_info: Dict[str, Any] = {}
            async with wave1_sem:
                # 排队期间其它候选可能已解析出这条链，强刷也复用本轮新结果。
                cached_payload = reusable_chain(rj)
                if cached_payload is not None:
                    canonical = self.normalize_rjcode(cached_payload.get("canonical_rjcode")) or rj
                    related.add(canonical)
                    related.update(code for value in cached_payload.get("linked_rjcodes") or []
                                   if (code := self.normalize_rjcode(value)))
                    if perf:
                        perf.inc("wave1_chain_memory_hits")
                    return rj, canonical, related, cached_payload
                chain_t0 = time.monotonic()
                try:
                    canonical_info = await self.resolve_canonical_rj(
                        rj, refresh=force_refresh or rj in repair_members,
                    ) or {}
                except Exception:
                    logger.debug("[社团补全·snapshot] resolve_canonical_rj 失败 rj=%s", rj, exc_info=True)
                chain_ms = int((time.monotonic() - chain_t0) * 1000)
                if perf:
                    perf.inc("wave1_chain_count")
                    perf.inc("wave1_chain_total_ms", chain_ms)
                    if chain_ms > 5000:
                        perf.inc("wave1_chain_slow_gt_5s")
                    if chain_ms > 15000:
                        perf.inc("wave1_chain_slow_gt_15s")
                canonical = self.normalize_rjcode(canonical_info.get("canonical_rjcode")) or rj
                related.add(canonical)
                for code in canonical_info.get("linked_rjcodes") or []:
                    norm = self.normalize_rjcode(code)
                    if norm:
                        related.add(norm)
            return rj, canonical, related, canonical_info

        wave1_total = len(snapshot.candidate_rjcodes)
        safe_progress(
            0,
            f"解析 DLsite 作品关联链 0/{wave1_total} 件",
        )

        # ⚠ UX 修复：旧实现用 ``asyncio.gather``，所有 RJ 一起跑、整体完成才返回，
        # progress 在 587 个 RJ 跑完前永远卡在 "0/587"，用户以为系统卡死。实际是
        # 并发的（wave1_sem=20）但前端看不到进度。改成 ``asyncio.as_completed``，
        # 每完成一个立刻推进 progress（按 done/total × 50 缩放，因为 wave1 只占 snapshot
        # 阶段的 0-50 段）。
        wave1_raw: List[Any] = []
        wave1_done = 0
        wave1_tasks = [
            asyncio.ensure_future(prefetch_dlsite(rj))
            for rj in snapshot.candidate_rjcodes
        ]
        # ⚠ 性能诊断：分别记录 wave1 / wave2a / wave2b 耗时，定位 stage_external_snapshot
        # 内部的真实瓶颈。perf 的 stage_ms 用 timed 包装即可。
        # ⚠ 性能优化 P2：把整段 wave1 包进 ``_canonical_buffered_writes`` 上下文。
        # ``resolve_canonical_rj`` 内部检测到 buffered 模式时，所有 ``WorkCanonicalLink``
        # 的 DELETE/INSERT/COMMIT 不再每 RJ 立即提交，而是 append 到 buffer，
        # with 退出时一次批量落库。587 次数据库写入串行 → 1 次，
        # 同步 DB IO 不再独占 event loop，wave1_sem=20 才能真正发挥 20 并发。
        wave1_ctx = perf.timed("stage_snapshot_wave1_dlsite_chains") if perf else contextlib.nullcontext()
        async with self._canonical_buffered_writes(perf):
            with wave1_ctx:
                try:
                    for future in asyncio.as_completed(wave1_tasks):
                        ensure_not_cancelled()
                        try:
                            result = await future
                        except BaseException as exc:  # 与原 gather(return_exceptions=True) 等价
                            result = exc
                        wave1_raw.append(result)
                        wave1_done += 1
                        # 节流：每 5 个或最后一个才推 progress，避免 SSE 通道刷爆
                        if wave1_done % 5 == 0 or wave1_done == wave1_total:
                            safe_progress(
                                int(wave1_done / max(1, wave1_total) * 50),
                                f"解析 DLsite 作品关联链 {wave1_done}/{wave1_total} 件",
                            )
                except asyncio.CancelledError:
                    for task in wave1_tasks:
                        if not task.done():
                            task.cancel()
                    raise

            # 重验未确认完整官方组时保留旧关系，并让下轮增量仍能补验。
            rejected_repairs = {
                result[0] for result in wave1_raw if not isinstance(result, BaseException)
                and result[0] in repair_members
                and sum(meta.get("evidence_status") == "verified"
                        for meta in (result[3].get("link_map") or {}).values()) < 2
            }
            if rejected_repairs and self._canonical_write_buffer is not None:
                self._canonical_write_buffer[:] = [
                    (canonical, rows) for canonical, rows in self._canonical_write_buffer
                    if canonical not in rejected_repairs
                    and not any(row.get("linked_rjcode") in rejected_repairs for row in rows)
                ]
            for code in rejected_repairs:
                self._canonical_cache.pop(code, None)
            if perf and rejected_repairs:
                perf.inc("incremental_repair_pending", len(rejected_repairs))
                perf.add_diagnostics({"rjcode": code, "reason": "未确认官方语言版关系"}
                                     for code in sorted(rejected_repairs))
            if perf and self._canonical_write_buffer is not None:
                perf.inc("wave1_canonical_writes_buffered", len(self._canonical_write_buffer))

        ensure_not_cancelled()

        # 组装：作品链路 canonical -> 链上全部 RJ
        canonical_to_chain: Dict[str, Set[str]] = {}
        rj_to_canonical: Dict[str, str] = {}
        canonical_info_by_canonical: Dict[str, Dict[str, Any]] = {}
        rejected_non_audio_chains = set()
        for result in wave1_raw:
            if isinstance(result, BaseException):
                logger.debug("[社团补全·snapshot] Wave 1 任务抛异常: %s", result)
                continue
            rj, canonical, related, canonical_info = result
            if rj in rejected_repairs:
                continue
            if canonical in non_audio_codes:
                rejected_non_audio_chains.add(rj)
                continue
            if related & non_audio_codes:
                related = related - non_audio_codes
                canonical_info = {
                    **canonical_info,
                    "linked_rjcodes": [code for code in canonical_info.get("linked_rjcodes") or []
                                       if self.normalize_rjcode(code) not in non_audio_codes],
                    "link_map": {code: meta for code, meta in (canonical_info.get("link_map") or {}).items()
                                 if self.normalize_rjcode(code) not in non_audio_codes},
                }
            canonical_to_chain.setdefault(canonical, set()).update(related)
            canonical_to_chain[canonical].add(canonical)
            rj_to_canonical[rj] = canonical
            for member in related:
                # 链上其它 RJ 也回填到映射里，方便 Phase 2 / 调试
                rj_to_canonical.setdefault(member, canonical)
            # 记录每条 canonical 的 link_map：用现有最完整的（含更多 link_map 条目的）
            # 覆盖之前的，避免某个 candidate 拉到的关联链不全时被覆盖。
            existing_info = canonical_info_by_canonical.get(canonical) or {}
            existing_links = existing_info.get("link_map") if isinstance(existing_info.get("link_map"), dict) else {}
            new_links = canonical_info.get("link_map") if isinstance(canonical_info.get("link_map"), dict) else {}
            if not existing_info or len(new_links or {}) > len(existing_links or {}):
                canonical_info_by_canonical[canonical] = canonical_info or {}

        rejected_candidates = rejected_repairs | rejected_non_audio_chains
        if perf:
            perf.inc("snapshot_non_audio_canonical_excluded", len(rejected_non_audio_chains))
        # 把 candidate 自身也兜底填进映射，避免 Wave 1 全军覆没时下游 KeyError
        for rj in snapshot.candidate_rjcodes:
            if rj in rejected_candidates:
                continue
            if rj not in rj_to_canonical:
                rj_to_canonical[rj] = rj
                canonical_to_chain.setdefault(rj, set()).add(rj)

        snapshot.canonical_rj_by_rj = dict(rj_to_canonical)
        snapshot.chain_rjs_by_canonical = {
            canonical: sorted(chain) for canonical, chain in canonical_to_chain.items()
        }
        snapshot.canonical_info_by_canonical = canonical_info_by_canonical
        snapshot.candidate_rjcodes = [rj for rj in snapshot.candidate_rjcodes if rj not in rejected_candidates]

        # 全 RJ 集合 = 所有链路的并集
        all_rjcodes_set: Set[str] = set()
        for chain in canonical_to_chain.values():
            all_rjcodes_set.update(chain)
        all_rjcodes_set.update(snapshot.candidate_rjcodes)
        snapshot.all_rjcodes = sorted(all_rjcodes_set)
        if not snapshot.all_rjcodes:
            return snapshot

        unique_canonicals = sorted(canonical_to_chain.keys())
        def load_unreleased_codes():
            with SessionLocal() as db:
                return {
                    row.rjcode for row in db.query(WorkMetadata).filter(
                        WorkMetadata.rjcode.in_(snapshot.all_rjcodes)
                    ).all() if is_unreleased(row.release_date)
                }
        unreleased_codes = await asyncio.to_thread(load_unreleased_codes)
        if enqueue_probes:
            from .resource_source_service import get_resource_source_service
            await asyncio.to_thread(get_resource_source_service().enqueue_codes,
                                    set(snapshot.all_rjcodes) - unreleased_codes, refresh=force_refresh)

        # 用本次官方 product 响应确认作品归属；只有归属明确且目录完整，才允许目录缺失短路。
        maker_reader = getattr(self.dlsite_service, "index_product_makers", None)
        product_makers = maker_reader() if callable(maker_reader) else {}
        catalog_reader = getattr(self.asmr_service, "fetch_circle_work_catalog", None)
        missing_makers = [rj for rj in snapshot.all_rjcodes if rj not in product_makers]
        bulk_maker_reader = getattr(self.dlsite_service, "fetch_product_makers", None)
        if maker_id and product_makers and len(missing_makers) >= 10 and callable(bulk_maker_reader):
            try:
                product_makers.update(await bulk_maker_reader(missing_makers))
            except Exception:
                logger.warning("[社团补全·snapshot] 批量社团身份未取得，保留逐作品核对", exc_info=True)
            ensure_not_cancelled()
        asmr_catalogs = dict(discovery_catalogs or {})
        maker_counts = {}
        for rj in snapshot.all_rjcodes:
            product_maker = product_makers.get(rj)
            if product_maker:
                maker_counts[product_maker] = maker_counts.get(product_maker, 0) + 1
        if callable(catalog_reader):
            catalog_ctx = perf.timed("stage_snapshot_asmr_catalog") if perf else contextlib.nullcontext()
            with catalog_ctx:
                for product_maker, count in sorted(maker_counts.items(), key=lambda item: -item[1]):
                    if product_maker in asmr_catalogs:
                        continue
                    if count < 10:
                        continue
                    catalog = await catalog_reader(product_maker, request_budget=count)
                    if catalog is not None:
                        asmr_catalogs[product_maker] = catalog
                    ensure_not_cancelled()
            ensure_not_cancelled()

        safe_progress(
            50,
            f"展开翻译 / 重制版后共 {len(snapshot.all_rjcodes)} 个 RJ、"
            f"{len(unique_canonicals)} 条作品链路，开始核对 ASMR.one",
        )

        # ============ Wave 2a：ASMR.one 作品核对（按 canonical 链路去重 + preferred 优先 + 命中即停） ============
        # ASMR.one 的 ``fetch_work_info`` / ``fetch_track_list`` 没有内部 cache，
        # 这里把每条 canonical 链路按"简中 > 繁中 > 原作 > 其他"语言优先级排序，依次试到
        # 第一条同时拿到 work_info + tracks 的 RJ 即停。剩余的链上 RJ 不再打 ASMR.one。
        #
        # 历史现场：旧实现对 ``snapshot.all_rjcodes``（candidate ∪ 链上翻译版全集，典型
        # 30-50 个 RJ）每个都拉 work_info + tracks，单次社团补全 ASMR.one HTTP 调用量
        # 超过 60 次。绝大多数翻译版根本不会在 ASMR.one 上有资源，都是浪费请求；少数
        # 链路的 ASMR 命中也只关心"链路上是否任意一条能下载"——下游 ``_find_public_downloadable_work``
        # 也确实只取第一个命中的 RJ 作为 ``asmr_available_rjcode``。
        #
        # 新实现：每条链路按 ``link_map`` 排序选 preferred，命中即停。最差情况（preferred /
        # 翻译版全部 miss、最后只命中原作）的探测次数等于链路长度；正常情况只打 1-2 次。
        # 整体能压到链路数 ~= 10-15，比旧实现省 70-80% 的 ASMR.one HTTP。
        #
        # 并发槽限制同时处理的 RJ 数；实际出网节奏由 ASMR 服务统一的 2 QPS 控制。
        # 批量目录减少作品存在性请求，音轨仍按原优先级逐个核验。
        wave2_asmr_sem = asyncio.Semaphore(30)
        asmr_completed = 0
        # 进度按链路推进而不是按 RJ，避免跳跃
        asmr_total = max(1, len(canonical_to_chain))

        # P5：snapshot 内局部 ASMR 探测去重 —— ASMR.one 没有持久 cache，但同一轮任务里
        # 同一个 RJ 出现在不同链路（边界情况）时不应该被请求两次。本地 dict + 锁即可，
        # **不**升级为跨任务的 self.* 缓存——ASMR.one 资源变动概率高，跨任务复用会
        # 让用户感觉"明明 ASMR.one 上有了，索引仍说没有"。
        asmr_probe_once: Dict[str, Tuple[Optional[Dict[str, Any]], Optional[List[Any]]]] = {}
        asmr_probe_locks: Dict[str, asyncio.Lock] = {}

        async def probe_asmr_once(
            rjcode: str,
        ) -> Tuple[Optional[Dict[str, Any]], Optional[List[Any]]]:
            normalized = self.normalize_rjcode(rjcode)
            if not normalized or normalized in unreleased_codes:
                return None, None
            if normalized in asmr_probe_once:
                if perf:
                    perf.inc("asmr_probe_once_hits")
                return asmr_probe_once[normalized]
            lock = asmr_probe_locks.setdefault(normalized, asyncio.Lock())
            async with lock:
                if normalized in asmr_probe_once:
                    if perf:
                        perf.inc("asmr_probe_once_hits")
                    return asmr_probe_once[normalized]
                if perf:
                    perf.inc("asmr_probe_once_misses")
                # 每个 RJ 占一个并发槽；同一链路内部保持串行和命中即停。
                work_info: Optional[Dict[str, Any]] = None
                tracks: Optional[List[Any]] = None
                async with wave2_asmr_sem:
                    product_maker = product_makers.get(normalized)
                    if product_maker in asmr_catalogs:
                        work_info = asmr_catalogs[product_maker].get(normalized)
                        if perf:
                            perf.inc("asmr_catalog_lookup_count")
                    else:
                        if perf:
                            perf.inc("asmr_work_info_calls")
                        try:
                            work_info = await self.asmr_service.fetch_work_info(normalized)
                        except Exception:
                            logger.debug("[社团补全·snapshot] ASMR fetch_work_info 失败 rj=%s", normalized, exc_info=True)
                    if work_info:
                        if perf:
                            perf.inc("asmr_track_list_calls")
                        try:
                            tracks = await self.asmr_service.fetch_track_list(normalized)
                        except Exception:
                            logger.debug("[社团补全·snapshot] ASMR fetch_track_list 失败 rj=%s", normalized, exc_info=True)
                asmr_probe_once[normalized] = (work_info, tracks)
                return work_info, tracks

        def _build_chain_probe_order(canonical: str, chain_rjs: Set[str]) -> List[str]:
            """按 ``link_map`` 排序得到这条链路上 ASMR.one 探测顺序。

            ``_sort_linked_variants`` 已经按"翻译版 > 原作"× "简中 > 繁中 > 其他 > 日文"
            的双键排序，第一项就是首选 preferred。链上未在 link_map 出现的 RJ
            （例如本地候选直接补进来、DLsite 关联链没列）按链路 sorted 顺序追加在末尾。
            """
            canonical_info = snapshot.canonical_info_by_canonical.get(canonical) or {}
            sorted_variants = self._sort_linked_variants(canonical_info, canonical)
            seen: Set[str] = set()
            order: List[str] = []
            for variant in sorted_variants:
                rj = self.normalize_rjcode(variant.get("rjcode"))
                if rj and rj in chain_rjs and rj not in seen:
                    order.append(rj)
                    seen.add(rj)
            for rj in sorted(chain_rjs):
                if rj and rj not in seen:
                    order.append(rj)
                    seen.add(rj)
            return order

        async def prefetch_asmr_chain(canonical: str) -> List[Tuple[str, Optional[Dict[str, Any]], Optional[List[Any]]]]:
            """不同链路可并行；链内按语言优先级串行核对，作品和音轨都命中才停止。"""
            chain_rjs: Set[str] = set(canonical_to_chain.get(canonical) or {canonical})
            probe_order = _build_chain_probe_order(canonical, chain_rjs)
            results: List[Tuple[str, Optional[Dict[str, Any]], Optional[List[Any]]]] = []
            explored: Set[str] = set()
            chain_started = time.monotonic()
            for rj in probe_order:
                work_info, tracks = await probe_asmr_once(rj)
                results.append((rj, work_info, tracks))
                explored.add(rj)
                if work_info and tracks:
                    break
            chain_elapsed = time.monotonic() - chain_started
            # ⚠ 性能诊断：累计 chain 耗时分布，对比"理论 ≈ 链长 × 单 RJ 延时"与实际值。
            if perf:
                perf.inc("asmr_chain_total_ms", int(chain_elapsed * 1000))
                perf.inc("asmr_chain_total_count")
                if chain_elapsed > 10:
                    perf.inc("asmr_chain_slow_gt_10s")
                if chain_elapsed > 30:
                    perf.inc("asmr_chain_slow_gt_30s")
            # 链上没探过的 RJ 用 (None, None) 占位，让 snapshot.contains_asmr 兼容旧行为。
            for rj in chain_rjs:
                if rj not in explored:
                    results.append((rj, None, None))
            return results

        # 本地拥有 / 字幕态不在 snapshot 阶段触网，稍后统一从 ready 库存索引投影。
        asmr_futures = [prefetch_asmr_chain(c) for c in unique_canonicals]

        async def collect_asmr() -> None:
            nonlocal asmr_completed
            # ⚠ 性能诊断：单独计时 ASMR.one 链路核对耗时。
            wave2a_ctx = perf.timed("stage_snapshot_wave2a_asmr") if perf else contextlib.nullcontext()
            with wave2a_ctx:
                for future in asyncio.as_completed(asmr_futures):
                    ensure_not_cancelled()
                    try:
                        chain_results = await future
                    except Exception as exc:
                        logger.debug("[社团补全·snapshot] ASMR prefetch 任务异常: %s", exc)
                        asmr_completed += 1
                        continue
                    for rj, work_info, tracks in chain_results:
                        snapshot.asmr_work_info_by_rj[rj] = work_info
                        snapshot.asmr_tracks_by_rj[rj] = tracks
                    asmr_completed += 1
                    if asmr_completed % 3 == 0 or asmr_completed == asmr_total:
                        # snapshot 相对刻度：ASMR 占 50→75 段
                        safe_progress(
                            50 + int((asmr_completed / asmr_total) * 25),
                            f"在 ASMR.one 上核对作品链路 {asmr_completed}/{asmr_total} 条",
                        )

        await collect_asmr()

        ensure_not_cancelled()

        asmr_hits = sum(1 for v in snapshot.asmr_work_info_by_rj.values() if v)
        safe_progress(
            100,
            f"外部数据收集完成（候选 {len(snapshot.candidate_rjcodes)} 件 / "
            f"含翻译共 {len(snapshot.all_rjcodes)} 个 RJ / "
            f"ASMR 命中 {asmr_hits} 个 / 本地收录态稍后由库存索引核对）",
        )

        logger.info(
            "[社团补全·snapshot] 收集完成: candidates=%s all_rjs=%s "
            "local_owned_source=library_index asmr_hits=%s",
            len(snapshot.candidate_rjcodes),
            len(snapshot.all_rjcodes),
            asmr_hits,
        )

        return snapshot

    @staticmethod
    def _extract_dlsite_search_page_identity(text: Any) -> tuple[List[str], List[Dict[str, str]]]:
        """只从 DLsite 真实作品链接和 maker 链接提取候选，拒绝页面级 RJ 扫描。"""
        source = str(text or "")
        worknos: List[str] = []
        seen_worknos: Set[str] = set()
        for match in re.finditer(
            r"/(?:work|announce)/=/product_id/([RVB]J\d{6,8})\.html",
            source,
            re.IGNORECASE,
        ):
            workno = str(match.group(1) or "").strip().upper()
            if workno and workno not in seen_worknos:
                seen_worknos.add(workno)
                worknos.append(workno)

        makers: List[Dict[str, str]] = []
        seen_makers: Set[Tuple[str, str]] = set()
        maker_pattern = re.compile(
            r"<a\b[^>]*href=[\"'][^\"']*/circle/profile/=/maker_id/(RG\d+)\.html[^\"']*[\"'][^>]*>(.*?)</a>",
            re.IGNORECASE | re.DOTALL,
        )
        for match in maker_pattern.finditer(source):
            maker_id = str(match.group(1) or "").strip().upper()
            maker_name = html.unescape(re.sub(r"<[^>]+>", "", match.group(2) or "")).strip()
            key = (maker_id, maker_name)
            if not maker_id or not maker_name or key in seen_makers:
                continue
            seen_makers.add(key)
            makers.append({"maker_id": maker_id, "maker_name": maker_name})
        return worknos, makers

    def _choose_dlsite_maker_identity(
        self,
        circle_query: str,
        maker_hits: List[Dict[str, str]],
    ) -> Dict[str, str]:
        """从结构化 maker 链接中选择唯一匹配身份；同名多 ID 时拒绝猜测。"""
        normalized_query = self.normalize_circle_name(circle_query)
        exact: Dict[str, str] = {}
        loose: Dict[str, str] = {}
        for item in maker_hits or []:
            maker_id = self._normalize_maker_id(item.get("maker_id"))
            maker_name = str(item.get("maker_name") or "").strip()
            if not maker_id or not re.fullmatch(r"RG\d+", maker_id, re.IGNORECASE):
                continue
            normalized_name = self.normalize_circle_name(maker_name)
            if normalized_query and normalized_name == normalized_query:
                exact[maker_id] = maker_name
            elif self._circle_name_loose_match(circle_query, maker_name):
                loose[maker_id] = maker_name

        matches = exact or loose
        if len(matches) > 1:
            raise ValueError(
                "DLsite 搜索到多个同名社团，无法自动确定 maker_id："
                + "、".join(sorted(matches))
            )
        if not matches:
            return {"maker_id": "", "maker_name": ""}
        maker_id, maker_name = next(iter(matches.items()))
        return {"maker_id": maker_id, "maker_name": maker_name}

    async def _search_dlsite_circle_works(
        self,
        keyword: str,
        max_pages: int = 2,
    ) -> tuple[List[str], str, List[Dict[str, str]]]:
        found: List[str] = []
        seen = set()
        maker_hits: List[Dict[str, str]] = []
        seen_makers: Set[Tuple[str, str]] = set()
        failure_reason = ""
        client = await self.dlsite_service._get_client()
        headers = self.dlsite_service._get_browser_headers()
        try:
            for page in range(1, max_pages + 1):
                suffix = "" if page == 1 else f"/page/{page}"
                url = f"{self.DL_SEARCH_URL.format(keyword=quote(keyword))}{suffix}"
                try:
                    # ★ 关键修复：禁止跟随重定向。DLsite 对越界关键字翻页（page=N 不存在）
                    #   会 301 到 /maniax/fsr/=/work_category/doujin（默认全站新作页面），
                    #   这个页面有几百个无关 RJ。跟随后 re.findall 会把整页 RJ 当成社团候选，
                    #   污染下游所有过滤逻辑。这里看到 3xx 就停，把 location 写进 failure_reason
                    #   方便排错。
                    response = await client.get(
                        url, headers=headers, timeout=12.0, follow_redirects=False
                    )
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = str(response.headers.get('location') or '').strip()
                        logger.info(
                            "[社团补全] DLsite 关键字搜索第 %s 页 %s 重定向到 %s，停止抓取防止污染 keyword=%s",
                            page,
                            response.status_code,
                            location or '?',
                            keyword,
                        )
                        if page == 1:
                            failure_reason = (
                                f"DLsite 关键字搜索首页 {response.status_code} 重定向到 "
                                f"{location or '未知地址'}，疑似关键字不被搜索引擎收录"
                            )
                        break
                    if response.status_code != 200:
                        if response.status_code == 404 and page > 1:
                            logger.info(
                                "[社团补全] DLsite 社团关键字搜索到第 %s 页返回 404，视为无更多分页 keyword=%s",
                                page,
                                keyword,
                            )
                            break
                        logger.warning(
                            "[社团补全] DLsite 社团关键字搜索失败 keyword=%s page=%s status=%s",
                            keyword,
                            page,
                            response.status_code,
                        )
                        failure_reason = f"DLsite 关键字搜索返回 HTTP {response.status_code}（第 {page} 页）"
                        break
                    text = response.text
                except Exception as exc:
                    logger.warning("[社团补全] DLsite 社团搜索失败 keyword=%s page=%s: %s", keyword, page, exc)
                    failure_reason = f"DLsite 关键字搜索失败（第 {page} 页）: {str(exc)}"
                    break
                matches, page_makers = self._extract_dlsite_search_page_identity(text)
                for item in page_makers:
                    key = (item["maker_id"], item["maker_name"])
                    if key not in seen_makers:
                        seen_makers.add(key)
                        maker_hits.append(item)
                new_count = 0
                for match in matches:
                    normalized = self.normalize_rjcode(match)
                    if normalized and normalized not in seen:
                        seen.add(normalized)
                        found.append(normalized)
                        new_count += 1
                if new_count == 0:
                    break
        finally:
            pass
        return found, failure_reason, maker_hits

    async def _search_dlsite_announce_works(
        self,
        keyword: str,
        max_pages: int = 3,
    ) -> tuple[List[str], str, List[Dict[str, str]]]:
        keyword = str(keyword or "").strip()
        if not keyword:
            return [], "", []
        found: List[str] = []
        seen: Set[str] = set()
        maker_hits: List[Dict[str, str]] = []
        seen_makers: Set[Tuple[str, str]] = set()
        failure_reason = ""
        client = await self.dlsite_service._get_client()
        headers = self.dlsite_service._get_browser_headers()
        encoded_keyword = quote(keyword)
        url_templates = [
            "https://www.dlsite.com/maniax/announce/list/day/=/keyword/{keyword}{page_suffix}",
            "https://www.dlsite.com/home-touch/announce/list/day?keyword={keyword}{page_query}",
        ]
        # ★ 关键修复 v2（用户复测：いっしんふらん 16 个真作品但抓到 115 个候选）：
        #   v1 修复只让单 template 在看到 redirect 时丢弃自己的 attempt_found，但**继续 try
        #   下一个 template**。实测下来 home-touch 域名（`home-touch/announce/list/day`）
        #   在 keyword 没命中时不返 301，直接 200 OK 返回 home-touch 端的全站新预告列表，
        #   ``re.findall(r"[RVB]J\d{6,8}", text)`` 把推荐位 / 广告位 / 最新预告里的 RJ
        #   全扫成"keyword 命中"，commit 到 found，污染 100+ 个伪候选。
        #
        #   新策略：**任一 template 出现 redirect_aborted，立即整个函数 abort 返空**。
        #   redirect 是 DLsite 给的强信号"keyword 在 announce 上 0 命中"，下一个 template
        #   跑出来的 200 OK 内容必然也是回退页污染，没有继续尝试的价值。announce keyword
        #   是辅助来源，社团原作 + 翻译版主要靠 maker_id profile + Kikoeru 直连覆盖，
        #   这里宁可漏抓也不能引入大量伪候选拖累 fetch_candidate 链路。
        any_redirect_aborted = False
        no_match_aborted = False
        for template_index, template in enumerate(url_templates):
            attempt_found: List[str] = []
            attempt_seen: Set[str] = set()
            redirect_aborted = False
            empty_streak = 0
            for page in range(1, max(1, int(max_pages)) + 1):
                page_suffix = "" if page == 1 else f"/page/{page}"
                page_query = "" if page == 1 else f"&page={page}"
                url = template.format(keyword=encoded_keyword, page_suffix=page_suffix, page_query=page_query)
                try:
                    response = await client.get(
                        url, headers=headers, timeout=12.0, follow_redirects=False
                    )
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = str(response.headers.get('location') or '').strip()
                        logger.info(
                            "[社团补全] DLsite 预告搜索第 %s 页 %s 重定向到 %s，"
                            "判定本次 keyword 命中无效，撤回 attempt_found %s 个 RJ keyword=%s url=%s",
                            page,
                            response.status_code,
                            location or '?',
                            len(attempt_found),
                            keyword,
                            url,
                        )
                        if not failure_reason:
                            failure_reason = (
                                f"DLsite 预告搜索第 {page} 页 {response.status_code} 重定向到 "
                                f"{location or '未知地址'}，判定 keyword 在 announce 上无真实匹配"
                            )
                        redirect_aborted = True
                        break
                    if response.status_code != 200:
                        failure_reason = f"DLsite 预告搜索返回 HTTP {response.status_code}（第 {page} 页）"
                        logger.warning("[社团补全] DLsite 预告搜索失败 keyword=%s page=%s status=%s url=%s", keyword, page, response.status_code, url)
                        break
                    page_worknos, page_makers = self._extract_dlsite_search_page_identity(response.text)
                    for item in page_makers:
                        key = (item["maker_id"], item["maker_name"])
                        if key not in seen_makers:
                            seen_makers.add(key)
                            maker_hits.append(item)
                    page_identity = self._choose_dlsite_maker_identity(keyword, page_makers)
                    matches = page_worknos if page_identity.get("maker_id") else []
                except ValueError:
                    raise
                except Exception as exc:
                    failure_reason = f"DLsite 预告搜索失败（第 {page} 页）: {str(exc)}"
                    logger.warning("[社团补全] DLsite 预告搜索异常 keyword=%s page=%s url=%s: %s", keyword, page, url, exc)
                    break

                new_count = 0
                for match in matches:
                    normalized = self.normalize_rjcode(match)
                    if normalized and normalized not in seen and normalized not in attempt_seen:
                        attempt_seen.add(normalized)
                        attempt_found.append(normalized)
                        new_count += 1
                if not matches:
                    if template_index == 0 and page == 1 and not attempt_found:
                        no_match_aborted = True
                    break
                if new_count == 0:
                    empty_streak += 1
                else:
                    empty_streak = 0
                if empty_streak >= 2:
                    break
            if redirect_aborted:
                # 整个 attempt_found 当作污染丢弃，并**立即 abort 整个函数**：
                # redirect 是 DLsite 给的强信号"keyword 在 announce 上 0 命中"，
                # 下一个 template 跑出来的 200 OK 内容必然是回退页污染（home-touch
                # 域名实测不返 redirect、直接 200 + 全站新作列表），无价值。
                any_redirect_aborted = True
                break
            if no_match_aborted:
                break
            for rj in attempt_found:
                if rj not in seen:
                    seen.add(rj)
                    found.append(rj)
            if found:
                break
        return found, failure_reason, maker_hits

    async def _list_dlsite_maker_announce_worknos(self, maker_id: str, max_pages: int = 20) -> tuple[List[str], str]:
        normalized_maker_id = str(maker_id or "").strip().upper()
        if not normalized_maker_id:
            return [], ""
        client = await self.dlsite_service._get_client()
        headers = self.dlsite_service._get_browser_headers()
        found: List[str] = []
        seen: Set[str] = set()
        failure_reason = ""
        url_templates = [
            "https://www.dlsite.com/maniax/announce/=/maker_id/{maker_id}.html{page_suffix}",
            "https://www.dlsite.com/maniax/announce/=/maker_id/{maker_id}.html/options[0]/JPN{page_suffix}",
        ]
        for template in url_templates:
            empty_streak = 0
            for page in range(1, max(1, int(max_pages)) + 1):
                page_suffix = "" if page == 1 else f"/page/{page}"
                url = template.format(maker_id=normalized_maker_id, page_suffix=page_suffix)
                try:
                    # ★ 关键修复：禁止跟随重定向。maker 预告 URL 越界翻页或 maker_id 没有预告
                    #   作品时 DLsite 会 301，httpx 默认会被静默跟随到全站列表页，污染候选。
                    #   看到 3xx 立刻 break。
                    response = await client.get(
                        url, headers=headers, timeout=12.0, follow_redirects=False
                    )
                    # 独立预告页不存在或已翻到末页，不算社团抓取失败。
                    if response.status_code == 404:
                        break
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = str(response.headers.get('location') or '').strip()
                        logger.info(
                            "[社团补全] DLsite maker 预告页第 %s 页 %s 重定向到 %s，停止抓取防止污染 maker_id=%s url=%s",
                            page,
                            response.status_code,
                            location or '?',
                            normalized_maker_id,
                            url,
                        )
                        if page == 1 and not failure_reason:
                            failure_reason = (
                                f"DLsite maker 预告页 {response.status_code} 重定向到 "
                                f"{location or '未知地址'}，疑似 maker_id 无预告作品"
                            )
                        break
                    if response.status_code != 200:
                        if page == 1:
                            failure_reason = f"DLsite maker 预告页返回 HTTP {response.status_code}"
                        break
                    text = response.text or ""
                    matches = re.findall(r"/announce/=/product_id/([RVB]J(?:\d{8}|\d{6}))\.html", text, re.IGNORECASE)
                    if not matches:
                        matches = re.findall(r"product_id/([RVB]J(?:\d{8}|\d{6}))\.html", text, re.IGNORECASE)
                except Exception as exc:
                    failure_reason = f"DLsite maker 预告页抓取失败: {str(exc)}"
                    logger.warning("[社团补全] DLsite maker 预告页抓取异常 maker_id=%s page=%s url=%s: %s", normalized_maker_id, page, url, exc)
                    break

                new_count = 0
                for match in matches:
                    normalized = self.normalize_rjcode(match)
                    if normalized and normalized not in seen:
                        seen.add(normalized)
                        found.append(normalized)
                        new_count += 1
                if new_count == 0:
                    empty_streak += 1
                else:
                    empty_streak = 0
                if empty_streak >= 2:
                    break
            if found:
                break
        return found, failure_reason

    async def _resolve_seed_maker_id(
        self,
        circle_query: str,
        seed_candidates: List[Dict[str, Any]],
        *,
        progress_callback: Optional[Callable[..., None]] = None,
    ) -> Dict[str, str]:
        normalized_query = self.normalize_circle_name(circle_query)
        if not seed_candidates:
            return {"maker_id": "", "maker_name": ""}

        total = min(len(seed_candidates), 8)
        sliced = seed_candidates[:total]

        async def _probe_one(index: int, item: Dict[str, Any]) -> Optional[Dict[str, str]]:
            rjcode = self.normalize_rjcode(item.get("rjcode"))
            if not rjcode:
                return None
            try:
                metadata = await self._fetch_metadata_dict(rjcode)
            except Exception:
                metadata = {}
            maker_id = str(metadata.get("maker_id") or item.get("maker_id") or "").strip()
            maker_name = str(metadata.get("maker_name") or item.get("maker_name") or "").strip()
            if progress_callback and (index == 1 or index == total):
                progress_callback(
                    34,
                    f"补查 DLsite 社团标识 {index}/{total}",
                    seed_probe_rjcode=rjcode,
                    seed_probe_maker_id=maker_id,
                )
            if maker_id and (
                not normalized_query
                or not maker_name
                or self._circle_name_loose_match(circle_query, maker_name)
            ):
                return {"maker_id": maker_id, "maker_name": maker_name}
            return None

        sem = asyncio.Semaphore(6)

        async def _wrapped(index: int, item: Dict[str, Any]) -> Optional[Dict[str, str]]:
            async with sem:
                return await _probe_one(index, item)

        results = await asyncio.gather(*[_wrapped(i, item) for i, item in enumerate(sliced, start=1)])
        for res in results:
            if res:
                return res
        return {"maker_id": "", "maker_name": ""}

    async def _resolve_identity_from_candidates(
        self,
        circle_query: str,
        candidates: List[Dict[str, Any]],
        *,
        progress_callback: Optional[Callable[..., None]] = None,
    ) -> Dict[str, str]:
        normalized_query = self.normalize_circle_name(circle_query)
        if not candidates:
            return {"maker_id": "", "maker_name": ""}

        preferred = next(
            (
                item
                for item in candidates
                if item.get("maker_id")
                and self._circle_name_loose_match(circle_query, item.get("maker_name"))
            ),
            None,
        )
        if preferred:
            return {
                "maker_id": str(preferred.get("maker_id") or "").strip(),
                "maker_name": str(preferred.get("maker_name") or "").strip(),
            }

        total = min(len(candidates), 16)
        sliced = candidates[:total]

        async def _probe_one(index: int, item: Dict[str, Any]) -> Optional[Dict[str, str]]:
            rjcode = self.normalize_rjcode(item.get("rjcode"))
            if not rjcode:
                return None
            try:
                metadata = await self._fetch_metadata_dict(rjcode)
            except Exception:
                metadata = {}
            maker_id = str(metadata.get("maker_id") or item.get("maker_id") or "").strip()
            maker_name = str(metadata.get("maker_name") or item.get("maker_name") or "").strip()
            if progress_callback and (index == 1 or index == total or index % 4 == 0):
                progress_callback(
                    56,
                    f"补查候选社团标识 {index}/{total}",
                    identity_probe_rjcode=rjcode,
                    identity_probe_maker_id=maker_id,
                )
            if maker_id and (
                not normalized_query
                or not maker_name
                or self._circle_name_loose_match(circle_query, maker_name)
            ):
                return {"maker_id": maker_id, "maker_name": maker_name}
            return None

        sem = asyncio.Semaphore(6)

        async def _wrapped(index: int, item: Dict[str, Any]) -> Optional[Dict[str, str]]:
            async with sem:
                return await _probe_one(index, item)

        results = await asyncio.gather(*[_wrapped(i, item) for i, item in enumerate(sliced, start=1)])
        for res in results:
            if res:
                return res
        return {"maker_id": "", "maker_name": ""}

    def _build_invalid_circle_query_hint(
        self,
        circle_query: str,
        *,
        local_candidates_count: int = 0,
        kikoeru_candidates_count: int = 0,
        dlsite_candidates_count: int = 0,
    ) -> str:
        if local_candidates_count or kikoeru_candidates_count or dlsite_candidates_count:
            return ""
        normalized_query = self.normalize_circle_name(circle_query)
        if not normalized_query:
            return ""
        return (
            "当前关键词更像作品关联名而不是社团名；"
            "如果这是翻译者名、汉化者名、配音名或角色名，"
            "DLsite 搜索会命中大量无关作品，无法建立有效社团目录。"
        )

    async def _collect_dlsite_circle_candidates(
        self,
        circle_query: str,
        maker_id: str = "",
        *,
        progress_callback: Optional[Callable[..., None]] = None,
        perf: Optional[CircleIndexPerfTracker] = None,
        load_reusable_members: Optional[Callable[[str], Awaitable[set[str]]]] = None,
        refresh_codes: Optional[Set[str]] = None,
        non_audio_codes: Optional[Set[str]] = None,
        unchecked_codes: Optional[Set[str]] = None,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        non_audio_codes = non_audio_codes if non_audio_codes is not None else set()
        unchecked_codes = unchecked_codes if unchecked_codes is not None else set()
        refresh_codes = refresh_codes or set()
        normalized_maker_id = str(maker_id or "").strip().upper()
        if not normalized_maker_id:
            normalized_query = self.normalize_circle_name(circle_query)
            db = SessionLocal()
            try:
                existing_catalog = self._find_catalog_by_normalized_name(db, normalized_query) if normalized_query else None
                if existing_catalog and re.match(r"^RG\d+$", str(existing_catalog.circle_id or "").strip(), re.IGNORECASE):
                    normalized_maker_id = str(existing_catalog.circle_id).strip().upper()
            finally:
                db.close()
        # P2：dlsite_summaries 取代旧的 dlsite_rjcodes —— 列表 HTML 解析出的 chip
        # 信息让 _classify_listing_summary_audio 在零外部 HTTP 的情况下就能把
        # manga/CG/RPG/视频类作品过滤掉。``is_probably_audio is None`` 的条目会在
        # fetch_candidate 中 fallback 到旧的 product/info/ajax 链路，行为完全兼容。
        dlsite_summaries: List[DLsiteWorkSummary] = []
        seen_rjcodes: Set[str] = set()
        # 只有直接来自 maker 主页的 RJ 码才是可信的，不需要二次校验社团名
        profile_rjcodes: Set[str] = set()
        source_mode = "keyword"
        failure_messages: List[str] = []
        keyword_rjcodes: List[str] = []
        keyword_failure_reason = ""
        keyword_maker_hits: List[Dict[str, str]] = []
        keyword_search_completed = False
        announce_rjcodes: List[str] = []
        announce_failure_reason = ""
        announce_maker_hits: List[Dict[str, str]] = []
        announce_search_completed = False
        maker_identity_source = "seed" if normalized_maker_id else ""

        def absorb_summary(summary: DLsiteWorkSummary, *, from_profile: bool) -> bool:
            workno = self.normalize_rjcode(summary.workno)
            if not workno or workno in seen_rjcodes:
                return False
            seen_rjcodes.add(workno)
            summary.workno = workno
            dlsite_summaries.append(summary)
            if from_profile:
                profile_rjcodes.add(workno)
            return True

        def absorb_rjcodes(rjcodes: List[str], *, from_profile: bool) -> int:
            added = 0
            for rj in rjcodes:
                normalized = self.normalize_rjcode(rj)
                if not normalized or normalized in seen_rjcodes:
                    continue
                if absorb_summary(DLsiteWorkSummary(workno=normalized), from_profile=from_profile):
                    added += 1
            return added

        # ★ profile_parse_status 用来区分两种"profile + announce 都返回 0"：
        #   - "empty"：DLsite 上 maker_id 真的没作品（多半是脏 maker_id），可以重置走关键字
        #   - "html_decode_failed" / "http_error"：抓取失败（典型现场是 brotlicffi 没装、
        #     代理被墙、临时 5xx），此时 **绝对不能** 重置 maker_id —— 否则下面
        #     fetch_candidate 的 maker_id 白名单失效，关键字搜索抓到的全站推荐位 RJ
        #     就会跨过过滤进入候选，导致"25 个作品的社团变 42 个候选"那种污染。
        profile_parse_status = "ok" if not normalized_maker_id else "skipped"

        if not normalized_maker_id:
            direct_maker_match = re.search(r"\b(RG\d+)\b", str(circle_query or ""), re.IGNORECASE)
            if direct_maker_match:
                normalized_maker_id = direct_maker_match.group(1).upper()
                maker_identity_source = "direct_query"
                source_mode = "direct_maker_id"

        if not normalized_maker_id:
            keyword_rjcodes, keyword_failure_reason, keyword_maker_hits = await self._search_dlsite_circle_works(circle_query)
            keyword_search_completed = True
            if keyword_failure_reason:
                failure_messages.append(keyword_failure_reason)
            keyword_identity = self._choose_dlsite_maker_identity(circle_query, keyword_maker_hits)
            if keyword_identity.get("maker_id"):
                normalized_maker_id = self._normalize_maker_id(keyword_identity["maker_id"])
                maker_identity_source = "keyword_search"
                source_mode = "keyword_identity"
                if progress_callback:
                    progress_callback(
                        42,
                        "已从 DLsite 作品搜索确认社团身份",
                        dlsite_maker_id=normalized_maker_id,
                        dlsite_maker_name=keyword_identity.get("maker_name") or "",
                        dlsite_identity_source=maker_identity_source,
                    )

        if not normalized_maker_id:
            announce_rjcodes, announce_failure_reason, announce_maker_hits = await self._search_dlsite_announce_works(circle_query)
            announce_search_completed = True
            if announce_failure_reason:
                failure_messages.append(announce_failure_reason)
            announce_identity = self._choose_dlsite_maker_identity(circle_query, announce_maker_hits)
            if announce_identity.get("maker_id"):
                normalized_maker_id = self._normalize_maker_id(announce_identity["maker_id"])
                maker_identity_source = "announce_search"
                source_mode = "announce_identity"
                if progress_callback:
                    progress_callback(
                        43,
                        "已从 DLsite 预告搜索确认社团身份",
                        dlsite_maker_id=normalized_maker_id,
                        dlsite_maker_name=announce_identity.get("maker_name") or "",
                        dlsite_identity_source=maker_identity_source,
                    )

        if (
            not normalized_maker_id
            and keyword_failure_reason
            and announce_failure_reason
            and not keyword_rjcodes
            and not announce_rjcodes
        ):
            raise ValueError("DLsite 社团搜索暂时不可用，无法验证社团身份，请稍后重试")

        if normalized_maker_id:
            try:
                profile_summaries, profile_parse_status = await self.dlsite_service.list_circle_work_summaries_by_maker(
                    normalized_maker_id, language="JPN"
                )
                if perf:
                    perf.inc("dlsite_summary_pages")
                source_mode = "maker_profile"
                for summary in profile_summaries:
                    absorb_summary(summary, from_profile=True)
                if progress_callback:
                    progress_callback(
                        44,
                        "已抓取 DLsite 社团主页原作与预告列表",
                        dlsite_profile_total=len(dlsite_summaries),
                        dlsite_maker_id=normalized_maker_id,
                        dlsite_source_mode=source_mode,
                        dlsite_failure_reason="",
                        dlsite_profile_parse_status=profile_parse_status,
                    )
            except Exception as exc:
                logger.warning("[社团补全] 按 maker_id 抓取 DLsite 社团主页失败 maker_id=%s", normalized_maker_id, exc_info=True)
                failure_messages.append(f"DLsite 社团主页抓取失败: {str(exc)}")
                profile_parse_status = "http_error"
                if progress_callback:
                    progress_callback(44, "DLsite 社团主页抓取失败，准备回退关键字搜索", dlsite_source_mode=source_mode, dlsite_failure_reason=" / ".join(failure_messages))

            maker_announce_rjcodes, maker_announce_failure = await self._list_dlsite_maker_announce_worknos(normalized_maker_id)
            if maker_announce_failure:
                failure_messages.append(maker_announce_failure)
            if maker_announce_rjcodes:
                added_count = absorb_rjcodes(maker_announce_rjcodes, from_profile=True)
                source_mode = f"{source_mode}+maker_announce"
                if progress_callback:
                    progress_callback(
                        45,
                        "已补充 DLsite maker 预告作品",
                        dlsite_maker_announce_total=len(maker_announce_rjcodes),
                        dlsite_maker_announce_added=added_count,
                        dlsite_profile_total=len(dlsite_summaries),
                        dlsite_maker_id=normalized_maker_id,
                        dlsite_source_mode=source_mode,
                        dlsite_failure_reason=" / ".join(failure_messages),
                    )

        if not dlsite_summaries:
            # ★ profile + maker_announce 都返回 0 时，需要区分两种本质不同的情况：
            #
            # (1) parse_status == "empty"：HTTP 都 200 + HTML 也是正常 DLsite 页面，但确实
            #     一个作品都没有。这种通常是 maker_id 脏了（典型现场：RG42470 的
            #     profile/options[0]/JPN 返回 200 但 0 作品，maker_announce 直接 404），
            #     继续保留 maker_id 会让 fetch_candidate 的 maker_id 白名单卡掉所有关键字
            #     候选，整个任务收 0。这种才主动重置 maker_id 退化到关键字模式。
            #
            # (2) parse_status == "html_decode_failed" / "http_error"：抓取失败，例如：
            #     - venv 缺 brotlicffi，DLsite 给 br 压缩响应 → response.text 是乱码
            #     - 代理被墙或临时 5xx
            #     这时 maker_id 大概率仍然有效，**保留它**！让下面 fetch_candidate 用
            #     maker_id 严格白名单卡过关键字搜索结果，避免全站推荐位 RJ 污染候选。
            should_reset_maker_id = bool(
                normalized_maker_id
                and profile_parse_status == "empty"
                and maker_identity_source not in {"keyword_search", "announce_search", "direct_query"}
            )
            if should_reset_maker_id:
                logger.warning(
                    "[社团补全] DLsite maker_id=%s profile 解析正常但作品列表为空（parse_status=%s），"
                    "疑似误识别，已重置为关键字模式，避免连锁误删关键字候选",
                    normalized_maker_id,
                    profile_parse_status,
                )
                failure_messages.append(
                    f"DLsite maker_id={normalized_maker_id} profile/announce 均 0 作品（HTML 健全），"
                    "已重置为关键字模式"
                )
                normalized_maker_id = ""
                if source_mode.startswith("maker_profile"):
                    source_mode = "keyword_after_stale_maker"
            elif normalized_maker_id:
                logger.warning(
                    "[社团补全] DLsite maker_id=%s profile/announce 抓取失败（parse_status=%s），"
                    "保留 maker_id 严格白名单走关键字 fallback，防止全站推荐位 RJ 污染候选；"
                    "若长期复现，请检查 backend venv 是否安装了 brotlicffi、HTTP 代理是否可达日本 IP",
                    normalized_maker_id,
                    profile_parse_status,
                )
                failure_messages.append(
                    f"DLsite maker_id={normalized_maker_id} profile 抓取失败（{profile_parse_status}），"
                    "保留 maker_id 白名单走关键字 fallback"
                )
                if source_mode.startswith("maker_profile"):
                    source_mode = "keyword_with_strict_maker"
            if not keyword_search_completed:
                keyword_rjcodes, keyword_failure_reason, keyword_maker_hits = await self._search_dlsite_circle_works(circle_query)
                keyword_search_completed = True
                if keyword_failure_reason:
                    failure_messages.append(keyword_failure_reason)
            absorb_rjcodes(keyword_rjcodes, from_profile=False)
            if announce_search_completed and normalized_maker_id:
                absorb_rjcodes(announce_rjcodes, from_profile=False)
            if progress_callback:
                progress_callback(
                    44,
                    "已回退关键字搜索 DLsite",
                    dlsite_profile_total=len(dlsite_summaries),
                    dlsite_source_mode=source_mode,
                    dlsite_failure_reason=" / ".join(failure_messages),
                )

        candidates: List[Dict[str, Any]] = []
        listing_types = {summary.workno: listing_audio_work_type(summary) for summary in dlsite_summaries}
        listing_excluded = {code for code, is_audio in listing_types.items() if is_audio is False}
        non_audio_codes.update(listing_excluded)
        pre_filtered_summaries = [summary for summary in dlsite_summaries if summary.workno not in listing_excluded]
        if perf:
            perf.inc("dlsite_summary_total_raw", len(dlsite_summaries))
            perf.inc("dlsite_listing_non_audio_excluded", len(listing_excluded))

        total_summaries = max(1, len(pre_filtered_summaries))
        semaphore = asyncio.Semaphore(10)
        reusable_members = (
            await load_reusable_members(normalized_maker_id)
            if load_reusable_members and normalized_maker_id and profile_rjcodes else set()
        )

        async def fetch_candidate(summary: DLsiteWorkSummary) -> Optional[Dict[str, Any]]:
            rjcode = summary.workno
            is_from_profile = rjcode in profile_rjcodes
            listing_label = summary.is_probably_audio  # True / False / None
            mixed_media = listing_may_have_mixed_media(summary)
            cached_audio = self._mixed_media_audio_cache.get(rjcode) if mixed_media and not force_refresh else None
            if cached_audio is False and listing_types[rjcode] is not True:
                non_audio_codes.add(rjcode)
                return None
            if (
                is_from_profile and rjcode in reusable_members
                and rjcode not in refresh_codes
                and (not mixed_media or cached_audio is True or listing_types[rjcode] is True)
                and self._normalize_maker_id(summary.maker_id) in {"", normalized_maker_id}
            ):
                if perf:
                    perf.inc("dlsite_listing_members_reused")
                return {
                    "rjcode": rjcode, "title": summary.title,
                    "maker_id": normalized_maker_id, "maker_name": summary.maker_name or circle_query,
                    "source": "dlsite", "_asmr_checked": True,
                }
            async with semaphore:
                product = await self._get_circle_candidate_product(
                    rjcode, refresh=force_refresh or rjcode in refresh_codes
                )
            if perf:
                perf.inc("dlsite_summary_light_verifications")
            official_type = self._circle_product_audio_type(product)
            fact = await self._circle_edition_candidate(product)
            if fact.get("work_type") == "MOV":
                official_type = True
            if product_may_have_mixed_media(product) and official_type is not None:
                self._mixed_media_audio_cache[rjcode] = official_type
            if official_type is False:
                non_audio_codes.add(rjcode)
                return None
            if listing_types[rjcode] is not True and official_type is not True:
                unchecked_codes.add(rjcode)
                return None
            image_main = product.get("image_main") if isinstance(product.get("image_main"), dict) else {}
            meta = {
                "work_name": product.get("work_name") or summary.title,
                "maker_id": product.get("maker_id") or summary.maker_id,
                "maker_name": product.get("maker_name") or summary.maker_name,
                "cover_url": image_main.get("url") or summary.cover_url,
                "price_text": product.get("price") or "",
                "release_date": product.get("regist_date") or summary.release_date,
            }

            candidate_maker_id = self._normalize_maker_id(meta.get("maker_id") or summary.maker_id)
            if normalized_maker_id:
                if is_from_profile:
                    if candidate_maker_id and candidate_maker_id != normalized_maker_id:
                        return None
                else:
                    # 关键字/预告来源启用 maker_id 白名单：已识别到 maker_id 时，
                    # 候选必须携带且必须等于该 maker_id，缺失也直接丢弃。
                    if not candidate_maker_id or candidate_maker_id != normalized_maker_id:
                        return None
            maker_name = str(meta.get("maker_name") or summary.maker_name or "").strip()
            if not is_from_profile:
                # 关键字/预告搜索来源：必须校验社团名，防止不相关社团作品混入。
                # 用双向宽松匹配，避免 query 比 maker_name 长（如 Kikoeru 把系列名
                # 拼进社团名，而 DLsite 上是裸社团名）时所有作品都被误删。
                # 注意：maker_name 为空时，如果继续放行会把无效 RJ（页面404/元数据残缺）
                # 伪装成当前社团，导致列表混入大量无关作品。
                if not maker_name:
                    return None
                if not self._circle_name_loose_match(circle_query, maker_name):
                    return None
            release_date = self._circle_product_release_date(product, rjcode)
            return {
                "rjcode": rjcode,
                "title": meta.get("work_name") or summary.title or "",
                "maker_id": meta.get("maker_id") or summary.maker_id or normalized_maker_id or "",
                "maker_name": maker_name or circle_query,
                "price_text": meta.get("price_text") or "",
                "release_date": release_date,
                "image_url": self._normalize_dlsite_cover_url(
                    meta.get("cover_url") or summary.cover_url,
                    rjcode,
                    is_unreleased=self._is_future_release_date(release_date or meta.get("release_date")),
                ),
                "source": "dlsite",
                "_asmr_checked": True,
                "_listing_label": listing_label,
                "_listing_reason": summary.classification_reason,
                "_edition_fact": fact,
            }

        completed = 0
        futures = [fetch_candidate(summary) for summary in pre_filtered_summaries]
        for future in asyncio.as_completed(futures):
            candidate = await future
            completed += 1
            if candidate:
                candidates.append(candidate)
            if progress_callback and (completed == total_summaries or completed % 10 == 0):
                progress_callback(
                    44 + int((completed / total_summaries) * 8),
                    f"解析 DLsite 社团作品 {completed}/{total_summaries}",
                    dlsite_profile_total=len(dlsite_summaries),
                    dlsite_candidates_count=len(candidates),
                    dlsite_source_mode=source_mode,
                    dlsite_failure_reason=" / ".join(failure_messages),
                )
        return candidates

    async def _collect_local_circle_candidates(self, circle_query: str) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(self._collect_local_circle_candidates_sync, circle_query)

    def _collect_local_circle_candidates_sync(self, circle_query: str) -> List[Dict[str, Any]]:
        normalized = self.normalize_circle_name(circle_query)
        db = SessionLocal()
        try:
            from sqlalchemy import or_ as sa_or, func as sa_func
            query = db.query(WorkMetadata).filter(WorkMetadata.maker_name.isnot(None))
            if normalized:
                sql_terms = self._build_circle_name_sql_terms(circle_query)
                query = query.filter(sa_or(*[
                    sa_func.lower(WorkMetadata.maker_name).like(f"%{term}%")
                    for term in sql_terms
                ]))
            rows = query.all()
            results = []
            for row in rows:
                maker_name = str(row.maker_name or "").strip()
                maker_id = str(row.maker_id or "").strip()
                if normalized and not self._circle_name_loose_match(circle_query, maker_name):
                    continue
                metadata = row.to_dict()
                if not self._metadata_looks_like_asmr_work(metadata):
                    continue
                results.append({
                    "rjcode": self.normalize_rjcode(row.rjcode),
                    "title": row.work_name,
                    "maker_id": maker_id,
                    "maker_name": maker_name,
                    "price_text": metadata.get("price_text") or "",
                    "image_url": self._normalize_dlsite_cover_url(
                        row.cover_url,
                        row.rjcode,
                        is_unreleased=self._is_future_release_date(metadata.get("release_date")),
                    ),
                    "source": "local",
                })
            return results
        finally:
            db.close()

    # 本地拥有态全量重建的后台 TTL（秒）。它不能再阻塞单社团索引入口；
    # 入口只负责派发后台刷新，当前社团拥有态在写入前用 ready 库存索引局部核对。
    _LOCAL_OWNED_SYNC_TTL_SECONDS: float = 30 * 60

    def _is_local_owned_index_fresh(self) -> bool:
        last = float(self._local_owned_sync_state.get("last_completed_at") or 0.0)
        if last <= 0.0:
            return False
        return (time.monotonic() - last) < self._LOCAL_OWNED_SYNC_TTL_SECONDS

    def _schedule_local_owned_index_refresh(self) -> Optional[asyncio.Task]:
        """派一个后台 sync_local_owned_index 任务，已有未完成任务则复用。"""
        if self._is_local_owned_index_fresh():
            return None
        existing = self._local_owned_sync_state.get("background_task")
        if existing and isinstance(existing, asyncio.Task) and not existing.done():
            return existing

        sync_state = self._local_owned_sync_state

        async def _runner() -> None:
            try:
                await self.sync_local_owned_index()
            except Exception:
                logger.warning("[社团补全] 后台 sync_local_owned_index 失败", exc_info=True)
            finally:
                # 自检：只在自己仍是当前注册的 task 时清空，避免误清掉后续新调度的 task。
                running_task = asyncio.current_task()
                if sync_state.get("background_task") is running_task:
                    sync_state["background_task"] = None

        try:
            task = asyncio.create_task(_runner(), name="circle-local-owned-sync")
        except RuntimeError:
            return None
        sync_state["background_task"] = task
        return task

    async def sync_local_owned_index(self) -> Dict[str, Any]:
        from .library_manager import get_library_manager

        def load_index_hits():
            db = SessionLocal()
            try:
                circle_rows = db.query(
                    CircleWork.canonical_rjcode,
                    CircleWork.display_rjcode,
                    CircleWork.linked_rjcodes,
                    CircleWork.is_bonus_work,
                ).all()
            finally:
                db.close()

            raw_candidate_rjcodes: set[str] = set()
            for row in circle_rows:
                raw_candidate_rjcodes.update({
                    self.normalize_rjcode(row.canonical_rjcode),
                    self.normalize_rjcode(row.display_rjcode),
                    *[self.normalize_rjcode(code) for code in list(row.linked_rjcodes or [])],
                })
            raw_candidate_rjcodes.discard("")
            bonus_rjcodes = self._load_bonus_rjcodes_for_owned_state(raw_candidate_rjcodes)

            candidate_rjcodes: set[str] = set()
            related_canonicals_by_rj: Dict[str, Set[str]] = defaultdict(set)
            for row in circle_rows:
                row_canonical = self.normalize_rjcode(row.canonical_rjcode)
                row_codes = self._owned_state_candidate_codes(row_canonical, {
                    "canonical_rjcode": row_canonical,
                    "display_rjcode": row.display_rjcode,
                    "linked_rjcodes": list(row.linked_rjcodes or []),
                    "is_bonus_work": bool(getattr(row, "is_bonus_work", False)),
                }, bonus_rjcodes)
                candidate_rjcodes.update(row_codes)
                if row_canonical:
                    for code in row_codes:
                        related_canonicals_by_rj[code].add(row_canonical)

            index_hits = get_library_manager().find_rj_in_ready_index(candidate_rjcodes)
            return index_hits, related_canonicals_by_rj

        index_hits, related_canonicals_by_rj = await asyncio.to_thread(load_index_hits)
        merged: Dict[str, Dict[str, Any]] = {}
        lock = asyncio.Lock()
        sem = asyncio.Semaphore(16)

        async def _resolve_and_merge(rjcode: str, hit: Dict[str, Any]) -> None:
            normalized_rj = self.normalize_rjcode(rjcode)
            if not normalized_rj:
                return
            async with sem:
                canonical_info = await self.resolve_canonical_rj(normalized_rj)
            canonical = self.normalize_rjcode(canonical_info.get("canonical_rjcode") or normalized_rj) or normalized_rj
            if normalized_rj in bonus_rjcodes:
                target_canonicals = set(related_canonicals_by_rj.get(normalized_rj, set()))
            else:
                target_canonicals = {canonical}
                target_canonicals.update(related_canonicals_by_rj.get(normalized_rj, set()))
                target_canonicals.update(related_canonicals_by_rj.get(canonical, set()))
            if not target_canonicals:
                target_canonicals.add(normalized_rj)
            async with lock:
                for target_canonical in sorted(code for code in target_canonicals if code):
                    bucket = merged.setdefault(target_canonical, {
                        "owned_rjcodes": set(),
                        "owned_paths": [],
                        "primary_folder_path": "",
                        "primary_library_id": "",
                        "folder_count": 0,
                        "folder_size": 0,
                        "file_count": 0,
                        "has_local_subtitles": False,
                        "subtitle_file_count": 0,
                        "subtitle_dir": "",
                    })
                    bucket["owned_rjcodes"].add(normalized_rj)
                    path = str(hit.get("path") or "").strip()
                    if path and path not in bucket["owned_paths"]:
                        bucket["owned_paths"].append(path)
                    if path and not bucket["primary_folder_path"]:
                        bucket["primary_folder_path"] = path
                    library_id = str(hit.get("library_id") or "").strip()
                    if library_id and not bucket["primary_library_id"]:
                        bucket["primary_library_id"] = library_id
                    bucket["folder_count"] += 1
                    bucket["folder_size"] += int(hit.get("size") or 0)
                    bucket["file_count"] += int(hit.get("file_count") or 0)
                    subtitle_count = int(hit.get("subtitle_file_count") or 0)
                    if bool(hit.get("local_subtitle_present")) or subtitle_count > 0:
                        bucket["has_local_subtitles"] = True
                        bucket["subtitle_file_count"] += subtitle_count
                        if hit.get("subtitle_dir") and not bucket["subtitle_dir"]:
                            bucket["subtitle_dir"] = str(hit.get("subtitle_dir") or "")

        merge_tasks = [
            _resolve_and_merge(rjcode, hit)
            for rjcode, hits in index_hits.items()
            for hit in hits
        ]
        if merge_tasks:
            await asyncio.gather(*merge_tasks)
        if not merged:
            logger.info("[社团补全] ready 库存索引无命中，清空本地拥有态快照")

        def write_owned_snapshot():
            db = SessionLocal()
            try:
                self._replace_local_owned_snapshot(db, merged)
                db.commit()
            except Exception:
                db.rollback()
                logger.warning("[社团补全] 重建本地拥有态失败", exc_info=True)
                raise
            finally:
                db.close()

        await asyncio.to_thread(write_owned_snapshot)
        # P8：记录完成时间戳，用于 TTL 判断"下一次索引是否还需要 await 全量同步"。
        self._local_owned_sync_state["last_completed_at"] = time.monotonic()
        await asyncio.to_thread(self.invalidate_completion_view_cache)
        return {"owned_count": len(merged)}

    @staticmethod
    def _replace_local_owned_snapshot(db, merged: Dict[str, Dict[str, Any]]) -> None:
        """同事务校准拥有态；未变化行保留原时间戳，不重复删除和插入。"""
        from sqlalchemy import or_, select
        from sqlalchemy.dialects.postgresql import insert

        table = LibraryOwnedWork.__table__
        fields = [column.name for column in table.c
                  if column.name not in {"canonical_rjcode", "created_at", "updated_at"}]
        existing = {
            row["canonical_rjcode"]: dict(row)
            for row in db.execute(select(table.c.canonical_rjcode, *[table.c[key] for key in fields])).mappings()
        }
        rows = []
        now = datetime.now()
        for canonical, info in sorted(merged.items()):
            row = {
                "canonical_rjcode": canonical,
                "owned_rjcodes": sorted(info["owned_rjcodes"]),
                "primary_folder_path": info["primary_folder_path"],
                "library_id": info["primary_library_id"],
                "folder_count": info["folder_count"],
                "folder_size": info["folder_size"],
                "file_count": info["file_count"],
                # 并发聚合的顺序不稳定，统一排序以免产生无意义更新。
                "owned_paths": sorted(info["owned_paths"]),
                "has_local_subtitles": bool(info["has_local_subtitles"]),
                "subtitle_file_count": int(info["subtitle_file_count"] or 0),
                "subtitle_dir": info["subtitle_dir"],
                "created_at": now,
                "updated_at": now,
            }
            previous = existing.get(canonical)
            if previous is None or any(previous[key] != row[key] for key in fields):
                rows.append(row)
        for start in range(0, len(rows), 500):
            batch = rows[start:start + 500]
            statement = insert(table).values(batch)
            db.execute(statement.on_conflict_do_update(
                index_elements=[table.c.canonical_rjcode],
                set_={key: statement.excluded[key] for key in [*fields, "updated_at"]},
                where=or_(*(table.c[key].is_distinct_from(statement.excluded[key]) for key in fields)),
            ))
        obsolete = sorted(existing.keys() - merged.keys())
        for start in range(0, len(obsolete), 500):
            db.execute(table.delete().where(table.c.canonical_rjcode.in_(obsolete[start:start + 500])))

    async def sync_owned_for_rj(self, rjcode: str, folder_path: str = "", library_id: str = "") -> None:
        """单 RJ 入库后增量同步本地拥有态索引。

        相对于早期实现，这里多做了两件事：

        1. **反向匹配 linked_rjcodes**：CircleWork 索引时算出来的 canonical 与
           入库时 `resolve_canonical_rj` 算出来的 canonical 可能因为 DLsite
           数据更新或解析逻辑差异而不一致，单写一条 `LibraryOwnedWork(canonical=A)`
           会让 LEFT JOIN 在另一个 canonical 上漏匹配。这里用 JSONB 精确包含查询
           兜底：只要 `CircleWork.linked_rjcodes` 含当前 RJ，就把这条 row 的
           `canonical_rjcode` 也写进 LibraryOwnedWork。

        2. **完成后通过 SSE 广播 `circle_owned_synced`**：让正在浏览社团补全
           页的前端可以秒级看到状态翻转，无需手动刷新。
        """
        normalized_rj = self.normalize_rjcode(rjcode)
        if not normalized_rj:
            return
        try:
            canonical_info = await self.resolve_canonical_rj(normalized_rj)
        except Exception:
            logger.warning(
                "[社团补全] sync_owned_for_rj canonical 解析失败 rj=%s，回退使用自身",
                normalized_rj,
                exc_info=True,
            )
            canonical_info = {}
        canonical = self.normalize_rjcode(
            (canonical_info or {}).get("canonical_rjcode") or normalized_rj
        ) or normalized_rj

        # 函数内部局部 import，与本文件其他位置（search_circles）一致，避免污染顶层 import。
        from sqlalchemy import or_ as sa_or

        affected_circle_ids: set[str] = set()
        target_canonicals: set[str] = set()
        reverse_match_count = 0
        state_changed = False
        from .library_manager import get_library_manager

        index_hits = get_library_manager().find_rj_in_ready_index(
            [normalized_rj, canonical],
            library_ids=[library_id] if library_id else None,
        )
        flat_hits = [hit for hits in index_hits.values() for hit in hits]
        primary_hit = next((hit for hit in flat_hits if str(hit.get("path") or "").strip() == folder_path), None)
        if primary_hit is None and flat_hits:
            primary_hit = flat_hits[0]
        hit_path = str((primary_hit or {}).get("path") or folder_path or "").strip()
        hit_library_id = str((primary_hit or {}).get("library_id") or library_id or "").strip()
        hit_size = int((primary_hit or {}).get("size") or 0)
        hit_file_count = int((primary_hit or {}).get("file_count") or 0)
        hit_subtitle_count = int((primary_hit or {}).get("subtitle_file_count") or 0)
        hit_subtitle_dir = str((primary_hit or {}).get("subtitle_dir") or "").strip()
        hit_has_subtitle = bool((primary_hit or {}).get("local_subtitle_present")) or hit_subtitle_count > 0

        db = SessionLocal()
        try:
            # === 反向匹配：找出所有 CircleWork 行，其 canonical 或 linked_rjcodes 关联到本次 RJ ===
            # JSONB 精确包含查询复用 GIN 索引，覆盖 canonical 不一致的边界。
            related_rows = (
                db.query(
                    CircleWork.canonical_rjcode.label("canonical_rjcode"),
                    CircleWork.display_rjcode.label("display_rjcode"),
                    CircleWork.is_bonus_work.label("is_bonus_work"),
                    CircleWork.circle_id.label("circle_id"),
                )
                .filter(
                    sa_or(
                        CircleWork.canonical_rjcode == canonical,
                        CircleWork.canonical_rjcode == normalized_rj,
                        CircleWork.display_rjcode == normalized_rj,
                        CircleWork.linked_rjcodes.contains([normalized_rj]),
                    )
                )
                .all()
            )
            reverse_match_count = len(related_rows)
            related_codes = {normalized_rj, canonical}
            for related in related_rows:
                related_codes.add(self.normalize_rjcode(related.canonical_rjcode))
                related_codes.add(self.normalize_rjcode(related.display_rjcode))
            related_codes.discard("")
            bonus_rjcodes = self._load_bonus_rjcodes_for_owned_state(related_codes)
            incoming_is_bonus = normalized_rj in bonus_rjcodes
            if not incoming_is_bonus:
                target_canonicals.add(canonical)
            for related in related_rows:
                related_canonical = self._owned_sync_row_target_canonical(
                    related,
                    normalized_rj,
                    incoming_is_bonus,
                    bonus_rjcodes,
                )
                if not related_canonical:
                    continue
                target_canonicals.add(related_canonical)
                related_circle_id = str(related.circle_id or "").strip()
                if related_circle_id:
                    affected_circle_ids.add(related_circle_id)

            # === 对每个 canonical upsert LibraryOwnedWork ===
            now_ts = datetime.now()
            for c in target_canonicals:
                row = db.query(LibraryOwnedWork).filter(LibraryOwnedWork.canonical_rjcode == c).first()
                owned_rjcodes = set(row.owned_rjcodes or []) if row else set()
                owned_rjcodes.add(normalized_rj)
                if row is None:
                    row = LibraryOwnedWork(canonical_rjcode=c)
                    db.add(row)
                row.owned_rjcodes = sorted(owned_rjcodes)
                row.primary_folder_path = hit_path or row.primary_folder_path
                row.library_id = hit_library_id or row.library_id
                row.folder_count = max(int(row.folder_count or 0), 1)
                if hit_size:
                    row.folder_size = max(int(row.folder_size or 0), hit_size)
                if hit_file_count:
                    row.file_count = max(int(row.file_count or 0), hit_file_count)
                owned_paths = list(row.owned_paths or [])
                if hit_path and hit_path not in owned_paths:
                    owned_paths.append(hit_path)
                row.owned_paths = owned_paths
                if hit_has_subtitle:
                    row.has_local_subtitles = True
                    row.subtitle_file_count = max(int(row.subtitle_file_count or 0), hit_subtitle_count)
                    row.subtitle_dir = hit_subtitle_dir or row.subtitle_dir
                if row in db.new or db.is_modified(row, include_collections=True):
                    row.updated_at = now_ts
                    state_changed = True
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("[社团补全] 增量更新拥有态失败 %s", normalized_rj, exc_info=True)
            return
        finally:
            db.close()

        if not state_changed:
            return
        logger.info(
            "[社团补全] 入库同步 rj=%s canonical=%s -> 写入 %d 个 canonical(反向匹配 %d 行)，影响社团=%s",
            normalized_rj,
            canonical,
            len(target_canonicals),
            reverse_match_count,
            ",".join(sorted(affected_circle_ids)) if affected_circle_ids else "<无>",
        )
        if affected_circle_ids:
            for affected_circle_id in affected_circle_ids:
                self.invalidate_completion_view_cache(affected_circle_id)
        else:
            self.invalidate_completion_view_cache()

        # === SSE 广播：通知前端"该 RJ 已入库，请刷新相关社团" ===
        # 不挂 NotificationInbox（不是真正的"通知"，只是数据变更信号），所以走轻量事件类型。
        # 任何异常都不能反向影响入库主流程。
        try:
            from .task_notification_service import _sse_broadcast

            _sse_broadcast({
                "type": "circle_owned_synced",
                "rjcode": normalized_rj,
                "canonicals": sorted(target_canonicals),
                "circle_ids": sorted(affected_circle_ids),
            })
        except Exception:
            logger.debug("[社团补全] SSE 广播失败 rj=%s", normalized_rj, exc_info=True)

    async def sync_subtitle_for_rj(
        self,
        rjcode: str,
        *,
        folder_path: str = "",
        library_id: str = "",
        subtitle_dir: str = "",
        subtitle_file_count: int = 0,
    ) -> None:
        normalized_rj = self.normalize_rjcode(rjcode)
        if not normalized_rj:
            return
        try:
            canonical_info = await self.resolve_canonical_rj(normalized_rj)
        except Exception:
            logger.warning("[社团补全] sync_subtitle_for_rj canonical 解析失败 rj=%s", normalized_rj, exc_info=True)
            canonical_info = {}
        canonical = self.normalize_rjcode((canonical_info or {}).get("canonical_rjcode") or normalized_rj) or normalized_rj

        from sqlalchemy import Text as sa_Text, cast as sa_cast, or_ as sa_or

        affected_circle_ids: set[str] = set()
        target_canonicals: set[str] = set()
        db = SessionLocal()
        try:
            json_pattern = f'%"{normalized_rj}"%'
            related_rows = (
                db.query(
                    CircleWork.canonical_rjcode.label("canonical_rjcode"),
                    CircleWork.display_rjcode.label("display_rjcode"),
                    CircleWork.is_bonus_work.label("is_bonus_work"),
                    CircleWork.circle_id.label("circle_id"),
                )
                .filter(
                    sa_or(
                        CircleWork.canonical_rjcode == canonical,
                        CircleWork.canonical_rjcode == normalized_rj,
                        CircleWork.display_rjcode == normalized_rj,
                        sa_cast(CircleWork.linked_rjcodes, sa_Text).like(json_pattern),
                    )
                )
                .all()
            )
            related_codes = {normalized_rj, canonical}
            for related in related_rows:
                related_codes.add(self.normalize_rjcode(related.canonical_rjcode))
                related_codes.add(self.normalize_rjcode(related.display_rjcode))
            related_codes.discard("")
            bonus_rjcodes = self._load_bonus_rjcodes_for_owned_state(related_codes)
            incoming_is_bonus = normalized_rj in bonus_rjcodes
            if not incoming_is_bonus:
                target_canonicals.add(canonical)
            for related in related_rows:
                related_canonical = self._owned_sync_row_target_canonical(
                    related,
                    normalized_rj,
                    incoming_is_bonus,
                    bonus_rjcodes,
                )
                if not related_canonical:
                    continue
                target_canonicals.add(related_canonical)
                related_circle_id = str(related.circle_id or "").strip()
                if related_circle_id:
                    affected_circle_ids.add(related_circle_id)

            now_ts = datetime.now()
            for c in target_canonicals:
                row = db.query(LibraryOwnedWork).filter(LibraryOwnedWork.canonical_rjcode == c).first()
                if row is None:
                    if not folder_path:
                        continue
                    row = LibraryOwnedWork(canonical_rjcode=c)
                    db.add(row)
                owned_rjcodes = set(row.owned_rjcodes or [])
                owned_rjcodes.add(normalized_rj)
                row.owned_rjcodes = sorted(code for code in owned_rjcodes if code)
                row.primary_folder_path = folder_path or row.primary_folder_path
                row.library_id = library_id or row.library_id
                row.folder_count = max(int(row.folder_count or 0), 1)
                owned_paths = list(row.owned_paths or [])
                if folder_path and folder_path not in owned_paths:
                    owned_paths.append(folder_path)
                row.owned_paths = owned_paths
                row.has_local_subtitles = True
                row.subtitle_file_count = max(int(row.subtitle_file_count or 0), int(subtitle_file_count or 0), 1)
                row.subtitle_dir = subtitle_dir or row.subtitle_dir
                row.updated_at = now_ts
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("[社团补全] 增量更新字幕态失败 rj=%s", normalized_rj, exc_info=True)
            return
        finally:
            db.close()

        if affected_circle_ids:
            for affected_circle_id in affected_circle_ids:
                self.invalidate_completion_view_cache(affected_circle_id)
        else:
            self.invalidate_completion_view_cache()
        try:
            from .task_notification_service import _sse_broadcast

            _sse_broadcast({
                "type": "circle_subtitle_synced",
                "rjcode": normalized_rj,
                "canonicals": sorted(target_canonicals),
                "circle_ids": sorted(affected_circle_ids),
                "subtitle_file_count": int(subtitle_file_count or 0),
                "subtitle_dir": subtitle_dir,
            })
        except Exception:
            logger.debug("[社团补全] 字幕 SSE 广播失败 rj=%s", normalized_rj, exc_info=True)

    def _confirmed_bonus_rjcodes(
        self,
        db: Any,
        rjcodes: Any,
        *,
        circle_id: str = "",
    ) -> Set[str]:
        normalized_codes = {
            normalized
            for normalized in (self.normalize_rjcode(code) for code in rjcodes)
            if normalized
        }
        if not normalized_codes:
            return set()
        linked_query = (
            db.query(WorkCanonicalLink.linked_rjcode)
            .filter(
                WorkCanonicalLink.evidence_status == "verified",
                WorkCanonicalLink.link_type == "bonus",
                WorkCanonicalLink.linked_rjcode.in_(normalized_codes),
            )
        )
        hit_query = db.query(DLsiteBonusProbeHitIndex.bonus_rjcode).filter(
            DLsiteBonusProbeHitIndex.bonus_rjcode.in_(normalized_codes),
        )
        if circle_id:
            hit_query = hit_query.filter(DLsiteBonusProbeHitIndex.circle_id.in_(("", circle_id)))
        metadata_query = db.query(WorkMetadata.rjcode).filter(
            WorkMetadata.rjcode.in_(normalized_codes),
            WorkMetadata.is_bonus_work.is_(True),
        )
        # 作品身份独立于挂载关系；已有的正向证据不应被本轮来源缺漏覆盖。
        confirmed = {
            normalized
            for (value,) in linked_query.union(hit_query, metadata_query).all()
            for normalized in [self.normalize_rjcode(value)]
            if normalized
        }
        # ASMR 来源的图片差分可能没有 work_metadata，也还没有父子关联。
        # 作品自身的官方结构化探测结果足以判定特典，不能等挂载成功才显示标识。
        # 复用缓存读取的当前分类规则，避免历史布尔值或缺失下载数造成误判。
        probe_service = get_dlsite_bonus_probe_service()
        pending_codes = sorted(normalized_codes - confirmed)
        for offset in range(0, len(pending_codes), 1000):
            cached_rows = db.query(DLsiteBonusProbeCache).filter(
                DLsiteBonusProbeCache.rjcode.in_(pending_codes[offset:offset + 1000]),
            ).all()
            for row in cached_rows:
                feature = probe_service._feature_from_cache_row(row)
                if feature.is_hidden_bonus_audio:
                    confirmed.add(feature.workno)
        return confirmed

    def _load_bonus_rjcodes_for_owned_state(self, rjcodes: Set[str]) -> Set[str]:
        db = SessionLocal()
        try:
            return self._confirmed_bonus_rjcodes(db, rjcodes)
        finally:
            db.close()

    def _owned_state_candidate_codes(
        self,
        canonical: str,
        item: Dict[str, Any],
        bonus_rjcodes: Set[str],
    ) -> Set[str]:
        own_codes = {
            self.normalize_rjcode(canonical),
            self.normalize_rjcode(item.get("canonical_rjcode")),
            self.normalize_rjcode(item.get("display_rjcode")),
            self.normalize_rjcode(item.get("rjcode")),
        }
        own_codes.discard("")
        canonical_code = self.normalize_rjcode(canonical) or self.normalize_rjcode(item.get("canonical_rjcode"))
        if bool(item.get("is_bonus_work")) or canonical_code in bonus_rjcodes:
            return {canonical_code} if canonical_code else set()

        candidates = {
            *own_codes,
            self.normalize_rjcode(item.get("asmr_available_rjcode")),
            *[self.normalize_rjcode(code) for code in list(item.get("linked_rjcodes") or [])],
            *[self.normalize_rjcode(code) for code in list(item.get("kikoeru_found_rjcodes") or [])],
            *[self.normalize_rjcode(code) for code in list(item.get("owned_lookup_rjcodes") or [])],
        }
        candidates.discard("")
        return candidates - bonus_rjcodes

    def _inventory_owned_link_candidates(self, linked_map: Dict[str, Any]) -> List[str]:
        """提取只用于库存精确命中的关联 RJ，不提升为 canonical 已验证关系。"""
        candidates: List[str] = []
        for raw_rjcode, linked_work in dict(linked_map or {}).items():
            normalized = self.normalize_rjcode(raw_rjcode)
            if not normalized:
                continue
            evidence_status = str(
                getattr(linked_work, "evidence_status", "") or ""
            ).strip().lower()
            evidence_source = str(
                getattr(linked_work, "evidence_source", "") or ""
            ).strip().lower()
            work_type = str(
                getattr(linked_work, "work_type", "") or ""
            ).strip().lower()
            is_inventory_candidate = evidence_status == "verified" or (
                evidence_source == "translation_info"
                and work_type in {"translation", "child_translation"}
            )
            if work_type != "bonus" and is_inventory_candidate and normalized not in candidates:
                candidates.append(normalized)
        return candidates

    def _collect_cached_maker_candidates(self, maker_id: str) -> List[Dict[str, Any]]:
        """回补 DLsite maker 列表接口漏掉、但商品元数据已验证缓存的作品。

        DLsite 社团页在部分网络/地区响应中只返回少量作品；缓存表里的 maker_id
        是商品页实测值，先作为候选重新走后续 canonical、音声和身份校验。
        """
        normalized_maker_id = self._normalize_maker_id(maker_id)
        if not normalized_maker_id:
            return []
        db = SessionLocal()
        try:
            rows = (
                db.query(WorkMetadata)
                .filter(WorkMetadata.maker_id == normalized_maker_id)
                .all()
            )
            return [
                {
                    "rjcode": self.normalize_rjcode(row.rjcode),
                    "title": str(row.work_name or "").strip(),
                    "maker_id": normalized_maker_id,
                    "maker_name": str(row.maker_name or "").strip(),
                    "price_text": str(row.price_text or "").strip(),
                    "image_url": str(row.cover_url or "").strip(),
                    "source": "dlsite_cached_maker",
                }
                for row in rows
                if self.normalize_rjcode(row.rjcode)
            ]
        finally:
            db.close()

    async def _collect_archived_circle_candidates(
        self, maker_id: str, known_rjcodes: set[str],
        *, non_audio_codes: Optional[Set[str]] = None,
    ) -> tuple[List[Dict[str, Any]], Optional[Dict[str, Dict]]]:
        """从资源目录发现停售候选，最终收录仍以官方商品身份和类型为准。"""
        maker_id = self._normalize_maker_id(maker_id)
        if not maker_id:
            return [], None
        try:
            catalog = await self.asmr_service.fetch_circle_work_catalog(maker_id)
        except Exception:
            logger.warning("[社团补全] 社团历史作品目录读取失败 maker=%s", maker_id, exc_info=True)
            return [], None
        if catalog is None:
            return [], None
        codes = [code for code in catalog
                 if code not in known_rjcodes and self.normalize_rjcode(code) == code]

        async def classify(rjcode, product, *, allow_implicit_workno=False):
            maker = product.get("maker") if isinstance(product.get("maker"), dict) else {}
            product_maker_id = self._normalize_maker_id(product.get("maker_id") or maker.get("id"))
            workno = self.normalize_rjcode(product.get("workno") or (rjcode if allow_implicit_workno else ""))
            if product_maker_id != maker_id or workno != rjcode:
                return None
            audio_type = self._circle_product_audio_type(product)
            fact = await self._circle_edition_candidate(product)
            if fact.get("work_type") == "MOV":
                audio_type = True
            if audio_type is False and non_audio_codes is not None:
                non_audio_codes.add(rjcode)
            if audio_type is not True:
                return None
            return {
                "rjcode": rjcode,
                "title": product.get("work_name") or "",
                "maker_id": maker_id,
                "maker_name": product.get("maker_name") or maker.get("name") or "",
                "release_date": self._circle_product_release_date({**product, "workno": workno}, rjcode),
                "source": "dlsite",
                "_asmr_checked": True,
                "_edition_fact": fact,
            }

        semaphore = asyncio.Semaphore(10)

        async def verify(rjcode):
            async with semaphore:
                return await classify(rjcode, await self._get_circle_candidate_product(rjcode))

        # 新社团没有本地 metadata 缓存时，历史目录可能包含大量停售作品。
        # 逐个 get_product_info 会为每个 RJ 走完整 product 页面链路，几十个作品就会
        # 变成分钟级；product/info/ajax 支持批量查询，直接拿结构化字段完成同样的
        # maker / workno / 音声类型校验。小目录保留旧路径，兼容已有单 RJ mock 和异常回退。
        bulk_reader = getattr(self.dlsite_service, "_fetch_product_info_ajax_payloads", None)
        if len(codes) >= 10 and callable(bulk_reader):
            try:
                payloads = {}
                for start in range(0, len(codes), 500):
                    batch = await bulk_reader(codes[start:start + 500])
                    if batch is None:
                        payloads = None
                        break
                    if isinstance(batch, dict):
                        payloads.update(batch)
            except Exception:
                logger.warning("[社团补全] 历史候选批量官方校验失败 maker=%s", maker_id, exc_info=True)
                payloads = None
            if payloads is None:
                return [], catalog
            candidates = []
            mixed_codes = []
            for rjcode in codes:
                product = payloads.get(rjcode)
                if not isinstance(product, dict):
                    continue
                product_workno = self.normalize_rjcode(product.get("workno") or rjcode)
                maker = product.get("maker") if isinstance(product.get("maker"), dict) else {}
                product_maker_id = self._normalize_maker_id(product.get("maker_id") or maker.get("id"))
                if product_maker_id != maker_id or product_workno != rjcode:
                    continue
                if product.get("work_type") == "MOV" or (
                        product_may_have_mixed_media(product) and self._circle_product_audio_type(product) is None):
                    mixed_codes.append(rjcode)
                elif candidate := await classify(rjcode, product, allow_implicit_workno=True):
                    candidates.append(candidate)
            candidates.extend(item for item in await asyncio.gather(*(verify(code) for code in mixed_codes)) if item)
            return candidates, catalog

        candidates = await asyncio.gather(*(verify(code) for code in codes))
        return [item for item in candidates if item is not None], catalog

    def _owned_sync_row_target_canonical(
        self,
        related: Any,
        normalized_rj: str,
        incoming_is_bonus: bool,
        bonus_rjcodes: Set[str],
    ) -> str:
        related_canonical = self.normalize_rjcode(related.canonical_rjcode)
        related_display = self.normalize_rjcode(related.display_rjcode)
        related_is_bonus = (
            bool(related.is_bonus_work)
            or related_canonical in bonus_rjcodes
            or related_display in bonus_rjcodes
        )
        if incoming_is_bonus:
            return related_canonical if normalized_rj in {related_canonical, related_display} else ""
        return "" if related_is_bonus else related_canonical

    def _apply_library_index_owned_state_to_items(self, items_by_canonical: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        if not items_by_canonical:
            return {"owned_count": 0, "subtitle_count": 0, "hit_count": 0, "ready_index_available": False}
        from .library_manager import get_library_manager

        library_manager = get_library_manager()
        try:
            ready_index_available = bool(library_manager.has_ready_index())
        except Exception:
            logger.debug("[社团补全] 判断 ready 库存索引失败，本次不改写本地拥有态", exc_info=True)
            ready_index_available = False
        if not ready_index_available:
            return {"owned_count": 0, "subtitle_count": 0, "hit_count": 0, "ready_index_available": False}

        raw_lookup_codes: set[str] = set()
        for canonical, item in items_by_canonical.items():
            raw_lookup_codes.update({
                self.normalize_rjcode(canonical),
                self.normalize_rjcode(item.get("canonical_rjcode")),
                self.normalize_rjcode(item.get("display_rjcode")),
                self.normalize_rjcode(item.get("rjcode")),
                self.normalize_rjcode(item.get("asmr_available_rjcode")),
                *[self.normalize_rjcode(code) for code in list(item.get("linked_rjcodes") or [])],
                *[self.normalize_rjcode(code) for code in list(item.get("kikoeru_found_rjcodes") or [])],
                *[self.normalize_rjcode(code) for code in list(item.get("owned_lookup_rjcodes") or [])],
            })
        raw_lookup_codes.discard("")
        bonus_rjcodes = self._load_bonus_rjcodes_for_owned_state(raw_lookup_codes)

        lookup_codes: set[str] = set()
        canonical_members: Dict[str, set[str]] = {}
        for canonical, item in items_by_canonical.items():
            members = self._owned_state_candidate_codes(canonical, item, bonus_rjcodes)
            canonical_members[canonical] = members
            lookup_codes.update(members)
        index_hits = library_manager.find_rj_in_ready_index(lookup_codes)
        owned_count = 0
        subtitle_count = 0
        hit_count = 0
        for canonical, item in items_by_canonical.items():
            members = canonical_members.get(canonical) or set()
            hits = [
                hit
                for code in members
                for hit in list(index_hits.get(code) or [])
            ]
            if not hits:
                item["has_kikoeru"] = False
                item["kikoeru_found_rjcodes"] = []
                item["kikoeru_subtitle_rjcodes"] = []
                item["local_owned"] = False
                item["local_subtitle_present"] = False
                item["local_folder_size"] = 0
                item["local_file_count"] = 0
                item["subtitle_file_count"] = 0
                item["subtitle_dir"] = ""
                item["owned_paths"] = []
                item["primary_library_id"] = ""
                item["source_flags"].discard("kikoeru") if isinstance(item.get("source_flags"), set) else None
                continue
            hit_count += len(hits)
            found_rjcodes: list[str] = []
            owned_paths: list[str] = []
            primary_library_id = ""
            folder_size = 0
            file_count = 0
            local_subtitle_present = False
            subtitle_file_count = 0
            subtitle_dir = ""
            for hit in hits:
                for code in [hit.get("matched_rjcode"), hit.get("rjcode")]:
                    normalized = self.normalize_rjcode(code)
                    if normalized and normalized not in found_rjcodes:
                        found_rjcodes.append(normalized)
                path = str(hit.get("path") or "").strip()
                if path and path not in owned_paths:
                    owned_paths.append(path)
                if not primary_library_id:
                    primary_library_id = str(hit.get("library_id") or "").strip()
                folder_size += int(hit.get("size") or 0)
                file_count += int(hit.get("file_count") or 0)
                current_subtitle_count = int(hit.get("subtitle_file_count") or 0)
                if bool(hit.get("local_subtitle_present")) or current_subtitle_count > 0:
                    local_subtitle_present = True
                    subtitle_file_count += current_subtitle_count
                    if hit.get("subtitle_dir") and not subtitle_dir:
                        subtitle_dir = str(hit.get("subtitle_dir") or "")
            item["has_kikoeru"] = True
            item["kikoeru_found_rjcodes"] = found_rjcodes
            item["kikoeru_subtitle_rjcodes"] = found_rjcodes if local_subtitle_present else []
            item["local_owned"] = True
            item["local_subtitle_present"] = local_subtitle_present
            item["local_folder_size"] = folder_size
            item["local_file_count"] = file_count
            item["subtitle_file_count"] = subtitle_file_count
            item["subtitle_dir"] = subtitle_dir
            item["owned_paths"] = owned_paths
            item["primary_library_id"] = primary_library_id
            if isinstance(item.get("source_flags"), set):
                item["source_flags"].add("kikoeru")
            owned_count += 1
            if local_subtitle_present:
                subtitle_count += 1
        return {
            "owned_count": owned_count,
            "subtitle_count": subtitle_count,
            "hit_count": hit_count,
            "ready_index_available": True,
        }

    def _upsert_library_owned_rows_from_items(
        self,
        db,
        items_by_canonical: Dict[str, Dict[str, Any]],
        *,
        prune_unmatched: bool = False,
    ) -> int:
        """把当前索引批次已通过库存索引确认的本地拥有态写入快照表。"""
        written = 0
        now_ts = datetime.now()
        for canonical, item in items_by_canonical.items():
            normalized_canonical = self.normalize_rjcode(canonical)
            if not normalized_canonical:
                continue
            row = db.query(LibraryOwnedWork).filter(
                LibraryOwnedWork.canonical_rjcode == normalized_canonical
            ).first()
            if not item.get("local_owned"):
                if prune_unmatched and row is not None:
                    db.delete(row)
                    written += 1
                continue
            owned_paths = [
                str(path or "").strip()
                for path in list(item.get("owned_paths") or [])
                if str(path or "").strip()
            ]
            owned_rjcodes = {
                *[self.normalize_rjcode(code) for code in list(item.get("kikoeru_found_rjcodes") or [])],
            }
            owned_rjcodes.discard("")
            if row is None:
                row = LibraryOwnedWork(canonical_rjcode=normalized_canonical)
                db.add(row)
            row.owned_rjcodes = sorted(owned_rjcodes)
            row.primary_folder_path = owned_paths[0] if owned_paths else ""
            row.library_id = str(item.get("primary_library_id") or "").strip()
            row.folder_count = max(len(owned_paths), 1)
            row.folder_size = int(item.get("local_folder_size") or 0)
            row.file_count = int(item.get("local_file_count") or 0)
            row.owned_paths = owned_paths
            row.has_local_subtitles = bool(item.get("local_subtitle_present"))
            row.subtitle_file_count = int(item.get("subtitle_file_count") or 0)
            row.subtitle_dir = str(item.get("subtitle_dir") or "").strip()
            row.updated_at = now_ts
            written += 1
        return written

    def _schedule_circle_cover_cache(
        self,
        circle_id: str,
        cover_pairs: List[Tuple[str, str]],
        thumb_pairs: List[Tuple[str, str]],
        *,
        bonus_codes: Optional[List[str]] = None,
    ) -> Optional[asyncio.Task]:
        """把封面下载挪到后台。同 circle_id 同时只跑一个任务；上次还没完成时复用现有 Task。

        返回新建（或已有）的后台任务对象，方便测试 / 调试 await。主流程不应 await。
        """
        if not cover_pairs and not thumb_pairs and not bonus_codes:
            return None

        existing = self._cover_cache_tasks.get(circle_id)
        if existing and not existing.done():
            logger.debug("[社团补全] circle_id=%s 已有封面缓存后台任务，跳过新建", circle_id)
            return existing

        image_cache_service = get_circle_image_cache_service()
        # 只跟踪特典的确定性结论，避免为整个社团的普通作品重复 stat 文件。
        def cover_state():
            return image_cache_service.cover_facts(bonus_codes) if bonus_codes else {}

        async def _runner() -> None:
            previous_cover_state = await asyncio.to_thread(cover_state)
            try:
                # 隐藏特典没有可靠的图片 URL。复用按需下载的完整候选验证，
                # 404 穷尽才标无图，网络异常仍保持未知；限制为四个后台 worker。
                pending_bonus_codes = iter(
                    code for code in bonus_codes or [] if previous_cover_state.get(code) is None
                )

                async def cache_bonus_worker() -> None:
                    for code in pending_bonus_codes:
                        await image_cache_service.ensure_local_for_filename(f"{code}.jpg", log_failure=False)
                        if image_cache_service.cover_facts([code]).get(code) is not True:
                            await image_cache_service.ensure_local_for_filename(f"{code}_sam.jpg", log_failure=False)

                if bonus_codes:
                    await asyncio.gather(*(cache_bonus_worker() for _ in range(min(4, len(bonus_codes)))))
                if cover_pairs:
                    results = await image_cache_service.download_many(cover_pairs)
                if thumb_pairs:
                    results = await image_cache_service.download_many(thumb_pairs, variant="list")
            except Exception:
                logger.warning("[社团补全] 后台封面缓存失败 circle_id=%s", circle_id, exc_info=True)
            finally:
                # 任务结束后从字典清除，避免长期占用内存
                self._cover_cache_tasks.pop(circle_id, None)
                # 网络异常/短冷却没有新结论，不反复清空整社团的分页缓存。
                if bonus_codes:
                    await asyncio.to_thread(self._persist_bonus_cover_facts, bonus_codes, image_cache_service)

        try:
            task = asyncio.create_task(_runner(), name=f"circle-cover-cache:{circle_id}")
        except RuntimeError:
            # 没运行中的 event loop（极少出现：测试场景 / 同步 caller）→ 静默放弃后台化，
            # 不阻塞主流程。
            logger.debug("[社团补全] 当前无运行中的 event loop，跳过封面缓存后台化 circle_id=%s", circle_id)
            return None
        self._cover_cache_tasks[circle_id] = task
        return task

    def _persist_bonus_cover_facts(self, codes, cache):
        from sqlalchemy.dialects.postgresql import insert
        from ..models.database import CircleCompletionCoverFact
        checked_at = get_local_now()
        values = []
        for code in sorted(set(codes)):
            statuses = ["available" if cache.has_local(code, variant=variant) else
                        "missing" if cache.has_known_missing(code, variant=variant) else "unknown"
                        for variant in ("card", "list")]
            conclusion = ("available" if "available" in statuses else
                          "missing" if statuses == ["missing", "missing"] else "unknown")
            values.append(dict(rjcode=code, card_status=statuses[0], list_status=statuses[1],
                               conclusion=conclusion, pending=conclusion == "unknown", checked_at=checked_at))
        if values:
            # 单条语句先拿全批封面行锁，再由语句级触发器更新社团控制行。
            statement = insert(CircleCompletionCoverFact).values(values)
            with SessionLocal.begin() as db:
                db.execute(statement.on_conflict_do_update(index_elements=["rjcode"],
                    set_={key: statement.excluded[key] for key in values[0] if key != "rjcode"}))

    def invalidate_completion_cover_cache(self, rjcode):
        """只有已登记特典的业务封面结论需要更新；普通图片不改变展示 revision。"""
        from ..models.database import CircleCompletionCoverFact
        code = self.normalize_rjcode(rjcode)
        with SessionLocal() as db:
            tracked = db.get(CircleCompletionCoverFact, code)
        if tracked:
            self._persist_bonus_cover_facts([code], get_circle_image_cache_service())

    def _schedule_completion_bonus_covers(self, circle_id, state):
        """只在后台验证尚无结论的特典，列表读路径不访问单张图片。"""
        candidates = state.get("bonus_cover_candidates") or []
        codes = list(dict.fromkeys(
            self.normalize_rjcode(item.get("display_rjcode")) for item in candidates
        ))
        if codes:
            self._schedule_circle_cover_cache(circle_id, [], [], bonus_codes=[code for code in codes if code])

    def _schedule_view_cover_cache(
        self,
        circle_id: str,
        items: Iterable[Dict[str, Any]],
        image_cache_service: Any,
    ) -> Optional[asyncio.Task]:
        """浏览社团详情时补齐原作和特典封面本地缓存。

        索引阶段可能因为代理/CDN 抖动下载失败；如果只在索引阶段缓存，
        这些封面之后会一直依赖公网 URL。浏览阶段重新派发缺失缓存任务，
        下载成功后后续请求只命中 ``/api/circle-completion/cover``。
        """
        cover_pairs: List[Tuple[str, str]] = []
        thumb_pairs: List[Tuple[str, str]] = []
        seen: Set[Tuple[str, str]] = set()
        bonus_codes: List[str] = []

        def add_item(item: Any) -> None:
            if not isinstance(item, dict):
                return
            if item.get("is_bonus_work"):
                code = self.normalize_rjcode(item.get("display_rjcode") or item.get("canonical_rjcode"))
                if not code or (code, "bonus") in seen:
                    return
                seen.add((code, "bonus"))
                if image_cache_service.has_local(code) or image_cache_service.has_local(code, variant="list"):
                    return
                if image_cache_service.has_known_missing(code) and image_cache_service.has_known_missing(code, variant="list"):
                    return
                bonus_codes.append(code)
                return
            if item.get("cover_available") is False:
                return
            remote_url = str(item.get("remote_image_url") or "").strip()
            if not remote_url.startswith(("http://", "https://")):
                return
            display_rjcode = self.normalize_rjcode(
                item.get("display_rjcode") or item.get("canonical_rjcode")
            )
            cache_rjcode = image_cache_service.cache_rjcode_for_url(remote_url, display_rjcode)
            if not cache_rjcode:
                return
            key = (cache_rjcode, remote_url)
            if key in seen:
                return
            seen.add(key)
            if not image_cache_service.has_local(cache_rjcode) and not image_cache_service.has_known_missing(cache_rjcode):
                cover_pairs.append(key)
            thumb_url = self._normalize_dlsite_thumb_url(
                remote_url,
                display_rjcode or cache_rjcode,
                is_unreleased=self._is_future_release_date(item.get("release_date")),
            )
            if (
                thumb_url.startswith(("http://", "https://"))
                and not image_cache_service.has_local(cache_rjcode, variant="list")
                and not image_cache_service.has_known_missing(cache_rjcode, variant="list")
            ):
                thumb_pairs.append((cache_rjcode, thumb_url))

        def walk(item: Any) -> None:
            if not isinstance(item, dict):
                return
            add_item(item)
            for bonus in item.get("bonus_works") or []:
                walk(bonus)

        for item in items or []:
            walk(item)
        return self._schedule_circle_cover_cache(circle_id, cover_pairs, thumb_pairs, bonus_codes=bonus_codes)

    def _schedule_page_cover_alias_restores(self, circle_id, items):
        """只为当前页排入历史别名迁移，响应路径不访问图片文件。"""
        image_cache_service = get_circle_image_cache_service()
        for item in items:
            for member in self._completion_group_members(item):
                target = image_cache_service.cache_rjcode_for_url(
                    member.get("remote_image_url"), member.get("display_rjcode"),
                )
                self._queue_circle_cover_alias_restore(
                    circle_id, image_cache_service, target, member.get("display_rjcode"),
                    check_legacy=False,
                )

    def _queue_circle_cover_alias_restore(
        self,
        circle_id: str,
        image_cache_service: Any,
        target_rjcode: Any,
        legacy_rjcode: Any,
        *,
        check_legacy: bool = True,
    ) -> Optional[asyncio.Task]:
        """后台补建历史 display RJ 封面别名，不阻塞社团浏览读路径。"""

        target = image_cache_service.normalize_rjcode(target_rjcode)
        legacy = image_cache_service.normalize_rjcode(legacy_rjcode)
        if not target or not legacy or target == legacy:
            return None
        # 大多数作品不存在旧错名缓存；先做廉价 stat，避免为每行创建空任务。
        if check_legacy and not (
            image_cache_service.has_local(legacy)
            or image_cache_service.has_local(legacy, variant="list")
        ):
            return None

        scope = str(circle_id or target).strip() or target
        pending = self._cover_alias_restore_pending.setdefault(scope, set())
        pending.add((target, legacy))
        existing = self._cover_alias_restore_tasks.get(scope)
        if existing and not existing.done():
            return existing

        async def _runner() -> None:
            try:
                while True:
                    pairs = self._cover_alias_restore_pending.pop(scope, set())
                    if not pairs:
                        return
                    for target_code, legacy_code in pairs:
                        # restore_from_legacy_alias 是流式磁盘复制；移到线程池避免阻塞
                        # FastAPI 事件循环和 SSE。
                        await asyncio.to_thread(
                            image_cache_service.restore_from_legacy_alias,
                            target_code,
                            [legacy_code],
                        )
                        await asyncio.to_thread(
                            image_cache_service.restore_from_legacy_alias,
                            target_code,
                            [legacy_code],
                            variant="list",
                        )
            except Exception:
                logger.warning(
                    "[社团补全] 修复历史封面缓存别名失败 circle_id=%s",
                    scope,
                    exc_info=True,
                )
            finally:
                current = asyncio.current_task()
                if self._cover_alias_restore_tasks.get(scope) is current:
                    self._cover_alias_restore_tasks.pop(scope, None)
                self._cover_alias_restore_pending.pop(scope, None)

        try:
            task = asyncio.create_task(_runner(), name=f"circle-cover-alias-restore:{scope}")
        except RuntimeError:
            logger.debug(
                "[社团补全] 当前无运行事件循环，跳过历史封面别名修复 circle_id=%s",
                scope,
            )
            return None
        self._cover_alias_restore_tasks[scope] = task
        return task

    def _schedule_circle_bonus_refresh(
        self,
        circle_id: str,
        bonus_lookup_rjcodes: List[str],
        *,
        force: bool = False,
    ) -> Optional[asyncio.Task]:
        """把 bonus 字段补刷挪到后台，保留 ``_refresh_circle_bonus_fields`` 同步版本给
        ``refresh_circle_works`` 这种"选中作品刷新"路径使用（用户主动触发，期望立即看到结果）。
        """
        if not bonus_lookup_rjcodes:
            return None
        existing = self._bonus_refresh_tasks.get(circle_id)
        if existing and not existing.done():
            logger.debug("[社团补全] circle_id=%s 已有 bonus 后台任务，跳过新建", circle_id)
            return existing

        async def _runner() -> None:
            try:
                await self._refresh_circle_bonus_fields(
                    circle_id, bonus_lookup_rjcodes, force=force
                )
            except Exception:
                logger.warning("[社团补全] 后台 bonus 补刷失败 circle_id=%s", circle_id, exc_info=True)
            finally:
                self._bonus_refresh_tasks.pop(circle_id, None)

        try:
            task = asyncio.create_task(_runner(), name=f"circle-bonus-refresh:{circle_id}")
        except RuntimeError:
            logger.debug("[社团补全] 当前无运行中的 event loop，跳过 bonus 后台化 circle_id=%s", circle_id)
            return None
        self._bonus_refresh_tasks[circle_id] = task
        return task

    async def _refresh_circle_bonus_fields(
        self,
        circle_id: str,
        bonus_lookup_rjcodes: List[str],
        *,
        canonical_filter: Optional[List[str]] = None,
        force: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        """``index_circle_catalog`` / ``refresh_circle_works`` 写入完成后调用：

        - 先走 ``metadata_service.lazy_refresh_bonus_for_cached_rjcodes`` 把
          ``work_metadata.bonus_info_checked_at IS NULL`` 的存量条目补刷一遍；
        - 再把补到的 ``is_bonus_work`` / ``has_bonus`` 同步到当前社团的
          ``circle_works`` 行；``is_bonus_work`` 只看当前行自己的 canonical /
          display RJ，``has_bonus`` 才按关联 RJ 做聚合，避免父作品被关联特典误标；
        - 浏览路径已经退化成纯 DB 读，所以这条同步必须发生在写路径里，
          不然用户在选中刷新后浏览社团页时仍看不到特典 chip。

        参数：
        - ``circle_id``：要回写 ``circle_works`` 的社团；
        - ``bonus_lookup_rjcodes``：当前社团涉及的所有关联 RJ（canonical / display / linked）；
        - ``canonical_filter``：可选，把回写范围进一步限定到这些 canonical RJ（``refresh_circle_works``
          只刷新选中作品时用），``None`` 表示当前社团全量。
        - ``force``：``True`` 时透传给 ``lazy_refresh_bonus_for_cached_rjcodes(force=True)``，
          忽略 ``bonus_info_checked_at`` 时间戳全量重刷——给"刷新选中作品"路径用，
          修复历史 ``get_product_bonus_info`` 异常吞错导致的 ``is_bonus_work=False`` 卡死条目。

        返回 ``lazy_refresh_bonus_for_cached_rjcodes`` 的更新字典，方便上游记录 / 调试。
        """
        normalized_rjcodes: List[str] = []
        for code in bonus_lookup_rjcodes or []:
            normalized = self.normalize_rjcode(code)
            if normalized and normalized not in normalized_rjcodes:
                normalized_rjcodes.append(normalized)
        if not normalized_rjcodes:
            return {}

        try:
            bonus_updates = await self.metadata_service.lazy_refresh_bonus_for_cached_rjcodes(
                normalized_rjcodes,
                force=force,
            )
        except Exception:
            logger.warning("[社团补全] bonus 补刷失败 circle_id=%s force=%s", circle_id, force, exc_info=True)
            bonus_updates = {}

        normalized_filter: Optional[List[str]] = None
        if canonical_filter is not None:
            normalized_filter = []
            for code in canonical_filter:
                normalized = self.normalize_rjcode(code)
                if normalized and normalized not in normalized_filter:
                    normalized_filter.append(normalized)

        await asyncio.to_thread(self._write_circle_bonus_fields, circle_id, normalized_filter, bonus_updates)
        return bonus_updates

    def _write_circle_bonus_fields(self, circle_id, normalized_filter, bonus_updates):
        db = SessionLocal()
        changed = False
        try:
            query = db.query(CircleWork).filter(CircleWork.circle_id == circle_id)
            if normalized_filter is not None:
                query = query.filter(CircleWork.canonical_rjcode.in_(normalized_filter))
            rows = query.all()
            bonus_link_pairs = {
                (
                    self.normalize_rjcode(link.canonical_rjcode),
                    self.normalize_rjcode(link.linked_rjcode),
                )
                for link in db.query(WorkCanonicalLink)
                .filter(
                    WorkCanonicalLink.evidence_status == "verified",
                    WorkCanonicalLink.link_type == "bonus",
                    WorkCanonicalLink.canonical_rjcode.in_([
                        row.canonical_rjcode for row in rows
                    ]),
                )
                .all()
            } if rows else set()
            own_metadata_codes = {
                self.normalize_rjcode(code)
                for row in rows
                for code in [
                    row.canonical_rjcode,
                    *(
                        []
                        if (
                            self.normalize_rjcode(row.canonical_rjcode),
                            self.normalize_rjcode(row.display_rjcode),
                        ) in bonus_link_pairs
                        else [row.display_rjcode]
                    ),
                ]
                if self.normalize_rjcode(code)
            }
            checked_bonus_states = {
                self.normalize_rjcode(metadata.rjcode): {
                    "is_bonus_work": bool(metadata.is_bonus_work),
                    "has_bonus": bool(metadata.has_bonus),
                    "work_name": metadata.work_name,
                    "cover_url": metadata.cover_url,
                    "price_text": metadata.price_text,
                    "release_date": metadata.release_date,
                }
                for metadata in db.query(WorkMetadata)
                .filter(WorkMetadata.rjcode.in_(own_metadata_codes))
                .all()
                if metadata.bonus_info_checked_at is not None
            } if own_metadata_codes else {}
            confirmed_bonus_rjcodes = self._confirmed_bonus_rjcodes(
                db,
                [row.canonical_rjcode for row in rows],
                circle_id=circle_id,
            )
            for row in rows:
                canonical = self.normalize_rjcode(row.canonical_rjcode)
                own_codes: List[str] = []
                for code in [
                    row.canonical_rjcode,
                    *(
                        []
                        if (canonical, self.normalize_rjcode(row.display_rjcode)) in bonus_link_pairs
                        else [row.display_rjcode]
                    ),
                ]:
                    normalized = self.normalize_rjcode(code)
                    if normalized and normalized not in own_codes:
                        own_codes.append(normalized)
                related: List[str] = list(own_codes)
                for code in row.linked_rjcodes or []:
                    normalized = self.normalize_rjcode(code)
                    if normalized and normalized not in related:
                        related.append(normalized)
                canonical_bonus_state = (
                    bonus_updates.get(canonical)
                    or checked_bonus_states.get(canonical)
                )
                if canonical_bonus_state is None:
                    canonical_bonus_state = next(
                        (
                            bonus_updates.get(code) or checked_bonus_states.get(code)
                            for code in own_codes
                            if bonus_updates.get(code) or checked_bonus_states.get(code)
                        ),
                        None,
                    )
                new_is_bonus = (
                    bool(canonical_bonus_state.get("is_bonus_work"))
                    if canonical_bonus_state is not None
                    else bool(row.is_bonus_work)
                ) or canonical in confirmed_bonus_rjcodes
                new_has_bonus = bool(row.has_bonus)
                hit = False
                for rj in related:
                    payload = bonus_updates.get(rj)
                    if not payload:
                        continue
                    hit = True
                    # linked RJ 可能是挂在父作品上的特典，只能影响 has_bonus，
                    # 不能把父行自身误标成 is_bonus_work。
                    new_has_bonus = new_has_bonus or bool(payload.get("has_bonus"))
                # canonical 的明确结论优先，不能再被展示特典的 True 覆盖。
                display = self.normalize_rjcode(row.display_rjcode)
                display_state = bonus_updates.get(display) or checked_bonus_states.get(display) or {}
                if not new_is_bonus and display != canonical and (
                    (canonical, display) in bonus_link_pairs or display_state.get("is_bonus_work")
                ):
                    canonical_metadata = checked_bonus_states.get(canonical) or {}
                    row.display_rjcode = canonical
                    row.title = canonical_metadata.get("work_name") or canonical
                    row.image_url = self._normalize_dlsite_cover_url(
                        canonical_metadata.get("cover_url"), canonical,
                        is_unreleased=self._is_future_release_date(canonical_metadata.get("release_date")),
                    )
                    row.price_text = canonical_metadata.get("price_text") or None
                    changed = True
                if new_is_bonus != bool(row.is_bonus_work) or (hit and new_has_bonus != bool(row.has_bonus)):
                    row.is_bonus_work = new_is_bonus
                    row.has_bonus = new_has_bonus
                    changed = True
            if confirmed_bonus_rjcodes:
                for metadata in db.query(WorkMetadata).filter(
                    WorkMetadata.rjcode.in_(confirmed_bonus_rjcodes)
                ).all():
                    if not metadata.is_bonus_work:
                        metadata.is_bonus_work = True
                        changed = True
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("[社团补全] 同步 bonus 字段到 circle_works 失败 circle_id=%s", circle_id, exc_info=True)
        finally:
            db.close()
        if changed:
            self.invalidate_completion_view_cache(circle_id)

    @with_dlsite_api_snapshot
    async def index_circle_catalog(
        self,
        circle_query: str,
        *,
        force_refresh: bool = False,
        include_dlsite: bool = True,
        include_kikoeru: bool = True,
        only_new_works: bool = False,
        progress_callback: Optional[Callable[..., None]] = None,
        cancel_callback: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        circle_query = str(circle_query or "").strip()
        if not circle_query:
            raise ValueError("社团名不能为空")
        # 单社团索引耗时记账：从"用户点击 → index_completed 写日志"全程，时间线显示这条。
        # 我们在 lite 路径里把 task_finished 行过滤掉了，所以耗时必须直接写进 index_completed.detail。
        _index_start_monotonic = time.monotonic()
        # P0：单次索引埋点对象。所有阶段耗时 / counter 都灌到这里，最后写入
        # index_completed.detail['perf']，方便后续 SQL 聚合分析。
        perf = CircleIndexPerfTracker()

        def ensure_not_cancelled():
            if cancel_callback and cancel_callback():
                raise asyncio.CancelledError()

        def report(progress: int, step: str, **meta: Any):
            ensure_not_cancelled()
            if progress_callback:
                try:
                    progress_callback(progress, step, **meta)
                except Exception:
                    logger.warning("[社团补全] 更新进度回调失败", exc_info=True)

        # 本地拥有态全量快照不能进入单社团索引路径，哪怕后台启动也会和后续 DLsite/DB 阶段抢资源。
        # 当前社团会在 90% 阶段用 ready 库存索引局部核对并写回 LibraryOwnedWork。
        report(5, "跳过全量本地拥有态同步，改用当前社团库存索引核对", circle_query=circle_query)
        perf.inc("local_owned_sync_mode_skipped")
        ensure_not_cancelled()

        report(12, "收集本地社团候选")
        local_candidates = await self._collect_local_circle_candidates(circle_query)
        kikoeru_candidates: List[Dict[str, Any]] = []
        resolved_kikoeru_circle_id = ""
        if include_kikoeru:
            report(24, "跳过 Kikoeru 社团作品查询，收录态改由 ready 库存索引核对", local_candidates_count=len(local_candidates))

        combined_seed_candidates = local_candidates + kikoeru_candidates

        identity_seed = self.resolve_circle_identity("", circle_query, circle_query)
        if combined_seed_candidates:
            # 与 `_resolve_identity_from_candidates` 同款修复：preferred 必须先做
            # maker_name 校验，避免误把无关候选的 maker_id 当成 identity 种子。
            preferred_seed = next(
                (
                    item
                    for item in combined_seed_candidates
                    if item.get("maker_id")
                    and self._circle_name_loose_match(circle_query, item.get("maker_name"))
                ),
                None,
            )
            if preferred_seed is None:
                preferred_seed = combined_seed_candidates[0]
            identity_seed = self.resolve_circle_identity(preferred_seed.get("maker_id"), preferred_seed.get("maker_name"), circle_query)
        if not identity_seed["maker_id"] and combined_seed_candidates:
            seed_identity = await self._resolve_seed_maker_id(
                circle_query,
                combined_seed_candidates,
                progress_callback=progress_callback,
            )
            if seed_identity["maker_id"]:
                identity_seed = self.resolve_circle_identity(
                    seed_identity["maker_id"],
                    seed_identity["maker_name"] or circle_query,
                    circle_query,
                )
        if resolved_kikoeru_circle_id and identity_seed["maker_id"]:
            self._set_cached_kikoeru_circle_id(
                resolved_kikoeru_circle_id,
                f"maker:{str(identity_seed['maker_id']).strip().upper()}",
            )
            self._save_persisted_kikoeru_circle_id(
                self.normalize_circle_name(circle_query),
                resolved_kikoeru_circle_id,
                str(identity_seed["maker_id"] or "").strip(),
            )

        report(
            38,
            "查询 DLsite 社团主页作品",
            local_candidates_count=len(local_candidates),
            kikoeru_candidates_count=len(kikoeru_candidates),
            maker_id=identity_seed["maker_id"],
        )
        dlsite_candidates: List[Dict[str, Any]] = []
        non_audio_codes: Set[str] = set()
        unchecked_audio_codes: Set[str] = set()
        discovery_catalogs: Dict[str, Dict[str, Dict]] = {}
        incremental_members: Dict[str, tuple[set[str], set[str], set[str]]] = {}
        release_refresh_members: Set[str] = set()

        def load_incremental_members(scope: str) -> tuple[set[str], set[str], set[str]]:
            with SessionLocal() as db:
                catalog = self._find_catalog_by_normalized_name(db, self.normalize_circle_name(circle_query))
                catalog_scope = str(catalog.circle_id or "").strip() if catalog else ""
                if re.fullmatch(r"RG\d+", catalog_scope, re.IGNORECASE) and catalog_scope != scope:
                    # 同名但 maker ID 不一致，不借用另一社团的作品事实。
                    return set(), set(), set()
                scope = catalog_scope or scope
            if scope not in incremental_members:
                incremental_members[scope] = self._load_incremental_circle_members(scope)
            return incremental_members[scope]

        async def reusable_dlsite_members(maker_id: str) -> set[str]:
            _, members, _ = await asyncio.to_thread(load_incremental_members, maker_id)
            return members

        def load_release_refresh_members(maker_id: str) -> set[str]:
            with SessionLocal() as db:
                catalog = self._find_catalog_by_normalized_name(
                    db, self.normalize_circle_name(circle_query)
                )
                scope = str(catalog.circle_id or '').strip() if catalog else maker_id
            return self._load_incremental_release_refresh_members(scope)

        incremental_mode = only_new_works and not force_refresh
        if include_dlsite:
            if incremental_mode and identity_seed["maker_id"]:
                release_refresh_members = await asyncio.to_thread(
                    load_release_refresh_members, identity_seed["maker_id"],
                )
            with perf.timed("stage_dlsite_candidates"):
                dlsite_candidates = await self._collect_dlsite_circle_candidates(
                    circle_query,
                    identity_seed["maker_id"],
                    progress_callback=report,
                    perf=perf,
                    load_reusable_members=reusable_dlsite_members if incremental_mode else None,
                    refresh_codes=release_refresh_members,
                    non_audio_codes=non_audio_codes,
                    unchecked_codes=unchecked_audio_codes,
                    force_refresh=force_refresh,
                )
            cached_maker_candidates = await asyncio.to_thread(self._collect_cached_maker_candidates, identity_seed["maker_id"])
            known_dlsite_rjcodes = {
                self.normalize_rjcode(item.get("rjcode"))
                for item in dlsite_candidates
                if self.normalize_rjcode(item.get("rjcode"))
            } | non_audio_codes | unchecked_audio_codes
            cached_maker_candidates = [
                item
                for item in cached_maker_candidates
                if self.normalize_rjcode(item.get("rjcode")) not in known_dlsite_rjcodes
            ]
            if cached_maker_candidates:
                dlsite_candidates.extend(cached_maker_candidates)
                if perf:
                    perf.inc("dlsite_cached_maker_candidates", len(cached_maker_candidates))
                report(
                    46,
                    f"已回补缓存中的 DLsite 社团作品 {len(cached_maker_candidates)} 件",
                    dlsite_cached_maker_candidates=len(cached_maker_candidates),
                )
            discovery_maker_id = identity_seed["maker_id"] or next(
                (item.get("maker_id") for item in dlsite_candidates if item.get("maker_id")), ""
            )
            with perf.timed("stage_archived_circle_discovery"):
                known_discovery_codes = {self.normalize_rjcode(item.get("rjcode")) for item in dlsite_candidates}
                known_discovery_codes.update(non_audio_codes | unchecked_audio_codes)
                if incremental_mode and discovery_maker_id:
                    known_discovery_codes.update(await reusable_dlsite_members(discovery_maker_id))
                archived_candidates, discovery_catalog = await self._collect_archived_circle_candidates(
                    discovery_maker_id,
                    known_discovery_codes,
                    non_audio_codes=non_audio_codes,
                )
            ensure_not_cancelled()
            if discovery_catalog is not None:
                discovery_catalogs[discovery_maker_id] = discovery_catalog
            dlsite_candidates.extend(archived_candidates)
            await self._expand_circle_editions(dlsite_candidates, non_audio_codes)
            unchecked_audio_codes.difference_update(
                item["rjcode"] for item in dlsite_candidates if item.get("_edition_fact")
            )
            perf.inc("dlsite_archived_candidates", len(archived_candidates))
            report(47, f"已通过官方接口验证并补充历史作品 {len(archived_candidates)} 件",
                   dlsite_archived_candidates=len(archived_candidates))
        ensure_not_cancelled()

        excluded_codes = non_audio_codes | unchecked_audio_codes
        combined_candidates = [
            item for item in local_candidates + kikoeru_candidates + dlsite_candidates
            if self.normalize_rjcode(item.get("rjcode")) not in excluded_codes
        ]
        invalid_circle_query_hint = self._build_invalid_circle_query_hint(
            circle_query,
            local_candidates_count=len(local_candidates),
            kikoeru_candidates_count=len(kikoeru_candidates),
            dlsite_candidates_count=len(dlsite_candidates),
        )
        report(
            54,
            "归并作品并补全元数据",
            local_candidates_count=len(local_candidates),
            kikoeru_candidates_count=len(kikoeru_candidates),
            dlsite_candidates_count=len(dlsite_candidates),
            combined_candidates_count=len(combined_candidates),
            circle_query_hint=invalid_circle_query_hint,
        )
        if not combined_candidates:
            identity = identity_seed
        else:
            preferred = next((item for item in combined_candidates if item.get("maker_id")), combined_candidates[0])
            identity = self.resolve_circle_identity(preferred.get("maker_id"), preferred.get("maker_name"), circle_query)

        if not identity.get("maker_id") and combined_candidates:
            fallback_identity = await self._resolve_identity_from_candidates(
                circle_query,
                combined_candidates,
                progress_callback=report,
            )
            if fallback_identity.get("maker_id"):
                identity = self.resolve_circle_identity(
                    fallback_identity.get("maker_id"),
                    fallback_identity.get("maker_name") or circle_query,
                    circle_query,
                )
                if resolved_kikoeru_circle_id:
                    self._set_cached_kikoeru_circle_id(
                        resolved_kikoeru_circle_id,
                        f"maker:{str(identity['maker_id']).strip().upper()}",
                    )
                    self._save_persisted_kikoeru_circle_id(
                        self.normalize_circle_name(circle_query),
                        resolved_kikoeru_circle_id,
                        str(identity["maker_id"] or "").strip(),
                    )

        circle_id = identity["circle_id"]
        if (not circle_id or str(circle_id).strip().lower().startswith("name:")) and resolved_kikoeru_circle_id:
            circle_id = resolved_kikoeru_circle_id
        if not circle_id:
            raise ValueError("无法确定社团标识")
        normalized_circle_name = str(identity.get("circle_name_normalized") or "").strip()
        if normalized_circle_name:
            def find_existing_circle_id():
                with SessionLocal() as db:
                    existing_catalog = self._find_catalog_by_normalized_name(db, normalized_circle_name)
                    return str(existing_catalog.circle_id or "").strip() if existing_catalog else ""

            circle_id = await asyncio.to_thread(find_existing_circle_id) or circle_id
        if not circle_id or str(circle_id).strip().lower().startswith("name:"):
            if invalid_circle_query_hint:
                raise ValueError(
                    f"未识别到有效社团标识，已跳过入社团目录。{invalid_circle_query_hint}"
                )
            raise ValueError("未识别到有效社团标识，已跳过入社团目录")

        async def require_published(target_seq: int) -> Dict[str, Any]:
            report(97, "等待本次社团索引快照发布", circle_id=circle_id, target_seq=target_seq)
            with perf.timed("stage_publish_wait"):
                state = await self._wait_for_published_circle_revision(
                    circle_id, target_seq, cancel_callback=cancel_callback,
                )
            if state["applied_seq"] >= target_seq:
                return state
            reason = state["worker_error"] or ("物化正在构建" if state["building"] else "物化队列尚未完成")
            message = (
                f"社团索引快照未发布：{reason} "
                f"（目标 {target_seq}，已发布 {state['applied_seq']}，当前请求 {state['requested_seq']}）"
            )
            log_circle_completion_event(
                "index_failed", status="failed", summary=message, circle_id=circle_id,
                circle_name=identity["circle_name"] or circle_query,
                detail={"publication": state, "perf": perf.snapshot()},
            )
            raise RuntimeError(message)

        existing_canonical_rjcodes: set[str] = set()
        repair_members: set[str] = set()
        skipped_existing = 0
        if only_new_works and circle_id and not force_refresh:
            with perf.timed("stage_incremental_candidates"):
                if circle_id not in incremental_members:
                    incremental_members[circle_id] = await asyncio.to_thread(
                        self._load_incremental_circle_members, circle_id,
                    )
                existing_canonical_rjcodes, reusable_members, repair_members = incremental_members[circle_id]
                candidates_to_check = [
                    item for item in combined_candidates
                    if (self.normalize_rjcode(item.get("rjcode")) not in reusable_members
                        or item.get("_edition_fact")
                        or self.normalize_rjcode(item.get("rjcode")) in release_refresh_members)
                ]
                skipped_existing = len(combined_candidates) - len(candidates_to_check)
                perf.inc("incremental_candidates_reused", skipped_existing)
                combined_candidates = candidates_to_check

        with perf.timed("stage_candidate_audio_type"):
            candidate_codes = {self.normalize_rjcode(item.get("rjcode")) for item in combined_candidates}
            checked_codes = {self.normalize_rjcode(item.get("rjcode")) for item in combined_candidates
                             if item.get("_asmr_checked")}
            classify_semaphore = asyncio.Semaphore(10)

            async def check_candidate_type(code: str) -> None:
                ensure_not_cancelled()
                async with classify_semaphore:
                    result = await self._classify_asmr_work_candidate(code)
                if result is False:
                    non_audio_codes.add(code)
                elif result is None:
                    unchecked_audio_codes.add(code)

            await asyncio.gather(*(check_candidate_type(code) for code in sorted(candidate_codes - checked_codes - {""})))
        excluded_codes = non_audio_codes | unchecked_audio_codes
        combined_candidates = [
            item for item in combined_candidates if self.normalize_rjcode(item.get("rjcode")) not in excluded_codes
        ]
        perf.inc("dlsite_non_audio_excluded", len(non_audio_codes))
        perf.inc("dlsite_audio_type_unconfirmed", len(unchecked_audio_codes))
        if unchecked_audio_codes:
            perf.add_diagnostics({"rjcode": code, "reason": "未确认官方商品类型"}
                                 for code in sorted(unchecked_audio_codes)[:20])
        if excluded_codes:
            report(54, f"已排除 {len(non_audio_codes)} 件非音声；{len(unchecked_audio_codes)} 件类型待确认",
                   non_audio_excluded=len(non_audio_codes), audio_type_unconfirmed=len(unchecked_audio_codes))

        aggregated: Dict[str, Dict[str, Any]] = {}
        release_dates_by_rjcode: Dict[str, str] = {}
        total_candidates = max(1, len(combined_candidates))
        metadata_checked = 0
        candidate_semaphore = asyncio.Semaphore(16)

        # ============ Phase 1：一次性批量预取所有外部数据 ============
        # 旧流程是 "DLsite metadata 预取 → prepare_candidate → ASMR 检查 → Kikoeru 补查"
        # 4 段串行（每段内有并发，但 bucket 间是 semaphore=10/12 的"中等并发"）。
        #
        # 新流程把 DLsite / ASMR.one 外部 HTTP 集中到 ``_collect_external_snapshot()`` 一次跑完：
        #   Wave 1：拉 DLsite 作品资料 + 解析作品链路（candidate × 20 并发）。
        #   Wave 2a：在 ASMR.one 上核对每个 RJ 是否存在（30 并发，含翻译版全集）。
        #   本地拥有 / 字幕态：后续通过 ready 库存索引批量投影，不在这里触发 Kikoeru HTTP。
        #
        # Phase 2 阶段所有外部调用均 cache 命中（asmr 走 snapshot、DLsite 走
        # ``_metadata_cache`` / ``_canonical_cache``），
        # 不再产生网络往返。
        snapshot_candidates = [self.normalize_rjcode(c.get("rjcode")) for c in combined_candidates]
        snapshot_candidates = [r for r in snapshot_candidates if r]
        if snapshot_candidates:
            # snapshot 内部用 0-100 相对刻度回报，主流程映射到 54-72 区间
            def _snapshot_progress(rel_pct: int, step: str, **meta: Any) -> None:
                rel_pct = max(0, min(100, int(rel_pct)))
                mapped = 54 + int(rel_pct * 0.18)  # 54 + 0..18 → 54..72
                report(mapped, step, **meta)

            report(
                54,
                f"准备核对 {len(snapshot_candidates)} 件候选作品的 DLsite / ASMR.one 状态",
                prefetch_count=len(snapshot_candidates),
            )
            with perf.timed("stage_external_snapshot"):
                external_snapshot = await self._collect_external_snapshot(
                    snapshot_candidates,
                    maker_id=str(identity.get("maker_id") or ""),
                    force_refresh=force_refresh,
                    enqueue_probes=not incremental_mode,
                    progress_callback=_snapshot_progress,
                    cancel_callback=cancel_callback,
                    perf=perf,
                    discovery_catalogs=discovery_catalogs,
                    repair_members=repair_members,
                    non_audio_codes=non_audio_codes,
                )
        else:
            external_snapshot = CircleCompletionSnapshot()

        async def prepare_candidate(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            """整理 candidate -> bucket 数据。

            ★ P2 优化：candidate 自己的 metadata 完全不拉，只对 **canonical + preferred**
            两条 RJ 拉完整 metadata（含 product/info/ajax 特典字段）。如果 candidate
            本身就是 canonical 或 preferred，会自然命中 cache 不重复拉。
            作品类型已在外部快照前校验；这里只校验 canonical_metadata 的社团归属。
            翻译版只要不是 preferred，``product/info/ajax`` 一次都不会被打。
            """
            ensure_not_cancelled()
            rjcode = self.normalize_rjcode(item.get("rjcode"))
            if not rjcode or not external_snapshot.get_canonical_rj(rjcode):
                return None
            async with candidate_semaphore:
                # P4：优先复用 external_snapshot 已经算好的 canonical / canonical_info。
                # Wave 1 已经在 force_refresh=True 时刷新过 DLsite 关联链；prepare_candidate
                # 阶段保持 refresh=False 即可保证零重复 resolve_canonical_rj 调用。
                canonical = external_snapshot.get_canonical_rj(rjcode)
                canonical_info = dict(external_snapshot.canonical_info_by_canonical.get(canonical) or {})
                canonical_info.setdefault("canonical_rjcode", canonical)

                # ★ 修复 BUG #3（韩英 / 其他外语版被独立成卡）：
                # 在 input rjcode 自己的 link_map 信号下，直接判定它是否属于"非简繁日"分组。
                # 配合 ``dlsite_service`` 中的 BUG #1 修复：
                # - 当 DLsite 父作品 API 给出明确 ``language_editions`` 时，input 在 link_map
                #   里的 lang 是真实的（如 ``KO_KR`` / ``ENG``）→ ``_variant_group`` 归为 "other"。
                # - 当 input 自己 API 拿不到（已下架 / R18 限制 / 网络错误）时，``get_translation_info``
                #   不再默认 ``is_original=True``，``_get_direct_linked_works`` 的 else 分支会标
                #   ``work_type='unknown', lang='UNKNOWN'`` → ``_variant_group`` 同样归为 "other"。
                # 命中 "other" 即过滤掉这条 candidate，避免创建独立 bucket 导致同一父作品
                # 多卡片并存（如截图里 RJ01294458 韩语版被错配简中标题独立成卡）。
                # 注意：input 是外语版时，该作品的简繁中/原作版仍会作为其他 candidate 独立
                # 进 ``prepare_candidate``，最终聚合到正确的 canonical bucket，不会丢作品。
                input_link_meta = (canonical_info.get("link_map") or {}).get(rjcode) or {}
                input_group = self._variant_group(
                    input_link_meta.get("link_type"),
                    input_link_meta.get("lang"),
                ).get("key")
                official_language = self._is_official_language_link(input_link_meta)
                if input_group == "other" and not official_language and not item.get("_edition_fact"):
                    return None

                # ★ 只对 canonical 拉一次完整 metadata：用于 OR is_bonus_work、maker_name 校验、
                # foreign_lang 判定、bucket 字段兜底。
                canonical_metadata = await self._fetch_metadata_dict(
                    canonical, refresh=canonical in release_refresh_members
                )
                display_metadata_map: Dict[str, Dict[str, Any]] = {}
                if canonical:
                    display_metadata_map[self.normalize_rjcode(canonical)] = canonical_metadata or {}
                preferred_variant, preferred_title, allowed_variants = await self._pick_public_display_variant_and_title(
                    canonical_info,
                    canonical or rjcode,
                    display_metadata_map,
                )
                preferred_rjcode = self.normalize_rjcode(preferred_variant.get("rjcode")) or canonical or rjcode
                preferred_metadata = display_metadata_map.get(preferred_rjcode) or {}
                # ★ 只对 preferred 拉一次完整 metadata（用于 title / cover / price / bonus OR）。
                # 如果 preferred 就是 canonical，直接复用 canonical_metadata，零成本。
                if preferred_rjcode and not preferred_metadata:
                    if preferred_rjcode == self.normalize_rjcode(canonical):
                        preferred_metadata = canonical_metadata
                    else:
                        preferred_metadata = await self._fetch_metadata_dict(
                            preferred_rjcode,
                            refresh=preferred_rjcode in release_refresh_members,
                        )
                    display_metadata_map[preferred_rjcode] = preferred_metadata or {}
                foreign_lang = self._looks_like_non_chinese_translation_title(
                    preferred_title,
                    canonical_metadata.get("work_name"),
                    None if official_language else item.get("title"),
                )
                if foreign_lang:
                    return None
                # candidate 自己的 metadata 已不再拉，``_candidate_belongs_to_identity``
                # 用 canonical_metadata 的 maker_name 即可（同一条作品链路 maker_id 必相同）。
                if not self._candidate_belongs_to_identity(
                    circle_query=circle_query,
                    identity=identity,
                    item=item,
                    metadata={},
                    canonical_metadata=canonical_metadata or {},
                ):
                    return None
            return {
                "item": item,
                "rjcode": rjcode,
                # P2: candidate 自己的 metadata 已废弃，下游聚合阶段全部用
                # canonical_metadata / preferred_metadata。这里返 {} 保持字段存在，
                # 让现有 ``prepared["metadata"]`` 调用点不需要 KeyError 防御。
                "metadata": {},
                "canonical_info": canonical_info,
                "canonical": canonical,
                "canonical_metadata": canonical_metadata or {},
                "preferred_variant": preferred_variant,
                "preferred_metadata": preferred_metadata or {},
                "preferred_title": preferred_title,
                "public_linked_rjcodes": [variant["rjcode"] for variant in allowed_variants if variant.get("rjcode")],
            }

        _prepare_started_at = time.monotonic()

        # ⚠ 关键设计修正（用户洞察）：
        # 旧实现对**每个 candidate**单独跑 prepare_candidate，278 candidate × 1-2 次
        # metadata fetch ≈ 16 分钟。但 278 candidate 里**多个翻译版共享同一个 canonical**
        # （278 candidate → 实测 ~150 canonical），重复跑 prepare_candidate 完全是浪费。
        #
        # 正确设计："只对最优 RJ 拉元信息，其他翻译版只记录 RJ 号"。实现方式：
        #   1. 用 ``external_snapshot.get_canonical_rj`` 把 candidates 按 canonical 分组
        #   2. 对每个 canonical 唯一一次跑 prepare_candidate（用任一 primary item 作输入）
        #   3. 聚合阶段对该 canonical 下**所有** items 合并 source_flags
        #
        # 收益：metadata fetch 调用从 278+ → ~150-200 次；prepare wrapping 从 278 → ~150 次。
        # 配合 ``_metadata_inflight`` 单飞锁，stage_prepare_candidates 16 分钟 → ~2 分钟。
        candidates_by_canonical: Dict[str, List[Dict[str, Any]]] = {}
        for raw_item in combined_candidates:
            raw_rj = self.normalize_rjcode(raw_item.get("rjcode"))
            if raw_rj in repair_members and not external_snapshot.get_canonical_rj(raw_rj):
                continue
            if not raw_rj:
                continue
            snap_canonical = (
                external_snapshot.get_canonical_rj(raw_rj) if external_snapshot else None
            ) or raw_rj
            candidates_by_canonical.setdefault(snap_canonical, []).append(raw_item)
        if perf:
            perf.inc("prepare_canonical_buckets", len(candidates_by_canonical))
            perf.inc("prepare_candidate_inputs", len(combined_candidates))

        async def prepare_canonical(
            canonical_key: str,
            items: List[Dict[str, Any]],
        ) -> Optional[Dict[str, Any]]:
            """对一个 canonical 唯一一次跑 prepare：拉 canonical/preferred metadata、
            校验 ASMR、身份匹配。返回的 ``items`` 里包含所有该 canonical 下的原 candidates，
            供聚合阶段合并 source_flags。
            """
            # 选第一个 dlsite 来源的作为 primary（dlsite 候选 product.json 已 cache 热好；
            # kikoeru/local 来源时缺一些字段也无所谓，因为下游主要用 canonical_metadata）。
            primary_item = next(
                (it for it in items if str(it.get("source") or "") == "dlsite"),
                items[0],
            )
            # 把 primary_item 的 rjcode 设为 canonical（让 prepare_candidate 内部走"input 即
            # canonical"的最优路径，跳过 lang=other 过滤、避免 prepare 内再 resolve_canonical_rj）。
            forwarded_item = dict(primary_item)
            forwarded_item["rjcode"] = canonical_key
            # primary 来自 dlsite 时 _asmr_checked 已经标了；其他 source 时让 prepare 自己 probe。
            prepared = await prepare_candidate(forwarded_item)
            if not prepared:
                return None
            prepared["items"] = items  # 保留所有 candidates，聚合阶段合并 source
            return prepared

        for future in asyncio.as_completed([
            prepare_canonical(canonical_key, items_list)
            for canonical_key, items_list in candidates_by_canonical.items()
        ]):
            prepared = await future
            metadata_checked += 1
            if not prepared:
                report(
                    72 + int((metadata_checked / total_candidates) * 2),
                    f"整理候选作品 {metadata_checked}/{total_candidates}",
                    aggregated_count=len(aggregated),
                    metadata_checked_count=metadata_checked,
                )
                continue
            item = prepared["item"]
            rjcode = prepared["rjcode"]
            metadata = prepared["metadata"]
            canonical = prepared["canonical"]
            canonical_metadata = prepared["canonical_metadata"]
            preferred_variant = prepared["preferred_variant"]
            preferred_metadata = prepared["preferred_metadata"]
            preferred_title = prepared["preferred_title"]
            public_linked_rjcodes = prepared["public_linked_rjcodes"]
            bucket = aggregated.setdefault(canonical, {
                "canonical_rjcode": canonical,
                "official_language_codes": {
                    code for code, meta in (prepared["canonical_info"].get("link_map") or {}).items()
                    if self._is_official_language_link(meta)
                },
                "display_rjcode": preferred_variant["rjcode"] or rjcode,
                "title": preferred_title or str(canonical_metadata.get("work_name") or item.get("title") or metadata.get("work_name") or ""),
                "maker_id": str(canonical_metadata.get("maker_id") or metadata.get("maker_id") or item.get("maker_id") or identity["maker_id"] or ""),
                "maker_name": str(canonical_metadata.get("maker_name") or metadata.get("maker_name") or item.get("maker_name") or identity["circle_name"] or circle_query),
                "linked_rjcodes": public_linked_rjcodes or [preferred_variant["rjcode"] or canonical or rjcode],
                "has_kikoeru": False,
                "kikoeru_found_rjcodes": [],
                "kikoeru_subtitle_rjcodes": [],
                "has_dlsite": True,
                "has_asmr_one": False,
                "asmr_available_rjcode": "",
                "kikoeru_work_id": None,
                "source_flags": set(),
                "price_text": str(
                    preferred_metadata.get("price_text")
                    or metadata.get("price_text")
                    or canonical_metadata.get("price_text")
                    or item.get("price_text")
                    or ""
                ).strip(),
                "is_bonus_work": bool(canonical_metadata.get("is_bonus_work")) or bool(preferred_metadata.get("is_bonus_work")),
                "has_bonus": bool(canonical_metadata.get("has_bonus")) or bool(preferred_metadata.get("has_bonus")),
                "preferred_variant_label": self._variant_label(preferred_variant["link_type"], preferred_variant["lang"]),
                "preferred_lang": preferred_variant["lang"],
                "preferred_link_type": preferred_variant["link_type"],
            })
            bucket["display_rjcode"] = preferred_variant["rjcode"] or canonical or rjcode
            bucket["title"] = preferred_title or bucket["title"] or str(canonical_metadata.get("work_name") or item.get("title") or metadata.get("work_name") or "")
            bucket["maker_id"] = bucket["maker_id"] or str(canonical_metadata.get("maker_id") or metadata.get("maker_id") or item.get("maker_id") or "")
            bucket["maker_name"] = bucket["maker_name"] or str(canonical_metadata.get("maker_name") or metadata.get("maker_name") or item.get("maker_name") or circle_query)
            if not str(bucket.get("price_text") or "").strip():
                bucket["price_text"] = str(preferred_metadata.get("price_text") or metadata.get("price_text") or canonical_metadata.get("price_text") or item.get("price_text") or "").strip()
            bucket["is_bonus_work"] = bool(canonical_metadata.get("is_bonus_work")) or bool(preferred_metadata.get("is_bonus_work"))
            bucket["edition_facts"] = list({
                fact["rjcode"]: fact for value in prepared["items"] if (fact := value.get("_edition_fact"))
            }.values())
            bucket["has_bonus"] = bool(canonical_metadata.get("has_bonus")) or bool(preferred_metadata.get("has_bonus"))
            # 聚合会把主候选的 RJ 改成 canonical，日期必须从尚未改写的候选按 RJ 取。
            linked_date_codes = {canonical, preferred_variant["rjcode"], *public_linked_rjcodes}
            for sibling in prepared["items"]:
                sibling_rj = self.normalize_rjcode(sibling.get("rjcode"))
                if sibling_rj in linked_date_codes and sibling.get("source") == "dlsite":
                    if official_date := sibling.get("release_date"):
                        release_dates_by_rjcode[sibling_rj] = official_date
            release_date = release_dates_by_rjcode.get(canonical) or str(
                canonical_metadata.get("release_date") or ""
            ).strip()
            bucket["release_date"] = release_date
            work_is_unreleased = self._is_future_release_date(release_date)
            def _valid_cover(*urls: Any) -> str:
                for u in urls:
                    s = str(u or "").strip()
                    if s.startswith("https://"):
                        return s
                return ""
            cover_url = _valid_cover(
                bucket.get("image_url"), canonical_metadata.get("cover_url"),
                metadata.get("cover_url"), item.get("image_url"),
            )
            cache = get_circle_image_cache_service()
            if cache.dlsite_cover_stage(cover_url) == "preview":
                image_code = cache.cache_rjcode_for_url(cover_url, canonical)
                for sibling in prepared["items"]:
                    official_cover = str(sibling.get("image_url") or "")
                    if (sibling.get("source") == "dlsite"
                            and cache.extract_image_rjcode(official_cover) == image_code
                            and cache.dlsite_cover_stage(official_cover) == "released"
                            and sibling.get("release_date")
                            and not is_unreleased(sibling["release_date"])):
                        cover_url = official_cover
                        break
            bucket["image_url"] = self._normalize_dlsite_cover_url(
                cover_url,
                bucket.get("display_rjcode") or canonical or rjcode,
                is_unreleased=work_is_unreleased,
            )
            bucket["linked_rjcodes"] = public_linked_rjcodes or bucket["linked_rjcodes"]
            bucket["preferred_variant_label"] = self._variant_label(preferred_variant["link_type"], preferred_variant["lang"])
            bucket["preferred_lang"] = preferred_variant["lang"]
            bucket["preferred_link_type"] = preferred_variant["link_type"]
            # ⚠ 设计修正：``prepare_canonical`` 返回的 ``items`` 包含该 canonical 下所有原 candidates。
            # 遍历全部 items 合并 source_flags / kikoeru_found_rjcodes / kikoeru_work_id，
            # 不再像旧实现只看 primary 的 source（旧实现 278 个 candidate 各自进 bucket，
            # 自然把 source 都覆盖到了；新实现按 canonical 一次进 bucket，必须显式合并）。
            sibling_items: List[Dict[str, Any]] = prepared.get("items") or [item]
            for sibling in sibling_items:
                sibling_rj = self.normalize_rjcode(sibling.get("rjcode")) or rjcode
                sibling_source = str(sibling.get("source") or "").strip()
                if sibling_source:
                    bucket["source_flags"].add(sibling_source)
                if sibling_source == "kikoeru":
                    bucket["has_kikoeru"] = True
                    if sibling_rj and sibling_rj not in bucket["kikoeru_found_rjcodes"]:
                        bucket["kikoeru_found_rjcodes"].append(sibling_rj)
                    if sibling.get("kikoeru_work_id") and not bucket.get("kikoeru_work_id"):
                        try:
                            bucket["kikoeru_work_id"] = int(sibling["kikoeru_work_id"])
                        except Exception:
                            pass
                if sibling_source == "dlsite":
                    bucket["has_dlsite"] = True
                if sibling_source == "local":
                    bucket["source_flags"].add("local")
            bucket["source_flags"].add("dlsite")
            report(
                52 + int((metadata_checked / total_candidates) * 18),
                f"整理候选作品 {metadata_checked}/{total_candidates}",
                aggregated_count=len(aggregated),
                metadata_checked_count=metadata_checked,
                skipped_existing_count=skipped_existing,
                existing_indexed_count=len(existing_canonical_rjcodes),
            )

        if not aggregated:
            removed_non_audio = 0
            if non_audio_codes:
                def remove_non_audio_rows():
                    removed = 0
                    with perf.timed("stage_index_db_commit"), SessionLocal() as db:
                        for row in db.query(CircleWork).filter(
                            CircleWork.circle_id == circle_id, CircleWork.canonical_rjcode.in_(non_audio_codes),
                        ).all():
                            db.delete(row)
                            removed += 1
                        db.commit()
                    return removed

                removed_non_audio = await asyncio.to_thread(remove_non_audio_rows)
                perf.inc("dlsite_non_audio_removed", removed_non_audio)
                if removed_non_audio:
                    await asyncio.to_thread(self.invalidate_completion_view_cache, circle_id)
            if (only_new_works and existing_canonical_rjcodes) or removed_non_audio:
                pending_repairs = perf.counters.get("incremental_repair_pending", 0)
                target_seq = await asyncio.to_thread(self._current_circle_publication_target, circle_id)
                publication = await require_published(target_seq)
                summary = await self.build_circle_completion_view(circle_id)
                indexed_counts = {
                    "works": len(summary.get("works") or []),
                    "local_owned_count": int(summary.get("local_owned_count") or 0),
                    "owned_count": int(summary.get("owned_count") or 0),
                    "missing_count": int(summary.get("missing_count") or 0),
                    "downloadable_count": int(summary.get("downloadable_count") or 0),
                    "dl_count": int(summary.get("dl_count") or 0),
                }
                _index_duration_ms = max(0, int((time.monotonic() - _index_start_monotonic) * 1000))
                perf_payload = perf.snapshot()
                log_circle_completion_event(
                    "index_completed",
                    status="partial" if pending_repairs or unchecked_audio_codes else "success",
                    summary=(
                        f"复用 {skipped_existing} 个候选，移除 {removed_non_audio} 件已确认非音声，"
                        f"当前作品 {indexed_counts['works']} 个"
                    ),
                    circle_id=circle_id,
                    circle_name=identity["circle_name"] or circle_query,
                    detail={
                        "indexed_counts": indexed_counts,
                        "local_owned_count": indexed_counts["local_owned_count"],
                        "owned_count": indexed_counts["owned_count"],
                        "missing_count": indexed_counts["missing_count"],
                        "downloadable_count": indexed_counts["downloadable_count"],
                        "dl_count": indexed_counts["dl_count"],
                        "works_count": indexed_counts["works"],
                        "duration_ms": _index_duration_ms,
                        "task_duration_ms": _index_duration_ms,
                        "perf": perf_payload,
                        "only_new_works": bool(only_new_works),
                        "non_audio_removed_count": removed_non_audio,
                        "audio_type_unconfirmed_count": len(unchecked_audio_codes),
                        "existing_indexed_count": len(existing_canonical_rjcodes),
                        "skipped_existing_count": skipped_existing,
                        "newly_indexed_count": 0,
                        "pending_relation_count": pending_repairs,
                        "resource_probe": {
                            "enqueued": 0,
                            "rejected_count": 0,
                            "rejected": [],
                        },
                        "published_snapshot_ready": True,
                        "publication": publication,
                    },
                )
                report(100, "索引完成", aggregated_count=0, skipped_existing_count=skipped_existing)
                return {
                    "circle_id": circle_id,
                    "summary": {
                        "circle_name": identity["circle_name"] or circle_query,
                        **indexed_counts,
                    },
                    "indexed_counts": indexed_counts,
                    "incremental": {
                        "only_new_works": bool(only_new_works),
                        "non_audio_removed_count": removed_non_audio,
                        "audio_type_unconfirmed_count": len(unchecked_audio_codes),
                        "existing_indexed_count": len(existing_canonical_rjcodes),
                        "skipped_existing_count": skipped_existing,
                        "newly_indexed_count": 0,
                        "pending_relation_count": pending_repairs,
                    },
                }

            def write_empty_catalog():
                db = SessionLocal()
                try:
                    row = db.query(CircleCatalog).filter(CircleCatalog.circle_id == circle_id).first()
                    if row is None:
                        row = CircleCatalog(circle_id=circle_id)
                        db.add(row)
                    row.circle_name = identity["circle_name"] or circle_query
                    row.circle_name_normalized = identity["circle_name_normalized"]
                    row.source_mask = "none"
                    row.last_indexed_at = datetime.now()
                    with perf.timed("stage_index_db_commit"):
                        db.flush()
                        target_seq = self._circle_publication_target(db, circle_id)
                        db.commit()
                finally:
                    db.close()
                return target_seq

            target_seq = await asyncio.to_thread(write_empty_catalog)
            await require_published(target_seq)
            report(100, "索引完成", aggregated_count=0)
            return {
                "circle_id": circle_id,
                "summary": {"total": 0},
                "indexed_counts": {"works": 0},
                "incremental": {
                    "only_new_works": bool(only_new_works),
                    "existing_indexed_count": len(existing_canonical_rjcodes),
                    "skipped_existing_count": skipped_existing,
                    "newly_indexed_count": 0,
                },
            }

        perf.add_stage("stage_prepare_candidates", (time.monotonic() - _prepare_started_at) * 1000)
        report(74, "检查 asmr.one 可下载状态", aggregated_count=len(aggregated))
        _asmr_check_started_at = time.monotonic()
        checked_asmr = 0
        asmr_available = 0
        total_aggregated = max(1, len(aggregated))
        asmr_semaphore = asyncio.Semaphore(12)

        def load_probe_inputs() -> List[tuple[str, Dict[str, Any], Dict[str, Dict[str, Any]], Dict[str, Any]]]:
            db = SessionLocal()
            try:
                link_rows = (
                    db.query(WorkCanonicalLink)
                    .filter(
                        WorkCanonicalLink.evidence_status == "verified",
                        WorkCanonicalLink.canonical_rjcode.in_(list(aggregated.keys())),
                    )
                    .all()
                    if aggregated else []
                )
                link_map_by_canonical: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
                for link_row in link_rows:
                    if link_row.link_type == "bonus" or link_row.linked_rjcode in non_audio_codes:
                        continue
                    link_map_by_canonical[str(link_row.canonical_rjcode or "")][str(link_row.linked_rjcode or "")] = {
                        "link_type": str(link_row.link_type or ""),
                        "lang": str(link_row.lang or ""),
                        "evidence_source": link_row.evidence_source,
                        "evidence_status": link_row.evidence_status,
                    }
                # 一次性收集所有需要查询的 rjcodes，批量查询 metadata，避免 N 次 DB 往返
                all_linked_rjcodes: Set[str] = set()
                for item in aggregated.values():
                    for code in list(item.get("linked_rjcodes") or [item.get("display_rjcode") or ""]):
                        norm = self.normalize_rjcode(code)
                        if norm:
                            all_linked_rjcodes.add(norm)
                bulk_metadata_map = self._load_cached_metadata_map(db, list(all_linked_rjcodes))
                payloads = []
                for canonical, item in aggregated.items():
                    linked_rjcodes = list(item.get("linked_rjcodes") or [item.get("display_rjcode") or canonical])
                    metadata_map = {rj: bulk_metadata_map.get(rj, {}) for rj in linked_rjcodes}
                    canonical_info = {
                        "canonical_rjcode": canonical,
                        "linked_rjcodes": linked_rjcodes,
                        "link_map": link_map_by_canonical.get(canonical) or {},
                    }
                    payloads.append((canonical, item, metadata_map, canonical_info))
                return payloads
            finally:
                db.close()

        probe_payloads = await asyncio.to_thread(load_probe_inputs)
        async def run_payload(payload: tuple[str, Dict[str, Any], Dict[str, Dict[str, Any]], Dict[str, Any]]) -> tuple[str, str]:
            canonical, item, metadata_map, canonical_info = payload
            if (item.get("is_unreleased") or is_unreleased(item.get("release_date"))
                    or any(fact.get("work_type") == "MOV" for fact in item.get("edition_facts", ()))):
                return canonical, ""
            async with asmr_semaphore:
                # ★ Phase 2：传 snapshot 让 _find_public_downloadable_work 全本地查询，
                #   不再调 fetch_work_info / fetch_track_list 打 HTTP。
                actual_rjcode, _ = await self._find_public_downloadable_work(
                    canonical_info,
                    item.get("display_rjcode") or canonical,
                    metadata_map=metadata_map,
                    extra_candidates=[item.get("asmr_available_rjcode"), item.get("display_rjcode"), canonical],
                    snapshot=external_snapshot,
                )
            return canonical, self.normalize_rjcode(actual_rjcode)

        for future in asyncio.as_completed([run_payload(payload) for payload in probe_payloads]):
            ensure_not_cancelled()
            canonical, actual_norm = await future
            item = aggregated.get(canonical) or {}
            if actual_norm:
                item["has_asmr_one"] = True
                item["source_flags"].add("asmr_one")
                item["asmr_available_rjcode"] = actual_norm
                item["linked_rjcodes"] = sorted(set(item["linked_rjcodes"]) | {actual_norm})
                asmr_available += 1
            checked_asmr += 1
            report(
                74 + int((checked_asmr / total_aggregated) * 16),
                f"检查可下载资源 {checked_asmr}/{total_aggregated}",
                asmr_checked_count=checked_asmr,
                asmr_available_count=asmr_available,
            )

        perf.add_stage("stage_asmr_check", (time.monotonic() - _asmr_check_started_at) * 1000)
        report(90, "从库存索引核对本地收录态", aggregated_count=len(aggregated))
        _local_owned_check_started_at = time.monotonic()
        local_owned_stats = await asyncio.to_thread(self._apply_library_index_owned_state_to_items, aggregated)
        if perf:
            perf.inc("local_index_owned_count", int(local_owned_stats.get("owned_count") or 0))
            perf.inc("local_index_subtitle_count", int(local_owned_stats.get("subtitle_count") or 0))
            perf.inc("local_index_hit_count", int(local_owned_stats.get("hit_count") or 0))
        report(
            92,
            "库存索引收录态核对完成",
            local_owned_count=int(local_owned_stats.get("owned_count") or 0),
            local_subtitle_count=int(local_owned_stats.get("subtitle_count") or 0),
            local_index_hit_count=int(local_owned_stats.get("hit_count") or 0),
        )

        perf.add_stage("stage_local_owned_check", (time.monotonic() - _local_owned_check_started_at) * 1000)
        # 把封面图同步缓存到本地 data/img/，避免前端每次都从 dlsite 加载，
        # dlsite 图片 CDN 在国内偶发抖动 / 代理掉链时整个社团页都会"白板"。
        # 卡片图和列表小图分开缓存：卡片图保留 RJxxxx.jpg，列表图写 RJxxxx_sam.jpg。
        image_cache_service = get_circle_image_cache_service()
        cover_download_pairs: List[Tuple[str, str]] = []
        thumb_download_pairs: List[Tuple[str, str]] = []
        for canonical_rj, item in aggregated.items():
            cover_url = str(item.get("image_url") or "").strip()
            display_rj = self.normalize_rjcode(item.get("display_rjcode")) or canonical_rj
            if not display_rj or not cover_url.startswith(("http://", "https://")):
                continue
            cover_cache_rjcode = image_cache_service.cache_rjcode_for_url(cover_url, display_rj)
            if not cover_cache_rjcode:
                continue
            cover_download_pairs.append((cover_cache_rjcode, cover_url))
            thumb_url = self._normalize_dlsite_thumb_url(
                cover_url,
                display_rj,
                is_unreleased=self._is_future_release_date(item.get("release_date")),
            )
            if thumb_url.startswith(("http://", "https://")):
                thumb_download_pairs.append((cover_cache_rjcode, thumb_url))
        report(94, "写入社团索引")
        def write_circle_index():
            newly_indexed_count = len(aggregated)
            updated_version_group_count = 0
            db = SessionLocal()
            try:
                ensure_not_cancelled()
                catalog = db.query(CircleCatalog).filter(CircleCatalog.circle_id == circle_id).first()
                if catalog is None:
                    catalog = CircleCatalog(circle_id=circle_id)
                    db.add(catalog)
                catalog.circle_name = identity["circle_name"] or circle_query
                catalog.circle_name_normalized = identity["circle_name_normalized"]
                catalog_sources = {flag for item in aggregated.values() for flag in item["source_flags"]}
                if incremental_mode:
                    catalog_sources.update(filter(None, str(catalog.source_mask or "").split(",")))
                catalog.source_mask = ",".join(sorted(catalog_sources))
                catalog.last_indexed_at = datetime.now()
                catalog.last_local_sync_at = datetime.now()

                existing_rows = {
                    row.canonical_rjcode: row
                    for row in db.query(CircleWork).filter(CircleWork.circle_id == circle_id).all()
                }
                confirmed_bonus_rjcodes = self._confirmed_bonus_rjcodes(
                    db, aggregated.keys(), circle_id=circle_id,
                )
                for canonical, item in aggregated.items():
                    current = existing_rows.pop(canonical, None)
                    members = item["official_language_codes"]
                    prior_rows = [current] if current is not None else []
                    for member in sorted(members - {canonical}):
                        obsolete = existing_rows.get(member)
                        if obsolete is not None and not obsolete.is_bonus_work and member not in aggregated:
                            prior_rows.append(existing_rows.pop(member))
                    if incremental_mode and prior_rows:
                        newly_indexed_count -= 1
                        updated_version_group_count += 1
                    row = current
                    if row is None:
                        row = CircleWork(id=str(uuid.uuid4()), circle_id=circle_id, canonical_rjcode=canonical)
                        db.add(row)
                    if incremental_mode or len(prior_rows) > 1:
                        item["source_flags"].update(
                            flag for prior in prior_rows for flag in str(prior.source_mask or "").split(",") if flag
                        )
                        row.source_tags = sorted({tag for prior in prior_rows for tag in prior.source_tags or []})
                        row.created_at = min((prior.created_at for prior in prior_rows if prior.created_at), default=None)
                        row.email_watcher_first_seen_at = min(
                            (prior.email_watcher_first_seen_at for prior in prior_rows if prior.email_watcher_first_seen_at),
                            default=None,
                        )
                    for obsolete in prior_rows:
                        if obsolete is not row:
                            db.delete(obsolete)
                    image_url = item.get("image_url") or ""
                    if image_cache_service.dlsite_cover_stage(image_url) == "released":
                        cover_code = image_cache_service.extract_image_rjcode(image_url)
                        if cover_code:
                            for prior in prior_rows:
                                if image_cache_service.cache_rjcode_for_url(prior.image_url, prior.display_rjcode) != cover_code:
                                    continue
                                variants = ("card", "list") if image_cache_service.dlsite_cover_stage(
                                    str(prior.image_url or "")
                                ) == "preview" else self._legacy_preview_cover_variants(
                                    image_cache_service, prior, cover_code, release_dates_by_rjcode.get(cover_code)
                                    or (item.get("release_date") if cover_code == canonical else ""),
                                )
                                for variant in variants:
                                    image_cache_service.mark_preview_cover(cover_code, variant)
                    row.display_rjcode = item["display_rjcode"]
                    row.title = item["title"]
                    row.maker_id = item["maker_id"]
                    row.maker_name = item["maker_name"]
                    row.image_url = image_url
                    row.price_text = str(item.get("price_text") or "").strip() or None
                    row.is_bonus_work = bool(item.get("is_bonus_work")) or canonical in confirmed_bonus_rjcodes
                    row.has_bonus = bool(item.get("has_bonus"))
                    row.source_mask = ",".join(sorted(item["source_flags"]))
                    row.linked_rjcodes = item["linked_rjcodes"]
                    if item["edition_facts"]:
                        row.edition_facts = list({
                            fact["rjcode"]: fact for fact in [
                                *(row.edition_facts or []), *item["edition_facts"],
                            ]
                        }.values())
                    row.has_kikoeru = bool(item["has_kikoeru"])
                    row.kikoeru_found_rjcodes = list(item["kikoeru_found_rjcodes"] or [])
                    row.kikoeru_subtitle_rjcodes = list(item["kikoeru_subtitle_rjcodes"] or [])
                    row.has_dlsite = bool(item["has_dlsite"] or "dlsite" in item["source_flags"])
                    row.has_asmr_one = bool(item["has_asmr_one"])
                    row.asmr_available_rjcode = item["asmr_available_rjcode"]
                    if row.is_bonus_work and self.normalize_rjcode(row.asmr_available_rjcode) != self.normalize_rjcode(row.display_rjcode):
                        row.asmr_available_rjcode = None
                        row.has_asmr_one = False
                    row.kikoeru_work_id = item["kikoeru_work_id"]
                    row.dlsite_cached_at = datetime.now() if row.has_dlsite else row.dlsite_cached_at
                    row.asmr_one_cached_at = datetime.now() if row.has_asmr_one else row.asmr_one_cached_at
                owned_rows_written = self._upsert_library_owned_rows_from_items(
                    db,
                    aggregated,
                    prune_unmatched=bool(local_owned_stats.get("ready_index_available")),
                )
                if perf:
                    perf.inc("local_owned_rows_written", owned_rows_written)
                    perf.inc(
                        "local_index_ready_available",
                        1 if local_owned_stats.get("ready_index_available") else 0,
                    )
                removed_non_audio = 0
                for code, obsolete in existing_rows.items():
                    if code in non_audio_codes:
                        db.delete(obsolete)
                        removed_non_audio += 1
                    elif not only_new_works and not unchecked_audio_codes.intersection(
                        [code, obsolete.display_rjcode, *(obsolete.linked_rjcodes or [])]
                    ):
                        db.delete(obsolete)
                perf.inc("dlsite_non_audio_removed", removed_non_audio)
                with perf.timed("stage_index_db_commit"):
                    db.flush()
                    self._write_circle_index_release_dates(db, release_dates_by_rjcode)
                    target_seq = self._circle_publication_target(db, circle_id)
                    db.commit()
            except Exception:
                db.rollback()
                log_circle_completion_event(
                    "index_failed",
                    status="failed",
                    summary=f"社团索引失败：{circle_query}",
                    circle_id=circle_id,
                    circle_name=identity["circle_name"] or circle_query,
                    detail={"perf": perf.snapshot()},
                )
                raise
            finally:
                db.close()
            return newly_indexed_count, updated_version_group_count, removed_non_audio, target_seq

        newly_indexed_count, updated_version_group_count, removed_non_audio, target_seq = await asyncio.to_thread(write_circle_index)
        if cover_download_pairs or thumb_download_pairs:
            # 索引换图单独调度，已有的页面封面后台任务不能吞掉本轮正式图。
            self._schedule_circle_cover_cache(f"{circle_id}:index", cover_download_pairs, thumb_download_pairs)

        for code in release_dates_by_rjcode:
            self._metadata_cache.pop(code, None)

        # ★ bonus 字段补刷统一收口在写路径里跑一次：
        # ``_apply_dlsite_bonus_info`` 只覆盖了"本次真正向 DLsite 拉了一次 product 的"
        # 路径，``_fetch_metadata_dict`` 命中本地 cache 时完全不会触发 bonus 拉取，
        # 这就让"老 schema 留下来的存量条目"永远卡在 bonus_info_checked_at=NULL。
        # 浏览路径已经退化成纯 DB 读、不再补刷，所以必须在这里把当前社团里所有
        # 关联 RJ 走 ``_refresh_circle_bonus_fields``：内部会先调
        # ``lazy_refresh_bonus_for_cached_rjcodes`` 补刷 work_metadata，再把
        # 结果同步到 circle_works。
        # P7：bonus 字段补刷后台化。``_refresh_circle_bonus_fields`` 内部会触发
        # ``lazy_refresh_bonus_for_cached_rjcodes`` 即 DLsite ``product/info/ajax`` 拉取，
        # 全社团范围跑通是分钟级开销。前端可在补刷完后再次刷新拿到特典 chip，无需阻塞索引返回。
        bonus_lookup_rjcodes: List[str] = []
        for canonical, item in aggregated.items():
            for code in [
                canonical,
                item.get("display_rjcode") or "",
                *(item.get("linked_rjcodes") or []),
            ]:
                normalized = self.normalize_rjcode(code)
                if normalized and normalized not in bonus_lookup_rjcodes:
                    bonus_lookup_rjcodes.append(normalized)
        report(
            96,
            "已派发后台特典字段补刷任务",
            circle_id=circle_id,
            bonus_lookup_total=len(bonus_lookup_rjcodes),
            bonus_background=True,
        )
        self._schedule_circle_bonus_refresh(circle_id, bonus_lookup_rjcodes)

        report(97, "生成社团视图摘要", circle_id=circle_id)
        from .resource_source_service import get_resource_source_service
        resource_service = get_resource_source_service()
        resource_probe_result: Dict[str, Any] = {"enqueued": 0, "rejected": []}
        with perf.timed("stage_resource_probe_enqueue") if perf else contextlib.nullcontext():
            if incremental_mode:
                # 增量索引只为本轮实际解析/更新的作品组入队；已确认且未变化的组
                # 已在前置筛选阶段复用，不能在这里再次触发 YAAS 探测。
                changed_probe_codes = {
                    code
                    for item in aggregated.values()
                    for code in (
                        [item.get("canonical_rjcode"), item.get("display_rjcode")]
                        + list(item.get("linked_rjcodes") or [])
                    )
                    if self.normalize_rjcode(code)
                }
                if changed_probe_codes:
                    from .circle_subtitle_repair_service import get_circle_subtitle_repair_service
                    resource_probe_result = await asyncio.to_thread(
                        resource_service.enqueue_codes, changed_probe_codes,
                    )
                    await asyncio.to_thread(
                        get_circle_subtitle_repair_service().enqueue_probe_codes,
                        [canonical for canonical, item in aggregated.items() if not item.get("is_bonus_work")
                         and not any(fact.get("work_type") == "MOV" for fact in item["edition_facts"])],
                    )
            else:
                resource_probe_result = await asyncio.to_thread(resource_service.enqueue_circle, circle_id)
        resource_probe_result = resource_probe_result or {"enqueued": 0, "rejected": []}
        rejected_probe_items = list(resource_probe_result.get("rejected") or [])
        if perf:
            perf.inc("resource_probe_enqueued", int(resource_probe_result.get("enqueued") or 0))
            perf.inc("resource_probe_rejected", len(rejected_probe_items))
        if rejected_probe_items:
            report(
                97,
                f"资源探测部分完成：入队 {int(resource_probe_result.get('enqueued') or 0)} 个，"
                f"拒绝 {len(rejected_probe_items)} 个",
                resource_probe_enqueued=int(resource_probe_result.get("enqueued") or 0),
                resource_probe_rejected=len(rejected_probe_items),
                resource_probe_rejections=rejected_probe_items[:10],
            )
        await asyncio.to_thread(self.invalidate_completion_view_cache, circle_id)
        publication = await require_published(target_seq)
        summary = await asyncio.to_thread(self._read_published_completion, circle_id, "index_snapshot", include_dl_only=True)
        summary["downloadable_count"] = sum(1 for item in summary.get("works", [])
            if not item.get("server_owned") and item.get("has_downloadable_source"))
        indexed_counts = {
            "works": len(summary.get("works") or []),
            "local_owned_count": int(summary.get("local_owned_count") or 0),
            "owned_count": int(summary.get("owned_count") or 0),
            "missing_count": int(summary.get("missing_count") or 0),
            "downloadable_count": int(summary.get("downloadable_count") or 0),
            "dl_count": int(summary.get("dl_count") or 0),
        }
        _index_duration_ms = max(0, int((time.monotonic() - _index_start_monotonic) * 1000))
        # P0：完整耗时画像写进 detail.perf，方便后续 SQL 聚合 / Grafana 面板。
        perf_payload = perf.snapshot()
        pending_relations = perf.counters.get("incremental_repair_pending", 0)
        log_circle_completion_event(
            "index_completed",
            status="partial" if pending_relations or rejected_probe_items or unchecked_audio_codes else "success",
            summary=(
                f"本地有 {indexed_counts['local_owned_count']} 个 / "
                f"库存已收录 {indexed_counts['owned_count']} 个 / "
                f"DL 有 {indexed_counts['dl_count']} 个 / "
                f"asmr.one 有 {sum(1 for item in summary.get('works') or [] if item.get('has_asmr_one'))} 个 / "
                f"可下载 {indexed_counts['downloadable_count']} 个 / "
                f"暂无来源 {sum(1 for item in summary.get('works') or [] if not item.get('server_owned') and item.get('has_dlsite') and not item.get('has_downloadable_source', item.get('has_asmr_one')))} 个"
            ),
            circle_id=circle_id,
            circle_name=identity["circle_name"] or circle_query,
            detail={
                "indexed_counts": indexed_counts,
                "local_owned_count": indexed_counts["local_owned_count"],
                "owned_count": indexed_counts["owned_count"],
                "missing_count": indexed_counts["missing_count"],
                "downloadable_count": indexed_counts["downloadable_count"],
                "dl_count": indexed_counts["dl_count"],
                "works_count": indexed_counts["works"],
                "duration_ms": _index_duration_ms,
                "task_duration_ms": _index_duration_ms,
                "perf": perf_payload,
                **self._build_circle_index_log_detail(
                    summary,
                    force_refresh=force_refresh,
                    include_dlsite=include_dlsite,
                    include_kikoeru=include_kikoeru,
                ),
                "only_new_works": bool(only_new_works),
                "existing_indexed_count": len(existing_canonical_rjcodes),
                "skipped_existing_count": skipped_existing,
                "newly_indexed_count": newly_indexed_count,
                "updated_version_group_count": updated_version_group_count,
                "pending_relation_count": pending_relations,
                "non_audio_removed_count": removed_non_audio,
                "audio_type_unconfirmed_count": len(unchecked_audio_codes),
                "resource_probe": {
                    "enqueued": int(resource_probe_result.get("enqueued") or 0),
                    "rejected_count": len(rejected_probe_items),
                    "rejected": rejected_probe_items[:20],
                },
                "published_snapshot_ready": True,
                "publication": publication,
            },
        )
        try:
            logger.info(
                "[社团补全·perf] circle_id=%s duration_ms=%s stages=%s counters=%s",
                circle_id, _index_duration_ms,
                perf_payload.get("stage_ms"),
                perf_payload.get("counters"),
            )
        except Exception:
            logger.debug("[社团补全·perf] 日志输出失败", exc_info=True)
        return {
            "circle_id": circle_id,
            "summary": {
                "circle_name": identity["circle_name"] or circle_query,
                **indexed_counts,
            },
            "indexed_counts": indexed_counts,
            "incremental": {
                "only_new_works": bool(only_new_works),
                "existing_indexed_count": len(existing_canonical_rjcodes),
                "skipped_existing_count": skipped_existing,
                "newly_indexed_count": newly_indexed_count,
                "updated_version_group_count": updated_version_group_count,
                "pending_relation_count": pending_relations,
                "non_audio_removed_count": removed_non_audio,
                "audio_type_unconfirmed_count": len(unchecked_audio_codes),
            },
        }

    async def search_circles(self, keyword: str = "", limit: int = 30) -> List[Dict[str, Any]]:
        """目录和详情共享发布头，读请求不聚合来源作品。"""
        from .circle_completion_read_model import read_recent
        return await asyncio.to_thread(read_recent, SessionLocal, self.normalize_circle_name(keyword), limit)

    @staticmethod
    def _circle_publication_target(db, circle_id: str) -> int:
        from ..models.database import CircleCompletionControl
        control = db.get(CircleCompletionControl, circle_id, populate_existing=True)
        return int(control.requested_seq) if control else 0

    def _current_circle_publication_target(self, circle_id: str) -> int:
        with SessionLocal() as db:
            return self._circle_publication_target(db, circle_id)

    async def _wait_for_published_circle_revision(
        self, circle_id: str, target_seq: int, *, timeout_seconds: float = 12.0,
        cancel_callback: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """只等本次事实事务产生的序号，不追逐后续后台写入。"""
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))

        def state() -> Dict[str, Any]:
            from sqlalchemy import select
            from ..models.database import CircleCompletionControl as Control, CircleCompletionHead as Head
            from .log_sanitizer import sanitize_text_for_log
            with SessionLocal() as db:
                row = db.execute(select(Control, Head).outerjoin(
                    Head, Head.circle_id == Control.circle_id,
                ).where(Control.circle_id == circle_id)).first()
                control, head = row if row is not None else (None, None)
                return {
                    "target_seq": target_seq,
                    "requested_seq": int(control.requested_seq) if control else 0,
                    "applied_seq": int(head.applied_seq) if head and head.revision and head.active_generation else -1,
                    "building": bool(control and control.lease_until and control.lease_until > get_local_now()),
                    "worker_error": sanitize_text_for_log(
                        (control.last_error or "").partition("\n")[0] if control else "", max_length=300,
                    ),
                }

        while True:
            if cancel_callback and cancel_callback():
                raise asyncio.CancelledError()
            publication = await asyncio.to_thread(state)
            remaining = deadline - time.monotonic()
            if publication["applied_seq"] >= target_seq or remaining <= 0:
                return publication
            await asyncio.sleep(min(0.15, remaining))

    def _build_filter_skip_reasons(self, resources: List[Dict[str, Any]]) -> Dict[str, List[str]]:
        config = get_config()
        filter_rules = [rule.model_dump() if hasattr(rule, "model_dump") else dict(rule) for rule in (config.filter.rules or [])]
        file_list = []
        path_map = {}
        for item in resources:
            relative_path = str(item.get("relative_path") or item.get("file_name") or "").strip()
            file_list.append({
                "title": str(item.get("file_name") or ""),
                "path": relative_path,
                "type": item.get("resource_type"),
            })
            path_map[relative_path] = item
        allowed = self.asmr_service.filter_files(file_list, filter_rules) if filter_rules else file_list
        allowed_paths = {str(item.get("path") or item.get("title") or "").strip() for item in allowed}
        reasons: Dict[str, List[str]] = defaultdict(list)
        for relative_path, item in path_map.items():
            ext = str(item.get("file_ext") or "").lower()
            if relative_path not in allowed_paths:
                reasons[relative_path].append("命中过滤规则")
            if ext in {".txt", ".json", ".md"}:
                reasons[relative_path].append("扩展名不推荐")
        return reasons

    async def build_circle_completion_view(
        self,
        circle_id_or_query: str,
        *,
        only_missing: bool = False,
        only_downloadable: bool = False,
        include_dl_only: bool = True,
    ) -> Dict[str, Any]:
        if not self._completion_state_builder_overridden():
            scope = await self._resolve_completion_scope(circle_id_or_query)
            return await asyncio.to_thread(self._read_published_completion, scope, "detail",
                only_missing=only_missing, only_downloadable=only_downloadable, include_dl_only=include_dl_only)
        circle_id_or_query = str(circle_id_or_query or "").strip()
        if not circle_id_or_query:
            raise ValueError("缺少社团标识")
        cache_key = self._completion_view_cache_key(
            circle_id_or_query,
            only_missing=only_missing,
            only_downloadable=only_downloadable,
            include_dl_only=include_dl_only,
        )
        cached_result = self._completion_view_cache.get(cache_key)
        if cached_result is not None:
            self._schedule_view_cover_cache(
                str(cached_result.get("circle_id") or circle_id_or_query),
                cached_result.get("works") or [],
                get_circle_image_cache_service(),
            )
            return deepcopy(cached_result)

        started_at = time.perf_counter()
        last_stage_at = started_at
        stage_costs: Dict[str, int] = {}

        def mark_stage(name: str) -> None:
            nonlocal last_stage_at
            now = time.perf_counter()
            stage_costs[name] = int((now - last_stage_at) * 1000)
            last_stage_at = now

        db = SessionLocal()
        try:
            catalog = db.query(CircleCatalog).filter(CircleCatalog.circle_id == circle_id_or_query).first()
            if catalog is None:
                normalized = self.normalize_circle_name(circle_id_or_query)
                catalog = db.query(CircleCatalog).filter(CircleCatalog.circle_name_normalized == normalized).first()
            if catalog is None:
                raise ValueError("社团索引不存在")

            works = (
                db.query(CircleWork)
                .filter(CircleWork.circle_id == catalog.circle_id)
                .order_by(CircleWork.updated_at.desc())
                .all()
            )
            work_canonical_rjcodes = [row.canonical_rjcode for row in works if str(row.canonical_rjcode or "").strip()]
            owned_rows = (
                {
                    row.canonical_rjcode: row
                    for row in db.query(LibraryOwnedWork)
                    .filter(LibraryOwnedWork.canonical_rjcode.in_(work_canonical_rjcodes))
                    .all()
                }
                if work_canonical_rjcodes else {}
            )
            link_rows = (
                db.query(WorkCanonicalLink)
                .filter(
                    WorkCanonicalLink.evidence_status == "verified",
                    WorkCanonicalLink.canonical_rjcode.in_(work_canonical_rjcodes),
                )
                .all()
                if works else []
            )
            link_map_by_canonical: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
            for link_row in link_rows:
                link_map_by_canonical[str(link_row.canonical_rjcode or "")][str(link_row.linked_rjcode or "")] = {
                    "link_type": str(link_row.link_type or ""),
                    "lang": str(link_row.lang or ""),
                }
            mark_stage("db_query")
            local_download_session_map = self._build_local_download_session_map(db, works, link_map_by_canonical)
            mark_stage("local_download_map")

            metadata_lookup_rjcodes: List[str] = []
            for row in works:
                for candidate in [
                    row.canonical_rjcode,
                    row.display_rjcode,
                    *(row.linked_rjcodes or []),
                    *(link_map_by_canonical.get(str(row.canonical_rjcode or ""), {}).keys()),
                ]:
                    normalized_candidate = self.normalize_rjcode(candidate)
                    if normalized_candidate and normalized_candidate not in metadata_lookup_rjcodes:
                        metadata_lookup_rjcodes.append(normalized_candidate)
            metadata_map_all = self._load_cached_metadata_map(db, metadata_lookup_rjcodes)
            mark_stage("metadata_map")

            # ★ bonus 字段补刷已移到 ``index_circle_catalog`` / ``refresh_circle_works``
            #   写路径里：浏览路径不再做任何外部 HTTP 探测，row.is_bonus_work /
            #   row.has_bonus 直接读 DB 现值即可。
            #   - 旧实现是在这里对每个 ``bonus_info_checked_at IS NULL`` 的条目调
            #     ``lazy_refresh_bonus_for_cached_rjcodes`` "顺手补刷"，DLsite 端
            #     虽有 24h cache，但社团首次浏览仍要等 N 次 product_info_ajax
            #     回来才能渲染，体验和"索引"行为混淆，被用户反馈"点社团特别慢"。
            #   - 现在 bonus 写入只走三条写路径，和 has_kikoeru / has_asmr_one
            #     等其他状态字段对齐：
            #       - index_circle_catalog（建立 / 刷新整个社团索引）
            #       - refresh_circle_works（刷新选中作品）
            #       - email_watcher 直入（_upsert_email_release_work）

            # 注意：详情视图是"纯数据库读"路径，不再做任何 kikoeru / 外部 API 探测。
            # 旧实现里曾经在这里对每个 has_kikoeru=False 的作品同步去 kikoeru 服务器
            # 探一遍（以"顺便回填 has_kikoeru"），结果就是用户点一次社团卡片要等
            # N 个 HTTP 请求，体验和"索引"行为混淆。状态写入应该集中在三个写路径：
            #   - index_circle_catalog（建立 / 刷新整个社团索引）
            #   - refresh_circle_works（刷新选中作品）
            #   - email_watcher 直入（_upsert_email_release_work）
            # 浏览路径只把数据库里的现状直接呈现出来。
            #
            # 这里也顺便给每个作品打 is_new_work 标记，使用与左侧 search_circles
            # 完全一致的口径（email_watcher 来源 + 48h 窗口 + email_watcher_first_seen_at
            # 锚，fallback 到 created_at）。前端 WorkCard / WorkListRow / 工具栏
            # "新作 N" 统一读这一个字段，避免左右两侧出现"左边没有新作但右边
            # 还闪新作特效"这种口径漂移。
            now_local_for_view = get_local_now()
            new_work_window_seconds = 48 * 60 * 60
            # 详情接口必须保持纯读、快返回。封面在索引 / 刷新阶段缓存；
            # 浏览阶段只做本地命中判断，不能再为了补图把整个详情请求拖进网络下载。
            image_cache_service = get_circle_image_cache_service()
            items = []
            for row in works:
                owned_row = owned_rows.get(row.canonical_rjcode)
                local_owned = owned_row is not None
                item = row.to_dict()
                item["circle_name"] = catalog.circle_name
                item["local_owned"] = local_owned
                item["local_folder_size"] = int(getattr(owned_row, "folder_size", 0) or 0) if owned_row else 0
                item["local_file_count"] = int(getattr(owned_row, "file_count", 0) or 0) if owned_row else 0
                item["local_subtitle_present"] = bool(getattr(owned_row, "has_local_subtitles", False)) if owned_row else False
                item["subtitle_file_count"] = int(getattr(owned_row, "subtitle_file_count", 0) or 0) if owned_row else 0
                item["subtitle_dir"] = str(getattr(owned_row, "subtitle_dir", "") or "") if owned_row else ""
                item["owned_paths"] = list((getattr(owned_row, "owned_paths", None) or []) if owned_row else [])
                # is_new_work 计算：必须同时满足 email_watcher 来源 + 锚在 48h 内
                row_tags = row.source_tags
                row_has_email_watcher = isinstance(row_tags, list) and "email_watcher" in row_tags
                row_anchor = row.email_watcher_first_seen_at or row.created_at
                _is_new = False
                if row_has_email_watcher and row_anchor and hasattr(row_anchor, "timestamp"):
                    _age = now_local_for_view.timestamp() - row_anchor.timestamp()
                    _is_new = 0 <= _age <= new_work_window_seconds
                item["is_new_work"] = _is_new
                item["owned_rjcodes"] = self._actual_owned_rjcodes(owned_row)
                item["primary_folder_path"] = owned_row.primary_folder_path if owned_row else ""
                item["has_dlsite"] = True
                local_download = local_download_session_map.get(self.normalize_rjcode(row.canonical_rjcode)) or {}
                item["local_download_ready"] = bool(local_download)
                item["local_download_session_id"] = str(local_download.get("session_id") or "").strip()
                item["local_download_root"] = str(local_download.get("download_root") or "").strip()
                item["local_downloaded_count"] = int(local_download.get("downloaded_count") or 0)
                canonical_info = {
                    "canonical_rjcode": row.canonical_rjcode,
                    "linked_rjcodes": list(row.linked_rjcodes or [row.display_rjcode or row.canonical_rjcode]),
                    "link_map": link_map_by_canonical.get(row.canonical_rjcode) or {},
                }
                metadata_map = {
                    code: metadata_map_all[code]
                    for code in [
                        *canonical_info["linked_rjcodes"],
                        row.canonical_rjcode,
                        row.display_rjcode,
                    ]
                    if code in metadata_map_all
                }
                stored_display_rjcode = self.normalize_rjcode(row.display_rjcode) or self.normalize_rjcode(row.canonical_rjcode)
                item["is_bonus_work"] = bool(getattr(row, "is_bonus_work", False))
                if item["is_bonus_work"]:
                    stored_display_rjcode = self._completion_bonus_display_rjcode(
                        row.canonical_rjcode,
                        stored_display_rjcode,
                        metadata_map,
                    )
                item["display_rjcode"] = stored_display_rjcode
                item["linked_rjcodes"] = list(row.linked_rjcodes or [stored_display_rjcode or row.canonical_rjcode])
                if item["is_bonus_work"] and stored_display_rjcode not in item["linked_rjcodes"]:
                    item["linked_rjcodes"].append(stored_display_rjcode)
                if not str(item.get("title") or "").strip():
                    item["title"] = str((metadata_map.get(stored_display_rjcode) or {}).get("work_name") or row.title or "").strip()
                release_date = str((metadata_map.get(stored_display_rjcode) or {}).get("release_date") or "").strip()
                if not release_date:
                    for metadata in metadata_map.values():
                        release_date = str((metadata or {}).get("release_date") or "").strip()
                        if release_date:
                            break
                item["original_release_date"] = self._completion_original_release_date(row.canonical_rjcode, metadata_map_all)
                item["release_date"] = release_date
                item["is_unreleased"] = self._is_future_release_date(release_date)
                item["price_text"] = str(getattr(row, "price_text", "") or "").strip()
                cover_source_url = item.get("image_url")
                if item["is_bonus_work"]:
                    cover_source_url = str((metadata_map.get(stored_display_rjcode) or {}).get("cover_url") or "")
                normalized_remote_cover = self._normalize_dlsite_cover_url(
                    cover_source_url,
                    stored_display_rjcode or row.canonical_rjcode,
                    is_unreleased=item["is_unreleased"],
                )
                # 始终返回本地缓存 API path。文件缺失时 cover API 会从 DLsite
                # 下载一次并落盘，浏览器不直接请求公网封面。
                cover_cache_rjcode = image_cache_service.cache_rjcode_for_url(
                    normalized_remote_cover,
                    stored_display_rjcode or row.canonical_rjcode,
                )
                if cover_cache_rjcode and cover_cache_rjcode != stored_display_rjcode:
                    self._queue_circle_cover_alias_restore(
                        str(row.circle_id or ""),
                        image_cache_service,
                        cover_cache_rjcode,
                        stored_display_rjcode,
                    )
                local_cover_url = image_cache_service.get_local_url(
                    cover_cache_rjcode,
                    allow_missing=True,
                )
                local_thumb_url = image_cache_service.get_local_url(
                    cover_cache_rjcode,
                    variant="list",
                    allow_missing=True,
                )
                cover_known_missing = (
                    image_cache_service.has_known_missing(cover_cache_rjcode)
                    and image_cache_service.has_known_missing(cover_cache_rjcode, variant="list")
                )
                cover_available = bool(local_cover_url or local_thumb_url) or (
                    bool((metadata_map.get(stored_display_rjcode) or {}).get("cover_url"))
                    and not cover_known_missing
                )
                item["image_url"] = local_cover_url or local_thumb_url or (
                    normalized_remote_cover if cover_available else ""
                )
                item["cover_available"] = cover_available
                item["cover_confirmed_missing"] = bool(item["is_bonus_work"] and cover_known_missing)
                metadata_entry = metadata_map.get(stored_display_rjcode) or {}
                if item["is_bonus_work"] and str(metadata_entry.get("metadata_verification_status") or "").strip().lower() == "verified":
                    item["dlsite_cover_available"] = True if str(metadata_entry.get("cover_url") or "").strip() else None
                else:
                    item["dlsite_cover_available"] = True
                item["thumb_image_url"] = local_thumb_url or local_cover_url or (
                    self._normalize_dlsite_thumb_url(
                        normalized_remote_cover,
                        stored_display_rjcode or row.canonical_rjcode,
                        is_unreleased=item["is_unreleased"],
                    ) if cover_available else ""
                )
                # 远程 URL 单独再露一份给邮件 / 复制链接等场景使用，前端目前没用，
                # 但保留这个字段成本极低，以后扩展邮件预览 / 复制图片链接时不用回头改 API。
                item["remote_image_url"] = normalized_remote_cover
                # 补充 CV 名列表（来自 work_metadata.cvs）
                if not item.get("cvs"):
                    cvs = list((metadata_map.get(stored_display_rjcode) or {}).get("cvs") or [])
                    # 如果当前 display_rjcode 没有 CV，遍历关联链查找
                    if not cvs:
                        for metadata in metadata_map.values():
                            cvs = list((metadata or {}).get("cvs") or [])
                            if cvs:
                                break
                    item["cvs"] = cvs
                item["has_bonus"] = bool(getattr(row, "has_bonus", False))
                if item["is_bonus_work"]:
                    item["cvs"] = []
                item["__release_timestamp"] = self._completion_release_timestamp(item)
                view_canonical_info = {
                    **canonical_info,
                    "linked_rjcodes": item["linked_rjcodes"],
                }
                preferred_variant = next((
                    variant
                    for variant in self._sort_linked_variants(view_canonical_info, stored_display_rjcode or row.canonical_rjcode)
                    if self.normalize_rjcode(variant.get("rjcode")) == stored_display_rjcode
                ), None)
                if preferred_variant is None:
                    preferred_variant = self._pick_display_variant(
                        view_canonical_info,
                        stored_display_rjcode or row.canonical_rjcode,
                        metadata_map,
                    )
                preferred_group = self._variant_group(preferred_variant.get("link_type"), preferred_variant.get("lang"))
                item["preferred_variant"] = {
                    "rjcode": preferred_variant.get("rjcode"),
                    "lang": preferred_variant.get("lang"),
                    "link_type": preferred_variant.get("link_type"),
                    "label": self._variant_label(preferred_variant.get("link_type"), preferred_variant.get("lang")),
                    "group_key": preferred_group["key"],
                    "group_label": preferred_group["label"],
                    "group_short_label": preferred_group["short_label"],
                }
                local_owned_rjcodes = self._actual_owned_rjcodes(owned_row)
                normalized_local_owned_rjcodes: List[str] = []
                for candidate in local_owned_rjcodes:
                    normalized_candidate = self.normalize_rjcode(candidate)
                    if normalized_candidate and normalized_candidate not in normalized_local_owned_rjcodes:
                        normalized_local_owned_rjcodes.append(normalized_candidate)
                item["has_kikoeru"] = bool(local_owned)
                item["kikoeru_found_rjcodes"] = normalized_local_owned_rjcodes if local_owned else []
                item["kikoeru_subtitle_rjcodes"] = normalized_local_owned_rjcodes if item["local_subtitle_present"] else []
                item["source_compare"] = self._build_source_compare(item, view_canonical_info, metadata_map)
                kikoeru_compare = item["source_compare"].get("kikoeru") if isinstance(item["source_compare"], dict) else {}
                server_match_rjcodes = list((kikoeru_compare or {}).get("matched_rjcodes") or (kikoeru_compare or {}).get("all_rjcodes") or [])
                server_match_primary_rjcode = str(
                    (kikoeru_compare or {}).get("matched_rjcode")
                    or (kikoeru_compare or {}).get("primary_rjcode")
                    or (server_match_rjcodes[0] if server_match_rjcodes else "")
                ).strip()
                server_owned = bool(local_owned)
                completion_owned = bool(local_owned)
                owned_primary_rjcode = self._pick_owned_primary_rjcode(
                    view_canonical_info,
                    server_match_primary_rjcode=server_match_primary_rjcode,
                    local_owned_rjcodes=local_owned_rjcodes,
                    local_subtitle_present=bool(item["local_subtitle_present"]),
                    subtitle_dir=str(item.get("subtitle_dir") or ""),
                    primary_folder_path=str(item.get("primary_folder_path") or ""),
                )
                item["owned"] = completion_owned
                item["completion_owned"] = completion_owned
                item["server_owned"] = server_owned
                item["server_match_rjcodes"] = server_match_rjcodes
                item["server_match_primary_rjcode"] = server_match_primary_rjcode
                item["owned_variant"] = self._build_variant_payload_for_rjcode(
                    view_canonical_info,
                    owned_primary_rjcode,
                    metadata_map,
                ) if owned_primary_rjcode else {
                    "rjcode": "",
                    "lang": "",
                    "link_type": "",
                    "group_key": "original",
                    "group_label": "原作优先",
                    "group_short_label": "原作",
                }
                item["subtitle_present"] = bool(item["local_subtitle_present"])
                asmr_compare = item["source_compare"].get("asmr_one") if isinstance(item["source_compare"], dict) else {}
                item["subtitle_repairable"] = False
                item["status_tags"] = [
                    *(["库存已收录"] if local_owned else []),
                    *(["本地已下载"] if item["local_download_ready"] else []),
                    *(["已收录"] if server_owned else ["未收录"]),
                    *(["可下载"] if row.has_asmr_one else ["暂不可下载"]),
                ]
                item["download_plan"] = {"rjcode": row.asmr_available_rjcode or row.display_rjcode} if row.has_asmr_one else None
                item["resource_probe_rjcodes"] = list(dict.fromkeys([
                    row.canonical_rjcode,
                    *[
                        variant["rjcode"]
                        for variant in self._sort_linked_variants(view_canonical_info, stored_display_rjcode)
                        if self._is_displayable_variant(variant.get("link_type"), variant.get("lang"))
                        and self._variant_group(variant.get("link_type"), variant.get("lang"))["key"] != "original"
                        and str((metadata_map.get(variant["rjcode"]) or {}).get("work_name") or "").strip()
                    ],
                ]))
                item["subtitle_translation_rjcodes"] = [
                    variant["rjcode"] for variant in self._sort_linked_variants(view_canonical_info, stored_display_rjcode)
                    if self._variant_group(variant.get("link_type"), variant.get("lang"))["key"] in {"simplified", "traditional"}
                ]
                items.append(item)

            from .resource_source_service import get_resource_source_service
            get_resource_source_service().decorate_items(db, items)
            from .circle_subtitle_repair_service import get_circle_subtitle_repair_service
            get_circle_subtitle_repair_service().decorate_items(db, items)
            self._schedule_view_cover_cache(catalog.circle_id, items, image_cache_service)

            visible_items = []
            for item in items:
                is_unavailable = not bool(item["owned"]) and not bool(item["has_downloadable_source"])
                if only_missing and bool(item["owned"]):
                    continue
                if only_downloadable and not bool(item["has_downloadable_source"]):
                    continue
                if not include_dl_only and is_unavailable:
                    continue
                visible_items.append(item)

            result = {
                "circle_id": catalog.circle_id,
                "circle_name": catalog.circle_name,
                "source_mask": catalog.source_mask or "",
                "last_indexed_at": catalog.last_indexed_at.isoformat() if catalog.last_indexed_at else None,
                "local_owned_count": sum(1 for item in items if item["local_owned"]),
                "server_owned_count": sum(1 for item in items if item["server_owned"]),
                "owned_count": sum(1 for item in items if item["owned"]),
                "missing_count": sum(1 for item in items if not item["owned"]),
                "downloadable_count": sum(1 for item in items if not item["owned"] and item["has_downloadable_source"]),
                "dl_only_count": sum(1 for item in items if not item["owned"] and not item["has_downloadable_source"]),
                "dl_count": sum(1 for item in items if item["has_dlsite"]),
                "filtered_count": len(visible_items),
                "works": visible_items,
            }
            mark_stage("payload_build")
            try:
                json_size = len(json.dumps(result, ensure_ascii=False, default=str).encode("utf-8"))
            except Exception:
                json_size = 0
            # 详情视图全程纯读，不再需要 db.commit()。
            # 写入由 index_circle_catalog / refresh_circle_works / email_watcher 直入负责。
        finally:
            db.close()
        self._completion_view_cache[cache_key] = deepcopy(result)
        elapsed_ms = int((time.perf_counter() - started_at) * 1000)
        if elapsed_ms >= 300:
            logger.info(
                "[社团补全·详情耗时] circle_id=%s works=%s visible=%s elapsed=%sms stages=%s json_bytes=%s filters=%s",
                result.get("circle_id") or circle_id_or_query,
                len(works),
                len(result.get("works") or []),
                elapsed_ms,
                stage_costs,
                json_size,
                {
                    "only_missing": bool(only_missing),
                    "only_downloadable": bool(only_downloadable),
                    "include_dl_only": bool(include_dl_only),
                },
            )
        return result

    def _download_preview_job_snapshot(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "job_id": str(payload.get("job_id") or ""),
            "status": str(payload.get("status") or ""),
            "progress": int(payload.get("progress") or 0),
            "current_step": str(payload.get("current_step") or ""),
            "circle_id": str(payload.get("circle_id") or ""),
            "selected_count": int(payload.get("selected_count") or 0),
            "started_at": payload.get("started_at"),
            "finished_at": payload.get("finished_at"),
            "elapsed_seconds": float(payload.get("elapsed_seconds") or 0),
            "error_message": str(payload.get("error_message") or ""),
            "result": deepcopy(payload.get("result") or {}),
        }

    async def start_download_preview_job(
        self,
        circle_id: str,
        canonical_rjcodes: List[str],
        requested_rjcodes: Optional[Dict[str, List[str]]] = None,
        include_resource_sources: bool = False,
        discovery_only: bool = False,
        refresh: bool = False,
    ) -> Dict[str, Any]:
        job_id = uuid.uuid4().hex
        started_at = datetime.now()
        payload: Dict[str, Any] = {
            "job_id": job_id,
            "status": "pending",
            "progress": 0,
            "current_step": "等待生成下载预览",
            "circle_id": str(circle_id or "").strip(),
            "selected_count": len(canonical_rjcodes or []),
            "started_at": started_at.isoformat(),
            "finished_at": None,
            "elapsed_seconds": 0.0,
            "error_message": "",
            "result": {},
        }
        self._download_preview_jobs[job_id] = payload

        async def runner() -> None:
            payload["status"] = "processing"
            payload["progress"] = 10
            payload["current_step"] = "正在生成下载预览"
            try:
                result = await self.preview_batch_download(
                    circle_id,
                    canonical_rjcodes,
                    requested_rjcodes,
                    include_resource_sources=include_resource_sources,
                    discovery_only=discovery_only,
                    refresh=refresh,
                )
                payload["status"] = "completed"
                payload["progress"] = 100
                payload["current_step"] = "下载预览已生成"
                payload["result"] = result
            except Exception as exc:
                payload["status"] = "failed"
                payload["progress"] = 100
                payload["current_step"] = "下载预览生成失败"
                payload["error_message"] = str(exc)
                logger.warning(
                    "[社团补全·下载预览任务] 失败: job=%s circle_id=%s selected=%s error=%s",
                    job_id,
                    circle_id,
                    len(canonical_rjcodes or []),
                    exc,
                    exc_info=True,
                )
            finally:
                finished_at = datetime.now()
                payload["finished_at"] = finished_at.isoformat()
                payload["elapsed_seconds"] = max(0.0, (finished_at - started_at).total_seconds())

        asyncio.create_task(runner(), name=f"circle-download-preview:{job_id}")
        return self._download_preview_job_snapshot(payload)

    def get_download_preview_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        payload = self._download_preview_jobs.get(str(job_id or "").strip())
        if not isinstance(payload, dict):
            return None
        if payload.get("status") in {"pending", "processing"}:
            try:
                started_at = datetime.fromisoformat(str(payload.get("started_at") or ""))
                payload["elapsed_seconds"] = max(0.0, (datetime.now() - started_at).total_seconds())
            except Exception:
                pass
        return self._download_preview_job_snapshot(payload)

    @staticmethod
    def _load_selected_refresh_rows(circle_id, normalized_codes):
        # 读事务在工作线程内结束，网络阶段只使用脱管对象。
        db = SessionLocal()
        try:
            catalog = db.query(CircleCatalog).filter(CircleCatalog.circle_id == circle_id).first()
            if catalog is None:
                raise ValueError("社团不存在")
            rows = (
                db.query(CircleWork)
                .filter(
                    CircleWork.circle_id == circle_id,
                    CircleWork.canonical_rjcode.in_(normalized_codes),
                )
                .all()
            )
            if not rows:
                raise ValueError("没有找到选中的作品")
            db.expunge_all()
        finally:
            db.close()
        return catalog, rows

    async def refresh_circle_owned_state(
        self,
        circle_id: str,
        canonical_rjcodes: List[str],
        *,
        progress_callback: Optional[Callable[..., None]] = None,
        cancel_callback: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """从库存索引刷新拥有态，并用已有 DLsite 证据补齐缺失的特典归属。"""
        from .activity_log_service import log_circle_completion_event
        from .dlsite_edition_bonus import repair_cached_bonus_parents

        normalized_codes: List[str] = []
        for value in canonical_rjcodes or []:
            code = self.normalize_rjcode(value)
            if code and code not in normalized_codes:
                normalized_codes.append(code)
        if not circle_id:
            raise ValueError("缺少社团标识")
        if not normalized_codes:
            raise ValueError("没有选中要刷新的作品")

        def report(progress: int, step: str, **meta: Any) -> None:
            if progress_callback:
                progress_callback(progress, step, **meta)

        report(5, "读取选中作品", total_count=len(normalized_codes), processed_count=0)
        catalog, rows = await asyncio.to_thread(
            self._load_selected_refresh_rows, circle_id, normalized_codes,
        )

        if cancel_callback and cancel_callback():
            raise RuntimeError("用户取消")

        items_by_canonical: Dict[str, Dict[str, Any]] = {}
        before_by_canonical: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            canonical = self.normalize_rjcode(row.canonical_rjcode)
            if not canonical:
                continue
            source_flags = {flag for flag in str(row.source_mask or "").split(",") if flag}
            items_by_canonical[canonical] = {
                "canonical_rjcode": canonical,
                "display_rjcode": self.normalize_rjcode(row.display_rjcode) or canonical,
                "asmr_available_rjcode": self.normalize_rjcode(row.asmr_available_rjcode),
                "linked_rjcodes": list(row.linked_rjcodes or []),
                "kikoeru_found_rjcodes": list(row.kikoeru_found_rjcodes or []),
                "source_flags": source_flags,
                "is_bonus_work": bool(getattr(row, "is_bonus_work", False)),
            }
            before_by_canonical[canonical] = {
                "has_kikoeru": bool(row.has_kikoeru),
                "found_rjcodes": sorted(self.normalize_rjcode(code) for code in list(row.kikoeru_found_rjcodes or []) if self.normalize_rjcode(code)),
                "subtitle_rjcodes": sorted(self.normalize_rjcode(code) for code in list(row.kikoeru_subtitle_rjcodes or []) if self.normalize_rjcode(code)),
            }

        report(30, "批量查询库存索引", total_count=len(rows), processed_count=0)
        owned_stats = await asyncio.to_thread(self._apply_library_index_owned_state_to_items, items_by_canonical)
        if not owned_stats.get("ready_index_available"):
            raise ValueError("库存索引尚未就绪，无法刷新本地拥有状态")
        if cancel_callback and cancel_callback():
            raise RuntimeError("用户取消")

        report(
            75,
            "写入本地拥有状态",
            total_count=len(rows),
            processed_count=0,
            kikoeru_owned_count=int(owned_stats.get("owned_count") or 0),
        )
        def write_owned_state():
            refreshed_items: List[Dict[str, Any]] = []
            write_db = SessionLocal()
            try:
                now_ts = datetime.now()
                repaired_bonus_parents = repair_cached_bonus_parents(
                    get_dlsite_bonus_probe_service(), write_db, circle_id, items_by_canonical.keys(),
                )
                write_rows = {row.canonical_rjcode: row for row in write_db.query(CircleWork).filter(
                    CircleWork.circle_id == circle_id,
                    CircleWork.canonical_rjcode.in_(items_by_canonical),
                ).all()}
                for row in rows:
                    canonical = self.normalize_rjcode(row.canonical_rjcode)
                    item = items_by_canonical.get(canonical)
                    current = write_rows.get(canonical)
                    if not item or current is None:
                        continue
                    found_rjcodes = [
                        code
                        for code in (self.normalize_rjcode(value) for value in list(item.get("kikoeru_found_rjcodes") or []))
                        if code
                    ]
                    subtitle_rjcodes = [
                        code
                        for code in (self.normalize_rjcode(value) for value in list(item.get("kikoeru_subtitle_rjcodes") or []))
                        if code
                    ]
                    source_flags = set((current.source_mask or "").split(",")) - {""}
                    if item.get("local_owned"):
                        source_flags.add("kikoeru")
                    else:
                        source_flags.discard("kikoeru")

                    previous = before_by_canonical.get(canonical) or {}
                    changed = (
                        bool(previous.get("has_kikoeru")) != bool(item.get("local_owned"))
                        or list(previous.get("found_rjcodes") or []) != sorted(found_rjcodes)
                        or list(previous.get("subtitle_rjcodes") or []) != sorted(subtitle_rjcodes)
                        or canonical in repaired_bonus_parents
                    )
                    current.has_kikoeru = bool(item.get("local_owned"))
                    current.kikoeru_found_rjcodes = found_rjcodes
                    current.kikoeru_subtitle_rjcodes = subtitle_rjcodes
                    current.source_mask = ",".join(sorted(source_flags))
                    current.updated_at = now_ts

                    refreshed_items.append({
                        "canonical_rjcode": canonical,
                        "title": str(row.title or ""),
                        "display_rjcode": str(row.display_rjcode or canonical),
                        "has_kikoeru": bool(item.get("local_owned")),
                        "local_owned": bool(item.get("local_owned")),
                        "server_match_rjcodes": found_rjcodes,
                        "server_match_primary_rjcode": found_rjcodes[0] if found_rjcodes else "",
                        "subtitle_present": bool(subtitle_rjcodes),
                        "local_subtitle_present": bool(item.get("local_subtitle_present")),
                        "local_folder_size": int(item.get("local_folder_size") or 0),
                        "local_file_count": int(item.get("local_file_count") or 0),
                        "subtitle_file_count": int(item.get("subtitle_file_count") or 0),
                        "subtitle_dir": str(item.get("subtitle_dir") or ""),
                        "changed": changed,
                        "change_count": 1 if changed else 0,
                    })

                self._upsert_library_owned_rows_from_items(
                    write_db,
                    items_by_canonical,
                    prune_unmatched=True,
                )
                catalog.last_local_sync_at = now_ts
                catalog.updated_at = now_ts
                write_db.merge(catalog)
                publication_target = 0
                if repaired_bonus_parents:
                    write_db.flush()
                    publication_target = self._circle_publication_target(write_db, circle_id)
                write_db.commit()
            except Exception:
                write_db.rollback()
                raise
            finally:
                write_db.close()
            return refreshed_items, repaired_bonus_parents, publication_target

        refreshed_items, repaired_bonus_parents, publication_target = await asyncio.to_thread(write_owned_state)

        changed_count = sum(1 for item in refreshed_items if item.get("changed"))
        owned_count = int(owned_stats.get("owned_count") or 0)
        repaired_count = len(repaired_bonus_parents)
        for code in repaired_bonus_parents.values():
            self._metadata_cache.pop(code, None)
        await asyncio.to_thread(self.invalidate_completion_view_cache, circle_id)
        publication_pending = False
        if publication_target:
            report(95, "等待特典挂载发布", repaired_bonus_parent_count=repaired_count)
            publication = await self._wait_for_published_circle_revision(
                circle_id, publication_target, cancel_callback=cancel_callback,
            )
            publication_pending = publication["applied_seq"] < publication_target
        report(
            100,
            "本地拥有状态刷新完成",
            total_count=len(rows),
            processed_count=len(rows),
            changed_count=changed_count,
            kikoeru_owned_count=owned_count,
            repaired_bonus_parent_count=repaired_count,
            owned_only=True,
        )
        log_circle_completion_event(
            "refresh_selected_works",
            summary=f"批量刷新本地拥有状态完成：{catalog.circle_name or circle_id}，共 {len(rows)} 个",
            circle_id=circle_id,
            circle_name=catalog.circle_name,
            detail={
                "selected_count": len(normalized_codes),
                "refreshed_count": len(rows),
                "changed_count": changed_count,
                "kikoeru_owned_count": owned_count,
                "owned_only": True,
                "repaired_bonus_parent_count": repaired_count,
                "canonical_rjcodes": normalized_codes[:200],
            },
        )
        return {
            "circle_id": circle_id,
            "circle_name": catalog.circle_name,
            "selected_count": len(normalized_codes),
            "refreshed_count": len(rows),
            "changed_count": changed_count,
            "asmr_available_count": sum(1 for row in rows if row.has_asmr_one),
            "kikoeru_owned_count": owned_count,
            "owned_only": True,
            "repaired_bonus_parent_count": repaired_count,
            "bonus_publication_pending": publication_pending,
            "items": refreshed_items,
        }

    async def _refresh_selected_edition_candidates(self, rows, *, force_refresh):
        semaphore = asyncio.Semaphore(10)

        async def fetch(code):
            async with semaphore:
                product = await self._get_circle_candidate_product(code, refresh=force_refresh)
                fact = await self._circle_edition_candidate(product)
            if not fact:
                return None
            return dict(rjcode=code, title=product.get("work_name") or "",
                        maker_id=fact["maker_id"], maker_name=product.get("maker_name"),
                        source="dlsite", _asmr_checked=True, _edition_fact=fact)

        codes = {code for row in rows if not row.is_bonus_work
                 for code in (row.canonical_rjcode, row.display_rjcode) if code}
        candidates = [item for item in await asyncio.gather(*(fetch(code) for code in sorted(codes))) if item]
        await self._expand_circle_editions(candidates, set(), refresh=force_refresh)
        return candidates

    async def refresh_circle_works(
        self,
        circle_id: str,
        canonical_rjcodes: List[str],
        *,
        force_refresh: bool = False,
        progress_callback: Optional[Callable[..., None]] = None,
        cancel_callback: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        from .activity_log_service import log_circle_completion_event

        normalized_codes = []
        for value in canonical_rjcodes or []:
            code = self.normalize_rjcode(value)
            if code and code not in normalized_codes:
                normalized_codes.append(code)
        if not circle_id:
            raise ValueError("缺少社团标识")
        if not normalized_codes:
            raise ValueError("没有选中要刷新的作品")

        catalog, rows = await asyncio.to_thread(
            self._load_selected_refresh_rows, circle_id, normalized_codes,
        )
        due_preorders = await asyncio.to_thread(load_due_preorder_works, circle_id, normalized_codes)
        preorder_refresh_codes = set().union(*due_preorders.values())
        verified_bonus_rjcodes = await asyncio.to_thread(
            self._load_bonus_rjcodes_for_owned_state, set(normalized_codes),
        )

        try:
            selected_editions = await self._refresh_selected_edition_candidates(rows, force_refresh=force_refresh)
            facts_by_canonical = defaultdict(list)
            candidates_by_canonical = {}
            for item in selected_editions:
                fact = item["_edition_fact"]
                code = item["rjcode"]
                if catalog.circle_id.startswith("RG") and item["maker_id"] != catalog.circle_id:
                    continue
                # 日文发行事实包含自己的语言链，避免受旧反向翻译边影响。
                if fact.get("language_members", {}).get("JPN") == code:
                    canonical = code
                else:
                    relation = await self.resolve_canonical_rj(code, refresh=force_refresh)
                    canonical = self.normalize_rjcode(relation.get("canonical_rjcode")) or code
                facts_by_canonical[canonical].append(fact)
                candidates_by_canonical.setdefault(canonical, item)
            if facts_by_canonical:
                remaining = set(facts_by_canonical) - set(normalized_codes)
                def load_linked_rows():
                    with SessionLocal() as db:
                        linked_rows = db.query(CircleWork).filter(
                            CircleWork.circle_id == circle_id, CircleWork.canonical_rjcode.in_(remaining),
                        ).all() if remaining else []
                        db.expunge_all()
                    return linked_rows

                linked_rows = await asyncio.to_thread(load_linked_rows)
                rows.extend(linked_rows)
                for canonical in sorted(remaining - {row.canonical_rjcode for row in linked_rows}):
                    item = candidates_by_canonical[canonical]
                    rows.append(CircleWork(
                        id=str(uuid.uuid4()), circle_id=circle_id, canonical_rjcode=canonical,
                        display_rjcode=item["rjcode"], title=item["title"], maker_id=item["maker_id"],
                        maker_name=item.get("maker_name"), source_mask="dlsite",
                        has_dlsite=True,
                    ))
            refreshed_items = []
            refreshed_count = 0
            asmr_available_count = 0
            kikoeru_owned_count = 0
            total = len(rows)
            local_owned_items_for_write: Dict[str, Dict[str, Any]] = {}
            local_owned_ready_index_available = False
            released_covers: Dict[str, Tuple[str, str, Tuple[str, ...]]] = {}
            image_cache = get_circle_image_cache_service()

            def _normalize_code_list(values: Any) -> List[str]:
                normalized_codes: List[str] = []
                for value in list(values or []):
                    normalized = self.normalize_rjcode(value)
                    if normalized and normalized not in normalized_codes:
                        normalized_codes.append(normalized)
                return normalized_codes

            def _pick_server_primary(target_rjcodes: List[str], canonical_info_map: Dict[str, Any], fallback_rjcode: str) -> str:
                normalized_targets = _normalize_code_list(target_rjcodes)
                if not normalized_targets:
                    return ""
                for variant in self._sort_linked_variants(canonical_info_map, fallback_rjcode):
                    candidate = self.normalize_rjcode(variant.get("rjcode"))
                    if candidate and candidate in normalized_targets:
                        return candidate
                return normalized_targets[0]

            def _build_refresh_change_details(
                before_snapshot: Dict[str, Any],
                *,
                after_display_rjcode: str,
                after_asmr_rjcode: str,
                after_has_asmr_one: bool,
                after_has_kikoeru: bool,
                after_source_mask: str,
                after_found_rjcodes: List[str],
                after_subtitle_rjcodes: List[str],
                canonical_info_map: Dict[str, Any],
            ) -> List[Dict[str, Any]]:
                changes: List[Dict[str, Any]] = []

                before_asmr_rjcode = str(before_snapshot.get("asmr_available_rjcode") or "").strip()
                before_found_rjcodes = _normalize_code_list(before_snapshot.get("found_rjcodes") or [])
                before_subtitle_rjcodes = _normalize_code_list(before_snapshot.get("subtitle_rjcodes") or [])
                before_server_primary = _pick_server_primary(before_found_rjcodes, canonical_info_map, after_display_rjcode or canonical)
                after_server_primary = _pick_server_primary(after_found_rjcodes, canonical_info_map, after_display_rjcode or canonical)
                before_subtitle_present = bool(before_subtitle_rjcodes)
                after_subtitle_present = bool(after_subtitle_rjcodes)

                if bool(before_snapshot.get("has_kikoeru")) != bool(after_has_kikoeru):
                    changes.append({
                        "key": "server_state",
                        "label": "库存收录",
                        "before": "库存已收录" if bool(before_snapshot.get("has_kikoeru")) else "库存未收录",
                        "after": "库存已收录" if bool(after_has_kikoeru) else "库存未收录",
                        "change_type": "gain" if after_has_kikoeru else "loss",
                    })

                if bool(before_snapshot.get("has_asmr_one")) != bool(after_has_asmr_one):
                    changes.append({
                        "key": "asmr_available",
                        "label": "asmr.one",
                        "before": "可下载" if bool(before_snapshot.get("has_asmr_one")) else "暂无来源",
                        "after": "可下载" if bool(after_has_asmr_one) else "暂无来源",
                        "change_type": "gain" if after_has_asmr_one else "loss",
                    })

                if before_asmr_rjcode != after_asmr_rjcode:
                    changes.append({
                        "key": "asmr_rjcode",
                        "label": "asmr.one RJ",
                        "before": before_asmr_rjcode or "—",
                        "after": after_asmr_rjcode or "—",
                        "change_type": "switch" if before_asmr_rjcode and after_asmr_rjcode else ("gain" if after_asmr_rjcode else "loss"),
                    })

                if str(before_snapshot.get("display_rjcode") or "").strip() != after_display_rjcode:
                    changes.append({
                        "key": "preferred_rjcode",
                        "label": "优先RJ",
                        "before": str(before_snapshot.get("display_rjcode") or "").strip() or "—",
                        "after": after_display_rjcode or "—",
                        "change_type": "switch",
                    })

                if before_server_primary != after_server_primary:
                    changes.append({
                        "key": "server_rjcode",
                        "label": "库存命中 RJ",
                        "before": before_server_primary or "—",
                        "after": after_server_primary or "—",
                        "change_type": "switch" if before_server_primary and after_server_primary else ("gain" if after_server_primary else "loss"),
                    })

                if before_subtitle_present != after_subtitle_present:
                    changes.append({
                        "key": "subtitle_state",
                        "label": "字幕状态",
                        "before": "有" if before_subtitle_present else "无",
                        "after": "有" if after_subtitle_present else "无",
                        "change_type": "gain" if after_subtitle_present else "loss",
                    })

                if str(before_snapshot.get("source_mask") or "").strip() != after_source_mask:
                    before_sources = [flag for flag in str(before_snapshot.get("source_mask") or "").split(",") if flag]
                    after_sources = [flag for flag in str(after_source_mask or "").split(",") if flag]
                    changes.append({
                        "key": "source_mask",
                        "label": "来源集合",
                        "before": before_sources,
                        "after": after_sources,
                        "change_type": "switch",
                    })
                return changes

            def report(progress: int, step: str, **meta: Any):
                if progress_callback:
                    progress_callback(progress, step, **meta)

            report(2, "准备刷新选中作品", total_count=total, processed_count=0, changed_count=0)

            for index, row in enumerate(rows, start=1):
                if cancel_callback and cancel_callback():
                    raise RuntimeError("用户取消")
                canonical = self.normalize_rjcode(row.canonical_rjcode)
                if facts := facts_by_canonical.get(canonical):
                    row.edition_facts = list({fact["rjcode"]: fact for fact in (
                        *(row.edition_facts or ()), *facts,
                    )}.values())
                is_movie = any(entry.get("work_type") == "MOV" and not entry.get("bonus")
                               for entry in (row.edition_facts or []))
                preferred_seed = row.display_rjcode or canonical
                previous_snapshot = {
                    "display_rjcode": str(row.display_rjcode or "").strip(),
                    "asmr_available_rjcode": str(row.asmr_available_rjcode or "").strip(),
                    "has_asmr_one": bool(row.has_asmr_one),
                    "has_kikoeru": bool(row.has_kikoeru),
                    "source_mask": str(row.source_mask or "").strip(),
                    "found_rjcodes": list(row.kikoeru_found_rjcodes or []),
                    "subtitle_rjcodes": list(row.kikoeru_subtitle_rjcodes or []),
                }
                report(
                    min(96, 5 + int(((index - 1) / max(total, 1)) * 88)),
                    f"刷新作品 {index}/{total}",
                    total_count=total,
                    processed_count=index - 1,
                    current_rjcode=canonical,
                    current_display_rjcode=preferred_seed,
                )
                canonical_info = await self.resolve_canonical_rj(canonical, refresh=force_refresh)
                preferred_variant = self._preferred_variant(canonical_info, preferred_seed)

                # ★ P2 优化：只拉 canonical + preferred 两条 metadata。旧实现把
                # [canonical, preferred, asmr_available, *linked_rjcodes] 整链全拉，
                # 翻译版的 product/info/ajax 全部被打一遍。新逻辑下游
                # ``_pick_public_display_variant_and_title`` 对未在 metadata_map 里的
                # variant 用 ``get_product_info`` 拉 title（product.json API，cache 命中，
                # 零成本），不影响 preferred 选择正确性。
                metadata_map: Dict[str, Dict[str, Any]] = {}
                first_pass_preferred = self.normalize_rjcode(preferred_variant.get("rjcode")) or canonical
                load_targets: List[str] = []
                for candidate in [canonical, first_pass_preferred, *sorted(due_preorders.get((circle_id, canonical), ()))]:
                    normalized = self.normalize_rjcode(candidate)
                    if normalized and normalized not in load_targets:
                        load_targets.append(normalized)
                metadata: Dict[str, Any] = {}
                for normalized in load_targets:
                    try:
                        fetched_metadata = await self._fetch_metadata_dict(
                            normalized,
                            refresh=force_refresh or normalized in preorder_refresh_codes,
                        )
                    except Exception:
                        fetched_metadata = {}
                    metadata_map[normalized] = fetched_metadata or {}
                    if fetched_metadata and not metadata:
                        metadata = fetched_metadata
                preferred_variant, preferred_title, allowed_variants = await self._pick_public_display_variant_and_title(
                    canonical_info,
                    canonical or preferred_seed,
                    metadata_map,
                )
                # 二次选出的 preferred 可能不同于 first-pass（title 探测会 fallback 到原作等），
                # 如果二次 preferred 不在 metadata_map 里，按需补拉一次（避免后续 row.title /
                # is_bonus_work / cover 链路缺数据）。
                second_pass_preferred = self.normalize_rjcode(preferred_variant.get("rjcode")) or canonical
                if second_pass_preferred and second_pass_preferred not in metadata_map:
                    try:
                        fetched_metadata = await self._fetch_metadata_dict(
                            second_pass_preferred,
                            refresh=force_refresh or second_pass_preferred in preorder_refresh_codes,
                        )
                    except Exception:
                        fetched_metadata = {}
                    metadata_map[second_pass_preferred] = fetched_metadata or {}
                    if fetched_metadata and not metadata:
                        metadata = fetched_metadata
                linked_rjcodes = [variant["rjcode"] for variant in allowed_variants if variant.get("rjcode")]

                canonical_metadata = metadata_map.get(canonical) or {}
                canonical_bonus_known = bool(
                    canonical_metadata.get("bonus_info_checked_at")
                    or canonical_metadata.get("is_bonus_work")
                )
                is_bonus_work = canonical in verified_bonus_rjcodes or (
                    bool(canonical_metadata.get("is_bonus_work"))
                    if canonical_bonus_known else bool(row.is_bonus_work)
                )
                # 历史展示 RJ 可能已串到特典；不能把它当本体的语言版本继续使用。
                if canonical_bonus_known and not is_bonus_work and bool(
                    (metadata_map.get(second_pass_preferred) or {}).get("is_bonus_work")
                ):
                    preferred_variant = {"rjcode": canonical, "link_type": "original", "lang": "JPN"}
                    preferred_title = str(canonical_metadata.get("work_name") or canonical)
                    allowed_variants = [
                        variant for variant in allowed_variants
                        if not (metadata_map.get(self.normalize_rjcode(variant.get("rjcode"))) or {}).get("is_bonus_work")
                    ]
                    linked_rjcodes = [variant["rjcode"] for variant in allowed_variants if variant.get("rjcode")]
                if is_movie:
                    actual_norm = resolved_asmr_norm = ""
                elif is_bonus_work:
                    exact = self._completion_bonus_display_rjcode(canonical, row.display_rjcode, metadata_map)
                    actual_rjcode = None
                    asmr_probe_status = ASMR_PROBE_STATUS_MISSING
                    if not is_unreleased((metadata_map.get(exact) or metadata).get("release_date")):
                        _, asmr_probe_status = await self.asmr_service.fetch_work_info_with_status(exact)
                    if asmr_probe_status == ASMR_PROBE_STATUS_AVAILABLE:
                        tracks, asmr_probe_status = await self.asmr_service.fetch_track_list_with_status(exact)
                        if tracks:
                            actual_rjcode = exact
                    actual_norm = self.normalize_rjcode(actual_rjcode)
                    preserved_asmr_norm = self.normalize_rjcode(row.asmr_available_rjcode)
                    if preserved_asmr_norm != exact:
                        preserved_asmr_norm = ''
                    resolved_asmr_norm = preserved_asmr_norm if asmr_probe_status == ASMR_PROBE_STATUS_UNAVAILABLE else actual_norm
                else:
                    probe_candidates = await self._build_public_download_probe_candidates(
                        canonical_info,
                        canonical or preferred_seed,
                        metadata_map=metadata_map,
                        extra_candidates=[preferred_variant.get("rjcode"), canonical, row.asmr_available_rjcode, *linked_rjcodes],
                    )
                    actual_rjcode, _, asmr_probe_status = await self._find_public_downloadable_work_with_status(
                        canonical_info,
                        canonical or preferred_seed,
                        metadata_map=metadata_map,
                        extra_candidates=probe_candidates,
                        bypass_cache=True,
                    )
                    actual_norm = self.normalize_rjcode(actual_rjcode)
                    preserved_asmr_norm = self.normalize_rjcode(row.asmr_available_rjcode)
                    resolved_asmr_norm = (
                        preserved_asmr_norm
                        if asmr_probe_status == ASMR_PROBE_STATUS_UNAVAILABLE
                        else actual_norm
                    )

                owned_lookup_rjcodes = _normalize_code_list(row.kikoeru_found_rjcodes or [])
                if not is_bonus_work:
                    try:
                        raw_linked_map = await self.dlsite_service.get_linked_works(
                            canonical,
                            refresh=False,
                        )
                    except Exception:
                        logger.debug(
                            "[社团补全] 读取库存关联候选失败 rj=%s",
                            canonical,
                            exc_info=True,
                        )
                        raw_linked_map = {}
                    owned_lookup_rjcodes = _normalize_code_list([
                        *owned_lookup_rjcodes,
                        *self._inventory_owned_link_candidates(raw_linked_map),
                    ])

                local_state_item = {
                    "canonical_rjcode": canonical,
                    "display_rjcode": self.normalize_rjcode(preferred_variant.get("rjcode")) or canonical or row.display_rjcode,
                    "asmr_available_rjcode": resolved_asmr_norm,
                    "linked_rjcodes": linked_rjcodes or [row.display_rjcode or canonical],
                    # 旧 Kikoeru 命中可能位于 DLsite 已验证语言版本链之外。完整
                    # 刷新仍要把旧值交给 ready 库存索引重新验证，不能先清空候选。
                    "kikoeru_found_rjcodes": list(row.kikoeru_found_rjcodes or []),
                    "owned_lookup_rjcodes": owned_lookup_rjcodes,
                    "source_flags": set(),
                    "is_bonus_work": is_bonus_work,
                }
                local_owned_stats = await asyncio.to_thread(
                    self._apply_library_index_owned_state_to_items, {canonical: local_state_item},
                )
                if local_owned_stats.get("ready_index_available"):
                    local_owned_ready_index_available = True
                    local_owned_items_for_write[canonical] = local_state_item
                found_rjcodes = _normalize_code_list(local_state_item.get("kikoeru_found_rjcodes") or [])
                subtitle_rjcodes = _normalize_code_list(local_state_item.get("kikoeru_subtitle_rjcodes") or [])
                found_titles: Dict[str, str] = {}
                source_flags = {flag for flag in str(row.source_mask or "").split(",") if flag}
                if row.has_dlsite:
                    source_flags.add("dlsite")
                if resolved_asmr_norm:
                    source_flags.add("asmr_one")
                else:
                    source_flags.discard("asmr_one")
                if found_rjcodes:
                    source_flags.add("kikoeru")
                else:
                    source_flags.discard("kikoeru")

                server_match_primary_rjcode = _pick_server_primary(found_rjcodes, canonical_info, preferred_seed or canonical)
                server_title = str(found_titles.get(server_match_primary_rjcode) or "").strip()
                row.display_rjcode = self.normalize_rjcode(preferred_variant.get("rjcode")) or canonical or row.display_rjcode
                preferred_metadata_title = str((metadata_map.get(row.display_rjcode) or {}).get("work_name") or "").strip()
                canonical_metadata_title = str((metadata_map.get(canonical) or {}).get("work_name") or "").strip()
                for candidate_title, candidate_rj in [
                    (server_title, server_match_primary_rjcode),
                    (canonical_metadata_title, canonical),
                    (preferred_title, row.display_rjcode),
                    (preferred_metadata_title, row.display_rjcode),
                    (row.title, row.display_rjcode),
                ]:
                    if self._is_usable_work_title(candidate_rj, candidate_title):
                        row.title = str(candidate_title).strip()
                        break
                row.maker_id = str(metadata.get("maker_id") or row.maker_id or "").strip() or row.maker_id
                row.maker_name = str(metadata.get("maker_name") or row.maker_name or "").strip() or row.maker_name
                display_metadata = metadata_map.get(row.display_rjcode) or metadata or {}
                # 自身类型沿用前面核验的 canonical 结论；附带特典信息可跨语言聚合。
                canonical_metadata_for_row = metadata_map.get(canonical) or {}
                release_date = str(display_metadata.get("release_date") or metadata.get("release_date") or "").strip()
                row.price_text = str(display_metadata.get("price_text") or metadata.get("price_text") or row.price_text or "").strip() or None
                row.is_bonus_work = is_bonus_work
                row.has_bonus = (
                    bool(row.has_bonus)
                    or bool(canonical_metadata_for_row.get("has_bonus"))
                    or bool(display_metadata.get("has_bonus"))
                    or bool(metadata.get("has_bonus"))
                )
                if row.is_bonus_work:
                    # 特典不能继承原作的简中 / 繁中展示 RJ；否则后续浏览会按原作
                    # 元数据取发售日，再被同日分组规则错误挂到另一部作品下。
                    row.display_rjcode = self._completion_bonus_display_rjcode(
                        canonical,
                        row.display_rjcode,
                        metadata_map,
                    )
                    display_metadata = metadata_map.get(row.display_rjcode) or canonical_metadata_for_row
                    release_date = str(display_metadata.get("release_date") or "").strip()
                    row.price_text = str(display_metadata.get("price_text") or row.price_text or "").strip() or None
                    cover_source_url = str(display_metadata.get("cover_url") or "")
                else:
                    cover_source_url = display_metadata.get("cover_url") or metadata.get("cover_url") or row.image_url
                previous_cover_url = row.image_url
                row.image_url = self._normalize_dlsite_cover_url(
                    cover_source_url,
                    row.display_rjcode or canonical,
                    is_unreleased=self._is_future_release_date(release_date),
                )
                verified_released_cover = (
                    display_metadata.get("metadata_verification_status") == "verified"
                    and bool(self._completion_full_release_date(release_date))
                    and not self._is_future_release_date(release_date)
                    and image_cache.dlsite_cover_stage(cover_source_url) == "released"
                )
                release_confirmed = verified_released_cover and row.display_rjcode in preorder_refresh_codes
                if verified_released_cover:
                    cover_code = image_cache.cache_rjcode_for_url(cover_source_url, row.display_rjcode)
                    released_card_url = self._normalize_dlsite_cover_url(cover_source_url, cover_code)
                    released_list_url = self._normalize_dlsite_thumb_url(cover_source_url, cover_code)
                    variants = self._released_cover_refresh_variants(
                        image_cache, cover_code, released_card_url, released_list_url,
                    )
                    if variants:
                        released_covers[cover_code] = (released_card_url, released_list_url, variants)
                refreshed_linked_rjcodes = linked_rjcodes or [row.display_rjcode or canonical]
                if row.is_bonus_work:
                    refreshed_linked_rjcodes = _normalize_code_list([
                        *list(row.linked_rjcodes or []),
                        *refreshed_linked_rjcodes,
                    ])
                row.linked_rjcodes = refreshed_linked_rjcodes
                if row.is_bonus_work and row.display_rjcode not in row.linked_rjcodes:
                    row.linked_rjcodes.append(row.display_rjcode)
                row.has_kikoeru = bool(found_rjcodes)
                row.kikoeru_found_rjcodes = found_rjcodes
                row.kikoeru_subtitle_rjcodes = subtitle_rjcodes
                row.has_asmr_one = bool(resolved_asmr_norm)
                row.asmr_available_rjcode = resolved_asmr_norm or None
                row.source_mask = ",".join(sorted(source_flags))
                row.updated_at = datetime.now()
                if actual_norm:
                    row.asmr_one_cached_at = datetime.now()

                refreshed_count += 1
                if row.has_asmr_one:
                    asmr_available_count += 1
                if row.has_kikoeru:
                    kikoeru_owned_count += 1
                normalized_found_rjcodes = _normalize_code_list(row.kikoeru_found_rjcodes or [])
                normalized_subtitle_rjcodes = _normalize_code_list(row.kikoeru_subtitle_rjcodes or [])
                subtitle_present = bool(normalized_subtitle_rjcodes)
                change_details = _build_refresh_change_details(
                    previous_snapshot,
                    after_display_rjcode=str(row.display_rjcode or "").strip(),
                    after_asmr_rjcode=str(row.asmr_available_rjcode or "").strip(),
                    after_has_asmr_one=bool(row.has_asmr_one),
                    after_has_kikoeru=bool(row.has_kikoeru),
                    after_source_mask=str(row.source_mask or "").strip(),
                    after_found_rjcodes=normalized_found_rjcodes,
                    after_subtitle_rjcodes=normalized_subtitle_rjcodes,
                    canonical_info_map=canonical_info,
                )
                if release_confirmed:
                    change_details.append({
                        "key": "release_date",
                        "label": "发售状态",
                        "before": "未发售",
                        "after": release_date,
                        "change_type": "gain",
                    })
                changed = bool(change_details)
                source_compare = self._build_source_compare({
                    "canonical_rjcode": row.canonical_rjcode,
                    "display_rjcode": row.display_rjcode,
                    "asmr_available_rjcode": row.asmr_available_rjcode,
                    "kikoeru_found_rjcodes": normalized_found_rjcodes,
                    "kikoeru_subtitle_rjcodes": normalized_subtitle_rjcodes,
                    "preferred_variant": preferred_variant,
                }, canonical_info, metadata_map=None)
                refreshed_items.append({
                    "canonical_rjcode": row.canonical_rjcode,
                    "title": row.title or "",
                    "display_rjcode": row.display_rjcode,
                    "preferred_variant_label": (self._variant_group(preferred_variant.get("link_type"), preferred_variant.get("lang")).get("short_label") or "其他"),
                    "has_asmr_one": bool(row.has_asmr_one),
                    "has_kikoeru": bool(row.has_kikoeru),
                    "asmr_available_rjcode": row.asmr_available_rjcode or "",
                    "server_match_rjcodes": normalized_found_rjcodes,
                    "server_match_primary_rjcode": server_match_primary_rjcode,
                    "subtitle_present": subtitle_present,
                    "local_owned": bool(local_state_item.get("local_owned")),
                    "local_folder_size": int(local_state_item.get("local_folder_size") or 0),
                    "local_file_count": int(local_state_item.get("local_file_count") or 0),
                    "local_subtitle_present": bool(local_state_item.get("local_subtitle_present")),
                    "subtitle_file_count": int(local_state_item.get("subtitle_file_count") or 0),
                    "subtitle_dir": str(local_state_item.get("subtitle_dir") or ""),
                    "changed": changed,
                    "change_count": len(change_details),
                    "change_flags": {
                        "server_state_changed": any(change.get("key") == "server_state" for change in change_details),
                        "server_rjcode_changed": any(change.get("key") == "server_rjcode" for change in change_details),
                        "subtitle_state_changed": any(change.get("key") == "subtitle_state" for change in change_details),
                        "asmr_state_changed": any(change.get("key") in {"asmr_available", "asmr_rjcode"} for change in change_details),
                        "preferred_rj_changed": any(change.get("key") == "preferred_rjcode" for change in change_details),
                    },
                    "change_details": change_details,
                    "source_compare": source_compare,
                })
                report(
                    min(96, 5 + int((index / max(total, 1)) * 88)),
                    f"已刷新 {index}/{total}",
                    total_count=total,
                    processed_count=index,
                    changed_count=len([item for item in refreshed_items if item.get("changed")]),
                    current_rjcode=canonical,
                    current_display_rjcode=row.display_rjcode,
                    asmr_available_count=asmr_available_count,
                    kikoeru_owned_count=kikoeru_owned_count,
                    force_refresh=bool(force_refresh),
                )

            # === 阶段 C：短写事务 ===
            # 把脱管的 rows / catalog 一次性 merge 回库并 commit；写锁仅在 commit 期间
            # 短暂持有，全程不阻塞其他写库的接口（任务中心、操作日志、邮件监听等）。
            # 封面由 /cover 缺失回退链路按需缓存。状态刷新不能在结果落库前等待
            # 非关键图片网络 IO，否则单个封面连接卡住会让整个任务停在 93%。
            if cancel_callback and cancel_callback():
                raise RuntimeError("用户取消")
            report(
                95,
                "写入刷新结果",
                total_count=total,
                processed_count=refreshed_count,
                asmr_available_count=asmr_available_count,
                kikoeru_owned_count=kikoeru_owned_count,
            )
            def write_selected_works():
                now_ts = datetime.now()
                catalog.last_indexed_at = now_ts
                catalog.updated_at = now_ts
                write_db = SessionLocal()
                try:
                    for refreshed_row in rows:
                        write_db.merge(refreshed_row)
                    if local_owned_items_for_write:
                        self._upsert_library_owned_rows_from_items(
                            write_db,
                            local_owned_items_for_write,
                            prune_unmatched=local_owned_ready_index_available,
                        )
                    write_db.merge(catalog)
                    write_db.commit()
                except Exception:
                    write_db.rollback()
                    raise
                finally:
                    write_db.close()

            await asyncio.to_thread(write_selected_works)

            async def update_released_cover(code, cover_url, thumb_url, variants):
                for variant in variants:
                    image_cache.mark_preview_cover(code, variant)
                if "card" in variants:
                    if not await image_cache.download_one(code, cover_url, force=True):
                        return
                if "list" in variants and not image_cache.has_released_source(code, "list", thumb_url):
                    await image_cache.download_one(code, thumb_url, variant="list", force=True)

            if released_covers:
                await asyncio.gather(*(
                    update_released_cover(code, *cover) for code, cover in released_covers.items()
                ))

            # ★ bonus 字段补刷（和 index_circle_catalog 保持一致）：
            # 浏览路径已经退化成纯 DB 读、不再做 lazy_refresh，所以"刷新选中作品"
            # 这条写路径必须把存量 ``bonus_info_checked_at IS NULL`` 的行补齐。
            # ``_refresh_circle_bonus_fields`` 内部走 ``lazy_refresh_bonus_for_cached_rjcodes``
            # 同步到 circle_works。这里只刷新选中的 canonical，scope 给 helper 收窄。
            #
            # ★ 关键：``force=True``——
            # 用户主动点"刷新选中作品"是修复存量错误数据的入口。如果只看
            # ``bonus_info_checked_at IS NULL``，对历史上 ``get_product_bonus_info``
            # 异常吞错（HTTP 失败被错误打了时间戳）导致 ``is_bonus_work=False``
            # 卡死的条目永远救不回来。这里透传 force 让 lazy_refresh 重新拉一次
            # product/info/ajax，DLsite 端 24h cache + inflight 去重防止雪崩。
            # ``index_circle_catalog`` 默认链路保持 force=False，是增量补救语义。
            if cancel_callback and cancel_callback():
                raise RuntimeError("用户取消")
            report(
                97,
                "更新特典状态",
                total_count=total,
                processed_count=refreshed_count,
                asmr_available_count=asmr_available_count,
                kikoeru_owned_count=kikoeru_owned_count,
            )
            bonus_lookup_rjcodes: List[str] = []
            for refreshed_row in rows:
                for code in [
                    refreshed_row.canonical_rjcode,
                    refreshed_row.display_rjcode,
                    *(refreshed_row.linked_rjcodes or []),
                ]:
                    normalized = self.normalize_rjcode(code)
                    if normalized and normalized not in bonus_lookup_rjcodes:
                        bonus_lookup_rjcodes.append(normalized)
            await self._refresh_circle_bonus_fields(
                circle_id,
                bonus_lookup_rjcodes,
                canonical_filter=[row.canonical_rjcode for row in rows],
                force=True,
            )

            changed_count = len([item for item in refreshed_items if item.get("changed")])
            report(
                100,
                "批量刷新完成",
                total_count=total,
                processed_count=refreshed_count,
                changed_count=changed_count,
                asmr_available_count=asmr_available_count,
                kikoeru_owned_count=kikoeru_owned_count,
                force_refresh=bool(force_refresh),
            )

            log_circle_completion_event(
                "refresh_selected_works",
                summary=f"批量刷新社团作品状态完成：{catalog.circle_name or circle_id}，共 {refreshed_count} 个",
                circle_id=circle_id,
                circle_name=catalog.circle_name,
                detail={
                    "selected_count": len(normalized_codes),
                    "refreshed_count": refreshed_count,
                    "changed_count": changed_count,
                    "asmr_available_count": asmr_available_count,
                    "kikoeru_owned_count": kikoeru_owned_count,
                    "force_refresh": bool(force_refresh),
                    "canonical_rjcodes": normalized_codes[:200],
                    "refreshed_items": refreshed_items[:50],
                },
            )
            await asyncio.to_thread(self.invalidate_completion_view_cache, circle_id)
            return {
                "circle_id": circle_id,
                "circle_name": catalog.circle_name,
                "selected_count": len(normalized_codes),
                "refreshed_count": refreshed_count,
                "changed_count": changed_count,
                "asmr_available_count": asmr_available_count,
                "kikoeru_owned_count": kikoeru_owned_count,
                "force_refresh": bool(force_refresh),
                "items": refreshed_items,
            }
        except Exception:
            # 阶段 A 的 session 已经在读完 rows / catalog 后立即 close，循环 + 写阶段
            # 都用独立的 short session，所以这里没有 db 需要 rollback——直接向上抛。
            raise

    async def list_recent_indexes(self, limit: int = 20) -> List[Dict[str, Any]]:
        return await self.search_circles("", limit=limit)


_circle_completion_service: Optional[CircleCompletionService] = None


def get_circle_completion_service() -> CircleCompletionService:
    global _circle_completion_service
    if _circle_completion_service is None:
        _circle_completion_service = CircleCompletionService()
    return _circle_completion_service
