import sys
import providers as P

names = sys.argv[1:] or ["test"]
for v in names:
    P.TTS_VOICE = v
    try:
        audio = P._tts_api("Bonjour, hello, this is a voice test.")
        fn = "voice_" + "".join(c for c in v if c.isalnum()) + "." + (P.TTS_FORMAT or "wav")
        open(fn, "wb").write(audio)
        print("OK  ", v, "->", fn)
    except Exception as e:
        print("FAIL", v, e)
