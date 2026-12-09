"""一份作品数据、轻量展示索引；页窗口与发布头使用同一个 SQL 快照。"""
from __future__ import annotations

import hashlib
import orjson
from sqlalchemy import text

from .circle_completion_projection import build_projection_rows, projection_query
from .circle_completion_presentation import completion_bonus_inventory_scope


def fingerprint(value):
    return hashlib.sha256(orjson.dumps(value, option=orjson.OPT_SORT_KEYS)).hexdigest()


def build_normalized_rows(service, items, *, order_keys=None):
    entities, aliases, groups, members = {}, {}, {}, {}
    bonus_scope = completion_bonus_inventory_scope(items)
    hidden_bonuses, bonus_options = bonus_scope
    hidden_bonuses = hidden_bonuses | {
        item["canonical_rjcode"] for item in items
        if item.get("is_bonus_work") and service._completion_is_bonus_without_cover(item)
    }
    canonical_by_owned_rj = {
        rjcode: item["canonical_rjcode"] for item in items if item.get("owned") and not item.get("is_bonus_work")
        for rjcode in (item.get("owned_rjcodes") or [(item.get("owned_variant") or {}).get("rjcode")]) if rjcode
    }
    visible_items, covered_aliases = [], {}
    for item in items:
        code = item["canonical_rjcode"]
        payload = {key: value for key, value in item.items()
                   if key not in ("source_compare", "bonus_works", "bonus_download_options")}
        if code in bonus_options:
            payload["bonus_download_options"] = bonus_options[code]
        if not item.get("is_bonus_work"):
            payload["has_attached_bonus"] = any(option["canonical_rjcode"] not in hidden_bonuses
                                                for option in bonus_options.get(code, ()))
        compare = item.get("source_compare")
        entities[code] = dict(canonical_rjcode=code, payload=payload, compare_payload=compare,
                              fingerprint=fingerprint([payload, compare]))
        for alias in service._completion_item_codes(item):
            aliases[code, alias] = dict(canonical_rjcode=code, rjcode=alias)
        bundle = canonical_by_owned_rj.get(item.get("covered_by_bundle")) if not item.get("is_bonus_work") else None
        if bundle and bundle != code:
            covered_aliases.setdefault(bundle, set()).update(service._completion_item_codes(item))
        else:
            visible_items.append(item)
    for bundle, codes in covered_aliases.items():
        for alias in codes:
            aliases[bundle, alias] = dict(canonical_rjcode=bundle, rjcode=alias)
    for row in build_projection_rows(service, visible_items, lightweight=True, bonus_scope=bonus_scope):
        payload = row.pop("payload")
        row.pop("compare_payload")
        code = payload["canonical_rjcode"]
        if code in covered_aliases:
            extra = sorted(covered_aliases[code])
            row["aliases"] = list(dict.fromkeys([*row["aliases"], *extra]))
            row["search_text"] += " " + " ".join(extra).lower()
        row["sort_key"] = (order_keys or {}).get(code, "")
        if order_keys is not None:
            # 稳定身份与排序分开：插入新作不重写整圈 position。
            row["position"] = int(code[2:])
        key = row["variant"], code
        group_members = service._completion_group_members(payload) if row["variant"] != "list" else [payload]
        member_rows = []
        for order, member in enumerate(group_members):
            member_code = member["canonical_rjcode"]
            presentation = {key: member[key] for key in ("completion_card_dimmed", "completion_card_mixed_group") if key in member}
            value = dict(variant=row["variant"], group_key=code, canonical_rjcode=member_code,
                         member_order=order, presentation=presentation)
            member_rows.append(value)
            members[row["variant"], code, member_code] = value
        groups[key] = dict(**row, group_key=code, fingerprint=fingerprint([row, member_rows]))
    return entities, aliases, groups, members


def page_statement(**query):
    statement, params, card = projection_query("", **query)
    missing_card = card and query.get("tab", "missing") == "missing"
    source = "circle_completion_groups"
    scope = "circle_id = :circle AND generation = (SELECT active_generation FROM head)"
    card_rows = ""
    if missing_card:
        # 已发布的旧卡片组仍含已收录主作；用特典自己的索引列参与筛选、排序和分页。
        source = "missing_cards"
        scope = "true"
        card_rows = """
        card_groups AS MATERIALIZED (
            SELECT * FROM circle_completion_groups
            WHERE circle_id=:circle AND generation=(SELECT active_generation FROM head) AND variant=:variant
        ), missing_cards AS (
            SELECT variant, position, sort_key, tags, search_text, aliases, parent_codes, is_bonus,
                   release_timestamp, unreleased, title, member_count
            FROM card_groups WHERE NOT tags @> ARRAY['tab:owned']
            UNION ALL
            SELECT g.variant, -1 - b.position, b.sort_key, b.tags, b.search_text, b.aliases, b.parent_codes,
                   b.is_bonus, b.release_timestamp, b.unreleased, b.title, b.member_count
            FROM card_groups g JOIN circle_completion_group_members m USING(circle_id,generation,variant,group_key)
            JOIN circle_completion_groups b ON b.circle_id=g.circle_id AND b.generation=g.generation
                AND b.variant='list' AND b.group_key=m.canonical_rjcode
            WHERE g.tags @> ARRAY['tab:owned'] AND b.tags @> ARRAY['tab:missing']
                AND m.member_order > 0
        ), """
    statement = statement.replace("WITH filtered", "filtered", 1).replace(
        "FROM circle_completion_projection_rows", f"FROM {source}"
    ).replace("projection_id = :identity", scope)
    if query.get("sort", "updated_desc") not in ("release_asc", "release_desc"):
        statement = statement.replace("OVER (ORDER BY position)", 'OVER (ORDER BY sort_key DESC, position)')
    if missing_card:
        # 负位置区分旧快照里拆出来的列表行；排序仍取它的原始位置。
        statement = statement.replace(", position) AS ordinal", ", CASE WHEN position < 0 THEN -1 - position ELSE position END) AS ordinal")
    statement = statement[:statement.index(
        " SELECT bounds.*, page_window.root, page_window.members FROM bounds"
    )]
    source_position = "CASE WHEN slot.position < 0 THEN -1 - slot.position ELSE slot.position END" if missing_card else "slot.position"
    source_variant = "CASE WHEN slot.position < 0 THEN 'list' ELSE :variant END" if missing_card else ":variant"
    key_variants = "IN (:variant, 'list')" if missing_card else "= :variant"
    # OFFSET 0 保留相关子查询的边界，让整页成员按完整键查关联行。
    sql = """WITH head AS MATERIALIZED (
        SELECT c.circle_id, c.circle_name, c.last_indexed_at, h.active_generation, h.revision, h.summary, h.as_of,
               COALESCE(h.applied_seq, 0) AS applied_seq, COALESCE(ctrl.requested_seq, 0) AS requested_seq,
               COALESCE(ctrl.last_error, '') AS last_error
        FROM circle_catalogs c LEFT JOIN circle_completion_heads h USING(circle_id)
        LEFT JOIN circle_completion_controls ctrl USING(circle_id) WHERE c.circle_id=:circle
    ), """ + card_rows + statement + f""",
    scoped_keys AS MATERIALIZED (
        SELECT g.variant, g.position, g.group_key
        FROM head JOIN circle_completion_groups g
          ON g.circle_id=head.circle_id AND g.generation=head.active_generation
        WHERE g.variant {key_variants}
    ), page_keys AS MATERIALIZED (
        SELECT w.ordinal AS page_ordinal, w.root, slot.position, slot.ordinal AS slot_ordinal,
               g.variant, g.group_key
        FROM page_window w
        CROSS JOIN LATERAL unnest(w.members) WITH ORDINALITY AS slot(position, ordinal)
        JOIN scoped_keys g ON g.variant={source_variant} AND g.position={source_position}
    ), page_members AS MATERIALIZED (
        SELECT k.*, m.canonical_rjcode, m.member_order, m.presentation
        FROM head CROSS JOIN page_keys k
        CROSS JOIN LATERAL (
            SELECT m.canonical_rjcode, m.member_order, m.presentation
            FROM circle_completion_group_members m
            WHERE m.circle_id=head.circle_id AND m.generation=head.active_generation
              AND m.variant=k.variant AND m.group_key=k.group_key
            OFFSET 0
        ) m
    ), page_payloads AS (
        SELECT k.page_ordinal, jsonb_agg(jsonb_build_object(
            'position', k.position, 'member_order', k.member_order,
            'payload', s.payload || k.presentation,
            'compare_payload', CASE WHEN :with_compare THEN s.compare_payload ELSE NULL END
        ) ORDER BY k.position=k.root DESC, k.slot_ordinal, k.member_order) AS entries
        FROM head CROSS JOIN page_members k
        CROSS JOIN LATERAL (
            SELECT s.payload, s.compare_payload
            FROM circle_completion_work_states s
            WHERE s.circle_id=head.circle_id AND s.generation=head.active_generation
              AND s.canonical_rjcode=k.canonical_rjcode
            OFFSET 0
        ) s
        GROUP BY k.page_ordinal
    )
    SELECT head.*, bounds.*, w.root, p.entries
    FROM head CROSS JOIN bounds LEFT JOIN page_window w ON true
    LEFT JOIN page_payloads p ON p.page_ordinal=w.ordinal ORDER BY w.ordinal
    """
    params.pop("identity")
    params["with_compare"] = query.get("tab") == "compare"
    return sql, params, card


def read_page(db, circle_id, *, page=1, page_size=10, **query):
    sql, params, card = page_statement(**query)
    params.update(circle=circle_id, page=max(1, int(page)), size=max(1, min(1000, int(page_size))))
    windows = db.execute(text(sql), params).mappings().all()
    if not windows:
        raise ValueError("社团索引不存在")
    header = windows[0]
    rows = []
    compare = query.get("tab") == "compare"
    for window in windows:
        entries = window["entries"] or []
        if not entries:
            continue
        root = next(entry["payload"] for entry in entries
                    if entry["position"] == window["root"] and entry["member_order"] == 0)
        root.pop("has_attached_bonus", None)
        if window["root"] < 0:
            root.update(completion_card_dimmed=False, completion_card_mixed_group=False)
        if compare:
            root["source_compare"] = entries[0]["compare_payload"]
        else:
            # 分组成员以独立作品身份去重；展示版本不能吞掉另一个作品。
            seen = {str(root["canonical_rjcode"]).upper()}
            bonuses = []
            for entry in entries:
                item = entry["payload"]
                code = str(item["canonical_rjcode"]).upper()
                if code not in seen:
                    bonuses.append(item)
                    seen.add(code)
            if bonuses:
                root["bonus_works"] = bonuses
        rows.append(root)
    summary = published_header(header, query.get("include_dl_only", True))
    summary["filtered_count"] = header["filtered_count"]
    if query.get("tab", "missing") == "missing":
        summary["missing_count"] = header["filtered_count"]
    return dict(**summary, rows=rows, total=header["total"], page=header["page"],
                page_count=header["page_count"], page_size=params["size"])


def read_selection(db, circle_id, *, details=False, include_compare=False, **query):
    """全选只投影必要字段；定位使用与分页相同的筛选、挂靠及排序。"""
    sql, params, _ = page_statement(**{**query, "view_mode": "list"})
    sql = sql[:sql.index(", stats AS (")]
    fields = ("canonical_rjcode", "display_rjcode", "title", "owned", "local_owned", "server_owned",
              "has_downloadable_source", "has_asmr_one", "is_bonus_work", "early_bonus_status",
              "is_unreleased", "release_date", "original_release_date", "bonus_parent_rjcode",
              "has_attached_bonus")
    payload = "s.payload" if details else "jsonb_build_object(" + ",".join(
        f"'{field}',s.payload->'{field}'" for field in fields) + ")"
    if include_compare:
        payload = "s.payload || jsonb_build_object('source_compare', s.compare_payload)"
    sql += f""", selected AS (
        SELECT {payload} AS payload, f.aliases, root.group_key AS parent,
               dense_rank() OVER (ORDER BY gr.ordinal)::integer - 1 AS group_index,
               f.ordinal
        FROM filtered f JOIN groups gr ON f.position=ANY(gr.members)
        JOIN circle_completion_groups root ON root.circle_id=:circle
             AND root.generation=(SELECT active_generation FROM head)
             AND root.variant=:variant AND root.position=gr.root
        JOIN circle_completion_work_states s ON s.circle_id=:circle
             AND s.generation=root.generation AND s.canonical_rjcode=(
                 SELECT group_key FROM circle_completion_groups WHERE circle_id=:circle
                 AND generation=root.generation AND variant=:variant AND position=f.position)
    ) SELECT head.*, selected.* FROM head LEFT JOIN selected ON true ORDER BY selected.ordinal"""
    params.update(circle=circle_id)
    records = db.execute(text(sql), params).mappings().all()
    if not records:
        raise ValueError("社团索引不存在")
    return published_header(records[0], query.get("include_dl_only", True)), [
        dict(row) for row in records if row["payload"] is not None]


def locate_edition(db, circle_id, rjcode, **query):
    """发行按钮给出独立原作 RJ，直接按其发布状态选择标签。"""
    edition = db.execute(text("""
        SELECT s.payload->>'owned' = 'true' AS owned, s.payload->>'covered_by_bundle' AS bundle
        FROM circle_completion_heads h
        JOIN circle_completion_work_states s ON s.circle_id=h.circle_id AND s.generation=h.active_generation
        WHERE h.circle_id=:circle AND s.canonical_rjcode=:rjcode
    """), dict(circle=circle_id, rjcode=rjcode)).mappings().one_or_none()
    if edition is None:
        return None
    tab = "owned" if edition["owned"] else "missing"
    header, hit = locate_card(db, circle_id, rjcode, exact=not edition["bundle"], **{**query, "tab": tab})
    return header, hit, tab


def locate_card(db, circle_id, rjcode, *, exact=False, **query):
    """用已发布卡片的位置定位本体或特典，不读取整圈展示数据。"""
    sql, params, card = page_statement(**query)
    sql = sql[:sql.index(", stats AS (")]
    missing_card = card and query.get("tab", "missing") == "missing"
    group_position = "CASE WHEN g.variant='list' THEN -1 - g.position ELSE g.position END" if missing_card else "g.position"
    variants = "g.variant IN (:variant, 'list')" if missing_card else "g.variant=:variant"
    if not card:
        # 列表里的特典可挂到前面的主作，组的原始 ordinal 并不连续。
        sql += ", ranked AS (SELECT *, row_number() OVER (ORDER BY ordinal) AS rank FROM groups)"
    index = "gr.ordinal" if card else "gr.rank"
    group_join = f"JOIN groups gr ON gr.root={group_position}" if card else (
        """JOIN ranked gr ON g.position=ANY(gr.members)
        JOIN circle_completion_groups root ON root.circle_id=g.circle_id AND root.generation=g.generation
             AND root.variant=g.variant AND root.position=gr.root"""
    )
    parent = "g.group_key" if card else "root.group_key"
    exact_match = "AND a.canonical_rjcode=:rjcode" if exact else ""
    sql += f"""
    SELECT head.*, stats.total, hit.*
    FROM head CROSS JOIN (SELECT count(*) AS total FROM groups) stats
    LEFT JOIN LATERAL (
        SELECT {index} - 1 AS index, {parent} AS parent,
               s.canonical_rjcode, s.payload->>'display_rjcode' AS display_rjcode
        FROM circle_completion_work_aliases a
        JOIN circle_completion_group_members m USING(circle_id,generation,canonical_rjcode)
        JOIN circle_completion_groups g USING(circle_id,generation,variant,group_key)
        JOIN circle_completion_work_states s USING(circle_id,generation,canonical_rjcode)
        {group_join}
        WHERE a.circle_id=:circle AND a.generation=head.active_generation
          AND a.rjcode=:rjcode AND {variants} {exact_match}
        ORDER BY (a.canonical_rjcode = :rjcode) DESC, gr.ordinal, m.member_order
        LIMIT 1
    ) hit ON true
    """
    params.update(circle=circle_id, rjcode=rjcode)
    row = db.execute(text(sql), params).mappings().one_or_none()
    if row is None:
        raise ValueError("社团索引不存在")
    return published_header(row, query.get("include_dl_only", True)), row


def published_header(header, include_dl_only=True):
    stored = header["summary"] or {}
    summary = dict(stored.get("all" if include_dl_only else "visible", stored))
    for key in ("total_works", "filtered_count", "local_owned_count", "server_owned_count", "owned_count",
                "missing_count", "downloadable_count", "dl_only_count", "dl_count", "unreleased_count",
                "new_works_count", "bonus_works_count"):
        summary.setdefault(key, 0)
    summary.setdefault("owned_stats", dict.fromkeys(("total", "original", "simplified", "traditional", "subtitle", "bonus"), 0))
    summary.setdefault("compare_stats", dict.fromkeys(("total", "kikoeru", "dlsite", "asmr_one", "yaas", "link_sheet", "missing"), 0))
    summary.setdefault("status_filter_counts", {"missing": {}, "owned": {}})
    revision = int(header["revision"] or 0)
    pending = header["requested_seq"] > header["applied_seq"] or not revision
    status = "failed" if header["last_error"] else "building" if not revision else "stale" if pending else "ready"
    summary.update(circle_id=header["circle_id"], circle_name=header["circle_name"])
    if "last_indexed_at" in header:
        indexed_at = header["last_indexed_at"]
        summary["last_indexed_at"] = indexed_at.isoformat() if indexed_at else None
    return dict(**summary,
                status=status, revision=revision, pending_changes=pending,
                as_of=header["as_of"].isoformat() if header["as_of"] else None,
                data_version=f"{header['active_generation'] or 'building'}/{revision}")


def read_summary(db, circle_id, *, include_dl_only=True):
    sql, params, _ = page_statement()
    sql = sql[:sql.index(", filtered AS")]+" SELECT * FROM head"
    header = db.execute(text(sql), {"circle": circle_id}).mappings().first()
    if header is None:
        raise ValueError("社团索引不存在")
    return published_header(header, include_dl_only)


def read_recent(sessions, keyword="", limit=30):
    """单次查询发布摘要，避免目录请求扫描所有社团作品。"""
    from sqlalchemy import select, func
    from ..models.database import CircleCatalog, CircleCompletionHead as Head, CircleCompletionControl as Control
    safe_limit = max(1, min(1000, int(limit)))
    statement = select(CircleCatalog, Head, Control).outerjoin(Head,
        Head.circle_id == CircleCatalog.circle_id).outerjoin(Control,
        Control.circle_id == CircleCatalog.circle_id)
    if keyword:
        escaped = keyword.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        statement = statement.where(func.concat(CircleCatalog.circle_name_normalized, " ",
            CircleCatalog.circle_name, " ", CircleCatalog.circle_id).ilike(f"%{escaped}%", escape="!"))
    statement = statement.order_by(CircleCatalog.last_indexed_at.desc()).limit(safe_limit * 2 + 16)
    output, seen = [], set()
    with sessions() as db:
        for catalog, head, control in db.execute(statement):
            key = catalog.circle_name_normalized or catalog.circle_id
            if key in seen:
                continue
            seen.add(key)
            summary = published_header(dict(circle_id=catalog.circle_id, circle_name=catalog.circle_name,
                last_indexed_at=catalog.last_indexed_at,
                summary=head.summary if head else {}, revision=head.revision if head else 0,
                active_generation=head.active_generation if head else None, as_of=head.as_of if head else None,
                applied_seq=head.applied_seq if head else 0, requested_seq=control.requested_seq if control else 0,
                last_error=control.last_error if control else ""))
            item = {**catalog.to_dict(), **summary}
            item.update(dl_works=summary["dl_count"], server_owned=summary["owned_count"],
                server_owned_count=summary["owned_count"], kikoeru_owned_count=summary["server_owned_count"],
                missing=summary["missing_count"], new_works_count=summary.get("email_works_count", 0),
                new_works_48h_count=summary["new_works_count"], new_works_24h_count=summary["new_works_count"])
            output.append(item)
            if len(output) == safe_limit:
                break
    return output
