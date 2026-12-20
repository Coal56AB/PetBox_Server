"""Ограничение звуковой реплики по PCM, с сохранением целых фраз."""

import io
import wave


RATE = 16000
FRAME_BYTES = 2
SENTENCE_GAP = bytes(RATE * FRAME_BYTES * 13 // 100)


class AudioTooLong(ValueError):
    """Звуковая фраза не помещается в доступное время."""


def wav_pcm(data):
    with wave.open(io.BytesIO(data), "rb") as sound:
        frames = sound.getnframes()
        if (sound.getnchannels(), sound.getsampwidth(), sound.getframerate()) != (1, FRAME_BYTES, RATE) or not frames:
            raise ValueError("invalid_reply_wav")
        pcm = sound.readframes(frames)
        if len(pcm) != frames * FRAME_BYTES:
            raise ValueError("incomplete_reply_wav")
    return pcm


def collect_pcm(chunks, maximum):
    """Буферизует одну фразу. При переполнении ни один её отсчёт не отправляется."""
    data = bytearray()
    try:
        for chunk in chunks:
            if not chunk or len(chunk) % FRAME_BYTES:
                raise ValueError("invalid_reply_pcm")
            if len(data) + len(chunk) > maximum:
                raise AudioTooLong("phrase_does_not_fit")
            data.extend(chunk)
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()
    if not any(data):
        raise ValueError("empty_reply_pcm")
    return bytes(data)


class VoiceBudget:
    def __init__(self, maximum_frames):
        self.maximum = maximum_frames * FRAME_BYTES
        self.used = 0
        self.phrases = []
        self.limited = False

    @property
    def remaining(self):
        return max(0, self.maximum - self.used - (len(SENTENCE_GAP) if self.phrases else 0))

    @property
    def text(self):
        text = " ".join(self.phrases)
        return text[:-1] + "." if text.endswith(";") else text

    def append(self, text, pcm):
        if len(pcm) > self.remaining:
            self.limited = True
            raise AudioTooLong("phrase_does_not_fit")
        if not pcm or len(pcm) % FRAME_BYTES:
            raise ValueError("invalid_reply_pcm")
        part = (SENTENCE_GAP if self.phrases else b"") + pcm
        self.phrases.append(text)
        self.used += len(part)
        return part
