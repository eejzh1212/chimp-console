#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Chimp Console - macOS 上用于 AirPods 烧录的桌面控制台

界面分区
--------
顶部：测试方案（新增/编辑/删除，弹窗编辑、必填名称）、串口下拉（点“启动
      nandkdp”后才扫描填充）、启动/停止、nandkdp 状态、时间戳、演示模式。
左下：nandkdp 终端（PTY 子进程），每行 log 可带时间戳，手动输入指令发送；
      在输入框输入一个空格点“发送”即可测试通信（有换行返回=通信正常）。
右下上：nandkdp 命令集（= 当前测试方案的命令），下拉框选中即填入输入框，
      支持新增/删除命令并即时同步下拉框。
右下下：Astris 命令按钮（可增删改）+ 循环采集（交替发送指令、打印返回值、
      停止时保存 CSV）+ 时间线窗口（显示每次发送的命令原文与返回值）。

所有配置均可在 App 内编辑，写回 txt 后即时生效；仍支持后台直接改 txt。
运行：python3 main.py
"""

import csv
import os
import re
import sys
import glob
import shutil
import subprocess
import threading
from pathlib import Path
from datetime import datetime

try:
    import pty
    import select
    HAS_PTY = True
except ImportError:
    HAS_PTY = False

from PySide6.QtCore import QObject, Signal, QTimer, Qt, QUrl
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QFrame, QLabel, QComboBox, QPushButton, QLineEdit, QPlainTextEdit,
    QSplitter, QScrollArea, QGridLayout, QGroupBox, QCheckBox,
    QSizePolicy, QMessageBox, QDialog, QDialogButtonBox, QTableWidget,
    QTableWidgetItem, QHeaderView, QAbstractItemView, QMenu, QSpinBox,
)
from PySide6.QtGui import QTextCursor, QColor, QFont, QDesktopServices


def _detect_base_dir():
    """源码运行用脚本目录；PyInstaller 打包后用 ~/Chimp Console（可写）。"""
    if getattr(sys, "frozen", False):
        return Path.home() / "Chimp Console"
    return Path(__file__).resolve().parent


BASE_DIR = _detect_base_dir()
CONFIG_DIR = BASE_DIR / "config"
# 交付包结构：源码在“程序源码/”，配置在其同级的“配置文件/”
if not getattr(sys, "frozen", False) and (BASE_DIR.parent / "配置文件").is_dir():
    CONFIG_DIR = BASE_DIR.parent / "配置文件"
SCENARIOS_DIR = CONFIG_DIR / "scenarios"
LOG_DIR = CONFIG_DIR.parent / "logs"
ASTRIS_CMD_FILE = CONFIG_DIR / "astris_commands.txt"
QUICK_CMD_FILE = CONFIG_DIR / "quick_commands.txt"
NANDKDP_CMD_FILE = CONFIG_DIR / "nandkdp_commands.txt"

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07")

DEFAULT_QUICK = (
    "# 顶部快捷指令\n"
    "通信开|astrictl adam 1\n通信关|astrictl adam 0\n"
    "充电开|astrictl vbus 1\n充电关|astrictl vbus 0\n"
)
DEFAULT_NAND = (
    "# nandkdp 命令集（备用）\n"
    "# 实际使用时命令来自“测试方案”\n"
    "版本查询|ft version\n帮助|help\n"
)
DEFAULT_ASTRIS = (
    "# Astris 命令按钮\n"
    "打开通信|astrictl adam 1\n关闭通信|astrictl adam 0\n"
    "打开充电|astrictl vbus 1\n关闭充电|astrictl vbus 0\n"
    "读取电流|astrictl vbus i\n读取电压|astrictl vbus v\n"
)
DEFAULT_SCENARIO = (
    "# 测试方案：默认方案\n"
    "# 每行一条命令：显示名称|实际指令\n"
    "版本查询|ft version\n帮助|help\n"
)


def ensure_config_files():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    SCENARIOS_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for path, default in (
        (ASTRIS_CMD_FILE, DEFAULT_ASTRIS),
        (QUICK_CMD_FILE, DEFAULT_QUICK),
        (NANDKDP_CMD_FILE, DEFAULT_NAND),
    ):
        if not path.exists():
            path.write_text(default, encoding="utf-8")
    default_scenario = SCENARIOS_DIR / "默认方案.txt"
    if not default_scenario.exists():
        default_scenario.write_text(DEFAULT_SCENARIO, encoding="utf-8")


def write_command_file(path, entries, header=""):
    """把 [(label, command)] 写回 txt。"""
    lines = []
    if header:
        lines.append(header)
    for label, command in entries:
        lines.append("%s|%s" % (label, command))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def list_scenarios():
    if not SCENARIOS_DIR.exists():
        return []
    return [(p.stem, p) for p in sorted(SCENARIOS_DIR.glob("*.txt"))]


def parse_command_file(path):
    entries = []
    if not path.exists():
        return entries
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            label, command = line.split("|", 1)
            label, command = label.strip(), command.strip()
        else:
            label = command = line
        if command:
            entries.append((label, command))
    return entries


def file_mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def stamp():
    return datetime.now().strftime("[%H:%M:%S]")


def stamp_file():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def mono_font():
    return QFont("Menlo", 12) if sys.platform == "darwin" else QFont("Consolas", 11)


def is_measure_command(command):
    """判断是否为电流/电压测量类指令（用于循环采集默认勾选）。"""
    low = command.lower()
    return ("vbus i" in low or "vbus v" in low or
            "电流" in command or "电压" in command)


# ---------------------------------------------------------------------------
# 通用配置编辑对话框
# ---------------------------------------------------------------------------
class SingleCommandDialog(QDialog):
    """单条命令编辑：名称 + 指令。新增/编辑单个按钮时用。"""
    def __init__(self, parent, title, label="", command=""):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(420, 140)
        lay = QVBoxLayout(self)
        form = QHBoxLayout()
        form.addWidget(QLabel("名称："))
        self.name_edit = QLineEdit(label)
        self.name_edit.setPlaceholderText("例如：读取电流")
        form.addWidget(self.name_edit)
        lay.addLayout(form)
        form2 = QHBoxLayout()
        form2.addWidget(QLabel("指令："))
        self.cmd_edit = QLineEdit(command)
        self.cmd_edit.setPlaceholderText("例如：astrictl vbus i")
        form2.addWidget(self.cmd_edit)
        lay.addLayout(form2)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def values(self):
        return self.name_edit.text().strip(), self.cmd_edit.text().strip()

    def accept(self):
        label, command = self.values()
        if not label or not command:
            QMessageBox.warning(self, "输入不完整", "名称和指令都要填。")
            return
        super().accept()


class CommandListEditor(QDialog):
    """命令列表编辑器（表格：名称 + 指令），可增删改行。
    need_name=True 时顶部要求填写配置名称（测试方案新建/重命名）。"""
    def __init__(self, parent, title, entries, need_name=False, name=""):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(600, 460)
        self.need_name = need_name
        self.old_name = name
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 10)

        self.name_edit = None
        if need_name:
            nr = QHBoxLayout()
            nr.addWidget(QLabel("方案名称："))
            self.name_edit = QLineEdit(name)
            self.name_edit.setPlaceholderText("必填，例如：出厂检测A（保存后下拉框即出现）")
            nr.addWidget(self.name_edit)
            lay.addLayout(nr)

        tip = QLabel("每行一条命令；双击单元格编辑。格式：显示名称 | 实际指令")
        tip.setStyleSheet("color:#888;font-size:11px;")
        lay.addWidget(tip)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["显示名称", "实际指令"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.SelectedClicked)
        lay.addWidget(self.table, 1)

        row = QHBoxLayout()
        b_add = QPushButton("＋ 添加一行")
        b_add.clicked.connect(self._add_row)
        row.addWidget(b_add)
        b_del = QPushButton("− 删除选中")
        b_del.clicked.connect(self._del_row)
        row.addWidget(b_del)
        row.addStretch(1)
        lay.addLayout(row)

        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Save).setText("保存")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        for label, command in entries:
            self._add_row(label, command)
        if self.table.rowCount() == 0:
            self._add_row("", "")

    def _add_row(self, label="", command=""):
        r = self.table.rowCount()
        self.table.insertRow(r)
        self.table.setItem(r, 0, QTableWidgetItem(label))
        self.table.setItem(r, 1, QTableWidgetItem(command))

    def _del_row(self):
        r = self.table.currentRow()
        if r >= 0:
            self.table.removeRow(r)

    def get_entries(self):
        out = []
        for r in range(self.table.rowCount()):
            i0, i1 = self.table.item(r, 0), self.table.item(r, 1)
            label = i0.text().strip() if i0 else ""
            command = i1.text().strip() if i1 else ""
            if label or command:
                out.append((label or command, command or label))
        return out

    def get_name(self):
        return self.name_edit.text().strip() if self.name_edit else ""

    def accept(self):
        if self.need_name and not self.get_name():
            QMessageBox.warning(self, "缺少名称", "请先为配置文件命名，才能保存离开。")
            return
        super().accept()


# ---------------------------------------------------------------------------
# nandkdp：PTY 子进程
# ---------------------------------------------------------------------------
class NandkdpWorker(QObject):
    output = Signal(str)
    stateChanged = Signal(bool)
    error = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._proc = None
        self._master_fd = None
        self._running = False
        self._demo = False

    def isRunning(self):
        return self._running

    def start(self, port=None, demo=False):
        if self._running:
            return
        self._demo = demo
        if demo:
            self._running = True
            self.stateChanged.emit(True)
            self.output.emit("[DEMO] nandkdp 模拟已启动\n")
            self.output.emit("[DEMO] 使用串口：%s\n" % (port or "交互模式"))
            self.output.emit("[DEMO] 在输入框输入一个空格点“发送”可测试通信，或输入 ft version\n\n")
            return

        args = ["nandkdp"]
        if port:
            args.append(port)
        try:
            master_fd, slave_fd = pty.openpty()
            self._proc = subprocess.Popen(
                args, stdin=slave_fd, stdout=slave_fd,
                stderr=subprocess.STDOUT, close_fds=True,
            )
            os.close(slave_fd)
            self._master_fd = master_fd
            self._running = True
            self.stateChanged.emit(True)
            threading.Thread(target=self._read_loop, daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            self.error.emit(str(exc))
            self._running = False
            self.stateChanged.emit(False)

    def _read_loop(self):
        while self._running and self._master_fd is not None:
            try:
                readable, _, _ = select.select([self._master_fd], [], [], 0.2)
                if readable:
                    data = os.read(self._master_fd, 65536)
                    if not data:
                        break
                    self.output.emit(ANSI_RE.sub("", data.decode("utf-8", errors="replace")))
            except (OSError, ValueError):
                break
        if self._running:
            self._running = False
            self.stateChanged.emit(False)
            self.output.emit("\n[nandkdp 进程已退出]\n")

    def send(self, command):
        if self._demo:
            self.output.emit("> %s\n" % command)
            low = command.strip().lower()
            if "version" in low or low.startswith("ft v"):
                self.output.emit("FT Version: 1.2.3-demo\n\n")
            elif low in ("help", "?"):
                self.output.emit("Available: ft version, ft read, ... (demo)\n\n")
            elif command.strip() == "":
                self.output.emit("\n[DEMO] 收到空输入（空格测试），有换行返回 = 通信正常\n\n")
            else:
                self.output.emit("[DEMO] ACK: %s\n\n" % command)
            return
        if not self._running or self._master_fd is None:
            self.error.emit("nandkdp 尚未启动")
            return
        try:
            os.write(self._master_fd, (command + "\n").encode("utf-8"))
        except OSError as exc:
            self.error.emit(str(exc))

    def stop(self):
        if not self._running:
            return
        self._running = False
        if self._demo:
            self.output.emit("[DEMO] 已停止\n\n")
        else:
            if self._proc is not None and self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            if self._master_fd is not None:
                try:
                    os.close(self._master_fd)
                except OSError:
                    pass
                self._master_fd = None
        self.stateChanged.emit(False)


# ---------------------------------------------------------------------------
# astris：一次性命令通道
# ---------------------------------------------------------------------------
class AstrisRunner(QObject):
    result = Signal(str, bool, str)  # command, ok, output

    def run(self, command, demo=False):
        if demo:
            # 演示时给出模拟的电流/电压值
            low = command.lower()
            if "vbus i" in low:
                self.result.emit(command, True, "0.412 A")
            elif "vbus v" in low:
                self.result.emit(command, True, "5.02 V")
            else:
                self.result.emit(command, True, "OK")
            return
        try:
            proc = subprocess.run(command, shell=True, capture_output=True,
                                  text=True, timeout=15)
            out = ((proc.stdout or "") + (proc.stderr or "")).strip()
            ok = proc.returncode == 0 or "ok" in out.lower()
            self.result.emit(command, ok, out if out else "(无输出)")
        except Exception as exc:  # noqa: BLE001
            self.result.emit(command, False, str(exc))


# ---------------------------------------------------------------------------
# Astris 结果窗口
# ---------------------------------------------------------------------------
class AstrisResultWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Astris 执行结果")
        self.resize(560, 320)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setMaximumBlockCount(2000)
        self.text.setFont(mono_font())
        self.text.setStyleSheet("background:#111318;color:#d8d8d8;border:1px solid #333;")
        layout.addWidget(self.text, 1)
        row = QHBoxLayout()
        row.addWidget(QLabel("显示发送的命令原文与返回值"))
        row.addStretch(1)
        btn = QPushButton("清空")
        btn.clicked.connect(self.text.clear)
        row.addWidget(btn)
        layout.addLayout(row)

    def append_result(self, command, ok, output):
        cursor = self.text.textCursor()
        cursor.movePosition(QTextCursor.End)
        fmt = cursor.charFormat()
        fmt.setForeground(QColor("#7fb3ff"))
        cursor.setCharFormat(fmt)
        cursor.insertText("%s > 发送: %s\n" % (stamp(), command))
        fmt.setForeground(QColor("#5ddb8b" if ok else "#ff6b6b"))
        cursor.setCharFormat(fmt)
        cursor.insertText("%s < 返回(%s): %s\n" % (
            stamp(), "OK" if ok else "FAIL", output.rstrip()))
        fmt.setForeground(QColor("#666"))
        cursor.setCharFormat(fmt)
        cursor.insertText("-" * 54 + "\n")
        self.text.setTextCursor(cursor)
        self.text.ensureCursorVisible()


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        ensure_config_files()

        self.setWindowTitle("Chimp Console · AirPods 烧录控制台")
        self.resize(1380, 880)
        self.setMinimumSize(960, 660)

        self.nandkdp = NandkdpWorker(self)
        self.astris = AstrisRunner(self)
        self.astris_win = AstrisResultWindow()

        self._mtimes = {}
        self._history = []
        self._hist_index = 0
        self._ports_scanned = False
        self._line_buffer = ""
        self._astris_entries = []

        # 循环采集状态
        self._loop_active = False
        self._loop_cmds = []
        self._loop_index = 0
        self._loop_records = []
        self._loop_timer = QTimer(self)
        self._loop_timer.timeout.connect(self._loop_tick)

        self._build_ui()
        self._connect_signals()
        self._reload_configs()

        self._watch = QTimer(self)
        self._watch.timeout.connect(self._check_config_changes)
        self._watch.start(1500)

    # ---------------- UI ----------------
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 10, 10, 8)
        root.setSpacing(9)

        # ===== 顶部 =====
        top = QFrame()
        top.setObjectName("topFrame")
        top.setStyleSheet("#topFrame{background:#f7f8fa;border:1px solid #dcdfe6;border-radius:8px;}")
        tv = QVBoxLayout(top)
        tv.setContentsMargins(12, 9, 12, 9)
        tv.setSpacing(7)

        # 第一行：测试方案 + 编辑按钮 + 配置入口
        r_scn = QHBoxLayout()
        r_scn.addWidget(QLabel("测试方案："))
        self.scenario_combo = QComboBox()
        self.scenario_combo.setMinimumWidth(220)
        r_scn.addWidget(self.scenario_combo)
        self.btn_scn_add = QPushButton("＋")
        self.btn_scn_add.setFixedWidth(30)
        self.btn_scn_add.setToolTip("新建测试方案")
        r_scn.addWidget(self.btn_scn_add)
        self.btn_scn_edit = QPushButton("✎")
        self.btn_scn_edit.setFixedWidth(30)
        self.btn_scn_edit.setToolTip("编辑当前方案的名称和命令")
        r_scn.addWidget(self.btn_scn_edit)
        self.btn_scn_del = QPushButton("−")
        self.btn_scn_del.setFixedWidth(30)
        self.btn_scn_del.setToolTip("删除当前方案")
        r_scn.addWidget(self.btn_scn_del)
        r_scn.addStretch(1)
        for text, slot, attr in (
            ("配置目录", self._open_config_dir, "btn_cfg"),
            ("重载", self._reload_configs, "btn_reload"),
            ("结果窗口", self._toggle_astris_win, "btn_astris_win"),
            ("清日志", self._clear_log, "btn_clear"),
        ):
            b = QPushButton(text)
            b.setFlat(True)
            b.setStyleSheet("font-size:11px;padding:3px 6px;")
            b.clicked.connect(slot)
            setattr(self, attr, b)
            r_scn.addWidget(b)
        tv.addLayout(r_scn)

        # 第二行：串口 + 启停 + 状态
        r1 = QHBoxLayout()
        r1.addWidget(QLabel("串口："))
        self.port_combo = QComboBox()
        self.port_combo.setMinimumWidth(300)
        self.port_combo.setEnabled(False)
        r1.addWidget(self.port_combo)
        self.btn_scan = QPushButton("刷新")
        self.btn_scan.setFixedWidth(58)
        r1.addWidget(self.btn_scan)
        r1.addSpacing(10)
        self.btn_start = QPushButton("启动 nandkdp")
        self.btn_start.setObjectName("primary")
        r1.addWidget(self.btn_start)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        r1.addWidget(self.btn_stop)
        self.lbl_status = QLabel("● 未启动")
        self.lbl_status.setStyleSheet("color:#888;font-weight:600;")
        r1.addWidget(self.lbl_status)
        r1.addStretch(1)
        self.chk_timestamp = QCheckBox("日志时间戳")
        self.chk_timestamp.setChecked(True)
        r1.addWidget(self.chk_timestamp)
        self.chk_demo = QCheckBox("演示模式")
        r1.addWidget(self.chk_demo)
        tv.addLayout(r1)

        reserved = QLabel("＋ 预留位置：后续功能可加在这里")
        reserved.setStyleSheet(
            "color:#999;font-size:11px;border:1px dashed #ccc;"
            "border-radius:5px;padding:4px 8px;"
        )
        tv.addWidget(reserved)
        root.addWidget(top)

        # ===== 底部 =====
        bottom = QSplitter(Qt.Horizontal)
        bottom.setChildrenCollapsible(False)

        # 左下：nandkdp 终端
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 6, 0)
        lv.setSpacing(5)
        lh = QHBoxLayout()
        title = QLabel("nandkdp 终端")
        title.setStyleSheet("font-weight:700;font-size:13px;")
        lh.addWidget(title)
        self.lbl_term_state = QLabel("● 未启动")
        self.lbl_term_state.setStyleSheet("color:#999;")
        lh.addWidget(self.lbl_term_state)
        lh.addStretch(1)
        hint = QLabel("输入一个空格点“发送”= 测试通信，有换行返回即正常")
        hint.setStyleSheet("color:#888;font-size:11px;")
        lh.addWidget(hint)
        lv.addLayout(lh)

        self.terminal = QPlainTextEdit()
        self.terminal.setReadOnly(True)
        self.terminal.setMaximumBlockCount(10000)
        self.terminal.setFont(mono_font())
        self.terminal.setStyleSheet(
            "QPlainTextEdit{background:#111318;color:#e2e2e2;"
            "border:1px solid #2b2f38;border-radius:6px;}"
        )
        lv.addWidget(self.terminal, 1)

        ir = QHBoxLayout()
        self.cmd_input = QLineEdit()
        self.cmd_input.setPlaceholderText("输入 nandkdp 指令后回车发送，例如 ft version")
        self.cmd_input.setFont(mono_font())
        ir.addWidget(self.cmd_input, 1)
        self.btn_send = QPushButton("发送")
        self.btn_send.setObjectName("primary")
        self.btn_send.setFixedWidth(72)
        self.btn_send.setEnabled(False)
        ir.addWidget(self.btn_send)
        lv.addLayout(ir)
        bottom.addWidget(left)

        # 右下
        right = QSplitter(Qt.Vertical)
        right.setChildrenCollapsible(False)

        # 右下上：nandkdp 命令集（= 当前测试方案）
        self.nand_group = QGroupBox("nandkdp 命令集  ·  来自当前测试方案")
        ng = QVBoxLayout(self.nand_group)
        ng.setContentsMargins(10, 8, 10, 8)
        ng.setSpacing(6)
        nh = QHBoxLayout()
        nh.addWidget(QLabel("选中指令填入输入框（不自动发送）："))
        nh.addStretch(1)
        self.btn_nand_add = QPushButton("＋ 新增")
        self.btn_nand_add.setStyleSheet("font-size:11px;padding:3px 8px;")
        nh.addWidget(self.btn_nand_add)
        self.btn_nand_del = QPushButton("− 删除")
        self.btn_nand_del.setStyleSheet("font-size:11px;padding:3px 8px;")
        nh.addWidget(self.btn_nand_del)
        ng.addLayout(nh)
        self.nand_combo = QComboBox()
        self.nand_combo.setEnabled(False)
        ng.addWidget(self.nand_combo)
        right.addWidget(self.nand_group)

        # 右下下：Astris 命令 + 循环采集 + 时间线
        self.astris_group = QGroupBox("Astris 命令  ·  config/astris_commands.txt")
        ag = QVBoxLayout(self.astris_group)
        ag.setContentsMargins(6, 8, 6, 6)
        ag.setSpacing(6)

        ah = QHBoxLayout()
        ah.addWidget(QLabel("点击按钮执行；右键按钮可改名称/指令或删除："))
        ah.addStretch(1)
        self.btn_astris_add = QPushButton("＋ 新增")
        self.btn_astris_manage = QPushButton("✎ 管理")
        for b in (self.btn_astris_add, self.btn_astris_manage):
            b.setStyleSheet("font-size:11px;padding:3px 8px;")
            ah.addWidget(b)
        ag.addLayout(ah)

        self.astris_area = QScrollArea()
        self.astris_area.setWidgetResizable(True)
        self.astris_area.setFrameShape(QFrame.NoFrame)
        self.astris_area.setMaximumHeight(120)
        self.astris_container = QWidget()
        self.astris_grid = QGridLayout(self.astris_container)
        self.astris_grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.astris_grid.setSpacing(6)
        self.astris_area.setWidget(self.astris_container)
        ag.addWidget(self.astris_area)

        # 循环采集面板
        loop_box = QGroupBox("循环采集（交替发送，停止时保存数值）")
        lb = QVBoxLayout(loop_box)
        lb.setContentsMargins(8, 6, 8, 6)
        lb.setSpacing(5)
        self.loop_checks_layout = QHBoxLayout()
        lb.addLayout(self.loop_checks_layout)
        lr = QHBoxLayout()
        lr.addWidget(QLabel("间隔(秒)："))
        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(1, 60)
        self.spin_interval.setValue(2)
        lr.addWidget(self.spin_interval)
        lr.addSpacing(10)
        self.btn_loop_start = QPushButton("▶ 开始循环")
        self.btn_loop_start.setObjectName("primary")
        lr.addWidget(self.btn_loop_start)
        self.btn_loop_stop = QPushButton("■ 停止并保存")
        self.btn_loop_stop.setEnabled(False)
        lr.addWidget(self.btn_loop_stop)
        lr.addStretch(1)
        lb.addLayout(lr)
        ag.addWidget(loop_box)

        ag.addWidget(QLabel("执行时间线（命令原文 + 返回值）："))
        self.astris_timeline = QPlainTextEdit()
        self.astris_timeline.setReadOnly(True)
        self.astris_timeline.setMaximumBlockCount(3000)
        self.astris_timeline.setFont(mono_font())
        self.astris_timeline.setStyleSheet(
            "QPlainTextEdit{background:#111318;color:#d8d8d8;"
            "border:1px solid #2b2f38;border-radius:6px;}"
        )
        ag.addWidget(self.astris_timeline, 1)
        right.addWidget(self.astris_group)

        right.setStretchFactor(0, 0)
        right.setStretchFactor(1, 1)
        right.setSizes([110, 520])

        bottom.addWidget(right)
        bottom.setStretchFactor(0, 3)
        bottom.setStretchFactor(1, 1)
        bottom.setSizes([900, 460])
        root.addWidget(bottom, 1)

        self.statusBar().showMessage("就绪 · 所有配置均可在界面内编辑；点“启动 nandkdp”扫描串口")
        self._apply_style()

    def _apply_style(self):
        self.setStyleSheet("""
            QWidget{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;font-size:12px;}
            QPushButton{background:#fff;border:1px solid #cfd3da;border-radius:6px;padding:6px 11px;color:#222;}
            QPushButton:hover{background:#eef3ff;border-color:#7aa2ff;}
            QPushButton:pressed{background:#dde7ff;}
            QPushButton:disabled{background:#f2f2f2;color:#aaa;border-color:#e2e2e2;}
            QPushButton#primary{background:#2f6bff;border:1px solid #2f6bff;color:#fff;font-weight:600;}
            QPushButton#primary:hover{background:#4b80ff;}
            QPushButton#primary:disabled{background:#a9bde8;border-color:#a9bde8;color:#fff;}
            QComboBox,QLineEdit,QSpinBox{background:#fff;border:1px solid #cfd3da;border-radius:6px;padding:5px 8px;color:#222;}
            QComboBox:disabled{background:#fafafa;color:#999;}
            QGroupBox{font-weight:700;border:1px solid #dcdfe6;border-radius:8px;margin-top:8px;}
            QGroupBox::title{subcontrol-origin:margin;left:10px;padding:0 4px;color:#333;}
            QScrollArea{background:transparent;}
            QStatusBar{color:#666;}
        """)

    # ---------------- 信号 ----------------
    def _connect_signals(self):
        self.nandkdp.output.connect(self._append_terminal)
        self.nandkdp.stateChanged.connect(self._on_nand_state)
        self.nandkdp.error.connect(lambda m: self._append_terminal("[错误] %s\n" % m, "#ff7b7b"))
        self.astris.result.connect(self._on_astris_result)

        self.btn_scan.clicked.connect(self._scan_ports)
        self.btn_start.clicked.connect(self._on_start_clicked)
        self.btn_stop.clicked.connect(self.nandkdp.stop)
        self.btn_send.clicked.connect(self._send_input)
        self.cmd_input.returnPressed.connect(self._send_input)
        self.cmd_input.installEventFilter(self)
        self.nand_combo.currentIndexChanged.connect(self._on_nand_combo_changed)
        self.scenario_combo.currentIndexChanged.connect(self._on_scenario_changed)

        self.btn_scn_add.clicked.connect(self._scenario_new)
        self.btn_scn_edit.clicked.connect(self._scenario_edit)
        self.btn_scn_del.clicked.connect(self._scenario_delete)
        self.btn_nand_add.clicked.connect(self._nand_command_add)
        self.btn_nand_del.clicked.connect(self._nand_command_delete)
        self.btn_astris_add.clicked.connect(self._astris_command_add)
        self.btn_astris_manage.clicked.connect(self._astris_manage)
        self.btn_loop_start.clicked.connect(self._loop_start)
        self.btn_loop_stop.clicked.connect(self._loop_stop)

    def _open_config_dir(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(CONFIG_DIR)))

    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self.cmd_input and event.type() == 6:  # KeyPress
            if event.key() == Qt.Key_Up and self._history:
                self._hist_index = max(0, self._hist_index - 1)
                self.cmd_input.setText(self._history[self._hist_index])
                return True
            if event.key() == Qt.Key_Down and self._history:
                self._hist_index = min(len(self._history) - 1, self._hist_index + 1)
                self.cmd_input.setText(self._history[self._hist_index])
                return True
        return super().eventFilter(obj, event)

    # ---------------- 测试方案管理 ----------------
    def _current_scenario_path(self):
        raw = self.scenario_combo.currentData()
        return Path(raw) if raw else None

    def _scenario_new(self):
        dlg = CommandListEditor(self, "新建测试方案", [], need_name=True, name="")
        if dlg.exec() != QDialog.Accepted:
            return
        name = dlg.get_name()
        # 文件名合法化
        name = re.sub(r'[\\/:*?"<>|]', "_", name).strip()
        if not name:
            QMessageBox.warning(self, "名称无效", "请输入有效的方案名称。")
            return
        target = SCENARIOS_DIR / (name + ".txt")
        if target.exists():
            QMessageBox.warning(self, "名称重复", "已有同名方案，请换一个名称。")
            return
        write_command_file(target, dlg.get_entries(), "# 测试方案：%s" % name)
        self._reload_configs()
        idx = self.scenario_combo.findData(str(target))
        if idx >= 0:
            self.scenario_combo.setCurrentIndex(idx)
        self.statusBar().showMessage("已新建测试方案：%s" % name, 5000)

    def _scenario_edit(self):
        path = self._current_scenario_path()
        if not path:
            QMessageBox.information(self, "没有方案", "请先新建一个测试方案。")
            return
        entries = parse_command_file(path)
        dlg = CommandListEditor(self, "编辑测试方案", entries, need_name=True, name=path.stem)
        if dlg.exec() != QDialog.Accepted:
            return
        new_name = re.sub(r'[\\/:*?"<>|]', "_", dlg.get_name()).strip()
        if not new_name:
            QMessageBox.warning(self, "名称无效", "方案名称不能为空。")
            return
        target = SCENARIOS_DIR / (new_name + ".txt")
        if target != path and target.exists():
            QMessageBox.warning(self, "名称重复", "已有同名方案，请换一个名称。")
            return
        if target != path:
            try:
                path.unlink()
            except OSError:
                pass
        write_command_file(target, dlg.get_entries(), "# 测试方案：%s" % new_name)
        self._reload_configs()
        idx = self.scenario_combo.findData(str(target))
        if idx >= 0:
            self.scenario_combo.setCurrentIndex(idx)
        self.statusBar().showMessage("已保存测试方案：%s" % new_name, 5000)

    def _scenario_delete(self):
        path = self._current_scenario_path()
        if not path:
            QMessageBox.information(self, "没有方案", "没有可删除的方案。")
            return
        reply = QMessageBox.question(
            self, "删除方案", "确定删除测试方案“%s”吗？\n（只删除配置文件）" % path.stem,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            path.unlink()
        except OSError as exc:
            QMessageBox.warning(self, "删除失败", str(exc))
            return
        self._reload_configs()
        self.statusBar().showMessage("已删除测试方案", 5000)

    # ---------------- nandkdp 命令管理（作用于当前方案） ----------------
    def _nand_command_add(self):
        path = self._current_scenario_path()
        if not path:
            QMessageBox.information(self, "没有方案", "请先新建/选择一个测试方案，再添加命令。")
            return
        dlg = SingleCommandDialog(self, "新增 nandkdp 指令", "", "")
        if dlg.exec() != QDialog.Accepted:
            return
        label, command = dlg.values()
        if not label or not command:
            return
        entries = parse_command_file(path)
        entries.append((label, command))
        write_command_file(path, entries, "# 测试方案：%s" % path.stem)
        self._load_scenario_commands()
        self.statusBar().showMessage("已添加指令：%s" % label, 5000)

    def _nand_command_delete(self):
        command = self.nand_combo.currentData()
        if not command:
            QMessageBox.information(self, "未选择", "请先在下拉框选择要删除的指令。")
            return
        path = self._current_scenario_path()
        if not path:
            return
        reply = QMessageBox.question(
            self, "删除指令", "确定从方案中删除指令“%s”吗？" % command,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        entries = [e for e in parse_command_file(path) if e[1] != command]
        write_command_file(path, entries, "# 测试方案：%s" % path.stem)
        self._load_scenario_commands()
        self.statusBar().showMessage("已删除指令", 5000)

    # ---------------- Astris 命令管理 ----------------
    def _save_astris_entries(self, entries):
        write_command_file(
            ASTRIS_CMD_FILE, entries,
            "# Astris 命令按钮（执行结果打印到下方时间线窗口）",
        )
        self._reload_configs()

    def _astris_command_add(self):
        dlg = SingleCommandDialog(self, "添加 Astris 命令按钮", "", "")
        if dlg.exec() != QDialog.Accepted:
            return
        label, command = dlg.values()
        if not label or not command:
            return
        entries = list(self._astris_entries)
        entries.append((label, command))
        self._save_astris_entries(entries)
        self.statusBar().showMessage("已添加按钮：%s" % label, 5000)

    def _astris_manage(self):
        """表格编辑器：批量增删改 Astris 按钮。"""
        entries = list(self._astris_entries)
        dlg = CommandListEditor(self, "管理 Astris 命令按钮", entries, need_name=False)
        if dlg.exec() != QDialog.Accepted:
            return
        self._save_astris_entries(dlg.get_entries())
        self.statusBar().showMessage("Astris 按钮已更新", 5000)

    def _astris_button_context(self, pos, button, label, command):
        menu = QMenu(self)
        act_edit = menu.addAction("✎ 编辑名称/指令")
        act_del = menu.addAction("− 删除此按钮")
        act = menu.exec(button.mapToGlobal(pos))
        entries = list(self._astris_entries)
        if act == act_edit:
            dlg = SingleCommandDialog(self, "编辑按钮", label, command)
            if dlg.exec() != QDialog.Accepted:
                return
            new_label, new_cmd = dlg.values()
            if not new_label or not new_cmd:
                return
            entries = [(new_label, new_cmd) if (l == label and c == command) else (l, c)
                       for l, c in entries]
            self._save_astris_entries(entries)
        elif act == act_del:
            reply = QMessageBox.question(
                self, "删除按钮", "确定删除按钮“%s”吗？" % label,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
            entries = [(l, c) for l, c in entries if not (l == label and c == command)]
            self._save_astris_entries(entries)

    # ---------------- 循环采集 ----------------
    def _loop_start(self):
        selected = []
        for label, command, chk in self._loop_checks:
            if chk.isChecked():
                selected.append((label, command))
        if not selected:
            QMessageBox.information(self, "未选择指令", "请至少勾选一条要循环的指令。")
            return
        self._loop_cmds = selected
        self._loop_index = 0
        self._loop_records = []
        self._loop_active = True
        self.btn_loop_start.setEnabled(False)
        self.btn_loop_stop.setEnabled(True)
        interval_ms = max(1, self.spin_interval.value()) * 1000
        self._loop_timer.start(interval_ms)
        self._append_astris_timeline_line(
            "%s [循环] 开始，%d 条指令，间隔 %ds：%s" % (
                stamp(), len(selected), self.spin_interval.value(),
                " / ".join(c for _, c in selected)), "#ffcc66")
        self._loop_tick()  # 立即发一次

    def _loop_tick(self):
        if not self._loop_active or not self._loop_cmds:
            return
        label, command = self._loop_cmds[self._loop_index % len(self._loop_cmds)]
        self._loop_index += 1
        self._append_astris_timeline_line("%s [循环] >>> %s (%s)" % (stamp(), command, label), "#7fb3ff")
        self.astris.run(command, demo=self.chk_demo.isChecked())

    def _loop_stop(self):
        self._loop_timer.stop()
        self._loop_active = False
        self.btn_loop_start.setEnabled(True)
        self.btn_loop_stop.setEnabled(False)
        path = LOG_DIR / ("循环采集_%s.csv" % stamp_file())
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["时间", "指令", "返回值"])
                w.writerows(self._loop_records)
            msg = "%s [循环] 已停止，共 %d 条记录，保存到：%s" % (
                stamp(), len(self._loop_records), path)
            self._append_astris_timeline_line(msg, "#5ddb8b")
            self.statusBar().showMessage("循环数据已保存：%s" % path, 8000)
        except OSError as exc:
            self._append_astris_timeline_line("%s [循环] 保存失败：%s" % (stamp(), exc), "#ff6b6b")

    # ---------------- 配置热加载 ----------------
    def _scenario_signature(self):
        return tuple((str(p), file_mtime(p)) for _, p in list_scenarios())

    def _check_config_changes(self):
        changed = file_mtime(ASTRIS_CMD_FILE) != self._mtimes.get(str(ASTRIS_CMD_FILE))
        if self._scenario_signature() != self._mtimes.get("scenarios"):
            changed = True
        if changed:
            self._reload_configs()

    def _reload_configs(self):
        self._mtimes[str(ASTRIS_CMD_FILE)] = file_mtime(ASTRIS_CMD_FILE)
        self._mtimes["scenarios"] = self._scenario_signature()

        self._astris_entries = parse_command_file(ASTRIS_CMD_FILE)

        scenarios = list_scenarios()
        current_scn = self.scenario_combo.currentData()
        self.scenario_combo.blockSignals(True)
        self.scenario_combo.clear()
        for name, path in scenarios:
            self.scenario_combo.addItem(name, str(path))
        if current_scn:
            idx = self.scenario_combo.findData(current_scn)
            if idx >= 0:
                self.scenario_combo.setCurrentIndex(idx)
        self.scenario_combo.blockSignals(False)

        self._load_scenario_commands()

        self._clear_layout(self.astris_grid)
        for i, (label, command) in enumerate(self._astris_entries):
            btn = QPushButton(label)
            btn.setToolTip("右键可编辑/删除\n指令：%s" % command)
            btn.setMinimumHeight(36)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn.setContextMenuPolicy(Qt.CustomContextMenu)
            btn.customContextMenuRequested.connect(
                lambda pos, b=btn, l=label, c=command: self._astris_button_context(pos, b, l, c))
            btn.clicked.connect(lambda _=False, c=command: self._on_astris_command(c))
            self.astris_grid.addWidget(btn, i // 2, i % 2)

        self._rebuild_loop_checks()

    def _rebuild_loop_checks(self):
        while self.loop_checks_layout.count():
            item = self.loop_checks_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._loop_checks = []
        for label, command in self._astris_entries:
            chk = QCheckBox(label)
            chk.setToolTip(command)
            chk.setChecked(is_measure_command(command))
            self.loop_checks_layout.addWidget(chk)
            self._loop_checks.append((label, command, chk))
        self.loop_checks_layout.addStretch(1)

    def _load_scenario_commands(self):
        path = self._current_scenario_path()
        self._nand_commands = parse_command_file(path) if path else []
        current = self.nand_combo.currentData()
        self.nand_combo.blockSignals(True)
        self.nand_combo.clear()
        self.nand_combo.addItem("-- 选择指令（当前方案 %d 条）--" % len(self._nand_commands), None)
        for label, command in self._nand_commands:
            self.nand_combo.addItem("%s  —  %s" % (label, command), command)
        if current:
            idx = self.nand_combo.findData(current)
            if idx >= 0:
                self.nand_combo.setCurrentIndex(idx)
        self.nand_combo.blockSignals(False)

    def _on_scenario_changed(self, index):
        if index < 0:
            return
        self._load_scenario_commands()
        name = self.scenario_combo.currentText()
        self._append_terminal(
            "%s [测试方案] 已载入“%s”，%d 条命令\n" % (stamp(), name, len(self._nand_commands)),
            "#7fb3ff",
        )

    @staticmethod
    def _clear_layout(layout):
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    # ---------------- 动作 ----------------
    def _scan_ports(self):
        self.port_combo.clear()
        if sys.platform == "darwin":
            found = sorted(set(glob.glob("/dev/cu.usb*") + glob.glob("/dev/tty.usb*")))
        else:
            found = ["COM3 (预览)", "COM4 (预览)", "/dev/cu.usbmodem-CHIMP (演示)"]
        if found:
            self.port_combo.addItems(found)
            for i, port in enumerate(found):
                if "chimp" in port.lower():
                    self.port_combo.setCurrentIndex(i)
                    break
            self.port_combo.setEnabled(True)
            self._ports_scanned = True
            self.statusBar().showMessage("扫描到 %d 个串口，请选择 CHIMP 对应的串口" % len(found))
        else:
            self.port_combo.setEnabled(False)
            self._ports_scanned = False
            self.statusBar().showMessage("未检测到串口，下拉框为空")
        return found

    def _on_start_clicked(self):
        if self.nandkdp.isRunning():
            return
        demo = self.chk_demo.isChecked()
        if not self._ports_scanned and not demo:
            if not HAS_PTY:
                QMessageBox.warning(self, "系统不支持", "PTY 仅在 macOS/Linux 可用；Windows 上请勾选“演示模式”。")
                return
            if shutil.which("nandkdp") is None:
                QMessageBox.warning(
                    self, "未找到 nandkdp",
                    "PATH 中没有 nandkdp，请确认苹果工具已安装。\n可勾选“演示模式”先看界面。",
                )
                return
            self._scan_ports()
            if not self._ports_scanned:
                QMessageBox.information(self, "无串口", "未检测到可用串口，请接入 CHIMP 后点“刷新”。")
            return

        port = self.port_combo.currentText().strip()
        if not port and not demo:
            QMessageBox.information(self, "请选择串口", "请先在下拉框中选择 CHIMP 对应的串口。")
            return

        self._line_buffer = ""
        self.terminal.clear()
        self._append_terminal("%s 启动 nandkdp %s\n" % (stamp(), port or "(演示)"), "#7fb3ff")
        self.nandkdp.start(port=port or None, demo=demo)

    def _send_input(self):
        raw = self.cmd_input.text()
        if raw == "":
            return
        command = raw.strip() or raw  # 全空白（如空格）时原样发送，用于通信测试
        self._history.append(command)
        self._hist_index = len(self._history)
        self.cmd_input.clear()
        self._on_nand_command(command)

    def _on_nand_command(self, command):
        if not self.nandkdp.isRunning():
            self._append_terminal("%s [!] nandkdp 未启动，请先点“启动 nandkdp”\n" % stamp(), "#ffcc66")
            return
        if command.strip() and any(
            w in command.lower() for w in ("erase", "format", "擦除", "恢复", "reset")
        ):
            reply = QMessageBox.question(
                self, "确认操作", "即将向设备发送：\n\n%s\n\n确定继续吗？" % command,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                self._append_terminal("%s [取消] %s\n" % (stamp(), command), "#ffcc66")
                return
        self.nandkdp.send(command)

    def _on_astris_command(self, command):
        self.astris.run(command, demo=self.chk_demo.isChecked())

    def _on_nand_combo_changed(self, index):
        if index < 0:
            return
        command = self.nand_combo.itemData(index)
        if command:
            self.cmd_input.setText(command)
            self.cmd_input.setFocus()

    # ---------------- 状态与输出 ----------------
    def _on_nand_state(self, running):
        self.btn_start.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self.btn_send.setEnabled(running)
        self.nand_combo.setEnabled(running)
        self.lbl_term_state.setText("● 运行中" if running else "● 未启动")
        self.lbl_term_state.setStyleSheet("color:%s;" % ("#2fa96b" if running else "#999"))
        self.lbl_status.setText("● nandkdp 已连接" if running else "● 未启动")
        self.lbl_status.setStyleSheet(
            "color:%s;font-weight:600;" % ("#2fa96b" if running else "#888")
        )

    def _on_astris_result(self, command, ok, output):
        self.astris_win.append_result(command, ok, output)
        if self._loop_active:
            self._loop_records.append([
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"), command, output,
            ])
        color = "#5ddb8b" if ok else "#ff6b6b"
        cursor = self.astris_timeline.textCursor()
        cursor.movePosition(QTextCursor.End)
        fmt = cursor.charFormat()
        fmt.setForeground(QColor("#7fb3ff"))
        cursor.setCharFormat(fmt)
        cursor.insertText("%s > 发送: %s\n" % (stamp(), command))
        fmt.setForeground(QColor(color))
        cursor.setCharFormat(fmt)
        cursor.insertText("%s < 返回(%s): %s\n" % (
            stamp(), "OK" if ok else "FAIL", output.rstrip()))
        fmt.setForeground(QColor("#666"))
        cursor.setCharFormat(fmt)
        cursor.insertText("-" * 50 + "\n")
        self.astris_timeline.setTextCursor(cursor)
        self.astris_timeline.ensureCursorVisible()

    def _append_astris_timeline_line(self, text, color="#c8c8c8"):
        cursor = self.astris_timeline.textCursor()
        cursor.movePosition(QTextCursor.End)
        fmt = cursor.charFormat()
        fmt.setForeground(QColor(color))
        cursor.setCharFormat(fmt)
        cursor.insertText(text + "\n")
        self.astris_timeline.setTextCursor(cursor)
        self.astris_timeline.ensureCursorVisible()

    def _toggle_astris_win(self):
        if self.astris_win.isVisible():
            self.astris_win.hide()
        else:
            self.astris_win.show()
            self.astris_win.raise_()
            self.astris_win.activateWindow()

    def _clear_log(self):
        self.terminal.clear()
        self._line_buffer = ""

    def _append_terminal(self, text, color=None):
        if self.chk_timestamp.isChecked():
            buf = self._line_buffer + text
            lines = buf.split("\n")
            self._line_buffer = lines.pop()
            for line in lines:
                self._insert_text("%s %s\n" % (stamp(), line), color)
        else:
            if self._line_buffer:
                text = self._line_buffer + text
                self._line_buffer = ""
            self._insert_text(text, color)

    def _insert_text(self, text, color=None):
        cursor = self.terminal.textCursor()
        cursor.movePosition(QTextCursor.End)
        fmt = cursor.charFormat()
        fmt.setForeground(QColor(color if color else "#e2e2e2"))
        cursor.setCharFormat(fmt)
        cursor.insertText(text)
        self.terminal.setTextCursor(cursor)
        self.terminal.ensureCursorVisible()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Chimp Console")
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
