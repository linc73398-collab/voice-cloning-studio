import argparse
import contextlib
import logging
import re
import shutil
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic
from uuid import uuid4

import numpy as np
import soundfile as sf
from filelock import FileLock, Timeout

from export_mp3 import export
from model_loader import VoiceModel
from preprocess import segment
from quality_check import inspect_clip, profile
from settings import (JOBS, ROOT, ffmpeg, identifier, load_config, read_json, resolved_config, validate,
                      whisper, within, write_json)


class JobDeleted(Exception):
    pass


def job_dir(job_id):
    return within(JOBS, identifier(job_id))


def deletion_marker(work):
    return work / ".delete-requested"


def check_job(work):
    if deletion_marker(work).exists():
        raise JobDeleted("配音任务已删除")


def job_lock(work):
    locks = JOBS.parent / "job-locks"
    locks.mkdir(parents=True, exist_ok=True)
    return FileLock(locks / f"{work.name}.lock", timeout=0)


def recycle_deleted(work):
    trash = JOBS.parent / "trash"
    trash.mkdir(parents=True, exist_ok=True)
    try:
        work.rename(within(trash, work.name))
    except (FileNotFoundError, PermissionError):
        # A Windows audio reader can temporarily keep a clip open.
        pass


def recycle_if_idle(work):
    try:
        with job_lock(work):
            if deletion_marker(work).exists():
                recycle_deleted(work)
    except Timeout:
        pass


def delete_job(job_id):
    work = job_dir(job_id)
    if not (work / "job.json").is_file():
        raise FileNotFoundError("任务不存在")
    deletion_marker(work).touch()
    recycle_if_idle(work)


def job_info(job_id):
    work = job_dir(job_id)
    if deletion_marker(work).exists():
        raise FileNotFoundError("任务已删除")
    manifest = read_json(work / "job.json")
    if not manifest:
        raise FileNotFoundError("任务不存在")
    return manifest


def create_job(text, title=None, markdown=True, config=None):
    config = validate(config) if config else load_config()
    if config["cloning_mode"] is None:
        raise ValueError("请在控制台选择并保存克隆模式")
    reference = within(ROOT, config["reference_audio"])
    original = within(ROOT, config["reference_text"])
    if not reference.is_file():
        raise FileNotFoundError("请先在控制台导入并选择本人录音")
    transcript = original.read_text(encoding="utf-8-sig").strip() if original.is_file() else ""
    if config["cloning_mode"] == "ultimate" and not transcript:
        raise ValueError("极限克隆需要参考录音的准确原文，请在控制台保存")
    if len(text) > 100_000:
        raise ValueError("单个任务最多支持 100000 字")
    parts = segment(text, markdown)
    title = (title or parts[0][:28]).strip()
    job_id = uuid4().hex
    JOBS.mkdir(parents=True, exist_ok=True)
    work = within(JOBS, f".staging-{job_id}")
    work.mkdir()
    try:
        shutil.copyfile(reference, work / ("reference-source" + reference.suffix.lower()))
        (work / "reference.txt").write_text(transcript, encoding="utf-8")
        (work / "source.txt").write_text(text, encoding="utf-8")
        job = {"id": job_id, "title": title, "state": "queued", "stage": "等待生成",
               "created_at": datetime.now().isoformat(timespec="seconds"), "config": config,
               "reference_source": "reference-source" + reference.suffix.lower(),
               "parts": [{"number": index, "text": part, "state": "pending", "attempts": []}
                         for index, part in enumerate(parts, 1)]}
        write_json(work / "job.json", job)
        work.rename(job_dir(job_id))
    finally:
        if work.is_dir():
            shutil.rmtree(work)
    return job_id


def list_jobs():
    jobs = []
    for path in JOBS.glob("*/job.json"):
        if path.parent.name.startswith("."):
            continue
        if deletion_marker(path.parent).exists():
            recycle_if_idle(path.parent)
            continue
        job = read_json(path)
        if job:
            jobs.append(job)
    return sorted(jobs, key=lambda job: job["created_at"], reverse=True)


def destination_for(job):
    output = within(ROOT, job["config"]["output_directory"])
    output.mkdir(parents=True, exist_ok=True)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", job["title"]).strip(". ")[:70] or "口播"
    now = datetime.now()
    while True:
        path = output / f"{title}_{now:%Y-%m-%d_%H-%M-%S}.mp3"
        if not path.exists():
            return path
        now += timedelta(seconds=1)


def clip_path(work, number):
    return work / f"part-{number:04d}.wav"


def review_candidate(work, job, part, normalize, baseline, save, log):
    check_job(work)
    number = part["number"]
    candidate = work / f"part-{number:04d}-candidate.wav"
    samples, rate = sf.read(candidate, dtype="float32")
    accepted_speeds = [p["quality"]["characters_per_second"] for p in job["parts"]
                       if p["state"] == "passed" and p.get("quality", {}).get("characters_per_second")]
    speed_baseline = statistics.median(accepted_speeds) if accepted_speeds else None
    job["stage"] = f"正在质检第 {number} 段"
    save()
    result = inspect_clip(candidate, samples, rate, part["normalized_text"], normalize,
                          baseline, speed_baseline)
    check_job(work)
    seed = part.pop("candidate_seed")
    part["attempts"][-1].append({"seed": seed, **result})
    part["quality"] = result
    log.info("quality segment=%s passed=%s issues=%s review=%s", number,
             result["passed"], result.get("issues"), result.get("review"))
    if result["passed"]:
        candidate.replace(clip_path(work, number))
        part["state"] = "passed"
    save()
    return result["passed"]


def generate_part(work, job, part, model, reference, transcript, baseline, save, log):
    import torch

    config = job["config"]
    expected = part.get("normalized_text")
    if expected is None:
        expected = part["normalized_text"] = model.normalize(part["text"])
    if not expected.strip():
        raise ValueError(f"第 {part['number']} 段规范化后为空")
    number = part["number"]
    limit = 1 + (config["max_retries"] if config["retry_badcase"] else 0)
    if not part["attempts"] or part["state"] in {"pending", "failed"}:
        part["attempts"].append([])
    for attempt in range(len(part["attempts"][-1]) + 1, limit + 1):
        part["state"] = "generating"
        job.update(stage=f"正在生成第 {number} 段（第 {attempt}/{limit} 次）", active_part=number)
        save()
        seed = config["seed"]
        if seed is None:
            seed = int(uuid4().hex[:7], 16)
        else:
            seed = (seed + number + attempt - 2) % (2**32)
        log.info("segment=%s attempt=%s seed=%s call=%s cfg_value=%s "
                 "inference_timesteps=%s mode=%s reference=%s normalize_applied=%s "
                 "normalize_changed=%s denoise_applied=%s min_len=%s max_len=%s length_ratio=%s "
                 "temperature=%s sway_sampling_coef=%s cfg_zero_star=%s", number, attempt, seed,
                 "VoxCPM.generate_streaming" if config["streaming"] else "VoxCPM.generate",
                 config["cfg_value"], config["inference_timesteps"], config["cloning_mode"],
                 reference.name, config["normalize"], expected != part["text"], config["denoise"],
                 config["min_len"], config["max_len"], config["retry_badcase_ratio_threshold"],
                 config["temperature"], config["sway_sampling_coef"], config["use_cfg_zero_star"])
        check_job(work)
        frames = 0
        next_update = monotonic() + 1.5

        def report_frame():
            nonlocal frames, next_update
            check_job(work)
            frames += 1
            now = monotonic()
            if now >= next_update:
                seconds = frames * model.seconds_per_frame
                job["stage"] = f"正在生成第 {number} 段（第 {attempt}/{limit} 次，已生成 {seconds:.1f} 秒）"
                save()
                next_update = now + 1.5

        samples = np.asarray(model.generate(expected, config, reference, transcript, seed,
                                             report_frame),
                             dtype=np.float32).reshape(-1)
        check_job(work)
        candidate = work / f"part-{number:04d}-candidate.wav"
        staging = candidate.with_suffix(".pending.wav")
        sf.write(staging, samples, model.sample_rate, subtype="FLOAT")
        staging.replace(candidate)
        part["candidate_seed"] = seed
        if model.device == "cuda":
            torch.cuda.empty_cache()
        if review_candidate(work, job, part, model.normalize, baseline, save, log):
            return
    part["state"] = "failed"
    save()


def run_job(job_id, redo=None):
    work = job_dir(job_id)
    if not (work / "job.json").is_file():
        raise FileNotFoundError("任务不存在")
    try:
        with FileLock(ROOT / "cache" / "inference.lock", timeout=0):
            with job_lock(work):
                try:
                    check_job(work)
                    return execute_job(job_id, work, redo)
                finally:
                    if deletion_marker(work).exists():
                        recycle_deleted(work)
    except Timeout as error:
        raise RuntimeError("已有推理任务正在运行，任务已保存，可稍后续跑") from error


def execute_job(job_id, work, redo):
    job = job_info(job_id)
    config = job["config"] = validate(job["config"])
    parts = job["parts"]
    if redo is not None and not 1 <= redo <= len(parts):
        raise ValueError("指定片段超出范围")
    if redo is None and job.get("output") and job["state"] == "complete" and within(ROOT, job["output"]).is_file():
        return job

    def save():
        write_json(work / "job.json", job)

    log = logging.getLogger(f"voice_studio.{job_id}")
    log.setLevel(logging.INFO)
    logs = ROOT / "logs"
    logs.mkdir(exist_ok=True)
    handler = logging.FileHandler(logs / f"{job_id}.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    if redo:
        parts[redo - 1]["state"] = "pending"
        parts[redo - 1].pop("candidate_seed", None)
    job.update(state="running", stage="正在准备参考录音", error=None, active_part=None)
    save()
    try:
        log.info("reference_prepare denoise=%s", config["denoise"])
        pending = [p for p in parts if (redo is None or redo == p["number"]) and
                   (p["state"] != "passed" or not clip_path(work, p["number"]).is_file())]
        if pending:
            reference = work / job.get("prepared_reference", "not-prepared")
            if not reference.is_file():
                reference = VoiceModel.prepare_reference(work / job["reference_source"], work, config["denoise"])
                job["prepared_reference"] = reference.name
            check_job(work)
            reference_samples, reference_rate = sf.read(reference, dtype="float32")
            baseline = profile(reference_samples, reference_rate)
            if any("candidate_seed" in part for part in pending):
                from voxcpm.utils.text_normalize import TextNormalizer

                normalizer = TextNormalizer().normalize if config["normalize"] else str
                pending = [part for part in pending if "candidate_seed" not in part or
                           not review_candidate(work, job, part, normalizer, baseline, save, log)]
        if pending:
            job["stage"] = "正在加载配音模型"
            save()
            log.info("model_loading device=%s", config["device"])
            model = VoiceModel(config)
            check_job(work)
            job.update(sample_rate=model.sample_rate, device=model.device, version=model.version)
            save()
            log.info("model_loaded version=%s device=%s sample_rate=%s memory_mode=%s",
                     model.version, model.device, model.sample_rate, model.memory_mode)
            log.info("reference_ready zipenhancer=%s audio_bytes=%s text_normalizer=%s",
                     config["denoise"], reference.stat().st_size, type(model.normalizer).__name__)
            transcript = (work / "reference.txt").read_text(encoding="utf-8")
            for part in pending:
                generate_part(work, job, part, model, reference, transcript, baseline, save, log)
            if model.device == "cuda":
                import torch

                log.info("cuda_peak_allocated_mib=%.0f cuda_peak_reserved_mib=%.0f",
                         torch.cuda.max_memory_allocated() / 2**20,
                         torch.cuda.max_memory_reserved() / 2**20)
        failed = [p["number"] for p in parts if p["state"] != "passed" or
                  not clip_path(work, p["number"]).is_file()]
        check_job(work)
        if failed:
            job.update(state="needs_review", stage="片段待检查", failed_segments=failed)
        else:
            job.update(stage="正在合并并导出 MP3", active_part=None, failed_segments=[])
            save()
            destination = destination_for(job)
            job["loudness_before"] = export([clip_path(work, p["number"]) for p in parts],
                                            work, destination, config, job["sample_rate"], job_id)
            if config.get("keep_wav"):
                shutil.copyfile(work / "narration.wav", destination.with_suffix(".wav"))
            (work / "narration.wav").unlink(missing_ok=True)
            job.update(state="complete", stage="MP3 已导出", output=destination.relative_to(ROOT).as_posix())
            log.info("exported bitrate_kbps=%s speed=%s path=%s",
                     config["bitrate_kbps"], config["postprocess_speed"], destination)
        save()
        return job
    except JobDeleted:
        log.info("job deleted")
        raise
    except BaseException as error:
        log.exception("job failed")
        job.update(state="interrupted" if isinstance(error, KeyboardInterrupt) else "error",
                   stage="任务中断" if isinstance(error, KeyboardInterrupt) else "生成失败",
                   error=str(error) or type(error).__name__)
        save()
        raise
    finally:
        log.removeHandler(handler)
        handler.close()


def doctor():
    import torch
    from importlib.metadata import version

    cuda = torch.cuda.is_available()
    if cuda:
        torch.ones(2, device="cuda").sum().item()
    from settings import local_path

    for location, files in (("models/VoxCPM2", ("config.json", "model.safetensors", "audiovae.pth")),
                            ("models/ZipEnhancer", ("configuration.json", "pytorch_model.bin"))):
        if not all((local_path("", location) / name).is_file() for name in files):
            raise FileNotFoundError("声音引擎或降噪权重不完整")
    return {"python": sys.version.split()[0], "torch": torch.__version__, "cuda": torch.version.cuda,
            "cuda_test": cuda, "gpu": torch.cuda.get_device_name(0) if cuda else None,
            "vram_mib": torch.cuda.get_device_properties(0).total_memory // 2**20 if cuda else None,
            "voxcpm": version("voxcpm"), "ffmpeg": ffmpeg(), "whisper": whisper()}


def main():
    import json

    parser = argparse.ArgumentParser(description="声音克隆工作台配音")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path)
    source.add_argument("--text")
    source.add_argument("--stdin", action="store_true")
    source.add_argument("--resume")
    source.add_argument("--doctor", action="store_true")
    parser.add_argument("--title")
    parser.add_argument("--voice", help="声音档案 ID，省略时使用已保存的默认档案")
    parser.add_argument("--segment", type=int)
    options = parser.parse_args()
    if options.segment is not None and not options.resume:
        parser.error("--segment requires --resume")
    job_id = options.resume
    try:
        with contextlib.redirect_stdout(sys.stderr):
            if options.doctor:
                payload = doctor()
            else:
                if not job_id:
                    title = options.title
                    markdown = True
                    if options.input:
                        if options.input.suffix.lower() not in {".txt", ".md", ".markdown"}:
                            raise ValueError("输入文件必须为 TXT 或 Markdown")
                        text = options.input.read_text(encoding="utf-8-sig")
                        markdown = options.input.suffix.lower() != ".txt"
                        title = title or options.input.stem
                    else:
                        text = sys.stdin.buffer.read().decode("utf-8-sig") if options.stdin else options.text
                    selected = resolved_config(options.voice) if options.voice else None
                    job_id = create_job(text, title, markdown, selected)
                job = run_job(job_id, redo=options.segment)
                payload = {"job_id": job_id, "status": job["state"],
                           "output": str(within(ROOT, job["output"])) if job["state"] == "complete" else None,
                           "quality_report": str(job_dir(job_id) / "job.json"),
                           "failed_segments": job.get("failed_segments", [])}
        print(json.dumps(payload, ensure_ascii=True))
        return 0 if payload.get("status", "complete") == "complete" else 2
    except (Exception, KeyboardInterrupt) as error:
        print(json.dumps({"status": "error", "job_id": job_id, "error": str(error) or type(error).__name__},
                         ensure_ascii=True))
        return 130 if isinstance(error, KeyboardInterrupt) else 1


if __name__ == "__main__":
    raise SystemExit(main())
