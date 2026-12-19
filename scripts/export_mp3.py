import json
import re

import numpy as np
import soundfile as sf

from quality_check import frame_level
from settings import ffmpeg
from voice_library import run


def prepare(samples, rate):
    frames = frame_level(samples, rate)
    if len(frames):
        active = np.flatnonzero(frames > max(0.0015, frames.max() * 0.025))
        if len(active):
            start = max(0, int((active[0] * 0.02 - 0.09) * rate))
            end = min(len(samples), int(((active[-1] + 1) * 0.02 + 0.13) * rate))
            if start > rate * 0.18 or len(samples) - end > rate * 0.23:
                samples = samples[start if start > rate * 0.18 else 0:
                                  end if len(samples) - end > rate * 0.23 else len(samples)].copy()
    fade = min(rate // 200, len(samples) // 2)
    if fade:
        samples[:fade] *= np.linspace(0, 1, fade)
        samples[-fade:] *= np.linspace(1, 0, fade)
    return samples


def export(parts, work, destination, config, sample_rate, job_id):
    joined = work / "narration.wav"
    with sf.SoundFile(joined, mode="w", samplerate=sample_rate, channels=1, subtype="FLOAT") as stream:
        for part in parts:
            samples, actual_rate = sf.read(part, dtype="float32")
            if actual_rate != sample_rate or samples.ndim != 1:
                raise RuntimeError("音频片段的格式不一致")
            stream.write(prepare(samples, sample_rate))
    binary = ffmpeg()
    source = [binary, "-nostdin", "-hide_banner", "-y", "-i", str(joined)]
    tempo = "" if config["postprocess_speed"] == 1 else f"atempo={config['postprocess_speed']},"
    base = "loudnorm=I=-16:TP=-2:LRA=11"
    measured = run(source + ["-af", tempo + base + ":print_format=json", "-f", "null", "-"])
    matches = re.findall(r"\{[^{}]+\}", measured.stderr.decode(errors="replace"), re.S)
    values = json.loads(matches[-1])
    params = {"I": "input_i", "TP": "input_tp", "LRA": "input_lra", "thresh": "input_thresh"}
    if any(not np.isfinite(float(values[name])) for name in params.values()):
        raise RuntimeError("响度分析没有得到有效结果")
    measured_options = "".join(f":measured_{key}={values[value]}" for key, value in params.items())
    filtered = tempo + base + measured_options + f":offset={values['target_offset']}:linear=true"
    pending = destination.with_suffix(".pending.mp3")
    try:
        run(source + ["-loglevel", "error", "-af", filtered, "-ar", "48000", "-c:a", "libmp3lame",
                      "-b:a", f"{config['bitrate_kbps']}k",
                      "-metadata", "comment=AI-generated speech",
                      "-metadata", f"voice_studio_id={job_id}", str(pending)])
        if pending.stat().st_size <= 1024:
            raise RuntimeError("输出 MP3 无法验证")
        pending.replace(destination)
    finally:
        pending.unlink(missing_ok=True)
    return values
