"""Fine-tune the PoolsEye 4-class activity detector (Drowning / Floating / Normal / Swimming).

    python scripts/train_drowning.py                 # continue from scripts/drowning_best.pt
    python scripts/train_drowning.py --epochs 60 --imgsz 960

Run it AFTER extracting frames and correcting their labels
(scripts/extract_frames.py, dataset/drowning/README.md). It checks the labels first,
trains with settings aimed at small, crowded, partly hidden swimmers, and leaves the
live model untouched. Copy the result over scripts/drowning_best.pt yourself once
the validation numbers beat the current model.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATASET = ROOT / "dataset" / "drowning"
NAMES = {0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}


def check_dataset(min_per_class: int) -> bool:
    ok = True
    for split in ("train", "val"):
        images = [p for p in (DATASET / "images" / split).glob("*") if p.suffix.lower() in {".jpg", ".jpeg", ".png"}]
        labelled, counts = 0, Counter()
        for image in images:
            label = DATASET / "labels" / split / f"{image.stem}.txt"
            if not label.exists():
                continue
            labelled += 1
            for line in label.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) != 5:
                    print(f"  bad label line in {label.name}: {line!r}")
                    ok = False
                    continue
                cls = int(parts[0])
                if cls not in NAMES:
                    print(f"  unknown class {cls} in {label.name}")
                    ok = False
                counts[cls] += 1
        summary = ", ".join(f"{NAMES[c]}={counts.get(c, 0)}" for c in NAMES)
        print(f"{split}: {len(images)} images, {labelled} labelled | {summary}")
        if not images or labelled < len(images):
            print(f"  -> {split}: every image needs a label file (an empty file is fine for 'nobody here')")
            ok = False
        if split == "train" and counts.get(0, 0) < min_per_class:
            print(f"  -> only {counts.get(0, 0)} Drowning boxes in train; aim for {min_per_class}+ "
                  "(more extraction or other clips)")
            ok = False
    return ok


def pick_device() -> str | int:
    import torch
    return 0 if torch.cuda.is_available() else "cpu"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", type=Path, default=ROOT / "scripts" / "drowning_best.pt",
                    help="weights to start from (default: the current live model)")
    ap.add_argument("--epochs", type=int, default=60)
    ap.add_argument("--imgsz", type=int, default=960, help="larger sees far swimmers better, but is slower")
    ap.add_argument("--batch", type=int, default=0, help="0 = auto")
    ap.add_argument("--min-drowning", type=int, default=100, help="minimum Drowning boxes in train")
    ap.add_argument("--force", action="store_true", help="train even if the dataset check fails")
    args = ap.parse_args()

    print("Checking dataset...")
    if not check_dataset(args.min_drowning) and not args.force:
        print("\nFix the items above (or pass --force) and run again.")
        return 1

    from ultralytics import YOLO

    # Write a machine-specific yaml so the committed one stays portable.
    yaml_path = DATASET / "dataset.local.yaml"
    text = (DATASET / "dataset.yaml").read_text(encoding="utf-8").replace("path: .", f"path: {DATASET.as_posix()}", 1)
    yaml_path.write_text(text, encoding="utf-8")

    device = pick_device()
    if device == "cpu":
        print("No GPU found: CPU training at this size is very slow. Consider Google Colab "
              "(free GPU) with the same dataset folder, or lower --imgsz / --epochs.")
    model = YOLO(str(args.base))
    model.train(
        data=str(yaml_path),
        epochs=args.epochs,
        imgsz=args.imgsz,
        batch=args.batch if args.batch else (16 if device != "cpu" else 4),
        device=device,
        patience=20,
        project=str(ROOT / "runs" / "detect"),
        name="drowning_activity",
        exist_ok=False,
        # Small, crowded, partly hidden swimmers: lots of scale and mosaic variety.
        scale=0.6, mosaic=1.0, close_mosaic=10, mixup=0.1,
        degrees=5.0, translate=0.1, fliplr=0.5, flipud=0.0,
        hsv_h=0.015, hsv_s=0.5, hsv_v=0.35,  # water colour and glare vary a lot
        cls=1.0,  # classes are the weak point: weight classification loss up
    )
    best = Path(model.trainer.save_dir) / "weights" / "best.pt"
    print(f"\nDone. Candidate model: {best}")
    print("Compare its val mAP / per-class results with the current model, then, if better:")
    print(f"  copy {scripts_backup_hint()} first, then copy {best} to scripts/drowning_best.pt")
    return 0


def scripts_backup_hint() -> str:
    live = ROOT / "scripts" / "drowning_best.pt"
    backup = live.with_name("drowning_best.backup.pt")
    if live.exists() and not backup.exists():
        shutil.copy2(live, backup)
    return str(backup)


if __name__ == "__main__":
    sys.exit(main())
