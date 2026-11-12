"""STEP 2 — real voice: browser mic -> Gemini -> browser speakers.

Same three verbs as step 1, but now:
  - the input is a continuous STREAM of mic audio (not one typed message), and
  - sending and receiving must happen AT THE SAME TIME (full duplex),
    so they run as two concurrent asyncio tasks.

    uv run uvicorn step2_voice_server:app --port 8000
    open http://localhost:8000  — headphones on — tap the mic and talk

Browser <-> this server protocol (what the copied frontend expects):
    browser -> server : binary frames = 16 kHz, 16-bit mono PCM from the mic
    server -> browser : binary frames = 24 kHz, 16-bit mono PCM of the agent's voice
"""
import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, WebSocket
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types

MODEL = os.getenv("LIVE_MODEL", "gemini-3.1-flash-live-preview")
VOICE = os.getenv("LIVE_VOICE", "Aoede")

CONFIG = types.LiveConnectConfig(
    response_modalities=["AUDIO"],
    speech_config=types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE)
        )
    ),
)

# Live API / Bidirectional streaming is available under v1alpha
client = genai.Client(http_options=types.HttpOptions(api_version="v1alpha"))
app = FastAPI(title="step 2 · voice")
HERE = Path(__file__).resolve().parent


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()  # the BROWSER socket

    # One Gemini Live session per browser connection.
    async with client.aio.live.connect(model=MODEL, config=CONFIG) as session:

        async def upstream():
            """Browser mic -> Gemini. Runs until the browser disconnects."""
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    return
                chunk = msg.get("bytes")
                if chunk:
                    # Audio is a STREAM -> send_realtime_input.
                    # (send_client_content is for seeding history; used for mic audio
                    #  the model never responds — the classic "dead air" bug.)
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                    )
            # Note: we never say "the user finished talking". Gemini's built-in
            # voice-activity detection (VAD) decides when your turn ended.

        async def downstream():
            """Gemini voice -> browser speakers. Runs for the whole conversation."""
            while True:  # <- THE gotcha: receive() is per-turn; loop it forever
                async for msg in session.receive():
                    sc = msg.server_content
                    if sc and sc.model_turn:
                        for part in sc.model_turn.parts or []:
                            if part.inline_data and part.inline_data.data:
                                await websocket.send_bytes(part.inline_data.data)

        # Run both directions at once. When either ends (browser left, or an error),
        # cancel the other — leaving the `async with` closes the Gemini session.
        up = asyncio.create_task(upstream())
        down = asyncio.create_task(downstream())
        _, pending = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()


# Serve the browser client (copied from live-dj/frontend) at http://localhost:8000
app.mount("/", StaticFiles(directory=HERE / "frontend", html=True), name="frontend")