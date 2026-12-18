"""Локальное распознавание PCM16 квантизованной GigaAM v3 CTC."""

from array import array
from concurrent.futures import CancelledError, Future
from math import isfinite
from pathlib import Path
import re
import sys
from threading import Event, Thread
import time


RATE = 16000
FRAME_BYTES = 2
CHUNK_SAMPLES = 20 * RATE
CUT_SEARCH_SAMPLES = 2 * RATE
CUT_WINDOW_SAMPLES = RATE // 50
OVERLAP_SAMPLES = RATE * 240 // 1000
QUIET_RMS = 128
MIN_INFERENCE_SAMPLES = RATE // 10
GAIN_WINDOW_SAMPLES = RATE // 10  # 100 мс
QUIET_RMS_LIMIT = 120  # Среднеквадратичная амплитуда PCM16
QUIET_RMS_TARGET = 600  # Целевая амплитуда очень тихой речи
QUIET_GAIN_MAX = 8  # Максимальный множитель
FOLLOWUP_SHORT_SAMPLES = 3 * RATE  # Максимальная длительность короткого продолжения
FOLLOWUP_LETTER_MIN_LOGPROB = -0.8  # Нижняя оценка единственной буквы
FAST_SPEECH_SAMPLES = 5 * RATE  # Предел одной короткой реплики для оценки уверенности
FAST_TOKEN_LOGPROB = -0.35  # Нижняя оценка токена в короткой фразе
FAST_SENTENCE_LOGPROB = -0.08  # Средняя оценка связной фразы с неуверенным токеном
FAST_RETRY_GAIN = 3  # Повторный множитель для слабой записи без насыщения
LONG_CANDIDATE_SAMPLES = 7 * RATE  # Предел одного расширенного прохода CTC
LONG_TOKEN_LOGPROB = -0.70  # Нижняя оценка токена при двух совпавших длинных расшифровках
LONG_SENTENCE_LOGPROB = -0.06  # Средняя оценка длинной связной фразы
LONG_SENTENCE_WORDS = 6  # Минимум слов из трёх и более букв
LONG_STABILITY_GAIN = 1.3  # Умеренное изменение уровня для проверки устойчивости
LONG_STABILITY_ATTENUATION = .8  # Множитель для записи с высоким пиком
STREAM_PREPARE_MIN_BYTES = RATE * FRAME_BYTES // 2
STREAM_PREPARE_PAUSE_BYTES = RATE * FRAME_BYTES * 180 // 1000
PREPARE_WAIT_SECONDS = 2  # Максимальное дополнительное ожидание локальной сверки после облака
ISOLATED_TAIL_PAUSE_BYTES = RATE * FRAME_BYTES // 2
ISOLATED_TAIL_MAX_BYTES = RATE * FRAME_BYTES * 20 // 1000
ISOLATED_TAIL_END_BYTES = RATE * FRAME_BYTES * 80 // 1000


class PreparationJob:
    """Один снимок PCM и один локальный проход под уже занятым замком модели."""

    def __init__(self, pcm, recognize, lock, purpose="candidate"):
        self.pcm = pcm
        self.future = Future()
        self.cancelled = Event()
        self.started = time.monotonic()
        self.finished = None
        self.verification = None
        self.purpose = purpose

        def remember(verification):
            self.verification = verification

        def run():
            try:
                if self.future.set_running_or_notify_cancel():
                    try:
                        result = recognize(self.pcm, self.cancelled.is_set, remember)
                    except Exception as error:
                        self.future.set_exception(error)
                    else:
                        self.future.set_result(result)
            finally:
                self.finished = time.monotonic()
                lock.release()

        Thread(target=run, daemon=True).start()

    def cancel(self):
        self.cancelled.set()
        self.future.cancel()

    def result(self, wait, timeout=None):
        if not wait and not self.future.done():
            return None
        try:
            return self.future.result(timeout=timeout)
        except (CancelledError, OSError, RuntimeError, ValueError):
            return None

    def elapsed_ms(self):
        return round(((self.finished or time.monotonic()) - self.started) * 1000)


class PreparedSpeech:
    """Предварительные проходы короткой и при необходимости длинной реплики до окончания HTTP."""

    def __init__(self, recognize, max_samples=FAST_SPEECH_SAMPLES, *, submit=None, wav_from_pcm=None):
        self.recognize = recognize
        self.submit = submit
        self.wav_from_pcm = wav_from_pcm
        self.max_bytes = max_samples * FRAME_BYTES
        self.size = 0
        self.silence = 0
        self.useful_bytes = 0
        self.attempted = False
        self.result = None
        self.prepared_size = 0
        self.job = None
        self.jobs = []
        self.used = False
        self.wait_ms = 0
        self.before_eof = True
        self.last_result = None
        self.full_result = None
        self.isolated_tail_start = None

    def preserve_isolated_tail(self, block, silence):
        if self.prepared_size <= FAST_SPEECH_SAMPLES * FRAME_BYTES or self.job is None:
            return False
        first = (len(block) - len(block.lstrip(b"\0"))) // FRAME_BYTES * FRAME_BYTES
        end = (len(block) - silence + FRAME_BYTES - 1) // FRAME_BYTES * FRAME_BYTES
        offset = self.size - len(block)
        start = self.isolated_tail_start
        if start is None:
            if self.silence + first < ISOLATED_TAIL_PAUSE_BYTES:
                return False
            start = offset + first
        if offset + end - start > ISOLATED_TAIL_MAX_BYTES:
            return False
        samples = array("h")
        samples.frombytes(block[first:end])
        if sys.byteorder != "little":
            samples.byteswap()
        if any(abs(value) > QUIET_RMS for value in samples):
            return False
        self.isolated_tail_start = start
        return True

    def feed(self, block, audio):
        self.size += len(block)
        silence = len(block) - len(block.rstrip(b"\0"))
        if silence != len(block):
            if self.attempted and not self.preserve_isolated_tail(block,silence):
                # После предположительного конца поступили новые отсчёты речи или шума.
                self.result = None
                self.isolated_tail_start = None
                if self.job is not None:
                    self.job.cancel()
                    self.job = None
            self.silence = 0
        self.silence += silence
        useful = (self.size - self.silence + FRAME_BYTES - 1) // FRAME_BYTES * FRAME_BYTES
        self.useful_bytes = useful
        if (self.attempted and self.result is None and self.job is None and
                self.max_bytes > FAST_SPEECH_SAMPLES * FRAME_BYTES and
                self.prepared_size <= FAST_SPEECH_SAMPLES * FRAME_BYTES < useful + STREAM_PREPARE_PAUSE_BYTES):
            # Внутренняя пауза короткого участка не мешает одному проходу длинной фразы.
            self.attempted = False
        prepared_size = min(self.size, self.max_bytes)
        if prepared_size > FAST_SPEECH_SAMPLES * FRAME_BYTES:
            # Длинный CTC получает одинаковый хвост при любом размере HTTP-блока.
            prepared_size = min(prepared_size, max(FAST_SPEECH_SAMPLES * FRAME_BYTES,
                                                  useful + STREAM_PREPARE_PAUSE_BYTES))
        if (self.attempted or useful < STREAM_PREPARE_MIN_BYTES or
                prepared_size - useful < STREAM_PREPARE_PAUSE_BYTES):
            return
        if self.submit is None:
            self.result = self.recognize(audio[:prepared_size])
        else:
            job = self.submit(audio, prepared_size)
            if job is None:
                return
            self.job = job
            self.jobs.append(job)
            self.before_eof = True
        self.attempted = True
        self.prepared_size = prepared_size

    def start_final(self, audio):
        if self.submit is None or self.job is not None or not audio or len(audio) > self.max_bytes:
            return
        job = self.submit(audio, len(audio))
        if job is not None:
            self.job = job
            self.jobs.append(job)
            self.prepared_size = len(audio)
            self.before_eof = False

    def finish(self, *, wait=False, corroborate=False, timeout=None):
        result = self.result
        if self.job is not None:
            started = time.monotonic()
            result = self.job.result(wait, timeout)
            if wait:
                self.wait_ms += round((time.monotonic() - started) * 1000)
        self.last_result = result
        if self.isolated_tail_start is not None:
            # После отдельного краткого шума префикс сам по себе годится только для сверки полного ответа облака.
            if corroborate and result is not None and result[0] and self.silence >= ISOLATED_TAIL_END_BYTES:
                self.used = self.before_eof
                return result[0], False, True
            return None
        if result is not None and (self.size == self.prepared_size or
                                  (result[0] and (result[1] or corroborate))):
            self.used = self.before_eof
            return result
        # Нулевой хвост не добавляет слов. Слабый результат и пустой текст проверяются по всей записи.
        return None

    def cancel(self):
        for job in self.jobs:
            if not job.future.done():
                job.cancel()

    def pending(self):
        return self.job is not None and not self.job.future.done()

    def elapsed_ms(self):
        return sum(job.elapsed_ms() for job in self.jobs)

    def job_metrics(self):
        return [{"bytes": len(job.pcm), "ms": job.elapsed_ms(), "purpose": job.purpose, "cancelled": job.cancelled.is_set(),
                 "done": job.future.done()} for job in self.jobs]


def quiet_cut(pcm):
    """Граница фрагмента попадает в самое тихое окно последних двух секунд."""
    tail_begin = CHUNK_SAMPLES - CUT_SEARCH_SAMPLES
    tail = array("h")
    tail.frombytes(memoryview(pcm)[tail_begin * FRAME_BYTES:CHUNK_SAMPLES * FRAME_BYTES])
    if sys.byteorder != "little":
        tail.byteswap()
    lowest = float("inf")
    cut = CHUNK_SAMPLES
    for offset in range(len(tail) - CUT_WINDOW_SAMPLES, -1, -CUT_WINDOW_SAMPLES):
        power = sum(value * value for value in tail[offset:offset + CUT_WINDOW_SAMPLES])
        if power < lowest:
            lowest = power
            cut = tail_begin + offset + CUT_WINDOW_SAMPLES // 2
    return cut, lowest > QUIET_RMS * QUIET_RMS * CUT_WINDOW_SAMPLES


class GigaAmStream:
    """Один голосовой запрос с буфером до 20 секунд и отдельным хвостом."""

    def __init__(self, recognize):
        self._recognize = recognize
        self._pcm = bytearray()
        self._prior = []
        self._overlap = False
        self._closed = False

    def _decode(self, pcm):
        following = re.findall(r"[а-яёa-z0-9]+", self._recognize(pcm).casefold())
        duplicate = 0
        if self._overlap:
            for count in range(min(2, len(self._prior), len(following)), 0, -1):
                if self._prior[-count:] == following[:count]:
                    duplicate = count
                    break
        self._prior = following
        return " ".join(following[duplicate:])

    def feed(self, pcm):
        if self._closed:
            raise ValueError("Поток распознавания завершён")
        data = memoryview(pcm).cast("B")
        if len(data) % FRAME_BYTES:
            raise ValueError("Неполный отсчёт PCM16")
        results = []
        while data:
            size = min(len(data), CHUNK_SAMPLES * FRAME_BYTES - len(self._pcm))
            self._pcm.extend(data[:size])
            data = data[size:]
            if data:
                cut, overlap = quiet_cut(self._pcm)
                results.append(self._decode(bytes(memoryview(self._pcm)[:cut * FRAME_BYTES])))
                begin = cut - OVERLAP_SAMPLES if overlap else cut
                del self._pcm[:begin * FRAME_BYTES]
                self._overlap = overlap
        return " ".join(filter(None, results))

    def finish(self):
        if self._closed:
            return ""
        self._closed = True
        result = self._decode(bytes(self._pcm)) if self._pcm else ""
        self._pcm.clear()
        return result


class GigaAm:
    """Модель из локального каталога ONNX с config.json и словарём CTC."""

    def __init__(self, model_path, threads=2):
        if type(threads) is not int or threads < 1:
            raise ValueError("Число потоков GigaAM должно быть положительным целым")
        path = Path(model_path).resolve()
        for name in ("config.json", "v3_ctc.int8.onnx", "v3_vocab.txt"):
            if not (path / name).is_file():
                raise ValueError(f"В каталоге GigaAM отсутствует {name}")

        import numpy as np
        import onnx_asr
        import onnxruntime

        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        self._model = onnx_asr.load_model("gigaam-v3-ctc", path=path, quantization="int8",
                                          providers=["CPUExecutionProvider"], sess_options=options)
        self._np = np

    def _audio(self, pcm):
        samples = self._np.frombuffer(pcm, dtype="<i2").astype(self._np.float32)
        if not samples.any():
            return None
        if len(samples) < MIN_INFERENCE_SAMPLES:
            samples = self._np.pad(samples, (0, MIN_INFERENCE_SAMPLES - len(samples)))
        # Умеренное усиление действует только на очень тихие участки целиком.
        tail = (-samples.size) % GAIN_WINDOW_SAMPLES
        padded = self._np.pad(samples, (0, tail)) if tail else samples
        windows = padded.reshape(-1, GAIN_WINDOW_SAMPLES)
        rms = self._np.sqrt(self._np.mean(windows ** 2, axis=1))
        speech_rms = self._np.quantile(rms, .75)
        if 0 < speech_rms < QUIET_RMS_LIMIT:
            peak = self._np.max(self._np.abs(samples))
            samples *= min(QUIET_GAIN_MAX, QUIET_RMS_TARGET / speech_rms, 32768 / peak)
        return samples / 32768

    def _recognize_chunk(self, pcm, *, followup=False):
        audio = self._audio(pcm)
        if audio is None:
            return ""
        try:
            if followup and audio.size <= FOLLOWUP_SHORT_SAMPLES:
                result = self._model.with_timestamps().recognize(audio, sample_rate=RATE)
                # Слабая одиночная буква в коротком продолжении бывает остатком бытового шума.
                if (re.fullmatch(r"[а-яё]", result.text.casefold().strip()) and result.logprobs and
                        max(result.logprobs) < FOLLOWUP_LETTER_MIN_LOGPROB):
                    return ""
                return result.text
            return self._model.recognize(audio, sample_rate=RATE)
        except Exception as error:
            raise RuntimeError("Ошибка распознавания GigaAM") from error

    def _candidate(self, audio, *, long=False, evidence=None):
        try:
            result = self._model.with_timestamps().recognize(audio, sample_rate=RATE)
        except Exception as error:
            raise RuntimeError("Ошибка распознавания GigaAM") from error
        words = re.findall(r"[а-яёa-z0-9]+", result.text.casefold())
        if (len(words) == 1 and re.fullmatch(r"[а-яё]", words[0]) and len(result.logprobs) > 0 and
                max(result.logprobs) < FOLLOWUP_LETTER_MIN_LOGPROB):
            return "", False
        if long:
            eligible = (len(result.logprobs) > 0 and sum(len(word) >= 3 for word in words) >= LONG_SENTENCE_WORDS and
                        sum(result.logprobs) / len(result.logprobs) >= LONG_SENTENCE_LOGPROB)
            confident = eligible and min(result.logprobs) >= LONG_TOKEN_LOGPROB
            if (eligible and evidence is not None and isinstance(result.tokens, (tuple, list)) and
                    len(result.tokens) == len(result.logprobs) and all(isfinite(value) for value in result.logprobs)):
                evidence.append((tuple(result.tokens), tuple(result.logprobs)))
        else:
            confident = len(words) >= 2 and len(result.logprobs) > 0 and min(result.logprobs) >= FAST_TOKEN_LOGPROB
            # Один неуверенный токен в связной фразе не задерживает её на второй модели.
            if not confident and len(result.logprobs) and sum(len(word) >= 3 for word in words) >= 4:
                confident = sum(result.logprobs) / len(result.logprobs) >= FAST_SENTENCE_LOGPROB
        return " ".join(words), confident

    @staticmethod
    def _confirmed_long(text, confident, evidence, alternate, alternate_confident, alternate_evidence):
        if not text or text != alternate:
            return False
        if confident and alternate_confident:
            return True
        if not evidence or not alternate_evidence:
            return False
        tokens, scores = evidence[0]
        other_tokens, other_scores = alternate_evidence[0]
        # Каждый одинаковый токен подтвержден прежним порогом хотя бы в одном проходе с допустимой средней оценкой.
        return tokens == other_tokens and all(max(left, right) >= LONG_TOKEN_LOGPROB
                                             for left, right in zip(scores, other_scores))

    def recognize_candidate(self, pcm, *, prepared=False, cancelled=None, remember=None):
        """Текст, уверенность и обязательность подтверждения облаком."""
        if len(pcm) > LONG_CANDIDATE_SAMPLES * FRAME_BYTES:
            return None, False, False
        audio = self._audio(pcm)
        if audio is None:
            return "", True, False
        if len(pcm) > FAST_SPEECH_SAMPLES * FRAME_BYTES:
            if prepared:
                # Умеренное ослабление предварительного длинного прохода устойчивее к тихой записи.
                audio = audio * LONG_STABILITY_ATTENUATION
                evidence = []
                text, confident = self._candidate(audio, long=True, evidence=evidence)
                if text and (confident or evidence) and remember is not None:
                    def verify(full_pcm=None, *, resumed=False):
                        if full_pcm is None:
                            return self._confirm_long(audio, text, confident, evidence)
                        # Нулевой хвост не добавляет речи, но меняет контекст CTC у конца фразы.
                        if (len(full_pcm) < len(pcm) or len(full_pcm) > LONG_CANDIDATE_SAMPLES * FRAME_BYTES or
                                not full_pcm.startswith(pcm)):
                            return text, False, True
                        if not resumed and any(memoryview(full_pcm)[len(pcm):]):
                            return text, False, True
                        # Префикс служит проверкой только результата полного нового прохода.
                        return self._confirm_resumed(self._audio(full_pcm), text, confident, evidence)
                    remember(verify)
                if not text and (cancelled is None or not cancelled()):
                    peak = self._np.max(self._np.abs(audio))
                    gain = min(FAST_RETRY_GAIN, .95 / peak) if peak > 0 else 0
                    if gain >= 2:
                        text, _ = self._candidate(audio * gain, long=True)
                return text, False, True
            return self._long_candidate(audio)
        text, confident = self._candidate(audio)
        if cancelled is not None and cancelled():
            return None, False, False
        if confident:
            return text, True, False

        # Слабая короткая реплика иногда даёт пустой результат даже после штатной нормализации.
        gain = min(FAST_RETRY_GAIN, 0.95 / self._np.max(self._np.abs(audio)))
        if gain >= 2:
            alternate, alternate_confident = self._candidate(audio * gain)
            if not text and alternate:
                # Новая расшифровка требует сверки с независимой моделью.
                return alternate, False, True
            if text == alternate and alternate_confident:
                return text, True, False
        return text, not text, False

    def _long_candidate(self, audio):
        evidence = []
        text, confident = self._candidate(audio, long=True, evidence=evidence)
        if text and (confident or evidence):
            return self._confirm_long(audio, text, confident, evidence)
        peak = self._np.max(self._np.abs(audio))
        if not text and peak > 0:
            gain = min(FAST_RETRY_GAIN, .95 / peak)
            if gain >= 2:
                alternate, _ = self._candidate(audio * gain, long=True)
                if alternate:
                    text = alternate
        # Неуверенный результат расширенного прохода требует независимой сверки.
        return text, False, True

    def _confirm_long(self, audio, text, confident, evidence):
        # У длинной фразы две уверенные расшифровки должны совпасть буквально.
        peak = self._np.max(self._np.abs(audio))
        gain = LONG_STABILITY_GAIN if peak * LONG_STABILITY_GAIN <= .95 else LONG_STABILITY_ATTENUATION
        alternate_evidence = []
        alternate, alternate_confident = self._candidate(audio * gain, long=True, evidence=alternate_evidence)
        confirmed = self._confirmed_long(text, confident, evidence, alternate, alternate_confident, alternate_evidence)
        return text, confirmed, not confirmed

    def _confirm_resumed(self, audio, prefix, prefix_confident, prefix_evidence):
        peak = self._np.max(self._np.abs(audio))
        gain = LONG_STABILITY_GAIN if peak * LONG_STABILITY_GAIN <= .95 else LONG_STABILITY_ATTENUATION
        evidence = []
        text, confident = self._candidate(audio * gain, long=True, evidence=evidence)
        if self._confirmed_long(prefix, prefix_confident, prefix_evidence, text, confident, evidence):
            return text, True, False
        if not confident:
            if text == prefix or evidence:
                # Второй полный проход проверяет слабые токены без повторения уже выполненного усиленного прохода.
                original_evidence = []
                original, original_confident = self._candidate(audio, long=True, evidence=original_evidence)
                if (self._confirmed_long(prefix, prefix_confident, prefix_evidence, original, original_confident, original_evidence) or
                        self._confirmed_long(text, confident, evidence, original, original_confident, original_evidence)):
                    return original, True, False
            return text, False, True
        # При изменившейся фразе проверяются две расшифровки полной записи.
        original_evidence = []
        original, original_confident = self._candidate(audio, long=True, evidence=original_evidence)
        confirmed = self._confirmed_long(text, confident, evidence, original, original_confident, original_evidence)
        return original, confirmed, not confirmed

    def recognize_pcm(self, pcm, *, followup=False):
        stream = self.stream(followup=followup)
        return " ".join(filter(None, (stream.feed(pcm), stream.finish())))

    def stream(self, *, followup=False):
        recognize = self._recognize_chunk
        if followup:
            return GigaAmStream(lambda pcm: recognize(pcm, followup=True))
        return GigaAmStream(recognize)
