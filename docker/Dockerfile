FROM ros:jazzy-ros-base

SHELL ["/bin/bash", "-c"]

# Build tools and application runtime dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3-colcon-common-extensions \
        python3-rosdep \
        python3-tk \
        chrony \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /ros2_ws

# Copies repository-root/src into /ros2_ws/src
COPY src/ src/

# Install dependencies declared in package.xml, then build
RUN rosdep update \
    && rosdep install --from-paths src --ignore-src --rosdistro jazzy -r -y \
    && source /opt/ros/jazzy/setup.bash \
    && colcon build --symlink-install

CMD ["bash"]