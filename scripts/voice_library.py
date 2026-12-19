import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import numpy as np
import soundfile as sf
from opencc import OpenCC

from settings import ROOT, VOICES, ffmpeg, profile_folder, read_json, whisper, within, write_json

FORMATS = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".mp4", ".webm"}


def run(command, timeout=600):
    result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(message[-1600:] or f"命令退出码 {result.returncode}")
    return result


def reference_wav(source, destination, limit=None):
    args = [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-protocol_whitelist", "file,pipe", "-format_whitelist",
            "wav,mp3,mov,flac,ogg,aac,asf,matroska,webm", "-i", str(source)]
    run(args + (["-t", str(limit)] if limit else []) +
        ["-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(destination)])


def transcribe(audio):
    cli, weights = whisper()
    with tempfile.TemporaryDirectory(dir=ROOT / "cache") as folder:
        wav = Path(folder) / "audio.wav"
        reference_wav(audio, wav)
        output = Path(folder) / "asr"
        arguments = ["-f", str(wav), "-l", "zh", "-nt", "-ng", "-otxt", "-t", "6",
                     "-bs", "3", "-bo", "3", "-of", str(output)]
        try:
            run([cli, "-m", weights, *arguments], timeout=900)
        except RuntimeError as error:
            small = sorted(Path(weights).parent.glob("ggml-small*.bin"))
            if not small or not any(token in str(error) for token in (
                    "mem_buffer", "allocate", "bad_alloc", "not enough memory")):
                raise
            run([cli, "-m", str(small[0]), *arguments], timeout=900)
        text = output.with_suffix(".txt").read_text(encoding="utf-8").strip()
    return OpenCC("t2s").convert(text)


voice_path = profile_folder


def measure_audio(path):
    values, rate = sf.read(path, dtype="float32")
    if not len(values):
        raise ValueError("参考录音没有可用的音频")
    def db(value):
        return round(float(20 * np.log10(max(1e-5, float(value)))), 1)
    duration = len(values) / rate
    peak = db(np.max(np.abs(values)))
    rms = db(np.sqrt(np.mean(values ** 2)))
    frame = rate // 10
    chunks = values[:len(values) // frame * frame].reshape(-1, frame)
    floor = db(np.quantile(np.sqrt(np.mean(chunks ** 2, axis=1)), .1)) if len(chunks) else None
    notes = []
    if duration < 5:
        notes.append("录音不足 5 秒，建议补录一段 8–20 秒的清晰连续人声。")
    if duration > 30:
        notes.append("录音较长，建议先裁出 8–20 秒的代表性片段。")
    if rms < -32:
        notes.append("整体音量偏低，建议靠近麦克风重新录制。")
    if float(np.mean(np.abs(values) > .99)) > .001:
        notes.append("检测到疑似削波，请用较低输入增益重录。")
    if floor is not None and floor > -38:
        notes.append("低能量片段仍较响，可能有底噪，也可能是录音中几乎没有停顿，请试听确认。")
    return {"seconds": round(duration, 2), "peak_dbfs": peak, "rms_dbfs": rms,
            "quiet_frame_dbfs": floor, "warnings": notes}


def voice_info(folder):
    transcript = folder / "reference.txt"
    info = read_json(folder / "info.json")
    return {
        "id": folder.name,
        "name": info.get("name", folder.name),
        "authorized": info.get("authorized") is True,
        "quality": info.get("quality", {}),
        "transcript": transcript.read_text(encoding="utf-8-sig").strip() if transcript.exists() else "",
    }


def list_voices():
    return [voice_info(folder) for folder in sorted((VOICES / "samples").glob("*"))
            if not folder.name.startswith(".") and (folder / "reference.wav").is_file()]


def import_voice(source, name, authorized):
    if authorized is not True:
        raise ValueError("导入前请确认录音为本人所有或已取得明确授权")
    suffix = source.suffix.lower()
    if suffix not in FORMATS:
        raise ValueError("不支持该录音格式")
    base = VOICES / "samples"
    base.mkdir(parents=True, exist_ok=True)
    voice_id = uuid4().hex
    staging = within(base, f".staging-{voice_id}")
    staging.mkdir()
    try:
        shutil.copyfile(source, staging / ("original" + suffix))
        reference_wav(source, staging / "reference.wav", limit=121)
        quality = measure_audio(staging / "reference.wav")
        if quality["seconds"] > 120:
            raise ValueError("参考录音最长 120 秒，请先裁出代表性片段")
        write_json(staging / "info.json", {"name": name.strip()[:100] or "参考录音",
                                           "authorized": True, "quality": quality, "params": {}})
        folder = base / voice_id
        staging.rename(folder)
    finally:
        if staging.is_dir():
            shutil.rmtree(staging)
    return voice_info(folder)
