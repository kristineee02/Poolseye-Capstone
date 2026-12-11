import unittest
from unittest.mock import patch
import threading
import time
from types import SimpleNamespace

import numpy as np

import scripts.live_server as live_server
from scripts.live_server import (
    ACTIVITY_COLORS,
    _blend_person,
    crowding_state,
    draw_drowning_boxes,
    match_activity_to_people,
    render_scene,
)
from scripts.zone_check import COLORS, check_supervision, draw_person, draw_skeleton


def person(box):
    return {"xyxy": box}


class DetectionOverlayTest(unittest.TestCase):
    def test_ordinary_box_labels_are_status_word_only(self):
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        with patch("scripts.zone_check._draw_compact_tags") as compact_tags:
            draw_person(
                frame, 3, [10, 10, 80, 80], (45, 80), "box", None, None,
                np.zeros((17, 2)), np.zeros(17), 0.3, "yellow", "ENTERED POOL AREA",
                supervision_data={"status": "supervised", "separation_distance": 0.45},
                activity={"name": "Swimming", "conf": 0.91, "alert": False},
                show_keypoints=False, show_foot_markers=False,
            )

        compact_tags.assert_called_once()
        self.assertEqual([tag[0] for tag in compact_tags.call_args.args[3]], ["P3 · SWIMMING"])
        self.assertEqual(compact_tags.call_args.kwargs["placement"], "above")

    def test_unmatched_noncritical_activity_box_keeps_activity_text(self):
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        swimming = {"xyxy": [10, 10, 80, 80], "name": "Swimming", "conf": 0.91, "alert": False}

        with patch("scripts.live_server._draw_activity_label") as activity_label:
            draw_drowning_boxes(frame, [swimming])

        activity_label.assert_called_once()

    def test_drowning_visual_overrides_unsupervised_status(self):
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        with patch("scripts.zone_check._draw_compact_tags") as compact_tags:
            draw_person(
                frame, 9, [10, 10, 80, 80], (45, 80), "box", None, None,
                np.zeros((17, 2)), np.zeros(17), 0.3, "orange", None,
                supervision_data={"status": "unsupervised", "separation_distance": None},
                activity={"name": "Drowning", "conf": 0.81, "alert": True},
                show_keypoints=False, show_foot_markers=False,
            )

        compact_tags.assert_called_once()
        self.assertEqual([tag[0] for tag in compact_tags.call_args.args[3]], ["P9 · DROWNING"])

    def test_horizontal_nearby_swimmers_are_supervised(self):
        people = [
            {"id": 1, "zone": "yellow", "foot": (300, 300), "xyxy": [200, 250, 370, 320]},
            {"id": 2, "zone": "yellow", "foot": (350, 300), "xyxy": [280, 250, 450, 320]},
        ]
        config = {
            "enabled": True,
            "threshold_meters": 0.7,
            "check_zones": ["yellow", "red", "orange"],
            "supervisor_zones": ["clear", "yellow", "red", "orange"],
        }

        unsupervised = check_supervision(people, config, 1000)

        self.assertEqual(unsupervised, [])
        self.assertTrue(all(person["supervised"] for person in people))

    def test_supervision_does_not_change_activity_box_colors(self):
        frame = np.zeros((120, 220, 3), dtype=np.uint8)
        base = {
            "foot": (30, 90), "src": "box", "left": None, "right": None,
            "kxy": np.zeros((17, 2), dtype=float), "kcf": np.zeros(17, dtype=float),
            "zone": "yellow", "event": None,
        }
        scene = {
            "people": [
                {**base, "track_id": 1, "xyxy": [10, 20, 80, 90],
                 "supervision": {"status": "supervised", "supervised": True, "separation_distance": 0.5}},
                {**base, "track_id": 2, "xyxy": [120, 20, 200, 90], "foot": (160, 90),
                 "supervision": {"status": "unsupervised", "supervised": False, "separation_distance": 1.2}},
            ],
            "overlay": None,
            "drowning": [
                {"xyxy": [10, 20, 80, 90], "name": "Swimming", "conf": 0.8, "alert": False},
                {"xyxy": [120, 20, 200, 90], "name": "Swimming", "conf": 0.8, "alert": False},
            ],
            "activity_poses": [],
        }

        rendered = render_scene(frame, scene, 0.3)

        np.testing.assert_array_equal(rendered[20, 10], ACTIVITY_COLORS["swimming"])
        np.testing.assert_array_equal(rendered[20, 120], ACTIVITY_COLORS["swimming"])

    def test_supervision_uses_separate_status_dots_and_alert_banner(self):
        frame = np.zeros((180, 240, 3), dtype=np.uint8)
        base = {
            "src": "box", "left": None, "right": None,
            "kxy": np.zeros((17, 2), dtype=float), "kcf": np.zeros(17, dtype=float),
            "zone": "yellow", "event": None,
        }
        scene = {
            "people": [
                {**base, "track_id": 1, "xyxy": [10, 60, 90, 140], "foot": (50, 140),
                 "supervision": {"status": "supervised", "supervised": True}},
                {**base, "track_id": 2, "xyxy": [130, 60, 220, 140], "foot": (175, 140),
                 "supervision": {"status": "unsupervised", "supervised": False}},
            ],
            "overlay": None,
            "drowning": [
                {"xyxy": [10, 60, 90, 140], "name": "Normal", "conf": 0.8, "alert": False},
                {"xyxy": [130, 60, 220, 140], "name": "Swimming", "conf": 0.8, "alert": False},
            ],
            "activity_poses": [],
        }

        rendered = render_scene(
            frame, scene, 0.3,
            {"show_supervision_indicator": True, "show_supervision_banner": True},
        )

        np.testing.assert_array_equal(rendered[60, 90], COLORS["supervised"])
        np.testing.assert_array_equal(rendered[60, 220], COLORS["unsupervised"])
        np.testing.assert_array_equal(rendered[10, 10], COLORS["unsupervised"])

    def test_crowding_uses_the_same_configurable_person_count_rule(self):
        config = {"enabled": True, "person_threshold": 5}
        self.assertFalse(crowding_state(4, config)["crowded"])
        self.assertTrue(crowding_state(5, config)["crowded"])

    def test_scene_keeps_latest_pose_when_display_frame_is_newer(self):
        tracked = {
            "track_id": 7,
            "xyxy": np.array([10, 10, 50, 80], dtype=float),
            "foot": (30, 80),
            "left": None,
            "right": None,
            "kxy": np.zeros((17, 2), dtype=float),
            "kcf": np.zeros(17, dtype=float),
        }
        scene = {
            "seq": 10,
            "ts": 1.0,
            "ready_at": 5.0,
            "epoch": 0,
            "people": [tracked],
            "overlay": None,
        }

        rendered = live_server.scene_at([scene], seq=20, ts=2.0)

        self.assertEqual(rendered["people"][0]["track_id"], 7)

    def test_matches_each_activity_box_to_only_one_person(self):
        people = [person([10, 10, 50, 100]), person([80, 10, 120, 100])]
        boxes = [
            {"xyxy": [8, 12, 52, 98], "name": "Normal", "conf": 0.9},
            {"xyxy": [78, 12, 122, 98], "name": "Swimming", "conf": 0.8},
        ]

        matched, unmatched = match_activity_to_people(people, boxes)

        self.assertEqual(matched[0]["name"], "Normal")
        self.assertEqual(matched[1]["name"], "Swimming")
        self.assertEqual(unmatched, [])

    def test_keeps_unclaimed_overlapping_box_for_crop_pose_fallback(self):
        people = [person([10, 10, 50, 100])]
        boxes = [
            {"xyxy": [8, 12, 52, 98], "name": "Normal", "conf": 0.9},
            {"xyxy": [12, 15, 48, 95], "name": "Floating", "conf": 0.7},
        ]

        _, unmatched = match_activity_to_people(people, boxes)

        self.assertEqual(len(unmatched), 1)
        self.assertIn(unmatched[0]["name"], {"Normal", "Floating"})

    def test_missing_keypoint_is_not_interpolated_from_zero(self):
        base = {
            "xyxy": np.array([0, 0, 20, 40], dtype=float),
            "foot": (10, 40),
            "left": None,
            "right": None,
            "kxy": np.array([[10, 10], [20, 20]], dtype=float),
            "kcf": np.array([0.9, 0.8], dtype=float),
        }
        later = {
            **base,
            "xyxy": np.array([2, 0, 22, 40], dtype=float),
            "kxy": np.array([[14, 10], [0, 0]], dtype=float),
            "kcf": np.array([0.9, 0.0], dtype=float),
        }

        blended = _blend_person(base, later, 0.25, base)

        np.testing.assert_allclose(blended["kxy"][0], [11, 10])
        np.testing.assert_allclose(blended["kxy"][1], [20, 20])

    def test_skeleton_does_not_draw_implausible_outlier_joint(self):
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        points = np.zeros((17, 2), dtype=float)
        confidence = np.zeros(17, dtype=float)
        points[5], confidence[5] = [20, 20], 0.9
        points[6], confidence[6] = [25, 20], 0.9
        points[7], confidence[7] = [90, 90], 0.9

        draw_skeleton(frame, points, confidence, 0.3, bounds=[10, 10, 40, 60])

        self.assertGreater(int(frame[20, 20].sum()), 0)
        self.assertEqual(int(frame[90, 90].sum()), 0)

    def test_matched_activity_uses_trained_activity_box(self):
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        keypoints = np.zeros((17, 2), dtype=float)
        confidence = np.zeros(17, dtype=float)
        tracked = {
            "track_id": 4,
            "xyxy": [18, 18, 82, 72],
            "foot": (50, 72),
            "src": "ankles",
            "left": None,
            "right": None,
            "kxy": keypoints,
            "kcf": confidence,
            "zone": "red",
            "event": "RED BOUNDARY CROSSED",
            "supervision": None,
        }
        swimming = {
            "xyxy": [20, 20, 80, 70],
            "name": "Swimming",
            "conf": 0.63,
            "alert": False,
        }

        with patch("scripts.live_server.draw_person") as zone_draw:
            render_scene(
                frame,
                {"people": [tracked], "drowning": [swimming], "activity_poses": []},
                0.3,
            )

        zone_draw.assert_called_once()
        self.assertEqual(zone_draw.call_args.kwargs["activity"]["name"], "Swimming")
        self.assertEqual(zone_draw.call_args.args[2], swimming["xyxy"])

    def test_enabled_live_overlay_draws_skeletal_keypoints(self):
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        tracked = {
            "track_id": 4, "xyxy": [18, 18, 82, 72], "foot": (50, 72), "src": "ankles",
            "left": (30, 70), "right": (60, 70),
            "kxy": np.ones((17, 2), dtype=float) * 40,
            "kcf": np.ones(17, dtype=float), "zone": "yellow", "event": None,
            "supervision": None,
        }

        with patch(f"{live_server.draw_person.__module__}.draw_skeleton") as skeleton_draw:
            render_scene(
                frame, {"people": [tracked], "drowning": [], "activity_poses": []}, 0.3,
                {"show_keypoints": True},
            )

        skeleton_draw.assert_called_once()

    def test_video_upload_interrupts_a_slow_live_camera_open(self):
        started = threading.Event()
        finish = threading.Event()

        class FakeCapture:
            released = False

            def release(self):
                self.released = True

        capture = FakeCapture()

        def slow_open(_kind, _settings):
            started.set()
            finish.wait(1)
            return capture

        live_server._camera_changed.clear()
        try:
            with patch("scripts.live_server.open_capture", side_effect=slow_open):
                timer = threading.Timer(0.05, live_server._camera_changed.set)
                timer.start()
                opened = live_server.open_capture_interruptibly("rtsp", {})
                self.assertTrue(started.is_set())
                self.assertIsNone(opened)
                finish.set()
                deadline = time.time() + 1
                while not capture.released and time.time() < deadline:
                    time.sleep(0.01)
                self.assertTrue(capture.released)
        finally:
            finish.set()
            live_server._camera_changed.clear()

    def test_one_drowning_frame_does_not_replace_swimming(self):
        watcher = live_server.DrowningWatcher(
            SimpleNamespace(names={0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}),
            {
                "confidence_threshold": 0.3,
                "display_confidence": 0.25,
                "class_confirm_hits": 2,
                "drowning_confirm_hits": 2,
                "drowning_class_confidence": 0.3,
                "class_switch_margin": 1.2,
            },
        )
        swimming = {"xyxy": [10, 10, 60, 80], "name": "Swimming", "conf": 0.7, "alert": False}
        drowning = {"xyxy": [11, 10, 61, 80], "name": "Drowning", "conf": 0.9, "alert": True}

        self.assertEqual(watcher._stabilize_detections([swimming], 1.0), [])
        first = watcher._stabilize_detections([swimming], 1.15)
        transient = watcher._stabilize_detections([drowning], 1.3)

        self.assertEqual(first[0]["name"], "Swimming")
        self.assertEqual(transient[0]["name"], "Swimming")
        self.assertFalse(transient[0]["alert"])

    def test_ordinary_activity_requires_repeated_model_agreement(self):
        watcher = live_server.DrowningWatcher(
            SimpleNamespace(names={0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}),
            {"class_confirm_hits": 2, "drowning_confirm_hits": 1},
        )
        floating = {"xyxy": [10, 10, 60, 80], "name": "Floating", "conf": 0.8, "alert": False}

        self.assertEqual(watcher._stabilize_detections([floating], 1.0), [])
        confirmed = watcher._stabilize_detections([floating], 1.2)

        self.assertEqual(confirmed[0]["name"], "Floating")

    def test_drowning_requires_repeated_confident_model_evidence(self):
        watcher = live_server.DrowningWatcher(
            SimpleNamespace(names={0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}),
            {
                "confidence_threshold": 0.3,
                "display_confidence": 0.25,
                "class_confirm_hits": 2,
                "drowning_confirm_hits": 2,
                "drowning_class_confidence": 0.3,
            },
        )
        detection = {"xyxy": [10, 10, 60, 80], "name": "Drowning", "conf": 0.8, "alert": True}

        self.assertEqual(watcher._stabilize_detections([detection], 1.0), [])
        confirmed = watcher._stabilize_detections([detection], 1.3)

        self.assertEqual(confirmed[0]["name"], "Drowning")
        self.assertTrue(confirmed[0]["alert"])

    def test_configured_one_hit_drowning_displays_immediately(self):
        watcher = live_server.DrowningWatcher(
            SimpleNamespace(names={0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}),
            {
                "confidence_threshold": 0.3,
                "class_confirm_hits": 2,
                "drowning_confirm_hits": 1,
                "drowning_class_confidence": 0.3,
            },
        )
        detection = {"xyxy": [10, 10, 60, 80], "name": "Drowning", "conf": 0.8, "alert": True}

        result = watcher._stabilize_detections([detection], 1.0)

        self.assertEqual(result[0]["name"], "Drowning")
        self.assertTrue(result[0]["alert"])

    def test_close_up_activity_box_is_kept_for_both_sources(self):
        watcher = live_server.DrowningWatcher(
            SimpleNamespace(names={0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}),
            {"max_box_area": 0.9},
        )
        close_up_box = [0, 0, 80, 80]  # 64% of a 100 x 100 frame

        self.assertTrue(watcher.box_area_allowed(close_up_box, 100, 100, use_zones=True))
        self.assertTrue(watcher.box_area_allowed(close_up_box, 100, 100, use_zones=False))

    def _splash_watcher(self):
        return live_server.DrowningWatcher(
            SimpleNamespace(names={0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}),
            {},
        )

    def test_small_splash_is_not_a_drowning_candidate(self):
        import numpy as np

        watcher = self._splash_watcher()
        base = np.zeros((200, 320, 3), np.uint8)
        watcher._reject_small_splashes([], base, [], 1.0)
        splash_frame = base.copy()
        splash_frame[100:106, 100:106] = 255  # tiny bright burst
        small = {"xyxy": [98.0, 98.0, 108.0, 108.0], "name": "Drowning", "conf": 0.9, "alert": True}
        person = {"xyxy": [60.0, 40.0, 160.0, 160.0]}

        self.assertEqual(watcher._reject_small_splashes([small], splash_frame, [person], 1.2), [])

    def test_large_thrash_is_kept_as_drowning_candidate(self):
        import numpy as np

        watcher = self._splash_watcher()
        base = np.zeros((200, 320, 3), np.uint8)
        watcher._reject_small_splashes([], base, [], 1.0)
        thrash_frame = base.copy()
        thrash_frame[50:150, 70:150] = 255  # big churned region
        big = {"xyxy": [60.0, 40.0, 160.0, 160.0], "name": "Drowning", "conf": 0.9, "alert": True}
        swimmer = {"xyxy": [200.0, 40.0, 280.0, 160.0], "name": "Swimming", "conf": 0.9, "alert": False}

        kept = watcher._reject_small_splashes([big, swimmer], thrash_frame, [{"xyxy": big["xyxy"]}], 1.2)

        self.assertEqual([d["name"] for d in kept], ["Drowning", "Swimming"])

    def test_big_but_still_drowning_box_is_rejected(self):
        import numpy as np

        watcher = self._splash_watcher()
        frame = np.zeros((200, 320, 3), np.uint8)
        watcher._reject_small_splashes([], frame, [], 1.0)
        big = {"xyxy": [60.0, 40.0, 160.0, 160.0], "name": "Drowning", "conf": 0.9, "alert": True}

        self.assertEqual(watcher._reject_small_splashes([big], frame, [{"xyxy": big["xyxy"]}], 1.2), [])

    def test_each_drowning_episode_gets_its_own_alert_id(self):
        live_server.reset_people()
        person = [{"id": 2, "zone": "yellow", "conf": 0.6}]
        with patch.object(live_server, "sync_event_to_backend"):
            first = live_server.push_category_digest("drowning", "POSSIBLE_DROWNING", person)
            cleared = live_server.push_category_digest("drowning", "POSSIBLE_DROWNING", [], clear=True)
            time.sleep(0.002)
            second = live_server.push_category_digest("drowning", "POSSIBLE_DROWNING", person)
        live_server.reset_people()

        self.assertTrue(first["is_alert"])
        # The clear closes the same episode the backend opened.
        self.assertEqual(cleared["id"], first["id"])
        self.assertEqual(cleared["status"], "resolved")
        self.assertTrue(second["is_alert"])
        self.assertNotEqual(second["id"], first["id"])
        self.assertTrue(second["id"].startswith("digest-drowning-"))

    def test_drowning_alert_survives_pose_id_flips(self):
        class _T:
            def __init__(self, values):
                self.values = np.array(values)

            def cpu(self):
                return self

            def numpy(self):
                return self.values

        box = [100.0, 100.0, 180.0, 220.0]

        class _FakeModel:
            names = {0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}

            def predict(self, *_args, **_kwargs):
                return [SimpleNamespace(boxes=_Boxes())]

        class _Boxes:
            xyxy, cls, conf = _T([box]), _T([0]), _T([0.6])

            def __len__(self):
                return 1

        watcher = live_server.DrowningWatcher(
            _FakeModel(),
            {"splash_filter_enabled": False, "behavior_enabled": False, "hold_sec": 3.0,
             "max_infer_fps": 2, "drowning_confirm_hits": 2},
        )
        zcfg = {key: {"enabled": False, "points": []} for key in ("yellow", "red", "orange")}
        frame = np.zeros((360, 640, 3), np.uint8)
        # The pose tracker gives the same swimmer a different id, or none, on each run.
        owners = [1, None, 1000004, 1, None, 1000004, 1, None, 1, 1]
        fired = []
        for step, owner in enumerate(owners):
            reports = [] if owner is None else [{"id": owner, "zone": "orange", "xyxy": box}]
            fired += watcher.update(frame, reports, zcfg, 100.0 + step * 0.5, use_zones=False)

        self.assertEqual(len(fired), 1)
        self.assertGreater(fired[0]["id"], 0)

    def test_roster_skips_a_streak_that_never_fired(self):
        watcher = self._splash_watcher()
        now = time.time()
        watcher._streaks["a7"] = [now - watcher.hold_sec - 1.0, now]
        watcher._streak_info["a7"] = {"id": 2, "zone": "yellow", "conf": 0.4}

        self.assertEqual(watcher.open_alert_people(), [])

    def test_open_drowning_roster_keeps_the_detected_zone(self):
        watcher = self._splash_watcher()
        now = time.time()
        watcher._streaks["a7"] = [now - watcher.hold_sec - 1.0, now]
        watcher._streak_info["a7"] = {"id": 2, "zone": "clear", "conf": 0.51}
        watcher._fired["a7"] = now

        (person,) = watcher.open_alert_people()

        self.assertEqual(person["zone"], "clear")
        self.assertEqual(person["zone_label"], live_server.ZONE_LABEL["clear"])
        self.assertEqual(person["conf"], 0.51)

    def test_stable_class_without_votes_in_window_does_not_crash(self):
        # Track gap longer than the vote window, as on a slow CPU.
        watcher = live_server.DrowningWatcher(
            SimpleNamespace(names={0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}),
            {"gap_sec": 3.0, "class_window_sec": 2.0},
        )
        box = [10.0, 10.0, 60.0, 60.0]
        for t in (1.0, 1.4):
            watcher._stabilize_detections([{"xyxy": box, "name": "Floating", "conf": 0.7, "alert": False}], t)
        # Only Normal votes left in the window: the settled Floating label has none.
        result = watcher._stabilize_detections(
            [{"xyxy": box, "name": "Normal", "conf": 0.3, "alert": False}], 1.4 + watcher.class_window + 0.1
        )

        self.assertEqual(result[0]["name"], "Floating")
        self.assertEqual(result[0]["conf"], 0.7)

    def test_time_windows_stretch_to_a_slow_inference_rate(self):
        watcher = self._splash_watcher()
        watcher._infer_dt = 2.6
        watcher._adapt_windows()

        hits = max(watcher.class_confirm_hits, watcher.drowning_confirm_hits)
        self.assertGreaterEqual(watcher.class_window, hits * 2.6)
        self.assertGreater(watcher.gap_sec, 2.6)
        self.assertGreater(watcher.latch_sec, 2.6)

    def test_flat_still_floater_is_not_flagged_as_drowning(self):
        watcher = live_server.DrowningWatcher(
            SimpleNamespace(names={0: "Drowning", 1: "Floating", 2: "Normal", 3: "Swimming"}),
            {"behavior_hold_sec": 2.0, "behavior_min_samples": 3},
        )
        flat = {"xyxy": [50.0, 190.0, 325.0, 290.0], "name": "Swimming", "conf": 0.8, "alert": False}
        flagged = []
        for i in range(8):
            flagged = watcher._still_in_water([flat], {}, 0, False, 1.0 + i * 0.5)

        self.assertEqual(flagged, [])

    def test_scribbled_object_skeleton_is_not_a_person(self):
        from scripts.zone_check import looks_like_person, person_filter_from_config

        pose_filter = person_filter_from_config({
            "person_confidence": 0.3, "require_upper_body": False,
            "require_side_agreement": False, "min_keypoints": 3, "min_keypoint_spread": 0.15,
        })
        conf = np.full(17, 0.9)
        box = [0.0, 0.0, 480.0, 160.0]

        # Keypoints zig-zagging end to end across a lamp-shaped box
        xs = [0, 480, 10, 470, 20, 460, 30, 450, 40, 440, 50, 430, 60, 420, 70, 410, 80]
        ys = [10, 150, 140, 20, 30, 130, 120, 40, 50, 110, 100, 60, 70, 90, 80, 80, 80]
        scribble = np.array(list(zip(xs, ys)), dtype=float)
        self.assertFalse(looks_like_person(0.9, conf, pose_filter, box, scribble))

        # A standing person: compact bones, no tangle
        person = np.array([
            (50, 10), (45, 8), (55, 8), (40, 10), (60, 10),
            (35, 30), (65, 30), (30, 55), (70, 55), (28, 78), (72, 78),
            (40, 80), (60, 80), (38, 115), (62, 115), (36, 150), (64, 150),
        ], dtype=float)
        self.assertTrue(looks_like_person(0.9, conf, pose_filter, [25.0, 0.0, 75.0, 155.0], person))

    def test_floating_requires_lying_body_in_the_pool(self):
        import cv2

        watcher = self._splash_watcher()
        water = np.full((200, 400, 3), (200, 190, 40), np.uint8)  # BGR teal pool
        deck = np.full((200, 400, 3), (120, 140, 170), np.uint8)  # BGR tan deck

        def run(frame, box):
            det = {"xyxy": box, "name": "Floating", "conf": 0.9, "alert": False}
            watcher._enforce_floating_rules([det], frame, {}, 0, False)
            return det["name"]

        lying = [100.0, 80.0, 300.0, 140.0]
        standing = [150.0, 20.0, 210.0, 180.0]
        self.assertEqual(run(water, lying), "Floating")
        self.assertEqual(run(water, standing), "Normal")  # upright, even in water
        self.assertEqual(run(deck, lying), "Normal")  # lying shape but outside the pool

    def test_swimming_requires_water_and_a_non_standing_posture(self):
        watcher = self._splash_watcher()
        water = np.full((200, 400, 3), (200, 190, 40), np.uint8)
        deck = np.full((200, 400, 3), (120, 140, 170), np.uint8)

        def run(frame, box):
            det = {"xyxy": box, "name": "Swimming", "conf": 0.9, "alert": False}
            watcher._enforce_floating_rules([det], frame, {}, 0, False)
            return det["name"]

        self.assertEqual(run(water, [100.0, 80.0, 220.0, 140.0]), "Swimming")
        self.assertEqual(run(deck, [100.0, 80.0, 220.0, 140.0]), "Normal")  # not in the pool
        self.assertEqual(run(water, [150.0, 10.0, 190.0, 180.0]), "Normal")  # tall and standing

    def test_travelling_body_is_swimming_not_floating_or_drowning(self):
        watcher = self._splash_watcher()

        def run(names, step):
            last = []
            for i in range(6):
                shift = step * i
                last = [
                    {"xyxy": [50.0 + shift, 80.0, 150.0 + shift, 130.0], "name": n, "conf": 0.9, "alert": n == "Drowning"}
                    for n in names
                ]
                watcher._measure_movement(last, 1.0 + 0.5 * i)
                watcher._apply_movement_rules(last)
            return [d["name"] for d in last]

        self.assertEqual(run(["Floating"], 40.0), ["Swimming"])  # 80 px/s across a 100 px body
        self.assertEqual(run(["Drowning"], 80.0), ["Swimming"])
        watcher.reset()
        self.assertEqual(run(["Floating"], 1.0), ["Floating"])  # barely moves
        watcher.reset()
        self.assertEqual(run(["Drowning"], 5.0), ["Drowning"])  # thrashing in place

    def test_flat_box_needs_to_stay_put_before_it_is_floating(self):
        watcher = self._splash_watcher()
        for i in range(6):
            swimmer = [{"xyxy": [50.0 + 60 * i, 80.0, 250.0 + 60 * i, 130.0], "name": "Swimming", "conf": 0.9, "alert": False}]
            watcher._measure_movement(swimmer, 1.0 + 0.5 * i)
            watcher._relabel_floating(swimmer, {}, 0, False)
        self.assertEqual(swimmer[0]["name"], "Swimming")

    def test_shared_pose_filter_accepts_horizontal_partial_swimmers(self):
        pose_filter = live_server.person_filter_from_config({
            "person_confidence": 0.3,
            "require_upper_body": False,
            "require_side_agreement": False,
            "min_keypoints": 3,
            "min_keypoint_spread": 0.15,
        })

        self.assertFalse(pose_filter["require_upper_body"])
        self.assertFalse(pose_filter["require_side_agreement"])
        self.assertEqual(pose_filter["min_keypoints"], 3)

    @staticmethod
    def _pose_keypoints(cx, cy, *, horizontal=False, wrist_dx=0.0, wrist_dy=0.0, head_drop=0.0):
        kxy = np.zeros((17, 2), dtype=float)
        kcf = np.full(17, 0.9, dtype=float)
        if horizontal:
            # Horizontal torso along X axis (shoulders at cx+20, hips at cx-20)
            kxy[0] = [cx + 34, cy - 8 + head_drop]
            kxy[5] = [cx + 20, cy - 6]
            kxy[6] = [cx + 20, cy + 6]
            kxy[7] = [cx + 28, cy - 16 + wrist_dy]
            kxy[8] = [cx + 28, cy + 16 - wrist_dy]
            kxy[9] = [cx + 38 + wrist_dx, cy - 18 + wrist_dy]
            kxy[10] = [cx + 38 - wrist_dx, cy + 18 - wrist_dy]
            kxy[11] = [cx - 20, cy - 6]
            kxy[12] = [cx - 20, cy + 6]
            kxy[13] = [cx - 38, cy - 6]
            kxy[14] = [cx - 38, cy + 6]
            kxy[15] = [cx - 52, cy - 6]
            kxy[16] = [cx - 52, cy + 6]
        else:
            # Upright torso along Y axis
            kxy[0] = [cx, cy - 42 + head_drop]
            kxy[1] = [cx - 3, cy - 44 + head_drop]
            kxy[2] = [cx + 3, cy - 44 + head_drop]
            kxy[5] = [cx - 12, cy - 22]
            kxy[6] = [cx + 12, cy - 22]
            kxy[7] = [cx - 18, cy - 12 + wrist_dy]
            kxy[8] = [cx + 18, cy - 12 - wrist_dy]
            kxy[9] = [cx - 22 + wrist_dx, cy - 24 + wrist_dy]
            kxy[10] = [cx + 22 - wrist_dx, cy - 24 - wrist_dy]
            kxy[11] = [cx - 10, cy + 16]
            kxy[12] = [cx + 10, cy + 16]
            kxy[13] = [cx - 10, cy + 36]
            kxy[14] = [cx + 10, cy + 36]
            kxy[15] = [cx - 10, cy + 54]
            kxy[16] = [cx + 10, cy + 54]
        return kxy, kcf

    def test_pose_diagnostics_detects_all_four_drowning_indicators_over_7s(self):
        diag = live_server.DrowningPoseDiagnostics(hold_sec=5.0, gap_sec=2.0)
        zcfg = {
            "yellow": {"enabled": True, "points": [[0, 0], [400, 0], [400, 400], [0, 400]]},
            "red": {"enabled": True, "points": [[50, 50], [350, 50], [350, 350], [50, 350]]},
            "orange": {"enabled": True, "points": [[100, 100], [300, 100], [300, 300], [100, 300]]},
        }
        items = []
        # Simulate 15 samples over 7.0 seconds: stationary at (200, 200), upright, erratic arms, bobbing head.
        for step in range(15):
            t = 100.0 + step * 0.5
            sign = 1.0 if step % 2 == 0 else -1.0
            head_drop = 22.0 if step % 3 == 1 else 0.0
            kxy, kcf = self._pose_keypoints(
                200.0, 200.0, horizontal=False,
                wrist_dx=18.0 * sign, wrist_dy=16.0 * sign, head_drop=head_drop,
            )
            report = {
                "id": 14,
                "conf": 0.88,
                "zone": "orange",
                "xyxy": [170.0, 145.0, 230.0, 255.0],
                "kxy": kxy,
                "kcf": kcf,
            }
            items = diag.update([report], None, 0.3, zcfg, t)

        self.assertEqual(len(items), 1)
        entry = items[0]
        self.assertEqual(entry["tracking_id"], 14)
        self.assertEqual(entry["status"], "alert")
        self.assertGreaterEqual(entry["persistence_sec"], 5.0)
        self.assertGreaterEqual(entry["confidence"], 0.7)
        ind = entry["indicators"]
        self.assertEqual(ind["skeletal_orientation"]["status"], "upright")
        self.assertEqual(ind["movement_pattern"]["status"], "erratic")
        self.assertEqual(ind["head_position"]["status"], "bobbing")
        self.assertEqual(ind["spatial_displacement"]["status"], "stationary")
        self.assertEqual(ind["spatial_displacement"]["target_window_sec"], 7.0)
        self.assertEqual(ind["spatial_displacement"]["window_sec"], 7.0)

    def test_pose_diagnostics_ignores_normal_swimmer_and_still_deck_person(self):
        diag = live_server.DrowningPoseDiagnostics(hold_sec=5.0, gap_sec=2.0)
        zcfg = {
            "yellow": {"enabled": True, "points": [[0, 0], [500, 0], [500, 400], [0, 400]]},
            "red": {"enabled": False, "points": []},
            "orange": {"enabled": False, "points": []},
        }
        items = []
        for step in range(10):
            t = 200.0 + step * 0.5
            # Swimmer #1: horizontal and travelling steadily across the pool.
            sx = 80.0 + step * 28.0
            skxy, skcf = self._pose_keypoints(sx, 180.0, horizontal=True, wrist_dx=4.0, wrist_dy=4.0)
            swimmer = {
                "id": 1, "conf": 0.9, "zone": "yellow",
                "xyxy": [sx - 55.0, 155.0, sx + 55.0, 205.0], "kxy": skxy, "kcf": skcf,
            }
            # Person #2: upright and standing still on deck inside yellow zone (not bobbing/thrashing).
            dkxy, dkcf = self._pose_keypoints(420.0, 200.0, horizontal=False)
            deck_person = {
                "id": 2, "conf": 0.92, "zone": "yellow",
                "xyxy": [390.0, 145.0, 450.0, 255.0], "kxy": dkxy, "kcf": dkcf,
            }
            items = diag.update([swimmer, deck_person], None, 0.3, zcfg, t)

        self.assertEqual(items, [])

    def test_events_endpoint_exposes_drowning_indicators(self):
        sample = [{
            "tracking_id": 7,
            "zone": "orange",
            "zone_label": "ORANGE",
            "confidence": 0.84,
            "persistence_sec": 3.5,
            "hold_sec": 5.0,
            "status": "monitoring",
            "indicators": {},
        }]
        with live_server._lock:
            prev = list(live_server._latest_drowning_indicators)
            live_server._latest_drowning_indicators[:] = sample
        try:
            client = live_server.app.test_client()
            resp = client.get("/events")
            payload = resp.get_json()
        finally:
            with live_server._lock:
                live_server._latest_drowning_indicators[:] = prev

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(payload["drowning_indicators"], sample)
        self.assertIn("drowning_hold_sec", payload)


if __name__ == "__main__":
    unittest.main()
