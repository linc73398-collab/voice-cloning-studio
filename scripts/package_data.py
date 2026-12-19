import argparse
import json
import re
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from settings import BRAND, CONFIG, DATA, ROOT, VOICES, profile_folder, read_json, within
from voice_library import FORMATS


APP_FILES = {"README.md", "SKILL.md", "requirements.txt", "install.bat", "start.bat",
             "install-linux.sh", "start-linux.sh", "使用手册.html", "技术与许可证.html", ".gitignore"}
APP_DIRECTORIES = {"scripts": {".py", ".ps1"}, "webui": {".html", ".css", ".js"},
                   "docs": {".md"}, "developer": {".md"}, "licenses": {".md", ".txt"}}
VOICE_ID = r"[a-z0-9-]{1,64}"
MEGABYTE = 1024**2


def write_source(archive):
    files = [ROOT / name for name in sorted(APP_FILES)]
    for directory, suffixes in APP_DIRECTORIES.items():
        files += sorted(path for path in (ROOT / directory).iterdir() if path.suffix in suffixes)
    for path in files:
        if path.is_file() and not path.is_symlink():
            archive.write(path, path.relative_to(ROOT).as_posix())


def accepted_path(name):
    if name in {"settings.json", "logo.png"}:
        return True
    match = re.fullmatch(fr"voices/samples/{VOICE_ID}/(.+)", name)
    if not match:
        return False
    filename = match[1]
    return (filename in {"info.json", "reference.wav", "reference.txt"} or
            re.fullmatch(fr"presets/{VOICE_ID}\.json", filename) is not None or
            filename.removeprefix("original") in FORMATS and filename.startswith("original."))


def append_data(archive, voice=None, backup=False):
    settings = read_json(CONFIG)
    selected = profile_folder(voice) if voice else None
    if not backup:
        settings = {"active_voice": voice, "brand": {**BRAND, **settings.get("brand", {})}}
    archive.writestr("data/settings.json" if not backup else "settings.json",
                     json.dumps(settings, ensure_ascii=False, indent=2))
    logo = DATA / "logo.png"
    if logo.is_file() and not logo.is_symlink():
        archive.write(logo, "logo.png" if backup else "data/logo.png")
    base = VOICES / "samples"
    for folder in ((selected,) if selected else sorted(base.iterdir()) if base.is_dir() else ()):
        if folder.is_symlink() or not (folder / "reference.wav").is_file():
            continue
        if read_json(folder / "info.json").get("authorized") is not True:
            continue
        for path in sorted(folder.rglob("*")):
            name = path.relative_to(DATA).as_posix()
            if (path.is_file() and not path.is_symlink() and accepted_path(name) and
                    (backup or not path.name.startswith("original."))):
                within(DATA, name)
                archive.write(path, name if backup else "data/" + name)


def make_zip(kind, destination, voice):
    if destination.suffix.lower() != ".zip" or destination.exists():
        raise ValueError("请指定一个尚不存在的 .zip 文件")
    if kind == "customer" and not voice:
        raise ValueError("客户交付包须指定一个已授权声音档案 ID")
    if kind == "customer" and read_json(profile_folder(voice) / "info.json").get("authorized") is not True:
        raise ValueError("客户交付只能包含已确认授权的声音档案")
    if kind != "customer" and voice:
        raise ValueError("--voice 只用于指定客户交付包中的声音档案")
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            if kind != "backup":
                write_source(archive)
            if kind != "blank":
                append_data(archive, voice, backup=kind == "backup")
        # Never overwrite an existing ZIP, including one created concurrently.
        with destination.open("xb") as target, temporary.open("rb") as source:
            try:
                shutil.copyfileobj(source, target)
            except BaseException:
                target.close()
                destination.unlink(missing_ok=True)
                raise
    finally:
        temporary.unlink(missing_ok=True)


def restore(source):
    if DATA.exists() and any(DATA.iterdir()):
        raise ValueError("恢复需要空白实例。请解压一份新的模板，停止工作台后恢复。")
    staging = ROOT / f".restore-{uuid4().hex}"
    staging.mkdir()
    try:
        with ZipFile(source) as archive:
            members = archive.infolist()
            if (len(members) > 2000 or sum(entry.file_size for entry in members) > 2 * 1024**3 or
                    len({entry.filename for entry in members}) != len(members) or
                    "settings.json" not in archive.namelist() or
                    any(not accepted_path(entry.filename) or entry.file_size > 100 * MEGABYTE
                        for entry in members)):
                raise ValueError("备份文件结构无效，或超出恢复大小限制")
            for entry in members:
                path = within(staging, entry.filename)
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as incoming, path.open("xb") as target:
                    shutil.copyfileobj(incoming, target)
        state = read_json(staging / "settings.json")
        if not isinstance(state, dict):
            raise ValueError("备份配置无效")
        active = state.get("active_voice")
        if active and (not isinstance(active, str) or not re.fullmatch(VOICE_ID, active) or
                       not (staging / "voices" / "samples" / active / "reference.wav").is_file()):
            raise ValueError("备份的默认声音档案不完整")
        if DATA.exists():
            DATA.rmdir()
        staging.rename(DATA)
    finally:
        if staging.is_dir():
            shutil.rmtree(staging)


def main():
    parser = argparse.ArgumentParser(description="工作台模板打包、备份与恢复")
    parser.add_argument("action", choices=("blank", "customer", "backup", "restore", "voices"))
    parser.add_argument("path", type=Path, nargs="?")
    parser.add_argument("--voice")
    args = parser.parse_args()
    if args.action == "voices":
        from voice_library import list_voices

        print(json.dumps([{"id": v["id"], "name": v["name"]} for v in list_voices()], ensure_ascii=False))
        return
    if not args.path:
        parser.error("请指定 ZIP 路径")
    try:
        if args.action == "restore":
            restore(args.path)
        else:
            make_zip(args.action, args.path, args.voice)
    except (ValueError, OSError, BadZipFile) as error:
        parser.exit(1, f"操作失败：{error}\n")
    print(f"完成：{args.path.resolve()}")


if __name__ == "__main__":
    main()
