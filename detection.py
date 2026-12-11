from collections import Counter, deque
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
from zipfile import ZipFile

import numpy as np

import cv2


VEHICLE_CLASSES = {2: "car", 7: "truck"}
TRACK_CLASSES = [2, 5, 7]  # Retain buses as an undecided vehicle.
SAMPLE_RATE = 12


@dataclass(frozen=True)
class Gate:
    start: tuple[float, float]
    end: tuple[float, float]
    inside: tuple[float, float]

    def distance(self, point):
        dx, dy = self.end[0] - self.start[0], self.end[1] - self.start[1]
        return (dx * (point[1] - self.start[1]) - dy * (point[0] - self.start[0])) / math.hypot(dx, dy)

    def coordinates(self, point):
        direction = 1 if self.distance(self.inside) > 0 else -1
        dx, dy = self.end[0] - self.start[0], self.end[1] - self.start[1]
        along = ((point[0] - self.start[0]) * dx + (point[1] - self.start[1]) * dy) / (dx * dx + dy * dy)
        return self.distance(point) * direction, along

    @classmethod
    def from_points(cls, points):
        if not isinstance(points, list) or len(points) != 3:
            raise ValueError("请标记入口线两端和场内位置。")
        if any(not isinstance(p, list) or len(p) != 2 or any(
            type(n) not in (int, float) or not 0 <= n <= 1 for n in p
        ) for p in points):
            raise ValueError("入口标记应在画面范围内。")
        gate = cls(*(tuple(point) for point in points))
        if math.dist(gate.start, gate.end) < 0.045:
            raise ValueError("入口线太短，请把两端拉开。")
        if abs(gate.distance(gate.inside)) < 0.025:
            raise ValueError("场内标记离入口线太近，请点在线内侧更远一些。")
        return gate


@dataclass
class Visit:
    arrival_seconds: float | None = None
    departure_seconds: float | None = None
    scores: Counter = field(default_factory=Counter)
    best_quality: float = -1
    photo: bytes | None = None

    def add(self, observation):
        if observation is None:
            return
        kind, confidence, quality, photo = observation
        self.scores[kind] += confidence
        if photo and quality > self.best_quality:
            self.best_quality, self.photo = quality, photo

    @property
    def first_time(self):
        return self.arrival_seconds if self.arrival_seconds is not None else self.departure_seconds

    @property
    def kind(self):
        if not self.scores:
            return "unknown"
        kind, score = self.scores.most_common(1)[0]
        if score < 0.50 or score / self.scores.total() < 0.70:
            return "unknown"
        return kind


@dataclass
class Track:
    history: deque = field(default_factory=lambda: deque(maxlen=SAMPLE_RATE))
    confirmed: tuple[float, float, float] | None = None
    candidate: tuple[float, float, float] | None = None
    current_visit: Visit | None = None
    photo_visit: Visit | None = None
    photo_until: float = 0
    last_seen: float = 0

    def update(self, distance, along, seconds, observation):
        if seconds - self.last_seen > 0.8:
            self.confirmed = self.candidate = None
            self.current_visit = self.photo_visit = None
            self.history.clear()
        self.last_seen = seconds
        self.history.append(observation)

        if abs(distance) <= 0.008:
            self.add_photo_observation(seconds, observation)
            return None

        point = distance, along, seconds
        if self.confirmed is not None and distance * self.confirmed[0] > 0:
            self.candidate = None
            self.confirmed = point
            self.add_photo_observation(seconds, observation)
            return None
        if self.candidate is None or distance * self.candidate[0] < 0:
            self.candidate = point
            self.add_photo_observation(seconds, observation)
            return None

        previous, current = self.confirmed, self.candidate
        self.confirmed, self.candidate = point, None
        if previous is None:
            return None
        ratio = -previous[0] / (current[0] - previous[0])
        crossing = previous[1] + ratio * (current[1] - previous[1])
        if not 0 <= crossing <= 1:
            self.current_visit = None
            return None

        crossing_time = previous[2] + ratio * (current[2] - previous[2])
        if distance > 0:
            visit = Visit(arrival_seconds=crossing_time)
            self.current_visit = visit
            new_visit = visit
        else:
            new_visit = None if self.current_visit is not None else Visit()
            visit = self.current_visit if self.current_visit is not None else new_visit
            visit.departure_seconds = crossing_time
            self.current_visit = None

        for candidate in self.history:
            visit.add(candidate)
        self.photo_visit, self.photo_until = visit, crossing_time + 0.9
        return new_visit

    def add_photo_observation(self, seconds, observation):
        if self.photo_visit is not None and seconds <= self.photo_until:
            self.photo_visit.add(observation)


def inspect_video(source: Path, preview: Path):
    capture = cv2.VideoCapture(str(source))
    try:
        ok, frame = capture.read()
        fps = capture.get(cv2.CAP_PROP_FPS)
        count = capture.get(cv2.CAP_PROP_FRAME_COUNT)
        if not ok or not math.isfinite(fps) or fps <= 0:
            raise ValueError("读不到录像。请从监控导出 MP4、MOV、AVI、MKV 或 WebM 后重试。")
        if frame.shape[1] > 1280:
            frame = cv2.resize(frame, (1280, round(frame.shape[0] * 1280 / frame.shape[1])))
        write_jpeg(preview, frame)
        return round(count / fps, 2) if math.isfinite(count) and count > 0 else None
    finally:
        capture.release()


def write_jpeg(path, frame):
    ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        raise ValueError("车辆照片生成失败。")
    path.write_bytes(encoded.tobytes())


def photo_candidate(frame, box, class_id, confidence, near_gate):
    kind = VEHICLE_CLASSES.get(class_id, "unknown")
    if not near_gate:
        return kind, confidence, 0, None
    height, width = frame.shape[:2]
    x0, y0, x1, y1 = map(int, box)
    px, py = max(4, (x1 - x0) // 9), max(4, (y1 - y0) // 9)
    crop = frame[max(0, y0 - py):min(height, y1 + py), max(0, x0 - px):min(width, x1 + px)]
    if crop.size == 0:
        return kind, confidence, 0, None
    if crop.shape[1] > 720:
        crop = cv2.resize(crop, (720, max(1, round(crop.shape[0] * 720 / crop.shape[1]))))
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    sharpness = min(cv2.Laplacian(gray, cv2.CV_32F).var() / 400.0, 1)
    quality = confidence * (0.65 + 0.35 * sharpness) * math.sqrt(crop.shape[0] * crop.shape[1])
    ok, encoded = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return kind, confidence, quality, encoded.tobytes() if ok else None


def capture_manifest(archive):
    try:
        manifest = json.loads(archive.read("frames.json"))
        offsets = manifest["offsets"]
        if not isinstance(offsets, list) or not 1 <= len(offsets) <= 1200:
            raise ValueError
        if not all(type(t) in (float, int) and 0 <= t <= 11 for t in offsets):
            raise ValueError
        if any(b <= a for a, b in zip(offsets, offsets[1:])):
            raise ValueError
        return manifest
    except (KeyError, TypeError, ValueError):
        raise ValueError("抓拍时间表无效。") from None


def read_capture_jpeg(archive, index):
    try:
        data = archive.read(f"{index}.jpg")
    except KeyError:
        raise ValueError("抓拍缺少画面。") from None
    return cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)


def inspect_capture(source, preview):
    with ZipFile(source) as archive:
        manifest = capture_manifest(archive)
        frame = read_capture_jpeg(archive, 0)
        if frame is None:
            raise ValueError("读不到抓拍画面。")
        write_jpeg(preview, frame)
        return round(manifest["offsets"][-1], 2)


def capture_frames(source, metrics):
    with ZipFile(source) as archive:
        offsets = capture_manifest(archive)["offsets"]
        span = offsets[-1] - offsets[0]
        fps = (len(offsets) - 1) / span if span else None
        metrics.update(input_frames=len(offsets), input_fps=round(fps, 2) if fps else None)
        stride = max(1, round(fps / SAMPLE_RATE)) if fps else 1
        for index in range(0, len(offsets), stride):
            frame = read_capture_jpeg(archive, index)
            if frame is not None:
                yield offsets[index], frame, round((index + 1) * 100 / len(offsets))


def video_frames(source, metrics):
    capture = cv2.VideoCapture(str(source))
    try:
        fps = capture.get(cv2.CAP_PROP_FPS)
        count = capture.get(cv2.CAP_PROP_FRAME_COUNT)
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError("读不到录像的帧率。")
        metrics.update(input_fps=round(fps, 2), input_frames=int(count) if math.isfinite(count) and count > 0 else None)
        stride = max(1, round(fps / SAMPLE_RATE))
        last_timestamp = -1
        index = 0
        while capture.grab():
            frame_index, index = index, index + 1
            if frame_index % stride:
                continue
            ok, frame = capture.retrieve()
            if not ok:
                continue
            timestamp = capture.get(cv2.CAP_PROP_POS_MSEC) / 1000
            seconds = timestamp if math.isfinite(timestamp) and timestamp > last_timestamp else frame_index / fps
            last_timestamp = max(last_timestamp, seconds)
            progress = round(index * 100 / count) if math.isfinite(count) and count > 0 else 0
            yield last_timestamp, frame, progress
    finally:
        capture.release()


def analyze(source, weights, gate, report_progress, metrics=None):
    import torch
    from ultralytics import YOLO

    torch.set_num_threads(4)
    cv2.setNumThreads(2)
    model = YOLO(str(weights))
    metrics = {} if metrics is None else metrics
    frames = capture_frames(source, metrics) if source.suffix.lower() == ".zip" else video_frames(source, metrics)
    tracks, visits = {}, []
    processed = 0
    try:
        for seconds, frame, progress in frames:
            height, width = frame.shape[:2]
            boxes = model.track(
                frame, persist=True, tracker="bytetrack.yaml", classes=TRACK_CLASSES,
                conf=0.15, device="cpu", imgsz=640, verbose=False,
            )[0].boxes
            if boxes is not None and boxes.id is not None:
                for box, track_id, class_id, confidence in zip(
                    boxes.xyxy.tolist(), boxes.id.int().tolist(), boxes.cls.int().tolist(), boxes.conf.tolist()
                ):
                    point = ((box[0] + box[2]) / (2 * width), box[3] / height)
                    distance, along = gate.coordinates(point)
                    track = tracks.setdefault(track_id, Track())
                    photo = photo_candidate(frame, box, class_id, confidence, abs(distance) < 0.16 and -0.25 < along < 1.25)
                    visit = track.update(distance, along, seconds, photo)
                    if visit is not None:
                        visits.append(visit)
            processed += 1
            if processed % 12 == 1:
                tracks = {key: value for key, value in tracks.items() if seconds - value.last_seen < 4}
                report_progress(min(99, progress), len(visits))
        if not processed:
            raise ValueError("没有读到可处理的视频画面。")
        metrics["analyzed_frames"] = processed
        return sorted(visits, key=lambda visit: visit.first_time)
    finally:
        frames.close()
