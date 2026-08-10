# -*- coding: utf-8 -*-
"""通用工具：路径、JSON、SHA1"""

import hashlib
import json
import sys
from pathlib import Path


def is_frozen():
    """是否处于 PyInstaller 打包环境。"""
    return bool(getattr(sys, "frozen", False))


def get_base_dir():
    """用户数据目录（可读写）：
    - 打包后：exe 所在目录（可移植，随 exe 移动；不会写进 PyInstaller 临时目录）
    - 开发时：项目根目录
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_app_dir():
    """只读程序资源目录：
    - 打包后：_MEIPASS（onedir 为 _internal，onefile 为临时解压目录）
    - 开发时：项目根目录
    """
    if is_frozen():
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def resource_path(rel):
    """打包内静态资源路径（grass.png 等），适合只读资源。"""
    return get_app_dir() / rel


# 用户数据根目录（config / instances / logs / 令牌缓存都放在这里）
APP_DIR = get_base_dir()


def get_project_root():
    return APP_DIR


def get_instances_dir():
    """游戏安装根目录（用户可在设置中自定义，默认 <项目目录>/instances）。"""
    cfg = read_json("config.json")
    root = cfg.get("game_root")
    if root:
        return Path(root)
    return APP_DIR / "instances"


def get_instance_dir(instance_name):
    return get_instances_dir() / instance_name


def get_minecraft_dir(instance_name):
    return get_instance_dir(instance_name) / ".minecraft"


def ensure_dir(path):
    Path(path).mkdir(parents=True, exist_ok=True)


def resolve_path(path):
    p = Path(path)
    if not p.is_absolute():
        p = APP_DIR / p
    return p


def read_json(path):
    p = resolve_path(path)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def write_json(path, data):
    p = resolve_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_sha1(path):
    """计算文件的 SHA1，失败返回空字符串。"""
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def read_history():
    return read_json("history.json")


def add_history(key, entry):
    """记录一条历史（key: launches / updates），保留最近 20 条。"""
    data = read_json("history.json")
    items = data.setdefault(key, [])
    items.insert(0, entry)
    data[key] = items[:20]
    write_json("history.json", data)
