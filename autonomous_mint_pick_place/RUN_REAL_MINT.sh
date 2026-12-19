#!/bin/bash
# ============================================================
# RUN_REAL_MINT.sh — Executa Pick & Place Autonomo Exploratorio
# da Mint Can no Cobot REAL usando MoveIt 2 + YOLO (best.pt).
# ============================================================
set -e
BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NANO_IP="${JETSON_NANO_IP:-192.168.0.62}"
PICK_Z="${PICK_Z:-0.025}"
CONF="${YOLO_CONF:-0.60}"

docker start mycobot_ros2 >/dev/null
docker exec mycobot_ros2 rm -rf /tmp/autonomous_mint_pick_place
docker cp "${BASE_DIR}" mycobot_ros2:/tmp/autonomous_mint_pick_place

echo "Iniciando Pick & Place Exploratorio no Cobot Real (Nano=${NANO_IP}, ROS_DOMAIN_ID=42)..."
docker exec -it mycobot_ros2 bash -c "
  export ROS_DOMAIN_ID=42
  export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
  unset CYCLONEDDS_URI
  source /opt/ros/galactic/setup.bash
  source /root/custom_ws/install/setup.bash
  python3 -u /tmp/autonomous_mint_pick_place/scripts/autonomous_mint_pick_place.py \
    --mode real \
    --nano-ip ${NANO_IP} \
    --pick-z ${PICK_Z} \
    --conf ${CONF}
"
