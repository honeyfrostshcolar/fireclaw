#pragma once

#include <fireclaw_lidar_terrain/Preview.h>
#include <fireclaw_lidar_terrain/PreviewRequest.h>
#include <message_filters/time_synchronizer.h>

// Replace the upstream joystick / persistent waypoint transport with a single
// correlated request. The CMU search itself runs unchanged on synchronized data.
class PreviewBridge {
  using Pose = nav_msgs::Odometry;
  using Cloud = sensor_msgs::PointCloud2;
  using Request = fireclaw_lidar_terrain::PreviewRequest;
  using Reply = fireclaw_lidar_terrain::Preview;

 public:
  PreviewBridge(ros::NodeHandle& nh, void (*on_pose)(const Pose::ConstPtr&),
                void (*on_cloud)(const Cloud::ConstPtr&))
      : on_pose_(on_pose), on_cloud_(on_cloud), poses_(nh, "odometry", 4),
        clouds_(nh, "terrain", 4), sync_(poses_, clouds_, 8) {
    sync_.registerCallback(&PreviewBridge::update, this);
    requests_ = nh.subscribe("preview_request", 1, &PreviewBridge::request, this);
    replies_ = nh.advertise<Reply>("preview", 1);
  }

  bool begin(double x, double y, double yaw, double& gx, double& gy) {
    if (!pending_ || stamp_ < pending_->header.stamp ||
        (ros::Time::now() - pending_->header.stamp).toSec() > 2.0)
      return false;
    gx = x + pending_->forward * cos(yaw) - pending_->left * sin(yaw);
    gy = y + pending_->forward * sin(yaw) + pending_->left * cos(yaw);
    active_ = pending_->request_id;
    pending_.reset();
    return true;
  }

  void publish(const nav_msgs::Path& path, const pcl::PointCloud<pcl::PointXYZI>& terrain,
               double x, double y, double yaw) {
    Reply reply;
    reply.request_id = active_;
    reply.path = path;
    reply.path.header.stamp = stamp_;
    // CMU can return a forward arc even in an unsampled area. Require local
    // ground support under the centre and both sides of the preview segment.
    if (!supported(path, terrain, x, y, yaw))
      reply.path.poses.clear();
    replies_.publish(reply);
  }

 private:
  void request(const Request::ConstPtr& req) {
    const double distance = hypot(req->forward, req->left);
    if (req->header.frame_id == "vehicle" && req->request_id.size() == 32 &&
        std::isfinite(distance) && req->forward > 0 && distance >= 0.5 && distance <= 3.0)
      pending_ = req;
  }

  void update(const Pose::ConstPtr& pose, const Cloud::ConstPtr& cloud) {
    if (pose->header.frame_id != "fireclaw_lidar_origin" ||
        pose->header.frame_id != cloud->header.frame_id)
      return;
    stamp_ = cloud->header.stamp;
    on_pose_(pose);
    on_cloud_(cloud);
  }

  static bool supported(const nav_msgs::Path& path, const pcl::PointCloud<pcl::PointXYZI>& terrain,
                        double x, double y, double yaw) {
    if (path.poses.size() < 2 || terrain.empty()) return false;
    double previous_z = 0, previous_d = 0;
    for (const auto& pose : path.poses) {
      const auto& p = pose.pose.position;
      const double d = hypot(p.x, p.y);
      if (d < 0.35 || (d - previous_d < 0.10 && &pose != &path.poses.back())) continue;
      const double cx = x + p.x * cos(yaw) - p.y * sin(yaw);
      const double cy = y + p.x * sin(yaw) + p.y * cos(yaw);
      const double heading = yaw + atan2(p.y, p.x);
      double ground = 0;
      for (double offset : {-0.25, 0.0, 0.25}) {
        const double sx = cx - offset * sin(heading), sy = cy + offset * cos(heading);
        double sum = 0;
        int count = 0;
        for (const auto& q : terrain) {
          const double dx = q.x - sx, dy = q.y - sy;
          if (dx * dx + dy * dy > 0.15 * 0.15) continue;
          if (!std::isfinite(q.intensity) || q.intensity >= 0.15) return false;
          if (q.intensity < 0.08) {
            sum += q.z;
            ++count;
          }
        }
        if (count < 2 || !std::isfinite(sum)) return false;
        ground += sum / (3.0 * count);
      }
      if (previous_d > 0 && fabs(ground - previous_z) > 0.03 + 0.27 * (d - previous_d))
        return false;
      previous_z = ground;
      previous_d = d;
    }
    return previous_d > 0;
  }

  void (*on_pose_)(const Pose::ConstPtr&);
  void (*on_cloud_)(const Cloud::ConstPtr&);
  message_filters::Subscriber<Pose> poses_;
  message_filters::Subscriber<Cloud> clouds_;
  message_filters::TimeSynchronizer<Pose, Cloud> sync_;
  ros::Subscriber requests_;
  ros::Publisher replies_;
  Request::ConstPtr pending_;
  ros::Time stamp_;
  std::string active_;
};
