cmake_minimum_required(VERSION 3.16)
project(fireclaw_lidar_terrain)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
find_package(catkin REQUIRED COMPONENTS roscpp geometry_msgs nav_msgs sensor_msgs
             std_msgs message_generation tf pcl_ros message_filters pcl_conversions)
find_package(Eigen3 REQUIRED)
find_package(OpenMP REQUIRED)
add_message_files(FILES MapSnapshot.msg PreviewRequest.msg Preview.msg)
generate_messages(DEPENDENCIES std_msgs geometry_msgs nav_msgs)
catkin_package(CATKIN_DEPENDS message_runtime std_msgs geometry_msgs nav_msgs)

set(VENDOR "${CMAKE_CURRENT_SOURCE_DIR}/../../vendor")
set(GICP "${VENDOR}/gicp")
set(OCT "${VENDOR}/octomap/octomap")
set(CMU "${VENDOR}/cmu/src")
# Build only the libraries we use. Do not build upstream drivers or controllers.
add_library(lidar_gicp STATIC ${GICP}/src/small_gicp/registration/registration_helper.cpp)
target_include_directories(lidar_gicp PUBLIC ${GICP}/include)
target_link_libraries(lidar_gicp PUBLIC Eigen3::Eigen OpenMP::OpenMP_CXX)
target_compile_options(lidar_gicp PRIVATE -O2)
add_library(lidar_octomap STATIC
  ${OCT}/src/math/Quaternion.cpp ${OCT}/src/math/Vector3.cpp ${OCT}/src/math/Pose6D.cpp
  ${OCT}/src/AbstractOcTree.cpp ${OCT}/src/AbstractOccupancyOcTree.cpp
  ${OCT}/src/OcTree.cpp ${OCT}/src/OcTreeNode.cpp ${OCT}/src/Pointcloud.cpp)
target_include_directories(lidar_octomap PUBLIC ${OCT}/include)

function(lidar_node name source)
  add_executable(${name} ${source})
  add_dependencies(${name} ${${PROJECT_NAME}_EXPORTED_TARGETS} ${catkin_EXPORTED_TARGETS})
  target_include_directories(${name} PRIVATE ${catkin_INCLUDE_DIRS})
  target_link_libraries(${name} ${catkin_LIBRARIES})
endfunction()
lidar_node(terrain_analysis ${CMU}/terrain_analysis/src/terrainAnalysis.cpp)
lidar_node(terrain_preview ${CMU}/local_planner/src/localPlanner.cpp)
target_include_directories(terrain_preview PRIVATE src)
lidar_node(lidar_mapper src/mapper.cpp)
target_link_libraries(lidar_mapper lidar_gicp lidar_octomap)
add_executable(read_lidar_map src/read_map.cpp)
target_link_libraries(read_lidar_map lidar_octomap)

install(TARGETS terrain_analysis terrain_preview lidar_mapper read_lidar_map
        RUNTIME DESTINATION ${CATKIN_PACKAGE_BIN_DESTINATION})
install(DIRECTORY launch DESTINATION ${CATKIN_PACKAGE_SHARE_DESTINATION})
install(DIRECTORY ${CMU}/local_planner/paths DESTINATION ${CATKIN_PACKAGE_SHARE_DESTINATION}
        FILES_MATCHING PATTERN "*.ply" PATTERN "correspondences.txt")
install(FILES ${GICP}/LICENSE DESTINATION ${CATKIN_PACKAGE_SHARE_DESTINATION}/licenses/small_gicp)
install(FILES ${OCT}/LICENSE.txt DESTINATION ${CATKIN_PACKAGE_SHARE_DESTINATION}/licenses/octomap)
foreach(package terrain_analysis local_planner)
  install(FILES ${CMU}/${package}/package.xml
          DESTINATION ${CATKIN_PACKAGE_SHARE_DESTINATION}/licenses/${package})
endforeach()
install(FILES ${CMAKE_CURRENT_SOURCE_DIR}/../pointcloud_to_laserscan/src/pointcloud_to_laserscan_nodelet.cpp
        DESTINATION ${CATKIN_PACKAGE_SHARE_DESTINATION}/licenses/pointcloud_to_laserscan)
