"""providers.py - talks to the AI services: speech-to-text, LLM, text-to-speech."""
import io
import json
import logging
import os
import re
import subprocess
import wave

import httpx
import numpy as np
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger("smartbox.providers")


def env(name, default=""):
    return os.getenv(name, default).strip()


ASR_PROVIDER = env("ASR_PROVIDER", "openai")
ASR_BASE_URL = env("ASR_BASE_URL").rstrip("/")
ASR_API_KEY = env("ASR_API_KEY")
ASR_MODEL = env("ASR_MODEL")
LOCAL_WHISPER_MODEL = env("LOCAL_WHISPER_MODEL", "small")

LLM_BASE_URL = env("LLM_BASE_URL").rstrip("/")
LLM_API_KEY = env("LLM_API_KEY")
LLM_MODEL = env("LLM_MODEL")

TTS_PROVIDER = env("TTS_PROVIDER", "openai")
TTS_BASE_URL = env("TTS_BASE_URL").rstrip("/")
TTS_API_KEY = env("TTS_API_KEY")
TTS_MODEL = env("TTS_MODEL")
TTS_VOICE = env("TTS_VOICE")
TTS_FORMAT = env("TTS_FORMAT", "wav")

MIN_RMS = float(env("MIN_RMS", "150"))
MAX_REPLY_SECONDS = int(env("MAX_REPLY_SECONDS", "12"))
VOLUME_PERCENT = max(0, min(100, int(env("VOLUME_PERCENT", "20"))))
ECHO_MODE = env("ECHO_MODE", "0") == "1"

# Audio output: "speaker" (ESP32 wired speaker) or "bluetooth" (laptop Bluetooth speaker)
AUDIO_OUTPUT = env("AUDIO_OUTPUT", "speaker").lower()
BLUETOOTH_NAME = env("BLUETOOTH_NAME", "BT969")


def get_volume():
    """Read VOLUME_PERCENT from .env dynamically so changes apply without restarting."""
    load_dotenv(override=True)
    try:
        return max(0, min(100, int(env("VOLUME_PERCENT", str(VOLUME_PERCENT)))))
    except ValueError:
        return VOLUME_PERCENT


def get_audio_output():
    """Read AUDIO_OUTPUT ('speaker' or 'bluetooth') and BLUETOOTH_NAME dynamically from .env."""
    load_dotenv(override=True)
    out = env("AUDIO_OUTPUT", AUDIO_OUTPUT).lower()
    bt = env("BLUETOOTH_NAME", BLUETOOTH_NAME)
    return (out if out in ("speaker", "bluetooth") else "speaker"), bt
HTTP_TIMEOUT = httpx.Timeout(12.0, connect=1.5)  # fail fast on a stalled connect, then retry
_http = httpx.Client(
    timeout=HTTP_TIMEOUT,
    transport=httpx.HTTPTransport(
        retries=4,  # retries only the connection step (SYN drops to the API are common on this network)
        limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
    ),
)


def auth(key):
    return {"Authorization": f"Bearer {key}"}


# ---------------------------------------------------------------- audio helpers
def pcm_to_wav_bytes(pcm, rate):
    """int16 numpy array -> WAV file bytes."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.asarray(pcm, dtype="<i2").tobytes())
    return buf.getvalue()


def _ffmpeg(audio_bytes, out_args):
    cmd = ["ffmpeg", "-v", "error", "-i", "pipe:0", "-ac", "1", "-ar", "16000"] + out_args + ["pipe:1"]
    r = subprocess.run(cmd, input=audio_bytes, capture_output=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + r.stderr.decode(errors="ignore")[:300])
    return r.stdout


def to_pcm_u8_16k(audio_bytes, max_seconds=MAX_REPLY_SECONDS):
    """Any audio file -> raw unsigned 8-bit, 16 kHz, mono (what the ESP32 plays)."""
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as w:
            if w.getcomptype() == "NONE" and w.getsampwidth() == 2:
                nch = w.getnchannels()
                rate = w.getframerate()
                raw = w.readframes(w.getnframes())
                pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32)
                if nch > 1:
                    pcm = pcm.reshape(-1, nch).mean(axis=1)
                if rate != 16000 and pcm.size > 1:
                    n_out = int(pcm.size * 16000 / rate)
                    pcm = np.interp(np.linspace(0, pcm.size - 1, n_out), np.arange(pcm.size), pcm)
                max_samples = max_seconds * 16000
                if pcm.size > max_samples:
                    pcm = pcm[:max_samples]
                peak = float(np.abs(pcm).max()) if pcm.size else 0.0
                if peak > 0:
                    pcm = pcm * min((0.85 * 32767.0) / peak, 3.0)
                # Subtle 1-LSB triangular dither reduces 8-bit quantization graininess
                dither = (np.random.random(pcm.size) - np.random.random(pcm.size)) * 128.0
                u8 = np.clip((pcm + dither + 32768.0) / 256.0, 0, 255).astype(np.uint8)
                return u8.tobytes()
    except Exception:
        pass
    return _ffmpeg(audio_bytes, ["-t", str(max_seconds), "-f", "u8"])


def to_pcm_s16_16k(audio_bytes):
    """Any audio file -> raw signed 16-bit, 16 kHz, mono (used by the self-test)."""
    pcm = _ffmpeg(audio_bytes, ["-f", "s16le"])
    return np.frombuffer(pcm, dtype="<i2")


def to_wav_16k(audio_bytes, max_seconds=MAX_REPLY_SECONDS):
    """Any audio file -> 16 kHz mono WAV (for listening on the laptop)."""
    return _ffmpeg(audio_bytes, ["-t", str(max_seconds), "-f", "wav"])


# ---------------------------------------------------------------- speech to text
_whisper = None


def transcribe(pcm, language=""):
    """pcm = int16 numpy array at 16 kHz. Returns the text, or '' if nothing found."""
    if ASR_PROVIDER == "local":
        return _transcribe_local(pcm, language)
    return _transcribe_api(pcm, language)


def _transcribe_api(pcm, language):
    wav = pcm_to_wav_bytes(pcm, 16000)
    data = {"model": ASR_MODEL}
    if language:
        data["language"] = language
    r = _http.post(
        f"{ASR_BASE_URL}/audio/transcriptions",
        headers=auth(ASR_API_KEY),
        files={"file": ("speech.wav", wav, "audio/wav")},
        data=data,
    )
    if r.status_code >= 400:
        log.error("myt ASR HTTP %d: %s", r.status_code, r.text[:400])
    r.raise_for_status()
    return (r.json().get("text") or "").strip()


def _transcribe_local(pcm, language):
    global _whisper
    if _whisper is None:
        from faster_whisper import WhisperModel

        _whisper = WhisperModel(LOCAL_WHISPER_MODEL, device="cpu", compute_type="int8")
    audio = pcm.astype(np.float32) / 32768.0
    segments, _info = _whisper.transcribe(audio, language=language or None, beam_size=1)
    return " ".join(s.text.strip() for s in segments).strip()


# ---------------------------------------------------------------- the brain
def chat(messages):
    r = _http.post(
        f"{LLM_BASE_URL}/chat/completions",
        headers=auth(LLM_API_KEY),
        json={"model": LLM_MODEL, "messages": messages, "max_tokens": 96, "temperature": 0.7},
    )
    if r.status_code >= 400:
        log.error("myt LLM HTTP %d: %s", r.status_code, r.text[:400])
    r.raise_for_status()
    return (r.json()["choices"][0]["message"].get("content") or "").strip()


_SENTENCE_END = re.compile(r"[.!?]+(?:\s|$)|\n+")
_FIRST_CLAUSE_END = re.compile(r"[.!?,;:]+(?:\s|$)|\n+")


def chat_stream_sentences(messages):
    """Stream LLM tokens and yield first clause early, then full sentences."""
    buf = ""
    yielded = False
    with _http.stream(
        "POST",
        f"{LLM_BASE_URL}/chat/completions",
        headers=auth(LLM_API_KEY),
        json={
            "model": LLM_MODEL,
            "messages": messages,
            "max_tokens": 96,
            "temperature": 0.7,
            "stream": True,
        },
    ) as r:
        if r.status_code >= 400:
            body = r.read().decode(errors="ignore")[:400]
            log.error("myt LLM stream HTTP %d: %s", r.status_code, body)
        r.raise_for_status()
        for line in r.iter_lines():
            if not line or not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
                delta = chunk["choices"][0]["delta"].get("content") or ""
            except Exception:
                continue
            if not delta:
                continue
            buf += delta
            while True:
                if not yielded:
                    m = _FIRST_CLAUSE_END.search(buf)
                    min_len = 20 if (m and m.group(0)[0] in ",;:") else 12
                else:
                    m = _SENTENCE_END.search(buf)
                    min_len = 12
                if not m or m.end() < min_len:
                    break
                sentence = buf[: m.end()].strip()
                buf = buf[m.end() :]
                if sentence:
                    yielded = True
                    yield sentence
    tail = buf.strip()
    if tail:
        yielded = True
        yield tail
    if not yielded:
        full = chat(messages)
        if full:
            yield full


# ---------------------------------------------------------------- text to speech
def _espeak(text, language):
    voice = {"en": "en-gb", "fr": "fr", "kr": "fr"}.get(language, "en-gb")
    r = subprocess.run(
        ["espeak-ng", "-v", voice, "-s", "150", "--stdout", text],
        capture_output=True, timeout=20,
    )
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("espeak-ng failed (is it installed?)")
    return r.stdout


def _tts_api(text):
    body = {"model": TTS_MODEL, "input": text, "voice": TTS_VOICE}
    if TTS_FORMAT:
        body["response_format"] = TTS_FORMAT
    r = _http.post(f"{TTS_BASE_URL}/audio/speech", headers=auth(TTS_API_KEY), json=body)
    if r.status_code >= 400:
        log.error("myt TTS HTTP %d: %s", r.status_code, r.text[:400])
    r.raise_for_status()
    return r.content


_PIPER_FILES = {
    "en": env("PIPER_VOICE_EN", "voices/en_US-lessac-low.onnx"),
    "fr": env("PIPER_VOICE_FR", "voices/fr_FR-siwis-low.onnx"),
    "kr": env("PIPER_VOICE_KR", "voices/fr_FR-siwis-low.onnx"),  # no Kreol voice exists: French is the closest
}
_piper_voices = {}


def _piper_voice(language):
    path = _PIPER_FILES.get(language, _PIPER_FILES["en"])
    path = path if os.path.isabs(path) else os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    if path not in _piper_voices:
        from piper import PiperVoice

        _piper_voices[path] = PiperVoice.load(path)
    return _piper_voices[path]


def _piper(text, language):
    """Local neural TTS (~0.1 s per sentence). Returns a WAV file (bytes)."""
    voice = _piper_voice(language)
    pcm = b"".join(c.audio_int16_bytes for c in voice.synthesize(text))
    if not pcm:
        raise RuntimeError("piper produced no audio")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(voice.config.sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def warmup():
    """Load local models once at startup so the first question is not slow."""
    if TTS_PROVIDER == "piper":
        for lang, word in (("en", "Hello."), ("fr", "Bonjour.")):
            _piper(word, lang)
    if ASR_PROVIDER == "local":
        silence = np.zeros(16000, dtype=np.int16)
        _transcribe_local(silence, "")


def synthesize(text, language="en"):
    """Synthesize speech using the configured provider (strictly myt API when openai)."""
    if TTS_PROVIDER == "espeak":
        return _espeak(text, language)
    if TTS_PROVIDER == "piper":
        return _piper(text, language)
    return _tts_api(text)


# ---------------------------------------------------------------- laptop Bluetooth playback
def _find_bt_sink(bt_name):
    """Return PipeWire/PulseAudio sink name matching bt_name (or any bluez_output if bt_name empty)."""
    r = subprocess.run(["pactl", "list", "sinks"], capture_output=True, text=True, timeout=5)
    if r.returncode != 0:
        return None
    target = (bt_name or "").lower()
    cur_name = None
    fallback_bluez = None
    for line in r.stdout.splitlines():
        s = line.strip()
        if s.startswith("Name:"):
            cur_name = s.split(":", 1)[1].strip()
            if "bluez" in cur_name.lower() and not fallback_bluez:
                fallback_bluez = cur_name
            if target and target in cur_name.lower():
                return cur_name
        elif s.startswith("Description:") and cur_name:
            desc = s.split(":", 1)[1].strip().lower()
            if target and target in desc:
                return cur_name
    return fallback_bluez if not target else None


def _ensure_bt_connected(bt_name):
    sink = _find_bt_sink(bt_name)
    if sink or not bt_name:
        return sink
    subprocess.run(["rfkill", "unblock", "bluetooth"], capture_output=True, timeout=3)
    subprocess.run(["bluetoothctl", "power", "on"], capture_output=True, timeout=3)
    r = subprocess.run(["bluetoothctl", "devices"], capture_output=True, text=True, timeout=5)
    for line in r.stdout.splitlines():
        if bt_name.lower() in line.lower():
            parts = line.split()
            if len(parts) >= 2:
                mac = parts[1]
                log.info("Connecting Bluetooth device %s (%s)...", bt_name, mac)
                subprocess.run(["bluetoothctl", "connect", mac], capture_output=True, timeout=8)
                for _ in range(10):
                    sink = _find_bt_sink(bt_name)
                    if sink:
                        return sink
                    import time as _t
                    _t.sleep(0.3)
                break
    return _find_bt_sink(bt_name)


def play_bluetooth(audio_bytes, bt_name="", volume_pct=80):
    """Play TTS audio bytes on the configured Bluetooth speaker via PipeWire/PulseAudio."""
    sink = _ensure_bt_connected(bt_name)
    if not sink:
        log.warning("Bluetooth sink %r not found/connected; using default laptop audio", bt_name)
    wav_bytes = to_wav_16k(audio_bytes) if not audio_bytes[:4] == b"RIFF" else audio_bytes
    pa_vol = max(0, min(65536, int(65536 * max(0, min(100, volume_pct)) / 100)))
    cmd = ["paplay", f"--volume={pa_vol}"]
    if sink:
        cmd += ["--device", sink]
    subprocess.run(cmd, input=wav_bytes, capture_output=True, timeout=30)
