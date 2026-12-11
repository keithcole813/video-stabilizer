# Video Stabilizer — Mac Desktop

Local desktop app for stabilizing shaky video — FFmpeg **vidstab**, two-pass,
with presets and every raw knob exposed. Built for Keith Cole (Dec 2026).

This is the Mac desktop packaging of the app first built and verified as a
local Flask web app on Dec 10, 2026 (8-second 1080p clip, measured jitter
3.70 → 1.34 px/frame). The engine, presets, and API are unchanged; this repo
wraps it in a double-clickable `.app` for Keith's MacBook Pro.

**Version: 0.1.0 — testing build. It does not become 1.0 until Keith says
it's done / flawless.** The version shows in the launcher window title and
in the web UI header/footer, so you can always confirm which build you're
testing (same habit as Beat Lab).

## Target machine

- MacBook Pro 13-inch, 2019 — Intel Core i5, x86_64
- macOS 15.7.9 Sequoia
- Intel Iris integrated graphics only

## Install (unsigned app)

1. Download `Video-Stabilizer-v0.1.0-macOS-Intel.dmg` from Releases.
2. Open the DMG and drag **Video Stabilizer** to Applications.
3. **First launch: Right-click (or Control-click) the app → Open**, then
   click Open again. This is normal for an unsigned app — macOS will block
   a plain double-click the first time.
4. A small control window opens and your browser opens the stabilizer UI
   at `http://127.0.0.1:5003/` (a nearby free port if 5003 is busy).
   Use **Quit** in the control window when you're done.

Your videos and jobs are kept in
`~/Library/Application Support/VideoStabilizer/data/` — nothing is written
inside the app bundle, so running from the DMG is safe.

## Presets

- **Cole V2 — Proven** (default): the recipe that fixed the cheer clips —
  shakiness 10, accuracy 15, stepsize 2, smoothing 20, fixed zoom 4%, CRF 17.
- **Light Touch** — mild shake, keeps the natural feel.
- **Balanced** — everyday middle ground.
- **Maximum Smooth** — heavy smoothing + dynamic zoom, gimbal look.
- **Wobble Guard** — caps shift (40 px) and rotation (3°) so the frame
  can't chase moving subjects; fixed zoom 5%. Built from the V1 failure.
- **Action / Fast Motion** — faster, coarser analysis for sports.
- **Handheld Walk** — long smoothing window + adaptive zoom.
- **Tripod Lock** — virtual tripod, locks to the first frame (static shots).

Touching any control after picking a preset switches to a Custom recipe.
All Pass 1 (analysis), Pass 2 (smoothing/frame), and Output knobs from the
original app are exposed in the UI.

## How the build works

- GitHub Actions (`.github/workflows/build-dmg.yml`) runs on **macos-13**
  (Intel), installs ffmpeg via Homebrew, builds with PyInstaller
  (`--windowed --onedir`, certifi collected, ffmpeg/ffprobe bundled),
  stamps the version into `Info.plist`, then **re-signs ad-hoc**
  (`codesign --force --deep --sign -`) and verifies — skipping the re-sign
  after a plist edit makes Gatekeeper call the app "damaged."
- The DMG is attached to the GitHub Release for the `v*` tag.

### Known build risk — ffmpeg dylibs

Homebrew's ffmpeg links many shared libraries. PyInstaller's
`--add-binary` copies the executables, not those dylibs. The workflow tries
`dylibbundler` on a best-effort basis; if the bundled ffmpeg still won't
run on a clean Mac, the launcher detects that and falls back to a system
ffmpeg (PATH / `/opt/homebrew/bin` / `/usr/local/bin`), and shows which
ffmpeg it's using in the control window. **The DMG is not verified until
the CI build and a real test on Keith's MacBook Pro say so** — a pass on
any other machine is not Mac proof.

### Build-status note

Don't trust a watcher script alone to call a build failed — check the
run's jobs directly (`gh api .../actions/runs/<id>/jobs`). That lesson
came from CrateMatch, where a watcher reported failure mid-flight on a
build that completed successfully.

## Run from source (dev)

```bash
pip install -r requirements.txt   # flask, certifi — plus a system ffmpeg with libvidstab
python3 desktop_launcher.py       # control window + browser UI
# or headless web UI only:
python3 web_app.py                # http://localhost:5003
```
