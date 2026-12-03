"""Schnittregeln + Rendering (9:16, Hook-Text, Untertitel, Logo, Facecam-Split)."""
import bisect
import subprocess
from pathlib import Path

from . import config

W, H = 1080, 1920
CAM_H = 640              # Split-Layout: oberes Drittel Facecam, Rest Gameplay
GAME_H = H - CAM_H


# ---------------------------------------------------------------- Schnittregeln
def _nearest(values: list[float], x: float) -> float | None:
    if not values:
        return None
    i = bisect.bisect_left(values, x)
    cands = values[max(0, i - 1):i + 1]
    return min(cands, key=lambda v: abs(v - x))


def _near(values: list[float], x: float, tol: float) -> bool:
    n = _nearest(values, x)
    return n is not None and abs(n - x) <= tol


def plan_clip(c: dict, an: dict, p: dict) -> dict:
    """Wendet die festen Regeln auf Claudes Vorschlag an.

    1. Start auf Szenengrenze.
    2. Ende auf Szenenwechsel, bevorzugt einer, der auf einen (starken) Beat fällt; sonst auf Beat.
    3. Länge zwischen min_len und max_len.
    4. Stärkstes Bild (hero_scene) als Opener davor, wenn der Clip nicht ohnehin damit beginnt.
    """
    dur = an["probe"]["duration"]
    scenes = an["scenes"]
    bounds = sorted({s["start"] for s in scenes} | {dur})
    beats = an["audio"].get("beats", [])
    strong = an["audio"].get("strong_beats", [])
    min_len, max_len = p["min_len"], p["max_len"]

    start = max(0.0, float(c.get("start", 0)))
    nb = _nearest(bounds, start)
    if nb is not None and abs(nb - start) <= 1.5 and nb < dur - min_len:
        start = nb
    start = min(start, max(0.0, dur - min_len))

    want_end = float(c.get("end", start + (min_len + max_len) / 2))
    want_end = min(max(want_end, start + min_len), start + max_len, dur)
    lo, hi = start + min_len, min(start + max_len, dur)

    def score(b: float) -> float:
        s = -abs(b - want_end)
        if _near(strong, b, 0.15):
            s += 1.5
        elif _near(beats, b, 0.12):
            s += 0.7
        return s

    cand = [b for b in bounds if lo <= b <= hi and abs(b - want_end) <= 4.0]
    end_reason = "scene"
    if cand:
        end = max(cand, key=score)
        if _near(strong, end, 0.15) or _near(beats, end, 0.12):
            end_reason = "scene+beat"
    else:
        bcand = [b for b in (strong or beats) if lo <= b <= hi]
        if bcand:
            end = min(bcand, key=lambda b: abs(b - want_end))
            end_reason = "beat"
        else:
            end = min(max(want_end, lo), hi)
            end_reason = "clamp"

    segments = []
    hero_id = c.get("hero_scene")
    hero = next((s for s in scenes if s["id"] == hero_id), None)
    hero_info = None
    if hero and config.HERO_SECONDS > 0 and abs(hero["start"] - start) > 0.05:
        center = hero.get("frame_t", (hero["start"] + hero["end"]) / 2)
        half = config.HERO_SECONDS / 2
        hs = max(hero["start"], center - half)
        he = min(hero["end"], hs + config.HERO_SECONDS)
        if he - hs >= 0.4:
            segments.append({"start": round(hs, 3), "end": round(he, 3), "kind": "hero"})
            hero_info = hero_id
    segments.append({"start": round(start, 3), "end": round(end, 3), "kind": "body"})
    return {"segments": segments, "hero_scene": hero_info, "end_reason": end_reason,
            "duration": round(sum(s["end"] - s["start"] for s in segments), 2)}


# ---------------------------------------------------------------- Untertitel (ASS)
def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _esc(txt: str) -> str:
    return txt.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def _map_words(words: list[dict], segments: list[dict]) -> list[dict]:
    """Wortzeiten auf die Clip-Zeitachse umrechnen. Im Hero-Opener keine Untertitel
    (der Ausschnitt kommt im Clip oft noch einmal vor → sonst doppelte Untertitel)."""
    out, offset = [], 0.0
    for seg in segments:
        if seg.get("kind") != "hero":
            for w in words:
                if w["start"] >= seg["start"] - 0.05 and w["end"] <= seg["end"] + 0.15:
                    out.append({"word": w["word"],
                                "start": offset + max(0.0, w["start"] - seg["start"]),
                                "end": offset + min(seg["end"], w["end"]) - seg["start"]})
        offset += seg["end"] - seg["start"]
    # Whisper-Wiederholungen (gleiches Wort direkt hintereinander) entfernen
    clean = []
    for w in out:
        if clean and w["word"].lower().strip(".,!?") == clean[-1]["word"].lower().strip(".,!?") \
                and w["start"] - clean[-1]["end"] < 0.3:
            clean[-1]["end"] = max(clean[-1]["end"], w["end"])
            continue
        clean.append(w)
    return clean


def _group(words: list[dict], max_words=3, max_span=1.4, max_gap=0.6) -> list[list[dict]]:
    groups, cur = [], []
    for w in words:
        if cur and (len(cur) >= max_words or w["end"] - cur[0]["start"] > max_span
                    or w["start"] - cur[-1]["end"] > max_gap or cur[-1]["word"][-1:] in ".,!?;:"):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    return groups


def build_ass(path: Path, hook: str, words: list[dict], total: float, end_text: str = "",
              hero_dur: float = 0.0, split: bool = False) -> Path:
    # Hook bleibt mindestens bis 2,5 s nach dem Opener stehen
    hook_end = total if config.HOOK_SECONDS <= 0 else min(total, max(config.HOOK_SECONDS, hero_dur + 2.5))
    end_dur = config.END_TEXT_SECONDS if end_text else 0
    end_start = max(hook_end + 0.5, total - end_dur) if end_dur else total
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}",
        "WrapStyle: 0", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        # Im Split-Layout steht der Hook direkt unter der Facecam statt über dem Gesicht
        f"Style: Hook,Anton,132,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,0,0,0,0,100,100,1,0,1,8,3,8,60,60,"
        f"{CAM_H + 40 if split else 300},1",
        "Style: Sub,Archivo Black,66,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,6,2,2,80,80,520,1",
        "Style: End,Anton,104,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,0,0,0,0,100,100,1,0,1,7,3,8,70,70,330,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    if hook:
        # "Pop": klein → 108 % → 100 %, erstes Wort gelb, ab Frame 0 sichtbar
        hw = _esc(hook.upper()).split(" ", 1)
        txt = "{\\c&H00E6FF&}" + hw[0] + "{\\c&HFFFFFF&}" + (" " + hw[1] if len(hw) > 1 else "")
        anim = "{\\fad(0,200)\\fscx70\\fscy70\\t(0,120,\\fscx108\\fscy108)\\t(120,220,\\fscx100\\fscy100)}"
        lines.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(hook_end)},Hook,,0,0,0,,{anim}{txt}")
    if end_text and end_start < total - 0.5:
        anim = "{\\fad(150,0)\\fscx85\\fscy85\\t(0,180,\\fscx100\\fscy100)}"
        lines.append(f"Dialogue: 1,{_ass_time(end_start)},{_ass_time(total)},End,,0,0,0,,{anim}{_esc(end_text.upper())}")
    groups = _group(words)
    for gi, g in enumerate(groups):
        g_end = g[-1]["end"] + 0.08
        if gi + 1 < len(groups):                       # nie zwei Gruppen gleichzeitig (sonst gestapelt/doppelt)
            g_end = min(g_end, groups[gi + 1][0]["start"])
        for i, w in enumerate(g):
            s = w["start"]
            e = min(g[i + 1]["start"], g_end) if i + 1 < len(g) else g_end
            if e - s < 0.04:
                continue
            parts = []
            for k, ww in enumerate(g):
                t = _esc(ww["word"].upper())
                parts.append("{\\c&H00E6FF&}" + t + "{\\c&HFFFFFF&}" if k == i else t)
            lines.append(f"Dialogue: 0,{_ass_time(s)},{_ass_time(e)},Sub,,0,0,0,,{' '.join(parts)}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- ffmpeg
def _game_box(src_w: int, src_h: int, cam: dict) -> dict:
    """Gameplay-Ausschnitt (volle Höhe, Seitenverhältnis 1080:1280), leicht weg von der Cam geschoben."""
    gw = min(int(src_h * W / GAME_H), src_w) // 2 * 2
    gx = (src_w - gw) // 2
    cam_cx = cam["x"] + cam["w"] / 2
    shift = int(src_w * 0.08)
    if cam_cx < src_w * 0.35:
        gx = min(gx + shift, src_w - gw)
    elif cam_cx > src_w * 0.65:
        gx = max(gx - shift, 0)
    return {"x": gx, "y": 0, "w": gw, "h": src_h // 2 * 2}


def _layout_filter(layout: str, cam_box: dict | None = None, src_w: int = 1920, src_h: int = 1080) -> str:
    if layout == "split" and cam_box:
        c = {k: int(v) for k, v in cam_box.items()}
        cw, ch = c["w"] // 2 * 2, c["h"] // 2 * 2
        g = _game_box(src_w, src_h, c)
        return (f"[vc]split=2[c][g];"
                f"[c]crop={cw}:{ch}:{c['x']}:{c['y']},scale={W}:{CAM_H},setsar=1[cam];"
                f"[g]crop={g['w']}:{g['h']}:{g['x']}:{g['y']},scale={W}:{GAME_H},setsar=1[game];"
                f"[cam][game]vstack=inputs=2,"
                f"drawbox=x=0:y={CAM_H - 2}:w={W}:h=4:color=white@0.9:t=fill,setsar=1[v1]")
    if layout == "crop":
        return f"[vc]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1[v1]"
    if layout == "fit":
        return (f"[vc]scale={W}:{H}:force_original_aspect_ratio=decrease,"
                f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1[v1]")
    fw = int(W * config.FG_ZOOM) // 2 * 2
    return (f"[vc]split=2[b][f];"
            f"[b]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=8:2,"
            f"scale={W}:{H},eq=brightness=-0.12:saturation=1.15[bg];"
            f"[f]scale={fw}:-2,crop='min(iw,{W})':'min(ih,{H})'[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v1]")


def render(src: Path, plan: dict, ass: Path, out: Path, layout: str, has_audio: bool, crf: int | None = None,
           src_w: int = 1920, src_h: int = 1080, cam_box: dict | None = None) -> Path:
    segs = plan["segments"]
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for s in segs:
        cmd += ["-ss", f"{s['start']:.3f}", "-t", f"{s['end'] - s['start']:.3f}", "-i", str(src)]
    n = len(segs)
    if not has_audio:
        for s in segs:
            cmd += ["-f", "lavfi", "-t", f"{s['end'] - s['start']:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
    logo = config.ASSETS_DIR / config.LOGO_FILE
    logo_idx = None
    if logo.exists():
        logo_idx = len(segs) * (1 if has_audio else 2)
        cmd += ["-i", str(logo)]

    parts = []
    for i, s in enumerate(segs):
        d = s["end"] - s["start"]
        a_in = f"{i}:a" if has_audio else f"{n + i}:a"
        vf = f"[{i}:v]setpts=PTS-STARTPTS,fps=30,format=yuv420p,setsar=1"
        vol = ""
        if s.get("kind") == "hero" and config.HERO_ZOOM > 0:
            # langsamer Zoom-in (Punch) über den Opener, Startbild sofort scharf
            sw, sh = src_w // 2 * 2, src_h // 2 * 2
            zmax = 1 + config.HERO_ZOOM
            step = config.HERO_ZOOM / max(1, int(d * 30))
            vf += (f",scale={sw}:{sh},zoompan=z='min(1+{step:.5f}*on,{zmax:.3f})':d=1:"
                   f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={sw}x{sh}:fps=30")
            vol = f",volume={config.HERO_VOLUME}"
        parts.append(vf + f"[v{i}]")
        parts.append(f"[{a_in}]asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo{vol},"
                     f"afade=t=in:d=0.03,afade=t=out:st={max(0, d - 0.06):.3f}:d=0.06[a{i}]")
    concat_in = "".join(f"[v{i}][a{i}]" for i in range(n))
    parts.append(f"{concat_in}concat=n={n}:v=1:a=1[vc][ac]")
    parts.append(_layout_filter(layout, cam_box, src_w, src_h))
    ass_path = str(ass).replace("\\", "/").replace(":", "\\:")
    fonts = str(config.FONTS_DIR).replace(":", "\\:")
    parts.append(f"[v1]ass='{ass_path}':fontsdir='{fonts}'[v2]")
    vout = "[v2]"
    if logo_idx is not None:
        parts.append(f"[{logo_idx}:v]scale={config.LOGO_WIDTH}:-1,format=rgba,colorchannelmixer=aa=0.92[lg]")
        parts.append("[v2][lg]overlay=W-w-48:120[v3]")
        vout = "[v3]"
    total = plan["duration"]
    parts.append(f"[ac]afade=t=out:st={max(0, total - 0.35):.3f}:d=0.35[aout]")
    cmd += ["-filter_complex", ";".join(parts), "-map", vout, "-map", "[aout]",
            "-c:v", "libx264", "-preset", config.X264_PRESET, "-crf", str(crf or config.CRF),
            "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
            "-movflags", "+faststart", "-threads", "2", str(out)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if proc.returncode != 0:
        raise RuntimeError("Rendern fehlgeschlagen: " + proc.stderr[-1200:])
    # Telegram-Bots dürfen max. 50 MB senden
    if out.stat().st_size > 48 * 1024 * 1024 and (crf or config.CRF) < 30:
        return render(src, plan, ass, out, layout, has_audio, crf=(crf or config.CRF) + 4, src_w=src_w, src_h=src_h,
                      cam_box=cam_box)
    return out

# ---------------------------------------------------------------- Kampagnen-Branding
def find_brand(name: str = "", campaign: str = "") -> Path | None:
    """Brand-Ordner per Name, sonst wenn ein Ordnername im Kampagnennamen vorkommt (z. B. 'AutoFeed GTA 6')."""
    if not config.BRANDS_DIR.exists():
        return None
    dirs = [d for d in config.BRANDS_DIR.iterdir() if d.is_dir()]
    if name:
        return next((d for d in dirs if d.name.lower() == name.lower()), None)
    camp = (campaign or "").lower()
    return next((d for d in dirs if d.name.lower() in camp), None) if camp else None


def _has_audio(path: Path) -> bool:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout
    return bool(out.strip())


def apply_brand(clip: Path, brand: Path) -> Path:
    """Wasserzeichen über den ganzen Clip legen und das Outro unverändert (nur auf 1080x1920 skaliert) anhängen."""
    wm, outro = brand / "watermark.png", brand / "outro.mp4"
    if not wm.exists() and not outro.exists():
        return clip
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(clip)]
    parts, idx = [], 1
    vout = "[0:v]"
    if wm.exists():
        cmd += ["-i", str(wm)]
        parts.append(f"[{idx}:v]scale={config.BRAND_WM_WIDTH}:-1,format=rgba[wm]")
        parts.append(f"[0:v][wm]overlay=(W-w)/2:{config.BRAND_WM_Y},fps=30,format=yuv420p,setsar=1[vb]")
        vout = "[vb]"
        idx += 1
    else:
        parts.append("[0:v]fps=30,format=yuv420p,setsar=1[vb]")
        vout = "[vb]"
    aout = "0:a"
    if outro.exists():
        o = idx
        cmd += ["-i", str(outro)]
        idx += 1
        if _has_audio(outro):
            oa = f"[{o}:a]"
        else:
            odur = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                   str(outro)], capture_output=True, text=True).stdout.strip() or "5"
            cmd += ["-f", "lavfi", "-t", odur, "-i", "anullsrc=r=48000:cl=stereo"]
            oa = f"[{idx}:a]"
            idx += 1
        parts.append(f"[{o}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,"
                     f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p,setsar=1[vo]")
        parts.append("[0:a]aresample=48000,aformat=channel_layouts=stereo[a0]")
        parts.append(f"{oa}aresample=48000,aformat=channel_layouts=stereo[ao]")
        parts.append(f"{vout}[a0][vo][ao]concat=n=2:v=1:a=1[vf][af]")
        vout, aout = "[vf]", "[af]"
    tmp = clip.with_name(clip.stem + "_brand.mp4")
    cmd += ["-filter_complex", ";".join(parts), "-map", vout, "-map", aout,
            "-c:v", "libx264", "-preset", config.X264_PRESET, "-crf", str(config.CRF),
            "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
            "-movflags", "+faststart", "-threads", "2", str(tmp)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if proc.returncode != 0:
        raise RuntimeError("Branding fehlgeschlagen: " + proc.stderr[-1200:])
    tmp.replace(clip)
    return clip


# ---------------------------------------------------------------- Facecam
def choose_layout(src: Path, plan: dict, default_layout: str, channel: str | None = None,
                  preview: Path | None = None) -> tuple[str, dict | None, dict]:
    """Prüft den Body-Abschnitt des Clips auf eine feste Facecam.
    Gibt (layout, cam_box, info) zurück: mit Cam → ("split", box, …), sonst (default_layout, None, …).
    Fehler bei der Erkennung brechen den Clip nie ab – dann bleibt das bisherige Layout."""
    body = next((s for s in plan["segments"] if s.get("kind") == "body"), plan["segments"][-1])
    try:
        from .facecam_layout import find_facecam
        info = find_facecam(src, body["start"], body["end"], channel=channel,
                            preview=str(preview) if preview else None)
    except Exception as e:  # noqa: BLE001
        return default_layout, None, {"mode": "error", "reason": str(e)}
    if info.get("mode") == "split" and info.get("box"):
        return "split", info["box"], info
    return default_layout, None, info
