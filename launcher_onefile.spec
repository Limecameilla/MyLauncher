# -*- mode: python ; coding: utf-8 -*-
"""MyLauncher 打包配置（onefile 交付版，已裁剪 PySide6 体积）。

构建：在项目目录执行  pyinstaller launcher_onefile.spec
输出：dist/MinecraftLauncher.exe

裁剪说明：应用只用 QtCore/QtGui/QtWidgets（raster 渲染），
因此去掉 QML/Quick/Network/OpenGL/Svg/DBus/Test/3D 等未用模块、
opengl32sw.dll、多余插件与多语言翻译，显著减小 exe 体积。
"""

import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

project_dir = os.path.abspath(SPECPATH)

datas = [
    (os.path.join(project_dir, "assets", "grass.png"), "assets"),
    (os.path.join(project_dir, "launcher.ico"), "assets"),
]
datas += collect_data_files("minecraft_launcher_lib")

# 打包加载器图片（Forge / NeoForge / Fabric / Quilt 自定义图标）
_loaders_dir = os.path.join(project_dir, "assets", "loaders")
if os.path.isdir(_loaders_dir):
    for _f in os.listdir(_loaders_dir):
        datas.append((os.path.join(_loaders_dir, _f), os.path.join("assets", "loaders")))

hiddenimports = []
hiddenimports += collect_submodules("minecraft_launcher_lib")

excludes = [
    "PIL",
    "PyQt5",
    "msal",
    "tkinter",
    "matplotlib",
    "numpy",
    "pandas",
    "pytest",
    "setuptools",
    "pip",
    # 未使用的 PySide6 模块
    "PySide6.QtNetwork", "PySide6.QtOpenGL", "PySide6.QtOpenGLWidgets",
    "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuickWidgets",
    "PySide6.QtQuickControls2", "PySide6.QtQuickTest", "PySide6.QtQuick3D",
    "PySide6.QtSql", "PySide6.QtSvg", "PySide6.QtSvgWidgets",
    "PySide6.QtTest", "PySide6.QtUiTools", "PySide6.QtXml", "PySide6.QtDBus",
    "PySide6.QtDesigner", "PySide6.QtHelp", "PySide6.QtPrintSupport",
    "PySide6.QtConcurrent", "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets",
    "PySide6.QtPdf", "PySide6.QtPdfWidgets", "PySide6.QtWebSockets",
    "PySide6.QtWebChannel", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
    "PySide6.Qt3DCore", "PySide6.Qt3DRender", "PySide6.QtCharts",
    "PySide6.QtDataVisualization", "PySide6.QtBluetooth", "PySide6.QtNfc",
    "PySide6.QtPositioning", "PySide6.QtSensors", "PySide6.QtSerialPort",
    "PySide6.QtTextToSpeech", "PySide6.QtRemoteObjects", "PySide6.QtScxml",
    "PySide6.QtStateMachine", "PySide6.QtVirtualKeyboard",
]

_KEEP_QT_DLL_PREFIXES = ("qt6core", "qt6gui", "qt6widgets", "qt6network")


def _keep_binary(entry):
    dest = entry[0]
    name = os.path.basename(dest.replace("\\", "/"))
    low = name.lower()
    if low == "opengl32sw.dll":
        return False
    if low.startswith("qt6") and not low.startswith(_KEEP_QT_DLL_PREFIXES):
        return False
    if low.endswith(".pyd"):
        if low.startswith("qt") and not low.startswith(("qtcore", "qtgui", "qtwidgets", "qtnetwork", "shiboken")):
            return False
        if low in ("pyside6qml.abi3.dll",):
            return False
    if low == "pyside6qml.abi3.dll":
        return False
    return True


_KEEP_IMAGEFORMATS = ("qjpeg.dll", "qico.dll", "qwebp.dll", "qgif.dll", "qsvg.dll")
_KEEP_PLATFORMS = ("qwindows.dll", "qoffscreen.dll", "qminimal.dll")
_KEEP_TRANSLATIONS = ("qtbase_zh_CN.qm", "qt_zh_CN.qm", "qt_help_zh_CN.qm")
_DROP_PLUGIN_DIRS = (
    "plugins/designer/", "plugins/generic/", "plugins/qmltooling/",
    "plugins/qmllint/", "plugins/sqldrivers/", "plugins/networkinformation/",
    "plugins/tls/", "plugins/platforminputcontexts/",
    "plugins/vectorimageformats/", "plugins/iconengines/",
)


def _keep_data(entry):
    dest = entry[0]
    low = dest.replace("\\", "/").lower()
    for d in _DROP_PLUGIN_DIRS:
        if d in low:
            return False
    if "plugins/imageformats/" in low:
        return os.path.basename(low) in _KEEP_IMAGEFORMATS
    if "plugins/platforms/" in low:
        return os.path.basename(low) in _KEEP_PLATFORMS
    if "translations/" in low:
        return os.path.basename(low) in _KEEP_TRANSLATIONS
    if "plugins/styles/" in low:
        return os.path.basename(low) == "qmodernwindowsstyle.dll"
    return True


a = Analysis(
    ["main.py"],
    pathex=[project_dir],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

a.binaries = [b for b in a.binaries if _keep_binary(b)]
a.datas = [d for d in a.datas if _keep_data(d)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="MinecraftLauncher",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    icon=os.path.join(project_dir, "launcher.ico"),
)
