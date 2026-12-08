import os
import re
import time
import uuid
import wave
import shutil
import asyncio
import datetime
import threading
import subprocess
import concurrent.futures
import ssl
import certifi
import numpy as np
import imageio_ffmpeg
import edge_tts

try:
    import av
except ImportError:
    av = None

try:
    from text_normalizer import normalize_khmer_text
except ImportError:
    def normalize_khmer_text(text):
        cleaned = re.sub(r'[។៕៖ៗ\?\!\,\.\;\:\"\'\(\)\[\]\{\}]+', ' ', text or "")
        return re.sub(r'\s+', ' ', cleaned).strip()

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

FFMPEG_EXE = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()

os.makedirs("output", exist_ok=True)
os.makedirs("temp", exist_ok=True)

_TTS_NET_SEMAPHORE = threading.Semaphore(5)
_LAST_TTS_ERROR = ""


class KeepMacAwake:
    """ការពារកុំឱ្យ MacBook ចូល Sleep ពេលកំពុងបង្កើតសំឡេង"""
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


def get_last_tts_error():
    return _LAST_TTS_ERROR


CHARACTER_PRESETS = {
    "male": ("km-KH-PisethNeural", 0, 0, "ប្រុស"),
    "female": ("km-KH-SreymomNeural", 0, 0, "ស្រី"),
    "elder_male": ("km-KH-PisethNeural", -10, -4, "តួចាស់"),
    "villain_male": ("km-KH-PisethNeural", -7, 4, "តួអាក្រក់"),
    "young_male": ("km-KH-PisethNeural", 8, 5, "យុវជន"),
    "young_female": ("km-KH-SreymomNeural", 10, 4, "ក្មេងស្រី"),
    "elder_female": ("km-KH-SreymomNeural", -7, -3, "ស្រ្តីចំណាស់"),
    "narrator": ("km-KH-PisethNeural", -2, 3, "អ្នកនិទាន"),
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


def get_media_duration(file_path):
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


def _extract_line_speaker(line):
    for role_key, pattern in SPEAKER_TAG_PATTERNS:
        if pattern.match(line):
            return role_key, pattern.sub("", line).strip()
    return None, line.strip()


def _prepare_smooth_khmer_tts(text):
    cleaned = normalize_khmer_text(text)
    if not cleaned:
        return ""
    for w in [" តែ ", " ព្រោះ ", " ចឹង ", " ហើយ ", " ប៉ុន្តែ ", " ដូច្នេះ ", " អញ្ចឹង "]:
        cleaned = cleaned.replace(w, f",{w}")
    words = cleaned.split(" ")
    if len(words) > 10:
        mid = len(words) // 2
        words[mid] = words[mid] + ","
        cleaned = " ".join(words)
    return cleaned.strip()


def _parse_input_script(raw_text):
    time_pattern = re.compile(
        r'(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})'
    )

    if time_pattern.search(raw_text):
        srt_items = []
        current_start = None
        current_end = None
        current_lines = []

        def _flush_block():
            nonlocal current_start, current_end, current_lines
            if current_start is not None and current_lines:
                joined = " ".join(current_lines).strip()
                role_key, clean_txt = _extract_line_speaker(joined)
                tts_txt = _prepare_smooth_khmer_tts(clean_txt)
                if tts_txt:
                    srt_items.append((current_start, current_end, tts_txt, role_key))
            current_start = None
            current_end = None
            current_lines = []

        for raw_line in raw_text.splitlines():
            line = raw_line.strip()
            if not line:
                _flush_block()
                continue

            m = time_pattern.search(line)
            if m:
                _flush_block()
                h1, m1, s1, ms1, h2, m2, s2, ms2 = map(int, m.groups())
                current_start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
                current_end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
                continue

            if re.match(r'^\d+$', line) and current_start is None:
                continue

            if current_start is not None:
                current_lines.append(line)

        _flush_block()
        return "srt", srt_items

    plain_items = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        role_key, clean_txt = _extract_line_speaker(line)
        tts_txt = _prepare_smooth_khmer_tts(clean_txt)
        if tts_txt:
            plain_items.append((tts_txt, role_key))
    return "plain", plain_items


async def _run_edge_tts(text, voice_name, rate_str, out_mp3):
    if rate_str and rate_str != "+0%":
        communicate = edge_tts.Communicate(text, voice_name, rate=rate_str)
    else:
        communicate = edge_tts.Communicate(text, voice_name)
    await communicate.save(out_mp3)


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
            if chunks:
                return np.concatenate(chunks).astype(np.float32)
        except Exception:
            pass

    res = subprocess.run([
        FFMPEG_EXE, "-y", "-i", mp3_path,
        "-f", "f32le", "-acodec", "pcm_f32le", "-ar", "44100", "-ac", "1", "pipe:1"
    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if res.stdout:
        return np.frombuffer(res.stdout, dtype=np.float32).copy()
    return np.zeros(0, dtype=np.float32)


def _time_stretch_to_fit(samples, max_sec, sr=44100):
    """បង្កើនល្បឿនសំឡេងឱ្យចប់ទាន់ម៉ោង SRT ដោយមិនកាត់ពាក្យ និងមិនប្តូរសំនៀង (Pitch)"""
    current_sec = len(samples) / float(sr)
    if current_sec <= max_sec or max_sec <= 0.2:
        return samples

    speed_ratio = (current_sec / max_sec) * 1.02
    speed_ratio = min(speed_ratio, 1.48)

    pcm16 = (np.clip(samples, -0.98, 0.98) * 32767.0).astype(np.int16)
    cmd = [
        FFMPEG_EXE, "-y",
        "-f", "s16le", "-ar", str(sr), "-ac", "1", "-i", "pipe:0",
        "-filter:a", f"atempo={speed_ratio:.4f}",
        "-f", "f32le", "-ar", str(sr), "-ac", "1", "pipe:1"
    ]
    res = subprocess.run(cmd, input=pcm16.tobytes(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if res.stdout:
        stretched = np.frombuffer(res.stdout, dtype=np.float32).copy()
        if len(stretched) > 0:
            return stretched
    return samples


def _synthesize_clip_array_worker(task):
    global _LAST_TTS_ERROR
    idx, text, role_key, user_rate_pct, user_pitch_hz, max_playable_sec, temp_dir = task
    if not text:
        return None

    raw_mp3 = os.path.join(temp_dir, f"raw_{idx}.mp3")
    voice_name, preset_pitch, preset_rate, _ = CHARACTER_PRESETS.get(
        role_key, CHARACTER_PRESETS["female"]
    )

    total_rate = max(-35, min(35, preset_rate + int(user_rate_pct)))
    total_pitch = max(-20, min(20, preset_pitch + int(user_pitch_hz)))
    rate_str = f"{total_rate:+d}%"

    success = False
    for attempt in range(5):
        use_rate = rate_str if attempt < 2 else "+0%"
        with _TTS_NET_SEMAPHORE:
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(_run_edge_tts(text, voice_name, use_rate, raw_mp3))
                finally:
                    loop.close()
                if os.path.exists(raw_mp3) and os.path.getsize(raw_mp3) > 100:
                    success = True
                    break
            except Exception as err:
                _LAST_TTS_ERROR = f"{type(err).__name__}: {err}"
        time.sleep(0.30 * (attempt + 1))

    if not success:
        return None

    samples = _decode_mp3_to_mono_44k(raw_mp3)
    try:
        os.remove(raw_mp3)
    except OSError:
        pass

    if len(samples) < 440:
        return None

    active = np.where(np.abs(samples) > 0.008)[0]
    if len(active) > 0:
        s_idx = max(0, int(active[0]) - 660)
        e_idx = min(len(samples), int(active[-1]) + 1100)
        samples = samples[s_idx:e_idx]

    if total_pitch != 0 and len(samples) > 20:
        pitch_factor = max(0.88, min(1.12, 1.0 + (total_pitch * 0.006)))
        new_len = int(len(samples) / pitch_factor)
        if new_len > 20:
            old_x = np.linspace(0.0, 1.0, len(samples), dtype=np.float32)
            new_x = np.linspace(0.0, 1.0, new_len, dtype=np.float32)
            samples = np.interp(new_x, old_x, samples).astype(np.float32)

    if max_playable_sec is not None:
        max_samples = int(max_playable_sec * 44100)
        if len(samples) > max_samples:
            samples = _time_stretch_to_fit(samples, max_playable_sec, sr=44100)
            if len(samples) > max_samples:
                samples = samples[:max_samples].copy()

    fi = min(len(samples), 660)
    if fi > 1:
        samples[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)
    fo = min(len(samples), 1540)
    if fo > 1:
        samples[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)

    return samples * 1.18


def build_mastered_mp3_from_timeline(timed_arrays, total_sec, work_dir, out_mp3_path):
    sr = 44100
    if total_sec is not None and total_sec > 0:
        total_samples = int((total_sec + 1.0) * sr)
        timeline = np.zeros(total_samples, dtype=np.float32)
        for st_sec, arr in timed_arrays:
            if arr is None or len(arr) == 0:
                continue
            st_idx = max(0, int(st_sec * sr))
            en_idx = st_idx + len(arr)
            if en_idx > len(timeline):
                timeline = np.pad(timeline, (0, en_idx - len(timeline) + sr), mode="constant")
            timeline[st_idx:en_idx] += arr
    else:
        pause = np.zeros(int(0.28 * sr), dtype=np.float32)
        parts = []
        for i, (_, arr) in enumerate(timed_arrays):
            if arr is None or len(arr) == 0:
                continue
            parts.append(arr)
            if i < len(timed_arrays) - 1:
                parts.append(pause)
        timeline = np.concatenate(parts) if parts else np.zeros(sr, dtype=np.float32)

    timeline = np.clip(timeline, -0.98, 0.98)
    pcm16 = (timeline * 32767.0).astype(np.int16)

    merged_wav = os.path.join(work_dir, "merged_fast.wav")
    with wave.open(merged_wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16.tobytes())

    mastering_af = (
        "highpass=f=85,"
        "equalizer=f=240:t=q:w=1.2:g=2.5,"
        "equalizer=f=3200:t=q:w=1.5:g=-1.5,"
        "acompressor=threshold=-18dB:ratio=2.5:attack=15:release=120:makeup=2,"
        "alimiter=limit=0.92"
    )
    subprocess.run([
        FFMPEG_EXE, "-y", "-i", merged_wav,
        "-af", mastering_af,
        "-ac", "2", "-ar", "44100", "-b:a", "192k", out_mp3_path
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    if not os.path.exists(out_mp3_path):
        raise RuntimeError("បរាជ័យក្នុងការរក្សាទុកឯកសារសំឡេង MP3!")
    return out_mp3_path


def _resolve_default_role(voice_mode):
    if "តួចាស់" in voice_mode:
        return "elder_male"
    if "តួអាក្រក់" in voice_mode:
        return "villain_male"
    if "យុវជន" in voice_mode:
        return "young_male"
    if "ក្មេងស្រី" in voice_mode:
        return "young_female"
    if "ស្រ្តីចំណាស់" in voice_mode:
        return "elder_female"
    if "អ្នកនិទាន" in voice_mode:
        return "narrator"
    if "ប្រុស" in voice_mode or "Male" in voice_mode:
        return "male"
    return "female"


def generate_khmer_text_to_voice(
    khmer_text,
    voice_mode="Auto តាមស្លាកតួអង្គ ([ប្រុស], [ស្រី], [តួចាស់]...)",
    rate_pct=0,
    pitch_hz=0,
    progress_cb=None
):
    if not khmer_text or not khmer_text.strip():
        raise RuntimeError("សូមវាយបញ្ចូលអត្ថបទ SRT ឬ Upload ឯកសារ .SRT ជាមុនសិន!")

    with KeepMacAwake():
        if progress_cb:
            progress_cb(0.15, desc="🎙️ កំពុងវិភាគម៉ោង SRT និងស្លាកតួអង្គ...")

        use_tags = ("Auto" in voice_mode or "ស្លាក" in voice_mode)
        fixed_role = _resolve_default_role(voice_mode)

        mode, items = _parse_input_script(khmer_text)
        if not items:
            raise RuntimeError("រកមិនឃើញអត្ថបទខ្មែរសម្រាប់បង្កើតសំឡេងទេ!")

        job_id = datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
        work_dir = os.path.join("temp", f"tts_{job_id}")
        os.makedirs(work_dir, exist_ok=True)
        os.makedirs("output", exist_ok=True)

        tasks = []
        start_times = []
        role_counts = {}

        if mode == "srt":
            total_sec = max(end_s for _, end_s, _, _ in items) + 1.0
            for i, (start_sec, end_sec, txt, tag_role) in enumerate(items):
                idx = i + 1
                if use_tags and tag_role in CHARACTER_PRESETS:
                    role_key = tag_role
                elif not use_tags:
                    role_key = fixed_role
                else:
                    role_key = "female"

                label = CHARACTER_PRESETS[role_key][3]
                role_counts[label] = role_counts.get(label, 0) + 1

                if i + 1 < len(items) and items[i + 1][0] > start_sec:
                    max_playable_sec = max(0.60, (items[i + 1][0] - start_sec) + 0.12)
                else:
                    max_playable_sec = max(0.60, (end_sec - start_sec) + 1.0)

                tasks.append((idx, txt, role_key, rate_pct, pitch_hz, max_playable_sec, work_dir))
                start_times.append(start_sec)
        else:
            total_sec = None
            for i, (txt, tag_role) in enumerate(items):
                idx = i + 1
                if use_tags and tag_role in CHARACTER_PRESETS:
                    role_key = tag_role
                elif not use_tags:
                    role_key = fixed_role
                else:
                    role_key = "female"

                label = CHARACTER_PRESETS[role_key][3]
                role_counts[label] = role_counts.get(label, 0) + 1

                tasks.append((idx, txt, role_key, rate_pct, pitch_hz, None, work_dir))
                start_times.append(0.0)

        role_summary = ", ".join(f"{k}: {v}" for k, v in role_counts.items())
        if progress_cb:
            progress_cb(0.35, desc=f"🗣️ កំពុងបង្កើតសំឡេង Neural ({len(tasks)} ឃ្លា | {role_summary})...")

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(_synthesize_clip_array_worker, tasks))

        ready_arrays = [(st, arr) for st, arr in zip(start_times, results) if arr is not None and len(arr) > 0]
        if not ready_arrays:
            err_detail = f" ({_LAST_TTS_ERROR})" if _LAST_TTS_ERROR else ""
            raise RuntimeError(f"មិនអាចភ្ជាប់ទៅ Microsoft Neural Voice បានទេ! សូមពិនិត្យអ៊ីនធឺណិតរបស់អ្នក{err_detail}")

        if progress_cb:
            progress_cb(0.80, desc="🎚️ កំពុងតម្រៀបសំឡេងតាមម៉ោង SRT និងសម្រួលគុណភាព Studio...")

        final_mp3 = os.path.abspath(f"output/khmer_tts_voice_{job_id}.mp3")
        build_mastered_mp3_from_timeline(ready_arrays, total_sec, work_dir, final_mp3)

        if progress_cb:
            progress_cb(1.0, desc="✅ រួចរាល់ ១០០%!")

        summary = f"✅ រួចរាល់ ({len(ready_arrays)}/{len(tasks)} ឃ្លា | {role_summary})"
        return final_mp3, summary