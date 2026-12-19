#!/bin/bash
# ============================================================
# RUN_SIM_MINT.sh — Executa Pick & Place Autonomo da Mint Can
# em Simulacao (Gazebo Harmonic + MoveIt 2 + Visao + Pump)
# Isolado em ROS_DOMAIN_ID=43 para nao interferir em nada.
#
# Uso:
#   ./RUN_SIM_MINT.sh            # Gazebo GUI + MoveIt + Pick&Place
#   ./RUN_SIM_MINT.sh --headless # Gazebo headless + MoveIt + Pick&Place
# ============================================================
set -e
BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HEADLESS=false
WITH_RVIZ=false
for arg in "$@"; do
  case "$arg" in
    --headless) HEADLESS=true ;;
    --rviz) WITH_RVIZ=true ;;
  esac
done

export DISPLAY="${DISPLAY:-:0}"
xhost +local:root 2>/dev/null || true

# Limpa apenas processos anteriores desta task paralela
for pat in "gz sim" "gz_host_bridge"; do
  for pid in $(pgrep -f "$pat"); do
    [ "$pid" != "$$" ] && [ "$pid" != "$PPID" ] && kill "$pid" 2>/dev/null || true
  done
done
docker exec mycobot_ros2 python3 -c "import os, signal
for pid in os.listdir('/proc'):
 if pid.isdigit() and int(pid) > 1600:
  try:
   cmd = open(f'/proc/{pid}/cmdline').read()
   env = open(f'/proc/{pid}/environ').read()
   if 'ROS_DOMAIN_ID=43' in env or 'autonomous_mint_pick_place' in cmd:
    os.kill(int(pid), signal.SIGKILL)
  except Exception: pass" 2>/dev/null || true
sleep 1

echo "[1/4] Iniciando Gazebo Harmonic (mint_lab.sdf)..."
if [ "$HEADLESS" = true ]; then
  setsid gz sim -s -r --headless-rendering "${BASE_DIR}/worlds/mint_lab.sdf" </dev/null >/tmp/gz_mint.log 2>&1 &
else
  setsid gz sim -r --gui-config "${BASE_DIR}/worlds/gui.config" "${BASE_DIR}/worlds/mint_lab.sdf" </dev/null >/tmp/gz_mint.log 2>&1 &
fi
sleep 4

echo "[2/4] Iniciando gz_host_bridge.py (Camera :8081 | Pump :8089)..."
setsid python3 -u "${BASE_DIR}/scripts/gz_host_bridge.py" </dev/null >/tmp/gz_bridge.log 2>&1 &
sleep 2

echo "[3/4] Iniciando MoveIt 2 + sim_moveit_bridge.py no container (ROS_DOMAIN_ID=43)..."
docker start mycobot_ros2 >/dev/null
docker exec mycobot_ros2 rm -rf /tmp/autonomous_mint_pick_place
docker cp "${BASE_DIR}" mycobot_ros2:/tmp/autonomous_mint_pick_place
docker exec -d mycobot_ros2 bash -c "
  export ROS_DOMAIN_ID=43
  export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
  unset CYCLONEDDS_URI
  source /opt/ros/galactic/setup.bash
  source /root/custom_ws/install/setup.bash
  python3 -u /tmp/autonomous_mint_pick_place/scripts/sim_moveit_bridge.py > /tmp/sim_bridge.log 2>&1
"
docker exec -d -e DISPLAY="${DISPLAY}" mycobot_ros2 bash -c "
  export ROS_DOMAIN_ID=43
  export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
  unset CYCLONEDDS_URI
  source /opt/ros/galactic/setup.bash
  source /root/custom_ws/install/setup.bash
  ros2 launch /tmp/autonomous_mint_pick_place/launch/sim_moveit.launch.py rviz:=${WITH_RVIZ} > /tmp/sim_moveit.log 2>&1
"
sleep 6

echo "[4/4] Executando Pick & Place Autonomo (Visao + MoveIt + Pump)..."
docker exec mycobot_ros2 bash -c "
  export ROS_DOMAIN_ID=43
  export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
  unset CYCLONEDDS_URI
  source /opt/ros/galactic/setup.bash
  source /root/custom_ws/install/setup.bash
  python3 -u /tmp/autonomous_mint_pick_place/scripts/autonomous_mint_pick_place.py --mode sim
"
