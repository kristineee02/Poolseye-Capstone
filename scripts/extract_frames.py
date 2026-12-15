"""Turn pool videos into a YOLO dataset ready for labeling.

    python scripts/extract_frames.py path/to/clips_or_video --every 1.0 --prelabel

For each video it saves a frame every `--every` seconds into
dataset/drowning/images/{train,val,test} and, with --prelabel, writes a YOLO .txt
guess from the current model next to it in dataset/drowning/labels/. Those guesses
are WRONG in exactly the cases you are retraining for, so open them in a labeling
tool and correct every box (see dataset/drowning/README.md).

Frames are split by video segment, never at random, so near-identical neighbouring
frames cannot leak from train into val and make the score look better than it is.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parent.parent
DATASET = ROOT / "dataset" / "drowning"
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}
# Contiguous slices of each video: first 70% train, next 15% val, last 15% test.
SPLITS = (("train", 0.70), ("val", 0.85), ("test", 1.01))


def find_videos(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    return sorted(p for p in target.rglob("*") if p.suffix.lower() in VIDEO_EXTS)


def split_for(position: float) -> str:
    for name, upper in SPLITS:
        if position < upper:
            return name
    return "train"


def sharpness(frame) -> float:
    return cv2.Laplacian(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()


def write_labels(model, frame, label_path: Path, conf: float, imgsz: int) -> int:
    h, w = frame.shape[:2]
    result = model.predict(frame, conf=conf, imgsz=imgsz, verbose=False)[0]
    lines = []
    if result.boxes is not None:
        for (x1, y1, x2, y2), cls in zip(result.boxes.xyxy.cpu().numpy(), result.boxes.cls.cpu().numpy().astype(int)):
            cx, cy = (x1 + x2) / 2 / w, (y1 + y2) / 2 / h
            lines.append(f"{cls} {cx:.6f} {cy:.6f} {(x2 - x1) / w:.6f} {(y2 - y1) / h:.6f}")
    label_path.parent.mkdir(parents=True, exist_ok=True)
    label_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", type=Path, help="a video file or a folder of videos")
    ap.add_argument("--every", type=float, default=1.0, help="seconds between saved frames (default 1.0)")
    ap.add_argument("--max-frames", type=int, default=0, help="cap frames per video (0 = no cap)")
    ap.add_argument("--min-sharpness", type=float, default=40.0, help="skip blurrier frames (default 40)")
    ap.add_argument("--prelabel", action="store_true", help="write model guesses as label files to correct")
    ap.add_argument("--model", type=Path, default=ROOT / "scripts" / "drowning_best.pt")
    ap.add_argument("--conf", type=float, default=0.25, help="prelabel confidence floor (default 0.25)")
    ap.add_argument("--imgsz", type=int, default=960, help="prelabel inference size (default 960)")
    ap.add_argument("--out", type=Path, default=DATASET)
    args = ap.parse_args()

    videos = find_videos(args.source)
    if not videos:
        print(f"No videos found at {args.source}")
        return 1
    model = None
    if args.prelabel:
        from ultralytics import YOLO
        model = YOLO(str(args.model))
        print(f"prelabel classes: {model.names}")

    saved = {"train": 0, "val": 0, "test": 0}
    for video in videos:
        cap = cv2.VideoCapture(str(video))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total <= 0:
            print(f"skip {video.name}: cannot read frame count")
            continue
        step = max(1, int(round(fps * args.every)))
        wanted = list(range(0, total, step))
        if args.max_frames:
            wanted = wanted[: args.max_frames]
        stem = "".join(c if c.isalnum() or c in "-_" else "_" for c in video.stem)[:40]
        kept = 0
        for n, index in enumerate(wanted):
            cap.set(cv2.CAP_PROP_POS_FRAMES, index)
            ok, frame = cap.read()
            if not ok or sharpness(frame) < args.min_sharpness:
                continue
            split = split_for(n / max(1, len(wanted)))
            name = f"{stem}_{index:06d}"
            image_path = args.out / "images" / split / f"{name}.jpg"
            image_path.parent.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(image_path), frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
            if model is not None:
                write_labels(model, frame, args.out / "labels" / split / f"{name}.txt", args.conf, args.imgsz)
            saved[split] += 1
            kept += 1
        cap.release()
        print(f"{video.name}: {kept} frames from {len(wanted)} sampled")

    print(f"saved -> {args.out}  train={saved['train']} val={saved['val']} test={saved['test']}")
    if model is not None:
        print("Prelabels are guesses. Correct every box before training.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
