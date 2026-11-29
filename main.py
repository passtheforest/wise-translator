import datetime
import html
import queue
import sys
import threading
import webbrowser
from pathlib import Path
from typing import List, Tuple

from PySide6.QtCore import QPoint, Qt, QTimer, Signal, QObject
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizeGrip,
    QSlider,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from audio_capture import SystemAudioCapturer
from config import APP_VERSION, LOGS_DIR, load_config, save_config
from translator import transcribe_and_translate_audio
from updater import (
    UpdateInfo,
    can_self_replace_windows_exe,
    check_for_updates,
    download_and_replace_windows_exe,
)


class WorkerSignals(QObject):
    subtitle_ready = Signal(str, str)   # en, ko
    status_changed = Signal(str)
    error_occurred = Signal(str)
    update_found = Signal(object, bool)  # UpdateInfo | None, manual_check


class SubtitleOverlay(QWidget):
    """
    Zoom, 브라우저, 어떤 프로그램 위에도 항상 떠 있는 반투명 자막 오버레이 창.
    마우스로 드래그 이동 및 우측 하단 크기 조절 가능.
    """

    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = cfg
        self._drag_pos: QPoint | None = None
        self._history: List[Tuple[str, str]] = []

        self.setWindowFlags(
            Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._setup_ui()
        self.apply_style(cfg)
        self._place_default_position()

    def _setup_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.container = QWidget()
        self.container.setObjectName("subtitleContainer")
        inner = QVBoxLayout(self.container)
        inner.setContentsMargins(20, 14, 20, 10)
        inner.setSpacing(6)

        header = QHBoxLayout()
        self.hint_label = QLabel("슬기로운 실시간 자막 (드래그하여 위치 이동)")
        self.hint_label.setStyleSheet("color: rgba(255,255,255,0.55); font-size: 11px;")
        header.addWidget(self.hint_label)
        header.addStretch()
        inner.addLayout(header)

        self.text_label = QLabel("회의 소리를 기다리고 있습니다...")
        self.text_label.setWordWrap(True)
        self.text_label.setTextFormat(Qt.TextFormat.RichText)
        self.text_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        inner.addWidget(self.text_label, 1)

        bottom_row = QHBoxLayout()
        bottom_row.addStretch()
        grip = QSizeGrip(self)
        grip.setFixedSize(16, 16)
        bottom_row.addWidget(grip)
        inner.addLayout(bottom_row)

        outer.addWidget(self.container)

    def _place_default_position(self) -> None:
        screen = QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            w = min(920, int(geo.width() * 0.72))
            h = 175
            x = geo.x() + (geo.width() - w) // 2
            y = geo.y() + geo.height() - h - 36
            self.setGeometry(x, y, w, h)
        else:
            self.resize(860, 175)

    def apply_style(self, cfg: dict) -> None:
        self.cfg = cfg
        opacity_pct = int(cfg.get("overlay_opacity", 82))
        alpha = max(0.35, min(0.95, opacity_pct / 100.0))
        self.container.setStyleSheet(
            f"#subtitleContainer {{"
            f"  background-color: rgba(18, 20, 28, {alpha:.2f});"
            f"  border: 1px solid rgba(255, 255, 255, 0.18);"
            f"  border-radius: 14px;"
            f"}}"
        )
        self._render()

    def add_subtitle(self, en: str, ko: str) -> None:
        self._history.append((en, ko))
        if len(self._history) > 2:
            self._history = self._history[-2:]
        self._render()

    def set_placeholder(self, msg: str) -> None:
        self._history.clear()
        font_size = int(self.cfg.get("font_size", 22))
        self.text_label.setText(
            f"<div style='color:#cbd5e1; font-size:{max(15, font_size - 3)}px;'>"
            f"{html.escape(msg)}</div>"
        )

    def _render(self) -> None:
        if not self._history:
            return
        font_size = int(self.cfg.get("font_size", 22))
        en_size = max(13, int(font_size * 0.68))
        show_en = bool(self.cfg.get("show_english", True))

        blocks = []
        for idx, (en, ko) in enumerate(self._history):
            is_latest = idx == len(self._history) - 1
            ko_color = "#ffffff" if is_latest else "#94a3b8"
            en_color = "#93c5fd" if is_latest else "#64748b"
            ko_html = (
                f"<div style='color:{ko_color}; font-size:{font_size}px; "
                f"font-weight:700; line-height:1.35;'>{html.escape(ko)}</div>"
            )
            if show_en and en:
                en_html = (
                    f"<div style='color:{en_color}; font-size:{en_size}px; "
                    f"margin-bottom:2px;'>{html.escape(en)}</div>"
                )
                blocks.append(en_html + ko_html)
            else:
                blocks.append(ko_html)

        self.text_label.setText("<div style='margin-bottom:8px;'>" + "</div><div style='margin-top:8px;'>".join(blocks) + "</div>")

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:
        self._drag_pos = None


class SettingsDialog(QDialog):
    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("슬기로운 실시간 자막 - 설정")
        self.resize(520, 560)
        self.cfg = dict(cfg)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.engine_combo = QComboBox()
        self.engine_combo.addItem("Gemini API 단독 (음성인식 + 한국어 번역 · 추천)", "gemini_only")
        self.engine_combo.addItem("Gemini 음성인식 + DeepL 한국어 번역", "gemini_deepl")
        idx = self.engine_combo.findData(self.cfg.get("engine", "gemini_only"))
        if idx >= 0:
            self.engine_combo.setCurrentIndex(idx)
        form.addRow("번역 엔진", self.engine_combo)

        self.gemini_input = QLineEdit(self.cfg.get("gemini_api_key", ""))
        self.gemini_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.gemini_input.setPlaceholderText("AIzaSy... (Google AI Studio API 키)")
        form.addRow("Gemini API 키 *", self.gemini_input)

        self.deepl_input = QLineEdit(self.cfg.get("deepl_api_key", ""))
        self.deepl_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.deepl_input.setPlaceholderText("DeepL 선택 시 입력 (:fx 포함)")
        form.addRow("DeepL API 키", self.deepl_input)

        self.lang_combo = QComboBox()
        for label, val in [
            ("영어 (English)", "English"),
            ("일본어 (Japanese)", "Japanese"),
            ("중국어 (Chinese)", "Chinese"),
            ("스페인어 (Spanish)", "Spanish"),
            ("프랑스어 (French)", "French"),
            ("독일어 (German)", "German"),
        ]:
            self.lang_combo.addItem(label, val)
        l_idx = self.lang_combo.findData(self.cfg.get("source_lang", "English"))
        if l_idx >= 0:
            self.lang_combo.setCurrentIndex(l_idx)
        form.addRow("회의 발화 언어", self.lang_combo)

        self.font_slider = QSlider(Qt.Orientation.Horizontal)
        self.font_slider.setRange(16, 40)
        self.font_slider.setValue(int(self.cfg.get("font_size", 22)))
        self.font_val_label = QLabel(f"{self.font_slider.value()} px")
        self.font_slider.valueChanged.connect(lambda v: self.font_val_label.setText(f"{v} px"))
        font_row = QHBoxLayout()
        font_row.addWidget(self.font_slider)
        font_row.addWidget(self.font_val_label)
        form.addRow("자막 글자 크기", font_row)

        self.opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.opacity_slider.setRange(40, 95)
        self.opacity_slider.setValue(int(self.cfg.get("overlay_opacity", 82)))
        self.opacity_val_label = QLabel(f"{self.opacity_slider.value()}%")
        self.opacity_slider.valueChanged.connect(lambda v: self.opacity_val_label.setText(f"{v}%"))
        op_row = QHBoxLayout()
        op_row.addWidget(self.opacity_slider)
        op_row.addWidget(self.opacity_val_label)
        form.addRow("자막 배경 진하기", op_row)

        self.show_en_check = QCheckBox("영어 원문도 함께 표시")
        self.show_en_check.setChecked(bool(self.cfg.get("show_english", True)))
        form.addRow("자막 표시 방식", self.show_en_check)

        self.repo_input = QLineEdit(self.cfg.get("github_repo", ""))
        self.repo_input.setPlaceholderText("예: myid/wise-translator (자동 업데이트용)")
        form.addRow("GitHub 저장소", self.repo_input)

        self.gh_token_input = QLineEdit(self.cfg.get("github_token", ""))
        self.gh_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.gh_token_input.setPlaceholderText("비공개(Private) 저장소일 때 읽기 전용 토큰")
        form.addRow("GitHub 토큰", self.gh_token_input)

        layout.addLayout(form)

        layout.addWidget(QLabel("맞춤 용어집 (한 줄에 하나씩: 원어=번역어)"))
        self.glossary_edit = QPlainTextEdit(self.cfg.get("glossary", ""))
        layout.addWidget(self.glossary_edit, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("취소")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("저장하기")
        save_btn.setStyleSheet("background-color:#2563eb; color:white; padding:8px 18px; font-weight:bold; border-radius:6px;")
        save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

    def _on_save(self) -> None:
        self.cfg["engine"] = self.engine_combo.currentData()
        self.cfg["gemini_api_key"] = self.gemini_input.text().strip()
        self.cfg["deepl_api_key"] = self.deepl_input.text().strip()
        self.cfg["source_lang"] = self.lang_combo.currentData()
        self.cfg["font_size"] = self.font_slider.value()
        self.cfg["overlay_opacity"] = self.opacity_slider.value()
        self.cfg["show_english"] = self.show_en_check.isChecked()
        self.cfg["github_repo"] = self.repo_input.text().strip()
        self.cfg["github_token"] = self.gh_token_input.text().strip()
        self.cfg["glossary"] = self.glossary_edit.toPlainText()
        save_config(self.cfg)
        self.accept()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.setWindowTitle(f"슬기로운 실시간 자막 번역기 v{APP_VERSION}")
        self.resize(560, 540)

        self.signals = WorkerSignals()
        self.signals.subtitle_ready.connect(self._on_subtitle_ready)
        self.signals.status_changed.connect(self._on_status_changed)
        self.signals.error_occurred.connect(self._on_error)
        self.signals.update_found.connect(self._on_update_result)

        self.overlay = SubtitleOverlay(self.cfg)
        self.capturer: SystemAudioCapturer | None = None
        self.is_running = False
        self._audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=12)
        self._worker_stop = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._recent_context: List[str] = []
        self._transcript_lines: List[str] = []

        self._build_ui()

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)

        title = QLabel("🎙️ 슬기로운 실시간 자막 번역기")
        title.setFont(QFont("Apple SD Gothic Neo" if sys.platform == "darwin" else "Malgun Gothic", 17, QFont.Weight.Bold))
        layout.addWidget(title)

        desc = QLabel(
            "Zoom, 크롬, 엣지 등 노트북에서 나오는 모든 영어 소리를 실시간 한국어 자막으로 띄워줍니다."
        )
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #475569; font-size: 13px;")
        layout.addWidget(desc)

        self.start_btn = QPushButton("▶  실시간 자막 시작하기")
        self.start_btn.setMinimumHeight(52)
        self.start_btn.setStyleSheet(
            "QPushButton { background-color:#2563eb; color:white; font-size:16px; font-weight:bold; border-radius:10px; }"
            "QPushButton:hover { background-color:#1d4ed8; }"
        )
        self.start_btn.clicked.connect(self.toggle_running)
        layout.addWidget(self.start_btn)

        self.status_label = QLabel("대기 중 · 시작 버튼을 누르면 자막 창이 화면에 뜹니다.")
        self.status_label.setStyleSheet("color: #0f172a; font-size: 12px; padding: 6px; background: #f1f5f9; border-radius: 6px;")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        tool_row = QHBoxLayout()
        self.overlay_toggle_btn = QPushButton("자막 창 보이기/숨기기")
        self.overlay_toggle_btn.clicked.connect(self.toggle_overlay)
        tool_row.addWidget(self.overlay_toggle_btn)

        self.save_log_btn = QPushButton("💾 회의록 저장 (.txt)")
        self.save_log_btn.clicked.connect(self.save_transcript_file)
        tool_row.addWidget(self.save_log_btn)

        self.settings_btn = QPushButton("⚙️ 설정 (API 키)")
        self.settings_btn.clicked.connect(self.open_settings)
        tool_row.addWidget(self.settings_btn)

        self.update_btn = QPushButton("🔄 업데이트")
        self.update_btn.clicked.connect(lambda: self.check_updates_async(manual=True))
        tool_row.addWidget(self.update_btn)
        layout.addLayout(tool_row)

        layout.addWidget(QLabel("실시간 회의록"))
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setPlaceholderText("여기에 영어 원문과 한국어 번역 기록이 실시간으로 쌓입니다...")
        layout.addWidget(self.log_view, 1)

        # 시작 2초 뒤 백그라운드로 자동 업데이트 확인
        QTimer.singleShot(2000, lambda: self.check_updates_async(manual=False))

    def toggle_overlay(self) -> None:
        if self.overlay.isVisible():
            self.overlay.hide()
        else:
            self.overlay.show()
            self.overlay.raise_()

    def open_settings(self) -> None:
        dlg = SettingsDialog(self.cfg, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.cfg = load_config()
            self.overlay.apply_style(self.cfg)
            self.status_label.setText("설정이 저장되었습니다.")

    def toggle_running(self) -> None:
        if self.is_running:
            self.stop_capture()
        else:
            self.start_capture()

    def start_capture(self) -> None:
        self.cfg = load_config()
        if not (self.cfg.get("gemini_api_key") or "").strip():
            QMessageBox.warning(
                self,
                "API 키 필요",
                "먼저 [⚙️ 설정 (API 키)] 버튼을 눌러 Gemini API 키를 입력해 주세요.",
            )
            self.open_settings()
            return

        if self.cfg.get("engine") == "gemini_deepl" and not (self.cfg.get("deepl_api_key") or "").strip():
            QMessageBox.warning(self, "DeepL 키 필요", "DeepL API 키를 입력하거나 Gemini 단독 모드로 변경해 주세요.")
            self.open_settings()
            return

        while not self._audio_queue.empty():
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                break

        self._worker_stop.clear()
        self._worker_thread = threading.Thread(target=self._translation_worker, daemon=True)
        self._worker_thread.start()

        self.capturer = SystemAudioCapturer(
            on_wav_chunk=self._enqueue_audio,
            on_status=lambda s: self.signals.status_changed.emit(s),
            on_error=lambda e: self.signals.error_occurred.emit(e),
        )
        self.capturer.start()

        self.is_running = True
        self.start_btn.setText("⏹  실시간 자막 중지하기")
        self.start_btn.setStyleSheet(
            "QPushButton { background-color:#dc2626; color:white; font-size:16px; font-weight:bold; border-radius:10px; }"
            "QPushButton:hover { background-color:#b91c1c; }"
        )
        self.overlay.set_placeholder("오디오 연결 중... 회의 소리가 들리면 자막이 표시됩니다.")
        self.overlay.show()
        self.overlay.raise_()

    def stop_capture(self) -> None:
        self.is_running = False
        self._worker_stop.set()
        if self.capturer:
            self.capturer.stop()
            self.capturer = None
        self.start_btn.setText("▶  실시간 자막 시작하기")
        self.start_btn.setStyleSheet(
            "QPushButton { background-color:#2563eb; color:white; font-size:16px; font-weight:bold; border-radius:10px; }"
            "QPushButton:hover { background-color:#1d4ed8; }"
        )
        self.status_label.setText("중지됨 · 필요할 때 다시 시작하세요.")

    def _enqueue_audio(self, wav_bytes: bytes) -> None:
        if self._audio_queue.full():
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                pass
        try:
            self._audio_queue.put_nowait(wav_bytes)
        except queue.Full:
            pass

    def _translation_worker(self) -> None:
        while not self._worker_stop.is_set():
            try:
                wav_bytes = self._audio_queue.get(timeout=0.4)
            except queue.Empty:
                continue

            try:
                en, ko = transcribe_and_translate_audio(wav_bytes, self.cfg, self._recent_context)
                if en and ko:
                    self._recent_context.append(en)
                    if len(self._recent_context) > 4:
                        self._recent_context = self._recent_context[-4:]
                    self.signals.subtitle_ready.emit(en, ko)
            except Exception as exc:
                self.signals.status_changed.emit(f"번역 일시 오류: {exc}")

    def _on_subtitle_ready(self, en: str, ko: str) -> None:
        self.overlay.add_subtitle(en, ko)
        now = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_view.append(f"<b>[{now}]</b> <span style='color:#2563eb;'>{html.escape(ko)}</span><br>"
                             f"<span style='color:#64748b; font-size:11px;'>{html.escape(en)}</span><br>")
        self._transcript_lines.append(f"[{now}]\nEN: {en}\nKO: {ko}\n")

    def _on_status_changed(self, msg: str) -> None:
        self.status_label.setText(msg)

    def _on_error(self, err: str) -> None:
        self.stop_capture()
        QMessageBox.critical(self, "오디오 캡처 오류", err)

    def save_transcript_file(self) -> None:
        if not self._transcript_lines:
            QMessageBox.information(self, "알림", "저장할 회의록 내용이 아직 없습니다.")
            return
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        default_name = LOGS_DIR / f"회의록_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        path, _ = QFileDialog.getSaveFileName(
            self, "회의록 저장", str(default_name), "텍스트 파일 (*.txt)"
        )
        if path:
            Path(path).write_text("\n".join(self._transcript_lines), encoding="utf-8")
            QMessageBox.information(self, "저장 완료", f"회의록이 저장되었습니다:\n{path}")

    def check_updates_async(self, manual: bool = False) -> None:
        repo = (self.cfg.get("github_repo") or "").strip()
        token = (self.cfg.get("github_token") or "").strip()
        if not repo:
            if manual:
                QMessageBox.information(
                    self,
                    "업데이트 설정 필요",
                    "먼저 [⚙️ 설정]에서 GitHub 저장소(예: 아이디/wise-translator)를 입력해 주세요.",
                )
            return

        if manual:
            self.status_label.setText("최신 버전을 확인하는 중...")

        def _worker():
            try:
                info = check_for_updates(repo, APP_VERSION, token=token)
            except Exception:
                info = None
            self.signals.update_found.emit(info, manual)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_update_result(self, info: UpdateInfo | None, manual: bool) -> None:
        if info is None:
            if manual:
                QMessageBox.information(self, "최신 버전", f"현재 최신 버전(v{APP_VERSION})을 사용 중입니다.")
                self.status_label.setText(f"최신 버전 확인 완료 (v{APP_VERSION})")
            return

        reply = QMessageBox.question(
            self,
            "새 버전 업데이트",
            f"새 버전 v{info.latest_version} 이 출시되었습니다! (현재 v{APP_VERSION})\n\n"
            f"{info.release_notes[:300]}\n\n지금 업데이트할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        if can_self_replace_windows_exe() and (info.asset_api_url or info.asset_download_url):
            self.status_label.setText("새 버전을 다운로드하여 적용 중입니다...")
            try:
                self.stop_capture()
                download_and_replace_windows_exe(info, token=self.cfg.get("github_token", ""))
                QApplication.quit()
            except Exception as exc:
                QMessageBox.warning(self, "업데이트 실패", f"자동 업데이트 중 오류:\n{exc}")
        else:
            webbrowser.open(info.html_url)

    def closeEvent(self, event) -> None:
        self.stop_capture()
        self.overlay.close()
        super().closeEvent(event)


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("슬기로운 실시간 자막 번역기")
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
