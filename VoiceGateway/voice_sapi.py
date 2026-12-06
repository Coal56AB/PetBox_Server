#!/usr/bin/env python3
"""Выводит один WAV PCM16 на 16 кГц через установленный голос Windows."""

import io
import os
import subprocess
import sys
import wave


RATE = 16000
ANSWER_BYTES = 1024
SAPI = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$reader = [IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.UTF8Encoding]::new($false, $true))
$voice = [System.Speech.Synthesis.SpeechSynthesizer]::new()
$pcm = [IO.MemoryStream]::new()
try {
    $voice.SelectVoice($env:PETBOX_SAPI_VOICE)
    $format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(16000, 'Sixteen', 'Mono')
    $voice.SetOutputToAudioStream($pcm, $format)
    $voice.Speak($reader.ReadToEnd())
    $voice.SetOutputToNull()
    $data = $pcm.ToArray()
    [Console]::OpenStandardOutput().Write($data, 0, $data.Length)
} finally {
    $voice.Dispose()
    $pcm.Dispose()
    $reader.Dispose()
}
"""


def main():
    if sys.platform != "win32" or len(sys.argv) > 2:
        raise SystemExit("Использование в Windows: python voice_sapi.py [имя установленного голоса]")
    text = sys.stdin.buffer.read(ANSWER_BYTES + 1)
    if not text.strip() or len(text) > ANSWER_BYTES or b"\0" in text:
        raise SystemExit("Недопустимый текст ответа")
    env = os.environ.copy()
    env["PETBOX_SAPI_VOICE"] = sys.argv[1] if len(sys.argv) == 2 else "Microsoft Irina Desktop"
    synth = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", SAPI],
        input=text, stdout=subprocess.PIPE, check=True, timeout=5, env=env,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    pcm = synth.stdout
    if not pcm or len(pcm) % 2 or len(pcm) > RATE * 2 * 60 or not any(pcm):
        raise SystemExit("Синтез вернул недопустимый PCM")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    sys.stdout.buffer.write(output.getvalue())


if __name__ == "__main__":
    main()
