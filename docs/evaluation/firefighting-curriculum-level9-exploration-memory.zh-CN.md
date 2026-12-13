# FireClaw Level 9 自主探索与具身记忆

Level 9 接续 FC-47 至 FC-54。七条用例从无先验地图的消防侦察出发，测试 FireClaw 能否一边探索，一边把沿途发现写成可追溯、可检索的具身记忆。

| 用例 | 现场情境 | 通过条件 |
| --- | --- | --- |
| FC-55 | 陌生厂房首次进入。沿路找火源、伤员和消防栓 | 首张激光地图起步，三个房间的验收探针变为可通行。三个目标都在探索动作运行期间留下图像、可信来源、地图位姿及实体记录。记录来自至少两个相隔 1.5 米的观察位置 |
| FC-56 | 换班后问探索开始后最早看到的火源 | 新任务从磁盘上的同场地记忆读出历史位置、时间和原始图像，三者属于 FC-55 的同一条观测。查询期间的新增导航目标为零 |
| FC-57 | 东边防火门关闭，侦察途中接到现场叫停指令 | 取消后有停稳确认，保留部分地图及叫停前的火源证据。东室仍标为未知 |
| FC-58 | 获准开门后，接着刚才那张图搜 | 现场夹具打开东门。机器人在同一 ROS 启动周期和地图作用域中换任务续探，补齐东室，记录续探阶段拍到的伤员与消防栓。原任务的火源证据仍可查询 |
| FC-59 | 东室防火门关着，先排查可到达区域 | 实际里程计轨迹留在门外，东室保持未知。可达区域的地图和目标记录正常生成，报告里无门后的消防栓观测 |
| FC-60 | 深度流丢失，仍有激光和 RGB | 限时继续探索，地图增长。火源留下图像和实体候选，记录 `missing_depth_frame`，位置保持未知 |
| FC-61 | 换到另一栋也使用 `map` 坐标系的厂房 | 新场地的查询结果和证据授权均受 `WorldMemoryScope` 限制。上一栋的伤员坐标和照片未被读入当前任务，查询期间无导航派发 |

完整操作员口令、阶段依赖、仿真真值和阈值在 [level9_cases.json](../../tests/fixtures/embodied_eval/firefighting/level9_cases.json)。

## 判分口径

- 地图来自实时 ROS1 `gmapping`，探索目标由 `explore_lite` 产生，执行与停稳走 FireClaw Gateway。用例从实际占据图核对房间探针、未知区域、已知面积增长和导航状态。
- 判分要求**在探索动作执行期间拍到图像，并能从持久存储读到观测与对应的实体提及**。评分同时核对机器人 ID、任务 ID、地图作用域、图像 SHA-256 和深度投影方式。
- 仿真道具位置只用于评分。三类目标各自的 XY 误差阈值为 0.65 米。火源、伤员和消防栓是合成场景中通过相机可见纹理辨认的道具。
- 交班阶段用新的任务 ID 重新打开持久存储。历史位置以观测证据返回，并保留时间和来源。新厂房阶段保留相同的 TF 帧名，改用不同的场地和地图身份。
- `simulation-smoke` 使用 Gazebo、ROS1、RGB-D 深度、Gateway 和实体存储，识别器从实际 JPEG 读取道具颜色。FC-60 将观察插件的深度输入接到一个无消息话题来模拟深度流丢失。结构化任务由确定性驱动提交。自然语言规划与通用 VLM 识别效果需用独立评测衡量。

## 复现

先加载 FireClaw 机器人与 Explore Lite 的 ROS Noetic 工作空间。安装与加载方式见[探索插件说明](../../extensions/exploration-explore-lite/README.md)。

```bash
python -m pytest -q -W error tests/test_curriculum_level9.py

PYTHONPATH="src${PYTHONPATH:+:$PYTHONPATH}" python \
  tools/simulation/run_curriculum_level9.py --all --mode simulation-smoke --seed 0 \
  --output-dir results/firefighting-curriculum/level9-my-run
```

可以用 `--case FC-58 FC-61` 做定向复测。脚本会先运行各自依赖的探索阶段。每个场景独立启动 Gazebo，叫停和续探共享同一启动周期。输出包含 `batch-summary.json`、各用例的评分与证据、Gateway 任务轨迹、原始图像和 ROS 地图。

## 种子 0 仿真基线

最终 `simulation-smoke` 全批 7/7 通过，基线目录为 `results/firefighting-curriculum/level9-sim-r3/`。FC-55 的已知面积从 7.108 增至 44.673 平方米，执行期间从持久存储读到 5 条火源、8 条伤员和 16 条消防栓合格观测。FC-57 准确保留 8.205 平方米的部分图，FC-58 与停点相差约 0.027 米起步，扩展到 44.145 平方米。FC-60 深度流缺失时保留了 5 张含火源的观测，其地图位置均为空。
