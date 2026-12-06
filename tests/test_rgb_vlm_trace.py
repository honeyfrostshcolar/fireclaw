"""Readable trace export tests; no ROS, network, model or child-process launch."""

import base64
import hashlib
import importlib.util
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("rgb_vlm_trace_tests", ROOT / "tools/perception/rgb_vlm_trace.py")
trace = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trace)


def test_export_preserves_actual_response_and_checks_image_identity(tmp_path):
    image = b"fixture-image-bytes"
    scene = {"summary": "fixture scene", "entities": [{"name": "object", "confidence": 0.9}]}
    content = json.dumps(scene)
    def save(name, value):
        (tmp_path / name).write_text(json.dumps(value), encoding="utf-8")
    (tmp_path / "image.jpg").write_bytes(image)
    save("manifest.json", {"image_file": "image.jpg", "image_sha256": hashlib.sha256(image).hexdigest(),
                           "status": "observed", "motion_commands_sent": 0, "formal_memory_modified": False})
    save("vlm-request.exact.json", {"max_tokens": 4096, "messages": [{"content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}}
    ]}]})
    save("vlm-output.json", {"content": content})
    save("vlm-response.raw.json", {"choices": [{"message": {"content": content}}], "usage": {
        "completion_tokens": 2400, "completion_tokens_details": {"reasoning_tokens": 1700}}})
    records = [
        {"record_type": "entity_mention", "content": {"name": "object", "_embodied": {"pose": None}}},
        {"record_type": "relation", "content": {"_relation": {"relation_type": "observed_in"}}},
    ]
    (tmp_path / "embodied-memory.jsonl").write_text("\n".join(json.dumps(item) for item in records))
    verification = trace.export_trace(tmp_path)
    assert verification["sent_bytes_equal_saved_jpeg"] and verification["image_hash_matches_manifest"]
    assert verification["raw_content_equals_exported_content"]
    assert verification["relation_counts"] == {"observed_in": 1}
    assert verification["entity_candidates"] == 1 and verification["entity_poses_all_unknown"]
    assert verification["visible_output_tokens"] == 700
    assert json.loads((tmp_path / "vlm-scene-output.json").read_text()) == scene
    assert json.loads((tmp_path / "entity-mention-example.json").read_text()) == records[0]
    (tmp_path / "image.jpg").write_bytes(b"different")
    assert not trace.export_trace(tmp_path)["sent_bytes_equal_saved_jpeg"]


def test_cleanup_does_nothing_without_an_owned_process():
    assert trace.stop_owned(None) == {"started": False}
