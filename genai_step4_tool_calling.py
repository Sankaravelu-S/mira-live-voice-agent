"""STEP 4 — give the agent abilities (function calling). This is the finished raw build.

Adds to step 3 (look for "STEP 4" comments):
  - CONFIG gets `tools` = the declarations from tools.py
  - Gemini sends a `tool_call` message when the model wants a tool
  - we run each call, forward any browser command as {"type":"play",...},
    and send ALL results back with session.send_tool_response()
    (until we do, the model is waiting — so handlers must be instant)

    uv run uvicorn step4_tools_server:app --port 8000

Try: "what time is it?"  ·  "play something chill"  ·  "skip this"  ·  "pause"

Protocol (adds one message to step 3):
    server -> browser : {"type":"play","action":"playlist"|"skip"|"pause","value":...}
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
from tools import TOOL_DECLARATIONS, dispatch_tool

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("step4")

MODEL = os.getenv("LIVE_MODEL", "gemini-3.1-flash-live-preview")
VOICE = os.getenv("LIVE_VOICE", "Aoede")
AGENT_ROLE = "mira"  # the label the copied frontend uses for the agent's transcript lines

CONFIG = types.LiveConnectConfig(
    response_modalities=["AUDIO"],
    system_instruction=SYSTEM_INSTRUCTION,
    speech_config=types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE)
        )
    ),
    input_audio_transcription=types.AudioTranscriptionConfig(),
    output_audio_transcription=types.AudioTranscriptionConfig(),
    tools=[types.Tool(function_declarations=TOOL_DECLARATIONS)],  # STEP 4: the tool list
)

# Live API / Bidirectional streaming is available under v1alpha
client = genai.Client(http_options=types.HttpOptions(api_version="v1alpha"))
app = FastAPI(title="step 4 · tools")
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

            async def handle_tool_call(tool_call: types.LiveServerToolCall):
                """STEP 4: the model asked for one or more tools."""
                responses = []
                for fc in tool_call.function_calls or []:
                    args = dict(fc.args or {})
                    log.info("tool call: %s(%s)", fc.name, args)
                    command, result = dispatch_tool(fc.name, args)
                    if command:  # UI tool -> tell the browser to act
                        await send_json(websocket, {"type": "play", **command})
                    # The `id` ties each result to its call (the model may call several at once).
                    responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result))
                # Hand ALL results back in one go; the model then carries on speaking.
                await session.send_tool_response(function_responses=responses)

            async def handle(msg: types.LiveServerMessage):
                """One message from Gemini -> zero or more frames to the browser."""
                if msg.tool_call:  # STEP 4 — top-level field, so check BEFORE server_content
                    await handle_tool_call(msg.tool_call)
                    return
                if msg.tool_call_cancellation:  # user interrupted before the result was used
                    log.info("tool calls cancelled: %s", msg.tool_call_cancellation.ids)
                    return
                
                sc = msg.server_content
                if sc is None:
                    return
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
                if sc.interrupted:
                    log.info("interrupted by the user")
                    await send_json(websocket, {"type": "interrupted"})
                if sc.turn_complete:
                    await send_json(websocket, {"type": "turn_complete"})

            async def downstream():
                empty_turns = 0
                while True:
                    got = 0
                    async for msg in session.receive():
                        got += 1
                        await handle(msg)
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
            for task in done:
                if exc := task.exception():
                    log.error("%s failed: %r", task.get_name(), exc)
                    await send_json(websocket, {"type": "error",
                                                "message": f"{type(exc).__name__}: {exc}"})
    except Exception as exc:
        log.exception("Live session error")
        try:
            await send_json(websocket, {"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        except Exception:
            pass
    log.info("connection closed")


# Music files for the play tools. Must be mounted BEFORE "/".
if (HERE / "assets").exists():
    app.mount("/assets", StaticFiles(directory=HERE / "assets"), name="assets")
app.mount("/", StaticFiles(directory=HERE / "frontend", html=True), name="frontend")