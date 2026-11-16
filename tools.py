import json
from pathlib import Path
from datetime import datetime

TOOL_DECLARATIONS = [
    {
        "name": "get_current_time",
        "description": "Get the current local date and time. Use whenever the user asks the time or date.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "play_music",
        "description": "Play a track. Pass a mood, a track title or an artist name.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "mood, title or artist to play"}},
            "required": ["query"],
        },
    },
    {
        "name": "skip_track",
        "description": "Skip to the next track.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "pause_music",
        "description": "Pause the music, or resume it if it is paused.",
        "parameters": {"type": "object", "properties": {}},
    },
]

TRACKS = json.loads((Path(__file__).parent / "assets" / "tracks.json").read_text())

def _norm(text: str) -> str:
    """Lower-case, drop punctuation, collapse spaces: 'Porcelain,  Blue-Attic' -> 'porcelain blue attic'."""
    return " ".join("".join(c if c.isalnum() else " " for c in text.lower()).split())


def _score(q: str, field: str, weight: int) -> int:
    """Two-way match: the query is inside the field, OR the field is inside the query."""
    f = _norm(field)
    return weight if f and (q in f or f in q) else 0


def find_tracks(query: str) -> list[dict]:
    """Match a mood, title or artist. Best match first.

    Works for 'porcelain', 'the blue attic', 'dream pop' AND for the long form the model
    often sends, 'porcelain by the blue attic' (title and artist in one string).
    """
    q = _norm(query)
    if not q:
        return []
    scored = []
    for t in TRACKS:
        s = _score(q, t["title"], 3) + _score(q, t["artist"], 2) + _score(q, t["mood"], 1)
        if s:
            scored.append((s, t))
    scored.sort(key=lambda pair: -pair[0])  # stable: ties keep catalogue order
    return [t for _, t in scored]

def play_music(args: dict):
    query = args.get("query", "")
    matches = find_tracks(query)
    if not matches:
        # Nothing matched: say so, and tell the model what does exist.
        return None, {"result": "not_found",
                      "available": [f'{t["title"]} by {t["artist"]} ({t["mood"]})' for t in TRACKS]}
    track = matches[0]
    # The browser gets the exact track; the model gets what's playing.
    return ({"action": "track", "value": track["title"]},
            {"result": "ok", "now_playing": f'{track["title"]} by {track["artist"]}'})

def skip_track(args: dict):
    return {"action": "skip"}, {"result": "ok"}

def pause_music(args: dict):
    return {"action": "pause"}, {"result": "ok"}

def get_current_time(args: dict):
    now = datetime.now().astimezone()
    return None, {"datetime": now.strftime("%A %d %B %Y, %I:%M %p"), "utc_offset": now.strftime("%z")}

HANDLERS = {
    "get_current_time": get_current_time,
    "play_music": play_music,
    "skip_track": skip_track,
    "pause_music": pause_music,
}

def dispatch_tool(name: str, args: dict):
    handler = HANDLERS.get(name)
    if handler is None:
        return None, {"error": f"unknown tool: {name}"}
    try:
        return handler(args)
    except Exception as exc:
        return None, {"error": f"{type(exc).__name__}: {exc}"}