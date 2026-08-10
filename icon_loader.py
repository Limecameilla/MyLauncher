# -*- coding: utf-8 -*-
"""图标加载：后台线程 + 内存缓存 + 磁盘缓存 + 并发上限（解决图标加载慢）。"""

import hashlib
import threading

import requests
from PySide6.QtCore import QThread, Signal

_icon_cache = {}
# 全局并发上限：最多同时下载 6 个图标，避免启动时把网络打满
_icon_sem = threading.BoundedSemaphore(6)
_CACHE_DIR = None
_CACHE_LOCK = threading.Lock()


def _get_cache_dir():
    global _CACHE_DIR
    if _CACHE_DIR is None:
        try:
            from utils import get_base_dir

            _CACHE_DIR = get_base_dir() / ".icon_cache"
            _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        except Exception:
            _CACHE_DIR = None
    return _CACHE_DIR


def _disk_path(url):
    d = _get_cache_dir()
    if d is None:
        return None
    return d / (hashlib.md5(url.encode("utf-8")).hexdigest() + ".img")


def _disk_get(url):
    p = _disk_path(url)
    if p is not None and p.exists():
        try:
            return p.read_bytes()
        except Exception:
            return None
    return None


def _disk_put(url, data):
    p = _disk_path(url)
    if p is not None:
        try:
            with _CACHE_LOCK:
                tmp = p.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(p)
        except Exception:
            pass


def clear_icon_cache():
    """清空内存图标缓存（磁盘缓存保留，加速下次启动）。"""
    _icon_cache.clear()


class IconLoader(QThread):
    loaded = Signal(str, bytes)  # (key, 图片字节)

    def __init__(self, url, key=""):
        super().__init__()
        self.url = url
        self.key = key

    def run(self):
        if not self.url:
            return
        # 1) 内存缓存
        if self.url in _icon_cache:
            self.loaded.emit(self.key, _icon_cache[self.url])
            return
        # 2) 磁盘缓存（上次启动下载过的直接读，秒开）
        cached = _disk_get(self.url)
        if cached is not None:
            _icon_cache[self.url] = cached
            self.loaded.emit(self.key, cached)
            return
        candidates = [self.url]
        if "cdn.modrinth.com" in self.url:
            candidates.append(
                self.url.replace("https://cdn.modrinth.com", "https://mod.mcimirror.top")
            )
        elif "cdn-alt.modrinth.com" in self.url:
            candidates.append(
                self.url.replace(
                    "https://cdn-alt.modrinth.com", "https://mod.mcimirror.top"
                )
            )
        # 3) 联网下载（并发受限 + 短超时，失败自动换镜像）
        with _icon_sem:
            for u in candidates:
                try:
                    resp = requests.get(
                        u, timeout=8, headers={"User-Agent": "MyLauncher/2.0"}
                    )
                    if resp.status_code == 200 and resp.content:
                        _icon_cache[self.url] = resp.content
                        _disk_put(self.url, resp.content)
                        self.loaded.emit(self.key, resp.content)
                        return
                except Exception:
                    continue
