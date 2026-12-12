"""社团下载的语言发现与精确版本计划。归组编号不代表下载目标。"""
import asyncio
import os
import re
from copy import deepcopy

from ..models.database import CircleCatalog, CircleWork


class CircleDownloadPreviewMixin:
    def _download_rjcode(self, value):
        """预览链路只接受可解析成完整 RJ 编号的值，拒绝把原始脏文本落库。"""
        normalized = self.normalize_rjcode(value)
        return normalized if re.fullmatch(r"[RVB]J(?:\d{6}|\d{8})", normalized) else ""

    def _unreleased_download_codes(self, codes):
        from .circle_completion_service import SessionLocal
        from ..models.database import WorkMetadata
        from .release_dates import is_unreleased

        with SessionLocal() as db:
            return {row.rjcode for row in db.query(WorkMetadata).filter(
                WorkMetadata.rjcode.in_(codes)).all() if is_unreleased(row.release_date)}

    def _sync_download_version_links(self, context, links):
        """预览发现的已验证语言链同步到社团索引，不改变作品归组身份。"""
        from uuid import uuid4
        from datetime import datetime
        from sqlalchemy.dialects.postgresql import insert
        from .circle_completion_service import SessionLocal
        from ..models.database import WorkCanonicalLink

        canonical = self._download_rjcode(context.get('canonical_rjcode'))
        if not canonical:
            return
        valid_links = []
        for item in links:
            code = self._download_rjcode(item.get('rjcode'))
            if code and item.get('work_type') in {
                'original', 'translation', 'child_translation', 'official_edition'
            }:
                valid_links.append({**item, 'rjcode': code})
        codes = list(dict.fromkeys([canonical, *[item['rjcode'] for item in valid_links]]))
        with SessionLocal() as db:
            affected = db.query(CircleWork).filter(
                CircleWork.canonical_rjcode == canonical,
                CircleWork.is_bonus_work.isnot(True)).all()
            for item in valid_links:
                statement = insert(WorkCanonicalLink).values(
                    id=str(uuid4()), canonical_rjcode=canonical, linked_rjcode=item['rjcode'],
                    link_type=item['work_type'], lang=item.get('lang') or '',
                    evidence_source=item.get('evidence_source') or 'dlsite',
                    evidence_status='verified', cached_at=datetime.now())
                db.execute(statement.on_conflict_do_update(
                    index_elements=['canonical_rjcode', 'linked_rjcode'],
                    set_={field: getattr(statement.excluded, field) for field in (
                        'link_type', 'lang', 'evidence_source', 'evidence_status', 'cached_at')}))
            for row in affected:
                row.linked_rjcodes = list(dict.fromkeys([*(row.linked_rjcodes or []), *codes]))
            affected_circles = {row.circle_id for row in affected}
            db.commit()
        for code in codes:
            self._canonical_cache.pop(code, None)
        for circle_id in affected_circles:
            self.invalidate_completion_view_cache(circle_id)

    def _download_preview_context(self, circle_id, canonical):
        from .circle_completion_service import SessionLocal
        canonical = self._download_rjcode(canonical)
        if not canonical:
            raise ValueError("作品 RJ 编号无效")
        with SessionLocal() as db:
            catalog = db.query(CircleCatalog).filter_by(circle_id=circle_id).first()
            row = db.query(CircleWork).filter_by(circle_id=circle_id, canonical_rjcode=canonical).first()
            if catalog is None or row is None:
                raise ValueError("社团作品不存在")
            facts = row.edition_facts or []
            return dict(circle_id=circle_id, circle_name=catalog.circle_name,
                        canonical_rjcode=canonical, display_rjcode=canonical if row.is_bonus_work else row.display_rjcode or canonical,
                        title=row.title, is_bonus_work=bool(row.is_bonus_work),
                        is_movie=any(fact.get("work_type") == "MOV" for fact in facts),
                        edition_rjcodes=list(dict.fromkeys([canonical, row.display_rjcode, *(row.linked_rjcodes or [])]))
                        if any(fact.get("group_id") for fact in facts) else [])

    def _download_preview_limiter(self):
        if not hasattr(self, '_version_preview_semaphore'):
            self._version_preview_semaphore = asyncio.Semaphore(4)
        return self._version_preview_semaphore

    def _asmr_download_language(self, work_info, rjcode):
        if (work_info.get('source_type') != 'DLSITE'
                or self._download_rjcode(work_info.get('source_id')) != rjcode):
            return ''
        editions = work_info.get('language_editions') or []
        if isinstance(editions, dict):
            editions = editions.values()
        langs = {}
        for edition in editions:
            if not isinstance(edition, dict) or self._download_rjcode(edition.get('workno')) != rjcode:
                continue
            lang = str(edition.get('lang') or '').strip()
            if lang and lang.upper() != 'UNKNOWN':
                langs[lang] = None
        if langs:
            return ','.join(langs)
        info = work_info.get('translation_info') or {}
        lang = str(info.get('lang') or '').strip() if isinstance(info, dict) else ''
        return lang if lang.upper() != 'UNKNOWN' else ''

    def _dlsite_product_language(self, product, rjcode):
        """只从 DLsite 返回的目标商品 JSON 读取自身语言，不继承父作品。"""
        if not isinstance(product, dict) or self._download_rjcode(product.get('workno')) != rjcode:
            return ''
        editions = product.get('editions') or []
        if isinstance(editions, dict):
            editions = editions.values()
        edition_languages = {
            language
            for edition in editions
            if isinstance(edition, dict)
            and self._download_rjcode(edition.get('workno')) == rjcode
            and (language := str(edition.get('lang') or '').strip())
            and language.upper() != 'UNKNOWN'
        }
        if len(edition_languages) == 1:
            return next(iter(edition_languages))
        if len(edition_languages) > 1:
            return ''
        translation_info = product.get('translation_info')
        language = str(translation_info.get('lang') or '').strip() if isinstance(translation_info, dict) else ''
        if language and language.upper() != 'UNKNOWN':
            return language
        language = str(product.get('lang_options') or '').strip()
        return language if language and language.upper() != 'UNKNOWN' else ''

    def _describe_download_versions(self, versions):
        from .circle_completion_service import SessionLocal
        from ..models.database import ASMRResourceRecord, LibraryOwnedWork, ResourceSourceProbe, WorkCanonicalLink
        from ..models.link_sheet import LinkSheetCurrent
        from .resource_source_service import SOURCE, VERSION
        from .asmr_download_service import ASMRDownloadService
        from sqlalchemy import or_, cast
        from sqlalchemy.dialects.postgresql import JSONB
        codes = list(dict.fromkeys(item['rjcode'] for item in versions))
        with SessionLocal() as db:
            sheet_codes = {code for code, in db.query(LinkSheetCurrent.rjcode).filter(
                LinkSheetCurrent.rjcode.in_(codes), LinkSheetCurrent.enabled.is_(True)).all()}
            # ASMRWork.work_status 是 cataloged/downloaded 等工作流状态，不是资源可用结论。
            asmr = {code for (code,) in db.query(ASMRResourceRecord.work_rjcode).filter(
                ASMRResourceRecord.work_rjcode.in_(codes),
                ASMRResourceRecord.source_workno == ASMRResourceRecord.work_rjcode,
                ASMRResourceRecord.source_provider == 'asmr.one',
                ASMRResourceRecord.remote_url.isnot(None), ASMRResourceRecord.remote_url != '').distinct().all()}
            asmr.update(code for (code,) in db.query(CircleWork.asmr_available_rjcode).filter(
                CircleWork.asmr_available_rjcode.in_(codes), CircleWork.has_asmr_one.is_(True),
                or_(CircleWork.is_bonus_work.isnot(True),
                    CircleWork.canonical_rjcode == CircleWork.asmr_available_rjcode)).distinct().all())
            owned = set()
            for row in db.query(LibraryOwnedWork).filter(or_(
                    LibraryOwnedWork.canonical_rjcode.in_(codes),
                    *(cast(LibraryOwnedWork.owned_rjcodes, JSONB).contains([code]) for code in codes))).all():
                owned.update(row.owned_rjcodes or [row.canonical_rjcode])
            sources = {row.rjcode: row for row in db.query(ResourceSourceProbe).filter(
                ResourceSourceProbe.source == SOURCE, ResourceSourceProbe.probe_version == VERSION,
                ResourceSourceProbe.rjcode.in_(codes)).all()}
            languages_by_code = {}
            for linked_code, language in db.query(
                    WorkCanonicalLink.linked_rjcode, WorkCanonicalLink.lang).filter(
                        WorkCanonicalLink.linked_rjcode.in_(codes),
                        WorkCanonicalLink.evidence_status == 'verified',
                        WorkCanonicalLink.link_type.in_(
                            ('original', 'translation', 'child_translation', 'official_edition')),
                        WorkCanonicalLink.lang.isnot(None), WorkCanonicalLink.lang != '').all():
                normalized_language = str(language or '').strip()
                if normalized_language:
                    languages_by_code.setdefault(linked_code, set()).add(normalized_language)
            for item in versions:
                code = item['rjcode']
                source = sources.get(code)
                if str(item.get('language_label') or '').strip().lower() in {
                        '', '未知语言', 'unknown', 'undefined', 'null', 'n/a'}:
                    languages = languages_by_code.get(code, set())
                    if len(languages) == 1:
                        language = next(iter(languages))
                        item['language'] = language
                        item['language_label'] = ASMRDownloadService._language_label(language)
                item['owned'] = code in owned
                item['resource_sources'] = ([{'id': 'asmr.one', 'label': 'asmr.one'}]
                    if code in asmr and not item.get('is_movie') else [])
                if source and any(group.get('complete') for group in source.candidates or []):
                    item['resource_sources'].append({'id': SOURCE, 'label': 'YAAS'})
                if code in sheet_codes:
                    item['resource_sources'].append({'id': 'link_sheet', 'label': '妙蛙种子'})
                item['probe_status'] = ('available' if item['resource_sources'] else
                    source.status if source else 'pending')
        return versions

    async def _discover_download_versions(self, context, clicked, refresh=False):
        """合并 DLsite 语言关系与源站实际收录关系；特典不扩散关联。"""
        clicked = self._download_rjcode(clicked)
        if not clicked:
            return []
        context = {**context, 'canonical_rjcode': self._download_rjcode(context.get('canonical_rjcode'))}
        if not context['canonical_rjcode']:
            return []
        if clicked in await asyncio.to_thread(self._unreleased_download_codes, [clicked]):
            return []
        versions = {clicked: dict(rjcode=clicked, title=context['title'], language_label='未知语言')}
        error = ''
        verified_links = []
        source_available = set()
        if not context['is_bonus_work']:
            from .asmr_resource_service import ASMRSourceUnavailableError

            async def fetch_links():
                async with self._download_preview_limiter():
                    return await self.dlsite_service.get_linked_works(clicked, refresh=refresh)

            async def fetch_seed(code):
                async with self._download_preview_limiter():
                    return await self.asmr_resource_service._get_remote_source_payload(code, refresh=refresh)

            seeds = () if context.get("is_movie") else dict.fromkeys([clicked, context['canonical_rjcode']])
            unreleased = await asyncio.to_thread(self._unreleased_download_codes, list(seeds))
            seeds = [seed for seed in seeds if seed not in unreleased]
            linked, *payloads = await asyncio.gather(
                fetch_links(), *(fetch_seed(seed) for seed in seeds), return_exceptions=True)
            try:
                if isinstance(linked, BaseException):
                    raise linked
                for link in linked.values():
                    data = link if isinstance(link, dict) else link.to_dict()
                    code = self._download_rjcode(data.get('workno'))
                    if (code and data.get('work_type') in {
                        'original', 'translation', 'child_translation', 'official_edition'
                    }
                            and data.get('evidence_status') == 'verified'):
                        versions[code] = dict(rjcode=code, title=data.get('title') or code,
                                              language_label=data.get('lang') or '未知语言')
                        verified_links.append({**data, 'rjcode': code})
            except Exception as exc:
                error = str(exc)
            # language_editions 是发行列表，不等于源站收录列表。
            # 只使用源站明确列出的 other_language_editions_in_db，不能以本地
            # 是否曾下载/缓存过文件来判定该语言是否可下载。
            # 展示编号可能是尚未收录的翻译发行页；原作的收录关系仍可指向真实译本。
            for seed, payload in zip(seeds, payloads):
                try:
                    if isinstance(payload, BaseException):
                        raise payload
                    work_info, _ = payload
                    source_available.add(seed)
                    current = versions.setdefault(seed, dict(rjcode=seed, title=work_info.get('title') or seed,
                                                            language_label='未知语言'))
                    if current['language_label'] in {'', '未知语言', 'UNKNOWN'}:
                        current['language_label'] = self._asmr_download_language(work_info, seed) or '未知语言'
                    for edition in work_info.get('other_language_editions_in_db') or []:
                        if edition.get('source_type') != 'DLSITE':
                            continue
                        code = self._download_rjcode(edition.get('source_id'))
                        if not code:
                            continue
                        source_available.add(code)
                        previous = versions.get(code) or {}
                        language = previous.get('language_label')
                        if not language or language == '未知语言':
                            language = edition.get('lang') or '未知语言'
                        versions[code] = dict(rjcode=code, title=edition.get('title') or previous.get('title') or code,
                                              language_label=language)
                        if not any(link['rjcode'] == code for link in verified_links):
                            verified_links.append(dict(rjcode=code, lang=language,
                                work_type='original' if edition.get('is_original') else 'translation',
                                evidence_source='asmr.one'))
                except ValueError:
                    pass
                except ASMRSourceUnavailableError as exc:
                    error = str(exc)
            if verified_links:
                await asyncio.to_thread(self._sync_download_version_links, context, verified_links)
        unreleased = await asyncio.to_thread(self._unreleased_download_codes, list(versions))
        descriptors = [dict(context, **versions[code], requested_rjcode=clicked, clicked_rjcode=clicked,
                     resolved_rjcode=code, selected_version=code == clicked,
                     discovery_only=True, discovery_error=error, probe_status='pending')
                for code in [clicked, *sorted(set(versions) - {clicked})] if code not in unreleased]
        descriptors = await asyncio.to_thread(self._describe_download_versions, descriptors)
        for item in descriptors:
            if item['rjcode'] in source_available:
                if not any(source['id'] == 'asmr.one' for source in item['resource_sources']):
                    item['resource_sources'].insert(0, {'id': 'asmr.one', 'label': 'asmr.one'})
                item['probe_status'] = 'available'
        return descriptors

    async def preview_download_version(self, circle_id, canonical_rjcode, rjcode, *, include_resource_sources=True):
        if not hasattr(self, '_version_preview_inflight'):
            self._version_preview_inflight = {}
        key = (circle_id, canonical_rjcode, self.normalize_rjcode(rjcode), include_resource_sources)
        task = self._version_preview_inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._preview_download_version(
                circle_id, canonical_rjcode, rjcode, include_resource_sources=include_resource_sources))
            self._version_preview_inflight[key] = task
            task.add_done_callback(lambda done: self._version_preview_inflight.pop(key, None))
        return deepcopy(await asyncio.shield(task))

    async def _preview_download_version(self, circle_id, canonical_rjcode, rjcode, *, include_resource_sources=True,
                                        available_sources=None, sheet_plans=None, preview_context=None):
        context = preview_context or await asyncio.to_thread(self._download_preview_context, circle_id, canonical_rjcode)
        target = self.normalize_rjcode(rjcode)
        if not target:
            raise ValueError('无效的下载 RJ')
        if target in await asyncio.to_thread(self._unreleased_download_codes, [target]):
            raise ValueError('未发售作品不探测下载来源')
        if context['is_bonus_work']:
            if target != self.normalize_rjcode(context['display_rjcode']):
                raise ValueError('特典只能下载自身精确 RJ')
        elif context.get("edition_rjcodes"):
            if target not in context["edition_rjcodes"]:
                raise ValueError("下载编号不属于该发行版")
        elif target not in {context['display_rjcode'], context['canonical_rjcode']}:
            versions = await self._discover_download_versions(context, context['display_rjcode'])
            if target not in {item['rjcode'] for item in versions}:
                raise ValueError('目标 RJ 不在已验证语言关联中')

        async def build_asmr():
            if context.get("is_movie"):
                return {}
            async def build_bonus_language():
                if not context.get('is_bonus_work') or target != self.normalize_rjcode(context.get('display_rjcode')):
                    return ''
                try:
                    info = await self.dlsite_service.get_product_info(target)
                    return self._dlsite_product_language((info or {}).get('product'), target)
                except Exception:
                    return ''

            plan, bonus_language = await asyncio.gather(
                self.asmr_resource_service.build_download_plan(
                    rjcode=target, folder_path='', filters={}, refresh=False, emit_activity_log=False),
                build_bonus_language(),
            )
            if self.normalize_rjcode(plan.get('rjcode')) != target:
                raise ValueError('资源计划与目标 RJ 不一致')
            language = bonus_language or self._asmr_download_language(plan.get('work_info') or {}, target)
            if language:
                from .asmr_download_service import ASMRDownloadService
                plan.update(language=language, language_label=ASMRDownloadService._language_label(language))
            resources, skipped = [], []
            reasons = self._build_filter_skip_reasons(plan.get('selectable_resources') or [])
            for resource in plan.get('selectable_resources') or []:
                if resource.get('source_workno') and self.normalize_rjcode(resource['source_workno']) != target:
                    raise ValueError('资源文件与目标 RJ 不一致')
                skip = reasons.get(str(resource.get('relative_path') or ''), [])
                if skip:
                    resource.update(selected=False, recommended_skip_reasons=list(skip))
                    skipped.append(resource)
                else:
                    resources.append(resource)
            plan.update(selectable_resources=resources, filtered_out_resources=skipped,
                        filtered_out_count=len(skipped))
            if hasattr(self.asmr_resource_service, '_group_resources'):
                plan['grouped_resources'] = self.asmr_resource_service._group_resources(resources)
                plan['selection_presets'] = self.asmr_resource_service._build_selection_presets(resources)
            plan.setdefault('summary', {})['selectable_total'] = len(resources)
            return plan

        from .resource_source_service import get_resource_source_service
        async with self._download_preview_limiter():
            if include_resource_sources and available_sources == {'imoutoheaven'}:
                plan = await get_resource_source_service().plan(target, exact=True)
            elif include_resource_sources and available_sources == {'link_sheet'}:
                from .link_sheet_service import get_link_sheet_service
                plan = (deepcopy(sheet_plans.get(target)) if sheet_plans is not None
                        else await asyncio.to_thread(get_link_sheet_service().plan, target))
                if not plan:
                    raise ValueError('妙蛙种子库清单已变化或已停用')
            elif not include_resource_sources or available_sources == {'asmr.one'}:
                plan = await build_asmr()
            else:
                kwargs = {'sheet_plans': sheet_plans} if sheet_plans is not None else {}
                plan = await get_resource_source_service().combine_plan(target, build_asmr, exact=True, **kwargs)
        identity = dict(context, rjcode=target, requested_rjcode=target, resolved_rjcode=target,
                        title=plan.get('title') or context['title'], discovery_only=False,
                        probe_status='available' if plan.get('selectable_resources') or plan.get('filtered_out_resources') else 'missing')
        plan.update(identity)
        for option in plan.get('source_options', []):
            if self.normalize_rjcode(option.get('rjcode')) != target:
                raise ValueError('下载来源与目标 RJ 不一致')
            option.update(identity)
        return plan

    async def preview_batch_download(self, circle_id, canonical_rjcodes, requested_rjcodes=None,
                                     include_resource_sources=False, discovery_only=False, refresh=False):
        from ..config.settings import get_config
        from .library_manager import get_library_manager
        requested = requested_rjcodes or {}
        canonicals = list(dict.fromkeys(canonical_rjcodes))
        contexts = dict(zip(canonicals, await asyncio.gather(*(
            asyncio.to_thread(self._download_preview_context, circle_id, code) for code in canonicals))))
        def selected(context, canonical):
            exact_code = self._download_rjcode(next(iter(requested.get(canonical) or ()), ""))
            clicked = exact_code or context['display_rjcode']
            if context['is_bonus_work']:
                return context['display_rjcode'], True
            group = context.get('edition_rjcodes') or []
            if exact_code and group:
                if exact_code not in group:
                    raise ValueError("下载编号不属于该发行版")
                return exact_code, True
            return clicked, False

        local_by_canonical = {}
        if include_resource_sources:
            descriptors = []
            for canonical, context in contexts.items():
                clicked, exact = selected(context, canonical)
                codes = [clicked] if exact else list(dict.fromkeys([
                    clicked, context['display_rjcode'], context['canonical_rjcode']]))
                descriptors.extend(dict(context, rjcode=code, requested_rjcode=clicked, clicked_rjcode=clicked,
                    resolved_rjcode=code, selected_version=code == clicked, language_label='未知语言',
                    discovery_only=True, discovery_error='') for code in codes)
            unreleased = await asyncio.to_thread(self._unreleased_download_codes,
                list({item['rjcode'] for item in descriptors}))
            descriptors = [item for item in descriptors if item['rjcode'] not in unreleased]
            # 来源描述一次批量读取，避免每个作品重复查询来源和库存状态。
            for offset in range(0, len(descriptors), 500):
                described = await asyncio.to_thread(self._describe_download_versions, descriptors[offset:offset + 500])
                for item in described:
                    local_by_canonical.setdefault(item['canonical_rjcode'], []).append(item)

        async def prepare(canonical):
            context = contexts[canonical]
            clicked, exact = selected(context, canonical)
            local_versions = local_by_canonical.get(canonical, [])
            available = [item for item in local_versions if item.get('resource_sources')]
            sheet_only = available and all(
                {source['id'] for source in item['resource_sources']} == {'link_sheet'}
                for item in available)
            if sheet_only:
                versions = available
            elif exact and not context['is_bonus_work']:
                versions = local_versions
                if not context.get("is_movie") and clicked not in await asyncio.to_thread(
                    self._unreleased_download_codes, [clicked],
                ):
                    from .asmr_resource_service import ASMRSourceUnavailableError
                    try:
                        async with self._download_preview_limiter():
                            work_info, _ = await self.asmr_resource_service._get_remote_source_payload(
                                clicked, refresh=refresh)
                    except (ValueError, ASMRSourceUnavailableError):
                        pass
                    else:
                        if not versions:
                            versions = [dict(context, rjcode=clicked, resolved_rjcode=clicked,
                                             requested_rjcode=clicked, clicked_rjcode=clicked,
                                             selected_version=True, language_label="未知语言",
                                             discovery_only=True, resource_sources=[])]
                        language = self._asmr_download_language(work_info, clicked)
                        if language:
                            versions[0]["language_label"] = language
                        if not any(source["id"] == "asmr.one" for source in versions[0]["resource_sources"]):
                            versions[0]["resource_sources"].append(dict(id="asmr.one", label="asmr.one"))
            else:
                versions = await self._discover_download_versions(context, clicked, refresh=refresh)
                known = {item['rjcode'] for item in versions}
                versions.extend(item for item in local_versions if item['rjcode'] not in known
                                and any(source['id'] == 'link_sheet'
                                        for source in item.get('resource_sources', [])))
            # 语言关联只说明作品关系；下载面板只接收来源已有资源证据的版本。
            versions = [item for item in versions if any(
                source['id'] == 'asmr.one' or include_resource_sources
                for source in item.get('resource_sources', []))]
            return context, clicked, versions

        discovered = await asyncio.gather(*(prepare(code) for code in canonicals))
        sheet_plans = None
        if include_resource_sources and not discovery_only:
            from .link_sheet_service import get_link_sheet_service
            sheet_codes = {version['rjcode'] for _, _, versions in discovered for version in versions}
            sheet_plans = await asyncio.to_thread(get_link_sheet_service().plans, sheet_codes)

        async def materialize_group(context, clicked, versions):
            if discovery_only:
                return versions
            canonical = context['canonical_rjcode']
            async def materialize(version):
                try:
                    plan = await self._preview_download_version(
                        circle_id, canonical, version['rjcode'],
                        include_resource_sources=include_resource_sources,
                        available_sources={source['id'] for source in version['resource_sources']},
                        sheet_plans=sheet_plans, preview_context=context)
                    if not plan.get('selectable_resources') and not plan.get('filtered_out_resources'):
                        return None
                    return {**version, **plan, 'selected_version': version['rjcode'] == clicked,
                            'language_label': version['language_label'], 'discovery_only': False}
                except ValueError:
                    # 旧资源记录已经失效，不把无资源版本渲染为查询入口。
                    return None

            ready = [plan for plan in await asyncio.gather(*(materialize(item) for item in versions)) if plan]
            if ready and not any(plan['selected_version'] for plan in ready):
                ready[0]['selected_version'] = True
            return ready

        groups = await asyncio.gather(*(materialize_group(*entry) for entry in discovered))
        plans = [plan for group in groups for plan in group]
        libraries = await asyncio.to_thread(get_library_manager().list_libraries)
        default = next((item for item in libraries if item.get('is_default')), None) or next(iter(libraries), {})
        return dict(circle_id=circle_id, circle_name=plans[0]['circle_name'] if plans else '', plans=plans,
                    planned_count=len(plans), download_base_path=os.path.join(get_config().storage.temp_path, 'asmr_enhanced'),
                    default_target_library_id=str(default.get('id') or ''), default_target_subdir='')
