# -*- coding: utf-8 -*-
"""PCL 风格动画引擎 v2（移植自 PCL 开源版 Modules/Base/ModAnimation.vb）。

移植的缓动函数（PCL 的 AniEase 家族）：
  - Fluent In / Out / InOut  : 1-(1-t)^p（p=Weak2/Middle3/Strong4/ExtraStrong5）
  - Back In / Out            : 带回弹的幂函数 + cos
  - Car In / Out             : 平滑-回弹组合
  - Elastic In / Out         : 弹簧效果

动画助手（PCL 的 Aa 家族）：
  - Aa.opacity / Aa.move / Aa.progress / Aa.fade_in / Aa.pop_in
  - Aa.page_in（页面滑动+淡入，Fluent 缓动）
  - Aa.stack_children（AaStack：子控件依次淡入）
  - Aa.pulse（呼吸闪烁）
  - Aa.hover（悬停上浮） / Aa.press（按下微沉）

所有动画对象保存在模块级池中，防止被垃圾回收导致动画中断。
"""

import math

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPoint, QPropertyAnimation, QTimer, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QGraphicsOpacityEffect, QPushButton


# ---------------------------------------------------------------------------
# PCL 缓动曲线
# ---------------------------------------------------------------------------

def _clamp01(t):
    return max(0.0, min(1.0, t))


def fluent_out(power=3):
    """PCL AniEaseOutFluent：1 - (1-t)^p"""
    return _custom(lambda t: 1 - (1 - _clamp01(t)) ** power)


def fluent_in(power=3):
    """PCL AniEaseInFluent：t^p"""
    return _custom(lambda t: _clamp01(t) ** power)


def fluent_inout(power=3):
    """PCL AniEaseInoutFluent：前 50% 渐入、后 50% 渐出。"""
    def fn(t):
        t = _clamp01(t)
        if t < 0.5:
            return 0.5 * (t / 0.5) ** power
        return 0.5 + 0.5 * (1 - (1 - (t - 0.5) / 0.5) ** power)
    return _custom(fn)


def back_out(power=3):
    """PCL AniEaseOutBack：1 - (1-t)^p * cos(1.5π t)"""
    def fn(t):
        t = _clamp01(t)
        return 1 - (1 - t) ** power * math.cos(1.5 * math.pi * t)
    return _custom(fn)


def car_out(power=3):
    """PCL AniEaseOutCar：前 30% 平滑渐入，后 70% 回弹渐出。"""
    def fn(t):
        t = _clamp01(t)
        if t < 0.3:
            return 0.3 * (t / 0.3) ** power
        p2 = (t - 0.3) / 0.7
        return 0.3 + 0.7 * (1 - (1 - p2) ** power * math.cos(1.5 * math.pi * p2))
    return _custom(fn)


def elastic_out(power=4):
    """PCL AniEaseOutElastic：弹簧结束，约 40% 到达最大值。"""
    p = power + 4  # 6~9

    def fn(t):
        t = _clamp01(t)
        u = 1 - t
        return 1 - u ** ((p - 1) * 0.25) * math.cos((p - 3.5) * math.pi * (1 - u) ** 1.5)
    return _custom(fn)


_KEEP_CALLBACKS = []


def _custom(fn):
    # PySide6 的 setCustomType 不持有 Python 回调引用，
    # 若不保存，回调被 GC 后动画 start() 会卡死。这里保留进程级引用。
    _KEEP_CALLBACKS.append(fn)
    c = QEasingCurve(QEasingCurve.Type.Custom)
    c.setCustomType(fn)
    return c


# ---------------------------------------------------------------------------
# 动画对象池
# ---------------------------------------------------------------------------

_anims = {}
_seq = [0]


def _keep(anim, widget):
    _seq[0] += 1
    key = _seq[0]
    _anims[key] = anim

    def done(*_):
        _anims.pop(key, None)
        try:
            if isinstance(widget.graphicsEffect(), QGraphicsOpacityEffect):
                eff = widget.graphicsEffect()
                if abs(eff.opacity() - 1.0) < 0.001 and widget.property("_aa_fade_ready") is True:
                    widget.setGraphicsEffect(None)
        except Exception:
            pass

    anim.finished.connect(done)
    return anim


def _start(anim, delay):
    if delay and delay > 0:
        QTimer.singleShot(delay, anim.start)
    else:
        anim.start()


# ---------------------------------------------------------------------------
# PCL Aa 动画助手
# ---------------------------------------------------------------------------

class Aa:
    """PCL 风格动画助手（静态方法集合）。"""

    @staticmethod
    def opacity(widget, value, time=300, delay=0, kind="out", start=None):
        eff = widget.graphicsEffect()
        if not isinstance(eff, QGraphicsOpacityEffect):
            eff = QGraphicsOpacityEffect(widget)
            widget.setGraphicsEffect(eff)
        # 0 时长动画在某些 PySide6 版本会卡死，直接瞬时设置透明度
        if time is not None and time <= 0:
            eff.setOpacity(value)
            return None
        if start is not None:
            eff.setOpacity(start)
        widget.setProperty("_aa_fade_ready", True)
        anim = QPropertyAnimation(eff, b"opacity", widget)
        anim.setDuration(time)
        anim.setStartValue(eff.opacity())
        anim.setEndValue(value)
        anim.setEasingCurve(_ease(kind))
        _keep(anim, widget)
        _start(anim, delay)
        return anim

    @staticmethod
    def move(widget, x=None, y=None, time=280, delay=0, kind="out"):
        pos = widget.pos()
        target = QPoint(pos.x() if x is None else x, pos.y() if y is None else y)
        anim = QPropertyAnimation(widget, b"pos", widget)
        anim.setDuration(time)
        anim.setStartValue(pos)
        anim.setEndValue(target)
        anim.setEasingCurve(_ease(kind))
        _keep(anim, widget)
        _start(anim, delay)
        return anim

    @staticmethod
    def progress(bar, value, time=280, kind="out"):
        value = max(bar.minimum(), min(bar.maximum(), int(value)))
        anim = QPropertyAnimation(bar, b"value", bar)
        anim.setDuration(time)
        anim.setStartValue(bar.value())
        anim.setEndValue(value)
        anim.setEasingCurve(_ease(kind))
        _keep(anim, bar)
        _start(anim, 0)
        return anim

    @staticmethod
    def fade_in(widget, delay=0, dy=10, time=300, kind="out"):
        """淡入 + 轻微上滑（PCL 页面切换风格）。"""
        pos = widget.pos()
        Aa.opacity(widget, 0.0, 0, delay, start=0.0)
        anim = QPropertyAnimation(widget, b"pos", widget)
        anim.setDuration(time)
        anim.setStartValue(QPoint(pos.x(), pos.y() + dy))
        anim.setEndValue(pos)
        anim.setEasingCurve(_ease(kind))
        _keep(anim, widget)
        _start(anim, delay)
        Aa.opacity(widget, 1.0, time, delay, kind)

    @staticmethod
    def pop_in(widget, delay=0, dy=14, time=260):
        """Q 弹入场：上滑 + 回弹（OutBack），用于卡片/页面出现。"""
        pos = widget.pos()
        Aa.opacity(widget, 0.0, 0, delay, start=0.0)
        anim = QPropertyAnimation(widget, b"pos", widget)
        anim.setDuration(time)
        anim.setStartValue(QPoint(pos.x(), pos.y() + dy))
        anim.setEndValue(pos)
        anim.setEasingCurve(_ease("back"))
        _keep(anim, widget)
        _start(anim, delay)
        Aa.opacity(widget, 1.0, time, delay, kind="out")

    @staticmethod
    def page_in(widget, delay=0, dx=26, dy=12, time=340):
        """页面切换：从右侧滑入 + 淡入（PCL Fluent 缓动），更接近现代启动器。"""
        pos = widget.pos()
        Aa.opacity(widget, 0.0, 0, delay, start=0.0)
        anim = QPropertyAnimation(widget, b"pos", widget)
        anim.setDuration(time)
        anim.setStartValue(QPoint(pos.x() + dx, pos.y() + dy))
        anim.setEndValue(pos)
        anim.setEasingCurve(_ease("out"))
        _keep(anim, widget)
        _start(anim, delay)
        Aa.opacity(widget, 1.0, time, delay, kind="out")

    @staticmethod
    def stack_children(parent, time=170, gap=26, dy=12, start_delay=40, kind="pop"):
        """PCL AaStack：让父容器的子控件依次入场（错峰淡入/上滑）。

        返回延迟总时长（毫秒），方便后续动画衔接。
        """
        widgets = []
        lay = parent.layout() if hasattr(parent, "layout") else None
        if lay is not None:
            for i in range(lay.count()):
                w = lay.itemAt(i).widget()
                if w is not None and w.isVisible():
                    widgets.append(w)
        else:
            widgets = [parent]
        delay = start_delay
        for w in widgets:
            if kind == "pop":
                Aa.pop_in(w, delay=delay, dy=dy, time=220)
            else:
                Aa.fade_in(w, delay=delay, dy=dy, time=240)
            delay += gap
        return max(0, delay - start_delay)

    @staticmethod
    def pulse(widget, time=650, min_opacity=0.45, times=2):
        """按钮/图标的呼吸闪烁（用于“下载中”状态）。"""
        eff = widget.graphicsEffect()
        if not isinstance(eff, QGraphicsOpacityEffect):
            eff = QGraphicsOpacityEffect(widget)
            widget.setGraphicsEffect(eff)
        widget.setProperty("_aa_fade_ready", True)
        anim = QPropertyAnimation(eff, b"opacity", widget)
        anim.setDuration(time)
        anim.setStartValue(1.0)
        anim.setEndValue(min_opacity)
        anim.setEasingCurve(QEasingCurve.InOutSine)
        anim.setLoopCount(times * 2)
        _keep(anim, widget)
        anim.start()
        return anim

    @staticmethod
    def press(widget, depth=2, time=90):
        """按钮按下微沉（模拟 PCL 点击反馈）。"""
        pos = widget.pos()
        anim = QPropertyAnimation(widget, b"pos", widget)
        anim.setDuration(time)
        anim.setStartValue(pos)
        anim.setEndValue(QPoint(pos.x(), pos.y() + depth))
        anim.setEasingCurve(QEasingCurve.OutCubic)
        _keep(anim, widget)
        anim.start()
        return anim


_EASE_CACHE = {}


def _ease(kind):
    """返回缓动曲线。

    优先使用 Qt 内置曲线：自定义 QEasingCurve 回调在 PyInstaller 打包后
    会报 "Invalid curve type" 并可能导致崩溃，因此用接近 PCL 风格的
    内置曲线替代（OutCubic≈Fluent、OutBack≈Back/Car、OutElastic≈Elastic）。
    """
    if kind not in _EASE_CACHE:
        _EASE_CACHE[kind] = {
            "in": QEasingCurve.InCubic,
            "out": QEasingCurve.OutCubic,
            "inout": QEasingCurve.InOutCubic,
            "back": QEasingCurve.OutBack,
            "car": QEasingCurve.OutBack,
            "elastic": QEasingCurve.OutElastic,
        }.get(kind, QEasingCurve.OutCubic)
    return _EASE_CACHE[kind]


# ---------------------------------------------------------------------------
# 悬停上浮 / 主题切换按钮
# ---------------------------------------------------------------------------

class HoverFilter(QObject):
    """悬停上浮效果（PCL 卡片悬停风格）。"""

    def __init__(self, widget, lift=3):
        super().__init__(widget)
        self._w = widget
        self._lift = lift

    def eventFilter(self, obj, event):
        if obj is self._w:
            if event.type() == QEvent.Enter:
                pos = self._w.pos()
                Aa.move(self._w, pos.x(), pos.y() - self._lift, 130, kind="out")
            elif event.type() == QEvent.Leave:
                pos = self._w.pos()
                Aa.move(self._w, pos.x(), pos.y() + self._lift, 170, kind="in")
        return False


def make_hover(widget, lift=3):
    """给卡片/按钮启用悬停上浮动画。"""
    widget.setAttribute(Qt.WA_Hover, True)
    f = HoverFilter(widget, lift)
    widget.installEventFilter(f)
    return f


class ThemeToggle(QPushButton):
    """太阳/月亮切换按钮：点击时旋转 180° 变成另一个图标。"""

    def __init__(self, theme="dark", parent=None):
        super().__init__(parent)
        self._theme = theme
        self._angle = 0.0
        self.setFixedSize(30, 30)
        self.setCursor(Qt.PointingHandCursor)
        self.setText("")
        self.setToolTip("切换深色 / 浅色主题")
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(320)
        self._anim.setEasingCurve(_ease("out"))
        self._anim.valueChanged.connect(self._on_angle)

    def _on_angle(self, value):
        self._angle = float(value)
        self.update()

    def set_theme(self, theme, animate=False):
        if animate:
            start = self._angle % 360
            self._theme = theme
            self._anim.stop()
            self._anim.setStartValue(start)
            self._anim.setEndValue(start + 180)
            self._anim.start()
        else:
            self._theme = theme
            self._angle = 0.0
            self.update()

    def paintEvent(self, event):
        from PySide6.QtCore import QRectF
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self.rect()
        margin = (r.width() - 22) / 2
        circle = QRectF(margin, margin, 22, 22)
        p.setBrush(QColor(255, 255, 255, 24) if self._theme == "dark" else QColor(20, 30, 50, 26))
        p.setPen(QColor(255, 255, 255, 70) if self._theme == "dark" else QColor(20, 30, 50, 60))
        p.drawEllipse(circle)
        p.save()
        p.translate(circle.center().x(), circle.center().y())
        p.rotate(self._angle)
        p.translate(-circle.center().x(), -circle.center().y())
        font = p.font()
        font.setPixelSize(13)
        p.setFont(font)
        p.drawText(circle, Qt.AlignCenter, "🌙" if self._theme == "dark" else "☀️")
        p.restore()
