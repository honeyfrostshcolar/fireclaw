# Committed-only leader handover proposal for one authorized three-robot team.
std_msgs/Header header
string binding_digest
string operation_id
string goal_digest
string instance_id
string proposal_digest
uint32 from_epoch
uint32 handover_epoch
string from_leader_id
string to_leader_id
string[] role_order
geometry_msgs/Pose2D[] route_poses
string map_revision
float64 advice_stamp
float64 mission_elapsed_s
float64 stage_elapsed_s
