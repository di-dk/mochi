"""Offline tests for the chat window's server: auth, chat flow, approvals, stop, image serving."""
import copy
from pathlib import Path
import json
import queue
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from agent.core import ROOT, STOPPED, load_config
from agent.gui import GuiApp, serve


class FakeAgent:
    def __init__(self, app, ws):
        self.app = app
        self.stop = threading.Event()
        self.inbox = queue.Queue()
        self.registry = SimpleNamespace(tools={"a": 1, "b": 2})
        self.policy = SimpleNamespace(workspace=ws, resolve=lambda p: (ws / p) if not str(p).startswith("/") else ws / p,
                                      is_denied=lambda p: p.name.startswith("secret"), session_allowed={"x"})
        self.reset_called = False
        self.messages = [{"role": "system", "content": "sys"}]

    def system_message(self):
        return {"role": "system", "content": "sys"}

    def attach_note(self, paths):
        return "(attached: " + ", ".join(p.name for p in paths) + ")", []

    def run(self, text, attachments=None):
        answer = self._go(text, attachments)
        self.messages += [{"role": "user", "content": text}, {"role": "assistant", "content": answer}]
        return answer

    def _go(self, text, attachments=None):
        self.stop.clear()
        if attachments:
            return "saw " + ", ".join(p.name for p in attachments)
        if text == "ask":
            ans = self.app.approve("write_outside", "Write C:/x")
            return f"approval was {ans}"
        if text == "slow":
            for _ in range(100):
                if self.stop.is_set():
                    return STOPPED
                time.sleep(0.05)
        if text == "pic":
            (self.policy.workspace / "out.png").write_bytes(b"\x89PNG fake")
            (self.policy.workspace / "secret.png").write_bytes(b"x")
            self.app.on_event("tool_result", {"name": "comfy_txt2img", "result": "saved out.png and secret.png"})
            return "done pic"
        if text == "share":
            ws = self.policy.workspace
            (ws / "a.png").write_bytes(b"\x89PNG fake")
            (ws / "clip.mp4").write_bytes(bytes(range(256)) * 4)
            (ws / "notes.docx").write_bytes(b"PK fake docx")
            (ws / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8")
            (ws / "logo.svg").write_text("<svg onload='alert(1)'/>", encoding="utf-8")
            (ws / "secret.png").write_bytes(b"x")
            self.app.on_event("tool_result", {"name": "share_file", "result":
                "Shared a.png\n[[shared:a.png|a cat]]\n[[shared:clip.mp4|]]\n[[shared:notes.docx|]]\n"
                "[[shared:page.html|]]\n[[shared:logo.svg|]]\n[[shared:secret.png|]]\n[[shared:../outside.txt|]]"})
            return "shared"
        self.app.on_event("tool_call", {"name": "wait", "args": '{"seconds": 1}'})
        self.app.on_event("token", {"text": "hello "})
        self.app.on_event("token", {"text": text})
        return "hello " + text

    def reset(self):
        self.reset_called = True


@pytest.fixture
def gui(tmp_path, monkeypatch):
    cfg = copy.deepcopy(load_config(ROOT / "config.yaml"))     # shared defaults only, never the user's personal config.local.yaml
    monkeypatch.setattr("agent.core.ROOT", tmp_path)       # settings the tests save must not touch the real config
    ws = tmp_path / "ws"
    ws.mkdir()
    app = GuiApp(cfg, make_agent=lambda a: FakeAgent(a, ws))
    srv, url = serve(app)
    base = url.split("/?")[0]
    h = {"X-Mochi-Token": app.token}
    app.start_agent()
    for _ in range(100):
        if app.agent and app.store:
            break
        time.sleep(0.02)
    yield app, base, h
    srv.shutdown()


def poll(base, h, since=0, until=None, tries=4):
    seen = []
    for _ in range(tries):
        evs = httpx.get(f"{base}/poll?since={since}", headers=h, timeout=30).json()["events"]
        for e in evs:
            since = e["id"]
            seen.append(e)
        if until and any(e["kind"] == until for e in seen):
            return seen
    return seen


def test_requires_token_and_local_host(gui):
    app, base, h = gui
    assert httpx.get(f"{base}/info").status_code == 403
    assert httpx.get(f"{base}/info", headers={"X-Mochi-Token": "nope"}).status_code == 403
    assert httpx.get(f"{base}/info", headers={**h, "Host": "evil.example"}).status_code == 403
    assert httpx.get(f"{base}/info", headers=h).json()["ready"] is True
    page = httpx.get(f"{base}/?t={app.token}").text
    assert app.token in page and "__TOKEN__" not in page


def test_chat_round_trip_streams_and_finishes(gui):
    app, base, h = gui
    assert httpx.post(f"{base}/send", headers=h, json={"text": "world"}).json()["status"] == "started"
    kinds = [e["kind"] for e in poll(base, h, until="idle")]
    for k in ("ready", "user", "busy", "tool_call", "token", "done", "idle"):
        assert k in kinds
    done = [e for e in poll(base, h, until="idle") if e["kind"] == "done"][0]
    assert done["answer"] == "hello world"


def test_approval_buttons_decide(gui):
    app, base, h = gui
    httpx.post(f"{base}/send", headers=h, json={"text": "ask"})
    evs = poll(base, h, until="approval")
    ap = [e for e in evs if e["kind"] == "approval"][0]
    assert ap["category"] == "write_outside"
    assert isinstance(ap["id"], int) and ap["aid"] != ap["id"]        # the event counter is never overwritten
    pending = list(app._approvals)[0]
    assert httpx.post(f"{base}/approve", headers=h, json={"id": pending, "answer": "maybe"}).json()["ok"] is False
    assert httpx.post(f"{base}/approve", headers=h, json={"id": pending, "answer": "y"}).json()["ok"] is True
    done = [e for e in poll(base, h, until="done") if e["kind"] == "done"][0]
    assert done["answer"] == "approval was y"


def test_stop_ends_a_slow_task_and_denies_pending_approval(gui):
    app, base, h = gui
    httpx.post(f"{base}/send", headers=h, json={"text": "slow"})
    time.sleep(0.2)
    assert httpx.post(f"{base}/send", headers=h, json={"text": "also this"}).json()["status"] == "queued"
    assert app.agent.inbox.get_nowait() == "also this"
    httpx.post(f"{base}/stop", headers=h, json={})
    done = [e for e in poll(base, h, until="done") if e["kind"] == "done"][0]
    assert done["stopped"] is True
    time.sleep(0.2)
    httpx.post(f"{base}/send", headers=h, json={"text": "ask"})
    poll(base, h, until="approval")
    httpx.post(f"{base}/stop", headers=h, json={})
    done = [e for e in poll(base, h, until="idle") if e["kind"] == "approval_done"]
    assert done and done[-1]["answer"] == "n"


def test_pictures_are_served_only_from_workspace_and_not_secret(gui):
    app, base, h = gui
    httpx.post(f"{base}/send", headers=h, json={"text": "pic"})
    evs = poll(base, h, until="idle")
    pics = [e["rel"] for e in evs if e["kind"] == "file"]
    assert pics == ["out.png"]
    assert httpx.get(f"{base}/file?p=out.png", headers=h).status_code == 200
    assert httpx.get(f"{base}/file?p=secret.png", headers=h).status_code == 404
    assert httpx.get(f"{base}/file?p=../ws.txt", headers=h).status_code == 403
    assert httpx.get(f"{base}/file?p=missing.txt", headers=h).status_code == 404


def test_reset_command_and_busy_guard(gui):
    app, base, h = gui
    assert httpx.post(f"{base}/send", headers=h, json={"text": "/reset"}).json()["status"] == "ok"
    assert app.agent.reset_called
    assert httpx.post(f"{base}/send", headers=h, json={"text": "  "}).json()["status"] == "empty"


def test_upload_then_send_with_files(gui):
    app, base, h = gui
    r = httpx.post(f"{base}/upload?name=my%20photo.png", headers=h, content=b"PNG data here")
    info = r.json()
    assert r.status_code == 200 and info["rel"] == "uploads/my photo.png" and info["image"] is True
    again = httpx.post(f"{base}/upload?name=my%20photo.png", headers=h, content=b"zzz").json()
    assert again["rel"] == "uploads/my photo (2).png"                       # never overwrites
    evil = httpx.post(f"{base}/upload?name=..%2F..%2Fevil.txt", headers=h, content=b"x").json()
    assert evil["rel"] == "uploads/evil.txt"                                # path tricks are flattened
    assert httpx.post(f"{base}/upload?name=a.txt", content=b"x").status_code == 403   # token required
    st = httpx.post(f"{base}/send", headers=h, json={"text": "", "files": [info["rel"], "../outside.txt"]}).json()
    assert st["status"] == "started"                                        # a file alone is a valid message
    evs = poll(base, h, until="done")
    user = [e for e in evs if e["kind"] == "user"][0]
    assert user["files"] == [{"name": "my photo.png", "rel": "uploads/my photo.png", "image": True,
                             "type": "image", "size": 13}]
    assert [e for e in evs if e["kind"] == "done"][0]["answer"] == "saw my photo.png"


def wait_idle(base, h, since):
    return poll(base, h, since=since, until="idle")


def test_chats_are_saved_listed_reopened_with_her_memory(gui):
    app, base, h = gui
    assert httpx.get(f"{base}/chats", headers=h).json() == {"chats": [], "current": None}
    httpx.post(f"{base}/send", headers=h, json={"text": "plan my trip to Pokhara"})
    wait_idle(base, h, 0)
    chats = httpx.get(f"{base}/chats", headers=h).json()
    assert len(chats["chats"]) == 1 and chats["chats"][0]["title"] == "plan my trip to Pokhara"
    first_id = chats["current"]
    assert first_id == chats["chats"][0]["id"]
    # a second, separate chat
    assert httpx.post(f"{base}/chat/new", headers=h, json={}).json()["status"] == "ok"
    assert app.agent.reset_called and app.transcript == []
    httpx.post(f"{base}/send", headers=h, json={"text": "something else"})
    wait_idle(base, h, 0)
    assert len(httpx.get(f"{base}/chats", headers=h).json()["chats"]) == 2
    # reopen the first: she gets her old messages back, the page gets the old transcript
    assert httpx.post(f"{base}/chat/open", headers=h, json={"id": first_id}).json()["status"] == "ok"
    texts = [m["content"] for m in app.agent.messages]
    assert "plan my trip to Pokhara" in texts and "something else" not in texts and app.agent.messages[0]["role"] == "system"
    st = httpx.get(f"{base}/state", headers=h).json()
    assert st["chat_id"] == first_id and any(i["t"] == "user" and i["text"] == "plan my trip to Pokhara" for i in st["transcript"])
    assert any(i["t"] == "bot" and i["text"] == "hello plan my trip to Pokhara" for i in st["transcript"])
    # continuing the old chat saves into the same file, not a new one
    httpx.post(f"{base}/send", headers=h, json={"text": "and hotels?"})
    wait_idle(base, h, 0)
    assert len(httpx.get(f"{base}/chats", headers=h).json()["chats"]) == 2
    assert "and hotels?" in [m["content"] for m in app.store.load(first_id)["messages"]]


def test_rename_delete_and_bad_ids(gui):
    app, base, h = gui
    httpx.post(f"{base}/send", headers=h, json={"text": "hello"})
    wait_idle(base, h, 0)
    cid = httpx.get(f"{base}/chats", headers=h).json()["current"]
    assert httpx.post(f"{base}/chat/rename", headers=h, json={"id": cid, "title": "  Trip   notes "}).json()["status"] == "ok"
    assert httpx.get(f"{base}/chats", headers=h).json()["chats"][0]["title"] == "Trip notes"
    for bad in ("../x", "", "a/b", "nope-nope-nope"):
        assert httpx.post(f"{base}/chat/open", headers=h, json={"id": bad}).json()["status"] == "not found"
        assert httpx.post(f"{base}/chat/delete", headers=h, json={"id": bad}).json()["status"] == "not found"
    assert httpx.post(f"{base}/chat/delete", headers=h, json={"id": cid}).json()["status"] == "ok"
    assert httpx.get(f"{base}/chats", headers=h).json() == {"chats": [], "current": None}
    assert app.transcript == [] and app.chat_id is None


def test_history_is_locked_while_she_works_and_images_are_not_saved(gui):
    app, base, h = gui
    httpx.post(f"{base}/send", headers=h, json={"text": "slow"})
    time.sleep(0.2)
    assert httpx.post(f"{base}/chat/new", headers=h, json={}).json()["status"] == "busy"
    httpx.post(f"{base}/stop", headers=h, json={})
    wait_idle(base, h, 0)
    from agent.history import clean_messages
    msgs = [{"role": "system", "content": "s"},
            {"role": "user", "content": [{"type": "text", "text": "[Attached image: a.png]"},
                                         {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]}]
    cleaned = clean_messages(msgs)
    assert len(cleaned) == 1 and "AAAA" not in str(cleaned) and "a.png" in cleaned[0]["content"]


def test_theme_is_validated_saved_and_applied_before_first_paint(gui, monkeypatch):
    app, base, h = gui
    saved = []
    import agent.gui as gmod
    monkeypatch.setattr(gmod, "save_local_setting", lambda sec, key, val: saved.append((sec, key, val)))
    assert "data-theme" not in httpx.get(f"{base}/?t={app.token}").text.split("<head>")[0]      # auto by default
    assert httpx.post(f"{base}/theme", headers=h, json={"name": "midnight"}).json()["status"] == "ok"
    assert saved == [("ui", "theme", "midnight")]
    assert httpx.post(f"{base}/theme", headers=h, json={"name": "<script>"}).json()["status"] == "unknown theme"
    assert saved == [("ui", "theme", "midnight")]                                               # junk is never stored
    assert httpx.get(f"{base}/state", headers=h).json()["theme"] == "midnight"
    assert '<html lang="en" data-theme="midnight">' in httpx.get(f"{base}/?t={app.token}").text


def _shared(gui):
    app, base, h = gui
    httpx.post(f"{base}/send", headers=h, json={"text": "share"})
    evs = poll(base, h, until="idle")
    return base, h, {e["rel"]: e for e in evs if e["kind"] == "file"}


def test_shared_files_show_in_chat_with_the_right_kind(gui):
    base, h, files = _shared(gui)
    assert files["a.png"]["type"] == "image" and files["a.png"]["caption"] == "a cat"
    assert files["clip.mp4"]["type"] == "video" and files["clip.mp4"]["size"] == 1024
    assert files["notes.docx"]["type"] == "doc" and files["page.html"]["type"] == "doc"
    assert "secret.png" not in files                      # credential-looking names are never shown
    assert not any(r.startswith("..") for r in files)     # nothing outside the workspace


def test_only_media_is_inline_everything_else_downloads(gui):
    base, h, _ = _shared(gui)
    png = httpx.get(f"{base}/file?p=a.png", headers=h)
    assert png.headers["content-type"] == "image/png" and "content-disposition" not in png.headers
    assert png.headers["content-security-policy"] == "sandbox"
    for name in ("page.html", "logo.svg", "notes.docx"):      # could run as a page: forced to download
        r = httpx.get(f"{base}/file?p={name}", headers=h)
        assert r.headers["content-type"] == "application/octet-stream", name
        assert r.headers["content-disposition"].startswith("attachment"), name
    forced = httpx.get(f"{base}/file?p=a.png&dl=1", headers=h)
    assert forced.headers["content-disposition"].startswith("attachment")


def test_video_supports_range_requests_for_seeking(gui):
    base, h, _ = _shared(gui)
    whole = httpx.get(f"{base}/file?p=clip.mp4", headers=h)
    assert whole.status_code == 200 and whole.headers["content-type"] == "video/mp4"
    assert whole.headers["accept-ranges"] == "bytes" and len(whole.content) == 1024
    part = httpx.get(f"{base}/file?p=clip.mp4", headers={**h, "Range": "bytes=2-5"})
    assert part.status_code == 206 and part.content == bytes([2, 3, 4, 5])
    assert part.headers["content-range"] == "bytes 2-5/1024"
    tail = httpx.get(f"{base}/file?p=clip.mp4", headers={**h, "Range": "bytes=-3"})
    assert tail.status_code == 206 and tail.content == bytes([253, 254, 255])
    assert httpx.get(f"{base}/file?p=clip.mp4", headers={**h, "Range": "bytes=5000-"}).status_code == 416


def test_avatar_serves_each_mood_and_never_a_path(gui):
    from agent.gui import MOODS
    app, base, h = gui
    for mood in MOODS:
        for size in ("small", "big"):
            r = httpx.get(f"{base}/avatar.png?mood={mood}&size={size}", headers=h)
            assert r.status_code == 200 and r.headers["content-type"] in ("image/webp", "image/png") and r.content, (mood, size)
    small = httpx.get(f"{base}/avatar.png?mood=happy&size=small", headers=h).content
    big = httpx.get(f"{base}/avatar.png?mood=happy&size=big", headers=h).content
    assert len(big) > len(small)
    odd = httpx.get(f"{base}/avatar.png?mood=../../config&size=big", headers=h)      # unknown mood -> plain neutral
    assert odd.status_code == 200 and odd.content == httpx.get(f"{base}/avatar.png?mood=neutral&size=big", headers=h).content
    assert httpx.get(f"{base}/avatar.png?mood=happy").status_code == 403           # still needs the token


def test_avatar_videos_loop_files_are_served_with_ranges(gui):
    from agent.gui import MOODS
    app, base, h = gui
    have = app.avatar_videos()
    assert set(have) <= set(MOODS)
    page = httpx.get(f"{base}/?t={app.token}").text
    assert "__VIDEOS__" not in page and f"const VIDS={json.dumps(have)};" in page
    for mood in have:
        for size in ("small", "big"):
            r = httpx.get(f"{base}/avatar.webm?mood={mood}&size={size}", headers=h)
            assert r.status_code == 200 and r.headers["content-type"] == "video/webm" and r.content[:4] == b"\x1a\x45\xdf\xa3"
    if have:
        part = httpx.get(f"{base}/avatar.webm?mood={have[0]}&size=big", headers={**h, "Range": "bytes=0-9"})
        assert part.status_code == 206 and len(part.content) == 10
        odd = httpx.get(f"{base}/avatar.webm?mood=../../x&size=big", headers=h)       # unknown mood -> neutral, never a path
        assert odd.status_code in (200, 404)
    assert httpx.get(f"{base}/avatar.webm?mood=happy").status_code == 403                # token required


def test_the_window_shows_which_version_is_running(gui):
    from agent import version
    app, base, h = gui
    page = httpx.get(f"{base}/?t={app.token}").text
    assert "__VERSION__" not in page and "__VERSIONDETAIL__" not in page
    assert f'id="ver" title="{version.detail()}">{version.short()}</small>' in page.replace("&#x27;", "'")
    info = httpx.get(f"{base}/info", headers=h).json()
    assert info["version"] == version.short() and info["version_detail"] == version.detail()


def test_the_internal_file_marker_is_hidden_from_her_visible_text():
    html = (Path(__file__).parent.parent / "agent" / "web" / "index.html").read_text(encoding="utf-8")
    assert r"\[\[shared:" in html.split("function md(src){")[1][:400]


# ---------------------------------------------------------------- connection that survives restarts
def _bare_app(tmp_path):
    cfg = copy.deepcopy(load_config(ROOT / "config.yaml"))
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return GuiApp(cfg, make_agent=lambda a: FakeAgent(a, ws))


def test_poll_and_health_carry_an_epoch_and_health_needs_no_token(gui):
    app, base, h = gui
    assert httpx.get(f"{base}/health").json() == {"ok": True, "app": "mochi", "epoch": app.epoch}
    assert httpx.get(f"{base}/health", headers={"Host": "evil.example"}).status_code == 403
    assert httpx.get(f"{base}/poll?since=0", headers=h).json()["epoch"] == app.epoch


def test_localhost_name_is_accepted_but_other_names_are_not(gui):
    app, base, h = gui
    port = base.rsplit(":", 1)[1]
    assert httpx.get(f"{base}/info", headers={**h, "Host": f"localhost:{port}"}).status_code == 200
    for bad in ("localhost", f"evil.example:{port}", f"localhost.evil.example:{port}", f"127.0.0.1.evil.example:{port}"):
        assert httpx.get(f"{base}/info", headers={**h, "Host": bad}).status_code == 403, bad


def test_restart_keeps_the_same_address_and_token_so_open_tabs_reconnect(tmp_path):
    import os
    import stat
    sess = tmp_path / "logs" / "gui-session.json"
    app1 = _bare_app(tmp_path)
    srv1, url1 = serve(app1, sess)
    srv1.shutdown()
    srv1.server_close()
    assert stat.S_IMODE(sess.stat().st_mode) == 0o600 if os.name == "posix" else True
    app2 = _bare_app(tmp_path)                                # a brand new process: new GuiApp, new epoch
    srv2, url2 = serve(app2, sess)
    try:
        assert url2 == url1 and app2.token == app1.token and app2.epoch != app1.epoch
        r = httpx.get(url2.split("/?")[0] + "/health").json()
        assert r["epoch"] == app2.epoch                        # the open page sees a new epoch and reloads itself
        assert httpx.get(url1.split("/?")[0] + "/info", headers={"X-Mochi-Token": app1.token}).status_code == 200
    finally:
        srv2.shutdown()
        srv2.server_close()


def test_a_second_launch_finds_the_running_server_and_a_dead_one_is_not_found(tmp_path):
    from agent.gui import running_mochi
    sess = tmp_path / "gui-session.json"
    assert running_mochi(sess) == "" and running_mochi(None) == ""
    app = _bare_app(tmp_path)
    srv, url = serve(app, sess)
    try:
        assert running_mochi(sess) == url
    finally:
        srv.shutdown()
        srv.server_close()
    assert running_mochi(sess) == ""                           # nothing answers any more: start a new one


def test_taken_port_and_a_broken_session_file_fall_back_cleanly(tmp_path):
    import socket
    sess = tmp_path / "gui-session.json"
    sess.write_text("{not json", encoding="utf-8")
    app = _bare_app(tmp_path)
    srv, url = serve(app, sess)                                # garbage file is ignored
    srv.shutdown()
    srv.server_close()
    port = int(url.split(":")[2].split("/")[0])
    busy = socket.socket()
    busy.bind(("127.0.0.1", port))
    busy.listen(1)
    try:
        app2 = _bare_app(tmp_path)
        srv2, url2 = serve(app2, sess)                         # the saved port is in use: another free port, same token
        try:
            assert url2 != url and app2.token == app.token
            assert json.loads(sess.read_text())["port"] == int(url2.split(":")[2].split("/")[0])
        finally:
            srv2.shutdown()
            srv2.server_close()
    finally:
        busy.close()


def test_the_page_loop_tells_a_stale_tab_from_a_down_server():
    page = (ROOT / "agent" / "web" / "index.html").read_text(encoding="utf-8")
    for needle in ("resp.status===403", "older Mochi session", "Reconnecting to her", "r.epoch!==srvEpoch", "location.reload()",
                   "AbortController", 'addEventListener("online"', "visibilitychange"):
        assert needle in page, needle
    assert "Lost connection" not in page


def test_the_page_script_declares_every_top_level_name_once():
    """A name declared twice (let/const/function) is a SyntaxError that kills the whole page script silently: nothing is
    drawn, nothing polls. This is cheap to check and was hit once when a new variable reused the name of a function."""
    import collections
    import re
    page = (ROOT / "agent" / "web" / "index.html").read_text(encoding="utf-8")
    js = re.findall(r"<script>(.*?)</script>", page, re.S)[-1]
    names = collections.Counter(m.group(1) for m in re.finditer(r"^(?:async\s+)?(?:let|const|var|function)\s+([A-Za-z_$][\w$]*)", js, re.M))
    for m in re.finditer(r"^(?:let|const|var)\s+([^;\n]+?);", js, re.M):               # let a=1, b=2;
        for part in re.split(r",(?![^()\[\]]*[)\]])", m.group(1))[1:]:
            names[part.split("=")[0].strip()] += 1
    assert [n for n, c in names.items() if c > 1] == []


# ---------------------------------------------------------------- pet mode can be switched off for good
def test_pet_switch_off_and_on_is_saved_and_reported(gui):
    app, base, h = gui
    assert httpx.get(f"{base}/state", headers=h).json()["pet"] is True            # on by default
    r = httpx.post(f"{base}/pet", headers=h, json={"cmd": "off"}).json()
    assert r == {"status": "ok", "pet": False} and app.pet_enabled() is False
    assert httpx.get(f"{base}/state", headers=h).json()["pet"] is False
    from agent import core
    saved = core.ROOT / "config.local.yaml"                                       # the fixture moved core.ROOT to a temp folder
    assert saved.parent != ROOT                                                   # never the user's real config.local.yaml
    assert "enabled: false" in saved.read_text(encoding="utf-8") and "pet:" in saved.read_text(encoding="utf-8")
    shown = httpx.post(f"{base}/pet", headers=h, json={"cmd": "show"}).json()
    assert "switched off" in shown["status"] and shown["pet"] is False            # the show button is refused while off
    back = httpx.post(f"{base}/pet", headers=h, json={"cmd": "on"}).json()
    assert back["pet"] is True and back["status"].startswith("ok") and "enabled: true" in saved.read_text(encoding="utf-8")


def test_switching_the_pet_off_hides_a_running_pet(gui):
    app, base, h = gui
    calls = []
    app.pet_hook = calls.append
    httpx.post(f"{base}/pet", headers=h, json={"cmd": "show"})
    httpx.post(f"{base}/pet", headers=h, json={"cmd": "off"})
    assert calls == ["show", "hide"]
    assert httpx.post(f"{base}/pet", headers=h, json={"cmd": "on"}).json()["status"] == "ok"   # a running pet can simply come back


def test_the_pet_code_is_not_even_loaded_when_pet_mode_is_off(monkeypatch, capsys):
    import sys
    from agent.gui import load_pet
    fake = SimpleNamespace(run=lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "pet", SimpleNamespace(mochi_pet=fake))
    monkeypatch.setitem(sys.modules, "pet.mochi_pet", fake)
    assert load_pet({"pet": {"enabled": True}}, False) is fake and load_pet({}, True) is fake      # default is on
    monkeypatch.delitem(sys.modules, "pet.mochi_pet")
    monkeypatch.delitem(sys.modules, "pet")
    monkeypatch.setattr("builtins.__import__", _forbid_pet_import(__import__))
    assert load_pet({"pet": {"enabled": False}}, False) is None
    assert capsys.readouterr().out == ""                                                              # quiet unless --pet was given
    assert load_pet({"pet": {"enabled": False}}, True) is None
    assert "switched off" in capsys.readouterr().out


def _forbid_pet_import(real):
    def guard(name, *a, **k):
        if name == "pet" or name.startswith("pet."):
            raise AssertionError("the pet code was imported although pet mode is off")
        return real(name, *a, **k)
    return guard


def test_the_page_has_a_pet_switch_that_hides_the_pet_button():
    page = (ROOT / "agent" / "web" / "index.html").read_text(encoding="utf-8")
    for needle in ('id="petswitch"', "showPetSwitch(st.pet!==false)", 'cmd:petOn?"off":"on"', 'style.display=on?"":"none"'):
        assert needle in page, needle
