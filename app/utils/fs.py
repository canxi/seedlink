"""
文件系统路径工具模块
"""

import os


def is_subpath(path: str, parent: str) -> bool:
    """判断 path 是否为 parent 本身或其子路径

    按目录分隔符精确比较，避免简单前缀匹配把 /media2 误判为 /media 的子路径。
    """
    path = os.path.abspath(path)
    parent = os.path.abspath(parent)
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)
