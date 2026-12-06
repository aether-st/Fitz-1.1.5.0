"""
voice_sdk.py — голосовой SDK Фитца: Silero VAD, потоковая озвучка и режимы диалога.

Что внутри:
- split_sentences()      — режет текст на предложения (для потоковой озвучки);
- StreamingTTS           — озвучивает предложение сразу, не дожидаясь полного ответа API;
- SileroVADRecorder      — пишет фразу до тишины через Silero VAD (локально);
- record_until_silence() — обёртка: возвращает путь к WAV (или текст, если STT уже есть);
- VoiceMode / VoiceDialogLoop — фоновый цикл трёх режимов:
      ОЖИДАНИЕ (слушаем «Фитц») → ДИАЛОГ (пишем команду) → ОЗВУЧКА (потоковый TTS).

VoiceDialogLoop держит ОДИН поток микрофона: и детекция имени, и запись команды,
и пауза на время озвучки идут через него, поэтому микрофон не выключается.

Тяжёлые зависимости (torch, silero_vad, sounddevice, numpy) импортируются лениво,
поэтому модуль импортируется и тестируется без микрофона и без загрузки моделей.
"""
from __future__ import annotations

import queue
import re
import threading
import time
import wave
from enum import Enum
from pathlib import Path

from core.logger import get_logger

_log = get_logger("voice_sdk")

SAMPLE_RATE = 16000
# Silero VAD v5/v6 ждёт ровно 512 сэмплов на кадр при 16 кГц.
VAD_FRAME = 512
# Длинную фразу без точек режем по запятым, чтобы не ждать конца абзаца.
MAX_SENTENCE_CHARS = 180

_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
_PUNCT_END = re.compile(r"[.!?…]+")
_SPLIT_AT = re.compile(r"[.!?…]+|\n")
_COMMA_END = re.compile(r",\s+")


# ----------------------------------------------------------------------
# Разбиение на предложения
# ----------------------------------------------------------------------
def _split_long(part: str, limit: int = MAX_SENTENCE_CHARS) -> list[str]:
    """Режет слишком длинное предложение по запятым (для потоковой озвучки)."""
    if len(part) <= limit:
        return [part]
    chunks: list[str] = []
    current = ""
    for piece in re.split(r"(?<=,)\s+", part):
        if current and len(current) + len(piece) + 1 > limit:
            chunks.append(current.strip())
            current = piece
        else:
            current = f"{current} {piece}".strip()
    if current:
        chunks.append(current.strip())
    return [c for c in chunks if c]


def split_sentences(text: str) -> list[str]:
    """Делит текст на предложения по . ! ? … — основа потоковой озвучки."""
    text = (text or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in _SENTENCE_END.split(text) if p.strip()]
    result: list[str] = []
    for part in parts:
        result.extend(_split_long(part))
    return result


# ----------------------------------------------------------------------
# Потоковая озвучка (Silero TTS по предложениям)
# ----------------------------------------------------------------------
_default_voice = None


def set_default_voice(voice) -> None:
    """Регистрирует голос по умолчанию для StreamingTTS (вызывает ui_pyqt)."""
    global _default_voice
    _default_voice = voice


def _default_speak(text: str) -> None:
    if _default_voice is None:
        _log.warning("StreamingTTS: speak_fn не задан, фраза пропущена: %s", text[:60])
        return
    _default_voice.speak(text)


class StreamingTTS:
    """
    Потоковая озвучка: кормим куски ответа — каждое законченное предложение
    уходит в speak_fn сразу, не дожидаясь остального текста.

    feed(chunk)  — добавить кусок ответа (возвращает озвученные фразы);
    flush()      — озвучить остаток буфера (ответ закончился).

    on_spoken(sentence) вызывается для каждой озвученной фразы — так чат
    получает тот же текст, что уходит в TTS (и ничего не теряется).
    """

    def __init__(self, speak_fn=None, on_spoken=None):
        self._speak_fn = speak_fn or _default_speak
        self._on_spoken = on_spoken
        self._buffer = ""
        self._lock = threading.Lock()
        self.spoken: list[str] = []

    def feed(self, chunk: str) -> list[str]:
        if not chunk:
            return []
        with self._lock:
            self._buffer += chunk
            ready, self._buffer = self._split_ready(self._buffer)
        # speak_fn вызываем ВНЕ лока: озвучка длинная, буфер должен оставаться доступным
        return self._emit(ready)

    def flush(self) -> list[str]:
        with self._lock:
            rest, self._buffer = self._buffer, ""
        return self._emit([rest] if rest.strip() else [])

    @staticmethod
    def _split_ready(text: str) -> tuple[list[str], str]:
        """Возвращает (готовые предложения, остаток буфера)."""
        cut = 0
        for m in _SPLIT_AT.finditer(text):
            mark, after = m.group(), text[m.end():]
            if mark == "\n":
                # Перевод строки тоже граница: не ждём точку, озвучиваем сразу.
                cut = m.end()
                continue
            if after and not after[0].isspace():
                continue  # «Привет.Как» — знак не отделён пробелом, не режем
            if not after:
                break  # знак в самом конце: предложение может ещё дописаться
            cut = m.end()
        ready, rest = text[:cut], text[cut:]
        if len(rest) > MAX_SENTENCE_CHARS * 2:
            # очень длинная фраза без точек — режем по последней запятой
            comma = 0
            for m in _COMMA_END.finditer(rest):
                comma = m.end()
            if comma:
                ready, rest = text[: cut + comma], rest[comma:]
        return split_sentences(ready), rest

    def _emit(self, sentences) -> list[str]:
        said: list[str] = []
        for sentence in sentences:
            sentence = (sentence or "").strip()
            if not sentence:
                continue
            # СНАЧАЛА отдаём текст в чат, затем озвучиваем: даже если TTS
            # упадёт, сообщение уже будет видно.
            if self._on_spoken is not None:
                try:
                    self._on_spoken(sentence)
                except Exception as e:
                    _log.warning("on_spoken упал: %r", e)
            try:
                self._speak_fn(sentence)
            except Exception as e:  # озвучка не должна ронять диалог
                _log.warning("TTS: не удалось озвучить фразу: %r", e)
                continue
            self.spoken.append(sentence)
            said.append(sentence)
        return said


def speak_streaming(chunks, speak_fn=None, cancel_event=None,
                    on_spoken=None) -> list[str]:
    """
    Озвучивает ответ по мере поступления:
    строку режем по предложениям сами, генератор кусков (например, от API) — как есть.
    on_spoken(sentence) получает каждую фразу параллельно с озвучкой (для чата).
    """
    tts = StreamingTTS(speak_fn=speak_fn, on_spoken=on_spoken)
    if isinstance(chunks, str):
        for sentence in split_sentences(chunks):
            if cancel_event is not None and cancel_event.is_set():
                break
            tts.feed(sentence + " ")
    else:
        for chunk in chunks:
            if cancel_event is not None and cancel_event.is_set():
                break
            tts.feed(chunk)
    tts.flush()
    return tts.spoken


# ----------------------------------------------------------------------
# Микрофон
# ----------------------------------------------------------------------
def mic_frames(sample_rate: int = SAMPLE_RATE, block: int = VAD_FRAME,
               max_buffer: int = 8):
    """
    Генератор кадров с микрофона (int16, моно).
    Поток открыт, пока жив генератор, — микрофон не выключается между режимами.
    Очередь ограничена: пока Фитц говорит (режим 3), старые кадры выбрасываются,
    иначе после озвучки детектор имени получил бы отставший буфер и мог
    сработать на собственном голосе.
    """
    try:
        import sounddevice as sd
    except Exception as e:
        _log.warning("sounddevice недоступен: %r", e)
        return
    q: queue.Queue = queue.Queue(maxsize=max(1, max_buffer))

    def _callback(indata, frames, time_info, status):
        if status:
            _log.debug("mic status: %s", status)
        data = bytes(indata)
        try:
            q.put_nowait(data)
        except queue.Full:
            try:
                q.get_nowait()  # выбрасываем самый старый кадр
            except queue.Empty:
                pass
            try:
                q.put_nowait(data)
            except queue.Full:
                _log.debug("mic: кадр потерян (очередь полна)")

    with sd.RawInputStream(samplerate=sample_rate, blocksize=block, dtype="int16",
                           channels=1, callback=_callback):
        while True:
            try:
                yield q.get(timeout=1.0)
            except queue.Empty:
                continue


def _as_bytes(frame) -> bytes:
    if isinstance(frame, (bytes, bytearray)):
        return bytes(frame)
    try:
        return frame.tobytes()
    except AttributeError:
        import numpy as np
        return np.asarray(frame, dtype=np.int16).tobytes()


def _write_wav(frames, path=None, sample_rate: int = SAMPLE_RATE) -> str:
    """Собирает кадры в WAV. Возвращает путь или "" если кадров нет."""
    if not frames:
        return ""
    if path is None:
        out_dir = Path("data/voice")
        out_dir.mkdir(parents=True, exist_ok=True)
        path = str(out_dir / f"cmd_{int(time.time() * 1000)}.wav")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(_as_bytes(f) for f in frames))
    return str(path)


# ----------------------------------------------------------------------
# Silero VAD: запись до тишины
# ----------------------------------------------------------------------
class _VADSession:
    """Состояние одной записи: что уже накопили и не наступила ли тишина."""

    __slots__ = ("collected", "pre_roll", "speech_frames", "silence_run",
                 "started", "path", "frames", "write_wav")

    def __init__(self, path=None, write_wav: bool = True):
        self.collected: list = []
        self.pre_roll: list = []
        self.speech_frames = 0
        self.silence_run = 0
        self.started = False
        self.path = path
        self.frames = 0
        self.write_wav = write_wav


class SileroVADRecorder:
    """
    Пишет фразу и останавливается, когда человек замолчал (Silero VAD).

    Два способа работы:
    - record(frame_source) — самостоятельный: сам тянет кадры из источника;
    - begin() + feed_frame() — инкрементальный: кадры подаёт вызывающий
      (нужно, чтобы делить один поток микрофона с детектором имени).
    """

    def __init__(self, sample_rate: int = SAMPLE_RATE, threshold: float = 0.5,
                 silence_ms: int = 700, max_seconds: float = 10.0,
                 speech_pad_ms: int = 200, min_speech_ms: int = 200,
                 prob_fn=None, on_frame=None, on_speech_start=None,
                 on_speech_end=None):
        self.sample_rate = sample_rate
        self.threshold = threshold
        self.silence_ms = silence_ms
        self.max_seconds = max_seconds
        self.speech_pad_ms = speech_pad_ms
        self.min_speech_ms = min_speech_ms
        self._prob_fn = prob_fn
        # Потоковое распознавание: кадры уходят наружу ещё во время записи,
        # on_speech_start — момент начала речи, on_speech_end — момент, когда
        # человек замолчал (можно запускать финальное распознавание, пока
        # ещё идёт отсчёт тишины).
        self.on_frame = on_frame
        self.on_speech_start = on_speech_start
        self.on_speech_end = on_speech_end
        self._model = None
        self._model_failed = False
        self._session: _VADSession | None = None
        self._silence_needed = 1
        self._min_speech = 1
        self._pad_frames = 0
        self._max_frames = 1

    # --- модель (ленивая загрузка) ---
    def load_model(self):
        if self._model is not None or self._model_failed:
            return self._model
        try:
            from silero_vad import load_silero_vad
            self._model = load_silero_vad(sampling_rate=self.sample_rate)
            _log.info("Silero VAD загружен")
        except Exception as e:
            self._model_failed = True
            _log.warning("Silero VAD недоступен: %r", e)
        return self._model

    def warmup(self) -> bool:
        """
        Предзагрузка VAD + один прогон на тишине: к первому «Фитц» модель
        уже в памяти и граф прогрет (убирает ~5 с холодного старта).
        """
        model = self.load_model()
        if model is None:
            return False
        try:
            import numpy as np
            import torch
            with torch.no_grad():
                model(torch.from_numpy(np.zeros(VAD_FRAME, dtype=np.float32)), self.sample_rate)
            self.reset()
            _log.info("Silero VAD прогрет")
            return True
        except Exception as e:
            _log.warning("VAD warmup упал: %r", e)
            return False

    def reset(self) -> None:
        if self._model is not None and hasattr(self._model, "reset_states"):
            try:
                self._model.reset_states()
            except Exception:
                _log.debug("silero reset_states пропущен")

    def prob(self, frame) -> float:
        """Вероятность речи в кадре (0..1). Кадр — int16 PCM на 512 сэмплов."""
        if self._prob_fn is not None:
            return float(self._prob_fn(frame) or 0.0)
        import numpy as np
        import torch
        model = self.load_model()
        if model is None:
            return 0.0
        samples = np.frombuffer(_as_bytes(frame), dtype=np.int16).astype(np.float32) / 32768.0
        with torch.no_grad():
            result = model(torch.from_numpy(samples), self.sample_rate)
        return float(result)

    @property
    def frame_ms(self) -> float:
        return 1000.0 * VAD_FRAME / self.sample_rate

    # --- инкрементальная запись ---
    def begin(self, path=None, min_speech_ms: int | None = None,
              max_seconds: float | None = None,
              write_wav: bool = True) -> "SileroVADRecorder":
        """
        Начинает сессию записи. Кадры подаются через feed_frame().
        write_wav=False — файл не нужен (потоковый STT работает по массиву).
        """
        min_speech_ms = self.min_speech_ms if min_speech_ms is None else min_speech_ms
        max_seconds = self.max_seconds if max_seconds is None else max_seconds
        self._silence_needed = max(1, int(round(self.silence_ms / self.frame_ms)))
        self._min_speech = max(1, int(round(min_speech_ms / self.frame_ms)))
        self._pad_frames = max(0, int(round(self.speech_pad_ms / self.frame_ms)))
        self._max_frames = max(1, int(max_seconds * 1000 / self.frame_ms))
        self._session = _VADSession(path=path, write_wav=write_wav)
        self.reset()
        return self

    def _emit_frame(self, frame) -> None:
        """Отдаёт кадр подписчику (потоковое распознавание) — не роняя запись."""
        callback = self.on_frame
        if callback is None:
            return
        try:
            callback(frame)
        except Exception as e:
            _log.warning("on_frame упал: %r", e)

    def _notify_speech_start(self) -> None:
        callback = self.on_speech_start
        if callback is None:
            return
        try:
            callback()
        except Exception as e:
            _log.warning("on_speech_start упал: %r", e)

    def _notify_speech_end(self) -> None:
        callback = self.on_speech_end
        if callback is None:
            return
        try:
            callback()
        except Exception as e:
            _log.warning("on_speech_end упал: %r", e)

    def feed_frame(self, frame):
        """
        None  — речь ещё идёт, пишем дальше;
        ""    — запись закончена, речи не было;
        str   — запись закончена, это путь к WAV.
        """
        session = self._session
        if session is None:
            raise RuntimeError("feed_frame() без begin()")
        session.frames += 1
        if session.frames > self._max_frames:
            return self._finish()

        prob = self.prob(frame)
        if prob >= self.threshold:
            if not session.started:
                session.started = True
                session.collected.extend(session.pre_roll)
                for pre in session.pre_roll:
                    self._emit_frame(pre)
                session.pre_roll = []
                self._notify_speech_start()
            session.silence_run = 0
            session.speech_frames += 1
        elif session.started:
            if session.silence_run == 0:
                # Человек замолчал: пока идёт отсчёт тишины, STT может уже работать.
                self._notify_speech_end()
            session.silence_run += 1
        else:
            session.pre_roll.append(frame)
            if len(session.pre_roll) > self._pad_frames:
                session.pre_roll.pop(0)
            return None

        session.collected.append(frame)
        # В потоковое распознавание отдаём только речь (без хвостовой тишины),
        # чтобы финальный результат не пришлось потом пересчитывать.
        if session.silence_run == 0:
            self._emit_frame(frame)
        if (session.silence_run >= self._silence_needed
                and session.speech_frames >= self._min_speech):
            return self._finish()
        return None

    def finish(self) -> str:
        """Завершает запись вручную (источник кадров кончился)."""
        return self._finish()

    def _finish(self) -> str:
        session, self._session = self._session, None
        if session is None:
            return ""
        if not session.started or session.speech_frames < self._min_speech:
            return ""
        if not session.write_wav:
            # Речь была, но файл не нужен: потоковый STT уже получил массив.
            return "✓"
        return _write_wav(session.collected, session.path, self.sample_rate)

    # --- самостоятельная запись ---
    def record(self, frame_source=None, path=None, prob_fn=None,
               min_speech_ms: int | None = None,
               max_seconds: float | None = None,
               write_wav: bool = True) -> str:
        """
        Читает кадры до тишины после речи. Возвращает путь к WAV (или "✓" при
        write_wav=False) либо "" если речи не было.
        frame_source/prob_fn можно подменить (используется в тестах).
        """
        if prob_fn is not None:
            old_prob_fn, self._prob_fn = self._prob_fn, prob_fn
        else:
            old_prob_fn = None
        if frame_source is None:
            source = mic_frames(self.sample_rate, VAD_FRAME)
        elif callable(frame_source):
            source = frame_source()
        else:
            source = frame_source

        self.begin(path=path, min_speech_ms=min_speech_ms, max_seconds=max_seconds,
                   write_wav=write_wav)
        try:
            for frame in source:
                result = self.feed_frame(frame)
                if result is not None:
                    return result
            return self.finish()
        finally:
            if prob_fn is not None:
                self._prob_fn = old_prob_fn


def record_until_silence(path=None, *, threshold: float = 0.5, silence_ms: int = 700,
                         max_seconds: float = 10.0, min_speech_ms: int = 200,
                         transcribe_fn=None, asr_fn=None, stream_stt: bool = False,
                         frame_source=None, prob_fn=None,
                         recorder=None) -> str:
    """
    Записывает команду до тишины (Silero VAD).

    Возвращает:
      * текст — если задан asr_fn (распознавание по массиву, stream_stt=True
        запускает его ПАРАЛЛЕЛЬНО с записью) или transcribe_fn (STT по пути);
      * путь к WAV — если распознавание не подключено;
      * "" — речи не было.
    """
    rec = recorder or SileroVADRecorder(threshold=threshold, silence_ms=silence_ms,
                                        max_seconds=max_seconds,
                                        min_speech_ms=min_speech_ms)
    streamer = StreamingSTT(asr_fn, sample_rate=rec.sample_rate) \
        if (asr_fn is not None and stream_stt) else None
    old_on_frame = rec.on_frame
    old_on_end = rec.on_speech_end
    if streamer is not None:
        rec.on_frame = streamer.push            # кадры уходят в STT ещё при записи
        rec.on_speech_end = streamer.force      # финальный проход — в окне тишины
    try:
        wav_path = rec.record(frame_source=frame_source, path=path, prob_fn=prob_fn,
                              min_speech_ms=min_speech_ms,
                              write_wav=(streamer is None))
    finally:
        rec.on_frame = old_on_frame
        rec.on_speech_end = old_on_end

    if streamer is not None:
        return streamer.finalize()
    if not wav_path:
        return ""
    if transcribe_fn is not None:
        try:
            return transcribe_fn(wav_path) or ""
        except Exception as e:
            _log.warning("STT не сработал: %r", e)
            return ""
    return wav_path


class StreamingSTT:
    """
    Потоковое распознавание: пока команда ещё пишется, модель уже работает.

    Кадры складываются в буфер; раз в chunk_seconds фоновый поток распознаёт
    накопленное. К моменту тишины последний результат обычно покрывает всю
    запись — тогда финальный проход не нужен вовсе, и задержка после
    «пользователь замолчал» почти исчезает.

    asr_fn(audio_float32_mono) -> str — распознаватель, принимающий массив
    (GigaAM через onnx-asr умеет это напрямую, без записи WAV).
    """

    def __init__(self, asr_fn, sample_rate: int = SAMPLE_RATE,
                 chunk_seconds: float = 4.0, on_partial=None):
        self._asr_fn = asr_fn
        self.sample_rate = sample_rate
        self.chunk_samples = max(1, int(chunk_seconds * sample_rate))
        self.on_partial = on_partial
        self._audio: list = []
        self._samples = 0
        self._covered = 0          # сколько сэмплов покрывает последний результат
        self._partial = ""
        self._worker = None
        self._pending_force = False
        self._lock = threading.Lock()
        self.calls = 0             # сколько раз реально дёрнули модель (для тестов)

    # --- запись ---
    def push(self, frame) -> None:
        """Добавляет кадр (int16 PCM). При накоплении чанка — старт распознавания."""
        import numpy as np
        chunk = np.frombuffer(_as_bytes(frame), dtype=np.int16).astype(np.float32) / 32768.0
        with self._lock:
            self._audio.append(chunk)
            self._samples += len(chunk)
            need_run = (self._worker is None
                        and self._samples - self._covered >= self.chunk_samples)
        if need_run:
            self._start_worker()

    def _snapshot(self):
        with self._lock:
            if not self._audio:
                return None, self._samples
            import numpy as np
            return np.concatenate(self._audio), self._samples

    def _start_worker(self) -> None:
        audio, count = self._snapshot()
        if audio is None or len(audio) == 0:
            return
        with self._lock:
            if self._worker is not None:
                return
            self._worker = threading.Thread(target=self._run, args=(audio, count),
                                            name="stream-stt", daemon=True)
            self._worker.start()

    def force(self) -> None:
        """
        Запускает распознавание немедленно (конец речи), не дожидаясь чанка:
        проход выполняется, пока ещё идёт отсчёт тишины перед завершением записи.
        Если проход уже идёт, финальный запускается сразу после него —
        иначе самое важное распознавание ждало бы конца чанка.
        """
        with self._lock:
            if self._worker is not None:
                self._pending_force = True
                return
        self._start_worker()

    def _run(self, audio, count) -> None:
        try:
            text = self._asr_fn(audio) or ""
        except Exception as e:
            _log.warning("потоковое распознавание упало: %r", e)
            text = ""
        self.calls += 1
        text = text.strip() if isinstance(text, str) else ""
        with self._lock:
            if count >= self._covered:
                # Покрытие фиксируем даже при пустом результате: «ничего не
                # распознано» — это тоже результат, повторять проход незачем.
                self._covered = count
                if text:
                    self._partial = text
            self._worker = None
            pending = self._pending_force
            self._pending_force = False
        if text and self.on_partial is not None:
            try:
                self.on_partial(text)
            except Exception as e:
                _log.warning("on_partial упал: %r", e)
        if pending:
            # Отложенный финальный проход по всей записи (конец речи).
            self._start_worker()

    # --- финал ---
    def finalize(self, timeout: float = 5.0) -> str:
        """Дожидается фонового распознавания и при необходимости дораспознаёт хвост."""
        worker = self._worker
        if worker is not None:
            worker.join(timeout=timeout)
        audio, count = self._snapshot()
        if audio is None or len(audio) == 0:
            return ""
        with self._lock:
            covered, partial = self._covered, self._partial
        if covered >= count:
            # Проход уже покрыл всю запись — второй раз модель не гоняем.
            _log.info("потоковый STT: результат готов без финального прохода (%d сэмплов)", count)
            return partial
        try:
            self.calls += 1
            return (self._asr_fn(audio) or "").strip()
        except Exception as e:
            _log.warning("финальное распознавание упало: %r", e)
            return partial


# ----------------------------------------------------------------------
# Три режима: ожидание имени → диалог → озвучка
# ----------------------------------------------------------------------
class VoiceMode(str, Enum):
    WAITING = "waiting"     # режим 1: слушаем «Фитц» / «Атлас»
    DIALOG = "dialog"       # режим 2: пишем команду до тишины и отдаём в API
    SPEAKING = "speaking"   # режим 3: потоковая озвучка ответа


class VoiceDialogLoop:
    """
    Фоновый цикл голосового диалога на ОДНОМ открытом потоке микрофона:

        WAITING  → кадры уходят в wake_engine.feed();
        DIALOG   → recorder пишет фразу до тишины (или внешний record_fn) → STT;
        SPEAKING → think_fn(текст) → потоковый TTS;
        после озвучки — снова WAITING, микрофон не закрывается.
    """

    def __init__(self, wake_engine, *, frame_source=None, recorder=None,
                 stt_fn=None, record_fn=None, think_fn=None, speak_fn=None,
                 asr_fn=None, stream_stt: bool = True, on_speech_start=None,
                 on_state=None, on_text=None, on_reply_start=None,
                 on_reply=None, on_reply_end=None,
                 is_speaking=None, stop_speaking=None, barge_probe=None,
                 barge_frames: int = 6, barge_level: float = 0.6,
                 on_barge_in=None, sample_rate: int = SAMPLE_RATE):
        self.wake_engine = wake_engine
        self.sample_rate = sample_rate
        self.recorder = recorder
        self._frame_source = frame_source
        self._stt_fn = stt_fn
        self._record_fn = record_fn
        self._think_fn = think_fn
        self._speak_fn = speak_fn
        # Потоковое распознавание: asr_fn принимает массив float32 и работает
        # параллельно с записью (GigaAM умеет это без WAV).
        self._asr_fn = asr_fn
        self.stream_stt = stream_stt
        self.on_speech_start = on_speech_start
        self.on_state = on_state
        self.on_text = on_text
        # Текст ответа для чата: on_reply(sentence) — на каждое предложение,
        # on_reply_start/on_reply_end — рамки одного пузыря сообщения.
        self.on_reply_start = on_reply_start
        self.on_reply = on_reply
        self.on_reply_end = on_reply_end
        # Barge-in: пока Фитц говорит, микрофон продолжает слушать.
        self._is_speaking = is_speaking          # () -> bool: играет ли сейчас TTS
        self._stop_speaking = stop_speaking      # (): прервать озвучку
        self._barge_probe = barge_probe          # (frame) -> bool: речь пользователя
        self.barge_frames = max(1, int(barge_frames))
        self.barge_level = barge_level
        self.on_barge_in = on_barge_in
        self._barge_run = 0
        self.state = VoiceMode.WAITING
        self.cycles = 0
        self._reply_cancel = threading.Event()
        self._stop = threading.Event()

    # --- управление ---
    def stop(self) -> None:
        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def _set_state(self, state: VoiceMode) -> None:
        self.state = state
        _log.info("голосовой режим: %s", state.value)
        if self.on_state is not None:
            try:
                self.on_state(state)
            except Exception as e:
                _log.warning("on_state упал: %r", e)

    def _frames(self):
        if self._frame_source is None:
            return mic_frames(self.sample_rate, VAD_FRAME)
        return self._frame_source() if callable(self._frame_source) else self._frame_source

    def _next_frame(self, iterator):
        while not self._stop.is_set():
            try:
                return next(iterator)
            except StopIteration:
                return None
        return None

    def _wake_hit(self, frame) -> bool:
        engine = self.wake_engine
        if engine is None:
            return True  # без детектора режим работает как обычный диктофон
        try:
            if engine.feed(frame):
                if hasattr(engine, "reset"):
                    engine.reset()
                return True
        except Exception as e:
            _log.warning("wake-движок упал: %r", e)
        return False

    def _collect_command(self, iterator, first_frame) -> str:
        """Режим 2: пишем фразу до тишины и возвращаем текст (STT)."""
        if self._record_fn is not None:
            try:
                result = self._record_fn()
            except Exception as e:
                _log.warning("record_fn упал: %r", e)
                return ""
            if isinstance(result, (list, tuple)):
                return " ".join(str(x) for x in result).strip()
            return (result or "").strip()

        if self.recorder is None:
            return ""

        # Потоковое распознавание: модель работает, пока мы ещё пишем команду.
        streamer = None
        if self._asr_fn is not None and self.stream_stt:
            streamer = StreamingSTT(self._asr_fn, sample_rate=self.sample_rate,
                                    on_partial=self.on_partial_text)
        old_on_frame = self.recorder.on_frame
        old_on_start = self.recorder.on_speech_start
        old_on_end = self.recorder.on_speech_end
        if streamer is not None:
            self.recorder.on_frame = streamer.push
            self.recorder.on_speech_end = streamer.force   # финальный проход идёт в тишине
        self.recorder.on_speech_start = self._notify_speech_start
        try:
            self.recorder.begin(write_wav=(streamer is None))
            result = self.recorder.feed_frame(first_frame)
            while result is None:
                frame = self._next_frame(iterator)
                if frame is None:
                    result = self.recorder.finish()
                    break
                result = self.recorder.feed_frame(frame)
        finally:
            self.recorder.on_frame = old_on_frame
            self.recorder.on_speech_start = old_on_start
            self.recorder.on_speech_end = old_on_end

        if streamer is not None:
            return streamer.finalize()
        if not result:
            return ""
        if self._stt_fn is None:
            _log.warning("STT не подключён — команда не распознана (%s)", result)
            return ""
        try:
            return (self._stt_fn(result) or "").strip()
        except Exception as e:
            _log.warning("STT упал: %r", e)
            return ""

    # --- уведомления (только из потока цикла) ---
    def _notify_speech_start(self) -> None:
        self._notify(self.on_speech_start)

    def on_partial_text(self, text: str) -> None:
        """Промежуточный результат распознавания (можно показать в UI)."""
        _log.info("потоковый STT (частично): %r", (text or "")[:80])

    @staticmethod
    def _notify(callback, *args) -> None:
        if callback is None:
            return
        try:
            callback(*args)
        except Exception as e:
            _log.warning("callback упал: %r", e)

    def _speak_reply(self, user_text: str, cancel: threading.Event = None) -> None:
        """Озвучивает ответ и параллельно отдаёт тот же текст в чат (on_reply)."""
        if self._think_fn is None:
            return
        cancel = cancel or self._stop
        try:
            reply = self._think_fn(user_text)
        except Exception as e:
            _log.warning("think_fn упал: %r", e)
            return
        if not reply:
            return

        self._notify(self.on_reply_start)
        try:
            if self._speak_fn is not None:
                speak_streaming(reply, speak_fn=self._speak_fn,
                                cancel_event=cancel, on_spoken=self.on_reply)
            elif isinstance(reply, str):
                # Голоса нет — текст всё равно должен попасть в чат.
                for sentence in split_sentences(reply):
                    if cancel.is_set():
                        break
                    self._notify(self.on_reply, sentence)
            else:
                for chunk in reply:
                    if cancel.is_set():
                        break
                    self._notify(self.on_reply, chunk)
        finally:
            self._notify(self.on_reply_end)

    # --- Barge-in: пользователь заговорил, пока Фитц говорит ---
    def _check_barge_in(self, frame, cancel: threading.Event) -> bool:
        """True, если пользователь перебил озвучку."""
        if self._barge_probe is None or self._stop_speaking is None:
            return False
        speaking = False
        if self._is_speaking is not None:
            try:
                speaking = bool(self._is_speaking())
            except Exception:
                speaking = False
        if not speaking:
            self._barge_run = 0
            return False
        try:
            speech = bool(self._barge_probe(frame))
        except Exception as e:
            _log.warning("barge_probe упал: %r", e)
            speech = False
        self._barge_run = self._barge_run + 1 if speech else 0
        if self._barge_run < self.barge_frames:
            return False

        # Сначала перестаём подавать новые фразы, потом глушим звук и чистим очередь.
        cancel.set()
        self._barge_run = 0
        _log.info("barge-in: пользователь заговорил — прерываю озвучку")
        self._notify(self._stop_speaking)
        self._notify(self.on_barge_in)
        return True

    def _speak_with_barge_in(self, iterator, text):
        """
        Озвучивает ответ в отдельном потоке, а сама продолжает читать микрофон.
        Возвращает кадр, на котором пользователь перебил, иначе None.
        """
        cancel = threading.Event()
        self._reply_cancel = cancel
        speaker = threading.Thread(target=self._speak_reply, args=(text, cancel),
                                   name="voice-reply", daemon=True)
        speaker.start()
        try:
            while speaker.is_alive() and not self._stop.is_set():
                frame = self._next_frame(iterator)
                if frame is None:
                    return None
                if self._check_barge_in(frame, cancel):
                    return frame
            return None
        finally:
            speaker.join(timeout=1.5)

    def _run_cycle(self, iterator, frame):
        """
        Одна команда: ДИАЛОГ → ОЗВУЧКА.
        Возвращает (выполнена ли команда, кадр barge-in или None).
        """
        self._set_state(VoiceMode.DIALOG)
        text = self._collect_command(iterator, frame)
        if not text:
            self._set_state(VoiceMode.WAITING)
            return False, None
        self._notify(self.on_text, text)

        self._set_state(VoiceMode.SPEAKING)
        barge_frame = self._speak_with_barge_in(iterator, text)
        self._set_state(VoiceMode.WAITING)
        return True, barge_frame

    def run(self, max_cycles: int | None = None) -> int:
        """Крутит режимы до остановки (stop()) или до max_cycles диалогов."""
        if self._record_fn is None and self.recorder is None:
            # Иначе цикл будет вечно дёргать wake-движок и не сможет записать ни одной команды.
            _log.error("голосовой режим: не задан recorder/record_fn — команды записать нечем")
            return 0
        self._stop.clear()
        iterator = iter(self._frames())
        done = 0
        pending = None          # кадр, на котором пользователь перебил озвучку
        self._set_state(VoiceMode.WAITING)

        while not self._stop.is_set():
            if pending is not None:
                frame, pending = pending, None
            else:
                frame = self._next_frame(iterator)
                if frame is None:
                    break
                # Режим 1: ждём имя (если пользователь не перебивает озвучку)
                if not self._check_barge_in(frame, self._reply_cancel):
                    while not self._wake_hit(frame):
                        frame = self._next_frame(iterator)
                        if frame is None:
                            break
                if frame is None or self._stop.is_set():
                    break

            executed, pending = self._run_cycle(iterator, frame)
            if executed:
                done += 1
                self.cycles = done
                if max_cycles is not None and done >= max_cycles:
                    break

        self._stop.set()
        return done
