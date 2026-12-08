try:
    import av
    import av.container

    _orig_av_open = av.open

    def _patched_av_open(*args, **kwargs):
        kwargs.pop("metadata_errors", None)
        return _orig_av_open(*args, **kwargs)

    av.open = _patched_av_open
    av.container.open = _patched_av_open
except Exception:
    pass

import os
import re
import time
import threading
import gradio as gr
from video_engine import (
    one_click_auto_dub,
    rebuild_from_edited_srt,
    get_latest_video_job,
    _save_job_state,
)
from tts_engine import generate_khmer_text_to_voice

os.makedirs("output", exist_ok=True)
os.makedirs("temp", exist_ok=True)

_ACTIVE_VIDEO_THREAD = None


def _read_srt_file(file_obj):
    if file_obj is None:
        return ""
    path = file_obj if isinstance(file_obj, str) else getattr(file_obj, "name", "")
    if not path or not os.path.exists(path):
        return ""
    for enc in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except Exception:
            continue
    return ""


def _get_file_size_mb(path):
    try:
        if path and os.path.exists(path):
            mb = os.path.getsize(path) / (1024 * 1024)
            return f"{mb:.1f} MB"
    except Exception:
        pass
    return ""


def _count_srt_cues(srt_text):
    if not srt_text or not srt_text.strip():
        return 0
    matches = re.findall(r'\d{1,2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{3}', srt_text)
    if matches:
        return len(matches)
    lines = [l.strip() for l in srt_text.splitlines() if l.strip()]
    return len(lines)


def _format_srt_footer_html(srt_text):
    cnt = _count_srt_cues(srt_text)
    if cnt > 0:
        return f"""
        <div class="srt-footer-bar">
            <div class="srt-footer-left">
                <span class="srt-ok-dot">✓</span>
                <span>អត្ថបទរួចរាល់</span>
            </div>
            <div class="srt-footer-right">
                <span>📋 សរុប ({cnt} ឃ្លា)</span>
            </div>
        </div>
        """
    return """
    <div class="srt-footer-bar">
        <div class="srt-footer-left">
            <span class="srt-idle-dot">●</span>
            <span>រង់ចាំអត្ថបទបកប្រែ ឬបញ្ចូល SRT</span>
        </div>
        <div class="srt-footer-right">
            <span>📋 សរុប (0 ឃ្លា)</span>
        </div>
    </div>
    """


def _format_status_html(state_type, title_text, file_info="", pct=0):
    if state_type == "done":
        badge = f'<span class="bottom-size-badge">MP4 • {file_info}</span>' if file_info else ""
        return f"""
        <div class="bottom-status-content status-is-done">
            <div class="pct-ring pct-done"><span>100%</span></div>
            <div class="bottom-status-texts">
                <div class="bottom-status-title">✅ រួចរាល់ ១០០% — {title_text} {badge}</div>
                <div class="bottom-status-sub">អាចចាក់មើលវីដេអូ ឬចុចទាញយកឯកសារ MP4 បានភ្លាម</div>
            </div>
        </div>
        """
    if state_type == "running":
        pct_val = max(5, min(99, int(pct)))
        return f"""
        <div class="bottom-status-content status-is-running">
            <div class="pct-ring pct-run"><span>{pct_val}%</span></div>
            <div class="bottom-status-texts">
                <div class="bottom-status-title">{title_text}</div>
                <div class="bottom-status-sub">{file_info}</div>
            </div>
        </div>
        """
    if state_type == "error":
        return f"""
        <div class="bottom-status-content status-is-error">
            <div class="pct-ring pct-err"><span>✕</span></div>
            <div class="bottom-status-texts">
                <div class="bottom-status-title">មានបញ្ហាដំណើរការ (Error)</div>
                <div class="bottom-status-sub">{title_text}</div>
            </div>
        </div>
        """
    return """
    <div class="bottom-status-content status-is-idle">
        <div class="pct-ring pct-idle"><span>0%</span></div>
        <div class="bottom-status-texts">
            <div class="bottom-status-title">រួចរាល់សម្រាប់ចាប់ផ្តើម (Ready)</div>
            <div class="bottom-status-sub">បញ្ចូលវីដេអូដើម រួចចុចប៊ូតុង «ចាប់ផ្តើមបកប្រែ និងបញ្ចូលសំឡេង»</div>
        </div>
    </div>
    """


def _load_latest_job_to_ui():
    """ទាញយកលទ្ធផលវីដេអូចុងក្រោយមកបង្ហាញវិញ ទោះបី Lock Screen ឬ Refresh Browser ក៏ដោយ"""
    job = get_latest_video_job()
    if not job:
        return None, "", "", _format_status_html("idle", ""), _format_srt_footer_html("")

    status = job.get("status", "")
    if status == "running":
        step = job.get("step", "processing")
        return (
            None,
            "",
            "",
            _format_status_html(
                "running",
                f"កំពុងដំណើរការក្នុង Background ({step})...",
                "សូមរង់ចាំ ឬចុចប៊ូតុង «ទាញយកវីដេអូចុងក្រោយ» ពេលរួចរាល់",
                pct=75,
            ),
            _format_srt_footer_html(""),
        )

    if status == "error":
        return (
            None,
            "",
            "",
            _format_status_html("error", job.get("error", "Unknown error")),
            _format_srt_footer_html(""),
        )

    if status == "done":
        mp4 = job.get("out_mp4")
        mp3 = job.get("out_mp3", "")
        srt_txt = job.get("tagged_srt", "")
        if mp4 and os.path.exists(mp4):
            size_str = _get_file_size_mb(mp4)
            return (
                mp4,
                srt_txt,
                mp3,
                _format_status_html("done", os.path.basename(mp4), size_str, pct=100),
                _format_srt_footer_html(srt_txt),
            )

    return None, "", "", _format_status_html("idle", ""), _format_srt_footer_html("")


def _reset_workspace():
    return (
        None,
        None,
        "",
        "",
        "auto",
        "Auto ប្រុស/ស្រី (ស្វ័យប្រវត្តិ)",
        0.25,
        True,
        _format_status_html("idle", ""),
        _format_srt_footer_html(""),
    )


def run_auto_dub_background(video_file, src_lang, voice_choice, orig_vol, burn_sub, progress=gr.Progress()):
    global _ACTIVE_VIDEO_THREAD
    if not video_file:
        raise gr.Error("សូមជ្រើសរើសឯកសារវីដេអូជាមុនសិន!")

    video_path = video_file if isinstance(video_file, str) else getattr(video_file, "name", "")
    if not video_path or not os.path.exists(video_path):
        raise gr.Error("រកមិនឃើញឯកសារវីដេអូទេ!")

    if _ACTIVE_VIDEO_THREAD is not None and _ACTIVE_VIDEO_THREAD.is_alive():
        raise gr.Error("មានការងារកំពុងដំណើរការរួចហើយ! សូមរង់ចាំឱ្យចប់សិន។")

    result_holder = {}
    progress_holder = {"val": 0.05, "desc": "🚀 កំពុងចាប់ផ្តើមដំណើរការ..."}

    def _prog_cb(val, desc=""):
        progress_holder["val"] = val
        progress_holder["desc"] = desc

    def _worker():
        try:
            mp4, mp3, srt_path, tagged_srt = one_click_auto_dub(
                video_path=video_path,
                src_lang=src_lang,
                voice_choice=voice_choice,
                orig_vol=orig_vol,
                burn_sub=burn_sub,
                progress_cb=_prog_cb,
            )
            result_holder["done"] = (mp4, mp3, srt_path, tagged_srt)
        except Exception as e:
            result_holder["error"] = str(e)
            _save_job_state({"status": "error", "error": str(e)})

    _ACTIVE_VIDEO_THREAD = threading.Thread(target=_worker, daemon=False)
    _ACTIVE_VIDEO_THREAD.start()

    while _ACTIVE_VIDEO_THREAD.is_alive():
        progress(progress_holder["val"], desc=progress_holder["desc"])
        time.sleep(0.5)

    _ACTIVE_VIDEO_THREAD.join()

    if "error" in result_holder:
        raise gr.Error(result_holder["error"])

    mp4, mp3, _, tagged_srt = result_holder["done"]
    progress(1.0, desc="✅ រួចរាល់ ១០០%!")
    size_str = _get_file_size_mb(mp4)
    return (
        mp4,
        tagged_srt,
        mp3,
        _format_status_html("done", os.path.basename(mp4), size_str, pct=100),
        _format_srt_footer_html(tagged_srt),
    )


def run_rebuild_background(
    video_file,
    edited_srt_text,
    voice_choice,
    orig_vol,
    burn_sub,
    regenerate_voice,
    cached_mp3,
    progress=gr.Progress(),
):
    global _ACTIVE_VIDEO_THREAD
    if not video_file:
        raise gr.Error("សូមជ្រើសរើសឯកសារវីដេអូជាមុនសិន!")
    if not edited_srt_text or not edited_srt_text.strip():
        raise gr.Error("ប្រអប់អត្ថបទ SRT នៅទទេ!")

    video_path = video_file if isinstance(video_file, str) else getattr(video_file, "name", "")
    if _ACTIVE_VIDEO_THREAD is not None and _ACTIVE_VIDEO_THREAD.is_alive():
        raise gr.Error("មានការងារកំពុងដំណើរការរួចហើយ! សូមរង់ចាំឱ្យចប់សិន។")

    result_holder = {}
    progress_holder = {"val": 0.10, "desc": "🔄 កំពុងចាប់ផ្តើមផលិតវីដេអូឡើងវិញ..."}

    def _prog_cb(val, desc=""):
        progress_holder["val"] = val
        progress_holder["desc"] = desc

    def _worker():
        try:
            mp4, mp3, srt_path = rebuild_from_edited_srt(
                video_path=video_path,
                edited_srt_text=edited_srt_text,
                voice_choice=voice_choice,
                orig_vol=orig_vol,
                burn_sub=burn_sub,
                regenerate_voice=regenerate_voice,
                cached_audio_path=cached_mp3,
                progress_cb=_prog_cb,
            )
            result_holder["done"] = (mp4, mp3, srt_path)
        except Exception as e:
            result_holder["error"] = str(e)
            _save_job_state({"status": "error", "error": str(e)})

    _ACTIVE_VIDEO_THREAD = threading.Thread(target=_worker, daemon=False)
    _ACTIVE_VIDEO_THREAD.start()

    while _ACTIVE_VIDEO_THREAD.is_alive():
        progress(progress_holder["val"], desc=progress_holder["desc"])
        time.sleep(0.5)

    _ACTIVE_VIDEO_THREAD.join()

    if "error" in result_holder:
        raise gr.Error(result_holder["error"])

    mp4, mp3, _ = result_holder["done"]
    progress(1.0, desc="✅ រួចរាល់ ១០០%!")
    size_str = _get_file_size_mb(mp4)
    return (
        mp4,
        mp3,
        _format_status_html("done", os.path.basename(mp4), size_str, pct=100),
        _format_srt_footer_html(edited_srt_text),
    )


def run_tts_studio(khmer_text, voice_mode, rate_pct, pitch_hz, progress=gr.Progress()):
    try:
        mp3_path, summary = generate_khmer_text_to_voice(
            khmer_text=khmer_text,
            voice_mode=voice_mode,
            rate_pct=rate_pct,
            pitch_hz=pitch_hz,
            progress_cb=lambda v, desc="": progress(v, desc=desc),
        )
        return mp3_path, summary
    except Exception as e:
        raise gr.Error(str(e))


CUSTOM_CSS = """
@import url('https://fonts.googleapis.com/css2?family=Battambang:wght@400;700&family=Kantumruy+Pro:wght@400;500;600;700&display=swap');

:root {
    --bg-canvas: #dce3f7;
    --card-bg: #13193b;
    --card-bg-soft: #18204a;
    --card-border: rgba(148, 163, 253, 0.35);
    --input-bg: #0c1029;
    --accent-purple: #6366f1;
    --accent-indigo: #4f46e5;
    --text-pure: #ffffff;
    --text-bright: #f1f5f9;
    --text-soft: #e2e8f0;
}

body, .gradio-container {
    background: radial-gradient(circle at top center, #e8edfc 0%, #cdd7f3 100%) !important;
    font-family: 'Kantumruy Pro', 'Battambang', -apple-system, BlinkMacSystemFont, sans-serif !important;
    color: var(--text-pure) !important;
    font-size: 15px !important;
    line-height: 1.65 !important;
}

.gradio-container {
    max-width: 1380px !important;
    margin: 14px auto 28px auto !important;
    padding: 0 18px 24px 18px !important;
}

/* ==================== TOP STUDIO BANNER ==================== */
.app-topbar {
    background: linear-gradient(95deg, #161947 0%, #2b277d 50%, #3d35a3 100%);
    border: 1px solid rgba(165, 180, 252, 0.42);
    border-radius: 18px;
    padding: 18px 26px;
    margin-bottom: 18px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 14px;
    box-shadow: 0 14px 32px rgba(20, 22, 65, 0.3), inset 0 1px 0 rgba(255, 255, 255, 0.16);
    color: #ffffff;
}

.topbar-left {
    display: flex;
    align-items: center;
    gap: 16px;
}

.topbar-logo {
    width: 52px;
    height: 52px;
    border-radius: 15px;
    background: linear-gradient(135deg, #6366f1 0%, #4338ca 100%);
    border: 1.5px solid rgba(255, 255, 255, 0.32);
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 26px;
    color: #fff;
    box-shadow: 0 0 22px rgba(99, 102, 241, 0.65);
    flex-shrink: 0;
}

/* Animated Sound Equalizer Bars */
.wave-bars {
    display: flex;
    align-items: center;
    gap: 3px;
    height: 30px;
    padding: 0 4px;
}

.wave-bars span {
    display: inline-block;
    width: 3.5px;
    border-radius: 99px;
    background: linear-gradient(180deg, #93c5fd 0%, #a5b4fc 100%);
    animation: wavePulse 1.3s ease-in-out infinite;
}

.wave-bars span:nth-child(1) { height: 11px; animation-delay: 0.0s; }
.wave-bars span:nth-child(2) { height: 24px; animation-delay: 0.15s; }
.wave-bars span:nth-child(3) { height: 15px; animation-delay: 0.3s; }
.wave-bars span:nth-child(4) { height: 28px; animation-delay: 0.45s; }
.wave-bars span:nth-child(5) { height: 19px; animation-delay: 0.6s; }
.wave-bars span:nth-child(6) { height: 25px; animation-delay: 0.25s; }
.wave-bars span:nth-child(7) { height: 13px; animation-delay: 0.5s; }

@keyframes wavePulse {
    0%, 100% { transform: scaleY(0.55); opacity: 0.8; }
    50% { transform: scaleY(1.05); opacity: 1; }
}

.topbar-title {
    font-size: 22px;
    font-weight: 700;
    letter-spacing: 0.1px;
    color: #ffffff;
    text-shadow: 0 2px 10px rgba(0, 0, 0, 0.35);
    display: flex;
    align-items: center;
    gap: 9px;
}

.kh-flag-badge {
    font-size: 24px;
    line-height: 1;
    filter: drop-shadow(0 2px 4px rgba(0, 0, 0, 0.35));
}

.topbar-sub {
    font-size: 14px;
    font-weight: 600;
    color: #fde047;
    margin-top: 3px;
    letter-spacing: 0.2px;
}

.topbar-right {
    display: flex;
    align-items: center;
    gap: 10px;
}

.topbar-pill {
    background: rgba(12, 16, 41, 0.55);
    border: 1px solid rgba(165, 180, 252, 0.35);
    padding: 7px 15px;
    border-radius: 999px;
    font-size: 13px;
    font-weight: 600;
    color: #ffffff;
    display: inline-flex;
    align-items: center;
    gap: 7px;
    backdrop-filter: blur(8px);
}

.live-dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: #22c55e;
    box-shadow: 0 0 8px #22c55e;
}

/* ==================== NAVIGATION TABS ==================== */
.tabs > .tab-nav {
    background: transparent !important;
    border: none !important;
    padding: 0 !important;
    display: inline-flex !important;
    flex-wrap: wrap !important;
    gap: 10px !important;
    margin-bottom: 16px !important;
}

.tabs > .tab-nav > button {
    background: rgba(255, 255, 255, 0.88) !important;
    border: 1.5px solid rgba(99, 102, 241, 0.3) !important;
    border-radius: 13px !important;
    padding: 11px 24px !important;
    font-weight: 700 !important;
    font-size: 15px !important;
    color: #1e293b !important;
    box-shadow: 0 4px 12px rgba(15, 23, 42, 0.08) !important;
    transition: all 0.2s ease !important;
}

.tabs > .tab-nav > button.selected {
    background: linear-gradient(135deg, #4f46e5 0%, #6366f1 100%) !important;
    border-color: #a5b4fc !important;
    color: #ffffff !important;
    box-shadow: 0 6px 20px rgba(79, 70, 229, 0.45) !important;
}

/* ==================== DARK GLASS CARDS ==================== */
.dark-studio-card {
    background: linear-gradient(165deg, #161d45 0%, #0f1433 100%) !important;
    border: 1px solid rgba(148, 163, 253, 0.35) !important;
    border-radius: 18px !important;
    padding: 18px !important;
    box-shadow: 0 14px 34px rgba(15, 20, 52, 0.26), inset 0 1px 0 rgba(255, 255, 255, 0.1) !important;
    margin-bottom: 14px !important;
}

.card-section-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 12px;
    color: #ffffff;
    font-size: 15.5px;
    font-weight: 700;
}

.card-header-left {
    display: flex;
    align-items: center;
    gap: 9px;
}

.header-icon-box {
    width: 28px;
    height: 28px;
    border-radius: 8px;
    background: rgba(99, 102, 241, 0.28);
    border: 1px solid rgba(165, 180, 252, 0.45);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 14px;
    color: #c7d2fe;
}

/* Video Upload & Preview Boxes */
.dark-video-drop {
    border-radius: 14px !important;
    border: 2px dashed rgba(165, 180, 252, 0.55) !important;
    background: radial-gradient(circle at center, #1e285c 0%, #111638 100%) !important;
    overflow: hidden !important;
}

.dark-video-preview {
    border-radius: 14px !important;
    border: 1px solid rgba(165, 180, 252, 0.4) !important;
    background: radial-gradient(circle at center, #1b2454 0%, #0c1026 100%) !important;
    overflow: hidden !important;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35) !important;
}

/* High-Contrast Labels, Inputs, Dropdowns & Textareas */
.dark-studio-card label,
.dark-studio-card .label-wrap span,
.dark-studio-card span[data-testid="block-info"] {
    color: #f1f5f9 !important;
    font-weight: 600 !important;
    font-size: 14px !important;
    letter-spacing: 0.1px !important;
}

.dark-studio-card select,
.dark-studio-card input[type="text"],
.dark-studio-card input[type="number"],
.dark-studio-card textarea,
.dark-studio-card .wrap-inner {
    background-color: #0c1029 !important;
    border: 1.5px solid rgba(148, 163, 253, 0.38) !important;
    color: #ffffff !important;
    border-radius: 11px !important;
    font-size: 15px !important;
}

.dark-studio-card textarea {
    font-family: 'Kantumruy Pro', 'Battambang', sans-serif !important;
    font-size: 15.5px !important;
    line-height: 1.75 !important;
    padding: 14px !important;
    color: #ffffff !important;
}

.dark-studio-card textarea::placeholder,
.dark-studio-card input::placeholder {
    color: #94a3b8 !important;
    opacity: 1 !important;
}

/* Dropdown options readability */
ul.options, .options li {
    background-color: #13193b !important;
    color: #ffffff !important;
    font-size: 14.5px !important;
}

.options li:hover, .options li.selected {
    background-color: #4f46e5 !important;
    color: #ffffff !important;
}

/* Toggle Switch Style for Burn Subtitles Checkbox */
.toggle-pill-wrap {
    background: #0c1029;
    border: 1.5px solid rgba(148, 163, 253, 0.35);
    border-radius: 12px;
    padding: 10px 12px;
    display: flex;
    align-items: center;
    justify-content: center;
    height: 100%;
}

.toggle-pill-wrap input[type="checkbox"] {
    appearance: none !important;
    -webkit-appearance: none !important;
    width: 44px !important;
    height: 24px !important;
    background: #334155 !important;
    border-radius: 999px !important;
    position: relative !important;
    cursor: pointer !important;
    transition: background 0.25s ease !important;
    border: none !important;
}

.toggle-pill-wrap input[type="checkbox"]::after {
    content: "" !important;
    position: absolute !important;
    top: 3px !important;
    left: 3px !important;
    width: 18px !important;
    height: 18px !important;
    border-radius: 50% !important;
    background: #ffffff !important;
    transition: transform 0.25s ease !important;
}

.toggle-pill-wrap input[type="checkbox"]:checked {
    background: linear-gradient(135deg, #6366f1 0%, #818cf8 100%) !important;
    box-shadow: 0 0 12px rgba(99, 102, 241, 0.65) !important;
}

.toggle-pill-wrap input[type="checkbox"]:checked::after {
    transform: translateX(20px) !important;
}

/* ==================== ACTION BUTTONS ==================== */
.btn-glow-primary {
    background: linear-gradient(135deg, #5b54f0 0%, #7c6cf8 100%) !important;
    border: 1px solid rgba(224, 231, 255, 0.45) !important;
    color: #ffffff !important;
    font-weight: 700 !important;
    font-size: 15.5px !important;
    border-radius: 13px !important;
    padding: 14px 20px !important;
    box-shadow: 0 8px 22px rgba(99, 102, 241, 0.48) !important;
    transition: all 0.18s ease !important;
}

.btn-glow-primary:hover {
    transform: translateY(-1px) !important;
    box-shadow: 0 10px 26px rgba(129, 140, 248, 0.65) !important;
}

.btn-dark-ghost {
    background: rgba(30, 41, 82, 0.92) !important;
    border: 1px solid rgba(165, 180, 252, 0.38) !important;
    color: #ffffff !important;
    font-weight: 600 !important;
    font-size: 14.5px !important;
    border-radius: 13px !important;
    padding: 13px 16px !important;
    transition: all 0.18s ease !important;
}

.btn-dark-ghost:hover {
    background: rgba(51, 65, 118, 0.98) !important;
    border-color: #a5b4fc !important;
    color: #ffffff !important;
}

.btn-rebuild-indigo {
    background: linear-gradient(135deg, #4338ca 0%, #6366f1 100%) !important;
    border: 1px solid rgba(199, 210, 254, 0.42) !important;
    color: #ffffff !important;
    font-weight: 700 !important;
    font-size: 14px !important;
    border-radius: 10px !important;
    padding: 8px 14px !important;
    box-shadow: 0 4px 14px rgba(79, 70, 229, 0.4) !important;
}

.copy-dark-btn {
    background: rgba(30, 41, 82, 0.95);
    border: 1px solid rgba(165, 180, 252, 0.4);
    color: #ffffff;
    font-size: 13.5px;
    font-weight: 600;
    padding: 7px 14px;
    border-radius: 10px;
    cursor: pointer;
    transition: all 0.15s ease;
}

.copy-dark-btn:hover {
    background: #312e81;
    border-color: #a5b4fc;
    color: #ffffff;
}

/* SRT Footer Count Bar */
.srt-footer-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding-top: 10px;
    margin-top: 8px;
    border-top: 1px solid rgba(165, 180, 252, 0.22);
    font-size: 13.5px;
    font-weight: 600;
    color: #f1f5f9;
}

.srt-footer-left {
    display: flex;
    align-items: center;
    gap: 8px;
}

.srt-ok-dot {
    width: 19px;
    height: 19px;
    border-radius: 50%;
    background: #22c55e;
    color: #052e16;
    font-weight: 800;
    font-size: 11px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
}

.srt-idle-dot {
    color: #94a3b8;
    font-size: 12px;
}

/* ==================== BOTTOM FULL-WIDTH STATUS BAR ==================== */
.bottom-status-bar {
    background: linear-gradient(95deg, #232666 0%, #333587 55%, #43419c 100%) !important;
    border: 1px solid rgba(165, 180, 252, 0.4) !important;
    border-radius: 16px !important;
    padding: 13px 18px !important;
    box-shadow: 0 12px 28px rgba(23, 25, 68, 0.28) !important;
    align-items: center !important;
}

.bottom-status-content {
    display: flex;
    align-items: center;
    gap: 14px;
}

.pct-ring {
    width: 46px;
    height: 46px;
    border-radius: 50%;
    display: flex;
    align-items: center;
    justify-content: center;
    font-weight: 700;
    font-size: 13px;
    color: #ffffff;
    flex-shrink: 0;
}

.pct-idle {
    background: rgba(12, 16, 41, 0.55);
    border: 2.5px solid rgba(165, 180, 252, 0.5);
}

.pct-run {
    background: rgba(30, 58, 138, 0.75);
    border: 3px solid #60a5fa;
    box-shadow: 0 0 14px rgba(96, 165, 250, 0.55);
}

.pct-done {
    background: rgba(20, 83, 45, 0.85);
    border: 3px solid #4ade80;
    box-shadow: 0 0 14px rgba(74, 222, 128, 0.5);
}

.pct-err {
    background: rgba(127, 29, 29, 0.85);
    border: 3px solid #f87171;
}

.bottom-status-title {
    font-size: 15px;
    font-weight: 700;
    color: #ffffff;
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
}

.bottom-status-sub {
    font-size: 13px;
    color: #e2e8f0;
    margin-top: 2px;
}

.bottom-size-badge {
    background: rgba(34, 197, 94, 0.25);
    border: 1px solid rgba(74, 222, 128, 0.55);
    color: #bbf7d0;
    font-size: 12px;
    padding: 2px 10px;
    border-radius: 999px;
}
"""

HEADER_HTML = """
<div class="app-topbar">
    <div class="topbar-left">
        <div class="topbar-logo">🇰🇭</div>
        <div class="wave-bars" aria-hidden="true">
            <span></span><span></span><span></span><span></span><span></span><span></span><span></span>
        </div>
        <div>
            <div class="topbar-title">
                <span class="kh-flag-badge">🇰🇭</span>
                <span>Soknouch AI</span>
            </div>
            <div class="topbar-sub">បង្កើតដោយ សោម សុខណុច &nbsp;•&nbsp; បង្កើតសំឡេងខ្មែរ &amp; បកប្រែវីដេអូ AI</div>
        </div>
    </div>
    <div class="topbar-right">
        <span class="topbar-pill">⚡ Neural Khmer HD</span>
        <span class="topbar-pill"><span class="live-dot"></span> Cloud Active</span>
    </div>
</div>
"""

APP_THEME = gr.themes.Base(
    primary_hue="indigo",
    secondary_hue="blue",
    neutral_hue="slate",
)

with gr.Blocks(title="🇰🇭 Soknouch AI — បង្កើតដោយ សោម សុខណុច") as demo:
    gr.HTML(HEADER_HTML)

    cached_mp3_state = gr.State("")

    with gr.Tabs():
        # ==================== TAB 1 (FIRST): TTS STUDIO ====================
        with gr.Tab("🎙️ បង្កើតសំឡេងខ្មែរ (TTS Studio)"):
            with gr.Row():
                with gr.Column(scale=6, elem_classes=["dark-studio-card"]):
                    gr.HTML(
                        """
                        <div class="card-section-header">
                            <div class="card-header-left">
                                <span class="header-icon-box">✍️</span>
                                <span>អត្ថបទខ្មែរ ឬ ឯកសារ SRT</span>
                            </div>
                            <button type="button" class="copy-dark-btn" onclick="
                                const ta = document.querySelector('#tts-text-box textarea');
                                if (ta && ta.value) {
                                    navigator.clipboard.writeText(ta.value);
                                    this.innerText = '✓ បានចម្លង!';
                                    setTimeout(() => this.innerText = '📋 ចម្លងអត្ថបទ', 1800);
                                }
                            ">📋 ចម្លងអត្ថបទ</button>
                        </div>
                        """
                    )
                    tts_srt_upload = gr.File(
                        label="📂 Upload ឯកសារ .SRT ឬ .TXT (ជាជម្រើស)",
                        file_types=[".srt", ".txt"],
                    )
                    tts_text_input = gr.Textbox(
                        elem_id="tts-text-box",
                        show_label=False,
                        lines=12,
                        placeholder="[អ្នកនិទាន] កាលពីព្រេងនាយ...\n[ប្រុស] តើនាងជានរណា?\n[ស្រី] ខ្ញុំមកពីភូមិខាងជើង។",
                    )

                with gr.Column(scale=6, elem_classes=["dark-studio-card"]):
                    gr.HTML(
                        """
                        <div class="card-section-header">
                            <div class="card-header-left">
                                <span class="header-icon-box">🎭</span>
                                <span>ការកំណត់តួអង្គ និងបង្កើតសំឡេង MP3</span>
                            </div>
                        </div>
                        """
                    )
                    tts_voice_mode = gr.Dropdown(
                        label="ជ្រើសរើសតួអង្គសំឡេង",
                        choices=[
                            "Auto តាមស្លាកតួអង្គ ([ប្រុស], [ស្រី], [តួចាស់]...)",
                            "ស្រី (Female - Sreymom)",
                            "ប្រុស (Male - Piseth)",
                            "តួចាស់ (Elder Male)",
                            "តួអាក្រក់ (Villain Male)",
                            "យុវជន (Young Male)",
                            "ក្មេងស្រី (Young Female)",
                            "ស្រ្តីចំណាស់ (Elder Female)",
                            "អ្នកនិទាន (Narrator)",
                        ],
                        value="Auto តាមស្លាកតួអង្គ ([ប្រុស], [ស្រី], [តួចាស់]...)",
                    )

                    with gr.Row():
                        tts_rate_slider = gr.Slider(
                            label="⚡ ល្បឿនអាន (Speed %)",
                            minimum=-30,
                            maximum=30,
                            step=2,
                            value=0,
                        )
                        tts_pitch_slider = gr.Slider(
                            label="🎵 កម្រិតសំនៀង (Pitch)",
                            minimum=-15,
                            maximum=15,
                            step=1,
                            value=0,
                        )

                    btn_generate_tts = gr.Button(
                        "🔊 បង្កើតសំឡេង MP3",
                        variant="primary",
                        elem_classes=["btn-glow-primary"],
                    )
                    tts_status_box = gr.Textbox(label="លទ្ធផល TTS", interactive=False)
                    tts_audio_output = gr.Audio(label="🎧 ស្តាប់ និងទាញយកសំឡេង (.MP3)", type="filepath")

        # ==================== TAB 2 (SECOND): VIDEO DUBBING ====================
        with gr.Tab("🎬 បកប្រែ និងបញ្ចូលសំឡេងវីដេអូ (Video Dubber)"):
            with gr.Row(equal_height=False):
                # LEFT COLUMN: Upload & Studio Controls
                with gr.Column(scale=5, elem_classes=["dark-studio-card"]):
                    gr.HTML(
                        """
                        <div class="card-section-header">
                            <div class="card-header-left">
                                <span class="header-icon-box">🎞️</span>
                                <span>Upload វីដេអូ (MP4 / MOV / MKV)</span>
                            </div>
                        </div>
                        """
                    )
                    video_input = gr.Video(
                        show_label=False,
                        elem_classes=["dark-video-drop"],
                    )

                    with gr.Row():
                        src_lang_dd = gr.Dropdown(
                            label="🌐 ភាសាដើម (Source Language)",
                            choices=[
                                ("Auto Detect (ស្វ័យប្រវត្តិ)", "auto"),
                                ("ចិន (Chinese)", "zh"),
                                ("អង់គ្លេស (English)", "en"),
                                ("ថៃ (Thai)", "th"),
                                ("កូរ៉េ (Korean)", "ko"),
                                ("ជប៉ុន (Japanese)", "ja"),
                                ("វៀតណាម (Vietnamese)", "vi"),
                            ],
                            value="auto",
                        )
                        voice_choice_dd = gr.Dropdown(
                            label="🔊 របៀបសំឡេង (Voice Mode)",
                            choices=[
                                "Auto ប្រុស/ស្រី (ស្វ័យប្រវត្តិ)",
                                "សំឡេងប្រុសទាំងអស់ (Male)",
                                "សំឡេងស្រីទាំងអស់ (Female)",
                            ],
                            value="Auto ប្រុស/ស្រី (ស្វ័យប្រវត្តិ)",
                        )

                    with gr.Row(equal_height=True):
                        with gr.Column(scale=3):
                            orig_vol_slider = gr.Slider(
                                label="🔉 សំឡេងដើម (Original Audio)",
                                minimum=0.0,
                                maximum=1.0,
                                step=0.05,
                                value=0.25,
                            )
                        with gr.Column(scale=2, elem_classes=["toggle-pill-wrap"]):
                            burn_sub_chk = gr.Checkbox(
                                label="បង្ហាញ Subtitles",
                                value=True,
                            )

                    with gr.Row():
                        btn_auto_dub = gr.Button(
                            "🪄 ចាប់ផ្តើមបកប្រែ និងបញ្ចូលសំឡេង  ➔",
                            variant="primary",
                            scale=3,
                            elem_classes=["btn-glow-primary"],
                        )
                        btn_reset = gr.Button(
                            "🔄 កំណត់ឡើងវិញ",
                            scale=2,
                            elem_classes=["btn-dark-ghost"],
                        )

                # RIGHT COLUMN: Preview Player & Subtitle Script Editor
                with gr.Column(scale=7):
                    with gr.Group(elem_classes=["dark-studio-card"]):
                        gr.HTML(
                            """
                            <div class="card-section-header">
                                <div class="card-header-left">
                                    <span class="header-icon-box">📺</span>
                                    <span>វីដេអូដែលពេញលេញ (Preview)</span>
                                </div>
                            </div>
                            """
                        )
                        video_output = gr.Video(
                            show_label=False,
                            elem_classes=["dark-video-preview"],
                        )

                    with gr.Group(elem_classes=["dark-studio-card"]):
                        with gr.Row(equal_height=True):
                            with gr.Column(scale=5):
                                gr.HTML(
                                    """
                                    <div class="card-header-left" style="padding-top:4px;">
                                        <span class="header-icon-box">📝</span>
                                        <span style="color:#ffffff;font-weight:700;font-size:15px;">កែសម្រួលសន្ទនាអត្ថបទ (Subtitle / Script)</span>
                                    </div>
                                    """
                                )
                            with gr.Column(scale=4):
                                with gr.Row():
                                    gr.HTML(
                                        """
                                        <button type="button" class="copy-dark-btn" style="width:100%;" onclick="
                                            const ta = document.querySelector('#srt-editor-box textarea');
                                            if (ta && ta.value) {
                                                navigator.clipboard.writeText(ta.value);
                                                this.innerText = '✓ បានចម្លង!';
                                                setTimeout(() => this.innerText = '📋 ចម្លងអត្ថបទ', 1800);
                                            }
                                        ">📋 ចម្លងអត្ថបទ</button>
                                        """
                                    )
                                    btn_rebuild = gr.Button(
                                        "🔄 បង្កើតវីដេអូឡើងវិញ",
                                        elem_classes=["btn-rebuild-indigo"],
                                    )

                        srt_editor = gr.Textbox(
                            elem_id="srt-editor-box",
                            show_label=False,
                            lines=8,
                            placeholder="00:00:01,000 --> 00:00:03,500\n[ប្រុស] សួស្តីអ្នកទាំងអស់គ្នា...\n[ស្រី] នេះជាវីដេអូដែលបកប្រែដោយ Soknouch AI ហើយ!",
                        )

                        with gr.Row():
                            regen_voice_chk = gr.Checkbox(
                                label="🗣️ បង្កើតសំឡេងថ្មីតាមអត្ថបទដែលបានកែប្រែ",
                                value=True,
                            )

                        srt_footer_html = gr.HTML(value=_format_srt_footer_html(""))

            # BOTTOM FULL-WIDTH PROGRESS & DOWNLOAD BAR
            with gr.Row(elem_classes=["bottom-status-bar"]):
                with gr.Column(scale=8):
                    status_html = gr.HTML(value=_format_status_html("idle", ""))
                with gr.Column(scale=3):
                    btn_reload_latest = gr.Button(
                        "📥 ទាញយកវីដេអូចុងក្រោយ",
                        elem_classes=["btn-dark-ghost"],
                    )

    # ==================== EVENTS ====================
    demo.load(
        fn=_load_latest_job_to_ui,
        inputs=None,
        outputs=[video_output, srt_editor, cached_mp3_state, status_html, srt_footer_html],
    )

    btn_reload_latest.click(
        fn=_load_latest_job_to_ui,
        inputs=None,
        outputs=[video_output, srt_editor, cached_mp3_state, status_html, srt_footer_html],
    )

    srt_editor.change(
        fn=_format_srt_footer_html,
        inputs=[srt_editor],
        outputs=[srt_footer_html],
    )

    btn_reset.click(
        fn=_reset_workspace,
        inputs=None,
        outputs=[
            video_input,
            video_output,
            srt_editor,
            cached_mp3_state,
            src_lang_dd,
            voice_choice_dd,
            orig_vol_slider,
            burn_sub_chk,
            status_html,
            srt_footer_html,
        ],
    )

    btn_auto_dub.click(
        fn=run_auto_dub_background,
        inputs=[video_input, src_lang_dd, voice_choice_dd, orig_vol_slider, burn_sub_chk],
        outputs=[video_output, srt_editor, cached_mp3_state, status_html, srt_footer_html],
    )

    btn_rebuild.click(
        fn=run_rebuild_background,
        inputs=[
            video_input,
            srt_editor,
            voice_choice_dd,
            orig_vol_slider,
            burn_sub_chk,
            regen_voice_chk,
            cached_mp3_state,
        ],
        outputs=[video_output, cached_mp3_state, status_html, srt_footer_html],
    )

    tts_srt_upload.change(
        fn=_read_srt_file,
        inputs=[tts_srt_upload],
        outputs=[tts_text_input],
    )

    btn_generate_tts.click(
        fn=run_tts_studio,
        inputs=[tts_text_input, tts_voice_mode, tts_rate_slider, tts_pitch_slider],
        outputs=[tts_audio_output, tts_status_box],
    )

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 7860))
    demo.queue().launch(
        server_name="0.0.0.0",
        server_port=port,
        share=False,
        theme=APP_THEME,
        css=CUSTOM_CSS,
        allowed_paths=[os.path.abspath("output"), os.path.abspath("temp")],
    )
