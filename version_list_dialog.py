# -*- coding: utf-8 -*-
"""Modrinth 项目版本选择对话框（修复 API 地址，异步加载，支持镜像回退）"""

import json
import time

import requests
from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from logger_utils import setup_logger

logger = setup_logger()

MODRINTH_API = "https://api.modrinth.com"
MODRINTH_MIRROR = "https://mod.mcimirror.top/modrinth"
HEADERS = {"User-Agent": "MyLauncher/2.0"}


class VersionFetchThread(QThread):
    """获取项目版本列表（官方 API 失败自动切换 MCIM 镜像）。"""

    result_signal = Signal(list)
    error_signal = Signal(str)

    def __init__(self, project_id):
        super().__init__()
        self.project_id = project_id

    def run(self):
        last = None
        for base in (MODRINTH_API, MODRINTH_MIRROR):
            try:
                resp = requests.get(
                    f"{base}/v2/project/{self.project_id}/version",
                    headers=HEADERS,
                    timeout=20,
                )
                resp.raise_for_status()
                versions = resp.json()
                versions.sort(key=lambda v: v.get("date_published", ""), reverse=True)
                self.result_signal.emit(versions)
                return
            except Exception as e:
                last = e
        self.error_signal.emit(str(last))


class VersionRowWidget(QWidget):
    def __init__(self, version_data, download_cb, parent=None):
        super().__init__(parent)
        self.version_data = version_data
        self.download_cb = download_cb

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(12)

        info = QVBoxLayout()
        info.setSpacing(3)
        name = version_data.get("name") or version_data.get("version_number") or "未知"
        name_label = QLabel(name)
        name_label.setObjectName("Heading")
        name_label.setMinimumWidth(160)
        info.addWidget(name_label)

        parts = []
        loaders = version_data.get("loaders") or []
        game_versions = version_data.get("game_versions") or []
        if loaders:
            parts.append("加载器: " + " / ".join(loaders[:3]))
        if game_versions:
            parts.append("MC: " + " / ".join(game_versions[:4]))
        date = (version_data.get("date_published") or "")[:10]
        if date:
            parts.append("日期: " + date)
        meta = QLabel("   ·   ".join(parts))
        meta.setObjectName("Caption")
        meta.setWordWrap(True)
        info.addWidget(meta)
        layout.addLayout(info, 1)

        files = version_data.get("files") or []
        size = self._format_size(files[0]["size"]) if files else "?"
        size_label = QLabel(size)
        size_label.setObjectName("Caption")
        size_label.setMinimumWidth(70)
        layout.addWidget(size_label)

        btn = QPushButton("⬇ 下载")
        btn.setObjectName("dlBtn")
        btn.setObjectName("SmallButton")
        btn.clicked.connect(lambda: self.download_cb(self.version_data))
        layout.addWidget(btn)

    @staticmethod
    def _format_size(size):
        try:
            size = int(size)
        except Exception:
            return "?"
        if size >= 1024 ** 3:
            return f"{size / 1024 ** 3:.2f} GB"
        if size >= 1024 ** 2:
            return f"{size / 1024 ** 2:.1f} MB"
        return f"{size / 1024:.0f} KB"


class VersionListDialog(QDialog):
    """显示某个项目的所有可用版本，让用户选择下载。"""

    def __init__(self, project_id, project_type, mc_version, download_callback, parent=None):
        super().__init__(parent)
        self.project_id = project_id
        self.project_type = project_type
        self.mc_version = mc_version
        self.download_callback = download_callback
        self.versions_data = []
        self._thread = None

        self.setWindowTitle(f"选择版本 - {project_type}")
        self.resize(720, 540)
        self.setMinimumSize(620, 420)
        self.setup_ui()
        self.load_versions()

    def setup_ui(self):
        self.setStyleSheet("""
            QDialog {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #252530, stop:1 #1a1a24);
            }
            QLabel { color: #ffffff; }
            QListWidget {
                background: rgba(255,255,255,0.05);
                color: #fff;
                border: 1px solid rgba(255,255,255,0.08);
                border-radius: 6px;
            }
            QListWidget::item {
                padding: 6px;
                border-bottom: 1px solid rgba(255,255,255,0.05);
            }
            QListWidget::item:selected { background: rgba(100, 180, 255, 0.2); }
            QComboBox {
                background: rgba(255,255,255,0.06);
                color: #fff;
                border: 1px solid rgba(255,255,255,0.08);
                border-radius: 6px;
                padding: 6px 10px;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        self.status_label = QLabel("⏳ 加载版本列表...")
        self.status_label.setStyleSheet("color: rgba(255,255,255,0.7); padding: 6px;")
        layout.addWidget(self.status_label)

        self.filter_combo = QComboBox()
        self.filter_combo.addItem("全部版本", "")
        if self.mc_version:
            self.filter_combo.addItem(f"仅支持 {self.mc_version}", self.mc_version)
        self.filter_combo.currentIndexChanged.connect(self.apply_filter)
        layout.addWidget(self.filter_combo)

        self.list_widget = QListWidget()
        self.list_widget.itemDoubleClicked.connect(self.download_selected)
        layout.addWidget(self.list_widget, 1)

        self.btn_download = QPushButton("📥 下载选中的版本")
        self.btn_download.setEnabled(False)
        self.btn_download.clicked.connect(self.download_selected)
        layout.addWidget(self.btn_download)

    def load_versions(self):
        self._thread = VersionFetchThread(self.project_id)
        self._thread.result_signal.connect(self.on_versions_loaded)
        self._thread.error_signal.connect(self.on_versions_error)
        self._thread.start()

    def on_versions_loaded(self, versions):
        self.versions_data = versions
        if not versions:
            self.status_label.setText("😅 该项目没有可用版本")
            return
        self.status_label.setText(f"✅ 共 {len(versions)} 个版本，双击或点按钮下载")
        self.btn_download.setEnabled(True)
        self.apply_filter()

    def on_versions_error(self, err):
        self.status_label.setText(f"❌ 获取版本失败: {err}")
        logger.error("获取版本列表失败: %s", err)

    def apply_filter(self):
        self.list_widget.clear()
        filter_version = self.filter_combo.currentData() or ""
        count = 0
        for version in self.versions_data:
            game_versions = version.get("game_versions", [])
            if filter_version and filter_version not in game_versions:
                continue
            item = QListWidgetItem()
            row = VersionRowWidget(version, self._start_download)
            item.setSizeHint(row.sizeHint())
            if filter_version and filter_version in game_versions:
                item.setForeground(QColor(144, 238, 144))
            self.list_widget.addItem(item)
            self.list_widget.setItemWidget(item, row)
            count += 1
        if not count:
            self.status_label.setText("⚠️ 没有符合当前筛选条件的版本")

    def _start_download(self, version_data):
        self.download_selected_for(version_data)

    def download_selected(self):
        current = self.list_widget.currentItem()
        if not current:
            QMessageBox.warning(self, "提示", "请先选择一个版本")
            return
        widget = self.list_widget.itemWidget(current)
        if widget:
            self.download_selected_for(widget.version_data)

    def download_selected_for(self, version_data):
        files = version_data.get("files", [])
        jar_file = None
        for f in files:
            if f.get("primary", False) or f.get("file_type") == "required":
                jar_file = f
                break
        if not jar_file and files:
            jar_file = files[0]
        if not jar_file:
            QMessageBox.warning(self, "错误", "该版本没有可下载的文件")
            return

        download_url = jar_file.get("url")
        filename = jar_file.get("filename")
        if not download_url:
            QMessageBox.warning(self, "错误", "无法获取下载链接")
            return

        reply = QMessageBox.question(
            self, "确认下载", f"确定下载 {filename} 吗？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        try:
            if self.download_callback:
                self.download_callback(download_url, filename)
            self.accept()
        except Exception as e:
            QMessageBox.critical(self, "错误", str(e))

    def closeEvent(self, event):
        if self._thread and self._thread.isRunning():
            self._thread.quit()
            self._thread.wait(1500)
        event.accept()
