"""Light methods: no local speech model and no video re-encoding, so the app runs on a small computer or server.

The transcript comes from the video's own captions (links) or from Gemini listening to the audio; the clips are cut
without re-encoding ("copy") or re-encoded once with the cheapest settings ("lite"). See render.py."""
import json
import os
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from .transcribe import Segment, Word

LIGHT = ("copy", "lite")
CHUNK_SECONDS = 480  # audio sent to Gemini in parts of 8 minutes (small requests, steady timestamps)

AUDIO_PROMPT = """Transcribe the speech in this audio exactly as it is spoken, in the language spoken (do not translate).
Return ONLY a JSON array. Each item: {"start": <seconds from the start of THIS audio, a number>, "end": <seconds, a number>, "text": "<the words>"}.
Each item is one sentence or phrase of 2 to 12 seconds. Items are in order and do not overlap. Skip music and silence. Add no comments."""


def is_light(quality):
    return quality in LIGHT


# ---------- words with estimated timing ----------
def spread_words(text, start, end):
    """Words of `text` spread over [start, end] in proportion to their length (the sources give no word times)."""
    tokens = text.split()
    if not tokens:
        return []
    total = sum(len(t) + 1 for t in tokens)
    span, t, words = max(end - start, 0.3), start, []
    for tok in tokens:
        d = span * (len(tok) + 1) / total
        words.append(Word(round(t, 3), round(t + d, 3), tok))
        t += d
    return words


def _segment(start, end, text, words=None):
    end = max(end, start + 0.3)
    return Segment(round(start, 3), round(end, 3), text, words or spread_words(text, start, end))


# ---------- the video's own captions (YouTube json3) ----------
def parse_json3(data):
    """Segments from YouTube's json3 caption format. Automatic captions carry the time of every word."""
    segs = []
    for ev in (data or {}).get("events") or []:
        parts = ev.get("segs") or []
        if not parts or "tStartMs" not in ev:
            continue
        start = ev["tStartMs"] / 1000
        end = start + (ev.get("dDurationMs") or 0) / 1000
        text = " ".join("".join(p.get("utf8", "") for p in parts).split())
        if not text:
            continue
        timed = [(start + p.get("tOffsetMs", 0) / 1000, " ".join(p.get("utf8", "").split())) for p in parts]
        timed = [(t, w) for t, w in timed if w]
        words = None
        if len(timed) > 1 and any("tOffsetMs" in p for p in parts[1:]):
            words = [Word(round(t, 3), round(timed[i + 1][0] if i + 1 < len(timed) else max(end, t + 0.3), 3), w)
                     for i, (t, w) in enumerate(timed)]
        segs.append(_segment(start, end, text, words))
    segs.sort(key=lambda s: s.start)
    for cur, nxt in zip(segs, segs[1:]):  # rolling captions overlap: end a line where the next one starts
        if cur.end > nxt.start and nxt.start > cur.start + 0.2:
            cur.end = round(nxt.start, 3)
            for w in cur.words:
                w.end = min(w.end, cur.end)
                w.start = min(w.start, w.end)
    return segs


def pick_caption_url(info):
    """The json3 caption file of the video's own language (manual captions first, then automatic ones)."""
    lang = (info.get("language") or "").split("-")[0]
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    auto = info.get("automatic_captions") or {}
    order = []
    if lang:
        order += [manual.get(lang), auto.get(f"{lang}-orig"), auto.get(lang)]
    order += [v for k, v in auto.items() if k.endswith("-orig")]
    order += list(manual.values())[:1]
    order.append(auto.get("en"))
    for formats in order:
        for f in formats or []:
            if f.get("ext") == "json3" and f.get("url"):
                return f["url"]
    return None


def youtube_segments(url):
    """Captions of a video link as segments, or [] when there are none (or they cannot be fetched)."""
    try:
        import yt_dlp  # lazy import
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        cap = pick_caption_url(info or {})
        if not cap:
            return []
        req = urllib.request.Request(cap, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return parse_json3(json.load(r))
    except Exception:
        return []


# ---------- Gemini listens to the audio ----------
def _seconds(v):
    """35.2, '35.2' or '1:05' / '00:01:05.5' -> seconds."""
    if isinstance(v, (int, float)):
        return float(v)
    parts = [float(x) for x in str(v).strip().split(":")]
    out = 0.0
    for p in parts:
        out = out * 60 + p
    return out


def parse_audio_json(text, offset=0.0):
    from .select import _clean_json
    data = json.loads(_clean_json(text))
    if isinstance(data, dict):
        data = data.get("segments") or data.get("transcript") or []
    segs = []
    for item in data:
        try:
            start = _seconds(item["start"])
            end = _seconds(item.get("end", start + 3))
            words = " ".join(str(item["text"]).split())
        except (KeyError, TypeError, ValueError):
            continue
        if words:
            segs.append(_segment(start + offset, end + offset, words))
    return segs


def _audio_chunks(src, tmp):
    """The audio as small mono files of CHUNK_SECONDS each, with their mime type."""
    for codec, ext, mime in ((["-c:a", "libmp3lame", "-b:a", "32k"], "mp3", "audio/mpeg"),
                             (["-c:a", "pcm_s16le"], "wav", "audio/wav")):
        for old in Path(tmp).glob("chunk*"):
            old.unlink(missing_ok=True)
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", *codec,
                            "-f", "segment", "-segment_time", str(CHUNK_SECONDS), "-reset_timestamps", "1",
                            str(Path(tmp) / f"chunk%03d.{ext}")], capture_output=True, text=True)
        files = sorted(Path(tmp).glob(f"chunk*.{ext}"))
        if r.returncode == 0 and files:
            return files, mime
    raise RuntimeError("Could not read the audio of this video.")


def gemini_segments(src, report, model=None):
    """Transcribe with Gemini (needs GEMINI_API_KEY, which picking the moments needs anyway). Timestamps are
    less exact than Whisper's, and the words inside a line are spread evenly."""
    from google.genai import types  # lazy import
    from .select import _ask

    segs = []
    with tempfile.TemporaryDirectory() as tmp:
        files, mime = _audio_chunks(src, tmp)
        for i, f in enumerate(files):
            report("transcribe", 0.10 + 0.50 * i / len(files), f"Transcribing with Gemini: part {i + 1} of {len(files)}")
            part = types.Part.from_bytes(data=f.read_bytes(), mime_type=mime)
            segs += parse_audio_json(_ask([part, AUDIO_PROMPT], model), offset=i * CHUNK_SECONDS)
    return segs


def light_segments(spec, src, report):
    """Transcript for the light methods: the video's own captions if it has them, otherwise Gemini."""
    if spec["source_type"] == "link":
        report("transcribe", 0.10, "Reading the video's captions")
        segs = youtube_segments(spec["source"])
        if len(segs) >= 3:
            report("transcribe", 0.60, "Using the video's captions")
            return segs
    return gemini_segments(src, report, model=spec.get("model"))
