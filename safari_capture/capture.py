from collections import Counter
from datetime import datetime
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zipfile import ZipFile

import rclpy
from rclpy.qos import QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import CompressedImage

TOPIC = "/hatchery/camera/jpeg"
QOS = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
CAPTURE_SECONDS = 10
MAX_CAPTURE_BYTES = 56 * 1024 * 1024


class Capture:
    def __init__(self):
        self.lock = threading.Lock()
        self.latest = None
        self.last_frame = 0.0
        self.deadline = 0.0
        self.started = 0.0
        self.started_at = None
        self.capture_id = None
        self.frames = []
        self.bytes = 0
        self.dropped = 0
        self.requests = Counter()
        self.incoming = 0
        self.invalid_jpeg = 0

    def on_frame(self, message):
        frame = bytes(message.data)
        end = frame.rfind(b"\xff\xd9")
        now = time.monotonic()
        with self.lock:
            self.incoming += 1
            if end < 2 or not frame.startswith(b"\xff\xd8"):
                self.invalid_jpeg += 1
                return
            frame = frame[:end + 2]
            self.latest = frame
            self.last_frame = now
            if now < self.deadline:
                if self.bytes + len(frame) <= MAX_CAPTURE_BYTES:
                    self.frames.append((now, frame))
                    self.bytes += len(frame)
                else:
                    self.dropped += 1

    def begin(self):
        now = time.monotonic()
        with self.lock:
            if now - self.last_frame > 2:
                return False
            if now < self.deadline:
                return True
            self.started = now
            self.started_at = datetime.now().astimezone().isoformat()
            self.capture_id = uuid4().hex
            self.deadline = now + CAPTURE_SECONDS
            self.frames.clear()
            self.bytes = self.dropped = 0
            return True

    def status(self):
        now = time.monotonic()
        remaining = max(0, self.deadline - now)
        payload = {
            "online": now - self.last_frame <= 2,
            "seconds_left": round(remaining, 1),
            "count": len(self.frames),
            "captured": bool(self.started) and remaining == 0,
            "buffer_drops": self.dropped,
            "capture_id": self.capture_id,
            "incoming_frames": self.incoming,
            "invalid_jpeg": self.invalid_jpeg,
        }
        if payload["captured"] and len(self.frames) > 1:
            times = [stamp for stamp, _ in self.frames]
            payload["received_fps"] = round((len(times) - 1) / (times[-1] - times[0]), 2)
            payload["max_gap_ms"] = round(1000 * max(b - a for a, b in zip(times, times[1:])), 1)
        return payload


def run_receiver(node, token, port="18765"):
    capture = Capture()
    page = Path(__file__).with_name("index.html").read_bytes()
    prefix = f"/{token}/"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def write_payload(self, code, payload, kind):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            path = parsed.path
            if not path.startswith(prefix):
                self.send_error(404)
                return
            route = path[len(prefix):]
            if not route:
                with capture.lock:
                    capture.requests["page"] += 1
                    agent = self.headers.get("User-Agent", "")
                    if "iPhone" in agent:
                        capture.requests["iphone"] += 1
                self.write_payload(200, page, "text/html; charset=utf-8")
                return
            if route == "export":
                request_id = parse_qs(parsed.query).get("id", [""])[0]
                with capture.lock:
                    ready = request_id == capture.capture_id and time.monotonic() >= capture.deadline and capture.frames
                    frames = tuple(capture.frames) if ready else ()
                    started, started_at = capture.started, capture.started_at
                if not frames:
                    self.send_error(409)
                    return
                output = BytesIO()
                with ZipFile(output, "w") as archive:
                    archive.writestr("frames.json", json.dumps({
                        "started_at": started_at,
                        "offsets": [stamp - started for stamp, _ in frames],
                    }))
                    for i, (_, jpeg) in enumerate(frames):
                        archive.writestr(f"{i}.jpg", jpeg)
                self.write_payload(200, output.getvalue(), "application/zip")
                return
            with capture.lock:
                if route == "state":
                    data = capture.status()
                    data["iphone_page_opens"] = capture.requests["iphone"]
                    payload, content_type = json.dumps(data).encode(), "application/json"
                elif route == "live.jpg":
                    payload, content_type = capture.latest, "image/jpeg"
                elif route.startswith("frame/") and route[6:].isdecimal() and len(route) < 14:
                    index = int(route[6:])
                    payload = capture.frames[index][1] if index < len(capture.frames) else None
                    content_type = "image/jpeg"
                else:
                    payload = None
            if payload is None:
                self.send_error(404)
            else:
                self.write_payload(200, payload, content_type)

        def do_POST(self):
            if self.path != prefix + "capture":
                self.send_error(404)
                return
            if not capture.begin():
                self.write_payload(409, b'{"error":"camera_offline"}', "application/json")
                return
            self.write_payload(202, b"{}", "application/json")

    node.create_subscription(CompressedImage, TOPIC, capture.on_frame, QOS)
    with ThreadingHTTPServer(("127.0.0.1", int(port)), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            rclpy.spin(node)
        finally:
            server.shutdown()


def run_publisher(node, windows_ip, pi_ip):
    remote = (
        "set -e; "
        "v4l2-ctl -d /dev/video0 --set-fmt-video=width=1280,height=720,pixelformat=MJPG "
        "--set-parm=30 --get-fmt-video --get-parm >&2; "
        "exec v4l2-ctl -d /dev/video0 --stream-mmap=4 --stream-poll --stream-to-hdr=-"
    )
    config_path = Path(__file__).with_name("camera.local.json")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        user = config["user"]
        known_hosts = config["known_hosts"]
        identity_file = config["identity_file"]
    except (OSError, ValueError, KeyError) as error:
        raise RuntimeError("Copy camera.example.json to camera.local.json and set the local SSH values.") from error
    ssh = [
        "/mnt/c/Windows/System32/OpenSSH/ssh.exe", "-b", windows_ip,
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=10",
        "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
        "-i", identity_file,
    ]
    if config.get("host_key_alias"):
        ssh.extend(("-o", f"HostKeyAlias={config['host_key_alias']}"))
    ssh.extend((f"{user}@{pi_ip}", remote))
    publisher = node.create_publisher(CompressedImage, TOPIC, QOS)
    with subprocess.Popen(ssh, stdout=subprocess.PIPE) as source:
        try:
            while header := source.stdout.read(8):
                if len(header) != 8 or header[:4] != b"rdhV":
                    raise RuntimeError("Invalid camera frame header")
                length = struct.unpack(">I", header[4:])[0]
                if not 0 < length < 8 * 1024 * 1024:
                    raise RuntimeError(f"Invalid frame size: {length}")
                frame = source.stdout.read(length)
                if len(frame) != length:
                    raise RuntimeError("Incomplete camera frame")
                message = CompressedImage()
                message.header.stamp = node.get_clock().now().to_msg()
                message.format = "jpeg"
                end = frame.rfind(b"\xff\xd9")
                if end < 2 or not frame.startswith(b"\xff\xd8"):
                    continue
                message.data = frame[:end + 2]
                publisher.publish(message)
            raise RuntimeError(f"Camera connection closed, SSH status {source.wait()}")
        finally:
            if source.poll() is None:
                source.terminate()
                source.wait(timeout=5)


if __name__ == "__main__":
    mode, *arguments = sys.argv[1:]
    rclpy.init(args=[])
    node = rclpy.create_node(f"hatchery_{mode}")
    try:
        if mode == "preview":
            run_receiver(node, *arguments)
        else:
            run_publisher(node, *arguments)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
