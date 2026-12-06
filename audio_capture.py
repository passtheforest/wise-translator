import array
import io
import math
import platform
import queue
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Callable, Optional

try:  # Python 3.13부터 audioop가 표준 라이브러리에서 빠짐 → audioop-lts 또는 순수 파이썬 대체
    import audioop  # type: ignore
except ImportError:  # pragma: no cover
    audioop = None  # type: ignore

APP_DIR = Path(__file__).resolve().parent
TARGET_SAMPLE_RATE = 16000
FRAME_MS = 100
FRAME_SAMPLES = TARGET_SAMPLE_RATE * FRAME_MS // 1000  # 1600 samples
FRAME_BYTES = FRAME_SAMPLES * 2                        # 3200 bytes (16-bit mono)

def mac_screen_capture_allowed(request: bool = False) -> Optional[bool]:
    """앱 본체(파이썬 프로세스)에서 직접 권한을 확인/요청. macOS가 아니거나 확인 불가면 None."""
    if platform.system() != "Darwin":
        return None
    try:
        import ctypes
        cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        fn = cg.CGRequestScreenCaptureAccess if request else cg.CGPreflightScreenCaptureAccess
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        return None


MAC_PERMISSION_REQUESTED = "__MAC_PERMISSION_REQUESTED__"  # macOS 허용 창을 방금 띄움 → 우리 창은 띄우지 않음
MAC_BUNDLE_ID = "com.passtheforest.soundtranslator"  # build_mac.sh의 --osx-bundle-identifier와 같아야 함

# on_error로 이 값이 오면 화면에서 '권한 안내' 창을 띄움
MAC_PERMISSION_ERROR = "__MAC_SCREEN_AUDIO_PERMISSION__"      # 화면 기록 방식(옛 macOS)에서 거절됨
MAC_AUDIO_PERMISSION_ERROR = "__MAC_SYSTEM_AUDIO_PERMISSION__"  # 시스템 오디오 녹음 방식에서 거절됨


def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def rms_int16(pcm_bytes: bytes) -> float:
    if audioop is not None:
        return float(audioop.rms(pcm_bytes, 2)) if len(pcm_bytes) >= 2 else 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[: len(pcm_bytes) // 2 * 2])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def downmix_to_mono(raw: bytes, channels: int) -> bytes:
    """16-bit 인터리브 PCM을 앞 2채널(좌/우) 평균으로 모노 변환."""
    if channels <= 1:
        return raw
    if audioop is not None and channels == 2:
        return audioop.tomono(raw, 2, 0.5, 0.5)
    src = array.array("h")
    src.frombytes(raw[: len(raw) // (2 * channels) * (2 * channels)])
    left = src[0::channels]
    right = src[1::channels]
    out = array.array("h", ((l + r) // 2 for l, r in zip(left, right)))
    return out.tobytes()


class Resampler:
    """임의 샘플레이트 → 16kHz 모노 변환 (audioop가 없으면 선형 보간)."""

    def __init__(self, src_rate: int):
        self.src_rate = src_rate
        self._state = None
        self._pos = 0.0
        self._last = 0

    def convert(self, mono: bytes) -> bytes:
        if self.src_rate == TARGET_SAMPLE_RATE:
            return mono
        if audioop is not None:
            out, self._state = audioop.ratecv(mono, 2, 1, self.src_rate, TARGET_SAMPLE_RATE, self._state)
            return out
        src = array.array("h")
        src.frombytes(mono[: len(mono) // 2 * 2])
        if not src:
            return b""
        step = self.src_rate / TARGET_SAMPLE_RATE
        out = array.array("h")
        pos = self._pos
        n = len(src)
        while pos < n:
            i = int(pos)
            frac = pos - i
            a = src[i - 1] if i > 0 else self._last
            b = src[i]
            out.append(int(a + (b - a) * frac))
            pos += step
        self._pos = pos - n
        self._last = src[-1]
        return out.tobytes()


class VADChunker:
    """
    100ms 단위 16kHz mono 16-bit PCM 프레임을 받아 발화 구간을 감지하고,
    말이 쉬는 지점에서 잘라 WAV 조각으로 콜백에 전달합니다.

    - 배경 소음 수준을 따라가는 자동 문턱값 (소리가 작은 노트북에서도 동작)
    - 말 시작 직전 0.2초를 함께 붙여 첫 음절이 잘리지 않음
    - 쉬지 않고 이어지는 강의는 최대 길이에 닿으면 마지막 1.2초 중 가장 조용한 곳에서 자름
    """

    def __init__(
        self,
        on_chunk: Callable[[bytes], None],
        silence_frames_to_flush: int = 5,   # 0.5초 쉬면 문장 끝으로 봄 (드라마 대사 속 짧은 숨은 넘김)
        min_speech_frames: int = 3,         # 0.3초 미만 소리는 버림 (딸깍 소리 등)
        max_chunk_frames: int = 55,         # 최대 5.5초 단위 (너무 짧으면 문장 중간이 잘림, 4.5초는 잘림 많았음)
        preroll_frames: int = 2,
    ):
        self.on_chunk = on_chunk
        self.silence_frames_to_flush = silence_frames_to_flush
        self.min_speech_frames = min_speech_frames
        self.max_chunk_frames = max_chunk_frames
        self.preroll_frames = preroll_frames

        self._buffer = bytearray()
        self._frames: list[bytes] = []
        self._levels: list[float] = []
        self._preroll: list[tuple[bytes, float]] = []
        self._speech_count = 0
        self._silence_count = 0
        self._in_speech = False
        self._noise_floor = 40.0

    @property
    def threshold(self) -> float:
        return max(45.0, min(300.0, self._noise_floor * 2.2))

    def feed(self, pcm_bytes: bytes) -> None:
        self._buffer.extend(pcm_bytes)
        while len(self._buffer) >= FRAME_BYTES:
            frame = bytes(self._buffer[:FRAME_BYTES])
            del self._buffer[:FRAME_BYTES]
            self._process_frame(frame)

    def _process_frame(self, frame: bytes) -> None:
        level = rms_int16(frame)
        is_speech = level >= self.threshold
        if not is_speech:
            # 조용한 구간의 소리 크기를 천천히 따라감
            self._noise_floor = self._noise_floor * 0.95 + max(level, 5.0) * 0.05

        if not self._in_speech:
            if is_speech:
                self._in_speech = True
                self._frames = [f for f, _ in self._preroll] + [frame]
                self._levels = [lv for _, lv in self._preroll] + [level]
                self._speech_count = 1
                self._silence_count = 0
                self._preroll = []
            else:
                self._preroll.append((frame, level))
                if len(self._preroll) > self.preroll_frames:
                    self._preroll.pop(0)
            return

        self._frames.append(frame)
        self._levels.append(level)
        if is_speech:
            self._speech_count += 1
            self._silence_count = 0
        else:
            self._silence_count += 1

        if self._silence_count >= self.silence_frames_to_flush:
            self._flush()
        elif len(self._frames) >= self.max_chunk_frames:
            self._split_at_quietest()

    def _split_at_quietest(self) -> None:
        window = 20  # 마지막 2초 중 가장 조용한 곳(숨 쉬는 곳)에서 자름
        start = max(1, len(self._frames) - window)
        cut = min(range(start, len(self._frames)), key=lambda i: self._levels[i])
        head, tail = self._frames[:cut + 1], self._frames[cut + 1:]
        tail_levels = self._levels[cut + 1:]
        self._emit(head)
        # 남은 부분은 다음 조각의 시작으로 이어감
        self._frames = tail
        self._levels = tail_levels
        thr = self.threshold
        self._speech_count = sum(1 for lv in tail_levels if lv >= thr)
        self._silence_count = 0
        self._in_speech = True

    def _emit(self, frames: list[bytes]) -> None:
        if not frames:
            return
        self.on_chunk(pcm_to_wav_bytes(b"".join(frames)))

    def _flush(self) -> None:
        if self._speech_count >= self.min_speech_frames:
            # 끝의 침묵은 잘라서 보냄 (전송량·처리 시간 감소)
            keep = len(self._frames) - max(0, self._silence_count - 1)
            self._emit(self._frames[:keep])
        self._frames = []
        self._levels = []
        self._speech_count = 0
        self._silence_count = 0
        self._in_speech = False

    def flush_remaining(self) -> None:
        if self._in_speech:
            self._flush()


class SystemAudioCapturer:
    """
    Windows(WASAPI Loopback) 및 macOS(ScreenCaptureKit Swift 헬퍼)에서
    시스템 오디오를 캡처해 VADChunker로 전달합니다.
    연결이 끊기면 몇 번까지 스스로 다시 연결합니다.
    """

    MAX_RECONNECTS = 5
    _tcc_reset_done = False
    _audio_reset_done = False

    def __init__(
        self,
        on_wav_chunk: Callable[[bytes], None],
        on_status: Callable[[str], None],
        on_error: Callable[[str], None],
    ):
        self.on_wav_chunk = on_wav_chunk
        self.on_status = on_status
        self.on_error = on_error
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._chunker = VADChunker(on_chunk=self._safe_chunk)
        self._backend = ""
        self._force_sck = False

    def _safe_chunk(self, wav: bytes) -> None:
        if not self._stop_event.is_set():
            self.on_wav_chunk(wav)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        system = platform.system()
        if system == "Darwin":
            target = self._run_macos
        elif system == "Windows":
            target = self._run_windows
        else:
            self.on_error(f"지원하지 않는 운영체제입니다: {system}")
            return

        self._thread = threading.Thread(target=target, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """화면이 굳지 않도록 기다리지 않고 바로 돌아옵니다."""
        self._stop_event.set()
        self._kill_proc()

    def _kill_proc(self) -> None:
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._proc = None

    # ---------------- macOS ----------------
    def _get_macos_tap_binary(self) -> Path:
        if getattr(sys, "frozen", False):
            base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
        else:
            base = APP_DIR
        return base / "mac_audio_tap"

    def _run_macos(self) -> None:
        tap_bin = self._get_macos_tap_binary()
        if not tap_bin.exists():
            self.on_error(
                "macOS 오디오 캡처 도우미(mac_audio_tap)가 없습니다.\n"
                "'맥북_실행하기.command'로 실행하면 자동으로 만들어집니다."
            )
            return

        state = self._ensure_macos_permission(tap_bin)
        if state == "requested":
            self.on_error(MAC_PERMISSION_REQUESTED)
            return
        if state == "audio_denied":
            self.on_error(MAC_AUDIO_PERMISSION_ERROR)
            return

        failures = 0
        while not self._stop_event.is_set():
            ok, err = self._run_macos_once(tap_bin)
            if err in (MAC_PERMISSION_ERROR, MAC_AUDIO_PERMISSION_ERROR):
                self.on_error(err)
                return
            if err == "__COREAUDIO_FAILED__" and not self._force_sck:
                # 시스템 오디오 방식이 안 되는 맥 → 화면 기록 방식으로 한 번 더
                self._force_sck = True
                state = self._ensure_macos_permission(tap_bin)
                if state == "requested":
                    self.on_error(MAC_PERMISSION_REQUESTED)
                    return
                continue
            if self._stop_event.is_set():
                return
            if not ok:
                self.on_error(err)
                return
            failures += 1
            if failures > self.MAX_RECONNECTS:
                self.on_error("시스템 오디오 연결이 계속 끊깁니다. 앱을 다시 시작해 주세요.\n(" + err + ")")
                return
            self.on_status(f"⚠️ 오디오 연결이 끊겨 다시 연결하는 중... ({failures}/{self.MAX_RECONNECTS})")
            time.sleep(1.0)

    def _ensure_macos_permission(self, tap_bin: Path) -> str:
        """'ok' = 허용됨(또는 확인 불가 → 일단 시도), 'requested' = macOS 허용 창을 방금 띄움."""
        def ask(flag: str, timeout: float) -> str:
            try:
                out = subprocess.run([str(tap_bin), flag], capture_output=True, text=True, timeout=timeout)
                return (out.stdout or "").strip()
            except Exception:
                return ""
        self._backend = ask("--backend", 5) or "screencapture"
        if self._force_sck:
            self._backend = "screencapture"
        if self._backend == "coreaudio":
            return self._ensure_audio_capture_permission(ask)

        state = ask("--preflight", 5)
        if state == "GRANTED" or state == "":
            return "ok"  # 확인이 안 되면 일단 시도해 보고, 실패하면 그때 안내

        # 정식 개발자 서명이 없는 앱은 새 버전마다 macOS가 '다른 앱'으로 봐서,
        # 설정에 켜져 있는 옛 허용 기록이 맞지 않아 계속 거절됩니다.
        # 이 앱 자신의 기록만 지우면 macOS가 새로 허용 창을 띄워 줍니다.
        if SystemAudioCapturer._tcc_reset_done:
            # 이번 실행에서 이미 한 번 물었음 → macOS는 다시 묻지 않으므로 시도 후 우리 안내 창으로
            return "ok"
        if getattr(sys, "frozen", False):
            try:
                subprocess.run(["/usr/bin/tccutil", "reset", "ScreenCapture", MAC_BUNDLE_ID],
                               capture_output=True, timeout=5)
            except Exception:
                pass
        self.on_status("🔐 macOS 권한을 요청하는 중...")
        SystemAudioCapturer._tcc_reset_done = True
        if mac_screen_capture_allowed(request=True) is None:
            ask("--request", 60)
        return "requested"

    def _ensure_audio_capture_permission(self, ask) -> str:
        """시스템 오디오 녹음 권한 (macOS 14.2+). 허용 창의 답을 바로 받으므로 앱을 다시 켤 필요 없음."""
        state = ask("--audio-preflight", 5)
        if state == "GRANTED":
            return "ok"
        if state == "DENIED":
            if getattr(sys, "frozen", False) and not SystemAudioCapturer._audio_reset_done:
                # 새 버전 설치 뒤 남은 옛 기록일 수 있음 → 이 앱 기록만 지우고 다시 물음
                SystemAudioCapturer._audio_reset_done = True
                try:
                    subprocess.run(["/usr/bin/tccutil", "reset", "AudioCapture", MAC_BUNDLE_ID],
                                   capture_output=True, timeout=5)
                except Exception:
                    pass
            else:
                return "audio_denied"
        self.on_status("🔐 macOS 창에서 [허용]을 눌러 주세요.")
        return "ok" if ask("--audio-request", 200) == "GRANTED" else "audio_denied"

    def _run_macos_once(self, tap_bin: Path) -> tuple[bool, str]:
        """(처음 연결 성공 여부, 마지막 메시지). 연결 후 끊기면 (True, 이유)."""
        try:
            self._proc = subprocess.Popen(
                [str(tap_bin)] + (["--screencapture"] if self._force_sck else []),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception as exc:
            return False, f"macOS 오디오 캡처 실행 실패: {exc}"
        proc = self._proc

        lines: queue.Queue[str] = queue.Queue()

        def read_stderr():
            assert proc.stderr
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    lines.put(line)

        threading.Thread(target=read_stderr, daemon=True).start()

        deadline = time.time() + 12
        last_msg = ""
        while True:
            if self._stop_event.is_set():
                return True, ""
            try:
                msg = lines.get(timeout=0.3)
            except queue.Empty:
                if proc.poll() is not None:
                    if proc.returncode == 2:
                        return False, MAC_PERMISSION_ERROR
                    return False, (
                        "macOS 화면 및 시스템 오디오 기록 권한이 필요할 수 있습니다.\n"
                        f"({last_msg or '오디오 도우미가 종료됨'})"
                    )
                if time.time() > deadline:
                    return False, "macOS 오디오 캡처 초기화 시간 초과 (권한 팝업을 확인해 주세요)."
                continue
            if msg == "READY":
                break
            if msg == "PERMISSION_DENIED":
                return False, MAC_PERMISSION_ERROR
            if msg == "AUDIO_PERMISSION_DENIED":
                return False, MAC_AUDIO_PERMISSION_ERROR
            if msg.startswith("COREAUDIO_FAILED"):
                last_msg = msg
                return True, "__COREAUDIO_FAILED__"
            last_msg = msg

        self.on_status("🎧 시스템 오디오 연결됨 (macOS) · 듣는 중...")
        assert proc.stdout is not None
        while not self._stop_event.is_set():
            data = proc.stdout.read(FRAME_BYTES)
            if not data:
                break
            self._chunker.feed(data)

        reason = ""
        while not lines.empty():
            reason = lines.get_nowait()
        return True, reason or "오디오 도우미 종료"

    # ---------------- Windows ----------------
    def _run_windows(self) -> None:
        try:
            import pyaudiowpatch as pyaudio  # type: ignore
        except ImportError:
            self.on_error(
                "Windows 오디오 캡처 모듈(PyAudioWPatch)이 설치되지 않았습니다.\n"
                "pip install PyAudioWPatch 를 실행해 주세요."
            )
            return

        failures = 0
        while not self._stop_event.is_set():
            ok, err = self._run_windows_once(pyaudio)
            if self._stop_event.is_set():
                return
            if not ok:
                failures += 1
                if failures > self.MAX_RECONNECTS:
                    self.on_error(err)
                    return
            else:
                failures = 0
            self.on_status("🔄 오디오 장치를 다시 연결하는 중...")
            time.sleep(1.0)

    def _run_windows_once(self, pyaudio) -> tuple[bool, str]:
        """스피커가 바뀌면 (True, '')로 돌아와 다시 연결. 오류는 (False, 메시지)."""
        p = pyaudio.PyAudio()
        stream = None
        try:
            wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_index = wasapi_info["defaultOutputDevice"]
            speakers = p.get_device_info_by_index(default_index)

            if not speakers.get("isLoopbackDevice", False):
                loopback = None
                for dev in p.get_loopback_device_info_generator():
                    if speakers["name"] in dev["name"]:
                        loopback = dev
                        break
                if loopback is None:
                    loopback = next(p.get_loopback_device_info_generator(), None)
                if loopback is None:
                    return False, "Windows 기본 스피커의 루프백 장치를 찾을 수 없습니다."
                speakers = loopback

            src_rate = int(speakers["defaultSampleRate"])
            src_channels = max(1, int(speakers["maxInputChannels"]))
            chunk_frames = max(1024, int(src_rate * 0.1))
            resampler = Resampler(src_rate)

            stream = p.open(
                format=pyaudio.paInt16,
                channels=src_channels,
                rate=src_rate,
                frames_per_buffer=chunk_frames,
                input=True,
                input_device_index=speakers["index"],
            )

            self.on_status(f"🎧 시스템 오디오 연결됨 ({speakers['name']}) · 듣는 중...")
            last_check = time.time()

            while not self._stop_event.is_set():
                # 스피커에 아무 소리도 없으면 WASAPI 루프백은 데이터를 주지 않으므로 기다림
                if stream.get_read_available() < chunk_frames:
                    time.sleep(0.02)
                else:
                    raw = stream.read(chunk_frames, exception_on_overflow=False)
                    mono = downmix_to_mono(raw, src_channels)
                    self._chunker.feed(resampler.convert(mono))

                # 5초마다 기본 스피커가 바뀌었는지 확인 (이어폰 연결 등)
                if time.time() - last_check > 5:
                    last_check = time.time()
                    try:
                        p2 = pyaudio.PyAudio()
                        try:
                            now_index = p2.get_host_api_info_by_type(pyaudio.paWASAPI)["defaultOutputDevice"]
                        finally:
                            p2.terminate()
                        if now_index != default_index:
                            return True, ""
                    except Exception:
                        pass
            return True, ""
        except Exception as exc:
            return False, f"Windows 오디오 캡처 오류: {exc}"
        finally:
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            try:
                p.terminate()
            except Exception:
                pass
