// Simulation-only differential drive, with independent wall and simulation timeouts.
#include <gazebo/common/Plugin.hh>
#include <gazebo/physics/Model.hh>
#include <gazebo/physics/Joint.hh>
#include <gazebo/physics/World.hh>
#include <geometry_msgs/TwistStamped.h>
#include <ros/ros.h>
#include <algorithm>
#include <mutex>

namespace gazebo {
class TrainingWheels : public ModelPlugin {
 public:
  void Load(physics::ModelPtr model, sdf::ElementPtr) override {
    const char* id = std::getenv("FIRECLAW_TERRAIN_RUN");
    if (!id || std::string(id).size() != 32 || !ros::isInitialized() ||
        model->GetName() != "rescue_rover" || !ros::Time::isSimTime()) return;
    left_ = model->GetJoint("left_axle");
    right_ = model->GetJoint("right_axle");
    if (!left_ || !right_) return;
    run_id_ = id;
    node_.reset(new ros::NodeHandle);
    sub_ = node_->subscribe("/terrain_sim/run_" + run_id_ + "/wheels", 1,
                           &TrainingWheels::receive, this);
    loop_ = event::Events::ConnectWorldUpdateBegin(
        std::bind(&TrainingWheels::update, this, std::placeholders::_1));
  }

 private:
  void receive(const geometry_msgs::TwistStampedConstPtr& msg) {
    std::lock_guard<std::mutex> guard(lock_);
    const double v = msg->twist.linear.x, w = msg->twist.angular.z;
    if (msg->header.frame_id != run_id_ || !std::isfinite(v) || !std::isfinite(w) ||
        v < 0 || v > 0.32 || std::abs(w) > 0.8) {
      linear_ = yaw_ = 0;
      return;
    }
    linear_ = v;
    yaw_ = w;
    stamp_ = msg->header.stamp.toSec();
    wall_ = ros::WallTime::now();
  }

  void update(const common::UpdateInfo& info) {
    std::lock_guard<std::mutex> guard(lock_);
    const double age = info.simTime.Double() - stamp_;
    if (age < -0.01 || age > 0.32 || (ros::WallTime::now() - wall_).toSec() > 0.45)
      linear_ = yaw_ = 0;
    for (int sign : {-1, 1}) {
      auto joint = sign < 0 ? left_ : right_;
      joint->SetParam("fmax", 0, 3.0);
      joint->SetParam("vel", 0, (linear_ + sign * 0.21 * yaw_) / 0.12);
    }
  }

  physics::JointPtr left_, right_;
  std::unique_ptr<ros::NodeHandle> node_;
  std::string run_id_;
  double linear_ = 0, yaw_ = 0, stamp_ = 0;
  ros::WallTime wall_;
  std::mutex lock_;
  ros::Subscriber sub_;
  event::ConnectionPtr loop_;
};
GZ_REGISTER_MODEL_PLUGIN(TrainingWheels)
}  // namespace gazebo
