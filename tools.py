from datetime import datetime

TOOL_DECLARATIONS = [
    {
        "name": "get_current_time",
        "description": "Get the current local date and time. Use whenever the user asks the time or date.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "play_music",
        "description": "Start playing music of a given mood or genre, e.g. 'dream pop', 'lofi', 'chill'.",
        "parameters": {
            "type": "object",
            "properties": {"mood": {"type": "string", "description": "the mood or genre to play"}},
            "required": ["mood"],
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

def get_current_time(args: dict):
    now = datetime.now().astimezone()
    return None, {"datetime": now.strftime("%A %d %B %Y, %I:%M %p"), "utc_offset": now.strftime("%z")}

def play_music(args: dict):
    return {"action": "playlist", "value": args.get("mood", "")}, {"result": "ok"}

def skip_track(args: dict):
    return {"action": "skip"}, {"result": "ok"}

def pause_music(args: dict):
    return {"action": "pause"}, {"result": "ok"}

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