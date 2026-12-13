// Scan-to-scan odometry and local occupancy mapping. Never broadcasts TF.
#include <fireclaw_lidar_terrain/MapSnapshot.h>
#include <nav_msgs/Odometry.h>
#include <octomap/OcTree.h>
#include <ros/ros.h>
#include <sensor_msgs/point_cloud2_iterator.h>
#include <small_gicp/registration/registration_helper.hpp>
#include <std_msgs/String.h>
#include <Eigen/Eigenvalues>
#include <array>
#include <cmath>
#include <cstring>
#include <sstream>

namespace {
using Cloud = sensor_msgs::PointCloud2;
using Field = sensor_msgs::PointField;
using Snapshot = fireclaw_lidar_terrain::MapSnapshot;
using Sample = std::pair<small_gicp::PointCloud::Ptr,
                         std::shared_ptr<small_gicp::KdTree<small_gicp::PointCloud>>>;
constexpr char kFrame[] = "fireclaw_lidar_origin";

bool fresh(ros::Time stamp) {
  double age = (ros::Time::now() - stamp).toSec();
  return !stamp.isZero() && age >= -0.05 && age <= 1;
}

// Drivers can pad rows or interleave intensity/ring fields. Never reinterpret
// unaligned input bytes or trust the driver to have removed invalid returns.
std::vector<Eigen::Vector3d> decode(const Cloud& cloud) {
  const uint64_t count = uint64_t(cloud.width) * cloud.height;
  if (cloud.is_bigendian || count < 100 || count > 300000 ||
      cloud.point_step < 12 || cloud.point_step > 256 ||
      uint64_t(cloud.point_step) * cloud.width > cloud.row_step ||
      uint64_t(cloud.row_step) * cloud.height != cloud.data.size()) return {};
  std::array<uint32_t, 3> offsets{};
  for (size_t axis = 0; axis < 3; ++axis) {
    int found = 0;
    for (const auto& f : cloud.fields) {
      if (f.name != std::string(1, "xyz"[axis])) continue;
      if (f.datatype != Field::FLOAT32 || f.count != 1 ||
          f.offset > cloud.point_step - 4) return {};
      offsets[axis] = f.offset;
      ++found;
    }
    if (found != 1) return {};
    for (size_t j = 0; j < axis; ++j)
      if (std::abs(int(offsets[j]) - int(offsets[axis])) < 4) return {};
  }
  std::vector<Eigen::Vector3d> points;
  points.reserve(count);
  for (size_t row = 0; row < cloud.height; ++row) {
    const auto* src = cloud.data.data() + row * cloud.row_step;
    for (size_t col = 0; col < cloud.width; ++col, src += cloud.point_step) {
      Eigen::Vector3f p;
      for (int i = 0; i < 3; ++i) std::memcpy(&p[i], src + offsets[i], 4);
      if (p.allFinite() && p.squaredNorm() >= 0.04 && p.squaredNorm() <= 400.)
        points.emplace_back(p.cast<double>());
    }
  }
  return points;
}

class Mapper {
 public:
  Mapper(ros::NodeHandle& nh, std::string frame) : frame_(std::move(frame)), map_(0.10) {
    settings_.num_threads = 1;
    settings_.max_correspondence_distance = 0.8;
    settings_.max_iterations = 40;
    odometry_ = nh.advertise<nav_msgs::Odometry>("odometry", 2);
    registered_ = nh.advertise<Cloud>("registered", 2);
    filtered_ = nh.advertise<Cloud>("filtered", 2);
    snapshots_ = nh.advertise<Snapshot>("map_snapshot", 1);
    inputs_ = nh.subscribe("input", 1, &Mapper::scan, this);
    requests_ = nh.subscribe("map_request", 1, &Mapper::request, this);
  }

 private:
  void scan(const Cloud::ConstPtr& input) {
    const auto stamp = input->header.stamp;
    if (inputs_.getNumPublishers() != 1 || input->header.frame_id != frame_ ||
        !fresh(stamp) || stamp <= pose_.header.stamp) {
      ROS_WARN_THROTTLE(2, "Rejected LiDAR frame or timestamp");
      return;
    }
    if (map_.size() > 2000000 ||
        (scans_ && (stamp - pose_.header.stamp).toSec() > 2.0)) {
      ROS_ERROR_THROTTLE(2, "Mapping suspended: size limit or tracking gap. Restart the overlay.");
      return;
    }
    auto raw = decode(*input);
    if (raw.size() < 100) return;
    auto current = small_gicp::preprocess_points(raw, 0.08, 10, 1);
    if (current.first->size() < 100) return;
    // A single plane gives insufficient constraints for six-DOF alignment.
    Eigen::Vector3d sum = Eigen::Vector3d::Zero();
    Eigen::Matrix3d product = Eigen::Matrix3d::Zero();
    for (const auto& point : current.first->points) {
      auto v = point.head<3>();
      sum += v;
      product.noalias() += v * v.transpose();
    }
    const double n = current.first->size();
    Eigen::Matrix3d covariance = product / n - (sum / n) * (sum / n).transpose();
    if (covariance.selfadjointView<Eigen::Lower>().eigenvalues().minCoeff() < 0.01) return;
    if (scans_) {
      auto result = small_gicp::align(*last_.first, *current.first, *last_.second,
                                      Eigen::Isometry3d::Identity(), settings_);
      auto& step = result.T_target_source;
      if (!result.converged || !std::isfinite(result.error) || !step.matrix().allFinite() ||
          result.num_inliers < 0.55 * n || step.translation().norm() > 0.60 ||
          Eigen::AngleAxisd(step.rotation()).angle() > 0.35) {
        ROS_WARN_THROTTLE(2, "Rejected unreliable scan alignment");
        return;
      }
      transform_ = transform_ * step;
    }
    last_ = std::move(current);
    ++scans_;
    const auto& t = transform_.translation();
    const Eigen::Quaterniond q(transform_.rotation());
    pose_.header.frame_id = kFrame;
    pose_.header.stamp = stamp;
    pose_.child_frame_id = frame_;
    auto& pose = pose_.pose.pose;
    pose.position.x = t.x(); pose.position.y = t.y(); pose.position.z = t.z();
    pose.orientation.x = q.x(); pose.orientation.y = q.y();
    pose.orientation.z = q.z(); pose.orientation.w = q.w();

    Cloud world, local;
    world.header = pose_.header;
    local.header = input->header;
    for (Cloud* out : {&world, &local}) {
      sensor_msgs::PointCloud2Modifier fields(*out);
      fields.setPointCloud2Fields(4, "x", 1, Field::FLOAT32, "y", 1, Field::FLOAT32,
                                "z", 1, Field::FLOAT32, "intensity", 1, Field::FLOAT32);
      fields.resize(last_.first->size());
      out->is_dense = true;
    }
    sensor_msgs::PointCloud2Iterator<float> w(world, "x"), l(local, "x");
    octomap::Pointcloud endpoints;
    for (const auto& point : last_.first->points) {
      const Eigen::Vector3d xyz = transform_ * point.head<3>();
      for (int i = 0; i < 3; ++i) {
        w[i] = xyz[i];
        l[i] = point[i];
      }
      endpoints.push_back(w[0], w[1], w[2]);
      ++w;
      ++l;
    }
    map_.insertPointCloud(endpoints, octomap::point3d(t.x(), t.y(), t.z()), 20, false, true);
    odometry_.publish(pose_);
    registered_.publish(world);
    filtered_.publish(local);
  }

  void request(const std_msgs::String::ConstPtr& req) {
    if (req->data.size() != 32 || scans_ < 2 || !fresh(pose_.header.stamp)) return;
    Snapshot response;
    response.header = pose_.header;
    response.request_id = req->data;
    response.scans = scans_;
    response.lidar_pose = pose_.pose.pose;
    response.resolution = map_.getResolution();
    response.nodes = map_.size();
    std::ostringstream output;
    if (!map_.writeBinaryConst(output)) return;
    const auto binary = output.str();
    response.octomap_bt.assign(binary.begin(), binary.end());
    snapshots_.publish(response);
  }

  ros::Publisher odometry_, registered_, filtered_, snapshots_;
  ros::Subscriber inputs_, requests_;
  std::string frame_;
  small_gicp::RegistrationSetting settings_;
  octomap::OcTree map_;
  Eigen::Isometry3d transform_ = Eigen::Isometry3d::Identity();
  nav_msgs::Odometry pose_;
  Sample last_;
  uint32_t scans_ = 0;
};
}  // namespace

int main(int argc, char** argv) {
  ros::init(argc, argv, "lidar_mapper");
  ros::NodeHandle node;
  std::string frame;
  if (!ros::param::get("~lidar_frame", frame) || frame.empty()) {
    ROS_FATAL("An explicit, level, forward-facing lidar_frame is required");
    return 1;
  }
  Mapper mapper(node, frame);
  ros::spin();
}
