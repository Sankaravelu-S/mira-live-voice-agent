"""ADK STEP 5c — quiet mode, set by voice; the policy gate BLOCKS music while it's on.

Adds to ADK step 5b (look for "STEP 5c" comments):
  - QUIET_UNTIL: per-session variable = the time quiet mode ends (expires by itself)
  - set_quiet(minutes): stores it, STOPS the music, shows "quiet until ..." in the browser
  - clear_quiet(): resets it; Mira then asks if the listener wants music
  - policy_gate BLOCKS the music tools (play / skip / pause) while quiet mode is on;
    ADK skips the tool and gives the block dict to the model, so Mira explains it
  - "quiet" means NO MUSIC. Mira keeps talking normally.

    uv run uvicorn adk_step5c_quiet_mode:app --port 8000

Try: "play paper lamp" -> "be quiet for an hour" -> "play porcelain" (blocked)
     -> "clear quiet mode" -> "yes" (music again)

Protocol (adds to 5b):
    server -> browser : {"type":"play","action":"stop"}
                        {"type":"quiet","minutes":60,"until":"05:58 PM"}   (minutes 0 = cleared)
"""
import asyncio
import json
import logging
import os
import time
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
log = logging.getLogger("adk5c")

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


# ---------------------------------------------------------------- STEP 5c: quiet mode state
# session.id -> the time (time.time()) when quiet mode ENDS. Per session, like BRIDGES,
# so one listener's quiet mode never silences another. An end time instead of True/False
# means it expires by itself: no timer task, no cleanup.
QUIET_UNTIL: dict[str, float] = {}


def quiet_seconds_left(tool_context: ToolContext) -> float:
    """0 when quiet mode is off (never set, cleared, or expired)."""
    return max(0.0, QUIET_UNTIL.get(tool_context.session.id, 0.0) - time.time())


def clock(ts: float) -> str:
    """A time as the listener would say it, e.g. '05:58 PM' (the SERVER's local clock)."""
    return datetime.fromtimestamp(ts).strftime("%I:%M %p")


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


async def set_quiet(minutes: int, tool_context: ToolContext) -> dict:
    """STEP 5c: Quiet mode: stop the music now and play no music for some minutes.
    Use when the listener asks for quiet or quiet hours ("be quiet for an hour").

    Args:
        minutes: how long quiet mode lasts, in minutes (an hour = 60).
    """
    if minutes < 1:
        return {"result": "error", "reason": "minutes must be at least 1; ask how long."}
    until = time.time() + minutes * 60
    QUIET_UNTIL[tool_context.session.id] = until                      # the variable
    push_to_browser(tool_context, {"action": "stop"})                  # music off NOW
    send_to_browser(tool_context, {"type": "quiet", "minutes": minutes, "until": clock(until)})
    return {"result": "ok", "quiet_until": clock(until), "minutes": minutes}


async def clear_quiet(tool_context: ToolContext) -> dict:
    """STEP 5c: End quiet mode early ("clear / remove / stop quiet hours")."""
    was_on = QUIET_UNTIL.pop(tool_context.session.id, None) is not None
    send_to_browser(tool_context, {"type": "quiet", "minutes": 0})
    return {"result": "cleared" if was_on else "was_not_on",
            "next": "Quiet mode is off. Ask the listener if they'd like some music."}


# ---------------------------------------------------------------- the policy gate
# ADK calls policy_gate BEFORE EVERY tool call, with these exact keyword names.
#   return None  -> the tool runs
#   return dict  -> the tool is SKIPPED and the dict goes to the model     (STEP 5c)
#   edit `args`  -> the tool runs with the changed args                    (5d)
# STEP 5c: ALL music tools are blocked in quiet mode, so "pause" can't resume the music
# and "skip" can't start the queue. Time, sleep timer and clear_quiet always pass.
MUSIC_TOOLS = {"play_music", "skip_track", "pause_music"}


async def policy_gate(tool: BaseTool, args: dict[str, Any],
                      tool_context: ToolContext) -> Optional[dict]:

    def verdict(status: str, reason: str = "") -> None:
        """Report the decision: to the terminal and to this session's action log."""
        log.info("policy: %s(%s) -> %s %s", tool.name, args, status, reason)
        send_to_browser(tool_context, {"type": "action", "tool": tool.name,
                                       "args": dict(args), "status": status, "reason": reason})

    # STEP 5c — BLOCK. Returning a dict means the music tool NEVER runs, so no "play"
    # command exists. The dict goes to the model as the tool's answer; Mira explains it.
    left = quiet_seconds_left(tool_context)
    if tool.name in MUSIC_TOOLS and left > 0:
        until = clock(QUIET_UNTIL[tool_context.session.id])
        verdict("blocked", f"quiet mode until {until}")
        return {"result": "blocked",
                "reason": f"Quiet mode is on until {until} (about {max(1, round(left / 60))} "
                          "more minutes), so no music can be played or changed. Tell the "
                          "listener gently; they can ask you to clear quiet mode."}

    verdict("allowed")
    return None  # let the tool run


# STEP 5c: what "quiet" means, and "policy lives in code": Mira always TRIES the tool.
QUIET_NOTE = """
Quiet mode:
- "Quiet", "quiet hours" or "be quiet for ..." means NO MUSIC. It does NOT mean you stop
  talking: keep answering the listener normally.
- When the listener asks for quiet for some time, call set_quiet with the minutes, then
  confirm until when, using the time the tool returns.
- When the listener asks to clear, remove or end quiet mode, call clear_quiet, then ask
  whether they'd like some music.
- When the listener asks for music (play, skip, pause, resume), always call the tool.
  Never refuse on your own: the radio's policy system decides. If a tool result says
  "blocked", tell the listener gently, in your own words, with the time it ends.
"""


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
    instruction=SYSTEM_INSTRUCTION + SLEEP_NOTE + QUIET_NOTE,                        # STEP 5c
    tools=[get_current_time, play_music, skip_track, pause_music, set_sleep_timer,
           set_quiet, clear_quiet],                                                  # STEP 5c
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

app = FastAPI(title="adk step 5c · quiet mode + policy gate (block)")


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
        BRIDGES.pop(session.id, None)      # STEP 4: no leftover queue for a closed session
        QUIET_UNTIL.pop(session.id, None)  # STEP 5c: quiet mode ends with the session
        log.info("connection closed")


# Music files for the play tools. Must be mounted BEFORE "/".
if (HERE / "assets").exists():
    app.mount("/assets", StaticFiles(directory=HERE / "assets"), name="assets")
app.mount("/", StaticFiles(directory=HERE / "frontend", html=True), name="frontend")