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
    return app_path(Path.home() / 'Library/Application Support', *parts)


def session_dir(source, identity):
    # 独立版移动位置后仍用同一会话。按目录判断，退出登录删掉会话文件后不会重新读到旧会话。
    key = 'app' if os.environ.get('NOTES_STANDALONE') == '1' else identity
    return support_path(source, key)


def settings_dir(tool):
    if os.environ.get('NOTES_DATA_DIR'):
        return os.environ['NOTES_DATA_DIR']
    if os.environ.get('NOTES_STANDALONE') == '1':
        return str(support_path('界面设置.json').parent)
    return tool
