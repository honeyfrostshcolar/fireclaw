"""Build a reproducible Gazebo Classic training bay and its independent evaluation labels."""
import math
from pathlib import Path
import xml.etree.ElementTree as ET

PLUGIN = Path(__file__).resolve().parents[1]
PROPS = PLUGIN.parent / "exploration-explore-lite/worlds/exploration_rooms.world"


def pose(x, y, z, pitch=0, yaw=0):
    return f"{x} {y} {z} 0 {pitch} {yaw}"


def box(parent, name, position, size, color="0.54 0.54 0.52"):
    for tag in ("visual", "collision"):
        element = ET.SubElement(parent, tag, name=name)
        ET.SubElement(element, "pose").text = position
        geometry = ET.SubElement(element, "geometry")
        ET.SubElement(ET.SubElement(geometry, "box"), "size").text = " ".join(map(str, size))
        if tag == "visual":
            material = ET.SubElement(element, "material")
            for channel in ("ambient", "diffuse"):
                ET.SubElement(material, channel).text = color + " 1"


def rover():
    model = ET.parse(PLUGIN / "worlds/rover.sdf").find("model")
    for name, sign in (("left", 1), ("right", -1)):
        model.append(ET.fromstring(f"""
        <link name="{name}_tyre">
          <pose>0 {sign * 0.21} 0 0 0 0</pose>
          <inertial><mass>1</mass>
            <inertia><ixx>0.004</ixx><iyy>0.0072</iyy><izz>0.004</izz></inertia>
          </inertial>
          <collision name="tyre"><pose>0 0 0 1.57079633 0 0</pose>
            <geometry><cylinder><radius>0.12</radius><length>0.065</length></cylinder></geometry>
            <surface><friction><ode><mu>1.1</mu><mu2>1.1</mu2></ode></friction></surface>
          </collision>
          <visual name="tyre"><pose>0 0 0 1.57079633 0 0</pose>
            <geometry><cylinder><radius>0.12</radius><length>0.065</length></cylinder></geometry>
            <material><ambient>0.08 0.08 0.08 1</ambient><diffuse>0.08 0.08 0.08 1</diffuse></material>
          </visual>
        </link>"""))
        model.append(ET.fromstring(f"""
        <joint name="{name}_axle" type="revolute">
          <parent>chassis</parent><child>{name}_tyre</child>
          <axis><xyz>0 1 0</xyz><limit><effort>4</effort><velocity>8</velocity></limit></axis>
        </joint>"""))
        # A single trailing caster keeps drive-wheel traction at a concave slope break.
        if sign > 0:
            continue
        model.find("link").append(ET.fromstring(f"""
        <collision name="caster_rear"><pose>-0.18 0 -0.075 0 0 0</pose>
          <geometry><sphere><radius>0.045</radius></sphere></geometry>
          <surface><friction><ode><mu>0.01</mu><mu2>0.01</mu2></ode></friction></surface>
        </collision>"""))
    return model


def generate(output, *, mirror=False, gap=False):
    sign = -1 if mirror else 1
    root = ET.fromstring("""
    <sdf version="1.6"><world name="training_bay">
      <include><uri>model://sun</uri></include>
      <physics name="ode" type="ode">
        <max_step_size>0.002</max_step_size><real_time_update_rate>500</real_time_update_rate>
        <ode><solver><iters>55</iters></solver></ode>
      </physics>
      <model name="training_floor"><static>true</static><link name="bay"/></model>
    </world></sdf>""")
    world = root.find("world")
    bay = world.find("model/link")
    # No infinite ground plane. The four deck sections leave a genuine 0.7 m drop.
    if gap:
        box(bay, "start", pose(0, 0, -0.1), (1, 1, 0.2))
    else:
        box(bay, "start", pose(0.3, 0, -0.1), (3, 4.6, 0.2))
    pitch = -math.atan(0.1)
    box(bay, "ramp", pose(2.8 - 0.05 * math.sin(pitch), -0.57 * sign,
                          0.1 - 0.05 * math.cos(pitch), pitch),
        (math.hypot(2, 0.2), 3.46, 0.1), "0.56 0.54 0.43")
    for i in range(4):
        height = (i + 1) * 0.18
        box(bay, f"step_{i}", pose(2.05 + i * 0.5, sign * 1.73, height / 2),
            (0.5, 1.14, height), "0.43 0.42 0.40")
    box(bay, "deck_entry", pose(4.075, 0, 0.1), (0.55, 4.6, 0.2))
    box(bay, "deck_bridge", pose(4.95, sign * 0.80, 0.1), (1.2, 3.0, 0.2))
    box(bay, "deck_exit", pose(7.075, 0, 0.1), (3.05, 4.6, 0.2))
    box(bay, "pit_floor", pose(4.95, -1.5 * sign, -0.55), (1.2, 1.6, 0.1), "0.18 0.18 0.18")
    for i, (x, y, dx, dy) in enumerate([
        (-1.25, 0, 0.1, 4.8), (8.65, 0, 0.1, 4.8), (3.7, -2.35, 9.8, 0.1), (3.7, 2.35, 9.8, 0.1),
    ]):
        box(bay, f"wall_{i}", pose(x, y, 0.75), (dx, dy, 2.6), "0.69 0.70 0.68")
    for i, x in enumerate((0.4, 1.9, 3.15, 4.05, 5.8, 7.3, 8.2)):
        box(bay, f"pilaster_{i}", pose(x, (-1)**i * sign * 2.15, 1.0), (0.25, 0.30, 2), "0.33 0.34 0.33")
    for i, (x, y, z, a) in enumerate(((6.1, 0.75, 0.38, 0.32), (6.4, 1.35, 0.49, -0.2),
                                      (6.6, 0.86, 0.25, 0.9), (5.9, 1.62, 0.36, 0.6),
                                      (6.74, 1.6, 0.42, 0.77))):
        box(bay, f"debris_{i}", pose(x, y * sign, 0.2 + z / 2, 0.13, a * sign),
            (0.45, 0.44, z), "0.39 0.36 0.32")
    targets = {"simulated_fire_source": (1.55, -0.92, 0),
               "simulated_casualty": (4.54, 1.02, 0.20),
               "simulated_indoor_hydrant": (7.85, -0.93, 0.20)}
    for obj in ET.parse(PROPS).findall("world/model"):
        if obj.get("name") in targets:
            x, y, z = targets[obj.get("name")]
            obj.find("pose").text = pose(x, sign * y, z)
            world.append(obj)
    world.append(rover())
    ET.indent(root)
    ET.ElementTree(root).write(output, encoding="utf-8", xml_declaration=True)
    return {name.replace("_", " "): [x, sign * y] for name, (x, y, _) in targets.items()}
