# Drowning activity dataset

Trains the 4-class detector used by `scripts/live_server.py`:

| id | class | what to box |
|----|-------|-------------|
| 0 | Drowning | Vertical or limp body, head low or tilted back, arms thrashing or pressing down, little forward progress, face down and motionless |
| 1 | Floating | Calmly lying on the water, still, no distress |
| 2 | Normal | Standing, walking, playing, resting at the wall, treading water, anyone not swimming laps |
| 3 | Swimming | Moving through the water with a stroke |

Ids must not change: they have to match `scripts/drowning_best.pt`.

## 1. Collect footage
Use videos from the real pool camera. The model fails on *your* scene, so your scene is the data.
Include crowds, far-away swimmers, glare, splashing, and children playing. Staged drowning
clips (with a lifeguard present) are fine. Aim for several minutes of each situation.

## 2. Extract frames and pre-label
```powershell
python scripts/extract_frames.py path\to\videos --every 1 --prelabel
```
This writes `images/{train,val,test}` and model guesses in `labels/...`. Frames are split by
video segment, not at random, so val and test stay honest.

## 3. Correct every label (this is the work that matters)
The guesses are wrong exactly where the model is weak, so open them in a labeling tool and fix them:

- **Roboflow** or **CVAT** (web, easy): import the images and YOLO labels, correct, export as YOLO 1.1.
- **labelImg** (offline): set the format to YOLO and open `images/train` with `labels/train`.

Rules that keep the model sane:
- Box **every** person, including tiny far ones and partly hidden ones. A missed person teaches the model to ignore them.
- Box the whole visible body, not only the head.
- Splashing or playing kids are **Normal**, not Drowning. Hard negatives are the cure for false alarms.
- A drowning person is Drowning in **every** frame of the incident, not just the peak moment.
- Use an empty label file when nobody is in the frame.

## 4. Train
```powershell
python scripts/train_drowning.py
```
It checks the dataset first (every image labelled, 100+ Drowning boxes in train). It starts from the
current model and writes a candidate to `runs/detect/drowning_activity*/weights/best.pt`.
It does not overwrite the live model. A backup of the current one is saved as
`scripts/drowning_best.backup.pt` before you swap anything.

This machine has no GPU, so training here is slow. Upload the `dataset/drowning` folder and the
repo's `scripts/train_drowning.py` to Google Colab (free GPU) if you can.

## 5. Check it, then swap
Compare per-class results (especially Drowning recall and Normal -> Drowning confusion) of the new
`best.pt` against the old one. If it is better, copy it to `scripts/drowning_best.pt`, restart
`live_server.py`, and replay the clip that failed.
