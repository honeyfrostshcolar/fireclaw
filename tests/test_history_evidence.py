from copy import deepcopy
import json

from fireclaw_core.mission.history_evidence import (
    history_answer_fallback,
    observation_card,
    visual_history_records,
    world_entity_page,
    world_query_key,
)


def _frame(record_id, *, status=None, digest="image-hash", at="2026-10-20T07:55:34+00:00", sources=()):
    content = {
        "image": {"sha256": digest, "relative_path": "rgb/frame.jpg", "width": 640},
        "_embodied": {"observed_at": at, "derived_from": list(sources)},
    }
    if status is not None:
        content.update(status=status, summary="gray floor" if status == "observed" else "", reason="provider_error")
    return {"record_id": record_id, "record_type": "observation", "mission_id": "mission-old",
            "robot_id": "robot-1", "created_at": at, "content": content}


def test_visual_projection_folds_only_matching_receipts_without_mutation():
    rows = [
        _frame("capture-1"),
        _frame("analysis-1", status="observed", sources=("capture-1",)),
        _frame("capture-2", digest="failed-image"),
        _frame("analysis-2", status="failed", digest="failed-image", sources=("capture-2",)),
        _frame("capture-3", digest="unanalysed-image"),
    ]
    before = deepcopy(rows)
    projected, counts = visual_history_records(rows)
    assert [row["record_id"] for row in projected] == ["analysis-1", "analysis-2", "capture-3"]
    assert counts == {"analyses": 2, "successful_analyses": 1, "failed_analyses": 1,
                      "captures": 3, "folded_captures": 2, "unanalysed_captures": 1}
    assert rows == before


def test_identical_image_at_another_time_or_robot_is_not_the_same_capture():
    rows = [_frame("analysis", status="observed"), _frame("paired-capture"),
            _frame("later-capture", at="2026-10-20T07:56:34+00:00"),
            {**_frame("other-robot"), "robot_id": "robot-2"}]
    projected, counts = visual_history_records(rows)
    assert {row["record_id"] for row in projected} == {"analysis", "later-capture", "other-robot"}
    assert counts["folded_captures"] == 1


def test_missing_frame_identity_never_folds_unrelated_receipts():
    rows = [_frame("analysis", status="observed", digest=None, at=None),
            _frame("capture", digest=None, at=None)]
    projected, counts = visual_history_records(rows)
    assert len(projected) == 2
    assert counts["unanalysed_captures"] == 1


def test_compact_card_keeps_time_source_and_evidence_not_image_bytes():
    row = _frame("analysis", status="observed", sources=("capture",))
    row["content"]["image"].update(base64="private-image-bytes", data="private-image-bytes")
    row["content"]["entities"] = [{"label": "cylinder", "confidence": 0.6}]
    row["content"]["_embodied"]["provenance"] = {"evidence_kind": "cognitive_artifact", "method_id": "vlm:v1"}
    card = observation_card(row, compact=True)
    assert card["record_id"] == "analysis" and card["mission_id"] == "mission-old"
    assert card["observed_at"] == row["created_at"]
    assert card["derived_from"] == ["capture"]
    assert card["provenance"]["method_id"] == "vlm:v1"
    assert card["content"]["image"] == {"sha256": "image-hash", "relative_path": "rgb/frame.jpg"}
    assert card["content"]["summary"] == "gray floor"
    assert card["content"]["entity_count"] == 1
    assert "entity_labels" not in card["content"]
    assert card["can_authorize_action"] is False


def test_host_fallback_cites_available_evidence_and_unread_pages():
    row = observation_card(_frame("analysis", status="observed"), compact=True)
    answer = history_answer_fallback([{"kind": "task_history", "data": {
        "mission_id": "mission-old", "view": "visual", "offset": 0, "total_records": 3,
        "records": [row], "robot_memory_sync": {"status": "partial"},
    }}], reason="answer_only_decision_rejected")
    for value in ("mission-old", "robot-1", "2026-10-20T07:55:34+00:00", "analysis", "rgb/frame.jpg", "gray floor"):
        assert value in answer
    assert "2 条记录未读取" in answer and "partial" in answer
    assert "不能仅凭这些描述确认" in answer and "不是完整的模型总结" in answer


def test_host_fallback_explains_missing_analysis_or_missing_details():
    raw = observation_card(_frame("capture"), compact=True)
    answer = history_answer_fallback([{"kind": "task_history", "data": {
        "mission_id": "mission-old", "view": "visual", "records": [raw], "total_records": 1,
    }}], reason="deliberation_timeout")
    assert "只有图片引用" in answer and "rgb/frame.jpg" in answer
    empty = history_answer_fallback([], reason="deliberation_timeout")
    assert "不能断言没有视觉观察、动作或失败" in empty


def _world_entity(index, *, pose=None):
    return {
        "entity_id": f"entity-{index}", "entity_kind": "equipment", "canonical_name": f"object-{index}",
        "last_seen_at": "2026-10-20T09:15:00+00:00", "last_observed_pose": pose,
        "source_mission_ids": ["mission-old"], "source_robot_ids": ["robot-1"],
        "evidence_event_ids": [f"observation-{index}"], "latest_confidence": 0.8,
        "attributes": [{"description": "large visual description " * 100,
                        "image_sha256": f"image-{index}", "position_status": "unknown" if pose is None else "located",
                        "grounding": "image_only" if pose is None else "sensor_pose", "confidence_calibrated": False}],
    }


def test_world_page_is_bounded_without_losing_pose_or_source_evidence():
    entities = [_world_entity(index) for index in range(50)]
    entities[0]["last_observed_pose"] = {"frame_id": "map", "x": 1.4, "y": -1.6}
    entities[0]["evidence_event_ids"] = [f"source-{i}" for i in range(10)]
    raw = {"entities": entities, "offset": 3, "total_entities": 55, "next_offset": 53}
    before = deepcopy(raw)
    page = world_entity_page(raw, {"limit": 50, "offset": 3})
    assert raw == before
    assert 0 < page["count"] < 50 and len(json.dumps(page, ensure_ascii=False)) < 5500
    assert page["next_offset"] == 3 + page["count"] and page["truncated"]
    first = page["entities"][0]
    assert first["last_observed_pose"] == entities[0]["last_observed_pose"]
    assert first["source_mission_ids"] == ["mission-old"] and first["source_robot_ids"] == ["robot-1"]
    assert first["last_seen_at"] == entities[0]["last_seen_at"] and first["image_sha256"] == "image-0"
    assert first["evidence_event_ids"] == [f"source-{i}" for i in range(4)]
    assert first["evidence_event_ids_omitted"] == 6 and "description" not in first and "attributes" not in first
    assert page["entities"][1]["last_observed_pose"] is None
    assert page["advisory_only"] and page["evidence_excerpt"] and not page["can_authorize_action"]
    assert page["identity_evidence_included"] is False


def test_world_page_empty_or_single_oversized_card_is_explicitly_incomplete():
    empty = world_entity_page({"entities": [], "total_entities": 0}, {})
    assert empty["count"] == 0 and empty["next_offset"] is None and not empty["truncated"]
    entity = _world_entity(0)
    entity["canonical_name"] = "x" * 10000
    page = world_entity_page({"entities": [entity], "total_entities": 1}, {})
    assert page["count"] == 0 and page["truncated"] and page["next_offset"] is None
    assert "exceeds" in page["note"]


def test_world_query_identity_distinguishes_pages_not_requested_page_size():
    assert world_query_key({"name": " Object ", "limit": 20}) == world_query_key(
        {"name": "object", "offset": 0, "limit": 50, "entity_kind": None})
    assert world_query_key({"offset": 1}) != world_query_key({})
    assert world_query_key({"entity_kind": "obstacle"}) != world_query_key({})


def test_world_fallback_preserves_unknown_positions_and_per_filter_coverage():
    pages = [world_entity_page({"entities": [_world_entity(0)], "offset": 0, "total_entities": 3}, {}),
             world_entity_page({"entities": [_world_entity(1)], "offset": 1, "total_entities": 3}, {"offset": 1}),
             world_entity_page({"entities": [_world_entity(0)], "offset": 0, "total_entities": 1},
                               {"entity_kind": "equipment"})]
    answer = history_answer_fallback([{"kind": "shared_world_entities", "data": page} for page in pages],
                                     reason="provider_api_error")
    assert "2 条不同实体记录" in answer and "0 条带有历史位置字段" in answer
    assert answer.count("1 条未读取") == 1
    for value in ("mission-old", "2026-10-20T09:15:00+00:00", "image-0", "observation-1", "未记录/未知"):
        assert value in answer
    assert "不能用机器人位姿" in answer and "相同记忆 ID 本身不证明" in answer
    assert "尚未取得可供总结的任务详情" not in answer


def test_world_fallback_does_not_discard_real_historical_pose_or_mixed_history():
    page = world_entity_page({"entities": [_world_entity(0, pose={"frame_id": "map", "x": 1.4, "y": -1.6})]}, {})
    answer = history_answer_fallback([
        {"kind": "shared_world_entities", "data": page},
        {"kind": "task_history", "data": {"mission_id": "mission-old", "records": [
            observation_card(_frame("analysis", status="observed"))]}},
    ], reason="deliberation_timeout")
    assert "1 条带有历史位置字段" in answer and '"x": 1.4' in answer
    assert "gray floor" in answer and "历史观察也不能证明现场当前状态" in answer
