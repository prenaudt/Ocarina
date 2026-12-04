from pathlib import Path

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch_ros.actions import Node


def generate_launch_description() -> LaunchDescription:
    package_share = Path(
        get_package_share_directory("time_sync_monitor")
    )

    parameter_file = (
        package_share
        / "config"
        / "time_sync_monitor.yaml"
    )

    return LaunchDescription(
        [
            Node(
                package="time_sync_monitor",
                executable="time_sync_monitor",
                name="time_sync_monitor",
                output="screen",
                parameters=[str(parameter_file)],
            ),
        ]
    )
