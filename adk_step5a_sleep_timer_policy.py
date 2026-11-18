"""ADK STEP 5a — a sleep timer (part 1 of step 5: sleep timer + policy gate).

Adds to ADK step 4 (look for "STEP 5a" comments):
  - a fifth tool, set_sleep_timer(minutes). Like skip/pause it pushes a command to
    this session's browser bridge; the BROWSER runs the countdown and fades the music.
  - one instruction line so the model knows when to call it

    uv run uvicorn adk_step5_sleep_timer_policy:app --port 8000

Try: "play paper lamp"  ·  "stop the music in one minute"

Protocol (adds to step 4):
    server -> browser : {"type":"play","action":"sleep_timer","value":<minutes>}
"""
import asyncio
import json
import logging
import os
from datetime import datetime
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
from google.adk.tools import ToolContext
from google.genai import types

from persona import SYSTEM_INSTRUCTION
from tools import TRACKS, find_tracks  # the catalogue + matching are reused from the genai build

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("adk5")

MODEL = os.getenv("LIVE_MODEL", "gemini-3.1-flash-live-preview")
VOICE = os.getenv("LIVE_VOICE", "Aoede")
APP_NAME = os.getenv("APP_NAME", "my-live-agent")
AGENT_ROLE = "mira"
HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------- STEP 4: the bridge
# session.id -> a queue of commands for THAT user's browser. One queue per connection,
# so two people can never control each other's music.
BRIDGES: dict[str, asyncio.Queue] = {}


def push_to_browser(tool_context: ToolContext, command: dict) -> None:
    """Called from inside a tool: drop a UI command on this session's queue."""
    queue = BRIDGES.get(tool_context.session.id)
    if queue is None:
        log.warning("no browser bridge for session %s", tool_context.session.id)
        return
    queue.put_nowait(command)  # instant, never blocks the tool


# ---------------------------------------------------------------- STEP 4: the tools
# ADK builds the declaration from: function NAME, type hints, and DOCSTRING.
# (genai: hand-written TOOL_DECLARATIONS dicts + a dispatch_tool() lookup.)
# `tool_context` is injected by ADK and hidden from the model.
# Tools must be async-fast: the model's voice waits for the return value.

async def get_current_time() -> dict:
    """Get the current local date and time. Use whenever the user asks the time or date."""
    now = datetime.now().astimezone()
    return {"datetime": now.strftime("%A %d %B %Y, %I:%M %p"), "utc_offset": now.strftime("%z")}


async def play_music(query: str, tool_context: ToolContext) -> dict:
    """Play a track.

    Args:
        query: a mood, a track title or an artist name to play.
    """
    matches = find_tracks(query)
    if not matches:
        # Nothing matched: tell the model what DOES exist so it can offer those.
        return {"result": "not_found",
                "available": [f'{t["title"]} by {t["artist"]} ({t["mood"]})' for t in TRACKS]}
    track = matches[0]
    push_to_browser(tool_context, {"action": "track", "value": track["title"]})  # -> browser
    return {"result": "ok", "now_playing": f'{track["title"]} by {track["artist"]}'}  # -> model


async def skip_track(tool_context: ToolContext) -> dict:
    """Skip to the next track."""
    push_to_browser(tool_context, {"action": "skip"})
    return {"result": "ok"}


async def pause_music(tool_context: ToolContext) -> dict:
    """Pause the music, or resume it if it is paused."""
    push_to_browser(tool_context, {"action": "pause"})
    return {"result": "ok"}


async def set_sleep_timer(minutes: int, tool_context: ToolContext) -> dict:
    """Set a sleep timer that fades the music out after some minutes.

    Args:
        minutes: how many minutes from now to fade the music out.
    """
    # STEP 5a: the server doesn't wait — the browser counts down and fades.
    # ADK turns the model's 30.0 into the int 30 because of the `int` hint.
    push_to_browser(tool_context, {"action": "sleep_timer", "value": minutes})
    return {"result": "ok", "minutes": minutes}


# ---------------------------------------------------------------- agent / runner
speech = types.SpeechConfig(
    voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE))
)

# STEP 5a: added here, not in persona.py, so the genai build stays unchanged.
SLEEP_NOTE = """
- When the listener asks to stop the music after some time ("in thirty minutes",
  "sleep timer"), call set_sleep_timer with the number of minutes.
"""

agent = Agent(
    model=Gemini(model=MODEL, speech_config=speech),
    name="mira",
    instruction=SYSTEM_INSTRUCTION + SLEEP_NOTE,                                     # STEP 5a
    tools=[get_current_time, play_music, skip_track, pause_music, set_sleep_timer],  # STEP 5a
)
session_service = InMemorySessionService()
runner = Runner(app_name=APP_NAME, agent=agent, session_service=session_service)

RUN_CONFIG = RunConfig(
    streaming_mode=StreamingMode.BIDI,
    response_modalities=["AUDIO"],
    speech_config=speech,
    input_audio_transcription=types.AudioTranscriptionConfig(),
    output_audio_transcription=types.AudioTranscriptionConfig(),
)

app = FastAPI(title="adk step 5a · sleep timer")


async def send_json(websocket: WebSocket, payload: dict) -> None:
    await websocket.send_text(json.dumps(payload))


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()
    log.info("browser connected -> starting ADK live session (%s, voice %s)", MODEL, VOICE)

    session = await session_service.create_session(app_name=APP_NAME, user_id="listener")
    live_request_queue = LiveRequestQueue()

    # STEP 4: open this session's bridge BEFORE run_live starts, so a tool can never miss it.
    bridge: asyncio.Queue = asyncio.Queue()
    BRIDGES[session.id] = bridge

    sent_fragments = {"user": False, AGENT_ROLE: False}

    async def forward_transcript(role: str, tr: types.Transcription | None) -> None:
        if tr is None or not tr.text:
            return
        if not tr.finished:
            sent_fragments[role] = True
            await send_json(websocket, {"type": "transcript", "role": role, "text": tr.text})
        else:
            if not sent_fragments[role]:
                await send_json(websocket, {"type": "transcript", "role": role, "text": tr.text})
            sent_fragments[role] = False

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

    async def bridge_to_browser():
        """STEP 4: commands queued by tools -> the browser, as {"type":"play",...}."""
        while True:
            command = await bridge.get()
            log.info("-> browser: %s", command)
            await send_json(websocket, {"type": "play", **command})

    async def handle(event) -> None:
        if event.error_code or event.error_message:
            log.error("model error: %s %s", event.error_code, event.error_message)
            await send_json(websocket, {"type": "error",
                                        "message": f"{event.error_code}: {event.error_message}"})
            return

        # STEP 4: tool activity shows up as events. ADK ALREADY ran the tool and
        # answered Gemini; we only log it (genai: handle_tool_call + send_tool_response).
        for fc in event.get_function_calls():
            log.info("tool call: %s(%s)", fc.name, dict(fc.args or {}))
        for fr in event.get_function_responses():
            log.info("tool result: %s -> %s", fr.name, fr.response)

        await forward_transcript("user", event.input_transcription)
        await forward_transcript(AGENT_ROLE, event.output_transcription)

        if event.content and event.content.parts:
            for part in event.content.parts:
                if part.inline_data and part.inline_data.data:
                    await websocket.send_bytes(part.inline_data.data)

        if event.interrupted:
            log.info("interrupted by the user")
            sent_fragments[AGENT_ROLE] = False
            await send_json(websocket, {"type": "interrupted"})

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

    tasks = [
        asyncio.create_task(upstream(), name="upstream"),
        asyncio.create_task(downstream(), name="downstream"),
        asyncio.create_task(bridge_to_browser(), name="bridge"),
    ]
    down = tasks[1]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

        live_request_queue.close()
        if not down.done():
            await asyncio.wait({down}, timeout=2)
        for task in tasks:
            task.cancel()  # no-op for finished tasks
        await asyncio.gather(*tasks, return_exceptions=True)

        for task in tasks:
            if not task.cancelled() and (exc := task.exception()):
                log.error("%s failed: %r", task.get_name(), exc)
                try:
                    await send_json(websocket, {"type": "error",
                                                "message": f"{type(exc).__name__}: {exc}"})
                except Exception:
                    pass  # browser already gone
    finally:
        BRIDGES.pop(session.id, None)  # STEP 4: no leftover queue for a closed session
        log.info("connection closed")


# Music files for the play tools. Must be mounted BEFORE "/".
if (HERE / "assets").exists():
    app.mount("/assets", StaticFiles(directory=HERE / "assets"), name="assets")
app.mount("/", StaticFiles(directory=HERE / "frontend", html=True), name="frontend")