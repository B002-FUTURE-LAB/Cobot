#!/usr/bin/env python3
"""
autonomous_mint_pick_place.py
=============================
Pick & Place autonomo da Mint Can com classificacao por cor (azul / vermelha)
usando MoveIt 2 + Trajetorias Cartesianas S-Curve + Bico da Bomba 100% VERTICAL.
"""
import argparse
import json
import math
import os
import threading
import time
import urllib.request

import cv2
import numpy as np
import rclpy
from rclpy.node import Node
from rclpy.action import ActionClient
from rclpy.executors import MultiThreadedExecutor
from builtin_interfaces.msg import Duration
from control_msgs.action import FollowJointTrajectory
from geometry_msgs.msg import Pose
from shape_msgs.msg import SolidPrimitive
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint
from moveit_msgs.action import MoveGroup
from moveit_msgs.msg import (
    CollisionObject,
    Constraints,
    JointConstraint,
    MotionPlanRequest,
    PlanningOptions,
    PlanningScene,
)
from sensor_msgs.msg import JointState
from std_srvs.srv import Trigger

JOINT_NAMES = [
    "joint2_to_joint1",
    "joint3_to_joint2",
    "joint4_to_joint3",
    "joint5_to_joint4",
    "joint6_to_joint5",
    "joint6output_to_joint6",
]
GROUP = "mycobot_arm"
BASE_LINK = "mycobot_base_link"

DROP_ZONES = {
    "blue": (0.10, -0.18, 0.025),
    "red": (0.10, 0.18, 0.025),
}


def _rx(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[1, 0, 0, 0], [0, c, -s, 0], [0, s, c, 0], [0, 0, 0, 1]])


def _ry(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s, 0], [0, 1, 0, 0], [-s, 0, c, 0], [0, 0, 0, 1]])


def _rz(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0, 0], [s, c, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])


def _tf(xyz, rpy, q=0.0):
    T = np.eye(4)
    T[:3, 3] = xyz
    T[:3, :3] = (_rz(rpy[2]) @ _ry(rpy[1]) @ _rx(rpy[0]))[:3, :3]
    return T @ _rz(q)


def fk_link6_and_nozzle(j):
    """Retorna (T_link6, T_nozzle) onde T_nozzle e a ponta exata do bico sanfonado da pump."""
    T = np.eye(4)
    T = T @ _tf([0, 0, 0.15756], [0, 0, 0], j[0])
    T = T @ _tf([0, 0, -0.001], [0, 1.5708, -1.5708], j[1])
    T = T @ _tf([-0.1104, 0, 0], [0, 0, 0], j[2])
    T = T @ _tf([-0.096, 0, 0.06462], [0, 0, -1.5708], j[3])
    T = T @ _tf([0, -0.07318, 0], [1.5708, -1.5708, 0], j[4])
    T_link6 = T @ _tf([0, 0.0456, 0], [-1.5708, 0, 0], j[5])
    T_nozzle = T_link6 @ _tf([0.0, -0.002, 0.1062], [0, 0, 0])
    return T_link6, T_nozzle


def solve_vertical_nozzle_ik(x, y, z, q_seed=None):
    """
    Calcula IK analitico/DLS com o bico sanfonado da pump 100% VERTICAL para baixo:
      q5 = 0.0, q6 = 0.0, e q2 + q3 + q4 = -pi/2 -> eixo +Z do bico = [0, 0, -1]
      Mantem sempre q2 < 0 e q3 < 0 (mesma familia suave, zero inversao de cotovelo).
    """
    if q_seed is not None and len(q_seed) >= 3:
        q = np.array([q_seed[0], min(-0.05, q_seed[1]), min(-0.20, q_seed[2])], dtype=np.float64)
    else:
        q1_init = math.atan2(y, x) + 0.35
        q = np.array([q1_init, -0.45, -1.35], dtype=np.float64)
    target = np.array([x, y, z], dtype=np.float64)
    for _ in range(70):
        j_full = [q[0], q[1], q[2], -math.pi / 2.0 - q[1] - q[2], 0.0, 0.0]
        pos = fk_link6_and_nozzle(j_full)[1][:3, 3]
        err = target - pos
        if np.linalg.norm(err) < 5e-5:
            break
        J = np.zeros((3, 3))
        eps = 1e-5
        for k in range(3):
            qk = q.copy()
            qk[k] += eps
            jk = [qk[0], qk[1], qk[2], -math.pi / 2.0 - qk[1] - qk[2], 0.0, 0.0]
            J[:, k] = (fk_link6_and_nozzle(jk)[1][:3, 3] - pos) / eps
        dq = np.linalg.lstsq(J + 1e-3 * np.eye(3), err, rcond=None)[0]
        q += np.clip(dq, -0.15, 0.15)
        q[1] = np.clip(q[1], -1.65, -0.02)
        q[2] = np.clip(q[2], -2.25, -0.20)
    q4 = -math.pi / 2.0 - q[1] - q[2]
    return [float(q[0]), float(q[1]), float(q[2]), float(q4), 0.0, 0.0]


# Poses de varredura com bico e camera 100% verticais apontando para a mesa
EXPLORE_XYZ = [
    (0.18, -0.06, 0.130),
    (0.18, 0.06, 0.130),
    (0.18, 0.00, 0.130),
]


class MintVisionDetector:
    def __init__(self, mode="sim", yolo_model_path=None, conf=0.55):
        self.mode = mode
        self.conf = conf
        self.yolo = None
        if yolo_model_path and os.path.exists(yolo_model_path):
            try:
                from ultralytics import YOLO
                self.yolo = YOLO(yolo_model_path)
                print(f"[VISION] YOLO carregado: {yolo_model_path}")
            except Exception as e:
                print(f"[VISION] YOLO indisponivel ({e}), usando HSV.")

    def detect(self, bgr):
        if self.mode == "real" and self.yolo is not None:
            return self._detect_yolo(bgr)
        return self._detect_hsv(bgr)

    def _detect_yolo(self, bgr):
        results = self.yolo.predict(bgr, conf=self.conf, verbose=False)
        dets = []
        for r in results:
            for box in r.boxes:
                cls_id = int(box.cls[0])
                name = self.yolo.names.get(cls_id, "").lower()
                if "blue" in name:
                    color = "blue"
                elif "red" in name:
                    color = "red"
                else:
                    continue
                x1, y1, x2, y2 = box.xyxy[0].tolist()
                dets.append({
                    "color": color,
                    "cx": (x1 + x2) / 2.0,
                    "cy": (y1 + y2) / 2.0,
                    "area": (x2 - x1) * (y2 - y1),
                    "conf": float(box.conf[0]),
                })
        return dets

    def _detect_hsv(self, bgr):
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        masks = {
            "blue": cv2.inRange(hsv, np.array([98, 85, 50]), np.array([132, 255, 255])),
            "red": (
                cv2.inRange(hsv, np.array([0, 85, 50]), np.array([12, 255, 255]))
                | cv2.inRange(hsv, np.array([165, 85, 50]), np.array([180, 255, 255]))
            ),
        }
        dets = []
        kernel = np.ones((3, 3), np.uint8)
        for color, mask in masks.items():
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
            cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            for c in cnts:
                area = cv2.contourArea(c)
                if area < 150 or area > 8000:
                    continue
                M = cv2.moments(c)
                if M["m00"] <= 0:
                    continue
                cx = M["m10"] / M["m00"]
                cy = M["m01"] / M["m00"]
                dets.append({
                    "color": color,
                    "cx": cx,
                    "cy": cy,
                    "area": float(area),
                    "conf": 0.99,
                })
        return dets


class AutonomousMintPickPlace(Node):
    def __init__(self, args):
        super().__init__("autonomous_mint_pick_place")
        self.args = args
        self.current_joints = None
        self.lock = threading.Lock()

        self.create_subscription(JointState, "/joint_states", self._js_cb, 10)
        self.move_cli = ActionClient(self, MoveGroup, "/move_action")
        self.traj_cli = ActionClient(
            self,
            FollowJointTrajectory,
            "/mycobot_arm_controller/follow_joint_trajectory",
        )
        self.scene_pub = self.create_publisher(PlanningScene, "/planning_scene", 10)
        self.pump_on_cli = self.create_client(Trigger, "/pump_on")
        self.pump_off_cli = self.create_client(Trigger, "/pump_off")

        self.detector = MintVisionDetector(
            mode=args.mode,
            yolo_model_path=args.yolo_model,
            conf=args.conf,
        )

    def _js_cb(self, msg: JointState):
        idx = {n: i for i, n in enumerate(msg.name)}
        if all(n in idx for n in JOINT_NAMES):
            with self.lock:
                self.current_joints = [float(msg.position[idx[n]]) for n in JOINT_NAMES]

    def _publish_table_collision(self):
        co = CollisionObject()
        co.header.frame_id = BASE_LINK
        co.id = "work_table"
        co.operation = CollisionObject.ADD
        box = SolidPrimitive()
        box.type = SolidPrimitive.BOX
        box.dimensions = [0.90, 0.90, 0.05]
        p = Pose()
        p.position.x = 0.05
        p.position.y = 0.0
        p.position.z = -0.030
        p.orientation.w = 1.0
        co.primitives.append(box)
        co.primitive_poses.append(p)
        ps = PlanningScene()
        ps.is_diff = True
        ps.world.collision_objects.append(co)
        for _ in range(3):
            self.scene_pub.publish(ps)
            time.sleep(0.05)

    def wait_ready(self):
        self.get_logger().info("Aguardando /joint_states e /mycobot_arm_controller/follow_joint_trajectory...")
        while rclpy.ok():
            with self.lock:
                has_js = self.current_joints is not None
            if has_js and self.traj_cli.wait_for_server(timeout_sec=1.0):
                break
            time.sleep(0.2)
        self._publish_table_collision()
        self.get_logger().info("Sistema pronto (trajetorias Cartesianas S-Curve + bico 100% vertical)!")

    def fetch_frame(self):
        req = urllib.request.Request(self.args.camera_url)
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            arr = np.frombuffer(resp.read(), dtype=np.uint8)
            return cv2.imdecode(arr, cv2.IMREAD_COLOR)

    def set_pump(self, on: bool) -> bool:
        bridge_port = 8089 if self.args.mode == "sim" else 8088
        bridge_ip = "127.0.0.1" if self.args.mode == "sim" else self.args.nano_ip
        endpoint = "/pump/on" if on else "/pump/off"
        try:
            req = urllib.request.Request(f"http://{bridge_ip}:{bridge_port}{endpoint}", method="POST")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode())
                    st_label = "ON" if on else "OFF"; self.get_logger().info(f"Bomba {st_label} -> {data}")
                    return True
        except Exception as e:
            self.get_logger().warn(f"HTTP pump falhou ({e}), tentando ROS2 Trigger...")

        cli = self.pump_on_cli if on else self.pump_off_cli
        if cli.wait_for_service(timeout_sec=2.0):
            fut = cli.call_async(Trigger.Request())
            t0 = time.time()
            while not fut.done() and (time.time() - t0) < 3.0:
                time.sleep(0.02)
            if fut.done() and fut.result():
                return bool(fut.result().success)
        return False

    def move_cartesian_vertical_segments(self, segments):
        """
        Executa uma lista de segmentos Cartesianos [(x_target, y_target, z_target, duration_sec), ...]
        interpolando suavemente com perfil S-Curve (1 - cos(pi*s))/2 e mantendo o bico 100% VERTICAL
        em cada ponto intermediario via FollowJointTrajectory.
        """
        with self.lock:
            q_curr = list(self.current_joints) if self.current_joints else [0.0] * 6

        _, T_noz = fk_link6_and_nozzle(q_curr)
        curr_xyz = T_noz[:3, 3].copy()

        jt = JointTrajectory()
        jt.joint_names = list(JOINT_NAMES)
        t_accum = 0.0
        q_seed = list(q_curr)

        for (tx, ty, tz, dur) in segments:
            target_xyz = np.array([tx, ty, tz], dtype=np.float64)
            n_steps = max(10, int(round(dur / 0.07)))  # 25 Hz waypoints
            dt = dur / n_steps
            for step in range(1, n_steps + 1):
                s = step / n_steps
                alpha = 0.5 * (1.0 - math.cos(math.pi * s))  # S-curve
                pt_xyz = curr_xyz + alpha * (target_xyz - curr_xyz)
                q_pt = solve_vertical_nozzle_ik(pt_xyz[0], pt_xyz[1], pt_xyz[2], q_seed)
                q_seed = q_pt
                t_accum += dt

                jtp = JointTrajectoryPoint()
                jtp.positions = q_pt
                sec = int(t_accum)
                nanosec = int(round((t_accum - sec) * 1e9))
                if nanosec >= 1000000000:
                    sec += 1
                    nanosec -= 1000000000
                jtp.time_from_start = Duration(sec=sec, nanosec=nanosec)
                jt.points.append(jtp)

            curr_xyz = target_xyz

        goal = FollowJointTrajectory.Goal()
        goal.trajectory = jt

        fut = self.traj_cli.send_goal_async(goal)
        t0 = time.time()
        while not fut.done() and (time.time() - t0) < 5.0:
            time.sleep(0.02)
        if not fut.done():
            return False
        gh = fut.result()
        if not gh or not gh.accepted:
            return False

        res_fut = gh.get_result_async()
        t0 = time.time()
        while not res_fut.done() and (time.time() - t0) < (t_accum + 8.0):
            time.sleep(0.03)
        if not res_fut.done():
            return False
        res = res_fut.result()
        return bool(res and res.result.error_code == 0)

    def move_nozzle_to(self, x, y, z, dur=1.6):
        return self.move_cartesian_vertical_segments([(x, y, z, dur)])

    def project_pixel_to_table(self, u, v, img_w, img_h, target_z=0.025):
        """
        Projeta pixel (u, v) da flange_camera (pose=(0.024, 0, 0.020, 0, -pi/2, 0) em link6)
        para o plano z=target_z em mycobot_base_link.
        """
        with self.lock:
            if self.current_joints is None:
                return None
            q = list(self.current_joints)

        T_link6, _ = fk_link6_and_nozzle(q)
        O_cam = (T_link6 @ np.array([0.024, 0.0, 0.020, 1.0]))[:3]
        R_link6 = T_link6[:3, :3]

        hfov = float(self.args.hfov)
        fx = (img_w / 2.0) / math.tan(hfov / 2.0)
        fy = fx
        cx = img_w / 2.0
        cy = img_h / 2.0

        ray_link6 = np.array([(v - cy) / fy, -(u - cx) / fx, 1.0], dtype=np.float64)
        ray_base = R_link6 @ ray_link6
        if abs(ray_base[2]) < 1e-4:
            return None
        s = (target_z - O_cam[2]) / ray_base[2]
        if s <= 0:
            return None
        p = O_cam + s * ray_base
        return float(p[0]), float(p[1]), float(target_z)

    def pick_and_place_can(self, color, x, y):
        z_pick = float(self.args.pick_z)
        z_app = z_pick + 0.070
        z_lift = z_pick + 0.085
        dx, dy, dz = DROP_ZONES[color]

        self.get_logger().info(
            f"=== PICK & PLACE [{color.upper()}] bico vertical no centro ({x:.3f}, {y:.3f}) -> destino ({dx:.3f}, {dy:.3f}) ==="
        )
        # 1. Alinha acima do centro da tampa
        if not self.move_nozzle_to(x, y, z_app, dur=1.5):
            return False
        # 2. Desce reto 100% na vertical ate encostar na tampa
        if not self.move_nozzle_to(x, y, z_pick, dur=1.4):
            return False

        time.sleep(0.25)
        self.set_pump(True)
        time.sleep(0.35)

        # 3. Sobe reto na vertical com a lata presa no bico
        if not self.move_nozzle_to(x, y, z_lift, dur=1.4):
            self.set_pump(False)
            return False
        # 4. Desliza suavemente em altitude constante ate acima da zona da cor
        if not self.move_nozzle_to(dx, dy, z_lift, dur=2.0):
            self.set_pump(False)
            return False
        # 5. Desce reto na vertical pousando a lata na zona da cor
        if not self.move_nozzle_to(dx, dy, dz, dur=1.4):
            self.set_pump(False)
            return False

        time.sleep(0.25)
        self.set_pump(False)
        time.sleep(0.35)

        # 3. Recua reto na vertical liberando a lata depositada
        self.move_cartesian_vertical_segments([
            (dx, dy, z_lift, 1.4),
        ])
        return True

    def run_autonomous(self):
        self.wait_ready()
        processed = 0
        while rclpy.ok():
            found = None
            for (ex, ey, ez) in EXPLORE_XYZ:
                self.get_logger().info(f"[EXPLORE] Varredura Cartesiana com bico e camera verticais ({ex:.2f}, {ey:+.2f}, {ez:.2f})...")
                if not self.move_nozzle_to(ex, ey, ez, dur=1.6):
                    continue
                time.sleep(0.45)
                frame = self.fetch_frame()
                if frame is None:
                    continue
                h, w = frame.shape[:2]
                dets = self.detector.detect(frame)
                self.get_logger().info(f"[VISION] {len(dets)} marcadores detectados: {dets}")
                best = None
                for d in dets:
                    pt = self.project_pixel_to_table(d["cx"], d["cy"], w, h, target_z=self.args.pick_z)
                    if pt is None:
                        continue
                    px, py, _ = pt
                    # Compensa o offset de 3mm em Y do simbolo para acertar o centro exato da tampa
                    py_center = py - 0.003
                    if 0.14 <= px <= 0.24 and abs(py_center) <= 0.11:
                        best = (d["color"], px, py_center)
                        break
                if best is not None:
                    found = best
                    break

            if found is None:
                self.get_logger().info("[DONE] Nenhuma mint can valida restante na area de coleta.")
                break

            color, px, py = found
            if self.pick_and_place_can(color, px, py):
                processed += 1
            else:
                self.set_pump(False)

        # Volta para pose neutra elevada de observacao
        self.move_nozzle_to(0.18, 0.00, 0.130, dur=1.6)
        self.get_logger().info(f"Finalizado! Total de latas organizadas por cor: {processed}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=["sim", "real"], default="sim")
    p.add_argument("--camera-url", default="")
    p.add_argument("--nano-ip", default="192.168.0.62")
    p.add_argument("--yolo-model", default="/root/custom_ws/scripts/best.pt")
    p.add_argument("--conf", type=float, default=0.55)
    p.add_argument("--hfov", type=float, default=1.05)
    p.add_argument("--pick-z", type=float, default=0.025)
    args = p.parse_args()

    if not args.camera_url:
        args.camera_url = (
            "http://127.0.0.1:8081/snapshot.jpg"
            if args.mode == "sim"
            else f"http://{args.nano_ip}:8080/snapshot.jpg"
        )

    rclpy.init()
    node = AutonomousMintPickPlace(args)
    ex = MultiThreadedExecutor(num_threads=4)
    ex.add_node(node)
    t = threading.Thread(target=ex.spin, daemon=True)
    t.start()
    try:
        node.run_autonomous()
    except KeyboardInterrupt:
        pass
    finally:
        os._exit(0)


if __name__ == "__main__":
    main()
