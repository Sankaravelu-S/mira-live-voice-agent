"""STEP 1 — talk to the Gemini Live API from the terminal (no browser, no mic).

Goal: learn the three verbs of every Live app — CONNECT, SEND, RECEIVE —
without any audio plumbing in the way.

    uv run python step1_text_chat.py

You type, the model answers in VOICE. We print the transcript of what it said
and save the audio of each reply to reply_N.wav so you can listen to it.
"""
import asyncio
import os
import wave

from dotenv import load_dotenv

load_dotenv()  # must run BEFORE genai.Client() so GOOGLE_API_KEY is in the environment

from google import genai
from google.genai import types

MODEL = os.getenv("LIVE_MODEL", "gemini-3.1-flash-live-preview")
VOICE = os.getenv("LIVE_VOICE", "Aoede")

# The session config is fixed at connect time — you can't change it mid-session.
CONFIG = types.LiveConnectConfig(
    # Live models answer in AUDIO (not text)...
    response_modalities=["AUDIO"],
    speech_config=types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE)
        )
    ),
    # ...so ask the server to ALSO send a text transcript of what it said.
    output_audio_transcription=types.AudioTranscriptionConfig(),
)


def save_wav(path: str, pcm: bytes) -> None:
    """Gemini speaks raw PCM: 16-bit, mono, 24 kHz. Wrap it in a WAV header so players can open it."""
    with wave.open(path, "wb") as w:
        w.setnchannels(1)       # mono
        w.setsampwidth(2)       # 16-bit = 2 bytes per sample
        w.setframerate(24000)   # 24 kHz
        w.writeframes(pcm)


async def main() -> None:
    # Live API / Bidirectional streaming is available under v1alpha
    client = genai.Client(http_options=types.HttpOptions(api_version="v1alpha"))


    # 1. CONNECT — opens ONE long-lived WebSocket to Gemini. Everything happens inside it.
    async with client.aio.live.connect(model=MODEL, config=CONFIG) as session:
        print(f"connected to {MODEL} (voice {VOICE}). Type a message, empty line to quit.")
        turn = 0

        while True:  # the conversation loop: one pass = one exchange
            # input() blocks; run it in a thread so the event loop (and the socket) stay alive.
            text = (await asyncio.to_thread(input, "\nyou   > ")).strip()
            if not text:
                break

            # 2. SEND — realtime input is how a live conversation is fed (text, audio or video).
            await session.send_realtime_input(text=text)

            # 3. RECEIVE — receive() yields the messages of ONE model reply, then STOPS.
            #    That's why we're inside `while True`: next turn, we call it again.
            turn += 1
            audio = bytearray()
            print("agent > ", end="", flush=True)

            async for msg in session.receive():
                sc = msg.server_content
                if sc is None:  # setup / usage-metadata messages — nothing to show
                    continue
                # transcript arrives a few words at a time
                if sc.output_transcription and sc.output_transcription.text:
                    print(sc.output_transcription.text, end="", flush=True)
                # audio arrives as many small chunks of 24 kHz PCM
                if sc.model_turn:
                    for part in sc.model_turn.parts or []:
                        if part.inline_data and part.inline_data.data:
                            audio.extend(part.inline_data.data)
                if sc.turn_complete:
                    print()  # the loop ends by itself right after this message

            path = f"reply_{turn}.wav"
            save_wav(path, bytes(audio))
            # 24000 samples/sec × 2 bytes = 48000 bytes per second of audio
            print(f"        ({len(audio) / 48000:.1f}s of audio saved to {path})")


if __name__ == "__main__":
    asyncio.run(main())