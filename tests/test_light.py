"""Light methods: no Whisper, no re-encoding ("copy") or the cheapest re-encode ("lite")."""
import json
import subprocess
import sys
import textwrap

import pytest

from clipper import lite
from clipper import transcribe as tr
from clipper.render import render_clip
from conftest import spec, wait_clip, wait_for

CLIP = {"start": 1.0, "end": 6.0, "title": "First moment"}


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,width,height:format=duration", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    d = json.loads(out)
    return d["streams"][0]["codec_name"], d["streams"][0]["width"], d["streams"][0]["height"], float(d["format"]["duration"])


# ---------- the video's own captions ----------
def test_automatic_captions_keep_the_time_of_every_word_and_overlaps_are_trimmed():
    data = {"events": [
        {"tStartMs": 1000, "dDurationMs": 3000, "segs": [{"utf8": "hello"}, {"utf8": " big", "tOffsetMs": 500},
                                                         {"utf8": " world", "tOffsetMs": 1200}]},
        {"tStartMs": 2500, "dDurationMs": 2000, "segs": [{"utf8": "second line here"}]},
        {"tStartMs": 9000, "segs": [{"utf8": "\n"}]},  # empty line: ignored
    ]}
    first, second = lite.parse_json3(data)
    assert [(w.text, w.start) for w in first.words] == [("hello", 1.0), ("big", 1.5), ("world", 2.2)]
    assert first.end == 2.5 and first.words[-1].end <= 2.5, "the line ends where the next one starts"
    assert second.text == "second line here" and second.start == 2.5
    assert second.words[0].start == 2.5 and second.words[-1].end == pytest.approx(4.5)


def test_caption_language_choice():
    en = [{"ext": "vtt", "url": "x"}, {"ext": "json3", "url": "https://c/en"}]
    hi = [{"ext": "json3", "url": "https://c/hi-orig"}]
    info = {"language": "hi", "subtitles": {"live_chat": [{"ext": "json3", "url": "https://c/chat"}]},
            "automatic_captions": {"en": en, "hi-orig": hi}}
    assert lite.pick_caption_url(info) == "https://c/hi-orig"
    assert lite.pick_caption_url({"automatic_captions": {"en": en}}) == "https://c/en"
    assert lite.pick_caption_url({"subtitles": {"fr": [{"ext": "json3", "url": "https://c/fr"}]}}) == "https://c/fr"
    assert lite.pick_caption_url({"subtitles": {"live_chat": en}}) is None
    assert lite.pick_caption_url({}) is None


# ---------- Gemini listens to the audio ----------
def test_audio_transcript_json_is_read_leniently():
    text = '```json\n[{"start": "0:05", "end": "0:09.5", "text": "hi there"}, {"start": 12, "text": " "}, {"oops": 1},' \
           ' {"start": 20, "end": 24, "text": "bye now"}]\n```'
    a, b = lite.parse_audio_json(text, offset=480)
    assert (a.start, a.end, a.text) == (485.0, 489.5, "hi there")
    assert [w.text for w in a.words] == ["hi", "there"] and a.words[0].start == 485.0
    assert b.start == 500.0
    assert [s.text for s in lite.parse_audio_json('{"segments": [{"start": 1, "end": 2, "text": "x"}]}')] == ["x"]
    with pytest.raises(ValueError):
        lite.parse_audio_json("not json at all")


def test_gemini_transcription_sends_the_audio_in_parts_and_shifts_their_times(video, monkeypatch):
    monkeypatch.setattr(lite, "CHUNK_SECONDS", 5)
    sent = []

    def fake_ask(contents, model=None):
        sent.append((len(contents), model))
        return json.dumps([{"start": 1, "end": 3, "text": f"part {len(sent)}"}])

    monkeypatch.setattr("clipper.select._ask", fake_ask)
    progress = []
    segs = lite.gemini_segments(video, lambda *a, **k: progress.append(a), model="m1")
    assert len(sent) == 3 and all(n == 2 and m == "m1" for n, m in sent), "14 s of audio = 3 parts of 5 s"
    assert [s.start for s in segs] == [1.0, 6.0, 11.0] and [s.text for s in segs] == ["part 1", "part 2", "part 3"]
    assert progress and progress[-1][0] == "transcribe"


def test_links_use_captions_and_only_ask_gemini_when_there_are_none(video, monkeypatch):
    caps = [tr.Segment(i, i + 2, f"line {i}", []) for i in range(0, 10, 3)]
    monkeypatch.setattr(lite, "youtube_segments", lambda url: caps)
    monkeypatch.setattr(lite, "gemini_segments", lambda *a, **k: pytest.fail("captions exist, no need for Gemini"))
    spec_link = {"source_type": "link", "source": "https://youtu.be/x"}
    assert lite.light_segments(spec_link, video, lambda *a, **k: None) == caps

    monkeypatch.setattr(lite, "youtube_segments", lambda url: [])
    monkeypatch.setattr(lite, "gemini_segments", lambda src, report, model=None: ["from gemini"])
    assert lite.light_segments(spec_link, video, lambda *a, **k: None) == ["from gemini"]
    assert lite.light_segments({"source_type": "path", "source": str(video)}, video, lambda *a, **k: None) == ["from gemini"]


# ---------- the two ways of cutting ----------
def test_copy_cut_does_not_re_encode(video, tmp_path):
    out = render_clip(video, CLIP, [], tmp_path / "clips", 1, quality="copy")
    codec, w, h, dur = probe(out)
    assert (codec, w, h) == ("h264", 320, 180), "the original picture, not scaled to vertical"
    assert dur >= 5.0 - 0.1, "never shorter than asked (it may start earlier, at a keyframe)"
    assert dur <= 6.0 + 0.3, "and ends where it should"
    assert sorted(p.name for p in (tmp_path / "clips").iterdir()) == ["01-first-moment.mp4"]


def test_a_failed_cut_keeps_the_existing_clip(tmp_path):
    out_dir = tmp_path / "clips"
    out_dir.mkdir()
    (out_dir / "01-first-moment.mp4").write_bytes(b"good clip")
    with pytest.raises(RuntimeError):
        render_clip(tmp_path / "missing.mp4", CLIP, [], out_dir, 1, quality="copy")
    assert (out_dir / "01-first-moment.mp4").read_bytes() == b"good clip"
    assert [p.name for p in out_dir.iterdir()] == ["01-first-moment.mp4"]


def test_lite_is_vertical_and_never_looks_for_faces(video, tmp_path, monkeypatch):
    monkeypatch.setattr("clipper.render.face_center", lambda *a, **k: pytest.fail("lite must not search for faces"))
    out = render_clip(video, CLIP, [], tmp_path / "clips", 1, crop="face", captions=False, quality="lite")
    _, w, h, dur = probe(out)
    assert (w, h) == (720, 1280) and dur == pytest.approx(5.0, abs=0.3)


# ---------- a whole job ----------
@pytest.mark.parametrize("method", ["copy", "lite"])
def test_light_job_never_runs_whisper_and_edits_use_the_same_method(client, video, stubs, monkeypatch, method):
    words = [tr.Word(i * 0.5, i * 0.5 + 0.4, f"w{i}") for i in range(26)]
    monkeypatch.setattr(lite, "light_segments", lambda sp, src, report: [tr.Segment(0, 13, "all", words)])
    monkeypatch.setattr("clipper.transcribe.transcribe", lambda *a, **k: pytest.fail("Whisper must not run"))

    jid = client.post("/api/jobs", json=spec(video, quality=method)).json()["id"]
    job = wait_for(client, jid)[0]
    assert job["status"] == "done" and [c["quality"] for c in job["clips"]] == [method, method]

    client.post(f"/api/jobs/{jid}/clips/c1/edit", json={"mode": "preview", "start": 2.0, "end": 8.0, "crop": "center",
                                                         "style": "classic", "captions": False})
    clip = wait_clip(client, jid, "c1", "edit", ("idle", "error"))
    assert clip["edit"]["state"] == "idle" and clip["preview"]["file"] == "preview-01.mp4"


def test_light_mode_runs_without_whisper_or_opencv_installed(tmp_path, video):
    """A small server may not install the heavy packages: block them and run a whole light job."""
    script = textwrap.dedent(f"""
        import sys
        sys.modules["faster_whisper"] = None   # importing either one now raises ImportError
        sys.modules["cv2"] = None
        sys.path.insert(0, r"{__file__.rsplit('tests', 1)[0]}")
        from server.main import create_app
        create_app(r"{tmp_path}/data")   # the whole server starts without them too
        from clipper import lite, pipeline
        from clipper import transcribe as tr
        words = [tr.Word(i * 0.5, i * 0.5 + 0.4, f"w{{i}}") for i in range(26)]
        lite.light_segments = lambda sp, src, report: [tr.Segment(0, 13, "all", words)]
        pipeline.pick_clips = lambda s, n, a, b, model=None: [{{"start": 1.0, "end": 6.0, "title": "T", "score": 1, "reason": ""}}]
        spec = dict(source_type="path", source=r"{video}", clips=1, min_len=5, max_len=10, whisper="small", device="auto",
                    compute_type="int8", crop="face", quality="LITE", captions=True, style="classic", model=None)
        for q in ("copy", "lite"):
            spec["quality"] = q
            r = pipeline.process(spec, r"{tmp_path}/out_" + q, r"{tmp_path}/cache", lambda *a, **k: None)
            assert r["clips"][0]["file"].endswith(".mp4"), r
        print("OK")
    """)
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout + r.stderr
