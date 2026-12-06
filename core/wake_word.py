"""
wake_word.py — Гибридный детектор имени (Vosk + GigaAM).
pause() реально закрывает поток и ждёт, пока PortAudio отпустит устройство.
"""
import os
import io
import json
import time
import wave
import queue
import threading
from collections import deque
from pathlib import Path
from core.logger import get_logger

try:
    import sounddevice as sd
except Exception:
    sd = None

try:
    import vosk
except Exception:
    vosk = None

try:
    import onnx_asr
except Exception:
    onnx_asr = None

_log = get_logger("wake_word")


def _silence_fd2():
    devnull = os.open(os.devnull, os.O_WRONLY)
    old_stderr = os.dup(2)
    os.dup2(devnull, 2)
    os.close(devnull)
    return old_stderr


def _restore_fd2(old_stderr):
    try:
        os.dup2(old_stderr, 2)
    finally:
        os.close(old_stderr)


class WakeWordDetector:
    def __init__(self,
                 vosk_model_path: str = "data/models/vosk/vosk-model-small-ru-0.22",
                 gigaam_model: str = "gigaam-v3-rnnt",
                 sample_rate: int = 16000):
        self.vosk_model_path = vosk_model_path
        self.gigaam_model_name = gigaam_model
        self.sample_rate = sample_rate
        self.gigaam_lock = threading.Lock()  # ЗАЩИТА ОТ СЕГФОЛТА

        self.vosk_model = None
        self.gigaam = None

        self.running = False
        self._paused = False
        self.wake_detected = threading.Event()
        self.last_word = None
        self._thread = None
        self._last_hit_time = 0.0
        self._stream = None

        self.grammar_words = ["фиц", "фитц", "сильви", "[unk]"]

        self.fuzzy_roots = (
            "фит", "фиц", "fit",
            "силь", "сил", "сель", "sel", "syl",
        )

        self._blocksize = 4000
        maxlen = int(3.0 * sample_rate / self._blocksize)
        self._ring = deque(maxlen=maxlen)

    # ============================================================
    # ЗАГРУЗКА
    # ============================================================
    def _load_vosk(self) -> bool:
        if vosk is None:
            print("⚠️ Vosk не установлен")
            return False
        if not os.path.exists(self.vosk_model_path):
            print(f"⚠️ Vosk модель не найдена: {self.vosk_model_path}")
            return False
        try:
            try:
                vosk.SetLogLevel(-1)
            except Exception:
                _log.debug("пропущено в core/wake_word.py (строка 95)")
            old = _silence_fd2()
            try:
                self.vosk_model = vosk.Model(self.vosk_model_path)
            finally:
                _restore_fd2(old)
            return True
        except Exception as e:
            print(f"⚠️ Ошибка загрузки Vosk: {e}")
            return False

    def _load_gigaam(self) -> bool:
        if onnx_asr is None:
            print("⚠️ onnx-asr не установлен")
            return False
        try:
            print("🔄 Загружаю GigaAM (проверка имени)...")
            self.gigaam = onnx_asr.load_model(self.gigaam_model_name)
            print("✅ GigaAM загружена")
            return True
        except Exception as e:
            print(f"⚠️ Ошибка загрузки GigaAM: {e}")
            return False

    # ============================================================
    # СТАРТ / СТОП / ПАУЗА
    # ============================================================
    def start(self) -> bool:
        if self.running:
            return False
        if not self._load_vosk():
            return False
        if not self._load_gigaam():
            return False
        self.running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        print("🎯 Wake-word детектор запущен (Vosk + GigaAM)")
        return True

    def stop(self):
        self.running = False
        time.sleep(0.3)
        self._close_stream()
        time.sleep(0.2)

    def pause(self):
        self._paused = True
        time.sleep(0.2)
        self._close_stream()
        time.sleep(0.8)

    def resume(self):
        self._paused = False

    def _close_stream(self):
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:
            _log.debug("пропущено в core/wake_word.py (строка 156)")
        finally:
            self._stream = None

    def _open_stream(self, callback):
        self._stream = sd.RawInputStream(
            samplerate=self.sample_rate,
            blocksize=self._blocksize,
            dtype="int16",
            channels=1,
            callback=callback,
        )
        self._stream.start()

    # ============================================================
    # GIGAAM-ПРОВЕРКА
    # ============================================================
    def _gigaam_confirm(self) -> bool:
        if self.gigaam is None:
            return True
        if not self._ring:
            return False

        try:
            audio_bytes = b"".join(self._ring)
            wav_io = io.BytesIO()
            with wave.open(wav_io, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(self.sample_rate)
                wf.writeframes(audio_bytes)
            wav_io.seek(0)

            tmp_path = "data/_gigaam_tmp.wav"
            os.makedirs("data", exist_ok=True)
            with open(tmp_path, "wb") as f:
                f.write(wav_io.getvalue())

            # БЛОКИРОВКА МОДЕЛИ (с таймаутом, чтобы не зависнуть навсегда)
            result_container = {"text": ""}

            def _recognize():
                try:
                    result_container["text"] = self.gigaam.recognize(tmp_path)
                except Exception:
                    result_container["text"] = ""

            t = threading.Thread(target=_recognize, daemon=True)
            t.start()
            t.join(timeout=5.0)
            if t.is_alive():
                print("⚠️ GigaAM завис на 5 сек — пропускаем проверку")
                text = ""
            else:
                text = result_container.get("text", "")

            if isinstance(text, list):
                text = " ".join(text)
            text = (text or "").lower().strip()
            print(f"🔍 GigaAM проверил: «{text}»")

            for root in self.fuzzy_roots:
                if root in text:
                    return True
            return False
        except Exception as e:
            print(f"⚠️ GigaAM ошибка: {e}")
            return False
        finally:
            try:
                os.remove(tmp_path)
            except Exception:
                _log.debug("пропущено в core/wake_word.py (строка 228)")

    # ============================================================
    # ОСНОВНОЙ ЦИКЛ
    # ============================================================
    def _loop(self):
        if sd is None:
            print("⚠️ sounddevice недоступен")
            return

        q = queue.Queue()

        def audio_cb(indata, frames, time_info, status):
            if self._paused:
                return
            data = bytes(indata)
            self._ring.append(data)
            q.put(data)

        grammar_json = json.dumps(self.grammar_words, ensure_ascii=False)

        def new_recognizer():
            old = _silence_fd2()
            try:
                rec = vosk.KaldiRecognizer(
                    self.vosk_model, self.sample_rate, grammar_json
                )
                rec.SetWords(False)
            finally:
                _restore_fd2(old)
            return rec

        try:
            rec = new_recognizer()

            while self.running:
                if self._paused:
                    time.sleep(0.1)
                    continue

                if self._stream is None:
                    try:
                        self._open_stream(audio_cb)
                    except Exception as e:
                        print(f"⚠️ Vosk stream: {e}")
                        time.sleep(0.5)
                        continue

                try:
                    data = q.get(timeout=0.5)
                except queue.Empty:
                    continue

                if not rec.AcceptWaveform(data):
                    continue

                result = json.loads(rec.Result())
                text = (result.get("text") or "").strip().lower()
                rec = new_recognizer()

                if not text or text == "[unk]":
                    continue

                if time.time() - self._last_hit_time < 2.0:
                    continue

                print(f"❓ Vosk зацепился за «{text}» — проверяю...")
                confirmed = self._gigaam_confirm()
                self._ring.clear()

                if not confirmed:
                    print("❌ GigaAM не подтвердил — ложное срабатывание")
                    continue

                self._last_hit_time = time.time()
                self.last_word = text
                print(f"🎯 wake-word ПОДТВЕРЖДЁН: «{text}»")
                self.wake_detected.set()

        except Exception as e:
            print(f"⚠️ Wake-word ошибка: {e}")
        finally:
            self._close_stream()
            self.running = False

    # ============================================================
    # API
    # ============================================================
    def wait_for_wake(self, timeout: float = None) -> bool:
        return self.wake_detected.wait(timeout=timeout)

    def reset(self):
        self.wake_detected.clear()

    def is_wake(self) -> bool:
        return self.wake_detected.is_set()


# ======================================================================
# Голосовой режим: детектор имени «Фитц» / «Атлас» для VoiceDialogLoop
# ======================================================================
WAKE_WORDS = ("фитц", "атлас")
WAKE_SAMPLE_RATE = 16000
# 80 мс при 16 кГц — стандартный кадр openWakeWord.
OWW_FRAME = 1280
OWW_THRESHOLD = 0.5
WAKE_MODEL_DIR = Path("data/models/wake_word")
VOSK_MODEL_PATH = "data/models/vosk/vosk-model-small-ru-0.22"

# Корни имён для Vosk-детектора: ловим «фитц»/«фиц» и «атлас» в любом падеже.
WAKE_ROOTS = ("фит", "фиц", "атлас", "atlas", "fitz")


def _as_int16(frame):
    """Приводит кадр к np.int16 — так его ждёт openWakeWord."""
    import numpy as np
    if isinstance(frame, np.ndarray) and frame.dtype == np.int16:
        return frame
    if isinstance(frame, (bytes, bytearray)):
        return np.frombuffer(bytes(frame), dtype=np.int16)
    return np.asarray(frame, dtype=np.int16)


class OpenWakeWordEngine:
    """
    Локальный детектор через openWakeWord (onnx, работает без интернета).

    Готовых моделей для «Фитц»/«Атлас» в openWakeWord нет, поэтому движок берёт
    свои модели из data/models/wake_word/*.onnx (например fitz.onnx, atlas.onnx,
    обученные под openWakeWord). Если файлов нет — движок считается недоступным,
    и используется Vosk-детектор ниже.
    """

    def __init__(self, model_paths=None, threshold: float = OWW_THRESHOLD):
        # None — искать модели в WAKE_MODEL_DIR; [] — явно «моделей нет».
        self.model_paths = None if model_paths is None else list(model_paths)
        self.threshold = threshold
        self._model = None
        self._failed = False
        self._buffer = bytearray()  # копим до кадра openWakeWord (1280 сэмплов = 80 мс)

    def _discover(self) -> list:
        if self.model_paths is not None:
            return self.model_paths
        if WAKE_MODEL_DIR.is_dir():
            return sorted(str(p) for p in WAKE_MODEL_DIR.glob("*.onnx"))
        return []

    def load(self):
        if self._model is not None or self._failed:
            return self._model
        paths = self._discover()
        if not paths:
            self._failed = True
            _log.info("openWakeWord: нет своих моделей в %s (нужен fitz.onnx)", WAKE_MODEL_DIR)
            return None
        try:
            from openwakeword.model import Model
            old = _silence_fd2()
            try:
                self._model = Model(wakeword_model_paths=paths)
            finally:
                _restore_fd2(old)
            _log.info("openWakeWord загружен: %s", ", ".join(self._model.models.keys()))
        except Exception as e:
            self._failed = True
            _log.warning("openWakeWord не загрузился: %r", e)
        return self._model

    @property
    def available(self) -> bool:
        return self.load() is not None

    def feed(self, frame) -> bool:
        """
        Принимает кадры любого размера и копит их до 1280 сэмплов (80 мс) —
        именно такой кадр ждёт openWakeWord.
        """
        model = self.load()
        if model is None:
            return False
        import numpy as np
        self._buffer.extend(_as_int16(frame).tobytes())
        hit = False
        while len(self._buffer) >= OWW_FRAME * 2:
            chunk = np.frombuffer(bytes(self._buffer[:OWW_FRAME * 2]), dtype=np.int16)
            del self._buffer[:OWW_FRAME * 2]
            try:
                scores = model.predict(chunk)
            except Exception as e:
                _log.warning("openWakeWord.predict упал: %r", e)
                return False
            if any(float(v) >= self.threshold for v in scores.values()):
                hit = True
        return hit

    def reset(self) -> None:
        self._buffer.clear()
        if self._model is not None:
            try:
                self._model.reset()
            except Exception:
                _log.debug("пропущено в core/wake_word.py (сброс openWakeWord)")


class VoskKeywordEngine:
    """Локальный детектор имени на Vosk: грамматика «фитц/фиц/атлас». Без интернета."""

    def __init__(self, model_path: str = VOSK_MODEL_PATH,
                 sample_rate: int = WAKE_SAMPLE_RATE):
        self.model_path = model_path
        self.sample_rate = sample_rate
        self._model = None
        self._rec = None
        self._failed = False

    def load(self) -> bool:
        if self._rec is not None or self._failed:
            return self._rec is not None
        if vosk is None:
            _log.info("Vosk не установлен — детектор имени недоступен")
            self._failed = True
            return False
        if not os.path.exists(self.model_path):
            _log.info("Vosk модель не найдена: %s", self.model_path)
            self._failed = True
            return False
        try:
            old = _silence_fd2()
            try:
                self._model = vosk.Model(self.model_path)
            finally:
                _restore_fd2(old)
            self._rec = self._new_recognizer()
            _log.info("Vosk-детектор имени готов (%s)", ", ".join(WAKE_WORDS))
            return True
        except Exception as e:
            _log.warning("Vosk-детектор не загрузился: %r", e)
            self._failed = True
            return False

    def _new_recognizer(self):
        """Грамматика только из слов, которые есть в словаре Vosk (латиница не пройдёт)."""
        grammar = json.dumps([*WAKE_WORDS, "фиц", "[unk]"], ensure_ascii=False)
        old = _silence_fd2()
        try:
            return vosk.KaldiRecognizer(self._model, self.sample_rate, grammar)
        finally:
            _restore_fd2(old)

    @property
    def available(self) -> bool:
        return self.load()

    def _matches(self, text: str) -> bool:
        low = (text or "").lower()
        return any(root in low for root in WAKE_ROOTS)

    def feed(self, frame) -> bool:
        if not self.load():
            return False
        try:
            if not self._rec.AcceptWaveform(_as_bytes(frame)):
                return False
            result = json.loads(self._rec.Result())
        except Exception as e:
            _log.warning("Vosk.AcceptWaveform упал: %r", e)
            return False
        return self._matches(result.get("text", ""))

    def reset(self) -> None:
        # Пересоздаём распознаватель, чтобы не тянуть контекст прошлой фразы.
        if self._model is not None:
            try:
                self._rec = self._new_recognizer()
            except Exception:
                _log.debug("пропущено в core/wake_word.py (сброс Vosk)")


def _as_bytes(frame) -> bytes:
    if isinstance(frame, (bytes, bytearray)):
        return bytes(frame)
    try:
        return frame.tobytes()
    except AttributeError:
        return _as_int16(frame).tobytes()


def make_wake_engine(backend: str = "auto", model_paths=None):
    """
    Возвращает движок детекции имени: openWakeWord (если есть свои модели),
    иначе Vosk, иначе None. Оба варианта работают локально.
    """
    if backend in ("auto", "openwakeword"):
        oww = OpenWakeWordEngine(model_paths=model_paths)
        if oww.available:
            return oww
        if backend == "openwakeword":
            return None
    if backend in ("auto", "vosk"):
        vosk_engine = VoskKeywordEngine()
        if vosk_engine.available:
            return vosk_engine
    return None


def listen_for_wake_word(timeout: float = None, stop_event=None, engine=None,
                         frame_source=None,
                         sample_rate: int = WAKE_SAMPLE_RATE) -> bool:
    """
    Слушает микрофон и возвращает True, когда услышано «Фитц» или «Атлас».
    Работает локально: openWakeWord, при отсутствии своих моделей — Vosk.

    Функция блокирующая, вызывайте её из фонового потока.
    timeout     — сколько секунд ждать (None — бесконечно);
    stop_event  — threading.Event для внешней остановки;
    engine / frame_source — подмена движка и источника кадров (для тестов).
    """
    eng = engine if engine is not None else make_wake_engine()
    if eng is None:
        _log.warning("listen_for_wake_word: нет доступного движка (openWakeWord/Vosk)")
        return False

    if frame_source is None:
        try:
            from core.voice_sdk import mic_frames
        except Exception as e:
            _log.warning("микрофон недоступен: %r", e)
            return False
        source = mic_frames(sample_rate, OWW_FRAME)
    else:
        source = frame_source() if callable(frame_source) else frame_source

    deadline = None if timeout is None else time.time() + float(timeout)
    for frame in source:
        if stop_event is not None and stop_event.is_set():
            return False
        if deadline is not None and time.time() > deadline:
            return False
        try:
            if eng.feed(frame):
                _log.info("wake-word услышан: %s", ", ".join(WAKE_WORDS))
                return True
        except Exception as e:
            _log.warning("wake-движок упал: %r", e)
            return False
    return False