"""Installer-only downloads. No reference recordings are read or sent."""

import hashlib
import json
import shutil
from urllib.parse import urlencode
from urllib.request import urlopen

from settings import ROOT


def fetch(url, destination, checksum=None, size=None):
    if destination.is_file() and (size is None or destination.stat().st_size == size):
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    pending = destination.with_suffix(destination.suffix + ".download")
    try:
        with urlopen(url, timeout=60) as source, pending.open("wb") as output:
            shutil.copyfileobj(source, output, length=1024**2)
        if size is not None and pending.stat().st_size != size:
            raise ValueError("下载文件大小不匹配")
        if checksum:
            with pending.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest().lower() != checksum.lower():
                    raise ValueError("下载文件校验失败")
        pending.replace(destination)
    finally:
        pending.unlink(missing_ok=True)


def model(repo, destination, names):
    missing = [name for name in names if not (destination / name).is_file()]
    if not missing:
        return
    api = f"https://www.modelscope.cn/api/v1/models/{repo}/repo"
    with urlopen(api + "/files?Revision=master&Recursive=true", timeout=40) as response:
        files = {entry["Path"]: entry for entry in json.load(response)["Data"]["Files"]}
    for name in missing:
        data = files[name]
        url = api + "?" + urlencode({"Revision": "master", "FilePath": name})
        fetch(url, destination / name, data["Sha256"], data["Size"])


if __name__ == "__main__":
    model("OpenBMB/VoxCPM2", ROOT / "models" / "VoxCPM2",
          ("config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json",
           "tokenization_voxcpm2.py", "audiovae.pth", "model.safetensors"))
    model("iic/speech_zipenhancer_ans_multiloss_16k_base", ROOT / "models" / "ZipEnhancer",
          ("configuration.json", "pytorch_model.bin"))
    fetch("https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small-q5_1.bin",
          ROOT / "tools" / "whisper" / "models" / "ggml-small-q5_1.bin")
