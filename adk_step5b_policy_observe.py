"""ADK STEP 5b — a policy gate that only WATCHES (part 2 of step 5).

Adds to ADK step 5a (look for "STEP 5b" comments):
  - policy_gate(tool, args, tool_context): ADK calls it BEFORE every tool call.
    In 5b it only observes: it logs the call, tells the browser, and returns None,
    which means "go ahead, run the tool".
  - Agent(before_tool_callback=policy_gate)
  - the bridge now carries whole JSON messages, because the gate sends a new kind:
        {"type":"action","tool":...,"args":{...},"status":"allowed"}

    uv run uvicorn adk_step5b_policy_observe:app --port 8000

Try: "what time is it?"  ·  "play paper lamp"  ·  "skip"  -> each one appears in the action log
"""
import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

load_dotenv()  # BEFORE importing google.adk

from fastapi import FastAPI, WebSocket
from fastapi.staticfiles import StaticFiles
from google.adk.agents import Agent, LiveRequestQueue
from google.adk.agents.run_config import StreamingMode
from google.adk.models import Gemini
from google.adk.runners import RunConfig, Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools import BaseTool, ToolContext
from google.genai import types

from persona import SYSTEM_INSTRUCTION
from tools import TRACKS, find_tracks  # the catalogue + matching are reused from the genai build

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("adk5b")

MODEL = os.getenv("LIVE_MODEL", "gemini-3.1-flash-live-preview")
VOICE = os.getenv("LIVE_VOICE", "Aoede")
APP_NAME = os.getenv("APP_NAME", "my-live-agent")
AGENT_ROLE = "mira"
HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------- the bridge
# session.id -> a queue of JSON messages for THAT user's browser.
# STEP 5b: the queue now holds WHOLE messages ({"type":"play",...} and {"type":"action",...}),
# because the policy gate also sends to the browser, not only the tools.
BRIDGES: dict[str, asyncio.Queue] = {}


def send_to_browser(tool_context: ToolContext, message: dict) -> None:
    """STEP 5b: queue any JSON message for this session's browser (used by tools AND the gate)."""
    queue = BRIDGES.get(tool_context.session.id)
    if queue is None:
        log.warning("no browser bridge for session %s", tool_context.session.id)
        return
    queue.put_nowait(message)  # instant, never blocks


def push_to_browser(tool_context: ToolContext, command: dict) -> None:
    """Called from inside a tool: a music command -> {"type":"play", ...}. (Tools are unchanged.)"""
    send_to_browser(tool_context, {"type": "play", **command})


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


# ---------------------------------------------------------------- STEP 5b: the policy gate
# ADK calls this BEFORE EVERY tool call, with these exact keyword names.
#   return None  -> the tool runs (5b: always)
#   return dict  -> the tool is SKIPPED and the dict goes to the model (5c: block)
#   edit `args`  -> the tool runs with the changed args            (5d: rewrite)
async def policy_gate(tool: BaseTool, args: dict[str, Any],
                      tool_context: ToolContext) -> Optional[dict]:
    log.info("policy: %s(%s) -> allowed", tool.name, args)
    send_to_browser(tool_context, {"type": "action", "tool": tool.name,
                                   "args": dict(args), "status": "allowed"})
    return None  # observe only: let the tool run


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
    before_tool_callback=policy_gate,                                                # STEP 5b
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

app = FastAPI(title="adk step 5b · policy gate (observe)")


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
        """Messages queued by tools AND the gate -> the browser, in order."""
        while True:
            message = await bridge.get()
            log.info("-> browser: %s", message)
            await send_json(websocket, message)  # STEP 5b: already a whole message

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