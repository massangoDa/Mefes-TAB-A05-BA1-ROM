"""Mefes Tools の見た目: 手順書のように、罫線と余白で区切る。"""

INK, SUB, LINE = "#17212b", "#5b6773", "#cdd4dc"
ACCENT, DONE, DANGER, SIDE = "#1f5fbf", "#1d7a4c", "#b3261e", "#eef1f4"

QSS = f"""
QWidget {{ font-size:13px; color:{INK}; }}
QMainWindow, QDialog {{ background:#ffffff; }}
QScrollArea {{ border:none; background:{SIDE}; }}
QScrollArea#side > QWidget > QWidget {{ background:{SIDE}; }}
QGroupBox {{ border:none; border-top:1px solid {LINE};
  margin-top:22px; padding:8px 0 4px; }}
QGroupBox::title {{ subcontrol-origin:margin; left:0; top:4px;
  font-size:15px; font-weight:bold; }}
QGroupBox[done="true"]::title {{ color:{DONE}; }}
QPushButton {{ background:#ffffff; border:1px solid #8c98a5;
  border-radius:3px; padding:7px 14px; }}
QPushButton:hover {{ background:{SIDE}; }}
QPushButton:focus {{ border:2px solid {ACCENT}; }}
QPushButton#primary {{ background:{ACCENT}; border-color:{ACCENT};
  color:#ffffff; font-weight:bold; padding:11px 22px; }}
QPushButton#primary:hover {{ background:#184c9a; }}
QPushButton#quiet {{ border:none; background:transparent; color:{ACCENT};
  text-align:left; padding:4px 0; }}
QPushButton#quiet:hover {{ text-decoration:underline; }}
QPushButton:disabled, QPushButton#primary:disabled {{
  background:{SIDE}; border-color:{LINE}; color:#7d8893; }}
QCheckBox, QRadioButton {{ padding:3px 0; spacing:8px; }}
QCheckBox#appRow {{ border-bottom:1px solid {LINE}; padding:8px 0; }}
QLabel#version, QLabel#note {{ color:{SUB}; }}
QLabel#choice {{ border-left:4px solid {ACCENT}; padding:4px 10px;
  font-weight:bold; }}
QLabel#choice[danger="true"], QLabel#warning {{
  border-left:4px solid {DANGER}; color:{DANGER};
  padding:4px 10px; font-weight:bold; }}
QPlainTextEdit {{ background:{SIDE}; border:none; font-family:monospace; }}
QProgressBar {{ background:{SIDE}; border:none; text-align:center; }}
QProgressBar::chunk {{ background:#9dbdf0; }}
"""


def set_flag(widget, name, value):
    """QSSの属性セレクタを反映し直す。"""
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


def apply(app):
    from PySide6.QtGui import QColor, QFont, QPalette
    app.setStyle("Fusion")
    font = QFont()
    font.setFamilies(["BIZ UDPGothic", "Noto Sans CJK JP",
                      "Yu Gothic UI", "Meiryo"])
    app.setFont(font)
    palette = app.style().standardPalette()
    palette.setColor(QPalette.Highlight, QColor(ACCENT))
    palette.setColor(QPalette.Window, QColor("#ffffff"))
    palette.setColor(QPalette.Base, QColor("#ffffff"))
    palette.setColor(QPalette.WindowText, QColor(INK))
    palette.setColor(QPalette.Text, QColor(INK))
    palette.setColor(QPalette.ButtonText, QColor(INK))
    app.setPalette(palette)
    app.setStyleSheet(QSS)
