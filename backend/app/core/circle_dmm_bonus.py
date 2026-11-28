"""DLsite 单独销售的 DM/DMM 特典，独立于早期特典探测。"""

import re
import unicodedata
from collections import defaultdict

from sqlalchemy import select

from ..models.database import DLsiteBonusProbeCache


_LABEL = r"(?:dmm?\s*特典|私信特典)"
_STANDALONE = re.compile(rf"【\s*{_LABEL}\s*】|(?:^|\s){_LABEL}\s*$", re.I)
_BRACKET = re.compile(r"【[^】]*】")
_STORE_SUFFIX = re.compile(r"\s*\[[^\]]+\]\s*\|\s*dlsite.*$", re.I)
_AUDIO_SUFFIX = re.compile(r"\s*特典(?:音声|音聲)?\s*$")
_INCLUDED_PREFIX = re.compile(rf"^\s*{_LABEL}\s*(?:付き|あり)\s*[!！]?")
_EDITION = re.compile(r"(?<![a-z0-9])(?:x-rated|r15)\s*\.\s*ver\b")
_SUBTITLE = re.compile(r"[~〜]")
_MASK = "\ufffc"


def _normalize(title):
    return unicodedata.normalize("NFKC", str(title or "")).casefold()


def is_dmm_bonus_title(title):
    if not title or "特典" not in title:
        return False
    return bool(_STANDALONE.search(_STORE_SUFFIX.sub("", _normalize(title))))


def _title_keys(title, *, bonus=False):
    body = _STORE_SUFFIX.sub("", _normalize(title))
    if bonus:
        body = _AUDIO_SUFFIX.sub("", _STANDALONE.sub("", body))
    body = _INCLUDED_PREFIX.sub("", _BRACKET.sub("", body))
    edition = _EDITION.search(body)
    body = _EDITION.sub("", body)
    # 保留续作编号；遮字只允许匹配一个字符。
    def key(text):
        return "".join(ch if ch.isalnum() else _MASK for ch in text if ch.isalnum() or ch in "○◯〇")

    return key(body), key(_SUBTITLE.split(body, maxsplit=1)[0]), edition.group().split(".")[0].strip() if edition else ""


def dmm_bonus_parents(rows, *, cached_titles=None):
    """按同 maker 的完整标题或唯一主标题匹配，不按售价、距离或日期猜测。"""
    bonuses = [row for row in rows if row.maker_id and is_dmm_bonus_title(row.title)]
    if not bonuses:
        return {}
    makers = {row.maker_id for row in bonuses}
    full = defaultdict(set)
    short = defaultdict(set)
    editions = defaultdict(set)
    prefix = defaultdict(set)
    for row in rows:
        if row.maker_id not in makers or row.is_bonus_work or is_dmm_bonus_title(row.title):
            continue
        for title in {row.title, (cached_titles or {}).get(row.canonical_rjcode)} - {None, ""}:
            if is_dmm_bonus_title(title):
                continue
            exact, head, edition = _title_keys(title)
            if exact:
                full[row.maker_id, exact].add(row.canonical_rjcode)
            if len(head) >= 5:
                short[row.maker_id, head].add(row.canonical_rjcode)
                if edition:
                    editions[row.maker_id, head, edition].add(row.canonical_rjcode)
                prefix[row.maker_id, head[:4]].add((head, row.canonical_rjcode))

    parents = {}
    for row in bonuses:
        exact, head, edition = _title_keys(row.title, bonus=True)
        if len(head) < 5:
            continue
        if edition:
            matches = editions.get((row.maker_id, head, edition))
        else:
            matches = full.get((row.maker_id, exact)) or short.get((row.maker_id, head))
        if not matches and _MASK in head and _MASK not in head[:4]:
            pattern = re.compile(re.escape(head).replace(_MASK, "."))
            matches = {code for key, code in prefix.get((row.maker_id, head[:4]), ()) if pattern.fullmatch(key)}
        if matches and len(matches) == 1:
            parents[row.canonical_rjcode] = next(iter(matches))
    return parents


def load_dmm_bonus_parents(db, rows):
    parents = dmm_bonus_parents(rows)
    unresolved_makers = {row.maker_id for row in rows
                         if row.canonical_rjcode not in parents and is_dmm_bonus_title(row.title)}
    unresolved_makers.discard(None)
    unresolved_makers.discard("")
    if not unresolved_makers:
        return parents
    # 社团展示标题可能是译名；只有存在未匹配特典时才批量补读同 maker 的日文缓存。
    source_makers = {row.canonical_rjcode: row.maker_id for row in rows if row.maker_id in unresolved_makers}
    cache = DLsiteBonusProbeCache
    titles = {code: title for code, maker, title in db.execute(
        select(cache.rjcode, cache.maker_id, cache.title).where(
            cache.rjcode.in_(source_makers), cache.probe_status == "ok", cache.title.is_not(None),
        )
    ) if source_makers[code] == maker}
    if titles:
        parents = {code: parent for code, parent in parents.items() if code not in source_makers}
        parents.update(dmm_bonus_parents(
            [row for row in rows if row.maker_id in unresolved_makers], cached_titles=titles,
        ))
    return parents
