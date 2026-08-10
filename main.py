# -*- coding: utf-8 -*-
"""Minecraft Launcher 入口"""

import logging
import os
import sys
import traceback

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QMessageBox

from launcher_window import LauncherWindow
from logger_utils import setup_logger
import pcl_style


def _load_dotenv_if_present():
    """极简 .env 加载：项目目录下若有 .env，把 KEY=VALUE 写入环境变量（不覆盖已存在的）。"""
    try:
        env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
        if os.path.isfile(env_file):
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
    except Exception:
        pass


_load_dotenv_if_present()

# PyInstaller 窗口模式（console=False）下 stdout/stderr 为 None，
# 直接 print 会崩溃；统一替换为 null 流，保证 print / logging 在任何环境都安全。
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _safe_print(*args, **kwargs):
    """打印时对编码/空流免疫，任何环境都不会因 print 崩溃。"""
    try:
        print(*args, **kwargs)
    except Exception:
        pass


logger = setup_logger()


def handle_exception(exc_type, exc_value, exc_tb):
    """未捕获异常时弹出提示框并记录日志，而不是静默崩溃。"""
    text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    logger.error("未捕获异常:\n%s", text)
    try:
        QMessageBox.critical(None, "程序出错了", f"发生错误：\n{exc_value}\n\n详细信息已写入 logs 目录。")
    except Exception:
        pass


if __name__ == "__main__":
    _safe_print("🚀 正在启动 Minecraft Launcher...")
    sys.excepthook = handle_exception

    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(30, 30, 40))
    palette.setColor(QPalette.WindowText, Qt.white)
    palette.setColor(QPalette.Base, QColor(20, 20, 30))
    palette.setColor(QPalette.AlternateBase, QColor(40, 40, 50))
    palette.setColor(QPalette.Text, Qt.white)
    palette.setColor(QPalette.Button, QColor(50, 50, 65))
    palette.setColor(QPalette.ButtonText, Qt.white)
    palette.setColor(QPalette.Highlight, QColor(70, 130, 200))
    palette.setColor(QPalette.HighlightedText, Qt.white)
    app.setPalette(palette)

    window = LauncherWindow()
    window.show()
    window.raise_()
    window.activateWindow()
    # PCL 风格启动淡入
    QTimer.singleShot(30, lambda: pcl_style.Aa.fade_in(window.centralWidget(), dy=16))

    # 测试钩子：设置 MYLAUNCHER_AUTOCLOSE_MS 后自动关闭窗口（不影响正常使用）
    try:
        _auto_close = int(os.environ.get("MYLAUNCHER_AUTOCLOSE_MS", "0") or 0)
        if _auto_close > 0:
            _test_page = os.environ.get("MYLAUNCHER_TEST_PAGE", "")
            if _test_page:
                def _visit_page():
                    try:
                        for _i in range(window.sidebar.count()):
                            if _test_page in window.sidebar.item(_i).text():
                                window.sidebar.setCurrentRow(_i)
                                break
                    except Exception:
                        pass
                QTimer.singleShot(max(1000, _auto_close - 2500), _visit_page)
            QTimer.singleShot(_auto_close, window.close)
    except Exception:
        pass

    _safe_print("✅ 启动器已显示，进入主循环...")

    # 调试钩子：MYLAUNCHER_TEST_CAPE=1 时自动打开披风窗口并截图用（不影响正常使用）
    if os.environ.get("MYLAUNCHER_TEST_CAPE"):
        def _test_cape():
            try:
                window._ensure_page(10)
                window.sidebar.setCurrentRow(10)
                window._pick_cape()
            except Exception:
                pass
        QTimer.singleShot(2500, _test_cape)
    exit_code = app.exec()
    # PySide6-Essentials 6.11 在 Python 解释器退出阶段会触发 Qt6Core 崩溃
    # （完整版 PySide6 无此问题）。此时窗口已关闭、配置已保存，
    # 直接结束进程，跳过 PySide6 的退出清理即可。
    try:
        window.close()
    except Exception:
        pass
    os._exit(exit_code)
