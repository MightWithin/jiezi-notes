"""界面与批量脚本共用的结果归属判断。扫描时只读，恢复需用户启动任务。"""
import json
import os
from pathlib import Path
import re
import shutil

VIDEO_EXT = (".mp4", ".mkv", ".mov", ".m4v", ".avi", ".flv", ".ts")
EXPORTS = ("完整原文.txt", "带时间戳原文.md", "课程字幕.srt", "课程字幕.vtt")
RAW = "原始结果.json"


def metadata(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def siblings(path):
    return [n for n in os.listdir(path.parent) if n.lower().endswith(VIDEO_EXT)
            and not n.startswith(".") and Path(n).stem.casefold() == path.stem.casefold()]


def board_dir(path, names=None):
    """旧目录归 index.json 中的录像。其他同名录像各自使用含扩展名的目录。"""
    path = Path(path)
    root = path.parent / "板书"
    normal = root / path.stem
    # 不能放在「板书/同名录像」下，重截「同名录像.mp4」会把整个目录移走。
    separate = path.parent / "板书（同名录像）" / path.name
    if separate.exists():
        return separate
    index = normal / "index.json"
    if index.is_file():
        video = metadata(index).get("video")
        if isinstance(video, str) and video:
            return normal if Path(video).name == path.name else separate
    names = siblings(path) if names is None else names
    if len(names) > 1:
        return separate
    return normal


def matching_dir(path, root, legacy=False):
    """优先核对当前任务的精确目录。搬过家的旧结果允许路径变化，但必须核对原文件。"""
    if not root.is_dir():
        return None
    import transcribe
    try:
        identity = transcribe.task_identity(path.resolve())
    except OSError:
        return None
    exact = root / transcribe.task_name(identity)
    if (exact / RAW).is_file():
        return exact
    pattern = re.compile(re.escape(path.stem) + r"-[0-9a-f]{12}")
    if legacy:
        candidates = []
        for base, dirs, files in os.walk(root):
            folder = Path(base)
            if len(folder.relative_to(root).parts) >= 3:
                dirs.clear()
            if RAW in files:
                candidates.append(folder)
    else:
        candidates = root.iterdir()
    matches, unverified = [], []
    for folder in candidates:
        if not pattern.fullmatch(folder.name) or not (folder / RAW).is_file():
            continue
        original = metadata(folder / "任务.json").get("source")
        if isinstance(original, list) and len(original) >= 4 and isinstance(original[0], str):
            if Path(original[0]).name == path.name and original[1:4] == identity[1:4]:
                matches.append(folder)
        elif metadata(folder / "输入信息.json").get("source") == identity[0]:
            matches.append(folder)
        elif not legacy and not (folder / "任务.json").exists() and not (folder / "输入信息.json").exists():
            # 早期导出没有来源元数据。仅在本目录且文件名无歧义时兼容。
            if len(siblings(path)) == 1:
                unverified.append(folder)
    if matches:
        return max(matches, key=lambda d: (complete(d), d.name))
    return unverified[0] if len(unverified) == 1 else None


def complete(folder):
    # 无语音时完整原文可以为空，时间戳稿和字幕仍有文件头或换行。
    return all((folder / n).is_file() and (n == "完整原文.txt" or (folder / n).stat().st_size)
               for n in EXPORTS)


def restore(path, source):
    """没有任何联网分支。旧工具目录只读，现有稿件不覆盖。"""
    import fcntl
    import transcribe
    folder = path.parent / "转写" / source.name
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if source != folder:
            for name in (RAW, "输入信息.json", "任务.json", *EXPORTS):
                target = folder / name
                if (source / name).is_file() and not target.exists():
                    tmp = target.with_suffix(target.suffix + ".copy")
                    shutil.copy2(source / name, tmp)
                    tmp.replace(target)
        if not complete(folder):
            transcribe.export(json.loads((folder / RAW).read_text(encoding="utf-8")), folder, repair=True)
    return folder


if __name__ == "__main__":
    import sys
    action, video = sys.argv[1:3]
    path = Path(video).absolute()
    if action == "board":
        print(board_dir(path))
    else:
        result = matching_dir(path, path.parent / "转写")
        if action == "restore":
            result = result or matching_dir(path, Path(sys.argv[3]), legacy=True)
            if result and (result.parent != path.parent / "转写" or not complete(result)):
                result = restore(path, result)
        if result:
            print(result / "带时间戳原文.md")
