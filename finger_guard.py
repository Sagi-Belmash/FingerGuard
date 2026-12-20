"""
FingerGuard - watches your webcam and pops up a reminder when your
fingers get close to your mouth.

How it works
------------
* MediaPipe FaceMesh finds your mouth.
* MediaPipe Hands finds your fingertips.
* If a fingertip stays close to the mouth (relative to your face size) for
  HOLD_SECONDS, a pop-up appears. Nothing is recorded or sent anywhere; frames
  are analysed in memory and thrown away.

Every start first shows a window with Activate and Terminate buttons. The
camera is used only after you click Activate. If no face is seen for
NO_FACE_SECONDS, the camera is stopped and a window offers Resume or Terminate.
If the camera picture stays black or frozen for BLANK_SECONDS, a window says so.
While running, an icon among the taskbar's hidden icons offers Pause/Resume
(turns the camera off and on) and Stop.

Run:  python finger_guard.py            (runs quietly in the background once activated)
      python finger_guard.py --preview  (shows the camera with debug overlay)
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import math
import os
import queue
import sys
import threading
import time
import tkinter as tk

import cv2
import mediapipe as mp

try:
    import winsound  # Windows only; used for a short beep
except ImportError:  # pragma: no cover
    winsound = None

try:  # tray icon; the app still runs without it
    import pystray
    from PIL import Image
    WM_LBUTTONUP, WM_RBUTTONUP = 0x0202, 0x0205
except ImportError:  # pragma: no cover
    pystray = None

log = logging.getLogger("finger_guard")
# In the .exe, __file__ is in a temporary folder that is deleted on exit, so the
# log goes next to the .exe instead.
APP_DIR = os.path.dirname(os.path.abspath(
    sys.executable if getattr(sys, "frozen", False) else __file__))
LOG_FILE = os.path.join(APP_DIR, "finger_guard.log")
# Bundled inside the .exe, so it is found next to __file__ in both cases.
ICON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.ico")

# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------
CAMERA_INDEX = 0
TARGET_FPS = 15               # analysis rate; lower = less CPU
NEAR_RATIO = 0.30             # fingertip-to-mouth distance / face width that counts as "near"
HOLD_SECONDS = 0.7            # must stay near this long before alerting (avoids false alarms)
COOLDOWN_SECONDS = 3.0        # minimum gap between two pop-ups
CLEAR_SECONDS = 0.5           # pop-up closes once your fingers have been away this long
POPUP_MAX_SECONDS = 60        # safety net: pop-up never stays longer than this
RETRY_SECONDS = 5             # wait before retrying a busy/disconnected camera (backs off to 60 s)
STATUS_LOG_SECONDS = 60     # write a short status line to finger_guard.log this often
SLEEP_GAP_SECONDS = 10        # a pause this long between frames means the PC slept; reopen the camera
MIN_FPS = 3.0                 # a camera feed slower than this is treated as stale and reopened
FPS_CHECK_SECONDS = 30        # how long the frame rate is measured before judging it
NO_FACE_SECONDS = 300         # stop the camera and ask to resume after this long without a face
MOUTH_MEMORY_SECONDS = 1.5   # keep last known mouth position when a hand hides the face
MAX_HAND_TO_FACE_RATIO = 1.4  # ignore hands that look far bigger than the face (= much closer
                              # to the camera than your head, e.g. waving at the lens)
BLANK_SECONDS = 20            # warn once the picture has been black or frozen this long
BLACK_LEVEL = 8               # average brightness (0-255) below this counts as a black picture
FROZEN_CHANGE = 0.1           # average change between frames below this counts as frozen
                              # (a real camera's noise alone changes far more than this)

FINGERTIPS = (4, 8, 12, 16, 20)           # thumb ... pinky tips in MediaPipe Hands
MOUTH_POINTS = (0, 17, 61, 291)           # FaceMesh: upper lip, lower lip, both corners
FACE_EDGE_POINTS = (234, 454)             # FaceMesh: left/right edge of face
WRIST, MIDDLE_MCP = 0, 9                  # used to measure hand size

MESSAGE = "Stop biting your fingers!"


# --------------------------------------------------------------------------
# Pure logic (easy to test without a camera)
# --------------------------------------------------------------------------
def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def finger_near_mouth(mouth, face_width, hands, near_ratio=NEAR_RATIO,
                      max_hand_ratio=MAX_HAND_TO_FACE_RATIO):
    """Return (is_near, closest_ratio).

    mouth       -- (x, y) pixel position of the mouth centre
    face_width  -- face width in pixels
    hands       -- list of hands, each a list of 21 (x, y) pixel landmarks
    """
    closest = float("inf")
    for hand in hands:
        hand_size = _dist(hand[WRIST], hand[MIDDLE_MCP])
        if hand_size > max_hand_ratio * face_width:
            continue  # hand is much closer to the camera than the face
        for i in FINGERTIPS:
            closest = min(closest, _dist(hand[i], mouth) / face_width)
    return closest < near_ratio, closest


class BiteDetector:
    """Turns a stream of per-frame 'near / not near' into events.

    update() returns "alert" when fingers have stayed near the mouth long
    enough, "clear" once they have stayed away for CLEAR_SECONDS after an
    alert, and None otherwise.
    """

    def __init__(self, hold=HOLD_SECONDS, cooldown=COOLDOWN_SECONDS, clear_after=CLEAR_SECONDS):
        self.hold = hold
        self.cooldown = cooldown
        self.clear_after = clear_after
        self.near_since = None
        self.away_since = None
        self.alert_active = False
        self.last_alert = -1e9

    def update(self, near: bool, now: float):
        if not near:
            self.near_since = None
            if self.alert_active:
                if self.away_since is None:
                    self.away_since = now
                if now - self.away_since >= self.clear_after:
                    self.alert_active = False
                    self.away_since = None
                    return "clear"
            return None

        self.away_since = None
        if self.alert_active:
            return None                      # pop-up is already showing
        if self.near_since is None:
            self.near_since = now
        if (now - self.near_since >= self.hold
                and now - self.last_alert >= self.cooldown):
            self.last_alert = now
            self.near_since = None
            self.alert_active = True
            return "alert"
        return None


class StallDetector:
    """Spots a camera connection that has gone stale.

    After the PC wakes from sleep, reads can keep succeeding while the feed
    crawls and shows nothing useful, so failed reads alone don't catch it.
    check() is called once per loop and returns the reason to reopen the
    camera, or None while all is well.
    """

    def __init__(self, now, sleep_gap=SLEEP_GAP_SECONDS, min_fps=MIN_FPS,
                 window=FPS_CHECK_SECONDS):
        self.sleep_gap = sleep_gap
        self.min_fps = min_fps
        self.window = window
        self.last = now
        self.window_start = now
        self.loops = 0

    def check(self, now: float):
        gap, self.last = now - self.last, now
        if gap > self.sleep_gap:
            return f"{gap:.0f} s pause (PC probably slept)"
        self.loops += 1
        elapsed = now - self.window_start
        if elapsed >= self.window:
            fps = self.loops / elapsed
            if fps < self.min_fps:
                return f"feed too slow ({fps:.1f} frames per second)"
            self.window_start, self.loops = now, 0
        return None


class NoFaceTimer:
    """Tracks how long the camera has gone without seeing a face.

    update() is called for each frame and returns True once no face has been
    seen for `limit` seconds. A longer break between frames than `max_gap`
    (the PC slept, or the camera was unavailable) starts the count again,
    because nothing was being watched then.
    """

    def __init__(self, limit=NO_FACE_SECONDS, max_gap=SLEEP_GAP_SECONDS):
        self.limit = limit
        self.max_gap = max_gap
        self.since = None
        self.last = None

    def update(self, face_seen: bool, now: float) -> bool:
        if face_seen or self.last is None or now - self.last > self.max_gap:
            self.since = now
        self.last = now
        return now - self.since >= self.limit


class BlankFeedDetector:
    """Spots a camera picture that is black (lens covered, privacy shutter
    closed, camera stuck) or frozen (the same image over and over, such as a
    virtual camera's placeholder).

    update() is called for each frame with its average brightness and its
    average change from the previous frame (None for the first frame after the
    camera opens). It returns "black" or "frozen" once the picture has been
    like that for `limit` seconds, "recovered" when a normal picture comes back
    after such a warning, and None otherwise. Reopening the camera doesn't
    restart the count, because the picture is just as useless after it.
    """

    def __init__(self, limit=BLANK_SECONDS, black_level=BLACK_LEVEL,
                 frozen_change=FROZEN_CHANGE):
        self.limit = limit
        self.black_level = black_level
        self.frozen_change = frozen_change
        self.since = None
        self.warned = False

    def update(self, brightness: float, change, now: float):
        if brightness < self.black_level:
            problem = "black"
        elif change is None:
            return None                      # can't tell yet whether it is frozen
        elif change < self.frozen_change:
            problem = "frozen"
        else:
            self.since = None
            if self.warned:
                self.warned = False
                return "recovered"
            return None

        if self.since is None:
            self.since = now
        if not self.warned and now - self.since >= self.limit:
            self.warned = True
            return problem
        return None


# --------------------------------------------------------------------------
# Camera worker thread
# --------------------------------------------------------------------------
class CameraWorker(threading.Thread):
    def __init__(self, events: queue.Queue, detector: BiteDetector, preview: bool):
        super().__init__(daemon=True)
        self.events = events
        self.detector = detector
        self.preview = preview
        self.stop_flag = threading.Event()
        self.paused = False
        # Kept here, not per session, so reopening the camera doesn't reset them.
        self.no_face = NoFaceTimer()
        self.blank = BlankFeedDetector()

    def run(self):
        """Keep watching forever: if the camera is busy, unplugged or drops out
        (another app grabbed it, the PC woke from sleep...), wait and retry
        instead of giving up."""
        delay = RETRY_SECONDS
        while not self.stop_flag.is_set():
            try:
                result = self._session()
                if result == "quit":
                    return
                if result == "no_face":        # the camera is already released
                    self.stop_flag.set()       # so the watchdog leaves it off
                    self.events.put(("no_face", None))
                    return
                delay = RETRY_SECONDS          # session ran fine; reset back-off
            except Exception:
                log.exception("Camera loop crashed; restarting")
            if self.stop_flag.wait(delay):
                return
            delay = min(delay * 2, 60)

    @staticmethod
    def _new_stats(now):
        return {"frames": 0, "mesh": 0, "det": 0, "hands": 0, "near": 0, "since": now}

    def _session(self):
        """One camera session. Returns 'quit' to stop, 'no_face' if nobody has
        been in view for too long, or None to retry."""
        cap = cv2.VideoCapture(CAMERA_INDEX, cv2.CAP_DSHOW)
        if not cap.isOpened():
            log.warning("Could not open camera %s (busy or not connected); will retry", CAMERA_INDEX)
            cap.release()
            return None
        log.info("Camera opened")
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)

        face_mesh = mp.solutions.face_mesh.FaceMesh(
            max_num_faces=1, refine_landmarks=False,
            min_detection_confidence=0.5, min_tracking_confidence=0.5)
        # Backup face finder: works farther away (full-range model) and at
        # angles where FaceMesh gives up. Gives a mouth point + face box.
        face_det = mp.solutions.face_detection.FaceDetection(
            model_selection=1, min_detection_confidence=0.4)
        hands_model = mp.solutions.hands.Hands(
            max_num_hands=2, model_complexity=0,
            min_detection_confidence=0.5, min_tracking_confidence=0.5)

        last_mouth = None          # (x, y, face_width, timestamp)
        prev_small = None          # previous frame, shrunk, to measure how much the picture changes
        frame_gap = 1.0 / TARGET_FPS
        failures = 0
        stats = self._new_stats(time.time())
        stall = StallDetector(time.time())

        try:
            while not self.stop_flag.is_set():
                t0 = time.time()
                reason = stall.check(t0)
                if reason:
                    log.warning("Reopening the camera: %s", reason)
                    return None
                ok, frame = cap.read()
                if not ok or frame is None:
                    failures += 1
                    if failures > 30:
                        log.warning("Lost the camera feed; reopening")
                        return None
                    time.sleep(0.1)
                    continue
                failures = 0

                # --- black or frozen picture ------------------------------
                small = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (80, 60),
                                   interpolation=cv2.INTER_AREA)
                brightness = float(small.mean())
                change = None if prev_small is None else float(cv2.absdiff(small, prev_small).mean())
                prev_small = small
                problem = self.blank.update(brightness, change, time.time())
                if problem == "recovered":
                    log.info("Camera picture is back to normal")
                    self.events.put(("camera_ok", (self, None)))
                elif problem:
                    log.warning("Camera picture has been %s for %d seconds (brightness %.0f, "
                                "change %s)", problem, self.blank.limit, brightness,
                                "n/a" if change is None else f"{change:.2f}")
                    self.events.put(("camera_blank", (self, problem)))

                frame = cv2.flip(frame, 1)  # mirror, so the preview feels natural
                h, w = frame.shape[:2]
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                rgb.flags.writeable = False

                face_res = face_mesh.process(rgb)
                hand_res = hands_model.process(rgb)
                now = time.time()

                # --- mouth position -------------------------------------
                mouth = face_w = None
                face_found = False         # seen in this frame, not just remembered
                if face_res.multi_face_landmarks:
                    lm = face_res.multi_face_landmarks[0].landmark
                    pts = [(lm[i].x * w, lm[i].y * h) for i in MOUTH_POINTS]
                    mouth = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
                    face_w = _dist((lm[FACE_EDGE_POINTS[0]].x * w, lm[FACE_EDGE_POINTS[0]].y * h),
                                   (lm[FACE_EDGE_POINTS[1]].x * w, lm[FACE_EDGE_POINTS[1]].y * h))
                    last_mouth = (mouth[0], mouth[1], face_w, now)
                    stats["mesh"] += 1
                    face_found = True
                elif (det := face_det.process(rgb)).detections:
                    best = max(det.detections, key=lambda d: d.score[0])
                    data = best.location_data
                    mc = data.relative_keypoints[3]          # MOUTH_CENTER keypoint
                    mouth = (mc.x * w, mc.y * h)
                    face_w = data.relative_bounding_box.width * w
                    last_mouth = (mouth[0], mouth[1], face_w, now)
                    stats["det"] += 1
                    face_found = True
                elif last_mouth and now - last_mouth[3] < (
                        10.0 if self.detector.alert_active else MOUTH_MEMORY_SECONDS):
                    # A hand covering the face often makes tracking drop. While the
                    # pop-up is showing, remember the mouth longer so it doesn't close
                    # just because your hand is hiding your face.
                    mouth, face_w = (last_mouth[0], last_mouth[1]), last_mouth[2]

                if self.no_face.update(face_found, now):
                    log.info("No face for %d seconds; stopping the camera", self.no_face.limit)
                    return "no_face"

                # --- hands ------------------------------------------------
                hands = []
                if hand_res.multi_hand_landmarks:
                    for hl in hand_res.multi_hand_landmarks:
                        hands.append([(p.x * w, p.y * h) for p in hl.landmark])

                near, ratio = False, float("inf")
                if mouth and face_w and hands and not self.paused:
                    near, ratio = finger_near_mouth(mouth, face_w, hands)

                event = None if self.paused else self.detector.update(near, now)
                if event == "alert":
                    log.info("Alert: fingertip %.2f face-widths from mouth", ratio)
                    self.events.put(("alert", None))
                elif event == "clear":
                    self.events.put(("clear", None))

                stats["frames"] += 1
                stats["hands"] += bool(hands)
                stats["near"] += near
                if now - stats["since"] >= STATUS_LOG_SECONDS:
                    n = stats["frames"]
                    log.info("Status: %d frames, face seen %d%% (mesh %d%%, backup %d%%), "
                             "hands seen %d%%, near %d frames",
                             n, 100 * (stats["mesh"] + stats["det"]) // n, 100 * stats["mesh"] // n,
                             100 * stats["det"] // n, 100 * stats["hands"] // n, stats["near"])
                    stats = self._new_stats(now)

                if self.preview:
                    self._draw(frame, mouth, face_w, hands, near, ratio)
                    cv2.imshow("FingerGuard preview  (p = pause, q = quit)", frame)
                    key = cv2.waitKey(1) & 0xFF
                    if key == ord("q"):
                        self.events.put(("quit", None))
                        return "quit"
                    if key == ord("p"):
                        self.paused = not self.paused

                time.sleep(max(0.0, frame_gap - (time.time() - t0)))
        finally:
            cap.release()
            face_mesh.close()
            face_det.close()
            hands_model.close()
            if self.preview:
                cv2.destroyAllWindows()

    def _draw(self, frame, mouth, face_w, hands, near, ratio):
        if mouth and face_w:
            cv2.circle(frame, (int(mouth[0]), int(mouth[1])), int(NEAR_RATIO * face_w),
                       (0, 0, 255) if near else (0, 200, 0), 2)
        for hand in hands:
            for i in FINGERTIPS:
                cv2.circle(frame, (int(hand[i][0]), int(hand[i][1])), 5, (255, 160, 0), -1)
        status = "PAUSED" if self.paused else ("TOO CLOSE" if near else "ok")
        txt = f"{status}" + (f"  d={ratio:.2f}" if ratio != float("inf") else "")
        cv2.putText(frame, txt, (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                    (0, 0, 255) if near else (0, 200, 0), 2)


# --------------------------------------------------------------------------
# Pop-up UI (runs on the main thread)
# --------------------------------------------------------------------------
if pystray is not None:
    class TrayIcon(pystray.Icon):
        """Opens the menu on a left click too, not only a right click."""

        def _on_notify(self, wparam, lparam):
            if lparam == WM_LBUTTONUP:
                lparam = WM_RBUTTONUP
            super()._on_notify(wparam, lparam)


class App:
    def __init__(self, preview: bool):
        self.root = tk.Tk()
        self.root.withdraw()
        try:
            self.root.iconbitmap(default=ICON_FILE)  # also used by every pop-up
        except tk.TclError:
            log.warning("Could not load the window icon from %s", ICON_FILE)
        self.events: queue.Queue = queue.Queue()
        self.preview = preview
        self.detector = BiteDetector()
        self.worker = None         # created when the camera is started
        self.watching = False      # True while the camera is on
        self.popup = None
        self.prompt = None
        self.prompt_go = None      # what the open prompt's first button does
        self.camera_problem = None  # "black" or "frozen" while the picture is useless
        self.camera_warning = None  # the window saying so
        self.tray = None

    def run(self):
        self.root.report_callback_exception = (
            lambda *exc: log.error("UI error", exc_info=exc))
        self._start_tray()
        self.root.after(0, self._ask_to_activate)
        self.root.after(100, self._poll)
        try:
            self.root.mainloop()
        finally:
            if self.worker:
                self.worker.stop_flag.set()
            if self.tray:
                self.tray.stop()
            log.info("Exiting")

    # --- tray icon ---------------------------------------------------------
    def _start_tray(self):
        """Show an icon among the taskbar's hidden icons. Clicking it offers
        Pause/Resume and Stop. Its clicks arrive on the tray's own thread, so
        they are passed to the UI thread through the event queue."""
        if pystray is None:
            log.warning("pystray is not installed; running without a tray icon")
            return
        try:
            menu = pystray.Menu(
                pystray.MenuItem(lambda _item: "Pause" if self.watching else "Resume",
                                 lambda: self.events.put(("tray_toggle", None))),
                pystray.MenuItem("Stop", lambda: self.events.put(("tray_stop", None))))
            self.tray = TrayIcon("FingerGuard", Image.open(ICON_FILE),
                                 "FingerGuard: off", menu)
            self.tray.run_detached()
        except Exception:
            log.exception("Could not create the tray icon")
            self.tray = None

    def _set_watching(self, watching: bool):
        self.watching = watching
        self._update_tray()

    def _update_tray(self):
        if self.tray:
            if not self.watching:
                self.tray.title = "FingerGuard: off"
            elif self.camera_problem:
                self.tray.title = f"FingerGuard: camera picture is {self.camera_problem}"
            else:
                self.tray.title = "FingerGuard: watching"
            self.tray.update_menu()

    def _tray_toggle(self):
        if self.watching:
            log.info("Paused from the tray")
            self._stop_camera()
            self._close_popup()
        elif self.prompt is not None and self.prompt.winfo_exists():
            self.prompt_go()       # same as clicking Activate / Resume in the window
        else:
            log.info("Resumed from the tray")
            self._start_camera()

    # --- camera --------------------------------------------------------------
    def _start_camera(self):
        if self.worker and self.worker.is_alive():
            self.worker.stop_flag.set()
            self.worker.join(timeout=2)  # let it release the camera first
        self._clear_camera_warning()     # the new worker checks the picture afresh
        self.detector = BiteDetector()
        self.worker = CameraWorker(self.events, self.detector, self.preview)
        self.worker.start()
        self._set_watching(True)

    def _stop_camera(self):
        if self.worker:
            self.worker.stop_flag.set()  # the watchdog leaves a stopped worker alone
        self._clear_camera_warning()
        self._set_watching(False)

    def _ask_to_activate(self):
        # Nothing opens the camera until Activate is clicked.
        self._ask("Activate FingerGuard?", "The camera is used only if you activate it.",
                  "Activate", self._activate)

    def _ask_to_resume(self):
        self._ask("No face detected", "The camera is stopped. Resume watching?",
                  "Resume", self._resume)

    def _ask(self, heading, detail, go_label, go):
        """Show a two-button window. `go_label` runs `go`; Terminate, Esc or
        closing the window quits the app."""
        win = tk.Toplevel(self.root)
        self.prompt = win
        self.prompt_go = go
        win.title("FingerGuard")
        win.resizable(False, False)
        win.protocol("WM_DELETE_WINDOW", self._terminate)
        win.bind("<Escape>", lambda _event: self._terminate())

        tk.Label(win, text=heading, font=("Segoe UI", 16, "bold")
                 ).pack(padx=40, pady=(25, 5))
        tk.Label(win, text=detail, font=("Segoe UI", 11)
                 ).pack(padx=40, pady=(0, 20))
        buttons = tk.Frame(win)
        buttons.pack(pady=(0, 25))
        self.go_button = tk.Button(buttons, text=go_label, width=12,
                                   font=("Segoe UI", 11), command=go)
        self.go_button.pack(side="left", padx=10)
        self.terminate_button = tk.Button(buttons, text="Terminate", width=12,
                                          font=("Segoe UI", 11), command=self._terminate)
        self.terminate_button.pack(side="left", padx=10)

        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"+{(sw - win.winfo_width()) // 2}+{sh // 3}")
        win.attributes("-topmost", True)
        win.update()
        self._force_front(win, keep_on_top=False)

    def _activate(self):
        log.info("Activated")
        self.prompt.destroy()
        self._start_camera()
        self.root.after(30000, self._watchdog)   # only once active: it starts the camera

    def _resume(self):
        # _watchdog is still scheduled; only the camera needs restarting.
        log.info("Resumed")
        self.prompt.destroy()
        self._start_camera()

    def _terminate(self):
        log.info("Terminated from the pop-up window")
        self.root.quit()

    def _watchdog(self):
        # If the camera thread ever died, start a fresh one.
        if not self.worker.is_alive() and not self.worker.stop_flag.is_set():
            log.warning("Camera thread was not running; restarting it")
            self.worker = CameraWorker(self.events, self.detector, self.preview)
            self.worker.start()
        self.root.after(30000, self._watchdog)

    def _poll(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "alert" and self.watching:
                    self._show_popup()
                elif kind == "clear":
                    self._close_popup()
                elif kind == "no_face" and self.watching:
                    self._clear_camera_warning()
                    self._set_watching(False)
                    self._close_popup()
                    self._ask_to_resume()
                elif kind in ("camera_blank", "camera_ok") and payload[0] is self.worker:
                    # Ignore what a camera thread that has since been replaced said.
                    if kind == "camera_ok":
                        self._clear_camera_warning()
                    elif self.watching:
                        self._show_camera_warning(payload[1])
                elif kind == "tray_toggle":
                    self._tray_toggle()
                elif kind == "tray_stop":
                    log.info("Stopped from the tray")
                    self.root.quit()
                    return
                elif kind == "quit":
                    self.root.quit()
                    return
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _close_popup(self):
        if self.popup is not None and self.popup.winfo_exists():
            self.popup.destroy()

    def _show_camera_warning(self, problem):
        """Say that the camera picture is useless. Shown once per problem; it
        closes by itself when the picture comes back, and OK, Esc or closing
        it only hides the window (the tray icon's tooltip still says so)."""
        self.camera_problem = problem
        self._update_tray()
        if self.camera_warning is not None and self.camera_warning.winfo_exists():
            self.camera_warning.destroy()
        if problem == "black":
            heading = "The camera picture is black"
            detail = ("Is the lens covered or the camera's privacy shutter closed?\n"
                      "FingerGuard can't see your hands until the picture is back.\n"
                      "If the lens is clear, unplug the webcam and plug it back in.")
        else:
            heading = "The camera picture isn't changing"
            detail = ("The camera may be stuck, or it may be a virtual camera.\n"
                      "FingerGuard can't see your hands until the picture moves again.\n"
                      "Try unplugging the webcam and plugging it back in.")

        win = tk.Toplevel(self.root)
        self.camera_warning = win
        win.title("FingerGuard")
        win.resizable(False, False)
        win.protocol("WM_DELETE_WINDOW", win.destroy)
        win.bind("<Escape>", lambda _event: win.destroy())
        tk.Label(win, text=heading, font=("Segoe UI", 16, "bold")
                 ).pack(padx=40, pady=(25, 5))
        tk.Label(win, text=detail, font=("Segoe UI", 11), justify="center"
                 ).pack(padx=40, pady=(0, 20))
        tk.Button(win, text="OK", width=12, font=("Segoe UI", 11), command=win.destroy
                  ).pack(pady=(0, 25))

        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"+{(sw - win.winfo_width()) // 2}+{sh // 3}")
        win.attributes("-topmost", True)
        win.update()
        self._force_front(win, keep_on_top=False)

    def _clear_camera_warning(self):
        if self.camera_problem is None:
            return
        self.camera_problem = None
        if self.camera_warning is not None and self.camera_warning.winfo_exists():
            self.camera_warning.destroy()
        self._update_tray()

    def _show_popup(self):
        if self.popup is not None and self.popup.winfo_exists():
            return
        if winsound:
            threading.Thread(target=winsound.MessageBeep, args=(winsound.MB_ICONEXCLAMATION,),
                             daemon=True).start()

        win = tk.Toplevel(self.root)
        self.popup = win
        win.title("FingerGuard")
        win.attributes("-topmost", True)
        win.configure(bg="#b3261e")
        win.resizable(False, False)

        tk.Label(win, text="✋", font=("Segoe UI Emoji", 48), bg="#b3261e", fg="white"
                 ).pack(padx=40, pady=(20, 0))
        tk.Label(win, text=MESSAGE, font=("Segoe UI", 20, "bold"), bg="#b3261e", fg="white"
                 ).pack(padx=40, pady=(0, 25))

        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry(f"+{(sw - win.winfo_width()) // 2}+{sh // 5}")
        win.update()
        self._force_front(win)
        win.after(POPUP_MAX_SECONDS * 1000, lambda: win.winfo_exists() and win.destroy())

    def _force_front(self, win, keep_on_top=True):
        """Push the pop-up above everything, including full-screen apps.

        Windows normally refuses to let a background program take the
        foreground, and full-screen apps (video players, browsers in F11,
        games) often mark themselves 'topmost' too. Borrowing the foreground
        window's input queue lets us become the active topmost window, which
        puts us above them. We repeat it while the pop-up is open in case the
        full-screen app grabs the top spot back.
        """
        if not win.winfo_exists():
            return
        try:
            import ctypes
            user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
            hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
            HWND_TOPMOST = -1
            SWP_NOMOVE, SWP_NOSIZE, SWP_SHOWWINDOW = 0x0002, 0x0001, 0x0040
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            fg = user32.GetForegroundWindow()
            if fg and fg != hwnd:
                fg_thread = user32.GetWindowThreadProcessId(fg, None)
                me = kernel32.GetCurrentThreadId()
                attached = fg_thread != me and user32.AttachThreadInput(me, fg_thread, True)
                try:
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
                finally:
                    if attached:
                        user32.AttachThreadInput(me, fg_thread, False)
        except Exception:
            win.attributes("-topmost", True)
            win.lift()
            win.focus_force()
        if keep_on_top:
            win.after(150, lambda: self._force_front(win))


def _already_running() -> bool:
    """Use a named Windows mutex so only one copy watches the camera."""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        _already_running.handle = kernel32.CreateMutexW(None, False, "FingerGuard_SingleInstance")
        return kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return False


def main():
    import os
    import sys
    # pythonw.exe (no console) has no stdout/stderr; give libraries somewhere to write.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--preview", action="store_true",
                    help="show the camera view with a debug overlay (p = pause, q = quit)")
    args = ap.parse_args()

    handler = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=512_000, backupCount=1,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                                           "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)

    if _already_running():
        print("FingerGuard is already running.")
        return
    log.info("Started (preview=%s)", args.preview)
    try:
        App(preview=args.preview).run()
    except Exception:
        log.exception("Fatal error")
        raise


if __name__ == "__main__":
    main()
