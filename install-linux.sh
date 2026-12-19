#!/usr/bin/env bash
set -Eeuo pipefail
cd -- "$(dirname -- "$0")"
umask 077
mkdir -p data logs outputs cache tools/bin tools/whisper/models
exec > >(tee -a logs/install.log) 2>&1
trap 'printf "安装失败。请检查网络、系统依赖和 logs/install.log。\n" >&2' ERR
if [[ "$(uname -s)" != Linux || "$(uname -m)" != x86_64 ]]; then
  printf '此脚本面向 Linux x86-64。\n' >&2
  exit 1
fi
for tool in curl git cmake make ffmpeg; do
  if ! command -v "$tool" >/dev/null; then
    printf '缺少系统依赖 %s。请按云算力部署教程安装。\n' "$tool" >&2
    exit 1
  fi
done
export UV_CACHE_DIR="$PWD/cache/uv" UV_PYTHON_INSTALL_DIR="$PWD/tools/python"
if [[ ! -x tools/bin/uv ]]; then
  curl --fail --silent --show-error --location --retry 2 https://astral.sh/uv/0.10.12/install.sh -o tools/uv-install.sh
  env UV_INSTALL_DIR="$PWD/tools/bin" UV_NO_MODIFY_PATH=1 sh tools/uv-install.sh
fi
uv="$PWD/tools/bin/uv"
"$uv" python install 3.11 --no-bin
[[ -x .venv/bin/python ]] || "$uv" venv --managed-python --python 3.11 .venv
python="$PWD/.venv/bin/python"
if command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1; then
  torch_variant=cu128
else
  torch_variant=cpu
fi
"$uv" pip install --python "$python" --index-url "https://download.pytorch.org/whl/$torch_variant" \
  "torch==2.8.0+$torch_variant" "torchaudio==2.8.0+$torch_variant"
"$uv" pip install --python "$python" -r requirements.txt
if [[ ! -x tools/whisper/bin/whisper-cli ]]; then
  [[ -d tools/whisper-src/.git ]] || git clone --depth 1 --branch v1.9.1 https://github.com/ggml-org/whisper.cpp.git tools/whisper-src
  cmake -S tools/whisper-src -B tools/whisper-build -DBUILD_SHARED_LIBS=OFF -DWHISPER_BUILD_TESTS=OFF
  cmake --build tools/whisper-build --config Release --parallel 2 --target whisper-cli
  mkdir -p tools/whisper/bin
  cp tools/whisper-build/bin/whisper-cli tools/whisper/bin/
fi
"$python" scripts/fetch_models.py
if ! "$python" scripts/generate.py --doctor >logs/environment.json 2>logs/environment.log; then
  printf '运行检测失败，详情见 logs/environment.json 和 logs/environment.log。\n' >&2
  exit 1
fi
printf '安装与环境检测完成。\n'
