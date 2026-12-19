#!/usr/bin/env python3
"""
sim_moveit_bridge.py — Roda no container mycobot_ros2 (Galactic, ROS_DOMAIN_ID=43).
Conecta MoveIt 2 (FollowJointTrajectory + /joint_states + /pump_on + /pump_off)
ao gz_host_bridge.py (UDP 19871/19872 + HTTP 8089) sem tocar no mycobot_bridge real.
"""
import json
import socket
import threading
import time
import urllib.request

import rclpy
from rclpy.node import Node
from rclpy.action import ActionServer
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from sensor_msgs.msg import JointState
from control_msgs.action import FollowJointTrajectory
from std_srvs.srv import Trigger

JOINT_NAMES = [
    "joint2_to_joint1",
    "joint3_to_joint2",
    "joint4_to_joint3",
    "joint5_to_joint4",
    "joint6_to_joint5",
    "joint6output_to_joint6",
]


class SimMoveItBridge(Node):
    def __init__(self):
        super().__init__("sim_moveit_bridge")
        self.lock = threading.Lock()
        self.current_joints = [0.0] * 6
        self.udp_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        self.js_pub = self.create_publisher(JointState, "/joint_states", 10)
        self.create_subscription(JointState, "/joint_states_commands", self._cmd_cb, 10)

        self._action_cb_group = ReentrantCallbackGroup()
        self._action_server = ActionServer(
            self,
            FollowJointTrajectory,
            "/mycobot_arm_controller/follow_joint_trajectory",
            self._execute_traj_cb,
            callback_group=self._action_cb_group,
        )

        self.create_service(Trigger, "/pump_on", self._pump_on_cb)
        self.create_service(Trigger, "/pump_off", self._pump_off_cb)

        threading.Thread(target=self._udp_rx_loop, daemon=True).start()
        self.create_timer(0.025, self._pub_js)
        self.get_logger().info("sim_moveit_bridge ativo (UDP 19871/19872, HTTP :8089)")

    def _udp_rx_loop(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("0.0.0.0", 19872))
        limits = [2.93, 2.44, 2.61, 2.61, 2.70, 3.13]
        while rclpy.ok():
            try:
                data, _ = sock.recvfrom(4096)
                msg = json.loads(data.decode())
                if "joints" in msg and len(msg["joints"]) >= 6:
                    with self.lock:
                        self.current_joints = [
                            max(-l, min(l, float(v)))
                            for v, l in zip(msg["joints"][:6], limits)
                        ]
            except Exception:
                pass

    def _pub_js(self):
        msg = JointState()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.name = list(JOINT_NAMES)
        with self.lock:
            msg.position = list(self.current_joints)
        self.js_pub.publish(msg)

    def _send_target(self, joints):
        payload = json.dumps({"joints": [float(v) for v in joints[:6]]}).encode()
        self.udp_tx.sendto(payload, ("127.0.0.1", 19871))

    def _cmd_cb(self, msg: JointState):
        if len(msg.position) >= 6:
            idx = {n: i for i, n in enumerate(msg.name)}
            if all(n in idx for n in JOINT_NAMES):
                self._send_target([msg.position[idx[n]] for n in JOINT_NAMES])

    def _execute_traj_cb(self, goal_handle):
        traj = goal_handle.request.trajectory
        idx = {n: i for i, n in enumerate(traj.joint_names)}
        if not all(n in idx for n in JOINT_NAMES) or not traj.points:
            goal_handle.abort()
            res = FollowJointTrajectory.Result()
            res.error_code = -1
            return res

        waypoints = []
        for pt in traj.points:
            t_pt = pt.time_from_start.sec + pt.time_from_start.nanosec * 1e-9
            waypoints.append((t_pt, [float(pt.positions[idx[n]]) for n in JOINT_NAMES]))

        with self.lock:
            start_q = list(self.current_joints)

        if waypoints:
            max_delta = max(abs(a - b) for a, b in zip(start_q, waypoints[-1][1]))
            min_dur = max(0.6, max_delta / 1.1)
            orig_dur = max(0.05, waypoints[-1][0])
            scale = max(1.0, min_dur / orig_dur) if orig_dur < min_dur else 1.0
            waypoints = [(t * scale, q) for t, q in waypoints]

            total_dur = waypoints[-1][0]
            t_start = time.monotonic()
            idx_wp = 0
            while True:
                t_el = time.monotonic() - t_start
                if t_el >= total_dur:
                    break
                while idx_wp < len(waypoints) - 1 and waypoints[idx_wp][0] < t_el:
                    idx_wp += 1
                t1, q1 = waypoints[idx_wp]
                t0 = waypoints[idx_wp - 1][0] if idx_wp > 0 else 0.0
                q0 = waypoints[idx_wp - 1][1] if idx_wp > 0 else start_q
                alpha = (t_el - t0) / max(1e-4, t1 - t0)
                alpha = max(0.0, min(1.0, alpha))
                interp = [a + alpha * (b - a) for a, b in zip(q0, q1)]
                self._send_target(interp)
                time.sleep(0.018)

        target = waypoints[-1][1] if waypoints else start_q
        self._send_target(target)

        deadline = time.monotonic() + 0.8
        while time.monotonic() < deadline:
            with self.lock:
                err = max(abs(a - b) for a, b in zip(self.current_joints, target))
            if err < 0.025:
                break
            time.sleep(0.02)

        goal_handle.succeed()
        res = FollowJointTrajectory.Result()
        res.error_code = 0
        return res

    def _pump_http(self, path):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:8089{path}", method="POST")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                return resp.status == 200, resp.read().decode()
        except Exception as e:
            return False, str(e)

    def _pump_on_cb(self, request, response):
        ok, msg = self._pump_http("/pump/on")
        response.success = ok
        response.message = msg
        return response

    def _pump_off_cb(self, request, response):
        ok, msg = self._pump_http("/pump/off")
        response.success = ok
        response.message = msg
        return response


def main():
    rclpy.init()
    node = SimMoveItBridge()
    ex = MultiThreadedExecutor(num_threads=4)
    ex.add_node(node)
    try:
        ex.spin()
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
