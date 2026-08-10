# -*- coding: utf-8 -*-
"""统一主题系统 v2 —— 磨砂玻璃（Glassmorphism）设计。

设计要点：
  - 深色 / 浅色两套完整配色 token；
  - 卡片使用「半透明 + 顶部高光渐变 + 细边框」，配合模糊壁纸背景形成磨砂玻璃质感；
  - 所有颜色集中在本文件，改主题只需改 build_qss() 的入参；
  - prepare_wallpaper() 在启动器里对壁纸做一次快速模糊并叠加可读性遮罩，
    输出到 .cache/wallpaper_blur.png，再通过 QSS border-image 设为窗口背景。
"""

import re
from pathlib import Path

# 默认强调色（Minecraft 绿，柔和不刺眼）
ACCENT = "#3DDC84"
ACCENT_HOVER = "#5AE99B"
ACCENT_PRESSED = "#2BBF6D"
ACCENT2 = "#22C1A0"          # 主按钮渐变的另一端
ACCENT_TEXT = "#08130D"       # 强调色按钮上的文字（深色）

# 备选强调色（个性化页）
ACCENT_OPTIONS = [
    ("绿色（默认）", "#3DDC84"),
    ("蓝色", "#4D9FFF"),
    ("紫色", "#A78BFA"),
    ("橙色", "#FF9F45"),
    ("粉色", "#F472B6"),
    ("青色", "#2DD4BF"),
]

_BASE_ACCENTS = (ACCENT, ACCENT_HOVER, ACCENT_PRESSED, ACCENT2)


def _derive(accent):
    """由主强调色派生 hover / pressed / 渐变另一端。"""
    if accent and accent in _BASE_ACCENTS:
        return ACCENT_HOVER, ACCENT_PRESSED, ACCENT2
    accent = accent or ACCENT
    try:
        r, g, b = int(accent[1:3], 16), int(accent[3:5], 16), int(accent[5:7], 16)
    except Exception:
        return ACCENT_HOVER, ACCENT_PRESSED, ACCENT2
    def mix(target, k):
        return "#{:02X}{:02X}{:02X}".format(
            int(r + (target[0] - r) * k), int(g + (target[1] - g) * k), int(b + (target[2] - b) * k))
    return mix((255, 255, 255), 0.22), mix((0, 0, 0), 0.25), mix((0, 255, 180), 0.35)


def colors(theme):
    """返回当前主题的语义化颜色 token。"""
    if theme == "light":
        return {
            "window_top": "#EAF0F8", "window_mid": "#E0E7F2", "window_bottom": "#D4DCEC",
            "card_top": "rgba(255,255,255,0.82)", "card": "rgba(255,255,255,0.55)",
            "card_bottom": "rgba(255,255,255,0.42)",
            "card_hover_top": "rgba(255,255,255,0.95)", "card_hover": "rgba(255,255,255,0.72)",
            "card_border": "rgba(255,255,255,0.70)", "card_border_strong": "rgba(255,255,255,0.95)",
            "card_solid": "#FFFFFF", "card_solid_hover": "#F4F7FC",
            "glass": "rgba(255,255,255,0.55)", "glass_hover": "rgba(255,255,255,0.85)",
            "input": "rgba(255,255,255,0.60)", "input_hover": "rgba(255,255,255,0.85)",
            "text": "#17202E", "text_secondary": "rgba(23,32,46,0.72)",
            "text_disabled": "rgba(23,32,46,0.42)",
            "error": "#D64545", "warning": "#B25E09", "success": "#1E9E5A",
            "danger_bg": "rgba(214,69,69,0.12)",
            "scroll": "rgba(23,32,46,0.20)", "scroll_hover": "rgba(23,32,46,0.38)",
            "selection": "rgba(61,220,132,0.30)",
            "sidebar_bg": "rgba(255,255,255,0.45)",
            "sidebar_item_hover": "rgba(255,255,255,0.60)",
            "sidebar_item_sel": "rgba(61,220,132,0.24)",
            "shadow": "rgba(16,24,40,0.10)",
        }
    return {
        "window_top": "#1C2233", "window_mid": "#131622", "window_bottom": "#0B0D15",
        "card_top": "rgba(255,255,255,0.10)", "card": "rgba(255,255,255,0.05)",
        "card_bottom": "rgba(255,255,255,0.02)",
        "card_hover_top": "rgba(255,255,255,0.15)", "card_hover": "rgba(255,255,255,0.085)",
        "card_border": "rgba(255,255,255,0.12)", "card_border_strong": "rgba(255,255,255,0.22)",
        "card_solid": "#1A1D29", "card_solid_hover": "#222636",
        "glass": "rgba(255,255,255,0.07)", "glass_hover": "rgba(255,255,255,0.13)",
        "input": "rgba(255,255,255,0.07)", "input_hover": "rgba(255,255,255,0.11)",
        "text": "#FFFFFF", "text_secondary": "rgba(255,255,255,0.82)",
        "text_disabled": "rgba(255,255,255,0.52)",
        "error": "#FF7B7B", "warning": "#FFC46B", "success": "#5AE99B",
        "danger_bg": "rgba(255,123,123,0.14)",
        "scroll": "rgba(255,255,255,0.16)", "scroll_hover": "rgba(255,255,255,0.32)",
        "selection": "rgba(61,220,132,0.22)",
        "sidebar_bg": "rgba(255,255,255,0.045)",
        "sidebar_item_hover": "rgba(255,255,255,0.07)",
        "sidebar_item_sel": "rgba(61,220,132,0.14)",
        "shadow": "rgba(0,0,0,0.40)",
    }


def _rgba(r, g, b, a):
    return "rgba(%d,%d,%d,%g)" % (r, g, b, a)


def build_qss(theme="dark", accent=None, glass=True, frosted=False, frosted_level=50):
    """生成全局样式表。

    glass=False    : 卡片/输入框更不透明（提升可读性）；
    frosted=True   : 配合模糊壁纸背景，卡片更通透；
    frosted_level  : 0~100 磨砂强度，越大卡片越透明（背景越透出）。
    """
    c = colors(theme)
    acc_h, acc_p, acc2 = _derive(accent)
    acc = accent or ACCENT

    # 磨砂强度换算成卡片透明度
    level = max(0, min(100, int(frosted_level or 50))) / 100.0
    if theme == "dark":
        # 深色模式：白色文字 + 深色磨砂卡片
        card_a = 0.13 - 0.10 * level      # 0.13(实) -> 0.03(透)
        card_hover_a = card_a + 0.05
        glass_a = 0.10 - 0.07 * level
        input_a = 0.10 - 0.07 * level
        c["card_top"] = _rgba(255, 255, 255, card_a + 0.05)
        c["card"] = _rgba(255, 255, 255, card_a)
        c["card_bottom"] = _rgba(255, 255, 255, card_a - 0.02)
        c["card_hover"] = _rgba(255, 255, 255, card_hover_a)
        c["glass"] = _rgba(255, 255, 255, glass_a)
        c["glass_hover"] = _rgba(255, 255, 255, glass_a + 0.06)
        c["input"] = _rgba(255, 255, 255, input_a)
        c["input_hover"] = _rgba(255, 255, 255, input_a + 0.04)
        c["sidebar_bg"] = _rgba(255, 255, 255, 0.05)
    else:
        # 浅色模式：深色文字 + 白色磨砂卡片
        card_a = 0.88 - 0.46 * level      # 0.88(实) -> 0.42(透)
        card_hover_a = min(0.97, card_a + 0.10)
        glass_a = 0.70 - 0.30 * level
        input_a = 0.75 - 0.30 * level
        c["card_top"] = _rgba(255, 255, 255, min(0.97, card_a + 0.08))
        c["card"] = _rgba(255, 255, 255, card_a)
        c["card_bottom"] = _rgba(255, 255, 255, card_a - 0.06)
        c["card_hover"] = _rgba(255, 255, 255, card_hover_a)
        c["glass"] = _rgba(255, 255, 255, glass_a)
        c["glass_hover"] = _rgba(255, 255, 255, min(0.97, glass_a + 0.12))
        c["input"] = _rgba(255, 255, 255, input_a)
        c["input_hover"] = _rgba(255, 255, 255, min(0.97, input_a + 0.10))
        c["sidebar_bg"] = _rgba(255, 255, 255, 0.45)

    if not glass:
        c["card_top"], c["card"], c["card_bottom"] = c["card_solid"], c["card_solid"], c["card_solid"]
        c["card_hover"] = c["card_solid_hover"] if theme == "light" else c["card_solid"]
        c["glass"], c["glass_hover"] = c["card_solid"], c["card_hover"]
        c["input"], c["input_hover"] = c["card_solid"], c["card_solid"]
        c["sidebar_bg"] = c["card_solid"]
    elif frosted:
        # 有壁纸时，在用户设定的磨砂强度基础上额外通透一点（让模糊背景更透出）
        k = 0.65 if theme == "dark" else 0.8
        def _scale(s):
            return re.sub(r"rgba\(\d+,\d+,\d+,([0-9.]+)\)",
                          lambda m: "rgba(255,255,255,%g)" % (float(m.group(1)) * k), s)
        c["card_top"] = _scale(c["card_top"])
        c["card"] = _scale(c["card"])
        c["card_bottom"] = _scale(c["card_bottom"])
        c["card_hover"] = _scale(c["card_hover"])

    qss = f"""
QMainWindow, QDialog {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 {c['window_top']}, stop:0.5 {c['window_mid']}, stop:1 {c['window_bottom']});
}}
QWidget {{ color: {c['text']}; font-size: 13px; }}
QDialog {{ }}
QLabel {{ background: transparent; color: {c['text']}; }}
QLabel#Caption {{ color: {c['text_secondary']}; font-size: 11px; }}
QLabel#Body {{ color: {c['text_secondary']}; font-size: 13px; }}
QLabel#Title {{ font-size: 20px; font-weight: 700; }}
QLabel#Heading {{ font-size: 15px; font-weight: 600; }}
QLabel#GreetingLabel {{ font-size: 22px; font-weight: 700; }}
QLabel#InstanceNameLabel {{ font-size: 24px; font-weight: 700; }}
QLabel#CardTitle {{ font-size: 14px; font-weight: 600; }}
QLabel#PlayerNameLabel {{ font-size: 15px; font-weight: 600; }}
QLabel#BodyLabel {{ font-size: 13px; color: {c['text_secondary']}; }}
QLabel#CaptionLabel {{ font-size: 11px; color: {c['text_disabled']}; }}
QLabel#SideLogo {{ font-size: 15px; font-weight: 700; padding: 10px 4px; color: {acc}; }}

/* ---------- 磨砂玻璃卡片 ---------- */
QFrame#GlassCard, QFrame#GroupCard, QFrame#DownloadCard, QFrame#LoaderSection,
QFrame#HeroCard, QFrame#LaunchCard, QFrame#PlayerCard, QFrame#InfoCard,
QFrame#QuickEntryCard, #ResourceCard, QFrame#SectionCard, QFrame#VersionCard {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 {c['card_top']}, stop:0.35 {c['card']}, stop:1 {c['card_bottom']});
    border: 1px solid {c['card_border']};
    border-radius: 16px;
}}
QFrame#HeroCard {{ border-radius: 20px; }}
#ResourceCard {{ border-radius: 20px; }}
QFrame#GlassCard:hover, QFrame#GroupCard:hover, QFrame#DownloadCard:hover,
QFrame#LoaderSection:hover, QFrame#HeroCard:hover, QFrame#LaunchCard:hover,
QFrame#PlayerCard:hover, QFrame#InfoCard:hover, QFrame#QuickEntryCard:hover,
#ResourceCard:hover, QFrame#SectionCard:hover, QFrame#VersionCard:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 {c['card_hover_top']}, stop:0.35 {c['card_hover']}, stop:1 {c['card_hover']});
    border-color: {c['card_border_strong']};
}}

/* ---------- 按钮 ---------- */
QPushButton {{
    background: {c['glass']};
    color: {c['text']};
    border: 1px solid {c['card_border']};
    border-radius: 8px;
    padding: 6px 14px;
    font-weight: 500;
}}
QPushButton:hover {{ background: {c['glass_hover']}; border-color: {c['card_border_strong']}; }}
QPushButton:pressed {{ background: {acc_p}33; }}
QPushButton:disabled {{ color: {c['text_disabled']}; background: {c['glass']}; }}
QPushButton#Primary {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {acc}, stop:1 {acc2});
    color: {ACCENT_TEXT}; border: none; border-radius: 12px;
    font-size: 14px; font-weight: 700; padding: 11px 22px;
}}
QPushButton#Primary:hover {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {acc_h}, stop:1 {acc2}); }}
QPushButton#Primary:pressed {{ background: {acc_p}; }}
QPushButton#Primary:disabled {{ background: rgba(128,128,128,0.3); color: {c['text_disabled']}; }}
QPushButton#LaunchButton {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {acc}, stop:1 {acc2});
    color: {ACCENT_TEXT}; border: none; border-radius: 12px;
    font-size: 16px; font-weight: 700; padding: 13px 26px;
}}
QPushButton#LaunchButton:hover {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {acc_h}, stop:1 {acc2}); }}
QPushButton#LaunchButton:pressed {{ background: {acc_p}; }}
QPushButton#LaunchButton:disabled {{ background: rgba(128,128,128,0.3); color: {c['text_disabled']}; }}
QPushButton#SecondaryButton, QPushButton#SmallButton, QPushButton#QuickEntryButton {{
    background: {c['glass']}; border: 1px solid {c['card_border']}; border-radius: 8px;
    color: {c['text']}; padding: 6px 12px; font-size: 12px;
}}
QPushButton#SecondaryButton:hover, QPushButton#SmallButton:hover,
QPushButton#QuickEntryButton:hover {{ background: {c['glass_hover']}; }}
QPushButton#LinkButton {{ background: transparent; border: none; color: {acc}; }}
QPushButton#LinkButton:hover {{ color: {acc_h}; }}
QPushButton#Danger {{
    background: {c['danger_bg']}; border: 1px solid {c['error']}66; color: {c['error']};
}}
QPushButton#Danger:hover {{ background: {c['error']}22; }}
QPushButton#Link {{ background: transparent; border: none; color: {acc}; padding: 4px 8px; }}
QPushButton#Link:hover {{ color: {acc_h}; }}

/* ---------- 输入控件 ---------- */
QLineEdit, QComboBox, QTextEdit, QSpinBox {{
    background: {c['input']};
    color: {c['text']};
    border: 1px solid {c['card_border']};
    border-radius: 9px;
    padding: 7px 12px;
    selection-background-color: {acc}55;
}}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover {{ background: {c['input_hover']}; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{ border-color: {acc}AA; background: {c['input_hover']}; }}
QComboBox::drop-down {{ background: transparent; border: none; border-left: 1px solid {c['card_border']}; width: 22px; }}
QComboBox::down-arrow {{
    width: 0; height: 0;
    border-left: 4px solid transparent; border-right: 4px solid transparent;
    border-top: 5px solid {c['text_secondary']};
}}
QComboBox QAbstractItemView {{
    background: {c['window_mid']};
    color: {c['text']};
    border: 1px solid {c['card_border']};
    selection-background-color: {acc}44;
    outline: 0;
    border-radius: 8px;
    padding: 4px;
}}

/* ---------- 列表 ---------- */
QListWidget {{ background: transparent; border: none; outline: 0; }}
QListWidget::item {{
    padding: 8px 10px; margin: 3px 6px; border-radius: 10px;
    background: {c['card']}; border: 1px solid {c['card_border']};
}}
QListWidget::item:hover {{ background: {c['card_hover']}; border-color: {c['card_border_strong']}; }}
QListWidget::item:selected {{
    background: {c['selection']}; border-color: {acc}88; color: {c['text']};
}}
QListWidget::item:selected:hover {{ background: {c['selection']}; }}

/* ---------- 侧边栏 ---------- */
QListWidget#Sidebar {{
    background: {c['sidebar_bg']};
    border: 1px solid {c['card_border']};
    border-radius: 14px;
    padding: 8px 5px;
}}
QListWidget#Sidebar::item {{
    padding: 9px 12px; margin: 1px 2px; border-radius: 9px;
    color: {c['text_secondary']}; font-size: 13px; font-weight: 500;
    background: transparent; border: none; border-left: 3px solid transparent;
}}
QListWidget#Sidebar::item:hover {{ background: {c['sidebar_item_hover']}; color: {c['text']}; }}
QListWidget#Sidebar::item:selected {{
    background: {c['sidebar_item_sel']}; color: {c['text']};
    border-left: 3px solid {acc};
}}

/* ---------- 进度条 / 滑块 / 复选 ---------- */
QProgressBar {{
    background: {c['input']}; border: none; border-radius: 6px; height: 10px;
    text-align: center; color: {c['text']}; font-size: 10px;
}}
QProgressBar::chunk {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {acc}, stop:1 {acc2});
    border-radius: 6px;
}}
QSlider::groove:horizontal {{ height: 6px; background: {c['input']}; border-radius: 3px; }}
QSlider::handle:horizontal {{
    background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 {acc_h}, stop:1 {acc});
    width: 18px; height: 18px; margin: -6px 0; border-radius: 9px;
    border: 2px solid rgba(255,255,255,0.55);
}}
QSlider::handle:horizontal:hover {{ background: {acc_h}; }}
QRadioButton {{ color: {c['text']}; spacing: 8px; }}
QRadioButton::indicator {{ width: 16px; height: 16px; }}
QRadioButton::indicator:checked {{ }}
QCheckBox {{ color: {c['text']}; spacing: 8px; }}
QCheckBox::indicator {{
    width: 18px; height: 18px; border-radius: 5px;
    border: 1px solid {c['card_border_strong']}; background: {c['input']};
}}
QCheckBox::indicator:hover {{ background: {c['input_hover']}; }}
QCheckBox::indicator:checked {{ background: {acc}; border-color: {acc}; }}

/* ---------- 滚动条 ---------- */
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {c['scroll']}; border-radius: 4px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {c['scroll_hover']}; }}
QScrollBar:horizontal {{ background: transparent; height: 8px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {c['scroll']}; border-radius: 4px; min-width: 30px; }}
QScrollBar::handle:horizontal:hover {{ background: {c['scroll_hover']}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}

QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QStackedWidget, QWidget#pageRoot {{ background: transparent; }}
QToolTip {{
    background-color: {c['window_mid']}; color: {c['text']};
    border: 1px solid {c['card_border']}; padding: 8px 12px; border-radius: 6px;
    font-size: 12px;
}}
QMessageBox {{ background: {c['window_mid']}; }}
QMenu {{
    background: {c['window_mid']}; color: {c['text']};
    border: 1px solid {c['card_border']}; border-radius: 10px; padding: 6px;
}}
QMenu::item {{ padding: 7px 22px; border-radius: 7px; }}
QMenu::item:selected {{ background: {c['selection']}; }}
QMenu::separator {{ height: 1px; background: {c['card_border']}; margin: 5px 10px; }}
"""
    return qss


# ---------------------------------------------------------------------------
# 壁纸模糊（磨砂玻璃背景）
# ---------------------------------------------------------------------------

def _parse_overlay(s):
    """把 rgba(r,g,b,a) / rgb(r,g,b) / #rrggbb 字符串解析成 QColor。"""
    from PySide6.QtGui import QColor
    m = re.match(r"rgba?\((\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*(\d+))?\)", str(s))
    if m:
        a = int(m.group(4)) if m.group(4) else 255
        return QColor(int(m.group(1)), int(m.group(2)), int(m.group(3)), a)
    return QColor(str(s))


def prepare_wallpaper(src, out_path, size=None, blur=1.0, overlay=None, max_side=2200, cover=None,
                      blur_ratio=6, blur_passes=2):
    """把壁纸处理成适合做窗口背景的底图：

    1. cover=(cw, ch) 时：等比放大到能盖住目标尺寸，再居中裁切到 cw×ch
       （像系统壁纸的“填充”模式，不拉伸变形）；
       否则：等比缩小到 size（默认保持原图比例，限制最长边 max_side）；
    2. 可选多次降采样-平滑放大模拟高斯模糊；
    3. 可选叠加半透明遮罩（深色压暗 / 浅色提亮）；
    4. 保存 PNG 到 out_path。

    返回生成的 QPixmap（失败返回 None）。
    """
    import re as _re
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
    try:
        img = QImage(src)
        if img.isNull():
            return None
        w, h = img.width(), img.height()
        if w <= 0 or h <= 0:
            return None
        if cover:
            cw, ch = int(cover[0]), int(cover[1])
            if cw > 0 and ch > 0:
                # 等比放大到能盖住 cw×ch
                scale = max(cw / float(w), ch / float(h))
                tw, th = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
                img = img.scaled(tw, th, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                # 居中裁切
                x = max(0, (tw - cw) // 2)
                y = max(0, (th - ch) // 2)
                img = img.copy(x, y, min(cw, tw), min(ch, th))
                if size is None:
                    size = (cw, ch)
            else:
                size = None
        if size is None:
            # 限制尺寸，避免超大壁纸拖慢启动
            scale = 1.0
            if max_side and max(w, h) > max_side:
                scale = max_side / float(max(w, h))
            tw, th = max(1, int(w * scale)), max(1, int(h * scale))
            img = img.scaled(tw, th, Qt.KeepAspectRatio, Qt.SmoothTransformation)

        # 模拟高斯模糊：多次降采样再平滑放大（blur_ratio 越小越模糊）
        blur = max(0.0, float(blur))
        ratio = max(2, int(blur_ratio or 6))
        passes = max(1, int(blur_passes or 1))
        if blur > 0:
            for _ in range(passes):
                img = img.scaled(
                    max(1, img.width() // ratio), max(1, img.height() // ratio),
                    Qt.IgnoreAspectRatio, Qt.SmoothTransformation,
                )
            img = img.scaled(tw, th, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

        # 叠加可读性遮罩（深色压暗 / 浅色提亮）
        if overlay:
            oc = _parse_overlay(overlay)
            if oc.isValid():
                o = QImage(img.size(), QImage.Format_ARGB32_Premultiplied)
                o.fill(oc)
                p = QPainter(img)
                p.setOpacity(0.5)
                p.drawImage(0, 0, o)
                p.end()

        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(str(out_path), "PNG")
        return QPixmap.fromImage(img)
    except Exception:
        return None
