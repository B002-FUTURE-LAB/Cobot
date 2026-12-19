#!/usr/bin/env python3
"""
gz_host_bridge.py — Ponte nativa Gazebo Harmonic <-> MoveIt2/Visão (Host)
- Subscreve câmera /sim/camera/image_raw -> serve MJPEG em :8081
- Subscreve joint_state do Gazebo -> envia UDP :19872 para sim_moveit_bridge
- Recebe joint commands via UDP :19871 -> publica cmd_pos no Gazebo
- Serve HTTP Micro-Bridge em :8089 (/status, /get_angles, /move_joints, /pump/on, /pump/off)
- Usa um processo separado (multiprocessing) com Node gz.transport13 dedicado (sem subscriptions)
  para chamar /world/mint_lab/set_pose a 50Hz sem deadlock de GIL com callbacks de joint_state!
"""
import json
import math
import multiprocessing as mp
import queue
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs

import cv2
import numpy as np
from gz.transport13 import Node
from gz.msgs10.image_pb2 import Image
from gz.msgs10.model_pb2 import Model
from gz.msgs10.double_pb2 import Double
from gz.msgs10.pose_pb2 import Pose
from gz.msgs10.pose_v_pb2 import Pose_V
from gz.msgs10.boolean_pb2 import Boolean

JOINT_NAMES = [
    "joint2_to_joint1",
    "joint3_to_joint2",
    "joint4_to_joint3",
    "joint5_to_joint4",
    "joint6_to_joint5",
    "joint6output_to_joint6",
]
CAN_MODELS = ["mint_can_blue", "mint_can_red", "mint_can_invalid"]


def _pose_worker_proc(q: mp.Queue):
    """Processo isolado sem subscriptions para chamar set_pose sem deadlock de GIL."""
    node = Node()
    latest = {}
    while True:
        try:
            item = q.get(timeout=0.05)
            if item is None:
                break
            latest[item[0]] = item
            while True:
                try:
                    nxt = q.get_nowait()
                    if nxt is None:
                        return
                    latest[nxt[0]] = nxt
                except queue.Empty:
                    break
            for name, x, y, z in list(latest.values()):
                req = Pose()
                req.name = name
                req.position.x = float(x)
                req.position.y = float(y)
                req.position.z = float(z)
                req.orientation.w = 1.0
                node.request("/world/mint_lab/set_pose", req, Pose, Boolean, 80)
            latest.clear()
        except queue.Empty:
            pass
        except Exception:
            pass


def _rot_x(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[1, 0, 0, 0], [0, c, -s, 0], [0, s, c, 0], [0, 0, 0, 1]])


def _rot_y(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s, 0], [0, 1, 0, 0], [-s, 0, c, 0], [0, 0, 0, 1]])


def _rot_z(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0, 0], [s, c, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])


def _tf(xyz, rpy, q=0.0):
    T = np.eye(4)
    T[:3, 3] = xyz
    T[:3, :3] = (_rot_z(rpy[2]) @ _rot_y(rpy[1]) @ _rot_x(rpy[0]))[:3, :3]
    return T @ _rot_z(q)


def compute_tcp_tf(joints):
    T = np.eye(4)
    T = T @ _tf([0, 0, 0.15756], [0, 0, 0], joints[0])
    T = T @ _tf([0, 0, -0.001], [0, 1.5708, -1.5708], joints[1])
    T = T @ _tf([-0.1104, 0, 0], [0, 0, 0], joints[2])
    T = T @ _tf([-0.096, 0, 0.06462], [0, 0, -1.5708], joints[3])
    T = T @ _tf([0, -0.07318, 0], [1.5708, -1.5708, 0], joints[4])
    T_link6 = T @ _tf([0, 0.0456, 0], [-1.5708, 0, 0], joints[5])
    # Ponta exata do bico sanfonado da pump (+Z de link6, 106.2mm)
    return T_link6 @ _tf([0.0, -0.002, 0.1062], [0, 0, 0])


def compute_tcp_xyz(joints):
    return compute_tcp_tf(joints)[:3, 3]


class GzState:
    def __init__(self, pose_q: mp.Queue):
        self.lock = threading.Lock()
        self.pose_q = pose_q
        self.joints = [0.0] * 6
        self.target_joints = [0.0] * 6
        self.latest_jpeg = None
        self.can_poses = {
            "mint_can_blue": [0.18, -0.065, 0.001],
            "mint_can_red": [0.18, 0.065, 0.001],
            "mint_can_invalid": [0.225, 0.0, 0.001],
        }
        self.pump_active = False
        self.attached_can = None
        self.gz_node = Node()
        self.cmd_pubs = {}
        for j in JOINT_NAMES:
            topic = f"/model/mycobot_280_jn/joint/{j}/0/cmd_pos"
            self.cmd_pubs[j] = self.gz_node.advertise(topic, Double)

        self.gz_node.subscribe(Image, "/sim/camera/image_raw", self._on_image)
        self.gz_node.subscribe(Model, "/world/mint_lab/model/mycobot_280_jn/joint_state", self._on_joint_state)
        self.gz_node.subscribe(Pose_V, "/world/mint_lab/dynamic_pose/info", self._on_poses)

        self.udp_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def _on_image(self, msg: Image):
        if msg.width <= 0 or msg.height <= 0 or not msg.data:
            return
        arr = np.frombuffer(msg.data, dtype=np.uint8).reshape((msg.height, msg.width, 3))
        bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
        ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if ok:
            with self.lock:
                self.latest_jpeg = buf.tobytes()

    def _on_joint_state(self, msg: Model):
        jmap = {}
        for j in msg.joint:
            if j.axis1:
                jmap[j.name] = float(j.axis1.position)
        if all(n in jmap for n in JOINT_NAMES):
            vals = [jmap[n] for n in JOINT_NAMES]
            with self.lock:
                self.joints = vals
            payload = json.dumps({"joints": vals, "ts": time.time()}).encode()
            try:
                self.udp_tx.sendto(payload, ("127.0.0.1", 19872))
            except Exception:
                pass

    def _on_poses(self, msg: Pose_V):
        with self.lock:
            for p in msg.pose:
                if p.name in CAN_MODELS and p.name != self.attached_can:
                    self.can_poses[p.name] = [p.position.x, p.position.y, p.position.z]

    def send_joints(self, target):
        with self.lock:
            self.target_joints = [float(v) for v in target[:6]]
        for name, val in zip(JOINT_NAMES, target[:6]):
            d = Double()
            d.data = float(val)
            self.cmd_pubs[name].publish(d)

    def set_can_pose(self, name, x, y, z):
        with self.lock:
            self.can_poses[name] = [float(x), float(y), float(z)]
        try:
            self.pose_q.put_nowait((name, float(x), float(y), float(z)))
        except Exception:
            pass

    def pump_on(self):
        with self.lock:
            self.pump_active = True
            tcp = compute_tcp_xyz(self.joints)
            best_name = None
            best_dist = 0.045
            for cname, cpos in self.can_poses.items():
                dx = cpos[0] - tcp[0]
                dy = cpos[1] - tcp[1]
                dz = (cpos[2] + 0.024) - tcp[2]
                dist = math.sqrt(dx * dx + dy * dy + dz * dz)
                if dist < best_dist:
                    best_dist = dist
                    best_name = cname
            self.attached_can = best_name
            print(f"[PUMP ON] TCP={np.round(tcp,3)} attached={best_name} (dist={best_dist:.3f})")
        return best_name

    def pump_off(self):
        with self.lock:
            cname = self.attached_can
            self.pump_active = False
            self.attached_can = None
            tcp = compute_tcp_xyz(self.joints)
            cpos = list(self.can_poses.get(cname, [tcp[0], tcp[1], 0.001])) if cname else None
        if cname and cpos:
            for _ in range(3):
                self.set_can_pose(cname, cpos[0], cpos[1], 0.001)
                time.sleep(0.02)
        print(f"[PUMP OFF] released={cname} at {np.round(cpos[:2], 4) if cpos else None}")

    def attach_loop(self):
        while True:
            with self.lock:
                active = self.pump_active
                cname = self.attached_can
                tcp = compute_tcp_xyz(self.joints) if active and cname else None
                unattached_floating = [
                    (k, list(v))
                    for k, v in self.can_poses.items()
                    if (not active or k != cname) and v[2] > 0.002
                ]
            if active and cname and tcp is not None:
                self.set_can_pose(cname, tcp[0], tcp[1], max(0.001, tcp[2] - 0.024))
            for k, v in unattached_floating:
                self.set_can_pose(k, v[0], v[1], 0.001)
            time.sleep(0.02)


STATE = None


class ThreadingHTTP(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class CameraHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/snapshot.jpg"):
            with STATE.lock:
                jpg = STATE.latest_jpeg
            if not jpg:
                self.send_error(503, "No camera frame yet")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpg)))
            self.end_headers()
            self.wfile.write(jpg)
        elif self.path.startswith("/stream.mjpg"):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            try:
                while True:
                    with STATE.lock:
                        jpg = STATE.latest_jpeg
                    if jpg:
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n")
                        self.wfile.write(f"Content-Length: {len(jpg)}\r\n\r\n".encode())
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                    time.sleep(0.066)
            except Exception:
                pass
        else:
            self.send_error(404)


class MicroBridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/status":
            with STATE.lock:
                self._json(200, {
                    "success": True,
                    "sim": True,
                    "pump_active": STATE.pump_active,
                    "attached_can": STATE.attached_can,
                    "joints": STATE.joints,
                    "can_poses": STATE.can_poses,
                })
        elif parsed.path == "/get_angles":
            with STATE.lock:
                degs = [round(math.degrees(r), 2) for r in STATE.joints]
            self._json(200, {"success": True, "angles": degs})
        elif parsed.path == "/move_joints":
            qs = parse_qs(parsed.query)
            vals = [float(x) for x in qs.get("angles", ["0,0,0,0,0,0"])[0].split(",")]
            rads = [math.radians(v) for v in vals[:6]]
            STATE.send_joints(rads)
            self._json(200, {"success": True})
        elif parsed.path == "/pump/on":
            att = STATE.pump_on()
            self._json(200, {"success": True, "pump": "on", "attached": att})
        elif parsed.path == "/pump/off":
            STATE.pump_off()
            self._json(200, {"success": True, "pump": "off"})
        else:
            self._json(404, {"success": False})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/pump/on":
            att = STATE.pump_on()
            self._json(200, {"success": True, "pump": "on", "attached": att})
        elif parsed.path == "/pump/off":
            STATE.pump_off()
            self._json(200, {"success": True, "pump": "off"})
        elif parsed.path == "/move_joints":
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode()) if n > 0 else {}
            if "joints" in body:
                STATE.send_joints([float(v) for v in body["joints"][:6]])
            elif "angles" in body:
                STATE.send_joints([math.radians(float(v)) for v in body["angles"][:6]])
            self._json(200, {"success": True})
        else:
            self.do_GET()


def udp_rx_loop():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 19871))
    while True:
        try:
            data, _ = sock.recvfrom(4096)
            msg = json.loads(data.decode())
            if "joints" in msg and len(msg["joints"]) >= 6:
                STATE.send_joints(msg["joints"])
        except Exception:
            pass


def main():
    global STATE
    pose_q = mp.Queue(maxsize=256)
    worker = mp.Process(target=_pose_worker_proc, args=(pose_q,), daemon=True)
    worker.start()

    STATE = GzState(pose_q)
    threading.Thread(target=udp_rx_loop, daemon=True).start()
    threading.Thread(target=STATE.attach_loop, daemon=True).start()
    threading.Thread(target=ThreadingHTTP(("0.0.0.0", 8081), CameraHandler).serve_forever, daemon=True).start()
    print("[gz_host_bridge] Camera MJPEG :8081 | Micro-Bridge :8089 | UDP RX :19871 -> TX :19872 (Isolated Pose Worker)")
    ThreadingHTTP(("0.0.0.0", 8089), MicroBridgeHandler).serve_forever()


if __name__ == "__main__":
    main()
