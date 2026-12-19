import shutil
import argparse
import base64
import binascii
import hashlib
import hmac
import io
import logging
import os
import socket
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, UnidentifiedImageError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from generate import clip_path, create_job, delete_job, job_dir, job_info, list_jobs
from settings import (BRAND, CONFIG, DATA, DEFAULTS, ROOT, identifier, profile_params,
                      read_json, resolved_config, within, write_json)
from voice_library import import_voice, transcribe, voice_info, voice_path, list_voices

app = FastAPI(title="声音克隆工作台", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
WEB = ROOT / "webui"
TASKS = ThreadPoolExecutor(max_workers=1)
SUBMIT = Lock()
CONFIG_WRITE = Lock()
RUNNING = {}
PASSWORD = os.getenv("VOICE_STUDIO_PASSWORD", "")
AUTH_REQUIRED = bool(PASSWORD)
LOG = logging.getLogger("voice_studio")
DEFAULT_PORT = 8765
INSTANCE_ID = hashlib.sha256(os.path.normcase(str(ROOT)).encode()).hexdigest()


def authorized(request):
    header = request.headers.get("authorization", "")
    scheme, _, credential = header.partition(" ")
    if scheme.lower() != "basic" or len(credential) > 4096:
        return False
    try:
        supplied = base64.b64decode(credential, validate=True)
    except (ValueError, binascii.Error):
        return False
    return hmac.compare_digest(supplied, ("studio:" + PASSWORD).encode())


@app.middleware("http")
async def local_requests(request: Request, next_call):
    if AUTH_REQUIRED and not authorized(request):
        return JSONResponse({"detail": "请登录声音工作台"}, status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="Voice Studio", charset="UTF-8"',
                                     "Cache-Control": "no-store"})
    if request.method in {"POST", "PUT", "DELETE"} and request.headers.get("x-voice-studio") != "1":
        return JSONResponse({"detail": "需要从本地工作室发起请求"}, status_code=403)
    response = await next_call(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.exception_handler(ValueError)
async def invalid(_, error):
    return JSONResponse({"detail": str(error)}, status_code=400)


@app.exception_handler(FileNotFoundError)
async def missing(_, error):
    return JSONResponse({"detail": str(error)}, status_code=404)


@app.exception_handler(RuntimeError)
async def operation_error(_, error):
    LOG.error("Operation failed", exc_info=error)
    return JSONResponse({"detail": "处理失败，请检查录音格式和运行环境，详见运行日志。"},
                        status_code=500)


@app.get("/")
def home():
    return FileResponse(WEB / "index.html")


@app.get("/api/instance")
def instance():
    return {"instance": INSTANCE_ID}


@app.get("/guide")
@app.get("/使用手册.html")
def user_guide():
    return FileResponse(ROOT / "使用手册.html", media_type="text/html")


@app.get("/技术与许可证.html")
def technical_guide():
    return FileResponse(ROOT / "技术与许可证.html", media_type="text/html")


app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.get("/api/config")
def configuration():
    state = read_json(CONFIG)
    voice_id = state.get("active_voice")
    if voice_id:
        try:
            return {"voice_id": voice_id, **profile_settings(voice_id)}
        except FileNotFoundError:
            pass
    return {"voice_id": None, **DEFAULTS}


def profile_settings(voice_id):
    return profile_params(read_json(voice_path(voice_id) / "info.json").get("params", {}))


@app.get("/api/voices/{voice_id}/settings")
def voice_settings(voice_id: str):
    return {"voice_id": voice_id, **profile_settings(voice_id)}


@app.put("/api/config")
def save_config(payload: dict):
    voice_id = payload.get("voice_id")
    with CONFIG_WRITE:
        folder = voice_path(voice_id)
        state = read_json(CONFIG)
        info = read_json(folder / "info.json")
        if "params" in payload:
            if not isinstance(payload["params"], dict):
                raise ValueError("声音配置须为对象")
            info["params"] = profile_params({**info.get("params", {}), **payload["params"]})
            write_json(folder / "info.json", info)
        state["active_voice"] = voice_id
        write_json(CONFIG, state)
        return configuration()


@app.get("/api/voices/{voice_id}/presets")
def presets(voice_id: str):
    return [{"id": p.stem, "name": read_json(p)["name"]}
            for p in sorted((voice_path(voice_id) / "presets").glob("*.json"))]


@app.post("/api/voices/{voice_id}/presets")
def save_preset(voice_id: str, payload: dict):
    name = str(payload.get("name", "")).strip()
    if not name or len(name) > 60:
        raise ValueError("请输入 1 至 60 字的预设名称")
    from uuid import uuid4

    incoming = payload.get("config", {})
    if not isinstance(incoming, dict):
        raise ValueError("声音配置须为对象")
    with CONFIG_WRITE:
        existing = next((p for p in presets(voice_id) if p["name"] == name), None)
        preset_id = existing["id"] if existing else uuid4().hex
        snapshot = profile_params({**profile_settings(voice_id), **incoming})
        write_json(voice_path(voice_id) / "presets" / f"{preset_id}.json",
                   {"name": name, "config": snapshot})
    return {"id": preset_id}


@app.get("/api/voices/{voice_id}/presets/{preset_id}")
def load_preset(voice_id: str, preset_id: str):
    data = read_json(voice_path(voice_id) / "presets" / f"{identifier(preset_id)}.json")
    if not data:
        raise FileNotFoundError("预设不存在")
    return data


@app.delete("/api/voices/{voice_id}/presets/{preset_id}")
def delete_preset(voice_id: str, preset_id: str):
    with CONFIG_WRITE:
        (voice_path(voice_id) / "presets" / f"{identifier(preset_id)}.json").unlink()
    return {"deleted": True}


@app.get("/api/voices")
def voices():
    return list_voices()


@app.post("/api/voices")
def upload_voice(audio: UploadFile = File(...), name: str = Form(""),
                 consent: bool = Form(False)):
    if not consent:
        raise ValueError("请先确认声音使用授权")
    suffix = Path(audio.filename or "").suffix.lower()
    cache = ROOT / "cache"
    cache.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        path = Path(temp) / f"upload{suffix}"
        with path.open("wb") as stream:
            total = 0
            while chunk := audio.file.read(1024 * 1024):
                total += len(chunk)
                if total > 100 * 1024**2:
                    raise ValueError("参考录音最大 100 MB")
                stream.write(chunk)
        return import_voice(path, name or "参考录音", consent)


@app.put("/api/voices/{voice_id}")
def rename_voice(voice_id: str, payload: dict):
    name = str(payload.get("name", "")).strip()
    if not 1 <= len(name) <= 100:
        raise ValueError("档案名称须为 1 至 100 字")
    with CONFIG_WRITE:
        folder = voice_path(voice_id)
        info = read_json(folder / "info.json")
        write_json(folder / "info.json", {**info, "name": name})
        return voice_info(folder)


@app.delete("/api/voices/{voice_id}")
def remove_voice(voice_id: str):
    with CONFIG_WRITE:
        folder = voice_path(voice_id)
        if any(not item.done() for item in tuple(RUNNING.values())):
            raise HTTPException(409, "请等待生成队列结束后再删除档案")
        # Jobs snapshot the source. Remove active and previously recycled copies.
        from filelock import FileLock, Timeout
        try:
            with FileLock(ROOT / "cache" / "inference.lock", timeout=0):
                for directory in (ROOT / "cache" / "jobs", ROOT / "cache" / "trash"):
                    for manifest in directory.glob("*/job.json"):
                        job = read_json(manifest)
                        if job.get("config", {}).get("voice_id") == voice_id:
                            shutil.rmtree(within(directory, manifest.parent.name))
                            for suffix in (".log", ".console.log"):
                                (ROOT / "logs" / (identifier(job["id"]) + suffix)).unlink(missing_ok=True)
                shutil.rmtree(folder)
        except Timeout as error:
            raise HTTPException(409, "生成中，请等任务结束后再删除档案") from error
        state = read_json(CONFIG)
        if state.get("active_voice") == voice_id:
            write_json(CONFIG, {**state, "active_voice": None})
    return {"deleted": True}


@app.get("/api/voices/{voice_id}/audio")
def audio(voice_id: str):
    return FileResponse(voice_path(voice_id) / "reference.wav", media_type="audio/wav")


@app.post("/api/voices/{voice_id}/transcribe")
def recognize(voice_id: str):
    return {"transcript": transcribe(voice_path(voice_id) / "reference.wav")}


@app.put("/api/voices/{voice_id}/transcript")
def save_transcript(voice_id: str, payload: dict):
    text = str(payload.get("transcript", "")).strip()
    if len(text) > 20000:
        raise ValueError("参考原文过长")
    with CONFIG_WRITE:
        folder = voice_path(voice_id)
        temp = folder / "reference.pending.txt"
        temp.write_text(text, encoding="utf-8")
        temp.replace(folder / "reference.txt")
        return voice_info(folder)


def summarize(job):
    active = job.get("active_part")
    running = RUNNING.get(job["id"])
    return {"id": job["id"], "title": job["title"], "created_at": job["created_at"],
            "state": job["state"], "stage": job["stage"], "active_part": active,
            "total": len(job["parts"]), "done": sum(p["state"] == "passed" for p in job["parts"]),
            "device": job.get("device"),
            "error": "配音处理失败，详情见本机日志。" if job.get("error") else None,
            "active_in_ui": bool(running and not running.done()),
            "output": Path(job["output"]).name if job.get("output") else None}


def dispatch(job_id, part=None):
    def worker():
        logs = ROOT / "logs"
        logs.mkdir(exist_ok=True)
        arguments = [sys.executable, "-u", "-X", "faulthandler",
                     str(ROOT / "scripts" / "generate.py"), "--resume", job_id]
        if part is not None:
            arguments += ["--segment", str(part)]
        with (logs / f"{job_id}.console.log").open("ab") as stream:
            try:
                code = subprocess.run(arguments, cwd=ROOT, stdout=stream, stderr=stream, check=False).returncode
                detail = f"exit={code} (0x{code & 0xffffffff:08X})"
            except OSError as exc:
                code = None
                detail = f"launch failed: {exc}"
            stream.write(f"\n[worker] {detail}\n".encode("utf-8"))
        if code not in (0, 2):
            LOG.error("job %s %s", job_id, detail)
            try:
                job = job_info(job_id)
            except FileNotFoundError:
                return
            if job["state"] in {"queued", "running"}:
                job.update(state="error", stage="生成进程已退出", error=detail)
                write_json(job_dir(job_id) / "job.json", job)
    with SUBMIT:
        for completed in [key for key, value in RUNNING.items() if value.done()]:
            del RUNNING[completed]
        if job_id in RUNNING:
            raise HTTPException(409, "该任务已在运行或排队")
        RUNNING[job_id] = TASKS.submit(worker)
    return {"id": job_id}


@app.get("/api/jobs")
def jobs():
    return [summarize(job) for job in list_jobs()[:100]]


@app.post("/api/jobs")
def draft_job(payload: dict):
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("请输入要配音的文案")
    with CONFIG_WRITE:
        config = resolved_config(payload.get("voice_id"), payload.get("config", {}))
        return dispatch(create_job(text, str(payload.get("title", "")).strip(),
                                   payload.get("markdown", True) is not False, config))


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = job_info(job_id)
    work = job_dir(job_id)
    return {**summarize(job), "parts": [
        {k: part.get(k) for k in ("number", "state", "text", "quality")} |
        {"has_audio": any(path.is_file() for path in (clip_path(work, part["number"]),
                     work / f"part-{part['number']:04d}-candidate.wav"))}
        for part in job["parts"]
    ]}


@app.delete("/api/jobs/{job_id}")
def remove_job(job_id: str):
    delete_job(job_id)
    return {"deleted": True}


@app.post("/api/jobs/{job_id}/resume")
def resume(job_id: str, payload: dict):
    with CONFIG_WRITE:
        job = job_info(job_id)
        number = payload.get("segment")
        if number is not None and (type(number) is not int or not 1 <= number <= len(job["parts"])):
            raise ValueError("片段编号无效")
        return dispatch(job_id, number)


@app.get("/api/jobs/{job_id}/segment/{number}")
def segment_audio(job_id: str, number: int):
    job = job_info(job_id)
    if not 1 <= number <= len(job["parts"]):
        raise ValueError("片段编号无效")
    work = job_dir(job_id)
    candidate = work / f"part-{number:04d}-candidate.wav"
    path = candidate if candidate.is_file() else clip_path(work, number)
    return FileResponse(path, media_type="audio/wav") if path.is_file() else missing_audio()


def missing_audio():
    raise FileNotFoundError("音频尚未生成")


@app.get("/api/jobs/{job_id}/audio")
def final_audio(job_id: str, download: bool = False):
    job = job_info(job_id)
    if job["state"] != "complete" or not job.get("output"):
        return missing_audio()
    path = within(ROOT, job["output"])
    if not path.is_file():
        return missing_audio()
    return FileResponse(path, media_type="audio/mpeg", filename=path.name if download else None)


@app.get("/api/brand")
def brand():
    return {**BRAND, **read_json(CONFIG).get("brand", {}),
            "logo": (DATA / "logo.png").is_file(), "remote": AUTH_REQUIRED}


@app.put("/api/brand")
def save_brand(payload: dict):
    import re
    values = {name: str(payload.get(name, default)).strip() for name, default in BRAND.items()}
    if not 1 <= len(values["name"]) <= 60 or not 1 <= len(values["headline"]) <= 30:
        raise ValueError("工作台名称须为 1 至 60 字，短品牌名须为 1 至 30 字")
    if len(values["info"]) > 300 or not re.fullmatch(r"#[0-9a-fA-F]{6}", values["accent"]):
        raise ValueError("品牌说明最多 300 字，主题色须为六位颜色值")
    with CONFIG_WRITE:
        write_json(CONFIG, {**read_json(CONFIG), "brand": values})
    return brand()


@app.get("/api/brand/logo")
def logo():
    path = DATA / "logo.png"
    if not path.is_file():
        raise FileNotFoundError("尚未设置 Logo")
    return FileResponse(path, media_type="image/png")


@app.post("/api/brand/logo")
def save_logo(logo: UploadFile = File(...)):
    content = logo.file.read(2 * 1024**2 + 1)
    if len(content) > 2 * 1024**2:
        raise ValueError("Logo 最大 2 MB")
    with CONFIG_WRITE:
        try:
            with Image.open(io.BytesIO(content), formats=("PNG", "JPEG", "WEBP")) as picture:
                if max(picture.size) > 2048:
                    raise ValueError("Logo 最大边长为 2048 像素")
                picture = picture.convert("RGBA")
                picture.thumbnail((512, 512))
                DATA.mkdir(exist_ok=True)
                temp = DATA / ".logo-pending"
                picture.save(temp, format="PNG", optimize=True)
                temp.replace(DATA / "logo.png")
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as error:
            raise ValueError("请选择可读取的 PNG、JPG 或 WebP 图像") from error
    return brand()


@app.delete("/api/brand/logo")
def remove_logo():
    with CONFIG_WRITE:
        (DATA / "logo.png").unlink(missing_ok=True)
    return brand()


def system_memory():
    if os.name == "nt":
        import ctypes
        status = (ctypes.c_uint32 * 16)()
        status[0] = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return (status[2] | status[3] << 32) // 2**20
        return None
    return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20


@app.get("/api/status")
def status():
    binary = shutil.which("nvidia-smi")
    gpu = None
    if binary:
        try:
            result = subprocess.run([binary, "--query-gpu=name,memory.used,memory.total",
                                     "--format=csv,noheader,nounits"], capture_output=True, text=True,
                                    check=True, timeout=3, encoding="utf-8", errors="replace")
            name, used, total = result.stdout.splitlines()[0].rsplit(",", 2)
            gpu = {"name": name.strip(), "used": int(used), "total": int(total)}
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            pass
    data = shutil.disk_usage(ROOT)
    memory = system_memory()
    notices = []
    if not gpu:
        notices.append("未发现 NVIDIA 显卡，使用 CPU 时生成较慢。")
    elif gpu["total"] < 8 * 1000:
        notices.append("显存低于本机验收档位，建议先做短句测试。")
    elif gpu["total"] - gpu["used"] < 4 * 1024 and not any(
            not job.done() for job in tuple(RUNNING.values())):
        notices.append("可用显存较少，请关闭游戏和占用显存的应用。")
    if memory and memory < 16 * 1024:
        notices.append("物理内存低于推荐估算，请留意实际可用内存和虚拟内存。")
    if data.free < 12 * 1024**3:
        notices.append("剩余磁盘空间不足 12 GiB，安装或生成长文前请清理磁盘。")
    return {"gpu": gpu, "ram_mib": memory, "disk_free_gib": round(data.free / 1024**3, 1),
            "notices": notices}


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser(description="启动声音克隆工作台")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--remote", action="store_true", help="为 SSH 隧道启用工作台登录")
    parser.add_argument("--open", action="store_true", help="用默认浏览器打开工作台")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口须为 1 至 65535")
    if (args.remote or AUTH_REQUIRED) and not 16 <= len(PASSWORD) <= 256:
        parser.error("远程模式需要 16 至 256 字符的 VOICE_STUDIO_PASSWORD")
    logs = ROOT / "logs"
    logs.mkdir(exist_ok=True)
    logging.basicConfig(filename=logs / "server.log", encoding="utf-8", level=logging.INFO)
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", args.port))
        except OSError:
            parser.error(f"端口 {args.port} 已占用，请关闭旧工作台或指定其他端口")
    url = f"http://127.0.0.1:{args.port}"
    if args.open:
        import webbrowser
        from threading import Thread
        from time import sleep

        def open_when_listening():
            for _ in range(30):
                try:
                    with socket.create_connection(("127.0.0.1", args.port), timeout=.2):
                        break
                except OSError:
                    sleep(.2)
            else:
                return
            webbrowser.open(url)

        Thread(target=open_when_listening, daemon=True).start()
    print(f"声音克隆工作台 {url}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False)
