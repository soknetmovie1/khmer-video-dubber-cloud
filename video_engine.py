import os
import re
import gc
import sys
import ssl
import json
import time
import uuid
import wave
import random
import shutil
import asyncio
import datetime
import urllib.parse
import urllib.request
import subprocess
import concurrent.futures
import certifi
import numpy as np
import imageio_ffmpeg
import edge_tts
from faster_whisper import WhisperModel
from deep_translator import MyMemoryTranslator

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"

try:
    import av
except ImportError:
    av = None

try:
    from text_normalizer import normalize_khmer_text
except ImportError:
    normalize_khmer_text = None

FFMPEG_EXE = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()

os.makedirs("output", exist_ok=True)
os.makedirs("temp", exist_ok=True)

_WHISPER_MODEL = None
_SSL_CTX = ssl._create_unverified_context()
_LAST_TTS_ERROR = ""
_LAST_TRANSLATE_ERROR = ""
LATEST_JOB_FILE = os.path.abspath("output/latest_video_job.json")

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


class KeepMacAwake:
    """ការពារកុំឱ្យ MacBook ចូល Sleep ពេលកំពុងបកប្រែ បង្កើតសំឡេង ឬ Render វីដេអូ"""
    def __init__(self):
        self._proc = None

    def __enter__(self):
        if shutil.which("caffeinate"):
            self._proc = subprocess.Popen(
                ["caffeinate", "-i", "-s", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()


def _save_job_state(state_dict):
    try:
        with open(LATEST_JOB_FILE, "w", encoding="utf-8") as f:
            json.dump(state_dict, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def get_latest_video_job():
    """អានលទ្ធផលវីដេអូចុងក្រោយបំផុត"""
    if not os.path.exists(LATEST_JOB_FILE):
        return None
    try:
        with open(LATEST_JOB_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


CHARACTER_PRESETS = {
    "male": ("km-KH-PisethNeural", 0, 2, "ប្រុស"),
    "female": ("km-KH-SreymomNeural", 0, 2, "ស្រី"),
    "elder_male": ("km-KH-PisethNeural", -16, -2, "តួចាស់"),
    "villain_male": ("km-KH-PisethNeural", -12, 4, "តួអាក្រក់"),
    "young_male": ("km-KH-PisethNeural", 14, 5, "យុវជន"),
    "young_female": ("km-KH-SreymomNeural", 16, 4, "ក្មេងស្រី"),
    "elder_female": ("km-KH-SreymomNeural", -12, -2, "ស្រ្តីចំណាស់"),
    "narrator": ("km-KH-PisethNeural", -4, 3, "អ្នកនិទាន"),
}

SPEAKER_TAG_PATTERNS = [
    ("elder_male", re.compile(r'^\s*\[\s*(?:តួចាស់|ព្រឹទ្ធាចារ្យ|elder)\s*\]\s*', re.IGNORECASE)),
    ("villain_male", re.compile(r'^\s*\[\s*(?:តួអាក្រក់|ស្តេចបិសាច|villain)\s*\]\s*', re.IGNORECASE)),
    ("young_male", re.compile(r'^\s*\[\s*(?:យុវជន|កូនចៅ|young_male)\s*\]\s*', re.IGNORECASE)),
    ("young_female", re.compile(r'^\s*\[\s*(?:ក្មេងស្រី|ប្អូនស្រី|young_female)\s*\]\s*', re.IGNORECASE)),
    ("elder_female", re.compile(r'^\s*\[\s*(?:ស្រ្តីចំណាស់|ស្ត្រីចំណាស់|ម្ចាស់ក្សត្រី|elder_female)\s*\]\s*', re.IGNORECASE)),
    ("narrator", re.compile(r'^\s*\[\s*(?:អ្នកនិទាន|narrator)\s*\]\s*', re.IGNORECASE)),
    ("male", re.compile(r'^\s*(?:\[\s*(?:ប្រុស|តួឯកប្រុស|male|m|man|boy)\s*\]|\(\s*(?:ប្រុស|male|m)\s*\)|(?:ប្រុស|male)\s*[:：])\s*', re.IGNORECASE)),
    ("female", re.compile(r'^\s*(?:\[\s*(?:ស្រី|តួឯកស្រី|female|f|woman|girl)\s*\]|\(\s*(?:ស្រី|female|f)\s*\)|(?:ស្រី|female)\s*[:：])\s*', re.IGNORECASE)),
]


def _get_whisper_model():
    global _WHISPER_MODEL
    if _WHISPER_MODEL is None:
        print("[Soknouch AI] Loading Whisper tiny int8 (1 thread for 512MB RAM)...", flush=True)
        _WHISPER_MODEL = WhisperModel(
            "tiny",
            device="cpu",
            compute_type="int8",
            cpu_threads=1,
            num_workers=1,
        )
    return _WHISPER_MODEL


def _get_media_duration(file_path):
    if av is not None:
        try:
            with av.open(file_path) as container:
                if container.duration is not None:
                    return float(container.duration) / 1_000_000.0
        except Exception:
            pass
    res = subprocess.run([FFMPEG_EXE, "-i", file_path], capture_output=True, text=True)
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", res.stderr)
    if match:
        hrs, mins, secs = float(match.group(1)), float(match.group(2)), float(match.group(3))
        return hrs * 3600 + mins * 60 + secs
    return 0.0


def _has_audio_stream(file_path):
    res = subprocess.run([FFMPEG_EXE, "-i", file_path], capture_output=True, text=True)
    return bool(re.search(r"Stream\s+#\d+:\d+.*Audio:", res.stderr))


def _format_srt_timestamp(seconds):
    ms_total = max(0, int(round(seconds * 1000)))
    hrs = ms_total // 3600000
    mins = (ms_total % 3600000) // 60000
    secs = (ms_total % 60000) // 1000
    ms = ms_total % 1000
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _number_to_khmer_words(num_str):
    kh_to_en = str.maketrans("០១២៣៤៥៦៧៨៩", "0123456789")
    clean_num = num_str.translate(kh_to_en)
    if not clean_num.isdigit():
        return num_str
    n = int(clean_num)
    digits = ["សូន្យ", "មួយ", "ពីរ", "បី", "បួន", "ប្រាំ", "ប្រាំមួយ", "ប្រាំពីរ", "ប្រាំបី", "ប្រាំបួន"]
    tens = ["", "ដប់", "ម្ភៃ", "សាមសិប", "សែសិប", "ហាសិប", "ហុកសិប", "ចិតសិប", "ប៉ែតសិប", "កៅសិប"]

    if n < 10:
        return digits[n]
    if n < 100:
        t, r = divmod(n, 10)
        return tens[t] + (digits[r] if r > 0 else "")
    if n < 1000:
        h, r = divmod(n, 100)
        return digits[h] + "រយ" + (_number_to_khmer_words(str(r)) if r > 0 else "")
    if n < 10000:
        th, r = divmod(n, 1000)
        return digits[th] + "ពាន់" + (_number_to_khmer_words(str(r)) if r > 0 else "")
    return " ".join(digits[int(ch)] for ch in clean_num)


def _clean_khmer_subtitle_text(text):
    if not text:
        return ""
    res = re.sub(r'\s+', ' ', text).strip()
    res = res.replace(" ,", ",").replace(" ។", "។").replace(" ?", "?")
    return res


def _apply_khmer_script_rules(text):
    if not text:
        return ""
    res = text.strip()
    if normalize_khmer_text is not None:
        try:
            res = normalize_khmer_text(res)
        except Exception:
            pass

    replacements = {
        "អញ": "យើង",
        "ឋាននរក": "ថាននោរួក",
        "វិញ្ញាណ": "វិញៀន",
        "ប្រហារជីវិត 9 ជំនាន់": "ប្រហារជីវិតប្រាំបួនជំនាន់",
        "ប្រហារជីវិត ៩ ជំនាន់": "ប្រហារជីវិតប្រាំបួនជំនាន់",
        "ប្រហារជីវិត9ជំនាន់": "ប្រហារជីវិតប្រាំបួនជំនាន់",
        "ប្រហារជីវិត៩ជំនាន់": "ប្រហារជីវិតប្រាំបួនជំនាន់",
    }
    for k, v in replacements.items():
        res = res.replace(k, v)

    res = re.sub(r'[។៕៖ៗ\?\!\,\.\;\:\"\'\(\)\[\]\{\}]+', ' ', res)
    res = re.sub(r'[0-9០-៩]+', lambda m: f" {_number_to_khmer_words(m.group(0))} ", res)
    return re.sub(r'\s+', ' ', res).strip()


def _prepare_smooth_khmer_tts(text):
    cleaned = _apply_khmer_script_rules(text)
    if not cleaned:
        return ""
    for w in [" តែ ", " ព្រោះ ", " ចឹង ", " ហើយ ", " ប៉ុន្តែ ", " ដូច្នេះ ", " អញ្ចឹង "]:
        cleaned = cleaned.replace(w, f",{w}")
    words = cleaned.split(" ")
    if len(words) > 12:
        mid = len(words) // 2
        words[mid] = words[mid] + ","
        cleaned = " ".join(words)
    return cleaned.strip()


def _extract_line_speaker(line):
    for role_key, pattern in SPEAKER_TAG_PATTERNS:
        if pattern.match(line):
            return role_key, pattern.sub("", line).strip()
    return None, line.strip()


def _strip_speaker_tags(text):
    res = (text or "").strip()
    for _, pattern in SPEAKER_TAG_PATTERNS:
        res = pattern.sub("", res).strip()
    res = re.sub(r'^\s*\[[^\]]+\]\s*', '', res).strip()
    return res


def _contains_khmer(text):
    return bool(re.search(r'[\u1780-\u17FF]', text or ""))


def _estimate_segment_gender(samples_16k, sample_rate, start_sec, end_sec):
    try:
        s_idx = max(0, min(len(samples_16k), int(start_sec * sample_rate)))
        e_idx = max(s_idx, min(len(samples_16k), int(end_sec * sample_rate)))
        seg = samples_16k[s_idx:min(e_idx, s_idx + int(sample_rate * 2.0))]
        frame_len = int(sample_rate * 0.04)
        hop_len = int(sample_rate * 0.02)
        if len(seg) < frame_len * 2:
            return "female"

        min_lag = max(1, sample_rate // 270)
        max_lag = max(min_lag + 1, sample_rate // 85)
        f0_estimates = []

        for pos in range(0, len(seg) - frame_len, hop_len):
            frame = seg[pos:pos + frame_len]
            frame = frame - np.mean(frame)
            rms = float(np.sqrt(np.mean(frame * frame)))
            if rms < 180.0:
                continue
            windowed = frame * np.hanning(frame_len)
            f = np.fft.rfft(windowed, n=2 * frame_len)
            acf = np.fft.irfft(f * np.conj(f))[:frame_len]
            if acf[0] <= 0:
                continue
            acf_norm = acf / acf[0]
            peak_idx = min_lag + int(np.argmax(acf_norm[min_lag:max_lag]))
            if acf_norm[peak_idx] > 0.35:
                f0_estimates.append(sample_rate / float(peak_idx))

        if not f0_estimates:
            return "female"
        median_f0 = float(np.median(f0_estimates))
        return "male" if median_f0 < 168.0 else "female"
    except Exception:
        return "female"


def _split_numbered_lines(full_translated, expected_count):
    result_map = {}
    parts = re.split(r'\[\s*#\s*(\d+)\s*#\s*\]', full_translated)
    for p_idx in range(1, len(parts) - 1, 2):
        try:
            line_num = int(parts[p_idx])
            line_val = parts[p_idx + 1].strip()
            result_map[line_num] = line_val
        except Exception:
            pass
    if len(result_map) >= max(1, int(expected_count * 0.75)):
        return [result_map.get(i, "") for i in range(expected_count)]
    return []


def _get_edge_translate_token():
    for attempt in range(2):
        try:
            auth_req = urllib.request.Request(
                "https://edge.microsoft.com/translate/auth",
                headers={"User-Agent": _BROWSER_UA},
            )
            with urllib.request.urlopen(auth_req, timeout=12, context=_SSL_CTX) as resp:
                tok = resp.read().decode("utf-8").strip()
                if tok:
                    return tok
        except Exception as e:
            global _LAST_TRANSLATE_ERROR
            _LAST_TRANSLATE_ERROR = f"EdgeAuth: {type(e).__name__}"
            time.sleep(0.4 * (attempt + 1))
    return ""


def _microsoft_edge_translate(texts, src_lang="auto", token=""):
    if not texts:
        return []
    global _LAST_TRANSLATE_ERROR
    tok = token or _get_edge_translate_token()
    if not tok:
        return []

    sl_map = {"zh": "zh-Hans", "zh-CN": "zh-Hans", "zh-TW": "zh-Hant", "auto": ""}
    sl = sl_map.get(src_lang, src_lang)
    from_param = f"&from={urllib.parse.quote(sl)}" if sl else ""
    url = f"https://api-edge.cognitive.microsofttranslator.com/translate?api-version=3.0&to=km{from_param}"

    payload_items = [{"Text": (t or "").strip()} for t in texts]
    body = json.dumps(payload_items, ensure_ascii=False).encode("utf-8")

    for attempt in range(2):
        try:
            trans_req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json; charset=UTF-8",
                    "User-Agent": _BROWSER_UA,
                },
            )
            with urllib.request.urlopen(trans_req, timeout=20, context=_SSL_CTX) as resp2:
                res_data = json.loads(resp2.read().decode("utf-8"))

            out_list = []
            for idx, item in enumerate(res_data):
                if not (texts[idx] or "").strip():
                    out_list.append("")
                    continue
                translations = item.get("translations", [])
                out_list.append(translations[0].get("text", "").strip() if translations else "")
            return out_list
        except Exception as e:
            _LAST_TRANSLATE_ERROR = f"MS-Edge: {type(e).__name__}"
            tok = _get_edge_translate_token() or tok
            time.sleep(0.5 * (attempt + 1))

    return []


def _google_batch_translate(texts, src_lang="auto"):
    if not texts:
        return []
    global _LAST_TRANSLATE_ERROR

    sl_map = {"zh": "zh-CN", "zh-Hans": "zh-CN", "zh-Hant": "zh-TW", "auto": "auto"}
    sl = sl_map.get(src_lang, src_lang)

    tagged_lines = [f"[#{idx}#] {re.sub(r'\\s+', ' ', (t or '')).strip()}" for idx, t in enumerate(texts)]
    joined_payload = "\n".join(tagged_lines)
    post_data = urllib.parse.urlencode({"q": joined_payload}).encode("utf-8")

    endpoints = [
        f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl={urllib.parse.quote(sl)}&tl=km",
        f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={urllib.parse.quote(sl)}&tl=km&dt=t",
    ]

    for url in endpoints:
        try:
            req = urllib.request.Request(
                url,
                data=post_data,
                headers={
                    "User-Agent": _BROWSER_UA,
                    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                },
            )
            with urllib.request.urlopen(req, timeout=20, context=_SSL_CTX) as resp:
                raw = json.loads(resp.read().decode("utf-8"))

            full_translated = ""
            if isinstance(raw, list) and raw:
                if isinstance(raw[0], list) and raw[0] and isinstance(raw[0][0], list):
                    full_translated = "".join(part[0] for part in raw[0] if part and part[0])
                elif isinstance(raw[0], list) and raw[0] and isinstance(raw[0][0], str):
                    full_translated = raw[0][0]
                elif isinstance(raw[0], str):
                    full_translated = raw[0]

            parsed = _split_numbered_lines(full_translated, len(texts))
            if parsed:
                return parsed
        except Exception as e:
            _LAST_TRANSLATE_ERROR = f"GoogleBatch: {type(e).__name__}"
            time.sleep(0.4)

    return []


def _lingva_batch_translate(texts, src_lang="auto"):
    """ប្រើ Lingva Proxy (Server បកប្រែឯករាជ្យ មិនជាប់ IP Ban របស់ Render.com)"""
    if not texts:
        return []
    global _LAST_TRANSLATE_ERROR

    sl_map = {"zh-CN": "zh", "zh-TW": "zh_HANT", "zh-Hans": "zh", "zh-Hant": "zh_HANT", "auto": "auto"}
    sl = sl_map.get(src_lang, src_lang)

    tagged_lines = [f"[#{idx}#] {re.sub(r'\\s+', ' ', (t or '')).strip()}" for idx, t in enumerate(texts)]
    joined_payload = "\n".join(tagged_lines)
    encoded_q = urllib.parse.quote(joined_payload, safe="")

    mirrors = [
        f"https://lingva.ml/api/v1/{sl}/km/{encoded_q}",
        f"https://lingva.lunar.icu/api/v1/{sl}/km/{encoded_q}",
    ]
    for url in mirrors:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _BROWSER_UA})
            with urllib.request.urlopen(req, timeout=20, context=_SSL_CTX) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            tr_text = data.get("translation", "")
            parsed = _split_numbered_lines(tr_text, len(texts))
            if parsed:
                return parsed
        except Exception as e:
            _LAST_TRANSLATE_ERROR = f"Lingva: {type(e).__name__}"
            time.sleep(0.3)
    return []


def _translate_to_khmer(texts, src_lang="auto"):
    """ប្រព័ន្ធបកប្រែ ៤ ជាន់ (Edge Batch -> Google Batch -> Lingva Proxy -> MyMemory)"""
    if not texts:
        return []
    if src_lang == "km":
        return [_clean_khmer_subtitle_text(t) for t in texts]

    translated_all = []
    chunk_size = 15
    edge_token = _get_edge_translate_token()

    for i in range(0, len(texts), chunk_size):
        chunk = texts[i:i + chunk_size]

        # ១. Microsoft Edge Batch
        res_chunk = _microsoft_edge_translate(chunk, src_lang=src_lang, token=edge_token) if edge_token else []

        # ២. Google Batch (clients5 + gtx)
        if len(res_chunk) != len(chunk) or not any(_contains_khmer(x) for x in res_chunk):
            res_chunk = _google_batch_translate(chunk, src_lang=src_lang)

        # ៣. Lingva Cloud Proxy (ការពារពេល IP របស់ Render ជាប់ Rate Limit)
        if len(res_chunk) != len(chunk) or not any(_contains_khmer(x) for x in res_chunk):
            res_chunk = _lingva_batch_translate(chunk, src_lang=src_lang)

        # ៤. MyMemory (បម្រុងចុងក្រោយ)
        if len(res_chunk) != len(chunk) or not any(_contains_khmer(x) for x in res_chunk):
            res_chunk = []
            mm_src = "zh-CN" if src_lang in ("zh", "zh-CN", "auto") else src_lang
            for orig in chunk:
                clean_src = (orig or "").strip()
                if not clean_src:
                    res_chunk.append("")
                    continue
                try:
                    mm_out = MyMemoryTranslator(source=mm_src, target="km-KH").translate(clean_src[:450])
                    res_chunk.append(mm_out if _contains_khmer(mm_out) else "")
                    time.sleep(0.5)
                except Exception as e_mm:
                    global _LAST_TRANSLATE_ERROR
                    _LAST_TRANSLATE_ERROR = f"MyMemory: {type(e_mm).__name__}"
                    res_chunk.append("")
                    break

        for orig, trans in zip(chunk, res_chunk if len(res_chunk) == len(chunk) else [""] * len(chunk)):
            final_line = _clean_khmer_subtitle_text(trans if _contains_khmer(trans) else orig)
            translated_all.append(final_line)

        if i + chunk_size < len(texts):
            time.sleep(0.25)

    if sum(1 for t in translated_all if _contains_khmer(t)) == 0:
        sample_src = texts[0][:60] if texts else ""
        detail = f" | មូលហេតុ៖ {_LAST_TRANSLATE_ERROR}" if _LAST_TRANSLATE_ERROR else ""
        raise RuntimeError(
            f"មិនអាចបកប្រែអត្ថបទទៅជាភាសាខ្មែរបានទេ! (អត្ថបទដើម៖ '{sample_src}'{detail})"
        )

    return translated_all


def _merge_close_whisper_segments(raw_segments):
    merged = []
    for seg in raw_segments:
        txt = (seg.text or "").strip()
        if not txt:
            continue
        st = float(seg.start)
        en = float(seg.end)
        if (
            merged
            and (st - merged[-1][1]) < 0.45
            and (en - merged[-1][0]) < 8.5
            and len(merged[-1][2]) < 110
        ):
            prev_st, _, prev_txt = merged[-1]
            merged[-1] = (prev_st, en, f"{prev_txt} {txt}")
        else:
            merged.append((st, en, txt))
    return merged


def _parse_srt_blocks(srt_text):
    time_pattern = re.compile(
        r'(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})'
    )
    items = []
    cur_start = None
    cur_end = None
    cur_lines = []

    def _flush():
        nonlocal cur_start, cur_end, cur_lines
        if cur_start is not None and cur_lines:
            joined = " ".join(cur_lines).strip()
            role_key, clean_line = _extract_line_speaker(joined)
            clean_line = _strip_speaker_tags(clean_line)
            if clean_line:
                items.append((cur_start, cur_end, role_key, clean_line))
        cur_start = None
        cur_end = None
        cur_lines = []

    for raw_line in (srt_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        m = time_pattern.search(line)
        if m:
            _flush()
            h1, m1, s1, ms1, h2, m2, s2, ms2 = map(int, m.groups())
            cur_start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
            cur_end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
            continue
        if re.match(r'^\d+$', line) and cur_start is None:
            continue
        if cur_start is not None:
            cur_lines.append(line)

    _flush()
    return items


def _resolve_video_voice_role(voice_choice, tag_role):
    if "ប្រុស" in voice_choice and "Auto" not in voice_choice:
        return "male"
    if "ស្រី" in voice_choice and "Auto" not in voice_choice:
        return "female"
    if tag_role in CHARACTER_PRESETS:
        return tag_role
    return "female"


def _estimate_target_tts_rate(khmer_text, max_sec, base_rate):
    if max_sec <= 0.3:
        return base_rate
    est_duration = len(khmer_text) / 13.5
    if est_duration <= max_sec * 0.92:
        return base_rate
    ratio = est_duration / max_sec
    extra_pct = int(round((ratio - 1.0) * 95))
    return max(-10, min(35, base_rate + extra_pct))


async def _download_single_tts_async(sem, text, voice_name, rate_str, pitch_str, raw_mp3):
    global _LAST_TTS_ERROR
    async with sem:
        await asyncio.sleep(random.uniform(0.03, 0.15))
        for attempt in range(4):
            use_rate = rate_str if attempt < 2 else "+0%"
            use_pitch = pitch_str if attempt < 2 else "+0Hz"
            try:
                if use_pitch != "+0Hz":
                    communicate = edge_tts.Communicate(text, voice_name, rate=use_rate, pitch=use_pitch)
                elif use_rate != "+0%":
                    communicate = edge_tts.Communicate(text, voice_name, rate=use_rate)
                else:
                    communicate = edge_tts.Communicate(text, voice_name)
                await communicate.save(raw_mp3)
                if os.path.exists(raw_mp3) and os.path.getsize(raw_mp3) > 100:
                    return raw_mp3
            except Exception as err:
                _LAST_TTS_ERROR = f"{type(err).__name__}: {err}"
            await asyncio.sleep(0.45 * (attempt + 1) + random.uniform(0.1, 0.3))
    return None


async def _download_batch_tts_async(download_jobs):
    sem = asyncio.Semaphore(5)
    coros = [
        _download_single_tts_async(sem, text, voice_name, rate_str, pitch_str, raw_mp3)
        for (_, text, voice_name, rate_str, pitch_str, raw_mp3) in download_jobs
    ]
    return await asyncio.gather(*coros)


def _decode_mp3_to_mono_44k(mp3_path):
    if av is not None:
        try:
            resampler = av.AudioResampler(format="flt", layout="mono", rate=44100)
            chunks = []
            with av.open(mp3_path) as container:
                for frame in container.decode(audio=0):
                    for rframe in resampler.resample(frame):
                        if rframe is not None:
                            chunks.append(rframe.to_ndarray().reshape(-1))
                for rframe in resampler.resample(None):
                    if rframe is not None:
                        chunks.append(rframe.to_ndarray().reshape(-1))
            if chunks:
                arr = np.concatenate(chunks).astype(np.float32)
                if len(arr) > 440 and float(np.max(np.abs(arr))) > 0.002:
                    return arr
        except Exception:
            pass

    res = subprocess.run(
        [
            FFMPEG_EXE, "-y", "-i", mp3_path,
            "-f", "f32le", "-acodec", "pcm_f32le", "-ar", "44100", "-ac", "1", "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if res.stdout:
        return np.frombuffer(res.stdout, dtype=np.float32).copy()
    return np.zeros(0, dtype=np.float32)


def _time_stretch_to_fit(samples, max_sec, sr=44100):
    current_sec = len(samples) / float(sr)
    if current_sec <= max_sec or max_sec <= 0.2:
        return samples

    speed_ratio = min((current_sec / max_sec) * 1.02, 1.65)
    pcm16 = (np.clip(samples, -0.98, 0.98) * 32767.0).astype(np.int16)
    cmd = [
        FFMPEG_EXE, "-y",
        "-f", "s16le", "-ar", str(sr), "-ac", "1", "-i", "pipe:0",
        "-filter:a", f"atempo={speed_ratio:.4f}",
        "-f", "f32le", "-ar", str(sr), "-ac", "1", "pipe:1",
    ]
    res = subprocess.run(cmd, input=pcm16.tobytes(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if res.stdout:
        stretched = np.frombuffer(res.stdout, dtype=np.float32).copy()
        if len(stretched) > 0:
            return stretched
    return samples


def _process_decoded_clip_worker(args):
    raw_mp3, max_playable_sec = args
    if not raw_mp3 or not os.path.exists(raw_mp3):
        return None

    samples = _decode_mp3_to_mono_44k(raw_mp3)
    try:
        os.remove(raw_mp3)
    except OSError:
        pass

    if len(samples) < 440 or float(np.max(np.abs(samples))) < 0.002:
        return None

    active = np.where(np.abs(samples) > 0.008)[0]
    if len(active) > 0:
        s_idx = max(0, int(active[0]) - 550)
        e_idx = min(len(samples), int(active[-1]) + 900)
        samples = samples[s_idx:e_idx]

    if max_playable_sec is not None:
        max_samples = int(max_playable_sec * 44100)
        if len(samples) > max_samples:
            samples = _time_stretch_to_fit(samples, max_playable_sec, sr=44100)
            if len(samples) > max_samples:
                samples = samples[:max_samples].copy()

    peak = float(np.max(np.abs(samples)))
    if peak > 0.001:
        samples = samples * (0.85 / peak)

    fi = min(len(samples), 660)
    if fi > 1:
        samples[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)
    fo = min(len(samples), 1320)
    if fo > 1:
        samples[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)

    return samples


def _build_mastered_mp3_from_timeline(timed_arrays, total_sec, work_dir, out_mp3_path):
    sr = 44100
    total_samples = int((max(1.0, total_sec) + 1.0) * sr)
    timeline = np.zeros(total_samples, dtype=np.float32)

    for st_sec, arr in timed_arrays:
        if arr is None or len(arr) == 0:
            continue
        st_idx = max(0, int(st_sec * sr))
        en_idx = st_idx + len(arr)
        if en_idx > len(timeline):
            timeline = np.pad(timeline, (0, en_idx - len(timeline) + sr), mode="constant")
        timeline[st_idx:en_idx] += arr

    timeline = np.clip(timeline, -0.98, 0.98)
    pcm16 = (timeline * 32767.0).astype(np.int16)
    del timeline
    gc.collect()

    merged_wav = os.path.join(work_dir, "merged_fast.wav")
    with wave.open(merged_wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16.tobytes())
    del pcm16
    gc.collect()

    mastering_af = (
        "highpass=f=85,"
        "equalizer=f=240:t=q:w=1.2:g=2.5,"
        "equalizer=f=3200:t=q:w=1.5:g=-1.5,"
        "acompressor=threshold=-18dB:ratio=2.5:attack=15:release=120:makeup=2,"
        "alimiter=limit=0.92"
    )
    subprocess.run(
        [
            FFMPEG_EXE, "-y", "-i", merged_wav,
            "-af", mastering_af,
            "-ac", "2", "-ar", "44100", "-b:a", "192k", out_mp3_path,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    if not os.path.exists(out_mp3_path):
        raise RuntimeError("បរាជ័យក្នុងការរក្សាទុកឯកសារសំឡេង MP3!")
    return out_mp3_path


def _synthesize_dubbed_track(srt_items, total_duration_sec, voice_choice, work_dir, out_mp3_path, progress_cb=None):
    download_jobs = []
    decode_meta = []
    start_times = []

    for i, (start_sec, end_sec, tag_role, clean_text) in enumerate(srt_items):
        idx = i + 1
        role_key = _resolve_video_voice_role(voice_choice, tag_role)
        normalized_for_tts = _prepare_smooth_khmer_tts(clean_text)
        if not normalized_for_tts:
            continue

        if i + 1 < len(srt_items) and srt_items[i + 1][0] > start_sec:
            max_playable_sec = max(0.55, (srt_items[i + 1][0] - start_sec) - 0.04)
        else:
            max_playable_sec = max(0.55, min(total_duration_sec - start_sec, (end_sec - start_sec) + 0.8))

        voice_name, preset_pitch_hz, preset_rate, _ = CHARACTER_PRESETS.get(
            role_key, CHARACTER_PRESETS["female"]
        )
        smart_rate = _estimate_target_tts_rate(normalized_for_tts, max_playable_sec, preset_rate)
        rate_str = f"{smart_rate:+d}%"
        pitch_str = f"{preset_pitch_hz:+d}Hz"
        raw_mp3 = os.path.join(work_dir, f"raw_{idx}.mp3")

        download_jobs.append((idx, normalized_for_tts, voice_name, rate_str, pitch_str, raw_mp3))
        decode_meta.append(max_playable_sec)
        start_times.append(start_sec)

    if not download_jobs:
        raise RuntimeError("មិនមានអត្ថបទខ្មែរសម្រាប់បង្កើតសំឡេងទេ!")

    if progress_cb:
        progress_cb(0.55, desc=f"🗣️ កំពុងទាញសំឡេង Neural ({len(download_jobs)} ឃ្លា)...")

    loop = asyncio.new_event_loop()
    try:
        downloaded_paths = loop.run_until_complete(_download_batch_tts_async(download_jobs))
    finally:
        loop.close()

    if progress_cb:
        progress_cb(0.75, desc="🎚️ កំពុងលាយ និងតម្រៀបសំឡេងឱ្យត្រូវតាមម៉ោង...")

    decode_tasks = list(zip(downloaded_paths, decode_meta))
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(_process_decoded_clip_worker, decode_tasks))

    ready_arrays = [(st, arr) for st, arr in zip(start_times, results) if arr is not None and len(arr) > 0]
    if not ready_arrays:
        err_detail = f" ({_LAST_TTS_ERROR})" if _LAST_TTS_ERROR else ""
        raise RuntimeError(f"មិនអាចភ្ជាប់ទៅ Microsoft Neural Voice បានទេ! សូមពិនិត្យអ៊ីនធឺណិតរបស់អ្នក{err_detail}")

    return _build_mastered_mp3_from_timeline(ready_arrays, total_duration_sec, work_dir, out_mp3_path)


def _render_final_video(video_path, voice_mp3, clean_srt_path, orig_vol, burn_sub, out_mp4_path):
    has_orig_audio = _has_audio_stream(video_path) and float(orig_vol) > 0.001

    vf_args = []
    if burn_sub and clean_srt_path and os.path.exists(clean_srt_path) and os.path.getsize(clean_srt_path) > 5:
        esc_srt = os.path.abspath(clean_srt_path).replace("\\", "/").replace(":", "\\:").replace("'", "'\\''")
        style = (
            "FontName=Kantumruy Pro,FontSize=18,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,BackColour=&H80000000,BorderStyle=1,"
            "Outline=2,Shadow=1,MarginV=26,Alignment=2"
        )
        vf_args = ["-vf", f"subtitles='{esc_srt}':force_style='{style}'"]

    if not vf_args:
        vcodec_args = ["-c:v", "copy"]
    elif sys.platform == "darwin":
        vcodec_args = ["-c:v", "h264_videotoolbox", "-q:v", "65", "-pix_fmt", "yuv420p"]
    else:
        vcodec_args = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-threads", "1", "-pix_fmt", "yuv420p"]

    def _build_cmd(video_codec, video_filter):
        if has_orig_audio:
            vol_val = max(0.0, min(1.5, float(orig_vol)))
            filter_complex = (
                f"[0:a]volume={vol_val:.2f}[bg];"
                f"[1:a]volume=1.20[voice];"
                f"[bg][voice]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
            )
            return [
                FFMPEG_EXE, "-y",
                "-i", video_path,
                "-i", voice_mp3,
                "-filter_complex", filter_complex,
                "-map", "0:v:0",
                "-map", "[aout]",
                *video_filter,
                *video_codec,
                "-c:a", "aac", "-b:a", "192k",
                "-shortest", out_mp4_path,
            ]
        return [
            FFMPEG_EXE, "-y",
            "-i", video_path,
            "-i", voice_mp3,
            "-map", "0:v:0",
            "-map", "1:a:0",
            *video_filter,
            *video_codec,
            "-c:a", "aac", "-b:a", "192k",
            "-shortest", out_mp4_path,
        ]

    res = subprocess.run(_build_cmd(vcodec_args, vf_args), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    if not os.path.exists(out_mp4_path) or os.path.getsize(out_mp4_path) < 1000:
        cpu_codec = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-threads", "1", "-pix_fmt", "yuv420p"]
        simple_vf = []
        if vf_args:
            esc_srt = os.path.abspath(clean_srt_path).replace("\\", "/").replace(":", "\\:").replace("'", "'\\''")
            simple_vf = ["-vf", f"subtitles='{esc_srt}'"]
        res = subprocess.run(_build_cmd(cpu_codec, simple_vf), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    if not os.path.exists(out_mp4_path) or os.path.getsize(out_mp4_path) < 1000:
        raise RuntimeError(f"បរាជ័យក្នុងការផលិតវីដេអូ MP4! {res.stderr[-250:] if res.stderr else ''}")

    return out_mp4_path


def one_click_auto_dub(
    video_path,
    src_lang="auto",
    voice_choice="Auto ប្រុស/ស្រី (ស្វ័យប្រវត្តិ)",
    orig_vol=0.25,
    burn_sub=True,
    progress_cb=None,
):
    if not video_path or not os.path.exists(video_path):
        raise RuntimeError("រកមិនឃើញឯកសារវីដេអូទេ!")

    with KeepMacAwake():
        job_id = datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
        work_dir = os.path.join("temp", f"vid_{job_id}")
        os.makedirs(work_dir, exist_ok=True)
        os.makedirs("output", exist_ok=True)

        try:
            print(f"[Soknouch AI] Start job {job_id}", flush=True)
            _save_job_state({"job_id": job_id, "status": "running", "step": "extracting_audio"})

            video_dur = _get_media_duration(video_path)
            if video_dur <= 0:
                video_dur = 10.0

            if progress_cb:
                progress_cb(0.10, desc="🎧 កំពុងទាញយកសំឡេងចេញពីវីដេអូ...")

            extracted_wav = os.path.join(work_dir, "extracted_16k.wav")
            subprocess.run(
                [
                    FFMPEG_EXE, "-y", "-i", video_path,
                    "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", extracted_wav,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            if not os.path.exists(extracted_wav):
                raise RuntimeError("វីដេអូនេះមិនមានសំឡេងនិយាយសម្រាប់បកប្រែទេ!")

            if progress_cb:
                progress_cb(0.22, desc="⚡ កំពុងស្តាប់ និងបំបែកឃ្លានិយាយ (Whisper AI)...")

            gc.collect()
            model = _get_whisper_model()
            lang_arg = None if (not src_lang or src_lang == "auto") else src_lang
            init_prompt = "以下是普通话的句子，请使用简体中文和标点符号。" if lang_arg in (None, "zh", "zh-CN") else None

            segments_gen, _ = model.transcribe(
                extracted_wav,
                language=lang_arg,
                initial_prompt=init_prompt,
                beam_size=1,
                best_of=1,
                condition_on_previous_text=False,
                vad_filter=True,
                vad_parameters=dict(min_silence_duration_ms=500, speech_pad_ms=150),
            )
            merged_segments = _merge_close_whisper_segments(list(segments_gen))
            gc.collect()
            print(f"[Soknouch AI] Transcribed {len(merged_segments)} segments", flush=True)

            if not merged_segments:
                raise RuntimeError("រកមិនឃើញសំឡេងមនុស្សនិយាយក្នុងវីដេអូនេះទេ!")

            if progress_cb:
                progress_cb(0.42, desc=f"🌏 កំពុងបកប្រែ {len(merged_segments)} ឃ្លាទៅជាភាសាខ្មែរ...")

            source_texts = [seg[2] for seg in merged_segments]
            khmer_texts = _translate_to_khmer(source_texts, src_lang=src_lang)
            print(f"[Soknouch AI] Translated {len(khmer_texts)} lines", flush=True)

            use_fixed_male = "ប្រុស" in voice_choice and "Auto" not in voice_choice
            use_fixed_female = "ស្រី" in voice_choice and "Auto" not in voice_choice

            samples_16k = None
            sr_16k = 16000
            if not use_fixed_male and not use_fixed_female:
                with wave.open(extracted_wav, "rb") as wf:
                    sr_16k = wf.getframerate()
                    samples_16k = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32)

            srt_items = []
            tagged_blocks = []
            clean_blocks = []
            block_idx = 1

            for (st, en, _), km_txt in zip(merged_segments, khmer_texts):
                clean_km = _clean_khmer_subtitle_text(_strip_speaker_tags(km_txt))
                if not clean_km:
                    continue

                if use_fixed_male:
                    role_key = "male"
                elif use_fixed_female:
                    role_key = "female"
                else:
                    role_key = _estimate_segment_gender(samples_16k, sr_16k, st, en)

                tag_label = "[ប្រុស]" if role_key == "male" else "[ស្រី]"
                ts_line = f"{_format_srt_timestamp(st)} --> {_format_srt_timestamp(en)}"

                srt_items.append((st, en, role_key, clean_km))
                tagged_blocks.append(f"{block_idx}\n{ts_line}\n{tag_label} {clean_km}")
                clean_blocks.append(f"{block_idx}\n{ts_line}\n{clean_km}")
                block_idx += 1

            if samples_16k is not None:
                del samples_16k
                gc.collect()

            if not srt_items:
                raise RuntimeError("មិនអាចបង្កើតអត្ថបទបកប្រែខ្មែរបានទេ!")

            tagged_srt_text = "\n\n".join(tagged_blocks) + "\n"
            clean_srt_text = "\n\n".join(clean_blocks) + "\n"

            out_srt = os.path.abspath(f"output/khmer_sub_{job_id}.srt")
            with open(out_srt, "w", encoding="utf-8") as f:
                f.write(clean_srt_text)

            _save_job_state({"job_id": job_id, "status": "running", "step": "synthesizing_voice"})

            out_mp3 = os.path.abspath(f"output/khmer_dub_{job_id}.mp3")
            _synthesize_dubbed_track(
                srt_items=srt_items,
                total_duration_sec=video_dur,
                voice_choice=voice_choice,
                work_dir=work_dir,
                out_mp3_path=out_mp3,
                progress_cb=progress_cb,
            )

            if progress_cb:
                progress_cb(0.90, desc="🎬 កំពុងបញ្ចូលសំឡេងខ្មែរទៅក្នុងវីដេអូ...")

            _save_job_state({"job_id": job_id, "status": "running", "step": "rendering_video"})

            out_mp4 = os.path.abspath(f"output/khmer_video_{job_id}.mp4")
            _render_final_video(
                video_path=video_path,
                voice_mp3=out_mp3,
                clean_srt_path=out_srt,
                orig_vol=orig_vol,
                burn_sub=burn_sub,
                out_mp4_path=out_mp4,
            )

            _save_job_state({
                "job_id": job_id,
                "status": "done",
                "out_mp4": out_mp4,
                "out_mp3": out_mp3,
                "out_srt": out_srt,
                "tagged_srt": tagged_srt_text,
            })

            if progress_cb:
                progress_cb(1.0, desc="✅ រួចរាល់ ១០០%!")

            print(f"[Soknouch AI] Finished job {job_id}", flush=True)
            return out_mp4, out_mp3, out_srt, tagged_srt_text
        except Exception as err:
            print(f"[Soknouch AI ERROR] {type(err).__name__}: {err}", flush=True)
            _save_job_state({"job_id": job_id, "status": "error", "error": str(err)})
            raise
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            gc.collect()


def rebuild_from_edited_srt(
    video_path,
    edited_srt_text,
    voice_choice="Auto ប្រុស/ស្រី (ស្វ័យប្រវត្តិ)",
    orig_vol=0.25,
    burn_sub=True,
    regenerate_voice=True,
    cached_audio_path=None,
    progress_cb=None,
):
    if not video_path or not os.path.exists(video_path):
        raise RuntimeError("រកមិនឃើញឯកសារវីដេអូទេ!")
    if not edited_srt_text or not edited_srt_text.strip():
        raise RuntimeError("ប្រអប់អត្ថបទ SRT នៅទទេ!")

    with KeepMacAwake():
        job_id = datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
        work_dir = os.path.join("temp", f"redub_{job_id}")
        os.makedirs(work_dir, exist_ok=True)
        os.makedirs("output", exist_ok=True)

        try:
            _save_job_state({"job_id": job_id, "status": "running", "step": "rebuilding_srt"})

            video_dur = _get_media_duration(video_path)
            if video_dur <= 0:
                video_dur = 10.0

            parsed_items = _parse_srt_blocks(edited_srt_text)
            if not parsed_items:
                raise RuntimeError("ទម្រង់ SRT មិនត្រឹមត្រូវទេ! សូមពិនិត្យម៉ោង 00:00:00,000 --> 00:00:02,000 ឡើងវិញ។")

            if progress_cb:
                progress_cb(0.25, desc="📝 កំពុងរៀបចំអក្សររត់ SRT ថ្មី...")

            clean_blocks = []
            for idx, (st, en, _, clean_line) in enumerate(parsed_items, start=1):
                ts_line = f"{_format_srt_timestamp(st)} --> {_format_srt_timestamp(en)}"
                clean_blocks.append(f"{idx}\n{ts_line}\n{_clean_khmer_subtitle_text(clean_line)}")

            out_srt = os.path.abspath(f"output/khmer_sub_{job_id}.srt")
            with open(out_srt, "w", encoding="utf-8") as f:
                f.write("\n\n".join(clean_blocks) + "\n")

            if regenerate_voice or not cached_audio_path or not os.path.exists(cached_audio_path):
                out_mp3 = os.path.abspath(f"output/khmer_dub_{job_id}.mp3")
                _synthesize_dubbed_track(
                    srt_items=parsed_items,
                    total_duration_sec=video_dur,
                    voice_choice=voice_choice,
                    work_dir=work_dir,
                    out_mp3_path=out_mp3,
                    progress_cb=progress_cb,
                )
            else:
                out_mp3 = cached_audio_path

            if progress_cb:
                progress_cb(0.88, desc="🎬 កំពុងបង្កើតវីដេអូថ្មី...")

            out_mp4 = os.path.abspath(f"output/khmer_video_{job_id}.mp4")
            _render_final_video(
                video_path=video_path,
                voice_mp3=out_mp3,
                clean_srt_path=out_srt,
                orig_vol=orig_vol,
                burn_sub=burn_sub,
                out_mp4_path=out_mp4,
            )

            _save_job_state({
                "job_id": job_id,
                "status": "done",
                "out_mp4": out_mp4,
                "out_mp3": out_mp3,
                "out_srt": out_srt,
                "tagged_srt": edited_srt_text,
            })

            if progress_cb:
                progress_cb(1.0, desc="✅ រួចរាល់ ១០០%!")

            return out_mp4, out_mp3, out_srt
        except Exception as err:
            print(f"[Soknouch AI ERROR] {type(err).__name__}: {err}", flush=True)
            _save_job_state({"job_id": job_id, "status": "error", "error": str(err)})
            raise
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            gc.collect()
