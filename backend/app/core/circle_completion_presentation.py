"""社团分页共享的展示模型；标题比较仅在服务端选择缓存未命中时执行。"""
import re
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .circle_image_cache_service import get_circle_image_cache_service


def version_local_cover_url(url, cache, revisions, directory_revision=None):
    prefix = cache.URL_PATH_PREFIX
    if not url.startswith(prefix):
        return url
    parts = urlsplit(url)
    filename = parts.path[len(prefix):]
    if filename not in revisions:
        revisions[filename] = cache.local_cover_revision(filename, directory_revision=directory_revision)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key not in ('cover_cache', 'cover_rev')]
    query.append(('cover_rev', revisions[filename]))
    return urlunsplit(parts._replace(query=urlencode(query)))


def present_local_cover_urls(item, cache, revisions, directory_revision):
    for field in ('image_url', 'thumb_image_url'):
        url = item.get(field)
        if isinstance(url, str) and url.startswith(cache.URL_PATH_PREFIX):
            item[field] = version_local_cover_url(url, cache, revisions, directory_revision)


def bonus_title(item):
    title = str(item.get('_bonus_display_title') or item.get('title') or '').strip()
    return re.sub(r'[_＿]\s*[0-9０-９]+\s*$', '', title).strip()


@lru_cache(maxsize=4096)
def _bonus_title_groups(signature):
    """只缓存编号、标题和成员下标，资源/收录状态始终取当前覆盖层。"""
    titles = [re.sub(r'[\s　]+', ' ', title) for code, title in signature]
    themes = {}
    for title in titles:
        match = re.search(r'(\d+)\s*大特典', title)
        if match:
            key = match.group(1)
            themes[key] = min(themes.get(key, len(title)), len(title))
    buckets, seen = {}, set()
    for index, (code, raw_title) in enumerate(signature):
        if code in seen:
            continue
        seen.add(code)
        title = titles[index]
        match = re.search(r'(\d+)\s*大特典', title)
        if '特典' in title and ((match and themes[match.group(1)] < len(title)) or any(
                other and len(other) < len(title) and other in title
                and (re.fullmatch(r'【[^】]+】', other) or '】' not in other)
                for other in titles)):
            continue
        key = raw_title or code
        if key not in buckets:
            buckets[key] = []
        buckets[key].append(index)
    return tuple((key, tuple(indices)) for key, indices in buckets.items())


def _code(value):
    return str(value or '').strip().upper()


def _has_official_language_releases(row, canonical):
    variants = (*(row.get('edition_variants') or ()), row.get('owned_variant') or {},
                row.get('preferred_variant') or {})
    if any(item.get('official_language') and _code(item.get('rjcode')) not in ('', canonical)
           for item in variants):
        return True
    return any(len({_code(code) for code in (fact.get('language_members') or {}).values() if code}) > 1
               for fact in row.get('edition_facts') or () if not fact.get('bonus'))


def _bonus_parent_languages(row):
    languages = {
        _code(code): _code(lang)
        for fact in row.get('edition_facts') or () if not fact.get('bonus')
        for lang, code in (fact.get('language_members') or {}).items() if code and lang
    }
    variants = (*(row.get('edition_variants') or ()), row.get('owned_variant') or {},
                row.get('preferred_variant') or {}, row.get('bundle_covered_variant') or {})
    languages.update({_code(item['rjcode']): _code(item['lang']) for item in variants
                      if item.get('rjcode') and item.get('lang')})
    return languages


def _shared_original_bonus_codes(canonical, bonuses, languages):
    """同日不同语言的特典各自挂载；原作单独发行的一批则共享。"""
    batches = {}
    for bonus in bonuses:
        if not _code(bonus.get('bonus_parent_rjcode')):
            continue
        day = str(bonus.get('edition_release_date') or bonus.get('release_date') or '').strip()
        kind = bonus.get('bonus_kind')
        batches.setdefault(kind, {}).setdefault(day if re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) else '', []).append(bonus)
    original_lang = languages.get(canonical)

    def other_language(bonus):
        code = _code(bonus.get('bonus_parent_rjcode'))
        return bool(code and code != canonical and (not original_lang or languages.get(code) != original_lang))

    shared = set()
    for dates in batches.values():
        if any(map(other_language, dates.get('', ()))):
            continue
        for day, batch in dates.items():
            related = batch if day else (bonus for date_batch in dates.values() for bonus in date_batch)
            if not any(map(other_language, related)):
                shared.update(_code(bonus.get('canonical_rjcode')) for bonus in batch
                              if _code(bonus.get('bonus_parent_rjcode')) == canonical)
    return shared - {''}


def completion_bonus_inventory_scope(items):
    """按库存语言和整合版覆盖关系筛选特典。"""
    parents, aliases = {}, {}
    for row in items:
        if row.get('is_bonus_work'):
            continue
        canonical = _code(row.get('canonical_rjcode'))
        parents[canonical] = row
        for code in row.get('linked_rjcodes') or ():
            key = _code(code)
            aliases[key] = canonical if key not in aliases or aliases[key] == canonical else None

    scoped_bonuses, scopes = [], {}
    for bonus in items:
        if not bonus.get('is_bonus_work'):
            continue
        code = _code(bonus.get('bonus_parent_rjcode'))
        canonical = code if code in parents else aliases.get(code)
        if not canonical:
            continue
        scoped_bonuses.append((bonus, code, canonical))
        scopes.setdefault(canonical, []).append(bonus)

    languages = {canonical: _bonus_parent_languages(parents[canonical]) for canonical in scopes}
    shared_codes = {canonical: _shared_original_bonus_codes(canonical, bonuses, languages[canonical])
                    for canonical, bonuses in scopes.items()}
    owned_parents, hidden, options = {}, set(), {}
    visible_bonus_parents = set()
    for bonus, code, canonical in scoped_bonuses:
        parent = parents[canonical]
        lang_map = languages[canonical]
        if canonical not in owned_parents:
            if parent.get('owned'):
                owned = {_code(item) for item in parent.get('owned_rjcodes') or ()}
                if not owned:
                    variant = parent.get('bundle_covered_variant') or parent.get('owned_variant') or {}
                    owned.add(_code(variant.get('rjcode')) or canonical)
                owned_parents[canonical] = owned, {lang_map[item] for item in owned if item in lang_map}
            elif parent.get('edition_variants') or _has_official_language_releases(parent, canonical):
                variant = parent.get('preferred_variant') or {}
                selected = _code(variant.get('rjcode')) or canonical
                language = lang_map.get(selected)
                owned_parents[canonical] = {selected}, {language} if language else set()
        lang = languages[canonical].get(code, '')
        shared = _code(bonus['canonical_rjcode']) in shared_codes[canonical]
        if canonical in owned_parents and not shared:
            owned, owned_languages = owned_parents[canonical]
            if code not in owned and lang not in owned_languages:
                hidden.add(bonus['canonical_rjcode'])
        if bonus['canonical_rjcode'] not in hidden:
            visible_bonus_parents.add(canonical)
        options.setdefault(canonical, []).append({
            **{key: bonus[key] for key in ('canonical_rjcode', 'display_rjcode', 'title',
                                          'owned', 'bonus_parent_rjcode') if key in bonus},
            'bonus_language': _code(bonus.get('bonus_language')),
            'shared_original_bonus': shared,
        })
    for bonus, _, canonical in scoped_bonuses:
        bundle = _code(parents[canonical].get('covered_by_bundle'))
        if bundle and (bundle if bundle in parents else aliases.get(bundle)) in visible_bonus_parents:
            hidden.add(bonus['canonical_rjcode'])
    return hidden, options


def bonus_parent_scope(selected, canonical, bonuses):
    """特典展示范围。

    只有同一作品的多个官方发行商品各自有特典时才按所选版本过滤；
    所选版本（译者版或没有自有特典的官方语言版）没有特典时回落到原作特典。
    返回 None 表示不过滤。
    """
    parents = {_code(item.get('bonus_parent_rjcode')) for item in bonuses or ()
               if isinstance(item, dict) and item.get('is_bonus_work')}
    if not parents - {''}:
        return None
    selected, canonical = _code(selected), _code(canonical)
    if selected in parents:
        return {selected}
    # 未挂父边的特典视作原作特典；只有其它语言商品的特典时不借给原作或译者版。
    return {canonical, ''} if canonical in parents or '' in parents else set()


def _bonus_parent_codes_for_variant(row):
    variant = (row.get('bundle_covered_variant') or row.get('owned_variant')) if row.get('owned') else row.get('preferred_variant')
    selected = variant.get('rjcode') if isinstance(variant, dict) else ''
    canonical = _code(row.get('canonical_rjcode'))
    if row.get('owned') or row.get('edition_variants') or _has_official_language_releases(row, canonical):
        selected = _code(selected or canonical)
        languages = _bonus_parent_languages(row)
        lang = languages.get(selected)
        return {selected, *(code for code, language in languages.items() if lang and language == lang)}
    return bonus_parent_scope(selected or canonical, canonical, row.get('bonus_works'))


def present_bonus_works(service, bonuses, parent_codes=None, shared_codes=(), *, group_code=''):
    if parent_codes is not None:
        # 已收录且已归组的历史特典保留在本体下；父版本未知时不推断语言。
        bonuses = [item for item in bonuses if _code(item.get('bonus_parent_rjcode')) in parent_codes
                   or _code(item.get('canonical_rjcode')) in shared_codes
                   or (group_code and not _code(item.get('bonus_parent_rjcode'))
                       and item.get('server_owned')
                       and group_code in map(_code, item.get('linked_rjcodes') or ()))]
    by_parent = {}
    for item in bonuses:
        if item.get('is_bonus_work') and not service._completion_is_bonus_without_cover(item):
            by_parent.setdefault((item.get('bonus_parent_rjcode') or '', item.get('bonus_kind')), []).append(item)
    result = []
    for group in by_parent.values():
        candidates = service._completion_select_bonus_variants(group)
        signature = tuple((item.get('display_rjcode') or item.get('canonical_rjcode'), bonus_title(item))
                          for item in candidates)
        for title, indices in _bonus_title_groups(signature):
            members = [candidates[index] for index in indices]
            bucket = {**members[0], '_bonus_display_title': title, '_bonus_members': members}
            bucket['bonus_owned_label'] = '已收录' if any(item.get('owned') or item.get('server_owned')
                or item.get('completion_owned') or item.get('local_owned') for item in members) else '未收录'
            bucket['bonus_download_label'] = '可下载' if any(item.get('local_download_ready')
                or item.get('has_downloadable_source', item.get('has_asmr_one')) for item in members) else '无源'
            result.append(bucket)
    return result


def present_release_date(item):
    """社团作品统一展示原作日期，保留展示版本日期供版本详情使用。"""
    original = str(item.get('original_release_date') or '').strip()
    if original:
        item.setdefault('edition_release_date', item.get('release_date') or '')
        item['release_date'] = original


def present_completion_rows(service, rows):
    if not rows:
        return rows
    cache = get_circle_image_cache_service()
    directory_revision = cache.cover_directory_revision()
    revisions = {}
    for row in rows:
        present_release_date(row)
        present_local_cover_urls(row, cache, revisions, directory_revision)
        bonuses = row.get('bonus_works') or []
        parent_languages = _bonus_parent_languages(row)
        options = row.get('bonus_download_options')
        shared = ({_code(item.get('canonical_rjcode')) for item in options if item.get('shared_original_bonus')}
                  if options else _shared_original_bonus_codes(
                      _code(row.get('canonical_rjcode')), bonuses, parent_languages,
                  ))
        for bonus in bonuses:
            present_release_date(bonus)
            present_local_cover_urls(bonus, cache, revisions, directory_revision)
            # 特典标签只显示特典自身语言；绝不从父作品语言回退。
            bonus['bonus_language'] = _code(bonus.get('bonus_language'))
        row['bonus_display_works'] = present_bonus_works(
            service,
            bonuses,
            _bonus_parent_codes_for_variant(row),
            shared,
            group_code=_code(row.get('canonical_rjcode')),
        )
    return rows
