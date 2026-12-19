import os
import yaml
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.conditions import IfCondition
from launch.substitutions import Command, FindExecutable, LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue
from ament_index_python.packages import get_package_share_directory


def load_file(package_name, file_path):
    p = os.path.join(get_package_share_directory(package_name), file_path)
    with open(p, "r") as f:
        return f.read()


def load_yaml(package_name, file_path):
    p = os.path.join(get_package_share_directory(package_name), file_path)
    with open(p, "r") as f:
        return yaml.safe_load(f)


def generate_launch_description():
    use_rviz = LaunchConfiguration("rviz", default="false")
    description_pkg = "mycobot_description"
    config_pkg = "mycobot_280_jn_moveit_config"

    robot_description_content = Command([
        FindExecutable(name="xacro"), " ",
        os.path.join(get_package_share_directory(description_pkg),
                     "urdf/mycobot_280_jn/mycobot_280_jn.urdf.xacro"),
    ])
    robot_description = {"robot_description": ParameterValue(robot_description_content, value_type=str)}
    robot_description_semantic = {"robot_description_semantic": load_file(config_pkg, "config/mycobot_280_jn.srdf")}
    kinematics_yaml = load_yaml(config_pkg, "config/kinematics.yaml")
    joint_limits_yaml = {"robot_description_planning": load_yaml(config_pkg, "config/joint_limits.yaml")}
    moveit_controllers = load_yaml(config_pkg, "config/moveit_controllers.yaml")

    moveit_controller_manager = {
        "moveit_simple_controller_manager": moveit_controllers,
        "moveit_controller_manager": "moveit_simple_controller_manager/MoveItSimpleControllerManager",
    }
    trajectory_execution = {
        "trajectory_execution.allowed_execution_duration_scaling": 10.0,
        "trajectory_execution.allowed_goal_duration_margin": 15.0,
        "trajectory_execution.allowed_start_tolerance": 0.10,
    }

    return LaunchDescription([
        DeclareLaunchArgument("rviz", default_value="false"),
        Node(
            package="tf2_ros",
            executable="static_transform_publisher",
            arguments=["0", "0", "0", "0", "0", "0", "map", "mycobot_base_link"],
        ),
        Node(
            package="robot_state_publisher",
            executable="robot_state_publisher",
            parameters=[robot_description],
        ),
        Node(
            package="moveit_ros_move_group",
            executable="move_group",
            output="screen",
            parameters=[
                robot_description,
                robot_description_semantic,
                moveit_controller_manager,
                trajectory_execution,
                {"robot_description_kinematics": kinematics_yaml},
                joint_limits_yaml,
                {"publish_robot_description_semantic": True},
            ],
        ),
        Node(
            package="rviz2",
            executable="rviz2",
            condition=IfCondition(use_rviz),
            arguments=["-d", os.path.join(get_package_share_directory(config_pkg), "config/moveit.rviz")],
            parameters=[
                robot_description,
                robot_description_semantic,
                {"robot_description_kinematics": kinematics_yaml},
                joint_limits_yaml,
            ],
        ),
    ])
