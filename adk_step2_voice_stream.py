"""ADK STEP 2 — real voice: browser mic -> ADK -> Gemini -> ADK -> browser speakers.

The genai step-2 server, rebuilt on ADK. Same browser, same two directions at once:

    uv run uvicorn adk_step2_voice_server:app --port 8000
    open http://localhost:8000  — headphones on — tap the mic and talk

Browser <-> this server protocol (what the copied frontend expects):
    browser -> server : binary frames = 16 kHz, 16-bit mono PCM from the mic
    server -> browser : binary frames = 24 kHz, 16-bit mono PCM of the agent's voice

What ADK replaced vs genai step 2:
    live.connect() ... session.send_realtime_input(audio=)  ->  LiveRequestQueue.send_realtime(...)
    `while True: async for msg in session.receive()`        ->  one `async for event in runner.run_live()`
"""
import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # BEFORE importing google.adk: it reads GOOGLE_API_KEY from the environment

from fastapi import FastAPI, WebSocket
from fastapi.staticfiles import StaticFiles
from google.adk.agents import Agent, LiveRequestQueue
from google.adk.agents.run_config import StreamingMode
from google.adk.models import Gemini
from google.adk.runners import RunConfig, Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

MODEL = os.getenv("LIVE_MODEL")
VOICE = os.getenv("LIVE_VOICE")
APP_NAME = os.getenv("APP_NAME")
HERE = Path(__file__).resolve().parent

speech = types.SpeechConfig(
    voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE))
)

# These three objects are created ONCE at start-up and shared by every browser connection.
agent = Agent(
    model=Gemini(model=MODEL, speech_config=speech),
    name="mira",
    instruction=(
        "You are Mira, a warm voice assistant. Always reply in English. "
        "Keep replies to one or two short sentences. No markdown, lists or emojis."
    ),
)
session_service = InMemorySessionService()
runner = Runner(app_name=APP_NAME, agent=agent, session_service=session_service)

RUN_CONFIG = RunConfig(
    streaming_mode=StreamingMode.BIDI,       # full duplex: it can listen while it speaks
    response_modalities=["AUDIO"],
    speech_config=speech,
)

app = FastAPI(title="adk step 2 · voice")


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()  # the BROWSER socket

    # Per browser connection: one ADK session (the conversation) + one queue (the way in).
    session = await session_service.create_session(app_name=APP_NAME, user_id="listener")
    live_request_queue = LiveRequestQueue()

    async def upstream():
        """Browser mic -> the queue. ADK sends whatever is on the queue to Gemini."""
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            if chunk := msg.get("bytes"):
                # Audio is a STREAM -> send_realtime (not send_content, which is for whole messages).
                live_request_queue.send_realtime(
                    types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                )
        # We never say "the user finished talking": Gemini's voice-activity detection decides.

    async def downstream():
        """Gemini voice -> browser speakers. ONE loop for the whole conversation."""
        async for event in runner.run_live(
            user_id=session.user_id,
            session_id=session.id,
            live_request_queue=live_request_queue,
            run_config=RUN_CONFIG,
        ):
            if event.content and event.content.parts:
                for part in event.content.parts:
                    if part.inline_data and part.inline_data.data:
                        await websocket.send_bytes(part.inline_data.data)  # 24 kHz voice

    # Run both directions at once; when either ends (browser left, or an error), stop the other.
    up = asyncio.create_task(upstream())
    down = asyncio.create_task(downstream())
    _, pending = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
    live_request_queue.close()  # tell ADK we're done sending...
    if down in pending:
        await asyncio.wait({down}, timeout=2)  # ...and give run_live a moment to close Gemini cleanly
    for task in pending:
        task.cancel()  # whatever is still running gets cancelled (no-op for finished tasks)


# The browser client (copied from live-dj/frontend) at http://localhost:8000
app.mount("/", StaticFiles(directory=HERE / "frontend", html=True), name="frontend")