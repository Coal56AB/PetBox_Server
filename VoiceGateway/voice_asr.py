"""Локальное распознавание PCM16 квантизованной GigaAM v3 CTC."""

from array import array
from pathlib import Path
import re
import sys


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

    def recognize_candidate(self, pcm):
        """Короткая уверенная реплика готова сразу, спорная ждёт сверки с облаком."""
        if len(pcm) > FAST_SPEECH_SAMPLES * FRAME_BYTES:
            return None, False
        audio = self._audio(pcm)
        if audio is None:
            return "", True
        try:
            result = self._model.with_timestamps().recognize(audio, sample_rate=RATE)
        except Exception as error:
            raise RuntimeError("Ошибка распознавания GigaAM") from error
        words = re.findall(r"[а-яёa-z0-9]+", result.text.casefold())
        if (len(words) == 1 and re.fullmatch(r"[а-яё]", words[0]) and len(result.logprobs) > 0 and
                max(result.logprobs) < FOLLOWUP_LETTER_MIN_LOGPROB):
            return "", True
        confident = len(words) >= 2 and len(result.logprobs) > 0 and min(result.logprobs) >= FAST_TOKEN_LOGPROB
        # Один неуверенный токен в связной фразе не задерживает её на второй модели.
        if not confident and len(result.logprobs) and sum(len(word) >= 3 for word in words) >= 4:
            confident = sum(result.logprobs) / len(result.logprobs) >= FAST_SENTENCE_LOGPROB
        return " ".join(words), not words or confident

    def recognize_pcm(self, pcm, *, followup=False):
        stream = self.stream(followup=followup)
        return " ".join(filter(None, (stream.feed(pcm), stream.finish())))

    def stream(self, *, followup=False):
        recognize = self._recognize_chunk
        if followup:
            return GigaAmStream(lambda pcm: recognize(pcm, followup=True))
        return GigaAmStream(recognize)
