"""long_speech_demo.py - speak for up to 3 minutes into the LAPTOP microphone and get
spoken feedback. No ESP32 needed.

   python long_speech_demo.py                 (English, up to 180 seconds)
   python long_speech_demo.py --mode 1        (French)
   python long_speech_demo.py --file talk.wav (use a recorded 16 kHz mono WAV instead)

Press Enter to stop recording early.
"""
import argparse
import signal
import subprocess
import threading
import time
import wave

import numpy as np

import providers as P
from server import MODES, BASE_PROMPT, clean_audio

CHUNK_SECONDS = 30  # long speech is sent to speech-to-text in pieces of about this size

LONG_RULE = (
    " The student has just spoken for a long time (a story or a talk). You receive "
    "the full transcript. Reply in at most 5 short spoken sentences: first one "
    "sentence of real praise about the content, then the two most important grammar "
    "or vocabulary corrections, each with the corrected sentence, then ONE question "
    "about what they said. This replaces the two-sentence rule above."
)


def record(seconds, path="long_talk.wav"):
    print(f"Recording for up to {seconds} s. Speak now. Press ENTER to stop early.")
    proc = subprocess.Popen(["arecord", "-f", "S16_LE", "-r", "16000", "-c", "1",
                             "-d", str(seconds), path])
    stop = threading.Event()
    threading.Thread(target=lambda: (input(), stop.set()), daemon=True).start()
    while proc.poll() is None and not stop.is_set():
        time.sleep(0.2)
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)  # lets arecord finish the WAV header properly
        proc.wait()
    return path


def read_wav(path):
    with wave.open(path) as w:
        return w.getframerate(), w.readframes(w.getnframes())


def split_quietly(pcm, size):
    """Cut into pieces of about `size` samples, cutting at the quietest moment."""
    pieces, start, frame = [], 0, 1600  # 0.1 s frames
    while len(pcm) - start > size + 3 * 16000:
        lo, hi = start + size - 3 * 16000, start + size
        best, best_e = hi, None
        for i in range(lo, hi, frame):
            e = float(np.mean(pcm[i:i + frame].astype(np.float32) ** 2))
            if best_e is None or e < best_e:
                best, best_e = i, e
        pieces.append(pcm[start:best])
        start = best
    pieces.append(pcm[start:])
    return pieces


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", type=int, default=0, help="0 English, 1 French, 2 Kreol mix")
    ap.add_argument("--seconds", type=int, default=180)
    ap.add_argument("--file", help="use this WAV file instead of recording")
    a = ap.parse_args()
    cfg = MODES.get(a.mode, MODES[0])

    path = a.file or record(a.seconds)
    rate, raw = read_wav(path)
    pcm, rms = clean_audio(raw, rate)
    print(f"Got {len(pcm) / 16000:.0f} s of audio (loudness {rms:.0f}).")
    if rms < P.MIN_RMS:
        print("Too quiet - nothing to transcribe. Check the microphone.")
        return

    t0 = time.time()
    pieces = split_quietly(pcm, CHUNK_SECONDS * 16000)
    texts = []
    for n, piece in enumerate(pieces, 1):
        t = time.time()
        texts.append(P.transcribe(piece, cfg["asr_lang"]))
        print(f"  speech-to-text piece {n}/{len(pieces)} done in {time.time() - t:.1f} s")
    transcript = " ".join(x for x in texts if x)
    print("\nTRANSCRIPT:\n" + transcript + "\n")

    t = time.time()
    reply = P.chat([
        {"role": "system", "content": BASE_PROMPT + " " + cfg["rule"] + LONG_RULE},
        {"role": "user", "content": transcript},
    ])
    print(f"COACH ({time.time() - t:.1f} s): {reply}\n")

    audio = P.synthesize(reply, cfg["lang"])
    with open("long_reply.wav", "wb") as f:
        f.write(P.to_wav_16k(audio, 45))
    print(f"Total processing time after you stopped speaking: {time.time() - t0:.1f} s")
    try:
        subprocess.run(["aplay", "long_reply.wav"])
    except FileNotFoundError:
        print("aplay not found: open long_reply.wav with any audio player.")


if __name__ == "__main__":
    main()
