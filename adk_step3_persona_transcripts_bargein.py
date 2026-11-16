"""ADK STEP 3 — persona, transcripts, barge-in, turn_complete, error handling.

The genai step 3, rebuilt on ADK:

    uv run uvicorn adk_step3_persona_transcripts_bargein:app --port 8000

Protocol (adds JSON text frames to step 2's binary audio frames):
    server -> browser : {"type":"transcript","role":"user"|"mira","text":"..."}
                        {"type":"interrupted"}
                        {"type":"turn_complete"}
                        {"type":"error","message":"..."}
"""
import asyncio
import json
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # BEFORE importing google.adk

from fastapi import FastAPI, WebSocket
from fastapi.staticfiles import StaticFiles
from google.adk.agents import Agent, LiveRequestQueue
from google.adk.agents.run_config import StreamingMode
from google.adk.models import Gemini
from google.adk.runners import RunConfig, Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from persona import SYSTEM_INSTRUCTION  # 1. persona (same file as the genai build)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("adk3")

MODEL = os.getenv("LIVE_MODEL", "gemini-3.1-flash-live-preview")
VOICE = os.getenv("LIVE_VOICE", "Aoede")
APP_NAME = os.getenv("APP_NAME", "my-live-agent")
AGENT_ROLE = "mira"  # label the copied frontend uses for the agent's transcript lines
HERE = Path(__file__).resolve().parent

speech = types.SpeechConfig(
    voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE))
)

agent = Agent(
    model=Gemini(model=MODEL, speech_config=speech),
    name="mira",
    instruction=SYSTEM_INSTRUCTION,  # 1. persona: ADK -> system_instruction for you
)
session_service = InMemorySessionService()
runner = Runner(app_name=APP_NAME, agent=agent, session_service=session_service)

RUN_CONFIG = RunConfig(
    streaming_mode=StreamingMode.BIDI,
    response_modalities=["AUDIO"],
    speech_config=speech,
    # 2. Transcripts. ADK 2.14 already defaults both to ON; we say it explicitly
    #    (genai: input_/output_audio_transcription in LiveConnectConfig).
    input_audio_transcription=types.AudioTranscriptionConfig(),
    output_audio_transcription=types.AudioTranscriptionConfig(),
)

app = FastAPI(title="adk step 3 · persona + transcripts + barge-in")


async def send_json(websocket: WebSocket, payload: dict) -> None:
    await websocket.send_text(json.dumps(payload))


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()
    log.info("browser connected -> starting ADK live session (%s, voice %s)", MODEL, VOICE)

    session = await session_service.create_session(app_name=APP_NAME, user_id="listener")
    live_request_queue = LiveRequestQueue()

    # Duplicate rule state, per connection: have we already sent FRAGMENTS for this speaker's
    # current utterance? (ADK sends fragments, then one full-text "finished" event.)
    sent_fragments = {"user": False, AGENT_ROLE: False}

    async def forward_transcript(role: str, tr: types.Transcription | None) -> None:
        if tr is None or not tr.text:
            return
        if not tr.finished:                       # a fragment -> forward and remember
            sent_fragments[role] = True
            await send_json(websocket, {"type": "transcript", "role": role, "text": tr.text})
        else:                                     # the full-text event that ends the utterance
            if not sent_fragments[role]:          # no fragments came (e.g. user speech on this model)
                await send_json(websocket, {"type": "transcript", "role": role, "text": tr.text})
            sent_fragments[role] = False          # utterance over -> reset for the next one

    async def upstream():
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                log.info("browser disconnected")
                return
            if chunk := msg.get("bytes"):
                live_request_queue.send_realtime(
                    types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                )

    async def handle(event) -> None:
        """One ADK event -> zero or more frames to the browser."""
        # 4. Errors that ADK reports as events (not exceptions).
        if event.error_code or event.error_message:
            log.error("model error: %s %s", event.error_code, event.error_message)
            await send_json(websocket, {"type": "error",
                                        "message": f"{event.error_code}: {event.error_message}"})
            return

        await forward_transcript("user", event.input_transcription)
        await forward_transcript(AGENT_ROLE, event.output_transcription)

        if event.content and event.content.parts:
            for part in event.content.parts:
                if part.inline_data and part.inline_data.data:
                    await websocket.send_bytes(part.inline_data.data)  # 24 kHz voice

        # 3. Barge-in: the server already stopped; the browser must drop buffered audio.
        if event.interrupted:
            log.info("interrupted by the user")
            sent_fragments[AGENT_ROLE] = False    # the agent's final text event may never come
            await send_json(websocket, {"type": "interrupted"})

        # Reply finished. Newer live models can send several turns per prompt:
        # IN_PROGRESS = more is coming, so don't close the line yet.
        if event.turn_complete and event.interaction_status != types.InteractionStatus.IN_PROGRESS:
            await send_json(websocket, {"type": "turn_complete"})

    async def downstream():
        async for event in runner.run_live(
            user_id=session.user_id,
            session_id=session.id,
            live_request_queue=live_request_queue,
            run_config=RUN_CONFIG,
        ):
            await handle(event)
        log.info("run_live ended (Live session closed)")

    up = asyncio.create_task(upstream(), name="upstream")
    down = asyncio.create_task(downstream(), name="downstream")
    done, pending = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)

    live_request_queue.close()                    # tell ADK we're done sending
    if down in pending:
        await asyncio.wait({down}, timeout=2)     # let run_live close Gemini cleanly
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)

    # 4. Surface a crash to the browser instead of going silent.
    for task in (up, down):
        if task.done() and not task.cancelled() and (exc := task.exception()):
            log.error("%s failed: %r", task.get_name(), exc)
            try:
                await send_json(websocket, {"type": "error",
                                            "message": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass  # browser already gone
    log.info("connection closed")


app.mount("/", StaticFiles(directory=HERE / "frontend", html=True), name="frontend")
