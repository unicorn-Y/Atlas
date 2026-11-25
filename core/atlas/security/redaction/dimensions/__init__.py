"""Per-dimension redaction passes for :mod:`atlas.security.redaction.engine`.

Each module owns one redaction dimension (approval display, browser input,
headers, structured values, ...). The engine imports them rather than
re-implementing the logic, so a rule lives in exactly one place.
"""