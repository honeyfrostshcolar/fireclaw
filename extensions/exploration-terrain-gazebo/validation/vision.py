"""Filter truncated simulation props before depth lookup."""
import json


def complete_props(detections):
    """Avoid replacing a landmark with the position of its last visible edge."""
    scene = json.loads(detections)
    full = []
    for item in scene["entities"]:
        x0, y0, x1, y1 = item["bbox"]
        if 0.02 <= x0 < x1 <= 0.98 and 0.02 <= y0 < y1 <= 0.98:
            full.append(item)
    return json.dumps({"summary": f"Detected {len(full)} complete simulation props.", "entities": full})
