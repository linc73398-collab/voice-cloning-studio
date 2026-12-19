import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from time import sleep

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CONFIG = DATA / "settings.json"
VOICES = DATA / "voices"
JOBS = ROOT / "cache" / "jobs"
ADVANCED = {
    "min_len": 2,
    "max_len": 4096,
    "retry_badcase_ratio_threshold": 6.0,
    "seed": None,
    "streaming": False,
    "temperature": 1.0,
    "sway_sampling_coef": 1.0,
    "use_cfg_zero_star": True,
}
DEFAULTS = {**ADVANCED, "device": "auto", "cloning_mode": "controllable", "style": "",
            "cfg_value": 1.8, "inference_timesteps": 30, "normalize": True, "denoise": True,
            "retry_badcase": True, "max_retries": 3, "keep_wav": False,
            "postprocess_speed": 1, "bitrate_kbps": 320}
BRAND = {"name": "声音克隆工作台", "headline": "工作台", "info": "", "accent": "#08654f"}


def read_json(path):
    for attempt in range(20):
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {}
        except PermissionError:
            if os.name != "nt" or attempt == 19:
                raise
            sleep(0.015 * (attempt + 1))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())
    try:
        for attempt in range(20):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 19:
                    raise
                sleep(0.015 * (attempt + 1))
    finally:
        temp.unlink(missing_ok=True)


def within(base, path):
    target = (base / path).resolve()
    if not target.is_relative_to(base.resolve()):
        raise ValueError("路径超出指定目录")
    return target


def local_path(key, fallback):
    return within(ROOT, fallback)


def validate(config):
    config = {**ADVANCED, **config}
    if config.get("device") not in {"auto", "cpu", "cuda"}:
        raise ValueError("设备必须是 auto、cpu 或 cuda")
    if config.get("cloning_mode") not in {None, "controllable", "ultimate"}:
        raise ValueError("克隆模式无效")
    for key in ("normalize", "denoise", "retry_badcase", "keep_wav", "streaming",
                "use_cfg_zero_star", "enable_bgm", "enable_sound_effects"):
        if type(config.get(key)) is not bool:
            raise ValueError(f"{key} 必须为布尔值")
    if config["enable_bgm"] or config["enable_sound_effects"]:
        raise ValueError("工作室只支持纯人声")
    for key, low, high in (("cfg_value", 0.1, 10), ("postprocess_speed", 0.5, 2),
                           ("temperature", 0, 2), ("sway_sampling_coef", -1, 1),
                           ("retry_badcase_ratio_threshold", 0.1, 20)):
        value = config.get(key)
        if type(value) not in (int, float) or not low <= value <= high:
            raise ValueError(f"{key} 必须在 {low} 至 {high} 之间")
    for key, low, high in (("max_retries", 0, 3), ("inference_timesteps", 1, 100),
                           ("min_len", 0, 4096), ("max_len", 1, 4096)):
        value = config.get(key)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key} 必须在 {low} 至 {high} 之间")
    if config["min_len"] >= config["max_len"]:
        raise ValueError("最小生成帧数必须小于最大生成帧数")
    seed = config["seed"]
    if seed is not None and (type(seed) is not int or not 0 <= seed <= 2**32 - 1):
        raise ValueError("随机种子必须为 0 至 4294967295 的整数，或留空")
    lora = config.get("lora_weights")
    if lora is not None:
        if not isinstance(lora, str) or not lora.strip():
            raise ValueError("LoRA 权重必须为工作区内的路径，或留空")
        if not within(ROOT, lora).exists():
            raise ValueError("工作区内找不到指定的 LoRA 权重")
    if config.get("bitrate_kbps") not in (64, 80, 96, 112, 128, 160, 192, 224, 256, 320):
        raise ValueError("请选择有效的 MP3 码率")
    if not isinstance(config.get("style"), str) or len(config["style"]) > 600:
        raise ValueError("声音控制指令最多 600 字")
    for key in ("reference_audio", "reference_text", "output_directory"):
        value = config.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{key} 必须为有效路径")
        path = within(ROOT, value)
        if key.startswith("reference") and not path.is_relative_to(VOICES.resolve()):
            raise ValueError("参考素材必须位于 voices 目录")
    return config


def load_config():
    return resolved_config(read_json(CONFIG).get("active_voice"))


def profile_folder(voice_id):
    folder = within(VOICES / "samples", identifier(voice_id))
    if not (folder / "reference.wav").is_file():
        raise FileNotFoundError("声音档案不存在")
    return folder


def profile_params(patch):
    if not isinstance(patch, dict) or patch.keys() - DEFAULTS.keys():
        raise ValueError("含有无法设置的声音参数")
    base = {**DEFAULTS, **patch, "reference_audio": "data/voices/unset.wav",
            "reference_text": "data/voices/unset.txt", "output_directory": "outputs",
            "enable_bgm": False, "enable_sound_effects": False}
    checked = validate(base)
    return {key: checked[key] for key in DEFAULTS}


def resolved_config(voice_id, patch=None):
    if not voice_id:
        raise ValueError("请先导入已授权的参考录音，并选择声音档案")
    folder = profile_folder(voice_id)
    info = read_json(folder / "info.json")
    if info.get("authorized") is not True:
        raise ValueError("请先确认该参考录音的使用授权")
    supplied = {} if patch is None else patch
    if not isinstance(supplied, dict):
        raise ValueError("声音配置须为对象")
    relative = folder.relative_to(ROOT).as_posix()
    return validate({**profile_params({**info.get("params", {}), **supplied}),
                     "voice_id": voice_id, "reference_audio": relative + "/reference.wav",
                     "reference_text": relative + "/reference.txt", "output_directory": "outputs",
                     "enable_bgm": False, "enable_sound_effects": False})


def ffmpeg():
    local = local_path("ffmpeg", "tools/ffmpeg/bin/ffmpeg.exe")
    if local.is_file():
        return str(local)
    binary = shutil.which("ffmpeg")
    if binary:
        return binary
    raise FileNotFoundError("未找到音频转换工具，请重新运行安装脚本")


def whisper():
    base = ROOT / "tools" / "whisper"
    name = "whisper-cli.exe" if os.name == "nt" else "whisper-cli"
    executables = sorted(base.glob(f"**/{name}"))
    weights = sorted(base.glob("models/ggml-medium*.bin")) or sorted(base.glob("models/ggml-small*.bin"))
    if executables and weights:
        return str(executables[-1]), str(weights[-1])
    raise FileNotFoundError("未找到本地识别工具或语言权重，请重新运行安装脚本")


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9-]{1,64}", value):
        raise ValueError("标识符无效")
    return value
