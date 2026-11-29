# Atlas TypeScript/JavaScript client

Source package for `@atlas/client`. It speaks the same two contracts as the
Python SDK and the desktop app:

- **App-server protocol v1** (`initialize`, `session/start`, `session/prompt`,
  approvals, input requests) over any duplex transport;
- **Runtime Event Protocol 1.2** (`/ws/chat`) with run control, sequence
  tracking and bounded gap repair through `GET /api/runtime/runs/{id}/events`;
- a small REST client for conversations, models and run-event replay.

The package is source-only in this repository. It is **not published to npm**
(vendor registry publishing is external); consume it with a workspace link or
bundle the `src` tree.

```ts
import {
  AtlasRuntimeClient, AtlasAppServer, WebSocketJsonRpcTransport,
} from '@atlas/client';

const runtime = await new AtlasRuntimeClient({ baseUrl: 'http://127.0.0.1:8765' }).connect();
runtime.onAgentEvent((frame) => console.log(frame.sequence, frame.event));
runtime.startRun({ runId: 'run-1', content: 'Summarize the diff', model: 'deepseek-chat' });

const appServer = new AtlasAppServer(new WebSocketJsonRpcTransport(socket));
await appServer.initialize();
const session = await appServer.startSession({ workspace: 'C:/work' });
await appServer.prompt(session.session_id, 'List the failing tests', {
  onEvent: (event) => console.log(event.type),
});
```

## Transports

| Transport | Use |
| --- | --- |
| `WebSocketJsonRpcTransport` | app-server relayed over WebSocket (desktop / remote) |
| `MessagePortJsonRpcTransport` | embedded renderer ↔ relay over `MessagePort` |
| custom `JsonRpcTransport` | stdio/pipe adapter, Electron IPC, test doubles |

## Checks

```bash
node_modules/.bin/tsc -p sdk/typescript/tsconfig.json --noEmit
node_modules/.bin/vitest run --root sdk/typescript
```