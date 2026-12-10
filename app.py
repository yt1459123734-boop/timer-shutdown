# -*- coding: utf-8 -*-
"""
定时关机 (Timer Shutdown) —— 现代面板版

功能（对齐原易语言版并增强）:
  - 指定时间 / 倒计时 两种触发方式
  - 关机 / 重启 / 注销 / 睡眠 四种执行动作（原版有前三种）
  - 循环执行：重启/注销后下次启动自动重新布防；睡眠唤醒后重新布防
  - 随系统启动：写入 HKCU\\...\\Run（值名“定时关机”）
  - 保存设置到 exe 同目录 shutdown_config.ini（键名与原版一致）
  - 单实例、系统托盘、到期前 10 秒提醒
  - --dry-run 测试模式：只提示“本应执行…”，不会真的关机

仅适用于 Windows。
"""

import argparse
import configparser
import ctypes
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QLockFile, QEvent
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QDateTimeEdit, QFrame, QHBoxLayout,
    QLabel, QMainWindow, QMenu, QMessageBox, QPushButton, QSpinBox, QStackedWidget,
    QSystemTrayIcon, QVBoxLayout, QWidget,
)

try:
    import winreg
except ImportError:  # 非 Windows 平台仅作逻辑占位
    winreg = None

APP_NAME = "定时关机"
APP_VERSION = "1.0.0"
RUN_VALUE_NAME = "定时关机"
CONFIG_FILE = "shutdown_config.ini"
WARNING_SECONDS = 10  # 到期前提醒秒数

ACTIONS = {
    "logoff":   {"label": "注销", "symbol": "↪", "desc": "退出当前账户", "flags": 0x00000000},
    "shutdown": {"label": "关机", "symbol": "⏻", "desc": "关机并切断电源", "flags": 0x00000001 | 0x00000008},
    "restart":  {"label": "重启", "symbol": "↺", "desc": "重新启动计算机", "flags": 0x00000002},
    "sleep":    {"label": "睡眠", "symbol": "☾", "desc": "进入睡眠状态", "flags": None},
}
ACTION_ORDER = ["shutdown", "restart", "logoff", "sleep"]


# --------------------------------------------------------------------------
# 电源动作（ctypes 调系统 API）
# --------------------------------------------------------------------------

class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_ulonglong)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [
        ("PrivilegeCount", ctypes.c_ulong),
        ("Luid", _LUID),
        ("Attributes", ctypes.c_ulong),
    ]


def _enable_shutdown_privilege() -> bool:
    """提升当前进程的 SeShutdownPrivilege，使 ExitWindowsEx 可用。"""
    advapi32 = ctypes.windll.advapi32
    kernel32 = ctypes.windll.kernel32
    token = ctypes.c_void_p()
    TOKEN_ADJUST_PRIVILEGES = 0x20
    TOKEN_QUERY = 0x8
    ok = advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(),
        TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
        ctypes.byref(token),
    )
    if not ok:
        return False
    luid = _LUID()
    if not advapi32.LookupPrivilegeValueA(None, b"SeShutdownPrivilege", ctypes.byref(luid)):
        return False
    tp = _TOKEN_PRIVILEGES()
    tp.PrivilegeCount = 1
    tp.Luid = luid
    tp.Attributes = 0x2  # SE_PRIVILEGE_ENABLED
    return bool(advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None))


def execute_action(action_key: str, dry_run: bool = False):
    """执行电源动作。返回 (成功, 信息)。dry_run 时不真正执行。"""
    label = ACTIONS[action_key]["label"]
    if dry_run:
        return True, f"测试模式：本应执行「{label}」（未真正执行）"
    if sys.platform != "win32":
        return False, "仅支持 Windows"
    if action_key == "sleep":
        kernel32 = ctypes.windll.kernel32
        kernel32.SetSystemPowerState.argtypes = [ctypes.c_bool, ctypes.c_bool]
        kernel32.SetSystemPowerState.restype = ctypes.c_bool
        if kernel32.SetSystemPowerState(False, False):
            return True, "已进入睡眠"
        return False, f"睡眠失败，错误码 {ctypes.get_last_error()}"
    if not _enable_shutdown_privilege():
        return False, f"申请关机权限失败，错误码 {ctypes.get_last_error()}"
    user32 = ctypes.windll.user32
    user32.ExitWindowsEx.argtypes = [ctypes.c_uint, ctypes.c_uint]
    user32.ExitWindowsEx.restype = ctypes.c_bool
    flags = ACTIONS[action_key]["flags"]
    if user32.ExitWindowsEx(flags, 0):
        return True, f"正在{label}…"
    return False, f"{label}失败，错误码 {ctypes.get_last_error()}"


# --------------------------------------------------------------------------
# 配置（shutdown_config.ini，键名与原版保持一致）
# --------------------------------------------------------------------------

def _exe_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def default_config_path() -> Path:
    # 配置存放在 %LOCALAPPDATA%\TimerShutdown，避免在 exe 同目录生成 ini 文件。
    # 无此环境变量时（极少见）才兜底到 exe 同目录。
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "TimerShutdown" / CONFIG_FILE
    return _exe_dir() / CONFIG_FILE


def legacy_config_path() -> Path:
    """旧版位置（exe 同目录），仅用于首次启动时的一次性迁移。"""
    return _exe_dir() / CONFIG_FILE


class Config:
    SECTION = "task"

    def __init__(self, path=None):
        self.path = Path(path) if path else default_config_path()
        self.data = {
            "time_type": "target",      # target=指定时间 / delay=倒计时
            "time": "",                 # target: ISO 时间字符串; delay: 总秒数
            "execute_type": "shutdown",
            "auto_start": "0",
            "task_circ": "0",
            "pending_loop": "0",        # 内部：重启/注销后需要重新布防
        }

    def load(self):
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(self.path, encoding="utf-8-sig")
            if parser.has_section(self.SECTION):
                for key in self.data:
                    if parser.has_option(self.SECTION, key):
                        self.data[key] = parser.get(self.SECTION, key)
            elif self.path == default_config_path():
                # 一次性迁移：新位置还没有配置、但 exe 同目录有旧 ini 时，
                # 读入旧值并保存到新位置；旧文件不删除、之后不再更新它。
                legacy = legacy_config_path()
                if legacy != self.path and legacy.exists():
                    old = configparser.ConfigParser(interpolation=None)
                    old.read(legacy, encoding="utf-8-sig")
                    if old.has_section(self.SECTION):
                        for key in self.data:
                            if old.has_option(self.SECTION, key):
                                self.data[key] = old.get(self.SECTION, key)
                        self.save()
        except Exception:
            pass
        return self

    def save(self):
        parser = configparser.ConfigParser(interpolation=None)
        parser.add_section(self.SECTION)
        for key, value in self.data.items():
            parser.set(self.SECTION, key, str(value))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            parser.write(f)

    def get(self, key, default=None):
        return self.data.get(key, default if default is not None else self.data.get(key))

    def set(self, key, value):
        self.data[key] = str(value)


# --------------------------------------------------------------------------
# 随系统启动（注册表 Run 项）
# --------------------------------------------------------------------------

def autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    python_path = Path(sys.executable)
    pythonw = python_path.with_name(python_path.name.replace("python.exe", "pythonw.exe"))
    exe = pythonw if pythonw.exists() else python_path
    script = Path(__file__).resolve()
    return f'"{exe}" "{script}"'


def set_autostart(enabled: bool) -> bool:
    if sys.platform != "win32" or winreg is None:
        return False
    key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE_NAME)
            except FileNotFoundError:
                pass
    return True


def format_remaining(total_seconds: float) -> str:
    total = max(0, int(round(total_seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days}天 {hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def make_app_icon(size=256) -> QIcon:
    """绘制高对比时钟图标（窗口/托盘共用）。

    实心圆盘 + 深色表盘 + 粗白表针，在 16px 托盘小尺寸下也清晰可见，
    深浅色任务栏都能看清。
    """
    import math
    from PySide6.QtGui import QPen
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    cx = cy = size / 2
    r_out = size / 2 - size * 0.04
    # 实心外盘（青绿，在深色任务栏上醒目）
    p.setBrush(QColor("#0d9488"))
    p.setPen(Qt.NoPen)
    p.drawEllipse(int(cx - r_out), int(cy - r_out), int(r_out * 2), int(r_out * 2))
    # 深色表盘
    r_in = r_out * 0.78
    p.setBrush(QColor("#0b1526"))
    p.drawEllipse(int(cx - r_in), int(cy - r_in), int(r_in * 2), int(r_in * 2))
    # 表针：时针指向 10 点、分针指向 2 点（经典 10:10 构图），粗线白 + 圆帽
    def hand(angle_deg_from_12, frac, color, width_frac):
        ang = math.radians(angle_deg_from_12)
        x = cx + r_in * frac * math.sin(ang)
        y = cy - r_in * frac * math.cos(ang)
        p.setPen(QPen(color, max(2, size * width_frac), Qt.SolidLine, Qt.RoundCap))
        p.drawLine(int(cx), int(cy), int(x), int(y))

    hand(300, 0.62, QColor("#f8fafc"), 0.075)   # 时针
    hand(60, 0.82, QColor("#f8fafc"), 0.065)    # 分针
    p.setBrush(QColor("#2dd4bf"))
    p.setPen(Qt.NoPen)
    dot = size * 0.11
    p.drawEllipse(int(cx - dot / 2), int(cy - dot / 2), int(dot), int(dot))
    p.end()
    return QIcon(pix)


# --------------------------------------------------------------------------
# 自定义控件：倒计时圆环、开关按钮
# --------------------------------------------------------------------------

class CountdownRing(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._fraction = 0.0
        self._main_text = "00:00:00"
        self._sub_text = "尚未启动"
        self._danger = False
        self.setMinimumSize(280, 280)

    def set_value(self, fraction, main_text, sub_text="", danger=False):
        self._fraction = max(0.0, min(1.0, fraction))
        self._main_text = main_text
        self._sub_text = sub_text
        self._danger = danger
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        size = min(self.width(), self.height()) - 16
        x = (self.width() - size) / 2
        y = (self.height() - size) / 2
        rect = self.rect()
        # 外圈底盘
        p.setBrush(QColor("#16202f"))
        p.setPen(QColor("#263449"))
        p.drawEllipse(int(x), int(y), int(size), int(size))
        # 进度弧
        accent = QColor("#f87171") if self._danger else QColor("#2dd4bf")
        from PySide6.QtGui import QPen
        pen = QPen(accent, 14, Qt.SolidLine, Qt.RoundCap)
        p.setPen(pen)
        p.drawArc(
            int(x + 10), int(y + 10), int(size - 20), int(size - 20),
            90 * 16, int(-360 * 16 * self._fraction),
        ) if self._fraction > 0 else None
        # 文本
        p.setPen(QColor("#f1f5f9"))
        font = QFont("Microsoft YaHei UI", 30, QFont.Bold)
        p.setFont(font)
        text_rect = rect.adjusted(0, -34, 0, 0)
        p.drawText(text_rect, Qt.AlignCenter, self._main_text)
        if self._sub_text:
            p.setPen(QColor("#94a3b8"))
            p.setFont(QFont("Microsoft YaHei UI", 11))
            sub_rect = rect.adjusted(0, 44, 0, 0)
            p.drawText(sub_rect, Qt.AlignCenter, self._sub_text)
        p.end()


class SwitchButton(QPushButton):
    """一个小开关样式的按钮（可勾选）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(52, 28)
        self.setCursor(Qt.PointingHandCursor)
        self.toggled.connect(self.update)

    def paintEvent(self, event):
        from PySide6.QtGui import QPen  # noqa: F401
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        track = QColor("#2dd4bf") if self.isChecked() else QColor("#3b4a63")
        p.setBrush(track)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(0, 0, w, h, h / 2, h / 2)
        knob_d = h - 8
        knob_x = (w - h + 4) if self.isChecked() else 4
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(int(knob_x), 4, int(knob_d), int(knob_d))
        p.end()


def section_title(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("SectionTitle")
    label.setStyleSheet("color:#94a3b8; font-size:12px; font-weight:bold; letter-spacing:2px;")
    return label


# --------------------------------------------------------------------------
# 主窗口
# --------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, dry_run=False, parent=None):
        super().__init__(parent)
        self.dry_run = dry_run
        self.config = Config().load()
        self.armed = False
        self.target_dt = None          # datetime，触发时刻
        self.total_seconds = 0         # 本次任务总时长（算进度用）
        self._warned = False
        self._last_tip_sec = -1
        self._tip_shown = False   # 托盘提示气泡只在本次运行弹一次
        self.tray_ok = False      # 系统托盘是否可用（setup_tray 中设置）

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(make_app_icon())
        self.setMinimumSize(840, 560)
        self.resize(960, 640)
        self._build_ui()
        self._load_settings()
        self._setup_tray()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(200)
        self._tick()

        if self.config.get("pending_loop") == "1":
            self.config.set("pending_loop", "0")
            self.config.save()
            self._rearm_after_loop()

    # ---------- UI 构建 ----------
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(14)

        # 顶部标题行
        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title = QLabel(APP_NAME)
        title.setStyleSheet("font-size:26px; font-weight:bold; color:#f1f5f9;")
        subtitle = QLabel("设置好时间，时间到自动执行。支持托盘后台运行。")
        subtitle.setStyleSheet("font-size:12px; color:#8fa3bd;")
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box)
        header.addStretch()
        self.status_pill = QLabel("未设置任务")
        self.status_pill.setObjectName("StatusPill")
        self.status_pill.setAlignment(Qt.AlignCenter)
        self.status_pill.setMinimumWidth(132)
        header.addWidget(self.status_pill, 0, Qt.AlignVCenter)
        root.addLayout(header)

        # 主体：左设置 / 右状态
        body = QHBoxLayout()
        body.setSpacing(18)

        left = QFrame()
        left.setObjectName("Panel")
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(18, 16, 18, 16)
        left_layout.setSpacing(12)

        # --- 定时方式（分段选择） ---
        left_layout.addWidget(section_title("定时方式"))
        seg = QHBoxLayout()
        seg.setSpacing(8)
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self.target_btn = QPushButton("指定时间")
        self.delay_btn = QPushButton("倒计时")
        for btn, mode in ((self.target_btn, "target"), (self.delay_btn, "delay")):
            btn.setCheckable(True)
            btn.setMinimumHeight(38)
            btn.setProperty("mode", mode)
            self.mode_group.addButton(btn)
            seg.addWidget(btn)
        self.mode_group.buttonClicked.connect(self._on_mode_changed)
        left_layout.addLayout(seg)

        # --- 两种方式的设置页 ---
        self.mode_stack = QStackedWidget()

        target_page = QWidget()
        tp = QVBoxLayout(target_page)
        tp.setContentsMargins(2, 6, 2, 2)
        self.datetime_edit = QDateTimeEdit(self)
        self.datetime_edit.setCalendarPopup(True)
        self.datetime_edit.setButtonSymbols(QDateTimeEdit.NoButtons)
        self.datetime_edit.setDisplayFormat("yyyy-MM-dd  HH:mm:ss")
        self.datetime_edit.setMinimumHeight(40)
        default_target = datetime.now().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        self.datetime_edit.setDateTime(default_target)
        tp.addWidget(QLabel("在以下时刻执行："))
        tp.addWidget(self.datetime_edit)
        self.mode_stack.addWidget(target_page)

        delay_page = QWidget()
        dp = QVBoxLayout(delay_page)
        dp.setContentsMargins(2, 6, 2, 2)
        spins = QHBoxLayout()
        self.hour_spin = self._make_spin(0, 720, 0)
        self.min_spin = self._make_spin(0, 59, 30)
        self.sec_spin = self._make_spin(0, 59, 0)
        for spin, unit in ((self.hour_spin, "时"), (self.min_spin, "分"), (self.sec_spin, "秒")):
            box = QVBoxLayout()
            box.addWidget(spin)
            lab = QLabel(unit)
            lab.setAlignment(Qt.AlignCenter)
            lab.setStyleSheet("color:#8fa3bd; font-size:12px;")
            box.addWidget(lab)
            spins.addLayout(box)
        dp.addWidget(QLabel("从现在起倒计时："))
        dp.addLayout(spins)
        self.mode_stack.addWidget(delay_page)

        left_layout.addWidget(self.mode_stack)

        # --- 执行操作 ---
        left_layout.addWidget(section_title("执行操作"))
        self.action_group = QButtonGroup(self)
        self.action_group.setExclusive(True)
        self.action_buttons = {}
        grid = QVBoxLayout()
        grid.setSpacing(8)
        for row_keys in (ACTION_ORDER[:2], ACTION_ORDER[2:]):
            row = QHBoxLayout()
            row.setSpacing(8)
            for key in row_keys:
                info = ACTIONS[key]
                btn = QPushButton(f"{info['symbol']}\u2002{info['label']}\n{info['desc']}")
                btn.setCheckable(True)
                btn.setMinimumHeight(58)
                btn.setProperty("action", key)
                btn.setFocusPolicy(Qt.NoFocus)
                self.action_buttons[key] = btn
                self.action_group.addButton(btn)
                row.addWidget(btn)
            grid.addLayout(row)
        left_layout.addLayout(grid)

        # --- 选项 ---
        options = QVBoxLayout()
        options.setSpacing(10)
        self.loop_switch, loop_text = self._make_switch("循环执行")
        self.autostart_switch, auto_text = self._make_switch("随系统启动")
        for switch, text in ((self.loop_switch, loop_text), (self.autostart_switch, auto_text)):
            row = QHBoxLayout()
            row.addWidget(text)
            row.addStretch()
            row.addWidget(switch)
            options.addLayout(row)
        left_layout.addLayout(options)
        loop_note = QLabel("循环执行：关机/重启/注销后，下次启动按原设置重新计时（指定时间自动顺延到下个同时间点，如每天 22:55）；睡眠唤醒后重新计时。关机类循环需配合「随系统启动」。")
        loop_note.setWordWrap(True)
        loop_note.setStyleSheet("color:#64748b; font-size:11px;")
        left_layout.addWidget(loop_note)
        self.autostart_switch.toggled.connect(self._on_autostart_toggled)

        left_layout.addStretch()
        self.save_btn = QPushButton("保存设置")
        self.save_btn.setObjectName("GhostButton")
        self.save_btn.setMinimumHeight(34)
        self.save_btn.clicked.connect(lambda: self._save_settings(show_tip=True))
        left_layout.addWidget(self.save_btn)

        self.settings_panel = left
        body.addWidget(left, 5)

        # --- 右侧状态面板 ---
        right = QFrame()
        right.setObjectName("Panel")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(18, 16, 18, 16)
        rl.setSpacing(10)

        self.clock_label = QLabel("--:--:--")
        self.clock_label.setAlignment(Qt.AlignCenter)
        self.clock_label.setStyleSheet("font-size:20px; font-weight:bold; color:#e2e8f0; letter-spacing:3px;")
        rl.addWidget(self.clock_label)
        self.date_label = QLabel("")
        self.date_label.setAlignment(Qt.AlignCenter)
        self.date_label.setStyleSheet("font-size:12px; color:#8fa3bd;")
        rl.addWidget(self.date_label)

        self.ring = CountdownRing()
        rl.addWidget(self.ring)

        self.target_desc = QLabel("选择时间与动作后点击「启动任务」")
        self.target_desc.setAlignment(Qt.AlignCenter)
        self.target_desc.setWordWrap(True)
        self.target_desc.setStyleSheet("font-size:13px; color:#cbd5e1;")
        rl.addWidget(self.target_desc)

        self.start_btn = QPushButton("启动任务")
        self.start_btn.setObjectName("PrimaryButton")
        self.start_btn.setMinimumHeight(48)
        self.start_btn.setStyleSheet("font-size:16px; font-weight:bold;")
        self.start_btn.clicked.connect(self._on_start_button)
        rl.addWidget(self.start_btn)

        self.tray_btn = QPushButton("最小化到托盘")
        self.tray_btn.setObjectName("GhostButton")
        self.tray_btn.setMinimumHeight(36)
        self.tray_btn.clicked.connect(self._minimize_to_tray)
        rl.addWidget(self.tray_btn)

        body.addWidget(right, 4)
        root.addLayout(body, 1)

        footer = QLabel(
            "关闭/最小化收进托盘（右下角 ^ 里，可拖出固定），退出请右键托盘图标。到期前 10 秒提醒，可随时取消。"
        )
        footer.setStyleSheet("color:#5b6b82; font-size:11px;")
        root.addWidget(footer)

        self._apply_styles()

    def _apply_styles(self):
        self.setStyleSheet("""
            QMainWindow { background: #0d1320; }
            QFrame#Panel {
                background: #141d2e;
                border: 1px solid #22314b;
                border-radius: 14px;
            }
            QLabel#StatusPill {
                background: #1b2942; color: #93c5fd;
                border-radius: 14px; padding: 7px 16px;
                font-size: 13px; font-weight: bold;
            }
            QLabel#StatusPill[armed="true"] {
                background: #134e4a; color: #5eead4;
            }
            QLabel#StatusPill[warn="true"] {
                background: #5b1d1d; color: #fecaca;
            }
            QPushButton {
                background: #1e2c44; color: #dbe7f5;
                border: 1px solid #2b3f5f; border-radius: 9px;
                padding: 6px 10px; font-size: 14px;
            }
            QPushButton:hover { background: #263859; }
            QPushButton:checked {
                background: #0f766e; border-color: #2dd4bf; color: #ffffff;
            }
            QPushButton:disabled { color: #5b6b82; background: #182238; }
            QPushButton#PrimaryButton {
                background: #0d9488; border: none; color: white; border-radius: 12px;
            }
            QPushButton#PrimaryButton:hover { background: #0fb5a3; }
            QPushButton#PrimaryButton[armed="true"] {
                background: #b91c1c;
            }
            QPushButton#PrimaryButton[armed="true"]:hover { background: #dc2626; }
            QPushButton#GhostButton {
                background: transparent; border: 1px solid #33507c; color: #a9c3e4;
            }
            QPushButton#GhostButton:hover { background: #1a2a44; }
            QSpinBox, QDateTimeEdit {
                background: #0f1828; color: #e2e8f0;
                border: 1px solid #2b3f5f; border-radius: 9px;
                padding: 6px 10px; font-size: 16px; min-height: 28px;
            }
            QSpinBox::up-button, QSpinBox::down-button { width: 22px; border: none; }
            QDateTimeEdit::drop-down {
                subcontrol-origin: padding; subcontrol-position: center right;
                width: 30px; border: none; border-radius: 8px; background: #1e2c44;
            }
            QDateTimeEdit::down-arrow { width: 12px; height: 12px; }
            QCalendarWidget { background: #141d2e; color: #e2e8f0; }
        """)

    def _make_spin(self, minimum, maximum, value):
        spin = QSpinBox(self)
        spin.setRange(minimum, maximum)
        spin.setValue(value)
        spin.setAlignment(Qt.AlignCenter)
        spin.setMinimumHeight(40)
        return spin

    def _make_switch(self, text):
        label = QLabel(text)
        label.setStyleSheet("font-size:14px; color:#dbe7f5;")
        switch = SwitchButton(self)
        return switch, label

    # ---------- 托盘 ----------
    def _setup_tray(self):
        self.tray_ok = QSystemTrayIcon.isSystemTrayAvailable()
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(make_app_icon(64))
        self.tray.setToolTip(APP_NAME)
        menu = QMenu()
        show_action = menu.addAction("显示窗口")
        show_action.triggered.connect(self._show_from_tray)
        self.tray_cancel_action = menu.addAction("取消任务")
        self.tray_cancel_action.triggered.connect(lambda: self.cancel_task())
        self.tray_cancel_action.setEnabled(False)
        menu.addSeparator()
        quit_action = menu.addAction("退出程序")
        quit_action.triggered.connect(self._quit_from_tray)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.DoubleClick:
            self._show_from_tray()

    def _show_from_tray(self):
        self.showNormal()  # 从“最小化”状态恢复时必须用 showNormal，否则可能缩在任务栏
        self.raise_()
        self.activateWindow()

    def _minimize_to_tray(self):
        self.hide()
        if self.tray_ok and not self._tip_shown:
            self._tip_shown = True
            prefix = "已最小化到托盘，任务继续执行。" if self.armed else "已最小化到托盘。"
            self.tray.showMessage(
                APP_NAME,
                prefix + "双击托盘图标打开窗口；右键托盘图标可取消任务或退出程序。",
                QSystemTrayIcon.Information, 4000,
            )

    def _quit_from_tray(self):
        """托盘菜单「退出程序」是唯一的真正退出入口。"""
        if self.armed:
            reply = QMessageBox.question(
                self, APP_NAME, "任务正在执行，退出将取消本次任务。\n确定退出吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
            self.cancel_task(silent=True)
        self._save_settings()
        self.tray.hide()
        QApplication.quit()

    # ---------- 设置读写 ----------
    def _current_mode(self):
        return "target" if self.target_btn.isChecked() else "delay"

    def _selected_action(self):
        btn = self.action_group.checkedButton()
        return btn.property("action") if btn else "shutdown"

    def _load_settings(self):
        mode = self.config.get("time_type") or "target"
        if mode == "delay":
            self.delay_btn.setChecked(True)
            self.mode_stack.setCurrentIndex(1)
            try:
                total = int(self.config.get("time") or 1800)
            except ValueError:
                total = 1800
            self.hour_spin.setValue(total // 3600)
            self.min_spin.setValue((total % 3600) // 60)
            self.sec_spin.setValue(total % 60)
        else:
            self.target_btn.setChecked(True)
            self.mode_stack.setCurrentIndex(0)
            raw = self.config.get("time") or ""
            parsed = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d %H:%M:%S", "%Y%m%d%H%M%S"):
                try:
                    parsed = datetime.strptime(raw.strip(), fmt)
                    break
                except Exception:
                    continue
            if parsed is not None:
                # 循环执行时，已过期的指定时刻自动滚到下一个同时间点
                # （如每天 22:55：昨天 22:55 已过 → 今天/明天的 22:55）。
                if (self.config.get("task_circ") or "0") == "1":
                    now = datetime.now()
                    while parsed <= now:
                        parsed += timedelta(days=1)
                self.datetime_edit.setDateTime(parsed)

        action = self.config.get("execute_type") or "shutdown"
        if action in self.action_buttons:
            self.action_buttons[action].setChecked(True)
        self.loop_switch.setChecked((self.config.get("task_circ") or "0") == "1")
        # 自启状态以注册表为准回显（避免配置文件与系统不一致时误导）。
        # 屏蔽信号：程序化初值设置不应触发 handler 去改写注册表/保存配置，
        # 否则从任何路径启动都会把自启路径悄悄改成那个路径。
        self.autostart_switch.blockSignals(True)
        self.autostart_switch.setChecked(self._read_autostart())
        self.autostart_switch.blockSignals(False)

    def _read_autostart(self):
        if sys.platform != "win32" or winreg is None:
            return (self.config.get("auto_start") or "0") == "1"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run") as key:
                winreg.QueryValueEx(key, RUN_VALUE_NAME)
            return True
        except FileNotFoundError:
            return False

    def _collect_settings(self):
        mode = self._current_mode()
        if mode == "delay":
            total = (self.hour_spin.value() * 3600 + self.min_spin.value() * 60
                     + self.sec_spin.value())
            time_value = str(total)
        else:
            time_value = self.datetime_edit.dateTime().toPython().strftime("%Y-%m-%d %H:%M:%S")
        self.config.set("time_type", mode)
        self.config.set("time", time_value)
        self.config.set("execute_type", self._selected_action())
        self.config.set("auto_start", "1" if self.autostart_switch.isChecked() else "0")
        self.config.set("task_circ", "1" if self.loop_switch.isChecked() else "0")

    def _save_settings(self, show_tip=False):
        self._collect_settings()
        try:
            self.config.save()
            if show_tip:
                self._set_pill("设置已保存", armed=False)
                QTimer.singleShot(1800, self._refresh_pill)
        except Exception as exc:
            QMessageBox.warning(self, APP_NAME, f"保存设置失败：{exc}")

    # ---------- 模式切换 ----------
    def _on_mode_changed(self, button):
        mode = button.property("mode")
        self.mode_stack.setCurrentIndex(0 if mode == "target" else 1)

    def _on_autostart_toggled(self, checked):
        if self.armed:
            return
        try:
            set_autostart(checked)
        except Exception as exc:
            self.autostart_switch.blockSignals(True)
            self.autostart_switch.setChecked(not checked)
            self.autostart_switch.blockSignals(False)
            QMessageBox.warning(self, APP_NAME, f"随系统启动设置失败：{exc}")
            return
        self.config.set("auto_start", "1" if checked else "0")
        try:
            self.config.save()
        except Exception:
            pass

    # ---------- 任务启停 ----------
    def _compute_target(self):
        """根据当前设置计算目标时刻，返回 (目标时刻, 总秒数)；不合法返回 (None, 0)。

        指定时间模式且勾了循环执行时，已过期的时刻自动顺延到下一个
        同时间点（每天同一时刻），并同步更新界面上的日期选择器。
        """
        if self._current_mode() == "target":
            target = self.datetime_edit.dateTime().toPython()
            now = datetime.now()
            if self.loop_switch.isChecked():
                rolled = target
                while rolled <= now:
                    rolled += timedelta(days=1)
                if rolled != target:
                    target = rolled
                    self.datetime_edit.setDateTime(target)
            total = (target - now).total_seconds()
            return (target, total) if total > 1 else (None, 0)
        total = (self.hour_spin.value() * 3600 + self.min_spin.value() * 60
                 + self.sec_spin.value())
        if total <= 0:
            return None, 0
        return datetime.now() + timedelta(seconds=total), total

    def start_task(self, silent=False):
        target, total = self._compute_target()
        if target is None:
            if not silent:
                QMessageBox.warning(self, APP_NAME, "请设置一个未来的时刻，或填写大于 0 的倒计时。")
            return False
        self._save_settings()
        self.armed = True
        self.target_dt = target
        self.total_seconds = total
        self._warned = False
        self._last_tip_sec = -1
        self.settings_panel.setEnabled(False)
        self.tray_btn.setEnabled(True)
        self.start_btn.setText("取消任务")
        self.start_btn.setProperty("armed", True)
        self.start_btn.style().unpolish(self.start_btn)
        self.start_btn.style().polish(self.start_btn)
        self.tray_cancel_action.setEnabled(True)
        self._refresh_pill()
        self._tick()
        return True

    def cancel_task(self, silent=False, clear_pending=True):
        if not self.armed:
            return
        self.armed = False
        self.target_dt = None
        if clear_pending:
            self.config.set("pending_loop", "0")
            try:
                self.config.save()
            except Exception:
                pass
        self.settings_panel.setEnabled(True)
        self.start_btn.setText("启动任务")
        self.start_btn.setProperty("armed", False)
        self.start_btn.style().unpolish(self.start_btn)
        self.start_btn.style().polish(self.start_btn)
        self.tray_cancel_action.setEnabled(False)
        self.ring.set_value(0.0, "00:00:00", "尚未启动")
        self.target_desc.setText("任务已取消")
        self._refresh_pill()
        if not silent:
            self._set_pill("任务已取消")

    def _on_start_button(self):
        if self.armed:
            self.cancel_task()
        else:
            self.start_task()

    def _rearm_after_loop(self):
        """循环执行：重启/注销后再次启动时，按已保存设置重新布防。"""
        if (self.config.get("task_circ") or "0") != "1":
            return
        mode = self.config.get("time_type") or "target"
        if mode == "target" and self.target_dt is None:
            stored = self.datetime_edit.dateTime().toPython()
            target = stored
            while target <= datetime.now():
                target += timedelta(days=1)
            self.datetime_edit.setDateTime(target)
        if self.start_task(silent=True):
            self._set_pill("循环执行已自动重新布防", armed=True)
            self.tray.showMessage(APP_NAME, "循环任务已自动重新启动。", QSystemTrayIcon.Information, 3000)

    # ---------- 状态显示 ----------
    def _set_pill(self, text, armed=None, warn=False):
        self.status_pill.setText(text)
        if armed is not None:
            self.status_pill.setProperty("armed", armed)
        self.status_pill.setProperty("warn", warn)
        self.status_pill.style().unpolish(self.status_pill)
        self.status_pill.style().polish(self.status_pill)

    def _refresh_pill(self):
        if self.armed:
            self._set_pill("任务执行中", armed=True)
        elif not hasattr(self, "_status_override"):
            self._set_pill("未设置任务", armed=False)

    def _describe_target(self):
        if not self.target_dt or not self.armed:
            return "尚未设置任务"
        label = ACTIONS[self._selected_action()]["label"]
        when = self.target_dt.strftime("%Y-%m-%d %H:%M:%S")
        if self._current_mode_locked() == "delay":
            return f"{format_remaining(self.total_seconds)}后执行「{label}」"
        return f"将于 {when} 执行「{label}」"

    def _current_mode_locked(self):
        # 布防后左侧面板禁用，用已保存的配置读取模式
        return self.config.get("time_type") or "target"

    # ---------- 定时器 ----------
    def _tick(self):
        now = datetime.now()
        self.clock_label.setText(now.strftime("%H:%M:%S"))
        self.date_label.setText(now.strftime("%Y年%m月%d日 %A").replace("Monday", "星期一")
                                .replace("Tuesday", "星期二").replace("Wednesday", "星期三")
                                .replace("Thursday", "星期四").replace("Friday", "星期五")
                                .replace("Saturday", "星期六").replace("Sunday", "星期日"))
        if not self.armed or self.target_dt is None:
            if not self.armed:
                self.ring.set_value(0.0, "00:00:00", "尚未启动")
            return

        remaining = (self.target_dt - now).total_seconds()
        if remaining <= 0:
            self._fire()
            return

        elapsed_frac = 1.0 - (remaining / self.total_seconds) if self.total_seconds > 0 else 0.0
        danger = remaining <= WARNING_SECONDS
        self.ring.set_value(elapsed_frac, format_remaining(remaining),
                            f"将于 {self.target_dt.strftime('%H:%M:%S')} 执行", danger=danger)
        self.target_desc.setText(self._describe_target())

        if danger:
            self._set_pill("即将执行！", armed=True, warn=True)
            if not self._warned:
                self._warned = True
                self.activateWindow()
                self.tray.showMessage(
                    APP_NAME, f"任务将在 {WARNING_SECONDS} 秒后执行，点击窗口中的「取消任务」可中断。",
                    QSystemTrayIcon.Warning, 4000,
                )
        else:
            self._set_pill("任务执行中", armed=True)

        whole = int(remaining)
        if whole != self._last_tip_sec:
            self._last_tip_sec = whole
            self.tray.setToolTip(f"{APP_NAME}\n剩余时间：{format_remaining(remaining)}")

    def _fire(self):
        action_key = self._selected_action() if self.settings_panel.isEnabled() is False else self.config.get("execute_type") or "shutdown"
        # 设置面板在布防期间被禁用，动作以保存的配置为准更可靠
        action_key = self.config.get("execute_type") or action_key
        loop = (self.config.get("task_circ") or "0") == "1"
        mode = self.config.get("time_type") or "target"

        # 关机/重启/注销都会关掉本进程：执行前先登记 pending_loop，
        # 下次启动（配合「随系统启动」开机即运行）时在 __init__ 中重新布防。
        # 指定时间模式下，过去的时刻会在载入/布防时自动顺延到下一个同时间点。
        if loop and action_key in ("shutdown", "restart", "logoff"):
            self.config.set("pending_loop", "1")
            self.config.save()

        ok, message = execute_action(action_key, dry_run=self.dry_run)
        if not ok:
            self.cancel_task(silent=True)
            self.target_desc.setText(message)
            self._set_pill("执行失败", armed=False, warn=True)
            self.tray.showMessage(APP_NAME, message, QSystemTrayIcon.Critical, 5000)
            if self.isVisible():
                QMessageBox.warning(self, APP_NAME, message)
            return

        if self.dry_run:
            # 测试模式模拟真实执行：保留上面已登记的 pending_loop，
            # 效果与重启/关机后等待下次启动重新布防一致。
            self.cancel_task(silent=True, clear_pending=False)
            self.target_desc.setText(message)
            self._set_pill("测试：本应执行", armed=True)
            return

        if action_key == "sleep":
            # 睡眠唤醒后进程仍在：循环则重新布防，否则结束任务
            if loop:
                if mode == "delay":
                    self.target_dt = datetime.now() + timedelta(seconds=self.total_seconds)
                else:
                    target = self.target_dt + timedelta(days=1)
                    while target <= datetime.now():
                        target += timedelta(days=1)
                    self.target_dt = target
                self._warned = False
                self._set_pill("已唤醒，循环已重新布防", armed=True)
            else:
                self.cancel_task(silent=True)
                self.target_desc.setText("已进入睡眠（任务完成）")
            return
        # 关机/重启/注销：系统即将关闭，无需处理 UI 状态

    # ---------- 关闭/最小化行为：收进托盘，托盘菜单退出才真退出 ----------
    def changeEvent(self, event):
        super().changeEvent(event)
        # 点窗口的最小化按钮时也收进托盘，而不是缩到任务栏
        if (event.type() == QEvent.WindowStateChange
                and self.tray_ok and self.isMinimized()):
            QTimer.singleShot(0, self._minimize_to_tray)

    def closeEvent(self, event):
        if self.tray_ok:
            # 点 × 只收进托盘：程序继续运行，托盘图标一直在。
            # 真正退出走托盘右键菜单「退出程序」。
            event.ignore()
            self._minimize_to_tray()
            return
        self._save_settings()
        event.accept()


def main():
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--dry-run", action="store_true",
                        help="测试模式：时间到只提示，不真正关机/重启/注销/睡眠")
    args, _unknown = parser.parse_known_args()

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("TimerShutdown")

    # 单实例（与原版一致的体验）
    lock_path = str(Path(os.environ.get("TEMP", ".")) / "timer-shutdown.lock")
    lock_file = QLockFile(lock_path)
    if not lock_file.tryLock(100):
        QMessageBox.information(None, APP_NAME, "程序已经运行。")
        return 0

    window = MainWindow(dry_run=args.dry_run)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
