"""Offline tests for the film tools: real ffmpeg on synthetic clips, ComfyUI and the voice are stubbed."""
import copy
import math
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest

from agent.core import load_config, make_policy
from agent.policy import Denied
from agent.tools import build_tools

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")


def ff(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *map(str, args)], check=True)


def info(p):
    import json
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height,r_frame_rate",
                        "-of", "json", str(p)], capture_output=True, text=True, check=True)
    d = json.loads(r.stdout)
    v = next(s for s in d["streams"] if s["codec_type"] == "video")
    return float(d["format"]["duration"]), v["width"], v["height"], any(s["codec_type"] == "audio" for s in d["streams"])


def sine_wav(seconds: float) -> bytes:
    import io
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 20))) for i in range(int(24000 * seconds))))
    return buf.getvalue()


class FakeVoice:
    def __init__(self, seconds=1.0):
        self.seconds, self.said = seconds, []

    def speak(self, text):
        self.said.append(text)
        return sine_wav(self.seconds)


@pytest.fixture
def env(tmp_path):
    cfg = copy.deepcopy(load_config())
    cfg["sandbox"]["workspace"] = str(tmp_path / "ws")
    policy = make_policy(cfg, approver=lambda c, s: "y")
    policy.audit_path = tmp_path / "audit.jsonl"
    reg = build_tools(policy, cfg)
    ws = policy.workspace
    calls = []

    def fake_render(prompt, image="", seconds=2, size="square", seed=-1):
        calls.append({"prompt": prompt, "image": image, "seconds": seconds})
        if prompt.startswith("FAIL"):
            raise RuntimeError("out of GPU memory")
        out = ws / "comfy" / f"clip{len(calls)}.webm"
        out.parent.mkdir(exist_ok=True)
        ff("-f", "lavfi", "-i", f"testsrc=size=368x208:rate=16:duration={seconds}", "-c:v", "libvpx-vp9", "-b:v", "200k", out)
        return str(out), "Made a clip."

    reg.render_clip = fake_render
    return reg, policy, ws, calls, tmp_path


def make_clip(path, size, seconds, audio=False):
    args = ["-f", "lavfi", "-i", f"testsrc=size={size}:rate=25:duration={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac"]
    ff(*args, "-pix_fmt", "yuv420p", path)


def test_join_clips_mixed_sizes_cut(env):
    reg, _, ws, _, _ = env
    make_clip(ws / "a.mp4", "320x240", 2)
    make_clip(ws / "b.mp4", "640x368", 2, audio=True)
    make_clip(ws / "c.mp4", "100x100", 1)
    out = reg.tools["join_clips"].fn(clips=[{"clip": "a.mp4"}, {"clip": "b.mp4", "start": 0.5}, {"clip": "c.mp4"}],
                                     output="joined.mp4")
    assert "ERROR" not in out, out
    dur, w, h, has_audio = info(ws / "joined.mp4")
    assert (w, h) == (640, 368) and has_audio
    assert dur == pytest.approx(2 + 1.5 + 1, abs=0.3)


def test_join_clips_crossfade_shortens_by_the_overlaps(env):
    reg, _, ws, _, _ = env
    for n in "abc":
        make_clip(ws / f"{n}.mp4", "320x240", 2)
    out = reg.tools["join_clips"].fn(clips=[{"clip": f"{n}.mp4"} for n in "abc"], output="x.mp4", transition="dissolve",
                                     transition_seconds=0.5)
    assert "ERROR" not in out, out
    assert info(ws / "x.mp4")[0] == pytest.approx(6 - 2 * 0.5, abs=0.3)


def test_make_movie_end_to_end_cache_continue_and_edit(env):
    reg, _, ws, calls, _ = env
    voice = FakeVoice(1.0)
    import agent.voice as vm
    vm.available = lambda: (True, "")
    vm.Voice = lambda cfg: voice
    ff("-f", "lavfi", "-i", "sine=frequency=220:duration=3", ws / "music.wav")
    shots = [{"card": "The Fox", "seconds": 2, "caption": "A short film"},
             {"prompt": "a red fox in snow", "seconds": 2, "narration": "A fox wakes up.", "caption": "Dawn"},
             {"prompt": "the fox runs through the forest", "seconds": 2, "continue": True, "narration": "It runs."}]
    out = reg.tools["make_movie"].fn(title="The Fox", shots=shots, transition="fade", music="music.wav")
    assert out.startswith("DONE"), out
    movie = ws / "movies" / "the-fox" / "the-fox.mp4"
    dur, w, h, has_audio = info(movie)
    assert has_audio and (w, h) == (640, 368) and dur > 4
    assert (ws / "movies" / "the-fox" / "movie.json").is_file() and (ws / "movies" / "the-fox" / "thumb.jpg").is_file()
    assert voice.said == ["A fox wakes up.", "It runs."]
    # continuity: shot 3 started from a still taken from the end of shot 2
    assert len(calls) == 2 and calls[0]["image"] == "" and calls[1]["image"].endswith("_start.png") and Path(calls[1]["image"]).is_file()

    # the same storyboard again renders nothing new
    out2 = reg.tools["make_movie"].fn(title="The Fox", shots=shots, transition="fade", music="music.wav")
    assert out2.startswith("DONE") and len(calls) == 2 and "0 shot(s) rendered" in out2

    # edit shot 3 only: shot 2 is reused, shot 3 is rendered again
    shots[2] = dict(shots[2], prompt="the fox stops at a frozen lake")
    out3 = reg.tools["make_movie"].fn(title="The Fox", shots=shots, transition="fade", music="music.wav")
    assert out3.startswith("DONE") and len(calls) == 3 and "1 shot(s) rendered, 2 reused" in out3
    # edit shot 2: shot 3 continues from it, so both are rendered again
    shots[1] = dict(shots[1], prompt="a grey wolf in snow")
    reg.tools["make_movie"].fn(title="The Fox", shots=shots, transition="fade", music="music.wav")
    assert len(calls) == 5


def test_failure_keeps_finished_shots_and_resumes(env):
    reg, _, ws, calls, _ = env
    shots = [{"prompt": "a quiet lake", "seconds": 1}, {"prompt": "FAIL this one", "seconds": 1}]
    out = reg.tools["make_movie"].fn(title="Lake", shots=shots, narrate=False)
    assert out.startswith("ERROR at shot 2 of 2") and "1 shot(s) are finished" in out
    assert len(list((ws / "movies" / "lake" / "shots").glob("*.webm"))) == 1
    shots[1]["prompt"] = "a boat on the lake"
    out = reg.tools["make_movie"].fn(title="Lake", shots=shots, narrate=False)
    assert out.startswith("DONE") and "1 shot(s) rendered, 1 reused" in out


def test_long_narration_holds_the_last_frame_and_warns(env):
    reg, _, ws, _, _ = env
    import agent.voice as vm
    vm.available = lambda: (True, "")
    vm.Voice = lambda cfg: FakeVoice(4.0)
    out = reg.tools["make_movie"].fn(title="Talky", shots=[{"prompt": "a lake", "seconds": 1, "narration": "A long line."}])
    assert out.startswith("DONE") and "last frame is held" in out
    assert info(ws / "movies" / "talky" / "talky.mp4")[0] > 4


def test_no_voice_is_a_note_not_a_failure(env):
    reg, _, ws, _, _ = env
    import agent.voice as vm
    vm.available = lambda: (False, "voice packages are missing")
    out = reg.tools["make_movie"].fn(title="Quiet", shots=[{"card": "Hi", "narration": "Hello"}])
    assert out.startswith("DONE") and "No narration" in out


def test_validation_errors(env):
    reg, _, ws, _, _ = env
    f = reg.tools["make_movie"].fn
    assert "no plan called" in f(title="x", shots=[])      # no shots = build the saved plan, and there is none
    assert "cannot continue" in f(title="x", shots=[{"prompt": "a", "continue": True}])
    assert "needs one of" in f(title="x", shots=[{"seconds": 2}])
    assert "limit of" in f(title="x", shots=[{"card": "a"}] * 31)
    assert "does not exist" in f(title="x", shots=[{"clip": "nothing.mp4"}])


def test_secret_files_are_refused_as_clips_or_music(env):
    reg, _, ws, _, _ = env
    (ws / ".env").write_text("X=1")
    with pytest.raises(Denied):
        reg.tools["make_movie"].fn(title="x", shots=[{"clip": ".env"}])
    make_clip(ws / "a.mp4", "64x64", 1)
    with pytest.raises(Denied):
        reg.tools["make_movie"].fn(title="x", shots=[{"clip": "a.mp4"}], music=".env")


def test_extract_frame_and_mix_audio_and_list(env):
    reg, _, ws, _, _ = env
    make_clip(ws / "a.mp4", "320x240", 2)
    assert "Saved" in reg.tools["extract_frame"].fn(video="a.mp4", output="last.png")
    assert (ws / "last.png").stat().st_size > 0
    assert "Saved" in reg.tools["extract_frame"].fn(video="a.mp4", output="t1.png", at="1")
    ff("-f", "lavfi", "-i", "sine=frequency=330:duration=2", ws / "m.wav")
    out = reg.tools["mix_audio"].fn(video="a.mp4", output="with-music.mp4", music="m.wav")
    assert "ERROR" not in out, out
    assert info(ws / "with-music.mp4")[3]
    out = reg.tools["mix_audio"].fn(video="a.mp4", output="with-both.mp4", narration_audio="m.wav", music="m.wav")
    assert "ERROR" not in out and info(ws / "with-both.mp4")[3]
    reg.tools["make_movie"].fn(title="Listed", shots=[{"card": "Hi"}])
    assert "Listed" in reg.tools["list_movies"].fn() and '"shots"' in reg.tools["list_movies"].fn(slug="listed")


def test_asked_shot_count_is_enforced_once(env):
    from agent.tools_film import asked_shots
    assert asked_shots("make a film, three shots plus a title card") == 3
    assert asked_shots("a 5-shot story") == 5 and asked_shots("use 4 different scenes") == 4
    assert asked_shots("a short film about a fox") == 0 and asked_shots("") == 0
    reg, _, ws, calls, _ = env
    reg.user_request = "Make a film with three shots about a fox"
    two = [{"prompt": "a fox", "seconds": 1}, {"prompt": "a fox runs", "seconds": 1}, {"card": "The End", "seconds": 1}]
    out = reg.tools["make_movie"].fn(title="Fox", shots=two, narrate=False)
    assert out.startswith("ERROR") and "asked for 3 shots" in out and not calls
    three = two[:2] + [{"prompt": "a fox sleeps", "seconds": 1}]
    assert reg.tools["make_movie"].fn(title="Fox", shots=three, narrate=False).startswith("DONE")
    # the same short storyboard is refused twice, then let through (the user may really want two)
    reg.user_request = "Make a film with three shots about a bear"
    for _ in range(2):
        assert reg.tools["make_movie"].fn(title="Bear", shots=two, narrate=False).startswith("ERROR")
    assert reg.tools["make_movie"].fn(title="Bear", shots=two, narrate=False).startswith("DONE")


CAST = [{"name": "Mika", "look": "a girl of ten with a short black bob and a yellow raincoat"},
        {"name": "Kuro", "look": "a small black cat with green eyes"}]


def a_plan(shots_per_scene=2, **kw):
    scene = lambda i: {"title": f"Scene {i}", "setting": f"scene {i} place, evening rain",
                       "shots": [{"action": f"Mika walks, step {k}", "characters": ["Mika", "Kuro"] if k == 0 else ["Mika"],
                                  "camera": "wide", "seconds": 2, "narration": f"Line {i}{k}."} for k in range(shots_per_scene)]}
    return dict(title="Rain Walk", style="soft anime, cel shading, pastel colours", characters=CAST,
                scenes=[scene(1), scene(2)], **kw)


def test_plan_then_build_composes_every_prompt_and_continues_inside_scenes(env):
    reg, _, ws, calls, _ = env
    import agent.voice as vm
    vm.available = lambda: (False, "off")                     # no narration needed here
    out = reg.tools["plan_movie"].fn(**a_plan())
    assert out.startswith("PLAN 'Rain Walk': 2 scenes, 4 shots") and "NEXT:" in out
    assert (ws / "movies" / "rain-walk" / "plan.json").is_file()
    out = reg.tools["make_movie"].fn(title="Rain Walk")
    assert out.startswith("DONE"), out
    assert len(calls) == 4
    for c in calls:                                           # the code, not the model, repeats the style on every shot
        assert c["prompt"].startswith("soft anime, cel shading, pastel colours.") and "evening rain" in c["prompt"]
    assert "a girl of ten with a short black bob" in calls[0]["prompt"] and "small black cat" in calls[0]["prompt"]
    assert "small black cat" not in calls[1]["prompt"]       # only the characters named in that shot
    # shot 2 continues from shot 1 (same scene); shot 3 is a new scene: a fresh start
    assert calls[0]["image"] == "" and calls[1]["image"].endswith("_start.png") and calls[2]["image"] == ""
    # title card + 4 shots + end card
    assert len(__import__("json").loads((ws / "movies" / "rain-walk" / "movie.json").read_text())["shots"]) == 6
    # editing the plan re-renders only what changed
    plan = a_plan()
    plan["scenes"][1]["shots"][1]["action"] = "Mika stops and looks up"
    reg.tools["plan_movie"].fn(**plan)
    n = len(calls)
    assert "1 shot(s) rendered" in reg.tools["make_movie"].fn(title="Rain Walk") and len(calls) == n + 1


def test_plan_validation(env):
    reg, _, ws, _, _ = env
    p = reg.tools["plan_movie"].fn
    assert "art style" in p(title="x", style=" ", scenes=[{"setting": "s", "shots": [{"action": "a"}]}])
    assert "at least one scene" in p(title="x", style="s", scenes=[])
    assert "needs an action" in p(title="x", style="s", scenes=[{"setting": "s", "shots": [{"camera": "wide"}]}])
    out = p(title="ghost", style="s", characters=CAST, scenes=[{"setting": "s", "shots": [{"action": "a", "characters": ["Ghost"]}]}])
    assert out.startswith("PLAN") and "Ghost had no fixed look" in out and "Cast: Ghost: Ghost" in out    # added, not refused
    assert "in parts" in p(title="x", style="s", scenes=[{"setting": "s", "shots": [{"action": "a"}] * 29}])
    assert "no plan called" in reg.tools["make_movie"].fn(title="nothing here")


def test_one_minute_request_needs_about_twelve_shots(env):
    reg, _, ws, calls, _ = env
    reg.user_request = "make one minute anime video"
    short = a_plan(shots_per_scene=3)                         # 6 shots of 2 s = 12 s
    out = reg.tools["plan_movie"].fn(**short)
    assert out.startswith("ERROR") and "about 60 seconds" in out and "12 shots of seconds=5" in out
    assert not (ws / "movies" / "rain-walk" / "plan.json").exists()
    for _ in range(2):                                        # repeating the same short plan is refused again...
        assert reg.tools["plan_movie"].fn(**short).startswith("ERROR")
    assert "6 scenes of 2 shots" not in out and "scenes of" in out and "Repeating it will not work" in out
    assert reg.tools["plan_movie"].fn(**short).startswith("PLAN")        # ...but after 3 refusals it goes through (no endless loop)
    long_plan = a_plan(shots_per_scene=6)
    for sc in long_plan["scenes"]:
        for sh in sc["shots"]:
            sh["seconds"] = 5
    reg.user_request = "make one minute anime video"
    assert reg.tools["plan_movie"].fn(**dict(long_plan, title="Long One")).startswith("PLAN")      # 12 x 5 s = 60 s


def test_comfy_video_refuses_a_one_minute_request_and_points_to_the_film_tools(env):
    reg, *_ = env
    reg.user_request = "make one minutes anime video"
    out = reg.tools["comfy_video"].fn(prompt="an anime girl sitting in a cosy room")
    assert out.startswith("ERROR") and "plan_movie" in out and "12 shots" in out
    reg.user_request = "make a 4 second video of an anime girl"          # a short clip still goes to comfy_video
    assert not reg.tools["comfy_video"].fn(prompt="an anime girl sitting in a cosy room").startswith("ERROR: the user asked")
