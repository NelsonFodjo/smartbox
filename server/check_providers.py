"""check_providers.py - run this FIRST. It tells you what your AI accounts can do.
   python check_providers.py
"""
import httpx

import providers as P


def show_models(label, base, key):
    if not base:
        print(f"[{label}] no base URL set"); return
    try:
        r = httpx.get(f"{base}/models", headers=P.auth(key), timeout=15)
        r.raise_for_status()
        ids = [m.get("id", "?") for m in r.json().get("data", [])]
        print(f"[{label}] {len(ids)} models available:")
        for i in ids[:40]:
            print("      -", i)
    except Exception as e:
        print(f"[{label}] could not list models: {e}")


def step(name, fn):
    try:
        out = fn()
        print(f"PASS  {name}: {out}")
        return True
    except Exception as e:
        print(f"FAIL  {name}: {e}")
        return False


print("=== 1. Which models does each service offer? ===")
for label, base, key in [("LLM", P.LLM_BASE_URL, P.LLM_API_KEY),
                         ("ASR", P.ASR_BASE_URL, P.ASR_API_KEY),
                         ("TTS", P.TTS_BASE_URL, P.TTS_API_KEY)]:
    show_models(label, base, key)

print("\n=== 2. Live tests ===")
step("LLM answers", lambda: P.chat([{"role": "user", "content": "Say hello in five words."}]))

audio = {}
def tts_test():
    audio["data"] = P.synthesize("Hello, this is a test of the smart box.", "en")
    return f"{len(audio['data'])} bytes of audio"
step("TTS makes speech", tts_test)

def asr_test():
    pcm = P.to_pcm_s16_16k(audio["data"])
    return repr(P.transcribe(pcm, "en"))
if "data" in audio:
    step("ASR understands that speech (should say 'hello this is a test...')", asr_test)
else:
    print("SKIP  ASR test (needs working TTS first)")
