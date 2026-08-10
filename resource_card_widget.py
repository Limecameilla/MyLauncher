# -*- coding: utf-8 -*-
"""通用资源卡片：Mod / 光影 / 材质包 / 整合包"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from icon_loader import IconLoader
import pcl_style


class ResourceCardWidget(QWidget):
    download_clicked = Signal(str, str)  # (project_id, project_type)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.project_data = None
        self.loader = None
        self.setObjectName("ResourceCard")
        self.setup_ui()

    def setup_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(12)

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(40, 40)
        self.icon_label.setAlignment(Qt.AlignCenter)
        self.icon_label.setStyleSheet("""
            border: 1px solid rgba(128,128,128,0.25);
            border-radius: 10px;
            background: rgba(128,128,128,0.14);
            font-size: 22px;
        """)
        self.icon_label.setText("📦")
        layout.addWidget(self.icon_label)

        info_widget = QWidget()
        info_layout = QVBoxLayout(info_widget)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(4)

        self.name_label = QLabel()
        self.name_label.setObjectName("Heading")
        info_layout.addWidget(self.name_label)

        self.author_label = QLabel()
        self.author_label.setObjectName("Body")
        info_layout.addWidget(self.author_label)

        self.desc_label = QLabel()
        self.desc_label.setObjectName("Body")
        self.desc_label.setWordWrap(True)
        info_layout.addWidget(self.desc_label)

        self.downloads_label = QLabel()
        self.downloads_label.setObjectName("Caption")
        info_layout.addWidget(self.downloads_label)

        layout.addWidget(info_widget, stretch=1)

        self.download_btn = QPushButton("📥 选择版本")
        self.download_btn.setFixedSize(80, 28)
        # 样式跟随全局主题（强调色自动适配深/浅色）
        self.download_btn.setObjectName("SmallButton")
        self.download_btn.clicked.connect(self.on_download_clicked)
        layout.addWidget(self.download_btn)
        # 磨砂小卡片：悬停上浮 + 按压反馈
        pcl_style.make_hover(self, lift=2)

    def set_data(self, data):
        self.project_data = data
        self.name_label.setText(data.get("title", "未知资源"))
        self.author_label.setText(f"👤 {data.get('author', '未知作者')}")
        desc = data.get("description", "")
        if len(desc) > 100:
            desc = desc[:100] + "..."
        self.desc_label.setText(desc)
        downloads = data.get("downloads", 0)
        if downloads >= 1000000:
            dl_text = f"⬇️ {downloads / 1000000:.1f}M"
        elif downloads >= 1000:
            dl_text = f"⬇️ {downloads / 1000:.1f}K"
        else:
            dl_text = f"⬇️ {downloads}"
        self.downloads_label.setText(dl_text)

        icon_url = data.get("icon_url")
        if icon_url:
            self.load_icon(icon_url)

    def load_icon(self, url):
        key = str(self.project_data.get("project_id", "")) if self.project_data else ""
        self.loader = IconLoader(url, key)
        self.loader.loaded.connect(self.set_icon)
        self.loader.start()

    def set_icon(self, key, data):
        if self.project_data and key != str(self.project_data.get("project_id", "")):
            return
        pixmap = QPixmap()
        if pixmap.loadFromData(data):
            scaled = pixmap.scaled(40, 40, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.icon_label.setPixmap(scaled)
            self.icon_label.setText("")

    def on_download_clicked(self):
        if self.project_data:
            self.download_clicked.emit(
                self.project_data["project_id"],
                self.project_data.get("project_type", "mod"),
            )
