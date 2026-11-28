"""社团补全专用发行关系。商品组不是语言链，也不是库存等价关系。"""
import re
from collections.abc import Iterable


_LABELS = {"asmr": "ASMR版", "animation": "动画版", "comic": "漫画版", "bundle": "整合版"}
_ANIMATION = re.compile(r"アニメ(?:ーション)?|動画|动画|動畫|视频|視頻|animation", re.I)
_AUDIO = re.compile(r"ASMR|音声|音聲", re.I)
_COMIC = re.compile(r"マンガ|漫画|漫畫|comic", re.I)
_BUNDLE = re.compile(r"セット|套[装裝]|組合|组合|bundle|set", re.I)
_MEDIA = {"asmr": _AUDIO, "animation": _ANIMATION, "comic": _COMIC}


def same_circle_release(maker, identity):
    if not maker or not identity or identity.get("maker_id") != maker:
        return False
    role = identity.get("translation_info") or {}
    return (role.get("is_original") is True and not any(role.get(key) for key in
            ("is_parent", "is_child", "is_volunteer", "original_workno", "parent_workno")))


def _members(value):
    if isinstance(value, dict):
        value = value.values()
    return [row for row in value if isinstance(row, dict)] if isinstance(value, Iterable) and not isinstance(value, str) else []


def _code(value):
    code = str(value or "").strip().upper()
    return code if re.fullmatch(r"RJ\d{4,12}", code) else ""


def _language_key(value):
    # 多语共用一个商品 RJ；只统一集合顺序，不拆成多个发行商品。
    if not isinstance(value, str):
        return ""
    return ",".join(sorted({lang for raw in value.split(",") if (lang := raw.strip().upper())}))


def _kind(label):
    # 官方也会直接用媒介组合表示整合，不一定写「セット」。
    media = _media_kinds(label)
    if _BUNDLE.search(label) or len(media) > 1:
        return "bundle"
    return next(iter(media), "")


def _media_kinds(label):
    return {kind for kind, pattern in _MEDIA.items() if pattern.search(label)}


def normalize_edition_fact(fact):
    """发行标签是原始证据，统一重算历史记录里的分类。"""
    members = [
        {**member, "kind": _kind(str(member.get("label") or "")) or member.get("kind", "")}
        for member in fact.get("members") or ()
    ]
    own = next((member for member in members if member["rjcode"] == fact.get("rjcode")), None)
    if own is None:
        return fact
    kind = own["kind"]
    return {**fact, "members": members, "kind": kind, "label": _LABELS.get(kind) or own.get("label")}


def edition_fact(product):
    """保留官方发行组及各商品自己的语言集合。"""
    code = _code(product.get("workno"))
    rows = _members(product.get("editions"))
    own = [row for row in rows if _code(row.get("workno")) == code]
    lang = _language_key(own[0].get("lang")) if len(own) == 1 else ""
    if (not code or len(own) != 1 or not own[0].get("edition_id")
            or not lang or not product.get("maker_id")):
        return {}
    group = own[0]["edition_id"]
    members = {}
    for row in rows:
        member = _code(row.get("workno"))
        label = str(row.get("label") or "")
        member_lang = _language_key(row.get("lang"))
        if (not member or member in members or row.get("edition_id") != group
                or not member_lang or row.get("edition_type") != "normal"):
            return {}
        members[member] = {"rjcode": member, "label": label, "kind": _kind(label), "lang": member_lang}
    if len(members) < 2:
        return {}
    kind = members[code]["kind"]
    return {
        "rjcode": code, "group_id": str(group), "lang": lang, "maker_id": product["maker_id"],
        "kind": kind, "label": _LABELS.get(kind) or members[code]["label"],
        "members": list(members.values()), "work_type": str(product.get("work_type") or "").upper(),
        "language_members": language_edition_members(product),
    }


def reciprocal(left, right):
    if not (left and right and left["group_id"] == right["group_id"] and left["maker_id"] == right["maker_id"]):
        return False
    left_lang, right_lang = _language_key(left["lang"]), _language_key(right["lang"])
    if not left_lang or not right_lang or not set(left_lang.split(",")).intersection(right_lang.split(",")):
        return False
    fields = ("rjcode", "label", "kind")
    def members(fact):
        return {tuple(row.get(field) for field in fields): _language_key(row.get("lang"))
                for row in fact["members"]}
    left_members, right_members = members(left), members(right)
    if left_members.keys() != right_members.keys():
        return False
    # 旧事实没有逐商品语言证据，只有自身语言一致时才能与新事实互认。
    for key, lang in left_members.items():
        other_lang = right_members[key]
        if lang and other_lang:
            if lang != other_lang:
                return False
        elif left_lang != right_lang:
            return False
    return True


def language_edition_codes(product):
    rows = _members(product.get("language_editions"))
    target = _code(product.get("workno"))
    groups = {row.get("edition_id") for row in rows
              if _code(row.get("workno")) == target and row.get("edition_id")}
    if len(groups) != 1:
        return []
    group = next(iter(groups))
    return sorted({_code(row.get("workno")) for row in rows if row.get("edition_id") == group} - {"", target})


def language_edition_members(product):
    """官方同形态语言链；每个语言必须能唯一定位到一个发行 RJ。"""
    target = _code(product.get("workno"))
    rows = _members(product.get("language_editions"))
    own = [row for row in rows if _code(row.get("workno")) == target]
    if len(own) != 1 or not own[0].get("edition_id"):
        return {}
    members = {}
    for row in rows:
        if row.get("edition_id") != own[0]["edition_id"]:
            continue
        code, lang = _code(row.get("workno")), _language_key(row.get("lang"))
        if not code or not lang or lang in members or code in members.values():
            return {}
        members[lang] = code
    return members


def related_codes(facts):
    return {
        code for fact in facts or () for code in (
            fact.get("rjcode"), *(row["rjcode"] for row in fact.get("members", ())),
            *(fact.get("language_members") or {}).values(), *(fact.get("language_codes") or ()),
        ) if code and not fact.get("bonus")
    }


def apply_bundle_completion(items):
    """整合版本体收录即满足官方关联的单版本体，独立特典保留自己的收录状态。"""
    facts_by_code, owned_products, bundle_language_links, localized_members = {}, {}, {}, {}
    raw_items = []
    for item in items:
        if item.get("covered_by_bundle"):
            # 增量发布复用上一代快照，覆盖必须按当前库存重新计算。
            item = {key: value for key, value in item.items()
                    if key not in ("covered_by_bundle", "bundle_covered_variant")}
            item.update(owned=False, completion_owned=False)
        raw_items.append(item)
        if item.get("is_bonus_work"):
            continue
        for fact in item.get("edition_facts") or ():
            if not fact.get("bonus") and fact.get("rjcode"):
                facts_by_code.setdefault(fact["rjcode"], []).append((item, fact))
                language_members = fact.get("language_members") or {}
                if language_members.get(_language_key(fact["lang"])) == fact["rjcode"]:
                    for lang, code in language_members.items():
                        if code != fact["rjcode"]:
                            localized_members.setdefault(code, []).append((item, fact, lang))
                            if fact.get("kind") == "bundle":
                                key = (item["canonical_rjcode"], code)
                                bundle_language_links.setdefault(key, []).append((fact, lang))
        if item.get("owned") and not item.get("covered_by_bundle"):
            owned = item.get("owned_rjcodes") or [(item.get("owned_variant") or {}).get("rjcode")]
            for code in owned:
                if code:
                    owned_products[code] = item

    covered = {}
    for code, bundle in owned_products.items():
        entries = facts_by_code.get(code)
        linked_language = ""
        if entries:
            fact = next((fact for owner, fact in entries if owner is bundle), None)
            if not fact:
                continue
        else:
            # 官方语言链可确认库存商品的发行形态，即使该语言没有独立的三版记录。
            links = bundle_language_links.get((bundle["canonical_rjcode"], code)) or ()
            if len(links) != 1:
                continue
            fact, linked_language = links[0]
        if fact.get("kind") != "bundle":
            continue
        members = fact.get("members") or ()
        label = next((row.get("label") or "" for row in members if row.get("rjcode") == fact["rjcode"]), "")
        included_media = _media_kinds(label)
        if not included_media:
            if linked_language:
                continue
            # 简中可能只写「套装版」，以同发行形态的官方语言链核对明确命名的原版。
            base = next((candidate for owner, candidate in facts_by_code.get(
                (fact.get("language_members") or {}).get("JPN"), ()) if owner is bundle), None)
            if not base:
                continue
            base_members = base.get("members") or ()
            base_label = next((row.get("label") or "" for row in base_members
                               if row.get("rjcode") == base.get("rjcode")), "")
            if base.get("kind") != "bundle" or (base.get("language_members") or {}).get(fact["lang"]) != code:
                continue
            included_media = _media_kinds(base_label)
        for member in members:
            if member.get("kind") not in included_media:
                continue
            target_entries = facts_by_code.get(member["rjcode"], ())
            for target, target_fact in target_entries:
                if target.get("owned") or not reciprocal(fact, target_fact):
                    continue
                target_code, target_lang = member["rjcode"], _language_key(target_fact["lang"])
                if linked_language:
                    language_members = target_fact.get("language_members") or {}
                    if language_members.get(target_lang) == target_code and language_members.get(linked_language):
                        target_code, target_lang = language_members[linked_language], linked_language
                    else:
                        # 发行组已确认覆盖本体；目标语言 RJ 未核实时不冒充实际收录。
                        target_code, target_lang = "", ""
                covered.setdefault(target["canonical_rjcode"], (code, target_code, target_lang))
            if linked_language:
                continue
            # 同一发行 RJ 可能由两个索引根引用，只覆盖有官方语言映射的另一个根。
            for target, alias_fact, alias_lang in localized_members.get(member["rjcode"], ()):
                if target.get("owned") or alias_lang != _language_key(fact["lang"]):
                    continue
                if any(owner is target for owner, _ in target_entries):
                    continue
                if any(reciprocal(fact, local_fact) and
                       (local_fact.get("language_members") or {}).get(_language_key(alias_fact["lang"])) == alias_fact["rjcode"]
                       for _, local_fact in target_entries):
                    covered.setdefault(target["canonical_rjcode"], (code, member["rjcode"], alias_lang))
    if not covered:
        return raw_items
    result = []
    for item in raw_items:
        coverage = covered.get(item["canonical_rjcode"])
        if not coverage:
            result.append(item)
            continue
        bundle_code, target, lang = coverage
        result.append({**item, "owned": True, "completion_owned": True,
                       "covered_by_bundle": bundle_code, "bundle_covered_variant": {"rjcode": target, "lang": lang}})
    return result
