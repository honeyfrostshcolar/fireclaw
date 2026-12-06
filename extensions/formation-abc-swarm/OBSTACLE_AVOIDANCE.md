# 编队局部避障

两车分别使用本机 `LaserScan`，在独立 ROS 编队运行时内执行人工势场避障。四个 FireClaw Tool 的调用参数保持一致，Agent 仍只选择共同目标和成员，底层连续控制不依赖 LLM。

## 控制方法

- 无近障时保留原 `point_velocity` / `tracking_velocity` 输出，上游 vendor 源码未改。
- 领航以共同目标方向产生有界吸引速度；跟随以原前置点跟随控制产生吸引速度。附近激光命中点产生有限作用范围的倒距离斥力，再将合成方向转成差速底盘的线速度、角速度。
- 斥力方向远离障碍。单个命中点的权重为 `beam_angle / 0.4`，强度为 `min(0.4, eta * (1/r - 1/R) / r²)`，`r < R` 才起作用，避免改变激光分辨率就改变控制增益。这里是速度场参数，并非牛顿单位的物理力。
- 为减轻正面障碍的对称卡死，选定一个绕行侧并叠加简单切向速度，障碍不再挡在目标方向时解除。它不是全局搜索，也不保证逃出所有局部极小。
- 输出后检查圆形包络沿短期差速轨迹的净距，必要时降低平移速度，近到当前安全包络内则停止。该检查假定静态障碍与配置的制动能力，不能解释为动态环境的可证明安全保证。

势场原理参考 [Khatib 1986 原论文](https://khatib.stanford.edu/publications/pdfs/Khatib_1986_IJRR.pdf)。局部极小是已知限制，可参见 [Kim 等人的原论文](https://arxiv.org/abs/2409.10332)。本实现只增加简单切向项，没有实现该论文的墙跟随方法，也不声称算法创新。

## 固定部署参数

参数位于 `ros_ws/src/abc_formation_runtime/src/abc_formation_runtime/obstacle_avoidance.py`，由可信部署维护，不交给 Agent 调整。

| 参数 | 值 |
| --- | --- |
| 斥力影响距离 R（本机中心到命中点） | 0.50 m |
| 机器人圆形包络半径 | 0.16 m |
| 额外间隙 | 0.04 m |
| 斥力增益 eta / 切向增益 | 0.006 / 0.12 |
| 领航 / 跟随线速上限 | 0.08 / 0.15 m/s |
| 避障角速上限 | 0.60 rad/s |
| 轨迹检查反应时间 / 假定制动减速度 | 0.30 s / 0.30 m/s² |
| 激光采样与接收最长年龄 | 0.50 s |
| 近障时无 0.05 m 实际位移的超时 | 20 s |
| 初始成形误差无改善的超时 | 20 s |

原领航自由行进角速上限仍为 0.12 rad/s；近障避让允许在上述 0.60 rad/s 内转向。跟随允许倒车，因此要求完整 360° 激光覆盖。

## 队形与停车

避障优先于队形精度。v0.4.0 领航等待采用相对队形判据：跟随不在后方、间距误差超过 0.15 m 或侧向误差超过 0.20 m 时暂停；恢复终点队形容差后继续。前置点误差和跟随朝向保留作诊断，不再充当完成门槛。两侧最后仍需抵达、恢复队形并实测停稳才确认整个物理任务成功。遇到目标/队形槽位被占、非凸包围或空间不足，可以停止失败，不能宣称一定找到路。

原前置点控制器在领航静止时不能唯一确定跟随车轴位置/朝向。控制阶段仍可使用上游 `point_velocity` 捕获槽位，评价已放宽为间距 0.6±0.1 m、侧向≤0.15 m、跟随在后方并保持1秒，不要求跟随朝向或先静止。初始成形的进展使用间距/侧向和前后位置误差，保留20秒无改善请求停车的机制。移动过程另用时间加权误差、达标比例及连续超限时长评价；具体阈值和分项结果见 [使用说明](USAGE.md#完成取消和失联)。

激光丢失、无效、过期或当前距离小于等于 0.20 m 时，进入既有的双方停止屏障。原地打转/静止超过近障无进展超时也停止。没有停车证据仍返回 `lost` 并保留运动资源；不得通过放宽 peer/client lease 或停止证据门槛来让避障验收通过。

Action feedback 增加 `obstacle_avoidance_active`、`obstacle_distance_m` 和 `formation_hold`。终态结果增加 `avoidance_active_ticks` 与 `min_obstacle_distance_m`；后者是命中点到机器人中心的距离，包含另一台机器人，**不是**圆柱到机器人外轮廓的净距。验收净距另从 Gazebo 真值计算。

## 激光与坐标系

可信 binding 增加 `scan_topic`、`scan_frame`：领航 `/scan` / `base_scan`，跟随 `/robot2/scan` / `robot2/base_scan`。消息来源帧必须匹配，并有采样时刻到共享 map 的有效平面 TF。

扫描点先按采样时刻转入 map，再按当前实测位姿转入本机坐标，补偿自运动；不把激光坐标直接当成底盘坐标。时间戳倒退或重复不会刷新有效期。正无穷表示有效量程内无命中；NaN、负无穷、异常量程与缺失扇区都不算空地。TF 暂时晚于激光到达时可在原有效期内重试，不刷新接收时间。

v0.2 的场景标识为 `formation_apf_arena_v2`，当时 Action 消息和 binding 更新需要重新构建。当前 v0.3.2 场景为 `formation_apf_arena_v3`，通过插件自有模型覆盖修正轮胎摩擦方向；本次不改消息或运行时源码，无需重编译，但必须重启 Gazebo 与 Gateway。旧场景/配置不会被默认为健康兼容。

算法比较和消融必须统一使用同一版实体模型和接触参数。v0.3.2 的零速稳定性
改善属于仿真建模修正，不作为编队控制器或 APF 的新方法贡献。

## 运行与复现

沿 [USAGE](USAGE.md) 构建并加载 ROS overlay，启动带圆柱的场地：

```bash
env PATH="/usr/bin:/bin:$PATH" roslaunch "$PWD/extensions/formation-abc-swarm/launch/formation_simulation.launch" gui:=true obstacles:=true
```

示例共同参考目标为 map `(0.2, -0.5, 0.0)`。圆柱位于 `(-1.2, -0.5)`、半径 0.15 m，跟随最终槽位为 `(-0.4, -0.5)`；不要把最终槽位选到圆柱上。

```bash
python -m pytest -q extensions/formation-abc-swarm/tests
env PATH="/usr/bin:/bin:$PATH" "$CONDA_PREFIX/bin/python" \
  extensions/formation-abc-swarm/validation/verify_fireclaw.py \
  --output-dir results/formation-abc-swarm/new-apf-run --run-motion --obstacles \
  --cases obstacle_success scan_loss scan_invalid cancel runtime_crash
```

验证脚本使用独立本地 ROS/Gazebo master、正常双机确认和实际 Gateway。传感器故障注入仅影响本次可信测试 binding 的激光中继；底层原始传感器与 Gateway 发现仍正常运行，借此验证运行时本身能检测失效。`samples.jsonl` 记录真值轨迹和速度，检查两车都绕行、最终队形恢复、保守圆形轮廓净距、停车延迟和运动锁。

## 2026-11-03 验证结果

最终带障碍证据：`results/formation-abc-swarm/apf-20261103-7/summary.json`。两台实际 Gateway、两个独立参与节点、双机逐次确认，五个场景全部通过；同一对节点经历激光故障、传感器恢复后，可接受新的已授权操作。没有模型调用或真实硬件。

| 场景/测量 | 结果 |
| --- | --- |
| 双车绕柱并恢复队形 | Mission 与两侧 Task 均 completed，实测停稳且释放资源 |
| 领航目标位置误差 | 0.03552 m |
| 随领航航向旋转的最终跟随槽位误差 | 0.00946 m |
| 最终相对航向误差 | 0.04631 rad |
| 绕柱最小障碍净距（半径 0.16 m 圆形底盘包络） | 0.15090 m |
| 绕柱最小车中心距离 | 0.52029 m |
| 领航/跟随最大侧向偏移 | 0.52306 / 0.63035 m |
| 激光断流注入到双车实际停稳 | 0.618 s；两侧 laser_scan_stale，Mission failed，资源释放 |
| 无效回波注入到双车实际停稳 | 0.370 s；两侧 laser_scan_invalid，Mission failed，资源释放 |
| 单方取消 | Mission 与两侧 Task 均 cancelled，双车停稳，资源释放 |
| 一个参与节点被强制杀死 | Mission 与两侧 Task 均 lost，双车停稳，准入关闭且保留资源锁 |

另一个无障碍场景 `apf-20261103-clear/summary.json` 通过，目标误差 0.02069 m。运行时构建、安装、系统 Python3.8 安装空间导入及上游三份 vendor 源码摘要核验通过；插件、SDK、调度、规划、完成合同和 Gateway 相关回归 **428 passed**。汇总在 `results/formation-abc-swarm/apf-build/checks.json`，回归日志和 JUnit 文件位于同目录。验证同时修复了运行中非计划失效事件被提前汇总成 Mission 成功的通用调度问题。

从最终真实测量生成轨迹与净距曲线：

```bash
/usr/bin/python3 extensions/formation-abc-swarm/validation/plot_apf_results.py \
  results/formation-abc-swarm/apf-20261103-7/obstacle_success
```

输出为该目录下的 `apf_trajectory.png` 和 `apf_trajectory.svg`。以上是单个静态障碍布局的工程验收与故障注入结果，不是统计成功率或复杂环境安全保证。

本版本面向低速、二维静态障碍仿真，只处理激光平面内可观测到的障碍；没有回波的低矮、悬空或透明障碍不能由此保证发现。动态人群、复杂狭窄通道、实机、定位漂移及与 `move_base` 的完整地图联合运行仍需独立验证。它是工程基线；研究评价还需增加重复种子、噪声、障碍布局、成功率/最小净距/队形误差对照及消融。

## 2026-11-04 偏位初始化回归

v0.2.5 使用操作员失败任务记录中的偏位/偏航初始姿态，在独立 ROS/Gazebo
master 中完成绕障、激光断流、无效激光、取消和参与节点崩溃五场景。
证据为 `results/formation-abc-swarm/tf-precision-20261104/isolated-displaced/summary.json`，
相关回归 836 项通过。目标位置误差 0.01798 m、最小障碍净距 0.15472 m；激光
断流和无效激光分别在约 0.506 / 0.193 秒内双车实测停稳。无模型调用或实机。

本次独立真值终态的槽位误差为 0.04237 m、领航绝对朝向为 0.12307 rad，
与运行时终态 TF 反馈值不同；运行时报告时的领航朝向为 0.07491 rad。
这组回归验证初始化、运动和停车链路，不作为严格终态姿态精度或任意初始位姿
收敛保证。真值样本、运行时反馈和任务终态分别保留，后续精度评测应单独分析
定位/TF 时序和资源释放后的仿真漂移。
