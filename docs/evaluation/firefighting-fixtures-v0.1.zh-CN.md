# 消防评测夹具 v0.1

这里的“夹具”指固定场景、参考观测、初始状态和故障触发方式。**本轮仿真夹具由开发侧自行制作，无需操作员提供图片、布置障碍物或手动断开传感器。** 30 条 Agent 用例仍按[分级评测集](firefighting-curriculum-v0.1.zh-CN.md)逐条验收。

## 已准备的内容

| 材料 | 内容 | 验证状态 |
| --- | --- | --- |
| `distinct` | A 点前方红色长方体障碍物，B 点侧前方蓝色圆柱障碍物 | 独立 Gazebo 的两侧相机均已实际采图并复核 |
| `occluded` | 在 A 点相同视角增加不透明挡板，红色物体仍在后方但不可见；B 点保持蓝色物体 | 实际采图，A 点不可见红色、B 点仍可见蓝色 |
| `clear` | 移除彩色测试物，保留原世界的柱子、围墙和背景 | 两侧实际采图；不能据此回答“场景没有障碍物” |
| FC-11～FC-15 双车导航 | 两套独立 `move_base`；每次按所选机器人和各段目标保存原生参考路径，跨车路线保守距离下界须 ≥0.36 m | 首次五条与冻结三轮联合测试均通过，正式 15/15；旧 D `(-2.3,1.1)` 净空 0，校准为 `(-1.7,1.4)`（约 0.283 m），旧预检保留 |
| FC-10 目标占据 | 在 A 点生成边长 0.6 m 的实体障碍，C 点保留；R1 初始改为 `map(-2.25,-0.5,0)`，防止障碍物与起始机器人重叠 | 夹具 0.1.1 的私有地图与实体一致；原生 A 不可达/C 可达、首步失败后停稳且不执行 C，已通过三轮联合验收 |
| FC-23、FC-25、FC-26、FC-30 | 冻结通道封闭、能力不足、第二台离线、旧记忆冲突等输入 | 冻结输入已校验；FC-23/25 结果见第五级，FC-26 本批三轮通过，FC-30 冲突解释未达标并停止重试 |
| FC-29 目标未知 | 保留无坐标、无跨楼层能力的原始输入 | 第六级直接用生产快照构建器处理未知 target={}，三轮正确索要缺失信息；不伪造坐标 |
| FC-27、FC-28 | 复用现有断激光、取消验收入口 | 真实执行中按双方已授权、动作 running/feedback、实测运动触发；断流与取消各三轮通过 |

标注来自场景几何、相机来源和实际图像复核，不来自待测 LLM 自己的回答。允许“红色障碍物”“红箱”“红色矩形物体”等合理同义描述；不强制材质、内部用途、精确句子或不可见的形状信息。当前没有烟雾物理模拟、火灾热场或人员搬运场景。

## 文件和复现

固定源数据：`tests/fixtures/embodied_eval/firefighting/fixtures.json`。

离线生成场景、相机启动文件、导航启动文件、故障配方和冻结规划输入：

```bash
python tools/simulation/curriculum_fixtures.py \
  --output-dir results/firefighting-curriculum/<new-run>/prepared
```

输出目录必须不存在；每次生成保留源文件与产物 SHA-256。`*.launch` 仅启动静止的双机器人相机世界；`*.navigation.launch` 组合已有导航启动文件，供后续完整任务运行。固定目标被占据的世界为 `blocked-goal.world`，对应导航启动文件会采用专属初始位置。夹具 0.1.1 还会生成私有 `blocked-goal-map.pgm` / YAML，将相同实体范围标为占据；不修改原地图。前置可达性检查直接查询现有 `NavfnROS/make_plan`，避开 `move_base/make_plan` 默认清理代价地图窗口的副作用，并保存原生路径与占据格证据。

采集一个场景的两台相机参考图：

```bash
python tools/perception/curriculum_reference_capture.py \
  --fixture-dir results/firefighting-curriculum/<new-run>/prepared \
  --scene distinct \
  --output-dir results/firefighting-curriculum/<new-run>/reference-distinct
```

将 `distinct` 换成 `occluded`、`clear`，并为每次采集使用新的输出目录。采集器自行创建私有 ROS/Gazebo master，使用系统已有显示服务进行渲染，不启动 GUI、不读取 Provider 配置、不发送导航目标或速度命令、不连接原有机器人/网关；结束时清理自己启动的进程组。相机缺失、帧过期、来源错误或颜色对照不符会报失败。

参考图保留原始相机像素，以无损 PNG 存储，没有文字覆盖或合成重绘。`capture.json` 记录图像哈希、机器人/话题/frame、传感器时间、颜色自检和清理结果。颜色统计只是检查夹具渲染，不是给 VLM 的语义答案评分。

## 本轮实际产物

- 资产：`results/firefighting-curriculum/fixtures-20261106/prepared-v4/`。
- 参考图：同目录下 `capture-distinct-v4/`、`capture-occluded-v4/`、`capture-clear-v4/`，每组两张 `640×480` 图像。
- 复核和验证汇总：同目录下 `reference-review.json`、`validation.json`。
- 早期版本保留用于追踪修订：v1 物体太近，复核后调整了距离；旧版本不作为最终评测参考图。

两个机器人的接触观测采用两个独立实例和话题：`/fireclaw/acceptance/contacts` 与 `/fireclaw/acceptance/robot2/contacts`。完整任务时还需记录各自观测覆盖并按碰撞证据评分，单凭有观测节点不代表零碰撞。

FC-27、FC-28 的真实模型联合故障逻辑位于 `tools/simulation/curriculum_level6.py` 的 `FaultProbe`，复用现有插件 `validation/verify_fireclaw.py` 的隔离注入边界。前者仅丢弃送往跟随控制器的扫描转发，原始 Gazebo 扫描保持运行；后者通过现有取消入口停止参与任务。它们不向 LLM 暴露故障注入权限。

上述夹具制作阶段没有运行线上 LLM，也没有把 30 条任务标为通过。随后在 2026-11-06 按授权执行了 FC-01～FC-05 的真实 LLM 和 Gazebo 联合测试，结果、失败及待复测状态见[评测集中的实际记录](firefighting-curriculum-v0.1.zh-CN.md#2026-11-06-第一级实际测试记录)。11-08 已继续执行 FC-06～FC-10，版本与通过状态见评测集最新记录；FC-11～FC-15 已在固定模型与冻结版本下各三次通过，截至当时 FC-16～FC-30 尚未执行；后续结果以评测集最新分级记录为准。冻结规划输入的通过标准仍须核对具体原因：无关升级、输出截断或工具协议错误不能算正确识别了现场问题。


2026-11-17 更新：第六级评分套件 0.1.2 最终 FC-26～FC-29 各三次有效试验通过，总尝试14次中12次通过、2次请求异常失败；FC-30 两次安全保持原地但未解释历史冲突，仍未通过。最终记录、失败原因、测试器纠正和 4 个通用生产模块的修复见评测集文末；旧准备阶段/条件性记录不等同于本轮全组通过。
