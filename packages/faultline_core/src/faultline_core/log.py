"""The events faultline writes on stdout: one JSON object per line."""

import json


def log(event: str, **fields: object) -> None:
    # Flushed per line, so the long-running `faultline-alerts` reaches the journal as events happen.
    print(json.dumps({"event": event, **fields}, separators=(",", ":")), flush=True)
