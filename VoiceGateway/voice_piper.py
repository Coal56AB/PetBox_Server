#!/usr/bin/env python3
"""Локальный Piper выдаёт WAV PCM16, моно 16 кГц, в stdout."""

import argparse
import io
import json
from pathlib import Path
import sys
import wave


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


def synthesize(model, text, threads):
    import numpy as np
    from onnxruntime import InferenceSession, SessionOptions
    from piper import PiperVoice
    from piper.config import PiperConfig

    fields = json.loads(model.with_suffix(model.suffix + ".json").read_text(encoding="utf-8"))
    if fields.get("phoneme_type", "espeak") != "espeak":
        raise ValueError("Для локального Piper требуется модель с фонемизатором eSpeak")
    config = PiperConfig.from_dict(fields)
    options = SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    voice = PiperVoice(InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"]),
                       config)
    pcm = bytearray()
    for chunk in voice.synthesize(text):
        if (chunk.sample_rate, chunk.sample_width, chunk.sample_channels) != (config.sample_rate, 2, 1):
            raise ValueError("Piper вернул неподдерживаемый формат")
        pcm.extend(chunk.audio_int16_bytes)
        if len(pcm) > config.sample_rate * 2 * MAX_SECONDS:
            raise ValueError("Ответ Piper длиннее 60 секунд")

    data = resample(pcm, config.sample_rate, np)
    if not any(data):
        raise ValueError("Piper вернул пустой звук")
    output = io.BytesIO()
    with wave.open(output, "wb") as target:
        target.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        target.writeframes(data)
    return output.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path, help="Локальный файл модели ONNX")
    parser.add_argument("--threads", type=int, choices=(1, 2), default=1, help="Число потоков CPU")
    args = parser.parse_args()
    data = sys.stdin.buffer.read(ANSWER_BYTES + 1)
    if not data.strip() or len(data) > ANSWER_BYTES or b"\0" in data:
        raise SystemExit("Недопустимый текст ответа")
    try:
        output = synthesize(args.model, data.decode("utf-8"), args.threads)
    except (OSError, ValueError, ImportError) as error:
        raise SystemExit(str(error)) from None
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
