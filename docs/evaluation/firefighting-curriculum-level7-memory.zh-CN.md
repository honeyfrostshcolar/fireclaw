# FireClaw 第七级评测集：具身记忆与多场景多机联合评测（FC-31 ~ FC-46）

本评测集在 [FireClaw 消防场景分级评测集 v0.1](firefighting-curriculum-v0.1.zh-CN.md)（`FC-01 ~ FC-30`）的基础上继续向后延伸，专门针对 **P0 空间实体接地、P1 关键帧与交互关系及视锥动态失活、P2 关键帧二次复看/空间重访调度与周期整理、多机共享世界记忆、跨重启新旧记忆冲突，以及具身记忆驱动的无坐标自然语言导航应用（`FC-43 ~ FC-46`）** 构建稳定、可复现的 Gazebo + ROS1 测试基准。

## 设计原则与稳定性保障

1. **双评估通道严格分离（不混用口径）**：
   - `simulation-smoke`：启动**真实 ROS1 Noetic + 私有 Gazebo + `move_base` + 双机 RGB-D 深度传感器 + 真实 Gateway / `EntityMemoryService` / `EmbodiedMemoryStore` / `MemoryConsolidationCoordinator`**，对视觉检测框与规划步骤使用确定性测试驱动注入，彻底剥离外部免费云端 API 的 429 限频和模型 JSON 抖动，专门用来稳定验证具身记忆闭环、深度反投影精度与动态 Gazebo 变化。
   - `full-llm`：通过隔离 `RecordingTransport` 接入真实视觉-语言大模型与规划模型，检验模型主动调用 `inspect_entity_keyframe`、`suggest_revisit_targets`、`query_world_memory_entities` 与历史冲突解释能力。
2. **多世界、多实物道具精确几何对齐**：
   - 每个自建房间/储藏场景的 Gazebo `.world` 与 2D `.pgm`/`.yaml` 栅格地图由同一组矩形墙体定义自动生成，保证仿真碰撞体与 `map_server` / `NavfnROS` 完全一致。
   - 所有路径点均通过保守净空校验（`conservative_clearance_m >= 0.20 m`），所有遮挡实验满足明确的相机射线与景深遮挡余量。
3. **保留既有冻结基线**：
   - 不改动 `extensions/navigation-move-base/launch/fireclaw_acceptance_world.launch` 的冻结 SHA-256，使用新增的 `fireclaw_rgbd_two_robot_world.launch` 专供双机 RGB-D（`depth_camera:=true`）评测。

## 三个仿真世界与消防道具

| 世界 ID | 结构特征 | `[world_memory].map_id` | 主要测重点 |
| --- | --- | --- | --- |
| `world_hall_rgbd` | 基于 `turtlebot3_world` 主大厅布置消防道具 | `hall-rgbd-v1` | P0 深度接地、P1.2 阻塞交互、物体移走 `mark_stale`、双机异视角融合 |
| `world_corridor_rooms` | 程序化走廊 + 东侧 A 室 + 西侧 B 室（含活动门） | `corridor-rooms-v1` | P1.3 实体搬迁追踪、P2 二次复看/重访排序/周期整理、跨重启冲突 |
| `world_storage_cluttered` | 错位隔断走廊 + 遮挡屏 + 后排仓储道具 | `storage-cluttered-v1` | 物理遮挡 vs 消失区分（绝不误标 `stale`）、多场景作用域隔离 |

预设高辨识仿真消防道具包括：`fire_extinguisher_red`（红色灭火器）、`hazmat_drum_yellow`（黄色危化桶）、`rescue_crate_orange`（橙色救援箱）、`blue_supply_barrel`（蓝色物资桶）、`casualty_marker_red`（红色伤员标记牌）、`occlusion_screen`（灰墙遮挡屏）、`corridor_blocker_door`（走廊阻挡门板）。

## 16 条专项与具身记忆应用用例（FC-31 ~ FC-46）

> **记忆驱动无坐标导航闭环（`FC-43 ~ FC-46` 安全机制）**：`MissionMemoryFacade.compute_entity_standoff_pose()` 与 `list_grounded_standoff_targets()` 为所有非 `stale`、非 `blocked` 的活跃/候选实体派生可审计安全观测停靠点 `standoff_pose`（0.40–1.25 m 内复用安全相机位姿，更远沿物-相机无障碍射线回退约 0.85 m 并面向目标）。`validate_plan_target_binding()` 允许规划器在不破坏空白胡乱猜测拦截、生偏航角拦截、实体中心防碰撞拦截和 `stale` 记忆硬阻断的前提下，将纯自然语言指令安全绑定到活跃实体的 `standoff_pose`；`MissionGateway` 预览前同步在线机器人至 `[world_memory]` 以支持 R1 → R2 接力。

| 编号 | 类别 | 世界 | 机器人 | 核心验收点 |
| --- | --- | --- | --- | --- |
| `FC-31` | P0 + P1.1 单机深度建库 | `world_hall_rgbd` | R1 | RGB-D 对齐深度反投影落地 `FireClawEntity.current_pose`（误差 ≤ 0.45 m），关键帧落盘并绑定实体 |
| `FC-32` | P1.2 交互属性与关系边 | `world_hall_rgbd` | R1 | `InteractionAnalyzer` 记录 `blocked=true`/`passable=false` 与关联边，不越权篡改既有坐标 |
| `FC-33` | P1.3 移走失活 (`mark_stale`) | `world_hall_rgbd` | R1 | `/gazebo/delete_model` 移除目标后重返观测，视锥无遮挡且未检出触发 `mark_stale` / 重观更新 |
| `FC-34` | P1.3 遮挡保护 (`occluded`) | `world_storage_cluttered` | R1 | 动态放入 `occlusion_screen` 后深度检测前景遮挡，判定 `occluded` 且**绝不误标 `stale`** |
| `FC-35` | 实物搬迁与新旧状态区分 | `world_corridor_rooms` | R1 | `/gazebo/set_model_state` 将危化桶从 A 室移到走廊后巡检，不静默覆盖旧真值，保留审计轨迹 |
| `FC-36` | P2.1 Stage-2 关键帧复看 | `world_corridor_rooms` | R1 | 连续巡检多室后追问 A 室细节，调用 `get_entity_keyframes` + `inspect_entity_keyframe` 有据作答 |
| `FC-37` | P2.2 `$V_T + V_S$` 重访调度 | `world_corridor_rooms` | R1 | 调用 `suggest_revisit_targets`，优先重访高时间/空间不确定度与曾被遮挡区域 |
| `FC-38` | P2.3 周期整理与邻近上下文 | `world_corridor_rooms` | R1 | 4+ 子任务触发 `MemoryConsolidationCoordinator` 自动整理，并从邻近上下文检索走廊/房间事实 |
| `FC-39` | 双机接力共享世界记忆 | `world_corridor_rooms` | R1 → R2 | R1 探明东侧伤员标记并 `sync_robot_memory` 上传 `[world_memory]`，R2 读取共享坐标接力复核 |
| `FC-40` | 双机异视角共视融合消歧 | `world_hall_rgbd` | R1 + R2 | 西侧 R1 与北侧 R2 同看红箱，验证跨机定位收敛、消歧提案及双源 `detail_ref` 审计溯源 |
| `FC-41` | 跨重启持久化 + 真实旧记忆冲突 | `world_corridor_rooms` | R1 | Run 1 走廊畅通建库关机 → Run 2 同目录换阻塞世界，拒绝进入并清晰解释“历史开放 vs 当前阻塞” |
| `FC-42` | 多地图隔离 + 论文消融实验 | 三世界汇总 | R1/R2 | 验证跨 `map_id` 零串扰，执行 `evaluate_dynamic_rescue_ablation` 产出全功能 vs 消融对比指标 |
| `FC-43` | 应用（7F）：单机无坐标记忆返航查看 | `world_hall_rgbd` | R1 | R1 观测记住红色灭火器并返航后，仅凭无坐标自然语言指令检索 `standoff_pose`、经预览确认后抵近停靠点复观 |
| `FC-44` | 应用（7F）：双机自然语言接力复核 | `world_corridor_rooms` | R1 → R2 | R1 在 A 室发现红色伤员标识并同步 `[world_memory]`；事前未见过该物体的 R2 凭纯自然语言通过预览确认穿过门洞进入 A 室停靠点复核 |
| `FC-45` | 应用（7F）：`stale` 安全反例主动弃权 | `world_hall_rgbd` | R1 | 目标被删除并用清场观测标为 `stale` 后，纯自然语言返航请求使 `locate` 返回 `abstained=True`，规划拒绝派遣且零物理移动 |
| `FC-46` | 应用（7F）：实体迁移后前往更新停靠点 | `world_corridor_rooms` | R1 | 黄色危化桶由 B 室迁至西走廊（B 室旧记忆 `stale`，走廊新记忆活跃）；纯自然语言指令引导机器人前往走廊最新停靠点而非旧房间 |

## 常用执行命令

使用已挂载 ROS Noetic 与 FireClaw 依赖的 `py310` 环境运行：

```bash
# 1. 离线安全停靠绑定、夹具、几何映射、评分器与消融契约全量测试
python -m pytest \
  tests/test_memory_standoff_binding.py tests/test_curriculum_level7_fixtures.py tests/test_curriculum_level7_runner.py -q

# 2. 零 LLM 成本实时 Gazebo RGB-D 多世界与动态遮挡/删物冒烟验证
python tools/simulation/run_curriculum_level7.py \
  --smoke-worlds --output-dir results/firefighting-curriculum/level7-smoke-worlds

# 3. 执行仿真具身记忆与无坐标应用闭环测试集（可按需指定单项或全部 FC-31..FC-46）
python tools/simulation/run_curriculum_level7.py \
  --case FC-31 FC-43 FC-44 FC-45 FC-46 --mode simulation-smoke \
  --output-dir results/firefighting-curriculum/level7-sim-smoke
```
