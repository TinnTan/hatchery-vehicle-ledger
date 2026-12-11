import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import socket
import sys
import threading
from time import perf_counter
from urllib.error import URLError
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile
from uuid import uuid4
import webbrowser

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("VEHICLE_LEDGER_DATA", ROOT / "data")).resolve()
DATA.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT / "vendor"))
os.environ["YOLO_CONFIG_DIR"] = str(DATA / "yolo")
os.environ["YOLO_AUTOINSTALL"] = "false"

from flask import Flask, abort, jsonify, request, send_from_directory
from werkzeug.datastructures import FileStorage
from werkzeug.serving import make_server

from detection import Gate, analyze, capture_manifest, inspect_capture, inspect_video

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024
JOBS = DATA / "jobs"
JOBS.mkdir(exist_ok=True)
LOCK = threading.RLock()
WORKER = ThreadPoolExecutor(max_workers=1)
WEIGHTS = ROOT / "assets" / "yolo26n.pt"
DEMO_CONFIG = ROOT / "assets" / "demo.json"
ALLOWED = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}
SHANGHAI = timezone(timedelta(hours=8))


def job_folder(job_id):
    if len(job_id) != 32 or any(ch not in "0123456789abcdef" for ch in job_id):
        abort(404)
    return JOBS / job_id


def read_job(folder):
    file = folder / "job.json"
    if not file.is_file():
        abort(404)
    return json.loads(file.read_text(encoding="utf-8"))


def write_job(folder, job):
    temp = folder / "job.tmp"
    temp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    temp.replace(folder / "job.json")


def change_job(folder, **changes):
    with LOCK:
        job = read_job(folder)
        job.update(changes)
        write_job(folder, job)
        return job


def public_job(job):
    return {key: value for key, value in job.items() if key != "source"}


def create_job(name, source_file=None, demo=None, capture_id=None):
    job_id = uuid4().hex
    folder = job_folder(job_id)
    folder.mkdir()
    contents = {
        "id": job_id, "name": name, "demo": demo is not None, "status": "ready",
        "created": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "points": demo["points"] if demo else [], "progress": 0, "records": [],
    }
    source = ROOT / "assets" / demo["file"] if demo else folder / ("source" + Path(name).suffix.lower())
    try:
        if source_file:
            source_file.save(source)
        contents["source"] = str(source)
        if capture_id:
            contents["capture_id"] = capture_id
        inspect = inspect_capture if capture_id else inspect_video
        contents["duration"] = inspect(source, folder / "preview.jpg")
        if demo:
            contents["credit"] = demo["credit"]
        with LOCK:
            write_job(folder, contents)
    except Exception:
        (folder / "preview.jpg").unlink(missing_ok=True)
        if not demo:
            source.unlink(missing_ok=True)
        folder.rmdir()
        raise
    return contents


def record_time(name, seconds, started_at):
    absolute = None
    if started_at is not None and seconds is not None:
        absolute = (started_at + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    return {name: absolute, f"{name}_seconds": round(seconds, 2) if seconds is not None else None}


def process_job(folder, data, gate, started_at):
    try:
        change_job(folder, status="running")
        start = perf_counter()
        metrics = {}
        visits = analyze(
            Path(data["source"]), WEIGHTS, gate,
            lambda progress, count: change_job(folder, progress=progress, detected=count), metrics,
        )
        records = []
        for index, visit in enumerate(visits, start=1):
            photo = None
            if visit.photo:
                photo = f"vehicle-{index}.jpg"
                (folder / photo).write_bytes(visit.photo)
            records.append({
                "id": index, "kind": visit.kind, "seconds": round(visit.first_time, 2),
                **record_time("arrival", visit.arrival_seconds, started_at),
                **record_time("departure", visit.departure_seconds, started_at),
                "photo": photo,
            })
        metrics["processing_seconds"] = round(perf_counter() - start, 2)
        change_job(folder, status="done", progress=100, records=records, metrics=metrics)
    except Exception as error:
        logging.exception("Vehicle video analysis failed")
        message = str(error) if isinstance(error, ValueError) else "处理失败。请检查录像或重启后再试。"
        change_job(folder, status="failed", error=message)


@app.get("/")
def index():
    return send_from_directory(ROOT / "web", "index.html")


@app.get("/static/<path:filename>")
def static(filename):
    return send_from_directory(ROOT / "web", filename)


@app.get("/api/jobs")
def list_jobs():
    with LOCK:
        jobs = [read_job(file.parent) for file in JOBS.glob("*/job.json")]
    jobs.sort(key=lambda job: job["created"], reverse=True)
    return jsonify([public_job(job) for job in jobs])


@app.get("/api/jobs/<job_id>")
def get_job(job_id):
    with LOCK:
        return jsonify(public_job(read_job(job_folder(job_id))))


@app.get("/api/jobs/<job_id>/photo/<filename>")
def photo(job_id, filename):
    folder = job_folder(job_id)
    if not (filename == "preview.jpg" or filename.startswith("vehicle-") and filename.endswith(".jpg")
            and filename[8:-4].isdigit()):
        abort(404)
    return send_from_directory(folder, filename)


@app.post("/api/jobs")
def upload():
    video = request.files.get("video")
    if not video or not video.filename:
        raise ValueError("请先选择一段录像。")
    name = video.filename.replace("\\", "/").split("/")[-1]
    if Path(name).suffix.lower() not in ALLOWED:
        raise ValueError("请选择 MP4、MOV、AVI、MKV 或 WebM 录像。")
    return jsonify(public_job(create_job(name, source_file=video))), 201


@app.post("/api/demo")
def demo():
    truck = request.args.get("clip") == "truck"
    path = DEMO_CONFIG.with_name("demo-truck.json") if truck else DEMO_CONFIG
    config = json.loads(path.read_text(encoding="utf-8"))
    return jsonify(public_job(create_job("货车样片" if truck else "小客车样片", demo=config))), 201


def queue_analysis(job_id, points, started_at, raw_time=None):
    gate = Gate.from_points(points)
    if raw_time is None and started_at is not None:
        raw_time = started_at.isoformat(timespec="seconds")
    folder = job_folder(job_id)
    with LOCK:
        job = read_job(folder)
        if job["status"] in {"queued", "running", "done"}:
            return jsonify(public_job(job))
        job = change_job(
            folder, status="queued", points=points, progress=0,
            detected=0, start_time=raw_time, error=None,
        )
        WORKER.submit(process_job, folder, job, gate, started_at)
    return jsonify(public_job(job)), 202


@app.post("/api/jobs/<job_id>/analyze")
def start_job(job_id):
    payload = request.get_json()
    raw_time = payload.get("start_time")
    try:
        started_at = datetime.fromisoformat(raw_time).replace(tzinfo=SHANGHAI) if raw_time else None
    except (ValueError, TypeError):
        raise ValueError("请填写有效的录像开始时间。") from None
    return queue_analysis(job_id, payload.get("points"), started_at, raw_time)


@app.post("/api/safari/sample")
def safari_sample():
    if request.remote_addr != "127.0.0.1":
        abort(404)
    config = json.loads(DEMO_CONFIG.with_name("demo-truck.json").read_text(encoding="utf-8"))
    job = create_job("货车样片", demo=config)
    return queue_analysis(job["id"], config["points"], None)


@app.post("/api/safari/capture")
def safari_capture():
    export_url = os.environ.get("SAFARI_CAPTURE_EXPORT")
    if not export_url or request.remote_addr != "127.0.0.1":
        abort(404)
    payload = request.get_json()
    points, capture_id = payload.get("points"), payload.get("capture_id")
    Gate.from_points(points)
    if not isinstance(capture_id, str) or len(capture_id) != 32 or any(c not in "0123456789abcdef" for c in capture_id):
        raise ValueError("这次抓拍已更换，请刷新后重试。")
    try:
        with urlopen(f"{export_url}?id={capture_id}", timeout=12) as response:
            data = response.read(60 * 1024 * 1024 + 1)
    except URLError:
        return jsonify(error="读不到这次抓拍，请确认抓拍已完成。"), 409
    if len(data) > 60 * 1024 * 1024:
        return jsonify(error="这次抓拍太大。"), 413
    try:
        with ZipFile(BytesIO(data)) as archive:
            manifest = capture_manifest(archive)
        started_at = datetime.fromisoformat(manifest["started_at"]).astimezone(SHANGHAI)
    except (BadZipFile, KeyError, TypeError, ValueError):
        raise ValueError("抓拍文件或时间无效。") from None
    with LOCK:
        for path in JOBS.glob("*/job.json"):
            existing = read_job(path.parent)
            if existing.get("capture_id") == capture_id:
                return queue_analysis(existing["id"], points, started_at)
        video = FileStorage(stream=BytesIO(data), filename="现场抓拍.zip")
        job = create_job(video.filename, source_file=video, capture_id=capture_id)
        return queue_analysis(job["id"], points, started_at)


@app.patch("/api/jobs/<job_id>/records/<int:record_id>")
def correct_record(job_id, record_id):
    kind = request.get_json().get("kind")
    if kind not in {"car", "truck", "unknown"}:
        raise ValueError("请选择货车、小客车或待确认。")
    folder = job_folder(job_id)
    with LOCK:
        job = read_job(folder)
        record = next((record for record in job["records"] if record["id"] == record_id), None)
        if record is None:
            abort(404)
        record["kind"] = kind
        write_job(folder, job)
    return jsonify(public_job(job))


@app.errorhandler(ValueError)
def bad_input(error):
    return jsonify(error=str(error)), 400


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error="录像超过 500 MB，请先裁成一小段。"), 413


def start_server():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--lan", action="store_true")
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    port = args.port
    local_url = f"http://127.0.0.1:{port}"
    server = make_server("0.0.0.0" if args.lan else "127.0.0.1", port, app, threaded=True)
    with LOCK:
        for file in JOBS.glob("*/job.json"):
            job = read_job(file.parent)
            if job["status"] in {"queued", "running"}:
                change_job(file.parent, status="failed", error="上次处理已中断，可以重新识别。")
    print(f"\n电脑打开 {local_url}", flush=True)
    if args.lan:
        addresses = sorted(set(socket.gethostbyname_ex(socket.gethostname())[2]))
        lan_addresses = [ip for ip in addresses if ip.startswith(("192.168.", "10.")) or
                         ip.startswith("172.") and 16 <= int(ip.split(".")[1]) <= 31]
        for ip in lan_addresses:
            print(f"同一 Wi-Fi 的手机打开 http://{ip}:{port}", flush=True)
    print("关闭窗口后停止台账服务。\n", flush=True)
    if args.open:
        webbrowser.open(local_url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    start_server()
