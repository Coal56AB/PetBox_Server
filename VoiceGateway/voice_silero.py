"""Локальный Silero с голосом Евгения."""

from html import escape
import io
import re
import warnings
from threading import Lock
import wave

from voice_piper import MAX_SECONDS, RATE, resample
from voice_reply import AudioTooLong


SILERO_RATE = 24000
TIME = re.compile(r"\b([01]\d|2[0-3]):([0-5]\d)\b")
NUMBER = re.compile(r"[+-]?\d+(?:[.,]\d+)?%?")
FOCUS_WORD = re.compile(r"\b[А-Яа-яЁё]{4,}\b")


def normalize_numbers(text):
    # Silero пропускает цифры, поэтому числовые величины поступают в модель словами.
    from num2words import num2words

    def clock(match):
        hour, minute = map(int, match.groups())
        prefix = "ноль " if minute < 10 else ""
        return f"{num2words(hour, lang='ru')} {prefix}{num2words(minute, lang='ru')}"

    def number(match):
        token = match.group()
        value = token.rstrip("%").replace(",", ".")
        sign = "плюс " if value.startswith("+") else "минус " if value.startswith("-") else ""
        digits = value.lstrip("+-")
        if len(digits) > 15 or (digits.startswith("0") and len(digits) > 1 and "." not in digits):
            words = " ".join(num2words(int(digit), lang="ru") if digit.isdigit() else "точка" for digit in digits)
        else:
            words = num2words(digits, lang="ru")
        if token.endswith("%"):
            last = int(digits[-1])
            if "." in digits or 11 <= int(digits[-2:]) <= 14:
                words += " процента" if "." in digits else " процентов"
            elif last == 1:
                words += " процент"
            elif 2 <= last <= 4:
                words += " процента"
            else:
                words += " процентов"
        return sign + words

    return NUMBER.sub(number, TIME.sub(clock, text))


def synthesis_input(text, rate, temperament=1):
    # Обычный характер сохраняет исходную подачу, остальные используют интонацию модели.
    pitch = ""
    if temperament == 0:
        text = re.sub(r"!+", ".", text.replace("*", ""))
        pitch = ' pitch="-5%"'
    elif temperament == 2:
        # Умеренный фокус меняет интонацию без усиленной эмфазы и лишних пауз.
        text = text.replace("*", "")
        words = list(FOCUS_WORD.finditer(text))
        if words:
            word = words[-1]
            text = text[:word.start()] + "*" + word[0] + "*" + text[word.end():]
        pitch = ' pitch="+5%"'
    if rate == 1.0 and not pitch:
        return {"text": text}
    speech = {"ssml_text": f'<speak><prosody rate="{round(rate * 100)}%"{pitch}>{escape(text, quote=False)}</prosody></speak>'}
    if temperament == 2:
        speech["intensity"] = 2
    return speech


class SileroSynthesizer:
    def __init__(self, model, threads=1, rate=1.0):
        import numpy as np
        import torch

        if type(threads) is not int or threads not in (1, 2):
            raise ValueError("Для Silero допустимы один или два потока CPU")
        if type(rate) not in (int, float) or not 0.75 <= rate <= 1.5:
            raise ValueError("Темп Silero должен быть в диапазоне от 0.75 до 1.5")
        self.np = np
        self.torch = torch
        self.lock = Lock()
        self.rate = rate
        # Модель и словари ударений загружаются один раз из локального пакета.
        torch.set_num_threads(threads)
        self.model = torch.package.PackageImporter(str(model)).load_pickle("tts_models", "model")
        self.model.to(torch.device("cpu"))
        # Первый проход подготавливает модель до начала приёма голосовых запросов.
        self.synthesize("Привет! Как дела?")

    def stream_pcm(self, text, gender="male", *, temperament=1):
        if gender != "male":
            raise ValueError("Silero настроен на мужской голос")
        text = normalize_numbers(text)
        speech = synthesis_input(text, self.rate, temperament)
        with self.lock, self.torch.inference_mode():
            try:
                audio = self.model.apply_tts(**speech, speaker="eugene", sample_rate=SILERO_RATE)
            except (AssertionError, RuntimeError, ValueError):
                if temperament == 1:
                    raise
                warnings.warn("Silero: обычная интонация после ошибки экспериментальной разметки")
                audio = self.model.apply_tts(**synthesis_input(text, self.rate), speaker="eugene", sample_rate=SILERO_RATE)
            samples = audio.detach().cpu().numpy()
        if samples.ndim != 1:
            raise ValueError("Silero вернул неподдерживаемый формат")
        if len(samples) > SILERO_RATE * MAX_SECONDS:
            raise AudioTooLong("Ответ Silero длиннее 60 секунд")
        if not len(samples) or not self.np.isfinite(samples).all():
            raise ValueError("Silero вернул некорректный звук")
        # Амплитуда ограничена диапазоном PCM16 без усиления тихих фрагментов.
        pcm = self.np.rint(self.np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        data = resample(pcm, SILERO_RATE, self.np)
        if not any(data):
            raise ValueError("Silero вернул пустой звук")
        yield data

    def synthesize(self, text, gender="male", *, temperament=1):
        output = io.BytesIO()
        with wave.open(output, "wb") as target:
            target.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            for data in self.stream_pcm(text, gender, temperament=temperament):
                target.writeframes(data)
        return output.getvalue()


class GenderSynthesizer:
    """Один интерфейс синтеза для двух выбранных движков."""

    def __init__(self, female, male, *, expressive_temperament=False):
        if type(expressive_temperament) is not bool:
            raise ValueError("silero.expressive_temperament должен быть логическим значением")
        self.voices = {"female": female, "male": male}
        self.expressive_temperament = expressive_temperament

    def stream_pcm(self, text, gender="female", *, temperament=1):
        if gender == "male" and self.expressive_temperament:
            return self.voices[gender].stream_pcm(text, gender, temperament=temperament)
        return self.voices[gender].stream_pcm(text, gender)

    def synthesize(self, text, gender="female", *, temperament=1):
        if gender == "male" and self.expressive_temperament:
            return self.voices[gender].synthesize(text, gender, temperament=temperament)
        return self.voices[gender].synthesize(text, gender)
