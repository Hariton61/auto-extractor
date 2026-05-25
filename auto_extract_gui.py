#!/usr/bin/env python3
"""
auto_extract_gui.py — macOS 桌面解压工具 GUI

通过 QProcess 调用 auto_extract CLI，不修改核心解压逻辑。
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import (
    QObject,
    QProcess,
    QTimer,
    Signal,
)
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

# ── Constants ────────────────────────────────────────────────────────────────

APP_TITLE = "Auto Extractor"
APP_SUBTITLE = "自动识别、批量解压、修正后缀"

WINDOW_WIDTH = 940
WINDOW_HEIGHT = 700

# Find the auto_extract CLI script (same directory as this script)
SCRIPT_DIR = Path(__file__).resolve().parent
CLI_SCRIPT = SCRIPT_DIR / "auto_extract"
if not CLI_SCRIPT.is_file():
    CLI_SCRIPT = SCRIPT_DIR / "auto_extract.py"

# If not found alongside, try PATH
if not CLI_SCRIPT.is_file():
    _found = shutil.which("auto_extract")
    if _found:
        CLI_SCRIPT = Path(_found)

# Find app_adapter
ADAPTER_SCRIPT = SCRIPT_DIR / "app_adapter.py"

# ── Adapter helpers ──────────────────────────────────────────────────────────

def _resolve_7z_path(user_path: str | None = None) -> tuple[str, str]:
    """Returns (path, status_label). Tries adapter, falls back to direct search."""
    if user_path:
        p = Path(user_path).expanduser().resolve()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p), "已就绪：手动指定"
        return "", ""

    # Try adapter first
    if ADAPTER_SCRIPT.is_file():
        try:
            result = subprocess.run(
                [sys.executable, str(ADAPTER_SCRIPT), "--json"],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0:
                data = json.loads(result.stdout)
                if data.get("ok") and data.get("path"):
                    path = data["path"]
                    # Determine status label
                    if "resources/bin" in path:
                        return path, "已就绪：内置 7zz"
                    return path, "已就绪：系统 7z"
        except Exception:
            pass

    # Direct search
    for name in ["7zz", "7z", "7za"]:
        found = shutil.which(name)
        if found:
            return found, "已就绪：系统 7z"

    return "", "未找到解压组件"


def _check_7z(path: str) -> dict:
    """Verify a 7z path is valid and executable. Returns diagnostic dict."""
    p = Path(path)
    if not p.exists():
        return {"ok": False, "issue": "文件不存在"}
    if not p.is_file():
        return {"ok": False, "issue": "不是普通文件"}
    if not os.access(p, os.X_OK):
        return {"ok": False, "issue": f"没有可执行权限，请运行: chmod +x {p}"}
    return {"ok": True, "issue": None}


# ── QProcess Worker ──────────────────────────────────────────────────────────

class ExtractWorker(QObject):
    """Wraps QProcess to run auto_extract CLI."""

    log_line = Signal(str)
    status_update = Signal(str)
    progress_update = Signal(int, int)  # current, total
    file_update = Signal(str)           # current file being processed
    finished = Signal(bool, dict)       # success, stats_dict
    cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._process: QProcess | None = None
        self._buffer = ""
        self._current_progress = 0
        self._total = 100
        self._was_cancelled = False
        self._task_output_dir = ""
        self._log_path = ""

    def start(
        self,
        input_dir: str,
        output_dir: str,
        seven_z: str,
        password: str,
        recursive: bool,
        max_depth: int,
        fix_extensions: bool,
    ):
        self._was_cancelled = False
        self._current_progress = 0
        self._buffer = ""
        self._output_base = output_dir  # store for later lookup

        args = [
            str(input_dir),
            str(output_dir),
            "--7z", str(seven_z),
            "--verbose",
        ]
        if password:
            args.extend(["--password", password])
        if recursive:
            args.append("--recursive")
            args.extend(["--max-depth", str(max_depth)])
        if not fix_extensions:
            args.append("--no-fix-extensions")

        self._process = QProcess(self)
        self._process.setProcessChannelMode(QProcess.MergedChannels)
        self._process.readyReadStandardOutput.connect(self._on_stdout)
        self._process.finished.connect(self._on_finished)
        self._process.errorOccurred.connect(self._on_error)

        self.log_line.emit(f"[启动] auto_extract {' '.join(args)}")
        self.status_update.emit("正在启动...")
        self.progress_update.emit(0, 100)

        self._process.start(sys.executable, [str(CLI_SCRIPT)] + args)

    def cancel(self):
        self._was_cancelled = True
        if self._process and self._process.state() != QProcess.NotRunning:
            self.log_line.emit("[取消] 正在终止任务...")
            self._process.terminate()
            # If still running after 3s, kill
            QTimer.singleShot(3000, self._force_kill)

    def _force_kill(self):
        if self._process and self._process.state() != QProcess.NotRunning:
            self._process.kill()
            self.log_line.emit("[取消] 已强制终止")

    def get_task_output_dir(self) -> str:
        return self._task_output_dir

    def get_log_path(self) -> str:
        return self._log_path

    def _on_stdout(self):
        if not self._process:
            return
        data = self._process.readAllStandardOutput().data().decode("utf-8", errors="replace")
        self._buffer += data

        # Emit complete lines
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._process_line(line.strip())

    def _process_line(self, line: str):
        if not line:
            return

        # Never log passwords
        safe_line = _sanitize_line(line)
        self.log_line.emit(safe_line)

        # Parse progress
        self._parse_progress(line)

        # Track task output directory from first "Output:" line
        if "Output:" in line and "extracted_" in line:
            m = re.search(r'extracted_\d{8}_\d{6}', line)
            if m:
                out_base = self._find_output_base()
                if out_base:
                    self._task_output_dir = str(Path(out_base) / m.group(0))
                    self._log_path = str(Path(self._task_output_dir) / "_extract_log.jsonl")

        # Track log path from "Log:" line in summary
        if "Log:" in line:
            m = re.search(r'Log:\s+(.+)', line)
            if m:
                self._log_path = m.group(1).strip()

    def _find_output_base(self) -> str | None:
        return getattr(self, "_output_base", None)

    def _parse_progress(self, line: str):
        if "Phase 1: Scanning" in line:
            self._current_progress = 8
            self.progress_update.emit(8, 100)
            self.status_update.emit("正在扫描输入目录...")
        elif "Phase 2: Extracting" in line:
            self._current_progress = 15
            self.progress_update.emit(15, 100)
            self.status_update.emit("正在解压...")
        elif "Extracting:" in line and "] Extracting:" in line:
            # [1/5] Extracting: file.zip ...
            m = re.search(r'\[(\d+)/(\d+)\]', line)
            if m:
                i, n = int(m.group(1)), int(m.group(2))
                pct = 15 + int((i / max(n, 1)) * 65)
                self._current_progress = pct
                self.progress_update.emit(pct, 100)
            # Extract filename
            m2 = _re.search(r'Extracting:\s+(.+?)\s+\.{3}', line)
            if m2:
                self.file_update.emit(m2.group(1))
        elif "Post-processing" in line:
            self._current_progress = 82
            self.progress_update.emit(82, 100)
            self.status_update.emit("正在修正文件后缀...")
        elif "Task Summary" in line or "=" * 10 in line:
            self._current_progress = 95
            self.progress_update.emit(95, 100)
            self.status_update.emit("即将完成...")

    def _on_finished(self, exit_code: int, exit_status: QProcess.ExitStatus):
        # Flush remaining buffer
        if self._buffer.strip():
            self._process_line(self._buffer.strip())
            self._buffer = ""

        if self._was_cancelled:
            self.progress_update.emit(0, 100)
            self.status_update.emit("已取消")
            self.cancelled.emit()
            return

        self.progress_update.emit(100, 100)

        if exit_status == QProcess.CrashExit:
            self.status_update.emit("进程异常终止")
            self.finished.emit(False, {})
            return

        success = exit_code == 0
        stats = {}

        if success:
            self.status_update.emit("解压完成")
        else:
            self.status_update.emit("解压失败")

        # Try to parse stats from log file
        if self._log_path and Path(self._log_path).is_file():
            try:
                with open(self._log_path) as fh:
                    for line in fh:
                        try:
                            entry = json.loads(line)
                            if entry.get("event") == "task_summary":
                                stats = entry
                                break
                        except json.JSONDecodeError:
                            continue
            except OSError:
                pass

        self.finished.emit(success, stats)

    def _on_error(self, error: QProcess.ProcessError):
        msg = {
            QProcess.FailedToStart: "无法启动解压程序，请检查 auto_extract 是否存在",
            QProcess.TimedOut: "进程超时",
            QProcess.WriteError: "写入错误",
            QProcess.ReadError: "读取错误",
            QProcess.UnknownError: "未知错误",
        }.get(error, f"进程错误: {error}")
        self.log_line.emit(f"[错误] {msg}")
        self.status_update.emit("发生错误")
        self.finished.emit(False, {})


def _sanitize_line(line: str) -> str:
    """Remove password from log lines."""
    # Remove --password value from startup log
    line = re.sub(r'--password\s+\S+', '--password ***', line)
    return line


# ── Main Window ──────────────────────────────────────────────────────────────

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self._seven_z_path = ""
        self._worker: ExtractWorker | None = None
        self._task_output_dir = ""
        self._task_log_path = ""

        self.setWindowTitle(APP_TITLE)
        self.setMinimumSize(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.resize(WINDOW_WIDTH, WINDOW_HEIGHT)

        # Central widget
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        # ── Header ──
        title_label = QLabel(APP_TITLE)
        title_font = QFont()
        title_font.setPointSize(20)
        title_font.setBold(True)
        title_label.setFont(title_font)
        root.addWidget(title_label)

        subtitle_label = QLabel(APP_SUBTITLE)
        subtitle_font = QFont()
        subtitle_font.setPointSize(12)
        subtitle_label.setFont(subtitle_font)
        subtitle_label.setStyleSheet("color: #666;")
        root.addWidget(subtitle_label)

        # ── Input folder ──
        root.addWidget(QLabel("输入文件夹"))
        input_row = QHBoxLayout()
        self._input_edit = QLineEdit()
        self._input_edit.setPlaceholderText("选择包含压缩包的文件夹...")
        input_btn = QPushButton("选择...")
        input_btn.clicked.connect(self._on_browse_input)
        input_row.addWidget(self._input_edit)
        input_row.addWidget(input_btn)
        root.addLayout(input_row)

        # ── Output folder ──
        root.addWidget(QLabel("输出文件夹"))
        output_row = QHBoxLayout()
        self._output_edit = QLineEdit()
        self._output_edit.setPlaceholderText("选择解压结果存放位置...")
        output_btn = QPushButton("选择...")
        output_btn.clicked.connect(self._on_browse_output)
        output_row.addWidget(self._output_edit)
        output_row.addWidget(output_btn)
        root.addLayout(output_row)

        # ── Password ──
        root.addWidget(QLabel("密码（可留空）"))
        pwd_row = QHBoxLayout()
        self._pwd_edit = QLineEdit()
        self._pwd_edit.setEchoMode(QLineEdit.Password)
        self._pwd_edit.setPlaceholderText("输入解压密码...")
        self._pwd_toggle = QPushButton("显示")
        self._pwd_toggle.setCheckable(True)
        self._pwd_toggle.toggled.connect(self._on_toggle_password)
        pwd_row.addWidget(self._pwd_edit)
        pwd_row.addWidget(self._pwd_toggle)
        root.addLayout(pwd_row)

        # ── Engine status ──
        root.addWidget(QLabel("解压组件"))
        engine_row = QHBoxLayout()
        self._engine_label = QLabel("检测中...")
        self._engine_label.setStyleSheet("padding: 4px 8px; border-radius: 4px;")
        detect_btn = QPushButton("检测")
        detect_btn.clicked.connect(self._on_detect_engine)
        change_btn = QPushButton("更改...")
        change_btn.clicked.connect(self._on_change_engine)
        engine_row.addWidget(self._engine_label)
        engine_row.addStretch()
        engine_row.addWidget(detect_btn)
        engine_row.addWidget(change_btn)
        root.addLayout(engine_row)

        # ── Separator ──
        sep1 = QWidget()
        sep1.setFixedHeight(1)
        sep1.setStyleSheet("background-color: #ddd;")
        root.addWidget(sep1)

        # ── Options ──
        opts_row = QHBoxLayout()
        self._recursive_cb = QCheckBox("递归解压")
        self._recursive_cb.setChecked(True)
        self._depth_spin = QSpinBox()
        self._depth_spin.setRange(0, 10)
        self._depth_spin.setValue(3)
        self._depth_spin.setFixedWidth(60)
        depth_label = QLabel("最大深度")

        self._fix_ext_cb = QCheckBox("自动修正文件后缀")
        self._fix_ext_cb.setChecked(True)

        self._verbose_cb = QCheckBox("显示详细日志")
        self._verbose_cb.setChecked(True)

        opts_row.addWidget(self._recursive_cb)
        opts_row.addWidget(depth_label)
        opts_row.addWidget(self._depth_spin)
        opts_row.addSpacing(20)
        opts_row.addWidget(self._fix_ext_cb)
        opts_row.addSpacing(20)
        opts_row.addWidget(self._verbose_cb)
        opts_row.addStretch()
        root.addLayout(opts_row)

        # ── Separator ──
        sep2 = QWidget()
        sep2.setFixedHeight(1)
        sep2.setStyleSheet("background-color: #ddd;")
        root.addWidget(sep2)

        # ── Action buttons ──
        btn_row = QHBoxLayout()
        self._start_btn = QPushButton("开始解压")
        self._start_btn.setStyleSheet("QPushButton { font-weight: bold; padding: 6px 20px; }")
        self._start_btn.clicked.connect(self._on_start)

        self._cancel_btn = QPushButton("取消")
        self._cancel_btn.setEnabled(False)
        self._cancel_btn.clicked.connect(self._on_cancel)

        self._open_output_btn = QPushButton("打开输出目录")
        self._open_output_btn.setEnabled(False)
        self._open_output_btn.clicked.connect(self._on_open_output)

        self._open_log_btn = QPushButton("打开日志")
        self._open_log_btn.setEnabled(False)
        self._open_log_btn.clicked.connect(self._on_open_log)

        btn_row.addWidget(self._start_btn)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addStretch()
        btn_row.addWidget(self._open_output_btn)
        btn_row.addWidget(self._open_log_btn)
        root.addLayout(btn_row)

        # ── Progress ──
        status_row = QHBoxLayout()
        self._status_label = QLabel("状态：等待开始")
        status_row.addWidget(self._status_label)
        status_row.addStretch()
        root.addLayout(status_row)

        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setTextVisible(True)
        root.addWidget(self._progress_bar)

        self._current_file_label = QLabel("当前文件：-")
        root.addWidget(self._current_file_label)

        # ── Log area ──
        log_header = QHBoxLayout()
        log_header.addWidget(QLabel("日志"))
        clear_log_btn = QPushButton("清空日志")
        clear_log_btn.clicked.connect(self._on_clear_log)
        log_header.addStretch()
        log_header.addWidget(clear_log_btn)
        root.addLayout(log_header)

        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        log_font = QFont("Menlo", 11)
        log_font.setStyleHint(QFont.Monospace)
        self._log_view.setFont(log_font)
        self._log_view.setMaximumBlockCount(5000)
        root.addWidget(self._log_view)

        # ── Initialize engine ──
        QTimer.singleShot(0, self._on_detect_engine)

    # ── Engine ────────────────────────────────────────────────────────────

    def _on_detect_engine(self):
        path, label = _resolve_7z_path()
        self._seven_z_path = path
        self._engine_label.setText(f"{'✅' if path else '❌'} {label}")
        if path:
            self._engine_label.setStyleSheet(
                "padding: 4px 8px; border-radius: 4px; background-color: #e8f5e9; color: #2e7d32;"
            )
        else:
            self._engine_label.setStyleSheet(
                "padding: 4px 8px; border-radius: 4px; background-color: #fce4ec; color: #c62828;"
            )

    def _on_change_engine(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择解压组件可执行文件",
            "/usr/local/bin",
            "可执行文件 (7z 7zz 7za);;所有文件 (*)",
        )
        if not path:
            return
        diag = _check_7z(path)
        if diag["ok"]:
            self._seven_z_path = path
            self._engine_label.setText(f"✅ 已就绪：手动指定")
            self._engine_label.setStyleSheet(
                "padding: 4px 8px; border-radius: 4px; background-color: #e8f5e9; color: #2e7d32;"
            )
        else:
            QMessageBox.warning(self, "解压组件不可用", f"选择的文件无效：\n{diag['issue']}")

    # ── Folder Browsing ───────────────────────────────────────────────────

    def _on_browse_input(self):
        path = QFileDialog.getExistingDirectory(self, "选择输入文件夹")
        if path:
            self._input_edit.setText(path)

    def _on_browse_output(self):
        path = QFileDialog.getExistingDirectory(self, "选择输出文件夹")
        if path:
            self._output_edit.setText(path)

    # ── Password Toggle ───────────────────────────────────────────────────

    def _on_toggle_password(self, checked: bool):
        if checked:
            self._pwd_edit.setEchoMode(QLineEdit.Normal)
            self._pwd_toggle.setText("隐藏")
        else:
            self._pwd_edit.setEchoMode(QLineEdit.Password)
            self._pwd_toggle.setText("显示")

    # ── Start / Cancel ────────────────────────────────────────────────────

    def _on_start(self):
        # Validate
        input_dir = self._input_edit.text().strip()
        output_dir = self._output_edit.text().strip()

        if not input_dir:
            QMessageBox.warning(self, "无法开始", "请选择输入文件夹。")
            return
        if not output_dir:
            QMessageBox.warning(self, "无法开始", "请选择输出文件夹。")
            return
        if not Path(input_dir).is_dir():
            QMessageBox.warning(self, "输入文件夹不存在", f"请选择一个有效的输入文件夹。\n{input_dir}")
            return

        # Check output dir is creatable
        try:
            Path(output_dir).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            QMessageBox.warning(self, "输出文件夹不可用", f"无法创建或访问输出文件夹。\n{e}")
            return

        if not self._seven_z_path:
            QMessageBox.warning(
                self, "解压组件未就绪",
                "未找到可用的解压组件。请重新检测或手动选择 7zz / 7z / 7za。",
            )
            return

        # Check CLI script
        if not CLI_SCRIPT.is_file():
            QMessageBox.critical(
                self, "解压程序缺失",
                f"找不到 auto_extract 脚本。\n期望位置：{CLI_SCRIPT}",
            )
            return

        self._set_ui_state("running")

        self._worker = ExtractWorker()
        self._worker.log_line.connect(self._on_log_line)
        self._worker.status_update.connect(self._on_status)
        self._worker.progress_update.connect(self._on_progress)
        self._worker.file_update.connect(self._on_file)
        self._worker.finished.connect(self._on_finished)
        self._worker.cancelled.connect(self._on_cancelled)

        password = self._pwd_edit.text()
        recursive = self._recursive_cb.isChecked()
        max_depth = self._depth_spin.value()
        fix_ext = self._fix_ext_cb.isChecked()

        self._worker.start(
            input_dir=input_dir,
            output_dir=output_dir,
            seven_z=self._seven_z_path,
            password=password,
            recursive=recursive,
            max_depth=max_depth,
            fix_extensions=fix_ext,
        )

    def _on_cancel(self):
        if self._worker:
            self._worker.cancel()

    # ── Worker Callbacks ──────────────────────────────────────────────────

    def _on_log_line(self, text: str):
        self._log_view.appendPlainText(text)
        # Auto-scroll to bottom
        sb = self._log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_status(self, text: str):
        self._status_label.setText(f"状态：{text}")

    def _on_progress(self, current: int, total: int):
        self._progress_bar.setRange(0, total)
        self._progress_bar.setValue(current)

    def _on_file(self, filename: str):
        self._current_file_label.setText(f"当前文件：{filename}")

    def _on_finished(self, success: bool, stats: dict):
        self._task_output_dir = self._worker.get_task_output_dir() if self._worker else ""
        self._task_log_path = self._worker.get_log_path() if self._worker else ""

        self._set_ui_state("done")
        self._progress_bar.setValue(100)
        self._current_file_label.setText("当前文件：-")

        if success:
            scanned = stats.get("scanned", "?")
            extracted = stats.get("extracted", "?")
            failed = stats.get("failed", "?")
            renamed = stats.get("renamed", "?")
            skipped = stats.get("skipped", "?")

            msg = (
                "解压任务已完成。\n\n"
                f"输出目录：\n{self._task_output_dir}\n\n"
                f"成功：{extracted}  失败：{failed}\n"
                f"重命名：{renamed}  跳过：{skipped}\n"
                f"扫描：{scanned}"
            )
            dlg = QMessageBox(self)
            dlg.setWindowTitle("解压完成")
            dlg.setText(msg)
            dlg.setIcon(QMessageBox.Information)
            open_btn = dlg.addButton("打开输出目录", QMessageBox.ActionRole)
            dlg.addButton(QMessageBox.Close)
            dlg.exec()
            if dlg.clickedButton() == open_btn:
                self._open_in_finder(self._task_output_dir)
        else:
            msg = "没有成功完成解压任务。请检查文件是否为有效压缩包、密码是否正确，或查看日志。"
            dlg = QMessageBox(self)
            dlg.setWindowTitle("解压失败")
            dlg.setText(msg)
            dlg.setIcon(QMessageBox.Warning)
            log_btn = dlg.addButton("打开日志", QMessageBox.ActionRole)
            dlg.addButton(QMessageBox.Close)
            dlg.exec()
            if dlg.clickedButton() == log_btn:
                self._on_open_log()

    def _on_cancelled(self):
        self._task_output_dir = self._worker.get_task_output_dir() if self._worker else ""
        self._set_ui_state("done")
        msg = "解压任务已取消。已生成的文件不会被删除。"
        dlg = QMessageBox(self)
        dlg.setWindowTitle("任务已取消")
        dlg.setText(msg)
        dlg.setIcon(QMessageBox.Information)
        open_btn = dlg.addButton("打开输出目录", QMessageBox.ActionRole)
        dlg.addButton(QMessageBox.Close)
        dlg.exec()
        if dlg.clickedButton() == open_btn and self._task_output_dir:
            self._open_in_finder(self._task_output_dir)

    # ── Open Output / Log ─────────────────────────────────────────────────

    def _on_open_output(self):
        if self._task_output_dir and Path(self._task_output_dir).is_dir():
            self._open_in_finder(self._task_output_dir)
        else:
            # Try to find the most recent extracted_* dir in the output base
            output_base = self._output_edit.text().strip()
            if output_base and Path(output_base).is_dir():
                dirs = sorted(
                    Path(output_base).glob("extracted_*"),
                    key=lambda p: p.stat().st_mtime, reverse=True,
                )
                if dirs:
                    self._open_in_finder(str(dirs[0]))
                    return
            QMessageBox.information(self, "提示", "暂无可用的输出目录。")

    def _on_open_log(self):
        # Try known log path
        if self._task_log_path and Path(self._task_log_path).is_file():
            subprocess.run(["open", self._task_log_path])
            return
        # Try to find log in output dir
        if self._task_output_dir:
            log_path = Path(self._task_output_dir) / "_extract_log.jsonl"
            if log_path.is_file():
                subprocess.run(["open", str(log_path)])
                return
        # Try the output base
        output_base = self._output_edit.text().strip()
        if output_base and Path(output_base).is_dir():
            dirs = sorted(
                Path(output_base).glob("extracted_*"),
                key=lambda p: p.stat().st_mtime, reverse=True,
            )
            if dirs:
                log = dirs[0] / "_extract_log.jsonl"
                if log.is_file():
                    subprocess.run(["open", str(log)])
                    return
        QMessageBox.information(self, "提示", "日志文件暂不可用。")

    def _on_clear_log(self):
        self._log_view.clear()

    # ── Helpers ───────────────────────────────────────────────────────────

    def _set_ui_state(self, state: str):
        """Set UI to 'idle', 'running', or 'done'."""
        running = state == "running"

        self._start_btn.setEnabled(not running)
        self._cancel_btn.setEnabled(running)

        self._input_edit.setEnabled(not running)
        self._output_edit.setEnabled(not running)
        self._pwd_edit.setEnabled(not running)
        self._pwd_toggle.setEnabled(not running)
        self._recursive_cb.setEnabled(not running)
        self._depth_spin.setEnabled(not running)
        self._fix_ext_cb.setEnabled(not running)
        self._verbose_cb.setEnabled(not running)

        if state == "done":
            self._open_output_btn.setEnabled(True)
            self._open_log_btn.setEnabled(True)
            self._progress_bar.setValue(100)
        elif state == "running":
            self._open_output_btn.setEnabled(False)
            self._open_log_btn.setEnabled(False)
            self._progress_bar.setValue(0)

    @staticmethod
    def _open_in_finder(path: str):
        subprocess.run(["open", path])


# ── Entry Point ──────────────────────────────────────────────────────────────


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setStyle("macOS")

    # Global font tweak for macOS
    font = QFont()
    font.setPointSize(13)
    app.setFont(font)

    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
