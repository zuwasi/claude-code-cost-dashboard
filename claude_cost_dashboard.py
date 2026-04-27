#!/usr/bin/env python3
# Copyright 2026 zuwasi
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
Claude Code Cost Dashboard (Qt6).

A desktop dashboard that:
  1. Lets you point at a repo on disk.
  2. Calls `claude -p` to analyze the repo and SUGGEST a set of typical
     tasks tailored to that codebase (e.g. "add input validation to the
     REST handlers", "write integration tests for the parser").
  3. Lets you pick which suggested tasks to estimate.
  4. For each chosen task, runs `claude -p` with a prompt that demands
     the task be done CORRECTLY, with DOCUMENTATION and TESTING, and
     captures the per-task cost / tokens / duration that Claude reports.
  5. Displays per-task results and a rolled-up cost estimate.

This is a forecasting / planning aid, not a quote. It uses Claude Code's
own cost reporting (`total_cost_usd` from `--output-format json`).

Requires:
    - Python 3.9+
    - PyQt6
    - Claude Code CLI (`claude` on PATH), authenticated
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QAction, QFont
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class SuggestedTask:
    name: str
    description: str
    rationale: str = ""
    weight_per_day: float = 1.0


@dataclass
class TaskCost:
    name: str
    cost_usd: float = 0.0
    duration_sec: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    total_tokens: int = 0
    num_turns: int = 0
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Claude CLI helpers
# ---------------------------------------------------------------------------


def claude_on_path() -> Optional[str]:
    """Return absolute path to `claude` (or its npm shim) if found, else None."""
    return shutil.which("claude")


def _resolve_claude_invocation() -> Optional[List[str]]:
    """
    Return the argv prefix to launch Claude Code WITHOUT going through the
    Windows .CMD shim (which mangles multi-line argv via cmd.exe re-quoting).

    On Windows, prefers ['<node.exe>', '<...>\\cli.js']. Falls back to the
    plain `claude` exe on Unix.
    """
    exe = claude_on_path()
    if not exe:
        return None

    # Unix: claude is a real script with a shebang, no shim issue.
    if os.name != "nt":
        return [exe]

    # Windows: locate cli.js next to the npm shim and call node directly.
    shim_dir = Path(exe).parent
    cli_js = shim_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    node_exe = shutil.which("node")
    if cli_js.is_file() and node_exe:
        return [node_exe, str(cli_js)]

    # Last resort: invoke the .CMD via shell (multi-line prompts may break).
    return [exe]


def run_claude(
    repo_path: Path,
    prompt: str,
    model: str,
    timeout: int,
) -> tuple[Optional[dict], Optional[str], float]:
    """
    Run `claude -p` once. Returns (parsed_json, error_string, duration_sec).
    """
    invocation = _resolve_claude_invocation()
    if not invocation:
        return None, "`claude` not found on PATH — install Claude Code first", 0.0

    cmd = invocation + [
        "-p", prompt,
        "--output-format", "json",
        "--permission-mode", "bypassPermissions",
        "--model", model,
    ]
    # If we had to fall back to the .CMD shim, we must use shell=True.
    use_shell = (
        os.name == "nt"
        and len(invocation) == 1
        and invocation[0].lower().endswith((".cmd", ".bat"))
    )
    start = time.time()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=use_shell,
        )
    except subprocess.TimeoutExpired:
        return None, f"timeout after {timeout}s", time.time() - start
    except FileNotFoundError:
        return None, "`claude` not found on PATH — install Claude Code first", 0.0

    duration = time.time() - start
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip().replace("\n", " ")[:300]
        return None, f"exit {proc.returncode}: {stderr}", duration
    try:
        return json.loads(proc.stdout), None, duration
    except json.JSONDecodeError as e:
        return None, f"json decode failed: {e}", duration


def extract_cost(data: dict) -> TaskCost:
    usage = data.get("usage") or {}
    tc = TaskCost(name="")
    tc.input_tokens = int(usage.get("input_tokens") or 0)
    tc.output_tokens = int(usage.get("output_tokens") or 0)
    tc.cache_read_tokens = int(usage.get("cache_read_input_tokens") or 0)
    tc.cache_creation_tokens = int(usage.get("cache_creation_input_tokens") or 0)
    tc.total_tokens = (
        tc.input_tokens
        + tc.output_tokens
        + tc.cache_read_tokens
        + tc.cache_creation_tokens
    )
    tc.cost_usd = float(data.get("total_cost_usd") or data.get("cost_usd") or 0.0)
    tc.num_turns = int(data.get("num_turns") or 0)
    return tc


# ---------------------------------------------------------------------------
# Worker threads
# ---------------------------------------------------------------------------


SUGGEST_PROMPT_TEMPLATE = """\
You are analyzing the repository in the current working directory in order
to suggest typical software-engineering tasks that a developer would
realistically be asked to do on this codebase in the next few weeks.

Step 1: briefly skim the repo (top-level layout, README, a few key source
files) — DO NOT modify any files.

Step 2: return EXACTLY a JSON array (and nothing else, no markdown fences)
of 5 to 7 task suggestions. Each element MUST be an object with these
fields:

  - "name":        a short snake_case identifier (max ~30 chars)
  - "description": one sentence describing the concrete task, specific to
                   THIS repo (mention real file/module names where useful)
  - "rationale":   one sentence on why this task matters for this repo
  - "weight_per_day": a number between 0.1 and 5 estimating how often a
                     typical dev would do this kind of task per active
                     workday on this codebase

Tasks should reflect the actual character of this codebase: the languages
used, the apparent maturity, missing tests, obvious refactor targets, etc.
Prefer concrete tasks ("add pagination to /api/users endpoint") over
generic ones ("improve code quality").

Output ONLY the JSON array. No prose, no code fences.
"""


ESTIMATE_PROMPT_TEMPLATE = """\
You are being asked to perform the following task on the repository in the
current working directory:

TASK: {description}

Do this task PROPERLY and COMPLETELY, as if you were going to ship it:

  1. Read whatever source files you need to understand the change.
  2. Plan the implementation.
  3. Write the actual code change (in your response only — DO NOT write
     to disk, DO NOT modify files).
  4. Write accompanying DOCUMENTATION (docstrings, README updates,
     usage notes) for the change.
  5. Write accompanying TESTS (unit tests, and integration tests where
     appropriate) that would give real confidence the change works.
  6. Briefly note any follow-up work or risks.

Be thorough. The point of this exercise is to measure the realistic cost
of doing this task correctly, including docs and tests — not the cost of
a quick sketch.

Do not modify any files on disk. Put everything in your response.
"""


class SuggestWorker(QThread):
    finished_ok = pyqtSignal(list, dict)        # tasks, raw_cost_dict
    failed = pyqtSignal(str)
    log = pyqtSignal(str)

    def __init__(self, repo: Path, model: str, timeout: int):
        super().__init__()
        self.repo = repo
        self.model = model
        self.timeout = timeout

    def run(self) -> None:
        self.log.emit(f"Asking Claude to analyze {self.repo} ...")
        data, err, dur = run_claude(
            self.repo, SUGGEST_PROMPT_TEMPLATE, self.model, self.timeout
        )
        if err:
            self.failed.emit(err)
            return

        # Claude returns its answer as a string in `result` (Claude Code JSON
        # envelope). Fall back to other common keys just in case.
        text = (
            data.get("result")
            or data.get("response")
            or data.get("content")
            or ""
        )
        if isinstance(text, list):
            # Some versions return content as a list of {type,text} chunks
            text = "".join(
                c.get("text", "") for c in text if isinstance(c, dict)
            )

        text = text.strip()
        # Strip accidental code fences
        if text.startswith("```"):
            text = text.strip("`")
            # remove possible leading "json\n"
            if text.lower().startswith("json"):
                text = text[4:]
        # Find first '[' and last ']' to be lenient
        lb, rb = text.find("["), text.rfind("]")
        if lb == -1 or rb == -1 or rb < lb:
            self.failed.emit(
                "Could not locate a JSON array in Claude's reply. "
                "Raw reply:\n" + text[:500]
            )
            return
        try:
            arr = json.loads(text[lb : rb + 1])
        except json.JSONDecodeError as e:
            self.failed.emit(f"JSON parse error: {e}\nRaw:\n{text[:500]}")
            return

        suggestions: List[SuggestedTask] = []
        for item in arr:
            if not isinstance(item, dict):
                continue
            try:
                suggestions.append(
                    SuggestedTask(
                        name=str(item.get("name", "task"))[:60],
                        description=str(item.get("description", "")).strip(),
                        rationale=str(item.get("rationale", "")).strip(),
                        weight_per_day=float(item.get("weight_per_day", 1) or 1),
                    )
                )
            except (TypeError, ValueError):
                continue

        if not suggestions:
            self.failed.emit("Claude returned no usable task suggestions.")
            return

        analyze_cost = extract_cost(data)
        analyze_cost.name = "(repo analysis)"
        analyze_cost.duration_sec = dur
        self.log.emit(
            f"Got {len(suggestions)} suggestions "
            f"(analysis cost ${analyze_cost.cost_usd:.4f}, {dur:.1f}s)."
        )
        self.finished_ok.emit(
            suggestions,
            {
                "cost_usd": analyze_cost.cost_usd,
                "duration_sec": dur,
                "total_tokens": analyze_cost.total_tokens,
            },
        )


class EstimateWorker(QThread):
    one_done = pyqtSignal(int, object)   # index, TaskCost
    all_done = pyqtSignal()
    log = pyqtSignal(str)

    def __init__(
        self,
        repo: Path,
        tasks: List[SuggestedTask],
        model: str,
        timeout: int,
    ):
        super().__init__()
        self.repo = repo
        self.tasks = tasks
        self.model = model
        self.timeout = timeout
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        for i, t in enumerate(self.tasks):
            if self._cancel:
                self.log.emit("Cancelled.")
                break
            self.log.emit(f"[{i+1}/{len(self.tasks)}] estimating: {t.name}")
            prompt = ESTIMATE_PROMPT_TEMPLATE.format(description=t.description)
            data, err, dur = run_claude(self.repo, prompt, self.model, self.timeout)
            if err:
                tc = TaskCost(name=t.name, error=err, duration_sec=dur)
            else:
                tc = extract_cost(data)
                tc.name = t.name
                tc.duration_sec = dur
            self.one_done.emit(i, tc)
        self.all_done.emit()


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------


class TaskRow(QWidget):
    """One suggested task: checkbox + name + description + weight spin."""

    def __init__(self, task: SuggestedTask):
        super().__init__()
        self.task = task
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)

        self.check = QCheckBox()
        self.check.setChecked(True)
        layout.addWidget(self.check)

        text_box = QVBoxLayout()
        name_lbl = QLabel(f"<b>{task.name}</b>")
        name_lbl.setTextFormat(Qt.TextFormat.RichText)
        text_box.addWidget(name_lbl)
        desc_lbl = QLabel(task.description)
        desc_lbl.setWordWrap(True)
        text_box.addWidget(desc_lbl)
        if task.rationale:
            rat = QLabel(f"<i>why: {task.rationale}</i>")
            rat.setTextFormat(Qt.TextFormat.RichText)
            rat.setWordWrap(True)
            rat.setStyleSheet("color: #666;")
            text_box.addWidget(rat)
        layout.addLayout(text_box, stretch=1)

        weight_box = QVBoxLayout()
        weight_box.addWidget(QLabel("times/day"))
        self.weight = QSpinBox()
        self.weight.setRange(0, 50)
        self.weight.setValue(int(round(task.weight_per_day)))
        weight_box.addWidget(self.weight)
        layout.addLayout(weight_box)

    def is_selected(self) -> bool:
        return self.check.isChecked()

    def updated_task(self) -> SuggestedTask:
        self.task.weight_per_day = float(self.weight.value())
        return self.task


class Dashboard(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Claude Code Cost Dashboard")
        self.resize(1100, 780)

        self.repo_path: Optional[Path] = None
        self.task_rows: List[TaskRow] = []
        self.results: List[TaskCost] = []
        self.analysis_cost: float = 0.0
        self.suggest_worker: Optional[SuggestWorker] = None
        self.estimate_worker: Optional[EstimateWorker] = None

        self._build_ui()
        self._check_claude()

    # ---- UI construction --------------------------------------------------

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)

        # Top: repo picker + model + team controls
        top = QGroupBox("Project")
        top_layout = QHBoxLayout(top)

        top_layout.addWidget(QLabel("Repo:"))
        self.repo_edit = QLineEdit()
        self.repo_edit.setPlaceholderText("Path to a git repository on disk")
        top_layout.addWidget(self.repo_edit, stretch=1)

        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._on_browse)
        top_layout.addWidget(browse_btn)

        top_layout.addSpacing(12)
        top_layout.addWidget(QLabel("Model:"))
        self.model_combo = QComboBox()
        self.model_combo.addItems(["sonnet", "opus", "haiku"])
        top_layout.addWidget(self.model_combo)

        top_layout.addSpacing(12)
        top_layout.addWidget(QLabel("Devs:"))
        self.devs_spin = QSpinBox()
        self.devs_spin.setRange(1, 500)
        self.devs_spin.setValue(5)
        top_layout.addWidget(self.devs_spin)

        top_layout.addWidget(QLabel("Active days/mo:"))
        self.days_spin = QSpinBox()
        self.days_spin.setRange(1, 31)
        self.days_spin.setValue(20)
        top_layout.addWidget(self.days_spin)

        outer.addWidget(top)

        # Action row
        action = QHBoxLayout()
        self.analyze_btn = QPushButton("1. Analyze repo & suggest tasks")
        self.analyze_btn.clicked.connect(self._on_analyze)
        action.addWidget(self.analyze_btn)

        self.estimate_btn = QPushButton("2. Estimate real cost (with docs + tests)")
        self.estimate_btn.setEnabled(False)
        self.estimate_btn.clicked.connect(self._on_estimate)
        action.addWidget(self.estimate_btn)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        action.addWidget(self.cancel_btn)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        action.addWidget(self.progress, stretch=1)

        outer.addLayout(action)

        # Splitter: tasks (left) | results+log (right)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Suggested tasks panel
        tasks_box = QGroupBox("Suggested tasks (uncheck any you don't want)")
        tasks_layout = QVBoxLayout(tasks_box)
        self.tasks_scroll = QScrollArea()
        self.tasks_scroll.setWidgetResizable(True)
        self.tasks_inner = QWidget()
        self.tasks_inner_layout = QVBoxLayout(self.tasks_inner)
        self.tasks_inner_layout.addStretch(1)
        self.tasks_scroll.setWidget(self.tasks_inner)
        tasks_layout.addWidget(self.tasks_scroll)
        splitter.addWidget(tasks_box)

        # Right side: results table + summary + log
        right = QWidget()
        right_layout = QVBoxLayout(right)

        results_box = QGroupBox("Per-task cost")
        rb = QVBoxLayout(results_box)
        self.results_table = QTableWidget(0, 5)
        self.results_table.setHorizontalHeaderLabels(
            ["Task", "Cost (USD)", "Tokens", "Turns", "Time (s)"]
        )
        self.results_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self.results_table.verticalHeader().setVisible(False)
        rb.addWidget(self.results_table)
        right_layout.addWidget(results_box, stretch=2)

        summary_box = QGroupBox("Forecast")
        sb = QVBoxLayout(summary_box)
        self.summary_label = QLabel("Run an analysis to begin.")
        f = self.summary_label.font()
        f.setPointSize(f.pointSize() + 1)
        self.summary_label.setFont(f)
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextFormat(Qt.TextFormat.RichText)
        sb.addWidget(self.summary_label)
        right_layout.addWidget(summary_box)

        log_box = QGroupBox("Log")
        lb = QVBoxLayout(log_box)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.log_view.setFont(mono)
        lb.addWidget(self.log_view)
        right_layout.addWidget(log_box, stretch=1)

        splitter.addWidget(right)
        splitter.setSizes([450, 650])
        outer.addWidget(splitter, stretch=1)

        self.setStatusBar(QStatusBar())

    # ---- helpers ----------------------------------------------------------

    def _check_claude(self) -> None:
        path = claude_on_path()
        if path:
            self.statusBar().showMessage(f"claude CLI: {path}")
        else:
            self.statusBar().showMessage(
                "WARNING: `claude` not found on PATH — install Claude Code first."
            )

    def _log(self, msg: str) -> None:
        self.log_view.appendPlainText(msg)

    def _clear_tasks(self) -> None:
        for row in self.task_rows:
            row.setParent(None)
            row.deleteLater()
        self.task_rows = []

    def _clear_results(self) -> None:
        self.results = []
        self.results_table.setRowCount(0)
        self.summary_label.setText("Run estimation to begin.")

    def _set_busy(self, busy: bool) -> None:
        self.analyze_btn.setEnabled(not busy)
        self.estimate_btn.setEnabled(not busy and bool(self.task_rows))
        self.cancel_btn.setEnabled(busy and self.estimate_worker is not None)
        self.progress.setVisible(busy)
        self.progress.setRange(0, 0 if busy else 1)

    # ---- slots ------------------------------------------------------------

    def _on_browse(self) -> None:
        start = self.repo_edit.text().strip() or os.path.expanduser("~")
        path = QFileDialog.getExistingDirectory(self, "Choose a repository", start)
        if path:
            self.repo_edit.setText(path)

    def _on_analyze(self) -> None:
        if not claude_on_path():
            QMessageBox.critical(
                self,
                "Claude not found",
                "The `claude` CLI was not found on PATH.\n\n"
                "Install Claude Code and authenticate it before using "
                "this dashboard.",
            )
            return

        repo = Path(self.repo_edit.text().strip()).expanduser()
        if not repo.is_dir():
            QMessageBox.warning(self, "Invalid repo", f"Not a directory:\n{repo}")
            return
        self.repo_path = repo
        self._clear_tasks()
        self._clear_results()
        self.analysis_cost = 0.0

        self._set_busy(True)
        self._log(f"--- Analyzing {repo} ---")

        self.suggest_worker = SuggestWorker(
            repo, self.model_combo.currentText(), timeout=600
        )
        self.suggest_worker.log.connect(self._log)
        self.suggest_worker.finished_ok.connect(self._on_suggest_ok)
        self.suggest_worker.failed.connect(self._on_suggest_fail)
        self.suggest_worker.start()

    def _on_suggest_ok(self, suggestions: list, analysis: dict) -> None:
        self._set_busy(False)
        self.analysis_cost = float(analysis.get("cost_usd", 0.0))
        self._log(
            f"Repo analysis cost: ${self.analysis_cost:.4f} "
            f"({analysis.get('total_tokens', 0):,} tokens)"
        )
        # Insert rows before the trailing stretch
        for s in suggestions:
            row = TaskRow(s)
            self.task_rows.append(row)
            self.tasks_inner_layout.insertWidget(
                self.tasks_inner_layout.count() - 1, row
            )
        self.estimate_btn.setEnabled(True)
        self.statusBar().showMessage(
            f"{len(suggestions)} task(s) suggested. Tweak weights and click Estimate."
        )

    def _on_suggest_fail(self, msg: str) -> None:
        self._set_busy(False)
        self._log("ANALYSIS FAILED: " + msg)
        QMessageBox.critical(self, "Analysis failed", msg)

    def _on_estimate(self) -> None:
        chosen = [r.updated_task() for r in self.task_rows if r.is_selected()]
        if not chosen:
            QMessageBox.information(
                self, "No tasks", "Select at least one task to estimate."
            )
            return
        if self.repo_path is None:
            return

        self._clear_results()
        self.results_table.setRowCount(len(chosen))
        for i, t in enumerate(chosen):
            self.results_table.setItem(i, 0, QTableWidgetItem(t.name))
            self.results_table.setItem(i, 1, QTableWidgetItem("…"))
            self.results_table.setItem(i, 2, QTableWidgetItem("…"))
            self.results_table.setItem(i, 3, QTableWidgetItem("…"))
            self.results_table.setItem(i, 4, QTableWidgetItem("…"))

        self._chosen_for_run = chosen
        self.estimate_worker = EstimateWorker(
            self.repo_path,
            chosen,
            self.model_combo.currentText(),
            timeout=900,
        )
        self.estimate_worker.log.connect(self._log)
        self.estimate_worker.one_done.connect(self._on_one_done)
        self.estimate_worker.all_done.connect(self._on_all_done)
        self._set_busy(True)
        self.cancel_btn.setEnabled(True)
        self._log("--- Estimating chosen tasks (real cost: code + docs + tests) ---")
        self.estimate_worker.start()

    def _on_cancel(self) -> None:
        if self.estimate_worker:
            self.estimate_worker.cancel()
            self.cancel_btn.setEnabled(False)

    def _on_one_done(self, idx: int, tc: TaskCost) -> None:
        self.results.append(tc)
        if tc.error:
            self.results_table.setItem(idx, 1, QTableWidgetItem("ERROR"))
            self.results_table.setItem(idx, 2, QTableWidgetItem("-"))
            self.results_table.setItem(idx, 3, QTableWidgetItem("-"))
            self.results_table.setItem(
                idx, 4, QTableWidgetItem(f"{tc.duration_sec:.1f}")
            )
            self._log(f"  {tc.name}: ERROR — {tc.error}")
        else:
            self.results_table.setItem(
                idx, 1, QTableWidgetItem(f"${tc.cost_usd:.4f}")
            )
            self.results_table.setItem(
                idx, 2, QTableWidgetItem(f"{tc.total_tokens:,}")
            )
            self.results_table.setItem(idx, 3, QTableWidgetItem(str(tc.num_turns)))
            self.results_table.setItem(
                idx, 4, QTableWidgetItem(f"{tc.duration_sec:.1f}")
            )
            self._log(
                f"  {tc.name}: ${tc.cost_usd:.4f}  "
                f"{tc.total_tokens:,} tok  "
                f"{tc.num_turns} turns  {tc.duration_sec:.1f}s"
            )

    def _on_all_done(self) -> None:
        self._set_busy(False)
        self.cancel_btn.setEnabled(False)
        self._render_summary()
        self._log("--- Done ---")

    # ---- summary ----------------------------------------------------------

    def _render_summary(self) -> None:
        valid = [r for r in self.results if r.error is None and r.cost_usd > 0]
        if not valid:
            self.summary_label.setText(
                "<b>No valid results.</b> Check the log for errors."
            )
            return

        # Map results back to chosen tasks (ordered) so we can use weights.
        weight_by_name = {
            t.name: t.weight_per_day for t in getattr(self, "_chosen_for_run", [])
        }

        per_task_total = sum(r.cost_usd for r in valid)
        per_dev_per_day = sum(
            r.cost_usd * weight_by_name.get(r.name, 1.0) for r in valid
        )
        devs = self.devs_spin.value()
        days = self.days_spin.value()

        per_dev_per_month = per_dev_per_day * days
        team_per_month = per_dev_per_month * devs
        team_per_year = team_per_month * 12

        seats_yr = 100 * devs * 12  # Premium @ $100/seat/mo, annual billing
        overage = max(0.0, team_per_year - seats_yr)
        expected = seats_yr + overage

        html = f"""
        <table cellpadding="4">
        <tr><td><b>Repo analysis (one-off):</b></td>
            <td align="right">${self.analysis_cost:,.4f}</td></tr>
        <tr><td><b>Sum of one run of selected tasks:</b></td>
            <td align="right">${per_task_total:,.4f}</td></tr>
        <tr><td><b>Per dev / active day (weighted):</b></td>
            <td align="right">${per_dev_per_day:,.2f}</td></tr>
        <tr><td><b>Per dev / month ({days} days):</b></td>
            <td align="right">${per_dev_per_month:,.2f}</td></tr>
        <tr><td><b>Team ({devs} devs) / month:</b></td>
            <td align="right">${team_per_month:,.2f}</td></tr>
        <tr><td><b>Team ({devs} devs) / year:</b></td>
            <td align="right">${team_per_year:,.2f}</td></tr>
        <tr><td colspan="2"><hr></td></tr>
        <tr><td>Premium seats list price:</td>
            <td align="right">${seats_yr:,.2f}/yr</td></tr>
        <tr><td>Estimated overage above seats:</td>
            <td align="right">${overage:,.2f}/yr</td></tr>
        <tr><td><b>Expected total cost:</b></td>
            <td align="right"><b>${expected:,.2f}/yr</b></td></tr>
        </table>
        <p style="color:#666;">Costs come from Claude Code's own
        <code>total_cost_usd</code> field. Each task was run with a prompt
        that demanded the change be done correctly with documentation and
        testing — this is meant to reflect <i>real</i> per-task spend, not
        a quick sketch. Real bills can still run 1.5–3× higher due to
        iteration, long autonomous sessions, and MCP context bloat.</p>
        """
        self.summary_label.setText(html)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main() -> int:
    app = QApplication(sys.argv)
    win = Dashboard()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
