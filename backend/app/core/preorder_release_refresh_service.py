"""预售作品到正式发售的低频刷新。"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import or_

from ..models.database import CircleWork, SessionLocal, WorkMetadata
from .circle_image_cache_service import get_circle_image_cache_service
from .release_dates import release_date_window

logger = logging.getLogger(__name__)


SHANGHAI = ZoneInfo("Asia/Shanghai")


def load_due_preorder_works(
    circle_id: str | None = None,
    selected_codes: list[str] | None = None,
    *,
    today: date | None = None,
) -> dict[tuple[str, str], set[str]]:
    """按各版本自己的预告日期筛选，只返回需要重查的 RJ。"""
    current = today or datetime.now(SHANGHAI).date()
    cache = get_circle_image_cache_service()
    due = defaultdict(set)
    with SessionLocal() as db:
        query = db.query(
            CircleWork.circle_id, CircleWork.canonical_rjcode, CircleWork.display_rjcode,
            CircleWork.image_url, WorkMetadata.rjcode, WorkMetadata.release_date, WorkMetadata.cover_url,
        ).join(WorkMetadata, or_(
            WorkMetadata.rjcode == CircleWork.canonical_rjcode,
            WorkMetadata.rjcode == CircleWork.display_rjcode,
        )).filter(WorkMetadata.release_date.is_not(None))
        if circle_id is not None:
            query = query.filter(CircleWork.circle_id == circle_id)
        if selected_codes is not None:
            query = query.filter(CircleWork.canonical_rjcode.in_(selected_codes))
        for row in query.yield_per(1000):
            window = release_date_window(row.release_date, today=current)
            if not window or not window[0] <= current <= window[1]:
                continue
            # 精确日期当天，用官方预告图路径区分尚待核对的记录和正式发售资料。
            visible_code = row.display_rjcode or row.canonical_rjcode
            still_preorder = (
                window[0] != window[1]
                or cache.dlsite_cover_stage(row.cover_url) == "preview"
                or (row.rjcode == visible_code and cache.dlsite_cover_stage(row.image_url) == "preview")
            )
            if still_preorder:
                due[row.circle_id, row.canonical_rjcode].add(row.rjcode)
    return dict(due)


class PreorderReleaseRefreshService:
    """每天上海时间零点定向核对进入发售区间的作品。"""

    TIMEZONE = SHANGHAI

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._run_lock = asyncio.Lock()

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(
            self._run_loop(),
            name="preorder-release-refresh",
        )

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run_loop(self) -> None:
        while True:
            await asyncio.sleep(self._seconds_until_next_midnight())
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[预售发售刷新] 每日刷新异常", exc_info=True)

    @classmethod
    def _seconds_until_next_midnight(cls, now: Optional[datetime] = None) -> float:
        current = now or datetime.now(cls.TIMEZONE)
        current = current.astimezone(cls.TIMEZONE)
        tomorrow = current.date() + timedelta(days=1)
        target = datetime.combine(tomorrow, time.min, tzinfo=cls.TIMEZONE)
        return max(1.0, (target - current).total_seconds())

    async def _run_once(self) -> list[str]:
        if self._run_lock.locked():
            return []
        async with self._run_lock:
            due = await asyncio.to_thread(load_due_preorder_works)
            if not due:
                return []

            from .circle_completion_service import get_circle_completion_service

            service = get_circle_completion_service()
            codes_by_circle = defaultdict(list)
            for circle_id, canonical in sorted(due):
                codes_by_circle[circle_id].append(canonical)

            refreshed: list[str] = []
            for circle_id, codes in codes_by_circle.items():
                try:
                    await service.refresh_circle_works(circle_id, codes)
                    refreshed.extend(codes)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("[预售发售刷新] 定向刷新失败 circle=%s", circle_id, exc_info=True)
            return refreshed


_service_instance: Optional[PreorderReleaseRefreshService] = None


def get_preorder_release_refresh_service() -> PreorderReleaseRefreshService:
    global _service_instance
    if _service_instance is None:
        _service_instance = PreorderReleaseRefreshService()
    return _service_instance
