"""改名后的数据位置。按用途和工具目录分别兼容旧安装，不搬动或复制登录凭据。"""
import os
from pathlib import Path

NAME = '芥子听课'
PREVIOUS_NAME = '芝麻听课'


def app_path(parent, *parts, windows=False):
    """新路径优先。仅在旧路径已存在时沿用它，其他课程或安装的目录互不影响。"""
    name, previous = ('JieziTingke', 'ZhimaTingke') if windows else (NAME, PREVIOUS_NAME)
    current = parent.joinpath(name, *parts)
    old = parent.joinpath(previous, *parts)
    return old if not current.exists() and old.exists() else current


def support_path(*parts):
    base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
    return app_path(base, *parts, windows=True)


def session_dir(source, identity):
    return support_path(source, identity)


def settings_dir(tool):
    return os.environ.get('NOTES_DATA_DIR') or str(support_path('settings'))
