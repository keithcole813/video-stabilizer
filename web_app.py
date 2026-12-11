#!/usr/bin/env python3
"""Video Stabilizer — local web app (Flask + FFmpeg vidstab, two-pass).

Drop in a video, pick a preset or dial in every vidstab knob yourself,
and download the stabilized result. Built for Keith Cole, Dec 2026.

Run:  ~/denoise-venv/bin/python web_app.py     (port 5003)
Mac desktop build v0.1.0 — frozen-aware paths (see desktop_launcher.py).
"""
import json
import os
import ssl
import sys
import re
import shutil
import subprocess
import threading
import time
import uuid

from flask import (Flask, jsonify, redirect, render_template_string,
                   request, send_file, url_for)

VERSION = "0.1.0"

# --- Frozen / bundle awareness (PyInstaller, CrateMatch lessons) -----------
# When frozen, __file__ / cwd may point inside a read-only .app / DMG, so:
#  * bundled ffmpeg/ffprobe (--add-binary) live next to the executable /
#    in sys._MEIPASS — check there first;
#  * writable data must NOT live in the bundle — use Application Support.
IS_FROZEN = bool(getattr(sys, "frozen", False))
_MEIPASS = getattr(sys, "_MEIPASS", None)

def _bundle_dirs():
    dirs = []
    if IS_FROZEN:
        try:
            dirs.append(os.path.dirname(os.path.abspath(sys.executable)))
        except Exception:
            pass
        if _MEIPASS:
            dirs.append(_MEIPASS)
            # macOS .app: executable is Contents/MacOS/, binaries may be in
            # Contents/Resources/ or Contents/Frameworks/
            dirs.append(os.path.join(os.path.dirname(_MEIPASS), "Resources"))
            dirs.append(os.path.join(os.path.dirname(_MEIPASS), "Frameworks"))
    dirs.append(os.path.dirname(os.path.abspath(__file__)))
    return dirs

def resolve_tool(name):
    """Resolve ffmpeg/ffprobe: bundle first, then PATH, then brew prefixes."""
    exe = name + (".exe" if sys.platform.startswith("win") else "")
    for d in _bundle_dirs():
        cand = os.path.join(d, exe)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        cand = os.path.join(prefix, exe)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return name  # last resort: let subprocess raise a clear error

FFMPEG = resolve_tool("ffmpeg")
FFPROBE = resolve_tool("ffprobe")
FFMPEG_SOURCE = "bundled" if any(FFMPEG.startswith(d) for d in _bundle_dirs()[:3]) and IS_FROZEN else "system"

def ffmpeg_works(path=None):
    """True if the resolved ffmpeg actually runs (bundled dylibs can fail)."""
    try:
        r = subprocess.run([path or FFMPEG, "-version"], capture_output=True, timeout=15)
        return r.returncode == 0
    except Exception:
        return False

def ensure_working_ffmpeg():
    """Fallback (per task): if bundled ffmpeg won't run, fall back to system."""
    global FFMPEG
    if ffmpeg_works(FFMPEG):
        return FFMPEG
    for cand in (shutil.which("ffmpeg"), "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if cand and cand != FFMPEG and ffmpeg_works(cand):
            FFMPEG = cand
            return FFMPEG
    return FFMPEG

# netutil-style HTTPS guard: frozen macOS apps have no CA store for urllib.
# Always build HTTPS contexts from certifi when available (CrateMatch lesson).
def get_ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()

BASE = os.path.dirname(os.path.abspath(__file__))
if IS_FROZEN:
    DATA = os.path.join(os.path.expanduser("~"), "Library",
                        "Application Support", "VideoStabilizer", "data")
else:
    DATA = os.path.join(BASE, "data")
UPLOADS = os.path.join(DATA, "uploads")
JOBS_DIR = os.path.join(DATA, "jobs")
for d in (UPLOADS, JOBS_DIR):
    os.makedirs(d, exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024 * 1024  # 8 GB

JOBS = {}          # job_id -> dict
JOBS_LOCK = threading.Lock()
RUNNING = {"job": None, "proc": None}   # one job at a time

# ---------------------------------------------------------------- presets
# Values mirror the raw filter ranges. maxangle is stored in DEGREES in the
# UI/presets and converted to radians when the command is built.
PRESETS = {
    "cole_v2": {
        "label": "Cole V2 — Proven (default)",
        "desc": "The recipe that fixed Nya's cheer clips: fine motion analysis, "
                "fixed 4% zoom, smoothing 20. Wobble-free is the bar.",
        "p": dict(shakiness=10, accuracy=15, stepsize=2, mincontrast=0.25,
                  tripod=0, smoothing=20, optalgo=0, maxshift=-1, maxangle=-1,
                  crop=0, relative=1, invert=0, zoom=4, optzoom=0,
                  zoomspeed=0.25, interpol=2),
    },
    "light": {
        "label": "Light Touch",
        "desc": "Takes the edge off mild handheld shake, keeps the natural feel.",
        "p": dict(shakiness=5, accuracy=10, stepsize=4, mincontrast=0.25,
                  tripod=0, smoothing=8, optalgo=0, maxshift=-1, maxangle=-1,
                  crop=0, relative=1, invert=0, zoom=0, optzoom=1,
                  zoomspeed=0.25, interpol=2),
    },
    "balanced": {
        "label": "Balanced",
        "desc": "Everyday middle ground for walking-and-talking footage.",
        "p": dict(shakiness=7, accuracy=12, stepsize=4, mincontrast=0.25,
                  tripod=0, smoothing=15, optalgo=1, maxshift=-1, maxangle=-1,
                  crop=0, relative=1, invert=0, zoom=0, optzoom=1,
                  zoomspeed=0.25, interpol=2),
    },
    "maxsmooth": {
        "label": "Maximum Smooth",
        "desc": "Heavy smoothing with dynamic zoom — gimbal-look for very shaky clips.",
        "p": dict(shakiness=10, accuracy=15, stepsize=2, mincontrast=0.25,
                  tripod=0, smoothing=40, optalgo=1, maxshift=-1, maxangle=-1,
                  crop=0, relative=1, invert=0, zoom=0, optzoom=2,
                  zoomspeed=0.25, interpol=3),
    },
    "wobble_guard": {
        "label": "Wobble Guard",
        "desc": "Built for the V1 failure: capped shift/rotation so the frame "
                "can't chase moving subjects and breathe. Fixed zoom, no auto-zoom.",
        "p": dict(shakiness=10, accuracy=15, stepsize=2, mincontrast=0.3,
                  tripod=0, smoothing=25, optalgo=0, maxshift=40, maxangle=3,
                  crop=0, relative=1, invert=0, zoom=5, optzoom=0,
                  zoomspeed=0.25, interpol=3),
    },
    "action": {
        "label": "Action / Fast Motion",
        "desc": "Faster, coarser analysis for sports and quick pans.",
        "p": dict(shakiness=10, accuracy=9, stepsize=6, mincontrast=0.25,
                  tripod=0, smoothing=10, optalgo=2, maxshift=-1, maxangle=-1,
                  crop=0, relative=1, invert=0, zoom=0, optzoom=2,
                  zoomspeed=0.5, interpol=2),
    },
    "walk": {
        "label": "Handheld Walk",
        "desc": "Long smoothing window + adaptive zoom for walk-and-shoot footage.",
        "p": dict(shakiness=9, accuracy=12, stepsize=4, mincontrast=0.25,
                  tripod=0, smoothing=30, optalgo=1, maxshift=-1, maxangle=-1,
                  crop=0, relative=1, invert=0, zoom=0, optzoom=2,
                  zoomspeed=0.5, interpol=3),
    },
    "tripod": {
        "label": "Tripod Lock",
        "desc": "Virtual tripod: locks the frame to the first frame. For static "
                "shots with bump/jitter, not for intentional camera moves.",
        "p": dict(shakiness=10, accuracy=15, stepsize=2, mincontrast=0.25,
                  tripod=1, smoothing=0, optalgo=0, maxshift=-1, maxangle=-1,
                  crop=0, relative=0, invert=0, zoom=2, optzoom=0,
                  zoomspeed=0.25, interpol=3),
    },
}

DEFAULTS = dict(PRESETS["cole_v2"]["p"])
DEFAULTS.update(dict(crf=17, enc_preset="veryfast", audio="copy",
                     scale="none", suffix="_stabilized"))


def clamp_params(raw):
    """Validate/clamp every knob to the real filter ranges."""
    p = dict(DEFAULTS)
    def gi(name, lo, hi):
        try:
            v = int(float(raw.get(name, p[name])))
        except (TypeError, ValueError):
            v = p[name]
        return max(lo, min(hi, v))
    def gf(name, lo, hi):
        try:
            v = float(raw.get(name, p[name]))
        except (TypeError, ValueError):
            v = p[name]
        return max(lo, min(hi, v))
    p["shakiness"] = gi("shakiness", 1, 10)
    p["accuracy"] = gi("accuracy", max(1, p["shakiness"]), 15)
    p["stepsize"] = gi("stepsize", 1, 32)
    p["mincontrast"] = gf("mincontrast", 0.0, 1.0)
    p["tripod"] = gi("tripod", 0, 100000)
    p["smoothing"] = gi("smoothing", 0, 1000)
    p["optalgo"] = gi("optalgo", 0, 2)
    p["maxshift"] = gi("maxshift", -1, 500)
    p["maxangle"] = gf("maxangle", -1, 180)      # degrees in the UI
    p["crop"] = gi("crop", 0, 1)
    p["relative"] = gi("relative", 0, 1)
    p["invert"] = gi("invert", 0, 1)
    p["zoom"] = gf("zoom", -100, 100)
    p["optzoom"] = gi("optzoom", 0, 2)
    p["zoomspeed"] = gf("zoomspeed", 0, 5)
    p["interpol"] = gi("interpol", 0, 3)
    p["crf"] = gi("crf", 0, 51)
    ep = str(raw.get("enc_preset", p["enc_preset"]))
    p["enc_preset"] = ep if ep in ("ultrafast", "superfast", "veryfast",
                                   "faster", "fast", "medium", "slow",
                                   "slower", "veryslow") else "veryfast"
    au = str(raw.get("audio", p["audio"]))
    p["audio"] = au if au in ("copy", "aac", "none") else "copy"
    sc = str(raw.get("scale", p["scale"]))
    p["scale"] = sc if sc in ("none", "1080", "720", "480") else "none"
    suf = re.sub(r"[^A-Za-z0-9_-]", "", str(raw.get("suffix", p["suffix"])))
    p["suffix"] = suf[:40] or "_stabilized"
    return p


def probe(path):
    """Return (duration_sec, total_frames, width, height, fps) best-effort."""
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=60)
        info = json.loads(out.stdout or "{}")
        dur = float(info.get("format", {}).get("duration", 0) or 0)
        for s in info.get("streams", []):
            if s.get("codec_type") == "video":
                fps = 0.0
                fr = s.get("avg_frame_rate", "0/1")
                try:
                    n, d = fr.split("/")
                    fps = float(n) / float(d) if float(d) else 0.0
                except Exception:
                    pass
                frames = int(s.get("nb_frames") or 0)
                if not frames and dur and fps:
                    frames = int(dur * fps)
                return dur, frames, int(s.get("width", 0)), int(s.get("height", 0)), fps
    except Exception:
        pass
    return 0.0, 0, 0, 0, 0.0


def build_cmds(src, jobdir, p):
    trf = os.path.join(jobdir, "transforms.trf")
    detect = (f"vidstabdetect=shakiness={p['shakiness']}:accuracy={p['accuracy']}"
              f":stepsize={p['stepsize']}:mincontrast={p['mincontrast']}"
              f":tripod={p['tripod']}:result={trf}")
    maxangle_rad = -1 if p["maxangle"] < 0 else round(p["maxangle"] * 3.14159265 / 180.0, 5)
    transform = (f"vidstabtransform=input={trf}:smoothing={p['smoothing']}"
                 f":optalgo={p['optalgo']}:maxshift={p['maxshift']}"
                 f":maxangle={maxangle_rad}:crop={p['crop']}"
                 f":relative={p['relative']}:invert={p['invert']}"
                 f":zoom={p['zoom']}:optzoom={p['optzoom']}"
                 f":zoomspeed={p['zoomspeed']}:interpol={p['interpol']}")
    if p["tripod"]:
        transform += ":tripod=1"
    if p["scale"] != "none":
        transform += f",scale=-2:{p['scale']}"
    cmd1 = [FFMPEG, "-y", "-v", "error", "-progress", "pipe:1", "-nostats",
            "-i", src, "-vf", detect, "-f", "null", "-"]
    cmd2 = [FFMPEG, "-y", "-v", "error", "-progress", "pipe:1", "-nostats",
            "-i", src, "-vf", transform,
            "-c:v", "libx264", "-crf", str(p["crf"]), "-preset", p["enc_preset"],
            "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    if p["audio"] == "copy":
        cmd2 += ["-c:a", "copy"]
    elif p["audio"] == "aac":
        cmd2 += ["-c:a", "aac", "-b:a", "192k"]
    else:
        cmd2 += ["-an"]
    return cmd1, cmd2


def run_ffmpeg(job, cmd, pass_no, total_frames):
    job["pass"] = pass_no
    job["progress"] = 0
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    RUNNING["proc"] = proc
    for line in proc.stdout:
        if job.get("cancelled"):
            proc.kill()
            break
        m = re.match(r"frame=\s*(\d+)", line or "")
        if m and total_frames:
            job["progress"] = min(99, round(100 * int(m.group(1)) / total_frames))
        elif line and "error" in line.lower():
            job.setdefault("log", []).append(line.strip()[:300])
    proc.wait()
    RUNNING["proc"] = None
    return proc.returncode


def grab_frame(src, out, at_sec):
    subprocess.run([FFMPEG, "-y", "-v", "error", "-ss", str(at_sec),
                    "-i", src, "-frames:v", "1", "-q:v", "3", out],
                   capture_output=True, timeout=120)


def job_worker(job_id):
    job = JOBS[job_id]
    try:
        dur, frames, w, h, fps = probe(job["src"])
        job.update(duration=dur, frames=frames, width=w, height=h)
        cmd1, cmd2 = build_cmds(job["src"], job["dir"], job["params"])
        job["cmd_preview"] = " ".join(cmd2)
        job["status"] = "running"
        if run_ffmpeg(job, cmd1, 1, frames) != 0 or job.get("cancelled"):
            raise RuntimeError("Pass 1 (analysis) failed or was cancelled — see log.")
        out = os.path.join(job["dir"], job["outname"])
        cmd2 = cmd2 + [out]
        job["cmd_preview"] = " ".join(cmd2)
        if run_ffmpeg(job, cmd2, 2, frames) != 0 or job.get("cancelled"):
            raise RuntimeError("Pass 2 (render) failed or was cancelled — see log.")
        job["out"] = out
        job["out_size"] = os.path.getsize(out)
        # before/after stills at the midpoint for a quick eyeball check
        mid = max(0.5, dur / 2) if dur else 1
        grab_frame(job["src"], os.path.join(job["dir"], "before.jpg"), mid)
        grab_frame(out, os.path.join(job["dir"], "after.jpg"), mid)
        job["progress"] = 100
        job["status"] = "done"
    except Exception as e:  # noqa: BLE001
        job["status"] = "cancelled" if job.get("cancelled") else "error"
        job["error"] = str(e)
    finally:
        RUNNING["job"] = None


# ------------------------------------------------------------------- HTML
PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Video Stabilizer v__VERSION__</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, sans-serif; background:#101216; color:#e8eaed; }
  .wrap { max-width: 880px; margin: 0 auto; padding: 20px 16px 60px; }
  h1 { font-size: 24px; margin: 6px 0 2px; }
  .sub { color:#9aa0a6; font-size: 14px; margin-bottom: 18px; }
  .card { background:#1a1d23; border:1px solid #2c3038; border-radius:14px; padding:16px; margin-bottom:16px; }
  .card h2 { font-size:15px; margin:0 0 4px; letter-spacing:.04em; text-transform:uppercase; color:#c9cdd4; }
  .card .hint { color:#9aa0a6; font-size:12.5px; margin:0 0 12px; }
  #drop { border:2px dashed #3c4250; border-radius:12px; padding:26px; text-align:center; cursor:pointer; }
  #drop.over { border-color:#e8b33c; background:#22242c; }
  #drop .big { font-size:16px; }
  #fileinfo { color:#c9cdd4; font-size:13px; margin-top:8px; }
  select, input[type=number], input[type=text] { background:#12141a; color:#e8eaed; border:1px solid #3c4250; border-radius:8px; padding:7px 9px; font-size:14px; }
  select { width:100%; padding:10px; font-size:15px; }
  #presetdesc { color:#e8b33c; font-size:13px; margin-top:8px; min-height:18px; }
  .grid { display:grid; grid-template-columns: repeat(auto-fill, minmax(240px,1fr)); gap:12px 18px; }
  .ctl label { display:flex; justify-content:space-between; font-size:13px; color:#c9cdd4; margin-bottom:5px; }
  .ctl label output { color:#e8b33c; font-variant-numeric: tabular-nums; }
  .ctl input[type=range] { width:100%; accent-color:#e8b33c; }
  .ctl .row { display:flex; gap:8px; align-items:center; }
  .ctl .row input[type=number] { width:84px; }
  .ctl select { padding:7px 9px; font-size:14px; }
  .chk { display:flex; gap:8px; align-items:center; font-size:13.5px; color:#c9cdd4; padding-top:22px; }
  .chk input { width:18px; height:18px; accent-color:#e8b33c; }
  button { background:#e8b33c; color:#141414; border:0; border-radius:10px; padding:13px 22px; font-size:16px; font-weight:650; cursor:pointer; }
  button:disabled { opacity:.45; cursor:default; }
  button.ghost { background:#2c3038; color:#e8eaed; }
  .bar { height:12px; background:#12141a; border-radius:6px; overflow:hidden; margin:6px 0 2px; }
  .bar > div { height:100%; width:0%; background:#e8b33c; transition: width .3s; }
  .passlbl { font-size:13px; color:#9aa0a6; display:flex; justify-content:space-between; }
  .shots { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  .shots figure { margin:0; } .shots img { width:100%; border-radius:8px; display:block; }
  .shots figcaption { font-size:12.5px; color:#9aa0a6; text-align:center; margin-top:4px; }
  .err { color:#ff8a80; white-space:pre-wrap; font-size:13.5px; }
  code { background:#12141a; padding:2px 6px; border-radius:6px; font-size:12px; word-break:break-all; }
  .dl { display:inline-block; margin-top:10px; }
  details summary { cursor:pointer; color:#9aa0a6; font-size:13px; }
</style></head>
<body><div class="wrap">
  <h1>🎬 Video Stabilizer <span style="font-size:14px;color:#9aa0a6">v__VERSION__</span></h1>
  <div class="sub">Two-pass FFmpeg vidstab. Pick a preset, or open the hood and turn every knob yourself.</div>

  <div class="card">
    <div id="drop"><div class="big">Tap or drop a video here</div>
    <div style="color:#9aa0a6;font-size:13px;margin-top:4px">MP4, MOV, MKV… anything FFmpeg can read</div>
    <input type="file" id="file" accept="video/*" style="display:none"></div>
    <div id="fileinfo"></div>
  </div>

  <div class="card">
    <h2>Preset</h2>
    <p class="hint">Choosing a preset fills in every control below. Touch any control afterwards and you're on a custom recipe.</p>
    <select id="preset"></select>
    <div id="presetdesc"></div>
  </div>

  <div class="card">
    <h2>Pass 1 — Motion Analysis</h2>
    <p class="hint">How the app reads the camera's movement. Finer = slower but smarter.</p>
    <div class="grid" id="g_detect"></div>
  </div>

  <div class="card">
    <h2>Pass 2 — Smoothing &amp; Frame</h2>
    <p class="hint">How the corrected camera path is built and the frame is re-drawn.</p>
    <div class="grid" id="g_transform"></div>
  </div>

  <div class="card">
    <h2>Output</h2>
    <div class="grid" id="g_output"></div>
  </div>

  <div class="card" id="run_card">
    <button id="go">Stabilize</button>
    <button id="cancel" class="ghost" style="display:none">Cancel</button>
    <div id="status" style="margin-top:12px"></div>
    <div id="progwrap" style="display:none">
      <div class="passlbl"><span id="passlbl">Pass 1 — analyzing motion</span><span id="pct">0%</span></div>
      <div class="bar"><div id="bar"></div></div>
    </div>
    <div id="result"></div>
    <details style="margin-top:12px"><summary>FFmpeg command (for the curious)</summary><div id="cmdbox" style="margin-top:8px"></div></details>
  </div>
<div style="color:#9aa0a6;font-size:12px;text-align:center;margin-top:8px">Video Stabilizer v__VERSION__ — testing build, not 1.0 until Keith says done.</div>
</div>

<script>
const PRESETS = __PRESETS__;
const $ = id => document.getElementById(id);
const state = { file: null, job: null, timer: null };

// ---- control definitions: [name, label, min, max, step, kind, group, help]
const CTLS = [
  ["shakiness","Shakiness",1,10,1,"range","detect"],
  ["accuracy","Accuracy",1,15,1,"range","detect"],
  ["stepsize","Step size",1,32,1,"range","detect"],
  ["mincontrast","Min contrast",0,1,0.01,"range","detect"],
  ["smoothing","Smoothing (frames)",0,200,1,"range","transform"],
  ["zoom","Fixed zoom %",-10,30,0.5,"range","transform"],
  ["zoomspeed","Adaptive zoom speed",0,5,0.05,"range","transform"],
  ["maxshift","Max shift px (-1 = no cap)",-1,500,1,"range","transform"],
  ["maxangle","Max rotation ° (-1 = no cap)",-1,45,0.5,"range","transform"],
  ["optalgo","Path optimizer",0,0,0,"sel:0=Global optimization|1=Gaussian kernel|2=Simple averaging","transform"],
  ["optzoom","Auto zoom",0,0,0,"sel:0=Off (use fixed zoom)|1=Optimal static|2=Optimal dynamic","transform"],
  ["interpol","Interpolation",0,0,0,"sel:0=None|1=Linear|2=Bilinear|3=Bicubic (sharpest)","transform"],
  ["crop","Border mode",0,0,0,"sel:0=Keep border|1=Black border","transform"],
  ["relative","Relative transforms",0,0,0,"check","transform"],
  ["invert","Invert transforms",0,0,0,"check","transform"],
  ["tripod","Tripod lock",0,0,0,"tri","detect"],
  ["crf","Quality (CRF, lower = better)",0,40,1,"range","output"],
  ["enc_preset","Encode speed",0,0,0,"sel:ultrafast=Ultrafast|superfast=Superfast|veryfast=Veryfast|faster=Faster|fast=Fast|medium=Medium|slow=Slow|slower=Slower|veryslow=Veryslow","output"],
  ["audio","Audio",0,0,0,"sel:copy=Copy original|aac=Re-encode AAC 192k|none=No audio","output"],
  ["scale","Downscale",0,0,0,"sel:none=Original size|1080=1080p|720=720p|480=480p","output"],
  ["suffix","Filename suffix",0,0,0,"text","output"],
];
const inputs = {};
function buildControls(){
  for (const [name,label,mn,mx,step,kind,group] of CTLS){
    const div = document.createElement("div"); div.className="ctl";
    if (kind==="range"){
      div.innerHTML = `<label>${label}<output id="o_${name}"></output></label>
        <div class="row"><input type="range" id="i_${name}" min="${mn}" max="${mx}" step="${step}">
        <input type="number" id="n_${name}" min="${mn}" max="${mx}" step="${step}"></div>`;
      $("g_"+group).appendChild(div);
      const r=$("i_"+name), n=$("n_"+name), o=$("o_"+name);
      const sync=v=>{ r.value=v; n.value=v; o.textContent=v; };
      r.oninput=()=>{ sync(r.value); custom(); };
      n.onchange=()=>{ sync(n.value); custom(); };
      inputs[name]={get:()=>parseFloat(n.value), set:sync};
    } else if (kind.startsWith("sel:")){
      const opts = kind.slice(4).split("|").map(s=>{const [v,t]=s.split("=");return `<option value="${v}">${t}</option>`}).join("");
      div.innerHTML = `<label>${label}</label><select id="i_${name}">${opts}</select>`;
      $("g_"+group).appendChild(div);
      const s=$("i_"+name); s.onchange=custom;
      inputs[name]={get:()=> isNaN(+s.value)? s.value : +s.value, set:v=>{ s.value=v; }};
    } else if (kind==="check" || kind==="tri"){
      div.className="ctl chk";
      div.innerHTML = `<input type="checkbox" id="i_${name}"><span>${label}${kind==="tri"?" (locks frame to first frame)":""}</span>`;
      $("g_"+group).appendChild(div);
      const c=$("i_"+name); c.onchange=custom;
      inputs[name]={get:()=> c.checked?1:0, set:v=>{ c.checked = !!+v; }};
    } else if (kind==="text"){
      div.innerHTML = `<label>${label}</label><input type="text" id="i_${name}" style="width:100%">`;
      $("g_"+group).appendChild(div);
      const t=$("i_"+name);
      inputs[name]={get:()=>t.value, set:v=>{ t.value=v; }};
    }
  }
}
function applyPreset(key){
  const pr = PRESETS[key]; if(!pr) return;
  for (const k in pr.p) if (inputs[k]) inputs[k].set(pr.p[k]);
  for (const k in pr.o) if (inputs[k]) inputs[k].set(pr.o[k]);
  $("presetdesc").textContent = pr.desc;
}
function custom(){ $("preset").value="custom"; $("presetdesc").textContent="Custom recipe — your own mix."; }
function collect(){
  const out={}; for (const k in inputs) out[k]=inputs[k].get(); return out;
}

// ---- file picking
const drop=$("drop"), fileInput=$("file");
drop.onclick=()=>fileInput.click();
drop.ondragover=e=>{e.preventDefault();drop.classList.add("over");};
drop.ondragleave=()=>drop.classList.remove("over");
drop.ondrop=e=>{e.preventDefault();drop.classList.remove("over"); if(e.dataTransfer.files.length) setFile(e.dataTransfer.files[0]);};
fileInput.onchange=()=>{ if(fileInput.files.length) setFile(fileInput.files[0]); };
function setFile(f){ state.file=f; $("fileinfo").textContent = `Selected: ${f.name} (${(f.size/1048576).toFixed(1)} MB)`; }

// ---- run
$("go").onclick = async ()=>{
  if(!state.file){ alert("Pick a video first."); return; }
  const fd = new FormData(); fd.append("video", state.file);
  fd.append("params", JSON.stringify(collect()));
  $("go").disabled=true; $("result").innerHTML=""; $("status").textContent="Uploading…";
  const r = await fetch("/api/start",{method:"POST",body:fd});
  const j = await r.json();
  if(!j.ok){ $("status").innerHTML = `<span class="err">${j.error||"Could not start."}</span>`; $("go").disabled=false; return; }
  state.job=j.job; $("cancel").style.display=""; $("progwrap").style.display="";
  $("status").textContent = `Working on ${j.name} — ${j.width}×${j.height}, ${j.duration}s`;
  $("cmdbox").innerHTML = `<code>${j.cmd}</code>`;
  state.timer=setInterval(poll, 800);
};
$("cancel").onclick = async ()=>{ if(state.job) await fetch("/api/cancel/"+state.job,{method:"POST"}); };
async function poll(){
  const r = await fetch("/api/job/"+state.job); const j = await r.json();
  $("passlbl").textContent = j.pass===1 ? "Pass 1 — analyzing motion" : "Pass 2 — rendering stabilized video";
  $("pct").textContent = (j.pass===1? Math.round(j.progress/2) : 50+Math.round(j.progress/2)) + "% overall";
  $("bar").style.width = (j.pass===1? j.progress/2 : 50+j.progress/2) + "%";
  if(j.status==="done"||j.status==="error"||j.status==="cancelled"){
    clearInterval(state.timer); $("go").disabled=false; $("cancel").style.display="none";
    if(j.status==="done"){
      $("status").textContent="Done ✔";
      $("result").innerHTML = `<a class="dl" href="/api/download/${state.job}"><button>⬇ Download ${j.outname} (${(j.out_size/1048576).toFixed(1)} MB)</button></a>
        <div class="shots" style="margin-top:14px">
          <figure><img src="/api/frame/${state.job}/before.jpg"><figcaption>Before (midpoint frame)</figcaption></figure>
          <figure><img src="/api/frame/${state.job}/after.jpg"><figcaption>After</figcaption></figure>
        </div>`;
    } else {
      $("status").innerHTML = `<span class="err">${j.status==="cancelled"?"Cancelled.":("Failed: "+(j.error||""))}</span>`;
    }
  }
}

// ---- init
buildControls();
const sel=$("preset");
sel.innerHTML = Object.entries(PRESETS).map(([k,v])=>`<option value="${k}">${v.label}</option>`).join("") + `<option value="custom">Custom (your own mix)</option>`;
sel.onchange=()=>{ if(sel.value!=="custom") applyPreset(sel.value); };
applyPreset("cole_v2");
</script></body></html>
"""

# presets also carry output defaults per preset where relevant
for _k, _v in PRESETS.items():
    _v.setdefault("o", {})
PRESETS["cole_v2"]["o"] = dict(crf=17, enc_preset="veryfast", audio="copy", scale="none", suffix="_stabilized")
PRESETS["maxsmooth"]["o"] = dict(crf=16, enc_preset="fast", audio="copy", scale="none", suffix="_stabilized")
PRESETS["action"]["o"] = dict(crf=18, enc_preset="veryfast", audio="copy", scale="none", suffix="_stabilized")


@app.route("/")
def index():
    presets = {k: {"label": v["label"], "desc": v["desc"], "p": v["p"], "o": v.get("o", {})}
               for k, v in PRESETS.items()}
    return render_template_string(PAGE.replace("__PRESETS__", json.dumps(presets)).replace("__VERSION__", VERSION))


@app.route("/api/start", methods=["POST"])
def api_start():
    if RUNNING["job"]:
        return jsonify(ok=False, error="Another video is still stabilizing. Wait for it or cancel it."), 409
    f = request.files.get("video")
    if not f or not f.filename:
        return jsonify(ok=False, error="No video received."), 400
    try:
        params = clamp_params(json.loads(request.form.get("params", "{}")))
    except Exception:
        params = clamp_params({})
    job_id = uuid.uuid4().hex[:12]
    jobdir = os.path.join(JOBS_DIR, job_id)
    os.makedirs(jobdir, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", f.filename)
    src = os.path.join(jobdir, safe)
    f.save(src)
    stem, _ext = os.path.splitext(safe)
    outname = f"{stem}{params['suffix']}.mp4"
    job = {"id": job_id, "dir": jobdir, "src": src, "outname": outname,
           "params": params, "status": "queued", "pass": 1, "progress": 0,
           "log": [], "error": ""}
    with JOBS_LOCK:
        JOBS[job_id] = job
    RUNNING["job"] = job_id
    dur, frames, w, h, fps = probe(src)
    cmd1, cmd2 = build_cmds(src, jobdir, params)
    t = threading.Thread(target=job_worker, args=(job_id,), daemon=True)
    t.start()
    return jsonify(ok=True, job=job_id, name=safe, width=w, height=h,
                   duration=round(dur, 1), cmd=" ".join(cmd2 + [os.path.join(jobdir, outname)]))


@app.route("/api/job/<job_id>")
def api_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(ok=False, error="Unknown job."), 404
    return jsonify({"ok": True, "status": job["status"], "pass": job["pass"],
                    "progress": job["progress"], "error": job.get("error", ""),
                    "outname": job["outname"], "out_size": job.get("out_size", 0)})


@app.route("/api/cancel/<job_id>", methods=["POST"])
def api_cancel(job_id):
    job = JOBS.get(job_id)
    if job and job["status"] == "running":
        job["cancelled"] = True
        if RUNNING["proc"]:
            RUNNING["proc"].kill()
    return jsonify(ok=True)


@app.route("/api/download/<job_id>")
def api_download(job_id):
    job = JOBS.get(job_id)
    if not job or job["status"] != "done":
        return redirect(url_for("index"))
    return send_file(job["out"], as_attachment=True, download_name=job["outname"])


@app.route("/api/frame/<job_id>/<name>")
def api_frame(job_id, name):
    if name not in ("before.jpg", "after.jpg"):
        return jsonify(ok=False), 404
    job = JOBS.get(job_id)
    if not job:
        return jsonify(ok=False), 404
    path = os.path.join(job["dir"], name)
    if not os.path.exists(path):
        return jsonify(ok=False), 404
    return send_file(path, mimetype="image/jpeg")


@app.route("/api/version")
def api_version():
    return jsonify(ok=True, version=VERSION, ffmpeg=FFMPEG, ffprobe=FFPROBE,
                   frozen=IS_FROZEN, data=DATA)


if __name__ == "__main__":
    port = int(os.environ.get("STABILIZER_PORT", "5003"))
    app.run(host="0.0.0.0", port=port, threaded=True)
