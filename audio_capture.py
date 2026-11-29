import audioop
import io
import math
import platform
import queue
import struct
import subprocess
import sys
import threading
import wave
from pathlib import Path
from typing import Callable, Optional

APP_DIR = Path(__file__).resolve().parent
TARGET_SAMPLE_RATE = 16000
FRAME_MS = 100
FRAME_SAMPLES = TARGET_SAMPLE_RATE * FRAME_MS // 1000  # 1600 samples
FRAME_BYTES = FRAME_SAMPLES * 2                        # 3200 bytes (16-bit mono)


def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def rms_int16(pcm_bytes: bytes) -> float:
    if len(pcm_bytes) < 2:
        return 0.0
    count = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    sq_sum = sum(s * s for s in samples)
    return math.sqrt(sq_sum / count)


class VADChunker:
    """
    100ms 단위의 16kHz mono 16-bit PCM 프레임을 받아
    음성 구간을 감지하고 자연스러운 발화 단위(WAV)로 잘라 콜백에 전달합니다.
    """

    def __init__(
        self,
        on_chunk: Callable[[bytes], None],
        speech_threshold: float = 95.0,
        silence_frames_to_flush: int = 3,   # 0.3초 침묵 시 즉시 문장 종료
        min_speech_frames: int = 4,         # 최소 0.4초 이상 음성
        max_chunk_frames: int = 18,         # 최대 1.8초마다 즉시 전송 (초저지연 실시간 자막)
    ):
        self.on_chunk = on_chunk
        self.speech_threshold = speech_threshold
        self.silence_frames_to_flush = silence_frames_to_flush
        self.min_speech_frames = min_speech_frames
        self.max_chunk_frames = max_chunk_frames

        self._buffer = bytearray()
        self._frames: list[bytes] = []
        self._speech_count = 0
        self._silence_count = 0
        self._in_speech = False

    def feed(self, pcm_bytes: bytes) -> None:
        self._buffer.extend(pcm_bytes)
        while len(self._buffer) >= FRAME_BYTES:
            frame = bytes(self._buffer[:FRAME_BYTES])
            del self._buffer[:FRAME_BYTES]
            self._process_frame(frame)

    def _process_frame(self, frame: bytes) -> None:
        level = rms_int16(frame)
        is_speech = level >= self.speech_threshold

        if not self._in_speech:
            if is_speech:
                self._in_speech = True
                self._frames = [frame]
                self._speech_count = 1
                self._silence_count = 0
            return

        self._frames.append(frame)
        if is_speech:
            self._speech_count += 1
            self._silence_count = 0
        else:
            self._silence_count += 1

        if len(self._frames) >= self.max_chunk_frames:
            self._flush()
        elif self._silence_count >= self.silence_frames_to_flush:
            self._flush()

    def _flush(self) -> None:
        if self._speech_count >= self.min_speech_frames:
            pcm = b"".join(self._frames)
            self.on_chunk(pcm_to_wav_bytes(pcm))
        self._frames.clear()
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
    """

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
        self._chunker = VADChunker(on_chunk=self.on_wav_chunk)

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
        self._stop_event.set()
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._proc = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._chunker.flush_remaining()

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
                "macOS 오디오 캡처 도우미(mac_audio_tap)가 없습니다. "
                "터미널에서 build_mac.sh를 실행하거나 swiftc로 컴파일해 주세요."
            )
            return

        try:
            self._proc = subprocess.Popen(
                [str(tap_bin)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception as exc:
            self.on_error(f"macOS 오디오 캡처 실행 실패: {exc}")
            return

        # stderr에서 READY 또는 에러 확인
        ready_q: queue.Queue[str] = queue.Queue()

        def read_stderr():
            assert self._proc and self._proc.stderr
            for raw in iter(self._proc.stderr.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    ready_q.put(line)

        threading.Thread(target=read_stderr, daemon=True).start()

        try:
            first_msg = ready_q.get(timeout=8)
            if first_msg != "READY":
                self.on_error(
                    f"macOS 화면/오디오 기록 권한이 필요할 수 있습니다.\n({first_msg})"
                )
                return
        except queue.Empty:
            self.on_error("macOS 오디오 캡처 초기화 시간 초과 (권한 팝업을 확인해 주세요).")
            return

        self.on_status("시스템 오디오 연결됨 (macOS) · 듣는 중...")
        assert self._proc.stdout is not None

        while not self._stop_event.is_set():
            data = self._proc.stdout.read(FRAME_BYTES)
            if not data:
                break
            self._chunker.feed(data)

    def _run_windows(self) -> None:
        try:
            import pyaudiowpatch as pyaudio  # type: ignore
        except ImportError:
            self.on_error(
                "Windows 오디오 캡처 모듈(PyAudioWPatch)이 설치되지 않았습니다.\n"
                "pip install PyAudioWPatch 를 실행해 주세요."
            )
            return

        p = pyaudio.PyAudio()
        stream = None
        try:
            wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_speakers = p.get_device_info_by_index(wasapi_info["defaultOutputDevice"])

            if not default_speakers.get("isLoopbackDevice", False):
                loopback = None
                for dev in p.get_loopback_device_info_generator():
                    if default_speakers["name"] in dev["name"]:
                        loopback = dev
                        break
                if loopback is None:
                    loopback = next(p.get_loopback_device_info_generator(), None)
                if loopback is None:
                    self.on_error("Windows 기본 스피커의 루프백 장치를 찾을 수 없습니다.")
                    return
                default_speakers = loopback

            src_rate = int(default_speakers["defaultSampleRate"])
            src_channels = int(default_speakers["maxInputChannels"])
            chunk_frames = max(1024, int(src_rate * 0.1))

            stream = p.open(
                format=pyaudio.paInt16,
                channels=src_channels,
                rate=src_rate,
                frames_per_buffer=chunk_frames,
                input=True,
                input_device_index=default_speakers["index"],
            )

            self.on_status(f"시스템 오디오 연결됨 ({default_speakers['name']}) · 듣는 중...")
            rate_state = None

            while not self._stop_event.is_set():
                raw = stream.read(chunk_frames, exception_on_overflow=False)
                if src_channels == 2:
                    raw = audioop.tomono(raw, 2, 0.5, 0.5)
                elif src_channels > 2:
                    # 4/6/8채널 서라운드 장치 안전 처리: 앞 2채널(좌/우)만 추출 후 모노 합성
                    sample_count = len(raw) // (2 * src_channels)
                    stereo = bytearray(sample_count * 4)
                    step = 2 * src_channels
                    for i in range(sample_count):
                        off = i * step
                        stereo[i * 4 : i * 4 + 4] = raw[off : off + 4]
                    raw = audioop.tomono(bytes(stereo), 2, 0.5, 0.5)
                if src_rate != TARGET_SAMPLE_RATE:
                    raw, rate_state = audioop.ratecv(
                        raw, 2, 1, src_rate, TARGET_SAMPLE_RATE, rate_state
                    )
                self._chunker.feed(raw)
        except Exception as exc:
            self.on_error(f"Windows 오디오 캡처 오류: {exc}")
        finally:
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            p.terminate()
