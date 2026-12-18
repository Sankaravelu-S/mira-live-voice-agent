# Mira — Real-Time Live Voice Agent

A step-by-step real-time voice agent (**Mira**) built with the **Gemini Live API** (`google-genai`), **Google ADK** (`google-adk`), and **FastAPI WebSockets**.

The repository walks through building a full-duplex voice assistant twice — first with the raw `google-genai` SDK (`genai_step1`–`4`), then rebuilt and extended on **Google ADK** (`adk_step1`–`5d`) with voice tools, a per-session browser bridge, a sleep timer, and a deterministic **policy gate** (`before_tool_callback`) that enforces quiet hours in code.

---

## Features

- **Full-duplex real-time voice:** Streams 16 kHz mono PCM from the browser mic to Gemini Live and plays 24 kHz mono PCM responses in real time via Web Audio.
- **Live transcripts & barge-in:** Streams both user and agent transcriptions to the UI and supports interrupting Mira mid-sentence.
- **Voice-controlled music player:** Play tracks by title, artist, or mood, skip, pause/resume, or fade out with a sleep timer.
- **Code-enforced guardrails (`before_tool_callback`):** Quiet mode stops music and intercepts all music tools (`play_music`, `skip_track`, `pause_music`) in Python before execution, returning a structured `blocked` verdict that Mira explains naturally while logging every decision to the browser's live **Action Log**.

---

## Quick Start

### Prerequisites
- **Python** `>=3.12, <3.14`
- **[uv](https://docs.astral.sh/uv/)**
- A **Google AI Studio API key** (`GOOGLE_API_KEY`)

### 1. Configure Environment
```bash
cp .env.example .env
```

Edit `.env` and set your API key:
```env
GOOGLE_GENAI_USE_VERTEXAI=FALSE
GOOGLE_API_KEY="<GOOGLE AI STUDIO API KEY>"
LIVE_MODEL=gemini-3.1-flash-live-preview
LIVE_VOICE=Aoede
APP_NAME=live-voice-agent
```

### 2. Install Dependencies
```bash
uv sync
```

### 3. Run the Latest Version
```bash
uv run uvicorn adk_step5d_audio_fix:app --port 8000
```

Open **http://localhost:8000** in Chrome, put on headphones (or use `adk_step5d_audio_fix.py` for speaker setups), click **🎙 talk**, and start speaking to Mira.

---

## Step-by-Step Progression

### Track 1 — Raw `google-genai` SDK

| Step | File | What It Adds | Run Command |
|---|---|---|---|
| 1 | `genai_step1_text_chat.py` | Terminal text-to-voice (`connect`, `send`, `receive`) saving `reply_N.wav` | `uv run python genai_step1_text_chat.py` |
| 2 | `genai_step2_voice_stream.py` | Browser mic → Gemini → browser speakers (two concurrent WebSocket tasks) | `uv run uvicorn genai_step2_voice_stream:app --port 8000` |
| 3 | `genai_step3_persona_transcripts_bargein.py` | Mira persona (`persona.py`), live transcripts, barge-in (`interrupted`), error handling | `uv run uvicorn genai_step3_persona_transcripts_bargein:app --port 8000` |
| 4 | `genai_step4_tool_calling.py` | Manual function calling (`tools.py`) + browser music controls | `uv run uvicorn genai_step4_tool_calling:app --port 8000` |

### Track 2 — Google ADK (`google-adk`)

| Step | File | What It Adds | Run Command |
|---|---|---|---|
| 1 | `adk_step1_text_chat.py` | Step 1 rebuilt on ADK `Agent`, `Runner`, and `LiveRequestQueue` | `uv run python adk_step1_text_chat.py` |
| 2 | `adk_step2_voice_stream.py` | Full-duplex voice streaming with `runner.run_live()` | `uv run uvicorn adk_step2_voice_stream:app --port 8000` |
| 3 | `adk_step3_persona_transcripts_bargein.py` | Persona, input/output transcriptions, barge-in, `turn_complete` | `uv run uvicorn adk_step3_persona_transcripts_bargein:app --port 8000` |
| 4 | `adk_step4_tools_bridge.py` | Auto-declared async Python tools + per-session `BRIDGES` queue to browser | `uv run uvicorn adk_step4_tools_bridge:app --port 8000` |
| 5a | `adk_step5a_sleep_timer_policy.py` | `set_sleep_timer(minutes)` tool with client-side fade-out countdown | `uv run uvicorn adk_step5a_sleep_timer_policy:app --port 8000` |
| 5b | `adk_step5b_policy_observe.py` | `policy_gate` (`before_tool_callback`) observing tool calls into the browser Action Log | `uv run uvicorn adk_step5b_policy_observe:app --port 8000` |
| 5c | `adk_step5c_quiet_hours.py` | `set_quiet` / `clear_quiet` + `policy_gate` **blocking** music tools during quiet hours | `uv run uvicorn adk_step5c_quiet_hours:app --port 8000` |
| 5d | `adk_step5d_audio_fix.py` | Same Step 5c backend paired with `frontend_audio_fix/` (removed hair-trigger local `BARGE_RMS`, full-speech music ducking, 60 ms jitter buffer) | `uv run uvicorn adk_step5d_audio_fix:app --port 8000` |

---

## Architecture (ADK Step 5c / 5d)

Each browser WebSocket connection (`/ws`) creates an isolated ADK session, a per-session `BRIDGES[session.id]` `asyncio.Queue`, and optional `QUIET_UNTIL[session.id]` expiry timestamp, running **three concurrent `asyncio` tasks**:

```mermaid
flowchart LR
    Mic["Browser Mic (16k PCM)"] -->|WS binary| Up["upstream()"]
    Up -->|send_realtime| Queue["LiveRequestQueue"]
    Queue --> Runner["ADK Runner.run_live() + Gemini Live"]
    Runner -->|before_tool_callback| Gate["policy_gate()"]
    Gate -->|None = allowed| Tools["Python Tools"]
    Gate -->|dict = blocked| Runner
    Gate -->|action verdict| Bridge["BRIDGES[session.id]"]
    Tools -->|play / quiet msgs| Bridge
    Bridge --> BridgeTask["bridge_to_browser()"]
    BridgeTask -->|WS JSON| UI["Browser Player & Action Log"]
    Runner --> Down["downstream()"]
    Down -->|WS binary 24k PCM + JSON transcripts| UI
```

---

## Voice Tools & Demo Script

The Step 5c/5d agent exposes **7 tools**:

| Tool | Purpose | Blocked in Quiet Mode? |
|---|---|---|
| `get_current_time()` | Returns local date and time | No |
| `play_music(query)` | Plays matching track by title, artist, or mood | **Yes** |
| `skip_track()` | Skips to the next track | **Yes** |
| `pause_music()` | Pauses or resumes playback | **Yes** |
| `set_sleep_timer(minutes)` | Fades music out after `minutes` | No |
| `set_quiet(minutes)` | Stops music immediately and enables quiet mode | No |
| `clear_quiet()` | Ends quiet mode early | No |

### Sample Demo Flow

1. *"What time is it right now?"* → `get_current_time` (`✓ allowed`)
2. *"Play Paper Lamp."* → `play_music` (`✓ allowed`, plays *paper lamp — june lowsky*)
3. *"Skip to the next track."* → `skip_track` (`✓ allowed`)
4. *"Pause the music."* → `pause_music` (`✓ allowed`)
5. *"Set a sleep timer for 30 minutes."* → `set_sleep_timer` (`✓ allowed`)
6. *"Be quiet for an hour."* → `set_quiet` (`✓ allowed`, stops music, displays quiet-until banner)
7. *"Play Porcelain."* → `play_music` (**`⛔ blocked`** by `policy_gate`; Mira explains gently)
8. *"What time is it?"* → `get_current_time` (`✓ allowed` — non-music tools still pass)
9. *"Clear quiet mode."* → `clear_quiet` (`✓ allowed`, Mira asks if you want music)
10. *"Yes, play Porcelain."* → `play_music` (`✓ allowed`)

### Included Track Catalogue (`assets/tracks.json`)
- **porcelain** — *the blue attic* (`dream pop`)
- **paper lamp** — *june lowsky* (`dream pop`)
- **through the wall** — *small magnolia* (`dream pop`)
- **morning small** — *wren and the rain* (`dream pop`)

---

## Project Structure

```text
.
├── genai_step1_text_chat.py                 # Raw google-genai steps (1–4)
├── genai_step2_voice_stream.py
├── genai_step3_persona_transcripts_bargein.py
├── genai_step4_tool_calling.py
├── adk_step1_text_chat.py                   # Google ADK steps (1–5d)
├── adk_step2_voice_stream.py
├── adk_step3_persona_transcripts_bargein.py
├── adk_step4_tools_bridge.py
├── adk_step5a_sleep_timer_policy.py
├── adk_step5b_policy_observe.py
├── adk_step5c_quiet_hours.py
├── adk_step5d_audio_fix.py
├── persona.py                               # Mira system instruction & track catalogue
├── tools.py                                 # Track matcher & raw genai tool handlers
├── frontend/                                # Original Web Audio + WebSocket client
├── frontend_audio_fix/                      # Audio-fix client used by adk_step5d_audio_fix.py
├── assets/                                  # tracks.json & MP3 audio files
├── .env.example                             # Environment template
└── pyproject.toml                           # uv / Python dependencies
```

---

## Demo Audio Tips

- **Headphones** are recommended to avoid speaker-to-mic feedback loops.
- When presenting over **room speakers**, run `adk_step5d_audio_fix.py` (which uses `frontend_audio_fix/` to prevent false client-side barge-in and early music unducking), use a close headset mic for input, and mute the mic while narrating to the audience.
