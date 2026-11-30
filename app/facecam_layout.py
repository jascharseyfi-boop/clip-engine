#!/usr/bin/env python3
"""
facecam_layout.py – Facecam-Erkennung + 9:16-Split-Layout für Gaming-Clips

Befehle:
  detect  Erkennt die Facecam im Clip, schreibt eine Layout-Vorschau (JPG)
          und gibt das Ergebnis als JSON auf stdout aus.
  render  Rendert den fertigen 9:16-Clip (split = Cam oben / Gameplay unten,
          blur = Gameplay mittig auf unscharfem Hintergrund).
  save    Merkt sich die Cam-Box für einen Streamer (presets.json),
          damit beim nächsten Clip keine Erkennung mehr nötig ist.

Beispiele:
  python3 facecam_layout.py detect --input clip.mp4 --channel xqc --preview /tmp/prev.jpg
  python3 facecam_layout.py render --input clip.mp4 --output out.mp4 --mode split --box 1460,40,420,250
  python3 facecam_layout.py render --input clip.mp4 --output out.mp4 --mode blur
  python3 facecam_layout.py save --channel xqc --box 1460,40,420,250

Abhängigkeiten: pip install "opencv-python-headless<5" numpy  (+ ffmpeg im PATH)
(OpenCV 5 liefert die Haar-Cascade-Dateien nicht mehr mit – daher <5.)
"""
import argparse
import json
import os
import subprocess
import sys

import cv2
import numpy as np

OUT_W, OUT_H = 1080, 1920
CAM_H = 640                       # oberes Drittel für die Facecam
GAME_H = OUT_H - CAM_H            # 1280 für das Gameplay
CAM_ASPECT = OUT_W / CAM_H        # 1.6875
GAME_ASPECT = OUT_W / GAME_H      # 0.84375

PRESETS = os.environ.get(
    "FACECAM_PRESETS",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets.json"),
)

# Erkennungs-Parameter
SAMPLES = 12            # so viele Frames werden über den Clip verteilt geprüft
MIN_HIT_RATE = 0.5      # in mind. 50 % der Frames muss ein Gesicht sein
MAX_JITTER = 0.06       # Gesichtsposition darf max. 6 % der Bildbreite schwanken
MAX_FACE_W = 0.30       # Gesicht breiter als 30 % des Bildes = Vollbild-Cam, kein Split
CAM_EXPAND = 3.0        # Cam-Box = Gesichtsbreite × 3 (Kopf + Schultern + Rand)


# ---------------------------------------------------------------- Hilfen
def load_presets():
    try:
        with open(PRESETS) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def parse_box(s):
    x, y, w, h = (int(float(v)) for v in s.split(","))
    return {"x": x, "y": y, "w": w, "h": h}


def clamp_box(cx, cy, w, h, fw, fh):
    w, h = min(w, fw), min(h, fh)
    x = int(min(max(cx - w / 2, 0), fw - w))
    y = int(min(max(cy - h / 2, 0), fh - h))
    return {"x": x, "y": y, "w": int(w), "h": int(h)}


def game_box(fw, fh, cam=None):
    """Gameplay-Ausschnitt: volle Höhe, Breite passend zu 1080x1280.
    Liegt die Cam seitlich, wird der Ausschnitt leicht von ihr weggeschoben."""
    gw = min(int(fh * GAME_ASPECT), fw)
    gx = (fw - gw) // 2
    if cam:
        cam_cx = cam["x"] + cam["w"] / 2
        shift = int(fw * 0.08)
        if cam_cx < fw * 0.35:
            gx = min(gx + shift, fw - gw)
        elif cam_cx > fw * 0.65:
            gx = max(gx - shift, 0)
    return {"x": gx, "y": 0, "w": gw, "h": fh}


def even(v):
    return int(v) // 2 * 2


# ---------------------------------------------------------------- detect
def find_facecam(path, start=None, end=None, channel=None, preview=None):
    """Sucht eine feste Facecam im Zeitfenster [start, end] (Sekunden) des Videos.
    Ohne start/end wird das ganze Video geprüft. Gibt ein dict zurück:
    mode ("split"|"blur"), box ({x,y,w,h} oder None), reason, source, width, height."""
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"Kann Video nicht öffnen: {path}")
    fw = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    fh = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    f0 = int(start * fps) if start is not None else 0
    f1 = min(int(end * fps), total) if end is not None else total
    span = max(f1 - f0, 1)

    result = {"width": fw, "height": fh, "channel": channel}

    # 1) Preset für diesen Streamer vorhanden? Dann keine Erkennung.
    presets = load_presets()
    if channel and channel in presets:
        cam = presets[channel]
        result.update(mode="split", source="preset", reason="Preset", box=cam)
        if preview:
            write_preview(grab(cap, f0 + span // 2), cam, preview)
        cap.release()
        return result

    # 2) Gesichter in Stichproben-Frames suchen
    cascade = cv2.CascadeClassifier(
        cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    )
    if cascade.empty():
        raise RuntimeError('Haar-Cascade fehlt – bitte: pip install "opencv-python-headless<5"')
    faces, mid_frame = [], None
    for i in range(SAMPLES):
        frame = grab(cap, f0 + int(span * (i + 0.5) / SAMPLES))
        if frame is None:
            continue
        if mid_frame is None or i == SAMPLES // 2:
            mid_frame = frame
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        found = cascade.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=6, minSize=(int(fh * 0.05),) * 2
        )
        if len(found):
            x, y, w, h = max(found, key=lambda f: f[2] * f[3])  # größtes Gesicht
            faces.append((x + w / 2, y + h / 2, w, h))
    cap.release()
    if mid_frame is None:
        raise RuntimeError("Keine Frames lesbar.")

    hit_rate = len(faces) / SAMPLES
    result["hit_rate"] = round(hit_rate, 2)

    mode, reason, cam = "blur", "keine Facecam gefunden", None
    if hit_rate >= MIN_HIT_RATE:
        arr = np.array(faces)
        cx, cy = np.median(arr[:, 0]), np.median(arr[:, 1])
        fwid = np.median(arr[:, 2])
        jitter = max(np.std(arr[:, 0]), np.std(arr[:, 1])) / fw
        result["jitter"] = round(float(jitter), 3)
        if fwid / fw > MAX_FACE_W:
            reason = "Gesicht füllt das Bild (Just Chatting / Vollbild-Cam)"
        elif jitter > MAX_JITTER:
            reason = "Gesicht wandert (vermutlich Spielfigur, keine feste Cam)"
        else:
            w = fwid * CAM_EXPAND
            cam = clamp_box(cx, cy, w, w / CAM_ASPECT, fw, fh)
            mode, reason = "split", "Facecam erkannt"

    result.update(mode=mode, source="auto", reason=reason, box=cam)
    if preview:
        write_preview(mid_frame, cam, preview)
    return result


def detect(args):
    try:
        res = find_facecam(args.input, args.start, args.end, args.channel, args.preview)
    except RuntimeError as e:
        sys.exit(str(e))
    res["preview"] = args.preview
    print(json.dumps(res))


def grab(cap, idx):
    cap.set(cv2.CAP_PROP_POS_FRAMES, max(idx, 0))
    ok, frame = cap.read()
    return frame if ok else None


def write_preview(frame, cam, path):
    """Baut das fertige Layout als Standbild (540x960) – genau so sieht der Clip aus."""
    if not path:
        return
    fh, fw = frame.shape[:2]
    s = 0.5
    W, CH, GH = int(OUT_W * s), int(CAM_H * s), int(GAME_H * s)
    if cam:
        c = frame[cam["y"]:cam["y"] + cam["h"], cam["x"]:cam["x"] + cam["w"]]
        g = game_box(fw, fh, cam)
        gp = frame[g["y"]:g["y"] + g["h"], g["x"]:g["x"] + g["w"]]
        top = cv2.resize(c, (W, CH))
        bottom = cv2.resize(gp, (W, GH))
        out = np.vstack([top, bottom])
        cv2.line(out, (0, CH), (W, CH), (255, 255, 255), 2)
    else:
        H = int(OUT_H * s)
        bg = cv2.resize(frame, (int(fw * H / fh), H))
        x0 = (bg.shape[1] - W) // 2
        bg = cv2.GaussianBlur(bg[:, x0:x0 + W], (0, 0), 25)
        fg = cv2.resize(frame, (W, int(fh * W / fw)))
        y0 = (H - fg.shape[0]) // 2
        bg[y0:y0 + fg.shape[0]] = fg
        out = bg
    cv2.imwrite(path, out, [cv2.IMWRITE_JPEG_QUALITY, 85])


# ---------------------------------------------------------------- render
def render(args):
    fw, fh = probe(args.input)
    if args.mode == "split":
        if not args.box:
            sys.exit("--box x,y,w,h wird für split benötigt")
        c = parse_box(args.box)
        g = game_box(fw, fh, c)
        vf = (
            f"[0:v]crop={even(c['w'])}:{even(c['h'])}:{c['x']}:{c['y']},"
            f"scale={OUT_W}:{CAM_H},setsar=1[cam];"
            f"[0:v]crop={even(g['w'])}:{even(g['h'])}:{g['x']}:{g['y']},"
            f"scale={OUT_W}:{GAME_H},setsar=1[game];"
            f"[cam][game]vstack=inputs=2,"
            f"drawbox=x=0:y={CAM_H - 2}:w={OUT_W}:h=4:color=white@0.9:t=fill[v]"
        )
    else:  # blur
        vf = (
            f"[0:v]split[a][b];"
            f"[a]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase,"
            f"crop={OUT_W}:{OUT_H},boxblur=25:2[bg];"
            f"[b]scale={OUT_W}:-2[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]"
        )
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error", "-i", args.input,
        "-filter_complex", vf, "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart", args.output,
    ]
    subprocess.run(cmd, check=True)
    print(json.dumps({"output": args.output, "mode": args.mode}))


def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    w, h = out.split(",")[:2]
    return int(w), int(h)


# ---------------------------------------------------------------- save
def save(args):
    presets = load_presets()
    presets[args.channel] = parse_box(args.box)
    with open(PRESETS, "w") as f:
        json.dump(presets, f, indent=2)
    print(json.dumps({"saved": args.channel, "box": presets[args.channel]}))


# ---------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("detect")
    d.add_argument("--input", required=True)
    d.add_argument("--channel", default=None, help="Streamer-Name für Presets")
    d.add_argument("--preview", default=None, help="Pfad für Vorschau-JPG")
    d.add_argument("--start", type=float, default=None, help="Startzeit (s) des Clips")
    d.add_argument("--end", type=float, default=None, help="Endzeit (s) des Clips")
    d.set_defaults(func=detect)

    r = sub.add_parser("render")
    r.add_argument("--input", required=True)
    r.add_argument("--output", required=True)
    r.add_argument("--mode", choices=["split", "blur"], required=True)
    r.add_argument("--box", default=None, help="x,y,w,h der Facecam")
    r.set_defaults(func=render)

    s = sub.add_parser("save")
    s.add_argument("--channel", required=True)
    s.add_argument("--box", required=True)
    s.set_defaults(func=save)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
