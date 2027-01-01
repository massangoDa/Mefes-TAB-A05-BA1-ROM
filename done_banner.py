"""完了表示: チェックを一筆で描いて、終わったことを知らせる。"""
from PySide6.QtCore import QEasingCurve, QPointF, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

import ui_theme


class DoneBanner(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(76)
        self._t = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(700)
        self._anim.setEasingCurve(QEasingCurve.InOutCubic)
        self._anim.valueChanged.connect(self._step)
        self.hide()

    def play(self):
        self._t = 0.0
        self.show()
        self._anim.start()
        QApplication.beep()
        QApplication.alert(self.window())  # 裏にいればタスクバーで知らせる

    def _step(self, value):
        self._t = float(value)
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        green = QColor(ui_theme.DONE)
        # 緑の帯が左から伸び、その上にチェックを描く。
        p.fillRect(0, 0, int(self.width() * self._t), self.height(), green)
        p.setPen(QPen(QColor("#ffffff"), 5, Qt.SolidLine,
                      Qt.RoundCap, Qt.RoundJoin))
        a, b, c = QPointF(22, 40), QPointF(33, 51), QPointF(54, 27)
        first = min(1.0, self._t / 0.4)
        p.drawLine(a, a + (b - a) * first)
        if self._t > 0.4:
            p.drawLine(b, b + (c - b) * ((self._t - 0.4) / 0.6))
        p.setOpacity(max(0.0, (self._t - 0.5) * 2))
        p.setPen(QColor("#ffffff"))
        font = p.font()
        font.setPixelSize(20)
        font.setBold(True)
        p.setFont(font)
        p.drawText(74, 34, "完了しました")
        font.setPixelSize(13)
        font.setBold(False)
        p.setFont(font)
        p.drawText(74, 58, "端末に触って大丈夫です。")
