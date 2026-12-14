cmake_minimum_required(VERSION 3.0.2)
project(abc_formation_runtime)
find_package(catkin REQUIRED COMPONENTS actionlib actionlib_msgs geometry_msgs nav_msgs sensor_msgs std_msgs rospy message_generation)
catkin_python_setup()
add_message_files(FILES ParticipantState.msg ParticipantLease.msg FormationObservation.msg LeaderHandover.msg)
add_action_files(FILES Formation.action)
generate_messages(DEPENDENCIES actionlib_msgs geometry_msgs std_msgs)
catkin_package(CATKIN_DEPENDS actionlib actionlib_msgs geometry_msgs nav_msgs sensor_msgs std_msgs rospy message_runtime)
catkin_install_python(PROGRAMS nodes/formation_participant.py nodes/ppo_observer.py nodes/formation_arena_map.py
  DESTINATION ${CATKIN_PACKAGE_BIN_DESTINATION})
install(DIRECTORY src/abc_formation_runtime/vendor DESTINATION ${CATKIN_PACKAGE_PYTHON_DESTINATION}
  FILES_MATCHING PATTERN "LICENSE" PATTERN "UPSTREAM.json")
