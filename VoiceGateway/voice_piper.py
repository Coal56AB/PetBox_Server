#!/usr/bin/env python3
"""Локальный Piper выдаёт WAV PCM16, моно 16 кГц, в stdout."""

import argparse
import io
import json
from pathlib import Path
import sys
from threading import Lock
import wave
from voice_reply import AudioTooLong


RATE = 16000
ANSWER_BYTES = 1024
MAX_SECONDS = 60


def resample(pcm, source_rate, np):
    if source_rate == RATE:
        return pcm
    # Каждый выходной отсчёт усредняет площадь соответствующего участка входа.
    source = np.frombuffer(pcm, dtype="<i2")
    points = np.arange(len(source) * RATE // source_rate + 1, dtype=np.float64) * (source_rate / RATE)
    integral = np.concatenate(([0], np.cumsum(source, dtype=np.float64)))
    areas = np.interp(points, np.arange(len(integral)), integral)
    return np.rint(np.diff(areas) * (RATE / source_rate)).astype("<i2").tobytes()


class PiperSynthesizer:
    def __init__(self, models, threads=1, rate=1.0):
        import numpy as np
        from onnxruntime import InferenceSession, SessionOptions
        try:
            from piper_tts import PiperVoice, SynthesisConfig
            from piper_tts.config import PiperConfig
        except ModuleNotFoundError as error:
            if error.name != "piper_tts":
                raise
            from piper import PiperVoice, SynthesisConfig
            from piper.config import PiperConfig

        if type(threads) is not int or threads not in (1, 2):
            raise ValueError("Для Piper допустимы один или два потока CPU")
        if type(rate) not in (int, float) or not 0.75 <= rate <= 1.5:
            raise ValueError("Темп Piper должен быть в диапазоне от 0.75 до 1.5")
        self.np = np
        self.lock = Lock()
        self.voices = {}
        options = SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        for gender, model in models.items():
            fields = json.loads(model.with_suffix(model.suffix + ".json").read_text(encoding="utf-8"))
            if fields.get("phoneme_type", "espeak") != "espeak":
                raise ValueError("Для локального Piper требуется модель с фонемизатором eSpeak")
            config = PiperConfig.from_dict(fields)
            voice = PiperVoice(InferenceSession(str(model), sess_options=options,
                                                providers=["CPUExecutionProvider"]), config)
            self.voices[gender] = voice, SynthesisConfig(length_scale=config.length_scale / rate)

    def synthesize(self, text, gender="female"):
        voice, synthesis = self.voices[gender]
        rate = voice.config.sample_rate
        pcm = bytearray()
        # Фонемизатор eSpeak общий для голосов. Короткая пауза разделяет предложения.
        with self.lock:
            for chunk in voice.synthesize(text, syn_config=synthesis):
                if (chunk.sample_rate, chunk.sample_width, chunk.sample_channels) != (rate, 2, 1):
                    raise ValueError("Piper вернул неподдерживаемый формат")
                if pcm:
                    pcm.extend(bytes(2 * (rate * 13 // 100)))
                pcm.extend(chunk.audio_int16_bytes)
                if len(pcm) > rate * 2 * MAX_SECONDS:
                    raise AudioTooLong("Ответ Piper длиннее 60 секунд")

        data = resample(pcm, rate, self.np)
        if not any(data):
            raise ValueError("Piper вернул пустой звук")
        output = io.BytesIO()
        with wave.open(output, "wb") as target:
            target.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            target.writeframes(data)
        return output.getvalue()

    def stream_pcm(self, text, gender="female"):
        voice, synthesis = self.voices[gender]
        rate = voice.config.sample_rate
        total = 0
        # Один фонемизатор обслуживает оба голоса. Пауза между предложениями сохраняется.
        with self.lock:
            for chunk in voice.synthesize(text, syn_config=synthesis):
                if (chunk.sample_rate, chunk.sample_width, chunk.sample_channels) != (rate, 2, 1):
                    raise ValueError("Piper вернул неподдерживаемый формат")
                data = resample(chunk.audio_int16_bytes, rate, self.np)
                if not data or len(data) % 2:
                    raise ValueError("Piper вернул пустой звук")
                if total:
                    data = bytes(2 * (RATE * 13 // 100)) + data
                total += len(data)
                if total > RATE * 2 * MAX_SECONDS:
                    raise AudioTooLong("Ответ Piper длиннее 60 секунд")
                yield data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path, help="Локальный файл модели ONNX")
    parser.add_argument("--threads", type=int, choices=(1, 2), default=1, help="Число потоков CPU")
    parser.add_argument("--rate", type=float, default=1.0, help="Темп относительно голоса модели")
    args = parser.parse_args()
    data = sys.stdin.buffer.read(ANSWER_BYTES + 1)
    if not data.strip() or len(data) > ANSWER_BYTES or b"\0" in data:
        raise SystemExit("Недопустимый текст ответа")
    try:
        engine = PiperSynthesizer({"female": args.model}, threads=args.threads, rate=args.rate)
        output = engine.synthesize(data.decode("utf-8"))
    except (OSError, ValueError, ImportError) as error:
        raise SystemExit(str(error)) from None
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
