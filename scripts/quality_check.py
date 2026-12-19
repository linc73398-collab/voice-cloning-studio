import re
import unicodedata
from difflib import SequenceMatcher

import numpy as np
from scipy.signal import welch

from voice_library import transcribe


def comparable(text):
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold()
                   if char.isalnum())


def frame_level(samples, rate):
    width = max(1, rate // 50)
    count = len(samples) // width
    if not count:
        return np.array([])
    frames = samples[:count * width].reshape(count, width).astype(np.float64)
    return np.sqrt(np.mean(frames * frames, axis=1))


def profile(samples, rate):
    frequencies, power = welch(samples, fs=rate, nperseg=min(len(samples), rate // 20))
    bands = np.geomspace(100, 3800, 16)
    energy = np.array([power[(frequencies >= low) & (frequencies < high)].sum()
                       for low, high in zip(bands, bands[1:])])
    envelope = np.log10(np.maximum(energy, 1e-12))
    return envelope - envelope.mean()


def inspect_clip(wav, samples, rate, expected, normalize, baseline, speed_baseline=None):
    issues, review = [], []
    duration = len(samples) / rate
    if len(samples) < rate // 5 or not np.isfinite(samples).all():
        return {"passed": False, "issues": ["音频为空、过短或包含无效采样"], "seconds": duration}
    levels = frame_level(samples, rate)
    active = np.flatnonzero(levels > max(0.0015, np.max(levels) * 0.025))
    if not len(active):
        return {"passed": False, "issues": ["未检测到人声能量"], "seconds": duration}
    pause = float((np.diff(active).max() - 1) / 50) if len(active) > 1 else 0
    if pause > 1.8:
        issues.append("存在超过 1.8 秒的段内静音")
    if active[0] > 50 or len(levels) - active[-1] > 65:
        review.append("首尾静音偏长，导出会保留短留白")
    clipping = float(np.mean(np.abs(samples) >= 0.999))
    if clipping > 0.003:
        issues.append("检测到明显削波")
    if float(np.max(np.abs(np.diff(samples)))) > 1.15:
        review.append("检测到瞬时突变，请试听爆音或杂音")
    heard = transcribe(wav)
    heard_normalized = normalize(heard) if re.search(r"\d", heard) else heard
    wanted, got = comparable(expected), comparable(heard_normalized)
    alignment = SequenceMatcher(None, wanted, got, autojunk=False)
    edits = [{"type": op, "expected": wanted[a:b], "heard": got[c:d]}
             for op, a, b, c, d in alignment.get_opcodes() if op != "equal"]
    edit_count = sum(max(len(item["expected"]), len(item["heard"])) for item in edits)
    disagreement = edit_count / max(1, len(wanted))
    if not got or (edit_count >= 2 and disagreement > 0.16):
        issues.append("本地转写与目标文案差异过大，可能有错读、漏读或重复")
    elif edits:
        review.append("本地转写存在少量差异，请结合试听确认")
    if edits and edits[-1]["type"] == "delete" and len(edits[-1]["expected"]) >= 4:
        issues.append("尾部缺字，可能截断")
    elif levels[-1] > levels.max() * 0.7:
        review.append("片段结束仍有较高能量，请试听切点")
    active_seconds = max(0.02, (active[-1] - active[0] + 1) / 50)
    chars_per_second = len(wanted) / active_seconds
    if len(wanted) >= 12 and not 0.9 <= chars_per_second <= 15:
        issues.append("语速明显异常")
    elif len(wanted) >= 12 and speed_baseline and not 0.45 <= chars_per_second / speed_baseline <= 2.2:
        review.append("语速与同任务已通过的片段差异较大")
    spectrum = profile(samples, rate)
    distance = float(np.sqrt(np.mean((spectrum - baseline) ** 2)))
    if distance > 1.5:
        review.append("频谱与参考录音差异较大，需试听确认音色")
    return {"passed": not issues, "issues": issues, "review": review, "seconds": duration,
            "transcript": heard, "text_difference": round(disagreement, 4), "alignment": edits,
            "max_pause_seconds": pause, "clipped_fraction": clipping,
            "characters_per_second": chars_per_second, "spectral_distance": distance}
