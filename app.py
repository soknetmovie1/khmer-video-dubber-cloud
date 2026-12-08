try:
    import av, av.container
    _orig_open = av.open
    def _patched_open(*a, **kw):
        kw.pop("metadata_errors", None)
        return _orig_open(*a, **kw)
    av.open = _patched_open
    av.container.open = _patched_open
except Exception:
    pass

import os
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


def _format_status_html(state_type, title_text, file_info=""):
    if state_type == "done":
        badge = f'<span class="file-size-badge">{file_info}</span>' if file_info else ""
        return f"""
        <div class="status-pill status-success">
            <div class="status-left">
                <span class="status-icon-ok">✓</span>
                <div>
                    <div class="status-title">{title_text}</div>
                    <div class="status-sub">រួចរាល់ ១០០% — អាចចាក់មើល ឬទាញយកវីដេអូ MP4 បានភ្លាម</div>
                </div>
            </div>
            {badge}
        </div>
        """
    if state_type == "running":
        return f"""
        <div class="status-pill status-running">
            <div class="status-left">
                <span class="status-icon-run">⏳</span>
                <div>
                    <div class="status-title">{title_text}</div>
                    <div class="status-sub">{file_info}</div>
                </div>
            </div>
        </div>
        """
    if state_type == "error":
        return f"""
        <div class="status-pill status-error">
            <div class="status-left">
                <span class="status-icon-err">✕</span>
                <div>
                    <div class="status-title">មានបញ្ហាដំណើរការ</div>
                    <div class="status-sub">{title_text}</div>
                </div>
            </div>
        </div>
        """
    return """
    <div class="status-pill status-idle">
        <div class="status-left">
            <span class="status-icon-idle">●</span>
            <div>
                <div class="status-title">រួចរាល់សម្រាប់ចាប់ផ្តើម (Ready)</div>
                <div class="status-sub">បញ្ចូលវីដេអូដើម រួចចុចប៊ូតុង «ចាប់ផ្តើមបកប្រែ និងបញ្ចូលសំឡេង»</div>
            </div>
        </div>
    </div>
    """


def _load_latest_job_to_ui():
    """ទាញយកលទ្ធផលវីដេអូចុងក្រោយមកបង្ហាញវិញ ទោះបី Lock Screen ឬ Refresh Browser ក៏ដោយ"""
    job = get_latest_video_job()
    if not job:
        return None, "", "", _format_status_html("idle", "")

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
            ),
        )

    if status == "error":
        return None, "", "", _format_status_html("error", job.get("error", "Unknown error"))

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
                _format_status_html("done", os.path.basename(mp4), size_str),
            )

    return None, "", "", _format_status_html("idle", "")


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
        _format_status_html("done", os.path.basename(mp4), size_str),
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
        _format_status_html("done", os.path.basename(mp4), size_str),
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
@import url('https://fonts.googleapis.com/css2?family=Kantumruy+Pro:wght@400;500;600;700&display=swap');

body, .gradio-container {
    background: #eef2f9 !important;
    font-family: 'Kantumruy Pro', -apple-system, BlinkMacSystemFont, sans-serif !important;
    color: #1e293b !important;
}

.gradio-container {
    max-width: 1360px !important;
    margin: 0 auto !important;
    padding: 0 18px 36px 18px !important;
}

/* Top Gradient Banner */
.app-topbar {
    background: linear-gradient(95deg, #3730a3 0%, #4f46e5 52%, #6366f1 100%);
    border-radius: 0 0 20px 20px;
    padding: 18px 28px;
    margin: 0 -18px 20px -18px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    box-shadow: 0 10px 26px rgba(67, 56, 202, 0.22);
    color: #ffffff;
}

.topbar-left {
    display: flex;
    align-items: center;
    gap: 15px;
}

.topbar-logo {
    width: 46px;
    height: 46px;
    border-radius: 13px;
    background: rgba(255, 255, 255, 0.2);
    backdrop-filter: blur(8px);
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 20px;
    color: #fff;
    box-shadow: inset 0 1px 1px rgba(255, 255, 255, 0.4);
}

.topbar-title {
    font-size: 20px;
    font-weight: 700;
    letter-spacing: -0.2px;
    line-height: 1.25;
}

.topbar-sub {
    font-size: 13px;
    color: rgba(255, 255, 255, 0.88);
    margin-top: 3px;
}

.topbar-right {
    display: flex;
    align-items: center;
    gap: 10px;
}

.topbar-badge {
    background: rgba(255, 255, 255, 0.16);
    border: 1px solid rgba(255, 255, 255, 0.3);
    padding: 6px 14px;
    border-radius: 999px;
    font-size: 12.5px;
    font-weight: 600;
    color: #ffffff;
}

/* Pill Navigation Tabs */
.tabs > .tab-nav {
    background: #ffffff !important;
    padding: 6px !important;
    border-radius: 14px !important;
    border: 1px solid #e2e8f0 !important;
    box-shadow: 0 3px 10px rgba(15, 23, 42, 0.04) !important;
    display: inline-flex !important;
    gap: 6px !important;
    margin-bottom: 16px !important;
}

.tabs > .tab-nav > button {
    border: none !important;
    border-radius: 10px !important;
    padding: 10px 20px !important;
    font-weight: 600 !important;
    font-size: 14px !important;
    color: #475569 !important;
    background: transparent !important;
    transition: all 0.2s ease !important;
}

.tabs > .tab-nav > button.selected {
    background: linear-gradient(135deg, #4f46e5 0%, #6366f1 100%) !important;
    color: #ffffff !important;
    box-shadow: 0 4px 12px rgba(79, 70, 229, 0.3) !important;
}

/* White Card Containers */
.ui-card {
    background: #ffffff !important;
    border: 1px solid #e2e8f0 !important;
    border-radius: 18px !important;
    padding: 16px !important;
    box-shadow: 0 4px 16px rgba(15, 23, 42, 0.04) !important;
    margin-bottom: 14px !important;
}

.mini-card {
    background: #ffffff !important;
    border: 1px solid #e2e8f0 !important;
    border-radius: 14px !important;
    padding: 12px 14px !important;
    box-shadow: 0 2px 8px rgba(15, 23, 42, 0.03) !important;
}

/* Video Containers */
.video-box {
    border-radius: 14px !important;
    overflow: hidden !important;
    border: 2px dashed #cbd5e1 !important;
    background: #f8fafc !important;
}

.video-output-box {
    border-radius: 16px !important;
    overflow: hidden !important;
    border: 1px solid #cbd5e1 !important;
    background: #0f172a !important;
    box-shadow: 0 8px 24px rgba(15, 23, 42, 0.12) !important;
}

/* Primary Gradient Button */
.btn-gradient-primary {
    background: linear-gradient(135deg, #4f46e5 0%, #6366f1 100%) !important;
    border: none !important;
    color: #ffffff !important;
    font-weight: 700 !important;
    font-size: 14.5px !important;
    border-radius: 13px !important;
    padding: 13px 18px !important;
    box-shadow: 0 6px 18px rgba(79, 70, 229, 0.32) !important;
    transition: transform 0.15s ease, box-shadow 0.15s ease !important;
}

.btn-gradient-primary:hover {
    transform: translateY(-1px) !important;
    box-shadow: 0 8px 22px rgba(79, 70, 229, 0.42) !important;
}

/* Secondary Outline Button */
.btn-soft-secondary {
    background: #ffffff !important;
    border: 1.5px solid #cbd5e1 !important;
    color: #334155 !important;
    font-weight: 600 !important;
    font-size: 13.5px !important;
    border-radius: 13px !important;
    padding: 12px 16px !important;
    box-shadow: 0 2px 6px rgba(15, 23, 42, 0.04) !important;
    transition: all 0.15s ease !important;
}

.btn-soft-secondary:hover {
    background: #f8fafc !important;
    border-color: #818cf8 !important;
    color: #4338ca !important;
}

/* Status Pill */
.status-pill {
    border-radius: 14px;
    padding: 13px 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    border: 1px solid #e2e8f0;
    background: #ffffff;
    box-shadow: 0 2px 8px rgba(15, 23, 42, 0.03);
    margin-top: 4px;
}

.status-success {
    background: #f0fdf4;
    border-color: #bbf7d0;
}

.status-running {
    background: #eff6ff;
    border-color: #bfdbfe;
}

.status-error {
    background: #fef2f2;
    border-color: #fecaca;
}

.status-left {
    display: flex;
    align-items: center;
    gap: 12px;
}

.status-icon-ok {
    width: 28px;
    height: 28px;
    border-radius: 50%;
    background: #22c55e;
    color: #fff;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-weight: 700;
    font-size: 14px;
    flex-shrink: 0;
}

.status-icon-run {
    width: 28px;
    height: 28px;
    border-radius: 50%;
    background: #3b82f6;
    color: #fff;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 14px;
    flex-shrink: 0;
}

.status-icon-err {
    width: 28px;
    height: 28px;
    border-radius: 50%;
    background: #ef4444;
    color: #fff;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-weight: 700;
    font-size: 14px;
    flex-shrink: 0;
}

.status-icon-idle {
    width: 28px;
    height: 28px;
    border-radius: 50%;
    background: #e2e8f0;
    color: #64748b;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 12px;
    flex-shrink: 0;
}

.status-title {
    font-size: 13.5px;
    font-weight: 700;
    color: #1e293b;
}

.status-sub {
    font-size: 12px;
    color: #64748b;
    margin-top: 1px;
}

.file-size-badge {
    background: #dcfce7;
    color: #15803d;
    font-weight: 700;
    font-size: 12px;
    padding: 4px 10px;
    border-radius: 8px;
    border: 1px solid #86efac;
    white-space: nowrap;
}

/* Script Header Row */
.script-header-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 10px;
    gap: 8px;
    flex-wrap: wrap;
}

.script-header-title {
    font-size: 15px;
    font-weight: 700;
    color: #1e293b;
    display: flex;
    align-items: center;
    gap: 8px;
}

.script-badge-icon {
    background: #e0e7ff;
    color: #4f46e5;
    padding: 4px 8px;
    border-radius: 8px;
    font-size: 13px;
}

.script-actions {
    display: flex;
    align-items: center;
    gap: 8px;
}

.tag-hint {
    font-size: 12px;
    color: #64748b;
    background: #f1f5f9;
    padding: 4px 10px;
    border-radius: 8px;
}

.copy-pill-btn {
    background: #f8fafc;
    border: 1px solid #cbd5e1;
    color: #334155;
    font-size: 12.5px;
    font-weight: 600;
    padding: 5px 12px;
    border-radius: 9px;
    cursor: pointer;
    transition: all 0.15s ease;
}

.copy-pill-btn:hover {
    background: #eef2ff;
    border-color: #818cf8;
    color: #4338ca;
}

textarea, select, input {
    border-radius: 10px !important;
}
"""

HEADER_HTML = """
<div class="app-topbar">
    <div class="topbar-left">
        <div class="topbar-logo">▶</div>
        <div>
            <div class="topbar-title">Khmer AI Video Dubber &amp; Neural TTS Studio</div>
            <div class="topbar-sub">បកប្រែ និងបញ្ចូលសំឡេងវីដេអូខ្មែរ (Video Dubber) &nbsp;•&nbsp; បង្កើតសំឡេងខ្មែរ (TTS Studio)</div>
        </div>
    </div>
    <div class="topbar-right">
        <span class="topbar-badge">⚡ Neural Khmer HD</span>
        <span class="topbar-badge">🛡️ Mac Awake Active</span>
    </div>
</div>
"""

APP_THEME = gr.themes.Soft(primary_hue="indigo", secondary_hue="blue", neutral_hue="slate")

with gr.Blocks(title="Khmer AI Video Dubber & Neural TTS Studio") as demo:
    gr.HTML(HEADER_HTML)

    cached_mp3_state = gr.State("")

    with gr.Tabs():
        # ==================== TAB 1: VIDEO DUBBING ====================
        with gr.Tab("🎥 បកប្រែ និងបញ្ចូលសំឡេងវីដេអូ (Video Dubber)"):
            with gr.Row(equal_height=False):
                # LEFT COLUMN: Upload & Controls
                with gr.Column(scale=5):
                    with gr.Group(elem_classes=["ui-card"]):
                        video_input = gr.Video(
                            label="🎬 បញ្ចូលវីដេអូដើម (MP4 / MOV / MKV)",
                            elem_classes=["video-box"],
                        )

                    with gr.Row():
                        with gr.Column(scale=1, elem_classes=["mini-card"]):
                            src_lang_dd = gr.Dropdown(
                                label="🌐 ភាសាដើមក្នុងវីដេអូ",
                                choices=[
                                    ("ស្វ័យប្រវត្តិ (Auto Detect)", "auto"),
                                    ("ចិន (Chinese)", "zh"),
                                    ("អង់គ្លេស (English)", "en"),
                                    ("ថៃ (Thai)", "th"),
                                    ("កូរ៉េ (Korean)", "ko"),
                                    ("ជប៉ុន (Japanese)", "ja"),
                                    ("វៀតណាម (Vietnamese)", "vi"),
                                ],
                                value="auto",
                            )
                        with gr.Column(scale=1, elem_classes=["mini-card"]):
                            voice_choice_dd = gr.Dropdown(
                                label="🔊 ជម្រើសសំឡេងបញ្ចូល",
                                choices=[
                                    "Auto ប្រុស/ស្រី (ស្វ័យប្រវត្តិ)",
                                    "សំឡេងប្រុសទាំងអស់ (Male)",
                                    "សំឡេងស្រីទាំងអស់ (Female)",
                                ],
                                value="Auto ប្រុស/ស្រី (ស្វ័យប្រវត្តិ)",
                            )

                    with gr.Row():
                        with gr.Column(scale=1, elem_classes=["mini-card"]):
                            orig_vol_slider = gr.Slider(
                                label="🔉 កម្រិតសំឡេងដើម (Background Audio)",
                                minimum=0.0,
                                maximum=1.0,
                                step=0.05,
                                value=0.25,
                            )
                        with gr.Column(scale=1, elem_classes=["mini-card"]):
                            burn_sub_chk = gr.Checkbox(
                                label="🔥 ដាក់អក្សររត់លើវីដេអូ (Burn Subtitles)",
                                value=True,
                            )
                            btn_reload_latest = gr.Button(
                                "📥 ទាញយកវីដេអូចុងក្រោយ",
                                size="sm",
                                elem_classes=["btn-soft-secondary"],
                            )

                    with gr.Row():
                        btn_auto_dub = gr.Button(
                            "🚀 ចាប់ផ្តើមបកប្រែ និងបញ្ចូលសំឡេង",
                            variant="primary",
                            scale=3,
                            elem_classes=["btn-gradient-primary"],
                        )
                        btn_reset = gr.Button(
                            "🔄 កំណត់ឡើងវិញ",
                            scale=2,
                            elem_classes=["btn-soft-secondary"],
                        )

                    status_html = gr.HTML(value=_format_status_html("idle", ""))

                # RIGHT COLUMN: Video Preview & Subtitle Script Editor
                with gr.Column(scale=7):
                    with gr.Group(elem_classes=["ui-card"]):
                        video_output = gr.Video(
                            label="✅ វីដេអូដែលបញ្ចូលសំឡេងខ្មែររួចរាល់ (MP4)",
                            elem_classes=["video-output-box"],
                        )

                    with gr.Group(elem_classes=["ui-card"]):
                        gr.HTML(
                            """
                            <div class="script-header-bar">
                                <div class="script-header-title">
                                    <span class="script-badge-icon">📝</span>
                                    <span>អត្ថបទបកប្រែ និងស្លាកតួអង្គ (Subtitle / Script)</span>
                                </div>
                                <div class="script-actions">
                                    <span class="tag-hint">[ប្រុស], [ស្រី], [តួចាស់], [តួអាក្រក់]</span>
                                    <button type="button" class="copy-pill-btn" onclick="
                                        const ta = document.querySelector('#srt-editor-box textarea');
                                        if (ta && ta.value) {
                                            navigator.clipboard.writeText(ta.value);
                                            this.innerText = '✓ បានចម្លងរួច!';
                                            setTimeout(() => this.innerText = '📋 ចម្លងទាំងអស់', 1800);
                                        }
                                    ">📋 ចម្លងទាំងអស់</button>
                                </div>
                            </div>
                            """
                        )
                        srt_editor = gr.Textbox(
                            elem_id="srt-editor-box",
                            show_label=False,
                            lines=11,
                            placeholder="00:00:01,000 --> 00:00:03,500\n[ប្រុស] សួស្តីអ្នកទាំងអស់គ្នា...",
                        )

                        with gr.Row():
                            regen_voice_chk = gr.Checkbox(
                                label="🗣️ បង្កើតសំឡេងថ្មីតាមអត្ថបទកែប្រែ",
                                value=True,
                            )
                            btn_rebuild = gr.Button(
                                "🔄 ផលិតវីដេអូឡើងវិញតាម SRT",
                                elem_classes=["btn-soft-secondary"],
                            )

        # ==================== TAB 2: TTS STUDIO ====================
        with gr.Tab("🎙️ បង្កើតសំឡេងខ្មែរ (TTS Studio)"):
            with gr.Row():
                with gr.Column(scale=6, elem_classes=["ui-card"]):
                    tts_srt_upload = gr.File(
                        label="📂 Upload ឯកសារ .SRT ឬ .TXT (ជាជម្រើស)",
                        file_types=[".srt", ".txt"],
                    )
                    gr.HTML(
                        """
                        <div class="script-header-bar" style="margin-top:8px;">
                            <div class="script-header-title">
                                <span class="script-badge-icon">✍️</span>
                                <span>អត្ថបទខ្មែរ ឬ SRT</span>
                            </div>
                            <button type="button" class="copy-pill-btn" onclick="
                                const ta = document.querySelector('#tts-text-box textarea');
                                if (ta && ta.value) {
                                    navigator.clipboard.writeText(ta.value);
                                    this.innerText = '✓ បានចម្លងរួច!';
                                    setTimeout(() => this.innerText = '📋 ចម្លងអត្ថបទ', 1800);
                                }
                            ">📋 ចម្លងអត្ថបទ</button>
                        </div>
                        """
                    )
                    tts_text_input = gr.Textbox(
                        elem_id="tts-text-box",
                        show_label=False,
                        lines=13,
                        placeholder="[អ្នកនិទាន] កាលពីព្រេងនាយ...\n[ប្រុស] តើនាងជានរណា?\n[ស្រី] ខ្ញុំមកពីភូមិខាងជើង។",
                    )

                with gr.Column(scale=6, elem_classes=["ui-card"]):
                    tts_voice_mode = gr.Dropdown(
                        label="🎭 ជ្រើសរើសតួអង្គសំឡេង",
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
                        elem_classes=["btn-gradient-primary"],
                    )
                    tts_status_box = gr.Textbox(label="លទ្ធផល TTS", interactive=False)
                    tts_audio_output = gr.Audio(label="🎧 ស្តាប់ និងទាញយកសំឡេង (.MP3)", type="filepath")

    # ==================== EVENTS ====================
    demo.load(
        fn=_load_latest_job_to_ui,
        inputs=None,
        outputs=[video_output, srt_editor, cached_mp3_state, status_html],
    )

    btn_reload_latest.click(
        fn=_load_latest_job_to_ui,
        inputs=None,
        outputs=[video_output, srt_editor, cached_mp3_state, status_html],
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
        ],
    )

    btn_auto_dub.click(
        fn=run_auto_dub_background,
        inputs=[video_input, src_lang_dd, voice_choice_dd, orig_vol_slider, burn_sub_chk],
        outputs=[video_output, srt_editor, cached_mp3_state, status_html],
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
        outputs=[video_output, cached_mp3_state, status_html],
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
    demo.queue().launch(
        server_name="0.0.0.0",
        server_port=7860,
        share=False,
        theme=APP_THEME,
        css=CUSTOM_CSS,
    )