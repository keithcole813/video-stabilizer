# Video Stabilizer — Testing Plan (Beat Lab rules, applied)

Version: 0.1.0 — testing build. Not 1.0 until Keith says done/flawless.

## Ship gate
- Keith's MacBook Pro (2019 Intel, macOS 15.7.9) is the test floor.
- Amy's Linux sandbox tests passing is NOT Mac proof.
- A build is testable only when: DMG is in a GitHub Release AND the download
  page at keithcole813.github.io/video-stabilizer/ reads that exact version.

## Before every test verdict
- Confirm version in the app itself: launcher window title and web UI
  header/footer both say "Video Stabilizer v0.1.0".
- If the version doesn't match the page, stop — wrong build.

## Test sequence for v0.1.0
1. Download DMG from the page, open, drag to Applications.
2. First launch: Right-click > Open (unsigned). Does the control window open?
3. Does the browser open the UI at 127.0.0.1:5003? Note which ffmpeg the
   control window says it's using (bundled vs system fallback).
4. Run a SHORT clip first (the 8s cheer clip class), Cole V2 preset.
   Check: Pass 1 -> Pass 2 -> Done, download works, Before/After stills show.
5. Only then try a large file (the 530 MB case that broke the web edition).
6. Report back: what worked, what didn't, with the version number.

## Feedback style (Beat Lab)
- Collect comments first, don't rebuild per-comment.
- Keith says "do it" / gives the batch, then Amy builds the next 0.x.
- Version ticks 0.1.0 -> 0.2.0 -> ... for batches. 1.0 is reserved.
