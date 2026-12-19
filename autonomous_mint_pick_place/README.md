# Autonomous Mint Can Pick & Place — Complete Guide (Gazebo Sim & Real Cobot)

![Verified Result in Gazebo Harmonic](/home/mhc/.gemini/antigravity/brain/62c4361b-89b0-47a0-9a26-93b5d82dd700/screen_zoomed_final.png)

> [!IMPORTANT]
> **Full Isolation from the Existing Pipeline**: This entire solution lives in an independent directory [`/home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place) and runs its simulation on an isolated ROS domain (**`ROS_DOMAIN_ID=43`**, local ports `:8081` and `:8089`). No files, topics, or containers from the existing TurtleBot4 pipeline (`ROS_DOMAIN_ID=0`) or Control Center / Real Cobot (`ROS_DOMAIN_ID=42`, port `:8088`) are modified or disrupted.

---

## 1. How to Run in Simulation (Gazebo Harmonic + MoveIt 2)

### Option A — Single-Command Launch (Gazebo GUI + Bridges + Autonomous Pick & Place)
Open a terminal on the **`future-lab`** machine (or inside NoMachine) and run:

```bash
cd ~/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place
./RUN_SIM_MINT.sh
```

**What this script does automatically:**
1. Terminates only previous simulation instances (`gz sim`, `gz_host_bridge.py`, and `ROS_DOMAIN_ID=43` processes).
2. Launches **Gazebo Harmonic** with [`worlds/mint_lab.sdf`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/worlds/mint_lab.sdf) and a pre-configured zoomed-in 3D camera ([`worlds/gui.config`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/worlds/gui.config)).
3. Starts [`scripts/gz_host_bridge.py`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/scripts/gz_host_bridge.py) on the host (serving the flange camera MJPEG stream on `http://127.0.0.1:8081/snapshot.jpg` and the joint/suction Micro-Bridge on `http://127.0.0.1:8089`).
4. Launches MoveIt 2 ([`launch/sim_moveit.launch.py`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/launch/sim_moveit.launch.py)) and [`scripts/sim_moveit_bridge.py`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/scripts/sim_moveit_bridge.py) inside the `mycobot_ros2` container under `ROS_DOMAIN_ID=43`.
5. Executes the autonomous state machine ([`scripts/autonomous_mint_pick_place.py`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/scripts/autonomous_mint_pick_place.py) `--mode sim`):
   * Performs an exploratory table scan with both the flange camera and suction nozzle pointing **100% vertically downward**.
   * Detects and classifies valid mint cans by their top marker:
     * **Blue Square (`mint_can_blue`)** $\rightarrow$ aligns the suction nozzle vertically over the center of the lid (`z = 0.025 m`), activates suction, lifts, and places it in the **Blue Drop Zone `(0.10, -0.18)`**.
     * **Red Triangle (`mint_can_red`)** $\rightarrow$ aligns the suction nozzle vertically over the center of the lid (`z = 0.025 m`), activates suction, lifts, and places it in the **Red Drop Zone `(0.10, +0.18)`**.
     * **Unmarked White Can (`mint_can_invalid`)** $\rightarrow$ automatically ignored.

---

### Option B — Additional Simulation Modes

* **Launch Gazebo GUI + MoveIt 2 RViz together:**
  ```bash
  cd ~/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place
  ./RUN_SIM_MINT.sh --rviz
  ```
* **Run in Headless Mode (no GUI window, ideal for quick SSH testing):**
  ```bash
  cd ~/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place
  ./RUN_SIM_MINT.sh --headless
  ```

---

### Option C — Useful Inspection & Debug Commands in Simulation

* **Check live joint angles, suction state, and 3D coordinates of all 3 cans:**
  ```bash
  curl -s http://127.0.0.1:8089/status | python3 -m json.tool
  ```
* **View the simulated flange camera (`camera_optical`) in a browser:**
  * Live MJPEG stream: `http://127.0.0.1:8081/stream.mjpg`
  * Single JPEG snapshot: `http://127.0.0.1:8081/snapshot.jpg`
* **Re-run only the autonomous Pick & Place node (while Gazebo is already open):**
  ```bash
  docker exec -it mycobot_ros2 bash -c "
    export ROS_DOMAIN_ID=43
    export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
    unset CYCLONEDDS_URI
    source /opt/ros/galactic/setup.bash
    source /root/custom_ws/install/setup.bash
    python3 -u /tmp/autonomous_mint_pick_place/scripts/autonomous_mint_pick_place.py --mode sim
  "
  ```

---

## 2. How to Run on the Real Cobot (`mycobot_280_jn`)

> [!NOTE]
> In real mode (`--mode real`), the script connects to `ROS_DOMAIN_ID=42` (the active MoveIt 2 instance connected to the physical arm), fetches frames from the physical Jetson Nano flange camera (`http://192.168.0.62:8080/snapshot.jpg`), classifies the Mint Can using YOLO (`best.pt` with HSV fallback), and triggers the physical suction pump via the Jetson Nano Micro-Bridge (`http://192.168.0.62:8088/pump/on` and `/pump/off`).

1. Make sure the Jetson Nano bridge (`192.168.0.62`) is running (if needed, start it via `ssh er@192.168.0.62 '~/start_bridge.sh'`).
2. On the **`future-lab`** machine, run:

```bash
cd ~/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place
./RUN_REAL_MINT.sh
```

Optional environment variables can be overridden at launch:
```bash
JETSON_NANO_IP=192.168.0.62 PICK_Z=0.025 YOLO_CONF=0.60 ./RUN_REAL_MINT.sh
```

---

## 3. System Architecture & Data Flow

```mermaid
flowchart LR
    subgraph Host["Ubuntu 24.04 Host (Gazebo Harmonic)"]
        GZ["Gazebo Sim (mint_lab.sdf)"]
        HB["gz_host_bridge.py (:8081 Cam | :8089 Pump)"]
        PW["Pose Worker Process (set_pose 50Hz)"]
        GZ <-->|"joint_state / cmd_pos"| HB
        HB -->|"mp.Queue (no GIL lock)"| PW
        PW -->|"set_pose"| GZ
    end

    subgraph Container["mycobot_ros2 Container (ROS_DOMAIN_ID=43)"]
        SB["sim_moveit_bridge.py"]
        MG["MoveIt 2 move_group"]
        PP["autonomous_mint_pick_place.py"]
        PP -->|"FollowJointTrajectory (Vertical S-Curve)"| SB
        PP -->|"PlanningScene (work_table)"| MG
        PP -->|"GET :8081/snapshot.jpg"| HB
        PP -->|"POST :8089/pump/on & off"| HB
        SB <-->|"UDP 19871 / 19872"| HB
    end
```

---

## 4. Project File Structure

| File | Description |
| :--- | :--- |
| [`RUN_SIM_MINT.sh`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/RUN_SIM_MINT.sh) | Main launcher for Gazebo Harmonic, host/container bridges, MoveIt 2 (`ROS_DOMAIN_ID=43`), and autonomous Pick & Place in simulation. |
| [`RUN_REAL_MINT.sh`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/RUN_REAL_MINT.sh) | Launcher for autonomous exploratory Pick & Place on the physical MyCobot 280 (`ROS_DOMAIN_ID=42`). |
| [`scripts/autonomous_mint_pick_place.py`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/scripts/autonomous_mint_pick_place.py) | Autonomous vision node (HSV / YOLO), 2D$\rightarrow$3D table ray-projection, analytical/DLS vertical-nozzle IK solver (`NOZZLE_LENGTH = 0.1062 m`), and Cartesian `S-Curve` trajectory generator. |
| [`scripts/gz_host_bridge.py`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/scripts/gz_host_bridge.py) | Gazebo $\leftrightarrow$ ROS/HTTP bridge with an isolated `multiprocessing` pose worker for 50 Hz suction nozzle attachment without Python GIL contention. |
| [`scripts/sim_moveit_bridge.py`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/scripts/sim_moveit_bridge.py) | Real-time (`wall-clock`) `FollowJointTrajectory` action server and `/joint_states` publisher in `ROS_DOMAIN_ID=43`. |
| [`models/mycobot_280_gz/model.sdf`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/models/mycobot_280_gz/model.sdf) | Gazebo Harmonic SDF model of `mycobot_280_jn` with fixed [`joint5_fixed.stl`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/models/mycobot_280_gz/joint5_fixed.stl) mesh (22,907 triangles with `<visual_scene>` transforms), flange camera sensor, and implicit DART joint damping (`damping=0.8`, `P=16.0`). |
| [`models/mint_can/meshes/mint_can.stl`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/models/mint_can/meshes/mint_can.stl) | Watertight 3D CAD mesh of the Mint Can (`68 mm` $\times$ `24 mm`) with 18-notch chamfered screw lid, centered top markers (blue square / red triangle), and `ETS` logo. |
| [`worlds/mint_lab.sdf`](file:///home/future-lab/B002_Future_Lab_Bots/cobot/autonomous_mint_pick_place/worlds/mint_lab.sdf) | Gazebo Harmonic world with the work table, blue `(0.10, -0.18)` and red `(0.10, +0.18)` drop zones, and the 3 Mint Cans. |
