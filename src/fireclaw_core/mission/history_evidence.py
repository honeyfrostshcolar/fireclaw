"""Small, cited observation cards for historical (never live) context."""
from __future__ import annotations

import json
from typing import Any

from fireclaw_core.memory.evidence_reads import unpack_records


def world_query_key(query: dict[str, Any]) -> str:
    """One filter/page identity; a larger limit is not a new page."""
    normalized = {key: value for key, value in query.items() if key not in {"limit", "max_chars"} and value is not None}
    normalized.setdefault("offset", 0)
    if isinstance(normalized.get("name"), str):
        normalized["name"] = normalized["name"].strip().casefold()
    return json.dumps(normalized, sort_keys=True, ensure_ascii=False)


def world_entity_page(data: dict[str, Any], query: dict[str, Any], *, allow_exact: bool = True) -> dict[str, Any]:
    """Fit an explicit entity read into one context item, without altering memory.

    The Facade owns filtering/permissions/offset. This projection can shorten
    a page further, and returns the first unread offset, not the Facade's
    potentially larger original page end.
    """
    if data.get("page_bounded") is True and allow_exact:
        # The Facade already bounded and accounted for exactly the delivered page.
        # Re-projecting here would make its coverage receipt inaccurate.
        return {**data, "request_query": dict(query)}
    raw_entities = (unpack_records(data["entity_table"]) if data.get("entity_encoding") == "table-v1"
                    else data.get("entities", []))
    if not isinstance(raw_entities, list):
        raise ValueError("World entity results must be a list.")
    offset = data.get("offset", query.get("offset", 0))
    total = data.get("total_entities", len(raw_entities))
    page = {
        "world_scope": data.get("world_scope"), "entities": [], "count": 0,
        "offset": offset, "total_entities": total, "next_offset": None,
        "truncated": False, "query": dict(query), "evidence_excerpt": True,
        "advisory_only": True, "can_authorize_action": False, "requires_current_state_revalidation": True,
        "identity_evidence_included": False,
    }
    for entity in raw_entities:
        card = {key: entity[key] for key in (
            "entity_id", "entity_kind", "canonical_name", "last_seen_at", "last_observed_pose",
            "latest_confidence", "freshness", "status",
        ) if key in entity}
        for key in ("source_mission_ids", "source_robot_ids", "evidence_event_ids"):
            values = entity.get(key, [])
            if isinstance(values, list):
                card[key] = values[:4]
                if len(values) > 4:
                    card[key + "_omitted"] = len(values) - 4
        attributes = entity.get("attributes", [])
        latest = attributes[-1] if isinstance(attributes, list) and attributes else {}
        if isinstance(latest, dict):
            card.update({key: latest[key] for key in (
                "position_status", "grounding", "image_sha256", "confidence_calibrated",
            ) if key in latest})
        candidate = {**page, "entities": [*page["entities"], card]}
        # Leave headroom for counts, next_offset, and the observation wrapper;
        # the existing assembler's 8000-character item bound is not increased.
        if len(json.dumps(candidate, ensure_ascii=False, sort_keys=True)) > 5500:
            break
        page["entities"].append(card)
    page["count"] = len(page["entities"])
    end = offset + page["count"]
    page["next_offset"] = end if end < total and page["count"] else None
    page["truncated"] = end < total
    if raw_entities and not page["entities"]:
        page["note"] = "First card exceeds the item budget; narrow the filter."
    return page


def observation_card(record: dict[str, Any], *, compact: bool = False) -> dict[str, Any]:
    """Keep provenance and image references ahead of potentially large payloads.

    In particular, do not turn a long VLM payload into an arbitrary JSON prefix:
    its image reference or failure status may occur after the truncation point.
    Image bytes, provider prompts, and raw model reasoning are not recalled.
    """
    content = record.get("content", {})
    metadata = content.get("_embodied", {})
    metadata = metadata if isinstance(metadata, dict) else {}
    card = {key: record[key] for key in (
        "record_id", "mission_id", "robot_id", "subtask_id", "created_at",
    ) if record.get(key) is not None}
    card.update(record_type="observation", historical_only=True, can_authorize_action=False)
    card["observed_at"] = metadata.get("observed_at") or record.get("created_at")
    card["derived_from"] = metadata.get("derived_from", [])
    for key in ("source_type", "runtime_mode", "world_scope"):
        if key in metadata:
            card[key] = metadata[key]
    provenance = metadata.get("provenance", {})
    provenance = provenance if isinstance(provenance, dict) else {}
    card["provenance"] = {key: provenance[key] for key in (
        "producer_type", "producer_id", "source_id", "evidence_kind", "method_id", "sensor_id", "source_record_ids",
    ) if key in provenance}
    card["content"] = {key: content[key] for key in (
        "observation_kind", "status", "reason", "summary", "model", "method_id",
        "position_status", "confidence_calibrated", "trigger",
    ) if key in content}
    image = content.get("image")
    if isinstance(image, dict):
        card["content"]["image"] = {key: image[key] for key in (
            "sha256", "relative_path", "media_type", "bytes", "width", "height",
            "frame_id", "ros_stamp_seconds",
        ) if key in image}
    entities = content.get("entities")
    if isinstance(entities, list):
        card["content"]["entity_count"] = len(entities)
        card["content"]["entity_labels"] = [
            {key: entity[key] for key in ("label", "name", "entity_kind", "confidence") if key in entity}
            for entity in entities[:12] if isinstance(entity, dict)
        ]
        card["content"]["entities_projected"] = True
    if compact:
        card["content"].pop("entity_labels", None)
        if "image" in card["content"]:
            card["content"]["image"] = {
                key: value for key, value in card["content"]["image"].items()
                if key in {"sha256", "relative_path", "media_type"}
            }
    # Ordinary non-visual observations retain a bounded payload, too.
    if not card["content"]:
        card["content"] = {key: value for key, value in content.items() if key != "_embodied"}
    return card


def visual_history_records(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Fold only proven matching capture receipts; keep failed/unanalysed frames."""
    images = [row for row in records if row.get("record_type") == "observation"
              and isinstance(row.get("content", {}).get("image"), dict)]
    analyses, captures = [], []
    for row in images:
        is_analysis = (row["content"].get("status") is not None
                       or isinstance(row["content"].get("summary"), str))
        (analyses if is_analysis else captures).append(row)

    def metadata(row: dict[str, Any]) -> dict[str, Any]:
        value = row["content"].get("_embodied")
        return value if isinstance(value, dict) else {}

    source_ids: set[str] = set()
    for row in analyses:
        references = metadata(row).get("derived_from")
        if isinstance(references, (list, tuple)):
            source_ids.update(source for source in references if isinstance(source, str))

    def frame_key(row: dict[str, Any]) -> tuple[str, str, str] | None:
        content = row["content"]
        digest = content["image"].get("sha256")
        observed_at = metadata(row).get("observed_at") or row.get("created_at")
        robot_id = row.get("robot_id")
        # A repeated image hash alone is not proof of the same capture. Missing
        # references/time must never cause unrelated receipts to disappear.
        if not all(isinstance(value, str) and value for value in (digest, observed_at, robot_id)):
            return None
        return digest, observed_at, robot_id

    analysed_frames = {key for row in analyses if (key := frame_key(row)) is not None}
    unmatched = [row for row in captures if row.get("record_id") not in source_ids
                 and frame_key(row) not in analysed_frames]
    return analyses + unmatched, {
        "analyses": len(analyses), "successful_analyses": sum(row["content"].get("status") == "observed" for row in analyses),
        "failed_analyses": sum(row["content"].get("status") == "failed" for row in analyses),
        "captures": len(captures), "folded_captures": len(captures) - len(unmatched),
        "unanalysed_captures": len(unmatched),
    }


def _world_answer_lines(pages: list[dict[str, Any]]) -> list[str]:
    entities = {entity["entity_id"]: entity for page in pages for entity in (
        unpack_records(page["entity_table"]) if page.get("entity_encoding") == "table-v1" else page.get("entities", [])
    )
                if isinstance(entity, dict) and isinstance(entity.get("entity_id"), str)}
    lines = [f"共享实体记忆：已取得 {len(entities)} 条不同实体记录，不代表已确认有同样数量的物理物体。"]
    positioned = sum(entity.get("last_observed_pose") is not None for entity in entities.values())
    lines.append(f"其中 {positioned} 条带有历史位置字段；其余未记录物体位置，不能用机器人位姿补成 map 坐标。")
    ordered = sorted(entities.values(), key=lambda entity: entity.get("last_observed_pose") is None)
    for entity in ordered[:8]:
        pose = entity.get("last_observed_pose")
        attributes = entity.get("attributes") or []
        latest = attributes[-1] if attributes and isinstance(attributes[-1], dict) else {}
        image_hash = entity.get("image_sha256") or latest.get("image_sha256")
        position = json.dumps(pose, ensure_ascii=False) if pose is not None else "未记录/未知"
        lines.append(f"- {entity.get('canonical_name') or entity['entity_id']}（{entity['entity_id']}）；"
                     f"观察时间 {entity.get('last_seen_at') or '未知'}；来源任务 {entity.get('source_mission_ids', [])}；"
                     f"历史位置 {position}；图片哈希 {image_hash or '未提供'}；"
                     f"证据事件 {entity.get('evidence_event_ids', [])}。")
    if len(entities) > 8:
        lines.append("- 为控制篇幅仅展示前 8 条已取实体记录，以上不是全部实体清单。")
    by_filter: dict[str, list[dict[str, Any]]] = {}
    for page in pages:
        filters = {key: value for key, value in page.get("query", {}).items() if key not in {"offset", "limit"}}
        by_filter.setdefault(world_query_key(filters), []).append(page)
    for filtered_pages in by_filter.values():
        covered = {position for page in filtered_pages for position in range(page.get("offset", 0),
                   page.get("offset", 0) + len(page.get("entities", [])))}
        total = max((page.get("total_entities", 0) for page in filtered_pages), default=0)
        if len(covered) < total:
            lines.append(f"- 一个筛选结果尚有 {total - len(covered)} 条未读取，不能推断全部记忆都没有位置或身份依据。")
        latest = filtered_pages[-1]
        if latest.get("snapshot_id"):
            lines.append("- 快照续读引用：" + json.dumps(
                latest.get("resume_query") or {"snapshot_id": latest["snapshot_id"], "offset": 0}, ensure_ascii=False,
            ) + "；这保留原始证据入口，不表示所有详情已读完。")
    lines.append("实体卡是来源证据的摘录；同名或相同记忆 ID 本身不证明跨帧/跨任务同一物体，"
                 "本次卡片没有提供足以核验物体身份的依据，不能替代跟踪、几何匹配或人工确认。")
    return lines


def memory_read_index(observations: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Keep source entry points even when old evidence leaves working context."""
    snapshots: dict[str, dict[str, Any]] = {}
    for observation in observations:
        data = observation.get("data", {})
        snapshot_id = data.get("snapshot_id")
        if not isinstance(snapshot_id, str):
            continue
        entry = snapshots.setdefault(snapshot_id, {"snapshot_id": snapshot_id})
        if isinstance(data.get("source_ref"), str):
            entry["source_ref"] = data["source_ref"]
        if "total_entities" in data:
            entry.update(total_entities=data["total_entities"], next_query=data.get("next_query"),
                         resume_query=data.get("resume_query"),
                         structured_scan=data.get("structured_scan"), catalog_coverage=data.get("catalog_coverage"))
        if "record_id" in data:
            entry["last_read"] = {key: data[key] for key in (
                "record_kind", "record_id", "field", "next_offset", "field_coverage", "resume_read",
            ) if key in data}
    if not snapshots:
        return None
    return {"record_id": "memory-read-index", "snapshots": list(snapshots.values()),
            "historical_only": True, "can_authorize_action": False,
            "note": "Old pages may leave working context. Recover original fields with snapshot_id and entity/event ID; coverage is delivery, not model understanding."}


def history_answer_fallback(observations: list[dict[str, Any]], *, reason: str) -> str:
    """A bounded evidence-only answer when the model cannot finish safely."""
    lines = ["记忆查询已收尾；以下为宿主根据已取到记录整理的有限结果，本次只读收尾未下发机器人动作或重新拍照。",
             f"收尾原因：{reason}。这不是完整的模型总结，未查询到的内容不能据此推断。"]
    exact_reads = [item for item in observations if item.get("kind") in {"world_memory_evidence", "context_source"}]
    if len(exact_reads) > 4:
        lines.append(f"本次已返回{len(exact_reads)}个原文片段，以下只展示最后4个的有限摘录；原文仍可按快照和证据ID读取。")
    for observation in exact_reads[-4:]:
        if observation.get("kind") in {"world_memory_evidence", "context_source"}:
            data = observation.get("data", {})
            lines.append(f"原文证据 {data.get('record_id')}，字段 {data.get('field') or '/'}，"
                         f"快照 {data.get('snapshot_id')}，范围 {data.get('offset')}—"
                         f"{data.get('offset', 0) + len(data.get('text', ''))}/{data.get('total_chars')}；"
                         f"续读偏移 {data.get('next_offset')}。")
            lines.append(data.get("text", "")[:500])
            if isinstance(data.get("source_ref"), str):
                lines.append("原文续读入口：" + json.dumps(data.get("resume_read") or {
                    "source_ref": data["source_ref"], "field": data.get("field", ""), "offset": 0,
                }, ensure_ascii=False))
    missions: dict[str, dict[str, Any]] = {}
    world_pages = []
    for observation in observations:
        if observation.get("kind") == "shared_world_entities":
            world_pages.append(observation.get("data", {}))
            continue
        if observation.get("kind") != "task_history":
            continue
        data = observation.get("data", {})
        mid = data.get("mission_id")
        if not isinstance(mid, str):
            continue
        item = missions.setdefault(mid, {"records": {}, "pages": [], "sync": None})
        item["pages"].append(data)
        item["sync"] = data.get("robot_memory_sync")
        for row in data.get("records", []):
            item["records"][row.get("record_id") or str(row)] = row
    for mid, item in list(missions.items())[:8]:
        lines.append(f"任务 {mid}：已取得 {len(item['records'])} 条不同记录。")
        for row in list(item["records"].values())[:12]:
            content = row.get("content", {})
            text = content.get("summary") or content.get("reason")
            image = content.get("image", {})
            image = image if isinstance(image, dict) else {}
            if not text and image:
                text = "只有图片引用，未取得成功分析，不能据此描述场景。"
            if not isinstance(text, str):
                continue
            lines.append(f"- 观察时间 {row.get('observed_at') or row.get('created_at') or '未知'}；"
                         f"来源机器人 {row.get('robot_id') or '未知'}；记录 {row.get('record_id') or '未知'}；"
                         f"状态 {content.get('status') or '未提供'}：{text[:350]}；"
                         f"图片 {image.get('relative_path') or image.get('sha256') or '未提供'}。")
        by_view: dict[str, list[dict[str, Any]]] = {}
        for page in item["pages"]:
            by_view.setdefault(page.get("view", "all"), []).append(page)
        for view, pages in by_view.items():
            covered = {position for page in pages for position in range(page.get("offset", 0),
                       page.get("offset", 0) + len(page.get("records", [])))}
            total = max((page.get("total_records", 0) for page in pages), default=0)
            if len(covered) < total:
                lines.append(f"- {view} 视图尚有 {total - len(covered)} 条记录未读取，不能声称完整覆盖。")
        if any(row.get("truncated") for row in item["records"].values()) or any(
            page.get("restricted_records_omitted", 0) for page in item["pages"]
        ):
            lines.append("- 部分记录被裁剪或因权限省略，不能声称已完整覆盖。")
        if len(item["records"]) > 12:
            lines.append("- 宿主摘要仅展示前 12 条已取记录，另有记录未展示。")
        if item["sync"] and item["sync"].get("status") not in {"synced", "not_applicable"}:
            lines.append(f"- Robot 记忆同步状态为 {item['sync'].get('status')}，来源证据可能未取全。")
    if world_pages:
        lines.extend(_world_answer_lines(world_pages))
    if not missions and not world_pages:
        lines.append("尚未取得可供总结的任务详情；不能断言没有视觉观察、动作或失败。")
    lines.append("跨帧或跨任务是否为同一物体，不能仅凭这些描述确认；历史观察也不能证明现场当前状态。")
    text = "\n".join(lines)
    return text if len(text) <= 6500 else text[:6400] + "\n[宿主摘要达到长度上限；尚有已取记录未展示，未执行新动作。]"
