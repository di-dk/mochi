"""Short films: write a storyboard, render each shot (ComfyUI/Wan, or your own clips), then join them into one movie.

make_movie does everything in ONE call and keeps a project folder (workspace/movies/<slug>/) so a long film survives a
failure: every finished shot is cached by a hash of what defines it, so calling make_movie again with the same (or an
edited) storyboard only renders the shots that are new or changed. join_clips, mix_audio and extract_frame are plain
ffmpeg tools that also work on clips the user brings, with no ComfyUI.

ffmpeg is always run with a fixed argument list (never a shell) and filter graphs are built only from numbers and file
names this module made, never from text the model wrote. Captions are drawn with Pillow, not ffmpeg's drawtext.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
import time
import wave
from pathlib import Path

from .policy import Policy
from .registry import Registry

S = {"type": "string"}
N = {"type": "number"}

FPS = 24
SIZES = {"square": (480, 480), "landscape": (640, 368), "portrait": (368, 640)}
TRANSITIONS = {"cut": None, "fade": "fade", "dissolve": "dissolve", "fadeblack": "fadeblack", "wipe": "wipeleft",
               "slide": "slideleft", "circle": "circleopen"}
ASSETS = Path(__file__).resolve().parent.parent / "assets" / "fonts"
MIN_PER_SHOT = 1.5                      # rough ComfyUI time for one Wan clip, used only for the estimate shown to the user

SHOT = {"type": "object", "properties": {
    "prompt": {"type": "string", "description": "A generated shot: ONE vivid sentence: subject + action + place + light/camera. "
               "Repeat the look of recurring characters/places word for word so they stay consistent."},
    "seconds": {"type": "number", "description": "Length 1-5 (default 3). Narration longer than this holds the last frame."},
    "continue": {"type": "boolean", "description": "true = start from the last frame of the previous shot, so the action flows on."},
    "image": {"type": "string", "description": "Optional picture in the workspace to animate as the first frame."},
    "seed": {"type": "integer"},
    "clip": {"type": "string", "description": "Use an existing video file instead of generating (with optional start/end seconds)."},
    "start": N, "end": N,
    "card": {"type": "string", "description": "A title card: this text on a dark background (use for titles and credits)."},
    "narration": {"type": "string", "description": "Voice-over spoken during this shot, one or two short sentences."},
    "caption": {"type": "string", "description": "Short on-screen subtitle for this shot."}}}


PLAN_SHOT = {"type": "object", "properties": {
    "action": {"type": "string", "description": "ONE sentence: what we SEE happen in this shot (who does what, where)."},
    "camera": {"type": "string", "description": "Optional: wide, close-up, push in, pan left, handheld, low angle..."},
    "characters": {"type": "array", "items": {"type": "string"}, "description": "Names (from the cast) who are in this shot."},
    "seconds": {"type": "number", "description": "1-5 (default 5)."},
    "narration": {"type": "string", "description": "Optional voice-over, 1-2 short sentences."},
    "caption": {"type": "string", "description": "Optional on-screen words, 2-6 words."},
    "continue": {"type": "boolean", "description": "Default true after the first shot of a scene (the action flows on); false = cut to a new view."}},
    "required": ["action"]}
PLAN_SCENE = {"type": "object", "properties": {
    "title": {"type": "string"},
    "setting": {"type": "string", "description": "Where and when, with light and weather: used in every shot of the scene."},
    "shots": {"type": "array", "items": PLAN_SHOT, "description": "3-6 shots that tell this scene."}},
    "required": ["setting", "shots"]}
PLAN_CHARACTER = {"type": "object", "properties": {
    "name": {"type": "string"},
    "look": {"type": "string", "description": "Fixed appearance: age, hair, face, clothes, colours. Pasted into every shot they are in."}},
    "required": ["name", "look"]}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40] or "movie"


def _h(*parts) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20}
ASKED_SHOTS = re.compile(r"\b(\d{1,2}|" + "|".join(NUMBER_WORDS) + r")[\s-]+(?:short\s+|different\s+|separate\s+|real\s+|more\s+)?"
                         r"(?:shots?|scenes?|clips?)\b", re.I)


def asked_shots(request: str) -> int:
    """How many shots the user's own words ask for ('three shots', '5 scenes'), or 0 when they gave no number."""
    nums = []
    for m in ASKED_SHOTS.finditer(request or ""):
        w = m.group(1).lower()
        nums.append(int(w) if w.isdigit() else NUMBER_WORDS[w])
    return max(nums) if nums else 0


UNIT_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "ten": 10, "fifteen": 15,
              "twenty": 20, "thirty": 30, "forty": 40, "sixty": 60}
ASKED_LENGTH = re.compile(r"\b(half\s+a|half|\d+(?:\.\d+)?|" + "|".join(UNIT_WORDS) + r")[\s-]*(minutes?|mins?|seconds?|secs?)\b", re.I)


def asked_seconds(request: str) -> float:
    """How long a video the user's own words ask for ('one minute', '90 seconds', 'half a minute'), or 0 when none."""
    best = 0.0
    for m in ASKED_LENGTH.finditer(request or ""):
        w, unit = m.group(1).lower().replace("  ", " "), m.group(2).lower()
        n = 0.5 if w.startswith("half") else float(w) if w[0].isdigit() else UNIT_WORDS[w]
        best = max(best, n * (60 if unit.startswith("min") else 1))
    return best


def shots_for(seconds: float) -> int:
    """Generated shots of 5 s that make up a film of that length."""
    return max(1, int(-(-seconds // 5)))


class FilmError(RuntimeError):
    pass


def add_film_tools(reg: Registry, policy: Policy, cfg: dict) -> None:
    fc = cfg.get("film") or {}
    max_shots = int(fc.get("max_shots", 30))
    ws = policy.workspace
    movies = ws / "movies"
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    voice_state: dict = {}

    # ------------------------------------------------------------------ small helpers
    def need_ffmpeg() -> None:
        if not (ffmpeg and ffprobe):
            raise FilmError("ffmpeg/ffprobe are not installed, so I cannot edit video (Linux: sudo apt install ffmpeg).")

    def run_ff(args: list[str], timeout: int = 1800) -> None:
        r = subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        if r.returncode:
            raise FilmError("ffmpeg failed: " + (r.stderr or "")[-700:])

    def probe(path: Path) -> dict:
        r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json",
                            str(path)], capture_output=True, text=True, timeout=60)
        try:
            d = json.loads(r.stdout or "{}")
        except ValueError:
            d = {}
        dur = float((d.get("format") or {}).get("duration") or 0)
        return {"duration": dur, "audio": any(s.get("codec_type") == "audio" for s in d.get("streams", []))}

    def voice():
        """Her Voice object, or None (narration is then skipped, with a note)."""
        if "v" not in voice_state:
            from . import voice as vm
            ok, why = vm.available()
            if ok and vm.settings(cfg).get("enabled", True):
                voice_state["v"] = vm.Voice(cfg)
            else:
                voice_state["v"], voice_state["why"] = None, why or "voice is switched off (voice.enabled: false)"
        return voice_state["v"]

    def wav_seconds(data: bytes) -> float:
        with wave.open(io.BytesIO(data)) as w:
            return w.getnframes() / float(w.getframerate())

    def font_for(text: str, size: int):
        from PIL import ImageFont
        deva = any("ऀ" <= c <= "ॿ" for c in text)
        f = ASSETS / ("NotoSansDevanagari-Bold.ttf" if deva else "DejaVuSans-Bold.ttf")
        try:
            return ImageFont.truetype(str(f), size)
        except OSError:
            return ImageFont.load_default()

    def wrap(draw, text: str, font, width: int) -> list[str]:
        lines, cur = [], ""
        for word in text.split():
            trial = (cur + " " + word).strip()
            if cur and draw.textlength(trial, font=font) > width:
                lines.append(cur)
                cur = word
            else:
                cur = trial
        return lines + ([cur] if cur else [])

    def caption_png(text: str, w: int, h: int, dest: Path) -> Path:
        from PIL import Image, ImageDraw
        font = font_for(text, max(14, h // 22))
        probe_draw = ImageDraw.Draw(Image.new("RGBA", (w, h)))
        lines = wrap(probe_draw, text[:200], font, int(w * 0.86))[:3]
        lh = int(font.size * 1.25)
        box_h = lh * len(lines) + 24
        img = Image.new("RGBA", (w, box_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((int(w * 0.04), 0, int(w * 0.96), box_h - 1), radius=14, fill=(0, 0, 0, 150))
        for i, ln in enumerate(lines):
            d.text((w // 2, 12 + i * lh), ln, font=font, fill=(255, 255, 255, 255), anchor="ma")
        img.save(dest)
        return dest

    def card_png(text: str, w: int, h: int, dest: Path) -> Path:
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (w, h), (14, 16, 28))
        d = ImageDraw.Draw(img)
        font = font_for(text, max(18, h // 11))
        lines = wrap(d, text[:240], font, int(w * 0.8))[:6]
        lh = int(font.size * 1.3)
        y = (h - lh * len(lines)) // 2
        for i, ln in enumerate(lines):
            d.text((w // 2, y + i * lh), ln, font=font, fill=(244, 244, 248), anchor="ma")
        img.save(dest)
        return dest

    def last_frame(video: Path, dest: Path) -> Path:
        run_ff(["-sseof", "-0.3", "-i", str(video), "-frames:v", "1", "-update", "1", str(dest)], 120)
        if not dest.is_file():
            raise FilmError(f"could not take the last frame of {video.name}")
        return dest

    # ------------------------------------------------------------------ one shot -> one normalised mp4
    def normalise(src: Path | None, still: Path | None, size: tuple[int, int], dur_video: float, audio_wav: Path | None,
                  keep_audio: bool, caption: Path | None, trim_start: float, total: float, out: Path) -> None:
        """Every shot becomes the same size, frame rate and codecs, with an audio track, so joining is exact."""
        w, h = size
        cmd: list[str] = []
        if src is not None:
            cmd += ["-i", str(src)]
        else:
            cmd += ["-loop", "1", "-framerate", str(FPS), "-i", str(still)]
        n_in = 1
        cap_idx = aud_idx = None
        if caption is not None:
            cmd += ["-i", str(caption)]
            cap_idx, n_in = n_in, n_in + 1
        if audio_wav is not None:
            cmd += ["-i", str(audio_wav)]
            aud_idx, n_in = n_in, n_in + 1
        hold = max(0.0, total - dur_video)
        v = (f"[0:v]trim=start={trim_start:.4f},setpts=PTS-STARTPTS,fps={FPS},"
             f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,"
             f"format=yuv420p,tpad=stop_mode=clone:stop_duration={hold:.3f}[v0]")
        parts = [v]
        last = "v0"
        if cap_idx is not None:
            parts.append(f"[{last}][{cap_idx}:v]overlay=(W-w)/2:H-h-{max(10, h // 20)}:format=auto,format=yuv420p[v1]")
            last = "v1"
        if aud_idx is not None:
            parts.append(f"[{aud_idx}:a]aresample=44100,aformat=channel_layouts=stereo,apad,atrim=0:{total:.3f}[a]")
        elif keep_audio:
            parts.append(f"[0:a]atrim=start={trim_start:.4f},asetpts=PTS-STARTPTS,aresample=44100,"
                         f"aformat=channel_layouts=stereo,apad,atrim=0:{total:.3f}[a]")
        else:
            parts.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{total:.3f}[a]")
        run_ff([*cmd, "-filter_complex", ";".join(parts), "-map", f"[{last}]", "-map", "[a]", "-t", f"{total:.3f}",
                "-r", str(FPS), "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-b:a", "160k", str(out)])

    # ------------------------------------------------------------------ joining
    def join(files: list[Path], transition: str, tsec: float, out: Path) -> None:
        durs = [probe(f)["duration"] for f in files]
        xf = TRANSITIONS.get(transition)
        if len(files) == 1:
            shutil.copy2(files[0], out)
            return
        if not xf or tsec <= 0:
            lst = out.with_suffix(".txt")
            lst.write_text("".join("file '" + str(f).replace("'", "'\\''") + "'\n" for f in files), encoding="utf-8")
            try:
                run_ff(["-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", "-movflags", "+faststart", str(out)])
            finally:
                lst.unlink(missing_ok=True)
            return
        t = min(tsec, min(durs) / 2.0 - 0.05)                # a fade can never be longer than half of the shortest shot
        if t <= 0.05:
            return join(files, "cut", 0, out)
        cmd, v_parts, a_parts = [], [], []
        for f in files:
            cmd += ["-i", str(f)]
        vprev, aprev, acc = "0:v", "0:a", durs[0]
        for k in range(1, len(files)):
            vo, ao = f"vx{k}", f"ax{k}"
            v_parts.append(f"[{vprev}][{k}:v]xfade=transition={xf}:duration={t:.3f}:offset={acc - t:.3f}[{vo}]")
            a_parts.append(f"[{aprev}][{k}:a]acrossfade=d={t:.3f}[{ao}]")
            vprev, aprev, acc = vo, ao, acc + durs[k] - t
        run_ff([*cmd, "-filter_complex", ";".join(v_parts + a_parts), "-map", f"[{vprev}]", "-map", f"[{aprev}]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-b:a", "160k", "-movflags", "+faststart", str(out)])

    def add_music(video: Path, music: Path, volume: float, duck: bool, out: Path) -> None:
        total = probe(video)["duration"]
        fade = f"afade=t=out:st={max(0.0, total - 2.0):.2f}:d=2"
        m = f"[1:a]aresample=44100,volume={volume:.3f},{fade}[m]"
        if duck:
            g = (f"[0:a]asplit=2[n1][n2];{m};[m][n2]sidechaincompress=threshold=0.04:ratio=10:attack=20:release=500[d];"
                 f"[n1][d]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]")
        else:
            g = f"{m};[0:a][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]"
        run_ff(["-i", str(video), "-stream_loop", "-1", "-i", str(music), "-filter_complex", g, "-map", "0:v", "-map", "[a]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-t", f"{total:.3f}", "-movflags", "+faststart", str(out)])

    def thumb(video: Path, dest: Path) -> Path | None:
        try:
            run_ff(["-ss", f"{max(0.0, probe(video)['duration'] / 3):.2f}", "-i", str(video), "-frames:v", "1", "-update", "1",
                    str(dest)], 120)
            return dest if dest.is_file() else None
        except FilmError:
            return None

    # ------------------------------------------------------------------ the plan

    def request_guard(title: str, n_shots: int, planned: float, tool: str) -> str:
        """A small model miscounts ('three shots' becomes two, 'a minute' becomes 15 s). Compare with the user's own words.
        The call is refused with a precise fix up to a few times per request (a model that repeats the same short plan is
        refused again); after that it goes through, so a model that cannot comply never loops forever."""
        counts = getattr(reg, "film_guard_counts", None)
        if counts is None:
            counts = reg.film_guard_counts = {}
        req = getattr(reg, "user_request", "") or ""
        want, secs = asked_shots(req), asked_seconds(req)
        if want and n_shots < want and counts.get((req, "n"), 0) < 2:            # a new request starts a new budget
            counts[(req, "n")] = counts.get((req, "n"), 0) + 1
            return (f"ERROR: the user asked for {want} shots but your {tool} has only {n_shots} (title and end cards do not count). "
                    f"Use at least {want} shots that each have an action, then call {tool} again.")
        if secs >= 10 and planned < 0.8 * secs and counts.get((req, "len"), 0) < 3:
            counts[(req, "len")] = counts.get((req, "len"), 0) + 1
            k = shots_for(secs)
            return (f"ERROR: the user asked for about {round(secs)} seconds but your {tool} adds up to only {round(planned)} seconds "
                    f"({n_shots} shots). Repeating it will not work. A shot is at most 5 seconds, so write {k} shots of seconds=5 in "
                    f"total, for example {min(6, max(2, k // 4))} scenes of {-(-k // min(6, max(2, k // 4)))} shots each, each shot a "
                    f"different action that moves the story on. Then call {tool} again.")
        return ""

    def load_plan(slug: str) -> dict | None:
        f = movies / slug / "plan.json"
        try:
            return json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None
        except ValueError:
            return None

    def compose_prompt(plan: dict, scene: dict, shot: dict) -> str:
        """Style + the cast's fixed looks + the scene's setting + the action + the camera, built here (not by the model),
        so every shot of a character and a film looks the same."""
        cast = {c["name"].lower(): c["look"].strip().rstrip(".") for c in plan.get("characters", [])}
        who = [cast[n.lower()] for n in shot.get("characters") or [] if n.lower() in cast]
        parts = [plan["style"].strip().rstrip("."), *who, scene["setting"].strip().rstrip("."), shot["action"].strip().rstrip("."),
                 (shot.get("camera") or "").strip().rstrip(".")]
        return (". ".join(p for p in parts if p) + ".")[:900]

    def expand_plan(plan: dict) -> list[dict]:
        shots: list[dict] = []
        if plan.get("title_card", True):
            shots.append({"card": plan["title"], "seconds": 2})
        for scene in plan["scenes"]:
            for j, sh in enumerate(scene["shots"]):
                shots.append({"prompt": compose_prompt(plan, scene, sh), "seconds": sh.get("seconds") or plan.get("default_seconds", 5),
                              "continue": bool(sh.get("continue", j > 0)) and j > 0, "narration": sh.get("narration", ""),
                              "caption": sh.get("caption", "")})
        if plan.get("end_card", True):
            shots.append({"card": "The End", "seconds": 2})
        return shots

    def plan_outline(plan: dict) -> str:
        n = sum(len(sc["shots"]) for sc in plan["scenes"])
        secs = sum(float(sh.get("seconds") or plan.get("default_seconds", 5)) for sc in plan["scenes"] for sh in sc["shots"])
        secs += 2 * (bool(plan.get("title_card", True)) + bool(plan.get("end_card", True)))
        lines = [f"PLAN '{plan['title']}': {len(plan['scenes'])} scenes, {n} shots, about {round(secs)} s of film "
                 f"(about {round(n * MIN_PER_SHOT)} min to render).", f"Style: {plan['style']}"]
        for c in plan.get("characters", []):
            lines.append(f"Cast: {c['name']}: {c['look']}")
        for i, sc in enumerate(plan["scenes"], 1):
            lines.append(f"Scene {i}{': ' + sc['title'] if sc.get('title') else ''} ({sc['setting']}): "
                         + " / ".join(sh["action"][:70] for sh in sc["shots"]))
        return "\n".join(lines)

    # ------------------------------------------------------------------ the movie
    def check_shots(shots: list) -> None:
        if not shots:
            raise FilmError("give at least one shot.")
        if len(shots) > max_shots:
            raise FilmError(f"{len(shots)} shots is more than the limit of {max_shots} (film.max_shots). Make it in parts "
                            f"and join the parts with join_clips.")
        for i, s in enumerate(shots, 1):
            if not isinstance(s, dict) or not (s.get("prompt") or s.get("clip") or s.get("card")):
                raise FilmError(f"shot {i} needs one of: prompt (generate), clip (an existing video) or card (title text).")
            if s.get("continue") and i == 1:
                raise FilmError("shot 1 cannot continue from a previous shot.")
            if s.get("continue") and not s.get("prompt"):
                raise FilmError(f"shot {i}: continue only works with a generated shot (it needs a prompt).")

    def produce(title: str, shots: list, size_name: str, transition: str, tsec: float, music: str, music_volume: float,
                duck: bool, narrate: bool, captions: bool, out_name: str = "") -> str:
        need_ffmpeg()
        check_shots(shots)
        size_name = size_name if size_name in SIZES else "landscape"
        transition = transition if transition in TRANSITIONS else "cut"
        size = SIZES[size_name]
        slug = _slug(title)
        proj = movies / slug
        for sub in ("shots", "frames", "audio", "norm", "captions"):
            policy.check_write(proj / sub / ".keep")
            (proj / sub).mkdir(parents=True, exist_ok=True)
        music_path = policy.check_read(music) if music else None
        if music_path is not None and not music_path.is_file():
            raise FilmError(f"the music file {music} does not exist.")
        spec = {"title": title, "size": size_name, "transition": transition, "transition_seconds": tsec, "music": music,
                "music_volume": music_volume, "duck": duck, "narrate": narrate, "captions": captions, "shots": shots,
                "updated": time.strftime("%Y-%m-%d %H:%M")}
        (proj / "movie.json").write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")

        # --- plan: which shots still need rendering? (cached by a hash that includes the previous shot for continuations)
        keys: list[str] = []
        prev = ""
        todo = 0
        for s in shots:
            if s.get("prompt") and not s.get("clip") and not s.get("card"):
                src_img = ""
                if s.get("image"):
                    p_img = policy.check_read(s["image"])
                    src_img = f"{p_img}:{p_img.stat().st_mtime_ns}" if p_img.is_file() else str(p_img)
                key = _h("gen", s["prompt"], round(float(s.get("seconds") or 3)), size_name, s.get("seed"), src_img,
                         prev if s.get("continue") else "")
                if not (proj / "shots" / f"{key}.webm").is_file():
                    todo += 1
            else:
                key = _h("src", s.get("clip"), s.get("start"), s.get("end"), s.get("card"), s.get("seconds"), size_name)
            keys.append(key)
            prev = key
        if todo:
            if not hasattr(reg, "render_clip"):
                raise FilmError("ComfyUI tools are not available, so I can only join clips you already have (join_clips).")
            policy.require("video", f"Make the movie '{title}': render {todo} new shot(s) with ComfyUI "
                                    f"(about {round(todo * MIN_PER_SHOT)} min, the GPU is busy meanwhile), "
                                    f"{len(shots)} shots in all, {size_name}")

        # --- render / prepare every shot
        notes: list[str] = []
        norm_files: list[Path] = []
        t0 = time.time()
        prev_raw: Path | None = None
        spoken_failed = False
        for i, (s, key) in enumerate(zip(shots, keys), 1):
            try:
                narr_text = (s.get("narration") or "").strip() if narrate else ""
                cap_text = (s.get("caption") or "").strip() if captions else ""
                still = None
                raw: Path | None = None
                trim_start = 0.0
                keep_audio = False
                if s.get("clip"):
                    raw = policy.check_read(s["clip"])
                    if not raw.is_file():
                        raise FilmError(f"the clip {s['clip']} does not exist.")
                    full = probe(raw)
                    a, b = float(s.get("start") or 0), float(s.get("end") or 0)
                    trim_start = max(0.0, a)
                    dur_video = (min(b, full["duration"]) if b else full["duration"]) - trim_start
                    keep_audio = full["audio"] and not narr_text
                elif s.get("card"):
                    dur_video = float(s.get("seconds") or 3)
                    still = card_png(s["card"], *size, proj / "frames" / f"{key}_card.png")
                else:
                    raw = proj / "shots" / f"{key}.webm"
                    secs = max(1, min(5, round(float(s.get("seconds") or 3))))
                    if not raw.is_file():
                        image = s.get("image") or ""
                        if s.get("continue") and prev_raw is not None:
                            image = str(last_frame(prev_raw, proj / "frames" / f"{key}_start.png"))
                        path, msg = reg.render_clip(s["prompt"], image, secs, size_name, int(s["seed"]) if s.get("seed") is not None else -1)
                        if not path:
                            raise FilmError("ComfyUI did not make the clip: " + msg)
                        shutil.copy2(path, raw)
                    dur_video = probe(raw)["duration"] or secs
                    trim_start = 1.0 / 16 if s.get("continue") else 0.0     # the first frame repeats the last one of the shot before
                    dur_video -= trim_start

                wav_path = None
                total = dur_video
                if narr_text:
                    v = voice()
                    if v is None:
                        if not spoken_failed:
                            notes.append(f"No narration: {voice_state.get('why')}.")
                            spoken_failed = True
                    else:
                        data = v.speak(narr_text)
                        wav_path = proj / "audio" / f"{_h('say', narr_text)}.wav"
                        wav_path.write_bytes(data)
                        spoken = wav_seconds(data) + 0.35
                        if spoken > dur_video + 1.5:
                            notes.append(f"Shot {i}: the narration takes {spoken:.1f}s but the picture is {dur_video:.1f}s, so the "
                                         f"last frame is held. Split it into two shots for a livelier cut.")
                        total = max(dur_video, spoken)
                cap_png = caption_png(cap_text, *size, proj / "captions" / f"{_h('cap', cap_text, size_name)}.png") if cap_text else None
                nkey = _h("norm", key, narr_text, cap_text, size_name, FPS, round(total, 2), keep_audio, trim_start)
                norm = proj / "norm" / f"{nkey}.mp4"
                if not norm.is_file():
                    normalise(raw, still, size, dur_video, wav_path, keep_audio, cap_png, trim_start, total, norm)
                norm_files.append(norm)
                prev_raw = raw if s.get("prompt") else None
            except (FilmError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                done = i - 1
                return (f"ERROR at shot {i} of {len(shots)}: {e}\n{done} shot(s) are finished and kept in {proj}. Tell the user "
                        f"what failed. To continue, call make_movie again with the SAME storyboard: finished shots are reused.")

        # --- join, music, thumbnail
        out_dir = proj
        final = out_dir / f"{slug}.mp4"
        try:
            silent = out_dir / "_joined.mp4"
            join(norm_files, transition, tsec, silent)
            if music_path is not None:
                add_music(silent, music_path, music_volume, duck and any((s.get("narration") or "").strip() for s in shots) and narrate, final)
                silent.unlink(missing_ok=True)
            else:
                silent.replace(final)
        except (FilmError, subprocess.TimeoutExpired, OSError) as e:
            return f"ERROR while joining the shots: {e}\nThe shots are kept in {proj}; call make_movie again to retry the join."
        info = probe(final)
        tpath = thumb(final, out_dir / "thumb.jpg")
        if out_name:
            dest = policy.check_write(out_name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(final, dest)
        msg = (f"DONE. Movie: {final}\nLength {info['duration']:.1f} s, {len(shots)} shots, {size_name} "
               f"{size[0]}x{size[1]}, transition {transition}, made in {round(time.time() - t0)} s "
               f"({todo} shot(s) rendered, {len(shots) - todo} reused).\nProject folder: {proj} (movie.json is the storyboard)")
        if notes:
            msg += "\nNotes: " + " ".join(notes)
        if tpath:
            msg += reg.attach_image(tpath, "a frame from the movie")
        msg += "\n" + reg.tools["share_file"].fn(path=str(final), caption=title[:100])
        return msg + "\nThe movie is finished. Tell the user where it is; do not render it again unless they ask for changes."

    # ------------------------------------------------------------------ tools
    @reg.add("plan_movie",
             "STEP 1 of making a film: write the plan before any video is made. Give the title, the one-line idea, ONE art "
             "style for the whole film, the cast with a fixed look each, and 2-6 scenes, each with its setting and 3-6 shots "
             "(one action per shot, 5 s each). The plan is saved and a summary with the time estimate is returned. Show the "
             "user a short summary, then call make_movie with just the title to build it. A shot is at most 5 seconds, so a "
             "one-minute film is about 12 shots. Plans are editable: call plan_movie again with the same title.",
             {"title": S, "idea": S, "style": {"type": "string", "description": "One art style for every shot, in the user's words "
                                               "(medium, look, colours, mood)."},
              "characters": {"type": "array", "items": PLAN_CHARACTER}, "scenes": {"type": "array", "items": PLAN_SCENE},
              "size": {"type": "string", "enum": ["landscape", "portrait", "square"]},
              "transition": {"type": "string", "enum": list(TRANSITIONS)},
              "title_card": {"type": "boolean"}, "end_card": {"type": "boolean"}},
             ["title", "style", "scenes"])
    def plan_movie(title: str, style: str, scenes: list, idea: str = "", characters: list | None = None, size: str = "landscape",
                   transition: str = "cut", title_card: bool = True, end_card: bool = True):
        characters = [c for c in (characters or []) if isinstance(c, dict) and c.get("name") and c.get("look")]
        if not (style or "").strip():
            return "ERROR: give one art style for the whole film (it is added to every shot)."
        if not scenes or not all(isinstance(sc, dict) and sc.get("shots") and sc.get("setting") for sc in scenes):
            return "ERROR: give at least one scene, each with a setting and a list of shots."
        names = {c["name"].lower() for c in characters}
        for i, sc in enumerate(scenes, 1):
            for j, sh in enumerate(sc["shots"], 1):
                if not isinstance(sh, dict) or not (sh.get("action") or "").strip():
                    return f"ERROR: scene {i} shot {j} needs an action (one sentence of what we see)."
        notes = []
        for sc in scenes:                                    # a name used in a shot but missing from the cast is added, not refused
            for sh in sc["shots"]:
                for nm in sh.get("characters") or []:
                    if isinstance(nm, str) and nm.strip() and nm.lower() not in names:
                        names.add(nm.lower())
                        characters.append({"name": nm.strip(), "look": nm.strip()})
                        notes.append(nm.strip())
        n = sum(len(sc["shots"]) for sc in scenes)
        if n > max_shots - 2:
            return f"ERROR: {n} shots is more than one film can hold ({max_shots} with the cards). Plan it in parts (acts)."
        plan = {"title": title, "idea": idea, "style": style, "characters": characters, "scenes": scenes,
                "size": size if size in SIZES else "landscape", "transition": transition if transition in TRANSITIONS else "cut",
                "title_card": bool(title_card), "end_card": bool(end_card), "default_seconds": 5,
                "updated": time.strftime("%Y-%m-%d %H:%M")}
        planned = sum(float(sh.get("seconds") or 5) for sc in scenes for sh in sc["shots"])
        if (problem := request_guard(title, n, planned, "plan_movie")):
            return problem
        proj = movies / _slug(title)
        policy.check_write(proj / "plan.json")
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        extra = (f"\nNote: {', '.join(notes)} had no fixed look in the cast, so they may not look the same in every shot. To fix that, "
                 f"call plan_movie again with characters=[{{name, look}}] describing their appearance." if notes else "")
        return (plan_outline(plan) + extra + f"\nSaved. NEXT: tell the user the plan in two or three lines, then call make_movie(title={title!r}) "
                f"with no shots to build it. To change the plan, call plan_movie again with the same title.")

    @reg.add("make_movie",
             "STEP 2 of making a film: build it. make_movie(title) with NO shots builds the film saved by plan_movie: renders each "
             "shot with ComfyUI (Wan), speaks the narration, burns in captions, joins everything and files it in "
             "workspace/movies/<title>/. Shots are kept, so calling again resumes after a failure, and after the plan was "
             "edited only the changed shots are rendered again. Or give shots yourself (a prompt = generated, clip = your own "
             "video file, card = title text) for a small film. Each generated shot is 1-5 s and takes about a minute and a "
             "half. For a film, ALWAYS call plan_movie first.",
             {"title": S,
              "shots": {"type": "array", "items": SHOT, "description": "Leave out to build the plan saved by plan_movie."},
              "size": {"type": "string", "enum": ["landscape", "portrait", "square"]},
              "transition": {"type": "string", "enum": list(TRANSITIONS), "description": "Between shots. Default cut."},
              "transition_seconds": {"type": "number", "description": "Length of a fade/wipe, 0.2-1.5 (default 0.5)."},
              "narrate": {"type": "boolean", "description": "Speak each shot's narration with her own voice (default true)."},
              "captions": {"type": "boolean", "description": "Burn each shot's caption into the picture (default true)."},
              "music": {"type": "string", "description": "Optional audio file in the workspace to play under the film."},
              "music_volume": {"type": "number", "description": "0.05-1, default 0.18."},
              "duck": {"type": "boolean", "description": "Lower the music while the narration speaks (default true)."},
              "save_as": {"type": "string", "description": "Optional extra copy of the finished movie, e.g. a path in the workspace."}},
             ["title"])
    def make_movie(title: str, shots: list | None = None, size: str = "", transition: str = "", transition_seconds: float = 0.5,
                   narrate: bool = True, captions: bool = True, music: str = "", music_volume: float = 0.18, duck: bool = True,
                   save_as: str = ""):
        if not shots:
            plan = load_plan(_slug(title))
            if not plan:
                return (f"ERROR: there is no plan called {title!r}. Call plan_movie first (title, style, cast, scenes with shots), "
                        f"then make_movie with the same title. list_movies shows the plans that exist.")
            shots, size, transition = expand_plan(plan), size or plan["size"], transition or plan["transition"]
        else:
            planned = sum(max(1, min(5, float(x.get("seconds") or 3))) for x in shots if isinstance(x, dict))
            n = sum(1 for x in shots if isinstance(x, dict) and (x.get("prompt") or x.get("clip")) and not x.get("card"))
            if (problem := request_guard(title, n, planned, "make_movie")):
                return problem
        try:
            return produce(title, shots, size or "landscape", transition or "cut", max(0.2, min(1.5, float(transition_seconds or 0.5))),
                           music, max(0.05, min(1.0, float(music_volume or 0.18))), bool(duck), bool(narrate), bool(captions), save_as)
        except FilmError as e:
            return f"ERROR: {e}"

    @reg.add("join_clips",
             "Join existing video files into one video with ffmpeg (no ComfyUI): same size and frame rate for all, optional "
             "trims and transitions. clips: a list of paths in order, each optionally with start/end seconds. Use it to "
             "stitch clips together, or to join parts of a long film.",
             {"clips": {"type": "array", "items": {"type": "object", "properties": {"clip": S, "start": N, "end": N}, "required": ["clip"]}},
              "output": S, "size": {"type": "string", "enum": ["landscape", "portrait", "square"]},
              "transition": {"type": "string", "enum": list(TRANSITIONS)}, "transition_seconds": N},
             ["clips", "output"])
    def join_clips(clips: list, output: str, size: str = "landscape", transition: str = "cut", transition_seconds: float = 0.5):
        try:
            need_ffmpeg()
            shots = [{"clip": c["clip"], "start": c.get("start"), "end": c.get("end")} if isinstance(c, dict) else {"clip": str(c)}
                     for c in clips or []]
            title = Path(output).stem or "joined"
            return produce(title, shots, size, transition, max(0.2, min(1.5, float(transition_seconds or 0.5))), "", 0.18,
                           False, False, False, output)
        except FilmError as e:
            return f"ERROR: {e}"

    @reg.add("mix_audio",
             "Add a voice-over and/or background music to an existing video (ffmpeg). narration_audio and music are audio "
             "files in the workspace. The music is lowered while the narration speaks. Writes a new video; the original "
             "is untouched.",
             {"video": S, "output": S, "narration_audio": S, "music": S, "music_volume": N}, ["video", "output"])
    def mix_audio(video: str, output: str, narration_audio: str = "", music: str = "", music_volume: float = 0.18):
        try:
            need_ffmpeg()
            src, dst = policy.check_read(video), policy.check_write(output)
            if not src.is_file():
                return f"ERROR: {video} is not a file."
            if not narration_audio and not music:
                return "ERROR: give narration_audio and/or music."
            dst.parent.mkdir(parents=True, exist_ok=True)
            total = probe(src)["duration"]
            cur = src
            tmp = dst.with_name(dst.stem + "_tmp.mp4")
            if narration_audio:
                nar = policy.check_read(narration_audio)
                run_ff(["-i", str(cur), "-i", str(nar), "-filter_complex",
                        f"[1:a]aresample=44100,apad,atrim=0:{total:.3f}[a]", "-map", "0:v", "-map", "[a]", "-c:v", "copy",
                        "-c:a", "aac", "-b:a", "160k", "-t", f"{total:.3f}", str(tmp)])
                cur = tmp
            if music:
                mus = policy.check_read(music)
                src_for_music = cur
                if not probe(cur)["audio"]:                              # a silent video: give it a silent track first
                    quiet = dst.with_name(dst.stem + "_q.mp4")
                    run_ff(["-i", str(cur), "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-map", "0:v", "-map", "1:a",
                            "-c:v", "copy", "-c:a", "aac", "-t", f"{total:.3f}", str(quiet)])
                    src_for_music = quiet
                add_music(src_for_music, mus, max(0.05, min(1.0, float(music_volume or 0.18))), bool(narration_audio), dst)
                for f in (tmp, dst.with_name(dst.stem + "_q.mp4")):
                    f.unlink(missing_ok=True)
            else:
                tmp.replace(dst)
            return f"Created {dst}\n" + reg.tools["share_file"].fn(path=str(dst), caption="video with new audio")
        except (FilmError, subprocess.TimeoutExpired) as e:
            return f"ERROR: {e}"

    @reg.add("extract_frame",
             "Save one picture from a video (ffmpeg): at='last', 'first' or a time in seconds. Use it to get the last frame "
             "of a clip to animate next, a thumbnail, or a reference picture of a character.",
             {"video": S, "output": S, "at": S}, ["video", "output"])
    def extract_frame(video: str, output: str, at: str = "last"):
        try:
            need_ffmpeg()
            src, dst = policy.check_read(video), policy.check_write(output)
            dst.parent.mkdir(parents=True, exist_ok=True)
            at = (at or "last").strip().lower()
            if at == "last":
                last_frame(src, dst)
            else:
                t = 0.0 if at == "first" else float(at)
                run_ff(["-ss", f"{max(0.0, t):.3f}", "-i", str(src), "-frames:v", "1", "-update", "1", str(dst)], 120)
            if not dst.is_file():
                return "ERROR: no frame was written (is the time past the end of the video?)."
            return f"Saved {dst}"
        except (FilmError, ValueError, subprocess.TimeoutExpired) as e:
            return f"ERROR: {e}"

    @reg.add("list_movies",
             "List the films made with make_movie (newest first). With slug=<folder name>, show that film's storyboard "
             "(movie.json) so you can change a shot and call make_movie again to re-render only what changed.",
             {"slug": S})
    def list_movies(slug: str = ""):
        if slug:
            d = movies / _slug(slug)
            f = d / "plan.json" if (d / "plan.json").is_file() else d / "movie.json"      # the plan is the thing to edit
            return f.read_text(encoding="utf-8") if f.is_file() else f"No movie called {slug!r}. Call list_movies without a slug."
        rows = []
        files = sorted({p.parent for p in (*movies.glob("*/plan.json"), *movies.glob("*/movie.json"))},
                       key=lambda d: max((d / n).stat().st_mtime for n in ("plan.json", "movie.json") if (d / n).is_file()), reverse=True)
        for d in files[:30]:
            f = d / "plan.json" if (d / "plan.json").is_file() else d / "movie.json"
            try:
                info = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                continue
            mp4 = d / f"{d.name}.mp4"
            n = sum(len(sc["shots"]) for sc in info.get("scenes", [])) or len(info.get("shots", []))
            rows.append(f"{info.get('updated', '')}  {d.name}  '{info.get('title', '')}'  {n} shots  "
                        f"{'done: ' + str(mp4) if mp4.is_file() else 'not finished (call make_movie again to build/resume)'}")
        return "\n".join(rows) or "No movies yet."
