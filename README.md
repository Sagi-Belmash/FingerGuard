# FingerGuard

Watches you through the webcam and shows a pop-up ("Stop biting your fingers!")
plus a short beep when your fingertips stay near your mouth for about 0.7 seconds.

Everything runs locally. Frames are analyzed in memory and discarded. Nothing is
recorded or uploaded.

## Use it

Every time the app starts (including preview and auto-start at login), a window
asks you to **Activate** or **Terminate** it. The camera is used only after you
click Activate. Terminate, Esc or closing the window quits the app. Nothing is
watched while the window is waiting for your answer.

If the camera sees no face for five minutes, the app stops the camera and asks
you to **Resume** or **Terminate**. The camera stays off until you click Resume.
Time when the PC is asleep or the camera is unavailable doesn't count.

While it runs, the FingerGuard icon (the hand) sits among the taskbar's hidden
icons (the `^` arrow next to the clock). Click it for a menu:

- **Pause** turns the camera off; the menu then shows **Resume**, which turns it
  back on. Resume also answers an open Activate or Resume window.
- **Stop** quits the app.

Hovering over the icon shows whether it is watching or off.

| What | How |
|---|---|
| Start in the background | double-click `start.bat` |
| See what the camera detects | double-click `preview.bat` (`p` = pause, `q` = quit) |
| Pause or stop it | click the tray icon, or double-click `stop.bat` to stop |
| Start automatically at login | `powershell -ExecutionPolicy Bypass -File install_startup.ps1` |
| Turn off auto-start | `powershell -ExecutionPolicy Bypass -File install_startup.ps1 -Remove` |

The pop-up stays while your fingers are at your mouth and closes by itself
half a second after you move them away (or after 60 seconds at most).
To pause it while you eat, choose Pause from the tray icon, then Resume afterwards.

## The .exe

`build_exe.bat` builds `dist\FingerGuard.exe`, a single file that runs
without Python. Its icon is `logo.ico`. Double-click it to start; it can take a
few seconds to open. It writes `finger_guard.log` next to itself, so keep it in a
folder you can write to. Stop it from its tray icon; `stop.bat` doesn't stop the
.exe. Run `build_exe.bat` again after changing the code.

## If it stops working

Open `finger_guard.log` in this folder. Once a minute it writes a status line
like `face seen 90%, hands seen 5%`. If `face seen` is low, the camera can't see
you well (lighting, angle, or another app is using the camera). If the camera is
busy or disconnected, the program now waits and retries on its own instead of
quitting. It also reopens the camera after a long pause (such as the PC
sleeping) or when the feed stays very slow, and logs `Reopening the camera`.

If the camera picture stays black (lens covered, privacy shutter closed, camera
stuck) or frozen (the same image over and over, as a virtual camera such as OBS
Virtual Camera sends when it isn't running) for 20 seconds, a window says so and
the tray icon's tooltip reads `camera picture is black` or `is frozen`. The
window closes by itself once the picture is back. Uncovering the lens, or
unplugging the webcam and plugging it back in, usually fixes it.

## Tuning

Edit the values at the top of `finger_guard.py`:

- `NEAR_RATIO` (0.30): how close counts as "near", as a fraction of your face
  width. Lower it if you get false alarms, raise it if it misses you.
- `HOLD_SECONDS` (0.7): how long your fingers must stay near before it alerts.
- `CLEAR_SECONDS` (0.5): how long your fingers must be away before the pop-up closes.
- `COOLDOWN_SECONDS` (3): minimum time between pop-ups.
- `NO_FACE_SECONDS` (300): how long without a face before the camera is stopped.
- `TARGET_FPS` (15): lower it to use less CPU.
- `BLANK_SECONDS` (20): how long the picture must be black or frozen before the
  warning appears.

Use `preview.bat` while tuning. The circle around your mouth is the trigger
zone, and `d=` shows how close your nearest fingertip is.

## Setup (already done)

```
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Requires Python 3.12. MediaPipe has no wheels for 3.14 yet.
