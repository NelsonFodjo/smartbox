"""server.py - the Smart Box brain. Run with:
   uvicorn server:app --host 0.0.0.0 --port 8000
"""
import io
import logging
import os
import socket
import threading
import time
import wave
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import numpy as np
from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

import providers as P

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("smartbox")
app = FastAPI(title="NPCC Smart Box server")

BASE_PROMPT = (
    "You are pen, a friendly speaking coach inside a small voice-only smart box used by "
    "students in Mauritius. You support English, French, and Mauritian Kreol (Kreol Morisien). "
    "You only receive a text transcript of what the student said, which may have minor "
    "speech-to-text typos. Always infer what they meant and answer helpfully; only ask them "
    "to repeat if the text is completely unintelligible. Never blame the student for odd words. "
    "Rules: reply in at most 2 short sentences, then ask ONE simple follow-up question. "
    "If the student made a clear grammar or vocabulary mistake, kindly say the corrected sentence "
    "once. Use simple, natural spoken words. Write plain spoken text only: no emojis, no lists, "
    "no markdown, no symbols. Keep everything suitable for children and teenagers. If asked for "
    "a story or a game, start it in 2 or 3 sentences and ask what happens next."
)

MODES = {
    0: {
        "lang": "en", "asr_lang": "",
        "rule": (
            "Match the language the student used: if they spoke English, reply in simple English; "
            "if they spoke French, reply in simple French; if they spoke Mauritian Kreol, reply "
            "in natural Mauritian Kreol (e.g. 'Bonjour! Ki manier? Kouma to ete?'). "
            "Always stay in that same language."
        ),
        "no_speech": "I did not hear anything. Hold the button and try again.",
        "unclear": "I heard you speaking, but could not catch the words. Please try again.",
        "error": "Sorry, there is a server issue with the myt server. Please try again.",
    },
    1: {
        "lang": "fr", "asr_lang": "fr",
        "rule": "Réponds uniquement en français simple et naturel. L'élève s'entraîne à parler français.",
        "no_speech": "Je n'ai rien entendu. Appuie sur le bouton et réessaie.",
        "unclear": "Je t'ai entendu, mais je n'ai pas compris les mots. Réessaie, s'il te plaît.",
        "error": "Désolé, il y a un problème avec le serveur myt. Réessaie, s'il te plaît.",
    },
    2: {
        "lang": "kr", "asr_lang": "",
        "rule": (
            "Reponn dan Kreol Morisien sinp ek natirel (exanp: 'Mo bien, mersi! Ki to pe fer zordi?'). "
            "Si zelev-la melanz Kreol, Franse ek Angle, reponn dan Kreol Morisien kler ek sinp."
        ),
        "no_speech": "Mo pa finn tann narien. Esey ankor, souple.",
        "unclear": "Mo finn tann twa koze, me mo pa finn konpran bann mo-la. Esey ankor, souple.",
        "error": "Pardon, ena enn problem avek server myt. Esey ankor, souple.",
    },
}

state = {"mode": None, "history": []}  # one box = one conversation
MAX_HISTORY = 8  # messages kept (4 exchanges)
_TTS_POOL = ThreadPoolExecutor(max_workers=3)
_STATIC_U8_CACHE = {}
RECORDINGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings")


def _save_recording(pcm, mode, rms):
    """Save incoming voice note as a 16 kHz mono WAV in recordings/ for tracking."""
    if pcm.size == 0:
        return ""
    try:
        os.makedirs(RECORDINGS_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        name = f"{stamp}_m{mode}_rms{int(rms)}.wav"
        path = os.path.join(RECORDINGS_DIR, name)
        with open(path, "wb") as f:
            f.write(P.pcm_to_wav_bytes(pcm, 16000))
        return f"recordings/{name}"
    except Exception as e:
        log.warning("Could not save voice note: %s", e)
        return ""


def clean_audio(raw, rate):
    """Raw bytes (int16) -> (int16 numpy array at 16 kHz, loudness before boosting)."""
    pcm = np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32)
    if pcm.size == 0:
        return pcm.astype(np.int16), 0.0
    pcm -= pcm.mean()  # remove the DC offset of the microphone
    if rate != 16000:  # resample if needed
        n_out = int(pcm.size * 16000 / rate)
        pcm = np.interp(np.linspace(0, pcm.size - 1, n_out), np.arange(pcm.size), pcm)
    rms = float(np.sqrt(np.mean(pcm ** 2)))
    peak = float(np.abs(pcm).max())
    if peak > 0:
        # Trim leading/trailing silence (keep 120 ms padding) to speed up ASR
        active = np.flatnonzero(np.abs(pcm) > max(peak * 0.04, 120.0))
        if active.size > 0:
            pad = 1920  # 120 ms at 16 kHz
            lo = max(0, int(active[0]) - pad)
            hi = min(pcm.size, int(active[-1]) + 1 + pad)
            if hi - lo >= 4800:  # keep at least 0.3 s
                pcm = pcm[lo:hi]
        gain = min(0.8 * 32767 / peak, 30.0)  # normalise, but never boost > 30x
        pcm *= gain
    return np.clip(pcm, -32768, 32767).astype(np.int16), rms


def _cached_static_u8(text, lang):
    key = (lang, text)
    pcm = _STATIC_U8_CACHE.get(key)
    if pcm is None:
        pcm = P.to_pcm_u8_16k(P.synthesize(text, lang))
        _STATIC_U8_CACHE[key] = pcm
    return pcm


def _synth_u8(sentence, lang):
    return P.to_pcm_u8_16k(P.synthesize(sentence, lang))


def run_pipeline_u8(raw, rate, mode):
    """Low-latency turn: ASR -> streaming LLM -> parallel sentence TTS -> u8 16 kHz PCM."""
    t0 = time.time()
    cfg = MODES.get(mode, MODES[0])
    if state["mode"] != mode:
        state["mode"], state["history"] = mode, []

    pcm, rms = clean_audio(raw, rate)
    log.info("Received %.1f s of audio, loudness rms=%.0f (gate=%.0f)", pcm.size / 16000, rms, P.MIN_RMS)
    _save_recording(pcm, mode, rms)

    transcript, reply = "", ""
    t_asr = t_llm = t_tts = 0.0
    if rms >= P.MIN_RMS:
        try:
            t = time.time()
            transcript = P.transcribe(pcm, cfg["asr_lang"])
            t_asr = time.time() - t
        except Exception as e:
            log.error("ASR failed: %s", e)
            reply = cfg["error"]
    log.info("HEARD : %r", transcript)

    if reply:
        out_u8 = _cached_static_u8(reply, cfg["lang"])
    elif not transcript:
        reply = cfg["no_speech"]
        out_u8 = _cached_static_u8(reply, cfg["lang"])
    else:
        futures = []
        sentences = []
        try:
            t = time.time()
            messages = [{"role": "system", "content": BASE_PROMPT + " " + cfg["rule"]}]
            messages += state["history"] + [{"role": "user", "content": transcript}]
            for sentence in P.chat_stream_sentences(messages):
                sentences.append(sentence)
                futures.append(_TTS_POOL.submit(_synth_u8, sentence, cfg["lang"]))
            t_llm = time.time() - t
            reply = " ".join(sentences).strip()
            if reply:
                state["history"] += [
                    {"role": "user", "content": transcript},
                    {"role": "assistant", "content": reply},
                ]
                state["history"] = state["history"][-MAX_HISTORY:]
            else:
                reply = cfg["error"]
                futures = [_TTS_POOL.submit(_cached_static_u8, reply, cfg["lang"])]
        except Exception as e:
            log.error("LLM failed: %s", e)
            reply = cfg["error"]
            futures = [_TTS_POOL.submit(_cached_static_u8, reply, cfg["lang"])]

        t2 = time.time()
        max_bytes = P.MAX_REPLY_SECONDS * 16000
        out_u8 = b"".join(f.result() for f in futures)[:max_bytes]
        t_tts = time.time() - t2

    log.info("REPLY : %r", reply)
    log.info("TIMING: ASR %.1fs | LLM %.1fs | TTS-tail %.1fs | total %.1fs",
             t_asr, t_llm, t_tts, time.time() - t0)
    return out_u8


def _synth_raw(sentence, lang):
    return P.synthesize(sentence, lang)


def stream_pipeline_u8(raw, rate, mode):
    """Streaming turn: ASR -> streaming LLM -> parallel sentence TTS -> speaker or bluetooth."""
    t0 = time.time()
    cfg = MODES.get(mode, MODES[0])
    out_mode, bt_name = P.get_audio_output()
    vol = P.get_volume()
    if state["mode"] != mode:
        state["mode"], state["history"] = mode, []

    pcm, rms = clean_audio(raw, rate)
    saved = _save_recording(pcm, mode, rms)
    log.info("IN     : %.1fs audio (rms=%.0f)%s", pcm.size / 16000, rms, f" -> {saved}" if saved else "")

    transcript, reply = "", ""
    t_asr = t_llm = t_tts = 0.0
    if rms < P.MIN_RMS and not P.ECHO_MODE:
        log.info("HEARD  : (too quiet, rms=%.0f < %.0f)", rms, P.MIN_RMS)
    elif pcm.size > 0:
        try:
            t = time.time()
            transcript = P.transcribe(pcm, cfg["asr_lang"])
            t_asr = time.time() - t
        except Exception as e:
            log.error("ERROR  : myt ASR failed: %s", e)
            reply = cfg["error"]
    if transcript or rms >= P.MIN_RMS or P.ECHO_MODE:
        log.info("HEARD  : %r", transcript)

    def _emit(wav_bytes):
        if out_mode == "bluetooth":
            P.play_bluetooth(wav_bytes, bt_name, vol)
            return b""
        return P.to_pcm_u8_16k(wav_bytes)

    try:
        if reply:
            chunk = _emit(P.synthesize(reply, cfg["lang"]))
            yield chunk if chunk else b"\x80" * 16
            return
        if not transcript:
            reply = cfg["no_speech"] if rms < P.MIN_RMS else cfg["unclear"]
            log.info("REPLY  : %r", reply)
            chunk = _emit(P.synthesize(reply, cfg["lang"]))
            yield chunk if chunk else b"\x80" * 16
            return
        if P.ECHO_MODE:
            reply = transcript
            log.info("REPLY  : %r", reply)
            t_tts0 = time.time()
            chunk = _emit(P.synthesize(reply, cfg["lang"]))[: P.MAX_REPLY_SECONDS * 16000]
            t_tts = time.time() - t_tts0
            yield chunk if chunk else b"\x80" * 16
            log.info("TIMING : ASR %.1fs | TTS %.1fs | total %.1fs", t_asr, t_tts, time.time() - t0)
            return
    except Exception as e:
        log.error("ERROR  : myt TTS failed: %s", e)
        return

    futures = deque()
    sentences = []
    max_bytes = P.MAX_REPLY_SECONDS * 16000
    sent_bytes = 0
    try:
        t = time.time()
        messages = [{"role": "system", "content": BASE_PROMPT + " " + cfg["rule"]}]
        messages += state["history"] + [{"role": "user", "content": transcript}]
        for sentence in P.chat_stream_sentences(messages):
            sentences.append(sentence)
            futures.append(_TTS_POOL.submit(_synth_raw, sentence, cfg["lang"]))
            while futures and futures[0].done():
                t_w = time.time()
                wav_b = futures.popleft().result()
                chunk = _emit(wav_b)
                t_tts += time.time() - t_w
                if chunk and sent_bytes < max_bytes:
                    chunk = chunk[: max_bytes - sent_bytes]
                    sent_bytes += len(chunk)
                    yield chunk
        t_llm = time.time() - t
        reply = " ".join(sentences).strip()
        if reply:
            state["history"] += [
                {"role": "user", "content": transcript},
                {"role": "assistant", "content": reply},
            ]
            state["history"] = state["history"][-MAX_HISTORY:]
        else:
            reply = cfg["error"]
            futures.append(_TTS_POOL.submit(_synth_raw, reply, cfg["lang"]))
    except Exception as e:
        log.error("ERROR  : myt LLM failed: %s", e)
        reply = cfg["error"]
        futures.append(_TTS_POOL.submit(_synth_raw, reply, cfg["lang"]))

    log.info("REPLY  : %r", reply)
    while futures:
        try:
            t_w = time.time()
            wav_b = futures.popleft().result()
            chunk = _emit(wav_b)
            t_tts += time.time() - t_w
        except Exception as e:
            log.error("ERROR  : myt TTS failed: %s", e)
            break
        if chunk and sent_bytes < max_bytes:
            chunk = chunk[: max_bytes - sent_bytes]
            sent_bytes += len(chunk)
            yield chunk

    if out_mode == "bluetooth":
        yield b"\x80" * 16
    log.info("TIMING : ASR %.1fs | LLM %.1fs | TTS %.1fs | total %.1fs", t_asr, t_llm, t_tts, time.time() - t0)


def run_pipeline(raw, rate, mode):
    """The whole turn: audio in -> (transcript, reply text, reply audio file)."""
    t0 = time.time()
    cfg = MODES.get(mode, MODES[0])
    if state["mode"] != mode:  # new mode = fresh conversation
        state["mode"], state["history"] = mode, []

    pcm, rms = clean_audio(raw, rate)
    log.info("Received %.1f s of audio, loudness rms=%.0f (gate=%.0f)", pcm.size / 16000, rms, P.MIN_RMS)
    _save_recording(pcm, mode, rms)

    transcript, reply = "", ""
    t_asr = 0.0
    if pcm.size > 0:
        try:
            t = time.time()
            transcript = P.transcribe(pcm, cfg["asr_lang"])
            t_asr = time.time() - t
        except Exception as e:
            log.error("myt server ASR failed: %s", e)
            reply = cfg["error"]
    log.info("HEARD : %r", transcript)

    if not reply:
        if not transcript:
            reply = cfg["no_speech"] if rms < P.MIN_RMS else cfg["unclear"]
        else:
            reply = transcript
    log.info("ECHO  : %r", reply)

    t = time.time()
    audio = P.synthesize(reply, cfg["lang"])
    t_tts = time.time() - t
    log.info("TIMING: ASR %.1fs | TTS %.1fs | total %.1fs",
             t_asr, t_tts, time.time() - t0)
    return transcript, reply, audio


def _udp_discovery_loop():
    """Reply to ESP32 UDP broadcasts on port 8001 so SERVER_IP is auto-discovered."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", 8001))
    except OSError as e:
        log.warning("UDP discovery bind failed (port 8001): %s", e)
        return
    log.info("UDP auto-discovery listening on 0.0.0.0:8001")
    while True:
        try:
            data, addr = sock.recvfrom(64)
            if data.strip() == b"SMARTBOX_DISCOVER":
                sock.sendto(b"SMARTBOX_HERE", addr)
        except Exception:
            pass


@app.on_event("startup")
def _warm_models():
    threading.Thread(target=_udp_discovery_loop, daemon=True).start()
    try:
        t = time.time()
        P.warmup()
        log.info("Local models warmed up in %.1fs (ASR=%s, TTS=%s)", time.time() - t, P.ASR_PROVIDER, P.TTS_PROVIDER)
    except Exception as e:
        log.error("Warm-up failed: %s", e)


@app.get("/health")
def health():
    return {
        "ok": True,
        "asr": P.ASR_PROVIDER,
        "tts": P.TTS_PROVIDER,
        "llm_model": P.LLM_MODEL,
        "volume": P.get_volume(),
    }


@app.post("/talk")
async def talk(request: Request):
    """Called by the ESP32. Body = raw int16 audio. Reply = streamed unsigned 8-bit 16 kHz audio."""
    try:
        raw = await request.body()
    except ClientDisconnect:
        log.info("Client disconnected before finishing upload (short tap)")
        return Response(status_code=204)
    rate = int(request.headers.get("x-sample-rate", "16000"))
    mode = int(request.headers.get("x-mode", "0"))
    return StreamingResponse(
        stream_pipeline_u8(raw, rate, mode),
        media_type="application/octet-stream",
        headers={"X-Volume": str(P.get_volume())},
    )


@app.post("/talk-wav")
async def talk_wav(request: Request, mode: int = 0):
    """Laptop-only test: send a WAV file (mono, 16-bit), get a WAV reply back."""
    body = await request.body()
    with wave.open(io.BytesIO(body)) as w:
        rate, raw = w.getframerate(), w.readframes(w.getnframes())
    _, _, audio = await run_in_threadpool(run_pipeline, raw, rate, mode)
    wav = await run_in_threadpool(P.to_wav_16k, audio)
    return Response(content=wav, media_type="audio/wav")


@app.get("/say")
async def say(text: str = "Hello, I am your smart box.", mode: int = 0):
    """Test the voice only: open http://localhost:8000/say?text=Hello in a browser."""
    lang = MODES.get(mode, MODES[0])["lang"]
    audio = await run_in_threadpool(P.synthesize, text, lang)
    wav = await run_in_threadpool(P.to_wav_16k, audio)
    return Response(content=wav, media_type="audio/wav")
