import inspect
import os
from contextlib import contextmanager, nullcontext
from functools import partial, partialmethod
from importlib.metadata import version
from unittest.mock import patch

from settings import ROOT, local_path, within
from voice_library import reference_wav

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ.setdefault("HF_HOME", str(ROOT / "cache" / "huggingface"))
os.environ.setdefault("MODELSCOPE_CACHE", str(ROOT / "cache" / "modelscope"))


@contextmanager
def windows_checkpoint(weight, model_module, *, lazy_cuda=False):
    from safetensors import safe_open
    from torch import nn, no_grad

    load_file = model_module.load_file
    original_init = model_module.VoxCPM2Model.__init__

    def init(model, *args, **kwargs):
        # Avoid allocating and randomizing a full FP32 network before the
        # upstream dtype conversion. AudioVAE and runtime caches stay real.
        if not lazy_cuda:
            return original_init(model, *args, **kwargs)
        with patch.object(nn.Linear, "__init__", partialmethod(nn.Linear.__init__, device="meta")), \
                patch.object(nn.Embedding, "__init__", partialmethod(nn.Embedding.__init__, device="meta")):
            original_init(model, *args, **kwargs)

    checkpoint_path = weight / "model.safetensors"
    with safe_open(checkpoint_path, framework="pt", device="cpu", backend="pread") as checkpoint:
        extras = {}

        def load(path, *args, **kwargs):
            return extras if os.path.samefile(path, checkpoint_path) else load_file(path, *args, **kwargs)

        def load_state(model, state, strict=True):
            if state is not extras:
                return nn.Module.load_state_dict(model, state, strict=strict)
            destination = model.state_dict()
            keys = set(checkpoint.keys()) | extras.keys()
            missing = set(destination) - keys
            unexpected = keys - destination.keys()
            if strict and (missing or unexpected):
                raise RuntimeError(f"VoxCPM2 权重键不匹配: {missing}, {unexpected}")
            required = [name for name in missing if "lora_" not in name]
            if required:
                raise RuntimeError(f"VoxCPM2 缺少模型权重: {required}")
            with no_grad():
                for name, target in destination.items():
                    if name not in keys:
                        continue
                    tensor = extras[name] if name in extras else checkpoint.get_tensor(name)
                    if tensor.shape != target.shape:
                        raise RuntimeError(f"VoxCPM2 权重形状不匹配: {name}")
                    if target.is_meta:
                        parent, attr = name.rsplit(".", 1)
                        layer = model.get_submodule(parent)
                        parameter = getattr(layer, attr)
                        value = tensor.to(device=model.device, dtype=target.dtype)
                        setattr(layer, attr, nn.Parameter(value, requires_grad=parameter.requires_grad))
                    else:
                        target.copy_(tensor)
            return None

        # Keep the upstream initializer and load one tensor at a time on Windows.
        with patch.object(model_module, "load_file", load), \
                patch.object(model_module.VoxCPM2Model, "__init__", init), \
                patch.object(model_module.VoxCPM2Model, "load_state_dict", load_state):
            yield


class VoiceModel:
    def __init__(self, config):
        import torch
        from voxcpm import VoxCPM
        from voxcpm.model import voxcpm2
        from voxcpm.utils.text_normalize import TextNormalizer

        weight = local_path("vox_model", "models/VoxCPM2")
        if not (weight / "config.json").is_file() or not any(
                (weight / name).is_file() for name in ("model.safetensors", "pytorch_model.bin", "model.pth")):
            raise FileNotFoundError("本地 VoxCPM2 权重不完整，请运行 install.bat")
        device = config["device"]
        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        self.device = device
        low_vram = device == "cuda" and (torch.cuda.mem_get_info()[0] < 5 * 1024**3 or
                                        torch.cuda.get_device_properties(0).total_memory < 9 * 1024**3)
        if device == "cpu":
            torch.set_num_threads(min(os.cpu_count() or 4, 8))
        self.version = version("voxcpm")
        lora = config.get("lora_weights")
        loader = windows_checkpoint(weight, voxcpm2, lazy_cuda=device == "cuda" and not lora) if os.name == "nt" and (
            weight / "model.safetensors").is_file() else nullcontext()
        with loader:
            self.model = VoxCPM(voxcpm_model_path=str(weight), device=device, optimize=False,
                                enable_denoiser=False,
                                lora_weights_path=str(within(ROOT, lora)) if lora else None)
        if type(self.model.tts_model).__name__ != "VoxCPM2Model":
            raise RuntimeError("权重架构与 VoxCPM2 不匹配")
        self.memory_mode = "cpu-embedding-vae" if low_vram else "native"
        if low_vram:
            self.offload_reference_modules()
        if device == "cuda" and os.name == "nt":
            for lm in (self.model.tts_model.base_lm, self.model.tts_model.residual_lm):
                self.limit_attention_to_active_cache(lm.kv_cache)
        self.sample_rate = self.model.tts_model.sample_rate
        self.seconds_per_frame = (self.model.tts_model.patch_size *
                                  self.model.tts_model._decode_chunk_size / self.sample_rate)
        self.normalizer = TextNormalizer() if config["normalize"] else None
        params = inspect.signature(self.model._generate).parameters
        required = {"reference_wav_path", "prompt_wav_path", "prompt_text", "cfg_value",
                    "inference_timesteps", "normalize", "denoise", "retry_badcase",
                    "min_len", "max_len", "retry_badcase_ratio_threshold", "streaming"}
        if not required.issubset(params):
            raise RuntimeError(f"VoxCPM {self.version} 的生成接口与工作室不匹配")
        self.accepts_seed = "seed" in params
        decoder = self.model.tts_model.feat_decoder
        diffusion = {key: config[key] for key in ("temperature", "sway_sampling_coef", "use_cfg_zero_star")}
        available = inspect.signature(decoder.forward).parameters
        if not all(key in available for key in diffusion):
            raise RuntimeError("配音模型的 LocDiT 采样接口与当前版本不匹配")
        if any(value != available[key].default for key, value in diffusion.items()):
            decoder.forward = partial(decoder.forward, **diffusion)

    @staticmethod
    def limit_attention_to_active_cache(cache):
        get_layer = cache.get_layer_cache

        def active_layer(index):
            # The upstream mask already excludes every unused slot in this static cache.
            key, value = get_layer(index)
            length = cache.current_length
            return key[:, :, :length, :], value[:, :, :length, :]

        cache.get_layer_cache = active_layer

    def offload_reference_modules(self):
        import torch

        # These modules run around autoregressive sampling and retain their original weights.
        network = self.model.tts_model
        embedding = network.base_lm.embed_tokens.cpu()
        embedding.register_forward_pre_hook(lambda _, args: (args[0].cpu(),))
        embedding.register_forward_hook(lambda _, args, value: value.to(self.device))
        vae = network.audio_vae.cpu()
        encode, decode = vae.encode, vae.decode
        vae.encode = lambda value, *args, **kwargs: encode(value.cpu(), *args, **kwargs)
        vae.decode = lambda value, *args, **kwargs: decode(value.cpu(), *args, **kwargs)
        torch.cuda.empty_cache()

    @staticmethod
    def prepare_reference(source, work, denoise):
        path = work / "reference-input.wav"
        reference_wav(source, path)
        if not denoise:
            return path
        import torch
        from voxcpm import zipenhancer
        weights = local_path("zip_model", "models/ZipEnhancer")
        if not (weights / "configuration.json").is_file():
            raise FileNotFoundError("未安装 ZipEnhancer 权重，请运行 install.bat")
        output = work / "reference-enhanced.wav"
        temporary = output.with_suffix(".pending.wav")
        torch.set_num_threads(min(os.cpu_count() or 4, 8))
        with patch.object(zipenhancer, "pipeline", partial(zipenhancer.pipeline, device="cpu")):
            enhancer = zipenhancer.ZipEnhancer(str(weights))
        enhancer.enhance(str(path), output_path=str(temporary), normalize_loudness=False)
        temporary.replace(output)
        if not output.is_file() or output.stat().st_size <= 44:
            raise RuntimeError("ZipEnhancer 未生成有效参考录音")
        return output

    def normalize(self, text):
        return self.normalizer.normalize(text) if self.normalizer else text

    def generate(self, text, config, reference, transcript, seed, check_job):
        import numpy as np
        import torch

        kwargs = {
            "reference_wav_path": str(reference),
            "cfg_value": config["cfg_value"],
            "inference_timesteps": config["inference_timesteps"],
            "min_len": config["min_len"],
            "max_len": config["max_len"],
            "retry_badcase_ratio_threshold": config["retry_badcase_ratio_threshold"],
            "normalize": False,
            "denoise": False,
            "retry_badcase": False,
        }
        if self.accepts_seed:
            kwargs["seed"] = seed
        else:
            torch.manual_seed(seed)
        if config["cloning_mode"] == "ultimate":
            kwargs.update(prompt_wav_path=str(reference), prompt_text=transcript)
        elif config["style"].strip():
            text = f"({config['style'].strip()}){text}"
        handle = self.model.tts_model.feat_decoder.register_forward_pre_hook(
            lambda _module, _inputs: check_job())
        try:
            if config["streaming"]:
                from contextlib import closing

                with closing(self.model.generate_streaming(text=text, **kwargs)) as stream:
                    parts = [np.asarray(part).reshape(-1) for part in stream]
                return np.concatenate(parts) if parts else np.empty(0, dtype=np.float32)
            return self.model.generate(text=text, **kwargs)
        finally:
            handle.remove()
