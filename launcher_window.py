# -*- coding: utf-8 -*-
"""Minecraft 启动器主窗口（重构修复版）

修复内容：
  1. 游戏版本下载：download_selected_version() 之前只设置界面状态、
     从未真正启动安装线程，本版已修复，并支持 BMCLAPI 镜像加速。
  2. Mod / 光影 / 材质包下载：
     - 版本列表 API 地址修正（/v2/project/...，之前 /v2/projects/... 会 404）；
     - 文件下载支持多源回退、自动重试、未知大小文件进度处理。
  3. 窗口大小：按屏幕自适应初始大小，四个方向均可自由拉伸，
     并记住上次窗口位置和大小。
  4. 兼容 minecraft_launcher_lib 6.x ~ 8.x 的 get_minecraft_command 签名差异。
"""

import json
import logging
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile

from i18n import tr
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter

# 给所有未显式指定超时的 requests.get 加默认超时，避免 mll 等库在断网时永久卡住
# 并让启动器相关域名直连，绕过系统代理（Clash 等会把部分 Minecraft 域名掐断）
_PROXY_BYPASS_HOSTS = (
    "bmclapi", "mojang.com", "minecraft.net", "minecraftservices.com",
    "fabricmc.net", "quiltmc.org",
    "minecraftforge.net", "neoforged.net", "modrinth.com", "mcimirror.top",
)
_orig_requests_get = requests.get


def _requests_get_with_timeout(url, *args, **kwargs):
    kwargs.setdefault("timeout", 25)
    if any(host in url for host in _PROXY_BYPASS_HOSTS):
        # 双模式：先直连，失败再走系统代理（兼容有/无代理环境）
        direct = dict(kwargs)
        direct["proxies"] = {"http": None, "https": None}
        try:
            return _orig_requests_get(url, *args, **direct)
        except Exception:
            kwargs.pop("proxies", None)
            return _orig_requests_get(url, *args, **kwargs)
    return _orig_requests_get(url, *args, **kwargs)


_SYSTEM_PROXIES = None


def get_system_proxies():
    """检测系统代理（环境变量 + Windows 注册表/IE 设置），没有返回 None。

    只读一次并缓存；用于下载时的「直连失败 → 走代理」回退。
    """
    global _SYSTEM_PROXIES
    if _SYSTEM_PROXIES is not None:
        return _SYSTEM_PROXIES
    try:
        import urllib.request

        p = urllib.request.getproxies()
        _SYSTEM_PROXIES = {k: v for k, v in p.items() if k in ("http", "https") and v} or None
    except Exception:
        _SYSTEM_PROXIES = None
    return _SYSTEM_PROXIES


def session_get_fallback(session, url, **kwargs):
    """下载请求统一入口：先直连，失败再走系统代理；两者都失败才抛异常。

    适合有代理/无代理都能稳定下载（镜像优先 + 官方兜底由上层 URL 列表决定）。
    """
    last = None
    attempts = [None]
    proxies = get_system_proxies()
    if proxies:
        attempts.append(proxies)
    for p in attempts:
        try:
            return session.get(url, proxies=p, **kwargs)
        except Exception as e:
            last = e
            if p is None:
                time.sleep(0.2)
    raise last


requests.get = _requests_get_with_timeout

try:
    import minecraft_launcher_lib as mll
except ImportError:
    mll = None

from PySide6.QtCore import (
    QEvent,
    QEasingCurve, QObject, QPropertyAnimation, QRect, QSettings, QSize, QThread, QTimer, Qt, Signal,
)
from PySide6.QtGui import QCursor, QColor, QFont, QGuiApplication, QIcon, QImage, QLinearGradient, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
    QMessageBox, QProgressBar, QPushButton, QRadioButton, QScrollArea, QSlider, QSpinBox,
    QMenu, QStackedWidget, QVBoxLayout, QWidget,
)

from instance_manager import InstanceManager
from logger_utils import setup_logger
from mod_manager import ModManager
from resource_card_widget import ResourceCardWidget
from utils import (
    add_history, get_instance_dir, get_instances_dir, get_minecraft_dir,
    get_project_root, get_sha1, read_history, read_json, resource_path, write_json,
)
from version_list_dialog import VersionListDialog

import pcl_style
import themes

logger = setup_logger()

BASE_DIR = get_project_root()
HEADERS = {"User-Agent": "MyLauncher/2.0"}
_LOADER_LOCK = threading.Lock()

MODRINTH_API = "https://api.modrinth.com"
MODRINTH_MIRROR = "https://mod.mcimirror.top/modrinth"
MODRINTH_CDN_MIRROR = "https://mod.mcimirror.top"
BMCLAPI = "https://bmclapi2.bangbang93.com"
OFFICIAL_MANIFEST = "https://launchermeta.mojang.com/mc/game/version_manifest_v2.json"

MIRROR_MANIFEST_URLS = [
    "https://bmclapi2.bangbang93.com/mc/game/version_manifest_v2.json",
    "https://bmclapi.bangbang93.com/mc/game/version_manifest_v2.json",
]
OFFICIAL_MANIFEST_URLS = [
    "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
    "https://launchermeta.mojang.com/mc/game/version_manifest_v2.json",
]

JAVA_RUNTIME_MANIFEST_HASH = "2ec0cc96c44e5a76b9c8b7c39df7210883d12871"
JAVA_RUNTIME_MANIFEST_URLS = [
    f"{BMCLAPI}/v1/products/java-runtime/{JAVA_RUNTIME_MANIFEST_HASH}/all.json",
    f"https://launchermeta.mojang.com/v1/products/java-runtime/{JAVA_RUNTIME_MANIFEST_HASH}/all.json",
]

RESOURCE_TYPE_NAMES = {
    "mod": "模组",
    "shader": "光影",
    "resourcepack": "材质包",
    "modpack": "整合包",
}


# =====================================================================
# 通用工具
# =====================================================================

def http_get_json(url, timeout=15, retries=3):
    """带重试的 GET JSON。"""
    last = None
    for attempt in range(retries):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            last = e
            if attempt < retries - 1:
                time.sleep(1 + attempt * 0.8)
    raise last


_MANIFEST_CACHE = {"t": 0.0, "data": None}


def fetch_version_manifest(source):
    """根据下载源获取 Minecraft 版本清单（并行请求 + 内存/磁盘缓存，秒开）。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    now = time.time()
    if _MANIFEST_CACHE["data"] and now - _MANIFEST_CACHE["t"] < 6 * 3600:
        return _MANIFEST_CACHE["data"]
    try:
        from utils import get_base_dir

        cf = get_base_dir() / ".cache" / "version_manifest.json"
        if cf.exists() and now - cf.stat().st_mtime < 6 * 3600:
            data = json.loads(cf.read_text(encoding="utf-8"))
            if data.get("versions"):
                _MANIFEST_CACHE.update({"t": now, "data": data})
                return data
    except Exception:
        pass

    urls = []
    if source in ("auto", "bmclapi"):
        urls += list(MIRROR_MANIFEST_URLS)
    if source in ("auto", "official"):
        urls += list(OFFICIAL_MANIFEST_URLS)
    if not urls:
        raise RuntimeError("没有可用的版本清单源")
    if len(urls) == 1:
        data = http_get_json(urls[0], timeout=15, retries=2)
        if data.get("versions"):
            _cache_manifest(data)
        return data
    with ThreadPoolExecutor(max_workers=len(urls)) as ex:
        futs = {ex.submit(http_get_json, u, timeout=8, retries=1): u for u in urls}
        for fut in as_completed(futs):
            try:
                data = fut.result()
                if data.get("versions"):
                    _cache_manifest(data)
                    return data
            except Exception:
                continue
    raise RuntimeError("无法获取版本清单（镜像与官方均不可用）")


def _cache_manifest(data):
    """写入内存与磁盘清单缓存（6 小时内再次打开秒出）。"""
    _MANIFEST_CACHE.update({"t": time.time(), "data": data})
    try:
        from utils import get_base_dir

        cf = get_base_dir() / ".cache" / "version_manifest.json"
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


# 常见版本兜底清单（离线 / 官方与镜像都不可用时显示），按新 → 旧排列。
# 联网成功后会立即被官方全部版本覆盖。
_COMMON_RELEASES = [
    "26.2", "26.1.2", "26.1.1", "26.1", "26.0.2", "26.0.1", "26.0",
    "1.21.11", "1.21.10", "1.21.9", "1.21.8", "1.21.7", "1.21.6", "1.21.5",
    "1.21.4", "1.21.3", "1.21.2", "1.21.1", "1.21",
    "1.20.6", "1.20.5", "1.20.4", "1.20.3", "1.20.2", "1.20.1", "1.20",
    "1.19.4", "1.19.3", "1.19.2", "1.19.1", "1.19",
    "1.18.2", "1.18.1", "1.18",
    "1.17.1", "1.17",
    "1.16.5", "1.16.4", "1.16.3", "1.16.2", "1.16.1", "1.16",
    "1.15.2", "1.15.1", "1.15",
    "1.14.4", "1.14.3", "1.14.2", "1.14.1", "1.14",
    "1.13.2", "1.13.1", "1.13",
    "1.12.2", "1.12.1", "1.12",
    "1.11.2", "1.11.1", "1.11",
    "1.10.2", "1.10.1", "1.10",
    "1.9.4", "1.9.3", "1.9.2", "1.9.1", "1.9",
    "1.8.9", "1.8.8", "1.8.7", "1.8.6", "1.8.5", "1.8.4", "1.8.3", "1.8.2", "1.8.1", "1.8",
    "1.7.10", "1.7.9", "1.7.8", "1.7.7", "1.7.6", "1.7.5", "1.7.4", "1.7.2",
    "1.6.4", "1.6.2", "1.6.1",
    "1.5.2", "1.5.1",
    "1.4.7", "1.4.6", "1.4.5", "1.4.4", "1.4.2",
    "1.3.2", "1.3.1",
    "1.2.5", "1.2.4", "1.2.3", "1.2.2", "1.2.1",
    "1.1", "1.0.1", "1.0",
    "b1.8.1", "b1.7.3", "b1.4_01", "a1.2.6",
]
FALLBACK_VERSIONS = [
    {
        "id": vid,
        "type": "release" if not vid.startswith(("b", "a")) else ("old_beta" if vid.startswith("b") else "old_alpha"),
        # 用递减年份模拟发布时间，保证“新 → 旧”排序稳定
        "releaseTime": "%04d-01-01T00:00:00Z" % (2020 - i),
    }
    for i, vid in enumerate(_COMMON_RELEASES)
]


def build_minecraft_command(version, mc_dir, java_path, options):
    """兼容不同版本 minecraft_launcher_lib 的 get_minecraft_command 签名。

    旧版（<=7.x）: get_minecraft_command(version, dir, java_path, options)
    新版（8.x+）:  get_minecraft_command(version, dir, options)，
                  Java 路径放在 options["executablePath"] 中。
    """
    opts = dict(options)
    if "jvm_args" in opts:
        opts["jvmArguments"] = opts.pop("jvm_args")
    try:
        return mll.command.get_minecraft_command(version, str(mc_dir), java_path, opts)
    except TypeError:
        new_opts = dict(opts)
        if java_path:
            new_opts["executablePath"] = java_path
        return mll.command.get_minecraft_command(version, str(mc_dir), new_opts)


def format_count(n):
    try:
        n = int(n)
    except Exception:
        return "0"
    if n >= 100000000:
        return f"{n / 100000000:.1f}亿"
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n)


def find_java_on_system():
    """尽力在本机搜索 Java，找不到返回空字符串。"""
    candidates = []
    java_home = os.getenv("JAVA_HOME")
    if java_home:
        candidates.append(Path(java_home) / "bin" / "javaw.exe")
        candidates.append(Path(java_home) / "bin" / "java.exe")
    for base in (
        Path("C:/Program Files/Java"),
        Path("C:/Program Files/Eclipse Adoptium"),
        Path("C:/Program Files/Microsoft"),
        Path("C:/Program Files/Zulu"),
        Path("C:/Program Files/Amazon Corretto"),
        Path("C:/Program Files (x86)/Java"),
        Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs")),
        Path.home() / ".jdks",
    ):
        try:
            for p in base.iterdir():
                for exe in ("javaw.exe", "java.exe"):
                    f = p / "bin" / exe
                    if f.is_file():
                        candidates.append(f)
        except Exception:
            continue
    for c in candidates:
        if c.is_file():
            return str(c)
    import shutil as _sh
    return _sh.which("javaw") or _sh.which("java") or ""


def _safe_unlink(path):
    """删除文件；Windows 杀毒软件可能短暂占用新文件，自动重试，失败不抛异常。"""
    for _ in range(4):
        try:
            Path(path).unlink(missing_ok=True)
            return True
        except PermissionError:
            time.sleep(0.25)
    try:
        Path(path).unlink(missing_ok=True)
    except Exception:
        return False
    return True


_LOADER_ASSET_CACHE = {}


def _find_loader_asset(loader):
    """在 assets/loaders 里按名称查找加载器图片（兼容大小写）。"""
    loader = (loader or "").lower()
    if loader in _LOADER_ASSET_CACHE:
        return _LOADER_ASSET_CACHE[loader]
    result = None
    try:
        d = resource_path("assets/loaders")
        if d.is_dir():
            for f in d.iterdir():
                if (f.is_file() and f.stem.lower() == loader
                        and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif")):
                    result = f
                    break
    except Exception:
        result = None
    _LOADER_ASSET_CACHE[loader] = result
    return result


def make_loader_icon(loader, size=40):
    """按端口类型生成图标：

    - 原版 = 草方块
    - Forge / NeoForge / Fabric / Quilt = 用户自定义图片（assets/loaders/）
    - 其他（OptiFine 等）= 圆形符号兜底
    """
    loader = (loader or "vanilla").lower()
    grass = resource_path("assets/grass.png")
    if loader == "vanilla" and grass.exists():
        pm = QPixmap(str(grass))
        if not pm.isNull():
            return pm.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    icon_file = _find_loader_asset(loader)
    if icon_file:
        pm = QPixmap(str(icon_file))
        if not pm.isNull():
            scaled = pm.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            out = QPixmap(size, size)
            out.fill(Qt.transparent)
            p = QPainter(out)
            p.setRenderHint(QPainter.Antialiasing)
            p.drawPixmap((size - scaled.width()) // 2, (size - scaled.height()) // 2, scaled)
            p.end()
            return out
    # 兜底：圆形符号
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    bg = {
        "forge": QColor(240, 140, 60),
        "neoforge": QColor(120, 170, 255),
        "fabric": QColor(200, 160, 255),
        "quilt": QColor(150, 220, 180),
    }.get(loader, QColor(120, 200, 130))
    p.setBrush(bg)
    p.setPen(QColor(255, 255, 255, 120))
    p.drawEllipse(2, 2, size - 4, size - 4)
    emoji = {
        "forge": "⚒️",
        "neoforge": "🔩",
        "fabric": "🧶",
        "quilt": "🧵",
    }.get(loader, "⛏️")
    font = p.font()
    font.setPixelSize(int(size * 0.55))
    p.setFont(font)
    p.drawText(pm.rect(), Qt.AlignCenter, emoji)
    p.end()
    return pm


# =====================================================================
# 下载线程
# =====================================================================

class FileDownloadThread(QThread):
    """通用文件下载线程。

    特性：
      - 支持多个候选 URL（官方失败自动切换镜像）；
      - 每个 URL 自动重试 3 次；
      - 服务器未返回 Content-Length 时进度条切换为忙碌状态（-1）；
      - 先下载到 .part 临时文件，完成后原子改名。
    """

    progress_signal = Signal(int)  # -1 = 未知大小，0-100 = 百分比
    status_signal = Signal(str)
    finished_signal = Signal(bool, str)

    def __init__(self, urls, save_path, filename):
        super().__init__()
        if isinstance(urls, str):
            urls = [urls]
        self.urls = [u for u in urls if u]
        self.save_path = Path(save_path)
        self.filename = filename

    def run(self):
        try:
            self.save_path.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self.finished_signal.emit(False, f"无法创建目录: {e}")
            return
        if not self.urls:
            self.finished_signal.emit(False, "下载地址为空")
            return

        for idx, url in enumerate(self.urls, 1):
            self.status_signal.emit(
                f"正在下载 {self.filename} ...（源 {idx}/{len(self.urls)}）"
            )
            if self._download_from(url):
                self.progress_signal.emit(100)
                msg = f"下载完成: {self.filename}"
                self.status_signal.emit(msg)
                logger.info("下载完成: %s", self.save_path / self.filename)
                self.finished_signal.emit(True, msg)
                return

        self.finished_signal.emit(False, "所有下载源均失败，请检查网络后重试")

    def _download_from(self, url):
        full_path = self.save_path / self.filename
        part_path = self.save_path / (self.filename + ".part")
        session = requests.Session()
        session.trust_env = False  # 下载直连，不走系统代理
        session.headers.update(HEADERS)
        try:
            for attempt in range(3):
                try:
                    resp = session_get_fallback(
                        session, url, stream=True, headers=HEADERS, timeout=(10, 120)
                    )
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                        wait = 1.5 * (attempt + 1)
                        self.status_signal.emit(
                            f"服务器返回 {resp.status_code}，{wait:.0f} 秒后重试..."
                        )
                        time.sleep(wait)
                        continue
                    resp.raise_for_status()

                    total = int(resp.headers.get("content-length") or 0)
                    if total <= 0:
                        self.progress_signal.emit(-1)  # 未知大小 → 忙碌模式
                    else:
                        self.progress_signal.emit(0)

                    downloaded = 0
                    last_pct = -1
                    with open(part_path, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=1048576):
                            if not chunk:
                                continue
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total > 0:
                                pct = int(downloaded * 100 / total)
                                if pct != last_pct:
                                    last_pct = pct
                                    self.progress_signal.emit(pct)
                    if total > 0:
                        self.progress_signal.emit(100)
                    os.replace(part_path, full_path)
                    return True
                except Exception as e:
                    self.status_signal.emit(
                        f"下载中断，正在重试 ({attempt + 1}/3): {e}"
                    )
                    time.sleep(1 + attempt)
        finally:
            session.close()
        # 直连失败后，再尝试一次走系统代理
        try:
            resp = requests.get(
                url, stream=True, headers=HEADERS, timeout=(10, 120)
            )
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            if total <= 0:
                self.progress_signal.emit(-1)
            downloaded = 0
            with open(part_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1048576):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            self.progress_signal.emit(int(downloaded * 100 / total))
            os.replace(part_path, full_path)
            self.progress_signal.emit(100)
            return True
        except Exception:
            pass
        return False


class ResourceLoaderThread(QThread):
    """Modrinth 资源列表加载线程（官方 API 失败自动切换 MCIM 镜像）。"""

    result_signal = Signal(list, int)
    error_signal = Signal(str)

    def __init__(self, resource_type, query=None, sort="downloads", limit=20, offset=0):
        super().__init__()
        self.resource_type = resource_type
        self.query = query
        self.sort = sort
        self.limit = limit
        self.offset = offset

    def run(self):
        params = {
            "facets": json.dumps([["project_type:" + self.resource_type]]),
            "sort": self.sort,
            "limit": self.limit,
            "offset": self.offset,
        }
        if self.query:
            params["query"] = self.query

        errors = []
        # 镜像优先（官方 api.modrinth.com 在国内网络常不可达），每源最多 2 次
        hosts = [MODRINTH_MIRROR, MODRINTH_API]
        for attempt in range(2):
            for base in hosts:
                try:
                    resp = requests.get(
                        base + "/v2/search", params=params, headers=HEADERS, timeout=8
                    )
                    resp.raise_for_status()
                    hits = resp.json().get("hits", [])
                    self.result_signal.emit(hits, self.offset)
                    return
                except Exception as e:
                    errors.append(f"{base}: {type(e).__name__}")
            time.sleep(1.0)

        self.error_signal.emit("加载失败（官方与镜像均不可达），请检查网络后点击“重试”")


class VersionListLoaderThread(QThread):
    """Minecraft 版本列表加载线程（支持 BMCLAPI 镜像）。"""

    result_signal = Signal(list)
    error_signal = Signal(str)

    def __init__(self, version_type_filter="全部", source="auto", loader_type=None):
        super().__init__()
        self.filter = version_type_filter
        self.source = source
        self.loader_type = loader_type

    def run(self):
        try:
            if self.loader_type and mll is not None:
                with _LOADER_LOCK:
                    mod = mll.mod_loader.get_mod_loader(self.loader_type)
                    ids = mod.get_minecraft_versions(False) or []
                versions = [
                    {"id": v, "type": "release", "release_time": ""}
                    for v in ids
                ]
                versions.sort(key=lambda x: x["id"], reverse=True)
                self.result_signal.emit(versions)
                return
            manifest = fetch_version_manifest(self.source)
            versions = manifest.get("versions", [])
            if not versions:
                self.error_signal.emit("无法获取版本列表")
                return
            if self.filter == "old":
                versions = [v for v in versions if v.get("type") in ("old_beta", "old_alpha")]
            elif self.filter == "april_fools":
                versions = [v for v in versions if v.get("type") == "april_fools"]
            elif self.filter and self.filter != "全部":
                versions = [v for v in versions if v.get("type") == self.filter]
            for v in versions:
                v["release_time"] = v.get("releaseTime") or v.get("release_time") or ""
            versions.sort(key=lambda x: x.get("release_time", ""), reverse=True)
            self.result_signal.emit(versions)
        except Exception as e:
            logger.warning("加载版本列表失败，使用内置常见版本兜底: %s", e)
            try:
                versions = [dict(v) for v in FALLBACK_VERSIONS]
                if self.filter == "old":
                    versions = [v for v in versions if v.get("type") in ("old_beta", "old_alpha")]
                elif self.filter == "april_fools":
                    versions = [v for v in versions if v.get("type") == "april_fools"]
                elif self.filter and self.filter != "全部":
                    versions = [v for v in versions if v.get("type") == self.filter]
                for v in versions:
                    v["release_time"] = v.get("releaseTime") or v.get("release_time") or ""
                versions.sort(key=lambda x: x.get("release_time", ""), reverse=True)
                self.result_signal.emit(versions)
            except Exception:
                self.error_signal.emit(str(e))


class InstallThread(QThread):
    """Minecraft 游戏安装线程（并行 + 双源回退）。

    工作原理：
      1. 同时拉取 BMCLAPI 镜像与官方 Mojang 两套版本清单/配置；
      2. 把「版本配置 + 游戏本体 jar + 全部库文件 + 资源索引」放进同一个
         线程池并行下载（线程数可调，默认 16，相当于 PCL 的多线程下载）；
      3. 每个文件都带两个下载源：镜像优先，官方兜底，失败自动切换，
         因此开不开 VPN 都能下载；
      4. 资源索引下载完成后，再次并行下载全部 assets 资源文件；
      5. 最后解压原生库。不再依赖 mll 的官方单线程安装流程，
         也跳过了 Mojang 的 Java 运行时下载（使用系统 Java）。
    """

    progress = Signal(int)
    status = Signal(str)
    finished = Signal(bool, str)

    def __init__(self, ver, gdir, source="auto", threads=32):
        super().__init__()
        self.ver = ver
        self.gdir = str(gdir)
        self.source = source
        try:
            self.threads = max(4, min(128, int(threads)))
        except Exception:
            self.threads = 32

    def _prepare(self):
        self._failed = []
        self._speed_bytes = 0
        self._speed_lock = threading.Lock()
        self._conn_slots = threading.BoundedSemaphore(self.threads)
        self._session = requests.Session()
        self._session.trust_env = False  # 下载直连，不走系统代理
        self._session.headers.update(HEADERS)
        adapter = HTTPAdapter(
            pool_connections=self.threads, pool_maxsize=self.threads * 2, max_retries=0
        )
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

    def run(self):
        self._prepare()
        try:
            self.status.emit(f"正在安装 Minecraft {self.ver} ...")
            self.progress.emit(0)
            if mll is None:
                self.finished.emit(False, "未安装 minecraft_launcher_lib 库")
                return
            self._install_parallel()
            if self._failed:
                shown = "、".join(self._failed[:6])
                self.status.emit(
                    f"⚠️ {len(self._failed)} 个文件下载失败，可再次下载重试"
                    "（已完成的文件不会重复下载）"
                )
                self.finished.emit(
                    False,
                    f"有 {len(self._failed)} 个文件下载失败，请检查网络后重试：{shown}",
                )
                return
            self.progress.emit(100)
            self.status.emit("Minecraft 安装完成")
            self.finished.emit(True, f"版本 {self.ver} 安装成功")
        except Exception as e:
            logger.exception("安装 Minecraft 失败")
            self.finished.emit(False, f"安装失败: {e}")
        finally:
            try:
                self._session.close()
            except Exception:
                pass

    def bytes_downloaded(self):
        return self._speed_bytes

    # ---------- 并行双源安装 ----------
    def _install_parallel(self):
        vjson, vjson_mirror, vjson_official = self._load_version_json()

        tasks = []

        def add_task(urls, rel_path, sha1=None, size=0):
            urls = list(dict.fromkeys(u for u in urls if u))
            if urls:
                tasks.append((Path(self.gdir) / rel_path, sha1, urls, int(size or 0)))

        # 1. 游戏本体 jar
        client_m = vjson_mirror.get("downloads", {}).get("client", {}) if vjson_mirror else {}
        client_o = vjson_official.get("downloads", {}).get("client", {}) if vjson_official else {}
        add_task(
            [client_m.get("url"), client_o.get("url")],
            f"versions/{self.ver}/{self.ver}.jar",
            client_o.get("sha1") or client_m.get("sha1"),
            client_o.get("size") or client_m.get("size") or 0,
        )

        # 2. 资源索引（配置文件）
        ai_m = vjson_mirror.get("assetIndex", {}) if vjson_mirror else {}
        ai_o = vjson_official.get("assetIndex", {}) if vjson_official else {}
        assets_name = ai_o.get("id") or ai_m.get("id") or vjson.get("assets", "legacy")
        add_task(
            [ai_m.get("url"), ai_o.get("url")],
            f"assets/indexes/{assets_name}.json",
            ai_o.get("sha1") or ai_m.get("sha1"),
            ai_o.get("size") or ai_m.get("size") or 0,
        )

        # 3. 日志配置
        log_m = vjson_mirror.get("logging", {}).get("client", {}).get("file", {}) if vjson_mirror else {}
        log_o = vjson_official.get("logging", {}).get("client", {}).get("file", {}) if vjson_official else {}
        log_file = log_o.get("id") or log_m.get("id")
        if log_file:
            add_task(
                [log_m.get("url"), log_o.get("url")],
                f"assets/log_configs/{log_file}",
                log_o.get("sha1") or log_m.get("sha1"),
                log_o.get("size") or log_m.get("size") or 0,
            )

        # 4. 全部库文件（含原生库）
        libs_source = vjson_mirror or vjson_official or vjson
        libs_other = vjson_official if vjson_mirror else vjson_mirror

        def find_lib(name, j):
            if not j:
                return None
            for lib in j.get("libraries", []):
                if lib.get("name") == name:
                    return lib
            return None

        for lib in libs_source.get("libraries", []):
            name = lib.get("name", "")
            other = find_lib(name, libs_other)

            artifact = lib.get("downloads", {}).get("artifact", {})
            if artifact.get("url") and artifact.get("path"):
                other_artifact = (
                    (other or {}).get("downloads", {}).get("artifact", {})
                )
                add_task(
                    [artifact.get("url"), other_artifact.get("url")],
                    "libraries/" + artifact["path"],
                    artifact.get("sha1"),
                    artifact.get("size") or 0,
                )
            elif lib.get("url") and name:
                rel = self._legacy_lib_rel_path(name)
                if rel:
                    other_url = (other or {}).get("url", "")
                    add_task(
                        [lib.get("url") + "/" + rel, other_url + "/" + rel if other_url else None],
                        "libraries/" + rel,
                    )

            native = mll.natives.get_natives(lib)
            if native:
                cm = lib.get("downloads", {}).get("classifiers", {}).get(native)
                co = (
                    (other or {}).get("downloads", {}).get("classifiers", {}).get(native)
                )
                if cm and cm.get("path"):
                    add_task(
                        [cm.get("url"), co.get("url") if co else None],
                        "libraries/" + cm["path"],
                        cm.get("sha1"),
                        cm.get("size") or 0,
                    )
                elif co and co.get("path"):
                    add_task(
                        [co.get("url")],
                        "libraries/" + co["path"],
                        co.get("sha1"),
                        co.get("size") or 0,
                    )

        # 阶段一：配置 + 游戏本体 + 库文件 同时并行下载
        self._run_pool(tasks, "下载游戏配置与游戏本体")

        # 阶段二：读取资源索引，并行下载全部 assets
        self._download_assets_parallel(assets_name)

        # 5. 解压原生库（供启动时使用）
        self._extract_natives()

    def _load_version_json(self):
        """同时获取镜像与官方两套清单/配置，返回 (本地json, 镜像json, 官方json)。"""
        mirror_manifest = None
        official_manifest = None
        mirror_errs = []
        official_errs = []
        if self.source in ("auto", "bmclapi"):
            for url in MIRROR_MANIFEST_URLS:
                try:
                    mirror_manifest = http_get_json(url, timeout=15, retries=2)
                    if mirror_manifest:
                        break
                except Exception as e:
                    mirror_errs.append(f"镜像({url.split('/')[2]}): {e}")
        if self.source in ("auto", "official"):
            for url in OFFICIAL_MANIFEST_URLS:
                try:
                    official_manifest = http_get_json(url, timeout=25, retries=2)
                    if official_manifest:
                        break
                except Exception as e:
                    official_errs.append(f"官方({url.split('/')[2]}): {e}")
        if not mirror_manifest and not official_manifest:
            detail = " | ".join((mirror_errs + official_errs)[:4])
            raise RuntimeError("无法获取版本清单（镜像与官方均不可用）：" + detail)

        def find_entry(manifest):
            return next(
                (v for v in manifest.get("versions", []) if v.get("id") == self.ver),
                None,
            )

        mirror_entry = find_entry(mirror_manifest) if mirror_manifest else None
        official_entry = find_entry(official_manifest) if official_manifest else None
        if not mirror_entry and not official_entry:
            raise RuntimeError(f"版本 {self.ver} 不存在")

        vjson_mirror = (
            http_get_json(mirror_entry["url"], timeout=25, retries=2)
            if mirror_entry else None
        )
        vjson_official = (
            http_get_json(official_entry["url"], timeout=25, retries=2)
            if official_entry else None
        )
        if not vjson_mirror and not vjson_official:
            raise RuntimeError(
                "无法获取版本配置（镜像与官方均不可用），请检查网络后重试"
            )

        # 本地优先保存官方配置（URL 指向官方，便于后续补充下载）
        vjson = vjson_official or vjson_mirror
        vdir = Path(self.gdir) / "versions" / self.ver
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / f"{self.ver}.json").write_text(
            json.dumps(vjson, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return vjson, vjson_mirror, vjson_official

    @staticmethod
    def _legacy_lib_rel_path(name):
        try:
            parts = name.split(":")
            if len(parts) < 3:
                return None
            group, artifact, version = parts[0], parts[1], parts[2]
            if "@" in version:
                version, ext = version.split("@")
            else:
                ext = "jar"
            base = group.replace(".", "/")
            return f"{base}/{artifact}/{version}/{artifact}-{version}.{ext}"
        except Exception:
            return None

    def _need(self, dest, sha1):
        if not dest.exists():
            return True
        if sha1 and get_sha1(dest) != sha1:
            return True
        return False

    def _on_bytes(self, n):
        """流式进度：把已下载字节计入当前阶段，并按字节更新进度条。"""
        try:
            with self._speed_lock:
                self._pool_done += n
                total = getattr(self, "_pool_total", 0)
                if total and self._pool_done > total:
                    self._pool_done = total
                val = int(self._pool_done * 100 / total) if total else 0
            if val > getattr(self, "_last_progress", -1):
                self._last_progress = val
                self.progress.emit(min(100, val))
        except Exception:
            pass

    def _download_file(self, url, dest, sha1, size_hint=0):
        """PCL 式下载：大文件分段多线程下载，小文件单连接下载。"""
        dest.parent.mkdir(parents=True, exist_ok=True)
        size_hint = int(size_hint or 0)
        # 已知是小文件：跳过 HEAD 探测，直接整文件下载（省一次请求，加快小文件）
        if 0 < size_hint < 1024 * 1024:
            return self._download_whole(url, dest, sha1)
        size, ranges_ok = self._probe_size(url)
        if size and ranges_ok and size >= 1024 * 1024:
            try:
                if self._download_parts(url, dest, sha1, size):
                    return True
            except Exception:
                # 分段失败则回退整文件下载
                for p in Path(dest.parent).glob(dest.name + ".part*"):
                    _safe_unlink(p)
        return self._download_whole(url, dest, sha1)

    def _probe_size(self, url):
        try:
            for p in (None, get_system_proxies()):
                try:
                    resp = self._session.head(url, headers=HEADERS, timeout=(10, 30), proxies=p)
                    if resp.status_code == 200:
                        size = int(resp.headers.get("Content-Length") or 0)
                        ranges = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
                        return (size if size > 0 else None), ranges
                except Exception:
                    continue
            return None, False
        except Exception:
            return None, False

    def _download_whole(self, url, dest, sha1):
        last = None
        for attempt in range(3):
            try:
                with self._conn_slots:
                    resp = session_get_fallback(
                        self._session, url, headers=HEADERS, timeout=(10, 120), stream=True
                    )
                    resp.raise_for_status()
                    with open(dest, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=1048576):
                            if chunk:
                                f.write(chunk)
                                with self._speed_lock:
                                    self._speed_bytes += len(chunk)
                                self._on_bytes(len(chunk))
                if sha1 and get_sha1(dest) != sha1:
                    _safe_unlink(dest)
                    raise ValueError("SHA1 校验失败")
                return True
            except Exception as e:
                last = e
                if attempt < 2:
                    time.sleep(0.3)
        # 直连全部失败后，再尝试一次走系统代理
        try:
            proxy_session = requests.Session()
            proxy_session.headers.update(HEADERS)
            resp = proxy_session.get(url, headers=HEADERS, timeout=(10, 120), stream=True)
            resp.raise_for_status()
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1048576):
                    if chunk:
                        f.write(chunk)
                        with self._speed_lock:
                            self._speed_bytes += len(chunk)
                        self._on_bytes(len(chunk))
            if sha1 and get_sha1(dest) != sha1:
                _safe_unlink(dest)
                raise ValueError("SHA1 校验失败")
            proxy_session.close()
            return True
        except Exception:
            try:
                proxy_session.close()
            except Exception:
                pass
        logger.warning("文件下载失败 %s (%s)", url, last)
        return False

    def _download_parts(self, url, dest, sha1, size):
        """把大文件切成多段并行下载（PCL 的 NetFile 分段逻辑），完成后合并。"""
        parts = min(16, max(2, self.threads // 2))
        part_size = size // parts

        def dl_part(i):
            start = i * part_size
            end = (size - 1) if i == parts - 1 else (i + 1) * part_size - 1
            part_path = Path(str(dest) + f".part{i}")
            headers = dict(HEADERS)
            headers["Range"] = f"bytes={start}-{end}"
            for attempt in range(2):
                try:
                    with self._conn_slots:
                        resp = session_get_fallback(
                            self._session, url, headers=headers, timeout=(10, 120), stream=True
                        )
                        if resp.status_code not in (200, 206):
                            raise RuntimeError(f"HTTP {resp.status_code}")
                        with open(part_path, "wb") as f:
                            for chunk in resp.iter_content(chunk_size=1048576):
                                if chunk:
                                    f.write(chunk)
                                    with self._speed_lock:
                                        self._speed_bytes += len(chunk)
                                    self._on_bytes(len(chunk))
                    if part_path.stat().st_size != (end - start + 1):
                        raise RuntimeError("分段长度不符")
                    return
                except Exception:
                    _safe_unlink(part_path)
            raise RuntimeError(f"分段 {i} 下载失败")

        with ThreadPoolExecutor(max_workers=parts) as ex:
            list(ex.map(dl_part, range(parts)))

        with open(dest, "wb") as out:
            for i in range(parts):
                p = Path(str(dest) + f".part{i}")
                with open(p, "rb") as f:
                    shutil.copyfileobj(f, out, 262144)
                _safe_unlink(p)

        if sha1 and get_sha1(dest) != sha1:
            _safe_unlink(dest)
            raise ValueError("SHA1 校验失败")
        return True

    def _run_pool(self, tasks, label, workers=None):
        workers = workers or self.threads
        todo = [t for t in tasks if self._need(t[0], t[1])]
        total = len(todo)
        if total == 0:
            return
        self.status.emit(f"{label}：并行下载 {total} 个文件（{workers} 线程）...")
        # 按字节计算进度，避免大文件下载时进度条“卡住”
        pool_total = sum(max(1, int(t[3] or 0)) for t in todo)
        self._pool_total = pool_total
        self._pool_done = 0
        self._last_progress = -1

        def _emit():
            if self._pool_total <= 0:
                return
            val = int(self._pool_done * 100 / self._pool_total)
            if val > self._last_progress:
                self._last_progress = val
                self.progress.emit(min(100, val))

        def download_task(task):
            dest, sha1, urls, size = task
            ok = False
            for url in urls:
                if url:
                    self.status.emit(f"正在下载：{dest.name}（源: {url.split('/')[2]}）")
                    if self._download_file(url, dest, sha1, size_hint=size):
                        ok = True
                        break
            if not ok:
                try:
                    self._failed.append(str(dest.relative_to(self.gdir)))
                except Exception:
                    self._failed.append(str(dest))
            _emit()

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = [ex.submit(download_task, t) for t in todo]
            for fut in as_completed(futures):
                fut.result()

    def _download_assets_parallel(self, assets_name):
        index_path = Path(self.gdir) / "assets" / "indexes" / f"{assets_name}.json"
        if not index_path.exists():
            return
        try:
            index_data = json.loads(index_path.read_text(encoding="utf-8"))
        except Exception:
            return

        objects = index_data.get("objects", {})
        by_hash = {}
        for v in objects.values():
            h = v.get("hash")
            if h and h not in by_hash:
                by_hash[h] = int(v.get("size") or 0)
        hashes = sorted(by_hash.keys())
        tasks = []
        for h in hashes:
            dest = Path(self.gdir) / "assets" / "objects" / h[:2] / h
            # BMCLAPI 的资源文件地址与官方一致，需要带 hash 前两位的子目录
            mirror_url = f"{BMCLAPI}/assets/{h[:2]}/{h}"
            official_url = f"https://resources.download.minecraft.net/{h[:2]}/{h}"
            urls = [mirror_url, official_url]
            if self.source == "official":
                urls = [official_url, mirror_url]
            tasks.append((dest, h, urls, by_hash[h]))
        # 资源文件都是小文件，用更多并发线程更快
        asset_workers = min(64, max(self.threads, 32))
        self._run_pool(tasks, "下载游戏资源文件", workers=asset_workers)

    def _extract_natives(self):
        try:
            self.status.emit("正在解压原生库...")
            mll.natives.extract_natives(
                self.ver,
                self.gdir,
                os.path.join(self.gdir, "versions", self.ver, "natives"),
            )
        except Exception as e:
            self.status.emit(f"原生库解压跳过: {e}")


class JavaRuntimeThread(QThread):
    """自动下载并安装 Mojang Java 运行时（BMCLAPI 镜像优先，官方兜底）。

    安装位置：<游戏目录>/runtime/<组件>/windows-x64/<组件>/bin/javaw.exe
    """

    progress = Signal(int)
    status = Signal(str)
    finished = Signal(bool, str)  # (True, java路径) / (False, 错误信息)

    def __init__(self, component, gdir, source="auto", threads=16):
        super().__init__()
        self.component = component
        self.gdir = str(gdir)
        self.source = source
        try:
            self.threads = max(4, min(32, int(threads)))
        except Exception:
            self.threads = 16

    def run(self):
        self._speed_bytes = 0
        self._speed_lock = threading.Lock()
        self._failed = []
        session = requests.Session()
        session.trust_env = False  # 下载直连，不走系统代理
        session.headers.update(HEADERS)
        try:
            base = Path(self.gdir) / "runtime" / self.component / "windows-x64" / self.component
            java_exe = base / "bin" / "javaw.exe"
            java_exe_fallback = base / "bin" / "java.exe"
            existing = java_exe if java_exe.exists() else (
                java_exe_fallback if java_exe_fallback.exists() else None
            )
            if existing:
                self.finished.emit(True, str(existing))
                return

            self.status.emit("正在获取 Java 运行时列表...")
            all_data = None
            for url in JAVA_RUNTIME_MANIFEST_URLS:
                try:
                    all_data = http_get_json(url, timeout=20, retries=2)
                    if all_data:
                        break
                except Exception:
                    continue
            if not all_data:
                raise RuntimeError("无法获取 Java 运行时清单（镜像与官方均不可用）")

            entry = all_data.get("windows-x64", {}).get(self.component, [None])[0]
            if not entry:
                raise RuntimeError(f"清单中没有组件 {self.component}")

            # 新结构：组件清单在单独的 manifest.json 里；旧结构直接内嵌 files
            files = {}
            manifest_info = entry.get("manifest") or {}
            if manifest_info.get("url"):
                manifest_url = manifest_info["url"]
                urls = [
                    manifest_url.replace("https://piston-meta.mojang.com", BMCLAPI),
                    manifest_url,
                ]
                cm = None
                for u in urls:
                    try:
                        cm = http_get_json(u, timeout=20, retries=2)
                        if cm:
                            break
                    except Exception:
                        continue
                if not cm:
                    raise RuntimeError("无法获取 Java 组件文件清单")
                files = cm.get("files", {})
            else:
                files = entry.get("files", {})

            tasks = []
            for key, info in files.items():
                if info.get("type") == "directory":
                    continue
                downloads = info.get("downloads", {})
                raw = downloads.get("raw") or {}
                lzma_info = downloads.get("lzma") or {}
                raw_url = raw.get("url", "")
                lzma_url = lzma_info.get("url", "")
                if not raw_url and not lzma_url:
                    continue
                dest = base / key

                def pair(u):
                    alt = u.replace("https://piston-data.mojang.com", BMCLAPI)
                    return [u, alt] if self.source == "official" else [alt, u]

                tasks.append(
                    (
                        dest,
                        raw.get("sha1"),
                        pair(raw_url) if raw_url else [],
                        pair(lzma_url) if lzma_url else [],
                    )
                )

            todo = [t for t in tasks if not (t[0].exists() and (not t[1] or get_sha1(t[0]) == t[1]))]
            total = len(todo)
            if total:
                self.status.emit(f"正在下载 Java 运行时（{self.component}），共 {total} 个文件...")
                done = 0

                def dl(task):
                    nonlocal done
                    dest, sha1, urls, lzma_urls = task
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    ok = False
                    if lzma_urls:
                        tmp = Path(str(dest) + ".lzma")
                        for url in lzma_urls:
                            if self._download_one(session, url, tmp, None):
                                try:
                                    data = lzma.decompress(tmp.read_bytes())
                                    dest.write_bytes(data)
                                    _safe_unlink(tmp)
                                    ok = (sha1 is None) or (get_sha1(dest) == sha1)
                                    if not ok:
                                        _safe_unlink(dest)
                                except Exception:
                                    _safe_unlink(tmp)
                                if ok:
                                    break
                    for url in urls:
                        if ok:
                            break
                        if self._download_one(session, url, dest, sha1):
                            ok = True
                    if not ok:
                        self._failed.append(str(dest.relative_to(self.gdir)))
                    done += 1
                    self.progress.emit(int(done * 100 / total))

                with ThreadPoolExecutor(max_workers=self.threads) as ex:
                    for fut in as_completed([ex.submit(dl, t) for t in todo]):
                        fut.result()

            # 解压 zip（如果文件是压缩包）
            for dest, _, _, _ in tasks:
                if dest.exists() and dest.suffix.lower() == ".zip":
                    try:
                        with zipfile.ZipFile(dest) as zf:
                            zf.extractall(dest.parent)
                        _safe_unlink(dest)
                    except Exception:
                        pass

            # 处理 symlink 类型的文件
            for key, info in files.items():
                target = info.get("target")
                if target and info.get("type") != "directory":
                    link = base / key
                    if not link.exists():
                        try:
                            link.parent.mkdir(parents=True, exist_ok=True)
                            os.symlink(target, link)
                        except Exception:
                            pass

            existing = java_exe if java_exe.exists() else (
                java_exe_fallback if java_exe_fallback.exists() else None
            )
            if not existing:
                raise RuntimeError(
                    f"Java 安装完成但找不到可执行文件（失败 {len(self._failed)} 个文件）"
                )
            self.status.emit("Java 运行时安装完成")
            self.finished.emit(True, str(existing))
        except Exception as e:
            logger.exception("Java 运行时下载失败")
            self.finished.emit(False, str(e))
        finally:
            session.close()

    def bytes_downloaded(self):
        return self._speed_bytes

    def _download_one(self, session, url, dest, sha1):
        for attempt in range(2):
            try:
                resp = session_get_fallback(session, url, headers=HEADERS, timeout=(10, 180), stream=True)
                resp.raise_for_status()
                with open(dest, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1048576):
                        if chunk:
                            f.write(chunk)
                            with self._speed_lock:
                                self._speed_bytes += len(chunk)
                if sha1 and get_sha1(dest) != sha1:
                    _safe_unlink(dest)
                    raise ValueError("SHA1 校验失败")
                return True
            except Exception:
                continue
        return False


# 微软登录采用 PCL 同款设备码流（详见 ms_auth.py）。
# 内置默认 Client ID 为 HMCL 官方发布版使用的、已被 Minecraft Services
# 批准的 ID（6a3728d6-27a3-4180-99bb-479895b8f88e），
# 开箱即用：点“开始登录”→ 浏览器输代码 → 完成。
MS_CLIENT_ID = "6a3728d6-27a3-4180-99bb-479895b8f88e"


class MicrosoftLoginThread(QThread):
    """微软账号正版登录（PCL 同款设备码流）。

    认证链：Microsoft 设备码 OAuth -> Xbox Live -> XSTS -> Minecraft Services -> Profile。
    无需 redirect_uri / localhost 回调；不输入、不保存微软密码。
    """

    status = Signal(str)
    device_code_ready = Signal(str, str)  # (verification_uri, user_code)
    finished = Signal(bool, str)

    def __init__(self, client_id=None, parent=None):
        super().__init__(parent)
        self.client_id = (client_id or MS_CLIENT_ID).strip()
        self.used_client_id = self.client_id
        self.result = None
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    def run(self):
        try:
            from ms_auth import AuthError, MicrosoftAuthenticator, redact

            auth = MicrosoftAuthenticator(
                config_path="config.json",
                cache_dir=BASE_DIR,
                client_id=self.client_id,
            )
            ok, msg = auth.check_config()
            if not ok:
                raise AuthError("MICROSOFT_OAUTH", "APP_REGISTRATION_ERROR", msg)

            self.used_client_id = auth.client_id

            def _on_device_ready(uri, code):
                self.device_code_ready.emit(uri, code)

            profile, mc = auth.login_device(
                status_cb=self.status.emit,
                cancel_event=self._cancel,
                on_device_ready=_on_device_ready,
            )
            self.result = {
                "username": profile["name"],
                "uuid": profile["id"],
                "token": mc["access_token"],
                # 刷新令牌由 ms_auth 的 ms_token_cache.json 管理，
                # 不把 refresh_token 写进 config.json。
                "refresh_token": "",
                "online": True,
            }
            self.finished.emit(True, f"登录成功：{profile['name']}")
        except AuthError as e:
            logger.warning("微软登录失败: %s", e.log_text())
            self.finished.emit(False, e.user_message())
        except Exception as e:
            logger.exception("微软登录失败（未分类异常）")
            self.finished.emit(False, f"登录失败：{redact(str(e))}")


class LoaderVersionsThread(QThread):
    """获取某个加载器（Forge/Fabric 等）在某 MC 版本下的加载器版本列表。"""

    result_signal = Signal(list)

    def __init__(self, loader_id, mc_version):
        super().__init__()
        self.loader_id = loader_id
        self.mc_version = mc_version

    def run(self):
        try:
            with _LOADER_LOCK:
                mod = mll.mod_loader.get_mod_loader(self.loader_id)
                versions = mod.get_loader_versions(self.mc_version, False) or []
            self.result_signal.emit(versions)
        except Exception:
            self.result_signal.emit([])


class LoaderInstallThread(QThread):
    """安装 原版 + 加载器（Forge / NeoForge / Fabric / Quilt）。"""

    progress = Signal(int)
    status = Signal(str)
    finished = Signal(bool, str)

    def __init__(self, ver, loader_id, loader_version, gdir, source="auto",
                 threads=32, java_path=""):
        super().__init__()
        self.ver = ver
        self.loader_id = loader_id
        self.loader_version = loader_version
        self.gdir = str(gdir)
        self.source = source
        self.threads = threads
        self.java_path = java_path

    def run(self):
        try:
            if mll is None:
                self.finished.emit(False, "未安装 minecraft_launcher_lib 库")
                return
            # 1) 先装原版（并行双源引擎）
            inner = InstallThread(
                self.ver, self.gdir, source=self.source, threads=self.threads
            )
            inner.progress.connect(self.progress)
            inner.status.connect(self.status)
            inner._prepare()
            inner._install_parallel()
            if inner._failed:
                self.finished.emit(
                    False,
                    f"原版 {self.ver} 有 {len(inner._failed)} 个文件下载失败，请重试",
                )
                inner._session.close()
                return
            inner._session.close()

            # 2) 安装加载器
            self.status.emit(f"正在安装 {self.loader_id} 加载器...")
            if not self.java_path:
                raise RuntimeError(
                    "缺少 Java 路径，无法运行加载器安装器。"
                    "请先在设置中指定 Java，或先启动一次游戏自动下载 Java。"
                )
            loader = mll.mod_loader.get_mod_loader(self.loader_id)
            callbacks = {
                "setStatus": lambda t: self.status.emit(str(t)),
                "setProgress": self._on_progress,
                "setMax": lambda m: None,
            }
            # mll 装加载器时会顺带用官方源补装原版并下载 Mojang Java 运行时，
            # 我们已用并行引擎装好原版、Java 用系统/本地运行时，这里跳过官方运行时下载
            # install.py 里是 `from .runtime import install_jvm_runtime` 的直接绑定，
            # 必须同时补丁 mll.install 和 mll.runtime 两个引用才生效
            orig_runtime_install = mll.runtime.install_jvm_runtime
            try:
                mll.runtime.install_jvm_runtime = lambda *a, **k: None
                mll.install.install_jvm_runtime = lambda *a, **k: None
                loader.install(
                    self.ver,
                    self.gdir,
                    loader_version=self.loader_version or None,
                    callback=callbacks,
                    java=self.java_path or None,
                )
            finally:
                mll.runtime.install_jvm_runtime = orig_runtime_install
                mll.install.install_jvm_runtime = orig_runtime_install
            self.progress.emit(100)
            self.status.emit("加载器安装完成")
            self.finished.emit(True, f"{self.ver} + {self.loader_id} 安装成功")
        except Exception as e:
            logger.exception("加载器安装失败")
            self.finished.emit(False, f"{self.loader_id} 安装失败: {e}")

    def _on_progress(self, value):
        try:
            value = float(value)
            if 0 <= value <= 1:
                value *= 100
            self.progress.emit(max(0, min(100, int(value))))
        except Exception:
            pass


class FileInstallThread(QThread):
    """拖入的整合包（.mrpack / .zip）后台安装。"""

    progress = Signal(int)
    status = Signal(str)
    finished = Signal(bool, str)

    def __init__(self, path, gdir, kind):
        super().__init__()
        self.path = path
        self.gdir = gdir
        self.kind = kind

    def run(self):
        try:
            if self.kind == "mrpack" and mll is not None:
                self.status.emit("正在按 Modrinth 格式安装整合包...")
                mll.mrpack.install_mrpack(
                    self.path,
                    self.gdir,
                    callback={
                        "setStatus": lambda t: self.status.emit(str(t)),
                        "setProgress": self._on_progress,
                        "setMax": lambda m: None,
                    },
                )
            else:
                self._install_zip()
            self.progress.emit(100)
            self.finished.emit(True, "整合包安装完成")
        except Exception as e:
            logger.exception("整合包安装失败")
            self.finished.emit(False, f"整合包安装失败: {e}")

    def _on_progress(self, value):
        try:
            value = float(value)
            if 0 <= value <= 1:
                value *= 100
            self.progress.emit(max(0, min(100, int(value))))
        except Exception:
            pass

    def _install_zip(self):
        tmp = tempfile.mkdtemp(prefix="mcl_pack_")
        try:
            with zipfile.ZipFile(self.path) as z:
                names = z.namelist()
                self.status.emit(f"正在解压 {len(names)} 个文件...")
                z.extractall(tmp)
            mc = Path(self.gdir)
            override = Path(tmp) / "overrides"
            src = override if override.exists() else Path(tmp)
            count = 0
            for item in src.iterdir():
                if item.name == "__MACOSX":
                    continue
                dst = mc / item.name
                if item.is_dir():
                    shutil.copytree(str(item), str(dst), dirs_exist_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(item), str(dst))
                count += 1
            self.status.emit(f"已合并 {count} 个条目到游戏目录")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class VersionCard(QFrame):
    """版本管理页的独立玻璃卡片：图标 + 信息 + 启动/首页/删除。"""

    def __init__(self, ver, window, installed=True):
        super().__init__()
        self.ver_id = ver.get("id", "")
        self.window = window
        self.installed = bool(installed)
        self.setObjectName("GlassCard")
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(66)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(12)

        icon = QLabel()
        icon.setFixedSize(38, 38)
        icon.setAlignment(Qt.AlignCenter)
        icon.setPixmap(make_loader_icon(window._loader_of_version(self.ver_id), 38))
        lay.addWidget(icon)

        info = QVBoxLayout()
        info.setSpacing(2)
        name = QLabel(("" if self.installed else "🔽 ") + self.ver_id)
        name.setObjectName("Heading")
        name.setWordWrap(True)
        _loader_name = {"vanilla": "原版", "forge": "Forge", "neoforge": "NeoForge",
                        "fabric": "Fabric", "quilt": "Quilt", "optifine": "OptiFine"}.get(
            window._loader_of_version(self.ver_id), "原版")
        cap = QLabel(f"类型: {ver.get('type', 'release')} · {_loader_name}" + ("" if self.installed else " · 未安装"))
        cap.setObjectName("Caption")
        info.addWidget(name)
        info.addWidget(cap)
        lay.addLayout(info, 1)

        b1 = QPushButton("▶ 启动" if self.installed else "⬇ 下载")
        b1.setObjectName("Primary")
        b1.setFixedHeight(30)
        b1.clicked.connect(lambda: window.launch_version_id(self.ver_id) if self.installed else window._open_page("下载游戏"))
        lay.addWidget(b1)
        b2 = QPushButton("🏠 首页")
        b2.setObjectName("SecondaryButton")
        b2.setFixedHeight(30)
        b2.clicked.connect(self._go_home)
        lay.addWidget(b2)
        b3 = QPushButton("🗑")
        b3.setObjectName("Danger")
        b3.setFixedSize(36, 30)
        b3.clicked.connect(lambda: window._delete_version_card(self.ver_id))
        lay.addWidget(b3)

    def _go_home(self):
        if hasattr(self.window, "version_combo"):
            self.window.version_combo.setCurrentText(self.ver_id)
        self.window.update_launch_button()
        self.window._open_page("首页")

    def mousePressEvent(self, event):
        self.window._select_version_card(self)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.installed:
            self.window.launch_version_id(self.ver_id)
        else:
            self.window._open_page("下载游戏")
        super().mouseDoubleClickEvent(event)

    def set_selected(self, on):
        self.setStyleSheet(
            f"QFrame#GlassCard {{ border: 2px solid {themes.ACCENT}; }}"
            if on else ""
        )


# =====================================================================
# 版本列表项（带图标）
# =====================================================================

class VersionItemWidget(QWidget):
    def __init__(self, version_data, parent=None):
        super().__init__(parent)
        self.version_data = version_data
        self.setup_ui()

    def setup_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(15)

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(32, 32)
        self.icon_label.setAlignment(Qt.AlignCenter)
        self.icon_label.setStyleSheet("border: none; background: transparent;")

        v_type = self.version_data.get("type", "release")
        # 统一使用草方块图标
        icon_path = resource_path("assets/grass.png")
        if icon_path.exists():
            pixmap = QPixmap(str(icon_path))
            if not pixmap.isNull():
                self.icon_label.setPixmap(
                    pixmap.scaled(30, 30, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
            else:
                self._set_fallback_color(v_type)
        else:
            self._set_fallback_color(v_type)

        layout.addWidget(self.icon_label)

        info_widget = QWidget()
        info_layout = QVBoxLayout(info_widget)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(2)

        name_label = QLabel(self.version_data.get("id", "未知版本"))
        name_label.setObjectName("Heading")
        info_layout.addWidget(name_label)

        release_time = (
            self.version_data.get("release_time")
            or self.version_data.get("releaseTime")
            or ""
        )
        type_label = QLabel(f"类型: {v_type}  |  发布日期: {str(release_time)[:10]}")
        type_label.setObjectName("Caption")
        info_layout.addWidget(type_label)

        layout.addWidget(info_widget, stretch=1)
        arrow = QLabel("▶")
        arrow.setObjectName("Caption")
        layout.addWidget(arrow)

    def _set_fallback_color(self, v_type):
        color_map = {
            "release": "#7CB342",
            "snapshot": "#FF9800",
            "old_alpha": "#F44336",
            "old_beta": "#FFEB3B",
        }
        color = color_map.get(v_type, "#78909C")
        self.icon_label.setStyleSheet(
            f"background-color: {color}; border-radius: 4px; "
            "border: 1px solid rgba(255,255,255,0.2);"
        )


# =====================================================================
# 首页
# =====================================================================

class HomePage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.parent_window = parent
        self.setup_ui()
        # 视觉样式统一由全局主题系统（themes.py）管理
        self.setStyleSheet("")

    def setup_ui(self):
        # 首页套入滚动区：窗口缩小/最小化时内容可滚动，不被遮挡、不挤压
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        _content = QWidget()
        self._main_layout = QVBoxLayout(_content)
        main_layout = self._main_layout
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(24)

        # Hero 区域
        self.hero_card = QFrame()
        self.hero_card.setObjectName("HeroCard")
        self._hero_layout = QHBoxLayout(self.hero_card)
        hero_layout = self._hero_layout
        hero_layout.setContentsMargins(24, 20, 24, 20)
        hero_layout.setSpacing(20)

        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setSpacing(6)
        self.greeting_label = QLabel("✨ 欢迎回来，玩家")
        self.greeting_label.setObjectName("GreetingLabel")
        self.last_launch_label = QLabel("上次启动: -")
        self.last_launch_label.setObjectName("CaptionLabel")
        self.instance_summary_label = QLabel("当前实例: default  ·  版本: 未安装")
        self.instance_summary_label.setObjectName("BodyLabel")
        left_layout.addWidget(self.greeting_label)
        left_layout.addWidget(self.last_launch_label)
        left_layout.addWidget(self.instance_summary_label)
        left_layout.addStretch()
        hero_layout.addWidget(left_widget, stretch=2)

        mid_widget = QWidget()
        mid_layout = QVBoxLayout(mid_widget)
        mid_layout.setSpacing(4)
        self.mod_count_label = QLabel("📦 模组: 0 个")
        self.java_version_label = QLabel("☕ Java: 未检测")
        self.loader_label = QLabel("🔧 加载器: 无")
        for lbl in (self.mod_count_label, self.java_version_label, self.loader_label):
            lbl.setObjectName("BodyLabel")
            mid_layout.addWidget(lbl)
        mid_layout.addStretch()
        hero_layout.addWidget(mid_widget, stretch=1)

        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setAlignment(Qt.AlignRight)
        right_layout.setSpacing(4)
        # 小账号选项：头像 + 用户名，像一个小型下拉
        self.account_btn = QPushButton()
        self.account_btn.setObjectName("LinkButton")
        self.account_btn.setCursor(Qt.PointingHandCursor)
        self.account_btn.clicked.connect(self._open_account_menu)
        right_layout.addWidget(self.account_btn)
        self.status_text = QLabel("● 在线")
        self.status_text.setObjectName("CaptionLabel")
        self.status_text.setAlignment(Qt.AlignRight)
        right_layout.addWidget(self.status_text)
        hero_layout.addWidget(right_widget)

        main_layout.addWidget(self.hero_card)

        # 主体卡片网格
        self._grid_layout = QHBoxLayout()
        grid_layout = self._grid_layout
        grid_layout.setSpacing(24)
        self._left_col = QVBoxLayout()
        left_col = self._left_col
        left_col.setSpacing(24)

        # 启动卡片
        self.launch_card = QFrame()
        self.launch_card.setObjectName("LaunchCard")
        launch_layout = QVBoxLayout(self.launch_card)
        launch_layout.setContentsMargins(20, 20, 20, 20)
        launch_layout.setSpacing(12)

        self.instance_name_label = QLabel("default")
        self.instance_name_label.setObjectName("InstanceNameLabel")
        launch_layout.addWidget(self.instance_name_label)
        self.instance_type_label = QLabel("未安装版本")
        self.instance_type_label.setObjectName("CaptionLabel")
        launch_layout.addWidget(self.instance_type_label)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setObjectName("Divider")
        line.setStyleSheet("QFrame#Divider { background: rgba(128,128,128,0.18); border: none; max-height: 1px; }")
        launch_layout.addWidget(line)

        info_grid = QGridLayout()
        info_grid.setVerticalSpacing(4)
        info_grid.setHorizontalSpacing(16)
        self.mod_info_label = QLabel("📦 0 个模组")
        self.java_info_label = QLabel("☕ Java: 未检测")
        self.loader_info_label = QLabel("🔧 加载器: 无")
        self.dir_info_label = QLabel("📂 .minecraft")
        for lbl in (self.mod_info_label, self.java_info_label,
                    self.loader_info_label, self.dir_info_label):
            lbl.setObjectName("BodyLabel")
        info_grid.addWidget(self.mod_info_label, 0, 0)
        info_grid.addWidget(self.java_info_label, 0, 1)
        info_grid.addWidget(self.loader_info_label, 1, 0)
        info_grid.addWidget(self.dir_info_label, 1, 1)
        launch_layout.addLayout(info_grid)
        launch_layout.addStretch(0)

        self.launch_btn = QPushButton()
        self.launch_btn.setObjectName("LaunchButton")
        self.launch_btn.setMinimumHeight(52)
        self.launch_btn.setText("启动")
        self.launch_btn.setToolTip("启动游戏")
        if self.parent_window:
            self.launch_btn.clicked.connect(self.parent_window.launch_game)
        launch_layout.addWidget(self.launch_btn)

        self.mem_label = QLabel("2.0GB / 2.0GB")
        self.mem_label.setObjectName("CaptionLabel")
        self.mem_label.setAlignment(Qt.AlignCenter)
        launch_layout.addWidget(self.mem_label)

        self.launch_card.setMinimumWidth(280)
        left_col.addWidget(self.launch_card)

        self._right_col = QVBoxLayout()
        right_col = self._right_col
        right_col.setSpacing(24)

        self.recent_card = self._create_info_card("📔 最近启动", key="launches")
        right_col.addWidget(self.recent_card)
        self.update_card = self._create_info_card("🔔 最近更新", key="updates")
        right_col.addWidget(self.update_card)

        grid_layout.addLayout(left_col, stretch=2)
        grid_layout.addLayout(right_col, stretch=3)
        grid_layout.setAlignment(Qt.AlignTop)
        main_layout.addLayout(grid_layout)
        main_layout.addStretch()

        if self.parent_window:
            QTimer.singleShot(200, self.update_info)
        # PCL 风格卡片悬停动画
        for card in (self.hero_card, self.launch_card,
                     self.recent_card, self.update_card):
            pcl_style.make_hover(card, lift=3)
        # PCL 风格首页入场：卡片错峰弹出
        def _entrance():
            if not self.isVisible():
                return
            pcl_style.Aa.pop_in(self.hero_card, delay=0, dy=16, time=300)
            pcl_style.Aa.pop_in(self.launch_card, delay=70, dy=16, time=300)
            pcl_style.Aa.pop_in(self.recent_card, delay=140, dy=16, time=300)
            pcl_style.Aa.pop_in(self.update_card, delay=210, dy=16, time=300)
        QTimer.singleShot(60, _entrance)
        _outer = QVBoxLayout(self)
        _outer.setContentsMargins(0, 0, 0, 0)
        _outer.addWidget(self._scroll)
        self._scroll.setWidget(_content)

    def _set_launch_icon(self, loader):
        """首页启动按钮：绿色按钮 + “启动”文字（保留端口小图标）。"""
        self.launch_btn.setIcon(QIcon(make_loader_icon(loader, 22)))
        self.launch_btn.setIconSize(QSize(22, 22))
        self.launch_btn.setText("启动")

    def apply_language(self):
        from i18n import tr
        lang = getattr(self.parent_window, "_language", "zh_CN") if self.parent_window else "zh_CN"
        self.greeting_label.setText(tr("✨ 欢迎回来，玩家", lang))
        self.last_launch_label.setText(tr("上次启动: -", lang))
        self.launch_btn.setText(tr("启动", lang))
        if hasattr(self, "recent_card_title"):
            self.recent_card_title.setText(tr("📔 最近启动", lang))
        if hasattr(self, "update_card_title"):
            self.update_card_title.setText(tr("🔔 最近更新", lang))
        self.status_text.setText(tr("● 在线", lang))

    def _open_settings(self):
        if self.parent_window:
            self.parent_window._open_page("设置")

    def _create_info_card(self, title, key=None):
        card = QFrame()
        card.setObjectName("InfoCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(8)
        title_label = QLabel(title)
        title_label.setObjectName("CardTitle")
        title_label.setObjectName("CardTitle")
        layout.addWidget(title_label)
        if title == "📔 最近启动":
            self.recent_card_title = title_label
        elif title == "🔔 最近更新":
            self.update_card_title = title_label
        for text, time_text in self._history_items(key):
            item_widget = QWidget()
            item_layout = QHBoxLayout(item_widget)
            item_layout.setContentsMargins(0, 4, 0, 4)
            name_lbl = QLabel(text)
            name_lbl.setObjectName("BodyLabel")
            name_lbl.setMinimumWidth(88)
            time_lbl = QLabel(time_text)
            time_lbl.setObjectName("CaptionLabel")
            time_lbl.setAlignment(Qt.AlignRight)
            time_lbl.setMinimumWidth(58)
            item_layout.addWidget(name_lbl)
            item_layout.addStretch()
            item_layout.addWidget(time_lbl)
            layout.addWidget(item_widget)
        more_btn = QPushButton("查看更多 →")
        more_btn.setObjectName("LinkButton")
        more_btn.setFlat(True)
        if key:
            more_btn.clicked.connect(lambda: self._show_more_history(key, title))
        layout.addWidget(more_btn, alignment=Qt.AlignRight)
        return card

    def _history_items(self, key):
        if not key:
            return [("—", "")]
        items = read_history().get(key, [])
        if not items:
            return [("—", "暂无记录")]
        return [(it.get("name", "?"), it.get("time", "")) for it in items[:3]]

    def _show_more_history(self, key, title):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(480, 380)
        layout = QVBoxLayout(dialog)
        lst = QListWidget()
        items = read_history().get(key, [])
        if not items:
            lst.addItem("暂无记录")
        for it in items:
            lst.addItem(f"{it.get('name', '?')}    {it.get('time', '')}")
        layout.addWidget(lst)
        dialog.exec()

    def _create_quick_entry_card(self):
        card = QFrame()
        card.setObjectName("QuickEntryCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        title_label = QLabel("⚡ 快捷入口")
        title_label.setObjectName("CardTitle")
        layout.addWidget(title_label)
        grid = QGridLayout()
        grid.setSpacing(8)
        entries = [
            ("📜 下载 Mod", "download_mod"),
            ("🧱 安装整合包", "install_modpack"),
            ("🔧 安装 Forge", "install_forge"),
            ("📂 打开目录", "open_folder"),
            ("🗂 版本管理", "version_manager"),
        ]
        self.entry_buttons = []
        for i, (text, action) in enumerate(entries):
            btn = QPushButton(text)
            btn.setObjectName("QuickEntryButton")
            btn.setFixedHeight(40)
            if self.parent_window:
                btn.clicked.connect(lambda checked=False, a=action: self._on_quick_entry(a))
            grid.addWidget(btn, i // 2, i % 2)
            self.entry_buttons.append(btn)
        layout.addLayout(grid)
        return card

    def _on_quick_entry(self, action):
        if not self.parent_window:
            return
        if action == "download_mod":
            self.parent_window._open_page("Mod")
        elif action == "install_modpack":
            self.parent_window._open_page("整合包")
        elif action == "install_forge":
            self.parent_window.install_forge_ui()
        elif action == "open_folder":
            self.parent_window.open_folder()
        elif action == "version_manager":
            self.parent_window._open_page("版本管理")

    def _adapt_layout(self, width):
        """窗口越窄，卡片间距越小；过窄时左右两栏改为上下堆叠，避免文字被挤压折叠。"""
        s = max(8, min(24, width // 46))
        for lay in (self._main_layout, self._grid_layout,
                    self._left_col, self._right_col):
            if lay:
                lay.setSpacing(s)
        if self._hero_layout:
            self._hero_layout.setSpacing(max(10, min(20, s)))
        stacked = width < 960
        if stacked != getattr(self, "_stacked", None):
            self._stacked = stacked
            self._set_grid_stacked(stacked)

    def _set_grid_stacked(self, stacked):
        """把首页的两栏（启动卡片 / 最近信息）在横排与竖排之间切换。"""
        grid = self._grid_layout
        if grid is None:
            return
        cols = []
        for i in range(grid.count() - 1, -1, -1):
            it = grid.itemAt(i)
            lay = it.layout()
            if lay is self._left_col or lay is self._right_col:
                cols.append(lay)
                grid.removeItem(it)
        cols = cols[::-1]
        if not cols:
            return
        if stacked:
            for lay in cols:
                grid.addLayout(lay)
        else:
            grid.addLayout(cols[0], 2)
            grid.addLayout(cols[1], 3)
        grid.setAlignment(Qt.AlignTop)

    def update_info(self):
        if not self.parent_window or not hasattr(self.parent_window, "current_instance"):
            return
        instance = self.parent_window.current_instance
        self.instance_name_label.setText(instance)

        mc_dir = get_minecraft_dir(instance)
        try:
            installed = mll.utils.get_installed_versions(str(mc_dir)) if mll else []
        except Exception:
            installed = []
        if installed:
            latest = installed[-1]["id"]
            self.instance_summary_label.setText(f"当前实例: {instance}  ·  版本: {latest}")
            self.instance_type_label.setText(latest)
        else:
            self.instance_summary_label.setText(f"当前实例: {instance}  ·  版本: 未安装")
            self.instance_type_label.setText("未安装版本")

        mod_count = 0
        if hasattr(self.parent_window, "mod_manager") and self.parent_window.mod_manager:
            mods_dir = self.parent_window.mod_manager.mods_dir
            if mods_dir and Path(mods_dir).exists():
                mod_count = len(list(Path(mods_dir).glob("*.jar")))
        self.mod_count_label.setText(f"📦 模组: {mod_count} 个")
        self.mod_info_label.setText(f"📦 {mod_count} 个模组")

        java_path = ""
        if hasattr(self.parent_window, "java_edit"):
            java_path = self.parent_window.java_edit.text()
        if not java_path:
            java_path = mll.utils.get_java_executable() if mll else ""
        if java_path:
            try:
                result = subprocess.run(
                    [java_path, "-version"], capture_output=True, text=True, timeout=10
                )
                version_line = (
                    result.stderr.splitlines()[0]
                    if result.stderr else result.stdout.splitlines()[0]
                )
                match = re.search(r'version "([^"]+)"', version_line)
                if match:
                    java_ver = match.group(1)
                    self.java_version_label.setText(f"☕ Java: {java_ver}")
                    self.java_info_label.setText(f"☕ Java: {java_ver}")
            except Exception:
                pass

        self.loader_label.setText("🔧 Forge / Fabric")
        self.loader_info_label.setText("🔧 Forge / Fabric")
        self.dir_info_label.setText(f"📂 {mc_dir.name}")

        mem = 2048
        if hasattr(self.parent_window, "get_mem_mb"):
            mem = self.parent_window.get_mem_mb()
        elif hasattr(self.parent_window, "mem_slider"):
            mem = self.parent_window.mem_slider.value()
        self.mem_label.setText(f"{mem}MB / {mem}MB")

        self._update_account_display()
        self._refresh_history_cards()

    def _update_account_display(self):
        """右上角账号：正版登录显示皮肤头颅；离线只显示名字（不再显示“离线模式”）。"""
        cfg = read_json("config.json")
        acct = cfg.get("account", {})
        name = acct.get("username") or "Player"
        online = bool(acct.get("online"))
        head = acct.get("head_path")
        win = self.parent_window
        if online:
            # 正版：优先显示皮肤头颅
            if head and Path(head).exists():
                pm = QPixmap(str(head))
                if not pm.isNull():
                    self.account_btn.setIcon(
                        QIcon(pm.scaled(22, 22, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                    )
                    self.account_btn.setIconSize(QSize(22, 22))
                    self.account_btn.setText(f"  {name}")
                    self.status_text.setText("● 正版")
                    return
            # 没有头颅：后台拉取皮肤头颅（PCL 风格）
            uuid = acct.get("uuid", "")
            if win is not None and uuid:
                win._fetch_player_head(uuid)
            self.account_btn.setIcon(QIcon(make_loader_icon("vanilla", 22)))
            self.account_btn.setIconSize(QSize(22, 22))
            self.account_btn.setText(f"  {name}")
            self.status_text.setText("● 正版")
        else:
            # 离线：默认草方块头像 + 名字，不显示“离线模式”
            self.account_btn.setIcon(QIcon(make_loader_icon("vanilla", 22)))
            self.account_btn.setIconSize(QSize(22, 22))
            self.account_btn.setText(f"  {name}")
            self.status_text.setText("● 就绪")

    def _open_account_menu(self):
        from i18n import tr
        _lang = getattr(self.parent_window, "_language", "zh_CN") if self.parent_window else "zh_CN"
        menu = QMenu(self)
        act_ms = menu.addAction(tr("微软账号登录", _lang))
        act_switch = menu.addAction(tr("切换账号", _lang))
        act_logout = menu.addAction(tr("退出登录", _lang))
        chosen = menu.exec(QCursor.pos())
        if chosen == act_ms:
            if self.parent_window:
                self.parent_window.start_ms_login()
        elif chosen == act_switch:
            QMessageBox.information(
                self, "账号",
                "登录微软账号后即为正版模式，游戏会使用你的正版身份。",
            )
        elif chosen == act_logout:
            cfg = read_json("config.json")
            cfg["account"] = {}
            write_json("config.json", cfg)
            # 同时清除本地令牌缓存，避免“退出登录”后仍被静默自动登录
            _safe_unlink(BASE_DIR / "ms_token_cache.json")
            self._update_account_display()

    def _refresh_history_cards(self):
        def fill(card, key):
            layout = card.layout()
            if not layout:
                return
            count = layout.count()
            # 保留标题(0)和“查看更多”按钮(最后一个)，重建中间的条目
            to_remove = []
            for i in range(1, count - 1):
                item = layout.itemAt(i)
                w = item.widget()
                if w is not None:
                    to_remove.append(w)
            for w in to_remove:
                layout.removeWidget(w)
                w.deleteLater()
            for text, t in self._history_items(key):
                row = QWidget()
                hl = QHBoxLayout(row)
                hl.setContentsMargins(0, 4, 0, 4)
                name = QLabel(text)
                name.setObjectName("BodyLabel")
                name.setMinimumWidth(88)
                tm = QLabel(t)
                tm.setObjectName("CaptionLabel")
                tm.setMinimumWidth(58)
                hl.addWidget(name)
                hl.addStretch()
                hl.addWidget(tm)
                layout.insertWidget(layout.count() - 1, row)

        fill(self.recent_card, "launches")
        fill(self.update_card, "updates")

    def apply_styles(self):
        self.setStyleSheet("""
            HomePage { background: transparent; }
            #HeroCard {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 rgba(76,175,80,0.10), stop:1 rgba(33,150,243,0.05));
                border: 1px solid rgba(255,255,255,0.06);
                border-radius: 16px;
            }
            #LaunchCard, #PlayerCard, #InfoCard, #QuickEntryCard {
                background: rgba(255,255,255,0.04);
                border: 1px solid rgba(255,255,255,0.06);
                border-radius: 16px;
            }
            #LaunchCard:hover, #PlayerCard:hover,
            #InfoCard:hover, #QuickEntryCard:hover {
                background: rgba(255,255,255,0.07);
                border-color: rgba(255,255,255,0.10);
            }
            #GreetingLabel { font-size: 24px; font-weight: 600; color: #ffffff; }
            #InstanceNameLabel { font-size: 28px; font-weight: 700; color: #ffffff; }
            #CardTitle { font-size: 18px; font-weight: 600; color: #ffffff; }
            #PlayerNameLabel { font-size: 18px; font-weight: 600; color: #ffffff; }
            #BodyLabel { font-size: 14px; color: rgba(255,255,255,0.70); }
            #CaptionLabel { font-size: 12px; color: rgba(255,255,255,0.45); }
            #LaunchButton {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 #4CAF50, stop:1 #2196F3);
                border: none; border-radius: 12px; color: #ffffff;
                font-size: 18px; font-weight: 600; padding: 16px 32px;
            }
            #LaunchButton:hover {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 #66BB6A, stop:1 #42A5F5);
            }
            #SecondaryButton {
                background: rgba(255,255,255,0.08);
                border: 1px solid rgba(255,255,255,0.10);
                border-radius: 8px; color: #ffffff;
                padding: 8px 16px; font-size: 13px;
            }
            #SecondaryButton:hover { background: rgba(255,255,255,0.15); }
            #SmallButton {
                background: rgba(255,255,255,0.06);
                border: 1px solid rgba(255,255,255,0.08);
                border-radius: 6px; color: rgba(255,255,255,0.80);
                padding: 6px 12px; font-size: 12px;
            }
            #SmallButton:hover { background: rgba(255,255,255,0.12); }
            #QuickEntryButton {
                background: rgba(255,255,255,0.04);
                border: 1px solid rgba(255,255,255,0.06);
                border-radius: 8px; color: rgba(255,255,255,0.80);
                font-size: 13px; padding: 8px 12px;
            }
            #QuickEntryButton:hover {
                background: rgba(255,255,255,0.10);
                border-color: rgba(255,255,255,0.15);
            }
            #LinkButton {
                background: transparent; border: none; color: #4CAF50;
                font-size: 13px; padding: 4px 8px;
            }
            #LinkButton:hover { color: #66BB6A; text-decoration: underline; }
        """)


# =====================================================================
# 主窗口
# =====================================================================

class DownloadStatusCard(QFrame):
    """PCL 风格下载状态卡片：动画进度条 + 实时速度 + 当前文件。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("DownloadCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(6)

        top = QHBoxLayout()
        self.title_label = QLabel("⬇ 下载状态")
        self.title_label.setObjectName("Heading")
        self.speed_label = QLabel("0 KB/s")
        self.speed_label.setObjectName("Caption")
        top.addWidget(self.title_label)
        top.addStretch()
        top.addWidget(self.speed_label)
        layout.addLayout(top)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFixedHeight(12)
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel("就绪")
        self.status_label.setObjectName("Caption")
        layout.addWidget(self.status_label)
        self.setVisible(False)

    def begin(self):
        self.setVisible(True)
        pcl_style.Aa.fade_in(self, delay=0, dy=10)
        self.set_progress(0)
        self.set_status("准备下载...")
        self.set_speed(0)

    def set_progress(self, value):
        pcl_style.Aa.progress(self.progress_bar, max(0, min(100, int(value))))

    def set_status(self, text):
        self.status_label.setText(str(text))

    def set_speed(self, kb_per_sec):
        if kb_per_sec >= 1024 * 1024:
            text = f"{kb_per_sec / 1024 / 1024:.1f} MB/s"
        else:
            text = f"{kb_per_sec / 1024:.0f} KB/s"
        self.speed_label.setText(text)

    def end(self, success):
        self.set_speed(0)
        self.set_status("✅ 下载完成" if success else "❌ 下载失败")
        if success:
            QTimer.singleShot(1600, lambda: self.setVisible(False))


class WheelListWidget(QListWidget):
    """滚轮只滚动自身列表，不带动外层页面（修复下载页滚动穿透）。"""

    def wheelEvent(self, event):
        bar = self.verticalScrollBar()
        if bar is not None:
            bar.setValue(bar.value() - event.angleDelta().y())
        event.accept()


class LoaderSection(QFrame):
    """PCL 风格折叠卡片：点击标题展开版本列表，不兼容版本自动排除。"""

    def __init__(self, name, desc, loader, key, window):
        super().__init__()
        self.window = window
        self.key = key
        self.loader = loader
        self._expanded = False
        self._loaded = False
        self._thread = None
        self._lv_thread = None
        self.setObjectName("LoaderSection")
        self._name_key = name
        self._desc_key = desc
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.header = QPushButton()
        self.header.setStyleSheet(
            "QPushButton { background: transparent; border: none;"
            " text-align: left; padding: 14px 16px; font-size: 14px; }"
        )
        hl = QHBoxLayout(self.header)
        self.icon_lbl = QLabel()
        self.icon_lbl.setFixedSize(32, 32)
        self.icon_lbl.setPixmap(make_loader_icon(loader or "vanilla", 32))
        hl.addWidget(self.icon_lbl)
        hl.setContentsMargins(0, 0, 0, 0)
        self.name_lbl = QLabel(name)
        self.name_lbl.setObjectName("Heading")
        self.desc_lbl = QLabel(desc)
        self.desc_lbl.setObjectName("Caption")
        self.desc_lbl.setMinimumWidth(120)
        self.arrow = QLabel("▶")
        hl.addWidget(self.name_lbl)
        hl.addWidget(self.desc_lbl)
        hl.addStretch()
        hl.addWidget(self.arrow)
        self.header.clicked.connect(self.toggle)
        outer.addWidget(self.header)

        self.body = QWidget()
        self.body.setVisible(False)
        bl = QVBoxLayout(self.body)
        bl.setContentsMargins(14, 0, 14, 12)
        bl.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索版本...")
        self.search.textChanged.connect(self._filter_list)
        bl.addWidget(self.search)
        self.cat_combo = QComboBox()
        self.cat_combo.addItem("全部", "")
        self.cat_combo.addItem("正式版", "release")
        self.cat_combo.addItem("测试版", "snapshot")
        self.cat_combo.addItem("远古版", "old")
        self.cat_combo.addItem("愚人节版", "april_fools")
        self.cat_combo.currentIndexChanged.connect(self._reload_versions)
        self.cat_combo.blockSignals(True)
        self.cat_combo.setCurrentIndex(self.cat_combo.findData("release"))
        self.cat_combo.blockSignals(False)
        bl.addWidget(self.cat_combo)
        self.list = WheelListWidget()
        self.list.setUniformItemSizes(True)
        self.list.setMinimumHeight(260)
        self.list.itemDoubleClicked.connect(self._download)
        bl.addWidget(self.list)
        row = QHBoxLayout()
        self.loader_combo = QComboBox()
        self.loader_combo.setMinimumHeight(30)
        self.loader_combo.addItem("加载器：最新", None)
        self.loader_combo.setVisible(bool(self.loader) and self.loader != "optifine")
        row.addWidget(self.loader_combo, 1)
        self.btn = QPushButton("⬇ 下载选中版本")
        self.btn.setMinimumHeight(30)
        self.btn.clicked.connect(self._download)
        row.addWidget(self.btn)
        self.del_btn = QPushButton("🗑 删除选中版本")
        self.del_btn.setMinimumHeight(30)
        self.del_btn.setStyleSheet(
            "QPushButton { background: rgba(244,67,54,0.12);"
            " border: 1px solid #EF5350; color: #fff; }"
        )
        self.del_btn.clicked.connect(self._delete)
        row.addWidget(self.del_btn)
        bl.addLayout(row)
        self.status = QLabel("点击标题展开，自动加载可用版本")
        self.status.setObjectName("Caption")
        bl.addWidget(self.status)
        outer.addWidget(self.body)

    def toggle(self):
        if self.window:
            self.window._collapse_other_sections(self.key)
        self._expanded = not self._expanded
        self._animate_body(self._expanded)
        self.arrow.setText("▼" if self._expanded else "▶")
        if self._expanded and not self._loaded:
            self.load_versions()

    def _reload_versions(self, *_):
        self._loaded = False
        self.list.clear()
        self.load_versions()

    def _animate_body(self, expand):
        """平滑展开/收起正文，推动下方 UI 上下移动。"""
        body = self.body
        if getattr(self, "_anim", None):
            self._anim.stop()
        if expand:
            body.setVisible(True)
            body.setMinimumHeight(0)
            body.setMaximumHeight(0)
            target = max(body.sizeHint().height(), 340)
            anim = QPropertyAnimation(body, b"maximumHeight", self)
            anim.setDuration(240)
            anim.setStartValue(0)
            anim.setEndValue(target)
            anim.setEasingCurve(QEasingCurve.OutCubic)
            anim.finished.connect(lambda: body.setMaximumHeight(16777215))
        else:
            anim = QPropertyAnimation(body, b"maximumHeight", self)
            anim.setDuration(200)
            anim.setStartValue(body.maximumHeight())
            anim.setEndValue(0)
            anim.setEasingCurve(QEasingCurve.InCubic)
            anim.finished.connect(lambda: body.setVisible(False))
        self._anim = anim
        anim.start()
    def apply_language(self):
        from i18n import tr
        lang = getattr(self.window, "_language", "zh_CN") if self.window else "zh_CN"
        self.name_lbl.setText(tr(self._name_key, lang))
        self.desc_lbl.setText(tr(self._desc_key, lang))
        self.btn.setText(tr("⬇ 下载选中版本", lang))
        self.del_btn.setText(tr("🗑 删除选中版本", lang))
        self.status.setText(tr("点击标题展开，自动加载可用版本", lang))
        if hasattr(self, "cat_combo"):
            _data = self.cat_combo.currentData()
            self.cat_combo.blockSignals(True)
            self.cat_combo.clear()
            for _txt, _val in (("全部", ""), ("正式版", "release"), ("测试版", "snapshot"),
                              ("远古版", "old"), ("愚人节版", "april_fools")):
                self.cat_combo.addItem(tr(_txt, lang), _val)
            _idx = self.cat_combo.findData(_data)
            self.cat_combo.setCurrentIndex(_idx if _idx >= 0 else 0)
            self.cat_combo.blockSignals(False)
        if self.loader_combo.count():
            self.loader_combo.setItemText(0, tr("加载器：最新", lang))

    def _filter_list(self, text):
        """按输入过滤版本列表。"""
        t = (text or "").strip().lower()
        for i in range(self.list.count()):
            it = self.list.item(i)
            it.setHidden(bool(t) and t not in it.text().lower())

    def load_versions(self):
        self.list.clear()
        self._loaded = False
        self.status.setText("⏳ 加载版本列表...")
        self.btn.setEnabled(False)
        cat = self.cat_combo.currentData() if hasattr(self, "cat_combo") else ""
        th = VersionListLoaderThread(
            cat or "全部",
            source=self.window.download_source() if self.window else "auto",
            loader_type=None,
        )
        th.result_signal.connect(self._on_versions)
        th.error_signal.connect(lambda e: self.status.setText(f"❌ {e}"))
        self._thread = th
        th.start()

    def _on_versions(self, versions):
        self._loaded = True
        installed_ids = set()
        if self.window:
            try:
                from utils import get_minecraft_dir
                _inst = (mll.utils.get_installed_versions(str(get_minecraft_dir(self.window.current_instance)))
                         if mll else [])
                installed_ids = {x["id"] for x in _inst}
            except Exception:
                pass
        for v in versions:
            item = QListWidgetItem(v["id"])
            if v["id"] in installed_ids:
                item.setText("✅ " + v["id"])
            item.setIcon(QIcon(make_loader_icon(self.loader or "vanilla", 20)))
            item.setData(Qt.UserRole, v["id"])
            self.list.addItem(item)
        self.status.setText(f"✅ 共 {len(versions)} 个版本")
        self.btn.setEnabled(self.list.count() > 0)
        if self.list.count():
            self.list.setCurrentRow(0)
        if self.loader and self.loader != "optifine" and self.list.count():
            self._load_loader_versions()

    def _load_loader_versions(self):
        item = self.list.currentItem()
        if not item:
            return
        mc = item.data(Qt.UserRole)
        self.loader_combo.clear()
        self.loader_combo.addItem("加载器：最新", None)
        th = LoaderVersionsThread(self.loader, mc)
        th.result_signal.connect(self._on_loader_versions)
        self._lv_thread = th
        th.start()

    def _on_loader_versions(self, versions):
        for v in versions:
            self.loader_combo.addItem(f"加载器：{v}", v)
        self.loader_combo.setEnabled(self.loader_combo.count() > 1)

    def _download(self):
        item = self.list.currentItem()
        if not item:
            self.status.setText("⚠️ 请先选择一个版本")
            return
        loader_version = (
            self.loader_combo.currentData()
            if self.loader and self.loader != "optifine" else None
        )
        if self.window:
            self.window.start_install(
                item.data(Qt.UserRole), self.loader or "", loader_version, self.status
            )

    def _delete(self):
        item = self.list.currentItem()
        if item and self.window:
            self.window.delete_version(item.data(Qt.UserRole), self.status)


class _WheelScrollRedirect(QObject):
    """设置页滚轮防误触：鼠标在滑块/下拉框/数字框上滚轮时，
    把滚动交给外层滚动区域，而不是改设置值。"""

    def __init__(self, scroll_area, parent=None):
        super().__init__(parent)
        self._scroll = scroll_area

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Wheel and self._scroll is not None:
            # 优先用事件目标 obj（滚轮落在哪个控件上就拦截哪个）
            w = obj
            if not isinstance(w, QWidget):
                w = None
            if w is None:
                try:
                    pos = event.globalPosition().toPoint()
                except Exception:
                    pos = event.globalPos()
                w = QApplication.widgetAt(pos)
            if w is not None and self._is_control(w) and self._inside_scroll(w):
                bar = self._scroll.verticalScrollBar()
                if bar is not None:
                    delta = event.angleDelta().y()
                    if not delta:
                        delta = event.pixelDelta().y()
                    bar.setValue(bar.value() - delta)
                    return True
        return False

    @staticmethod
    def _is_control(w):
        from PySide6.QtWidgets import QAbstractSlider, QAbstractSpinBox, QComboBox
        return isinstance(w, (QAbstractSlider, QAbstractSpinBox, QComboBox))

    def _inside_scroll(self, w):
        p = w.parent()
        while p is not None:
            if p is self._scroll:
                return True
            p = p.parent()
        return False


class ProfileFetchThread(QThread):
    """获取正版玩家资料（皮肤 / 披风列表）。"""

    result = Signal(dict)
    error = Signal(str)

    def __init__(self, token, parent=None):
        super().__init__(parent)
        self.token = token

    def run(self):
        try:
            headers = {"Authorization": "Bearer %s" % self.token, "User-Agent": "MyLauncher/2.0"}
            resp = requests.get("https://api.minecraftservices.com/minecraft/profile",
                                headers=headers, timeout=25)
            if resp.status_code == 200:
                self.result.emit(resp.json())
            else:
                self.error.emit("获取资料失败（HTTP %s）：%s" % (resp.status_code, resp.text[:200]))
        except Exception as e:
            self.error.emit(str(e))


class CapeActivateThread(QThread):
    """切换正版账号当前使用的披风。"""

    finished = Signal(bool, str)

    def __init__(self, token, cape_id, parent=None):
        super().__init__(parent)
        self.token = token
        self.cape_id = cape_id

    def run(self):
        try:
            headers = {
                "Authorization": "Bearer %s" % self.token,
                "User-Agent": "MyLauncher/2.0",
                "Content-Type": "application/json",
            }
            resp = requests.put(
                "https://api.minecraftservices.com/minecraft/profile/capes/active",
                headers=headers, json={"capeId": self.cape_id}, timeout=25,
            )
            if resp.status_code in (200, 204):
                self.finished.emit(True, "披风已切换")
            else:
                self.finished.emit(False, "切换失败（HTTP %s）：%s" % (resp.status_code, resp.text[:200]))
        except Exception as e:
            self.finished.emit(False, str(e))


class CapeSelectDialog(QDialog):
    """正版披风选择窗口：列出账号已有的披风，每个披风前一个小圆圈，选中即高亮。"""

    def __init__(self, parent, token, capes, active_id="", refresh_cb=None):
        super().__init__(parent)
        self.token = token
        self.capes = capes or []
        self.active_id = active_id or ""
        self.refresh_cb = refresh_cb
        self.setWindowTitle("选择披风")
        self.resize(380, 440)
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(10)
        title = QLabel("🎽 我的披风")
        title.setObjectName("Heading")
        v.addWidget(title)
        hint = QLabel("点击披风即可切换（小圆圈亮起 = 当前使用中）。")
        hint.setObjectName("Caption")
        hint.setWordWrap(True)
        v.addWidget(hint)
        self.list = QListWidget()
        self.list.setUniformItemSizes(True)
        self.list.itemClicked.connect(self._activate)
        v.addWidget(self.list, 1)
        self.status = QLabel("")
        self.status.setObjectName("Caption")
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        btn_row = QHBoxLayout()
        refresh_btn = QPushButton("🔄 刷新")
        refresh_btn.clicked.connect(self._refresh)
        btn_row.addWidget(refresh_btn)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(close_btn)
        btn_row.addStretch()
        v.addLayout(btn_row)
        self._build_rows()

    def _refresh(self):
        self.close()
        if self.refresh_cb:
            try:
                self.refresh_cb()
            except Exception:
                pass

    def _build_rows(self):
        self.list.clear()
        if not self.capes:
            it = QListWidgetItem("（当前账号没有可用的披风）")
            it.setFlags(Qt.NoItemFlags)
            it.setTextAlignment(Qt.AlignCenter)
            self.list.addItem(it)
            return
        for cape in self.capes:
            cid = cape.get("id", "")
            alias = cape.get("alias") or cape.get("state") or "披风"
            active = (cid == self.active_id)
            it = QListWidgetItem()
            w = QWidget()
            hl = QHBoxLayout(w)
            hl.setContentsMargins(10, 6, 10, 6)
            hl.setSpacing(10)
            dot = QLabel()
            dot.setFixedSize(16, 16)
            dot.setStyleSheet(
                "border-radius: 8px; border: 2px solid rgba(128,128,128,0.6);"
                + ("background: #3DDC84;" if active else "background: transparent;")
            )
            name = QLabel(alias)
            name.setObjectName("BodyLabel")
            hl.addWidget(dot)
            hl.addWidget(name, 1)
            if active:
                mark = QLabel("● 使用中")
                mark.setObjectName("Caption")
                hl.addWidget(mark)
            it.setSizeHint(w.sizeHint())
            it.setData(Qt.UserRole, {"id": cid, "alias": alias})
            self.list.addItem(it)
            self.list.setItemWidget(it, w)

    def _activate(self, item):
        data = item.data(Qt.UserRole)
        if not data or not data.get("id"):
            return
        if not self.token:
            self.status.setText("⚠️ 未获取到正版令牌，请重新登录")
            return
        cid = data["id"]
        self.status.setText("⏳ 正在切换披风...")
        self._thread = CapeActivateThread(self.token, cid)
        self._thread.finished.connect(lambda ok, msg, c=cid: self._on_done(ok, msg, c))
        self._thread.start()

    def _on_done(self, ok, msg, cid):
        if ok:
            self.active_id = cid
            self._build_rows()
            self.status.setText("✅ " + str(msg))
        else:
            self.status.setText("❌ " + str(msg))


class SkinUploadThread(QThread):
    """上传 / 重置正版玩家皮肤、披风（Mojang API，Bearer 令牌）。"""

    status = Signal(str)
    finished = Signal(bool, str)

    def __init__(self, token, file_path=None, variant="CLASSIC", action="upload_skin", parent=None):
        super().__init__(parent)
        self.token = token
        self.file_path = file_path
        self.variant = variant
        self.action = action  # upload_skin / reset_skin / upload_cape

    def run(self):
        try:
            headers = {"Authorization": "Bearer %s" % self.token, "User-Agent": "MyLauncher/2.0"}
            if self.action == "reset_skin":
                url = "https://api.minecraftservices.com/minecraft/profile/skins"
                resp = requests.delete(url, headers=headers, timeout=30)
                if resp.status_code in (200, 204):
                    self.finished.emit(True, "已重置为默认皮肤")
                else:
                    self.finished.emit(False, "重置失败（HTTP %s）：%s" % (resp.status_code, resp.text[:200]))
                return
            url = ("https://api.minecraftservices.com/minecraft/profile/capes"
                   if self.action == "upload_cape"
                   else "https://api.minecraftservices.com/minecraft/profile/skins")
            if not self.file_path or not Path(self.file_path).exists():
                self.finished.emit(False, "未选择有效的图片文件")
                return
            with open(self.file_path, "rb") as f:
                files = {"file": (Path(self.file_path).name, f, "image/png")}
                if self.action == "upload_skin":
                    resp = requests.put(url, headers=headers, files=files,
                                        data={"variant": self.variant}, timeout=40)
                else:
                    resp = requests.put(url, headers=headers, files=files, timeout=40)
            if resp.status_code in (200, 204):
                self.finished.emit(True, "披风已上传" if self.action == "upload_cape" else "皮肤已更新")
            else:
                msg = resp.text[:250]
                if self.action == "upload_cape" and resp.status_code in (404, 405):
                    msg += "\n（官方暂不支持通过启动器上传自定义披风，只能切换已拥有的披风）"
                self.finished.emit(False, "服务器返回 HTTP %s：%s" % (resp.status_code, msg))
        except Exception as e:
            self.finished.emit(False, str(e))


class LauncherWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("🎮 Minecraft Launcher")
        try:
            self.setWindowIcon(QIcon(str(resource_path("assets/launcher.ico"))))
        except Exception:
            pass
        self.game_process = None
        self.download_thread = None
        self.install_thread = None
        self.java_thread = None
        self._pending_java_callbacks = []
        self.version_loader_thread = None
        self._threads = []
        self.resource_state = {}
        self.resource_loader_threads = []
        self._theme_name = read_json("config.json").get("theme", "dark")
        _cfg = read_json("config.json")
        self._accent = _cfg.get("accent", themes.ACCENT)
        self._glass = bool(_cfg.get("glass", True))
        self._frosted_level = int(_cfg.get("frosted", 55) or 55)
        self._memory_optimize = bool(_cfg.get("memory_optimize", False))
        self._wallpaper = _cfg.get("wallpaper", "")
        self.setAcceptDrops(True)
        self._speed_timer = QTimer(self)
        self._speed_timer.setInterval(500)
        self._speed_timer.timeout.connect(self._update_download_speed)
        self._dl_last_bytes = 0
        self._dl_last_time = 0.0
        self._tr_map = {}
        self._tr_placeholders = {}
        self._language = "zh_CN"

        self.instance_manager = InstanceManager()
        self.current_instance = "default"
        self.mod_manager = None
        if "default" not in self.instance_manager.list_instances():
            self.instance_manager.create_instance("default")

        self.setup_main_ui()
        self._setup_window_geometry()
        self.load_settings()
        self.switch_instance(self.current_instance)
        self._update_user_label()

    def _setup_window_geometry(self):
        # 去除最大化/全屏，只保留最小化与关闭
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, False)
        """窗口自适应屏幕、四方向可拉伸、记住上次位置和大小。"""
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1280, 720)

        init_w = min(1000, avail.width() - 60)
        init_h = min(600, avail.height() - 60)
        min_w = min(800, max(580, avail.width() - 160))
        min_h = min(560, max(470, avail.height() - 160))

        self._min_w = max(min_w, 920)
        self._min_h = max(min_h, 600)
        self.setMinimumSize(self._min_w, self._min_h)

        settings = QSettings("MyLauncher", "LauncherWindow")
        geometry = settings.value("geometry")
        if geometry:
            self.restoreGeometry(geometry)
        else:
            self.resize(init_w, init_h)
            geo = self.frameGeometry()
            geo.moveCenter(avail.center())
            self.move(geo.topLeft())
        # 布局就绪后，根据实际 UI 计算更精确的最小尺寸
        QTimer.singleShot(150, self._apply_layout_minimum)

    def _apply_layout_minimum(self):
        """按实际布局的最小需要计算窗口最小尺寸，防止 UI 被挤压。"""
        try:
            central = self.centralWidget()
            layout = central.layout()
            if layout is None:
                return
            hint = layout.minimumSize()
            screen = QGuiApplication.primaryScreen()
            avail = screen.availableGeometry() if screen else QRect(0, 0, 1280, 720)
            cur = self.minimumSize()
            new_w = max(cur.width(), hint.width())
            new_h = max(cur.height(), hint.height())
            # 不超过屏幕可用范围
            # 最小尺寸保持紧凑：既防挤压，也不设过大
            new_w = min(new_w, 940)
            new_h = min(new_h, 600)
            new_w = min(new_w, max(600, avail.width() - 40))
            new_h = min(new_h, max(460, avail.height() - 40))
            self.setMinimumSize(new_w, new_h)
            if self.width() < new_w or self.height() < new_h:
                self.resize(max(self.width(), new_w), max(self.height(), new_h))
        except Exception as e:
            logger.warning("计算最小窗口尺寸失败: %s", e)

    def setup_main_ui(self):
        self._apply_visuals()

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(24, 16, 24, 24)
        main_layout.setSpacing(16)

        top_bar = QHBoxLayout()
        self.status_label = QLabel("● 就绪")
        self._reg_tr(self.status_label, "● 就绪")
        self.status_label.setStyleSheet("color: #4CAF50; font-size: 13px; font-weight: 500;")
        top_bar.addWidget(self.status_label)
        top_bar.addStretch()
        self.user_label = QLabel("👤 Player")
        self.user_label.setObjectName("Caption")
        top_bar.addWidget(self.user_label)
        main_layout.addLayout(top_bar)

        # 左侧玻璃导航 + 右侧页面栈
        body = QHBoxLayout()
        body.setSpacing(16)
        self.sidebar = QListWidget()
        self.sidebar.setObjectName("Sidebar")
        self.sidebar.setFixedWidth(168)
        self.sidebar.setFrameShape(QFrame.NoFrame)
        self.sidebar.setContextMenuPolicy(Qt.CustomContextMenu)
        self.sidebar.customContextMenuRequested.connect(self._sidebar_menu)
        self.tab_widget = QStackedWidget()
        self.home_page = HomePage(self)
        self._sidebar_pages = [
            ("🏠  首页", self.home_page),
            ("🗂  版本管理", "version_manager"),
            ("📥  下载游戏", "download"),
            ("🧩  Mod", ("resource", "mod", "Mod")),
            ("🌅  光影", ("resource", "shader", "光影")),
            ("🎨  材质包", ("resource", "resourcepack", "材质包")),
            ("🧱  整合包", ("resource", "modpack", "整合包")),
            ("📦  Mods 管理", "mods"),
            ("📁  实例", "instances"),
            ("⚙️  设置", "settings"),
            ("🎨  个性化", "personalize"),
        ]
        # 首页 + 其余页面先放占位空页（保持索引稳定），首访时替换为真实页面
        self.tab_widget.addWidget(self.home_page)
        for _i in range(1, len(self._sidebar_pages)):
            self.tab_widget.addWidget(QWidget())
        self._rebuild_sidebar()
        self.sidebar.setCurrentRow(0)
        self.sidebar.currentRowChanged.connect(self._on_sidebar_activated)
        self.sidebar.currentRowChanged.connect(self._on_sidebar_row_changed)
        self.tab_widget.currentChanged.connect(self._on_tab_changed)
        side_col = QVBoxLayout()
        side_col.setSpacing(8)
        self.side_logo = QLabel("🎮 MyLauncher")
        self.side_logo.setObjectName("SideLogo")
        self.side_logo.setAlignment(Qt.AlignCenter)
        side_col.addWidget(self.side_logo)
        side_col.addWidget(self.sidebar)
        body.addLayout(side_col)
        body.addWidget(self.tab_widget, 1)
        # 主内容区设最大宽度并居中，宽窗口下不会无限横向拉伸（更像桌面软件）
        body_wrap = QWidget()
        body_wrap.setMaximumWidth(1240)
        body_wrap.setLayout(body)
        body_center = QHBoxLayout()
        body_center.setContentsMargins(0, 0, 0, 0)
        body_center.addStretch()
        body_center.addWidget(body_wrap)
        body_center.addStretch()
        main_layout.addLayout(body_center, 1)
        """
        self.tab_widget.addTab(self.home_page, "🏠 首页")
        self.tab_widget.addTab(self.create_download_game_tab(), "📥 下载游戏")
        self.tab_widget.addTab(self.create_resource_tab("mod", "📥 Mod"), "📥 Mod")
        self.tab_widget.addTab(self.create_resource_tab("shader", "📥 光影"), "📥 光影")
        self.tab_widget.addTab(
            self.create_resource_tab("resourcepack", "📥 材质包"), "📥 材质包"
        )
        self.tab_widget.addTab(
            self.create_resource_tab("modpack", "📥 整合包"), "📥 整合包"
        )
        self.tab_widget.addTab(self.create_mods_tab(), "📦 Mods")
        self.tab_widget.addTab(self.create_instances_tab(), "📁 实例")
        self.tab_widget.addTab(self.create_settings_tab(), "⚙️ 设置")
        self.tab_widget.currentChanged.connect(self._on_tab_changed)
        main_layout.addWidget(self.tab_widget)
        """

        bottom_bar = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setVisible(False)
        bottom_bar.addWidget(self.progress_bar)
        self.console_label = QLabel("就绪")
        self.console_label.setObjectName("Caption")
        bottom_bar.addWidget(self.console_label)
        main_layout.addLayout(bottom_bar)

    def _on_tab_changed(self, index):
        """切换标签页时 Q弹入场（卡片化动效）。"""
        self._ensure_page(index)
        widget = self.tab_widget.widget(index)
        if widget is not None:
            pcl_style.Aa.page_in(widget, delay=0, dx=26, dy=12, time=340)
        rt = getattr(widget, "resource_type", None)
        if rt:
            st = self.resource_state.get(rt)
            if st and st.get("pending"):
                st["pending"] = False
                QTimer.singleShot(0, lambda rt=rt: self._load_resource_page(rt, reset=True))

    def changeEvent(self, event):
        """禁止最大化/全屏：窗口状态变化时若被最大化则恢复。"""
        if event.type() == QEvent.WindowStateChange:
            if self.windowState() & Qt.WindowMaximized:
                QTimer.singleShot(0, self.showNormal)
        super().changeEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "home_page"):
            self.home_page._adapt_layout(self.width())

    def _open_page(self, title_part):
        """按标题打开页面（标题包含指定文字）。"""
        for i in range(self.sidebar.count()):
            if title_part in self.sidebar.item(i).text():
                self._ensure_page(i)
                self.sidebar.setCurrentRow(i)
                return

    def _ensure_page(self, index):
        """按需创建侧栏页面（懒加载，加快启动）。"""
        if index < 0 or index >= len(self._sidebar_pages):
            return
        title, spec = self._sidebar_pages[index]
        if not isinstance(spec, (str, tuple)):
            return  # 已创建（页面对象）
        if spec == "version_manager":
            page = self.create_version_manager_tab()
        elif spec == "download":
            page = self.create_download_game_tab()
        elif spec == "mods":
            page = self.create_mods_tab()
        elif spec == "instances":
            page = self.create_instances_tab()
        elif spec == "settings":
            page = self.create_settings_tab()
        elif spec == "personalize":
            page = self.create_personalize_tab()
        elif isinstance(spec, tuple) and spec and spec[0] == "resource":
            page = self.create_resource_tab(spec[1], spec[2])
        else:
            return
        self._sidebar_pages[index] = (title, page)
        old_w = self.tab_widget.widget(index)
        self.tab_widget.removeWidget(old_w)
        if old_w is not None:
            old_w.deleteLater()
        self.tab_widget.insertWidget(index, page)
        if spec == "settings":
            self.load_settings()

    def _rebuild_sidebar(self, select_index=None):
        from i18n import tr
        # 重建期间屏蔽信号：QListWidget.clear() 会先发出 currentRowChanged(1) 再 -1，
        # 若不屏蔽会误触发版本管理页构建并启动多余线程（旧版偶发崩溃的根因）。
        self.sidebar.blockSignals(True)
        try:
            self.sidebar.clear()
            for i, (title, _page) in enumerate(self._sidebar_pages):
                item = QListWidgetItem(tr(title, self._language))
                item.setData(Qt.UserRole, ("page", i))
                self.sidebar.addItem(item)
            quick = [t for t in read_json("config.json").get("quick_entries", []) if t]
            if quick:
                sep = QListWidgetItem("—— 快捷入口 ——")
                sep.setFlags(Qt.NoItemFlags)
                sep.setData(Qt.UserRole, ("sep", None))
                self.sidebar.addItem(sep)
                for t in quick:
                    it = QListWidgetItem("⭐ " + t)
                    it.setData(Qt.UserRole, ("quick", t))
                    self.sidebar.addItem(it)
            if select_index is not None and 0 <= select_index < self.sidebar.count():
                self.sidebar.setCurrentRow(select_index)
            elif self.sidebar.count():
                self.sidebar.setCurrentRow(0)
        finally:
            self.sidebar.blockSignals(False)

    def _on_sidebar_activated(self, row):
        item = self.sidebar.item(row)
        if not item:
            return
        kind, val = item.data(Qt.UserRole)
        if kind == "page":
            self._ensure_page(val)
            self.tab_widget.setCurrentIndex(val)
        elif kind == "quick":
            self._open_page(val)

    def _sidebar_menu(self, pos):
        item = self.sidebar.itemAt(pos)
        menu = QMenu(self)
        if item:
            kind, val = item.data(Qt.UserRole)
            if kind == "page":
                title = self._sidebar_pages[val][0]
                act = menu.addAction(f"添加「{title}」到快捷入口")
                if menu.exec(self.sidebar.mapToGlobal(pos)) == act:
                    cfg = read_json("config.json")
                    q = cfg.setdefault("quick_entries", [])
                    if title not in q:
                        q.append(title)
                        write_json("config.json", cfg)
                    self._rebuild_sidebar(self.sidebar.currentRow())
            elif kind == "quick":
                act = menu.addAction("移除快捷入口")
                if menu.exec(self.sidebar.mapToGlobal(pos)) == act:
                    cfg = read_json("config.json")
                    q = cfg.get("quick_entries", [])
                    if val in q:
                        q.remove(val)
                        write_json("config.json", cfg)
                    self._rebuild_sidebar(self.sidebar.currentRow())

    def _on_sidebar_row_changed(self, row):
        if row >= 0 and "版本管理" in self.sidebar.item(row).text():
            self._ensure_page(row)
            self._refresh_version_manager()

    def create_version_manager_tab(self):
        """版本管理（PCL 风格）：搜索框 + 轻量列表，展示官方全部版本。"""
        tab = QWidget()
        v = QVBoxLayout(tab)
        v.setSpacing(12)
        title = self._reg_tr(QLabel("🗂 版本管理"), "🗂 版本管理")
        title.setObjectName("Heading")
        v.addWidget(title)

        search = QLineEdit()
        search.setPlaceholderText("搜索版本（如 1.20 / fabric / forge）...")
        self._reg_ph(search, "搜索版本（如 1.20 / fabric / forge）...")
        search.textChanged.connect(self._vm_filter)
        self.vm_search = search
        v.addWidget(search)

        self.vm_list = QListWidget()
        self.vm_list.setUniformItemSizes(True)
        self.vm_list.itemDoubleClicked.connect(self._vm_double_click)
        v.addWidget(self.vm_list, 1)

        row = QHBoxLayout()
        self.vm_launch_btn = QPushButton("▶ 启动选中版本")
        self._reg_tr(self.vm_launch_btn, "▶ 启动选中版本")
        self.vm_launch_btn.setObjectName("Primary")
        self.vm_launch_btn.clicked.connect(self._launch_version_manager)
        row.addWidget(self.vm_launch_btn)
        self.vm_delete_btn = QPushButton("🗑 删除选中版本")
        self._reg_tr(self.vm_delete_btn, "🗑 删除选中版本")
        self.vm_delete_btn.setObjectName("Danger")
        self.vm_delete_btn.clicked.connect(self._delete_version_manager)
        row.addWidget(self.vm_delete_btn)
        refresh_btn = QPushButton("🔄 刷新")
        self._reg_tr(refresh_btn, "🔄 刷新")
        refresh_btn.clicked.connect(self._refresh_version_manager)
        row.addWidget(refresh_btn)
        row.addStretch()
        v.addLayout(row)
        self.version_manager_status = QLabel("")
        self.version_manager_status.setObjectName("Caption")
        v.addWidget(self.version_manager_status)
        more_btn = QPushButton("➕ 去下载页安装更多版本 →")
        more_btn.setObjectName("Link")
        more_btn.clicked.connect(lambda: self._open_page("下载游戏"))
        v.addWidget(more_btn, 0, Qt.AlignLeft)
        self._vm_versions = []
        self._vm_installed = set()
        self._refresh_version_manager()
        return tab

    def _vm_filter(self, text):
        """按输入过滤版本列表。"""
        t = (text or "").strip().lower()
        for i in range(self.vm_list.count()):
            it = self.vm_list.item(i)
            it.setHidden(bool(t) and t not in it.text().lower())

    def _add_vm_row(self, vid, vtype, installed):
        marker = "✅ " if installed else "🔽 "
        text = f"{marker}{vid}  ·  {vtype}"
        it = QListWidgetItem(QIcon(make_loader_icon(self._loader_of_version(vid), 20)), text)
        it.setData(Qt.UserRole, {"id": vid, "type": vtype, "installed": bool(installed)})
        it.setToolTip("双击启动" if installed else "双击下载并启动")
        self.vm_list.addItem(it)
        self._vm_versions.append({"id": vid, "type": vtype, "installed": bool(installed)})

    def _refresh_version_manager(self):
        """版本管理：只列出当前实例已安装的版本（不混入全部官方版本/快照）。"""
        if not hasattr(self, "vm_list"):
            return
        self.vm_list.clear()
        self._vm_versions = []
        mc_dir = get_minecraft_dir(self.current_instance)
        try:
            installed = mll.utils.get_installed_versions(str(mc_dir)) if mll else []
        except Exception:
            installed = []
        self._vm_installed = {v["id"] for v in installed}
        for ver in installed:
            self._add_vm_row(ver["id"], ver.get("type", "release"), True)
        if installed:
            self.version_manager_status.setText(
                f"✅ 共 {len(installed)} 个已安装版本 · 双击启动 · 搜索框可筛选"
            )
        else:
            self.version_manager_status.setText("📭 当前实例还没有安装任何版本，可到「下载游戏」页安装")
        self.vm_search.setText("")

    def _selected_version_data(self):
        it = self.vm_list.currentItem()
        if it is None:
            return None
        return it.data(Qt.UserRole) or {}

    def _selected_version_id(self):
        data = self._selected_version_data()
        return data.get("id") if data else None

    def _launch_version_manager(self):
        data = self._selected_version_data()
        if not data or not data.get("id"):
            self.version_manager_status.setText("请先单击选择一个版本")
            return
        if data.get("installed"):
            self.launch_version_id(data["id"])
        else:
            self._ensure_installed_then_launch(data["id"])

    def _vm_double_click(self, item):
        data = item.data(Qt.UserRole) or {}
        vid = data.get("id")
        if not vid:
            return
        if data.get("installed"):
            self.launch_version_id(vid)
        else:
            self._ensure_installed_then_launch(vid)

    def _delete_version_manager(self):
        vid = self._selected_version_id()
        if not vid:
            self.version_manager_status.setText("请先单击选择一个版本")
            return
        self.delete_version(vid, self.version_manager_status)
        self._refresh_version_manager()


    def launch_version_id(self, ver):
        if not ver:
            return
        if hasattr(self, "version_combo"):
            for _i in range(self.version_combo.count()):
                if self.version_combo.itemText(_i).endswith(ver):
                    self.version_combo.setCurrentIndex(_i)
                    break
        self.update_launch_button()
        self.launch_game()

    def _launch_version_manager(self):
        if not self._selected_version_id():
            if hasattr(self, "version_manager_status"):
                self.version_manager_status.setText("请先单击选择一个版本")
            return
        self.launch_version_id(self._selected_version_id())

    def _delete_version_card(self, ver):
        self.delete_version(ver, self.version_manager_status)
        self._refresh_version_manager()

    def _delete_version_manager(self):
        self._delete_version_card(self._selected_version_id())

    def _loader_of_version(self, version):
        v = (version or "").lower()
        for key in ("neoforge", "forge", "fabric", "quilt"):
            if key in v:
                return key
        return "vanilla"

    def update_launch_button(self):
        if not hasattr(self, "home_page") or not hasattr(self, "version_combo"):
            return
        ver = self.version_combo.currentText()
        if not ver or "未安装" in ver:
            return
        self.home_page._set_launch_icon(self._loader_of_version(ver))

    # ---------- 设置 ----------
    def load_settings(self):
        config = read_json("config.json")
        self._theme_name = config.get("theme", "dark")
        self._accent = config.get("accent", themes.ACCENT)
        self._glass = bool(config.get("glass", True))
        self._frosted_level = int(config.get("frosted", 55) or 55)
        self._memory_optimize = bool(config.get("memory_optimize", False))
        self._wallpaper = config.get("wallpaper", "")
        self._apply_visuals()
        self._language = config.get("language", "zh_CN")
        mem = config.get("memory", 2048)
        if hasattr(self, "mem_slider"):
            self.mem_slider.setValue(mem)
            self.mem_label.setText(f"{mem} MB")
        mem_auto = bool(config.get("memory_auto", False))
        if hasattr(self, "mem_auto_check"):
            self.mem_auto_check.setChecked(mem_auto)
            if mem_auto:
                self._on_mem_auto_toggled(True)
        java = config.get("java_path", "")
        if hasattr(self, "java_edit") and java:
            self.java_edit.setText(java)
        source = config.get("download_source", "auto")
        if hasattr(self, "source_combo"):
            idx = self.source_combo.findData(source)
            self.source_combo.setCurrentIndex(idx if idx >= 0 else 0)
        if hasattr(self, "game_root_edit"):
            self.game_root_edit.setText(str(get_instances_dir()))
        if hasattr(self, "isolation_check"):
            self.isolation_check.setChecked(config.get("version_isolation", True))
        if hasattr(self, "threads_spin"):
            self.threads_spin.setValue(int(config.get("download_threads", 32)))
        if hasattr(self, "theme_combo"):
            idx = self.theme_combo.findData(self._theme_name)
            self.theme_combo.setCurrentIndex(idx if idx >= 0 else 0)
        if hasattr(self, "frosted_slider"):
            self.frosted_slider.setValue(self._frosted_level)
            self.frosted_label.setText(f"{self._frosted_level}%")
        if hasattr(self, "mem_optimize_check"):
            self.mem_optimize_check.setChecked(self._memory_optimize)
        self.apply_language()

    def set_theme(self, name):
        self._theme_name = name if name in ("dark", "light") else "dark"
        central = self.centralWidget()

        def apply_now():
            self._apply_visuals()
            pcl_style.Aa.opacity(central, 1.0, 180, kind="out")

        # 静默切换 + 淡化过渡
        pcl_style.Aa.opacity(central, 0.25, 140, kind="in", start=1.0)
        QTimer.singleShot(150, apply_now)

    def _update_user_label(self):
        """右上角玩家名（不显示“离线模式”）。"""
        try:
            if not hasattr(self, "user_label"):
                return
            acct = read_json("config.json").get("account", {})
            name = acct.get("username") or "Player"
            self.user_label.setText(f"👤 {name}")
        except Exception:
            pass

    def _apply_visuals(self):
        has_wallpaper = bool(self._wallpaper) and Path(self._wallpaper).exists()
        frosted = has_wallpaper
        # 有壁纸时锁定窗口尺寸（防止壁纸被拉伸/压缩），无壁纸时恢复可拉伸
        if has_wallpaper and not getattr(self, "_wallpaper_locked", False) and self.width() >= 800:
            self._wallpaper_locked = True
            try:
                self.setFixedSize(self.width(), self.height())
            except Exception:
                pass
        elif not has_wallpaper and getattr(self, "_wallpaper_locked", False):
            self._wallpaper_locked = False
            try:
                self.setMinimumSize(getattr(self, "_min_w", 920), getattr(self, "_min_h", 600))
                self.setMaximumSize(16777215, 16777215)
            except Exception:
                pass
        # 有壁纸时：卡片与文字按壁纸明暗自动适配，保证可读
        #   - 深色壁纸 → 深色磨砂卡片 + 白色文字
        #   - 浅色壁纸 → 浅色卡片 + 深色文字
        if has_wallpaper:
            eff_theme = "dark" if self._wallpaper_brightness() else "light"
        else:
            eff_theme = self._theme_name
        # 全局调色板跟随主题（修复浅色模式下下拉框/弹窗等原生控件仍是黑色的问题）
        app = QApplication.instance()
        if app is not None:
            pal = QPalette()
            if eff_theme == "light":
                pal.setColor(QPalette.Window, QColor("#EFF2F6"))
                pal.setColor(QPalette.WindowText, QColor("#1B2430"))
                pal.setColor(QPalette.Base, QColor("#FFFFFF"))
                pal.setColor(QPalette.AlternateBase, QColor("#F2F4F8"))
                pal.setColor(QPalette.Text, QColor("#1B2430"))
                pal.setColor(QPalette.Button, QColor("#FFFFFF"))
                pal.setColor(QPalette.ButtonText, QColor("#1B2430"))
                pal.setColor(QPalette.Highlight, QColor(self._accent))
                pal.setColor(QPalette.HighlightedText, QColor("#0B1510"))
                pal.setColor(QPalette.ToolTipBase, QColor("#FFFFFF"))
                pal.setColor(QPalette.ToolTipText, QColor("#17202E"))
            else:
                pal.setColor(QPalette.Window, QColor("#16161C"))
                pal.setColor(QPalette.WindowText, QColor("#F2F3F5"))
                pal.setColor(QPalette.Base, QColor("#101015"))
                pal.setColor(QPalette.AlternateBase, QColor("#1C1C24"))
                pal.setColor(QPalette.Text, QColor("#F2F3F5"))
                pal.setColor(QPalette.Button, QColor("#22222C"))
                pal.setColor(QPalette.ButtonText, QColor("#F2F3F5"))
                pal.setColor(QPalette.Highlight, QColor(self._accent))
                pal.setColor(QPalette.HighlightedText, QColor("#0B1510"))
                pal.setColor(QPalette.ToolTipBase, QColor("#1C1F2E"))
                pal.setColor(QPalette.ToolTipText, QColor("#F2F4F8"))
            app.setPalette(pal)
        qss = themes.build_qss(
            eff_theme, accent=self._accent, glass=self._glass,
            frosted=frosted, frosted_level=getattr(self, "_frosted_level", 55)
        )
        if has_wallpaper:
            bg = self._build_wallpaper_background(eff_theme)
            if not bg:
                bg = Path(self._wallpaper)
            if bg and Path(bg).exists():
                wp = str(bg).replace("\\", "/")
                qss += (
                    f'\nQMainWindow {{ border-image: url("{wp}") 0 0 0 0 stretch stretch;'
                    f' background: transparent; }}'
                )
        self.setStyleSheet(qss)
        if hasattr(self, "home_page"):
            self.home_page.setStyleSheet("")
        # 强制重绘，避免壁纸/主题变化后需要点击才刷新
        self.update()
        central = self.centralWidget()
        if central is not None:
            central.update()

    def _build_wallpaper_background(self, eff_theme):
        """把壁纸按当前窗口比例“填充”裁切（cover），不拉伸不压缩。

        保留原色、不模糊、不加色，像系统壁纸一样自然显示在卡片底下；
        窗口有壁纸时会被锁定尺寸，因此这里用锁定后的窗口比例生成。
        """
        try:
            cache_dir = BASE_DIR / ".cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            out = cache_dir / "wallpaper_bg.png"
            src = Path(self._wallpaper)
            w, h = self.width(), self.height()
            if w < 100 or h < 100:
                w, h = 1280, 720
            key = (self.width(), self.height())
            try:
                src_mtime = src.stat().st_mtime
            except Exception:
                src_mtime = 0
            src_id = (str(src), src_mtime)
            if (out.exists() and src.exists()
                    and out.stat().st_mtime >= src_mtime
                    and getattr(self, "_bg_lock_key", None) == key
                    and getattr(self, "_bg_src_id", None) == src_id):
                return out
            # 2 倍分辨率生成 + 柔和模糊（磨砂玻璃质感，仍保留壁纸原色）
            themes.prepare_wallpaper(
                str(src), out, blur=1.0, overlay=None, cover=(w * 2, h * 2),
                blur_ratio=5, blur_passes=1,
            )
            self._bg_lock_key = key
            self._bg_src_id = src_id
            return out if out.exists() else None
        except Exception:
            return None
    def _wallpaper_brightness(self):
        """粗略判断壁纸明暗：返回 True 表示偏暗（应配浅色文字）。"""
        try:
            img = QImage(self._wallpaper)
            if img.isNull():
                return False
            img = img.scaled(32, 32, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            total = 0
            count = 0
            for y in range(img.height()):
                for x in range(img.width()):
                    c = img.pixelColor(x, y)
                    total += (c.red() * 299 + c.green() * 587 + c.blue() * 114) // 1000
                    count += 1
            return count > 0 and (total / count) < 128
        except Exception:
            return False

    def download_source(self):
        if hasattr(self, "source_combo"):
            return self.source_combo.currentData() or "auto"
        return "auto"

    # ---------- 下载游戏版本 ----------
    def create_download_game_tab(self):
        """PCL 风格折叠下载页：每个端口一张卡片，点击展开查看版本。"""
        tab = QWidget()
        v = QVBoxLayout(tab)
        v.setSpacing(14)
        title = self._reg_tr(QLabel("📥 下载游戏版本（点击类型展开）"), "📥 下载游戏版本（点击类型展开）")
        title.setObjectName("Heading")
        v.addWidget(title)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        container = QWidget()
        container.setStyleSheet("background: transparent;")
        col = QVBoxLayout(container)
        col.setSpacing(10)
        col.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(container)
        v.addWidget(scroll, 1)

        self.loader_sections = {}
        for key, name, desc, loader in (
            ("vanilla", "原版", "官方原版 · 点击展开全部版本", ""),
            ("forge", "Forge", "经典模组加载器", "forge"),
            ("neoforge", "NeoForge", "Forge 继任者", "neoforge"),
            ("fabric", "Fabric", "轻量模组加载器", "fabric"),
            ("quilt", "Quilt", "Fabric 生态分支", "quilt"),
            ("optifine", "OptiFine", "画质优化（手动安装）", "optifine"),
        ):
            sec = LoaderSection(name, desc, loader, key, self)
            self.loader_sections[key] = sec
            col.addWidget(sec)
        col.addStretch()

        self.download_card = DownloadStatusCard()
        v.addWidget(self.download_card)
        return tab

    def _collapse_other_sections(self, active_key):
        for key, sec in getattr(self, "loader_sections", {}).items():
            if key != active_key and sec._expanded:
                sec._expanded = False
                sec._animate_body(False)
                sec.arrow.setText("▶")
    def start_install(self, version_id, loader_type, loader_version, status_label=None):
        """从折叠卡片发起安装：原版 / 加载器 / OptiFine 引导。

        无 Java 时先自动下载 Java 运行时（带进度条），再安装版本。
        """
        if not version_id:
            return
        if loader_type == "optifine":
            QMessageBox.information(
                self,
                "OptiFine",
                "OptiFine 是闭源画质优化组件，推荐手动安装：\n\n"
                "1. 打开 https://optifine.net/downloads\n"
                "2. 选择与当前版本匹配的 OptiFine 下载\n"
                "3. 运行安装器，目录选择本启动器的 .minecraft",
            )
            return
        # 先确保 Java，再安装（任何下载入口都会自动补 Java）
        self._auto_ensure_java_then(
            lambda ok, java: self._start_install_now(
                version_id, loader_type, loader_version, status_label, java
            )
        )

    def _start_install_now(self, version_id, loader_type, loader_version, status_label, java_path):
        mc_dir = get_minecraft_dir(self.current_instance)
        if status_label:
            status_label.setText(f"正在安装 {version_id} ...")
        if hasattr(self, "download_card"):
            self.download_card.begin()
        self._dl_last_bytes = 0
        self._dl_last_time = time.time()
        self._speed_timer.start()
        self._last_install_label = (
            f"{loader_type} {version_id}" if loader_type else version_id
        )
        if loader_type:
            self.install_thread = LoaderInstallThread(
                version_id, loader_type, loader_version, mc_dir,
                source=self.download_source(), threads=self.download_threads(),
                java_path=java_path or "",
            )
        else:
            self.install_thread = InstallThread(
                version_id, mc_dir, source=self.download_source(),
                threads=self.download_threads(),
            )
        if hasattr(self, "download_card"):
            self.install_thread.progress.connect(self.download_card.set_progress)
        if status_label:
            self.install_thread.status.connect(status_label.setText)
        self.install_thread.status.connect(self.console_label.setText)
        if hasattr(self, "download_card"):
            self.install_thread.status.connect(self.download_card.set_status)
        self.install_thread.finished.connect(self.on_version_install_finished)
        self.install_thread.start()

    def _auto_ensure_java_then(self, on_ready):
        """确保有可用 Java：有系统 Java 直接用；否则自动下载 Java 运行时（带进度）。

        on_ready(success, java_path) 在完成后调用。
        """
        try:
            java = find_java_on_system()
            if java and Path(java).exists():
                logger.info("检测到系统 Java: %s", java)
                on_ready(True, java)
                return
            built = self._find_builtin_java()
            if built:
                logger.info("使用已下载的 Java 运行时: %s", built)
                on_ready(True, built)
                return
            # 已有 Java 下载线程在跑：排队等它完成，避免重复下载
            if getattr(self, "java_thread", None) is not None and self.java_thread.isRunning():
                self._pending_java_callbacks.append(on_ready)
                return
            component = "java-runtime-delta"  # Java 21，兼容 1.18+ 主流版本
            logger.info("未检测到 Java，自动下载运行时 %s", component)
            self.console_label.setText("☕ 未检测到 Java，正在自动下载 Java 运行时（约 150MB）...")
            self.progress_bar.setVisible(True)
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self._pending_java_callbacks = [on_ready]
            mc_dir = get_minecraft_dir(self.current_instance)
            self.java_thread = JavaRuntimeThread(
                component, mc_dir, source=self.download_source(),
                threads=self.download_threads(),
            )
            self.java_thread.progress.connect(self.progress_bar.setValue)
            self.java_thread.status.connect(self.console_label.setText)
            self.java_thread.finished.connect(self._on_auto_java_finished)
            self.java_thread.start()
        except Exception as e:
            logger.exception("自动下载 Java 失败: %s", e)
            on_ready(False, "")

    def _find_builtin_java(self):
        """在实例 runtime 目录里查找已下载的 Java 可执行文件。"""
        try:
            base = get_minecraft_dir(self.current_instance) / "runtime"
            if base.is_dir():
                for exe in ("bin/javaw.exe", "bin/java.exe"):
                    for p in base.glob("*/windows-x64/*/" + exe):
                        if p.exists():
                            return str(p)
        except Exception:
            pass
        return ""

    def _on_auto_java_finished(self, success, result):
        self.progress_bar.setVisible(False)
        cbs = getattr(self, "_pending_java_callbacks", [])
        self._pending_java_callbacks = []
        java = result if success else ""
        if not (java and Path(java).exists()):
            java = self._find_builtin_java()
        if java:
            self.console_label.setText("☕ Java 运行时就绪")
        else:
            self.console_label.setText("☕ Java 自动下载失败，请检查网络后重试")
        for cb in cbs:
            try:
                cb(bool(java), java)
            except Exception:
                pass

    def delete_version(self, version_id, status_label=None):
        mc_dir = get_minecraft_dir(self.current_instance)
        vdir = mc_dir / "versions" / version_id
        if not vdir.exists():
            if status_label:
                status_label.setText("⚠️ 该版本尚未安装")
            return
        reply = QMessageBox.question(
                self, tr("彻底删除版本", self._language),
            f"将彻底删除版本 {version_id} 的整个文件夹（含其独立模组/存档），"
            "无法恢复。确定？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            target = vdir.resolve()
            root = mc_dir.resolve()
            if target == root or root not in target.parents:
                raise ValueError("路径校验失败")
            shutil.rmtree(target, ignore_errors=True)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"删除失败: {e}")
            return
        self.load_versions()
        self.refresh_mod_list()
        if status_label:
            status_label.setText(f"✅ 已删除 {version_id}")

    def load_version_list(self):
        if not hasattr(self, "version_list_widget"):
            return
        # 若上一个加载线程还在跑，先标记待刷新，等它结束后再重新加载（避免并发）
        if getattr(self, "version_loader_thread", None) and self.version_loader_thread.isRunning():
            self._pending_version_reload = True
            return
        loader_type = self.loader_type_combo.currentData() or ""
        self._current_loader_type = loader_type
        self.loader_version_widget.setVisible(bool(loader_type) and loader_type != "optifine")
        self.version_list_widget.clear()
        self.loader_version_combo.clear()
        self.loader_version_combo.addItem("最新版本", None)
        if loader_type == "optifine":
            self.version_status_label.setText(
                "OptiFine 是闭源画质优化组件，请到官网手动选择匹配版本下载："
                "https://optifine.net/downloads"
            )
            self.download_version_btn.setEnabled(False)
            return
        self.version_status_label.setText("⏳ 加载版本列表...")
        self.download_version_btn.setEnabled(False)
        filter_type = "全部" if loader_type else self.version_type_combo.currentText()
        self.version_loader_thread = VersionListLoaderThread(
            filter_type, source=self.download_source(), loader_type=loader_type or None
        )
        self.version_loader_thread.result_signal.connect(self._on_version_list_loaded)
        self.version_loader_thread.error_signal.connect(
            lambda err: self.version_status_label.setText(f"❌ 加载失败: {err}")
        )
        self.version_loader_thread.finished.connect(
            self._on_version_loader_finished
        )
        self.version_loader_thread.start()

    def _on_version_loader_finished(self):
        self.version_loader_thread = None
        if getattr(self, "_pending_version_reload", False):
            self._pending_version_reload = False
            QTimer.singleShot(0, self.load_version_list)

    def _on_version_list_loaded(self, versions):
        if not hasattr(self, "version_list_widget"):
            return
        for v in versions:
            item = QListWidgetItem()
            widget = VersionItemWidget(v)
            item.setSizeHint(widget.sizeHint())
            self.version_list_widget.addItem(item)
            self.version_list_widget.setItemWidget(item, widget)
            item.setData(Qt.UserRole, v["id"])
        self.version_status_label.setText(
            f"✅ 加载了 {self.version_list_widget.count()} 个版本"
        )
        self.download_version_btn.setEnabled(True)
        if self._current_loader_type and self.version_list_widget.count():
            QTimer.singleShot(0, self._select_first_loader_version)

    def _select_first_loader_version(self):
        if self.version_list_widget.count():
            self.version_list_widget.setCurrentRow(0)
            self._on_version_selected_for_loader()

    def _on_version_selected_for_loader(self):
        loader_type = getattr(self, "_current_loader_type", "")
        if not loader_type or loader_type == "optifine":
            return
        item = self.version_list_widget.currentItem()
        if not item:
            return
        mc = item.data(Qt.UserRole)
        self.loader_version_combo.clear()
        self.loader_version_combo.addItem("最新版本", None)
        self.loader_version_combo.setEnabled(False)
        if getattr(self, "_loader_versions_thread", None) and self._loader_versions_thread.isRunning():
            return
        th = LoaderVersionsThread(loader_type, mc)
        th.result_signal.connect(self._on_loader_versions_loaded)
        self._loader_versions_thread = th
        th.start()

    def _on_loader_versions_loaded(self, versions):
        self.loader_version_combo.clear()
        self.loader_version_combo.addItem("最新版本", None)
        for ver in versions:
            self.loader_version_combo.addItem(ver, ver)
        self.loader_version_combo.setEnabled(self.loader_version_combo.count() > 1)

    def delete_selected_version(self):
        if not hasattr(self, "version_list_widget"):
            return
        current = self.version_list_widget.currentItem()
        if not current:
            QMessageBox.warning(self, "提示", "请先选择一个版本")
            return
        version_id = current.data(Qt.UserRole)
        if not version_id:
            return

        mc_dir = get_minecraft_dir(self.current_instance)
        vdir = mc_dir / "versions" / version_id
        if not vdir.exists():
            QMessageBox.information(self, "提示", "该版本尚未安装或文件已不存在")
            return

        iso = self.version_isolation_enabled()
        extra = "（含该版本独立的模组、光影、存档、配置）" if iso else "（共享存档不受影响）"
        reply = QMessageBox.question(
            self,
            "彻底删除版本",
            f"将彻底删除版本 {version_id} 的整个文件夹{extra}，"
            "删除后无法恢复！\n\n确定继续吗？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            target = vdir.resolve()
            root = mc_dir.resolve()
            if target == root or root not in target.parents:
                QMessageBox.critical(self, "错误", "路径校验失败，已取消删除")
                return
            shutil.rmtree(target, ignore_errors=True)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"删除失败: {e}")
            return
        self.load_versions()
        self.refresh_mod_list()
        self.version_status_label.setText(f"✅ 已删除版本 {version_id}")
        self.status_label.setText("🗑 已删除版本")

    def download_selected_version(self):
        if not hasattr(self, "version_list_widget"):
            return
        current = self.version_list_widget.currentItem()
        if not current:
            QMessageBox.warning(self, "提示", "请先选择一个版本")
            return
        version_id = current.data(Qt.UserRole)
        if not version_id:
            return
        loader_type = getattr(self, "_current_loader_type", "") or ""
        if loader_type == "optifine":
            QMessageBox.information(
                self,
                "OptiFine",
                "OptiFine 是闭源画质优化组件，推荐手动安装：\n\n"
                "1. 打开 https://optifine.net/downloads\n"
                "2. 选择与当前版本匹配的 OptiFine 下载\n"
                "3. 运行下载的安装器，安装目录选择本启动器的 .minecraft",
            )
            return
        if loader_type:
            loader_version = self.loader_version_combo.currentData() or None
        else:
            loader_version = None
        reply = QMessageBox.question(
            self, "确认下载",
            f"确定下载 {version_id}" + (f" + {loader_type}" if loader_type else "") + " 吗？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        mc_dir = get_minecraft_dir(self.current_instance)
        if loader_type in ("forge", "neoforge"):
            java_path = self._resolve_java_for_install(version_id)
            if not java_path:
                QMessageBox.warning(
                    self,
                    "需要 Java",
                    "安装 Forge / NeoForge 需要 Java 来运行安装器。\n"
                    "请先点一次「启动游戏」让启动器自动下载 Java，"
                    "或在设置页手动指定 Java 路径。",
                )
                return
        else:
            java_path = ""
        self.version_status_label.setText(f"正在安装 {version_id} ...")
        self.download_version_btn.setEnabled(False)
        self.download_card.begin()
        self._dl_last_bytes = 0
        self._dl_last_time = time.time()
        self._speed_timer.start()

        self._last_install_label = (
            f"{loader_type} {version_id}" if loader_type else version_id
        )
        if loader_type:
            self.install_thread = LoaderInstallThread(
                version_id,
                loader_type,
                loader_version,
                mc_dir,
                source=self.download_source(),
                threads=self.download_threads(),
                java_path=java_path,
            )
        else:
            self.install_thread = InstallThread(
                version_id,
                mc_dir,
                source=self.download_source(),
                threads=self.download_threads(),
            )
        self.install_thread.progress.connect(self.download_card.set_progress)
        self.install_thread.status.connect(self.version_status_label.setText)
        self.install_thread.status.connect(self.console_label.setText)
        self.install_thread.status.connect(self.download_card.set_status)
        self.install_thread.finished.connect(self.on_version_install_finished)
        self.install_thread.start()

    def _resolve_java_for_install(self, version_id):
        runtime_java = self.get_runtime_java(version_id)
        if runtime_java:
            return runtime_java
        if hasattr(self, "java_edit") and self.java_edit.text():
            return self.java_edit.text()
        found = find_java_on_system()
        if found:
            return found
        # 兜底：任意已下载的 Java 运行时都可以跑加载器安装器
        mc_dir = get_minecraft_dir(self.current_instance)
        runtime_root = mc_dir / "runtime"
        if runtime_root.exists():
            for comp in runtime_root.iterdir():
                for plat in ("windows-x64", "windows-arm64"):
                    for exe in ("bin/javaw.exe", "bin/java.exe"):
                        p = comp / plat / comp.name / exe
                        if p.exists():
                            return str(p)
        return ""

    def _update_download_speed(self):
        thread = self.install_thread or self.java_thread
        if not thread or not hasattr(thread, "bytes_downloaded"):
            return
        now = time.time()
        cur = thread.bytes_downloaded()
        dt = now - self._dl_last_time
        if dt > 0:
            speed = (cur - self._dl_last_bytes) / dt
            self.download_card.set_speed(speed)
        self._dl_last_bytes = cur
        self._dl_last_time = now

    def on_version_install_finished(self, success, message):
        try:
            if hasattr(self, "download_version_btn"):
                self.download_version_btn.setEnabled(True)
            self.install_thread = None
            self._speed_timer.stop()
            self.download_card.end(success)
            if success and hasattr(self, "_last_install_label"):
                add_history(
                    "updates",
                    {
                        "name": self._last_install_label,
                        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    },
                )
                if hasattr(self, "home_page"):
                    self.home_page._refresh_history_cards()
            if success:
                QMessageBox.information(self, "成功", message)
                if hasattr(self, "version_status_label"):
                    self.version_status_label.setText("✅ 安装完成")
                self.load_versions()
                if hasattr(self, "version_manager_cards"):
                    self._refresh_version_manager()
            else:
                QMessageBox.critical(self, "错误", message)
                if hasattr(self, "version_status_label"):
                    self.version_status_label.setText("❌ 安装失败")
            self.console_label.setText("就绪")
        except Exception as e:
            logger.exception("安装完成回调异常: %s", e)

    # ---------- Modrinth 资源 ----------
    def create_resource_tab(self, resource_type, title_prefix):
        tab, v = self._page_frame(title_prefix)
        _sub = {
            "mod": "浏览 / 搜索 Mod，点击卡片选择版本下载",
            "shader": "浏览 / 搜索光影包，点击卡片选择版本下载",
            "resourcepack": "浏览 / 搜索材质包，点击卡片选择版本下载",
            "modpack": "浏览 / 搜索整合包，点击卡片选择版本下载",
        }.get(resource_type)
        if _sub:
            sub_lbl = QLabel(_sub)
            sub_lbl.setObjectName("PageSubtitle")
            v.insertWidget(1, sub_lbl)

        search_layout = QHBoxLayout()
        search_input = QLineEdit()
        search_input.setPlaceholderText(f"搜索 {resource_type}... 按回车搜索")
        search_input.returnPressed.connect(
            lambda: self.search_resource(search_input.text(), resource_type)
        )
        search_layout.addWidget(search_input)
        setattr(self, f"{resource_type}_search_input", search_input)

        search_btn = QPushButton("🔍 搜索")
        search_btn.clicked.connect(
            lambda: self.search_resource(search_input.text(), resource_type)
        )
        search_layout.addWidget(search_btn)
        v.addLayout(search_layout)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        container = QWidget()
        container.setStyleSheet("background: transparent;")
        card_layout = QVBoxLayout(container)
        card_layout.setSpacing(10)
        card_layout.setAlignment(Qt.AlignTop)
        card_layout.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(container)
        v.addWidget(scroll)

        status_label = QLabel("⏳ 加载热门资源...")
        retry_btn = QPushButton("🔄 重试")
        retry_btn.setObjectName("SmallButton")
        retry_btn.clicked.connect(lambda: self._load_resource_page(resource_type, reset=True))
        self._reg_tr(retry_btn, "🔄 重试")
        v.addWidget(retry_btn)
        status_label.setObjectName("Caption")
        v.addWidget(status_label)

        setattr(self, f"{resource_type}_container", container)
        setattr(self, f"{resource_type}_card_layout", card_layout)
        setattr(self, f"{resource_type}_status_label", status_label)
        setattr(self, f"{resource_type}_scroll", scroll)

        self.resource_state[resource_type] = {
            "offset": 0,
            "total_loaded": 0,
            "is_loading": False,
            "has_more": True,
            "query": None,
        }
        scroll.verticalScrollBar().valueChanged.connect(
            lambda val: self._check_scroll_bottom(resource_type)
        )
        tab.resource_type = resource_type
        _delay = {"mod": 200, "shader": 600, "resourcepack": 1000, "modpack": 1400}.get(resource_type, 400)
        QTimer.singleShot(_delay, lambda: self._load_resource_page(resource_type, reset=True))
        return tab

    def _load_resource_page(self, resource_type, reset=False):
        state = self.resource_state.get(resource_type, {})
        if not state:
            return
        if state.get("is_loading", False):
            return
        if not state.get("has_more", True) and not reset:
            return
        status_label = getattr(self, f"{resource_type}_status_label", None)
        if reset:
            state["attempts"] = 0
            state["offset"] = 0
            state["total_loaded"] = 0
            state["has_more"] = True
            state["query"] = None
            card_layout = getattr(self, f"{resource_type}_card_layout", None)
            if card_layout:
                self._safe_delete_cards(card_layout)
            if status_label:
                status_label.setText("⏳ 加载中...")
        else:
            if state.get("total_loaded", 0) >= 100:
                state["has_more"] = False
                if status_label:
                    status_label.setText("✅ 已加载全部（上限100个）")
                return
            if status_label:
                status_label.setText("⏳ 加载更多...")

        state["is_loading"] = True
        limit = 20
        offset = state.get("offset", 0)
        thread = ResourceLoaderThread(resource_type, limit=limit, offset=offset)
        thread.result_signal.connect(
            lambda hits, off: self._on_resource_page_loaded(hits, off, resource_type)
        )
        thread.error_signal.connect(
            lambda err: self._on_resource_error(err, resource_type)
        )
        self.resource_loader_threads.append(thread)
        thread.finished.connect(lambda: self.resource_loader_threads.remove(thread))
        thread.start()

    def _safe_delete_cards(self, card_layout):
        """安全删除资源卡片：等图标下载线程结束后再真正销毁，避免闪退。"""
        if card_layout is None:
            return
        while card_layout.count():
            child = card_layout.takeAt(0)
            w = child.widget() if child else None
            if w is None:
                continue
            loader = getattr(w, "loader", None)
            if loader is not None and loader.isRunning():
                w.hide()
                loader.finished.connect(w.deleteLater)
            else:
                w.deleteLater()

    def _on_resource_page_loaded(self, hits, offset, resource_type):
        state = self.resource_state.get(resource_type, {})
        if not state:
            return
        state["is_loading"] = False
        if not hits:
            state["has_more"] = False
            status_label = getattr(self, f"{resource_type}_status_label", None)
            if status_label:
                status_label.setText("✅ 已加载全部")
            return
        card_layout = getattr(self, f"{resource_type}_card_layout", None)
        if not card_layout:
            return
        mc_version = self.get_current_mc_version()
        for hit in hits:
            info = {
                "project_id": hit["project_id"],
                "title": hit["title"],
                "description": hit.get("description", ""),
                "author": hit.get("author", "未知"),
                "icon_url": hit.get("icon_url", ""),
                "downloads": hit.get("downloads", 0),
                "project_type": resource_type,
            }
            card = ResourceCardWidget()
            card.set_data(info)
            pcl_style.make_hover(card, lift=2)
            card.download_clicked.connect(
                lambda pid, ptype, mv=mc_version: self.show_version_dialog(
                    pid, ptype, mv
                )
            )
            card_layout.addWidget(card)

        state["total_loaded"] = state.get("total_loaded", 0) + len(hits)
        state["offset"] = state.get("offset", 0) + len(hits)
        if state["total_loaded"] >= 100 or len(hits) < 20:
            state["has_more"] = False
        status_label = getattr(self, f"{resource_type}_status_label", None)
        if status_label:
            if state["has_more"]:
                status_label.setText(
                    f"✅ 已加载 {state['total_loaded']} 个，滚动加载更多..."
                )
            else:
                status_label.setText(
                    f"✅ 已加载全部 {state['total_loaded']} 个（上限100）"
                )

    def _on_resource_error(self, err, resource_type):
        """资源加载失败：显示错误，若从未加载成功则 2 秒后自动重试一次。"""
        status_label = getattr(self, f"{resource_type}_status_label", None)
        if status_label:
            status_label.setText(f"❌ {err}")
        state = self.resource_state.get(resource_type, {})
        state["is_loading"] = False
        attempts = state.get("attempts", 0)
        state["attempts"] = attempts + 1
        if attempts < 2 and state.get("total_loaded", 0) == 0:
            if status_label:
                status_label.setText("⏳ 自动重试中...")
            QTimer.singleShot(2000, lambda: self._load_resource_page(resource_type, reset=True))

    def _check_scroll_bottom(self, resource_type):
        scroll = getattr(self, f"{resource_type}_scroll", None)
        if not scroll:
            return
        vbar = scroll.verticalScrollBar()
        if vbar.value() >= vbar.maximum() - 20:
            state = self.resource_state.get(resource_type, {})
            if (
                state.get("has_more", False)
                and not state.get("is_loading", False)
                and state.get("total_loaded", 0) < 100
            ):
                self._load_resource_page(resource_type, reset=False)

    def search_resource(self, query, resource_type):
        state = self.resource_state.get(resource_type, {})
        if not state:
            return
        state["query"] = query
        if not query.strip():
            state["query"] = None
            self._load_resource_page(resource_type, reset=True)
            return
        status_label = getattr(self, f"{resource_type}_status_label", None)
        if status_label:
            status_label.setText(f"🔍 搜索 '{query}' ...")
        card_layout = getattr(self, f"{resource_type}_card_layout", None)
        if card_layout:
            self._safe_delete_cards(card_layout)
        state["offset"] = 0
        state["total_loaded"] = 0
        state["has_more"] = True
        state["is_loading"] = False
        thread = ResourceLoaderThread(resource_type, query=query, limit=20, offset=0)
        thread.result_signal.connect(
            lambda hits, off: self._on_resource_page_loaded(hits, off, resource_type)
        )
        thread.error_signal.connect(
        )
        self.resource_loader_threads.append(thread)
        thread.finished.connect(lambda: self.resource_loader_threads.remove(thread))
        thread.start()

    def show_version_dialog(self, project_id, project_type, mc_version):
        def download_callback(url, filename):
            if project_type in ("mod", "shader", "resourcepack"):
                save_path = self.get_mod_target_dir(project_type)
            else:
                save_path = get_minecraft_dir(self.current_instance) / "downloads"
            self.start_file_download(url, save_path, filename)

        dialog = VersionListDialog(
            project_id, project_type, mc_version, download_callback, self
        )
        dialog.exec()

    def start_file_download(self, url, save_path, filename):
        # 候选源：官方 CDN 失败自动切换 MCIM 镜像
        candidates = [url]
        if "cdn.modrinth.com" in url:
            candidates.append(url.replace("https://cdn.modrinth.com", MODRINTH_CDN_MIRROR))
        elif "cdn-alt.modrinth.com" in url:
            candidates.append(
                url.replace("https://cdn-alt.modrinth.com", MODRINTH_CDN_MIRROR)
            )

        self.progress_bar.setRange(0, 100)
        self.progress_bar.setVisible(True)
        self.progress_bar.setValue(0)
        self.console_label.setText(f"开始下载 {filename}...")
        self.status_label.setText("⏳ 下载中...")
        self.status_label.setStyleSheet("color: #FFA726; font-size: 13px;")

        self.download_thread = FileDownloadThread(candidates, save_path, filename)
        self.download_thread.progress_signal.connect(self._on_file_progress)
        self.download_thread.status_signal.connect(self.console_label.setText)
        self.download_thread.finished_signal.connect(self.on_file_download_finished)
        self.download_thread.start()

    def _on_file_progress(self, value):
        if value < 0:
            self.progress_bar.setRange(0, 0)  # 未知大小 → 忙碌
        else:
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(value)

    def on_file_download_finished(self, success, message):
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setVisible(False)
        self.download_thread = None
        if success:
            self.status_label.setText("✅ 下载完成")
            self.status_label.setStyleSheet("color: #4CAF50; font-size: 13px;")
            self.refresh_mod_list()
        else:
            self.status_label.setText("❌ 下载失败")
            self.status_label.setStyleSheet("color: #EF5350; font-size: 13px;")
        self.console_label.setText("就绪")
        if not success:
            QMessageBox.critical(self, "错误", message)

    # ---------- 版本隔离与下载路径 ----------
    def version_isolation_enabled(self):
        if hasattr(self, "isolation_check"):
            return self.isolation_check.isChecked()
        return True

    def download_threads(self):
        if hasattr(self, "threads_spin"):
            return self.threads_spin.value()
        return 32

    def get_mod_target_dir(self, project_type):
        """Mod/光影/材质包 下载目录。

        版本隔离开启时，下载到当前选中版本自己的目录（与 PCL 行为一致）；
        未开启或未选中版本时，下载到实例共享目录。
        """
        sub = {
            "mod": "mods",
            "shader": "shaderpacks",
            "resourcepack": "resourcepacks",
        }.get(project_type)
        if not sub:
            return get_minecraft_dir(self.current_instance) / "downloads"

        mc_dir = get_minecraft_dir(self.current_instance)
        if self.version_isolation_enabled():
            version = (
                self.version_combo.currentText()
                if hasattr(self, "version_combo") else None
            )
            if version and "未安装" not in version:
                vdir = mc_dir / "versions" / version
                if vdir.exists():
                    target = vdir / sub
                    target.mkdir(parents=True, exist_ok=True)
                    return target
        return mc_dir / sub

    def get_isolation_game_dir(self, version):
        """版本隔离开启时，游戏运行的目录（独立存档/模组/配置）。"""
        mc_dir = get_minecraft_dir(self.current_instance)
        game_dir = mc_dir / "versions" / version
        for sub in ("mods", "saves", "config", "shaderpacks",
                    "resourcepacks", "logs", "crash-reports"):
            (game_dir / sub).mkdir(parents=True, exist_ok=True)
        return game_dir

    # ---------- 核心管理 ----------
    def switch_instance(self, name):
        if not name:
            return
        self.current_instance = name
        self.mod_manager = ModManager(get_minecraft_dir(name))
        # 读取该实例保存的内存设置（实例管理用上：每个实例独立内存/内存优化）
        try:
            inst_cfg = self.instance_manager.get_instance_config(name) or {}
            if inst_cfg.get("memory"):
                self._instance_memory = int(inst_cfg["memory"])
                if hasattr(self, "mem_slider"):
                    self.mem_slider.setValue(self._instance_memory)
                if hasattr(self, "mem_label"):
                    self.mem_label.setText(f"{self._instance_memory} MB")
            if "memory_optimize" in inst_cfg:
                self._memory_optimize = bool(inst_cfg["memory_optimize"])
                if hasattr(self, "mem_optimize_check"):
                    self.mem_optimize_check.setChecked(self._memory_optimize)
        except Exception:
            pass
        self.load_versions()
        self.refresh_mod_list()
        self.refresh_instance_list()
        if hasattr(self, "instance_combo"):
            idx = self.instance_combo.findText(name)
            if idx >= 0:
                self.instance_combo.setCurrentIndex(idx)
        if hasattr(self, "home_page"):
            self.home_page.update_info()

    def load_versions(self):
        if not hasattr(self, "version_combo"):
            return
        self.version_combo.clear()
        mc_dir = get_minecraft_dir(self.current_instance)
        try:
            installed = mll.utils.get_installed_versions(str(mc_dir)) if mll else []
        except Exception as e:
            logger.warning("读取已安装版本失败: %s", e)
            installed = []
        installed_ids = {v["id"] for v in installed}
        for v in installed:
            self.version_combo.addItem(v["id"])
        if installed:
            self.version_combo.addItem("—— 更多版本（加载中…） ——")
        else:
            self.version_combo.addItem("未安装版本")
        # 延迟到事件循环启动后再补全官方全部版本，避免启动期网络/线程引发偶发崩溃
        QTimer.singleShot(150, lambda: self._fill_combo_all_versions(installed_ids))

    def refresh_mod_list(self):
        if not hasattr(self, "mod_list"):
            return
        self.mod_list.clear()
        if not self.mod_manager:
            return
        if Path(self.mod_manager.mods_dir).exists():
            for f in Path(self.mod_manager.mods_dir).glob("*.jar"):
                self.mod_list.addItem(f"✅ {f.name}")
        if Path(self.mod_manager.mods_disabled_dir).exists():
            for f in Path(self.mod_manager.mods_disabled_dir).glob("*.jar"):
                self.mod_list.addItem(f"⏸ {f.name}")

    def refresh_instance_list(self):
        if not hasattr(self, "inst_list"):
            return
        self.inst_list.clear()
        if hasattr(self, "instance_combo"):
            self.instance_combo.clear()
        for inst in self.instance_manager.list_instances():
            self.inst_list.addItem(inst)
            if hasattr(self, "instance_combo"):
                self.instance_combo.addItem(inst)

    def get_current_mc_version(self):
        mc_dir = get_minecraft_dir(self.current_instance)
        try:
            installed = mll.utils.get_installed_versions(str(mc_dir)) if mll else []
        except Exception:
            installed = []
        if installed:
            return installed[-1]["id"]
        return None

    # ---------- 游戏启动 ----------
    def _fill_combo_all_versions(self, installed_ids):
        """后台补全启动版本下拉：加入官方全部版本（未安装标注 🔽）。"""
        try:
            manifest = fetch_version_manifest(self.download_source())
            versions = manifest.get("versions", []) or []
        except Exception:
            versions = [dict(v) for v in FALLBACK_VERSIONS]
        if not hasattr(self, "version_combo"):
            return
        for i in range(self.version_combo.count() - 1, -1, -1):
            txt = self.version_combo.itemText(i)
            if txt.startswith("——") or txt == "未安装版本":
                self.version_combo.removeItem(i)
        logger.info("启动下拉补全官方版本: %d 个", len(versions))
        for v in versions:
            vid = v.get("id", "")
            if vid and vid not in installed_ids:
                self.version_combo.addItem("🔽 " + vid)

    def _ensure_installed_then_launch(self, version):
        """未安装版本：确认后自动下载（无 Java 先自动补 Java），装完直接启动。"""
        reply = QMessageBox.question(
            self, "下载并启动",
            f"版本 {version} 尚未安装，是否现在下载并启动？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        self._pending_launch_version = version
        self._auto_ensure_java_then(
            lambda ok, java: self._start_install_then_launch(version)
        )

    def _start_install_then_launch(self, version):
        mc_dir = get_minecraft_dir(self.current_instance)
        if hasattr(self, "download_card"):
            self.download_card.begin()
        self.install_thread = InstallThread(
            version, mc_dir, source=self.download_source(),
            threads=self.download_threads(),
        )
        if hasattr(self, "download_card"):
            self.install_thread.progress.connect(self.download_card.set_progress)
            self.install_thread.status.connect(self.download_card.set_status)
        self.install_thread.finished.connect(self._on_install_then_launch)
        self.install_thread.start()

    def _on_install_then_launch(self, success, message):
        pending = getattr(self, "_pending_launch_version", None)
        self._pending_launch_version = None
        if hasattr(self, "download_card"):
            self.download_card.end(success)
        if success and pending:
            self.load_versions()
            QTimer.singleShot(300, lambda: self.launch_version_id(pending))
        else:
            QMessageBox.information(self, "安装", message)

    def launch_game(self):
        version = self.version_combo.currentText() if hasattr(self, "version_combo") else None
        if version and version.startswith("🔽 "):
            version = version[2:]
        if not version or "未安装" in version:
            QMessageBox.warning(self, "提示", "请先安装游戏版本")
            return
        mc_dir = get_minecraft_dir(self.current_instance)
        try:
            installed_ids = {v["id"] for v in (mll.utils.get_installed_versions(str(mc_dir)) if mll else [])}
        except Exception:
            installed_ids = set()
        if version not in installed_ids:
            self._ensure_installed_then_launch(version)
            return

        # 1. 解析 Java：版本对应的运行时优先 -> 设置路径 -> 系统搜索 -> 自动下载
        java_path = self.get_runtime_java(version)
        if not java_path:
            if hasattr(self, "java_edit"):
                java_path = self.java_edit.text()
            if not java_path:
                java_path = find_java_on_system()
        if not java_path:
            self._prepare_java_runtime(version, mc_dir)
            return
        self._launch_game_with_java(version, mc_dir, java_path)

    def get_runtime_java(self, version):
        """返回已安装的 Mojang Java 运行时路径（按版本配置的组件）。"""
        mc_dir = get_minecraft_dir(self.current_instance)
        component = ""
        seen = set()
        cur = version
        while cur and cur not in seen:
            seen.add(cur)
            vjson_path = mc_dir / "versions" / cur / f"{cur}.json"
            if not vjson_path.exists():
                break
            try:
                vjson = json.loads(vjson_path.read_text(encoding="utf-8"))
            except Exception:
                break
            component = vjson.get("javaVersion", {}).get("component", "") or component
            if component:
                break
            cur = vjson.get("inheritsFrom")
        if not component:
            return ""
        base = mc_dir / "runtime" / component / "windows-x64" / component
        for exe in ("bin/javaw.exe", "bin/java.exe"):
            p = base / exe
            if p.exists():
                return str(p)
        return ""

    def _prepare_java_runtime(self, version, mc_dir):
        """自动下载当前版本需要的 Java 运行时（显示在下载状态卡片上）。"""
        vjson_path = mc_dir / "versions" / version / f"{version}.json"
        component = ""
        try:
            vjson = json.loads(vjson_path.read_text(encoding="utf-8"))
            component = vjson.get("javaVersion", {}).get("component", "jre-legacy")
        except Exception:
            component = "jre-legacy"

        reply = QMessageBox.question(
            self,
            "需要 Java 运行时",
            f"本机没有找到 Java，游戏版本 {version} 需要 Java 运行时"
            f"（{component}）。\n是否现在自动下载？（约 150MB）",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            QMessageBox.information(
                self,
                "提示",
                "可在设置页手动指定 Java 路径，或安装 Java 后重试。",
            )
            return

        self.download_card.title_label.setText("☕ 下载 Java 运行时")
        self.download_card.begin()
        self._dl_last_bytes = 0
        self._dl_last_time = time.time()
        self._speed_timer.start()

        self.java_thread = JavaRuntimeThread(
            component, mc_dir, source=self.download_source(), threads=self.download_threads()
        )
        self.java_thread.progress.connect(self.download_card.set_progress)
        self.java_thread.status.connect(self.download_card.set_status)
        self.java_thread.status.connect(self.console_label.setText)
        self.java_thread.finished.connect(self._on_java_runtime_finished)
        self.java_thread.start()

    def _on_java_runtime_finished(self, success, result):
        self._speed_timer.stop()
        self.download_card.end(success)
        self.download_card.title_label.setText("⬇ 下载状态")
        self.java_thread = None
        if not success:
            QMessageBox.critical(self, "错误", f"Java 运行时下载失败：{result}")
            return
        java_path = result
        # 保存到设置，下次直接使用
        if hasattr(self, "java_edit"):
            self.java_edit.setText(java_path)
        config = read_json("config.json")
        config["java_path"] = java_path
        write_json("config.json", config)
        version = self.version_combo.currentText() if hasattr(self, "version_combo") else None
        if version:
            self._launch_game_with_java(version, get_minecraft_dir(self.current_instance), java_path)

    def _launch_game_with_java(self, version, mc_dir, java_path):
        if not java_path:
            QMessageBox.warning(self, "错误", "未找到 Java，请先在设置中指定")
            return

        launch_btn = self.home_page.launch_btn if hasattr(self, "home_page") else None
        if launch_btn:
            launch_btn.setEnabled(False)
            launch_btn.setText("⏳ 启动中...")
        try:
            # 确保原生库已解压（缺失会导致游戏进程秒退且无日志）
            try:
                natives_dir = os.path.join(str(mc_dir), "versions", version, "natives")
                os.makedirs(natives_dir, exist_ok=True)
                mll.natives.extract_natives(
                    version,
                    str(mc_dir),
                    natives_dir,
                )
                logger.info("原生库就绪: %s", natives_dir)
            except Exception as e:
                logger.warning("解压原生库失败（继续尝试启动）: %s", e)
            mem = self.get_mem_mb()
            acct = read_json("config.json").get("account", {})
            # 正版账号：启动前用本地 ms_token_cache.json 静默续期（不弹浏览器）
            if acct.get("online"):
                try:
                    from ms_auth import MicrosoftAuthenticator
                    auth = MicrosoftAuthenticator(
                        config_path="config.json",
                        cache_dir=BASE_DIR,
                    )
                    refreshed = auth.refresh_silent()
                    if refreshed:
                        profile, mc = refreshed
                        acct["token"] = mc["access_token"]
                        acct["username"] = profile["name"]
                        acct["uuid"] = profile["id"]
                        cfg = read_json("config.json")
                        cfg["account"] = acct
                        write_json("config.json", cfg)
                except Exception:
                    logger.warning("正版令牌静默续期失败（将尝试使用已存令牌）")
            jvm_args = [f"-Xmx{mem}M"]
            if getattr(self, "_memory_optimize", False):
                # 内存优化：JVM 调优参数（G1 回收 + 降低停顿 + 禁用显式 GC）
                jvm_args += [
                    "-Xms256M",
                    "-XX:+UseG1GC",
                    "-XX:MaxGCPauseMillis=50",
                    "-XX:+DisableExplicitGC",
                    "-XX:ParallelGCThreads=4",
                    "-Dfile.encoding=UTF-8",
                ]
            options = {
                "username": acct.get("username") or "Player",
                "uuid": acct.get("uuid") or "",
                "token": acct.get("token") or "",
                "jvm_args": jvm_args,
            }
            if self.version_isolation_enabled():
                game_dir = self.get_isolation_game_dir(version)
                options["gameDirectory"] = str(game_dir)
                logger.info("版本隔离已开启，游戏目录: %s", game_dir)
            cmd = build_minecraft_command(version, mc_dir, java_path, options)
            # 过滤老 Java 不认识的参数，避免“Unrecognized option”直接退出
            cmd = [a for a in cmd if a != "--sun-misc-unsafe-memory-access=allow"]
            # 游戏控制台输出重定向到日志，便于排查闪退
            console_log = Path(mc_dir) / "versions" / version / "logs"
            console_log.mkdir(parents=True, exist_ok=True)
            console_file = open(console_log / "console.log", "ab", buffering=0)
            self.game_process = subprocess.Popen(
                cmd, stdout=console_file, stderr=subprocess.STDOUT
            )
            self._game_console_file = console_file
            self._running_version = version
            self._running_mc_dir = str(mc_dir)
            self.status_label.setText(tr("▶ 游戏中", self._language))
            self.status_label.setStyleSheet("color: #4CAF50; font-size: 13px;")
            self.monitor_game()
            logger.info("启动游戏: 版本 %s, 内存 %sM", version, mem)
            add_history(
                "launches",
                {
                    "name": f"{version} · {self.current_instance}",
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                },
            )
            if hasattr(self, "home_page"):
                self.home_page._refresh_history_cards()
        except Exception as e:
            logger.exception("启动游戏失败")
            QMessageBox.critical(self, tr("错误", self._language), str(e))
            if launch_btn:
                launch_btn.setEnabled(True)
                launch_btn.setText(tr("启动", self._language))

    def monitor_game(self):
        def check():
            if self.game_process is None or self.game_process.poll() is not None:
                if getattr(self, "_game_console_file", None):
                    try:
                        self._game_console_file.close()
                    except Exception:
                        pass
                    self._game_console_file = None
                code = self.game_process.returncode if self.game_process is not None else 0
                launch_btn = self.home_page.launch_btn if hasattr(self, "home_page") else None
                if launch_btn:
                    launch_btn.setEnabled(True)
                    launch_btn.setText("")
                self.status_label.setText(tr("● 已退出", self._language))
                self.status_label.setStyleSheet("color: #78909C; font-size: 13px;")
                # 崩溃检测：非 0 退出码 → 弹出「我好像有点死了」说明原因并附日志
                if code not in (0, None):
                    version = getattr(self, "_running_version", "")
                    mc_dir = Path(getattr(self, "_running_mc_dir", ""))
                    self._show_crash_popup(version, mc_dir, code)
                return
            QTimer.singleShot(1000, check)

        QTimer.singleShot(1000, check)

    def _show_crash_popup(self, version, mc_dir, code):
        """游戏崩溃后弹出人话说明 + 日志路径。"""
        try:
            reason, log_path = self._describe_crash(version, mc_dir, code)
            lines = ["我好像有点死了……😵\n", "游戏在运行过程中崩溃了。"]
            if reason:
                lines.append("\n可能的原因：" + reason)
            if log_path:
                lines.append("\n\n崩溃日志已保存到：\n" + log_path)
                lines.append("\n\n你可以把上面的日志内容复制出来，粘贴给 AI 或发到社区，")
                lines.append("让人帮你分析具体是哪个模组/设置导致崩溃。")
            else:
                lines.append("\n\n可在 .minecraft/logs 或 .minecraft/crash-reports 目录查看详细报告。")
            QMessageBox.critical(self, "游戏崩溃了 💀", "".join(lines))
        except Exception:
            pass

    def _describe_crash(self, version, mc_dir, code):
        """尽量用人话解释崩溃原因，并返回日志文件路径。"""
        mc_dir = Path(mc_dir)
        text = ""
        log_path = None
        # 最新崩溃报告
        crash_report = None
        try:
            cr_dir = mc_dir / "crash-reports"
            if cr_dir.is_dir():
                files = [f for f in cr_dir.glob("*.txt") if f.is_file()]
                if files:
                    crash_report = max(files, key=lambda f: f.stat().st_mtime)
        except Exception:
            pass
        if crash_report:
            try:
                text += crash_report.read_text(encoding="utf-8", errors="ignore")
                log_path = str(crash_report)
            except Exception:
                pass
        latest = mc_dir / "versions" / version / "logs" / "latest.log"
        if latest.exists():
            try:
                text += "\n" + latest.read_text(encoding="utf-8", errors="ignore")[-30000:]
                if log_path is None:
                    log_path = str(latest)
            except Exception:
                pass
        if log_path is None:
            cl = mc_dir / "versions" / version / "logs" / "console.log"
            if cl.exists():
                log_path = str(cl)
        rules = [
            ("OutOfMemoryError", "内存不足：分配给游戏的内存不够用，可在「设置 → 内存优化」中开启或加大内存后重试。"),
            ("GC overhead limit exceeded", "内存不足：Java 回收内存过慢（分配太紧），请加大内存。"),
            ("NoClassDefFoundError", "缺少某个模组/依赖文件，或模组文件不完整。"),
            ("ClassNotFoundException", "缺少某个模组/依赖类（ClassNotFoundException），通常是模组不完整或缺失前置。"),
            ("NoSuchMethodError", "模组与游戏/加载器版本不兼容（调用了不存在的函数），请更新或移除对应模组。"),
            ("UnsatisfiedLinkError", "原生库加载失败，通常是显卡驱动或光影/渲染相关文件损坏。"),
            ("EXCEPTION_ACCESS_VIOLATION", "内存访问冲突：多半是显卡驱动或光影/渲染设置导致，可关闭光影或更新显卡驱动重试。"),
            ("ModResolutionException", "模组依赖缺失或模组之间冲突，请检查模组列表并确保前置齐全。"),
            ("Couldn't load", "文件加载失败（Couldn't load），相关文件可能损坏。"),
            ("NullPointerException", "游戏内部空指针异常，通常是模组冲突或存档损坏。"),
            ("Internal Exception", "网络异常：与服务器连接中断。"),
            ("UnknownHostException", "网络问题：无法解析服务器地址。"),
            ("Connection refused", "网络连接被拒绝，可能未登录或服务器不可用。"),
        ]
        reason = ""
        for pat, desc in rules:
            if pat in text:
                reason = desc
                break
        if not reason and code not in (0, None):
            reason = "游戏进程异常退出（错误码 %s）。常见原因是模组冲突、内存不足或显卡驱动问题。" % code
        return reason, log_path

    def open_folder(self):
        os.startfile(str(get_minecraft_dir(self.current_instance)))

    def install_forge_ui(self):
        ver, ok = QInputDialog.getText(
            self, "安装Forge", "输入Minecraft版本(如1.20.1):"
        )
        if ok and ver:
            QMessageBox.information(
                self,
                "提示",
                "请先安装对应版本游戏，然后打开下面的网址，"
                "选择对应版本下载安装器并运行：\n"
                "https://files.minecraftforge.net/net/minecraftforge/forge/",
            )

    # ---------- Mods 管理 ----------
    def create_mods_tab(self):
        tab, v = self._page_frame("📦 本地 Mod 管理")
        self.mod_list = QListWidget()
        v.addWidget(self.mod_list)
        h = QHBoxLayout()
        _btn = QPushButton("📜 安装本地 Mod", clicked=self.install_mod)
        h.addWidget(self._reg_tr(_btn, "📜 安装本地 Mod"))
        _btn = QPushButton("✅ 启用", clicked=lambda: self.toggle_mod(True))
        h.addWidget(self._reg_tr(_btn, "✅ 启用"))
        _btn = QPushButton("⏸ 禁用", clicked=lambda: self.toggle_mod(False))
        h.addWidget(self._reg_tr(_btn, "⏸ 禁用"))
        _btn = QPushButton("🗑 删除", clicked=self.delete_mod)
        h.addWidget(self._reg_tr(_btn, "🗑 删除"))
        v.addLayout(h)
        return tab

    def install_mod(self):
        files, _ = QFileDialog.getOpenFileNames(self, "选择Mod", "", "JAR (*.jar)")
        for f in files:
            self.mod_manager.install_mod(f)
        self.refresh_mod_list()

    def toggle_mod(self, enable):
        item = self.mod_list.currentItem()
        if not item:
            return
        name = item.text()[2:]
        self.mod_manager.set_enabled(name, enable)
        self.refresh_mod_list()

    def delete_mod(self):
        item = self.mod_list.currentItem()
        if not item:
            return
        name = item.text()[2:]
        self.mod_manager.uninstall_mod(name)
        self.refresh_mod_list()

    # ---------- 实例管理 ----------
    def create_instances_tab(self):
        tab, v = self._page_frame("📁 实例管理")
        self.inst_list = QListWidget()
        v.addWidget(self.inst_list)
        h = QHBoxLayout()
        self.new_inst_input = QLineEdit()
        self._reg_ph(self.new_inst_input, "新实例名称")
        self.new_inst_input.setPlaceholderText("新实例名称")
        h.addWidget(self.new_inst_input)
        _btn = QPushButton("➕ 创建", clicked=self.create_instance)
        h.addWidget(self._reg_tr(_btn, "➕ 创建"))
        _btn = QPushButton("🗑 删除", clicked=self.delete_instance)
        h.addWidget(self._reg_tr(_btn, "🗑 删除"))
        v.addLayout(h)
        _btn = QPushButton("⚙️ 安装 Forge", clicked=self.install_forge_ui)
        _btn = QPushButton("➡ 切换到选中实例", clicked=self.switch_selected_instance)
        v.addWidget(self._reg_tr(_btn, "➡ 切换到选中实例"))
        hint_lbl = QLabel("点击列表中的实例即可切换")
        hint_lbl.setObjectName("PageSubtitle")
        v.addWidget(self._reg_tr(hint_lbl, "点击列表中的实例即可切换"))
        self.inst_list.itemClicked.connect(lambda item: self.switch_instance(item.text()))
        v.addWidget(self._reg_tr(_btn, "⚙️ 安装 Forge"))
        return tab

    def switch_selected_instance(self):
        sel = self.inst_list.currentItem() if hasattr(self, "inst_list") else None
        if sel:
            self.switch_instance(sel.text())

    def create_instance(self):
        name = self.new_inst_input.text().strip()
        if name:
            self.instance_manager.create_instance(name)
            self.refresh_instance_list()
            self.switch_instance(name)
            self.new_inst_input.clear()

    def delete_instance(self):
        sel = self.inst_list.currentItem()
        if sel:
            reply = QMessageBox.question(
                self, "确认", f"删除实例 {sel.text()}？该操作不可恢复。"
            )
            if reply == QMessageBox.Yes:
                self.instance_manager.delete_instance(sel.text())
                self.refresh_instance_list()
                if self.current_instance == sel.text():
                    self.switch_instance("default")

    # ---------- 设置 ----------
    def create_settings_tab(self):
        """设置页：卡片分区（PCL 风格）。"""
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        content.setStyleSheet("background: transparent;")
        v = QVBoxLayout(content)
        v.setSpacing(14)
        outer.addWidget(scroll)
        scroll.setWidget(content)
        # 滚轮防误触：滑块/下拉/数字框上的滚轮改为滚动页面
        self._wheel_filter = _WheelScrollRedirect(scroll)
        QApplication.instance().installEventFilter(self._wheel_filter)

        # 标题行：左侧标题，右上角小主题按钮
        header = QHBoxLayout()
        st = self._reg_tr(QLabel("⚙️ 设置"), "⚙️ 设置")
        st.setObjectName("Heading")
        header.addWidget(st)
        header.addStretch()
        self.theme_toggle = pcl_style.ThemeToggle(self._theme_name)
        self.theme_toggle.clicked.connect(self._on_theme_toggle)
        header.addWidget(self.theme_toggle, 0, Qt.AlignTop)
        v.addLayout(header)

        # ============ 卡片1：游戏 ============
        card1 = QFrame()
        card1.setObjectName("SectionCard")
        l1 = QVBoxLayout(card1)
        l1.setContentsMargins(18, 14, 18, 14)
        l1.setSpacing(12)
        l1.addWidget(self._reg_tr(self._section_label("游戏"), "游戏"))
        g_layout = QHBoxLayout()
        g_layout.addWidget(self._reg_tr(QLabel("游戏安装目录:"), "游戏安装目录:"))
        self.game_root_edit = QLineEdit()
        self._reg_ph(self.game_root_edit, "默认: <项目目录>/instances")
        self.game_root_edit.setPlaceholderText("默认: <项目目录>/instances")
        g_layout.addWidget(self.game_root_edit, 1)
        _btn = QPushButton("浏览", clicked=self.browse_game_root)
        g_layout.addWidget(self._reg_tr(_btn, "浏览"))
        _btn = QPushButton("移动到这里", clicked=self.move_game_root)
        g_layout.addWidget(self._reg_tr(_btn, "移动到这里"))
        l1.addLayout(g_layout)
        root_hint = QLabel(
            "游戏安装目录是存放各游戏实例（每个实例一个 .minecraft）的根目录。"
            "修改后点击「移动到这里」会把现有实例整体迁移到新位置。"
        )
        root_hint.setWordWrap(True)
        root_hint.setObjectName("Caption")
        self._reg_tr(root_hint, "游戏安装目录是存放各游戏实例（每个实例一个 .minecraft）的根目录。修改后点击「移动到这里」会把现有实例整体迁移到新位置。")
        l1.addWidget(root_hint)
        v.addWidget(card1)

        # ============ 卡片2：下载 ============
        card2 = QFrame()
        card2.setObjectName("SectionCard")
        l2 = QVBoxLayout(card2)
        l2.setContentsMargins(18, 14, 18, 14)
        l2.setSpacing(12)
        l2.addWidget(self._reg_tr(self._section_label("下载"), "下载"))
        h1 = QHBoxLayout()
        h1.addWidget(self._reg_tr(QLabel("Java路径:"), "Java路径:"))
        self.java_edit = QLineEdit()
        self._reg_ph(self.java_edit, "留空则自动检测")
        self.java_edit.setPlaceholderText("留空则自动检测")
        h1.addWidget(self.java_edit)
        _btn = QPushButton("浏览", clicked=self.browse_java)
        h1.addWidget(self._reg_tr(_btn, "浏览"))
        l2.addLayout(h1)
        h_ver = QHBoxLayout()
        h_ver.addWidget(self._reg_tr(QLabel("启动版本:"), "启动版本:"))
        self.version_combo = QComboBox()
        self.version_combo.setToolTip("选择要启动的游戏版本（在“下载游戏”页安装后会自动出现）")
        self.version_combo.currentIndexChanged.connect(self.update_launch_button)
        h_ver.addWidget(self.version_combo, 1)
        l2.addLayout(h_ver)
        src_layout = QHBoxLayout()
        src_layout.addWidget(self._reg_tr(QLabel("下载源:"), "下载源:"))
        self.source_combo = QComboBox()
        self.source_combo.addItem("自动（镜像优先，失败回退官方）", "auto")
        self.source_combo.addItem("官方源（Mojang）", "official")
        self.source_combo.addItem("BMCLAPI 镜像（国内加速）", "bmclapi")
        src_layout.addWidget(self.source_combo, 1)
        l2.addLayout(src_layout)
        hint = QLabel(
            "提示：游戏/库/资源文件在自动模式下优先走 BMCLAPI 镜像；"
            "Mod/光影等资源若官方 API 不通会自动切换 MCIM 镜像。"
        )
        hint.setWordWrap(True)
        hint.setObjectName("Caption")
        self._reg_tr(hint, "提示：游戏/库/资源文件在自动模式下优先走 BMCLAPI 镜像；Mod/光影等资源若官方 API 不通会自动切换 MCIM 镜像。")
        l2.addWidget(hint)
        iso_layout = QHBoxLayout()
        self.isolation_check = QCheckBox(
            "版本隔离（默认开启：每个版本独立的存档/模组/光影/配置）"
        )
        self._reg_tr(self.isolation_check, "版本隔离（默认开启：每个版本独立的存档/模组/光影/配置）")
        iso_layout.addWidget(self.isolation_check)
        iso_layout.addStretch()
        l2.addLayout(iso_layout)
        iso_hint = QLabel(
            "开启后，不同版本之间存档和模组互不干扰（与 PCL 的版本隔离一致）；"
            "关闭后所有版本共用一份存档和模组。"
        )
        iso_hint.setWordWrap(True)
        iso_hint.setObjectName("Caption")
        self._reg_tr(iso_hint, "开启后，不同版本之间存档和模组互不干扰（与 PCL 的版本隔离一致）；关闭后所有版本共用一份存档和模组。")
        l2.addWidget(iso_hint)
        thr_layout = QHBoxLayout()
        thr_layout.addWidget(self._reg_tr(QLabel("下载线程数:"), "下载线程数:"))
        self.threads_spin = QSpinBox()
        self.threads_spin.setRange(4, 128)
        self.threads_spin.setValue(32)
        self.threads_spin.setSuffix(" 线程")
        self.threads_spin.setToolTip("并发下载线程数，越大下载越快（一般 32~128 即可）")
        thr_layout.addWidget(self.threads_spin)
        thr_layout.addStretch()
        l2.addLayout(thr_layout)
        v.addWidget(card2)

        # ============ 卡片3：内存与语言 ============
        card3 = QFrame()
        card3.setObjectName("SectionCard")
        l3 = QVBoxLayout(card3)
        l3.setContentsMargins(18, 14, 18, 14)
        l3.setSpacing(12)
        self.mem_auto_check = QCheckBox("自动分配内存（按系统内存自动计算）")
        self.mem_auto_check.toggled.connect(self._on_mem_auto_toggled)
        self._reg_tr(self.mem_auto_check, "自动分配内存（按系统内存自动计算）")
        l3.addWidget(self.mem_auto_check)
        self.mem_optimize_check = QCheckBox("🧠 内存优化（推荐：自动分配最优内存 + JVM 优化参数，保证游戏流畅运行）")
        self._reg_tr(self.mem_optimize_check, "🧠 内存优化（推荐：自动分配最优内存 + JVM 优化参数，保证游戏流畅运行）")
        self.mem_optimize_check.setChecked(self._memory_optimize)
        self.mem_optimize_check.toggled.connect(self._on_memory_optimize_toggled)
        l3.addWidget(self.mem_optimize_check)
        opt_hint = QLabel("开启后：按本机内存自动计算最优分配（不会超过可用内存的 75%），并添加 G1 垃圾回收等 JVM 优化参数；设置会保存到当前实例，切换实例时自动沿用。")
        opt_hint.setObjectName("Caption")
        opt_hint.setWordWrap(True)
        l3.addWidget(opt_hint)
        mem_top = QHBoxLayout()
        mem_top.addWidget(self._reg_tr(QLabel("分配内存:"), "分配内存:"))
        self.mem_label = QLabel("2048 MB")
        mem_top.addWidget(self.mem_label)
        mem_top.addStretch()
        l3.addLayout(mem_top)
        self.mem_slider = QSlider(Qt.Horizontal)
        self.mem_slider.setRange(512, 16384)
        self.mem_slider.setSingleStep(256)
        self.mem_slider.setPageStep(1024)
        self.mem_slider.setTickInterval(1024)
        self.mem_slider.setTickPosition(QSlider.TicksBelow)
        self.mem_slider.valueChanged.connect(self.on_mem_slider_changed)
        l3.addWidget(self.mem_slider)
        mem_labels = QHBoxLayout()
        for val in [512, 2048, 4096, 8192, 16384]:
            lbl = QLabel(str(val))
            lbl.setObjectName("Caption")
            mem_labels.addWidget(lbl)
        mem_labels.addStretch()
        l3.addLayout(mem_labels)
        lang_layout = QHBoxLayout()
        lang_layout.addWidget(self._reg_tr(QLabel("语言:"), "语言:"))
        self.language_combo = QComboBox()
        self.language_combo.addItem("简体中文", "zh_CN")
        self.language_combo.addItem("繁體中文", "zh_TW")
        self.language_combo.addItem("English", "en")
        self.language_combo.currentIndexChanged.connect(self._on_language_changed)
        lang_layout.addWidget(self.language_combo, 1)
        lang_layout.addStretch()
        l3.addLayout(lang_layout)
        v.addWidget(card3)

        # ============ 卡片4：外观（磨砂强度） ============
        card_a = QFrame()
        card_a.setObjectName("SectionCard")
        la = QVBoxLayout(card_a)
        la.setContentsMargins(18, 14, 18, 14)
        la.setSpacing(12)
        la.addWidget(self._reg_tr(self._section_label("外观"), "外观"))
        frosted_top = QHBoxLayout()
        frosted_top.addWidget(QLabel("磨砂强度:"))
        self.frosted_label = QLabel(f"{self._frosted_level}%")
        frosted_top.addWidget(self.frosted_label)
        frosted_top.addStretch()
        la.addLayout(frosted_top)
        self.frosted_slider = QSlider(Qt.Horizontal)
        self.frosted_slider.setRange(0, 100)
        self.frosted_slider.setValue(self._frosted_level)
        self.frosted_slider.setSingleStep(5)
        self.frosted_slider.setPageStep(10)
        self.frosted_slider.valueChanged.connect(self._on_frosted_changed)
        la.addWidget(self.frosted_slider)
        frosted_hint = QLabel("越大卡片越通透、背景越明显；越小卡片越不透明、文字越清晰。深色模式下卡片为深色磨砂、文字自动变白。")
        frosted_hint.setObjectName("Caption")
        frosted_hint.setWordWrap(True)
        la.addWidget(frosted_hint)
        v.addWidget(card_a)

        # ============ 卡片5：操作 ============
        card4 = QFrame()
        card4.setObjectName("SectionCard")
        l4 = QVBoxLayout(card4)
        l4.setContentsMargins(18, 14, 18, 14)
        l4.setSpacing(12)
        self.delete_game_btn = QPushButton("🗑 删除当前实例全部数据（所有版本/模组/存档）")
        self._reg_tr(self.delete_game_btn, "🗑 删除当前实例全部数据（所有版本/模组/存档）")
        self.delete_game_btn.setObjectName("Danger")
        self.delete_game_btn.clicked.connect(self.delete_current_instance_all)
        l4.addWidget(self.delete_game_btn)
        _btn = QPushButton("💾 保存设置", clicked=self.save_settings)
        l4.addWidget(self._reg_tr(_btn, "💾 保存设置"))
        v.addWidget(card4)
        self.game_root_edit.editingFinished.connect(self._auto_save_settings)
        self.java_edit.editingFinished.connect(self._auto_save_settings)
        self.source_combo.currentIndexChanged.connect(self._auto_save_settings)
        self.isolation_check.toggled.connect(self._auto_save_settings)
        self.threads_spin.valueChanged.connect(self._auto_save_settings)
        self.mem_slider.valueChanged.connect(self._schedule_auto_save)
        self.mem_auto_check.toggled.connect(self._auto_save_settings)
        self.mem_optimize_check.toggled.connect(self._auto_save_settings)
        self.frosted_slider.valueChanged.connect(self._schedule_auto_save)
        v.addStretch()
        return tab

    @staticmethod
    def _section_label(text):
        lbl = QLabel(text)
        lbl.setObjectName("Heading")
        return lbl

    # ---------- 拖拽安装 ----------
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            for u in event.mimeData().urls():
                if u.isLocalFile() and Path(u.toLocalFile()).suffix.lower() in (
                    ".jar", ".zip", ".mrpack",
                ):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event):
        for u in event.mimeData().urls():
            if u.isLocalFile():
                self.install_dropped_file(u.toLocalFile())
        event.acceptProposedAction()

    def install_dropped_file(self, path):
        p = Path(path)
        ext = p.suffix.lower()
        if ext == ".jar":
            target = self.get_mod_target_dir("mod")
            shutil.copy2(str(p), str(target / p.name))
            self.refresh_mod_list()
            QMessageBox.information(self, "安装完成", f"Mod 已安装：{p.name}")
            return
        if ext in (".zip", ".mrpack"):
            self.download_card.title_label.setText("🧱 安装整合包")
            self.download_card.begin()
            self.download_card.set_status(f"正在安装 {p.name} ...")
            self.install_thread = FileInstallThread(
                str(p),
                str(get_minecraft_dir(self.current_instance)),
                "mrpack" if ext == ".mrpack" else "zip",
            )
            self.install_thread.progress.connect(self.download_card.set_progress)
            self.install_thread.status.connect(self.download_card.set_status)
            self.install_thread.status.connect(self.console_label.setText)
            self.install_thread.finished.connect(self.on_modpack_install_finished)
            self.install_thread.start()
        else:
            QMessageBox.warning(self, "提示", "请拖入 .jar / .zip / .mrpack 文件")

    def on_modpack_install_finished(self, success, message):
        self.install_thread = None
        self.download_card.end(success)
        self.download_card.title_label.setText("⬇ 下载状态")
        self.refresh_mod_list()
        if hasattr(self, "version_manager_cards"):
            self._refresh_version_manager()
        (QMessageBox.information if success else QMessageBox.critical)(
            self, "整合包" if success else "错误", message
        )

    # ---------- 个性化 ----------
    def create_personalize_tab(self):
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        content.setStyleSheet("background: transparent;")
        v = QVBoxLayout(content)
        v.setSpacing(14)
        header = self._reg_tr(QLabel("🎨 个性化"), "🎨 个性化")
        header.setObjectName("Heading")
        v.addWidget(header)
        outer.addWidget(scroll)
        scroll.setWidget(content)

        # ============ 卡片1：壁纸（磨砂玻璃背景） ============
        card1 = QFrame()
        card1.setObjectName("GroupCard")
        l1 = QVBoxLayout(card1)
        l1.setContentsMargins(18, 14, 18, 14)
        l1.setSpacing(10)
        t1 = self._reg_tr(QLabel("壁纸"), "壁纸")
        t1.setObjectName("Heading")
        l1.addWidget(t1)

        prev_row = QHBoxLayout()
        prev_row.setSpacing(16)
        self.wallpaper_preview = QLabel()
        self.wallpaper_preview.setFixedSize(260, 146)
        self.wallpaper_preview.setAlignment(Qt.AlignCenter)
        self.wallpaper_preview.setStyleSheet(
            "border: 1px solid rgba(128,128,128,0.35); border-radius: 12px;"
            "background: rgba(128,128,128,0.12); font-size: 12px;"
            "color: rgba(128,128,128,0.85);"
        )
        prev_right = QVBoxLayout()
        prev_right.setSpacing(8)
        self.wallpaper_label = QLabel("未设置")
        self.wallpaper_label.setObjectName("Caption")
        prev_right.addWidget(self.wallpaper_label)
        hint1 = QLabel("选择本地图片作为壁纸；壁纸会铺满窗口底部，卡片悬浮在上方并呈现磨砂玻璃质感。")
        hint1.setObjectName("Caption")
        hint1.setWordWrap(True)
        prev_right.addWidget(hint1)
        prev_right.addStretch()
        prev_row.addWidget(self.wallpaper_preview)
        prev_row.addLayout(prev_right, 1)
        l1.addLayout(prev_row)

        row = QHBoxLayout()
        _btn = QPushButton("选择本地壁纸", clicked=self._pick_wallpaper)
        row.addWidget(self._reg_tr(_btn, "选择壁纸"))
        _btn = QPushButton("清除壁纸", clicked=self._clear_wallpaper)
        row.addWidget(self._reg_tr(_btn, "清除"))
        row.addStretch()
        l1.addLayout(row)
        v.addWidget(card1)

        # ============ 卡片2：强调色 ============
        card2 = QFrame()
        card2.setObjectName("GroupCard")
        l2 = QVBoxLayout(card2)
        l2.setContentsMargins(18, 14, 18, 14)
        l2.setSpacing(10)
        t2 = QLabel("强调色")
        t2.setObjectName("Heading")
        l2.addWidget(t2)
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("主题色:"))
        self.accent_combo = QComboBox()
        for name, color in themes.ACCENT_OPTIONS:
            self.accent_combo.addItem(name, color)
        idx = self.accent_combo.findData(self._accent)
        self.accent_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.accent_combo.currentIndexChanged.connect(self._on_accent_changed)
        row2.addWidget(self.accent_combo, 1)
        l2.addLayout(row2)
        v.addWidget(card2)

        # ============ 卡片3：毛玻璃 ============
        card3 = QFrame()
        card3.setObjectName("GroupCard")
        l3 = QVBoxLayout(card3)
        l3.setContentsMargins(18, 14, 18, 14)
        l3.setSpacing(10)
        self.glass_check = QCheckBox("启用毛玻璃效果（半透明卡片）")
        self._reg_tr(self.glass_check, "启用毛玻璃效果（半透明卡片）")
        self.glass_check.setChecked(self._glass)
        self.glass_check.toggled.connect(self._on_glass_toggled)
        l3.addWidget(self.glass_check)
        hint3 = QLabel("开启后卡片半透明，背景（壁纸/渐变）隐隐透出，形成磨砂玻璃质感；关闭后卡片更不透明、文字更清晰。")
        hint3.setObjectName("Caption")
        hint3.setWordWrap(True)
        l3.addWidget(hint3)
        v.addWidget(card3)

        # ============ 卡片4：皮肤与披风（正版） ============
        card4 = QFrame()
        card4.setObjectName("GroupCard")
        l4 = QVBoxLayout(card4)
        l4.setContentsMargins(18, 14, 18, 14)
        l4.setSpacing(10)
        t4 = QLabel("👕 皮肤与披风")
        t4.setObjectName("Heading")
        l4.addWidget(t4)
        self.skin_status = QLabel("")
        self.skin_status.setObjectName("Caption")
        self.skin_status.setWordWrap(True)
        acct = read_json("config.json").get("account", {})
        if acct.get("online"):
            head = acct.get("head_path")
            skin_row = QHBoxLayout()
            skin_row.setSpacing(14)
            self.skin_head_label = QLabel()
            self.skin_head_label.setFixedSize(56, 56)
            self.skin_head_label.setAlignment(Qt.AlignCenter)
            if head and Path(head).exists():
                pm = QPixmap(str(head))
                if not pm.isNull():
                    self.skin_head_label.setPixmap(pm.scaled(56, 56, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            else:
                self.skin_head_label.setPixmap(make_loader_icon("vanilla", 56))
            skin_row.addWidget(self.skin_head_label)
            skin_info = QVBoxLayout()
            skin_info.setSpacing(4)
            nm = QLabel("正版玩家：" + (acct.get("username") or "Player"))
            nm.setObjectName("BodyLabel")
            skin_info.addWidget(nm)
            desc = QLabel("选择 64×64 的皮肤 PNG 上传（经典 / 纤细模型），或上传披风 PNG。")
            desc.setObjectName("Caption")
            desc.setWordWrap(True)
            skin_info.addWidget(desc)
            skin_row.addLayout(skin_info, 1)
            l4.addLayout(skin_row)
            var_row = QHBoxLayout()
            var_row.addWidget(QLabel("皮肤模型:"))
            self.skin_variant_combo = QComboBox()
            self.skin_variant_combo.addItem("经典（Classic）", "CLASSIC")
            self.skin_variant_combo.addItem("纤细（Slim）", "SLIM")
            var_row.addWidget(self.skin_variant_combo)
            var_row.addStretch()
            l4.addLayout(var_row)
            btn_row = QHBoxLayout()
            btn_row.setSpacing(8)
            _b1 = QPushButton("🎨 更改皮肤", clicked=self._pick_skin)
            _b3 = QPushButton("🔄 刷新披风列表", clicked=self._pick_cape)
            btn_row.addWidget(_b1)
            btn_row.addWidget(_b3)
            btn_row.addStretch()
            l4.addLayout(btn_row)
            l4.addWidget(self.skin_status)
            # 内联披风列表：打开页面自动显示，小圆圈选中高亮
            cape_title = QLabel("🎽 我的披风")
            cape_title.setObjectName("Heading")
            l4.addWidget(cape_title)
            self.cape_box = QWidget()
            self.cape_layout = QVBoxLayout(self.cape_box)
            self.cape_layout.setContentsMargins(0, 0, 0, 0)
            self.cape_layout.setSpacing(4)
            l4.addWidget(self.cape_box)
            # 页面打开后自动拉取披风
            QTimer.singleShot(300, self._pick_cape)
        else:
            hint4 = QLabel("未登录正版账号。登录微软正版后，可在这里更改你的皮肤与披风。")
            hint4.setObjectName("Caption")
            hint4.setWordWrap(True)
            l4.addWidget(hint4)
            _login = QPushButton("🔑 前往正版登录", clicked=self.start_ms_login)
            l4.addWidget(_login)
        v.addWidget(card4)

        v.addStretch()
        self._update_wallpaper_label()
        return tab

    def _skin_token(self):
        """返回正版访问令牌；未登录先尝试静默续期。"""
        try:
            cfg = read_json("config.json")
            acct = cfg.get("account", {})
            if acct.get("online") and acct.get("token"):
                return acct["token"]
            from ms_auth import MicrosoftAuthenticator
            auth = MicrosoftAuthenticator(config_path="config.json", cache_dir=BASE_DIR)
            refreshed = auth.refresh_silent()
            if refreshed:
                profile, mc = refreshed
                cfg.setdefault("account", {})
                cfg["account"]["token"] = mc["access_token"]
                cfg["account"]["username"] = profile["name"]
                cfg["account"]["online"] = True
                write_json("config.json", cfg)
                return mc["access_token"]
        except Exception:
            pass
        return ""

    def _pick_skin(self):
        def _st(txt):
            if hasattr(self, "skin_status"):
                self.skin_status.setText(txt)
        token = self._skin_token()
        if not token:
            _st("⚠️ 未获取到正版令牌，请重新登录")
            return
        f, _ = QFileDialog.getOpenFileName(self, "选择皮肤 PNG", "", "图片 (*.png)")
        if not f:
            return
        variant = self.skin_variant_combo.currentData() or "CLASSIC"
        _st("⏳ 正在上传皮肤...")
        self._skin_thread = SkinUploadThread(token, f, variant=variant, action="upload_skin")
        self._skin_thread.finished.connect(self._on_skin_done)
        self._skin_thread.start()

    def _pick_cape(self):
        """拉取正版账号已有的披风并内联显示（单选按钮，圆圈跟随主题强调色）。"""
        def _st(txt):
            if hasattr(self, "skin_status"):
                self.skin_status.setText(txt)
        if not hasattr(self, "cape_layout"):
            return
        token = self._skin_token()
        if not token:
            _st("⚠️ 未获取到正版令牌，请重新登录")
            return
        _st("⏳ 正在获取你的披风列表...")
        self._populate_capes([])  # 清空旧列表
        self._cape_fetch = ProfileFetchThread(token)
        self._cape_fetch.result.connect(self._on_profile_fetched)
        self._cape_fetch.error.connect(lambda e: _st("❌ " + str(e)))
        self._cape_fetch.start()

    def _on_profile_fetched(self, profile):
        try:
            capes = profile.get("capes", []) or []
            active = ""
            for c in capes:
                if c.get("state") == "ACTIVE":
                    active = c.get("id", "")
                    break
            logger.info("获取披风列表成功：共 %d 个，当前 %s", len(capes), active or "无")
            self._populate_capes(capes, active)
            if hasattr(self, "skin_status"):
                self.skin_status.setText(
                    "✅ 已获取 %d 个披风，点击即可切换" % len(capes) if capes
                    else "当前账号没有可用的披风"
                )
        except Exception as e:
            logger.exception("披风列表处理失败: %s", e)
            if hasattr(self, "skin_status"):
                self.skin_status.setText("❌ 披风列表处理失败：" + str(e))

    def _populate_capes(self, capes, active_id=""):
        """把披风列表渲染成单选按钮：圆圈选中颜色跟随主题强调色，名字始终显示。"""
        if not hasattr(self, "cape_layout"):
            return
        self._capes = capes or []
        self._active_cape = active_id or ""
        # 清空旧按钮
        while self.cape_layout.count():
            item = self.cape_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        if not self._capes:
            lbl = QLabel("（当前账号没有可用的披风）")
            lbl.setObjectName("Caption")
            self.cape_layout.addWidget(lbl)
            return
        self._cape_buttons = []
        for cape in self._capes:
            cid = cape.get("id", "")
            alias = cape.get("alias") or cape.get("state") or "披风"
            rb = QRadioButton(alias)
            rb.setChecked(cid == self._active_cape)
            rb.toggled.connect(lambda checked, c=cid: self._cape_toggled(c, checked))
            self._cape_buttons.append((cid, rb))
            self.cape_layout.addWidget(rb)

    def _cape_toggled(self, cid, checked):
        if not checked:
            return
        # 已有切换线程在跑：忽略本次点击并恢复原选中，避免并发启动线程导致崩溃
        cur = getattr(self, "_cape_activate", None)
        if cur is not None and cur.isRunning():
            if hasattr(self, "skin_status"):
                self.skin_status.setText("⏳ 正在切换披风，请稍候...")
            try:
                self._populate_capes(self._capes, self._active_cape)
            except Exception:
                pass
            return
        token = self._skin_token()
        if not token:
            if hasattr(self, "skin_status"):
                self.skin_status.setText("⚠️ 未获取到正版令牌，请重新登录")
            return
        if hasattr(self, "skin_status"):
            self.skin_status.setText("⏳ 正在切换披风...")
        th = CapeActivateThread(token, cid)
        th.finished.connect(lambda ok, msg, c=cid: self._on_cape_activate_done(ok, msg, c))
        self._cape_activate = th
        # 保留引用，防止线程被垃圾回收导致崩溃
        self._threads = [t for t in getattr(self, "_threads", []) if t.isRunning()]
        self._threads.append(th)
        th.start()

    def _on_cape_activate_done(self, ok, msg, cid):
        try:
            self._cape_activate = None
        except Exception:
            pass
        if ok:
            self._active_cape = cid
            # 重新构建单选按钮，高亮新选中项
            self._populate_capes(self._capes, cid)
            if hasattr(self, "skin_status"):
                self.skin_status.setText("✅ " + str(msg))
        else:
            # 失败则恢复为原来的选中项
            if hasattr(self, "cape_layout"):
                self._populate_capes(self._capes, self._active_cape)
            if hasattr(self, "skin_status"):
                self.skin_status.setText("❌ " + str(msg))

    def _on_skin_done(self, ok, msg):
        if hasattr(self, "skin_status"):
            self.skin_status.setText(("✅ " if ok else "❌ ") + str(msg))

    def _update_wallpaper_label(self):
        if hasattr(self, "wallpaper_label"):
            self.wallpaper_label.setText(
                Path(self._wallpaper).name if self._wallpaper else "未设置"
            )
        if hasattr(self, "wallpaper_preview"):
            if self._wallpaper and Path(self._wallpaper).exists():
                pm = QPixmap(str(self._wallpaper))
                if not pm.isNull():
                    self.wallpaper_preview.setPixmap(
                        pm.scaled(260, 146, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    )
                    self.wallpaper_preview.setText("")
                    return
            self.wallpaper_preview.setPixmap(QPixmap())
            self.wallpaper_preview.setText("无壁纸预览")

    def _pick_wallpaper(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "选择壁纸", "", "图片 (*.png *.jpg *.jpeg *.bmp *.webp)"
        )
        if not f:
            return
        dst = BASE_DIR / "assets" / ("wallpaper" + Path(f).suffix.lower())
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, str(dst))
        # 强制新壁纸时间戳为当前，并删除旧缓存，确保新壁纸覆盖旧壁纸
        try:
            import os as _os
            _os.utime(str(dst), None)
        except Exception:
            pass
        try:
            _safe_unlink(BASE_DIR / ".cache" / "wallpaper_bg.png")
        except Exception:
            pass
        self._bg_lock_key = None
        cfg = read_json("config.json")
        cfg["wallpaper"] = str(dst)
        write_json("config.json", cfg)
        self._wallpaper = str(dst)
        self._apply_visuals()
        self._update_wallpaper_label()

    def _clear_wallpaper(self):
        cfg = read_json("config.json")
        cfg["wallpaper"] = ""
        write_json("config.json", cfg)
        self._wallpaper = ""
        try:
            _safe_unlink(BASE_DIR / ".cache" / "wallpaper_bg.png")
        except Exception:
            pass
        self._bg_lock_key = None
        self._apply_visuals()
        self._update_wallpaper_label()

    def _on_accent_changed(self):
        self._accent = self.accent_combo.currentData() or themes.ACCENT
        cfg = read_json("config.json")
        cfg["accent"] = self._accent
        write_json("config.json", cfg)
        self._apply_visuals()

    def _on_glass_toggled(self, checked):
        self._glass = bool(checked)
        cfg = read_json("config.json")
        cfg["glass"] = self._glass
        write_json("config.json", cfg)
        self._apply_visuals()

    def _on_frosted_changed(self, value):
        """磨砂强度滑块：0~100，实时重建主题。"""
        self._frosted_level = int(value)
        if hasattr(self, "frosted_label"):
            self.frosted_label.setText(f"{self._frosted_level}%")
        cfg = read_json("config.json")
        cfg["frosted"] = self._frosted_level
        write_json("config.json", cfg)
        self._apply_visuals()

    def _on_memory_optimize_toggled(self, checked):
        """内存优化开关：开启时自动计算最优内存并保存到当前实例。"""
        self._memory_optimize = bool(checked)
        cfg = read_json("config.json")
        cfg["memory_optimize"] = self._memory_optimize
        if checked:
            best = self._optimized_memory_mb()
            if hasattr(self, "mem_slider"):
                self.mem_slider.setValue(best)
            if hasattr(self, "mem_label"):
                self.mem_label.setText(f"{best} MB（优化）")
        write_json("config.json", cfg)
        # 保存到当前实例，切换实例时沿用
        try:
            self.instance_manager.set_instance_config(self.current_instance, {
                "memory_optimize": self._memory_optimize,
                "memory": self._optimized_memory_mb() if checked else self.mem_slider.value(),
            })
        except Exception:
            pass
        self._apply_visuals()

    def _on_theme_toggle(self):
        nxt = "light" if self._theme_name == "dark" else "dark"
        self.set_theme(nxt)
        if hasattr(self, "theme_toggle"):
            self.theme_toggle.set_theme(nxt, animate=True)
        cfg = read_json("config.json")
        cfg["theme"] = self._theme_name
        write_json("config.json", cfg)

    def _fetch_player_head(self, uuid):
        """后台拉取正版玩家皮肤头颅并缓存（PCL 风格）。"""
        try:
            head_dir = BASE_DIR / ".cache" / "heads"
            head_dir.mkdir(parents=True, exist_ok=True)
            head_path = head_dir / ("%s.png" % uuid)
            if head_path.exists():
                self._apply_head(str(head_path))
                return
            if getattr(self, "_head_thread", None) and self._head_thread.isRunning():
                return
            urls = [
                "https://minotar.net/helm/%s/64" % uuid,
                "https://mc-heads.net/avatar/%s/64" % uuid,
            ]
            th = FileDownloadThread(urls, head_dir, "%s.png" % uuid)
            th.finished_signal.connect(lambda ok, msg, hp=head_path: self._on_head_ready(ok, hp))
            self._head_thread = th
            self._threads = [t for t in getattr(self, "_threads", []) if t.isRunning()]
            self._threads.append(th)
            th.start()
        except Exception:
            pass

    def _on_head_ready(self, success, head_path):
        if success and head_path and Path(head_path).exists():
            self._apply_head(str(head_path))

    def _apply_head(self, head_path):
        """把皮肤头颅写入配置并刷新首页显示。"""
        try:
            cfg = read_json("config.json")
            cfg.setdefault("account", {})["head_path"] = str(head_path)
            write_json("config.json", cfg)
        except Exception:
            pass
        if hasattr(self, "home_page"):
            self.home_page._update_account_display()

    def start_ms_login(self):
        """微软正版登录：一键 Web 登录（设备码流，无需 localhost 回调）。"""
        from ms_auth import resolve_client_id

        dialog = QDialog(self)
        dialog.setWindowTitle(tr("MyLauncher · 微软账号登录", self._language))
        dialog.setMinimumWidth(460)
        lay = QVBoxLayout(dialog)
        lay.setContentsMargins(24, 22, 24, 22)
        lay.setSpacing(14)

        title = self._reg_tr(QLabel("🎮 MyLauncher 正版登录"), "🎮 MyLauncher 正版登录")
        title.setObjectName("Title")
        title.setAlignment(Qt.AlignCenter)
        lay.addWidget(title)

        tip = self._reg_tr(QLabel(""), "点击下方按钮，启动器将自动打开浏览器完成微软授权。\n不会读取、不会保存你的微软密码。")
        tip.setWordWrap(True)
        tip.setObjectName("Body")
        tip.setAlignment(Qt.AlignCenter)
        lay.addWidget(tip)

        self.ms_status = QLabel("")
        self.ms_status.setObjectName("Body")
        self.ms_status.setWordWrap(True)
        self.ms_status.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.ms_status)

        self.ms_open_btn = self._reg_tr(QPushButton("重新打开登录网页"), "重新打开登录网页")
        self.ms_open_btn.setObjectName("SmallButton")
        self.ms_open_btn.setEnabled(False)
        self.ms_open_btn.clicked.connect(self._ms_open_login_page)
        lay.addWidget(self.ms_open_btn)

        # 应用 ID（可选）：留空使用内置授权 ID；高级用户可填自己注册的 Azure 应用
        cid_row = QHBoxLayout()
        cid_label = QLabel("应用 ID：")
        cid_label.setObjectName("Caption")
        cid_row.addWidget(cid_label)
        self.ms_cid_edit = QLineEdit()
        self.ms_cid_edit.setPlaceholderText("留空 = 使用 MyLauncher 内置授权 ID")
        self.ms_cid_edit.setText(read_json("config.json").get("ms_client_id", ""))
        cid_row.addWidget(self.ms_cid_edit, 1)
        reg_btn = QPushButton("注册教程", clicked=self._show_ms_registration_help)
        reg_btn.setObjectName("SmallButton")
        cid_row.addWidget(reg_btn)
        lay.addLayout(cid_row)
        cid_hint = QLabel("想用自己的登录？在 Azure 注册一个应用，把它的 Client ID 填到这里即可（默认内置 ID 已获官方批准，可直接用）。")
        cid_hint.setObjectName("Caption")
        cid_hint.setWordWrap(True)
        lay.addWidget(cid_hint)

        start_btn = self._reg_tr(QPushButton("🌐 Web 登录"), "🌐 Web 登录")
        start_btn.setObjectName("Primary")
        start_btn.setMinimumHeight(44)
        lay.addWidget(start_btn)

        close_btn = self._reg_tr(QPushButton("关闭"), "关闭")
        close_btn.setObjectName("SmallButton")
        close_btn.clicked.connect(dialog.reject)
        lay.addWidget(close_btn, 0, Qt.AlignHCenter)

        self._ms_login_uri = ""
        self._ms_login_code = ""

        def on_done(success, message):
            self.ms_status.setText(message)
            self.ms_open_btn.setEnabled(False)
            if success:
                cfg = read_json("config.json")
                cfg["account"] = self.ms_thread.result
                cfg["ms_client_id"] = self.ms_thread.used_client_id or MS_CLIENT_ID
                write_json("config.json", cfg)
                if hasattr(self, "home_page"):
                    self.home_page._update_account_display()
                QMessageBox.information(self, tr("登录成功", self._language), message)
                dialog.accept()
            else:
                start_btn.setEnabled(True)
                QMessageBox.critical(self, tr("登录失败", self._language), message)

        def on_device_ready(uri, code):
            self._ms_login_uri = uri
            self._ms_login_code = code
            self.ms_status.setText(
                f"请在浏览器中输入代码：{code}\n（已复制到剪贴板，网页已自动打开）"
            )
            self.ms_open_btn.setEnabled(True)
            webbrowser.open(uri)
            QGuiApplication.clipboard().setText(code)

        def on_start():
            typed = self.ms_cid_edit.text().strip() if hasattr(self, "ms_cid_edit") else ""
            cid = resolve_client_id(typed or read_json("config.json").get("ms_client_id") or "")
            cfg = read_json("config.json")
            cfg["ms_client_id"] = cid
            write_json("config.json", cfg)
            start_btn.setEnabled(False)
            self.ms_status.setText("正在申请设备码...")
            self.ms_thread = MicrosoftLoginThread(client_id=cid)
            self.ms_thread.status.connect(self.ms_status.setText)
            self.ms_thread.device_code_ready.connect(on_device_ready)
            self.ms_thread.finished.connect(on_done)
            self.ms_thread.start()

        start_btn.clicked.connect(on_start)
        dialog.finished.connect(
            lambda _: self.ms_thread.cancel()
            if hasattr(self, "ms_thread") and self.ms_thread.isRunning()
            else None
        )
        dialog.exec()
    def _show_ms_registration_help(self):
        """微软应用注册教程（只读帮助，不联网、不收集任何信息）。"""
        QMessageBox.information(
            self,
            "注册你自己的微软应用（免费，约 5 分钟）",
            "每个启动器的 Client ID 都是各项目自己注册的，"
            "没有可公用的内置 ID。请注册你自己的应用：\n\n"
            "1. 打开 https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps\n"
            "   （用你的微软账号登录，无需付费）\n"
            "2. 点击“新注册”：名称随意；受支持的账户类型选“个人 Microsoft 账户”。\n"
            "3. 左侧“身份验证”→ 勾选“允许公共客户端流”并保存。\n"
            "   （设备码流不需要配置重定向 URI）\n"
            "4. 左侧“概述”中复制“应用程序(客户端) ID”，"
            "粘贴到启动器的“应用 ID”里。\n"
            "5. 不需要创建任何密钥/机密，也绝不能把机密放进启动器。\n\n"
            "登录账号必须是已经购买 Minecraft Java 版的个人微软账户。",
        )

    def _update_ms_cid_warning(self):
        """当用户填入已停用的旧 ID 时给出醒目提示。"""
        text = self.ms_client_edit.text().strip() if hasattr(self, "ms_client_edit") else ""
        if text.lower() == "00000000402b5328":
            self.ms_cid_warn.setText(
                "⚠ 00000000402b5328 是旧版 Minecraft 官方 ID，已被微软停用"
                "（实测返回 AADSTS700016：应用在消费者目录中不存在）。\n"
                "请点击“注册教程”注册你自己的应用 ID。"
            )
        else:
            self.ms_cid_warn.setText("")

    def _ms_test_client_id(self, btn):
        """实时测试 Client ID 是否被微软接受（只申请设备码，无副作用）。"""
        from ms_auth import MicrosoftAuthenticator

        cid = self.ms_client_edit.text().strip()
        btn.setEnabled(False)
        self.ms_status.setText("正在测试应用 ID...")

        class _TestThread(QThread):
            done = Signal(bool, str)

            def run(self):
                try:
                    auth = MicrosoftAuthenticator(
                        config_path="config.json", client_id=cid
                    )
                    self.done.emit(*auth.test_client_id())
                except Exception as e:
                    self.done.emit(False, str(e))

        self._ms_test_thread = _TestThread()
        self._ms_test_thread.done.connect(
            lambda ok, msg: (btn.setEnabled(True), self.ms_status.setText(msg))
        )
        self._ms_test_thread.start()

    def _ms_open_login_page(self):
        """重新打开登录网页并再次复制代码（浏览器可能被拦截时使用）。"""
        if self._ms_login_uri:
            webbrowser.open(self._ms_login_uri)
        if self._ms_login_code:
            QGuiApplication.clipboard().setText(self._ms_login_code)

    def _ms_network_check(self, btn):
        """后台探测微软认证链各阶段服务器连通性，不阻塞 UI。"""
        class _NetCheckThread(QThread):
            done = Signal(list)

            def run(self):
                try:
                    from ms_auth import MicrosoftAuthenticator
                    auth = MicrosoftAuthenticator(config_path="config.json")
                    self.done.emit(auth.check_network())
                except Exception:
                    self.done.emit([])

        self._ms_check_btn = btn
        btn.setEnabled(False)
        self.ms_status.setText("正在探测各阶段服务器连通性...")
        self._net_thread = _NetCheckThread()
        self._net_thread.done.connect(self._ms_network_result)
        self._net_thread.start()

    def _ms_network_result(self, results):
        if hasattr(self, "_ms_check_btn"):
            self._ms_check_btn.setEnabled(True)
        if not results:
            self.ms_status.setText("网络自检失败，请检查网络或代理后重试。")
            return
        lines = [
            f"{'✅' if ok else '❌'} {name}：{detail}"
            for name, ok, detail in results
        ]
        self.ms_status.setText("网络自检结果：\n" + "\n".join(lines))

    def browse_java(self):
        f, _ = QFileDialog.getOpenFileName(self, "选择Java", "", "*.exe")
        if f:
            self.java_edit.setText(f)

    def on_mem_slider_changed(self, value):
        self.mem_label.setText(f"{value} MB")

    def _auto_memory_mb(self):
        """按系统物理内存的 25% 自动计算分配（最小 1GB，最大 16GB）。"""
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            m = _MEMORYSTATUSEX()
            m.dwLength = ctypes.sizeof(m)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            total_mb = m.ullTotalPhys // (1024 * 1024)
        except Exception:
            total_mb = 8192
        auto = int(round(total_mb * 0.25 / 256.0) * 256)
        return max(1024, min(auto, 16384))

    def _optimized_memory_mb(self):
        """内存优化推荐值：可用内存的 60%，但不超过总内存的 50%，上限 8GB。
        保证游戏流畅、又不把系统内存吃满（最小 2GB）。"""
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            m = _MEMORYSTATUSEX()
            m.dwLength = ctypes.sizeof(m)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            total_mb = m.ullTotalPhys // (1024 * 1024)
            avail_mb = m.ullAvailPhys // (1024 * 1024)
        except Exception:
            total_mb = avail_mb = 8192
        best = int(min(avail_mb * 0.6, total_mb * 0.5) / 256.0) * 256
        return max(2048, min(best, 8192))

    def get_mem_mb(self):
        """实际使用的内存：内存优化 > 自动分配 > 滑块/配置值。"""
        if getattr(self, "_memory_optimize", False):
            return self._optimized_memory_mb()
        if hasattr(self, "mem_auto_check") and self.mem_auto_check.isChecked():
            return self._auto_memory_mb()
        if hasattr(self, "mem_slider"):
            return self.mem_slider.value()
        cfg = read_json("config.json")
        if cfg.get("memory_auto"):
            return self._auto_memory_mb()
        return int(cfg.get("memory", 2048) or 2048)

    def _on_mem_auto_toggled(self, checked):
        auto = self._auto_memory_mb()
        if checked:
            self.mem_slider.setValue(auto)
            self.mem_slider.setEnabled(False)
            self.mem_label.setText(f"{auto} MB（自动）")
        else:
            self.mem_slider.setEnabled(True)
            self.mem_label.setText(f"{self.mem_slider.value()} MB")

    def browse_game_root(self):
        d = QFileDialog.getExistingDirectory(self, "选择游戏安装目录")
        if d:
            self.game_root_edit.setText(d)

    def move_game_root(self):
        """把当前所有实例移动到新的游戏安装目录。"""
        new_root = QFileDialog.getExistingDirectory(
            self, "选择新的游戏安装目录（所有实例将移动到这里）"
        )
        if not new_root:
            return
        new_root = Path(new_root).resolve()
        old_root = get_instances_dir().resolve()
        if new_root == old_root:
            QMessageBox.information(self, "提示", "目标目录与当前目录相同")
            return
        if old_root in new_root.parents:
            QMessageBox.warning(self, "错误", "新目录不能位于当前游戏目录内部")
            return

        instances = self.instance_manager.list_instances()
        if not instances:
            QMessageBox.information(self, "提示", "当前没有实例可移动")
            return

        reply = QMessageBox.question(
            self,
            "确认移动",
            f"将把 {len(instances)} 个实例从：\n{old_root}\n\n"
            f"移动到：\n{new_root}\n\n确定继续吗？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        try:
            new_root.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"无法创建目标目录: {e}")
            return

        moved, errors = [], []
        for inst in instances:
            dst = new_root / inst
            if dst.exists():
                errors.append(f"{inst}（目标已存在）")
                continue
            try:
                shutil.move(str(old_root / inst), str(dst))
                moved.append(inst)
            except Exception as e:
                errors.append(f"{inst}: {e}")

        if moved:
            config = read_json("config.json")
            config["game_root"] = str(new_root)
            write_json("config.json", config)
            self.game_root_edit.setText(str(new_root))
            self.refresh_instance_list()
            self.switch_instance(self.current_instance)
            if hasattr(self, "home_page"):
                self.home_page.update_info()

        msg = f"成功移动 {len(moved)} 个实例"
        if errors:
            msg += f"\n失败 {len(errors)} 个：{'；'.join(errors[:5])}"
        QMessageBox.information(self, "完成", msg)

    def delete_current_instance_all(self):
        """彻底删除当前实例：所有版本、模组、光影、材质包、存档、设置。"""
        inst = self.current_instance
        inst_dir = get_instance_dir(inst)
        reply = QMessageBox.question(
            self,
            "彻底删除",
            f"将彻底删除实例 {inst} 的全部数据：\n{inst_dir}\n\n"
            "包括所有游戏版本、模组、光影、材质包、存档和设置，"
            "删除后无法恢复！\n\n确定继续吗？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        reply2 = QMessageBox.question(
            self, "再次确认", "真的要彻底删除吗？此操作不可撤销。",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply2 != QMessageBox.Yes:
            return

        self.instance_manager.delete_instance(inst)
        instances = self.instance_manager.list_instances()
        if instances:
            self.current_instance = instances[0]
        else:
            self.instance_manager.create_instance("default")
            self.current_instance = "default"
        self.switch_instance(self.current_instance)
        if hasattr(self, "home_page"):
            self.home_page.update_info()
        QMessageBox.information(self, "完成", f"实例 {inst} 已彻底删除")

    def _reg_ph(self, widget, key):
        if widget is not None:
            self._tr_placeholders[widget] = key
        return widget

    def _auto_save_settings(self, *_):
        """静默保存设置（不弹提示）。"""
        try:
            config = read_json("config.json")
            config.update({
                "default_instance": self.current_instance,
                "java_path": self.java_edit.text() if hasattr(self, "java_edit") else "",
                "memory": self.mem_slider.value() if hasattr(self, "mem_slider") else 2048,
                "memory_auto": self.mem_auto_check.isChecked() if hasattr(self, "mem_auto_check") else False,
                "download_source": self.download_source(),
                "theme": self._theme_name,
                "game_root": self.game_root_edit.text().strip() if hasattr(self, "game_root_edit") else "",
                "version_isolation": self.isolation_check.isChecked() if hasattr(self, "isolation_check") else True,
                "download_threads": self.threads_spin.value() if hasattr(self, "threads_spin") else 32,
                "language": self._language,
            })
            write_json("config.json", config)
        except Exception:
            pass

    def _schedule_auto_save(self, *_):
        """滑块等高频控件防抖自动保存。"""
        if getattr(self, "_save_timer", None) is None:
            self._save_timer = QTimer(self)
            self._save_timer.setSingleShot(True)
            self._save_timer.setInterval(400)
            self._save_timer.timeout.connect(self._auto_save_settings)
        self._save_timer.start()

    def save_settings(self):
        config = read_json("config.json")
        config.update({
            "default_instance": self.current_instance,
            "java_path": self.java_edit.text(),
            "memory": self.mem_slider.value(),
            "memory_auto": self.mem_auto_check.isChecked()
            if hasattr(self, "mem_auto_check") else False,
            "download_source": self.download_source(),
            "theme": self._theme_name,
            "game_root": self.game_root_edit.text().strip(),
            "version_isolation": self.isolation_check.isChecked(),
            "download_threads": self.threads_spin.value(),
            "language": self._language,
            "frosted": getattr(self, "_frosted_level", 55),
            "memory_optimize": bool(getattr(self, "_memory_optimize", False)),
        })
        write_json("config.json", config)
        QMessageBox.information(self, tr("成功", self._language), tr("设置已保存", self._language))

    def _reg_tr(self, widget, key):
        """注册一个需要随语言切换更新文本的控件。"""
        if widget is not None:
            self._tr_map[widget] = key
        return widget

    def apply_language(self):
        """按当前语言刷新所有已注册文本与侧边栏。"""
        from i18n import tr
        for w, key in list(self._tr_map.items()):
            try:
                w.setText(tr(key, self._language))
            except Exception:
                pass
        if hasattr(self, "home_page"):
            self.home_page.apply_language()
        if hasattr(self, "loader_sections"):
            for sec in self.loader_sections.values():
                sec.apply_language()
        if hasattr(self, "sidebar"):
            cur = self.sidebar.currentRow()
            self._rebuild_sidebar(cur if cur >= 0 else None)
        if hasattr(self, "threads_spin"):
            self.threads_spin.setSuffix(tr(" 线程", self._language))
        if hasattr(self, "source_combo"):
            _data = self.source_combo.currentData()
            self.source_combo.blockSignals(True)
            self.source_combo.clear()
            for _txt, _val in (("自动（镜像优先，失败回退官方）", "auto"),
                              ("官方源（Mojang）", "official"),
                              ("BMCLAPI 镜像（国内加速）", "bmclapi")):
                self.source_combo.addItem(tr(_txt, self._language), _val)
            _idx = self.source_combo.findData(_data)
            self.source_combo.setCurrentIndex(_idx if _idx >= 0 else 0)
            self.source_combo.blockSignals(False)
        for _w, _key in getattr(self, "_tr_placeholders", {}).items():
            try:
                _w.setPlaceholderText(tr(_key, self._language))
            except Exception:
                pass
        if hasattr(self, "language_combo"):
            idx = self.language_combo.findData(self._language)
            if idx >= 0:
                self.language_combo.blockSignals(True)
                self.language_combo.setCurrentIndex(idx)
                self.language_combo.blockSignals(False)

    def _on_language_changed(self, _index):
        if hasattr(self, "language_combo"):
            lang = self.language_combo.currentData() or "zh_CN"
            self._language = lang
            self.apply_language()
            cfg = read_json("config.json")
            cfg["language"] = lang
            write_json("config.json", cfg)

    def _page_frame(self, title_key, subtitle=None):
        """统一的非首页页面外壳：标题 + 可选副标题 + 内容布局。"""
        tab = QWidget()
        v = QVBoxLayout(tab)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(16)
        title = self._reg_tr(QLabel(title_key), title_key)
        title.setObjectName("Heading")
        v.addWidget(title)
        if subtitle:
            sub = QLabel(subtitle)
            sub.setObjectName("PageSubtitle")
            sub.setObjectName("Caption")
            v.addWidget(sub)
        return tab, v

    def closeEvent(self, event):
        try:
            QSettings("MyLauncher", "LauncherWindow").setValue(
                "geometry", self.saveGeometry()
            )
        except Exception:
            pass
        for thread in list(self.resource_loader_threads):
            if thread.isRunning():
                thread.quit()
                if not thread.wait(1500):
                    thread.terminate()
                    thread.wait(1000)
        for attr in ("download_thread", "install_thread", "java_thread", "version_loader_thread",
                     "_cape_fetch", "_cape_activate", "_skin_thread"):
            thread = getattr(self, attr, None)
            if thread and thread.isRunning():
                thread.quit()
                if not thread.wait(1500):
                    thread.terminate()
                    thread.wait(1000)
        if getattr(self, "_loader_versions_thread", None) and self._loader_versions_thread.isRunning():
            self._loader_versions_thread.terminate()
            self._loader_versions_thread.wait(1000)
        logger.info("启动器已关闭")
        event.accept()