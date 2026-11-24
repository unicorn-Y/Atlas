# Atlas Python SDK

Install from the repository root with `pip install -e sdk/python`. The `atlas` CLI must be on `PATH`.

```python
from atlas_sdk import Atlas

result = Atlas().run("Reply with a JSON object containing ok=true.", output_schema={
    "type": "object", "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"], "additionalProperties": False,
})
print(result.structured)
```

`Atlas.stream(prompt, cwd=...)` yields JSONL event dictionaries. Save `result.session_id` and pass it to
`Atlas.resume(session_id, prompt)` to continue that conversation.

See [`examples/run.py`](examples/run.py) and [`examples/stream.py`](examples/stream.py).

For long-lived JSON-RPC sessions driven by a desktop client, use [`AppServer`](../../docs/app-server-protocol.md) and see [`examples/app_server.py`](examples/app_server.py). The app-server contract, versioning, events, errors, and its boundary with ACP are documented in the protocol guide.

## Harness session facade

`atlas_sdk.harness.AtlasHarness` is the DSH-shaped high-level surface over the same
app-server transport: reusable `Session` handles, a `RunResult` carrying root events
and session-tree notifications, `final_response` / `finish_reason` projections, and
notification subscriptions (`subscribe_notifications`, `subscribe_session_notifications`)
plus server→client requests (`next_request`, `respond`, `respond_error`).

```python
from atlas_sdk.harness import AtlasHarness, AtlasHarnessConfig

with AtlasHarness(AtlasHarnessConfig(workspace="C:/work")) as harness:
    session = harness.start_session()
    result = session.run("Summarize today's changes.")
    print(result.final_response, result.finish_reason)
    conversation_id = session.conversation_id  # persist; use resume_session later
```

Atlas app-server session ids are runtime handles over a durable conversation.
Persist `Session.conversation_id` and call `harness.resume_session(conversation_id)`
to continue that conversation in a new process. `session/query`, subagent
notifications and per-resource remote policy are tracked separately in the parity
ledger; this facade exposes only what the current app-server protocol serves.
