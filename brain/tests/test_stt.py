from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from brain.stt import STTError, _post_whisper, _to_wav, transcribe_audio


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def read(self, _limit: int) -> bytes:
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None


def test_transcribe_audio_passes_through_and_cleans_wav(tmp_path: Path) -> None:
    audio = tmp_path / "in.ogg"
    audio.write_bytes(b"ogg")
    wav = tmp_path / "converted.wav"
    wav.write_bytes(b"wav")
    seen: list[str] = []

    def converter(path: str, *, timeout: float) -> str:
        assert path == str(audio)
        return str(wav)

    def poster(url: str, path: str, *, timeout: float) -> str:
        seen.append(path)
        assert Path(path).exists()
        return "hello there"

    assert transcribe_audio(str(audio), converter=converter, poster=poster) == "hello there"
    assert seen == [str(wav)]
    assert not wav.exists(), "the temp wav should be removed in finally"


def test_transcribe_audio_cleans_wav_when_poster_fails(tmp_path: Path) -> None:
    audio = tmp_path / "in.ogg"
    audio.write_bytes(b"ogg")
    wav = tmp_path / "converted.wav"
    wav.write_bytes(b"wav")

    def converter(_path: str, *, timeout: float) -> str:
        return str(wav)

    def poster(_url: str, _path: str, *, timeout: float) -> str:
        raise STTError("whisper down")

    with pytest.raises(STTError, match="whisper down"):
        transcribe_audio(str(audio), converter=converter, poster=poster)
    assert not wav.exists()


def test_transcribe_audio_missing_file() -> None:
    with pytest.raises(STTError, match="missing"):
        transcribe_audio("/nonexistent/voice.ogg")


def test_to_wav_reports_ffmpeg_failure(tmp_path: Path) -> None:
    def failed(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 2, stdout="", stderr="bad codec")

    with pytest.raises(STTError, match="exited 2"):
        _to_wav(str(tmp_path / "x.ogg"), timeout=5, runner=failed)


def test_to_wav_reports_timeout(tmp_path: Path) -> None:
    def timed(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("ffmpeg", 5)

    with pytest.raises(STTError, match="timed out"):
        _to_wav(str(tmp_path / "x.ogg"), timeout=5, runner=timed)


def test_post_whisper_malformed_and_empty(tmp_path: Path) -> None:
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"wav")

    def bad(_req, timeout):
        return FakeResponse(b"{not json")

    with pytest.raises(STTError, match="invalid json"):
        _post_whisper("http://x", str(wav), timeout=1, opener=bad)

    def empty(_req, timeout):
        return FakeResponse(json.dumps({"text": "  "}).encode())

    assert _post_whisper("http://x", str(wav), timeout=1, opener=empty) == ""
