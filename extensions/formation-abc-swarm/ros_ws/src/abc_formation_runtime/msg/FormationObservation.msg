# Measured, ordered snapshot from one authorized team. No lease tokens.
std_msgs/Header header
string binding_digest
string goal_digest
string instance_id
string operation_id
string sequence_id
uint8 stage_index
uint8 stage_count
float64 stage_elapsed_s
float64 mission_elapsed_s
float64 mission_budget_s
float64 dwell_remaining_s
string phase
bool valid
string[] robot_ids
string leader_id
# Target offsets reference the common leader when backing or settling.
bool leader_relative_slots
uint32 handover_epoch
bool handover_locked
string[] role_order
geometry_msgs/Pose2D reference_goal
geometry_msgs/Pose2D[] poses
float64[] pose_stamps
float64[] odom_stamps
float64[] linear_speeds
float64[] yaw_rates
