cmake_minimum_required(VERSION 3.0.2)
project(fireclaw_turtlebot3_burger)

find_package(catkin REQUIRED)

catkin_package()

install(
  DIRECTORY launch urdf
  DESTINATION ${CATKIN_PACKAGE_SHARE_DESTINATION}
)
