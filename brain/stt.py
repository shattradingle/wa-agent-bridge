from __future__ import annotations

import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

WHISPER_URL = os.environ.get("WA_WHISPER_URL", "http://127.0.0.1:8093")
FFMPEG = os.environ.get("WA_FFMPEG_BIN", "ffmpeg")
STT_TIMEOUT_S = 60.0


class STTError(RuntimeError):
    pass


def _multipart(filename: str, data: bytes, boundary: str) -> bytes:
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    tail = (
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="response_format"\r\n\r\njson'
        f"\r\n--{boundary}--\r\n"
    ).encode()
    return head + data + tail


def _to_wav(audio_path: str, *, timeout: float, runner=subprocess.run) -> str:
    fd, wav_path = tempfile.mkstemp(prefix="wa-agent-stt-", suffix=".wav")
    os.close(fd)
    cmd = [
        FFMPEG,
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-i",
        audio_path,
        "-ar",
        "16000",
        "-ac",
        "1",
        wav_path,
    ]
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise STTError(f"ffmpeg timed out after {timeout:.0f}s") from exc
    except OSError as exc:
        raise STTError(f"ffmpeg unavailable: {exc}") from exc
    if proc.returncode != 0:
        raise STTError(f"ffmpeg exited {proc.returncode}: {proc.stderr.strip()[:200]}")
    return wav_path


def _post_whisper(url: str, wav_path: str, *, timeout: float, opener=urlopen) -> str:
    data = Path(wav_path).read_bytes()
    boundary = "----wa-agent-" + uuid.uuid4().hex
    body = _multipart(Path(wav_path).name, data, boundary)
    req = Request(
        url.rstrip("/") + "/inference",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with opener(req, timeout=timeout) as resp:
            raw = resp.read(1 << 20)
    except HTTPError as exc:
        raise STTError(f"whisper returned {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise STTError(f"whisper request failed: {exc}") from exc
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise STTError("whisper returned invalid json") from exc
    if not isinstance(obj, dict) or not isinstance(obj.get("text"), str):
        raise STTError("whisper returned no text field")
    return " ".join(obj["text"].split())


def transcribe_audio(
    audio_path: str,
    *,
    whisper_url: str = WHISPER_URL,
    timeout: float = STT_TIMEOUT_S,
    converter=_to_wav,
    poster=_post_whisper,
) -> str:
    """Transcribe a downloaded voice note via the standalone whisper-server.

    The temp wav is always removed; a failure in either step is surfaced as
    STTError so the caller can decide how to reply instead of sending garbage.
    """
    if not Path(audio_path).is_file():
        raise STTError(f"audio file missing: {audio_path}")
    wav_path = converter(audio_path, timeout=timeout)
    try:
        return poster(whisper_url, wav_path, timeout=timeout)
    finally:
        Path(wav_path).unlink(missing_ok=True)
