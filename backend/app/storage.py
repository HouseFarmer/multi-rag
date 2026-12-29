"""上传文件通用工具：文件名净化。

上传文件名会进数据库、日志、Content-Disposition 与磁盘路径，
带 ``../``、控制字符或换行的名字既会污染日志，也可能被下游当成路径使用，
所以统一在入口净化，上传接口与对话附件共用同一份规则。
"""
from __future__ import annotations

import os
import re

_MAX_NAME_LEN = 200


def safe_filename(name: str | None) -> str:
    """只保留文件名本身：去掉目录部分与控制字符，限制长度。"""
    base = os.path.basename((name or "").replace("\\", "/"))
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    return base[:_MAX_NAME_LEN] or "unnamed"
