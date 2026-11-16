import asyncio
import os
import wave

from dotenv import load_dotenv

load_dotenv()  # BEFORE importing google.adk: it reads GOOGLE_API_KEY from the environment

from google.adk.agents import Agent, LiveRequestQueue
from google.adk.agents.run_config import StreamingMode
from google.adk.models import Gemini
from google.adk.runners import RunConfig, Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

MODEL = os.getenv("LIVE_MODEL")
VOICE = os.getenv("LIVE_VOICE")
APP_NAME = os.getenv("APP_NAME")

# The voice, described once and used in two places below.
speech = types.SpeechConfig(
    voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE))
)

# 1. THE AGENT — who it is. (genai: `system_instruction` inside the config.)
agent = Agent(
    model=Gemini(model=MODEL, speech_config=speech),
    name="mira",
    instruction=(
        "You are Mira, a warm voice assistant. Always reply in English. "
        "Keep replies to one or two short sentences. No markdown, lists or emojis."
    ),
)

# 2. THE RUNNER — runs the agent and keeps the conversation history.
session_service = InMemorySessionService()
runner = Runner(app_name=APP_NAME, agent=agent, session_service=session_service)

# 3. THE RUN CONFIG — how the live session behaves. (genai: the rest of LiveConnectConfig.)
RUN_CONFIG = RunConfig(
    streaming_mode=StreamingMode.BIDI,          # full-duplex live session
    response_modalities=["AUDIO"],              # it answers by speaking...
    speech_config=speech,
    output_audio_transcription=types.AudioTranscriptionConfig(),  # ...so ask for text of it too
)

def save_wav(path: str, pcm: bytes) -> None:
    """Gemini speaks raw PCM: 16-bit, mono, 24 kHz. Wrap it in a WAV header."""
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(pcm)

async def main() -> None:
    # A session is ADK's record of one conversation.
    session = await session_service.create_session(app_name=APP_NAME, user_id="me")
    # The queue is the pipe INTO the live session. Everything we send goes through it.
    live_request_queue = LiveRequestQueue()

    audio = bytearray()           # voice chunks of the reply being received
    turn_done = asyncio.Event()   # set by the reader when the agent finishes a reply
    printed_fragments = False     # did we already print this reply as fragments?

    async def reader() -> None:
        """RECEIVE: one continuous stream of events for the WHOLE conversation."""
        nonlocal printed_fragments
        async for event in runner.run_live(
            user_id=session.user_id,
            session_id=session.id,
            live_request_queue=live_request_queue,
            run_config=RUN_CONFIG,
        ):
            # ADK sends each transcript as fragments (finished=False), then once more as the
            # full text (finished=True). Print the fragments; print the full text only if
            # no fragments came, so the words appear exactly once.
            ot = event.output_transcription
            if ot and ot.text:
                if not ot.finished:
                    print(ot.text, end="", flush=True)
                    printed_fragments = True
                else:
                    if not printed_fragments:
                        print(ot.text, end="", flush=True)
                    printed_fragments = False
            # Voice arrives as chunks of 24 kHz PCM inside the event's content.
            if event.content and event.content.parts:
                for part in event.content.parts:
                    if part.inline_data and part.inline_data.data:
                        audio.extend(part.inline_data.data)
            if event.turn_complete:
                print()
                turn_done.set()

    reader_task = asyncio.create_task(reader())  # starts the live session in the background
    print(f"ready: {MODEL} (voice {VOICE}). Type a message, empty line to quit.")

    turn = 0
    while not reader_task.done():
        text = (await asyncio.to_thread(input, "\nyou   > ")).strip()
        if not text:
            break

        turn += 1
        audio.clear()
        turn_done.clear()
        print("agent > ", end="", flush=True)

        # SEND: put the user's message on the queue.
        live_request_queue.send_content(
            types.Content(role="user", parts=[types.Part.from_text(text=text)])
        )

        # Wait for the reply to finish, or for the reader to die (bad key, network...).
        waiter = asyncio.create_task(turn_done.wait())
        await asyncio.wait({waiter, reader_task}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if reader_task.done():
            break

        path = f"adk_reply_{turn}.wav"
        save_wav(path, bytes(audio))
        print(f"        ({len(audio) / 48000:.1f}s of audio saved to {path})")

    # Closing the queue tells ADK to end the live session; then the reader finishes.
    live_request_queue.close()
    try:
        await asyncio.wait_for(reader_task, timeout=10)  # re-raises the reader's error, if any
    except asyncio.TimeoutError:
        reader_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())