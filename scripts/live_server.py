

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

# TCP and no buffering for RTSP: fewer smeared frames, less delay
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|fflags;nobuffer|flags;low_delay")

import cv2
import numpy as np
from flask import Flask, Response, jsonify, request
from ultralytics import YOLO

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from zone_check import (  # noqa: E402
    COLORS,
    PersonTracker,
    ZONE_LABEL,
    SpatialCalibrator,
    classify_zone,
    draw_person,
    draw_skeleton,
    draw_supervision_overlay,
    foot_point,
    is_after_hours,
    load_full_config,
    looks_like_person,
    person_filter_from_config,
    process_result,
    supervision_label,
    validate_nesting,
    zone_pixels,
)
from playback_policy import should_emit_events  # noqa: E402
CONFIG_PATH = SCRIPTS_DIR / "config.json"
# Must be the same backend the dashboard uses (frontend VITE_API_URL), or settings saved there never arrive.
BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:4000").rstrip("/")
GEOFENCE_API = os.environ.get("GEOFENCE_API", f"{BACKEND_URL}/api/geofence/live")
EVENTS_INGEST_API = os.environ.get("EVENTS_INGEST_API", f"{BACKEND_URL}/api/events/ingest")
CAMERA_SETTINGS_API = os.environ.get("CAMERA_SETTINGS_API", f"{BACKEND_URL}/api/camera-settings")
ADMIN_VERIFY_API = os.environ.get("ADMIN_VERIFY_API", f"{BACKEND_URL}/api/auth/me")
OPERATING_HOURS_API = os.environ.get("OPERATING_HOURS_API", f"{BACKEND_URL}/api/operating-hours")
OPERATING_HOURS_POLL_SEC = 15
UPLOAD_DIR = SCRIPTS_DIR / "uploads"
VIDEO_EXTS_ALLOWED = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "500"))
UPLOAD_CAMERA_ID = "UPLOAD"
DEFAULT_RTSP = "rtsp://PoolsEye:PoolsEyeCapstone@10.248.160.195:554/stream1"
SITE_TIME_ZONE = os.environ.get("SITE_TIMEZONE", "Asia/Manila")
try:
    SITE_TZ = ZoneInfo(SITE_TIME_ZONE)
except ZoneInfoNotFoundError:
    # UTC+8, no DST; avoids needing tzdata on Windows
    SITE_TZ = timezone(timedelta(hours=8), name="UTC+08:00")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

_lock = threading.Lock()
_zcfg_lock = threading.Lock()
_latest_jpeg: bytes | None = None
_latest_reports: list = []
_latest_drowning_indicators: list = []
_persisted_drowning: dict[int, dict] = {}  # pid -> last indicator before clearing, keeps indicators visible after distress ends
_drowning_hold_sec: float = 5.0
_event_log: deque = deque(maxlen=100)
_running = True
_zcfg_by_camera: dict[str, dict] = {}
_source_kind = "rtsp"
# Camera IP/port set from the dashboard Settings page; overrides the host in rtsp_url.
_camera_lock = threading.Lock()
_camera_override: dict | None = None
_camera_changed = threading.Event()
_active_camera_host: str | None = None
# Uploaded video that replaces the CCTV feed until the admin returns to live
_video_lock = threading.Lock()
_video_override: dict | None = None  # {"path": Path, "name": str}
_instance_lock_handle = None
# Operating hours set from the dashboard Settings page (after-hours rule)
_hours_lock = threading.Lock()
_operating_hours: dict | None = None
_after_hours_active = False
_crowded_active = False
# A new track id near a recently lost person inherits their history
_PERSON_MEMORY_SEC = 10.0
_REID_MAX_DIST_FRAC = 0.12  # of frame width
_person_alias: dict[int, int] = {}  # track id -> person id
_person_memory: dict[int, dict] = {}  # person id -> {"events": set, "foot": (x, y), "last_seen": t}
# An event type stays quiet until it has gone undetected this long
_event_quiet_sec = 120.0
_event_last_seen: dict[tuple, float] = {}  # (event name, source kind, stable person id) -> last detection
# Keep the live MJPEG close to capture; lower = snappier hosted feed, slight box drift risk.
MAX_DISPLAY_DELAY_SEC = 1.0
# Uploaded files play behind capture by however long the models need, so frames
# are shown at an even pace instead of freezing and then bursting. The floor is a
# small fixed lag; the ceiling bounds how far playback may trail the file clock.
SECONDARY_ID_OFFSET = 1_000_000  # track-id range of the general pose model
VIDEO_DISPLAY_DELAY_SEC = 0.35
VIDEO_MAX_DISPLAY_DELAY_SEC = 2.5
VIDEO_MAX_STREAM_FPS = 20.0
ACTIVITY_SHOW_SEC = 1.0
ACTIVITY_POSE_SHOW_SEC = 0.5
STALE_RESULT_SEC = 3.0
# Avoid hammering a cold Render API on every upload click.
_ADMIN_VERIFY_CACHE_SEC = 45.0
_admin_verify_cache: dict[str, float] = {}
_admin_verify_lock = threading.Lock()
# Seconds of feed saved before an alert
CLIP_SECONDS = 5.0
# Seconds of feed saved after an alert
CLIP_AFTER_SECONDS = 5.0
CLIP_MAX_WIDTH = 640  # VP8 encoding competes with inference for the CPU

# Crossing text from zone_check → dashboard event shape
EVENT_CATALOG = {
    "RED BOUNDARY CROSSED": {
        "type": "alarm",
        "code": "INT",
        "title": "Red Zone Intrusion",
        "severity": "HIGH",
        "category": "intrusion",
    },
    "DEEP POOL ENTRY": {
        "type": "alarm",
        "code": "DP",
        "title": "Deep-Pool Entry",
        "severity": "HIGH",
        "category": "deep-water",
    },
    "ENTERED POOL AREA": {
        "type": "info",
        "code": "YL",
        "title": "Yellow Zone Area",
        "severity": "LOW",
        "category": "yellow",
    },
    "UNSUPERVISED": {
        "type": "warn",
        "code": "SUP",
        "title": "Unsupervised Person",
        "severity": "MEDIUM",
        "category": "supervision",
    },
    "SUPERVISED": {
        "type": "safe",
        "code": "SUP",
        "title": "Person Supervised",
        "severity": "LOW",
        "category": "supervision",
    },
    "SUPERVISION_UNKNOWN": {
        "type": "info",
        "code": "SU",
        "title": "Supervision Unknown",
        "severity": "LOW",
        "category": "supervision",
    },
    "AFTER_HOURS_PRESENCE": {
        "type": "alarm",
        "code": "AHR",
        "title": "After-Hours Presence",
        "severity": "CRITICAL",
        "category": "supervision",
    },
    # The backend pages lifeguards and sounds the ESP32 siren for this category
    "POSSIBLE_DROWNING": {
        "type": "alarm",
        "code": "DRN",
        "title": "Possible Drowning",
        "severity": "HIGH",
        "category": "drowning",
    },
}
# Person id used when the drowning model sees distress the pose model has no track for
UNTRACKED_PERSON_ID = 0

# Live digests: one actionable alert per category instead of one row per person.
_digest_lock = threading.Lock()
_open_unsupervised: dict[int, dict] = {}  # person id -> {zone, zone_label}
_open_drowning: dict[int, dict] = {}  # person id -> {zone, zone_label, conf}
_digest_signature: dict[str, str] = {}  # category -> last pushed signature
# Digest slot -> id of the episode now open. Each new episode (after an
# "All clear") gets its own id, so a later drowning is a new alert everywhere
# instead of an update to an old row the dashboard has already seen.
_digest_episode: dict[str, str] = {}


def _camera_id() -> str:
    return UPLOAD_CAMERA_ID if _source_kind == "video" else "CAM-01"


def _source_fields() -> dict:
    if _source_kind == "video":
        video = current_video()
        return {
            "detection_source": "Uploaded Video",
            "source_name": video.get("name") if video else None,
        }
    return {"detection_source": "Live CCTV", "source_name": None}


def _format_person_list(ids: list[int]) -> str:
    return ", ".join(f"#{pid}" for pid in ids)


def _zone_summary(people: list[dict]) -> str:
    labels = []
    for person in people:
        label = person.get("zone_label") or ZONE_LABEL.get(person.get("zone"), person.get("zone") or "Pool")
        if label and label not in labels:
            labels.append(label)
    return " · ".join(labels) if labels else "Pool area"


def push_category_digest(
    category: str,
    event_name: str,
    people: list[dict],
    *,
    clear: bool = False,
    zone_hint: str | None = None,
):
    """Upsert a single pending alert for many people, or clear it when the scene is safe."""
    camera = _camera_id()
    zone_key = str(zone_hint or next((p.get("zone") for p in people if p.get("zone")), "pool"))
    digest_slot = category if category == "drowning" else f"{category}:{zone_key}"
    base_id = f"digest-{category}-{camera}" if category == "drowning" else f"digest-{category}-{camera}-{zone_key}"
    meta_catalog = EVENT_CATALOG.get(event_name, {})
    now = datetime.now(SITE_TZ)
    source_label = "Uploaded video" if camera == UPLOAD_CAMERA_ID else camera

    if clear or not people:
        with _digest_lock:
            prev = _digest_signature.get(digest_slot)
            if prev == "clear":
                return None
            _digest_signature[digest_slot] = "clear"
            # The clear carries the episode's id: the backend matches it by id.
            digest_id = _digest_episode.pop(digest_slot, None) or base_id
        entry = {
            "id": digest_id,
            "type": meta_catalog.get("type", "info"),
            "code": meta_catalog.get("code", "EVT"),
            "title": meta_catalog.get("title", event_name),
            "meta": f"All clear · {source_label}",
            "time": now.strftime("%I:%M:%S %p").lstrip("0"),
            "date": "Today",
            "status": "resolved",
            "severity": "LOW",
            "category": category,
            "camera": camera,
            "person_id": None,
            "zone": zone_key if category != "drowning" else None,
            "zone_label": ZONE_LABEL.get(zone_key, zone_key) if category != "drowning" else None,
            "event": event_name,
            "is_alert": False,
            "ts": now.timestamp(),
            "digest": True,
            **_source_fields(),
        }
        with _lock:
            _event_log.appendleft(entry)
        threading.Thread(target=sync_event_to_backend, args=(dict(entry),), daemon=True).start()
        return entry

    ids = sorted({int(p["id"]) for p in people})
    zones = [p.get("zone") for p in people if p.get("zone")]
    zone = zones[0] if zones else None
    zone_label = _zone_summary(people)
    signature = f"{len(ids)}|{','.join(map(str, ids))}|{zone_label}"
    with _digest_lock:
        if _digest_signature.get(digest_slot) == signature:
            return None
        _digest_signature[digest_slot] = signature
        digest_id = _digest_episode.get(digest_slot)
        if digest_id is None:
            digest_id = f"{base_id}-{int(now.timestamp() * 1000)}"
            _digest_episode[digest_slot] = digest_id

    if category == "drowning":
        title = "Possible Drowning" if len(ids) == 1 else f"Possible drowning · {len(ids)} people"
        meta = (
            f"{zone_label} · Person {_format_person_list(ids)} · {source_label}"
            if len(ids) == 1
            else f"{zone_label} · Persons {_format_person_list(ids)} · {source_label}"
        )
    else:
        title = "Unsupervised Person" if len(ids) == 1 else f"Unsupervised swimmers · {len(ids)}"
        meta = (
            f"{zone_label} · Person {_format_person_list(ids)} · {source_label}"
            if len(ids) == 1
            else f"{zone_label} · Persons {_format_person_list(ids)} · needs closer supervision · {source_label}"
        )

    confs = [p.get("conf") for p in people if p.get("conf") is not None]
    entry = {
        "id": digest_id,
        "type": "alarm",
        "code": meta_catalog.get("code", "EVT"),
        "title": title,
        "meta": meta,
        "time": now.strftime("%I:%M:%S %p").lstrip("0"),
        "date": "Today",
        "status": "pending",
        "severity": "HIGH",
        "category": category,
        "camera": camera,
        "person_id": ids[0] if len(ids) == 1 else None,
        # The backend keeps this roster on grouped supervision incidents and
        # splits critical drowning detections into one incident per person.
        "person_ids": ids,
        "zone": zone,
        "zone_label": zone_label,
        "event": event_name,
        "is_alert": True,
        "ts": now.timestamp(),
        "confidence": max(confs) if confs else None,
        "digest": True,
        **_source_fields(),
    }
    with _lock:
        _event_log.appendleft(entry)
    threading.Thread(target=sync_event_to_backend, args=(dict(entry),), daemon=True).start()
    return entry


_auth_warned_at = 0.0


def warn_ingest_auth(what: str, code: int):
    """Say plainly why the backend refuses us, at most once a minute."""
    global _auth_warned_at
    now = time.time()
    if now - _auth_warned_at < 60:
        return
    _auth_warned_at = now
    if os.environ.get("EVENTS_INGEST_SECRET"):
        reason = "EVENTS_INGEST_SECRET here does not match the one on the backend (Render)"
    else:
        reason = "EVENTS_INGEST_SECRET is not set here, but the backend requires it"
    print(
        f"[events] *** {what} refused with HTTP {code}: {reason}. "
        "Alerts will NOT appear in Event History until both sides use the same secret. ***"
    )


def sync_event_to_backend(entry: dict):
    """Persist live detection events to the Express backend for Event history."""
    payload = json.dumps(entry).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    secret = os.environ.get("EVENTS_INGEST_SECRET")
    if secret:
        headers["X-Events-Secret"] = secret
    reason = "no response"
    for attempt in range(4):
        try:
            req = Request(EVENTS_INGEST_API, data=payload, headers=headers, method="POST")
            with urlopen(req, timeout=15):
                return
        except HTTPError as err:
            if err.code < 500:
                print(f"[events] {entry['id']} rejected by {EVENTS_INGEST_API} ({err.code})")
                if err.code in (401, 403):
                    warn_ingest_auth("Saving event", err.code)
                return
            reason = f"HTTP {err.code}"
        except (URLError, TimeoutError, OSError) as err:
            reason = str(getattr(err, "reason", err))
        time.sleep(2 * (attempt + 1))
    print(f"[events] could not save {entry['id']} to {EVENTS_INGEST_API} ({reason})")


def upload_event_media(event_id: str, content_type: str, data: bytes) -> str | None:
    """POST a snapshot or clip to the backend and return its /media path."""
    headers = {"Content-Type": content_type}
    secret = os.environ.get("EVENTS_INGEST_SECRET")
    if secret:
        headers["X-Events-Secret"] = secret
    url = f"{BACKEND_URL}/api/events/{event_id}/media"
    for _ in range(5):
        try:
            with urlopen(Request(url, data=data, headers=headers, method="POST"), timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8")).get("uri")
        except HTTPError as err:
            if err.code != 404:
                print(f"[media] upload for {event_id} rejected ({err.code})")
                if err.code in (401, 403):
                    warn_ingest_auth("Snapshot/clip upload", err.code)
                return None
        except (URLError, TimeoutError, OSError, ValueError):
            pass
        time.sleep(1.5)
    print(f"[media] could not upload {content_type} for {event_id}")
    return None


def attach_event_media(event_id: str, field: str, uri: str | None):
    """Copy a saved media path onto the live event log so Live Monitoring can show it too."""
    if not uri:
        return
    with _lock:
        for entry in _event_log:
            if entry["id"] == event_id:
                entry[field] = uri
                break


def encode_clip(frames: list) -> bytes | None:
    """WebM (VP8) from buffered (seq, ts, jpeg) frames, timed to match how they were captured."""
    first = cv2.imdecode(np.frombuffer(frames[0][2], np.uint8), cv2.IMREAD_COLOR)
    if first is None:
        return None
    h, w = first.shape[:2]
    scale = min(1.0, CLIP_MAX_WIDTH / w)
    size = (int(w * scale) // 2 * 2, int(h * scale) // 2 * 2)
    span = frames[-1][1] - frames[0][1]
    fps = (len(frames) - 1) / span if span > 0 else 15.0
    fd, path = tempfile.mkstemp(suffix=".webm")
    os.close(fd)
    try:
        writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"VP80"), fps, size)
        if not writer.isOpened():
            return None
        for _, _, jpeg in frames:
            frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                continue
            if (frame.shape[1], frame.shape[0]) != size:
                frame = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
            writer.write(frame)
        writer.release()
        return Path(path).read_bytes()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


class AlertMediaRecorder:
    """Keeps the last few seconds of the annotated feed and saves evidence for each alert."""

    def __init__(self):
        self._frames: deque = deque()
        self._pending: list[dict] = []
        self._lock = threading.Lock()
        self._wake = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def add_frame(self, seq: int, ts: float, jpeg: bytes):
        keep = CLIP_SECONDS + CLIP_AFTER_SECONDS + MAX_DISPLAY_DELAY_SEC + 3.0
        with self._lock:
            self._frames.append((seq, ts, jpeg))
            while self._frames and ts - self._frames[0][1] > keep:
                self._frames.popleft()
            waiting = bool(self._pending)
        if waiting:
            self._wake.set()

    def clear(self):
        """Save evidence still owed to the previous source, then drop its frames so they never land in a new clip."""
        with self._lock:
            jobs, frames = self._pending, list(self._frames)
            self._pending = []
            self._frames.clear()
        for job in jobs:
            at = job.get("at") or self._alert_frame(job, frames)
            if at is None:
                continue
            if job.get("at") is None:
                self._spawn(self._save_snapshot, job, at)
            self._spawn(self._save_clip, job, self._clip_frames(at, frames))

    def request(self, event_id: str, seq: int, ts: float):
        now = time.time()
        with self._lock:
            self._pending.append({
                "id": event_id, "seq": seq, "ts": ts, "at": None,
                "deadline": now + MAX_DISPLAY_DELAY_SEC + 2.0,
                "clip_deadline": now + MAX_DISPLAY_DELAY_SEC + CLIP_AFTER_SECONDS + 4.0,
            })
        self._wake.set()

    @staticmethod
    def _alert_frame(job: dict, frames: list):
        return next((f for f in frames if f[0] >= job["seq"]), None) or (frames[-1] if frames else None)

    @staticmethod
    def _clip_frames(at, frames: list) -> list:
        return [f for f in frames if at[1] - CLIP_SECONDS <= f[1] <= at[1] + CLIP_AFTER_SECONDS]

    @staticmethod
    def _spawn(target, *args):
        threading.Thread(target=target, args=args, daemon=True).start()

    def _run(self):
        while True:
            self._wake.wait(1.0)
            self._wake.clear()
            now = time.time()
            snapshots, clips = [], []
            with self._lock:
                frames = list(self._frames)
                newest_seq = frames[-1][0] if frames else 0
                newest_ts = frames[-1][1] if frames else 0.0
                for job in list(self._pending):
                    if job["at"] is None and (newest_seq >= job["seq"] or now >= job["deadline"]):
                        job["at"] = self._alert_frame(job, frames)
                        if job["at"] is None:
                            self._pending.remove(job)
                            continue
                        snapshots.append((job, job["at"]))
                    if job["at"] is not None and (
                        newest_ts >= job["at"][1] + CLIP_AFTER_SECONDS or now >= job["clip_deadline"]
                    ):
                        self._pending.remove(job)
                        clips.append((job, self._clip_frames(job["at"], frames)))
            for job, at in snapshots:
                self._spawn(self._save_snapshot, job, at)
            for job, clip in clips:
                self._spawn(self._save_clip, job, clip)

    def _save_snapshot(self, job: dict, at):
        try:
            attach_event_media(job["id"], "snapshot_uri", upload_event_media(job["id"], "image/jpeg", at[2]))
        except Exception as exc:
            print(f"[media] could not save the snapshot for {job['id']}: {exc}")

    def _save_clip(self, job: dict, clip: list):
        if len(clip) < 2:
            print(f"[media] not enough frames to record a clip for {job['id']}")
            return
        try:
            data = encode_clip(clip)
            if not data:
                print(f"[media] could not encode the clip for {job['id']}")
                return
            uri = upload_event_media(job["id"], "video/webm", data)
            attach_event_media(job["id"], "clip_uri", uri)
            if uri:
                span = clip[-1][1] - clip[0][1]
                print(f"[media] saved {span:.1f}s clip for {job['id']} ({len(data) // 1024} KB)")
        except Exception as exc:
            print(f"[media] could not save the clip for {job['id']}: {exc}")


_media = AlertMediaRecorder()


def sync_people(reports: list, frame_width: int, now: float):
    """Map this frame's track ids to persistent people and forget anyone gone too long."""
    max_dist = _REID_MAX_DIST_FRAC * max(1, frame_width)
    with _lock:
        gone = {p for p, mem in _person_memory.items() if now - mem["last_seen"] > _PERSON_MEMORY_SEC}
        for p in gone:
            del _person_memory[p]
        for pid in [t for t, p in _person_alias.items() if p in gone]:
            del _person_alias[pid]

        present = [(int(r["id"]), r.get("foot")) for r in reports]
        claimed = {_person_alias[pid] for pid, _ in present if pid in _person_alias}
        for pid, foot in present:
            if pid not in _person_alias:
                best = None
                if foot is not None:
                    for person, mem in _person_memory.items():
                        if person in claimed or mem["foot"] is None:
                            continue
                        d = ((foot[0] - mem["foot"][0]) ** 2 + (foot[1] - mem["foot"][1]) ** 2) ** 0.5
                        if d <= max_dist and (best is None or d < best[0]):
                            best = (d, person)
                person = best[1] if best else pid
                _person_alias[pid] = person
                claimed.add(person)
            mem = _person_memory.setdefault(_person_alias[pid], {"events": set(), "foot": None, "last_seen": now})
            if foot is not None:
                mem["foot"] = foot
            mem["last_seen"] = now


def reset_people():
    with _lock:
        _person_alias.clear()
        _person_memory.clear()
        _event_last_seen.clear()
    with _digest_lock:
        _open_unsupervised.clear()
        _open_drowning.clear()
        _digest_signature.clear()
        _digest_episode.clear()


def stable_person_id(track_id: int) -> int:
    """Resolve a transient YOLO track id to the short-term persistent person id."""
    track_id = int(track_id)
    with _lock:
        return int(_person_alias.get(track_id, track_id))


def push_event(person_id: int, zone: str, event_name: str, is_alert: bool, supervision_data: dict = None):
    """Append a dashboard event, suppressing only short duplicate bursts for the same person."""
    pid = int(person_id)
    from_upload = _source_kind == "video"

    with _lock:
        person = _person_alias.setdefault(pid, pid)
        key = (event_name, from_upload, person)
        detected_at = time.time()
        last = _event_last_seen.get(key)
        _event_last_seen[key] = detected_at
        if last is not None and detected_at - last < _event_quiet_sec:
            return None
        _person_memory.setdefault(person, {"events": set(), "foot": None, "last_seen": time.time()})
    person_id = person

    meta = EVENT_CATALOG.get(event_name, {
        "type": "warn" if is_alert else "info",
        "code": "EVT",
        "title": event_name,
        "severity": "MEDIUM" if is_alert else "LOW",
        "category": "zone",
    })
    now = datetime.now(SITE_TZ)
    camera_id = UPLOAD_CAMERA_ID if from_upload else "CAM-01"
    source_label = "Uploaded video" if from_upload else "CAM-01"
    entry = {
        "id": f"evt-{uuid.uuid4().hex[:10]}",
        "type": meta["type"],
        "code": meta["code"],
        "title": meta["title"],
        "meta": f"{ZONE_LABEL.get(zone, zone)} · Person #{person_id} · {source_label}",
        "time": now.strftime("%I:%M:%S %p").lstrip("0"),
        "date": "Today",
        "status": "pending" if is_alert else "resolved",
        "severity": meta["severity"],
        "category": meta["category"],
        "camera": camera_id,
        "person_id": person_id,
        "zone": zone,
        "zone_label": ZONE_LABEL.get(zone, zone),
        "event": event_name,
        "is_alert": bool(is_alert),
        "ts": now.timestamp(),
        **_source_fields(),
    }

    if supervision_data:
        entry.update(supervision_data)

    with _lock:
        _event_log.appendleft(entry)
    threading.Thread(target=sync_event_to_backend, args=(dict(entry),), daemon=True).start()
    return entry


def _box_iou(a, b) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _box_overlap_of_smaller(a, b) -> float:
    """Share of the smaller box covered by the other; 1.0 when one sits inside the other."""
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return inter / smaller if smaller > 0 else 0.0


class DrowningWatcher:
    """Runs the drowning detector beside the pose tracker and flags sustained distress."""

    def __init__(self, model, cfg: dict):
        self.model = model
        self.conf = float(cfg.get("confidence_threshold", 0.5))
        self.imgsz = int(cfg.get("imgsz", 640))
        self.interval = 1.0 / max(0.2, float(cfg.get("max_infer_fps", 2)))
        self.hold_sec = float(cfg.get("hold_sec", 3.0))
        self.gap_sec = float(cfg.get("gap_sec", 1.5))
        self._base_gap_sec = self.gap_sec
        self.rearm_sec = float(cfg.get("rearm_sec", 60.0))
        self.match_iou = float(cfg.get("match_iou", 0.2))
        wanted = {str(c).lower() for c in cfg.get("alert_classes", ["Drowning"])}
        self.class_ids = {int(i) for i, name in model.names.items() if str(name).lower() in wanted}
        self.show_all = bool(cfg.get("show_all_classes", True))
        self.display_conf = float(cfg.get("display_confidence", self.conf))
        self.pose_crop_conf = float(cfg.get("pose_crop_confidence", 0.1))
        self.max_pose_crops = max(1, int(cfg.get("max_pose_crops", 3)))
        self.pose_crop_imgsz = int(cfg.get("pose_crop_imgsz", 320))
        self.duplicate_overlap = float(cfg.get("duplicate_overlap", 0.6))
        # Bigger activity boxes (share of frame) are walls or water, not swimmers
        self.max_box_area = float(cfg.get("max_box_area", 0.35))
        # A drowning person stays upright in one place; a swimmer travels
        self.behavior = bool(cfg.get("behavior_enabled", True))
        self.behavior_hold = float(cfg.get("behavior_hold_sec", 4.0))
        self.behavior_travel = float(cfg.get("behavior_max_travel", 0.35))
        self.behavior_aspect = float(cfg.get("behavior_min_aspect", 0.9))
        self.behavior_min_samples = max(2, int(cfg.get("behavior_min_samples", 3)))
        self.pose_swim_fallback = bool(cfg.get("pose_swim_fallback", True))
        self.debug = bool(cfg.get("debug_log", False))
        self._debug_at = 0.0
        self.swimming_hold_mult = max(1.0, float(cfg.get("behavior_swimming_hold_mult", 2.0)))
        self.behavior_flat = bool(cfg.get("behavior_flat_drowning", False))
        # Stillness alone is not drowning: a person resting or treading water looks the same.
        # Require the model to have called "Drowning" on this person recently, even weakly.
        self.behavior_needs_hint = bool(cfg.get("behavior_requires_model_hint", True))
        self.behavior_hint_sec = float(cfg.get("behavior_hint_sec", 10.0))
        # Far and crowded swimmers are tiny in the full frame. Re-run the model on an
        # upscaled crop around each tracked person so each one is judged on its own.
        self.crop_pass = bool(cfg.get("crop_pass_enabled", True))
        self.crop_pass_max = max(1, int(cfg.get("crop_pass_max", 6)))
        self.crop_pass_imgsz = int(cfg.get("crop_pass_imgsz", 320))
        self.crop_pass_pad = float(cfg.get("crop_pass_pad", 0.35))
        self.floating_relabel = bool(cfg.get("floating_relabel_enabled", False))
        self.water_classes = {str(c).lower() for c in cfg.get("water_classes", ["Swimming", "Drowning", "Floating"])}
        self.activity_names = {
            "normal": "Normal",
            "swimming": "Swimming",
            "floating": "Floating",
            "drowning": "Drowning",
        }
        self.floating_from = {str(c).lower() for c in cfg.get("floating_from_classes", ["Normal"])}
        self.floating_aspect = float(cfg.get("floating_min_aspect", 1.4))
        self.floating_conf = float(cfg.get("floating_confidence", 0.05))
        # Floating must be a body lying flat (wider than tall) and in the pool.
        self.floating_lying_aspect = float(cfg.get("floating_lying_aspect", 1.2))
        # Movement: a swimmer travels; floaters and drowning people stay roughly put.
        self.movement_window = float(cfg.get("movement_window_sec", 3.0))
        self.movement_min_span = float(cfg.get("movement_min_span_sec", 1.5))
        self.floating_max_travel = float(cfg.get("floating_max_travel", 0.35))
        self.drowning_swim_travel = float(cfg.get("drowning_swim_travel", 0.6))
        self._move_tracks: dict[int, dict] = {}
        self._next_move_track = 1
        # A swimmer's box is wide or roughly square; a tall narrow box is someone standing.
        self.swimming_max_upright_aspect = float(cfg.get("swimming_max_upright_aspect", 2.0))
        self.floating_min_water = float(cfg.get("floating_min_water_frac", 0.25))
        self.water_hue_min = int(cfg.get("water_hue_min", 70))
        self.water_hue_max = int(cfg.get("water_hue_max", 130))
        self.latch_sec = float(cfg.get("drowning_latch_sec", 5.0))
        self.class_window = max(0.5, float(cfg.get("class_window_sec", 2.0)))
        self._base_latch_sec = self.latch_sec
        self._base_class_window = self.class_window
        # Measured seconds between drowning-model runs. On a slow CPU this is
        # well above max_infer_fps, and fixed windows shorter than it expire
        # every track before a second vote arrives.
        self._infer_dt = self.interval
        self.class_confirm_hits = max(1, int(cfg.get("class_confirm_hits", 2)))
        # Drowning has its own confirmation requirement. Do not silently force
        # it up to the generic class hit count; the configured one-hit critical
        # display must be able to override supervision immediately.
        self.drowning_confirm_hits = max(1, int(cfg.get("drowning_confirm_hits", 3)))
        self.drowning_class_conf = float(cfg.get("drowning_class_confidence", max(self.conf, 0.3)))
        self.class_switch_margin = max(1.0, float(cfg.get("class_switch_margin", 1.2)))
        # Splash gate: a "Drowning" call only counts when it is a big, sustained
        # thrash. Small splashes are short, small, and move few pixels.
        self.splash_filter = bool(cfg.get("splash_filter_enabled", True))
        self.splash_min_person_ratio = float(cfg.get("splash_min_person_ratio", 0.45))
        self.splash_min_area_frac = float(cfg.get("splash_min_area_frac", 0.003))
        self.splash_min_motion = float(cfg.get("splash_min_motion_frac", 0.08))
        self.splash_min_changed_px = float(cfg.get("splash_min_changed_area_frac", 0.0015))
        self.splash_pixel_delta = int(cfg.get("splash_pixel_delta", 22))
        # A flat box is usually a floater; only a much stronger thrash makes it a drowning call.
        self.splash_flat_motion_mult = float(cfg.get("splash_flat_motion_mult", 2.5))
        self._prev_gray = None
        self._prev_gray_at = 0.0
        self._motion_acc = None
        self._latches: list[dict] = []
        self.boxes: list[dict] = []
        self.labels: list[dict] = []
        self.poses: list[dict] = []
        self.boxes_at = 0.0
        self._streaks: dict[str, list[float]] = {}  # drowning track key -> [first_seen, last_seen]
        self._streak_info: dict[str, dict] = {}  # track key -> last {id, zone, conf} seen in the streak
        self._fired: dict[int, float] = {}
        self._tracks: dict[int, dict] = {}  # water box track id -> {"box", "history", "seen"}
        self._next_track = 1
        self._class_tracks: dict[int, dict] = {}
        self._next_class_track = 1
        self._last_run = 0.0
        self._cond = threading.Condition()
        self._pending = None
        self._events: list[dict] = []
        self._result: dict | None = None
        self._gen = 0
        self._thread = None

    def reset(self):
        with self._cond:
            self._gen += 1
            self._pending = None
            self._events.clear()
            self._result = None
            self.boxes, self.labels, self.poses, self.boxes_at = [], [], [], 0.0
            self._streaks.clear()
            self._streak_info.clear()
            self._fired.clear()
            self._tracks.clear()
            self._class_tracks.clear()
            self._latches.clear()
            self._prev_gray = None
            self._prev_gray_at = 0.0
            self._motion_acc = None
            self._move_tracks.clear()
            self._infer_dt = self.interval
            self._adapt_windows()

    def _adapt_windows(self):
        """Stretch the time windows so they always span enough model runs."""
        dt = self._infer_dt
        hits = max(self.class_confirm_hits, self.drowning_confirm_hits)
        # The vote window must hold `hits` runs; a track or streak survives one missed run.
        self.class_window = max(self._base_class_window, hits * dt + 0.25)
        self.gap_sec = max(self._base_gap_sec, 2.2 * dt)
        self.latch_sec = max(self._base_latch_sec, 2.0 * dt)

    def _update_motion(self, frame, now: float):
        """Boolean mask (downscaled) of pixels that changed over the last ~2 inferred frames."""
        h, w = frame.shape[:2]
        scale = min(1.0, 320.0 / max(1, w))
        small = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
        gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        prev = self._prev_gray
        # Scale with the measured run interval: with a fixed 1.5 s limit a slow
        # CPU never had a usable previous frame and every Drowning box was dropped.
        stale = prev is None or prev.shape != gray.shape or now - self._prev_gray_at > max(1.5, 2.2 * self._infer_dt)
        self._prev_gray, self._prev_gray_at = gray, now
        if stale:
            self._motion_acc = np.zeros(gray.shape, np.float32)
            return None, scale
        changed = (cv2.absdiff(gray, prev) > self.splash_pixel_delta).astype(np.float32)
        if self._motion_acc is None or self._motion_acc.shape != changed.shape:
            self._motion_acc = np.zeros(changed.shape, np.float32)
        self._motion_acc = self._motion_acc * 0.5 + changed
        return self._motion_acc >= 0.5, scale

    def _min_person_area(self, reports: list, w: int, h: int) -> float:
        """Smallest box area that can be a swimmer rather than a splash or droplets."""
        areas = sorted(
            max(0.0, float(r["xyxy"][2]) - float(r["xyxy"][0])) * max(0.0, float(r["xyxy"][3]) - float(r["xyxy"][1]))
            for r in reports if r.get("xyxy") is not None
        )
        person_area = areas[len(areas) // 2] if areas else 0.0
        min_area = self.splash_min_area_frac * w * h
        if person_area > 0:
            min_area = max(min_area * 0.5, self.splash_min_person_ratio * person_area)
        return min_area

    def _reject_small_splashes(self, detections: list, frame, reports: list, now: float) -> list:
        """Drop model "Drowning" boxes that are too small or too still to be a real thrash."""
        motion, scale = self._update_motion(frame, now)
        if not any(d["name"] == "Drowning" for d in detections):
            return detections
        h, w = frame.shape[:2]
        min_area = self._min_person_area(reports, w, h)
        kept = []
        for d in detections:
            if d["name"] != "Drowning":
                kept.append(d)
                continue
            x1, y1, x2, y2 = d["xyxy"]
            if (x2 - x1) * (y2 - y1) < min_area:
                continue  # small splash / droplets
            if motion is None:
                continue  # no previous frame yet; cannot judge the motion
            bw, bh = x2 - x1, y2 - y1
            sx1, sy1 = int(max(0, (x1 - 0.15 * bw) * scale)), int(max(0, (y1 - 0.15 * bh) * scale))
            sx2, sy2 = int(math.ceil((x2 + 0.15 * bw) * scale)), int(math.ceil((y2 + 0.15 * bh) * scale))
            region = motion[sy1:sy2, sx1:sx2]
            if region.size == 0:
                continue
            changed = float(region.sum())
            frame_px = float(motion.shape[0] * motion.shape[1])
            flat = bw >= self.floating_aspect * max(1.0, bh)
            need_motion = self.splash_min_motion * (self.splash_flat_motion_mult if flat else 1.0)
            if region.mean() < need_motion or changed / frame_px < self.splash_min_changed_px:
                continue  # little churn: ripple or small splash, not a big thrash
            kept.append(d)
        return kept

    def start(self, pose_model, kpt_conf: float, person_filter: dict | None = None):
        self._pose_model, self._kpt_conf = pose_model, kpt_conf
        self._person_filter = (
            {
                **person_filter,
                "min_confidence": self.pose_crop_conf,
                # The activity box already identifies a swimmer. Allow a
                # partially submerged crop to draw its reliable keypoints even
                # when the head or both shoulders are outside the frame.
                "require_upper_body": False,
                "min_keypoints": min(3, int(person_filter.get("min_keypoints", 3))),
            }
            if person_filter else None
        )
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def box_area_allowed(self, xyxy, frame_width: int, frame_height: int, use_zones: bool) -> bool:
        x1, y1, x2, y2 = xyxy
        area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
        return area <= self.max_box_area * frame_width * frame_height

    def submit(self, frame, reports: list, zcfg: dict, people: list, seq: int, ts: float, use_zones: bool):
        """Hand the newest frame to the runner; an older frame still waiting is dropped."""
        with self._cond:
            self._pending = (frame, list(reports), zcfg, list(people), seq, ts, use_zones, self._gen)
            self._cond.notify()

    def drain_events(self) -> list[dict]:
        with self._cond:
            events, self._events = self._events, []
        return events

    def open_alert_people(self) -> list[dict]:
        """People currently in a sustained drowning streak (for the digest roster)."""
        now = time.time()
        open_people = []
        for key, (started, last) in list(self._streaks.items()):
            if now - last > self.gap_sec:
                continue
            if now - started < self.hold_sec:
                continue
            # Only people the detector actually confirmed in this streak. Wall-clock
            # time alone used to raise a digest that cleared on the next run.
            if self._fired.get(key, -1e9) < started:
                continue
            info = self._streak_info.get(key) or {}
            if "id" not in info:
                continue
            zone = info.get("zone")
            open_people.append({
                "id": int(info["id"]),
                "zone": zone,
                "zone_label": ZONE_LABEL.get(zone, zone) if zone else None,
                "conf": info.get("conf"),
            })
        return open_people

    def latest_result(self) -> dict | None:
        """Boxes and crop poses of the newest processed frame, tagged with that frame's seq/ts."""
        with self._cond:
            return self._result

    def diagnostic_snapshot(self, now: float) -> dict:
        """Thread-safe snapshot of active drowning detections, crop poses, and persistence streaks."""
        with self._cond:
            fresh = (now - self.boxes_at) <= max(STALE_RESULT_SEC, self.gap_sec)
            labels = [dict(b) for b in self.labels] if fresh else []
            boxes = [dict(b) for b in self.boxes] if fresh else []
            poses = list(self.poses) if fresh else []
            streaks = []
            for key, (started, last) in self._streaks.items():
                if now - last > self.gap_sec:
                    continue
                streaks.append({
                    "key": key,
                    "started": started,
                    "last": last,
                    "elapsed_sec": max(0.0, now - started),
                    "fired": self._fired.get(key, -1e9) >= started,
                    "info": dict(self._streak_info.get(key) or {}),
                })
            return {
                "hold_sec": self.hold_sec,
                "gap_sec": self.gap_sec,
                "labels": labels,
                "boxes": boxes,
                "poses": poses,
                "streaks": streaks,
            }

    def _loop(self):
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._pending is not None)
            wait = self.interval - (time.time() - self._last_run)
            if wait > 0:
                time.sleep(wait)
            with self._cond:
                if self._pending is None:
                    continue
                frame, reports, zcfg, people, seq, ts, use_zones, gen = self._pending
                self._pending = None
            try:
                ran_at = self.boxes_at
                flagged = self.update(frame, reports, zcfg, time.time(), use_zones)
                if self.boxes_at == ran_at:
                    continue
                poses = []
                if self.boxes_at >= time.time() - 0.5:
                    poses = self.activity_poses(frame, self._pose_model, people, self._kpt_conf, self.pose_crop_imgsz)
            except Exception as exc:
                print(f"[stream] drowning model error: {exc}")
                continue
            with self._cond:
                if gen == self._gen:
                    self._events.extend({**hit, "seq": seq, "ts": ts} for hit in flagged)
                    self._result = {
                        "seq": seq, "ts": ts, "ready_at": time.time(),
                        "labels": list(self.labels), "poses": list(poses),
                    }

    def _owner(self, xyxy, reports) -> dict | None:
        best, best_score = None, max(0.2, self.match_iou)
        for r in reports:
            if r.get("xyxy") is None:
                continue
            person_box = [float(v) for v in r["xyxy"]]
            overlap = _box_overlap_of_smaller(xyxy, person_box)
            iou = _box_iou(xyxy, person_box)
            score = overlap + iou * 0.25
            if score >= best_score:
                best, best_score = r, score
        return best

    def _still_in_water(self, water: list, zones_px, orange_px, use_zones: bool, now: float) -> list[dict]:
        """Flag sustained stillness in water: upright struggle or face-down passive drowning."""
        pool_drawn = use_zones and any(
            z["enabled"] and len(z.get("points") or []) >= 3 for z in zones_px.values()
        )
        matched = set()
        for box in water:
            best, best_iou = None, 0.3
            for tid, tr in self._tracks.items():
                if tid in matched:
                    continue
                iou = _box_iou(box["xyxy"], tr["box"])
                if iou >= best_iou:
                    best, best_iou = tid, iou
            if best is None:
                best = self._next_track
                self._next_track += 1
                self._tracks[best] = {"history": deque(maxlen=64)}
            matched.add(best)
            x1, y1, x2, y2 = box["xyxy"]
            tr = self._tracks[best]
            tr.update(box=box["xyxy"], seen=now, last=box)
            if str(box.get("name", "")).lower() == "drowning":
                tr["drown_at"] = now
            tr["history"].append((now, (x1 + x2) / 2, (y1 + y2) / 2, max(1.0, x2 - x1), max(1.0, y2 - y1)))
        for tid in [t for t, tr in self._tracks.items() if now - tr["seen"] > self.gap_sec]:
            del self._tracks[tid]

        still = []
        for tid in matched:
            tr = self._tracks[tid]
            # When the activity model says this person is swimming, stillness alone
            # has to last much longer before it overrides that.
            hold = self.behavior_hold * (
                self.swimming_hold_mult if str(tr["last"].get("name", "")).lower() == "swimming" else 1.0
            )
            window = [h for h in tr["history"] if now - h[0] <= hold + self.gap_sec]
            if len(window) < self.behavior_min_samples or window[-1][0] - window[0][0] < hold:
                continue
            recent_travel = tr["last"].get("_travel")
            if recent_travel is not None and recent_travel > self.floating_max_travel:
                continue  # it is clearly travelling through the water
            heights = sorted(h[4] for h in window)
            widths = sorted(h[3] for h in window)
            size = max(1.0, heights[len(heights) // 2])
            width = max(1.0, widths[len(widths) // 2])
            xs, ys = [h[1] for h in window], [h[2] for h in window]
            travel = math.hypot(max(xs) - min(xs), max(ys) - min(ys)) / size
            aspect_hw = sorted(h[4] / h[3] for h in window)[len(window) // 2]
            aspect_wh = width / size
            upright_still = travel <= self.behavior_travel and aspect_hw >= self.behavior_aspect
            # A person lying flat and still is far more often floating on the water
            # than drowning, so this is off unless explicitly enabled.
            flat_still = (
                self.behavior_flat
                and travel <= self.behavior_travel
                and aspect_wh >= self.floating_aspect
            )
            if not (upright_still or flat_still):
                continue
            # The activity model already says this person is floating — respect that.
            if str(tr["last"].get("name", "")).lower() == "floating":
                continue
            if self.behavior_needs_hint and now - tr.get("drown_at", -1e9) > self.behavior_hint_sec:
                continue  # still, but the model never suspected drowning: resting or treading water
            x1, y1, x2, y2 = tr["box"]
            if pool_drawn and classify_zone((x1 + x2) / 2, y2, zones_px, orange_px) == "clear":
                continue
            still.append(tr["last"])
        return still

    def _measure_movement(self, detections: list, now: float):
        """Tag each detection with `_travel`: how far its body moved over ~3 s, in body lengths.

        None means there is not enough history yet to say. Swimmers keep travelling
        through the water, while floaters and drowning people stay roughly in place.
        """
        matched = set()
        for d in sorted(detections, key=lambda item: item["conf"], reverse=True):
            x1, y1, x2, y2 = d["xyxy"]
            cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
            size = max(1.0, x2 - x1, y2 - y1)
            best, best_dist = None, 0.8
            for tid, tr in self._move_tracks.items():
                if tid in matched:
                    continue
                dist = math.hypot(cx - tr["cx"], cy - tr["cy"]) / max(size, tr["size"])
                if dist <= best_dist:
                    best, best_dist = tid, dist
            if best is None:
                best = self._next_move_track
                self._next_move_track += 1
                self._move_tracks[best] = {"history": deque(maxlen=64)}
            matched.add(best)
            tr = self._move_tracks[best]
            tr.update(cx=cx, cy=cy, size=size, seen=now)
            tr["history"].append((now, cx, cy, size))
            window = [h for h in tr["history"] if now - h[0] <= self.movement_window]
            d["_travel"] = None
            if len(window) >= 3 and window[-1][0] - window[0][0] >= self.movement_min_span:
                mid = window[0][0] + (window[-1][0] - window[0][0]) / 2
                first = [h for h in window if h[0] < mid]
                last = [h for h in window if h[0] >= mid]
                if first and last:
                    ax = sum(h[1] for h in first) / len(first)
                    ay = sum(h[2] for h in first) / len(first)
                    bx = sum(h[1] for h in last) / len(last)
                    by = sum(h[2] for h in last) / len(last)
                    body = sorted(h[3] for h in window)[len(window) // 2]
                    d["_travel"] = math.hypot(bx - ax, by - ay) / max(1.0, body)
        for tid in [t for t, tr in self._move_tracks.items() if now - tr["seen"] > 2.5]:
            del self._move_tracks[tid]

    def _pose_swim_candidates(self, detections: list, reports: list, frame, zones_px, orange_px, use_zones: bool) -> list:
        """Pose-tracked people in the water that no activity box covers yet."""
        if not self.pose_swim_fallback:
            return []
        candidates = []
        for r in reports:
            if r.get("xyxy") is None:
                continue
            box = [float(v) for v in r["xyxy"]]
            bw, bh = max(1.0, box[2] - box[0]), max(1.0, box[3] - box[1])
            if bh > self.swimming_max_upright_aspect * bw:
                continue  # standing posture
            if any(_box_overlap_of_smaller(box, d["xyxy"]) >= 0.4 for d in detections):
                continue
            if not self._in_pool(frame, box, zones_px, orange_px, use_zones):
                continue
            candidates.append({"xyxy": box, "name": "Swimming", "conf": 0.35, "alert": False, "synthetic": True})
        return candidates

    def _apply_movement_rules(self, detections: list):
        """A body that is travelling is swimming, whatever else the model said."""
        for d in detections:
            travel = d.get("_travel")
            if travel is None:
                continue
            name = d["name"].lower()
            if (name == "floating" and travel > self.floating_max_travel) or (
                name == "drowning" and travel > self.drowning_swim_travel
            ):
                d["name"] = "Swimming"
                d["alert"] = False

    def _water_fraction(self, frame, xyxy) -> float:
        """Share of pixels around a box that look like pool water (cyan/blue)."""
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = xyxy
        bw, bh = x2 - x1, y2 - y1
        # Sample the band around the bottom of the box, where the person meets the
        # ground or the water. The background above (a pool behind someone standing
        # on the deck) must not count as "in the pool".
        ix1, iy1 = int(max(0, x1 - 0.1 * bw)), int(max(0, y2 - 0.12 * bh))
        ix2, iy2 = int(min(w, x2 + 0.1 * bw)), int(min(h, y2 + 0.25 * bh))
        if ix2 - ix1 < 4 or iy2 - iy1 < 4:
            return 0.0
        crop = frame[iy1:iy2, ix1:ix2]
        scale = min(1.0, 96.0 / max(crop.shape[:2]))
        if scale < 1.0:
            crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
        water = (hue >= self.water_hue_min) & (hue <= self.water_hue_max) & (sat >= 45) & (val >= 50)
        return float(water.mean())

    def _in_pool(self, frame, xyxy, zones_px, orange_px, use_zones: bool) -> bool:
        """Water must be at the person's feet/body. The yellow zone also covers the deck, so zones alone cannot tell."""
        pool_drawn = use_zones and any(
            z["enabled"] and len(z.get("points") or []) >= 3 for z in zones_px.values()
        )
        x1, y1, x2, y2 = xyxy
        if pool_drawn and classify_zone((x1 + x2) / 2, (y1 + y2) / 2, zones_px, orange_px) == "clear":
            return False
        return self._water_fraction(frame, xyxy) >= self.floating_min_water

    def _enforce_floating_rules(self, detections: list, frame, zones_px, orange_px, use_zones: bool):
        """Swimming and Floating only happen in the pool; Floating also needs a body lying flat.

        Anything that fails is Normal, so a person standing on the deck (or upright
        in shallow water) is never called a swimmer or floater.
        """
        for d in detections:
            name = d["name"].lower()
            if name not in ("floating", "swimming"):
                continue
            x1, y1, x2, y2 = d["xyxy"]
            bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
            if name == "floating":
                posture_ok = bw >= self.floating_lying_aspect * bh
            else:
                posture_ok = bh <= self.swimming_max_upright_aspect * bw
            if not posture_ok or not self._in_pool(frame, d["xyxy"], zones_px, orange_px, use_zones):
                d["name"] = "Normal"

    def _relabel_floating(self, detections: list, zones_px, orange_px, use_zones: bool):
        """Rewrite flat Normal/Swimming boxes to Floating (model often confuses floaters as swimming)."""
        floats = [
            d for d in detections
            if d["name"].lower() == "floating" and d["conf"] >= self.floating_conf
        ]
        pool_drawn = use_zones and any(z["enabled"] and len(z["points"]) >= 3 for z in zones_px.values())
        for d in detections:
            if d["alert"] or d["name"].lower() not in self.floating_from:
                continue
            x1, y1, x2, y2 = d["xyxy"]
            if pool_drawn and classify_zone((x1 + x2) / 2, y2, zones_px, orange_px) == "clear":
                continue
            travel = d.get("_travel")
            if travel is not None and travel > self.floating_max_travel:
                continue  # it is travelling through the water: a swimmer, not a floater
            rival = any(_box_overlap_of_smaller(d["xyxy"], f["xyxy"]) >= 0.5 for f in floats)
            # A flat box alone only means "floating" once it has been seen to stay put;
            # a swimmer in freestyle is just as flat.
            flat = (x2 - x1) >= self.floating_aspect * max(1.0, y2 - y1) and travel is not None
            if rival or flat:
                d["name"] = "Floating"

    def _stabilize_detections(self, detections: list[dict], now: float) -> list[dict]:
        """Use recent per-person votes so a single weak frame cannot change activity."""
        matched_tracks = set()
        stabilized = []
        for detection in sorted(detections, key=lambda item: item["conf"], reverse=True):
            best_id, best_score = None, 0.25
            for track_id, track in self._class_tracks.items():
                if track_id in matched_tracks or now - track["seen"] > self.gap_sec:
                    continue
                overlap = _box_overlap_of_smaller(detection["xyxy"], track["box"])
                iou = _box_iou(detection["xyxy"], track["box"])
                score = overlap + iou * 0.25
                if score >= best_score:
                    best_id, best_score = track_id, score
            if best_id is None:
                best_id = self._next_class_track
                self._next_class_track += 1
                self._class_tracks[best_id] = {
                    "box": detection["xyxy"], "seen": now,
                    "history": deque(maxlen=32), "stable": None,
                }
            matched_tracks.add(best_id)
            track = self._class_tracks[best_id]
            track.update(box=detection["xyxy"], seen=now)
            track["history"].append((now, detection["name"], float(detection["conf"])))
            history = [entry for entry in track["history"] if now - entry[0] <= self.class_window]

            scores, hits, totals = {}, {}, {}
            for _, name, confidence in history:
                scores[name] = scores.get(name, 0.0) + confidence
                hits[name] = hits.get(name, 0) + 1
                totals[name] = totals.get(name, 0.0) + confidence
            candidate = max(scores, key=scores.get)
            candidate_mean = totals[candidate] / hits[candidate]
            required_hits = self.drowning_confirm_hits if candidate == "Drowning" else self.class_confirm_hits
            candidate_ready = hits[candidate] >= required_hits
            if candidate == "Drowning":
                candidate_ready = candidate_ready and candidate_mean >= self.drowning_class_conf

            stable = track["stable"]
            if stable is None:
                # Require the configured evidence count before accepting an
                # ordinary activity class. Drowning may intentionally use one
                # confident hit for immediate safety response.
                if candidate_ready:
                    stable = candidate
            elif candidate != stable and candidate_ready:
                stable_score = scores.get(stable, 0.0)
                if stable_score == 0 or scores[candidate] >= stable_score * self.class_switch_margin:
                    stable = candidate
            track["stable"] = stable
            if stable is None:
                continue

            stable_confidences = [confidence for _, name, confidence in history if name == stable]
            if stable_confidences:
                stable_conf = sum(stable_confidences) / len(stable_confidences)
                track["stable_conf"] = stable_conf
            else:
                # The settled class has no votes left in this window (slow
                # inference). Keep its last confidence instead of dividing by zero,
                # which used to throw away the whole inference cycle.
                stable_conf = track.get("stable_conf", float(detection["conf"]))
            # Use drowning_class_conf so a confirmed Drowning label can arm the
            # alert/siren path even when overall confidence_threshold is higher.
            drowning_alert = (
                stable == "Drowning"
                and stable_conf >= min(self.conf, self.drowning_class_conf)
            )
            stabilized.append({
                **detection,
                "name": stable,
                "conf": round(stable_conf, 2),
                "alert": drowning_alert,
                # Keeps live CCTV drowning alerts distinct when pose has no person track yet.
                "activity_track_id": best_id,
            })

        self._class_tracks = {
            track_id: track for track_id, track in self._class_tracks.items()
            if now - track["seen"] <= self.gap_sec
        }
        return stabilized

    def _latch_for(self, xyxy):
        # IoU so a small box beside the swimmer doesn't inherit the label
        best, best_iou = None, 0.3
        for latch in self._latches:
            iou = _box_iou(xyxy, latch["xyxy"])
            if iou >= best_iou:
                best, best_iou = latch, iou
        return best

    def _apply_drowning_latch(self, labels: list, boxes: list, now: float) -> tuple[list, list]:
        """Hold the Drowning label on a person for latch_sec after the last real Drowning call."""
        self._latches = [l for l in self._latches if now < l["until"]]
        for box in boxes:
            latch = self._latch_for(box["xyxy"])
            if latch is None:
                latch = {}
                self._latches.append(latch)
            latch.update(
                xyxy=box["xyxy"],
                until=now + self.latch_sec,
                conf=box["conf"],
                seen=now,
                activity_track_id=box.get("activity_track_id"),
            )

        held_labels = []
        for box in labels:
            latch = None if box["alert"] else self._latch_for(box["xyxy"])
            if latch is None:
                held_labels.append(box)
                continue
            held = {
                **box,
                "name": "Drowning",
                "alert": True,
                "latched": True,
                "conf": latch["conf"],
                "activity_track_id": box.get("activity_track_id", latch.get("activity_track_id")),
            }
            latch.update(xyxy=box["xyxy"], seen=now)
            held_labels.append(held)
            boxes.append(held)

        for latch in self._latches:
            if latch["seen"] == now or now - latch["seen"] > self.gap_sec:
                continue
            held = {
                "xyxy": latch["xyxy"],
                "conf": latch["conf"],
                "name": "Drowning",
                "alert": True,
                "latched": True,
                "activity_track_id": latch.get("activity_track_id"),
            }
            held_labels.append(held)
            boxes.append(held)
        return held_labels, boxes

    def _crop_pass_detections(self, frame, reports: list, detections: list, min_conf: float) -> list[dict]:
        """Classify each tracked person on its own upscaled crop (far and crowded swimmers)."""
        if not self.crop_pass or not reports:
            return []
        h, w = frame.shape[:2]
        people = []
        for r in reports:
            xy = r.get("xyxy")
            if xy is None:
                continue
            box = [float(v) for v in xy]
            if box[2] - box[0] < 8 or box[3] - box[1] < 8:
                continue
            # The full-frame pass already caught this one.
            if any(
                d["name"] == "Drowning" and d["conf"] >= self.drowning_class_conf
                and _box_overlap_of_smaller(box, d["xyxy"]) >= 0.5
                for d in detections
            ):
                continue
            people.append(box)
        # Smallest (farthest) first: those are the ones the full frame pass misses.
        people.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
        crops, meta = [], []
        for box in people[: self.crop_pass_max]:
            bw, bh = box[2] - box[0], box[3] - box[1]
            cx1, cy1 = max(0, int(box[0] - bw * self.crop_pass_pad)), max(0, int(box[1] - bh * self.crop_pass_pad))
            cx2, cy2 = min(w, int(box[2] + bw * self.crop_pass_pad)), min(h, int(box[3] + bh * self.crop_pass_pad))
            if cx2 - cx1 < 8 or cy2 - cy1 < 8:
                continue
            crops.append(frame[cy1:cy2, cx1:cx2])
            meta.append((cx1, cy1, box))
        if not crops:
            return []
        results = self.model.predict(crops, conf=min_conf, imgsz=self.crop_pass_imgsz, verbose=False)
        found = []
        for res, (ox, oy, person) in zip(results, meta):
            if res.boxes is None or not len(res.boxes):
                continue
            for xyxy, cls, c in zip(
                res.boxes.xyxy.cpu().numpy(),
                res.boxes.cls.cpu().numpy().astype(int),
                res.boxes.conf.cpu().numpy(),
            ):
                mapped = [float(xyxy[0]) + ox, float(xyxy[1]) + oy, float(xyxy[2]) + ox, float(xyxy[3]) + oy]
                # Only the person this crop is about, not a neighbour who is also in it.
                if _box_overlap_of_smaller(mapped, person) < 0.5:
                    continue
                name = self.activity_names.get(str(self.model.names.get(int(cls), cls)).strip().lower())
                if name is None:
                    continue
                found.append({
                    "xyxy": mapped,
                    "conf": round(float(c), 2),
                    "name": name,
                    "alert": int(cls) in self.class_ids and c >= self.conf,
                })
        return found

    def update(self, frame, reports: list, zcfg: dict, now: float, use_zones: bool = True) -> list[dict]:
        """Return {id, zone, conf} for each person whose distress just outlasted hold_sec."""
        if now - self._last_run < self.interval:
            return []
        dt = now - self._last_run
        if 0 < dt <= 6.0:  # ignore pauses (video restarts, stalls)
            self._infer_dt = 0.6 * self._infer_dt + 0.4 * dt
            self._adapt_windows()
        self._last_run = now

        min_conf = min(self.conf, self.display_conf) if self.show_all else self.conf
        result = self.model.predict(
            frame, conf=min(min_conf, self.floating_conf), imgsz=self.imgsz, verbose=False
        )[0]
        boxes, labels, water = [], [], []
        detections = []
        h, w = frame.shape[:2]
        zones_px = zone_pixels(zcfg, w, h)
        orange_px = zcfg.get("orange_proximity", 0.02) * w
        if result.boxes is not None and len(result.boxes):
            for xyxy, cls, c in zip(
                result.boxes.xyxy.cpu().numpy(),
                result.boxes.cls.cpu().numpy().astype(int),
                result.boxes.conf.cpu().numpy(),
            ):
                detections.append({
                    "xyxy": [float(v) for v in xyxy],
                    "conf": round(float(c), 2),
                    "name": self.activity_names.get(
                        str(self.model.names.get(int(cls), cls)).strip().lower()
                    ),
                    "alert": int(cls) in self.class_ids and c >= self.conf,
                })
        # This model is trained for these four swimmer states. Do not expose an
        # accidental/unknown class id as a misleading activity label.
        detections = [d for d in detections if d["name"] is not None]
        detections.extend(self._crop_pass_detections(frame, reports, detections, min(min_conf, self.floating_conf)))
        detections = [
            d for d in detections
            if self.box_area_allowed(d["xyxy"], w, h, use_zones)
        ]
        if self.splash_filter:
            detections = self._reject_small_splashes(detections, frame, reports, now)
        if self.debug and now - self._debug_at >= 1.0:
            self._debug_at = now
            raw = ", ".join(f"{d['name']} {d['conf']:.2f}" for d in detections) or "nothing"
            print(f"[activity] raw model output: {raw}")
        swim_candidates = self._pose_swim_candidates(detections, reports, frame, zones_px, orange_px, use_zones)
        self._measure_movement(detections + swim_candidates, now)
        if self.floating_relabel:
            self._relabel_floating(detections, zones_px, orange_px, use_zones)
        self._enforce_floating_rules(detections, frame, zones_px, orange_px, use_zones)
        self._apply_movement_rules(detections)
        # A person in the water whom the activity model did not label, but who is
        # clearly travelling, is a swimmer.
        detections.extend(
            c for c in swim_candidates
            if c.get("_travel") is not None and c["_travel"] > self.floating_max_travel
        )
        detections = [d for d in detections if d["conf"] >= min_conf]
        kept = []
        # A Drowning box is kept even when a higher-confidence Floating/Normal box
        # covers the same person; otherwise the safer label always lost.
        for box in sorted(detections, key=lambda b: (b["name"] == "Drowning", b["conf"]), reverse=True):
            if not any(_box_overlap_of_smaller(box["xyxy"], k["xyxy"]) >= self.duplicate_overlap for k in kept):
                kept.append(box)
        kept = self._stabilize_detections(kept, now)
        for box in kept:
            if box["name"].lower() in self.water_classes and box["conf"] >= self.display_conf:
                water.append(box)
            if box["alert"]:
                boxes.append(box)
                labels.append(box)
            elif self.show_all and box["conf"] >= self.display_conf:
                labels.append(box)

        if self.behavior:
            if self.splash_filter:
                # A small still blob in the water is a splash/foam patch, not a swimmer.
                min_area = self._min_person_area(reports, w, h)
                water_for_behavior = [
                    b for b in water
                    if (b["xyxy"][2] - b["xyxy"][0]) * (b["xyxy"][3] - b["xyxy"][1]) >= min_area
                ]
            else:
                water_for_behavior = water
            for box in self._still_in_water(water_for_behavior, zones_px, orange_px, use_zones, now):
                if box["alert"]:
                    box["behavior"] = True
                    continue
                flagged_box = {**box, "name": "Drowning", "alert": True, "behavior": True}
                replaced = False
                next_labels = []
                for label in labels:
                    if _box_overlap_of_smaller(label["xyxy"], box["xyxy"]) >= 0.5:
                        next_labels.append(flagged_box)
                        replaced = True
                    else:
                        next_labels.append(label)
                labels = next_labels
                if not replaced:
                    labels.append(flagged_box)
                if not any(
                    b.get("alert") and _box_overlap_of_smaller(b["xyxy"], flagged_box["xyxy"]) >= 0.5
                    for b in boxes
                ):
                    boxes.append(flagged_box)
        labels, boxes = self._apply_drowning_latch(labels, boxes, now)
        self.boxes, self.labels, self.boxes_at = boxes, labels, now

        # Streaks follow the drowning model's own box track. The pose tracker's id
        # for the same swimmer flips (primary model, secondary model, no match),
        # and keying on it restarted the hold every time, so a clear 11 s
        # drowning never alerted.
        seen: dict[str, dict] = {}
        for box in boxes:
            activity_tid = int(box.get("activity_track_id") or 0)
            owner = self._owner(box["xyxy"], reports)
            if owner is not None:
                pid, zone = int(owner["id"]), owner["zone"]
            else:
                x1, y1, x2, y2 = box["xyxy"]
                # Negative ids: one streak per drowning track, not every miss mapped to #0.
                pid = -activity_tid if activity_tid > 0 else UNTRACKED_PERSON_ID
                zone = classify_zone((x1 + x2) / 2, y2, zones_px, orange_px)
            key = f"a{activity_tid}" if activity_tid > 0 else f"p{pid}"
            if pid < 0:
                # Keep the last real person id seen for this track.
                pid = (self._streak_info.get(key) or {}).get("id", pid)
            if key not in seen or box["conf"] > seen[key]["conf"]:
                prev = seen.get(key) or {}
                seen[key] = {"id": pid, "zone": zone, "conf": box["conf"],
                             "behavior": prev.get("behavior", False), "latched": prev.get("latched", True)}
            seen[key]["behavior"] = seen[key]["behavior"] or bool(box.get("behavior"))
            seen[key]["latched"] = seen[key]["latched"] and bool(box.get("latched"))

        for key in [k for k, (_, last) in self._streaks.items() if now - last > self.gap_sec]:
            del self._streaks[key]
            self._streak_info.pop(key, None)

        flagged = []
        for key, hit in seen.items():
            latched = hit.pop("latched")
            if latched and key not in self._streaks:
                continue
            streak = self._streaks.setdefault(key, [now, now])
            streak[1] = now
            self._streak_info[key] = {"id": hit["id"], "zone": hit.get("zone"), "conf": hit.get("conf")}
            if now - streak[0] < self.hold_sec:
                continue
            if now - self._fired.get(key, -1e9) < self.rearm_sec:
                continue
            self._fired[key] = now
            flagged.append(hit)
        return flagged

    def activity_poses(self, frame, pose_model, existing_people: list, kpt_conf: float, imgsz: int) -> list:
        """Recover swimmer keypoints by enlarging activity-detector boxes."""
        if pose_model is None or not self.labels:
            self.poses = []
            return []
        h, w = frame.shape[:2]
        candidates = []
        for label in sorted(self.labels, key=lambda item: item["conf"], reverse=True):
            if any(
                _box_overlap_of_smaller(label["xyxy"], person["xyxy"]) >= 0.3
                or _box_iou(label["xyxy"], person["xyxy"]) >= 0.12
                for person in existing_people
            ):
                continue
            x1, y1, x2, y2 = label["xyxy"]
            pad_x = max(30.0, (x2 - x1) * 0.35)
            pad_y = max(30.0, (y2 - y1) * 0.35)
            ax1, ay1 = max(0, int(x1 - pad_x)), max(0, int(y1 - pad_y))
            ax2, ay2 = min(w, int(x2 + pad_x)), min(h, int(y2 + pad_y))
            crop = frame[ay1:ay2, ax1:ax2]
            if crop.size:
                candidates.append((crop, ax1, ay1, label))
            if len(candidates) >= self.max_pose_crops:
                break
        if not candidates:
            self.poses = []
            return []

        results = pose_model.predict(
            [item[0] for item in candidates],
            conf=self.pose_crop_conf,
            imgsz=imgsz,
            verbose=False,
        )
        recovered = []
        for result, (_, ox, oy, label) in zip(results, candidates):
            if result.boxes is None or not len(result.boxes) or result.keypoints is None:
                continue
            xyxy = result.boxes.xyxy.cpu().numpy()
            confs = result.boxes.conf.cpu().numpy()
            kxy = result.keypoints.xy.cpu().numpy()
            kcf = result.keypoints.conf.cpu().numpy() if result.keypoints.conf is not None else None
            best = None
            for index, box in enumerate(xyxy):
                global_box = [box[0] + ox, box[1] + oy, box[2] + ox, box[3] + oy]
                overlap = _box_overlap_of_smaller(global_box, label["xyxy"])
                iou = _box_iou(global_box, label["xyxy"])
                if overlap < 0.25 and iou < 0.08:
                    continue
                score = overlap + iou * 0.25 + float(confs[index]) * 0.1
                if best is None or score > best[0]:
                    best = (score, index)
            if best is None:
                continue
            index = best[1]
            points = kxy[index].copy()
            points[:, 0] += ox
            points[:, 1] += oy
            point_conf = None if kcf is None else kcf[index]
            visible = len(points) if point_conf is None else int((point_conf >= kpt_conf).sum())
            box = xyxy[index]
            global_box = np.array([box[0] + ox, box[1] + oy, box[2] + ox, box[3] + oy])
            if visible >= 3 and looks_like_person(
                float(confs[index]), point_conf, self._person_filter, global_box, points
            ):
                recovered.append({
                    "kxy": points,
                    "kcf": point_conf,
                    "xyxy": global_box,
                    "activity": dict(label),
                })
        self.poses = recovered
        return recovered


class DrowningPoseDiagnostics:
    """Evaluates real-time YOLOv11-Pose drowning indicators per tracked swimmer."""

    DISPLACEMENT_WINDOW_SEC = 7.0
    MOTION_WINDOW_SEC = 3.0
    BOB_WINDOW_SEC = 4.5
    HISTORY_MAX_SEC = 8.5
    LOST_TRACK_SEC = 10.0
    UPRIGHT_MAX_TILT_DEG = 38.0
    STATIONARY_MAX_BODY_LENGTHS = 0.45
    HEAD_INDICES = (0, 1, 2, 3, 4)
    LIMB_INDICES = (7, 8, 9, 10, 13, 14, 15, 16)

    def __init__(self, hold_sec: float = 5.0, gap_sec: float = 2.0):
        self.hold_sec = float(hold_sec)
        self.gap_sec = float(gap_sec)
        self._tracks: dict[int | str, dict] = {}
        self._distress: dict[int | str, list[float]] = {}

    def reset(self):
        self._tracks.clear()
        self._distress.clear()

    @staticmethod
    def _mean_visible(kxy, kcf, indices: tuple[int, ...], kpt_conf: float):
        if kxy is None:
            return None
        pts = []
        for idx in indices:
            if idx >= len(kxy):
                continue
            x, y = float(kxy[idx][0]), float(kxy[idx][1])
            conf = float(kcf[idx]) if kcf is not None and idx < len(kcf) else 1.0
            if x > 1.0 and y > 1.0 and conf >= kpt_conf:
                pts.append((x, y))
        if not pts:
            return None
        return (
            sum(p[0] for p in pts) / len(pts),
            sum(p[1] for p in pts) / len(pts),
        )

    def _skeletal_orientation(self, xyxy, kxy, kcf, kpt_conf: float) -> dict:
        x1, y1, x2, y2 = (float(v) for v in xyxy)
        bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
        shoulders = self._mean_visible(kxy, kcf, (5, 6), kpt_conf)
        hips = self._mean_visible(kxy, kcf, (11, 12), kpt_conf)
        tilt_deg = None
        if shoulders is not None and hips is not None:
            dx = abs(hips[0] - shoulders[0])
            dy = abs(hips[1] - shoulders[1])
            if math.hypot(dx, dy) >= 2.0:
                tilt_deg = round(math.degrees(math.atan2(dx, max(1e-6, dy))), 1)
                upright = tilt_deg <= self.UPRIGHT_MAX_TILT_DEG
            else:
                upright = (bh / bw) >= 0.9
        else:
            upright = (bh / bw) >= 0.9

        detail = (
            f"Torso tilt {tilt_deg:.0f}° from vertical"
            if tilt_deg is not None
            else f"{'Vertical' if upright else 'Horizontal'} posture (aspect {bh / bw:.2f})"
        )
        return {
            "key": "skeletal_orientation",
            "label": "Skeletal Orientation",
            "status": "upright" if upright else "horizontal",
            "value": "Upright / vertical torso tilt" if upright else "Horizontal posture",
            "detail": detail,
            "tilt_deg": tilt_deg,
            "triggered": bool(upright),
        }

    def _movement_pattern(self, history: list[dict], kpt_conf: float, now: float, drowning_hit: bool) -> dict:
        window = [h for h in history if now - h["ts"] <= self.MOTION_WINDOW_SEC and h["kxy"] is not None]
        if len(window) < 2:
            status = "erratic" if drowning_hit else "minimal"
            return {
                "key": "movement_pattern",
                "label": "Movement Pattern",
                "status": status,
                "value": "Erratic, high-frequency limb motion" if status == "erratic" else "Evaluating limb motion",
                "detail": "Splash/activity distress cue" if status == "erratic" else "Collecting pose motion frames",
                "reversals_per_sec": 0.0,
                "intensity": 0.0,
                "triggered": status == "erratic",
            }

        prev_vel: dict[int, tuple[float, float]] = {}
        speeds: list[float] = []
        reversals = 0
        limb_pairs = 0
        for s0, s1 in zip(window, window[1:]):
            dt = s1["ts"] - s0["ts"]
            if dt <= 0.02 or dt > 1.5:
                continue
            size = max(1.0, s1["size"])
            min_step_px = max(3.0, 0.04 * size)
            k0, c0 = s0["kxy"], s0["kcf"]
            k1, c1 = s1["kxy"], s1["kcf"]
            for idx in self.LIMB_INDICES:
                if idx >= len(k0) or idx >= len(k1):
                    continue
                conf0 = float(c0[idx]) if c0 is not None else 1.0
                conf1 = float(c1[idx]) if c1 is not None else 1.0
                x0, y0 = float(k0[idx][0]), float(k0[idx][1])
                x1, y1 = float(k1[idx][0]), float(k1[idx][1])
                if min(x0, y0, x1, y1) <= 1.0 or conf0 < kpt_conf or conf1 < kpt_conf:
                    continue
                limb_pairs += 1
                dx, dy = x1 - x0, y1 - y0
                step = math.hypot(dx, dy)
                if step < min_step_px:
                    speeds.append(0.0)
                    continue
                vx, vy = (dx / size) / dt, (dy / size) / dt
                speeds.append(math.hypot(vx, vy))
                if idx in prev_vel:
                    pvx, pvy = prev_vel[idx]
                    if (vx * pvx < 0 and abs(vx) > 0.25 and abs(pvx) > 0.25) or (
                        vy * pvy < 0 and abs(vy) > 0.25 and abs(pvy) > 0.25
                    ):
                        reversals += 1
                prev_vel[idx] = (vx, vy)

        span = max(0.25, window[-1]["ts"] - window[0]["ts"])
        mean_speed = (sum(speeds) / len(speeds)) if speeds else 0.0
        reversals_per_sec = reversals / span
        if limb_pairs == 0 and drowning_hit:
            status = "erratic"
            detail = "High-churn splash obscuring limb keypoints"
        elif (reversals_per_sec >= 1.2 and mean_speed >= 0.35) or (reversals >= 3 and mean_speed >= 0.45) or (
            drowning_hit and mean_speed >= 0.25 and reversals >= 1
        ):
            status = "erratic"
            detail = f"{reversals_per_sec:.1f} reversals/s · intensity {mean_speed:.2f}/s"
        elif mean_speed >= 0.18:
            status = "rhythmic"
            detail = f"Steady stroke cadence · intensity {mean_speed:.2f}/s"
        else:
            status = "minimal"
            detail = f"Low limb motion · intensity {mean_speed:.2f}/s"

        return {
            "key": "movement_pattern",
            "label": "Movement Pattern",
            "status": status,
            "value": (
                "Erratic, high-frequency limb motion"
                if status == "erratic"
                else "Rhythmic strokes"
                if status == "rhythmic"
                else "Minimal limb motion"
            ),
            "detail": detail,
            "reversals_per_sec": round(reversals_per_sec, 2),
            "intensity": round(mean_speed, 2),
            "triggered": status == "erratic",
        }

    def _head_position(self, history: list[dict], now: float) -> dict:
        window = [h for h in history if now - h["ts"] <= self.BOB_WINDOW_SEC]
        cur = window[-1]
        bob_count = 0
        prev_state = None
        rels = [h["head_rel"] for h in window if h["head_rel"] is not None]
        for h in window:
            state = "low" if h["head_low"] else "high"
            if prev_state == "low" and state == "high":
                bob_count += 1
            prev_state = state
        if bob_count == 0 and len(rels) >= 3:
            if max(rels) - min(rels) >= 0.10 and min(rels) <= 0.14:
                bob_count = 1

        triggered = bool(cur["head_low"] or bob_count >= 1)
        if bob_count >= 1:
            detail = f"{bob_count} bob cycle{'s' if bob_count != 1 else ''} in {self.BOB_WINDOW_SEC:g}s"
        elif cur["head_low"]:
            detail = (
                "Head submerged / occluded at waterline"
                if not cur["head_visible"]
                else "Head at or below shoulder waterline"
            )
        else:
            detail = "Airway clearly above waterline"

        return {
            "key": "head_position",
            "label": "Head Position",
            "status": "bobbing" if triggered else "above_water",
            "value": (
                "Airway/head near or below waterline (bobbing)"
                if triggered
                else "Head clearly above waterline"
            ),
            "detail": detail,
            "bob_count": bob_count,
            "triggered": triggered,
        }

    def _spatial_displacement(self, history: list[dict], now: float, drowning_hit: bool) -> dict:
        window = [h for h in history if now - h["ts"] <= self.DISPLACEMENT_WINDOW_SEC]
        span = max(0.0, window[-1]["ts"] - window[0]["ts"])
        if len(window) < 2:
            return {
                "key": "spatial_displacement",
                "label": "Spatial Displacement",
                "status": "stationary" if drowning_hit else "evaluating",
                "value": (
                    "Stationary / lack of forward movement (7s)"
                    if drowning_hit
                    else "Measuring 7-second displacement"
                ),
                "detail": f"0.00 body lengths over {span:.1f}s / {self.DISPLACEMENT_WINDOW_SEC:g}s",
                "net_body_lengths": 0.0,
                "window_sec": round(span, 1),
                "target_window_sec": self.DISPLACEMENT_WINDOW_SEC,
                "triggered": bool(drowning_hit),
            }

        head_slice = window[: min(2, len(window))]
        tail_slice = window[-min(2, len(window)) :]
        sx = sum(h["cx"] for h in head_slice) / len(head_slice)
        sy = sum(h["cy"] for h in head_slice) / len(head_slice)
        ex = sum(h["cx"] for h in tail_slice) / len(tail_slice)
        ey = sum(h["cy"] for h in tail_slice) / len(tail_slice)
        median_size = sorted(h["size"] for h in window)[len(window) // 2]
        net_bl = math.hypot(ex - sx, ey - sy) / max(1.0, median_size)
        stationary = net_bl <= self.STATIONARY_MAX_BODY_LENGTHS and (span >= 1.5 or drowning_hit)
        return {
            "key": "spatial_displacement",
            "label": "Spatial Displacement",
            "status": "stationary" if stationary else "travelling",
            "value": (
                "Stationary / lack of forward movement (7s)"
                if stationary
                else "Active forward movement"
            ),
            "detail": f"{net_bl:.2f} body lengths over {min(self.DISPLACEMENT_WINDOW_SEC, span):.1f}s / {self.DISPLACEMENT_WINDOW_SEC:g}s",
            "net_body_lengths": round(net_bl, 2),
            "window_sec": round(min(self.DISPLACEMENT_WINDOW_SEC, span), 1),
            "target_window_sec": self.DISPLACEMENT_WINDOW_SEC,
            "triggered": bool(stationary),
        }

    def _record_sample(self, track_key: int | str, xyxy, kxy, kcf, kpt_conf: float, now: float) -> list[dict]:
        x1, y1, x2, y2 = (float(v) for v in xyxy)
        bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
        size = max(bw, bh)
        head = self._mean_visible(kxy, kcf, self.HEAD_INDICES, kpt_conf)
        shoulders = self._mean_visible(kxy, kcf, (5, 6), kpt_conf)
        hips = self._mean_visible(kxy, kcf, (11, 12), kpt_conf)
        torso_visible = shoulders is not None or hips is not None
        head_rel = None
        if head is not None and shoulders is not None:
            head_rel = (shoulders[1] - head[1]) / bh
        elif head is not None:
            head_rel = ((y1 + 0.35 * bh) - head[1]) / bh
        head_low = (head is None and torso_visible) or (head_rel is not None and head_rel <= 0.10)

        entry = self._tracks.setdefault(track_key, {"history": deque(maxlen=160), "last_seen": now})
        entry["last_seen"] = now
        entry["history"].append({
            "ts": now,
            "cx": (x1 + x2) / 2.0,
            "cy": (y1 + y2) / 2.0,
            "bw": bw,
            "bh": bh,
            "size": size,
            "kxy": None if kxy is None else np.asarray(kxy, dtype=float).copy(),
            "kcf": None if kcf is None else np.asarray(kcf, dtype=float).copy(),
            "head_visible": head is not None,
            "head_rel": head_rel,
            "head_low": head_low,
        })
        while entry["history"] and now - entry["history"][0]["ts"] > self.HISTORY_MAX_SEC:
            entry["history"].popleft()
        return list(entry["history"])

    @staticmethod
    def _match_drowning_box(xyxy, labels: list[dict], boxes: list[dict]) -> dict | None:
        best, best_score = None, 0.25
        for candidate in boxes + labels:
            if str(candidate.get("name", "")).lower() != "drowning" and not candidate.get("alert"):
                continue
            cbox = candidate.get("xyxy")
            if cbox is None:
                continue
            overlap = _box_overlap_of_smaller(xyxy, cbox)
            iou = _box_iou(xyxy, cbox)
            score = overlap + iou * 0.25
            if score >= best_score:
                best, best_score = candidate, score
        return best

    def update(
        self,
        reports: list[dict],
        watcher: DrowningWatcher | None,
        kpt_conf: float,
        zcfg: dict | None,
        now: float,
        stable_id_fn=None,
    ) -> list[dict]:
        """Evaluate all 4 YOLOv11-Pose drowning indicators and return flagged individuals."""
        snap = watcher.diagnostic_snapshot(now) if watcher is not None else {
            "hold_sec": self.hold_sec,
            "gap_sec": self.gap_sec,
            "labels": [],
            "boxes": [],
            "poses": [],
            "streaks": [],
        }
        hold_sec = float(snap["hold_sec"])
        gap_sec = max(self.gap_sec, float(snap["gap_sec"]))
        streaks_by_pid = {}
        streaks_by_atid = {}
        for st in snap["streaks"]:
            info = st.get("info") or {}
            if "id" in info:
                pid = int(stable_id_fn(info["id"])) if stable_id_fn else int(info["id"])
                streaks_by_pid[pid] = st
            key = str(st.get("key") or "")
            if key.startswith("a") and key[1:].isdigit():
                streaks_by_atid[int(key[1:])] = st

        zones_enabled = bool(zcfg) and any(
            bool((zcfg.get(k) or {}).get("enabled")) and len((zcfg.get(k) or {}).get("points") or []) >= 3
            for k in ("yellow", "red", "orange")
        )

        # Prune stale pose history and distress timers.
        for key in [k for k, v in self._tracks.items() if now - v["last_seen"] > self.LOST_TRACK_SEC]:
            del self._tracks[key]
        for key in [k for k, (_, last) in self._distress.items() if now - last > gap_sec]:
            del self._distress[key]

        flagged: list[dict] = []
        claimed_atids: set[int] = set()
        claimed_pids: set[int] = set()

        for r in reports:
            xyxy = r.get("xyxy")
            if xyxy is None:
                continue
            raw_id = int(r["id"])
            pid = int(stable_id_fn(raw_id)) if stable_id_fn else raw_id
            matched_box = self._match_drowning_box(xyxy, snap["labels"], snap["boxes"])
            atid = int(matched_box.get("activity_track_id") or 0) if matched_box else 0
            streak = streaks_by_atid.get(atid) or streaks_by_pid.get(pid)
            drowning_hit = matched_box is not None or streak is not None

            history = self._record_sample(pid, xyxy, r.get("kxy"), r.get("kcf"), kpt_conf, now)
            orient = self._skeletal_orientation(xyxy, r.get("kxy"), r.get("kcf"), kpt_conf)
            motion = self._movement_pattern(history, kpt_conf, now, drowning_hit)
            head = self._head_position(history, now)
            disp = self._spatial_displacement(history, now, drowning_hit)

            indicators = {
                "skeletal_orientation": orient,
                "movement_pattern": motion,
                "head_position": head,
                "spatial_displacement": disp,
            }
            triggered_count = sum(1 for feat in indicators.values() if feat["triggered"])
            zone = r.get("zone") or "clear"
            in_water_zone = zone in ("red", "orange") or (not zones_enabled and zone == "clear")
            dynamic_distress = motion["triggered"] or head["triggered"]
            pose_distress = (
                orient["triggered"]
                and disp["triggered"]
                and dynamic_distress
                and (in_water_zone or zone == "yellow")
            )
            if not drowning_hit and not pose_distress:
                continue

            if atid > 0:
                claimed_atids.add(atid)
            claimed_pids.add(pid)

            timer_key = pid
            timer = self._distress.setdefault(timer_key, [now, now])
            timer[1] = now
            persistence = max(0.0, now - timer[0])
            if streak is not None:
                persistence = max(persistence, float(streak.get("elapsed_sec") or 0.0))

            model_conf = None
            if matched_box and matched_box.get("conf") is not None:
                model_conf = float(matched_box["conf"])
            elif streak and (streak.get("info") or {}).get("conf") is not None:
                model_conf = float(streak["info"]["conf"])
            pose_conf = float(r["conf"]) if r.get("conf") is not None else 0.55
            kinematic_conf = round(min(0.95, max(0.35, pose_conf * (0.55 + 0.1125 * triggered_count))), 2)
            confidence = round(max(model_conf or 0.0, kinematic_conf), 2) if model_conf is not None else kinematic_conf
            is_alert = bool(
                (streak and streak.get("fired"))
                or (persistence >= hold_sec and (pose_distress or (matched_box and matched_box.get("alert"))))
            )

            flagged.append({
                "tracking_id": pid,
                "zone": zone,
                "zone_label": ZONE_LABEL.get(zone, zone),
                "confidence": confidence,
                "confidence_source": "drowning_model" if model_conf is not None else "pose_kinematics",
                "persistence_sec": round(persistence, 1),
                "hold_sec": round(hold_sec, 1),
                "status": "alert" if is_alert else "monitoring",
                "triggered_count": triggered_count,
                "indicators": indicators,
            })

        # Also surface any drowning detection/streak without a primary pose report (e.g., crop pose or occlusion).
        for candidate in snap["boxes"] + snap["labels"]:
            if str(candidate.get("name", "")).lower() != "drowning" and not candidate.get("alert"):
                continue
            atid = int(candidate.get("activity_track_id") or 0)
            streak = streaks_by_atid.get(atid)
            info = (streak or {}).get("info") or {}
            pid = int(stable_id_fn(info["id"])) if ("id" in info and stable_id_fn) else int(info.get("id") or -atid or 0)
            if (atid > 0 and atid in claimed_atids) or (pid > 0 and pid in claimed_pids):
                continue
            if atid > 0:
                claimed_atids.add(atid)
            if pid > 0:
                claimed_pids.add(pid)

            xyxy = candidate.get("xyxy") or [0.0, 0.0, 40.0, 40.0]
            crop_pose = next(
                (
                    p for p in snap["poses"]
                    if p.get("xyxy") is not None and _box_overlap_of_smaller(xyxy, p["xyxy"]) >= 0.25
                ),
                None,
            )
            kxy = crop_pose["kxy"] if crop_pose else None
            kcf = crop_pose["kcf"] if crop_pose else None
            track_key = f"a{atid}" if atid > 0 else f"p{pid}"
            history = self._record_sample(track_key, xyxy, kxy, kcf, kpt_conf, now)
            orient = self._skeletal_orientation(xyxy, kxy, kcf, kpt_conf)
            motion = self._movement_pattern(history, kpt_conf, now, True)
            head = self._head_position(history, now)
            disp = self._spatial_displacement(history, now, True)
            indicators = {
                "skeletal_orientation": orient,
                "movement_pattern": motion,
                "head_position": head,
                "spatial_displacement": disp,
            }
            timer = self._distress.setdefault(track_key, [now, now])
            timer[1] = now
            persistence = max(now - timer[0], float((streak or {}).get("elapsed_sec") or 0.0))
            zone = info.get("zone") or "pool"
            flagged.append({
                "tracking_id": pid if pid > 0 else abs(atid),
                "zone": zone,
                "zone_label": ZONE_LABEL.get(zone, str(zone).upper()),
                "confidence": round(float(candidate.get("conf") or info.get("conf") or 0.5), 2),
                "confidence_source": "drowning_model",
                "persistence_sec": round(persistence, 1),
                "hold_sec": round(hold_sec, 1),
                "status": "alert" if (streak and streak.get("fired")) or persistence >= hold_sec else "monitoring",
                "triggered_count": sum(1 for feat in indicators.values() if feat["triggered"]),
                "indicators": indicators,
            })

        flagged.sort(key=lambda item: (item["status"] != "alert", -item["persistence_sec"], -item["confidence"]))
        return flagged


ACTIVITY_COLORS = {
    "drowning": (0, 0, 255),
    "floating": (0, 140, 255),
    "swimming": (255, 160, 30),
    "normal": (80, 175, 40),
}


def _draw_activity_label(frame, box: dict, x1: int, y1: int, y2: int, below_offset: int = 0):
    alert = bool(box.get("alert", True))
    name = str(box.get("name") or "Drowning")
    color = ACTIVITY_COLORS.get(name.lower(), (160, 160, 160))
    label = f"{name.upper() if alert else name} {box['conf']:.2f}"
    scale = 0.6 if alert else 0.5
    (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
    if alert:
        ty = max(th + 6, y1)
    else:
        ty = min(frame.shape[0] - 2, y2 + below_offset + th + 6)
    cv2.rectangle(frame, (x1, ty - th - 6), (x1 + tw + 6, ty), color, -1)
    cv2.putText(frame, label, (x1 + 3, ty - 4), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255), 2)


def draw_drowning_boxes(frame, boxes: list):
    for box in sorted(boxes, key=lambda b: bool(b.get("alert", True))):
        alert = bool(box.get("alert", True))
        color = ACTIVITY_COLORS.get(str(box.get("name") or "Drowning").lower(), (160, 160, 160))
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = (int(round(v)) for v in box["xyxy"])
        x1, x2 = max(0, min(w - 1, x1)), max(0, min(w - 1, x2))
        y1, y2 = max(0, min(h - 1, y1)), max(0, min(h - 1, y2))
        if x2 <= x1 or y2 <= y1:
            continue
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 3 if alert else 2)
        _draw_activity_label(frame, box, x1, y1, y2)


def match_activity_to_people(people: list, boxes: list) -> tuple[dict, list]:
    """Pair each tracked person with the activity box covering them; return (index -> box, unmatched)."""
    matched, claimed = {}, set()
    pxs = [[float(v) for v in person["xyxy"]] for person in people]
    pairs = []
    for i, box in enumerate(boxes):
        for index, px in enumerate(pxs):
            overlap = _box_overlap_of_smaller(px, box["xyxy"])
            iou = _box_iou(px, box["xyxy"])
            if overlap >= 0.25 or iou >= 0.08:
                # Overlap-of-smaller handles the expected difference between a
                # pose box and an activity-model box; IoU breaks close ties.
                pairs.append((overlap + iou * 0.25, float(box.get("conf", 0)), i, index))
    for _, _, i, index in sorted(pairs, reverse=True):
        if i in claimed or index in matched:
            continue
        claimed.add(i)
        matched[index] = boxes[i]
    # Keep every unclaimed model result. It may belong to a swimmer recovered
    # by crop-pose fallback, and must not silently lose its box or class label.
    unmatched = [box for i, box in enumerate(boxes) if i not in claimed]
    return matched, unmatched


def _keypoint_box(kxy, kcf, kpt_conf):
    if kxy is None:
        return None
    pts = np.asarray(kxy, float)
    ok = (pts[:, 0] > 1) & (pts[:, 1] > 1)
    if kcf is not None:
        ok &= np.asarray(kcf) >= kpt_conf
    if not ok.any():
        return None
    pts = pts[ok]
    return [pts[:, 0].min(), pts[:, 1].min(), pts[:, 0].max(), pts[:, 1].max()]


def resize_max_width(frame, max_width: int):
    if max_width <= 0:
        return frame
    h, w = frame.shape[:2]
    if w <= max_width:
        return frame
    scale = max_width / w
    return cv2.resize(frame, (max_width, int(h * scale)), interpolation=cv2.INTER_AREA)


def open_video_capture(path: Path | str):
    """Open an uploaded file with a decoder tuned for steady sequential playback."""
    cap = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    if not cap.isOpened():
        cap.release()
        cap = cv2.VideoCapture(str(path))
    if cap.isOpened():
        # Prefer a small decode buffer so loop/restart stays responsive.
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 2)
    return cap


def video_source_fps(cap) -> float:
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
    if not fps or fps < 1.0 or fps > 120.0:
        return 25.0
    return fps


class FrameGrabber:
    """Reads a capture on its own thread and keeps a short history of recent frames."""

    def __init__(
        self,
        cap,
        kind: str,
        max_width: int,
        publish_fps: float,
        source_path: Path | None = None,
        infer_max_width: int | None = None,
    ):
        self.cap = cap
        self.kind = kind
        self.source_path = source_path
        # Display JPEG can stay lean; inference keeps a wider frame so far CCTV people stay detectable.
        self.max_width = max_width
        self.infer_max_width = max(max_width, int(infer_max_width or max_width))
        self.failed = False

        self.ended = False
        self.loops = 0
        self._frame = None
        self._ts = 0.0
        self._seq = 0
        self._cond = threading.Condition()
        self._stop = False
        if kind == "video":
            src_fps = video_source_fps(cap)
            # Keep MJPEG near the file rate (capped) so uploads do not look like a slideshow.
            target_fps = min(max(float(publish_fps), 1.0), src_fps, VIDEO_MAX_STREAM_FPS)
            self._frame_interval = 1.0 / src_fps
            self._publish_interval = 1.0 / target_fps
            history_secs = max(2.0, VIDEO_MAX_DISPLAY_DELAY_SEC + 1.5)
            self._history: deque = deque(maxlen=max(24, int(target_fps * history_secs)))
            self.source_fps = src_fps
            self.publish_fps = target_fps
        else:
            self._frame_interval = 0.0
            self._publish_interval = 1.0 / max(float(publish_fps), 1.0)
            self._history = deque(maxlen=max(10, int(publish_fps * (MAX_DISPLAY_DELAY_SEC + 1))))
            self.source_fps = float(publish_fps)
            self.publish_fps = float(publish_fps)
        self._last_publish = 0.0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _reopen_video(self) -> bool:
        if not self.source_path:
            return False
        self.cap.release()
        self.cap = open_video_capture(self.source_path)
        return bool(self.cap.isOpened())

    def _run(self):
        fail = 0
        next_frame_at = time.time()
        while not self._stop:
            if self._frame_interval:
                delay = next_frame_at - time.time()
                if delay > 0:
                    time.sleep(min(delay, 0.05))
                    continue
            ok, frame = self.cap.read()
            if (not ok or frame is None) and self.kind == "video":
                self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                ok, frame = self.cap.read()
                if (not ok or frame is None) and self._reopen_video():
                    ok, frame = self.cap.read()
                if ok and frame is not None:
                    with self._cond:
                        self.loops += 1
                    next_frame_at = time.time() + self._frame_interval
                else:
                    with self._cond:
                        self.ended = True
                        self._cond.notify_all()
                    return

            if not ok or frame is None:
                fail += 1
                if fail > 30:
                    with self._cond:
                        self.failed = True
                        self._cond.notify_all()
                    return
                time.sleep(0.01)
                continue
            fail = 0
            now = time.time()
            if self.kind == "video":
                # Pace from the file timeline; skip only when the tunnel FPS is below source FPS.
                if now - self._last_publish < self._publish_interval * 0.85:
                    next_frame_at = max(next_frame_at + self._frame_interval, now)
                    continue
                next_frame_at = max(next_frame_at + self._frame_interval, now)
            elif now - self._last_publish < self._publish_interval * 0.9:
                continue
            self._last_publish = now
            frame = resize_max_width(frame, self.infer_max_width)
            with self._cond:
                self._seq += 1
                self._frame = frame
                self._ts = now
                self._history.append((self._seq, now, frame))
                self._cond.notify_all()

    def latest(self, after_seq: int, timeout: float = 1.0):
        """Newest (seq, capture time, frame) above after_seq, or (after_seq, 0.0, None) on timeout."""
        with self._cond:
            self._cond.wait_for(lambda: self._seq > after_seq or self.failed or self.ended or self._stop, timeout)
            if self._seq > after_seq:
                return self._seq, self._ts, self._frame
            return after_seq, 0.0, None

    @property
    def newest_seq(self) -> int:
        with self._cond:
            return self._seq

    def frames_between(self, after_seq: int, upto_seq: int) -> list:
        """Buffered (seq, capture time, frame) with after_seq < seq <= upto_seq, oldest first."""
        with self._cond:
            return [item for item in self._history if after_seq < item[0] <= upto_seq]

    def stop(self):
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        self._thread.join(timeout=2)
        self.cap.release()


def crowding_state(person_count: int, crowding_cfg: dict | None) -> dict:
    cfg = crowding_cfg or {}
    threshold = max(2, int(cfg.get("person_threshold", 5)))
    return {
        "crowded": bool(cfg.get("enabled", True)) and person_count >= threshold,
        "crowd_count": person_count,
        "crowd_threshold": threshold,
    }


def annotate_frame(frame, model, zcfg, tracker, conf, kpt_conf, imgsz: int,
                   supervision_cfg: dict | None = None,
                   crowding_cfg: dict | None = None,
                   calibrator: SpatialCalibrator | None = None,
                   after_hours: bool = False,
                   person_filter: dict | None = None,
                   tracker_cfg: str = "botsort.yaml",
                   secondary: dict | None = None):
    """Run pose track + supervision; return reports, the scene to draw, and supervision events.

    `secondary` ({"model", "conf", "imgsz", "filter"}) adds a general-purpose pose model
    that catches people the pool-trained model misses, such as people standing on the deck.
    """
    results = model.track(
        source=frame,
        conf=conf,
        iou=float((person_filter or {}).get("nms_iou", 0.7)),
        imgsz=imgsz,
        tracker=tracker_cfg,
        persist=True,
        verbose=False,
        stream=False,
    )
    reports = []
    if results:
        _, reports = process_result(
            results[0], zcfg, tracker, kpt_conf, persist=True,
            draw_zone_overlay=False, draw_people=False, person_filter=person_filter,
        )

    if secondary is not None:
        extra = secondary["model"].track(
            source=frame,
            conf=secondary["conf"],
            iou=float((secondary["filter"] or {}).get("nms_iou", 0.7)),
            imgsz=secondary["imgsz"],
            tracker=tracker_cfg,
            persist=True,
            classes=[0],
            verbose=False,
            stream=False,
        )
        if extra:
            _, extra_reports = process_result(
                extra[0], zcfg, tracker, kpt_conf, persist=True,
                draw_zone_overlay=False, draw_people=False,
                person_filter=secondary["filter"], id_offset=SECONDARY_ID_OFFSET,
            )
            for r in extra_reports:
                duplicate = any(
                    _box_overlap_of_smaller(
                        [float(v) for v in r["xyxy"]], [float(v) for v in p["xyxy"]],
                    ) >= 0.5
                    for p in reports
                )
                if duplicate:
                    # The pool model already has this person; do not track them twice.
                    tracker.states.pop(r["id"], None)
                else:
                    reports.append(r)

    if not reports:
        return [], {"people": [], "overlay": None, **crowding_state(0, crowding_cfg)}, []

    sup_enabled = bool(supervision_cfg and supervision_cfg.get('enabled', False))
    people = [
        {'id': r['id'], 'foot': r['foot'], 'zone': r['zone'], 'xyxy': r.get('xyxy')}
        for r in reports if r.get('foot')
    ]
    supervision_events = []
    if (sup_enabled or after_hours) and people:
        supervision_events = tracker.update_supervision(
            people, supervision_cfg or {}, calibrator, time.time(), after_hours=after_hours,
        )
    labels = {p['id']: supervision_label(p, tracker, sup_enabled or after_hours) for p in people}

    overlay = None
    if sup_enabled and not after_hours and people:
        overlay = {
            "people": [
                {
                    **p,
                    'supervision_data': {
                        **(p.get('supervision_data') or {}),
                        'supervised': (labels[p['id']] or {}).get('supervised', True),
                    },
                }
                for p in people
            ],
            "calibrator": calibrator,
            "threshold": float(supervision_cfg.get('threshold_meters', 0.7)),
        }

    draw_cache = []
    for r in reports:
        fx, fy, src, left, right = foot_point(r["xyxy"], r["kxy"], r["kcf"], kpt_conf)
        draw_cache.append({
            "track_id": r["id"],
            "xyxy": r["xyxy"],
            "foot": (fx, fy),
            "src": src,
            "left": left,
            "right": right,
            "kxy": r["kxy"],
            "kcf": r["kcf"],
            "zone": r["zone"],
            "event": r.get("event"),
            "supervision": labels.get(r["id"]),
        })

    for r in reports:
        label = labels.get(r["id"])
        r["supervision_status"] = label["status"] if label else None
        person = next((p for p in people if p["id"] == r["id"]), None)
        r["supervision_data"] = dict((person or {}).get("supervision_data") or {})

    return reports, {
        "people": draw_cache,
        "overlay": overlay,
        **crowding_state(len(draw_cache), crowding_cfg),
    }, supervision_events


def _lerp_point(p, q, t: float):
    if p is None or q is None:
        return p if t < 0.5 else q
    return tuple(float(a) + (float(b) - float(a)) * t for a, b in zip(p, q))


def _same_body(a, b) -> bool:
    """Whether two boxes with the same track ID can be one person moving between inferences."""
    a, b = [float(v) for v in a], [float(v) for v in b]
    size = max(1.0, min(a[2] - a[0], b[2] - b[0], a[3] - a[1], b[3] - b[1]))
    ca = ((a[0] + a[2]) / 2, (a[1] + a[3]) / 2)
    cb = ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
    return math.hypot(ca[0] - cb[0], ca[1] - cb[1]) <= size


def _blend_person(a: dict, b: dict, t: float, near: dict) -> dict:
    out = {
        **near,
        "xyxy": np.asarray(a["xyxy"], float) + (np.asarray(b["xyxy"], float) - np.asarray(a["xyxy"], float)) * t,
        "foot": _lerp_point(a["foot"], b["foot"], t),
        "left": _lerp_point(a["left"], b["left"], t),
        "right": _lerp_point(a["right"], b["right"], t),
    }
    if a["kxy"] is not None and b["kxy"] is not None:
        ka, kb = np.asarray(a["kxy"], float), np.asarray(b["kxy"], float)
        if ka.shape == kb.shape:
            ca = np.ones(len(ka)) if a["kcf"] is None else np.asarray(a["kcf"], float)
            cb = np.ones(len(kb)) if b["kcf"] is None else np.asarray(b["kcf"], float)
            valid_a = (ka[:, 0] > 1) & (ka[:, 1] > 1) & (ca > 0.01)
            valid_b = (kb[:, 0] > 1) & (kb[:, 1] > 1) & (cb > 0.01)
            both = valid_a & valid_b
            # Only interpolate a joint when both inference frames actually saw
            # it. Otherwise retain the nearest frame instead of drawing a limb
            # travelling to/from YOLO's missing-keypoint coordinate (0, 0).
            near_xy = np.asarray(near["kxy"], float).copy()
            blended = near_xy
            blended[both] = ka[both] + (kb[both] - ka[both]) * t
            out["kxy"] = blended
            if a["kcf"] is not None and b["kcf"] is not None:
                near_cf = np.asarray(near["kcf"], float).copy()
                near_cf[both] = np.minimum(ca[both], cb[both])
                out["kcf"] = near_cf
    return out


def attach_activity(results, result: dict | None, epoch: int):
    """Store a drowning-model result on the scene of the frame it was computed from."""
    if not result:
        return
    for scene in reversed(results):
        if scene.get("activity_seq") == result["seq"]:
            return
        if scene["seq"] == result["seq"] and scene.get("epoch") == epoch:
            scene.update(
                drowning=result["labels"], activity_poses=result["poses"],
                activity_seq=result["seq"], activity_ready_at=result["ready_at"],
            )
            return


def _activity_for(results: list, seq: int, ts: float) -> tuple[list, list]:
    """Drowning boxes and crop poses from the newest activity frame at or before `seq`."""
    done = [r for r in results if r.get("activity_seq") is not None and r["seq"] <= seq]
    if not done:
        return [], []
    src = done[-1]
    if ts - src["ts"] > ACTIVITY_SHOW_SEC:
        return [], []
    labels = src.get("drowning") or []
    poses = (src.get("activity_poses") or []) if ts - src["ts"] <= ACTIVITY_POSE_SHOW_SEC else []
    return labels, poses


def scene_at(results: list, seq: int, ts: float) -> dict:
    """Detections for a displayed frame, interpolated between the inferences on either side of it."""
    labels, poses = _activity_for(results, seq, ts)
    scene = _pose_scene_at(results, seq, ts)
    # Always keep pose people. Filtering them by activity IoU hid boxes/skeletons
    # whenever the drowning model lagged or returned poorly aligned boxes, while
    # supervision events could still fire from the unfiltered inference reports.
    return {**scene, "people": scene["people"], "drowning": labels, "activity_poses": poses}


def _pose_scene_at(results: list, seq: int, ts: float) -> dict:
    before = [r for r in results if r["seq"] <= seq]
    after = [r for r in results if r["seq"] >= seq]
    a = before[-1] if before else after[0]
    b = after[0] if after else a
    if a is b or b["ts"] <= a["ts"]:
        return a
    t = min(1.0, max(0.0, (ts - a["ts"]) / (b["ts"] - a["ts"])))
    if a.get("epoch") != b.get("epoch"):
        # Track ids restart when a video loops
        return a if t < 0.5 else b
    near, far = (a, b) if t < 0.5 else (b, a)
    far_people = {p["track_id"]: p for p in far["people"]}
    people = []
    for person in near["people"]:
        other = far_people.get(person["track_id"])
        if other is None or not _same_body(person["xyxy"], other["xyxy"]):
            people.append(person)
        else:
            pa, pb = (person, other) if near is a else (other, person)
            people.append(_blend_person(pa, pb, t, person))

    overlay = near.get("overlay")
    if overlay:
        feet = {p["track_id"]: p["foot"] for p in people}
        overlay = {**overlay, "people": [{**p, "foot": feet.get(p["id"], p["foot"])} for p in overlay["people"]]}
    return {
        "people": people,
        "overlay": overlay,
        "video": near.get("video", False),
        "crowded": near.get("crowded", False),
        "crowd_count": len(people),
        "crowd_threshold": near.get("crowd_threshold", 5),
    }


def render_scene(frame, scene: dict, kpt_conf, overlay_cfg: dict | None = None):
    """Paint the latest inference result (proximity lines, then people) onto a camera frame."""
    overlay_cfg = overlay_cfg or {}
    show_keypoints = bool(overlay_cfg.get("show_keypoints", False))
    show_foot_markers = bool(overlay_cfg.get("show_foot_markers", False))
    show_proximity_lines = bool(overlay_cfg.get("show_proximity_lines", True))
    show_supervision_indicator = bool(overlay_cfg.get("show_supervision_indicator", False))
    show_supervision_banner = bool(overlay_cfg.get("show_supervision_banner", False))
    out = frame.copy()
    overlay = scene.get("overlay")
    if overlay and show_proximity_lines:
        try:
            draw_supervision_overlay(out, overlay["people"], overlay["calibrator"], overlay["threshold"])
        except Exception:
            pass
    people = scene.get("people", [])
    activity, unmatched = match_activity_to_people(people, scene.get("drowning") or [])
    for index, item in enumerate(people):
        person_activity = activity.get(index)
        # When the four-class model matches this track, its trained activity box
        # is the one displayed. Pose keypoints remain internal for tracking,
        # zones, and proximity even when their visual overlay is disabled.
        display_box = person_activity["xyxy"] if person_activity is not None else item["xyxy"]
        draw_person(
            out,
            item["track_id"],
            display_box,
            item["foot"],
            item["src"],
            item["left"],
            item["right"],
            item["kxy"],
            item["kcf"],
            kpt_conf,
            item["zone"],
            item["event"],
            supervision_data=item.get("supervision"),
            activity=person_activity,
            show_keypoints=show_keypoints,
            show_foot_markers=show_foot_markers,
            show_supervision_indicator=show_supervision_indicator,
        )
    person_boxes = [[float(v) for v in item["xyxy"]] for item in people]
    for pose in scene.get("activity_poses", []):
        kbox = _keypoint_box(pose["kxy"], pose["kcf"], kpt_conf)
        if kbox is None:
            continue
        if any(_box_overlap_of_smaller(kbox, px) >= 0.3 for px in person_boxes):
            continue
        person_boxes.append(kbox)
        pose_activity = pose.get("activity")
        best_index = None
        best_score = 0.0
        for index, box in enumerate(unmatched):
            overlap = _box_overlap_of_smaller(kbox, box["xyxy"])
            iou = _box_iou(kbox, box["xyxy"])
            score = overlap + iou * 0.25
            if score > best_score and (overlap >= 0.25 or iou >= 0.08):
                best_index, best_score = index, score
        if best_index is not None:
            pose_activity = unmatched.pop(best_index)
        # Recovered swimmer: pose keypoints + optional activity class box.
        if pose_activity is not None:
            draw_drowning_boxes(out, [pose_activity])
        elif show_keypoints:
            skeleton_box = pose.get("xyxy") or kbox
            draw_skeleton(out, pose["kxy"], pose["kcf"], kpt_conf, bounds=skeleton_box)
        else:
            x1, y1, x2, y2 = (int(round(v)) for v in kbox)
            cv2.rectangle(out, (x1, y1), (x2, y2), (40, 180, 70), 2)
    draw_drowning_boxes(out, unmatched)
    unsupervised_count = sum(
        1 for item in people
        if (item.get("supervision") or {}).get("status") in ("unsupervised", "after_hours")
    )
    if show_supervision_banner and unsupervised_count:
        label = (
            "UNSUPERVISED PERSON DETECTED"
            if unsupervised_count == 1
            else f"{unsupervised_count} UNSUPERVISED PEOPLE DETECTED"
        )
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.62, 2)
        cv2.rectangle(out, (10, 10), (tw + 54, th + 30), COLORS["unsupervised"], -1)
        cv2.putText(out, "!", (23, th + 21), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (255, 255, 255), 2, cv2.LINE_AA)
        cv2.putText(out, label, (43, th + 20), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (255, 255, 255), 2, cv2.LINE_AA)
    if scene.get("crowded") and bool(overlay_cfg.get("show_crowding_label", False)):
        label = f"CROWDED  {int(scene.get('crowd_count', len(people)))} PEOPLE"
        cv2.rectangle(out, (12, 12), (260, 45), (20, 20, 210), -1)
        cv2.putText(out, label, (22, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2, cv2.LINE_AA)
    return out


def current_zcfg(fallback: dict, source_kind: str | None = None) -> dict:
    camera_id = UPLOAD_CAMERA_ID if (source_kind or _source_kind) == "video" else "CAM-01"
    with _zcfg_lock:
        return _zcfg_by_camera.get(camera_id, fallback)


def merge_detection(detection: dict, fallback: dict) -> dict:
    merged = dict(fallback)
    merged.update(detection)
    merged["coord_space"] = detection.get("coord_space", fallback.get("coord_space", "editor"))
    merged["editor_size"] = detection.get("editor_size", fallback.get("editor_size", [1000, 512]))
    merged["orange_proximity"] = detection.get(
        "orange_proximity", fallback.get("orange_proximity", 0.02)
    )
    return merged


def geofence_poll_loop(fallback: dict):
    """Pull independent live-CCTV and uploaded-video layouts from the dashboard."""
    last_revisions = {}
    while _running:
        for camera_id in ("CAM-01", UPLOAD_CAMERA_ID):
            try:
                separator = "&" if "?" in GEOFENCE_API else "?"
                url = f"{GEOFENCE_API}{separator}cameraId={camera_id}"
                with urlopen(url, timeout=2) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                detection = data.get("detection")
                revision = data.get("revision")
                if isinstance(detection, dict) and revision != last_revisions.get(camera_id):
                    merged = merge_detection(detection, fallback)
                    with _zcfg_lock:
                        _zcfg_by_camera[camera_id] = merged
                    last_revisions[camera_id] = revision
                    print(f"[stream] {camera_id} geofence rev={revision} synced from dashboard")
            except (URLError, TimeoutError, ValueError, OSError, json.JSONDecodeError):
                pass
        time.sleep(0.4)


def apply_rtsp_host(rtsp_url: str, host: str, port: int | None) -> str:
    """Swap the host/port in an RTSP URL, keeping credentials and stream path."""
    parts = urlsplit(rtsp_url)
    userinfo = ""
    if "@" in parts.netloc:
        userinfo = parts.netloc.rsplit("@", 1)[0] + "@"
    netloc = f"{userinfo}{host}:{port}" if port else f"{userinfo}{host}"
    return urlunsplit((parts.scheme or "rtsp", netloc, parts.path, parts.query, parts.fragment))


def effective_camera(camera: dict) -> dict:
    with _camera_lock:
        override = dict(_camera_override) if _camera_override else None
    if not override:
        return camera
    return {
        **camera,
        "rtsp_url": apply_rtsp_host(camera["rtsp_url"], override["ip"], override.get("port")),
    }


def rtsp_host_label(rtsp_url: str) -> str:
    parts = urlsplit(rtsp_url)
    return f"{parts.hostname or ''}:{parts.port or 554}"


_camera_fetch_warned = False


def fetch_camera_settings() -> tuple[str, int | None] | None:
    global _camera_fetch_warned
    try:
        with urlopen(CAMERA_SETTINGS_API, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (URLError, TimeoutError, ValueError, OSError, json.JSONDecodeError) as exc:
        if not _camera_fetch_warned:
            print(f"[stream] cannot read camera settings from {CAMERA_SETTINGS_API} ({exc}) — using the last known camera IP")
            _camera_fetch_warned = True
        return None
    _camera_fetch_warned = False
    ip = str(data.get("ipAddress") or "").strip()
    if not ip:
        return None
    port = data.get("rtspPort")
    return ip, (int(port) if port else None)


def set_camera_override(settings: tuple[str, int | None]):
    global _camera_override
    ip, port = settings
    with _camera_lock:
        _camera_override = {"ip": ip, "port": port}


def camera_poll_loop(initial: tuple[str, int | None] | None):
    """Pull the CCTV IP/port saved in dashboard Settings and trigger a reconnect on change."""
    last = initial
    while _running:
        time.sleep(3)
        settings = fetch_camera_settings()
        if settings is None or settings == last:
            continue
        set_camera_override(settings)
        last = settings
        print(f"[stream] camera IP changed to {settings[0]}:{settings[1]} from dashboard — reconnecting")
        _camera_changed.set()


def fetch_operating_hours() -> dict | None:
    try:
        with urlopen(OPERATING_HOURS_API, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (URLError, TimeoutError, ValueError, OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data.get("schedule"), dict) else None


def operating_hours_poll_loop():
    """Pull the schedule saved in dashboard Settings. Keeps the last good copy if the backend is down."""
    global _operating_hours
    last_revision = None
    while _running:
        hours = fetch_operating_hours()
        if hours is not None:
            with _hours_lock:
                _operating_hours = hours
            if hours.get("revision") != last_revision:
                state = "on" if hours.get("enabled") else "off"
                print(f"[stream] operating hours rev={hours.get('revision')} synced ({hours.get('timezone')}, after-hours rule {state})")
                last_revision = hours.get("revision")
        time.sleep(OPERATING_HOURS_POLL_SEC)


def after_hours_now() -> bool:
    global _after_hours_active
    with _hours_lock:
        hours = dict(_operating_hours) if _operating_hours else None
    active = is_after_hours(hours)
    if active != _after_hours_active:
        _after_hours_active = active
        print(f"[stream] {'AFTER HOURS — everyone in view is flagged unsupervised' if active else 'operating hours — proximity rule active'}")
    return active


def current_video() -> dict | None:
    with _video_lock:
        return dict(_video_override) if _video_override else None


def _remove_upload(path: Path | None):
    if not path:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def set_video(path: Path, name: str):
    global _video_override, _latest_jpeg
    with _video_lock:
        previous = _video_override["path"] if _video_override else None
        _video_override = {"path": path, "name": name}
    # Do not report/show the final CCTV frame as if it came from the upload
    # while the capture loop is changing sources.
    with _lock:
        _latest_jpeg = None
        _persisted_drowning.clear()
    with _lock:
        for key in [k for k in _event_last_seen if k[1]]:
            del _event_last_seen[key]
    _camera_changed.set()
    if previous and previous != path:
        # Let the capture loop release the old file before deleting it
        threading.Timer(3.0, _remove_upload, args=(previous,)).start()


def clear_video():
    global _video_override
    with _video_lock:
        previous = _video_override["path"] if _video_override else None
        _video_override = None
    with _lock:
        _persisted_drowning.clear()
    _camera_changed.set()
    if previous:
        threading.Timer(3.0, _remove_upload, args=(previous,)).start()


def verify_admin(auth_header: str) -> tuple[bool, str]:
    """Confirm the dashboard token belongs to an admin by asking the backend."""
    if not auth_header.startswith("Bearer "):
        return False, "Sign in as an admin to upload videos."
    token = auth_header[7:].strip()
    if not token:
        return False, "Sign in as an admin to upload videos."
    now = time.time()
    with _admin_verify_lock:
        cached_until = _admin_verify_cache.get(token, 0.0)
        if cached_until > now:
            return True, ""
        # Drop expired entries so the cache cannot grow without bound.
        expired = [key for key, until in _admin_verify_cache.items() if until <= now]
        for key in expired:
            _admin_verify_cache.pop(key, None)

    last_error = "Could not reach the backend to verify your admin session."
    for attempt in range(3):
        try:
            req = Request(ADMIN_VERIFY_API, headers={"Authorization": auth_header})
            with urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    with _admin_verify_lock:
                        _admin_verify_cache[token] = time.time() + _ADMIN_VERIFY_CACHE_SEC
                    return True, ""
                return False, f"Could not verify admin session ({resp.status})."
        except HTTPError as err:
            if err.code in (401, 403):
                return False, "Admin access only."
            if err.code == 503 and attempt < 2:
                time.sleep(1.2 * (attempt + 1))
                last_error = f"Could not verify admin session ({err.code})."
                continue
            return False, f"Could not verify admin session ({err.code})."
        except (URLError, TimeoutError, OSError):
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                continue
            return False, last_error
    return False, last_error


def load_camera_settings(cfg: dict) -> dict:
    cam = cfg.get("CAMERA") or {}
    fallback = cam.get("fallback_webcam", True)
    if isinstance(fallback, str):
        fallback = fallback.strip().lower() not in {"0", "false", "no"}
    source = str(cam.get("source") or "rtsp").strip().lower()
    if source in {"0", "webcam", "laptop"}:
        source = "webcam"
    return {
        "source": source,
        "rtsp_url": cam.get("rtsp_url") or DEFAULT_RTSP,
        "webcam_index": int(cam.get("webcam_index", 0)),
        "fallback_webcam": bool(fallback),
    }


def resolve_capture_kind(settings: dict) -> str:
    if settings["source"] == "webcam":
        return "webcam"
    return "rtsp"


def open_capture(kind: str, settings: dict):
    if kind == "webcam":
        index = settings["webcam_index"]
        print(f"[stream] opening webcam index {index}")
        cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
        if not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(index)
        return cap

    print(f"[stream] connecting to RTSP at {rtsp_host_label(settings['rtsp_url'])}...")
    # Same open path as test_tapo.py (default backend, not CAP_FFMPEG).
    cap = cv2.VideoCapture(settings["rtsp_url"])
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    return cap


def open_capture_interruptibly(kind: str, settings: dict):
    """Open a live camera without letting slow RTSP block an incoming upload."""
    finished = threading.Event()
    cancelled = threading.Event()
    result = {}

    def run():
        cap = open_capture(kind, settings)
        if cancelled.is_set():
            cap.release()
        else:
            result["cap"] = cap
        finished.set()

    threading.Thread(target=run, daemon=True).start()
    while not finished.wait(0.1):
        if _camera_changed.is_set():
            cancelled.set()
            return None
    return result.get("cap")


def capture_loop(cfg: dict):
    global _latest_jpeg, _latest_reports, _running, _source_kind, _active_camera_host, _event_quiet_sec, _crowded_active

    pose_cfg = cfg.get("POSE", {})
    track_cfg = cfg.get("TRACKING", {})
    _event_quiet_sec = float(track_cfg.get("event_quiet_sec", _event_quiet_sec))
    fallback_zcfg = cfg["ZONES"]
    camera = load_camera_settings(cfg)
    with _zcfg_lock:
        _zcfg_by_camera.setdefault("CAM-01", fallback_zcfg)
        _zcfg_by_camera.setdefault(UPLOAD_CAMERA_ID, fallback_zcfg)

    model_name = pose_cfg.get("model") or "yolo11n-pose.pt"
    pose_path = Path(model_name)
    if not pose_path.is_absolute():
        pose_path = SCRIPTS_DIR / pose_path
    conf = float(pose_cfg.get("confidence_threshold", 0.25))
    kpt_conf = float(pose_cfg.get("keypoint_confidence", 0.3))
    person_filter = person_filter_from_config(pose_cfg)
    tracker_path = SCRIPTS_DIR / str(pose_cfg.get("tracker") or "tracker.yaml")
    tracker_cfg = str(tracker_path) if tracker_path.exists() else "botsort.yaml"
    print(f"[stream] tracker: {tracker_cfg}")
    imgsz = int(pose_cfg.get("imgsz", 640))
    # Uploaded clips are usually closer than the pool CCTV: a smaller input keeps
    # pose fast enough for smooth playback on a CPU without losing swimmers.
    video_imgsz = int(pose_cfg.get("video_imgsz", imgsz))
    max_width = int(pose_cfg.get("max_width", 720))
    infer_max_width = int(pose_cfg.get("infer_max_width", max(max_width, 1280)))
    jpeg_quality = int(pose_cfg.get("jpeg_quality", 50))
    video_jpeg_quality = int(pose_cfg.get("video_jpeg_quality", max(jpeg_quality, 65)))
    stream_fps = max(1.0, float(pose_cfg.get("stream_fps", 10)))
    video_stream_fps = max(
        stream_fps,
        min(VIDEO_MAX_STREAM_FPS, float(pose_cfg.get("video_stream_fps", VIDEO_MAX_STREAM_FPS))),
    )
    max_infer_fps = max(0.5, float(pose_cfg.get("max_infer_fps", 8)))

    if not pose_path.exists():
        raise FileNotFoundError(f"Pose model not found: {pose_path}")
    print(f"[stream] loading pose model {pose_path}")
    model = YOLO(str(pose_path))
    kpt_shape = getattr(model.model, "kpt_shape", None)
    if model.task != "pose" or not kpt_shape:
        raise RuntimeError(
            f"POSE.model must be a YOLO pose/keypoint checkpoint; {pose_path.name} reports task={model.task!r}"
        )
    print(f"[stream] pose: keypoints={kpt_shape[0]} conf={conf:g} kpt_conf={kpt_conf:g}")

    # The pool-trained pose model is weak on people standing on the deck, so a
    # general pose model runs beside it and fills in whoever it misses.
    secondary = None
    secondary_name = str(pose_cfg.get("secondary_model") or "").strip()
    if secondary_name:
        secondary_path = Path(secondary_name)
        if not secondary_path.is_absolute():
            secondary_path = SCRIPTS_DIR / secondary_path
        if secondary_path.exists():
            secondary_model = YOLO(str(secondary_path))
            if secondary_model.task == "pose":
                secondary_conf = float(pose_cfg.get("secondary_confidence", 0.4))
                secondary = {
                    "model": secondary_model,
                    "conf": secondary_conf,
                    "imgsz": int(pose_cfg.get("secondary_imgsz", 640)),
                    "filter": {
                        **person_filter,
                        "min_confidence": secondary_conf,
                        "require_upper_body": True,
                        "min_keypoints": max(6, int(person_filter.get("min_keypoints", 3))),
                    },
                }
                print(f"[stream] secondary pose model {secondary_path.name} conf={secondary_conf:g}")
            else:
                print(f"[stream] WARN secondary model {secondary_path.name} is not a pose model — ignored")
        else:
            print(f"[stream] WARN secondary pose model {secondary_path} not found — ignored")

    drowning = None
    activity_pose_model = None
    drown_cfg = cfg.get("DROWNING", {})
    if drown_cfg.get("enabled", True):
        drown_path = Path(drown_cfg.get("model") or "drowning_best.pt")
        if not drown_path.is_absolute():
            drown_path = SCRIPTS_DIR / drown_path
        if drown_path.exists():
            print(f"[stream] loading drowning model {drown_path.name}")
            drowning_model = YOLO(str(drown_path))
            if drowning_model.task != "detect":
                raise RuntimeError(
                    f"DROWNING.model must be a YOLO detection checkpoint; "
                    f"{drown_path.name} reports task={drowning_model.task!r}"
                )
            actual_classes = {str(name).strip().lower() for name in drowning_model.names.values()}
            expected_classes = {"normal", "swimming", "floating", "drowning"}
            if actual_classes != expected_classes:
                raise RuntimeError(
                    f"DROWNING.model must contain exactly Normal, Swimming, Floating, and Drowning; "
                    f"{drown_path.name} reports {sorted(drowning_model.names.values())}"
                )
            drowning = DrowningWatcher(drowning_model, drown_cfg)
            if drown_cfg.get("pose_crop_fallback", True):
                activity_pose_model = YOLO(str(pose_path))
            drowning.start(activity_pose_model, kpt_conf, person_filter)
            print(
                f"[stream] drowning: classes={sorted(drowning.class_ids)} conf={drowning.conf:g} "
                f"hold={drowning.hold_sec:g}s fps={1 / drowning.interval:g} "
                f"labels={'all classes' if drowning.show_all else 'alerts only'} (>= {drowning.display_conf:g}) "
                f"behavior={'on' if drowning.behavior else 'off'} "
                f"(still {drowning.behavior_hold:g}s, travel <= {drowning.behavior_travel:g})"
            )
        else:
            print(f"[stream] WARN drowning model {drown_path} not found — drowning alerts are off")
    sup_cfg_init = cfg.get("SUPERVISION", {})
    diagnostics = DrowningPoseDiagnostics(
        hold_sec=float(drown_cfg.get("hold_sec", 5.0)),
        gap_sec=float(drown_cfg.get("gap_sec", 2.0)),
    )
    global _drowning_hold_sec
    _drowning_hold_sec = float(drown_cfg.get("hold_sec", 5.0))
    tracker = PersonTracker(
        cooldown_sec=float(track_cfg.get("alert_cooldown_sec", 3.0)),
        lost_sec=float(track_cfg.get("lost_track_sec", 2.0)),
        supervision_cooldown_sec=float(sup_cfg_init.get("alert_cooldown_sec", 10.0)),
    )

    calibrator_box: dict = {"key": None, "calibrator": None}

    for warn in validate_nesting(current_zcfg(fallback_zcfg)):
        print(f"[stream] WARN {warn}")

    print(
        f"[stream] speed: imgsz={imgsz} video_imgsz={video_imgsz} max_infer_fps={max_infer_fps:g} stream_fps={stream_fps:g} "
        f"video_stream_fps={video_stream_fps:g} infer_width={infer_max_width} "
        f"display_width={max_width} jpeg={jpeg_quality} video_jpeg={video_jpeg_quality}"
    )
    print("[stream] Yellow contains separate Red / Orange areas | pose + crossing alerts")

    def ensure_calibrator(frame, zcfg, supervision_cfg, source_kind):
        fh, fw = frame.shape[:2]
        calibration = cfg.get("UPLOAD_CALIBRATION", cfg.get("CALIBRATION", {})) \
            if source_kind == "video" else cfg.get("CALIBRATION", {})
        key = json.dumps([
            source_kind, fw, fh, calibration, zcfg.get("coord_space"), zcfg.get("editor_size"),
            (zcfg.get("red") or {}).get("points"), (zcfg.get("yellow") or {}).get("points"),
        ], default=str)
        if calibrator_box["key"] == key:
            return calibrator_box["calibrator"]
        try:
            calibrator = SpatialCalibrator.from_config(
                {**cfg, "CALIBRATION": calibration, "ZONES": zcfg}, fw, fh
            )
            mode = "surveyed homography" if calibrator.calibrated else "unavailable until surveyed calibration"
            print(f"[stream] SpatialCalibrator initialized ({fw}x{fh}) — proximity via {mode}")
        except Exception as cal_err:
            print(f"[stream] Calibrator init warning: {cal_err} — metric proximity unavailable")
            calibrator = SpatialCalibrator(
                pool_width_m=float(supervision_cfg.get('pool_real_width_meters', 15.0)),
                pool_length_m=float(supervision_cfg.get('pool_real_length_meters', 25.0)),
                frame_size=(fw, fh),
            )
        calibrator_box.update(key=key, calibrator=calibrator)
        return calibrator

    def reset_tracking():
        """Forget every track so a new source (or a video replay) raises its own alerts."""
        tracker.states.clear()
        for tracked_model in (model, (secondary or {}).get("model")):
            for yolo_tracker in getattr(getattr(tracked_model, "predictor", None), "trackers", None) or []:
                yolo_tracker.reset()
        reset_people()
        diagnostics.reset()
        _persisted_drowning.clear()
        with _lock:
            _latest_drowning_indicators.clear()
        if drowning:
            drowning.reset()

    def log_events(supervision_events, reports, seq: int, ts: float, drowning_events=()):
        def logged(entry):
            if entry and entry.get("is_alert"):
                _media.request(entry["id"], seq, ts)
            return entry

        conf_by_id = {r["id"]: r.get("conf") for r in reports}
        digest_supervision = False
        digest_drowning = False

        for sev in supervision_events:
            event_name = sev.get("event")
            pid = stable_person_id(sev["id"])
            zone = sev.get("zone")
            zone_label = ZONE_LABEL.get(zone, zone)
            if event_name == "UNSUPERVISED" and sev.get("is_alert"):
                with _digest_lock:
                    _open_unsupervised[pid] = {"id": pid, "zone": zone, "zone_label": zone_label}
                digest_supervision = True
                print(f"  [UNSUPERVISED] Person #{pid} | Zone: {zone} (digest)")
            elif event_name in ("SUPERVISED", "SUPERVISION_UNKNOWN") or (event_name == "UNSUPERVISED" and not sev.get("is_alert")):
                with _digest_lock:
                    if pid in _open_unsupervised:
                        del _open_unsupervised[pid]
                        digest_supervision = True
                # Keep a non-alert history row for supervised transitions only.
                if event_name in ("SUPERVISED", "SUPERVISION_UNKNOWN"):
                    supervision_data = dict(sev.get("supervision_data") or {})
                    nearest = supervision_data.get("nearest_person_id")
                    supervision_data["confidence"] = conf_by_id.get(sev["id"])
                    supervision_data["nearest_confidence"] = conf_by_id.get(nearest) if nearest is not None else None
                    if nearest is not None:
                        with _lock:
                            supervision_data["nearest_person_id"] = _person_alias.get(nearest, nearest)
                    push_event(sev["id"], sev["zone"], event_name, False, supervision_data)
            elif event_name == "AFTER_HOURS_PRESENCE" and sev.get("is_alert"):
                with _digest_lock:
                    _open_unsupervised[pid] = {
                        "id": pid, "zone": zone, "zone_label": zone_label or "After hours",
                    }
                digest_supervision = True
                print(f"  [AFTER_HOURS] Person #{pid} (digest)")
            elif sev.get("is_alert"):
                # Any other supervision alert still folds into the digest roster.
                with _digest_lock:
                    _open_unsupervised[pid] = {"id": pid, "zone": zone, "zone_label": zone_label}
                digest_supervision = True

        # Unsupervised only applies in the yellow zone: someone who walked from
        # yellow into red/orange is no longer part of the unsupervised roster.
        if reports and not after_hours_now():
            with _digest_lock:
                for r in reports:
                    if r.get("zone") in ("red", "orange"):
                        if _open_unsupervised.pop(stable_person_id(r["id"]), None) is not None:
                            digest_supervision = True

        for r in reports:
            if r.get("event") and logged(push_event(r["id"], r["zone"], r["event"], bool(r.get("is_alert")))):
                print(
                    f"  Person #{r['id']} | Zone: {ZONE_LABEL.get(r['zone'], r['zone'])} "
                    f"| Event: {r['event']}"
                )

        for d in drowning_events:
            if d.get("_sync_only"):
                continue
            pid = stable_person_id(d["id"])
            zone = d.get("zone")
            with _digest_lock:
                _open_drowning[pid] = {
                    "id": pid,
                    "zone": zone,
                    "zone_label": ZONE_LABEL.get(zone, zone),
                    "conf": d.get("conf"),
                }
            digest_drowning = True
            print(
                f"  [POSSIBLE_DROWNING] Person #{pid} "
                f"| Zone: {ZONE_LABEL.get(zone, zone)} | conf {float(d.get('conf') or 0):.2f} (digest)"
            )

        if digest_supervision:
            with _digest_lock:
                people = list(_open_unsupervised.values())
                prior_zones = {
                    key.split(":", 1)[1]
                    for key in _digest_signature
                    if key.startswith("supervision:") and _digest_signature.get(key) != "clear"
                }
            by_zone = {}
            for person in people:
                by_zone.setdefault(str(person.get("zone") or "pool"), []).append(person)
            for zone_key, zone_people in by_zone.items():
                entry = push_category_digest(
                    "supervision", "UNSUPERVISED", zone_people, zone_hint=zone_key
                )
                if logged(entry):
                    print(f"  [DIGEST supervision] {entry['title']} · {entry['meta']}")
            for zone_key in prior_zones - set(by_zone):
                entry = push_category_digest(
                    "supervision", "UNSUPERVISED", [], clear=True, zone_hint=zone_key
                )
                if logged(entry):
                    print(f"  [DIGEST supervision] {entry['title']} · {entry['meta']}")

        if digest_drowning or any(d.get("_sync_only") for d in drowning_events):
            with _digest_lock:
                people = list(_open_drowning.values())
            entry = push_category_digest(
                "drowning",
                "POSSIBLE_DROWNING",
                people,
                clear=not people,
            )
            if logged(entry):
                print(f"  [DIGEST drowning] {entry['title']} · {entry['meta']}")

    def inference_worker(grabber: FrameGrabber, results: deque, scene_lock: threading.Lock,
                         stop: threading.Event):
        global _latest_reports
        seq = 0
        loops = grabber.loops
        min_interval = 1.0 / max_infer_fps
        stats_at, runs, busy = time.time(), 0, 0.0
        while not stop.is_set():
            seq, ts, frame = grabber.latest(seq, timeout=0.5)
            if frame is None:
                if grabber.ended:
                    stop.wait(0.1)
                continue
            if grabber.loops != loops:
                loops = grabber.loops
                if grabber.kind == "video":
                    # Uploaded video is looping: keep tracking state so the same
                    # person is not re-detected as a new drowning event on the
                    # repeat. Incident emission is already suppressed by
                    # should_emit_events() for loops > 0.
                    print("[stream] uploaded video looped — keeping tracking state, suppressing new incidents")
                else:
                    reset_tracking()
                    print("[stream] camera changed — resetting tracking")
            started = time.time()
            try:
                zcfg = current_zcfg(fallback_zcfg, grabber.kind)
                supervision_cfg = cfg.get("SUPERVISION", {})
                reports, scene, supervision_events = annotate_frame(
                    frame, model, zcfg, tracker,
                    conf,
                    kpt_conf, video_imgsz if grabber.kind == "video" else imgsz,
                    supervision_cfg=supervision_cfg,
                    crowding_cfg=cfg.get("CROWDING", {}),
                    calibrator=ensure_calibrator(frame, zcfg, supervision_cfg, grabber.kind),
                    after_hours=after_hours_now(),
                    person_filter=person_filter,
                    tracker_cfg=tracker_cfg,
                    secondary=secondary,
                )
                sync_people(reports, frame.shape[1], time.time())
                drowning_events = []
                if drowning:
                    drowning.submit(
                        frame, reports, zcfg, scene["people"], seq, ts,
                        use_zones=True,
                    )
                    drowning_events = drowning.drain_events()
                    open_drown = drowning.open_alert_people()
                    with _digest_lock:
                        merged = {}
                        for hit in open_drown:
                            stable_id = stable_person_id(hit["id"])
                            prev = _open_drowning.get(stable_id) or {}
                            merged[stable_id] = {
                                **hit,
                                "id": stable_id,
                                "conf": prev.get("conf") if prev.get("conf") is not None else hit.get("conf"),
                            }
                        for hit in drowning_events:
                            pid = stable_person_id(hit["id"])
                            merged[pid] = {
                                "id": pid,
                                "zone": hit.get("zone"),
                                "zone_label": ZONE_LABEL.get(hit.get("zone"), hit.get("zone")),
                                "conf": hit.get("conf"),
                            }
                        roster_changed = set(merged) != set(_open_drowning)
                        _open_drowning.clear()
                        _open_drowning.update(merged)
                    if roster_changed and not drowning_events:
                        drowning_events = [{"id": -1, "zone": None, "conf": 0, "_sync_only": True}]
                scene.update(seq=seq, ts=ts, ready_at=time.time(), epoch=loops, video=grabber.kind == "video")
                diag_items = diagnostics.update(
                    reports, drowning, kpt_conf, zcfg, time.time(), stable_id_fn=stable_person_id,
                )
                with scene_lock:
                    results.append(scene)
                    if drowning:
                        attach_activity(results, drowning.latest_result(), loops)
                with _lock:
                    _latest_reports = [{**r, "event": None, "is_alert": False} for r in reports]
                    # Keep drowning indicators visible after distress ends.
                    # Merge currently-flagged indicators with previously-seen ones
                    # so the Live Monitoring panel continues to show them.
                    current_pids = set()
                    for item in diag_items:
                        pid = item.get("tracking_id")
                        if pid is not None:
                            current_pids.add(pid)
                            entry = dict(item)
                            entry.pop("cleared", None)
                            entry.pop("status", None)
                            entry["status"] = "alert" if item.get("status") == "alert" else "monitoring"
                            _persisted_drowning[pid] = entry
                    merged_items = list(diag_items)
                    for pid, item in _persisted_drowning.items():
                        if pid not in current_pids:
                            # If the indicator reached alert threshold before distress
                            # ended, keep it as a persistent drowning alert rather than
                            # marking it cleared.
                            persisted = float(item.get("persistence_sec") or 0.0)
                            hold = float(item.get("hold_sec") or 5.0)
                            was_alert = item.get("status") == "alert" or persisted >= hold
                            cleared_item = dict(item)
                            if was_alert:
                                cleared_item["status"] = "alert"
                                cleared_item["persisted_alert"] = True
                            else:
                                cleared_item["cleared"] = True
                                cleared_item["status"] = "cleared"
                            merged_items.append(cleared_item)
                    _latest_drowning_indicators[:] = merged_items
                    _crowded_active = bool(scene.get("crowded"))
                # Uploaded videos keep looping for dashboard playback, but
                # incidents and notifications are emitted only on the first pass.
                if should_emit_events(grabber.kind, loops):
                    log_events(supervision_events, reports, seq, ts)
                    if drowning_events:
                        log_events([], [], seq, ts, drowning_events)
            except Exception as exc:
                print(f"[stream] annotate error: {exc}")
            elapsed = time.time() - started
            runs, busy = runs + 1, busy + elapsed
            if time.time() - stats_at >= 30:
                print(f"[stream] inference {busy / runs * 1000:.0f} ms avg, {runs / (time.time() - stats_at):.1f}/s")
                stats_at, runs, busy = time.time(), 0, 0.0
            stop.wait(max(0.0, min_interval - elapsed))

    while _running:
        _camera_changed.clear()
        active = effective_camera(camera)
        video = current_video()
        if video:
            kind = "video"
            _source_kind = kind
            _active_camera_host = None
            print(f"[stream] playing uploaded video {video['name']}")
            cap = open_video_capture(video["path"])
            if not cap.isOpened():
                print("[stream] uploaded video could not be opened — returning to live CCTV")
                cap.release()
                clear_video()
                continue
        else:
            kind = resolve_capture_kind(active)
            _source_kind = kind
            _active_camera_host = rtsp_host_label(active["rtsp_url"]) if kind == "rtsp" else None
            cap = open_capture_interruptibly(kind, active)

        # An upload arrived while the live camera was still opening. Restart
        # the selection loop immediately so the uploaded file gets priority.
        if cap is None:
            continue

        if not cap.isOpened() and kind == "rtsp" and active["fallback_webcam"]:
            print("[stream] RTSP open failed — falling back to laptop webcam")
            cap.release()
            kind = "webcam"
            _source_kind = kind
            _active_camera_host = None
            cap = open_capture_interruptibly(kind, active)
            if cap is None:
                continue

        if not cap.isOpened():
            if kind == "webcam":
                print("[stream] webcam open failed — check that a camera is connected. Retry in 5s...")
            else:
                print("[stream] open failed — check IP / RTSP / password. Retry in 5s...")
            _camera_changed.wait(5)
            continue

        reset_tracking()
        _media.clear()
        grab_fps = video_stream_fps if kind == "video" else stream_fps
        encode_quality = video_jpeg_quality if kind == "video" else jpeg_quality
        print(f"[stream] connected ({kind}) — annotating frames for dashboard")
        grabber = FrameGrabber(
            cap,
            kind,
            max_width,
            grab_fps,
            source_path=video["path"] if video else None,
            infer_max_width=infer_max_width,
        )
        if kind == "video":
            print(
                f"[stream] upload playback {grabber.source_fps:.1f} fps source → "
                f"{grabber.publish_fps:.1f} fps MJPEG (delay {VIDEO_DISPLAY_DELAY_SEC * 1000:.0f} ms)"
            )
        # Keep enough pose scenes for the slower activity model to attach its
        # result to the exact source frame. Eight entries was too short on CPU
        # and silently discarded activity boxes before they could be drawn.
        results: deque = deque(maxlen=64)
        scene_lock = threading.Lock()
        stop_inference = threading.Event()
        worker = threading.Thread(
            target=inference_worker, args=(grabber, results, scene_lock, stop_inference), daemon=True,
        )
        worker.start()

        def publish_frame(frame, scene, seq: int, ts: float):
            annotated = render_scene(frame, scene, kpt_conf, cfg.get("OVERLAY", {})) if scene else frame
            # Annotate on the inference-sized frame, then downscale only for the MJPEG tunnel.
            display = resize_max_width(annotated, max_width)
            ok, buf = cv2.imencode(".jpg", display, [int(cv2.IMWRITE_JPEG_QUALITY), encode_quality])
            if ok:
                jpeg = buf.tobytes()
                publish_jpeg(jpeg)
                _media.add_frame(seq, ts, jpeg)

        shown_seq = 0
        publish_interval = 1.0 / grabber.publish_fps
        # Live CCTV adapts to pose readiness; uploads keep a fixed short lag for smooth motion.
        delay = VIDEO_DISPLAY_DELAY_SEC if kind == "video" else 0.25
        newest_result_seq = 0
        ended_at = None
        connected_at = delay_logged_at = time.time()
        while _running:
            if _camera_changed.is_set():
                with _lock:
                    _latest_jpeg = None
                break
            if grabber.failed:
                if kind == "video":
                    print("[stream] uploaded video decoder stopped — reopening the same video...")
                else:
                    print("[stream] lost stream — reconnecting...")
                break
            if grabber.ended:
                ended_at = ended_at or time.time()
                if shown_seq >= grabber.newest_seq or time.time() - ended_at > MAX_DISPLAY_DELAY_SEC + 1.0:
                    print("[stream] uploaded video could not be replayed — returning to live CCTV")
                    with _lock:
                        _latest_jpeg = None
                    clear_video()
                    break

            with scene_lock:
                snapshot = list(results)
            now = time.time()
            if not snapshot and now - connected_at < STALE_RESULT_SEC:
                # Publish one preview frame while the models warm up, but do not
                # let raw playback run ahead of the first inference result.
                if shown_seq == 0:
                    seq, ts, frame = grabber.latest(0, timeout=0.05)
                    if frame is not None:
                        shown_seq = seq
                        publish_frame(frame, None, seq, ts)
                else:
                    time.sleep(0.01)
                continue
            if not snapshot:
                # Model initialization or a slow first inference: keep the
                # preview frame instead of replacing it with an endless raw feed.
                time.sleep(0.02)
                continue

            if now - snapshot[-1]["ready_at"] > STALE_RESULT_SEC:
                # Never advance to unannotated frames after AI has started.
                # On CPU the trained models can take longer than three seconds;
                # the old fallback showed raw video indefinitely and made it
                # look as though detection had stopped. Hold the last annotated
                # frame until the next inference result is ready.
                time.sleep(0.02)
                continue

            if kind != "video" and len(snapshot) >= 2 and snapshot[-1]["seq"] != newest_result_seq:
                newest_result_seq = snapshot[-1]["seq"]
                needed = snapshot[-1]["ready_at"] - snapshot[-1]["ts"] + publish_interval
                # Sync the feed to pose readiness only. Waiting on drowning made live CCTV stick at 1s delay.
                delay = min(MAX_DISPLAY_DELAY_SEC, max(needed, 0.85 * delay + 0.15 * needed))
                if now - delay_logged_at >= 30:
                    print(f"[stream] feed shown {delay * 1000:.0f} ms behind capture so boxes match each frame")
                    delay_logged_at = now
            elif kind == "video" and len(snapshot) >= 2 and snapshot[-1]["seq"] != newest_result_seq:
                newest_result_seq = snapshot[-1]["seq"]
                # A frame can only be shown once an inference at or after it is done, so
                # the lag must cover both the model latency and the gap between inferred
                # frames. Track the worst of the last few so playback never runs dry.
                recent = [r for r in snapshot[-5:] if r.get("epoch") == snapshot[-1].get("epoch")]
                needed = VIDEO_DISPLAY_DELAY_SEC
                for prev, cur in zip(recent, recent[1:]):
                    needed = max(
                        needed,
                        (cur["ready_at"] - cur["ts"]) + (cur["ts"] - prev["ts"]) + publish_interval,
                    )
                # Rise at once, ease back down slowly so the lag does not oscillate.
                delay = min(VIDEO_MAX_DISPLAY_DELAY_SEC, max(needed, 0.97 * delay + 0.03 * needed))
                if now - delay_logged_at >= 30:
                    print(f"[stream] upload shown {delay * 1000:.0f} ms behind the file clock for even playback")
                    delay_logged_at = now

            # Both CCTV and uploaded video may advance only as far as the newest
            # pose result. This keeps every displayed frame paired with boxes,
            # keypoints, tracking IDs, and the closest activity result.
            target_seq = snapshot[-1]["seq"]
            pending = grabber.frames_between(shown_seq, target_seq)
            if kind == "video":
                # Prefer even pacing over catching up by large jumps.
                while len(pending) > 2 and pending[0][1] + delay < now - publish_interval:
                    pending.pop(0)
            else:
                while len(pending) > 1 and pending[0][1] + delay < now - publish_interval:
                    pending.pop(0)
            if not pending:
                time.sleep(0.005 if kind == "video" else 0.01)
                continue
            seq, ts, frame = pending[0]
            wait = ts + delay - now
            if wait > 0:
                time.sleep(min(wait, 0.01 if kind == "video" else 0.02))
                continue
            shown_seq = seq
            publish_frame(frame, scene_at(snapshot, seq, ts), seq, ts)

        stop_inference.set()
        worker.join(timeout=5)
        grabber.stop()
        # Short pause so the next source can open quickly after an upload switch.
        time.sleep(0.15)


_jpeg_cond = threading.Condition()
_jpeg_seq = 0


def publish_jpeg(data: bytes):
    global _latest_jpeg, _jpeg_seq
    with _lock:
        _latest_jpeg = data
    with _jpeg_cond:
        _jpeg_seq += 1
        _jpeg_cond.notify_all()


def mjpeg_generator():
    """Send each new frame once; resending stale frames only adds network and browser lag."""
    sent = 0
    while True:
        with _jpeg_cond:
            _jpeg_cond.wait_for(lambda: _jpeg_seq != sent, timeout=1.0)
            current = _jpeg_seq
        with _lock:
            frame = _latest_jpeg
        if frame is None or current == sent:
            continue
        sent = current
        yield (
            b"--frame\r\n"
            b"Content-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
        )


@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = (
        "Content-Type, Authorization, ngrok-skip-browser-warning, "
        "X-Upload-Id, X-Chunk-Index, X-Chunk-Total, X-Total-Size, X-Filename"
    )
    return resp


@app.errorhandler(413)
def upload_too_large(_err):
    return jsonify({"ok": False, "error": f"Video is larger than {MAX_UPLOAD_MB} MB."}), 413


@app.post("/upload")
def upload_video():
    allowed, reason = verify_admin(request.headers.get("Authorization", ""))
    if not allowed:
        return jsonify({"ok": False, "error": reason}), 401

    upload_id = request.headers.get("X-Upload-Id", "").strip()
    chunk_index = request.headers.get("X-Chunk-Index")
    chunk_total = request.headers.get("X-Chunk-Total")
    total_size = request.headers.get("X-Total-Size")
    file_name = request.headers.get("X-Filename", "upload")

    # ---- Chunked upload: resumable, low-memory, tolerant of flaky tunnels ----
    if upload_id:
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", upload_id):
            return jsonify({"ok": False, "error": "Invalid upload id."}), 400
        ext = Path(file_name).suffix.lower()
        if ext not in VIDEO_EXTS_ALLOWED:
            allowed_list = ", ".join(sorted(e.lstrip(".") for e in VIDEO_EXTS_ALLOWED))
            return jsonify({"ok": False, "error": f"Unsupported video type. Use: {allowed_list}."}), 400
        if chunk_index is None or chunk_total is None:
            return jsonify({"ok": False, "error": "Chunked upload requires X-Chunk-Index and X-Chunk-Total."}), 400
        try:
            chunk_index = int(chunk_index)
            chunk_total = int(chunk_total)
        except ValueError:
            return jsonify({"ok": False, "error": "Invalid chunk indices."}), 400
        if not (0 <= chunk_index < chunk_total):
            return jsonify({"ok": False, "error": "Chunk index out of range."}), 400

        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        parts_dir = UPLOAD_DIR / ".parts" / upload_id
        parts_dir.mkdir(parents=True, exist_ok=True)
        part_path = parts_dir / f"chunk_{chunk_index:06d}"
        # Stream this chunk straight to disk; never hold the whole file in RAM.
        with part_path.open("wb") as out:
            while True:
                data = request.stream.read(1024 * 1024)
                if not data:
                    break
                out.write(data)

        # Last chunk: reassemble parts in order, validate, switch the feed.
        if chunk_index == chunk_total - 1:
            dest = UPLOAD_DIR / f"{uuid.uuid4().hex}{ext}"
            try:
                with dest.open("wb") as out:
                    for i in range(chunk_total):
                        part = parts_dir / f"chunk_{i:06d}"
                        if not part.exists():
                            return jsonify({"ok": False, "error": f"Missing chunk {i + 1} of {chunk_total}."}), 400
                        with part.open("rb") as src:
                            while True:
                                data = src.read(1024 * 1024)
                                if not data:
                                    break
                                out.write(data)
                # Integrity: the reassembled file must match the advertised size.
                if total_size is not None:
                    try:
                        if dest.stat().st_size != int(total_size):
                            raise ValueError("size mismatch")
                    except (ValueError, TypeError):
                        _remove_upload(dest)
                        return jsonify({"ok": False, "error": "Uploaded size does not match."}), 400
            finally:
                # Drop the parts no matter what so they never accumulate.
                shutil.rmtree(parts_dir, ignore_errors=True)

            probe = open_video_capture(dest)
            readable = False
            if probe.isOpened():
                ok, first = probe.read()
                readable = bool(ok and first is not None)
            probe.release()
            if not readable:
                _remove_upload(dest)
                return jsonify({"ok": False, "error": "That file could not be read as a video."}), 400

            name = Path(file_name).name[:120]
            set_video(dest, name)
            print(f"[stream] admin uploaded video {name} ({total_size} bytes) — switching feed")
            return jsonify({"ok": True, "source": "video", "video_name": name})

        # Intermediate chunk: acknowledge and wait for the next one.
        return jsonify({"ok": True, "chunk": chunk_index + 1, "total": chunk_total})

    # ---- Legacy whole-file upload (multipart "video" field) ----
    file = request.files.get("video")
    if file is None or not file.filename:
        return jsonify({"ok": False, "error": "Choose a video file to upload."}), 400
    ext = Path(file.filename).suffix.lower()
    if ext not in VIDEO_EXTS_ALLOWED:
        allowed_list = ", ".join(sorted(e.lstrip(".") for e in VIDEO_EXTS_ALLOWED))
        return jsonify({"ok": False, "error": f"Unsupported video type. Use: {allowed_list}."}), 400

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    dest = UPLOAD_DIR / f"{uuid.uuid4().hex}{ext}"
    # Stream to disk in chunks so large uploads do not stall the Flask worker as long.
    with dest.open("wb") as out:
        while True:
            chunk = file.stream.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)

    probe = open_video_capture(dest)
    readable = False
    if probe.isOpened():
        ok, first = probe.read()
        readable = bool(ok and first is not None)
    probe.release()
    if not readable:
        _remove_upload(dest)
        return jsonify({"ok": False, "error": "That file could not be read as a video."}), 400

    name = Path(file.filename).name[:120]
    set_video(dest, name)
    print(f"[stream] admin uploaded video {name} — switching feed")
    return jsonify({"ok": True, "source": "video", "video_name": name})


@app.post("/source/live")
def return_to_live():
    allowed, reason = verify_admin(request.headers.get("Authorization", ""))
    if not allowed:
        return jsonify({"ok": False, "error": reason}), 401
    if current_video():
        clear_video()
        print("[stream] admin returned feed to live CCTV")
    return jsonify({"ok": True, "source": "live"})


@app.get("/")
def index():
    return (
        "<h1>PoolsEye live stream</h1>"
        "<p>This is the video relay for the React dashboard (Live monitoring).</p>"
        '<p>Feed URL: <a href="/stream">/stream</a></p>'
        '<p>Status JSON: <a href="/events">/events</a></p>'
    )


@app.get("/stream")
def stream():
    return Response(
        mjpeg_generator(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )


@app.get("/health")
def health():
    with _lock:
        ready = _latest_jpeg is not None
        n = len(_latest_reports)
        n_events = len(_event_log)
    return jsonify({
        "ok": True,
        "has_frame": ready,
        "people": n,
        "crowded": _crowded_active,
        "events": n_events,
        "source": _source_kind,
        "camera_host": _active_camera_host,
        "video_name": (current_video() or {}).get("name"),
        "after_hours": _after_hours_active,
    })


@app.get("/events")
def events():
    """Event log (newest first) + current people snapshot for Live Monitoring."""
    with _lock:
        log = list(_event_log)
        reports = list(_latest_reports)
        indicators = list(_latest_drowning_indicators)
        has_frame = _latest_jpeg is not None
    return jsonify({
        "ok": True,
        "stream_online": has_frame,
        "crowded": _crowded_active,
        "drowning_hold_sec": _drowning_hold_sec,
        "drowning_indicators": indicators,
        "events": log,
        "people": [
            {
                "id": r["id"],
                "zone": r["zone"],
                "zone_label": ZONE_LABEL.get(r["zone"], r["zone"]),
                "event": r.get("event"),
                "is_alert": bool(r.get("is_alert")),
                "foot": r.get("foot"),
                "foot_source": r.get("source"),
                "supervision": r.get("supervision_status"),
                # People outside the yellow check zone carry no supervision status at all.
                "supervision_data": (
                    {}
                    if (r.get("supervision_data") or {}).get("status") == "outside"
                    else r.get("supervision_data") or {}
                ),
            }
            for r in reports
        ],
    })


def acquire_instance_lock() -> bool:
    """Prevent two inference servers from competing for port 8000 and the same camera."""
    global _instance_lock_handle
    lock_path = Path(tempfile.gettempdir()) / "poolseye-live-server.lock"
    handle = open(lock_path, "a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, IOError):
        handle.close()
        return False
    _instance_lock_handle = handle
    return True


def detect_public_url() -> str | None:
    """Find the https URL this server is currently reachable on.

    PUBLIC_STREAM_URL wins (use it for Tailscale Funnel or a named tunnel).
    Otherwise ask the local ngrok agent, then a Cloudflare quick tunnel that
    was started with `--metrics 127.0.0.1:20241`.
    """
    fixed = os.environ.get("PUBLIC_STREAM_URL", "").strip().rstrip("/")
    if fixed:
        return fixed
    try:
        with urlopen("http://127.0.0.1:4040/api/tunnels", timeout=2) as resp:
            for tunnel in json.loads(resp.read().decode("utf-8")).get("tunnels", []):
                url = tunnel.get("public_url", "")
                if url.startswith("https://"):
                    return url.rstrip("/")
    except (URLError, OSError, ValueError):
        pass
    try:
        with urlopen("http://127.0.0.1:20241/quicktunnel", timeout=2) as resp:
            host = json.loads(resp.read().decode("utf-8")).get("hostname", "")
            if host:
                return f"https://{host}"
    except (URLError, OSError, ValueError):
        pass
    return None


def stream_url_register_loop():
    """Tell the backend our public URL so the web app finds us without a redeploy."""
    secret = os.environ.get("EVENTS_INGEST_SECRET")
    if not secret:
        print("[stream-url] EVENTS_INGEST_SECRET not set — not registering the public URL")
        return
    endpoint = f"{BACKEND_URL}/api/stream-url"
    last_url = None
    while True:
        url = detect_public_url()
        if url:
            try:
                req = Request(
                    endpoint,
                    data=json.dumps({"url": url}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Events-Secret": secret},
                    method="PUT",
                )
                with urlopen(req, timeout=15):
                    pass
                if url != last_url:
                    print(f"[stream-url] registered {url}")
                    last_url = url
            except HTTPError as err:
                print(f"[stream-url] backend rejected registration ({err.code})")
                if err.code in (401, 403, 503):
                    warn_ingest_auth("Stream URL registration", err.code)
            except (URLError, TimeoutError, OSError) as err:
                print(f"[stream-url] could not reach backend ({getattr(err, 'reason', err)})")
        elif last_url is not None:
            print("[stream-url] no tunnel detected — set PUBLIC_STREAM_URL or start ngrok/cloudflared")
            last_url = None
        time.sleep(45)


if __name__ == "__main__":
    if not acquire_instance_lock():
        sys.exit("[stream] another live_server.py instance is already running")
    cfg = load_full_config(CONFIG_PATH)
    camera = load_camera_settings(cfg)
    print(f"[stream] config {CONFIG_PATH}")
    print(
        f"[stream] camera source={camera['source']} "
        f"fallback_webcam={camera['fallback_webcam']}"
    )

    if UPLOAD_DIR.exists():
        for leftover in UPLOAD_DIR.iterdir():
            if leftover.is_file():
                _remove_upload(leftover)

    print(f"[stream] backend {BACKEND_URL} (set BACKEND_URL to match the dashboard's VITE_API_URL)")
    initial_camera = fetch_camera_settings()
    if initial_camera:
        set_camera_override(initial_camera)
        print(f"[stream] camera IP {initial_camera[0]}:{initial_camera[1]} loaded from dashboard")
    else:
        print(f"[stream] dashboard camera settings unavailable — using rtsp_url from {CONFIG_PATH.name}")
    threading.Thread(target=camera_poll_loop, args=(initial_camera,), daemon=True).start()
    threading.Thread(target=operating_hours_poll_loop, daemon=True).start()
    threading.Thread(target=stream_url_register_loop, daemon=True).start()

    t = threading.Thread(target=capture_loop, args=(cfg,), daemon=True)
    t.start()
    threading.Thread(target=geofence_poll_loop, args=(cfg["ZONES"],), daemon=True).start()
    print(f"[stream] watching geofence API {GEOFENCE_API}")

    app.run(host="0.0.0.0", port=8000, threaded=True, debug=False)
