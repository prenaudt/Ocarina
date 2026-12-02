FROM ros:jazzy-ros-base

# Install Tkinter (and pip if you need extra Python packages)
RUN apt-get update && apt-get install -y \
    python3-tk \
    python3-pip \
    && rm -rf /var/lib/apt/lists/*

# Set up the ROS 2 workspace
WORKDIR /ros2_ws
COPY ./src ./src

# Build your ROS 2 package
RUN . /opt/ros/jazzy/setup.sh && colcon build

# Source the workspace and launch your Tkinter GUI node
CMD ["bash", "-c", "source /ros2_ws/install/setup.bash && ros2 run <your_package_name> <your_node_executable>"]
