"""UI themes — ported from Fi.Net Sakura 1.4.sX."""
from __future__ import annotations

import logging
import re

from PyQt6.QtGui import QFont

from finet.ui import motion

logger = logging.getLogger("finet.ui.themes")

THEMES: dict[str, str] = {
    "GrayClassic": """
        * { font-family: 'Segoe UI', 'Arial', sans-serif; font-weight: normal; }
        QTextBrowser, QTextEdit { selection-background-color: #b0b0b0; selection-color: #111; }
        QTextBrowser a { text-decoration: none; }
        QPushButton { padding: 4px 12px; border-radius: 0px; font-weight: normal; }
        QFrame.HubSessionCard { border: 1px solid #bbb; border-radius: 0px; background-color: #f5f5f5; margin-bottom: 10px; }
        QFrame#HubHeader { background-color: #e8e8e8; border-bottom: 1px solid #ccc; }
    """,
    "Toxic Green": """
        QMainWindow, QWidget, QDialog, QMessageBox { background-color: #050505; color: #00FF41; font-family: 'Consolas'; }
        QTextBrowser, QTextEdit, QLineEdit, QListWidget, QPlainTextEdit { background-color: #000000; border: 1px solid #00FF41; color: #00FF41; font-family: 'Consolas'; border-radius: 0px; padding: 6px; }
        QPushButton { background-color: #000000; border: 1px solid #00FF41; color: #00FF41; padding: 4px 12px; font-weight: normal; border-radius: 0px; text-transform: uppercase;}
        QPushButton:hover { background-color: #00FF41; color: #050505; }
        QPushButton:disabled { border-color: #004400; color: #004400; }
        QGroupBox { border: 1px solid #00FF41; margin-top: 16px; color: #00FF41; border-radius: 0px; }
        QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 8px; padding: 0 4px; }
        QComboBox, QSpinBox { background-color: #000000; color: #00FF41; border: 1px solid #00FF41; border-radius: 0px; padding: 2px;}
        QTabWidget::pane { border: 1px solid #00FF41; border-radius: 0px; }
        QTabBar::tab { background: #000000; border: 1px solid #00FF41; color: #00FF41; padding: 6px 12px; border-radius: 0px; margin-right: 0px;}
        QTabBar::tab:selected { background: #00FF41; color: #050505; }
        QLabel { color: #00FF41; }
        QProgressBar { border: 1px solid #00FF41; border-radius: 0px; text-align: center; color: #000; background: #050505; }
        QProgressBar::chunk { background-color: #00FF41; }
        QFrame.HubSessionCard { border: 1px solid #00FF41; border-radius: 0px; background-color: #0a0a0a; margin-bottom: 10px; }
        QFrame#HubHeader { background-color: #050505; border-bottom: 1px solid #00FF41; }
        QSlider::groove:horizontal { height: 6px; background: #004400; border-radius: 0px; }
        QSlider::handle:horizontal { background: #00FF41; width: 14px; margin: -4px 0; border-radius: 0px; }
    """,
    "Darkness": """
        QMainWindow, QWidget, QDialog, QMessageBox { background-color: #1a1a1a; color: #e0e0e0; font-family: 'Segoe UI', 'Arial', sans-serif; font-weight: normal; }
        QTextBrowser, QTextEdit, QLineEdit, QListWidget, QPlainTextEdit { background-color: #242424; border: 1px solid #444; color: #ffffff; font-family: 'Segoe UI', 'Arial', sans-serif; border-radius: 0px; padding: 4px; }
        QPushButton { background-color: #333333; border: 1px solid #555; color: #ffffff; padding: 4px 12px; font-weight: normal; border-radius: 0px; }
        QPushButton:hover { background-color: #555555; }
        QPushButton:disabled { border-color: #333; color: #555; }
        QGroupBox { border: 1px solid #555; margin-top: 16px; color: #e0e0e0; border-radius: 0px; }
        QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 8px; padding: 0 4px; }
        QComboBox, QSpinBox { background-color: #242424; color: #ffffff; border: 1px solid #444; border-radius: 0px; padding: 2px;}
        QTabWidget::pane { border: 1px solid #444; border-radius: 0px; }
        QTabBar::tab { background: #242424; border: 1px solid #444; color: #ccc; padding: 6px 12px; border-radius: 0px; margin-right: 0px;}
        QTabBar::tab:selected { background: #444444; color: #fff; }
        QLabel { color: #e0e0e0; }
        QProgressBar { border: 1px solid #444; border-radius: 0px; text-align: center; color: #fff; background: #242424; }
        QProgressBar::chunk { background-color: #888; }
        QFrame.HubSessionCard { border: 1px solid #444; border-radius: 0px; background-color: #2a2a2a; margin-bottom: 10px; }
        QFrame#HubHeader { background-color: #1a1a1a; border-bottom: 1px solid #333; }
        QTextBrowser a { color: inherit; background: transparent; text-decoration: none; }
        QSlider::groove:horizontal { height: 6px; background: #444; border-radius: 0px; }
        QSlider::handle:horizontal { background: #888; width: 14px; margin: -4px 0; border-radius: 0px; }
    """,
    "Sunshine": """
        QMainWindow, QWidget, QDialog, QMessageBox { background-color: #FFF5E1; color: #5D4037; font-family: 'Segoe UI', 'Arial', sans-serif; font-weight: normal; }
        QTextBrowser, QTextEdit, QLineEdit, QListWidget, QPlainTextEdit { background-color: #FFFFFF; border: 2px solid #FFAB91; color: #3E2723; font-family: 'Segoe UI', 'Arial', sans-serif; border-radius: 0px; padding: 4px; }
        QPushButton { background-color: #FFCCBC; border: 2px solid #FFAB91; color: #BF360C; padding: 4px 12px; font-weight: normal; border-radius: 0px; }
        QPushButton:hover { background-color: #FFAB91; color: #FFF; }
        QPushButton:disabled { border-color: #FFCCBC; color: #FFCCBC; background-color: #FFF5E1; }
        QGroupBox { border: 2px solid #FFAB91; margin-top: 16px; color: #5D4037; border-radius: 0px; }
        QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 8px; padding: 0 4px; }
        QComboBox, QSpinBox { background-color: #FFFFFF; color: #3E2723; border: 2px solid #FFAB91; border-radius: 0px; padding: 2px;}
        QTabWidget::pane { border: 2px solid #FFAB91; border-radius: 0px; }
        QTabBar::tab { background: #FFE0B2; border: 1px solid #FFAB91; color: #5D4037; padding: 6px 12px; border-radius: 0px; margin-right: 0px;}
        QTabBar::tab:selected { background: #FF8A65; color: #FFF; }
        QLabel { color: #5D4037; }
        QProgressBar { border: 2px solid #FFAB91; border-radius: 0px; text-align: center; color: #5D4037; background: #FFFFFF; }
        QProgressBar::chunk { background-color: #FFAB91; }
        QFrame.HubSessionCard { border: 2px solid #FFAB91; border-radius: 0px; background-color: #FFE0B2; margin-bottom: 10px; }
        QFrame#HubHeader { background-color: #FFE0B2; border-bottom: 2px solid #FFAB91; }
        QTextBrowser a { color: inherit; background: transparent; text-decoration: none; }
        QTextBrowser, QTextEdit { selection-background-color: #FFCCBC; selection-color: #3E2723; }
    """,
    "Side Black": """
        QMainWindow, QWidget, QDialog, QMessageBox { background-color: #2d2d2d; color: #e0e0e0; font-family: 'Segoe UI', 'Arial', sans-serif; font-weight: normal; }
        QTextBrowser, QTextEdit, QLineEdit, QListWidget, QPlainTextEdit { background-color: #1e1e1e; border: 1px solid #3d3d3d; color: #e0e0e0; font-family: 'Segoe UI', 'Arial', sans-serif; border-radius: 0px; padding: 4px; }
        QPushButton { background-color: #3d3d3d; border: 1px solid #5d5d5d; color: #e0e0e0; padding: 4px 12px; font-weight: normal; border-radius: 0px; }
        QPushButton:hover { background-color: #4d4d4d; border: 1px solid #6d6d6d; }
        QPushButton:pressed { background-color: #2d2d2d; }
        QPushButton:disabled { border-color: #2d2d2d; color: #6d6d6d; }
        QGroupBox { border: 1px solid #3d3d3d; margin-top: 16px; color: #e0e0e0; border-radius: 0px; font-weight: normal; }
        QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 8px; padding: 0 4px; }
        QComboBox, QSpinBox { background-color: #1e1e1e; color: #e0e0e0; border: 1px solid #3d3d3d; border-radius: 0px; padding: 2px;}
        QTabWidget::pane { border: 1px solid #3d3d3d; border-radius: 0px; }
        QTabBar::tab { background: #2d2d2d; border: 1px solid #3d3d3d; color: #e0e0e0; padding: 6px 12px; border-radius: 0px; margin-right: 0px;}
        QTabBar::tab:selected { background: #1e1e1e; border-bottom: 2px solid #888888; }
        QTabBar::tab:hover { background: #353535; }
        QLabel { color: #e0e0e0; }
        QProgressBar { border: 1px solid #3d3d3d; border-radius: 0px; text-align: center; color: #e0e0e0; background: #1e1e1e; }
        QProgressBar::chunk { background-color: #888888; }
        QFrame.HubSessionCard { border: 1px solid #3a3a3a; border-radius: 0px; background-color: #2d2d2d; margin: 4px; }
        QFrame#HubHeader { background-color: #252525; border-bottom: 1px solid #3a3a3a; }
        QTextBrowser a { color: #aaaaaa; text-decoration: none; }
        QSplitter::handle { background: #3a3a3a; width: 3px; }
    """,
    "Modern-like": """
        /* Modern-like: near-black glass.
           The shell is almost the colour of a switched-off screen (#050607);
           every surface above it is a thin white veil (3 %) with a hairline,
           so depth comes from contrast, not from coloured glow.  Cyan is the
           only accent and it appears on focus, selection and the send arrow —
           nowhere else.  The light itself comes from the aurora behind the
           window (see ``finet.ui.glass``), which is why the panels can stay
           this quiet and still read as glass. */
        QWidget { background: transparent; color: #e6e8ea; font-family: 'Inter', 'Segoe UI', 'Arial', sans-serif; font-weight: normal; }
        QMainWindow, QDialog, QMessageBox, #FiShell {
            /* Qt ignores ``background-image`` gradients on a widget; the
               shorthand ``background:`` is the form that actually paints.  The
               stops are pre-blended with the base so the shell stays opaque —
               a translucent brush would blend with Qt's white palette default
               and turn the window into a light wash. */
            background: qradialgradient(cx: 0.18, cy: -0.10, radius: 1.25, fx: 0.18, fy: -0.10,
                stop: 0 #0c1114, stop: 0.30 #090b0d, stop: 0.66 #060708, stop: 1 #050607);
            color: #e6e8ea; font-family: 'Inter', 'Segoe UI', 'Arial', sans-serif; font-weight: normal;
        }
        QTextBrowser, QTextEdit, QPlainTextEdit, QLineEdit { background-color: rgba(255, 255, 255, 0.035); border: 1px solid rgba(255, 255, 255, 0.070); border-radius: 10px; color: #e6e8ea; padding: 7px 10px; selection-background-color: rgba(34, 211, 238, 0.24); selection-color: #ffffff; }
        QTextBrowser:hover, QTextEdit:hover, QPlainTextEdit:hover, QLineEdit:hover { border-color: rgba(255, 255, 255, 0.13); }
        QTextBrowser:focus, QTextEdit:focus, QPlainTextEdit:focus, QLineEdit:focus { border: 1px solid rgba(34, 211, 238, 0.55); background-color: rgba(255, 255, 255, 0.050); }
        QTextBrowser { padding: 6px; }
        QLineEdit:disabled, QTextEdit:disabled, QPlainTextEdit:disabled { color: #6e737a; border-color: rgba(255, 255, 255, 0.04); }

        QPushButton { background-color: rgba(255, 255, 255, 0.040); border: 1px solid rgba(255, 255, 255, 0.070); border-radius: 9px; color: #e6e8ea; padding: 7px 16px; min-height: 20px; font-weight: normal; }
        QPushButton:hover { background-color: rgba(255, 255, 255, 0.070); border-color: rgba(255, 255, 255, 0.14); }
        QPushButton:pressed { background-color: rgba(255, 255, 255, 0.100); border-color: rgba(255, 255, 255, 0.18); }
        QPushButton:checked { background-color: rgba(34, 211, 238, 0.12); border-color: rgba(34, 211, 238, 0.55); color: #ffffff; }
        QPushButton:default { background-color: #e6e8ea; border: none; color: #0a0b0d; font-weight: 600; }
        QPushButton:default:hover { background-color: #ffffff; }
        QPushButton:default:pressed { background-color: #cfd2d6; }
        QPushButton:disabled { background-color: rgba(255, 255, 255, 0.020); border-color: rgba(255, 255, 255, 0.04); color: #6e737a; }
        QPushButton:flat { background: transparent; border: none; color: #999ea6; }
        QPushButton:flat:hover { background-color: rgba(255, 255, 255, 0.055); color: #e6e8ea; }
        QToolButton { background: transparent; border: none; border-radius: 7px; padding: 4px; color: #b9bdc4; }
        QToolButton:hover { background-color: rgba(255, 255, 255, 0.060); }
        QToolButton:pressed { background-color: rgba(255, 255, 255, 0.100); }

        QGroupBox { background-color: rgba(255, 255, 255, 0.020); border: 1px solid rgba(255, 255, 255, 0.055); border-radius: 10px; margin-top: 16px; padding: 14px 12px 10px 12px; color: #999ea6; }
        QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 12px; padding: 0 6px; color: #999ea6; }

        QComboBox, QSpinBox, QDoubleSpinBox { background-color: rgba(255, 255, 255, 0.035); border: 1px solid rgba(255, 255, 255, 0.070); border-radius: 10px; color: #e6e8ea; padding: 5px 10px; min-height: 20px; }
        QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover { border-color: rgba(255, 255, 255, 0.13); }
        QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus { border-color: rgba(34, 211, 238, 0.55); }
        QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled { color: #6e737a; border-color: rgba(255, 255, 255, 0.04); }
        QComboBox::drop-down { border: none; width: 24px; }
        QComboBox QAbstractItemView, QComboBox QListView { background-color: rgba(13, 14, 16, 0.98); color: #e6e8ea; border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 9px; selection-background-color: rgba(34, 211, 238, 0.16); selection-color: #ffffff; outline: 0; padding: 4px; }
        QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button { width: 0px; border: none; }

        QListWidget, QListView, QTreeWidget, QTableWidget { background-color: rgba(255, 255, 255, 0.025); border: 1px solid rgba(255, 255, 255, 0.055); border-radius: 12px; color: #e6e8ea; outline: 0; padding: 4px; }
        QListWidget::item, QListView::item, QTreeWidget::item { padding: 8px 10px; border-radius: 7px; margin: 1px 2px; }
        QListWidget::item:hover, QListView::item:hover, QTreeWidget::item:hover { background-color: rgba(255, 255, 255, 0.045); }
        QListWidget::item:selected, QListView::item:selected, QTreeWidget::item:selected { background-color: rgba(34, 211, 238, 0.13); color: #ffffff; }
        QListWidget::item:selected:!active, QListView::item:selected:!active, QTreeWidget::item:selected:!active { background-color: rgba(255, 255, 255, 0.055); color: #b9bdc4; }
        QListWidget::item:pressed, QListView::item:pressed, QTreeWidget::item:pressed { background-color: rgba(34, 211, 238, 0.20); }
        QTableWidget::item { padding: 6px; border: none; }
        QTableWidget::item:selected { background-color: rgba(34, 211, 238, 0.16); color: #ffffff; }
        QTableWidget { gridline-color: rgba(255, 255, 255, 0.04); alternate-background-color: rgba(255, 255, 255, 0.015); }
        QHeaderView::section { background-color: rgba(255, 255, 255, 0.022); color: #999ea6; border: none; border-bottom: 1px solid rgba(255, 255, 255, 0.055); padding: 7px 10px; }
        QHeaderView::section:hover { background-color: rgba(255, 255, 255, 0.05); color: #e6e8ea; }
        QTableCornerButton::section { background-color: rgba(255, 255, 255, 0.022); border: none; }

        QTabWidget::pane { border: none; background: transparent; margin-top: 4px; }
        QTabBar::tab { background: transparent; border: none; border-bottom: 2px solid transparent; border-radius: 7px; color: #999ea6; padding: 8px 13px; margin-right: 3px; }
        QTabBar::tab:hover { background: rgba(255, 255, 255, 0.045); color: #e6e8ea; }
        QTabBar::tab:selected { background: rgba(255, 255, 255, 0.030); border-bottom: 2px solid #22d3ee; color: #ffffff; }
        QTabBar QToolButton { background-color: rgba(255, 255, 255, 0.040); border: 1px solid rgba(255, 255, 255, 0.06); border-radius: 6px; color: #999ea6; }
        QTabBar QToolButton:hover { background-color: rgba(255, 255, 255, 0.08); color: #ffffff; }

        QLabel { background: transparent; color: #e6e8ea; }
        QLabel#NetStatus { background-color: rgba(255, 255, 255, 0.035); border: 1px solid rgba(255, 255, 255, 0.07); border-radius: 9px; padding: 4px 12px; color: #999ea6; }
        QLabel#NetStatus[state="online"] { background-color: rgba(74, 222, 128, 0.10); border-color: rgba(74, 222, 128, 0.28); color: #7ee2a1; }
        QLabel#NetStatus[state="pending"] { background-color: rgba(251, 191, 36, 0.10); border-color: rgba(251, 191, 36, 0.28); color: #f2c14e; }
        QLabel#NetStatus[state="offline"] { background-color: rgba(255, 255, 255, 0.035); border-color: rgba(255, 255, 255, 0.07); color: #999ea6; }
        QCheckBox, QRadioButton { color: #e6e8ea; spacing: 8px; background: transparent; }
        QCheckBox::indicator, QRadioButton::indicator { width: 16px; height: 16px; border: 1px solid rgba(255, 255, 255, 0.14); border-radius: 5px; background-color: rgba(255, 255, 255, 0.040); }
        QRadioButton::indicator { border-radius: 9px; }
        QCheckBox::indicator:hover, QRadioButton::indicator:hover { border-color: rgba(34, 211, 238, 0.55); }
        QCheckBox::indicator:checked, QRadioButton::indicator:checked { background-color: #22d3ee; border-color: #22d3ee; }
        QCheckBox::indicator:disabled, QRadioButton::indicator:disabled { border-color: rgba(255, 255, 255, 0.05); background-color: rgba(255, 255, 255, 0.015); }

        QProgressBar { background-color: rgba(255, 255, 255, 0.055); border: none; border-radius: 4px; text-align: center; color: #ffffff; min-height: 8px; }
        QProgressBar::chunk { background-color: #22d3ee; border-radius: 4px; }

        QSlider::groove:horizontal { height: 4px; background: rgba(255, 255, 255, 0.08); border-radius: 2px; }
        QSlider::sub-page:horizontal { background: #22d3ee; border-radius: 2px; }
        QSlider::handle:horizontal { background: #e6e8ea; width: 14px; margin: -5px 0; border-radius: 7px; }
        QSlider::handle:horizontal:hover { background: #ffffff; }

        QScrollArea { border: none; background: transparent; }
        QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
        QScrollBar::handle:vertical { background: rgba(255, 255, 255, 0.13); border-radius: 5px; min-height: 28px; }
        QScrollBar::handle:vertical:hover { background: rgba(255, 255, 255, 0.22); }
        QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
        QScrollBar::handle:horizontal { background: rgba(255, 255, 255, 0.13); border-radius: 5px; min-width: 28px; }
        QScrollBar::handle:horizontal:hover { background: rgba(255, 255, 255, 0.22); }
        QScrollBar::add-line, QScrollBar::sub-line { width: 0px; height: 0px; }
        QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

        QMenu { background-color: rgba(13, 14, 16, 0.98); border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 10px; color: #e6e8ea; padding: 6px; }
        QMenu::item { background: transparent; border-radius: 7px; padding: 7px 18px; }
        QMenu::item:selected { background-color: rgba(255, 255, 255, 0.070); color: #ffffff; }
        QMenu::item:disabled { color: #6e737a; }
        QMenu::separator { height: 1px; background: rgba(255, 255, 255, 0.06); margin: 4px 8px; }
        QMenu::indicator { width: 14px; height: 14px; margin-left: 4px; border: 1px solid rgba(255, 255, 255, 0.14); border-radius: 4px; background-color: rgba(255, 255, 255, 0.040); }
        QMenu::indicator:exclusive { border-radius: 7px; }
        QMenu::indicator:checked { background-color: #22d3ee; border-color: #22d3ee; }
        QMenu::indicator:disabled { background-color: rgba(255, 255, 255, 0.015); border-color: rgba(255, 255, 255, 0.05); }
        QToolTip { background-color: rgba(16, 17, 19, 0.98); border: 1px solid rgba(255, 255, 255, 0.09); border-radius: 7px; color: #e6e8ea; padding: 5px 9px; }

        QFrame.HubSessionCard { background-color: rgba(255, 255, 255, 0.030); border: 1px solid rgba(255, 255, 255, 0.060); border-top: 1px solid rgba(255, 255, 255, 0.090); border-radius: 12px; margin-bottom: 10px; }
        QFrame.HubSessionCard:hover { background-color: rgba(255, 255, 255, 0.055); border-color: rgba(255, 255, 255, 0.12); }
        QFrame#HubHeader, QFrame#HubAppBar { background-color: rgba(255, 255, 255, 0.022); border-bottom: 1px solid rgba(255, 255, 255, 0.055); }
        QPushButton#AppAbout { background-color: transparent; border: 1px solid rgba(255, 255, 255, 0.070); border-radius: 9px; color: #999ea6; padding: 6px 14px; }
        QPushButton#AppAbout:hover { background-color: rgba(255, 255, 255, 0.050); border-color: rgba(255, 255, 255, 0.14); color: #e6e8ea; }
        QPushButton#AppAbout:pressed { background-color: rgba(255, 255, 255, 0.080); }

        QDialogButtonBox QPushButton { min-width: 88px; }
        QStatusBar { background-color: rgba(255, 255, 255, 0.018); color: #999ea6; border-top: 1px solid rgba(255, 255, 255, 0.05); }
        QStatusBar::item { border: none; }
        QToolBar { background-color: transparent; border: none; border-bottom: 1px solid rgba(255, 255, 255, 0.05); spacing: 6px; padding: 4px; }
        QAbstractScrollArea::corner { background: transparent; }
        QSizeGrip { background: transparent; width: 12px; height: 12px; }
        QTextBrowser a { color: #22d3ee; text-decoration: none; }
        QSplitter::handle { background: rgba(255, 255, 255, 0.05); width: 2px; }
        QSplitter::handle:hover { background: rgba(34, 211, 238, 0.55); }
    """,
    "Dark10's": """
        /* Dark10's: a Fusion-era graphite shell.
           The whole window is dark: canvas #1B1A19, panels #232220,
           hover #32312F, active #3E3D3A, hairline #3A3937.  Everything is
           flat: 3-4 px corners, no gradients, no glow.  Green (#6BC260) is
           the only accent and it means "primary action", "online" or
           "checked" - never decoration. */
        QWidget { background-color: #1B1A19; color: #FFFFFF; font-family: 'Segoe UI', 'Arial', sans-serif; font-weight: normal; }
        QMainWindow, QDialog, QMessageBox { background-color: #1B1A19; color: #FFFFFF; }
        QTextBrowser, QTextEdit, QPlainTextEdit, QLineEdit {
            background-color: #1B1A19; border: 1px solid #3A3937; border-radius: 3px;
            color: #FFFFFF; padding: 5px 8px;
            selection-background-color: #6BC260; selection-color: #FFFFFF;
        }
        QTextBrowser { padding: 4px; }
        QTextBrowser:hover, QTextEdit:hover, QPlainTextEdit:hover, QLineEdit:hover { border-color: #4A4946; }
        QTextBrowser:focus, QTextEdit:focus, QPlainTextEdit:focus, QLineEdit:focus { border: 1px solid #6BC260; }
        QTextBrowser:disabled, QTextEdit:disabled, QPlainTextEdit:disabled, QLineEdit:disabled {
            background-color: #232220; border-color: #2A2927; color: #777777;
        }
        QTextBrowser a { color: #6BC260; text-decoration: none; }

        QPushButton {
            background-color: #232220; border: 1px solid #3A3937; border-radius: 4px;
            color: #FFFFFF; padding: 6px 14px; min-height: 20px; font-weight: normal;
        }
        QPushButton:hover { background-color: #32312F; border-color: #4A4946; }
        QPushButton:pressed { background-color: #3E3D3A; border-color: #4A4946; }
        QPushButton:checked { background-color: #6BC260; border-color: #6BC260; color: #FFFFFF; }
        QPushButton:checked:hover { background-color: #59A84F; border-color: #59A84F; }
        QPushButton:default { background-color: #6BC260; border: none; color: #FFFFFF; font-weight: 600; }
        QPushButton:default:hover { background-color: #59A84F; }
        QPushButton:default:pressed { background-color: #4C9443; }
        QPushButton:disabled { background-color: #1B1A19; border-color: #2A2927; color: #777777; }
        QPushButton:flat { background: transparent; border: none; color: #6BC260; }
        QPushButton:flat:hover { background-color: #232220; }

        QToolButton { background: transparent; border: none; border-radius: 3px; padding: 3px; color: #FFFFFF; }
        QToolButton:hover { background-color: #32312F; }
        QToolButton:pressed { background-color: #3E3D3A; }
        QToolButton:checked { background-color: #6BC260; color: #FFFFFF; }

        QGroupBox {
            background-color: #232220; border: 1px solid #3A3937; border-radius: 4px;
            margin-top: 16px; padding: 10px 8px 8px 8px; color: #FFFFFF;
        }
        QGroupBox::title {
            subcontrol-origin: margin; subcontrol-position: top left;
            left: 10px; padding: 0 5px; color: #FFFFFF; background-color: #1B1A19;
        }

        QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit, QTimeEdit, QDateTimeEdit {
            background-color: #1B1A19; border: 1px solid #3A3937; border-radius: 3px;
            color: #FFFFFF; padding: 4px 8px; min-height: 20px;
            selection-background-color: #6BC260; selection-color: #FFFFFF;
        }
        QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover,
        QDateEdit:hover, QTimeEdit:hover, QDateTimeEdit:hover { border-color: #4A4946; }
        QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus,
        QDateEdit:focus, QTimeEdit:focus, QDateTimeEdit:focus { border-color: #6BC260; }
        QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled,
        QDateEdit:disabled, QTimeEdit:disabled, QDateTimeEdit:disabled {
            background-color: #232220; border-color: #2A2927; color: #777777;
        }
        QComboBox::drop-down { border: none; width: 22px; }
        QComboBox QAbstractItemView, QComboBox QListView {
            background-color: #232220; color: #FFFFFF; border: 1px solid #3A3937;
            selection-background-color: #3E3D3A; selection-color: #FFFFFF;
            outline: 0; padding: 2px;
        }

        QListWidget, QListView, QTreeWidget, QTableWidget, QTableView {
            background-color: #232220; border: 1px solid #3A3937; border-radius: 4px;
            color: #FFFFFF; outline: 0; padding: 2px;
        }
        QListWidget::item, QListView::item, QTreeWidget::item {
            padding: 6px 8px; border-radius: 3px; margin: 1px;
        }
        QListWidget::item:hover, QListView::item:hover, QTreeWidget::item:hover { background-color: #32312F; }
        QListWidget::item:selected, QListView::item:selected, QTreeWidget::item:selected {
            background-color: #3E3D3A; color: #FFFFFF;
        }
        QListWidget::item:selected:!active, QListView::item:selected:!active,
        QTreeWidget::item:selected:!active { background-color: #32312F; color: #FFFFFF; }
        QTableWidget::item, QTableView::item { padding: 5px; border: none; }
        QTableWidget::item:selected, QTableView::item:selected { background-color: #3E3D3A; color: #FFFFFF; }
        QTableWidget, QTableView { gridline-color: #32312F; alternate-background-color: #1F1E1C; }
        QHeaderView::section {
            background-color: #1B1A19; color: #FFFFFF; border: none;
            border-bottom: 1px solid #3A3937; border-right: 1px solid #3A3937;
            padding: 6px 8px;
        }
        QTableCornerButton::section { background-color: #232220; border: none; }

        QTabWidget::pane { background-color: #232220; border: 1px solid #3A3937; border-radius: 4px; }
        QTabBar::tab {
            background-color: #232220; border: 1px solid #181716; border-bottom: 2px solid #181716;
            border-top-left-radius: 3px; border-top-right-radius: 3px;
            color: #9E9E9E; padding: 7px 15px; margin-right: 1px;
        }
        QTabBar::tab:hover { background-color: #32312F; color: #FFFFFF; }
        QTabBar::tab:selected { background-color: #3E3D3A; border-bottom: 2px solid #6BC260; color: #FFFFFF; }
        QTabBar::tab:disabled { color: #777777; }
        QTabBar QToolButton {
            background-color: #232220; border: 1px solid #181716; border-radius: 3px; color: #9E9E9E;
        }
        QTabBar QToolButton:hover { background-color: #32312F; color: #FFFFFF; }

        QLabel { background: transparent; color: #FFFFFF; }
        QLabel#NetStatus {
            background-color: #232220; border: 1px solid #3A3937; border-radius: 3px;
            padding: 4px 10px; color: #FFFFFF;
        }
        QLabel#NetStatus[state="online"] { border-color: #6BC260; color: #FFFFFF; }
        QLabel#NetStatus[state="pending"] { border-color: #E5A93B; color: #FFFFFF; }
        QLabel#NetStatus[state="offline"] { border-color: #777777; color: #9E9E9E; }

        QCheckBox, QRadioButton { color: #FFFFFF; spacing: 8px; background: transparent; }
        QCheckBox::indicator, QRadioButton::indicator {
            width: 16px; height: 16px; border: 1px solid #6B6966;
            border-radius: 3px; background-color: #1B1A19;
        }
        QRadioButton::indicator { border-radius: 8px; }
        QCheckBox::indicator:hover, QRadioButton::indicator:hover { border-color: #6BC260; }
        QCheckBox::indicator:checked, QRadioButton::indicator:checked {
            background-color: #6BC260; border-color: #6BC260;
        }
        QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {
            background-color: #232220; border-color: #2A2927;
        }

        QProgressBar {
            background-color: #3A3937; border: none; border-radius: 2px;
            text-align: center; color: transparent; min-height: 6px; max-height: 6px;
        }
        QProgressBar::chunk { background-color: #6BC260; border-radius: 2px; }

        QSlider::groove:horizontal { height: 4px; background: #3A3937; border-radius: 2px; }
        QSlider::sub-page:horizontal { background: #6BC260; border-radius: 2px; }
        QSlider::handle:horizontal {
            background: #6BC260; border: 1px solid #59A84F;
            width: 12px; margin: -5px 0; border-radius: 2px;
        }
        QSlider::handle:horizontal:hover { background: #59A84F; }

        QScrollArea { border: none; background: transparent; }
        QScrollBar:vertical { background: #1B1A19; width: 12px; margin: 0; border-left: 1px solid #2A2927; }
        QScrollBar::handle:vertical { background: #4A4946; border-radius: 2px; min-height: 28px; margin: 2px; }
        QScrollBar::handle:vertical:hover { background: #6B6966; }
        QScrollBar:horizontal { background: #1B1A19; height: 12px; margin: 0; border-top: 1px solid #2A2927; }
        QScrollBar::handle:horizontal { background: #4A4946; border-radius: 2px; min-width: 28px; margin: 2px; }
        QScrollBar::handle:horizontal:hover { background: #6B6966; }
        QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
        QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

        QMenu { background-color: #232220; border: 1px solid #3A3937; color: #FFFFFF; padding: 4px; }
        QMenu::item { background: transparent; border-radius: 3px; padding: 6px 20px 6px 24px; }
        QMenu::item:selected { background-color: #3E3D3A; color: #FFFFFF; }
        QMenu::item:disabled { color: #777777; }
        QMenu::separator { height: 1px; background: #3A3937; margin: 4px 8px; }
        QMenu::indicator {
            width: 14px; height: 14px; margin-left: 5px;
            border: 1px solid #6B6966; border-radius: 3px; background-color: #1B1A19;
        }
        QMenu::indicator:checked { background-color: #6BC260; border-color: #6BC260; }
        QToolTip { background-color: #32312F; color: #FFFFFF; border: 1px solid #4A4946; padding: 4px 8px; }

        QFrame.HubSessionCard {
            background-color: #232220; border: 1px solid #3A3937;
            border-radius: 4px; margin-bottom: 10px;
        }
        QFrame.HubSessionCard:hover { border-color: #6BC260; }
        QFrame#HubHeader { background-color: #232220; border-bottom: 1px solid #181716; }
        QFrame#HubHeader QLabel { background: transparent; color: #FFFFFF; }
        QFrame#HubAppBar {
            background-color: #232220; border-bottom: 1px solid #181716; border-radius: 0;
        }
        QFrame#HubAppBar QLabel { background: transparent; color: #FFFFFF; }
        QFrame#HubAppBar QPushButton {
            background-color: #32312F; border: 1px solid #181716; border-radius: 4px;
            color: #FFFFFF; padding: 6px 14px;
        }
        QFrame#HubAppBar QPushButton:hover { background-color: #3E3D3A; border-color: #4A4946; }
        QFrame#HubAppBar QPushButton:pressed { background-color: #181716; }

        /* The graphite navigation column: the ds lists in t2t, rooms and Fields. */
        QListWidget#dsList {
            background-color: #232220; border: 1px solid #181716; border-radius: 3px;
            outline: 0; padding: 3px; color: #9E9E9E;
        }
        QListWidget#dsList::item {
            background: transparent; border: none; border-left: 2px solid transparent;
            border-radius: 2px; color: #9E9E9E; padding: 6px 8px; margin: 1px;
        }
        QListWidget#dsList::item:hover { background-color: #32312F; color: #FFFFFF; }
        QListWidget#dsList::item:selected {
            background-color: #3E3D3A; border-left: 2px solid #6BC260; color: #FFFFFF;
        }
        QListWidget#dsList::item:selected:!active { background-color: #32312F; color: #FFFFFF; }
        QListWidget#dsList::item:disabled { color: #777777; }
        QListWidget#dsList QScrollBar:vertical { background: #1B1A19; width: 10px; border: none; }
        QListWidget#dsList QScrollBar::handle:vertical {
            background: #4A4946; border-radius: 2px; min-height: 24px; margin: 1px;
        }
        QListWidget#dsList QScrollBar::handle:vertical:hover { background: #6B6966; }
        QListWidget#dsList QScrollBar::add-line, QListWidget#dsList QScrollBar::sub-line { height: 0; }
        QLabel#dsCategory {
            color: #9E9E9E; font-size: 11px; font-weight: 700; letter-spacing: 1px;
            padding: 8px 10px 2px 10px; background: transparent;
        }

        QDialogButtonBox QPushButton { min-width: 88px; }
        QStatusBar { background-color: #1B1A19; color: #9E9E9E; border-top: 1px solid #2A2927; }
        QStatusBar::item { border: none; }
        QToolBar { background-color: #1B1A19; border: none; border-bottom: 1px solid #2A2927; spacing: 6px; padding: 4px; }
        QAbstractScrollArea::corner { background: #1B1A19; }
        QSizeGrip { background: transparent; width: 12px; height: 12px; }
        QSplitter::handle { background-color: #3A3937; width: 1px; height: 1px; }
        QSplitter::handle:hover { background-color: #6BC260; }
    """,
    "Chinatown": """
        /* Chinatown: a lacquered tea-house after dark.
           The shell is a warm near-black burgundy (#140D0E..#1A1011) with a
           soft redwood glow in the upper-left corner; every surface above it
           is smoked chestnut (#231618..#2B1B1D) behind a 1 px bronze hairline.
           Amber (#E89B3C..#F5B041) is the action light, sakura (#F2A6B3) is
           reserved for badges, checked states and links, and the only green
           in the sheet is the warm jade of a live connection (#52B788). */
        QWidget { background: transparent; color: #F5EBE1; font-family: 'Segoe UI', 'Arial', sans-serif; font-weight: normal; }
        QMainWindow, QDialog, QMessageBox, #FiShell {
            background: qradialgradient(cx: 0.20, cy: -0.05, radius: 1.25, fx: 0.20, fy: -0.05,
                stop: 0 #1A1011, stop: 0.38 #180F10, stop: 0.72 #160E0F, stop: 1 #140D0E);
            color: #F5EBE1; font-family: 'Segoe UI', 'Arial', sans-serif; font-weight: normal;
        }
        QTextBrowser, QTextEdit, QPlainTextEdit, QLineEdit {
            background-color: rgba(43, 27, 29, 0.82); border: 1px solid #4A332D;
            border-radius: 10px; color: #F5EBE1; padding: 7px 10px;
            selection-background-color: rgba(232, 155, 60, 0.35); selection-color: #FFF7EE;
        }
        QTextBrowser { padding: 6px; }
        QTextBrowser:hover, QTextEdit:hover, QPlainTextEdit:hover, QLineEdit:hover { border-color: rgba(245, 176, 65, 0.42); }
        QTextBrowser:focus, QTextEdit:focus, QPlainTextEdit:focus, QLineEdit:focus {
            border: 1px solid #E89B3C; background-color: rgba(43, 27, 29, 0.94);
        }
        QTextBrowser:disabled, QTextEdit:disabled, QPlainTextEdit:disabled, QLineEdit:disabled {
            color: #7A6257; border-color: #3A2825; background-color: rgba(26, 16, 17, 0.72);
        }

        QPushButton {
            background: qlineargradient(x1: 0, y1: 0, x2: 0, y2: 1,
                stop: 0 #2E1D1F, stop: 1 #231618);
            border: 1px solid rgba(245, 176, 65, 0.24); border-radius: 9px;
            color: #F5EBE1; padding: 7px 16px; min-height: 20px; font-weight: normal;
        }
        QPushButton:hover { background: qlineargradient(x1: 0, y1: 0, x2: 0, y2: 1, stop: 0 #3A2427, stop: 1 #2B1B1D); border-color: rgba(245, 176, 65, 0.46); }
        QPushButton:pressed { background: #3E2629; border-color: rgba(242, 166, 179, 0.48); }
        QPushButton:checked { background-color: rgba(242, 166, 179, 0.13); border-color: rgba(242, 166, 179, 0.52); color: #FFF3F5; }
        QPushButton:default {
            background: qlineargradient(x1: 0, y1: 0, x2: 0, y2: 1, stop: 0 #F5B041, stop: 1 #E89B3C);
            border: none; color: #1A1011; font-weight: 600;
        }
        QPushButton:default:hover { background: #F7BE63; }
        QPushButton:default:pressed { background: #D68A2F; }
        QPushButton:disabled { background-color: rgba(26, 16, 17, 0.66); border-color: #3A2825; color: #7A6257; }
        QPushButton:flat { background: transparent; border: none; color: #D8B99A; }
        QPushButton:flat:hover { background-color: rgba(245, 176, 65, 0.08); color: #F5EBE1; }
        QToolButton { background: transparent; border: none; border-radius: 7px; padding: 4px; color: #D8B99A; }
        QToolButton:hover { background-color: rgba(232, 155, 60, 0.12); color: #F5EBE1; }
        QToolButton:pressed { background-color: rgba(232, 155, 60, 0.20); }

        QGroupBox {
            background-color: rgba(35, 22, 24, 0.72); border: 1px solid #4A332D;
            border-radius: 10px; margin-top: 16px; padding: 14px 12px 10px 12px; color: #A68E80;
        }
        QGroupBox::title {
            subcontrol-origin: margin; subcontrol-position: top left;
            left: 12px; padding: 0 6px; color: #C9A88C; background-color: #1A1011;
        }

        QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit, QTimeEdit, QDateTimeEdit {
            background-color: rgba(43, 27, 29, 0.82); border: 1px solid #4A332D;
            border-radius: 10px; color: #F5EBE1; padding: 5px 10px; min-height: 20px;
            selection-background-color: rgba(232, 155, 60, 0.35); selection-color: #FFF7EE;
        }
        QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover,
        QDateEdit:hover, QTimeEdit:hover, QDateTimeEdit:hover { border-color: rgba(245, 176, 65, 0.42); }
        QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus,
        QDateEdit:focus, QTimeEdit:focus, QDateTimeEdit:focus { border-color: #E89B3C; }
        QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled,
        QDateEdit:disabled, QTimeEdit:disabled, QDateTimeEdit:disabled {
            color: #7A6257; border-color: #3A2825; background-color: rgba(26, 16, 17, 0.72);
        }
        QComboBox::drop-down { border: none; width: 24px; }
        QComboBox QAbstractItemView, QComboBox QListView {
            background-color: #231618; color: #F5EBE1; border: 1px solid #4A332D;
            border-radius: 9px; selection-background-color: rgba(232, 155, 60, 0.18);
            selection-color: #FFF7EE; outline: 0; padding: 4px;
        }
        QSpinBox::up-button, QSpinBox::down-button,
        QDoubleSpinBox::up-button, QDoubleSpinBox::down-button { width: 0px; border: none; }

        QListWidget, QListView, QTreeWidget, QTableWidget, QTableView {
            background-color: rgba(35, 22, 24, 0.74); border: 1px solid #4A332D;
            border-radius: 11px; color: #F5EBE1; outline: 0; padding: 4px;
        }
        QListWidget::item, QListView::item, QTreeWidget::item { padding: 8px 10px; border-radius: 7px; margin: 1px 2px; }
        QListWidget::item:hover, QListView::item:hover, QTreeWidget::item:hover { background-color: #2B1B1D; color: #FFF7EE; }
        QListWidget::item:selected, QListView::item:selected, QTreeWidget::item:selected {
            background-color: rgba(232, 155, 60, 0.17); color: #FFFFFF;
        }
        QListWidget::item:selected:!active, QListView::item:selected:!active, QTreeWidget::item:selected:!active {
            background-color: rgba(242, 166, 179, 0.10); color: #E8D4C2;
        }
        QListWidget::item:pressed, QListView::item:pressed, QTreeWidget::item:pressed { background-color: rgba(232, 155, 60, 0.24); }
        QTableWidget::item, QTableView::item { padding: 6px; border: none; }
        QTableWidget::item:selected, QTableView::item:selected { background-color: rgba(232, 155, 60, 0.20); color: #FFFFFF; }
        QTableWidget, QTableView { gridline-color: #3A2825; alternate-background-color: rgba(26, 16, 17, 0.55); }
        QHeaderView::section {
            background-color: rgba(26, 16, 17, 0.72); color: #C9A88C; border: none;
            border-bottom: 1px solid #4A332D; border-right: 1px solid #3A2825; padding: 7px 10px;
        }
        QHeaderView::section:hover { background-color: #2B1B1D; color: #F5EBE1; }
        QTableCornerButton::section { background-color: #231618; border: none; }

        QTabWidget::pane { border: none; background: transparent; margin-top: 4px; }
        QTabBar::tab {
            background: transparent; border: none; border-bottom: 2px solid transparent;
            border-radius: 7px; color: #A68E80; padding: 8px 13px; margin-right: 3px;
        }
        QTabBar::tab:hover { background: rgba(245, 176, 65, 0.07); color: #F5EBE1; }
        QTabBar::tab:selected { background: rgba(232, 155, 60, 0.10); border-bottom: 2px solid #E89B3C; color: #FFF7EE; }
        QTabBar::tab:disabled { color: #6F5A4F; }
        QTabBar QToolButton { background-color: #2B1B1D; border: 1px solid #4A332D; border-radius: 6px; color: #C9A88C; }
        QTabBar QToolButton:hover { background-color: #3A2427; color: #FFF7EE; }

        QLabel { background: transparent; color: #F5EBE1; }
        QLabel#NetStatus {
            background-color: rgba(43, 27, 29, 0.72); border: 1px solid #4A332D;
            border-radius: 9px; padding: 4px 12px; color: #A68E80;
        }
        QLabel#NetStatus[state="online"] {
            background-color: rgba(82, 183, 136, 0.12); border-color: rgba(82, 183, 136, 0.46); color: #8FD6B4;
        }
        QLabel#NetStatus[state="pending"] {
            background-color: rgba(232, 155, 60, 0.13); border-color: rgba(232, 155, 60, 0.48); color: #F5B041;
        }
        QLabel#NetStatus[state="offline"] {
            background-color: rgba(43, 27, 29, 0.72); border-color: #4A332D; color: #A68E80;
        }
        QCheckBox, QRadioButton { color: #F5EBE1; spacing: 8px; background: transparent; }
        QCheckBox::indicator, QRadioButton::indicator {
            width: 16px; height: 16px; border: 1px solid #6B4A3C;
            border-radius: 4px; background-color: #1A1011;
        }
        QRadioButton::indicator { border-radius: 8px; }
        QCheckBox::indicator:hover, QRadioButton::indicator:hover { border-color: #F5B041; }
        QCheckBox::indicator:checked, QRadioButton::indicator:checked {
            background-color: #E89B3C; border-color: #F5B041;
        }
        QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {
            background-color: #231618; border-color: #3A2825;
        }

        QProgressBar {
            background-color: #3A2825; border: none; border-radius: 3px;
            text-align: center; color: #F5EBE1; min-height: 8px;
        }
        QProgressBar::chunk {
            background: qlineargradient(x1: 0, y1: 0, x2: 1, y2: 0, stop: 0 #E89B3C, stop: 1 #F5B041);
            border-radius: 3px;
        }

        QSlider::groove:horizontal { height: 4px; background: #3A2825; border-radius: 2px; }
        QSlider::sub-page:horizontal { background: #E89B3C; border-radius: 2px; }
        QSlider::handle:horizontal {
            background: #F5EBE1; border: 1px solid #E89B3C;
            width: 14px; margin: -6px 0; border-radius: 7px;
        }
        QSlider::handle:horizontal:hover { background: #FFF7EE; border-color: #F5B041; }

        QScrollArea { border: none; background: transparent; }
        QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
        QScrollBar::handle:vertical { background: #5A3B31; border-radius: 5px; min-height: 28px; }
        QScrollBar::handle:vertical:hover { background: #A66B3E; }
        QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
        QScrollBar::handle:horizontal { background: #5A3B31; border-radius: 5px; min-width: 28px; }
        QScrollBar::handle:horizontal:hover { background: #A66B3E; }
        QScrollBar::add-line, QScrollBar::sub-line { width: 0px; height: 0px; }
        QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

        QMenu {
            background-color: #231618; border: 1px solid #4A332D; border-radius: 10px;
            color: #F5EBE1; padding: 6px;
        }
        QMenu::item { background: transparent; border-radius: 7px; padding: 7px 18px; }
        QMenu::item:selected { background-color: rgba(232, 155, 60, 0.15); color: #FFF7EE; }
        QMenu::item:disabled { color: #6F5A4F; }
        QMenu::separator { height: 1px; background: #4A332D; margin: 4px 8px; }
        QMenu::indicator {
            width: 14px; height: 14px; margin-left: 4px; border: 1px solid #6B4A3C;
            border-radius: 4px; background-color: #1A1011;
        }
        QMenu::indicator:exclusive { border-radius: 7px; }
        QMenu::indicator:checked { background-color: #E89B3C; border-color: #F5B041; }
        QMenu::indicator:disabled { background-color: #231618; border-color: #3A2825; }
        QToolTip {
            background-color: #2B1B1D; border: 1px solid rgba(242, 166, 179, 0.30);
            border-radius: 7px; color: #F5EBE1; padding: 5px 9px;
        }

        QFrame.HubSessionCard {
            background: qlineargradient(x1: 0, y1: 0, x2: 0, y2: 1, stop: 0 #2B1B1D, stop: 1 #231618);
            border: 1px solid #4A332D; border-top: 1px solid rgba(245, 176, 65, 0.34);
            border-radius: 11px; margin-bottom: 10px;
        }
        QFrame.HubSessionCard:hover { border-color: rgba(245, 176, 65, 0.52); }
        QFrame#HubHeader, QFrame#HubAppBar {
            background-color: rgba(26, 16, 17, 0.92);
            border-bottom: 1px solid #4A332D;
        }
        QFrame#HubHeader QLabel, QFrame#HubAppBar QLabel { background: transparent; color: #F5EBE1; }
        QPushButton#AppAbout {
            background-color: transparent; border: 1px solid #4A332D; border-radius: 9px;
            color: #C9A88C; padding: 6px 14px;
        }
        QPushButton#AppAbout:hover { background-color: rgba(245, 176, 65, 0.08); border-color: rgba(245, 176, 65, 0.42); color: #F5EBE1; }
        QPushButton#AppAbout:pressed { background-color: rgba(245, 176, 65, 0.14); }

        QDialogButtonBox QPushButton { min-width: 88px; }
        QStatusBar { background-color: rgba(26, 16, 17, 0.72); color: #A68E80; border-top: 1px solid #3A2825; }
        QStatusBar::item { border: none; }
        QToolBar { background-color: transparent; border: none; border-bottom: 1px solid #3A2825; spacing: 6px; padding: 4px; }
        QAbstractScrollArea::corner { background: transparent; }
        QSizeGrip { background: transparent; width: 12px; height: 12px; }
        QTextBrowser a { color: #F2A6B3; text-decoration: none; }
        QSplitter::handle { background-color: #3A2825; width: 2px; }
        QSplitter::handle:hover { background-color: #E89B3C; }
    """,
    "Dark": "",
    "Dark Blue": "",
}

THEMES["Dark"] = THEMES["Darkness"]
THEMES["Dark Blue"] = THEMES["Side Black"]

THEME_NAMES = (
    "GrayClassic",
    "Toxic Green",
    "Darkness",
    "Sunshine",
    "Side Black",
    "Modern-like",
    "Dark10's",
    "Chinatown",
)
DARK10_THEME = "Dark10's"
CHINATOWN_THEME = "Chinatown"
DEFAULT_THEME = "Modern-like"

DEFAULT_CUSTOM_THEME: dict = {
    "bg": "#0c0f14",
    "surface": "#161b24",
    "text": "#e6edf3",
    "accent": "#22d3ee",
    "radius": 8,
    "dark": True,
}
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_active_custom_theme: dict | None = None


def _safe_hex(value: object, fallback: str) -> str:
    txt = str(value or "").strip()
    return txt.lower() if _HEX_COLOR_RE.match(txt) else fallback


def _mix_hex(c1: str, c2: str, t: float) -> str:
    """Linear RGB blend between two #RRGGBB colors."""
    a = int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16)
    b = int(c2[1:3], 16), int(c2[3:5], 16), int(c2[5:7], 16)
    r = max(0, min(255, int(round(a[0] + (b[0] - a[0]) * t))))
    g = max(0, min(255, int(round(a[1] + (b[1] - a[1]) * t))))
    bl = max(0, min(255, int(round(a[2] + (b[2] - a[2]) * t))))
    return f"#{r:02x}{g:02x}{bl:02x}"


def clean_custom_theme(spec: object) -> dict:
    """Validate and normalize a user-created custom theme specification."""
    src = spec if isinstance(spec, dict) else {}
    try:
        radius = max(0, min(16, int(src.get("radius", DEFAULT_CUSTOM_THEME["radius"]))))
    except (TypeError, ValueError):
        radius = DEFAULT_CUSTOM_THEME["radius"]
    return {
        "bg": _safe_hex(src.get("bg"), DEFAULT_CUSTOM_THEME["bg"]),
        "surface": _safe_hex(src.get("surface"), DEFAULT_CUSTOM_THEME["surface"]),
        "text": _safe_hex(src.get("text"), DEFAULT_CUSTOM_THEME["text"]),
        "accent": _safe_hex(src.get("accent"), DEFAULT_CUSTOM_THEME["accent"]),
        "radius": radius,
        "dark": bool(src.get("dark", DEFAULT_CUSTOM_THEME["dark"])),
    }


def build_custom_theme_qss(spec: object) -> str:
    """Build a complete Qt stylesheet from a validated custom theme dict."""
    s = clean_custom_theme(spec)
    bg = s["bg"]
    surf = s["surface"]
    text = s["text"]
    acc = s["accent"]
    rad = int(s["radius"])
    border = _mix_hex(surf, text, 0.22)
    hover = _mix_hex(surf, acc, 0.20)
    header = _mix_hex(bg, surf, 0.55)
    muted = _mix_hex(surf, text, 0.55)
    btn_text = "#061018" if s["dark"] else "#ffffff"
    return f"""
        QMainWindow, QWidget, QDialog, QMessageBox {{ background-color: {bg}; color: {text}; font-family: 'Segoe UI', 'Inter', sans-serif; }}
        QTextBrowser, QTextEdit, QLineEdit, QListWidget, QPlainTextEdit {{
            background-color: {surf}; border: 1px solid {border}; color: {text};
            border-radius: {rad}px; padding: 5px;
            selection-background-color: {acc}; selection-color: {btn_text};
        }}
        QTextBrowser a {{ color: {acc}; text-decoration: none; }}
        QPushButton {{
            background-color: {surf}; border: 1px solid {border}; color: {text};
            padding: 5px 12px; border-radius: {rad}px;
        }}
        QPushButton:hover {{ background-color: {hover}; border-color: {acc}; }}
        QPushButton:checked {{ background-color: {acc}; color: {btn_text}; border-color: {acc}; }}
        QPushButton:disabled {{ color: {muted}; border-color: {border}; }}
        QGroupBox {{ border: 1px solid {border}; margin-top: 16px; color: {text}; border-radius: {rad}px; }}
        QGroupBox::title {{ subcontrol-origin: margin; subcontrol-position: top left; left: 8px; padding: 0 4px; }}
        QComboBox, QSpinBox {{ background-color: {surf}; color: {text}; border: 1px solid {border}; border-radius: {rad}px; padding: 3px 6px; }}
        QTabWidget::pane {{ border: 1px solid {border}; border-radius: {rad}px; }}
        QTabBar::tab {{ background: {surf}; border: 1px solid {border}; color: {muted}; padding: 6px 12px; border-radius: {max(0, rad - 2)}px; margin-right: 2px; }}
        QTabBar::tab:selected {{ background: {hover}; color: {text}; border-bottom: 2px solid {acc}; }}
        QLabel {{ color: {text}; }}
        QProgressBar {{ border: 1px solid {border}; border-radius: {rad}px; text-align: center; color: {text}; background: {surf}; }}
        QProgressBar::chunk {{ background-color: {acc}; border-radius: {max(0, rad - 2)}px; }}
        QFrame.HubSessionCard {{ border: 1px solid {border}; border-radius: {rad}px; background-color: {surf}; margin-bottom: 10px; }}
        QFrame#HubHeader {{ background-color: {header}; border-bottom: 1px solid {border}; }}
    """


CUSTOM_THEME_NAME_MAX = 40


def clean_custom_theme_name(name: object, fallback: str = "") -> str:
    """Trim a theme name to what the picker and the account file can carry."""
    text = "".join(ch for ch in str(name or "") if ch.isprintable())
    text = " ".join(text.split())[:CUSTOM_THEME_NAME_MAX].strip()
    if text:
        return text
    fallback = " ".join(str(fallback or "").split())[:CUSTOM_THEME_NAME_MAX].strip()
    return fallback


def clean_custom_theme_library(entries: object) -> list[dict]:
    """Validate saved named themes and drop duplicate or malformed rows."""
    if not isinstance(entries, (list, tuple)):
        return []
    cleaned: list[dict] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = clean_custom_theme_name(entry.get("name"))
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        cleaned.append({"name": name, **clean_custom_theme(entry)})
    return cleaned


def find_custom_theme(entries: object, name: object) -> dict | None:
    """Return one saved theme (name plus palette) by case-insensitive name."""
    wanted = clean_custom_theme_name(name).casefold()
    if not wanted:
        return None
    for entry in clean_custom_theme_library(entries):
        if entry["name"].casefold() == wanted:
            return dict(entry)
    return None


def upsert_custom_theme(entries: object, name: object, spec: object) -> list[dict]:
    """Add a named theme or update the existing one without changing its slot."""
    clean_name = clean_custom_theme_name(name)
    if not clean_name:
        return clean_custom_theme_library(entries)
    entry = {"name": clean_name, **clean_custom_theme(spec)}
    result: list[dict] = []
    replaced = False
    for saved in clean_custom_theme_library(entries):
        if saved["name"].casefold() == clean_name.casefold():
            if not replaced:
                result.append(entry)
                replaced = True
            continue
        result.append(saved)
    if not replaced:
        result.append(entry)
    return result


def remove_custom_theme(entries: object, name: object) -> list[dict]:
    """Drop one saved theme by name, keeping every other palette intact."""
    wanted = clean_custom_theme_name(name).casefold()
    if not wanted:
        return clean_custom_theme_library(entries)
    return [
        entry
        for entry in clean_custom_theme_library(entries)
        if entry["name"].casefold() != wanted
    ]


def account_custom_theme(account) -> dict | None:
    """The active custom palette for an account, if one should be applied.

    Named palettes live in ``account.custom_themes`` and the active name is
    kept in ``account.theme``.  ``account.custom_theme`` remains the palette of
    the last applied theme for older accounts and as a fast fallback.
    """
    if account is None:
        return None
    name = str(getattr(account, "theme", "") or "")
    saved = find_custom_theme(getattr(account, "custom_themes", []), name)
    if saved is not None:
        return clean_custom_theme(saved)
    active = getattr(account, "custom_theme", None)
    if isinstance(active, dict) and active:
        return clean_custom_theme(active)
    return None

ACCENT_JOIN = "#6bc1f7"
ACCENT_CREATE = "#4CAF50"
ACCENT_NICK_DEFAULT = "#00FF41"
ACCENT_HUB_NICK = "#6bc1f7"
STATUS_ONLINE = "#4CAF50"
STATUS_DND = "#FF9800"
STATUS_BUSY = "#F44336"


_THEME_ALIASES = {
    "Dark": "Darkness",
    "Dark Blue": "Side Black",
    "qTox": "Side Black",
    "Classic": "GrayClassic",
    "Brutalist": "Toxic Green",
    "Modern": "Modern-like",
    "ModernLike": "Modern-like",
    "Dark10": DARK10_THEME,
    "Dark10s": DARK10_THEME,
    "China Town": CHINATOWN_THEME,
    "China": CHINATOWN_THEME,
}
_BUILTIN_THEME_KEYS = frozenset(
    name.casefold() for name in (*THEMES, *_THEME_ALIASES)
)


def is_builtin_theme_name(name: str) -> bool:
    """Whether a custom theme may not reuse this name."""
    cleaned = clean_custom_theme_name(name).casefold()
    return bool(cleaned) and cleaned in _BUILTIN_THEME_KEYS


def normalize_theme(name: str) -> str:
    name = _THEME_ALIASES.get(name, name)
    return name if name in THEMES and THEMES[name] else DEFAULT_THEME


def _with_font(stylesheet: str, family: str) -> str:
    """Replace every ``font-family`` declaration with the chosen family.

    The themes hardcode fonts (Consolas in Brutalist, Segoe UI in Classic).
    A user font set through ``QApplication.setFont`` loses against those rules,
    so the family is substituted into the sheet instead of appended: appending
    a universal ``*`` rule would lose on specificity.
    """
    family = (family or "").strip().replace("\\", "\\\\").replace("'", "\\'")
    if not family:
        return stylesheet
    declaration = f"font-family: '{family}';"
    patched = re.sub(r"font-family\s*:[^;]*;", declaration, stylesheet)
    if "font-family" not in patched:
        patched += f"\nQWidget, QDialog, QMainWindow {{ {declaration} }}\n"
    return patched


# Dark10's is a graphite theme end to end: the navigation, the canvas and the
# working panels all use dark surfaces, so it belongs to the dark set too.
# Chinatown is dark burgundy with warm light, not a light theme either.
DARK_THEMES = frozenset(
    {"Modern-like", "Darkness", "Side Black", "Toxic Green", DARK10_THEME, CHINATOWN_THEME}
)

_current_theme = DEFAULT_THEME


def current_theme() -> str:
    return _current_theme


def is_dark_theme(name: str = "") -> bool:
    if not name and _active_custom_theme is not None:
        return bool(_active_custom_theme.get("dark", True))
    return normalize_theme(name or _current_theme) in DARK_THEMES


MODERN_THEMES = frozenset({"Modern-like"})


def avatars_enabled() -> bool:
    """Avatar tiles belong to the three icon-led themes; the classics show none.

    The old themes were chosen for their colours, and a column of tiles next to
    every nickname is not part of their look — the picture stays available on
    the profile card, where it is always shown.  Dark10's asks for square
    avatars with barely rounded corners, which ``dsstyle.member_icon`` draws;
    Chinatown softens the tile into a lacquer plaque.
    """
    return is_modern_theme() or is_dark10_theme() or is_chinatown_theme()


def is_modern_theme(name: str = "") -> bool:
    if not name and _active_custom_theme is not None:
        return False
    return normalize_theme(name or _current_theme) in MODERN_THEMES


def is_dark10_theme(name: str = "") -> bool:
    """A fully graphite Fusion-era sheet with square avatars."""
    if not name and _active_custom_theme is not None:
        return False
    return normalize_theme(name or _current_theme) == DARK10_THEME


def is_chinatown_theme(name: str = "") -> bool:
    """The lacquered burgundy sheet with its own amber line-art icon family."""
    if not name and _active_custom_theme is not None:
        return False
    return normalize_theme(name or _current_theme) == CHINATOWN_THEME


_last_stylesheet = ""
_last_font_family: str | None = None
_default_font: QFont | None = None


COMPACTED_QSS = """
QPushButton { padding: 2px 7px; }
QLineEdit, QTextEdit, QTextBrowser, QPlainTextEdit { padding: 2px 4px; }
QListWidget::item { padding: 2px 4px; }
QTabBar::tab { padding: 3px 8px; }
"""


def apply_theme(
    app,
    theme_name: str,
    font_family: str = "",
    custom_theme: dict | None = None,
    compacted: bool = False,
) -> None:
    global _last_stylesheet, _current_theme, _active_custom_theme
    if isinstance(custom_theme, dict) and custom_theme:
        spec = clean_custom_theme(custom_theme)
        _active_custom_theme = spec
        _current_theme = normalize_theme(theme_name or DEFAULT_THEME)
        sheet = _with_font(build_custom_theme_qss(spec), font_family)
        motion.set_theme(app, "Darkness" if spec["dark"] else "GrayClassic")
    else:
        _active_custom_theme = None
        key = normalize_theme(theme_name or DEFAULT_THEME)
        _current_theme = key
        sheet = _with_font(THEMES.get(key, THEMES[DEFAULT_THEME]), font_family)
        motion.set_theme(app, key)
    if compacted:
        sheet = sheet + "\n" + COMPACTED_QSS
    if sheet == _last_stylesheet and app.styleSheet() == sheet:
        return
    app.setStyleSheet(sheet)
    _last_stylesheet = sheet
    try:
        from finet.ui import dsstyle

        dsstyle.refresh(app)
    except Exception:  # noqa: BLE001 - a restyle must never break a theme switch
        logger.debug("Restyling the frosted lists failed", exc_info=True)


def apply_interface_font(app, family: str) -> None:
    """Use an installed font family for every widget in the application.

    ``apply_theme`` already rewrites the stylesheet fonts; setting the
    application font as well covers menus, tooltips and message boxes, which
    are drawn by Qt without going through the theme sheet.
    """
    global _last_font_family, _default_font
    family = str(family or "").strip()
    if _default_font is None:
        _default_font = QFont(app.font())
    if family == _last_font_family:
        return
    if not family:
        app.setFont(QFont(_default_font))
        _last_font_family = ""
        return
    font = QFont(family)
    current = app.font()
    if current.pointSize() > 0:
        font.setPointSize(current.pointSize())
    app.setFont(font)
    _last_font_family = family
