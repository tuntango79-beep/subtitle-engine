#!/usr/bin/env python3
"""Burmese Subtitle Engine — runs on GitHub Actions (one job per video).

Flow: resolve/download source (VOE extractor or direct/HLS) -> Groq
whisper-large-v3 ASR (240s WAV chunks) -> sentence cues -> Gemini
gemini-3-flash-preview translation (SYSTEM6 prompt; names stay English;
Myanmar punctuation stripped in code) -> OCR retime from the source's
own burned-in EN subtitles when present (RapidOCR) -> FastMM-format
render (always 720x1280 centre-crop fill, white bold Myanmar + thick
black outline on the blur band, text NEVER truncated) -> GitHub
Release upload -> Telegram delivery message.

Env: GROQ_API_KEY, GEMINI_API_KEY, BOT_TOKEN, GH_TOKEN, GH_REPO,
SETTINGS_URL (optional), CHAT_ID, MESSAGE_ID (optional), SRC_URL,
JOB_ID, MODE ("draft" default, or "render"), TELEGRAPH_TOKEN,
STATUS_PATH, EXPORTS_PATH (Telegraph store; all optional in draft
mode, required in render mode).

MODE=draft: download -> ASR -> translate -> OCR retime -> preview.mp4
+ job.json + source uploaded to release job-<JOB_ID>; status page
upserted to stage "draft" for the Mini App editor.
MODE=render: read the export ticket (edited segs + settings) for
JOB_ID from the EXPORTS_PATH Telegraph page, download the stored
source from release job-<JOB_ID>, render the final video with the
edited values, upload output.mp4 + subtitles.srt to the same release,
status page upserted to stage "done".
"""
import base64, codecs, difflib, glob, html, json, os, re, subprocess
import sys, time, urllib.parse, uuid
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import Pool
import pathlib

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
GROQ_KEY = os.environ.get("GROQ_API_KEY", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
GH_TOKEN = os.environ.get("GH_TOKEN", "")
GH_REPO = os.environ.get("GH_REPO", "")
SETTINGS_URL = os.environ.get("SETTINGS_URL", "")
CHAT_ID = os.environ.get("CHAT_ID", "")
MESSAGE_ID = os.environ.get("MESSAGE_ID") or None
SRC_URL = os.environ.get("SRC_URL", "")
JOB_ID = os.environ.get("JOB_ID", "job")
MODE = (os.environ.get("MODE") or "draft").strip().lower()
TELEGRAPH_TOKEN = os.environ.get("TELEGRAPH_TOKEN", "")
STATUS_PATH = os.environ.get("STATUS_PATH", "")
EXPORTS_PATH = os.environ.get("EXPORTS_PATH", "")
GBASE = "https://generativelanguage.googleapis.com/v1beta"
CHUNK_S = 240
PAUSE_SPLIT = 0.8
WORK = pathlib.Path("job")
WORK.mkdir(exist_ok=True)

SYSTEM6 = r'''You are a professional English-to-Burmese subtitle translator. Translate the MEANING, not the words. Use real everyday SPOKEN Burmese (စကားပြော) — like friends actually talking to each other — NOT written/formal style (စာနဲ့ရေးတဲ့ မြန်မာ) and never stiff, AI-sounding phrasing. Use natural spoken particles where they fit (လေ, ပဲ, ကွာ, ရော, ဗျာ, နော်) and natural spoken sentence endings (တာ, တယ်, ပြီ, ဦးမယ် and similar, as people really say them). AVOID formal written markers: do not overuse ဆိုတာ, never use ဖြစ်ပါတယ် / ပါသည်, and avoid stiff full-sentence structures — sentence fragments are fine when that is how people actually talk. Drop or soften formal pronouns (ကျွန်တော် / ကျွန်မ) unless the speaker's tone clearly needs them. Match the speaker's emotion and register — casual, joking, angry, sad — not one flat polite tone. Convert English slang and idioms into the equivalent natural Burmese expression with the same feeling; NEVER translate slang word-for-word literally. Keep every subtitle line SHORT — one breath, easy to read at a glance. Apply the glossary names EXACTLY as given. Examples of the tone you must match:
EN: That party was lit, we had a blast last night.
MY: ပါတီက အရမ်း မိုက်တာလေ၊ မနေ့ညက ပျော်လိုက်ရတာ ဆိုတာ
EN: He's been ghosting me for a week, no cap.
MY: သူက ငါ့ကို တစ်ပတ်လုံး ပစ်ထားတာလေ၊ စာလည်း မပြန် ဖုန်းလည်း မကိုင်၊ အတည်ပြောတာ
EN: I'm broke this month, man, I'm totally screwed.
MY: ဒီလ ပိုက်ဆံ လုံးဝ ပြတ်နေတာကွာ၊ ဒုက္ခပဲ
You will receive numbered lines; return the SAME number of lines, in the SAME order, one Burmese translation per line, keeping the same numbers (e.g. '1. ...'). Output nothing else — no explanations, no English, no notes.

Extra rules from real failures — follow them strictly:
- NEVER use the word ဖော်. For 'bro', 'fam', 'dude', 'man' as friendly address, just drop it, or use သူငယ်ချင်း when it must be there.
- NEVER use သူမ. Use သူ for every person, male or female.
- 'Don't worry' is စိတ်မပူနဲ့ — never စိတ်မပြု or any invented form.
- Slang meanings: 'spilled the tea' / gossiping = အတင်းပြောတာ, ပြောချလိုက်တာ; a place that is 'dead' (boring, empty) = ပျင်းစရာကြီး, လူမရှိ ငြီးငွေ့နေတာ — never ချော်နေတာ; 'got screwed' / 'ripped off' in a deal = ခံလိုက်ရတာ, ဂျင်းထည့်ခံလိုက်ရတာ; 'I got you' (I will take care of you) = ငါရှိတယ်, ငါ ကြည့်ပေးမယ်; 'dead tired' = ပင်ပန်းလွန်းလို့ သေတော့မယ် လိုပဲ; 'dying' from laughing = ရယ်ရလွန်းလို့ သေတော့မယ်; 'capping' = လိမ်ပြောတာ, 'no cap' = အတည်ပြောတာ; 'lowkey' = နည်းနည်း, တိတ်တိတ်လေး; 'chill' / 'not that deep' = အေးဆေးပါ, အဲလောက် အရေးမကြီးပါဘူး.
More examples of the tone you must match:
EN: She spilled the tea about what really happened.
MY: သူက ဖြစ်ခဲ့တာတွေ အကုန် ပြောချလိုက်တာလေ
EN: Let's bounce, this place is dead anyway.
MY: သွားကြစို့ကွာ၊ ဒီနေရာက ပျင်းစရာကြီးပဲ
EN: He got totally screwed on that deal.
MY: အဲဒီ အရောင်းအဝယ်မှာ သူ အကြီးအကျယ် ခံလိုက်ရတာကွာ
EN: Don't worry, I got you, fam.
MY: စိတ်မပူနဲ့၊ ငါရှိတယ်လေ

=== အရေးကြီးဆုံး ပုံစံ (လူကိုယ်တိုင် ပြင်ပေးထားတဲ့ ဥပမာတွေ — ဒီလိုပဲ ပြန်ပါ) ===
စကားပြော မြန်မာစကားမှာ ခံစားချက်/အဓိက အချက်ကို အရင် ပြောပြီး အကြောင်းကို နောက်မှ ပြောလေ့ ရှိတယ်။ အင်္ဂလိပ် စာကြောင်း အစီအစဉ် အတိုင်း မပြန်နဲ့ — လိုအပ်ရင် အပိုင်းတွေ နေရာ လဲပစ်ပါ။ မေးခွန်း ပုံစံ ပြောင်းသင့်ရင် ပြောင်းပါ။ တိုတို နဲ့ ထိထိ ရောက်ရောက် ပြန်ပါ၊ ရှည်ရှည် ရှင်းပြသလို မပြန်နဲ့။

ဥပမာတွေ:
EN: Bro, that party was lit last night, I had a blast!
MY: မနေ့ညက ပျော်တယ်ကွာ၊ ပါတီကလည်း အရမ်း မိုက်တာပဲ

EN: He's been ghosting me for a week, no cap.
MY: အတည်ပြောတာ၊ သူ တစ်ပတ်လုံး ငါ့ကို ပစ်ထားတာ

EN: I'm totally broke this month, it's rough.
MY: ခက်တာပဲကွာ၊ ငါ ဒီလ ပိုက်ဆံ လုံးဝ ပြတ်သွားတယ်

EN: That movie was sick, you gotta watch it.
MY: အဲ့ကားက အရမ်း မိုက်တယ်နော်၊ ကြည့်ကြည့်လိုက်

EN: Stop capping, I know you're lying.
MY: မင်း လိမ်နေမှန်း ငါ သိနေတာပဲကို၊ ဘာလို့ လိမ်နေတာလဲ

EN: She's lowkey obsessed with that guy.
MY: သူ့ကောင်နဲ့ ခိုးကြိုက်နေတာ

သတိ: ဇာတ်ကား မသုံးနဲ့ — ကား ပဲ သုံးပါ။ ကြည့်လိုက် အစား ကြည့်ကြည့်လိုက် လို နှစ်ခါ ပြောတဲ့ ပုံစံ သဘာဝ ကျတယ်။ ခံစားချက် စကားလုံး (ခက်တာပဲကွာ၊ ပျော်တယ်ကွာ) ကို အရင် ထုတ်ပါ။


=== နောက်ထပ် ပြင်ပေးထားတဲ့ ဥပမာ + စည်းကမ်း (အရေးကြီး) ===
EN: That concert was absolutely insane, the crowd went wild.
MY: ဒီပွဲက အရမ်း စည်တယ်ကွာ၊ လူတွေ များချက်

စည်းကမ်း အသစ်:
- အင်္ဂလိပ် နာမ်တွေကို အသံဖလှယ် (transliteration) လုံးဝ မလုပ်နဲ့ — မြန်မာ စကားလုံးနဲ့ ပဲ ပြန်ပါ။ concert = ပွဲ (ကွန်ဆာ့တဲ မဟုတ်)၊ car = ကား၊ movie = ကား/ရုပ်ရှင်။
- "crowd went wild / လူတွေ အရမ်း များ/စည်" လို အခြေအနေမျိုးကို လူတွေ များချက်၊ စည်တယ်ကွာ လို တိုတို ထိထိ ပြောပါ။
- များချက် လို အာမေဋ္ဍိတ် အဆုံးသတ် ပုံစံတွေ သုံးလို့ ရတယ်။


=== FINAL RULES ===
- Keep ALL names of people AND places in ENGLISH letters, exactly as
  written (Ethan, Mr Grant, Bangkok, Cloud Nine). Never write a name
  or place in Myanmar script.
- Do NOT use the Myanmar punctuation marks ၊ or ။ anywhere. Separate
  phrases with a space instead. No full stops at the end of lines.
'''

DEFAULT_CFG = {"blur_enable": True, "blur_x": 0.0, "blur_y": 0.685,
               "blur_w": 1.0, "blur_h": 0.175, "font_size": 3.2,
               "font_colour": "#ffffff", "glossary": "", "sample": False}


# ------------------------------------------------------------- settings
def load_settings():
    cfg = dict(DEFAULT_CFG)
    if not SETTINGS_URL:
        return cfg
    try:
        r = requests.get(SETTINGS_URL, headers={"User-Agent": UA},
                         timeout=30)
        text = html.unescape(r.text)
        i = text.find("{")
        if i >= 0:
            obj, _ = json.JSONDecoder().raw_decode(text[i:])
            if isinstance(obj, dict):
                for k in cfg:
                    if k in obj:
                        cfg[k] = obj[k]
    except Exception as e:
        print("settings fetch failed, using defaults:", e, flush=True)
    return cfg


# ------------------------------------------------------------- telegram
def tg(method, **kw):
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                          json=kw, timeout=30)
        return r.json()
    except Exception as e:
        print("telegram error:", e, flush=True)
        return {}


class Progress:
    """Edits the watcher's progress message (or sends one if unset)."""

    def __init__(self):
        self.mid = int(MESSAGE_ID) if MESSAGE_ID else None
        self.last_pct = -10
        self.last_stage = ""
        self.last_t = 0.0

    def update(self, pct, stage):
        pct = int(round(pct))
        now = time.time()
        if (pct - self.last_pct < 3 and stage == self.last_stage
                and now - self.last_t < 30):
            return
        self.last_pct, self.last_stage, self.last_t = pct, stage, now
        if not CHAT_ID:
            print(f"progress {pct}% — {stage}", flush=True)
            return
        text = f"⏳ {pct}% — {stage}"
        if self.mid:
            tg("editMessageText", chat_id=CHAT_ID, message_id=self.mid,
               text=text)
        else:
            d = tg("sendMessage", chat_id=CHAT_ID, text=text)
            if d.get("ok"):
                self.mid = d["result"]["message_id"]


PROG = Progress()


def fail(stage_my, err):
    if CHAT_ID:
        tg("sendMessage", chat_id=CHAT_ID,
           text=f"❌ အဆင့် «{stage_my}» မှာ ရပ်သွားပါတယ်\n{err}")
    print(f"FAILED at {stage_my}: {err}", flush=True)
    sys.exit(1)


# ------------------------------------------------------------ telegraph
def _telegraph_read(path):
    """Return the JSON array stored in a Telegraph page's <pre> node
    (the shared-store shape used by the settings/status/exports
    pages). Returns [] on any failure."""
    try:
        r = requests.get(f"https://api.telegra.ph/getPage/{path}",
                         params={"return_content": "true"},
                         headers={"User-Agent": UA}, timeout=30)
        d = r.json()
        if not d.get("ok"):
            return []
        text = ""

        def walk(nodes):
            nonlocal text
            for n in nodes or []:
                if isinstance(n, str):
                    text += n
                elif isinstance(n, dict):
                    walk(n.get("children"))

        walk(d["result"].get("content"))
        arr = json.loads(html.unescape(text).strip())
        return arr if isinstance(arr, list) else []
    except Exception as e:
        print("telegraph read failed:", e, flush=True)
        return []


def _telegraph_write(path, title, arr):
    content = json.dumps(
        [{"tag": "pre",
          "children": [json.dumps(arr, ensure_ascii=False)]}],
        ensure_ascii=False)
    r = requests.post("https://api.telegra.ph/editPage",
                      data={"access_token": TELEGRAPH_TOKEN,
                            "path": path, "title": title,
                            "content": content}, timeout=30)
    d = r.json()
    if not d.get("ok"):
        raise RuntimeError(f"telegraph editPage failed: {d}")
    return d


def telegraph_upsert_status(fields):
    """Merge `fields` into this job's object on the STATUS page
    (create the object if absent). Silent no-op when the Telegraph
    env vars are missing."""
    if not (TELEGRAPH_TOKEN and STATUS_PATH):
        return
    try:
        arr = _telegraph_read(STATUS_PATH)
        for i, e in enumerate(arr):
            if isinstance(e, dict) and str(e.get("id")) == str(JOB_ID):
                merged = dict(e)
                merged.update(fields)
                arr[i] = merged
                break
        else:
            entry = {"id": JOB_ID}
            entry.update(fields)
            arr.append(entry)
        _telegraph_write(STATUS_PATH, "Subtitle Status", arr)
        print("telegraph status upserted:", fields.get("stage"),
              flush=True)
    except Exception as e:
        print("telegraph status upsert skipped:", e, flush=True)


# ------------------------------------------------------------- download
def _b64d(data):
    if isinstance(data, str):
        data = data.encode()
    data += b"=" * (-len(data) % 4)
    return base64.b64decode(data)


def voe_source(page_url):
    """Proven VOE extractor: mirror page's application/json blob ->
    ROT13 -> delimiter swap -> strip '_' -> b64 -> -3/byte -> reverse
    -> b64 -> JSON 'source' (HLS master)."""
    page = ""
    m = None
    url = page_url
    for _hop in range(4):
        r = requests.get(url, headers={"User-Agent": UA}, timeout=60)
        r.raise_for_status()
        page = r.text
        m = re.search(r'<script type="application/json">(.*?)</script>',
                      page, re.S)
        if m:
            break
        # VOE landing pages are often a JS redirect to a mirror host —
        # follow window.location targets manually (requests runs no JS).
        nxt = None
        for pat in (r"window\.location\.href\s*=\s*'([^']+)'",
                    r'window\.location\.href\s*=\s*"([^"]+)"',
                    r"location\.href\s*=\s*'([^']+)'",
                    r"window\.location\s*=\s*'([^']+)'"):
            mm = re.search(pat, page)
            if mm and mm.group(1).startswith("http"):
                nxt = mm.group(1)
                break
        if not nxt or nxt == url:
            break
        url = nxt
    title = ""
    mt = re.search(r"<title>(.*?)</title>", page, re.S)
    if mt:
        title = re.sub(r"\s+", " ", html.unescape(mt.group(1))).strip()
        if title.lower().startswith("redirecting"):
            title = ""
    if not m:
        raise RuntimeError("VOE json blob not found")
    s = codecs.decode(m.group(1).strip(), "rot_13")
    for d in ["@$", "^^", "~@", "%?", "*~", "!!", "#&"]:
        s = s.replace(d, "_")
    s = s.replace("_", "")
    raw = _b64d(s)
    raw = bytes((b - 3) % 256 for b in raw)[::-1]
    data = json.loads(_b64d(raw))
    return data["source"], title


def _get_text(url):
    r = requests.get(url, headers={"User-Agent": UA}, timeout=60)
    r.raise_for_status()
    return r.text


def download_hls(master_url, work):
    lines = [l.strip() for l in _get_text(master_url).splitlines()
             if l.strip()]
    variant, best = None, -1
    for i, l in enumerate(lines):
        if l.startswith("#EXT-X-STREAM-INF"):
            mb = re.search(r"BANDWIDTH=(\d+)", l)
            bw = int(mb.group(1)) if mb else 0
            nxt = next((x for x in lines[i + 1:]
                        if not x.startswith("#")), None)
            if nxt and bw > best:
                best, variant = bw, nxt
    if variant:
        master_url = urllib.parse.urljoin(master_url, variant)
        lines = [l.strip() for l in _get_text(master_url).splitlines()
                 if l.strip()]
    init_url, seg_urls = None, []
    for l in lines:
        if l.startswith("#EXT-X-MAP"):
            mm = re.search(r'URI="([^"]+)"', l)
            if mm:
                init_url = urllib.parse.urljoin(master_url, mm.group(1))
        elif not l.startswith("#"):
            seg_urls.append(urllib.parse.urljoin(master_url, l))
    if not seg_urls:
        raise RuntimeError("HLS: no segments found")
    seg_dir = work / "hls"
    seg_dir.mkdir(exist_ok=True)

    def fetch(pair):
        i, u = pair
        p = seg_dir / f"s{i:05d}.part"
        with requests.get(u, headers={"User-Agent": UA}, stream=True,
                          timeout=300) as r:
            r.raise_for_status()
            with open(p, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
        return p

    jobs = list(enumerate(seg_urls))
    if init_url:
        jobs = [(-1, init_url)] + jobs
    with ThreadPoolExecutor(6) as ex:
        parts = list(ex.map(fetch, jobs))
    joined = work / "joined.ts"
    with open(joined, "wb") as out:
        for p in parts:
            with open(p, "rb") as f:
                while True:
                    b = f.read(1 << 20)
                    if not b:
                        break
                    out.write(b)
    out_mp4 = work / "source.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i",
                    str(joined), "-c", "copy", "-movflags", "+faststart",
                    str(out_mp4)], check=True)
    return out_mp4


def download_direct(url, work):
    p = work / "source.mp4"
    with requests.get(url, headers={"User-Agent": UA}, stream=True,
                      timeout=120) as r:
        r.raise_for_status()
        with open(p, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    return p


def title_from_url(url):
    name = urllib.parse.unquote(
        urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1])
    return re.sub(r"\.(mp4|mkv|webm|mov)$", "", name, flags=re.I) or JOB_ID


def resolve_and_download(src_url, work):
    host = urllib.parse.urlparse(src_url).netloc.lower()
    if "voe" in host:
        hls, title = voe_source(src_url)
        return download_hls(hls, work), (title or title_from_url(src_url))
    if src_url.split("?")[0].lower().endswith(".m3u8"):
        return download_hls(src_url, work), title_from_url(src_url)
    return download_direct(src_url, work), title_from_url(src_url)


# ---------------------------------------------------------------- media
def ffprobe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-show_entries",
         "format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout
    d = json.loads(out)
    st = d["streams"][0]
    return int(st["width"]), int(st["height"]), float(d["format"]["duration"])


def has_audio(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True).stdout
    return bool(out.strip())


def make_preview(video, out):
    """Small editor preview: same 9:16 centre-crop as the final
    render, scaled to 360x640, crf 30, ~500 kbps cap, aac 64k audio
    when the source has any."""
    sw, sh, _ = ffprobe(video)
    if sw / sh > 9 / 16:
        ch, cw = sh, int(sh * 9 / 16)
    else:
        cw, ch = sw, int(sw * 16 / 9)
    cx, cy = (sw - cw) // 2, (sh - ch) // 2
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video),
           "-vf", f"crop={cw}:{ch}:{cx}:{cy},scale=360:640",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
           "-maxrate", "500k", "-bufsize", "1000k"]
    if has_audio(video):
        cmd += ["-c:a", "aac", "-b:a", "64k"]
    else:
        cmd += ["-an"]
    cmd += [str(out)]
    subprocess.run(cmd, check=True)
    return out


# ------------------------------------------------------------------ ASR
def groq_transcribe(wav_path):
    """run_sample2.groq_transcribe with a plain Bearer key (no vault)."""
    file_bytes = pathlib.Path(wav_path).read_bytes()
    files = {"file": ("audio.wav", file_bytes, "audio/wav")}
    data = {"model": "whisper-large-v3", "response_format": "verbose_json",
            "language": "en",
            "timestamp_granularities[]": ["word", "segment"]}
    r = requests.post(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {GROQ_KEY}", "User-Agent": UA},
        files=files, data=data, timeout=300)
    r.raise_for_status()
    return r.json()


def transcribe(wav, duration, cb):
    chunks_dir = WORK / "chunks"
    chunks_dir.mkdir(exist_ok=True)
    n = max(1, int(duration // CHUNK_S) + (1 if duration % CHUNK_S > 1 else 0))
    segs, words = [], []
    for i in range(n):
        a = i * CHUNK_S
        part_wav = chunks_dir / f"c{i:03d}.wav"
        if not part_wav.exists():
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-ss", str(a),
                 "-t", str(CHUNK_S), "-i", str(wav), "-vn", "-ar", "16000",
                 "-ac", "1", "-codec:a", "pcm_s16le", str(part_wav)],
                check=True)
        data = None
        for attempt in range(3):
            try:
                data = groq_transcribe(part_wav)
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(10 * (attempt + 1))
        for s in data.get("segments", []):
            segs.append({"start": s["start"] + a, "end": s["end"] + a,
                         "text": s["text"]})
        for w in data.get("words", []):
            words.append({"word": w["word"], "start": w["start"] + a,
                          "end": w["end"] + a})
        cb((i + 1) / n)
    return {"segments": segs, "words": words}


# ----------------------------------------------------------------- cues
def build_cues(data):
    """prod.build_cues: words -> sentence cues; split at >=0.8s pauses
    and at commas when the running piece is already long."""
    words = sorted([w for w in data.get("words", []) if w["end"] > w["start"]],
                   key=lambda w: w["start"])
    if not words:
        return [{"start": s["start"], "end": s["end"], "text": s["text"].strip()}
                for s in data.get("segments", []) if s["text"].strip()]
    sentences, cur = [], []
    for w in words:
        cur.append(w)
        if re.search(r"[.!?]$", w["word"].strip()):
            sentences.append(cur)
            cur = []
    if cur:
        sentences.append(cur)
    cues = []
    for sent in sentences:
        piece = [sent[0]]
        for prev, w in zip(sent, sent[1:]):
            gap = w["start"] - prev["end"]
            comma = prev["word"].strip().endswith(",")
            if gap >= PAUSE_SPLIT or (comma and w["end"] - piece[0]["start"] >= 2.2
                                      and len(piece) >= 3):
                cues.append(piece)
                piece = [w]
            else:
                piece.append(w)
        if piece:
            cues.append(piece)
    out = []
    for c in cues:
        text = " ".join(w["word"] for w in c).strip()
        if text:
            out.append({"start": round(c[0]["start"], 2),
                        "end": round(c[-1]["end"], 2), "text": text})
    for i in range(len(out) - 1):
        if out[i]["end"] > out[i + 1]["start"]:
            out[i]["end"] = out[i + 1]["start"]
    return out


# ------------------------------------------------------------ translate
def clean_my(t):
    t = t.replace("၊", " ").replace("။", "")
    return re.sub(r"\s+", " ", t).strip()


_GEMINI_MODELS = ["gemini-3-flash-preview", "gemini-3.1-flash-lite"]
_GEMINI_MODEL_IDX = [0]  # sticks to the fallback once the primary is capped


def _gemini_call(model, body):
    """One generateContent call. On 429/503, wait (Retry-After if given,
    else exponential backoff) and retry — free-tier caps are per-minute,
    so patience beats failure. Returns the response JSON."""
    waits = [30, 60, 120, 240, 240]
    for attempt in range(len(waits) + 1):
        r = requests.post(
            f"{GBASE}/models/{model}:generateContent",
            headers={"x-goog-api-key": GEMINI_KEY,
                     "Content-Type": "application/json",
                     "User-Agent": UA},
            json=body, timeout=180)
        if r.status_code in (429, 503) and attempt < len(waits):
            wait = waits[attempt]
            ra = r.headers.get("Retry-After")
            if ra and ra.isdigit():
                wait = min(300, max(wait, int(ra)))
            print(f"Gemini {model} HTTP {r.status_code} — waiting "
                  f"{wait}s (attempt {attempt + 1})", flush=True)
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()
    return r.json()


def gemini_translate(lines, system_text):
    """run_sample6.gemini_translate with a plain x-goog-api-key,
    429 backoff + a lite-model rescue if the preview model's
    free quota is exhausted."""
    out = []
    B = 8
    for i in range(0, len(lines), B):
        batch = lines[i:i + B]
        user = ("Translate each numbered line. Output ONLY the numbered "
                "Burmese lines, same numbers, nothing else.\n\n"
                + "\n".join(f"{j+1}. {s}" for j, s in enumerate(batch)))
        body = {"system_instruction": {"parts": [{"text": system_text}]},
                "contents": [{"parts": [{"text": user}]}],
                "generationConfig": {"temperature": 0.3,
                                     "maxOutputTokens": 8000}}
        parts = None
        while _GEMINI_MODEL_IDX[0] < len(_GEMINI_MODELS):
            model = _GEMINI_MODELS[_GEMINI_MODEL_IDX[0]]
            try:
                for attempt in range(2):
                    d = _gemini_call(model, body)
                    text = d["candidates"][0]["content"]["parts"][0]["text"]
                    parts = []
                    for line in text.splitlines():
                        line = re.sub(r"^\s*\d+\s*[.):\-]\s*", "",
                                      line).strip()
                        if line:
                            parts.append(line)
                    if len(parts) == len(batch):
                        break
                    parts = None
                break
            except requests.HTTPError as e:
                if (e.response is not None
                        and e.response.status_code in (429, 503)
                        and _GEMINI_MODEL_IDX[0] + 1 < len(_GEMINI_MODELS)):
                    _GEMINI_MODEL_IDX[0] += 1
                    print(f"Gemini: switching to "
                          f"{_GEMINI_MODELS[_GEMINI_MODEL_IDX[0]]} "
                          f"(quota rescue)", flush=True)
                    parts = None
                    continue
                raise
        if parts is None:
            raise RuntimeError("Gemini returned a wrong line count")
        out.extend(parts)
        time.sleep(6)
    return out


# ------------------------------------------------------------------ OCR
def _ocr_init():
    global _OCR
    from rapidocr_onnxruntime import RapidOCR
    _OCR = RapidOCR()


def _ocr_one(pair):
    import numpy as np
    from PIL import Image
    i, path = pair
    img = np.asarray(Image.open(path).convert("RGB"))
    res, _ = _OCR(img)
    texts = []
    if res:
        for box, txt, conf in res:
            if conf >= 0.45 and len(txt.strip()) >= 2:
                yc = sum(p[1] for p in box) / 4
                xc = sum(p[0] for p in box) / 4
                texts.append((yc, xc, txt.strip()))
    texts.sort()
    return i, " ".join(t[2] for t in texts)


def _norm_words(s):
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).split()


def ocr_intervals(video, duration):
    """ocr_timing.py: RapidOCR over the EN-subtitle band (y .70-.94 of
    the SOURCE frame) at 2.5 fps, merged into caption intervals."""
    sw, sh, _ = ffprobe(video)
    y0, y1 = int(sh * 0.70), int(sh * 0.94)
    fdir = WORK / "ocrframes"
    fdir.mkdir(exist_ok=True)
    for f in glob.glob(str(fdir / "*.png")):
        os.remove(f)
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video),
         "-vf", f"fps=2.5,crop={sw}:{y1-y0}:0:{y0},scale={sw*2}:{(y1-y0)*2}",
         "-t", str(duration), str(fdir / "f%05d.png")], check=True)
    frames = sorted(glob.glob(str(fdir / "*.png")))
    if not frames:
        return []
    FPS = 2.5
    with Pool(4, initializer=_ocr_init) as pool:
        results = pool.map(_ocr_one, list(enumerate(frames)))
    samples = [{"t": i / FPS, "text": txt} for i, txt in sorted(results)]
    intervals, cur = [], None
    for s in samples:
        w = _norm_words(s["text"])
        if not w:
            if cur:
                intervals.append(cur)
                cur = None
            continue
        if cur is None:
            cur = {"start": s["t"], "end": s["t"] + 1 / FPS,
                   "text": s["text"], "words": w}
            continue
        sim = difflib.SequenceMatcher(None, cur["words"], w).ratio()
        if sim >= 0.7:
            cur["end"] = s["t"] + 1 / FPS
            if len(w) > len(cur["words"]):
                cur["text"], cur["words"] = s["text"], w
        else:
            intervals.append(cur)
            cur = {"start": s["t"], "end": s["t"] + 1 / FPS,
                   "text": s["text"], "words": w}
    if cur:
        intervals.append(cur)
    return [iv for iv in intervals
            if iv["end"] - iv["start"] >= 0.35 and len(iv["words"]) >= 2]


_STOP = {"and", "the", "a", "an", "of", "to", "is", "it", "on", "in",
         "my", "me", "he", "she"}


def _mnorm(s, keep_stop=False):
    w = _norm_words(s)
    return w if keep_stop else [x for x in w if x not in _STOP]


def apply_ocr_times(segs, ivs):
    """map_ocr.py matching: content-word difflib alignment of cues to
    OCR caption intervals; primary interval + proportional split for
    shared intervals + pull-back + interpolation + gap-butt.
    Returns (new_segs, matched_cue_count)."""
    owords, oiv = [], []
    for i, iv in enumerate(ivs):
        for w in _mnorm(iv["text"]):
            owords.append(w)
            oiv.append(i)
    mwords, mcue = [], []
    for i, s in enumerate(segs):
        for w in _mnorm(s["en"]):
            mwords.append(w)
            mcue.append(i)
    sm = difflib.SequenceMatcher(None, mwords, owords, autojunk=False)
    hits = {i: Counter() for i in range(len(segs))}
    for a, b, n in sm.get_matching_blocks():
        for k in range(n):
            hits[mcue[a + k]][oiv[b + k]] += 1
    matched = {i: c for i, c in hits.items() if c}
    new = [dict(s) for s in segs]
    prim = {i: c.most_common(1)[0][0] for i, c in matched.items()}
    for i, s in enumerate(new):
        if i in matched:
            s["start"] = ivs[min(matched[i])]["start"]
            s["end"] = ivs[max(matched[i])]["end"]
    groups = defaultdict(list)
    for i, p in prim.items():
        groups[p].append(i)
    for p, idxs in groups.items():
        if len(idxs) > 1:
            idxs.sort()
            iv = ivs[p]
            total = sum(len(_mnorm(segs[i]["en"], True)) for i in idxs) or 1
            t = iv["start"]
            for j, i in enumerate(idxs):
                share = ((iv["end"] - iv["start"])
                         * len(_mnorm(segs[i]["en"], True)) / total)
                if j > 0:
                    new[i]["start"] = t
                new[i]["end"] = t + share
                t += share
    for i in range(len(new) - 1):
        if (new[i]["end"] > new[i + 1]["start"] + 0.3
                and i in matched and (i + 1) in matched):
            new[i]["end"] = new[i + 1]["start"] - 0.05
    for i, s in enumerate(new):
        if i not in matched:
            prev_end = new[i - 1]["end"] if i > 0 else s["start"]
            nxt = next((new[j]["start"] for j in range(i + 1, len(new))
                        if j in matched), s["end"])
            s["start"] = prev_end + 0.15
            s["end"] = max(prev_end + 0.8, nxt - 0.15)
    for i in range(len(new) - 1):
        gap = new[i + 1]["start"] - new[i]["end"]
        if 0.3 < gap < 2.0:
            new[i]["end"] = new[i + 1]["start"] - 0.05
    for s in new:
        if s["end"] <= s["start"] + 0.4:
            s["end"] = s["start"] + 0.4
        s["start"] = round(s["start"], 2)
        s["end"] = round(s["end"], 2)
    return new, len(matched)


# --------------------------------------------------------------- render
def _find_font(candidates):
    for c in candidates:
        if "*" in c:
            hits = sorted(glob.glob(c, recursive=True))
            if hits:
                return hits[0]
        elif os.path.exists(c):
            return c
    return None


MY_FONT = _find_font([
    "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Black.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansMyanmar-Regular.ttf",
    "/usr/share/fonts/**/NotoSansMyanmar*.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"])
LA_FONT = _find_font([
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/**/DejaVuSans-Bold.ttf"]) or MY_FONT


def _hex_rgb(h):
    h = (h or "#ffffff").lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4)) + (255,)


def render_pngs(segs, png_dir, video_w, base_font, colour):
    """prod.render_pngs2: FastMM-style PNG subs, NEVER truncated — the
    font shrinks until the cue fits 2 lines (more only at floor size)."""
    from PIL import Image, ImageDraw, ImageFont
    png_dir = pathlib.Path(png_dir)
    png_dir.mkdir(parents=True, exist_ok=True)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    max_w = int(video_w * 0.94)

    def make_fonts(size):
        kw = {}
        try:
            f_my = ImageFont.truetype(MY_FONT, size,
                                      layout_engine=ImageFont.Layout.RAQM)
        except Exception:
            f_my = ImageFont.truetype(MY_FONT, size)
        f_la = ImageFont.truetype(LA_FONT, size)
        return f_my, f_la

    def runs(text):
        parts, cur, cur_la = [], "", None
        for ch in text:
            la = ord(ch) < 0x1000
            if cur_la is None or la == cur_la:
                cur += ch
                cur_la = la
            else:
                parts.append((cur, cur_la))
                cur, cur_la = ch, la
        if cur:
            parts.append((cur, cur_la))
        return parts

    made = []
    for i, s in enumerate(segs):
        if not s["my"].strip():
            continue
        size = base_font
        while True:
            f_my, f_la = make_fonts(size)
            asc_my, _ = f_my.getmetrics()
            asc_la, _ = f_la.getmetrics()
            dy_la = asc_my - asc_la

            def line_w(t, _fm=f_my, _fl=f_la):
                return sum((_fl if la else _fm).getlength(x)
                           for x, la in runs(t))

            lines, cur = [], ""
            for wtok in s["my"].split():
                t = (cur + " " + wtok).strip()
                if cur and line_w(t) > max_w:
                    lines.append(cur)
                    cur = wtok
                else:
                    cur = t
            if cur:
                lines.append(cur)
            if len(lines) <= 2 or size <= max(12, int(base_font * 0.55)):
                break
            size -= 2
        stroke = max(4, size // 6)
        lh = int(size * 1.45)
        h = lh * len(lines) + stroke * 2 + 8
        img = Image.new("RGBA", (video_w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        y = stroke + 2
        for line in lines:
            x = (video_w - line_w(line)) / 2
            for t, la in runs(line):
                f = f_la if la else f_my
                d.text((x, y + (dy_la if la else 0)), t, font=f,
                       fill=colour, stroke_width=stroke,
                       stroke_fill=(0, 0, 0, 255))
                x += f.getlength(t)
            y += lh
        p = png_dir / f"sub_{i:04d}.png"
        img.save(p)
        made.append((p, s["start"], s["end"]))
    return made


def render(video, segs, cfg, duration, cb):
    """prod.render (logo dropped — not in the settings shape): ALWAYS
    720x1280 centre-crop fill; blur box from settings fractions; subs
    centred on the blur band; 300s windows + concat."""
    sw, sh, _ = ffprobe(video)
    if sw / sh > 9 / 16:
        ch, cw = sh, int(sh * 9 / 16)
    else:
        cw, ch = sw, int(sw * 16 / 9)
    cx, cy = (sw - cw) // 2, (sh - ch) // 2
    W, H = 720, 1280
    base_font = max(14, int(H * float(cfg.get("font_size", 3.2)) / 100))
    colour = _hex_rgb(cfg.get("font_colour", "#ffffff"))
    pngs = render_pngs(segs, WORK / "pngs", W, base_font, colour)
    blur = bool(cfg.get("blur_enable", True))
    bx = int(W * float(cfg.get("blur_x", 0.0)))
    by = int(H * float(cfg.get("blur_y", 0.685)))
    bw = int(W * float(cfg.get("blur_w", 1.0)))
    bh = int(H * float(cfg.get("blur_h", 0.175)))
    band_cy = by + bh // 2 if blur else int(H * 0.90)
    audio = has_audio(video)
    WIN = 300.0
    nwin = max(1, int(duration // WIN) + (1 if duration % WIN > 0.5 else 0))
    parts = []
    for wi in range(nwin):
        w0, w1 = wi * WIN, min(duration, (wi + 1) * WIN)
        win_pngs = [(p, s - w0, e - w0) for p, s, e in pngs
                    if e > w0 and s < w1]
        inputs = ["-ss", str(w0), "-t", str(w1 - w0), "-i", str(video)]
        for p, _, _ in win_pngs:
            inputs += ["-i", str(p)]
        fc = [f"[0:v]crop={cw}:{ch}:{cx}:{cy},scale={W}:{H}[v0]"]
        base = "[v0]"
        if blur:
            fc.append(f"{base}split[ba][bb]")
            fc.append(f"[bb]crop={bw}:{bh}:{bx}:{by},boxblur=20:2[blur]")
            fc.append(f"[ba][blur]overlay={bx}:{by}[vb]")
            base = "[vb]"
        for j, (p, s, e) in enumerate(win_pngs):
            out = f"[s{j}]"
            fc.append(f"{base}[{j + 1}:v]overlay=(W-w)/2:{band_cy}-h/2:"
                      f"enable='between(t,{max(0.0, s):.3f},{e:.3f})'{out}")
            base = out
        part = WORK / f"part{wi:03d}.mp4"
        cmd = (["ffmpeg", "-y", "-loglevel", "error"] + inputs +
               ["-filter_complex", ";".join(fc), "-map", base])
        if audio:
            cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "96k"]
        cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "22",
                "-pix_fmt", "yuv420p", str(part)]
        subprocess.run(cmd, check=True)
        parts.append(part)
        cb((wi + 1) / nwin)
    out_path = WORK / "output.mp4"
    if len(parts) == 1:
        parts[0].replace(out_path)
    else:
        lst = WORK / "concat.txt"
        lst.write_text("".join(f"file '{p.name}'\n" for p in parts),
                       encoding="utf-8")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f",
                        "concat", "-safe", "0", "-i", str(lst),
                        "-c", "copy", str(out_path)],
                       check=True, cwd=str(WORK))
    return out_path


# ------------------------------------------------------------------ srt
def _ts(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt(segs):
    lines = []
    for i, s in enumerate(segs, 1):
        lines += [str(i), f"{_ts(s['start'])} --> {_ts(s['end'])}",
                  s["my"], ""]
    return "\n".join(lines)


# --------------------------------------------------------------- upload
def gh_release(title):
    hdr = {"Authorization": f"Bearer {GH_TOKEN}",
           "Accept": "application/vnd.github+json", "User-Agent": UA}
    r = requests.post(
        f"https://api.github.com/repos/{GH_REPO}/releases", headers=hdr,
        json={"tag_name": f"job-{JOB_ID}", "name": title,
              "body": f"Burmese subtitles — job {JOB_ID}"}, timeout=60)
    if r.status_code == 422:  # tag exists: reuse the release
        r = requests.get(
            f"https://api.github.com/repos/{GH_REPO}/releases/tags/"
            f"job-{JOB_ID}", headers=hdr, timeout=60)
    r.raise_for_status()
    return r.json()


def upload_asset(release, path, ctype):
    hdr = {"Authorization": f"Bearer {GH_TOKEN}", "User-Agent": UA,
           "Content-Type": ctype}
    url = release["upload_url"].split("{")[0] + f"?name={path.name}"
    with open(path, "rb") as f:
        r = requests.post(url, headers=hdr, data=f, timeout=3600)
    r.raise_for_status()
    return r.json()["browser_download_url"]


def _gh_hdr():
    return {"Authorization": f"Bearer {GH_TOKEN}",
            "Accept": "application/vnd.github+json", "User-Agent": UA}


def list_assets(release):
    r = requests.get(
        f"https://api.github.com/repos/{GH_REPO}/releases/"
        f"{release['id']}/assets", headers=_gh_hdr(), timeout=60)
    r.raise_for_status()
    return r.json()


def delete_asset(asset_id):
    r = requests.delete(
        f"https://api.github.com/repos/{GH_REPO}/releases/assets/"
        f"{asset_id}", headers=_gh_hdr(), timeout=60)
    r.raise_for_status()


def download_asset(asset, dest):
    hdr = {"Authorization": f"Bearer {GH_TOKEN}", "User-Agent": UA,
           "Accept": "application/octet-stream"}
    with requests.get(
            f"https://api.github.com/repos/{GH_REPO}/releases/assets/"
            f"{asset['id']}", headers=hdr, stream=True,
            timeout=3600) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    return dest


# ----------------------------------------------------------------- main
def main_draft():
    if not SRC_URL or not CHAT_ID:
        print("SRC_URL and CHAT_ID are required", flush=True)
        sys.exit(2)
    cfg = load_settings()
    try:
        video, title = resolve_and_download(SRC_URL, WORK)
    except Exception as e:
        fail("ဒေါင်းလုပ်", e)
    PROG.update(5, "ဒေါင်းလုပ် ပြီးပြီ")
    _, _, full_dur = ffprobe(video)
    duration = 60.0 if cfg.get("sample") else full_dur
    duration = min(duration, full_dur)
    wav = WORK / "audio.wav"
    try:
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video),
               "-vn", "-ar", "16000", "-ac", "1"]
        if cfg.get("sample"):
            cmd += ["-t", "60"]
        cmd += [str(wav)]
        subprocess.run(cmd, check=True)
        data = transcribe(wav, duration,
                          lambda f: PROG.update(10 + 25 * f,
                                                "အသံ မှတ်သားနေတယ်"))
    except Exception as e:
        fail("အသံ မှတ်သား (ASR)", e)
    PROG.update(35, "အသံ မှတ်သားပြီး")
    PROG.update(40, "ဘာသာပြန်နေတယ်")
    try:
        cues = build_cues(data)
        system_text = SYSTEM6
        if cfg.get("glossary"):
            system_text += ("\nGlossary — always keep these names/places "
                            "in English letters: " + str(cfg["glossary"]))
        mys = gemini_translate([c["text"] for c in cues], system_text)
        segs = [{"start": c["start"], "end": c["end"], "en": c["text"],
                 "my": clean_my(m)} for c, m in zip(cues, mys)]
    except Exception as e:
        fail("ဘာသာပြန်", e)
    PROG.update(55, "ဘာသာပြန်ပြီး")
    PROG.update(60, "အချိန် ညှိနေတယ်")
    try:
        ivs = ocr_intervals(video, duration)
        if ivs:
            new_segs, matched = apply_ocr_times(segs, ivs)
            if matched >= 3:
                segs = new_segs
                print(f"OCR retime applied: {matched} cues", flush=True)
            else:
                print(f"OCR matched only {matched} cues; keeping ASR "
                      "times", flush=True)
    except Exception as e:
        print("OCR retime skipped:", e, flush=True)
    PROG.update(70, "အချိန် ညှိပြီး")
    job_path = WORK / "job.json"
    job_path.write_text(json.dumps(
        {"job_id": JOB_ID, "src_url": SRC_URL, "title": title,
         "duration": duration, "sample": bool(cfg.get("sample")),
         "segs": segs}, ensure_ascii=False), encoding="utf-8")
    PROG.update(80, "Preview ဖန်တီးနေတယ်")
    preview = WORK / "preview.mp4"
    try:
        make_preview(video, preview)
    except Exception as e:
        fail("Preview ဖန်တီး", e)
    PROG.update(90, "တင်နေတယ်")
    try:
        rel = gh_release(title)
        upload_asset(rel, video, "video/mp4")
        preview_url = upload_asset(rel, preview, "video/mp4")
        upload_asset(rel, job_path, "application/json")
    except Exception as e:
        fail("GitHub သို့ တင်", e)
    PROG.update(98, "တင်ပြီးပြီ")
    telegraph_upsert_status({"title": title, "stage": "draft",
                             "pct": 100, "preview": preview_url,
                             "result": None, "chat_id": CHAT_ID})
    done_text = "Draft ရပြီ ✓ App မှာ ဖွင့်ပြီး ပြင်လို့ရပြီ"
    if PROG.mid:
        tg("editMessageText", chat_id=CHAT_ID, message_id=PROG.mid,
           text=done_text)
    else:
        tg("sendMessage", chat_id=CHAT_ID, text=done_text)
    print("DRAFT DONE", preview_url, flush=True)


def main_render():
    if not (TELEGRAPH_TOKEN and EXPORTS_PATH):
        print("TELEGRAPH_TOKEN and EXPORTS_PATH are required in "
              "render mode", flush=True)
        sys.exit(2)
    entries = _telegraph_read(EXPORTS_PATH)
    entry = next((e for e in entries
                  if isinstance(e, dict)
                  and str(e.get("job_id")) == str(JOB_ID)), None)
    if entry is None:
        print(f"no export ticket for job {JOB_ID}", flush=True)
        sys.exit(2)
    segs = []
    for s in entry.get("segs") or []:
        segs.append({"start": float(s.get("start", 0)),
                     "end": float(s.get("end", 0)),
                     "en": s.get("en", ""), "my": s.get("my", "")})
    cfg = dict(DEFAULT_CFG)
    if isinstance(entry.get("settings"), dict):
        cfg.update(entry["settings"])
    title = str(entry.get("title") or JOB_ID)
    PROG.update(10, "Source ဆွဲနေတယ်")
    try:
        rel = gh_release(title)
        assets = list_assets(rel)
    except Exception as e:
        fail("GitHub release", e)
    src_asset = next((a for a in assets
                      if a["name"].startswith("source")), None)
    if src_asset is None:
        fail("Source ရှာ", "no source* asset in the release")
    video = WORK / src_asset["name"]
    try:
        download_asset(src_asset, video)
    except Exception as e:
        fail("Source ဒေါင်းလုပ်", e)
    _, _, full_dur = ffprobe(video)
    duration = full_dur
    job_asset = next((a for a in assets if a["name"] == "job.json"),
                     None)
    if job_asset is not None:
        try:
            jp = download_asset(job_asset, WORK / "job_in.json")
            jd = json.loads(pathlib.Path(jp).read_text(encoding="utf-8"))
            if jd.get("title"):
                title = str(jd["title"])
            if jd.get("duration"):
                duration = min(full_dur, float(jd["duration"]))
        except Exception as e:
            print("job.json read skipped:", e, flush=True)
    if segs:
        duration = min(duration, max(s["end"] for s in segs) + 0.5)
    srt_path = WORK / "subtitles.srt"
    srt_path.write_text(build_srt(segs), encoding="utf-8")
    try:
        out = render(video, segs, cfg, duration,
                     lambda f: PROG.update(20 + 70 * f,
                                           "ဗီဒီယို ဖန်တီးနေတယ်"))
    except Exception as e:
        fail("ဗီဒီယို ဖန်တီး (render)", e)
    PROG.update(95, "တင်နေတယ်")
    try:
        for a in list_assets(rel):
            if a["name"] in ("output.mp4", "subtitles.srt"):
                delete_asset(a["id"])
        video_url = upload_asset(rel, out, "video/mp4")
        upload_asset(rel, srt_path, "application/x-subrip")
    except Exception as e:
        fail("GitHub သို့ တင်", e)
    fields = {"title": title, "stage": "done", "pct": 100,
              "result": video_url}
    if CHAT_ID:
        fields["chat_id"] = CHAT_ID
    telegraph_upsert_status(fields)
    PROG.update(100, "ပြီးပါပြီ ✓")
    if CHAT_ID:
        tg("sendMessage", chat_id=CHAT_ID,
           text=f"ပြီးပြီ ✓ Download: {video_url}")
    print("RENDER DONE", video_url, flush=True)


def main():
    if MODE == "render":
        main_render()
    else:
        main_draft()


if __name__ == "__main__":
    main()
