import ctypes
import datetime
import html
import json
import platform
import queue
import re
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path
from typing import List, Tuple

from PySide6.QtCore import QPoint, Qt, QTimer, Signal, QObject
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPainterPath, QPainterPathStroker, QPen, QPixmap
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
    QSizePolicy,
    QMenu,
    QSystemTrayIcon,
    QSlider,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from audio_capture import (
    MAC_AUDIO_PERMISSION_ERROR,
    MAC_PERMISSION_ERROR,
    MAC_PERMISSION_REQUESTED,
    SystemAudioCapturer,
)
from config import (
    APP_VERSION,
    BILLING_URL,
    DEFAULT_GEMINI_MODEL,
    GEMINI_MODELS,
    LOGS_DIR,
    USER_DATA_DIR,
    USD_TO_KRW,
    load_config,
    load_usage,
    reset_usage,
    save_config,
)
import requests

from translator import (
    ApiKeyError,
    CreditExhaustedError,
    ModelNotFoundError,
    RateLimitError,
    fetch_available_gemini_models,
    transcribe_and_translate_audio,
)
from updater import (
    UpdateInfo,
    can_self_replace_windows_exe,
    check_for_updates,
    download_and_replace_windows_exe,
)


class WorkerSignals(QObject):
    result_ready = Signal(int, int, str, str)   # session_id, seq, en, ko  (빈 문자열 = 이 조각은 자막 없음)
    partial_ready = Signal(int, int, str, str)  # session_id, seq, en, ko  (번역이 오는 도중의 글자)
    status_changed = Signal(int, str)           # session_id, msg
    error_occurred = Signal(int, str)           # session_id, msg
    credit_exhausted = Signal(int, str)
    usage_updated = Signal()
    update_found = Signal(object, bool, str)    # UpdateInfo | None, manual_check, error_msg
    update_done = Signal(str)                   # 오류 메시지 ("" = 성공)


SENTENCE_ENDS = (".", "?", "!", "。", "？", "！", "…", '"', "”", "’", "'", ")", "」", "』", "~")
API_KEY_ERROR = "__API_KEY__"
MODEL_ERROR = "__MODEL__"
MAC_SCREEN_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
MAC_AUDIO_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_AudioCapture"


def make_tray_icon() -> QIcon:
    """메뉴 막대용 엮인 별 (macOS는 흑백 템플릿 → 밝은/어두운 메뉴 막대에 맞춰 색이 바뀜)."""
    import math
    size = 44
    pm = QPixmap(size, size)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    c, r = size / 2, size * 0.46
    pts = [(c + r * math.cos(-math.pi / 2 + i * 2 * math.pi / 5), c + 1.5 + r * math.sin(-math.pi / 2 + i * 2 * math.pi / 5)) for i in range(5)]
    path = QPainterPath()
    order = [0, 2, 4, 1, 3]
    path.moveTo(*pts[order[0]])
    for k in order[1:]:
        path.lineTo(*pts[k])
    path.closeSubpath()
    p.setPen(QPen(QColor(0, 0, 0), size * 0.085, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.MiterJoin))
    p.drawPath(path)
    p.end()
    icon = QIcon(pm)
    if sys.platform == "darwin":
        icon.setIsMask(True)
    return icon


def log_event(text: str) -> None:
    """사용자에게는 짧게 알리고, 자세한 내용은 기록 파일에만 남김."""
    try:
        with open(USER_DATA_DIR / "app.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} v{APP_VERSION} {text}\n")
    except Exception:
        pass


NUM_WORKERS = 3          # 동시에 보내는 번역 요청 수
MAX_BACKLOG = 6          # 밀린 소리가 이보다 많으면 가장 오래된 것부터 건너뜀 (약 20초 분량)
STALL_SKIP_SEC = 14.0    # 한 조각의 답이 이만큼 안 오면 건너뛰고 다음 자막을 보여 줌


class TranslationSession:
    """
    '시작'을 한 번 누를 때마다 새로 만들어지는 번역 묶음.
    중지 후 곧바로 다시 시작해도 이전 묶음의 늦은 결과가 섞이지 않도록 session_id로 구분합니다.
    """

    def __init__(self, session_id: int, cfg: dict, signals: WorkerSignals, get_context):
        self.id = session_id
        self.cfg = cfg
        self.signals = signals
        self.get_context = get_context
        self.stop_event = threading.Event()
        self._queue: "queue.Queue[Tuple[int, bytes]]" = queue.Queue()
        self._seq_lock = threading.Lock()
        self._seq = 0
        self._backoff_until = 0.0
        self._backoff_lock = threading.Lock()
        self._backoff_step = 0
        self._credit_reported = False
        self.capturer: SystemAudioCapturer | None = None

    def start(self) -> None:
        for _ in range(NUM_WORKERS):
            threading.Thread(target=self._worker, daemon=True).start()
        self.capturer = SystemAudioCapturer(
            on_wav_chunk=self._enqueue,
            on_status=lambda s: self.signals.status_changed.emit(self.id, s),
            on_error=lambda e: self.signals.error_occurred.emit(self.id, e),
        )
        self.capturer.start()

    def stop(self) -> None:
        self.stop_event.set()
        cap, self.capturer = self.capturer, None
        if cap:
            threading.Thread(target=cap.stop, daemon=True).start()

    def _enqueue(self, wav_bytes: bytes) -> None:
        if self.stop_event.is_set():
            return
        with self._seq_lock:
            self._seq += 1
            seq = self._seq
        self._queue.put((seq, wav_bytes))
        # 너무 밀렸으면 가장 오래된 조각을 건너뜀 (건너뛴 순번도 알려서 자막 순서가 막히지 않게 함)
        while self._queue.qsize() > MAX_BACKLOG:
            try:
                old_seq, _ = self._queue.get_nowait()
                self.signals.result_ready.emit(self.id, old_seq, "", "")
            except queue.Empty:
                break

    def _worker(self) -> None:
        while not self.stop_event.is_set():
            try:
                seq, wav_bytes = self._queue.get(timeout=0.3)
            except queue.Empty:
                continue

            en, ko = "", ""
            try:
                wait_s = self._backoff_until - time.time()
                if wait_s > 0:
                    time.sleep(wait_s)
                if self.stop_event.is_set():
                    break
                self.signals.status_changed.emit(self.id, "🎙️ 음성 감지됨 · 번역 중...")
                en, ko = transcribe_and_translate_audio(
                    wav_bytes, self.cfg, self.get_context(),
                    on_partial=lambda p_en, p_ko, _seq=seq: self.signals.partial_ready.emit(self.id, _seq, p_en, p_ko),
                )
                self.signals.usage_updated.emit()
                with self._backoff_lock:
                    self._backoff_step = 0
                self.signals.status_changed.emit(self.id, "🎧 시스템 오디오 듣는 중...")
            except CreditExhaustedError as exc:
                with self._backoff_lock:
                    first = not self._credit_reported
                    self._credit_reported = True
                if first:
                    self.signals.credit_exhausted.emit(self.id, str(exc))
                self.stop_event.set()
            except (ModelNotFoundError, ApiKeyError) as exc:
                with self._backoff_lock:
                    first = not self._credit_reported
                    self._credit_reported = True
                if first:
                    code = API_KEY_ERROR if isinstance(exc, ApiKeyError) else MODEL_ERROR
                    self.signals.error_occurred.emit(self.id, code + str(exc))
                self.stop_event.set()
            except RateLimitError as exc:
                with self._backoff_lock:
                    self._backoff_step = min(self._backoff_step + 1, 4)
                    self._backoff_until = time.time() + 2 ** self._backoff_step  # 2·4·8·16초
                self.signals.status_changed.emit(self.id, f"⏳ {exc}")
            except (requests.RequestException, TimeoutError) as exc:
                log_event(f"network: {exc!r}")
                self.signals.status_changed.emit(self.id, "⚠️ 인터넷이 잠깐 불안정해요. 다음 문장부터 이어서 번역합니다.")
            except Exception as exc:
                log_event(f"translate: {exc!r}")
                self.signals.status_changed.emit(self.id, "⚠️ 번역 중 잠깐 문제가 생겼어요. 이어서 시도합니다.")
            finally:
                self.signals.result_ready.emit(self.id, seq, en or "", ko or "")


OVERLAY_POS_PATH = USER_DATA_DIR / "overlay_position.json"


def bring_app_to_front() -> None:
    """메뉴 막대 앱(Dock 아이콘 없음)은 켜져도 다른 창 뒤에 숨어 있으므로 맥에 직접 '앞으로'를 부탁함."""
    if sys.platform != "darwin":
        return
    try:
        objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        send = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        send_bool = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))
        app = send(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
        if app:
            # macOS 14 이상은 activate, 그 전은 activateIgnoringOtherApps:
            responds = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            sel_new = objc.sel_registerName(b"activate")
            if responds(app, objc.sel_registerName(b"respondsToSelector:"), sel_new):
                send(app, sel_new)
            send_bool(app, objc.sel_registerName(b"activateIgnoringOtherApps:"), True)
    except Exception as exc:
        log_event(f"bring_to_front: {exc!r}")


_SENTENCE_SPLIT = re.compile(r"(?<=[.?!。？！…])\s+")


def split_sentences(text: str) -> List[str]:
    return [t for t in _SENTENCE_SPLIT.split(text.strip()) if t]


def lines_html(text: str) -> str:
    """대사가 여러 문장이면 문장마다 줄을 바꿔 읽기 쉽게."""
    return "<br>".join(html.escape(t) for t in split_sentences(text)) or html.escape(text)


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
        self._live: Tuple[str, str] | None = None

        self.setWindowFlags(
            Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        # 맥에서 '도구 창'은 다른 앱을 누르면 사라지는 게 기본 → 늘 보이게 함
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow, True)
        self.setMinimumSize(260, 100)

        self._setup_ui()
        self.apply_style(cfg)
        self._place_default_position()
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(700)
        self._save_timer.timeout.connect(self._save_position)
        self._restoring = False
        self._restore_position()

    def _setup_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.container = QWidget()
        self.container.setObjectName("subtitleContainer")
        inner = QVBoxLayout(self.container)
        inner.setContentsMargins(20, 14, 20, 10)
        inner.setSpacing(6)

        header = QHBoxLayout()
        self.hint_label = QLabel("슬기로운 소리번역기 (드래그하여 위치 이동)")
        self.hint_label.setStyleSheet("color: rgba(255,255,255,0.55); font-size: 11px;")
        header.addWidget(self.hint_label)
        header.addStretch()
        self.stop_btn = QPushButton("■ 중지")
        self.stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_btn.setStyleSheet(
            "QPushButton { color: rgba(255,255,255,0.75); background: rgba(255,255,255,0.10);"
            " border: none; border-radius: 8px; padding: 2px 8px; font-size: 11px; }"
            "QPushButton:hover { background: rgba(239,68,68,0.85); color: white; }"
        )
        self.stop_btn.hide()
        header.addWidget(self.stop_btn)
        inner.addLayout(header)

        self.text_label = QLabel("회의 소리를 기다리고 있습니다...")
        self.text_label.setWordWrap(True)
        self.text_label.setTextFormat(Qt.TextFormat.RichText)
        self.text_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        # 글자가 길어도 창을 밀어 키우지 않게 (넘치면 _render가 줄여서 그림)
        self.text_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
        self.text_label.setMinimumHeight(1)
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
            w = min(680, int(geo.width() * 0.52))
            h = 140
            x = geo.x() + (geo.width() - w) // 2
            # 화면 아래 끝(Dock 근처)이 아니라 아래쪽 1/4 지점쯤에 둠
            y = geo.y() + int(geo.height() * 0.75) - h
            self.setGeometry(x, y, w, h)
        else:
            self.resize(640, 112)

    def _restore_position(self) -> None:
        """지난번에 옮겨 둔 자리·크기로 (그 자리가 지금 화면 안에 있을 때만)."""
        try:
            x, y, w, h = json.loads(OVERLAY_POS_PATH.read_text(encoding="utf-8"))["geometry"]
        except Exception:
            return
        for screen in QApplication.screens():
            if screen.availableGeometry().contains(QPoint(x + w // 2, y + 20)):
                self._restoring = True
                self.setGeometry(x, y, max(240, w), max(60, h))
                self._restoring = False
                return

    def _save_position(self) -> None:
        g = self.geometry()
        try:
            OVERLAY_POS_PATH.parent.mkdir(parents=True, exist_ok=True)
            OVERLAY_POS_PATH.write_text(json.dumps({"geometry": [g.x(), g.y(), g.width(), g.height()]}), encoding="utf-8")
        except Exception as exc:
            log_event(f"overlay_pos: {exc!r}")

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if not self._restoring and self.isVisible():
            self._save_timer.start()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if getattr(self, "_history", None) is not None and (self._history or self._live):
            QTimer.singleShot(0, self._render)  # 크기가 바뀌면 다시 맞춰 그림
        if not getattr(self, "_restoring", True) and self.isVisible():
            self._save_timer.start()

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

    def set_live(self, en: str, ko: str) -> None:
        """번역이 오는 도중의 글자를 맨 아래 줄에 미리 보여 줌 (완성되면 add_subtitle이 대신함)."""
        self._live = (en, ko) if ko else None
        if not self._live and not self._history:
            self.text_label.setText("")
            return
        self._render()

    def add_subtitle(self, en: str, ko: str, join_previous: bool = False) -> None:
        self._live = None
        if join_previous and self._history:
            prev_en, prev_ko = self._history[-1]
            self._history[-1] = (f"{prev_en} {en}".strip(), f"{prev_ko} {ko}".strip())
        else:
            self._history.append((en, ko))
        if len(self._history) > 2:
            self._history = self._history[-2:]
        self._render()

    def set_status(self, msg: str) -> None:
        """재연결·대기 같은 상태를 자막 창 머리줄에 잠깐 보여 줌 (빈 문자열이면 원래 안내로)."""
        if msg:
            self.hint_label.setText(msg)
            self.hint_label.setStyleSheet("color: #fbbf24; font-size: 11px;")
        else:
            self.hint_label.setText("슬기로운 소리번역기 (드래그하여 위치 이동)")
            self.hint_label.setStyleSheet("color: rgba(255,255,255,0.55); font-size: 11px;")

    def set_placeholder(self, msg: str) -> None:
        self._history.clear()
        self._live = None
        font_size = int(self.cfg.get("font_size", 22))
        self.text_label.setText(
            f"<div style='color:#cbd5e1; font-size:{max(15, font_size - 3)}px;'>"
            f"{html.escape(msg)}</div>"
        )

    def _render(self) -> None:
        rows = list(self._history)
        live = getattr(self, "_live", None)
        if live:
            rows = (rows + [(live[0], live[1] + " …")])[-2:]
        if not rows:
            return
        show_en = bool(self.cfg.get("show_english", True))
        # 창 안에 다 들어갈 때까지 줄여 봄: 두 문장 → 최신 문장만 → 원문 숨김 → 최신 문장의 앞부분 생략
        latest = rows[-1]
        tries = [(rows, show_en), ([latest], show_en), ([latest], False)]
        for cand_rows, cand_en in tries:
            if self._set_html(cand_rows, cand_en):
                return
        sentences = split_sentences(latest[1])
        for start in range(1, len(sentences)):  # 앞 문장부터 하나씩 빼 봄
            if self._set_html([("", "…" + " ".join(sentences[start:]))], False):
                return
        # 창이 너무 작으면 마지막 문장만이라도 통째로 (단어 몇 개만 남기면 뜻을 알 수 없음)
        if sentences:
            self._set_html([("", ("…" if len(sentences) > 1 else "") + sentences[-1])], False)

    def _set_html(self, rows, show_en: bool) -> bool:
        """자막을 그리고, 창 안에 다 들어가면 True."""
        font_size = int(self.cfg.get("font_size", 22))
        en_size = max(13, int(font_size * 0.68))
        blocks = []
        for idx, (en, ko) in enumerate(rows):
            is_latest = idx == len(rows) - 1
            ko_color = "#ffffff" if is_latest else "#94a3b8"
            en_color = "#93c5fd" if is_latest else "#64748b"
            ko_html = (
                f"<div style='color:{ko_color}; font-size:{font_size}px; "
                f"font-weight:700; line-height:1.35;'>{lines_html(ko)}</div>"
            )
            if show_en and en and en.strip() != ko.strip():
                en_html = (
                    f"<div style='color:{en_color}; font-size:{en_size}px; "
                    f"margin-bottom:2px;'>{html.escape(en)}</div>"
                )
                blocks.append(en_html + ko_html)
            else:
                blocks.append(ko_html)
        self.text_label.setText("<div style='margin-bottom:8px;'>" + "</div><div style='margin-top:8px;'>".join(blocks) + "</div>")
        avail = self.text_label.height()
        if avail <= 10:  # 아직 화면에 배치 전
            return True
        return self.text_label.heightForWidth(self.text_label.width()) <= avail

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
    models_loaded = Signal(list, str)  # models: List[Tuple[str, str]], error_msg

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("슬기로운 소리번역기 - 설정")
        self.resize(540, 580)
        self.cfg = dict(cfg)
        self.models_loaded.connect(self._on_models_loaded)
        self._build_ui()
        if self.cfg.get("gemini_api_key", "").strip():
            self._refresh_models(silent=True)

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

        self.model_combo = QComboBox()
        self._populate_models(GEMINI_MODELS, self.cfg.get("gemini_model", DEFAULT_GEMINI_MODEL))
        self.refresh_models_btn = QPushButton("🔄 목록 새로고침")
        self.refresh_models_btn.setToolTip("Google API에서 현재 사용 가능한 최신 Gemini 모델 목록을 실시간으로 불러옵니다.")
        self.refresh_models_btn.clicked.connect(lambda: self._refresh_models(silent=False))
        model_row = QHBoxLayout()
        model_row.addWidget(self.model_combo, 1)
        model_row.addWidget(self.refresh_models_btn)
        form.addRow("Gemini 모델", model_row)

        self.deepl_input = QLineEdit(self.cfg.get("deepl_api_key", ""))
        self.deepl_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.deepl_input.setPlaceholderText("DeepL 선택 시 입력 (:fx 포함)")
        form.addRow("DeepL API 키", self.deepl_input)

        self.lang_combo = QComboBox()
        for label, val in [
            ("자동 감지 (추천 · 한국어는 그대로)", "auto"),
            ("영어 (English)", "English"),
            ("일본어 (Japanese)", "Japanese"),
            ("중국어 (Chinese)", "Chinese"),
            ("스페인어 (Spanish)", "Spanish"),
            ("프랑스어 (French)", "French"),
            ("독일어 (German)", "German"),
        ]:
            self.lang_combo.addItem(label, val)
        l_idx = self.lang_combo.findData(self.cfg.get("source_lang", "auto"))
        if l_idx >= 0:
            self.lang_combo.setCurrentIndex(l_idx)
        form.addRow("말하는 언어", self.lang_combo)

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

        # 사용량 & 잔액 확인 (설정창 내부로 배치)
        usage_row = QHBoxLayout()
        self.usage_label = QLabel()
        self.usage_label.setStyleSheet(
            "color: #334155; font-size: 12px; padding: 6px 10px; "
            "background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 6px;"
        )
        usage_row.addWidget(self.usage_label, 1)

        billing_btn = QPushButton("💳 잔액 확인/충전")
        billing_btn.setToolTip("Google AI Studio 결제 페이지에서 실제 크레딧 잔액을 확인합니다.")
        billing_btn.clicked.connect(lambda: webbrowser.open(BILLING_URL))
        usage_row.addWidget(billing_btn)

        reset_usage_btn = QPushButton("초기화")
        reset_usage_btn.setToolTip("앱에 기록된 이번 달 예상 사용량을 0으로 초기화합니다.")
        reset_usage_btn.clicked.connect(self._on_reset_usage)
        usage_row.addWidget(reset_usage_btn)
        layout.addLayout(usage_row)
        self._refresh_usage_label()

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

    def _populate_models(self, models: List[Tuple[str, str]], target_model: str) -> None:
        self.model_combo.clear()
        for label, val in models:
            self.model_combo.addItem(label, val)
        m_idx = self.model_combo.findData(target_model)
        if m_idx >= 0:
            self.model_combo.setCurrentIndex(m_idx)
        elif target_model and self.model_combo.count() > 0:
            self.model_combo.setCurrentIndex(0)

    def _refresh_models(self, silent: bool = False) -> None:
        api_key = self.gemini_input.text().strip()
        if not api_key:
            if not silent:
                QMessageBox.information(self, "API 키 필요", "먼저 위에 Gemini API 키를 입력한 뒤 새로고침을 눌러주세요.")
            return
        self._silent_model_load = silent
        self.refresh_models_btn.setEnabled(False)
        self.refresh_models_btn.setText("불러오는 중...")

        def _worker():
            try:
                models = fetch_available_gemini_models(api_key)
                self.models_loaded.emit(models, "")
            except Exception as exc:
                self.models_loaded.emit([], str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_models_loaded(self, models: list, error_msg: str) -> None:
        self.refresh_models_btn.setEnabled(True)
        self.refresh_models_btn.setText("🔄 목록 새로고침")
        if error_msg or not models:
            if not getattr(self, "_silent_model_load", False):
                QMessageBox.warning(self, "모델 목록 조회 실패", error_msg or "사용 가능한 모델이 없습니다.")
            return
        current = self.model_combo.currentData() or self.cfg.get("gemini_model", DEFAULT_GEMINI_MODEL)
        self._populate_models(models, current)
        if not getattr(self, "_silent_model_load", False):
            QMessageBox.information(self, "완료", f"최신 Gemini 모델 {len(models)}개를 불러왔습니다!")

    def _refresh_usage_label(self) -> None:
        u = load_usage()
        cost_usd = float(u.get("cost_usd", 0.0))
        cost_krw = int(round(cost_usd * USD_TO_KRW))
        total_tok = int(u.get("prompt_tokens", 0)) + int(u.get("output_tokens", 0))
        reqs = int(u.get("requests", 0))
        self.usage_label.setText(
            f"📊 이번 달 예상: 약 ₩{cost_krw:,} (${cost_usd:.4f}) · {total_tok:,}토큰 ({reqs}회)"
        )

    def _on_reset_usage(self) -> None:
        reset_usage()
        self._refresh_usage_label()

    def _on_save(self) -> None:
        self.cfg["engine"] = self.engine_combo.currentData()
        self.cfg["gemini_api_key"] = self.gemini_input.text().strip()
        self.cfg["gemini_model"] = self.model_combo.currentData()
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
        self.setWindowTitle(f"슬기로운 소리번역기 v{APP_VERSION}")
        self.resize(430, 520)
        self.setMinimumSize(340, 320)

        self.signals = WorkerSignals()
        self.signals.result_ready.connect(self._on_result_ready)
        self.signals.partial_ready.connect(self._on_partial_ready)
        self.signals.status_changed.connect(self._on_status_changed)
        self.signals.error_occurred.connect(self._on_error)
        self.signals.credit_exhausted.connect(self._on_credit_exhausted)
        self.signals.update_found.connect(self._on_update_result)
        self.signals.update_done.connect(self._on_update_done)

        self.overlay = SubtitleOverlay(self.cfg)
        self.session: TranslationSession | None = None
        self._session_counter = 0
        self.is_running = False
        # 자막은 소리가 들어온 순서대로 보여 줌: 먼저 도착한 뒤 문장은 앞 문장을 잠깐 기다림
        self._next_seq = 1
        self._results: dict[int, Tuple[str, str]] = {}
        self._waiting_since = time.time()
        self._recent_context: List[str] = []
        self._last_sub_en = ""
        self._last_sub_time = 0.0
        self._transcript_lines: List[str] = []
        self._update_in_progress = False

        self._order_timer = QTimer(self)
        self._order_timer.setInterval(500)
        self._order_timer.timeout.connect(self._drain_results)

        self._build_ui()
        self._build_tray()
        self.overlay.stop_btn.clicked.connect(lambda: self.stop_capture())

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)

        title = QLabel("🎙️ 슬기로운 소리번역기")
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

        # 버튼을 두 줄로 나눠 창을 좁게 줄여도 잘리지 않게 함
        tool_row = QHBoxLayout()
        self.overlay_toggle_btn = QPushButton("자막 창 보이기/숨기기")
        self.overlay_toggle_btn.clicked.connect(self.toggle_overlay)
        tool_row.addWidget(self.overlay_toggle_btn)
        self.save_log_btn = QPushButton("💾 회의록 저장")
        self.save_log_btn.clicked.connect(self.save_transcript_file)
        tool_row.addWidget(self.save_log_btn)
        layout.addLayout(tool_row)

        tool_row2 = QHBoxLayout()
        self.settings_btn = QPushButton("⚙️ 설정")
        self.settings_btn.clicked.connect(self.open_settings)
        tool_row2.addWidget(self.settings_btn)
        self.update_btn = QPushButton("🔄 업데이트")
        self.update_btn.clicked.connect(lambda: self.check_updates_async(manual=True))
        tool_row2.addWidget(self.update_btn)
        layout.addLayout(tool_row2)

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
            if self.session:
                self.session.cfg = self.cfg  # 번역 중에 바꾼 모델·용어집도 바로 반영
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

        self._session_counter += 1
        self._next_seq = 1
        self._results = {}
        self._waiting_since = time.time()
        self._recent_context = []
        self._last_sub_en = ""
        self.session = TranslationSession(
            self._session_counter, self.cfg, self.signals, lambda: list(self._recent_context[-2:])
        )
        self.session.start()
        self._order_timer.start()

        self.is_running = True
        self.start_btn.setText("⏹  실시간 자막 중지하기")
        self.start_btn.setStyleSheet(
            "QPushButton { background-color:#dc2626; color:white; font-size:16px; font-weight:bold; border-radius:10px; }"
            "QPushButton:hover { background-color:#b91c1c; }"
        )
        self.overlay.set_placeholder("오디오 연결 중... 회의 소리가 들리면 자막이 표시됩니다.")
        self.overlay.show()
        self.overlay.raise_()
        bring_app_to_front()
        self.overlay.stop_btn.show()
        self._sync_tray()
        # 자막이 시작되면 메인 창은 감추고 메뉴 막대(트레이)에서 다룸 — 내려가는 애니메이션 없음
        if self.tray is not None:
            self.hide()
            self._tray_hint_once()

    def stop_capture(self, status: str = "중지됨 · 필요할 때 다시 시작하세요.") -> None:
        self.is_running = False
        self._order_timer.stop()
        if self.session:
            self.session.stop()
            self.session = None
        # 이미 도착해 있던 자막은 마저 보여 줌
        for seq in sorted(self._results):
            en, ko = self._results[seq]
            if en and ko:
                self._show_subtitle(en, ko)
        self._results = {}
        self.start_btn.setText("▶  실시간 자막 시작하기")
        self.start_btn.setStyleSheet(
            "QPushButton { background-color:#2563eb; color:white; font-size:16px; font-weight:bold; border-radius:10px; }"
            "QPushButton:hover { background-color:#1d4ed8; }"
        )
        self.status_label.setText(status)
        self.overlay.stop_btn.hide()
        self._sync_tray()

    def _is_current(self, session_id: int) -> bool:
        return self.session is not None and self.session.id == session_id

    def _on_result_ready(self, session_id: int, seq: int, en: str, ko: str) -> None:
        if not self._is_current(session_id) or seq < self._next_seq:
            return
        self._results[seq] = (en, ko)
        self._drain_results()

    def _on_partial_ready(self, session_id: int, seq: int, en: str, ko: str) -> None:
        # 순서를 지키려고, 지금 차례인 문장의 중간 글자만 보여 줌
        if not self._is_current(session_id) or seq != self._next_seq or seq in self._results:
            return
        self.overlay.set_live(en, ko)

    def _drain_results(self) -> None:
        progressed = False
        while self._next_seq in self._results:
            en, ko = self._results.pop(self._next_seq)
            self._next_seq += 1
            progressed = True
            if en and ko:
                self._show_subtitle(en, ko)
            else:
                self.overlay.set_live("", "")  # 이 조각은 자막 없음 → 미리 보이던 글자 지움
        if progressed or not self._results:
            self._waiting_since = time.time()
            return
        # 앞 조각의 답이 너무 늦으면 건너뛰고 뒤 자막부터 보여 줌
        if time.time() - self._waiting_since > STALL_SKIP_SEC:
            self._next_seq = min(self._results)
            self._drain_results()

    def _show_subtitle(self, en: str, ko: str) -> None:
        # 앞 자막이 문장 끝(. ? ! 등) 없이 잘렸고 곧바로 이어지면, 한 문장으로 이어 붙여 보여 줌
        now_t = time.time()
        join = (
            bool(self._last_sub_en)
            and not self._last_sub_en.rstrip().endswith(SENTENCE_ENDS)
            and now_t - self._last_sub_time < 8.0
            and len(self._last_sub_en) + len(en) < 140  # 이어 붙여도 너무 길어지지 않을 때만
        )
        self._last_sub_en = f"{self._last_sub_en} {en}" if join else en
        self._last_sub_time = now_t
        self._recent_context.append(en)
        self._recent_context = self._recent_context[-4:]
        self.overlay.add_subtitle(en, ko, join_previous=join)
        now = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_view.append(f"<b>[{now}]</b> <span style='color:#2563eb;'>{html.escape(ko)}</span><br>"
                             f"<span style='color:#64748b; font-size:11px;'>{html.escape(en)}</span><br>")
        self._transcript_lines.append(f"[{now}]\nEN: {en}\nKO: {ko}\n")

    def _on_status_changed(self, session_id: int, msg: str) -> None:
        if session_id == -1:  # 업데이트 진행 상황
            self.status_label.setText(msg)
            return
        if self._is_current(session_id):
            self.status_label.setText(msg)
            if msg.startswith(("⚠️", "⏳", "🔄")):
                self.overlay.set_status(msg)
            else:
                self.overlay.set_status("")

    def _on_credit_exhausted(self, session_id: int, msg: str) -> None:
        if not self._is_current(session_id):
            return
        self.stop_capture("💳 Gemini 크레딧이 모두 소진되었습니다. 충전 후 다시 시작해 주세요.")
        self.showNormal()
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("크레딧 소진 알림")
        box.setText("💳 Gemini 선불 크레딧이 모두 소진되었어요!")
        box.setInformativeText(f"{msg}\n\nGoogle AI Studio 결제 페이지에서 크레딧을 충전하시면 바로 이어서 쓸 수 있어요.")
        charge_btn = box.addButton("충전하러 가기", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("닫기", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() == charge_btn:
            webbrowser.open(BILLING_URL)

    def _on_error(self, session_id: int, err: str) -> None:
        if not self._is_current(session_id):
            return
        if err == MAC_PERMISSION_REQUESTED:
            # macOS가 자기 허용 창을 띄웠으니 우리 창은 겹쳐 띄우지 않고 안내만 남김
            self.stop_capture("🔐 macOS 창에서 [시스템 설정 열기] → '슬기로운 소리번역기'를 켠 뒤, 앱을 껐다가 다시 켜 주세요.")
            self.overlay.hide()
            self.showNormal()
            return
        self.stop_capture("자막을 멈췄어요 · 안내를 확인한 뒤 다시 시작해 주세요.")
        self.overlay.hide()
        self.showNormal()
        self.raise_()
        self.activateWindow()
        log_event(f"error: {err}")

        if err == MAC_AUDIO_PERMISSION_ERROR:
            self._show_notice(
                "시스템 소리를 들을 수 있도록 허용해 주세요",
                "자막을 만들려면 이 앱이 컴퓨터에서 나오는 소리를 들을 수 있어야 해요.\n\n"
                "1. 아래 [시스템 설정 열기]를 누르세요.\n"
                "2. '시스템 오디오 녹음' 목록에서 '슬기로운 소리번역기'를 켜 주세요.\n"
                "3. 다시 [▶ 실시간 자막 시작하기]를 누르세요.",
                action=("시스템 설정 열기", lambda: webbrowser.open(MAC_AUDIO_SETTINGS_URL)),
                icon=QMessageBox.Icon.Information,
            )
            return
        if err == MAC_PERMISSION_ERROR:
            self._show_notice(
                "소리를 들을 수 있도록 허용해 주세요",
                "자막을 만들려면 이 앱이 컴퓨터에서 나오는 소리를 들을 수 있어야 해요.\n\n"
                "1. 아래 [시스템 설정 열기]를 누르세요.\n"
                "2. '화면 및 시스템 오디오 기록' 목록에서 이 앱을 켜 주세요.\n"
                "   (목록에 없으면 + 버튼으로 추가)\n"
                "3. 앱을 완전히 껐다가 다시 켜 주세요.",
                action=("시스템 설정 열기", lambda: webbrowser.open(MAC_SCREEN_SETTINGS_URL)),
                icon=QMessageBox.Icon.Information,
            )
            return
        if err.startswith(API_KEY_ERROR):
            self._show_notice(
                "Gemini API 키를 확인해 주세요",
                "입력된 API 키로 번역 서버에 들어가지 못했어요.\n키가 정확한지, 사용이 중지되지 않았는지 확인해 주세요.",
                detail=err[len(API_KEY_ERROR):],
                action=("설정 열기", self.open_settings),
            )
            return
        if err.startswith(MODEL_ERROR):
            self._show_notice(
                "번역 모델을 다시 골라 주세요",
                "선택한 Gemini 모델을 지금은 쓸 수 없어요.\n설정에서 [목록 새로고침]을 누른 뒤 다른 모델을 골라 주세요.",
                detail=err[len(MODEL_ERROR):],
                action=("설정 열기", self.open_settings),
            )
            return
        # 그 밖의 오류: 첫 줄만 보여 주고 나머지는 '자세히 보기'로
        head, _, rest = err.partition("\n")
        self._show_notice("자막을 멈췄어요", head, detail=rest.strip(" ()\n"))

    def _show_notice(self, title: str, text: str, detail: str = "", action=None,
                     icon=QMessageBox.Icon.Warning) -> None:
        box = QMessageBox(self)
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setText(title)
        box.setInformativeText(text)
        if detail:
            box.setDetailedText(detail)
        action_btn = None
        if action:
            action_btn = box.addButton(action[0], QMessageBox.ButtonRole.AcceptRole)
            box.addButton("닫기", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(action_btn)
        else:
            box.addButton("확인", QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if action_btn is not None and box.clickedButton() == action_btn:
            action[1]()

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
        if self._update_in_progress:
            return

        if manual:
            self.status_label.setText("최신 버전을 확인하는 중...")

        def _worker():
            err = ""
            info = None
            try:
                info = check_for_updates(repo, APP_VERSION, token=token)
            except Exception as exc:
                err = str(exc)
            self.signals.update_found.emit(info, manual, err)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_update_result(self, info: UpdateInfo | None, manual: bool, err: str) -> None:
        if err:
            if manual:
                self.status_label.setText("업데이트 확인 실패")
                QMessageBox.warning(self, "업데이트 확인 실패", f"새 버전을 확인하지 못했습니다.\n\n{err}")
            return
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
            if self.is_running:
                self.stop_capture()
            self._update_in_progress = True
            self.update_btn.setEnabled(False)
            self.start_btn.setEnabled(False)
            self.status_label.setText("⬇️ 새 버전을 내려받는 중입니다... (1~2분 걸릴 수 있어요. 창을 닫지 마세요)")
            token = self.cfg.get("github_token", "")

            def _download():
                try:
                    download_and_replace_windows_exe(
                        info,
                        token=token,
                        on_progress=lambda pct: self.signals.status_changed.emit(
                            -1, f"⬇️ 새 버전을 내려받는 중... {pct}%"
                        ),
                    )
                    self.signals.update_done.emit("")
                except Exception as exc:
                    self.signals.update_done.emit(str(exc) or exc.__class__.__name__)

            threading.Thread(target=_download, daemon=True).start()
        else:
            if platform.system() == "Windows":
                QMessageBox.information(
                    self,
                    "업데이트 안내",
                    "지금은 파이썬(.bat)으로 실행 중이라 자동 교체를 할 수 없습니다.\n"
                    "열리는 페이지에서 'WiseTranslator-Windows.exe'를 내려받아 쓰시면\n"
                    "다음부터는 버튼 한 번으로 자동 업데이트됩니다.",
                )
            webbrowser.open(info.html_url)

    def _on_update_done(self, err: str) -> None:
        self._update_in_progress = False
        self.update_btn.setEnabled(True)
        self.start_btn.setEnabled(True)
        if err:
            self.status_label.setText("업데이트 실패")
            QMessageBox.warning(
                self,
                "업데이트 실패",
                f"자동 업데이트 중 오류가 났습니다:\n{err}\n\n"
                "열리는 페이지에서 새 버전 exe를 직접 내려받아 기존 파일과 바꿔 주세요.",
            )
            webbrowser.open("https://github.com/" + (self.cfg.get("github_repo") or "") + "/releases/latest")
            return
        self.status_label.setText("✅ 새 버전으로 교체합니다. 잠시 후 자동으로 다시 열립니다.")
        QTimer.singleShot(600, QApplication.quit)

    def closeEvent(self, event) -> None:
        # 창을 닫아도 메뉴 막대에 남아 있음. 완전히 끄려면 메뉴의 [종료]
        if self.tray is not None and not self._quitting:
            event.ignore()
            self.hide()
            self._tray_hint_once()
            return
        if self.is_running:
            self.stop_capture()
        self.overlay.close()
        super().closeEvent(event)

    # ---------------- 메뉴 막대 (트레이) ----------------
    def _build_tray(self) -> None:
        self.tray = None
        self._quitting = False
        self._tray_hint_shown = False
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(make_tray_icon(), self)
        tray.setToolTip("슬기로운 소리번역기")
        menu = QMenu()
        self.tray_toggle_action = QAction("▶ 자막 시작", menu)
        self.tray_toggle_action.triggered.connect(self.toggle_running)
        menu.addAction(self.tray_toggle_action)
        self.tray_overlay_action = QAction("자막 창 보이기/숨기기", menu)
        self.tray_overlay_action.triggered.connect(self.toggle_overlay)
        menu.addAction(self.tray_overlay_action)
        menu.addSeparator()
        open_action = QAction("메인 창 열기", menu)
        open_action.triggered.connect(self.show_main_window)
        menu.addAction(open_action)
        settings_action = QAction("설정...", menu)
        settings_action.triggered.connect(lambda: (self.show_main_window(), self.open_settings()))
        menu.addAction(settings_action)
        update_action = QAction("업데이트 확인", menu)
        update_action.triggered.connect(lambda: self.check_updates_async(manual=True))
        menu.addAction(update_action)
        menu.addSeparator()
        quit_action = QAction("종료", menu)
        quit_action.triggered.connect(self.quit_app)
        menu.addAction(quit_action)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray_menu = menu
        self.tray = tray

    def _on_tray_activated(self, reason) -> None:
        # 윈도우: 아이콘을 누르면 메인 창 (macOS는 누르면 메뉴가 열림)
        if sys.platform != "darwin" and reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_main_window()

    def _sync_tray(self) -> None:
        if self.tray is not None:
            self.tray_toggle_action.setText("■ 자막 중지" if self.is_running else "▶ 자막 시작")

    def _tray_hint_once(self) -> None:
        if self.tray is not None and not self._tray_hint_shown:
            self._tray_hint_shown = True
            where = "위쪽 메뉴 막대의 ☆" if sys.platform == "darwin" else "오른쪽 아래 알림 영역의 ☆"
            self.tray.showMessage("슬기로운 소리번역기", f"{where} 아이콘에서 자막을 멈추거나 창을 다시 열 수 있어요.",
                                  QSystemTrayIcon.MessageIcon.Information, 4000)

    def show_main_window(self) -> None:
        self.showNormal()
        self.raise_()
        bring_app_to_front()
        self.activateWindow()

    def quit_app(self) -> None:
        self._quitting = True
        if self.is_running:
            self.stop_capture()
        self.overlay.close()
        QApplication.quit()


def _install_crash_logger() -> None:
    """창 없이(pythonw/exe) 실행되다 조용히 꺼지는 경우를 대비해 오류를 파일로 남기고 알려 줌."""
    log_path = USER_DATA_DIR / "crash.log"

    def _hook(exc_type, exc, tb, show=True):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n===== {datetime.datetime.now():%Y-%m-%d %H:%M:%S} v{APP_VERSION} =====\n{text}")
        except Exception:
            pass
        if show and QApplication.instance() is not None:
            try:
                QMessageBox.critical(
                    None,
                    "예상치 못한 오류",
                    f"{exc_type.__name__}: {exc}\n\n자세한 내용은 아래 파일에 저장되었습니다:\n{log_path}",
                )
            except Exception:
                pass

    sys.excepthook = _hook
    # 작업 스레드에서는 창을 띄울 수 없으므로 기록만 남김
    threading.excepthook = lambda args: _hook(args.exc_type, args.exc_value, args.exc_traceback, show=False)


def _app_icon_path() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / "icon.png"


def main() -> None:
    _install_crash_logger()
    app = QApplication(sys.argv)
    icon_path = _app_icon_path()
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    app.setOrganizationName("passtheforest")
    app.setOrganizationDomain("passtheforest.com")
    app.setApplicationName("슬기로운소리번역기")
    app.setApplicationDisplayName("슬기로운 소리번역기")
    app.setQuitOnLastWindowClosed(False)  # 창을 닫아도 메뉴 막대에 남아 있도록
    win = MainWindow()
    has_key = bool((win.cfg.get("gemini_api_key") or "").strip())
    if sys.platform == "darwin" and win.tray is not None and has_key:
        # 맥: 창 없이 메뉴 막대 ☆에만 올라감 (처음 쓰는 사람은 키를 넣어야 하니 창을 보여 줌)
        QTimer.singleShot(600, lambda: win.tray.showMessage(
            "슬기로운 소리번역기", "위쪽 메뉴 막대의 ☆ 아이콘에서 자막을 시작하세요.",
            QSystemTrayIcon.MessageIcon.Information, 4000))
    else:
        win.show()
        QTimer.singleShot(400, win.show_main_window)  # 켜자마자 다른 창 뒤에 숨지 않게 맨 앞으로
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
