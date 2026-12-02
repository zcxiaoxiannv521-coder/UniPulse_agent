"""Optional local operator handoff; never log a real sender's identifier."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from conversation_store import conversation_scope


def capture_sender(body, bot_id, *, authenticated):
    target = os.getenv("UNIPULSE_IDENTITY_CAPTURE", "").strip()
    if not target or not authenticated:
        return False
    try:
        scope = json.loads(conversation_scope(body, bot_id))
    except ValueError:
        return False
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        # First private sender only. Operator must remove the file to capture another.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump({"bot_id": scope[0], "sender_userid": scope[1],
                   "source": "authenticated_sdk_private_message",
                   "received_at": datetime.now(timezone.utc).isoformat()}, output)
    return True
