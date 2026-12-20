#!/usr/bin/env python3
# ============================================================
# cam_yolo_test.py — teste da câmera do cobot + modelo YOLO
#
# Roda NO NOTEBOOK (fora do docker): abre a câmera USB, roda o
# best.pt em cada frame e mostra a janela anotada com as
# detecções (classe + confiança + centro em pixels).
#
# Uso normal: ./RUN_CAMERA_TEST.sh  (instala tudo sozinho)
# Direto:     python3 cam_yolo_test.py --camera 0 --conf 0.5
#
# Teclas: q = sair | s = salvar frame em /tmp/cam_yolo_*.jpg
# ============================================================
import argparse
import os
import sys
import time
import threading
import cv2
from ultralytics import YOLO

# Importa rclpy para integração ROS 2 (com adição automática do site-packages do ROS 2 Jazzy)
try:
    import sys
    ros_jazzy_path = "/opt/ros/jazzy/lib/python3.12/site-packages"
    if os.path.exists(ros_jazzy_path) and ros_jazzy_path not in sys.path:
        sys.path.append(ros_jazzy_path)
    import rclpy
    from rclpy.node import Node
    from rclpy.qos import QoSProfile, ReliabilityPolicy, HistoryPolicy
    from std_msgs.msg import String
    HAS_RCLPY = True
except Exception as e:
    HAS_RCLPY = False
    print(f"[WARN] rclpy não carregado ({e}). O script continuará no modo autônomo sem publicação DDS.")

# Tenta otimizar CUDA no topo do arquivo se disponível
try:
    import torch
    if torch.cuda.is_available():
        torch.backends.cudnn.benchmark = True
        print("CUDA disponível — PyTorch CUDNN benchmark ativado")
except ImportError:
    pass

os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "timeout;2000000|rw_timeout;2000000"

DEFAULT_MODEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "best.pt")


def delivery_for(label):
    l = label.lower()
    if l.startswith("tin_valid_red"):
        return "→ delivery_red"
    if l.startswith("tin_valid_blue"):
        return "→ delivery_blue"
    if l == "tin_invalid":
        return "→ IGNORAR (lata inválida)"
    return "→ classe não usada pelo pick&place"


class ThreadedVideoCapture:
    def __init__(self, source):
        self.source = source
        self.cap = cv2.VideoCapture(self.source)
        self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self.ret = False
        self.frame = None
        self.running = True
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._reader)
        self.thread.daemon = True
        self.thread.start()

    def _reader(self):
        consecutive_fails = 0
        while self.running:
            ret, frame = self.cap.read()
            if not ret or frame is None:
                consecutive_fails += 1
                if consecutive_fails > 15:
                    try:
                        self.cap.release()
                        time.sleep(0.2)
                        self.cap = cv2.VideoCapture(self.source)
                        self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                    except Exception:
                        pass
                    consecutive_fails = 0
                time.sleep(0.02)
                continue
            
            consecutive_fails = 0
            with self.lock:
                self.ret = ret
                self.frame = frame

    def read(self):
        with self.lock:
            if self.frame is None:
                return False, None
            return self.ret, self.frame.copy()

    def isOpened(self):
        return self.cap.isOpened()

    def release(self):
        self.running = False
        if self.thread.is_alive():
            self.thread.join(timeout=1.0)
        self.cap.release()


class AsyncYOLOInference:
    def __init__(self, model_path, conf_threshold):
        self.model = YOLO(model_path)
        self.conf = conf_threshold
        self.frame = None
        self.results = None
        self.lock = threading.Lock()
        self.running = True
        self.new_frame_event = threading.Event()
        
        # Warmup do modelo no inicializador para eliminar delay da 1ª detecção
        try:
            dummy_frame = np.zeros((480, 640, 3), dtype=np.uint8)
            self.model.predict(dummy_frame, conf=0.10, verbose=False, imgsz=640)
        except Exception:
            pass

        self.thread = threading.Thread(target=self._inference_loop)
        self.thread.daemon = True
        self.thread.start()

    def update_frame(self, frame):
        with self.lock:
            self.frame = frame.copy()
        self.new_frame_event.set()

    def _inference_loop(self):
        while self.running:
            if not self.new_frame_event.wait(timeout=0.1):
                continue
            
            self.new_frame_event.clear()
            
            with self.lock:
                if self.frame is None:
                    continue
                frame_to_process = self.frame.copy()
            
            res = self.model.predict(frame_to_process, conf=self.conf, verbose=False, imgsz=640)[0]
            
            with self.lock:
                self.results = res
            time.sleep(0.01) # Pausa suave para economizar CPU sem perder FPS ao vivo

    def get_latest_results(self):
        with self.lock:
            return self.results

    def stop(self):
        self.running = False
        self.new_frame_event.set() # acorda a thread se estiver esperando
        self.thread.join(timeout=1.0)


def draw_predictions(frame, results, model_names):
    if results is None or results.boxes is None:
        return frame
    
    annotated_frame = frame.copy()
    for box in results.boxes:
        x1, y1, x2, y2 = (int(v) for v in box.xyxy[0])
        cls_id = int(box.cls[0])
        cls_name = model_names[cls_id]
        conf = float(box.conf[0])
        
        # Cor baseada na classe (BGR)
        if "red" in cls_name.lower():
            color = (0, 0, 255)  # Vermelho
        elif "blue" in cls_name.lower():
            color = (255, 0, 0)  # Azul
        else:
            color = (0, 255, 0)  # Verde / Outros
            
        cv2.rectangle(annotated_frame, (x1, y1), (x2, y2), color, 2)
        label = f"{cls_name} {conf:.2f}"
        cv2.putText(annotated_frame, label, (x1, max(y1 - 10, 10)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
                    
    return annotated_frame


def main():
    ap = argparse.ArgumentParser(description="Teste câmera + YOLO (best.pt) - Async 30 FPS")
    ap.add_argument("--camera", type=int, default=0, help="índice da câmera local (/dev/videoN)")
    ap.add_argument("--url", default=None,
                    help="URL de stream MJPEG (ex.: câmera no Nano via RUN_NANO_CAMERA.sh)")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="caminho do .pt")
    ap.add_argument("--conf", type=float, default=0.5, help="confiança mínima")
    ap.add_argument("--conf-file", default=None,
                    help="arquivo com a confiança mínima, relido durante a execução")
    ap.add_argument("--headless", action="store_true", help="Desativa a exibição da janela do OpenCV (modo headless)")
    args = ap.parse_args()

    # Inicializa ROS 2 se disponível
    pub_product = None
    ros_node = None
    if HAS_RCLPY:
        try:
            if not rclpy.ok():
                rclpy.init()
            ros_node = Node("camera_yolo_vision")
            pub_product = ros_node.create_publisher(String, "/product_class", 10)
            print("✓ Inicializado ROS 2 Publisher no topico /product_class (QoS: 10)")
        except Exception as e:
            print(f"[WARN] Falha ao inicializar nó ROS 2 em cam_yolo_test.py: {e}")

    print(f"Carregando modelo YOLO: {args.model}")
    yolo_async = AsyncYOLOInference(args.model, args.conf)
    print(f"Classes do modelo: {yolo_async.model.names}")

    source = args.url if args.url else args.camera
    print(f"Abrindo fonte de vídeo com ThreadedVideoCapture: {source}")
    cap = ThreadedVideoCapture(source)
    if not cap.isOpened():
        yolo_async.stop()
        if args.url:
            raise SystemExit(
                f"ERRO: não abriu o stream {args.url}. O servidor está no ar? "
                f"(./RUN_NANO_CAMERA.sh status)")
        raise SystemExit(
            f"ERRO: não abriu /dev/video{args.camera}. A câmera está plugada "
            f"no USB do NOTEBOOK? (ls /dev/video*) — se ela está no COBOT, "
            f"use: ./RUN_NANO_CAMERA.sh start && ./RUN_CAMERA_TEST.sh --nano")

    print("Câmera aberta. q = sair | s = salvar frame")
    last_print = 0.0
    last_conf_check = 0.0
    
    # Loop de Exibição / Rendering a ~30 FPS
    while True:
        t0 = time.time()
        ok, frame = cap.read()
        if not ok or frame is None:
            time.sleep(0.02)
            continue

        # Confiança mínima ajustável pelo painel com o processo rodando
        if args.conf_file and t0 - last_conf_check > 0.2:
            last_conf_check = t0
            try:
                with open(args.conf_file) as f_conf:
                    yolo_async.conf = max(0.10, min(0.99, float(f_conf.read())))
            except (OSError, ValueError):
                pass

        # Atualiza o frame da thread de inferência
        yolo_async.update_frame(frame)
        
        # Recupera as últimas detecções conhecidas (sem bloquear)
        res = yolo_async.get_latest_results()
        
        # Desenha as detecções sobre o frame fresco atual
        annotated = draw_predictions(frame, res, yolo_async.model.names)

        # Imprime detecções no terminal e publica no ROS 2
        now = time.time()
        valid_boxes = []
        if res is not None and res.boxes is not None and len(res.boxes) > 0:
            for b in res.boxes:
                x1, y1, x2, y2 = (float(v) for v in b.xyxy[0])
                cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
                conf = float(b.conf[0])
                if conf < yolo_async.conf:  # resultado anterior à mudança de confiança
                    continue
                # Filtra ruídos de borda extrema (fora da mesa do robô x < 70 ou x > 570) quando a confiança é baixa
                if conf < 0.50 and (cx < 70 or cx > 570 or cy < 40 or cy > 440):
                    continue
                valid_boxes.append((conf, b, cx, cy))

        if len(valid_boxes) > 0:
            should_print = now - last_print > 0.5
            if should_print:
                last_print = now
            
            # Ordena as caixas válidas por maior confiança
            valid_boxes.sort(key=lambda item: item[0], reverse=True)
            best_conf, best_box, cx, cy = valid_boxes[0]
            cls = yolo_async.model.names[int(best_box.cls[0])]
            
            # Publicação ROS 2 instantânea sem throttling
            if HAS_RCLPY and pub_product is not None and rclpy.ok():
                try:
                    msg = String()
                    msg.data = f"{cls} {best_conf:.2f}"
                    pub_product.publish(msg)
                    rclpy.spin_once(ros_node, timeout_sec=0.0)
                    if should_print:
                        print(f"[ROS2 PUB] /product_class: {cls} {best_conf:.2f}")
                except Exception as pub_err:
                    print(f"[WARN] Erro ao publicar no ROS 2: {pub_err}")

            # Grava estado em arquivo JSON atomicamente em cada quadro detectado
            last_valid_detection_time = now
            try:
                import json
                tmp_json_path = "/tmp/last_yolo_detection.json.tmp"
                with open(tmp_json_path, "w") as f_json:
                    json.dump({
                        "class": cls, "confidence": float(best_conf), "timestamp": now,
                        "box": [round(float(v), 1) for v in best_box.xyxy[0]],
                        "frame": [int(frame.shape[1]), int(frame.shape[0])],
                    }, f_json)
                os.replace(tmp_json_path, "/tmp/last_yolo_detection.json")
            except Exception:
                pass

            if should_print:
                print(f"  {cls:20s} conf={best_conf:.2f} centro=({cx:.0f},{cy:.0f})px  {delivery_for(cls)}")
        else:
            # Sem detecções válidas no frame atual -> remove o arquivo JSON apenas se o tempo sem detecção exceder 2.5s
            if 'last_valid_detection_time' not in locals() or (now - last_valid_detection_time > 2.5):
                try:
                    if os.path.exists("/tmp/last_yolo_detection.json"):
                        os.remove("/tmp/last_yolo_detection.json")
                except Exception:
                    pass

                if HAS_RCLPY and pub_product is not None and rclpy.ok():
                    try:
                        msg = String()
                        msg.data = "none 0.00"
                        pub_product.publish(msg)
                        rclpy.spin_once(ros_node, timeout_sec=0.0)
                    except Exception:
                        pass

        if not args.headless:
            try:
                cv2.imshow("Cobot camera + YOLO Async (q sai, s salva)", annotated)
                elapsed = time.time() - t0
                delay = max(int((0.033 - elapsed) * 1000), 1)
                k = cv2.waitKey(delay) & 0xFF
                if k == ord("q"):
                    break
                if k == ord("s"):
                    path = f"/tmp/cam_yolo_{int(now)}.jpg"
                    cv2.imwrite(path, annotated)
                    print(f"Frame salvo: {path}")
            except Exception as e:
                print(f"Erro ao renderizar janela GUI: {e}. Mudando para modo headless...")
                args.headless = True
                
        if args.headless:
            elapsed = time.time() - t0
            sleep_time = max(0.033 - elapsed, 0.001)
            time.sleep(sleep_time)

    cap.release()
    yolo_async.stop()
    if not args.headless:
        try:
            cv2.destroyAllWindows()
        except Exception:
            pass


if __name__ == "__main__":
    main()
