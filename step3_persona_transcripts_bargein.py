"""STEP 3 — make it an agent you can see and interrupt.

Adds to step 2:
  1. a PERSONA (system_instruction from persona.py)
  2. TRANSCRIPTS of both sides, sent to the browser as JSON text frames
  3. BARGE-IN: when you talk over the agent, Gemini sends `interrupted`;
     we forward it so the browser drops the audio it has queued up
  4. ERROR HANDLING + LOGGING, so a failure shows up instead of silent dead air

    uv run uvicorn step3_persona_server:app --port 8000

Protocol (adds JSON text frames to step 2's binary audio frames):
    server -> browser : {"type":"transcript","role":"user"|"mira","text":"..."}
                        {"type":"interrupted"}
                        {"type":"error","message":"..."}
"""
import asyncio
import json
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, WebSocket
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types

from persona import SYSTEM_INSTRUCTION

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("step3")

MODEL = os.getenv("LIVE_MODEL", "gemini-3.1-flash-live-preview")
VOICE = os.getenv("LIVE_VOICE", "Aoede")
AGENT_ROLE = "mira"  # the label the copied frontend uses for the agent's transcript lines

CONFIG = types.LiveConnectConfig(
    response_modalities=["AUDIO"],
    system_instruction=SYSTEM_INSTRUCTION,                         # 1. persona
    speech_config=types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE)
        )
    ),
    input_audio_transcription=types.AudioTranscriptionConfig(),   # 2. what YOU said
    output_audio_transcription=types.AudioTranscriptionConfig(),  # 2. what IT said
)

# Live API / Bidirectional streaming is available under v1alpha
client = genai.Client(http_options=types.HttpOptions(api_version="v1alpha"))
app = FastAPI(title="step 3 · persona + transcripts + barge-in")
HERE = Path(__file__).resolve().parent


async def send_json(websocket: WebSocket, payload: dict) -> None:
    await websocket.send_text(json.dumps(payload))


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()
    log.info("browser connected -> opening Live session (%s, voice %s)", MODEL, VOICE)
    try:
        async with client.aio.live.connect(model=MODEL, config=CONFIG) as session:

            async def upstream():
                while True:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        log.info("browser disconnected")
                        return
                    if chunk := msg.get("bytes"):
                        await session.send_realtime_input(
                            audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                        )

            async def handle(msg: types.LiveServerMessage):
                """One message from Gemini -> zero or more frames to the browser."""
                sc = msg.server_content
                if sc is None:
                    return
                # Transcripts arrive in small fragments, a few words at a time.
                if sc.input_transcription and sc.input_transcription.text:
                    await send_json(websocket, {"type": "transcript", "role": "user",
                                                "text": sc.input_transcription.text})
                if sc.output_transcription and sc.output_transcription.text:
                    await send_json(websocket, {"type": "transcript", "role": AGENT_ROLE,
                                                "text": sc.output_transcription.text})
                if sc.model_turn:
                    for part in sc.model_turn.parts or []:
                        if part.inline_data and part.inline_data.data:
                            await websocket.send_bytes(part.inline_data.data)
                # 3. Barge-in. The server already stopped generating; the browser must
                #    also throw away audio it has buffered but not played yet.
                if sc.interrupted:
                    log.info("interrupted by the user")
                    await send_json(websocket, {"type": "interrupted"})

            async def downstream():
                empty_turns = 0
                while True:
                    got = 0
                    async for msg in session.receive():
                        got += 1
                        await handle(msg)
                    # receive() returning NOTHING (twice) means Gemini closed the session —
                    # without this check the loop would spin forever on a dead socket.
                    empty_turns = empty_turns + 1 if got == 0 else 0
                    if empty_turns >= 2:
                        log.info("Live session closed by the server")
                        return

            up = asyncio.create_task(upstream(), name="upstream")
            down = asyncio.create_task(downstream(), name="downstream")
            done, pending = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            # 4. Surface a crash to the browser instead of going silent.
            for task in done:
                if exc := task.exception():
                    log.error("%s failed: %r", task.get_name(), exc)
                    await send_json(websocket, {"type": "error",
                                                "message": f"{type(exc).__name__}: {exc}"})
    except Exception as exc:  # e.g. bad API key, wrong model name — fails at connect()
        log.exception("Live session error")
        try:
            await send_json(websocket, {"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        except Exception:
            pass
    log.info("connection closed")


# Serve the browser client (copied from live-dj/frontend) at http://localhost:8000
app.mount("/", StaticFiles(directory=HERE / "frontend", html=True), name="frontend")