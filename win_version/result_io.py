"""Windows 中文路径的图片读写及同目录原子替换。"""
from pathlib import Path
from tempfile import NamedTemporaryFile


def publish(path, data):
    path = Path(path)
    if not data:
        raise ValueError(f"输出内容为空：{path.name}")
    tmp = NamedTemporaryFile(dir=path.parent, prefix=".jiezi-", delete=False)
    try:
        with tmp:
            if tmp.write(data) != len(data):
                raise OSError(f"写入不完整：{path.name}")
        Path(tmp.name).replace(path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def write_image(path, image, params=None):
    import cv2
    ok, encoded = cv2.imencode(Path(path).suffix, image, params or [])
    if not ok or encoded is None:
        raise OSError(f"图片编码失败：{Path(path).name}")
    publish(path, encoded.tobytes())


def read_image(path):
    import cv2
    import numpy as np
    image = cv2.imdecode(np.frombuffer(Path(path).read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise OSError(f"无法读取图片：{Path(path).name}")
    return image
