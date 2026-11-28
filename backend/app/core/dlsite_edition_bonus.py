"""多形态、多语言商品特典分配；同日只界定范围，不决定归属。"""
import re
import unicodedata
from collections import defaultdict
from datetime import datetime
from uuid import uuid4
from sqlalchemy import tuple_

from ..models.database import (
    CircleWork, DLsiteBonusOriginalProbeState, DLsiteBonusProbeCache,
    DLsiteBonusProbeDate, SessionLocal, WorkCanonicalLink, WorkMetadata,
)
from .circle_editions import reciprocal


AUTO = "dlsite_edition_bonus_order"
MANUAL = "circle_bonus_manual"
DETACHED = "circle_bonus_manual_detached"
CACHED_TITLE = "dlsite_bonus_cached_exact_title"
PENDING = "dlsite_edition_bonus_review"
LEGACY = {"", "legacy", "dlsite_bonus_probe", AUTO}
KINDS = {"asmr", "animation", "bundle"}
WINDOW = 3000


def _number(code):
    return int(code[2:])


_LANGS = {"JPN", "CHI_HANS", "CHI_HANT", "ENG", "KO_KR"}
_BRACKET = re.compile(r"【([^】]*)】")
_BONUS_PREFIX = re.compile(r"^(.*?特典)[\s_＿]*")
_BONUS_WORDS = re.compile(r"早期|限定|特典")
_KIND_MARKERS = (
    ("bundle", re.compile(r"セット|套[装裝]|合集|組合|组合|整合|bundle", re.I)),
    ("animation", re.compile(r"アニメ|動画|动画|動畫|animation", re.I)),
    ("manga", re.compile(r"マンガ|漫画|漫畫|コミック", re.I)),
    ("asmr", re.compile(r"ASMR|音声|音聲", re.I)),
)
_MIN_CORE = 6


def _nfkc(value):
    return unicodedata.normalize("NFKC", str(value or "")).casefold()


def _alnum(value):
    return "".join(ch for ch in _nfkc(value) if ch.isalnum())


def _kinds(text):
    found = {kind for kind, rule in _KIND_MARKERS if rule.search(text or "")}
    # 套装标题同时写 ASMR 与动画，只能算套装。
    return {"bundle"} if "bundle" in found else found


def _bonus_parts(title):
    """特典标题拆成 (括号标记, 去掉特典前缀后的正文)。"""
    text = _nfkc(title)
    markers = _BRACKET.findall(text)
    body = _BRACKET.sub(" ", text)
    prefix = _BONUS_PREFIX.match(body)
    if prefix and _BONUS_WORDS.search(prefix.group(1)):
        markers.append(prefix.group(1))
        body = body[prefix.end():]
    return markers, _alnum(body)


def _parent_parts(anchor):
    text = _nfkc(anchor.get("title"))
    markers = _BRACKET.findall(text)
    return markers, _alnum(_BRACKET.sub(" ", text)), _alnum(text)


def _langs(value):
    return {item for item in re.split(r"[#\s,]+", str(value or "").upper()) if item in _LANGS}


def _narrow(options, keep):
    narrowed = [item for item in options if keep(item)]
    return narrowed or options


def _assign_one(code, feature, anchors, products):
    """标题圈定候选，语言 / 形态标记逐级收窄，最后才用编号前驱打破平局。"""
    markers, core = _bonus_parts(feature.title)
    if len(core) < _MIN_CORE:
        return ""
    matched = []
    for parent, anchor in anchors.items():
        _, parent_core, parent_full = _parent_parts(anchor)
        if core in parent_full or (len(parent_core) >= _MIN_CORE and parent_core in core):
            matched.append(parent)
    if len(matched) <= 1:
        return matched[0] if matched else ""
    options = str((feature.raw_summary_json or {}).get("options") or "")
    bonus_langs = _langs(options)
    # 单个特典常同时标 JPN 与中文；只有语言唯一时才按语言收窄。
    if len(bonus_langs) == 1:
        matched = _narrow(matched, lambda parent: bonus_langs & _langs(anchors[parent].get("lang")))
    marker_key = _alnum(" ".join(_BRACKET.findall(_nfkc(feature.title))))
    if marker_key and len(matched) > 1:
        exact = [parent for parent in matched
                 if _alnum(" ".join(_parent_parts(anchors[parent])[0])) == marker_key]
        if len(exact) == 1:
            return exact[0]
    bonus_kinds = _kinds(" ".join(markers))
    if bonus_kinds and len(matched) > 1:
        def parent_kind(parent):
            anchor = anchors[parent]
            kind = anchor.get("kind")
            return {kind} if kind else _kinds(" ".join(_parent_parts(anchor)[0]) or anchor.get("label") or "")
        # 形态未知的商品保留；标题写明的形态一个都对不上时不能猜。
        matched = [parent for parent in matched
                   if not parent_kind(parent) or parent_kind(parent) & bonus_kinds]
        if not matched:
            return ""
    if len(matched) == 1:
        return matched[0]
    # 语言仍有歧义时不能靠编号猜。
    if len({anchors[parent].get("lang") or "" for parent in matched}) != 1:
        return ""
    # 同语言同名的多个发行形态：DLsite 依次登记「商品 → 其特典」，
    # 取同 maker 最近的前驱付费商品；前驱是别的商品时留给人工。
    number = _number(code)
    earlier = [product for product in products if _number(product) < number]
    predecessor = max(earlier, key=_number) if earlier else ""
    return predecessor if predecessor in matched else ""


def plan_assignments(anchors, candidates, fixed=None, products=None):
    """自动采用标题能唯一确定、或标题平局时编号前驱命中的商品；其余留给人工。"""
    fixed = fixed or {}
    ordered_products = sorted(set(products or ()) | set(anchors), key=_number)
    auto, pending = {}, []
    for code, feature in candidates.items():
        if code in fixed:
            continue
        parent = _assign_one(code, feature, anchors, ordered_products)
        if parent:
            auto[code] = parent
        else:
            pending.append(code)
    return auto, sorted(pending, key=_number)


def indexed_family(service, circle_id, maker_id, release_date, selected=None):
    family = _structured_family(service, circle_id, maker_id, release_date, selected)
    if family:
        return family
    # 即使不同作品没有 editions 家族，同日也可能出现多个主作。
    with SessionLocal() as db:
        rows = db.query(CircleWork, WorkMetadata).join(
            WorkMetadata, WorkMetadata.rjcode == CircleWork.canonical_rjcode,
        ).filter(CircleWork.circle_id == circle_id, CircleWork.is_bonus_work.is_not(True),
                 WorkMetadata.is_bonus_work.is_not(True),
                 WorkMetadata.maker_id == maker_id, WorkMetadata.release_date == release_date).all()
        anchors = {}
        for row, meta in rows:
            if meta.verified_parent_child_relation or meta.translator_name:
                continue
            code = row.canonical_rjcode
            fact = next((f for f in row.edition_facts or () if f.get("rjcode") == code and not f.get("bonus")), {})
            members = fact.get("language_members") or {fact.get("lang") or "": code}
            for lang, member in members.items():
                if member in anchors and anchors[member]["canonical"] != code:
                    continue
                anchors[member] = dict(canonical=code, lang=lang, kind=fact.get("kind") or "",
                                       label=fact.get("label") or "", title=meta.work_name if member == code else "")
        return anchors if len(anchors) > 1 else {}


def _structured_family(service, circle_id, maker_id, release_date, selected=None):
    with SessionLocal() as db:
        rows = (
            db.query(CircleWork, WorkMetadata)
            .join(WorkMetadata, WorkMetadata.rjcode == CircleWork.canonical_rjcode)
            .filter(CircleWork.circle_id == circle_id, CircleWork.is_bonus_work.is_not(True),
                    WorkMetadata.is_bonus_work.is_not(True),
                    WorkMetadata.maker_id == maker_id, WorkMetadata.release_date == release_date)
            .all()
        )
        facts = [fact for row, _ in rows for fact in (row.edition_facts or [])
                 if fact.get("group_id") and not fact.get("bonus") and fact.get("maker_id") == maker_id]
        groups = defaultdict(list)
        for fact in facts:
            groups[fact["group_id"]].append(fact)
        valid_groups = [g for g in groups.values()
                        if all(reciprocal(g[0], item) for item in g)
                        and KINDS <= {item.get("kind") for item in g[0]["members"]}]
        originals = {row.canonical_rjcode for row, _ in rows}
        # 有些社团只在日文商品提供 editions，翻译版只提供同形态的 language_editions。
        language_anchors = anchors_from_original_language_chains(valid_groups, originals, selected)
        if language_anchors:
            return language_anchors
        if len(valid_groups) < 2 or len({g[0]["lang"] for g in valid_groups}) != len(valid_groups):
            return {}
        anchors = {}
        for group in valid_groups:
            for item in group[0]["members"]:
                code = service.normalize_rjcode(item["rjcode"])
                if not code or item["kind"] not in KINDS or code in anchors:
                    return {}
                anchors[code] = {**item, "lang": group[0]["lang"], "title": ""}
        if not originals <= anchors.keys() or (selected and not set(selected) <= anchors.keys()):
            return {}
        links = db.query(WorkCanonicalLink).filter(
            WorkCanonicalLink.canonical_rjcode.in_(originals),
            WorkCanonicalLink.linked_rjcode.in_(anchors),
            WorkCanonicalLink.evidence_source == "language_editions",
            WorkCanonicalLink.evidence_status == "verified",
        ).all()
        aliases = defaultdict(set)
        for link in links:
            aliases[link.linked_rjcode].add(link.canonical_rjcode)
        official_aliases = {code: set(parents) for code, parents in aliases.items()}
        for row, _ in rows:
            for code in row.linked_rjcodes or []:
                if code in anchors and anchors[row.canonical_rjcode]["kind"] == anchors[code]["kind"]:
                    aliases[code].add(row.canonical_rjcode)
        for code, anchor in anchors.items():
            kind = anchor["kind"]
            owners = {parent for parent in aliases[code] if anchors[parent]["kind"] == kind}
            if code in originals:
                owners = {code}
            anchor["canonical"] = next(iter(owners)) if len(owners) == 1 else ""
        # 没有完整物化主作时不能用日文或其它形态冒充父 RJ。
        if any(not anchor["canonical"] for anchor in anchors.values()):
            return {}
        # 每个语言组必须通过跨语言证据连接到同一个家族。
        if any(not any(official_aliases.get(item["rjcode"], set()) - {item["rjcode"]} for item in group[0]["members"])
               for group in valid_groups if group[0]["lang"] != "JPN"):
            return {}
        return anchors


def anchors_from_original_language_chains(groups, originals, selected=None):
    japanese = [group for group in groups if group[0]["lang"] == "JPN"]
    if len(japanese) != 1:
        return {}
    facts = {fact["rjcode"]: fact for fact in japanese[0]}
    members = japanese[0][0]["members"]
    if {member["rjcode"] for member in members} != originals or set(facts) != originals:
        return {}
    anchors, languages = {}, None
    for member in members:
        canonical = member["rjcode"]
        by_lang = facts[canonical].get("language_members") or {}
        if member["kind"] not in KINDS or by_lang.get("JPN") != canonical or len(by_lang) < 2:
            return {}
        if languages is not None and languages != by_lang.keys():
            return {}
        languages = by_lang.keys()
        for lang, code in by_lang.items():
            if code in anchors:
                return {}
            anchors[code] = {**member, "rjcode": code, "canonical": canonical, "lang": lang, "title": ""}
    return anchors if set(selected or ()) <= anchors.keys() else {}


def get_reviews(circle_id):
    with SessionLocal() as db:
        rows = db.query(DLsiteBonusProbeDate).filter(
            DLsiteBonusProbeDate.circle_id == circle_id,
            DLsiteBonusProbeDate.edition_assignment.is_not(None),
        ).order_by(DLsiteBonusProbeDate.release_date.desc()).all()
        reviews = []
        for row in rows:
            assignment = row.edition_assignment if isinstance(row.edition_assignment, dict) else {}
            candidates = assignment.get("candidates")
            revision = str(assignment.get("revision") or "").strip()
            anchors = assignment.get("anchors")
            if not candidates or not revision or not isinstance(anchors, dict):
                continue
            reviews.append({
                "date": row.release_date,
                "id": row.id,
                "revision": revision,
                "anchors": anchors,
                "candidates": [
                    {key: value for key, value in item.items() if key != "feature"}
                    for item in candidates if isinstance(item, dict)
                ],
            })
        return reviews


def _parent_links(db, bonuses):
    return db.query(WorkCanonicalLink).filter(
        WorkCanonicalLink.linked_rjcode.in_(bonuses), WorkCanonicalLink.link_type == "bonus",
    ).all()


def repair_cached_bonus_parents(service, db, circle_id, selected_codes):
    """只补归属缺失的已知特典，不把库存刷新算作探测完成。"""
    linked = db.query(WorkCanonicalLink.linked_rjcode).filter(
        WorkCanonicalLink.link_type == "bonus",
        WorkCanonicalLink.linked_rjcode.in_(selected_codes),
    )
    cached = db.query(DLsiteBonusProbeCache).filter(
        DLsiteBonusProbeCache.rjcode.in_(selected_codes),
        DLsiteBonusProbeCache.rjcode.not_in(linked),
        DLsiteBonusProbeCache.exists.is_(True),
        DLsiteBonusProbeCache.probe_status == "ok",
    ).all()
    features = {}
    for record in cached:
        feature = service._feature_from_cache_row(record)
        if (feature.is_hidden_bonus_audio and feature.maker_id
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", feature.release_date or "")):
            features[feature.workno] = feature
    if not features:
        return {}

    service._lock_bonus_probe_circle(db, circle_id)
    edges = db.query(WorkCanonicalLink).filter(WorkCanonicalLink.linked_rjcode.in_(features)).all()
    assigned = {edge.linked_rjcode for edge in edges if edge.link_type == "bonus"}
    occupied_pairs = {(edge.canonical_rjcode, edge.linked_rjcode) for edge in edges}
    scopes = {(f.maker_id, f.release_date) for f in features.values()}
    dates = {date for _, date in scopes}
    reviewed = db.query(DLsiteBonusProbeDate.edition_assignment).filter(
        DLsiteBonusProbeDate.circle_id == circle_id,
        DLsiteBonusProbeDate.release_date.in_(dates),
        DLsiteBonusProbeDate.edition_assignment.is_not(None),
    ).all()
    excluded = {code for (review,) in reviewed if review for code in review.get("rejected", [])}

    # 完整标题保留语言和发行版标记，只去掉明确的特典标记。
    titles = defaultdict(list)
    metadata = db.query(WorkMetadata).filter(
        tuple_(WorkMetadata.maker_id, WorkMetadata.release_date).in_(scopes),
        WorkMetadata.is_bonus_work.is_not(True),
    ).all()
    for item in metadata:
        title = _alnum(item.work_name)
        if item.rjcode not in features and len(title) >= _MIN_CORE:
            titles[item.maker_id, item.release_date, title].append(item)

    matches = {}
    for code, feature in features.items():
        if code in assigned or code in excluded:
            continue
        title = _nfkc(feature.title)
        stripped = _BRACKET.sub(lambda match: "" if "特典" in match[1] else match[0], title)
        if stripped == title:
            continue
        parents = titles.get((feature.maker_id, feature.release_date, _alnum(stripped)), ())
        if len(parents) == 1 and (parents[0].rjcode, code) not in occupied_pairs:
            matches[code] = parents[0]
    if not matches:
        return {}

    circle_rows = {row.canonical_rjcode: row for row in db.query(CircleWork).filter(
        CircleWork.circle_id == circle_id,
        CircleWork.canonical_rjcode.in_(set(matches) | {item.rjcode for item in matches.values()}),
    ).all()}
    repaired = {}
    for bonus, parent_meta in matches.items():
        parent, row = circle_rows.get(parent_meta.rjcode), circle_rows.get(bonus)
        if parent is None or parent.is_bonus_work or row is None:
            continue
        flags = set((row.source_mask or "").split(",")) - {""}
        if flags & {DETACHED, PENDING, MANUAL}:
            continue
        service._upsert_bonus_canonical_link(
            db, original_rjcode=parent_meta.rjcode, bonus_rjcode=bonus, evidence_source=CACHED_TITLE,
        )
        row.is_bonus_work = True
        parent.has_bonus = parent_meta.has_bonus = True
        repaired[bonus] = parent_meta.rjcode
    return repaired


def _clean_guessed(db, circle_id, bonuses, anchors):
    if not bonuses:
        return
    for edge in _parent_links(db, bonuses):
        if (edge.evidence_source or "") in LEGACY:
            db.delete(edge)
    installed = db.query(CircleWork).filter(
        CircleWork.circle_id == circle_id,
        CircleWork.canonical_rjcode.in_(set(bonuses) | {a["canonical"] for a in anchors.values()}),
    ).all()
    for row in installed:
        if row.canonical_rjcode in bonuses:
            row.linked_rjcodes = [row.canonical_rjcode]
            row.source_mask = ",".join(sorted(set((row.source_mask or "").split(",")) - {""} | {PENDING}))
        else:
            before = row.linked_rjcodes or []
            after = [code for code in before if code not in bonuses]
            if before != after:
                row.linked_rjcodes = after
                known = db.query(WorkMetadata.rjcode).filter(
                    WorkMetadata.rjcode.in_(after), WorkMetadata.is_bonus_work.is_(True),
                ).first()
                if not known:
                    row.has_bonus = False
                    metadata = db.get(WorkMetadata, row.canonical_rjcode)
                    if metadata:
                        metadata.has_bonus = False
    db.flush()


def persist_scan(service, circle_id, maker_id, date, gap_limit, mode, anchors, candidates, result, products=None):
    with SessionLocal() as db:
        service._lock_bonus_probe_circle(db, circle_id)
        date_row = service._upsert_date_row(db, maker_id=maker_id, circle_id=circle_id,
                                          release_date=date, gap_limit=gap_limit)
        previous = date_row.edition_assignment or {}
        rejected = set(previous.get("rejected") or [])
        # 已确认的人工/外部关系不能被新扫描覆盖。
        fixed = {edge.linked_rjcode: edge.canonical_rjcode
                 for edge in _parent_links(db, set(candidates) | set(previous.get("managed") or []))
                 if (edge.evidence_source or "") not in LEGACY and edge.evidence_status == "verified"}
        pinned_parents = {parent for parent in fixed.values() if parent in anchors}
        auto, pending = plan_assignments(
            anchors, {k: v for k, v in candidates.items() if k not in rejected}, fixed, products,
        )
        if result["incomplete"]:
            db.rollback()
            return result
        editable = set(candidates) - set(fixed)
        # 待确认项不创建可下载的社团作品，存量旧猜测也不能继续挂在卡片上。
        _clean_guessed(db, circle_id, editable, anchors)
        written = service._upsert_bonus_works(
            circle_id, maker_id, [candidates[code] for code in auto],
            probe_release_date=date, exact_parents=auto, edition_anchors=anchors,
            evidence_source=AUTO, db_session=db,
        )
        undecided = set(anchors) - set(auto.values()) - pinned_parents
        pending_set = set(pending)
        rows = [{"rjcode": code, "title": candidates[code].title,
                 "work_type": candidates[code].work_type,
                 "feature": {k: v for k, v in service._cache_values_from_feature(candidates[code]).items()
                             if k not in {"checked_at", "updated_at", "created_at"}},
                 "parent": fixed.get(code) or auto.get(code), "skipped": code in rejected}
                for code in sorted(candidates, key=lambda k: (k not in pending_set, _number(k)))]
        date_row.edition_assignment = {
            "revision": str(uuid4()),
            "anchors": {k: {**anchors[k], "already_assigned": k not in undecided} for k in sorted(anchors, key=_number)},
            "candidates": rows, "managed": sorted(set(candidates) | set(previous.get("managed") or [])),
            "rejected": sorted(rejected),
        }
        # 若还有未分配候选，不能给任何未确定的发行形态写 no_bonus。
        canonical_unresolved = {anchors[code]["canonical"] for code in undecided} if pending else set()
        for canonical in canonical_unresolved:
            state = db.query(DLsiteBonusOriginalProbeState).filter_by(
                circle_id=circle_id, original_rjcode=canonical, status="no_bonus").first()
            if state:
                db.delete(state)
        date_row.mode = service._mode_key(mode)
        date_row.status = "incomplete" if pending else "completed"
        date_row.hit_count = len(candidates)
        date_row.inserted_count = written
        date_row.probe_count = result["probe_count"]
        date_row.request_count = result["request_count"]
        date_row.finished_at = datetime.now()
        date_row.error_message = "有特典待人工分配" if pending else ""
        db.commit()
    service._invalidate_bonus_writes(circle_id, candidates)
    return {**result, "inserted_count": written, "review_count": len(pending),
            "hit_count": len(candidates), "hit_rjcodes": sorted(candidates),
            "original_count": len(anchors), "original_pending_count": len(undecided) if pending else 0}


def resolve_review(service, circle_id, review_id, revision, decisions):
    with SessionLocal() as db:
        service._lock_bonus_probe_circle(db, circle_id)
        row = db.query(DLsiteBonusProbeDate).filter_by(id=review_id, circle_id=circle_id).first()
        review = (row.edition_assignment or {}) if row else {}
        if not review.get("candidates") or review.get("revision") != revision:
            raise ValueError("待分配清单已变更，请刷新")
        allowed = {entry["rjcode"] for entry in review["candidates"]}
        anchors = review["anchors"]
        if not decisions or not decisions.keys() <= allowed or any(
                parent is not None and (parent not in anchors or parent == bonus)
                for bonus, parent in decisions.items()):
            raise ValueError("请选择本发售日的主作或标为不分配")
        allowed = set(decisions)
        assigned = {bonus: parent for bonus, parent in decisions.items() if parent is not None}
        entries_by_code = {item["rjcode"]: item for item in review["candidates"]}
        changed = set(decisions)
        existing = _parent_links(db, changed)
        for edge in existing:
            current = entries_by_code.get(edge.linked_rjcode, {}).get("parent")
            if current and edge.canonical_rjcode != current and (edge.evidence_source or "") not in LEGACY:
                raise ValueError("特典归属已变更，请刷新分配清单")
        features = {code: service._feature_from_cache_row(DLsiteBonusProbeCache(**entries_by_code[code]["feature"]))
                    for code, parent in assigned.items()}
        if set(features) != set(assigned) or any(
            not service._hidden_bonus_matches(feature, maker_id=row.maker_id, release_date=row.release_date)
            or not service._selected_hidden_hit_matches_release_date(feature, release_date=row.release_date)
            for feature in features.values()
        ):
            raise ValueError("选中的特典已失效，请重新探测")
        for edge in existing:
            db.delete(edge)
        db.flush()
        _clean_guessed(db, circle_id, changed, anchors)
        service._upsert_bonus_works(
            circle_id, row.maker_id, list(features.values()), probe_release_date=row.release_date,
            exact_parents=assigned, edition_anchors=anchors, evidence_source=MANUAL, db_session=db,
        )
        entries = [
            ({**item, "parent": decisions[item["rjcode"]], "skipped": decisions[item["rjcode"]] is None}
             if item["rjcode"] in decisions else item)
            for item in review["candidates"]
        ]
        pending = any(not item.get("parent") and not item.get("skipped") for item in entries)
        row.edition_assignment = {**review, "revision": str(uuid4()), "candidates": entries,
                                  "rejected": sorted((set(review.get("rejected") or []) - changed)
                                                     | {code for code in changed if decisions[code] is None})}
        row.status = "incomplete" if pending else "completed"
        row.error_message = "有特典待人工分配" if pending else ""
        db.commit()
    service._invalidate_bonus_writes(circle_id, allowed)
    return len(assigned)


def _circle_work_for_code(db, circle_id, code, rows=None):
    """按社团内作品的 canonical/display/linked 编号找到真实作品行。"""
    normalized = str(code or "").strip().upper()
    if not normalized:
        return None
    rows = rows if rows is not None else db.query(CircleWork).filter(CircleWork.circle_id == circle_id).all()
    exact = []
    linked = []
    for row in rows:
        own_codes = {
            str(row.canonical_rjcode or "").strip().upper(),
            str(row.display_rjcode or "").strip().upper(),
        }
        if normalized in own_codes:
            exact.append(row)
        elif normalized in {str(item or "").strip().upper() for item in (row.linked_rjcodes or [])}:
            linked.append(row)
    return exact[0] if exact else (linked[0] if linked else None)


def resolve_manual_assignments(service, circle_id, decisions):
    """保存任意已选作品的人工特典挂载，不要求作品出现在探测 review 中。"""
    from .circle_completion_service import get_circle_completion_service

    normalized_decisions = {}
    for bonus, parent in (decisions or {}).items():
        bonus_code = str(bonus or "").strip().upper()
        parent_code = str(parent or "").strip().upper() if parent else None
        if not bonus_code or bonus_code == parent_code:
            raise ValueError("特典和本体作品不能是同一个编号")
        normalized_decisions[bonus_code] = parent_code
    if not normalized_decisions:
        raise ValueError("至少选择一项特典挂载")

    with SessionLocal() as db:
        service._lock_bonus_probe_circle(db, circle_id)
        circle_rows = db.query(CircleWork).filter(CircleWork.circle_id == circle_id).all()
        rows = {}
        parents = {}
        for code, parent in normalized_decisions.items():
            bonus_row = _circle_work_for_code(db, circle_id, code, circle_rows)
            if bonus_row is None:
                raise ValueError(f"社团中不存在作品 {code}")
            rows[code] = bonus_row
            if parent:
                parent_row = _circle_work_for_code(db, circle_id, parent, circle_rows)
                if parent_row is None:
                    raise ValueError(f"社团中不存在本体作品 {parent}")
                parents[parent] = parent_row

        selected = {**rows, **parents}
        confirmed = get_circle_completion_service()._confirmed_bonus_rjcodes(
            db, {code for selected_code, row in selected.items()
                 for code in (selected_code, row.canonical_rjcode, row.display_rjcode)},
            circle_id=circle_id,
        )

        def is_bonus(code, row):
            return bool(row.is_bonus_work or confirmed.intersection(
                (code, row.canonical_rjcode, row.display_rjcode),
            ))

        for parent, row in parents.items():
            if is_bonus(parent, row):
                raise ValueError(f"{parent} 不能作为本体作品")

        changed_codes = set(normalized_decisions)
        for bonus_code, parent_code in normalized_decisions.items():
            bonus_row = rows[bonus_code]
            if not is_bonus(bonus_code, bonus_row):
                raise ValueError(f"{bonus_code} 不是特典作品，不能作为特典挂载")

            old_edges = db.query(WorkCanonicalLink).filter(
                WorkCanonicalLink.linked_rjcode == bonus_code,
                WorkCanonicalLink.link_type == "bonus",
            ).all()
            for edge in old_edges:
                if edge.canonical_rjcode == parent_code:
                    continue
                old_parent = _circle_work_for_code(db, circle_id, edge.canonical_rjcode, circle_rows)
                if old_parent is not None:
                    old_parent.linked_rjcodes = [
                        item for item in (old_parent.linked_rjcodes or [])
                        if str(item or "").strip().upper() != bonus_code
                    ]
                    still_has_bonus = db.query(WorkCanonicalLink.id).filter(
                        WorkCanonicalLink.canonical_rjcode == edge.canonical_rjcode,
                        WorkCanonicalLink.link_type == "bonus",
                        WorkCanonicalLink.evidence_status == "verified",
                        WorkCanonicalLink.linked_rjcode != bonus_code,
                    ).first() is not None
                    if not still_has_bonus:
                        old_parent.has_bonus = False
                        old_metadata = db.query(WorkMetadata).filter_by(
                            rjcode=str(old_parent.canonical_rjcode or "").strip().upper(),
                        ).first()
                        if old_metadata:
                            old_metadata.has_bonus = False
                db.delete(edge)
                changed_codes.add(edge.canonical_rjcode)

            if parent_code is None:
                bonus_row.linked_rjcodes = [bonus_code]
                bonus_row.source_mask = ",".join(sorted(set(
                    item for item in str(bonus_row.source_mask or "").split(",") if item
                ) - {MANUAL} | {DETACHED}))
                continue

            parent_row = _circle_work_for_code(db, circle_id, parent_code, circle_rows)
            parent_row.linked_rjcodes = list(dict.fromkeys([
                *(parent_row.linked_rjcodes or []), parent_code, bonus_code,
            ]))
            parent_row.has_bonus = True
            parent_row.source_mask = ",".join(sorted(set(
                item for item in str(parent_row.source_mask or "").split(",") if item
            ) | {MANUAL}))
            bonus_row.linked_rjcodes = list(dict.fromkeys([
                *(bonus_row.linked_rjcodes or []), parent_code, bonus_code,
            ]))
            bonus_row.source_mask = ",".join(sorted(set(
                item for item in str(bonus_row.source_mask or "").split(",") if item
            ) - {DETACHED} | {MANUAL}))
            service._upsert_bonus_canonical_link(
                db,
                original_rjcode=parent_code,
                bonus_rjcode=bonus_code,
                evidence_source=MANUAL,
            )
            metadata = db.query(WorkMetadata).filter_by(rjcode=parent_code).first()
            if metadata:
                metadata.has_bonus = True
                metadata.cached_at = datetime.now()
            changed_codes.add(parent_code)

        db.flush()
        db.commit()
    service._invalidate_bonus_writes(circle_id, changed_codes)
    return sum(1 for parent in normalized_decisions.values() if parent)
