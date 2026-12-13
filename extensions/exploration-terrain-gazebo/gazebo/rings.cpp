// Gazebo Classic CPU ray returns. Never read the world, pose or model labels.
#include <gazebo/common/Plugin.hh>
#include <gazebo/sensors/RaySensor.hh>
#include <ros/ros.h>
#include <sensor_msgs/point_cloud2_iterator.h>
#include <cmath>

namespace gazebo {
class FireClawRings : public SensorPlugin {
 public:
  void Load(sensors::SensorPtr sensor, sdf::ElementPtr) override {
    ray_ = std::dynamic_pointer_cast<sensors::RaySensor>(sensor);
    if (!ray_ || !ros::isInitialized()) return;
    node_.reset(new ros::NodeHandle);
    output_ = node_->advertise<sensor_msgs::PointCloud2>("/terrain_sim/points", 1);
    updated_ = ray_->ConnectUpdated(std::bind(&FireClawRings::publish, this));
    ray_->SetActive(true);
  }

 private:
  void publish() {
    using Field = sensor_msgs::PointField;
    const int w = ray_->RangeCount(), h = ray_->VerticalRangeCount();
    const auto stamp = ray_->LastMeasurementTime();
    std::vector<double> ranges;
    ray_->Ranges(ranges);
    if (h < 2 || w < 2 || ranges.size() != size_t(h * w)) return;
    sensor_msgs::PointCloud2 msg;
    msg.header.frame_id = "terrain_lidar";
    msg.header.stamp = ros::Time(stamp.sec, stamp.nsec);
    sensor_msgs::PointCloud2Modifier fields(msg);
    fields.setPointCloud2Fields(4, "x", 1, Field::FLOAT32, "y", 1, Field::FLOAT32,
                                "z", 1, Field::FLOAT32, "ring", 1, Field::UINT32);
    fields.resize(ranges.size());
    msg.height = h;
    msg.width = w;
    msg.row_step = w * msg.point_step;
    msg.is_dense = false;
    sensor_msgs::PointCloud2Iterator<float> xyz(msg, "x");
    sensor_msgs::PointCloud2Iterator<uint32_t> ring(msg, "ring");
    const double lo = ray_->VerticalAngleMin().Radian();
    const double dv = (ray_->VerticalAngleMax().Radian() - lo) / (h - 1);
    const double start = ray_->AngleMin().Radian();
    const double dh = (ray_->AngleMax().Radian() - start) / (w - 1);
    const double max_range = ray_->RangeMax(), min_range = ray_->RangeMin();
    for (int r = 0; r < h; ++r) {
      const double elevation = lo + r * dv;
      for (int c = 0; c < w; ++c, ++xyz, ++ring) {
        const double range = ranges[r * w + c], heading = start + c * dh;
        const double d = range > min_range && range < max_range ? range : NAN;
        xyz[0] = d * cos(elevation) * cos(heading);
        xyz[1] = d * cos(elevation) * sin(heading);
        xyz[2] = d * sin(elevation);
        // Discard only intersections on the rover's own collision shapes.
        // A self-hit is missing data, never a ray to a fabricated floor.
        const double x = std::abs(xyz[0]), y = std::abs(xyz[1]), z = xyz[2] + 0.48;
        const bool body = x <= 0.201 && y <= 0.141 && z >= 0.001 && z <= 0.109;
        const bool tyre = std::abs(y - 0.21) <= 0.034 && std::hypot(x, z) <= 0.121;
        const bool caster = std::hypot(std::hypot(xyz[0] + 0.18, y), z + 0.075) <= 0.046;
        if (body || tyre || caster) xyz[0] = xyz[1] = xyz[2] = NAN;
        *ring = r;
      }
    }
    output_.publish(msg);
  }

  sensors::RaySensorPtr ray_;
  std::unique_ptr<ros::NodeHandle> node_;
  ros::Publisher output_;
  event::ConnectionPtr updated_;
};
GZ_REGISTER_SENSOR_PLUGIN(FireClawRings)
}  // namespace gazebo
