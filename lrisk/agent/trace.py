"""Append-only JSONL trace of every step: model calls, tool calls, approvals, compaction, budget.
Read a trace to replay what the agent did and why. Later you can map these events to OpenTelemetry spans."""
import json
import threading
import time
from pathlib import Path
from typing import Callable


class Tracer:
    def __init__(self, path: "str | Path | None", on_event: "Callable[[dict], None] | None" = None):
        """on_event: optional listener called with every event, in order (the web UI uses it to stream a run)."""
        self.path = Path(path) if path else None
        self.events: list[dict] = []
        self.on_event = on_event
        self._lock = threading.Lock()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, kind: str, **data):
        ev = {"t": round(time.time(), 3), "kind": kind, **data}
        with self._lock:
            self.events.append(ev)
            if self.path:
                with self.path.open("a") as f:
                    f.write(json.dumps(ev, default=str) + "\n")
            if self.on_event:  # inside the lock so listeners see events in the same order as the trace
                self.on_event(ev)
