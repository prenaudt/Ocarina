from glob import glob

from setuptools import find_packages, setup

package_name = "time_sync_monitor"

setup(
    name=package_name,
    version="0.1.0",
    packages=find_packages(exclude=["test"]),
    data_files=[
        (
            "share/ament_index/resource_index/packages",
            ["resource/" + package_name],
        ),
        (
            "share/" + package_name,
            ["package.xml"],
        ),
        (
            "share/" + package_name + "/config",
            glob("config/*.yaml"),
        ),
        (
            "share/" + package_name + "/launch",
            glob("launch/*.launch.py"),
        ),
    ],
    install_requires=["setuptools"],
    zip_safe=True,
    maintainer="Phillip Renaud",
    maintainer_email="prenaudtussey@tamus.edu",
    description="VN-310 and Chrony time synchronization monitor",
    license="Apache-2.0",
    tests_require=["pytest"],
    entry_points={
        "console_scripts": [
            "time_sync_monitor = time_sync_monitor.ros_node:main",
            "time_sync_gui = time_sync_monitor.gui:main",
        ],
    },
)
