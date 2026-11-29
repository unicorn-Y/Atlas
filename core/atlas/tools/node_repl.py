"""Persistent Node.js REPL sessions (Atlas native).

One long-lived ``node`` child process per session key. The parent writes one
JSON object per line to the child's stdin::

    {"id": "<uuid>", "code": "<javascript>", "timeout_ms": 10000}

and the child answers with exactly one JSON line on stdout::

    {"id": "...", "ok": true, "value": ..., "stdout": "...", "stderr": "...",
     "error": null, "timed_out": false, "duration_ms": 3.1}

The child's bootstrap evaluates every snippet with ``node:vm`` in one
persistent context, so ``var``/``let``/``const`` declarations, functions and
classes stay visible to later calls on the same session. Each snippet may use
top-level ``await``; such a snippet is wrapped in an async function (which means
its own declarations are scoped to that call).

Behaviour reference: ZCode ``apps/zcode-cli/packages/core/src/tool/handlers/
node-repl.ts`` and ``@zcode/node-repl-host`` (MIT/Apache-2.0) for the
``{ok, value, stdout, stderr, error}`` result shape, the 64 KiB output bound
and the caller-supplied timeout. This module is Atlas-native: no upstream code
is vendored.

The subprocess is started in ``node --input-type=commonjs -e ...`` with the
active workspace as its working directory. Its environment is the scrubbed
Atlas child environment with every ``*_API_KEY`` / ``*_TOKEN`` / ``*_SECRET``
style variable removed, so the REPL cannot read model or gateway credentials.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

from atlas.tools.node_repl_browser import (
    MAX_RESPONSE_BYTES,
    BrowserBridgeError,
    BrowserFacade,
    browser_bridge_status,
)

logger = logging.getLogger(__name__)

#: Default per-call execution timeout, in seconds. ``evaluate`` and the tool
#: can override it; ``ATLAS_NODE_REPL_TIMEOUT_SECONDS`` changes the default.
DEFAULT_TIMEOUT_SECONDS = 10.0
#: Default number of live Node processes. ``close`` frees a slot.
DEFAULT_MAX_SESSIONS = 4
#: Output bound per stream. The child truncates at this many UTF-8 bytes and
#: the manager enforces the same bound again when reading the response.
MAX_OUTPUT_BYTES = 64 * 1024
#: Image protocol bound: ``nodeRepl.emitImage`` accepts at most this many
#: base64 data URLs per evaluation, each capped independently. Images never
#: ride in the text payload (the tool envelope turns them into media parts),
#: so the persisted transcript cannot grow megabytes of base64.
MAX_EMIT_IMAGES = 4
MAX_IMAGE_DATA_URL_CHARS = 512 * 1024
_PROTOCOL_EXTRA_BYTES = MAX_EMIT_IMAGES * MAX_IMAGE_DATA_URL_CHARS + 64 * 1024
#: Extra wait after the caller's timeout before the manager kills a child that
#: ignored the deadline (JSON serialization and scheduler jitter are included).
_RESPONSE_GRACE_SECONDS = 5.0
_TERMINATE_GRACE_SECONDS = 2.0
_READER_JOIN_SECONDS = 0.5
_EXEC_ATTEMPTS = 2
_TRUNCATION_MARKER = "\n...[truncated]"

_SECRET_SUFFIXES = (
    "_API_KEY",
    "_APIKEY",
    "_API_TOKEN",
    "_ACCESS_TOKEN",
    "_AUTH_TOKEN",
    "_TOKEN",
    "_SECRET",
    "_CLIENT_SECRET",
    "_PASSWORD",
    "_PASSWD",
    "_PRIVATE_KEY",
    "_CREDENTIAL",
    "_CREDENTIALS",
)
_SECRET_EXACT = frozenset({"ATLAS_API_KEY", "ATLAS_GATEWAY_KEY", "GATEWAY_RELAY_KEY"})
_DROP_ENV = frozenset({"NODE_OPTIONS", "NODE_PATH", "NODE_REPL_EXTERNAL_MODULE"})


class NodeReplError(Exception):
    """Base class for Node REPL failures."""


class NodeReplUnavailableError(NodeReplError):
    """No usable Node executable, or the child could not be started."""


class NodeReplSessionLimitError(NodeReplError):
    """Starting another session would exceed the manager's ``max_sessions``."""


class NodeReplProtocolError(NodeReplError):
    """The child emitted a line that is not this manager's protocol."""


@dataclass(frozen=True)
class NodeReplResult:
    """Outcome of one snippet evaluated in a persistent Node session."""

    session_id: str
    ok: bool
    value: Any
    stdout: str
    stderr: str
    error: dict[str, str] | None
    timed_out: bool
    duration_ms: float
    value_repr: str | None = None
    value_truncated: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    images: tuple[dict[str, str], ...] = ()
    bridge_calls: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "ok": self.ok,
            "value": self.value,
            "value_repr": self.value_repr,
            "value_truncated": self.value_truncated,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
            "error": self.error,
            "timed_out": self.timed_out,
            "duration_ms": self.duration_ms,
            "images": [dict(image) for image in self.images],
            "bridge_calls": self.bridge_calls,
        }


@dataclass(eq=False)
class _NodeSession:
    """Live Node subprocess plus the plumbing the manager needs."""

    session_id: str
    workspace: str
    process: subprocess.Popen
    events: queue.Queue
    eval_lock: threading.Lock
    readers: tuple[threading.Thread, ...]
    stderr_tail: list[str] = field(default_factory=list)
    last_used: float = field(default_factory=time.monotonic)
    alive: bool = True


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _creation_flags() -> int:
    if os.name != "nt":
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _is_secret_name(name: str) -> bool:
    upper = name.upper()
    return upper in _SECRET_EXACT or upper.endswith(_SECRET_SUFFIXES)


def _scrubbed_env(max_output_bytes: int) -> dict[str, str]:
    """Inherit the Atlas child environment, then remove credential variables."""
    try:
        from atlas.engine.tools.child_process_env import child_process_env

        env = child_process_env(strict_inheritance=True)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        env = {str(key): str(value) for key, value in os.environ.items()}
    for name in tuple(env):
        if _is_secret_name(name) or name.upper() in _DROP_ENV:
            env.pop(name, None)
    env["ATLAS_NODE_REPL_MAX_OUTPUT"] = str(max(1024, int(max_output_bytes)))
    return env


def _bound_text(text: str, max_bytes: int) -> tuple[str, bool]:
    """Clamp *text* to *max_bytes* of UTF-8, appending a truncation marker."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    marker_bytes = _TRUNCATION_MARKER.encode("utf-8")
    room = max(0, max_bytes - len(marker_bytes))
    prefix = encoded[:room].decode("utf-8", "ignore")
    return prefix + _TRUNCATION_MARKER, True


# The child bootstrap. It owns the JSON-line transport, the vm context and the
# console capture; the parent only parses its response lines. ``node:vm`` is not
# a security boundary (escaped code can reach the host process); the isolation
# here is a namespace boundary plus a scrubbed process environment.
_BOOTSTRAP = r"""
"use strict";
const vm = require("node:vm");
const readline = require("node:readline");
const util = require("node:util");
const { performance } = require("node:perf_hooks");

const MAX_OUTPUT = Math.max(
  1024,
  Number(process.env.ATLAS_NODE_REPL_MAX_OUTPUT || 65536) || 65536
);
const DEFAULT_TIMEOUT_MS = 10000;
const INITIAL_CWD = process.cwd();
const TRUNCATION_MARKER = "\n...[truncated]";

let capture = null;
const pending = [];

function pushBounded(bucket, text) {
  if (bucket.truncated) return;
  const encoded = Buffer.from(text, "utf8");
  const remaining = MAX_OUTPUT - bucket.bytes;
  if (encoded.length <= remaining) {
    bucket.parts.push(text);
    bucket.bytes += encoded.length;
    return;
  }
  const markerBytes = Buffer.byteLength(TRUNCATION_MARKER, "utf8");
  const room = Math.max(0, MAX_OUTPUT - markerBytes - bucket.bytes);
  if (room > 0) {
    const prefix = encoded.subarray(0, room);
    bucket.parts.push(prefix.toString("utf8"));
    bucket.bytes += prefix.length;
  }
  bucket.parts.push(TRUNCATION_MARKER);
  bucket.bytes += markerBytes;
  bucket.truncated = true;
}

function append(stream, text) {
  if (text === undefined || text === null) return;
  const value = String(text);
  if (capture === null) {
    pending.push({ stream, text: value });
    while (
      pending.reduce((sum, item) => sum + Buffer.byteLength(item.text, "utf8"), 0) >
        MAX_OUTPUT &&
      pending.length > 1
    ) {
      pending.shift();
    }
    return;
  }
  pushBounded(stream === "stderr" ? capture.stderr : capture.stdout, value);
}

const inspectOptions = {
  depth: 4,
  maxArrayLength: 100,
  maxStringLength: 10000,
  breakLength: 120,
  colors: false,
};

function formatArgs(args) {
  const parts = [];
  for (const item of args) {
    parts.push(typeof item === "string" ? item : util.inspect(item, inspectOptions));
  }
  return parts.join(" ");
}

const consoleApi = {
  log: (...args) => append("stdout", formatArgs(args)),
  info: (...args) => append("stdout", formatArgs(args)),
  debug: (...args) => append("stdout", formatArgs(args)),
  dir: (value, options) =>
    append(
      "stdout",
      util.inspect(value, {
        ...inspectOptions,
        ...(options && typeof options === "object" ? options : {}),
      })
    ),
  table: (value) => append("stdout", util.inspect(value, inspectOptions)),
  trace: (...args) => append("stderr", "Trace: " + formatArgs(args)),
  warn: (...args) => append("stderr", formatArgs(args)),
  error: (...args) => append("stderr", formatArgs(args)),
  assert: (condition, ...args) => {
    if (!condition) {
      append(
        "stderr",
        "Assertion failed" + (args.length > 0 ? ": " + formatArgs(args) : "")
      );
    }
  },
};

// --- image protocol -------------------------------------------------------
// ZCode's node_repl exposes nodeRepl.write + nodeRepl.emitImage. Atlas keeps
// the same pair inside the sandbox: emitImage accepts a base64 image data URL
// (or {dataUrl, name}) and returns it unchanged, while the parent strips the
// payload from the text result and projects it as a tool-result media part.
const MAX_IMAGES = 4;
const MAX_IMAGE_CHARS = 512 * 1024;
const IMAGE_DATA_URL = /^data:image\/(?:png|jpe?g|gif|webp|bmp);base64,[A-Za-z0-9+/=\r\n]+$/i;

function emitImage(value) {
  if (capture === null) {
    throw new Error("nodeRepl.emitImage can only be called while code is running");
  }
  let dataUrl = "";
  let name = "image";
  if (typeof value === "string") {
    dataUrl = value.trim();
  } else if (value && typeof value === "object") {
    dataUrl = String(value.dataUrl || value.data_url || value.url || "").trim();
    if (typeof value.name === "string" && value.name.trim()) {
      name = value.name.trim().slice(0, 120);
    }
  }
  if (!IMAGE_DATA_URL.test(dataUrl)) {
    throw new Error("emitImage requires a base64 data:image/(png|jpeg|gif|webp|bmp) URL");
  }
  if (dataUrl.length > MAX_IMAGE_CHARS) {
    throw new Error("emitImage image exceeds 512 KiB of base64 data");
  }
  if (capture.images.length >= MAX_IMAGES) {
    throw new Error("emitImage accepts at most 4 images per evaluation");
  }
  capture.images.push({ data_url: dataUrl, name });
  return value;
}

// --- browser bridge -------------------------------------------------------
// agent.browsers calls are answered by the Python parent (permissions, URL
// policy, tab caps live there). One request line per call; the parent replies
// on stdin with {type:"bridge_result"}, which bypasses the evaluation queue.
let bridgeSequence = 0;
const pendingBridge = new Map();
let currentRequestId = null;
const BRIDGE_TIMEOUT_MS = Math.max(
  1000,
  Number(process.env.ATLAS_NODE_REPL_BRIDGE_TIMEOUT_MS || 30000) || 30000
);

function bridgeCall(method, params) {
  if (currentRequestId === null) {
    return Promise.reject(
      new Error("agent.browsers can only be used while code is running")
    );
  }
  const name = String(method || "").trim();
  if (!name) return Promise.reject(new Error("browser method is required"));
  const bridgeId = "b" + ++bridgeSequence;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      pendingBridge.delete(bridgeId);
      reject(
        new Error(
          "browser bridge did not answer " + name + " within " + BRIDGE_TIMEOUT_MS + " ms"
        )
      );
    }, BRIDGE_TIMEOUT_MS);
    pendingBridge.set(bridgeId, { resolve, reject, timer, method: name });
    try {
      process.stdout.write(
        JSON.stringify({
          type: "bridge",
          id: currentRequestId,
          bridge_id: bridgeId,
          method: name,
          params: params && typeof params === "object" ? params : {},
        }) + "\n"
      );
    } catch (error) {
      clearTimeout(timer);
      pendingBridge.delete(bridgeId);
      reject(error);
    }
  });
}

function settleBridge(message) {
  const bridgeId = String((message && message.bridge_id) || "");
  const entry = pendingBridge.get(bridgeId);
  if (!entry) return;
  pendingBridge.delete(bridgeId);
  clearTimeout(entry.timer);
  if (message.ok) {
    entry.resolve(message.result === undefined ? null : message.result);
    return;
  }
  const shaped = new Error(
    String((message.error && message.error.message) || "browser bridge call failed")
  );
  if (message.error && message.error.code) shaped.code = String(message.error.code);
  entry.reject(shaped);
}

function settlePendingBridge(settleWith) {
  for (const [bridgeId, entry] of pendingBridge) {
    clearTimeout(entry.timer);
    entry.resolve(settleWith);
    pendingBridge.delete(bridgeId);
  }
}

const safeProcess = Object.freeze({
  cwd: () => INITIAL_CWD,
  env: Object.freeze({ ...process.env }),
  platform: process.platform,
  arch: process.arch,
  version: process.version,
  versions: Object.freeze({ ...process.versions }),
  pid: process.pid,
  argv: Object.freeze([process.execPath]),
  title: "atlas-node-repl",
  uptime: () => process.uptime(),
  memoryUsage: () => process.memoryUsage(),
  nextTick: (callback, ...args) => process.nextTick(callback, ...args),
});

function createSandbox() {
  const sandbox = {
  console: consoleApi,
  Buffer,
  URL,
  URLSearchParams,
  TextEncoder,
  TextDecoder,
  AbortController,
  AbortSignal,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  setImmediate,
  clearImmediate,
  queueMicrotask,
  structuredClone,
  atob: (value) => Buffer.from(String(value), "base64").toString("latin1"),
  btoa: (value) => Buffer.from(String(value), "latin1").toString("base64"),
  crypto: globalThis.crypto,
  fetch: typeof fetch === "function" ? fetch : undefined,
  performance,
  process: safeProcess,
  nodeRepl: Object.freeze({
    write: (value) => {
      append(
        "stdout",
        typeof value === "string" ? value : util.inspect(value, inspectOptions)
      );
      return value;
    },
    emitImage,
  }),
  agent: Object.freeze({
    browsers: Object.freeze({
      call: (method, params) => bridgeCall(method, params),
      listTabs: () => bridgeCall("listTabs", {}),
      openTab: (url) => bridgeCall("openTab", { url }),
      closeTab: (tabId) => bridgeCall("closeTab", { tabId }),
      goto: (tabId, url) => bridgeCall("goto", { tabId, url }),
      evaluate: (tabId, script) => bridgeCall("evaluate", { tabId, script }),
      screenshot: (tabId) => bridgeCall("screenshot", { tabId }),
    }),
  }),
  };
  return sandbox;
}

let sandbox = null;
let context = null;

function initContext(target) {
  vm.runInContext(
    "globalThis.globalThis = globalThis; " +
      "globalThis.global = globalThis; globalThis.self = globalThis;",
    target,
    { filename: "node_repl_bootstrap.js" }
  );
  vm.runInContext(
  `(function () {
    const stringify = JSON.stringify;
    function describe(value) {
      if (value === undefined) return { repr: "undefined" };
      if (typeof value === "bigint") return { json: stringify(value.toString() + "n") };
      if (typeof value === "symbol") return { repr: String(value) };
      if (typeof value === "function") {
        let text;
        try {
          text = Function.prototype.toString.call(value);
        } catch (error) {
          text = "[Function]";
        }
        return { repr: text.length > 2000 ? text.slice(0, 2000) + "..." : text };
      }
      try {
        const seen = new WeakSet();
        const json = stringify(value, function (key, item) {
          if (typeof item === "bigint") return item.toString() + "n";
          if (typeof item === "symbol") return String(item);
          if (typeof item === "function") {
            return "[Function " + (item.name || "anonymous") + "]";
          }
          if (item && typeof item === "object") {
            if (seen.has(item)) return "[Circular]";
            seen.add(item);
            if (Object.prototype.toString.call(item) === "[object Error]") {
              return { name: item.name, message: item.message, stack: item.stack };
            }
          }
          return item;
        });
        if (json === undefined) return { repr: String(value) };
        return { json };
      } catch (error) {
        let repr;
        try {
          repr = String(value);
        } catch (inner) {
          repr = "[unserializable value]";
        }
        return { repr };
      }
    }
    Object.defineProperty(globalThis, "__atlasReplEncode", {
      value: function (value) {
        const encoded = describe(value);
        return stringify({
          json: encoded.json === undefined ? null : encoded.json,
          repr: encoded.repr === undefined ? null : String(encoded.repr),
        });
      },
      enumerable: false,
      writable: false,
      configurable: false,
    });
  })();`,
    target,
    { filename: "node_repl_helpers.js" }
  );
  return target;
}

function resetKernel() {
  sandbox = createSandbox();
  context = initContext(vm.createContext(sandbox, { name: "atlas-node-repl" }));
}

resetKernel();

function shapeError(error, timedOut) {
  const shaped = {
    name: timedOut ? "TimeoutError" : "Error",
    message: "",
    stack: "",
  };
  if (error && typeof error === "object") {
    if (typeof error.name === "string" && !timedOut) shaped.name = error.name;
    shaped.message = String(error.message === undefined ? error : error.message);
    if (typeof error.stack === "string") shaped.stack = error.stack.slice(0, 8000);
  } else {
    shaped.message = String(error);
  }
  return shaped;
}

function isTimeoutError(error) {
  const message = String((error && error.message) || "");
  return (
    (error && (error.code === "ERR_SCRIPT_EXECUTION_TIMEOUT" ||
      error.name === "TimeoutError")) ||
    /^Script execution timed out/.test(message) ||
    /timed out after \d+ ms/.test(message)
  );
}

function prepareScript(code) {
  try {
    return new vm.Script(code, { filename: "node_repl.js" });
  } catch (error) {
    if (
      !error ||
      error.name !== "SyntaxError" ||
      !/await is only valid in async/.test(String(error.message))
    ) {
      throw error;
    }
    const trimmed = code.replace(/[;\s]+$/, "");
    try {
      // Prefer expression form so `await value` reports the awaited value, the
      // way a REPL does. Statement form below keeps multi-statement code working
      // but cannot expose an implicit completion value.
      return new vm.Script("(async () => (" + trimmed + "\n))();", {
        filename: "node_repl.js",
      });
    } catch (expressionError) {
      return new vm.Script("(async () => {\n" + code + "\n})();", {
        filename: "node_repl.js",
      });
    }
  }
}

function raceWithTimeout(promise, timeoutMs) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(
        Object.assign(
          new Error("node_repl execution timed out after " + timeoutMs + " ms"),
          { name: "TimeoutError" }
        )
      );
    }, timeoutMs);
    Promise.resolve(promise).then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        clearTimeout(timer);
        reject(error);
      }
    );
    // A raced call may settle after the timeout; keep that from becoming an
    // unhandled rejection that would take the REPL process down.
    Promise.resolve(promise).catch(() => {});
  });
}

function encodeValue(value) {
  try {
    sandbox.__atlasReplValue = value;
    const raw = vm.runInContext(
      "__atlasReplEncode(__atlasReplValue)",
      context,
      { filename: "node_repl_encode.js" }
    );
    sandbox.__atlasReplValue = undefined;
    const encoded = JSON.parse(raw);
    if (encoded.json === null || encoded.json === undefined) {
      return {
        value: null,
        repr: encoded.repr === null ? null : String(encoded.repr),
        truncated: false,
      };
    }
    const bytes = Buffer.byteLength(encoded.json, "utf8");
    if (bytes > MAX_OUTPUT) {
      return {
        value: null,
        repr: "<value omitted: " + bytes + " bytes>",
        truncated: true,
      };
    }
    return { value: JSON.parse(encoded.json), repr: null, truncated: false };
  } catch (error) {
    return { value: null, repr: "[unserializable value]", truncated: false };
  }
}

function newCapture() {
  const cap = {
    stdout: { parts: [], bytes: 0, truncated: false },
    stderr: { parts: [], bytes: 0, truncated: false },
    images: [],
  };
  if (pending.length > 0) {
    for (const item of pending.splice(0)) {
      pushBounded(item.stream === "stderr" ? cap.stderr : cap.stdout, item.text);
    }
  }
  return cap;
}

function writeResponse(payload) {
  process.stdout.write(JSON.stringify(payload) + "\n");
}

async function handleRequest(request) {
  const started = performance.now();
  const id = typeof request.id === "string" ? request.id : null;
  const code = typeof request.code === "string" ? request.code : "";
  if (!code.trim()) {
    writeResponse({
      id,
      ok: false,
      value: null,
      stdout: "",
      stderr: "",
      error: {
        name: "ValueError",
        message: "code must be a non-empty string",
        stack: "",
      },
      timed_out: false,
      duration_ms: 0,
    });
    return;
  }
  const requestedTimeout = Number(request.timeout_ms);
  const timeoutMs =
    Number.isFinite(requestedTimeout) && requestedTimeout > 0
      ? Math.max(1, Math.min(600000, Math.floor(requestedTimeout)))
      : DEFAULT_TIMEOUT_MS;
  if (request.fresh_kernel === true) {
    // ZCode's node_repl tool gives every js call a fresh kernel; bindings do
    // not leak between calls. Tabs (and the browser bridge) are parent state,
    // so a fresh kernel keeps its browser handles.
    resetKernel();
  }
  currentRequestId = id;
  capture = newCapture();
  let value;
  let error = null;
  let timedOut = false;
  try {
    const script = prepareScript(code);
    value = script.runInContext(context, {
      timeout: timeoutMs,
      displayErrors: true,
    });
    if (
      value &&
      (typeof value === "object" || typeof value === "function") &&
      typeof value.then === "function"
    ) {
      value = await raceWithTimeout(value, timeoutMs);
    }
  } catch (caught) {
    timedOut = isTimeoutError(caught);
    error = shapeError(caught, timedOut);
  }
  const encoded =
    error === null
      ? encodeValue(value)
      : { value: null, repr: null, truncated: false };
  const stdout = capture.stdout.parts.join("");
  const stderr = capture.stderr.parts.join("");
  const response = {
    id,
    ok: error === null,
    value: encoded.value,
    value_repr: encoded.repr,
    value_truncated: encoded.truncated,
    stdout,
    stderr,
    stdout_truncated: capture.stdout.truncated,
    stderr_truncated: capture.stderr.truncated,
    images: capture.images.slice(0, MAX_IMAGES),
    error,
    timed_out: timedOut,
    duration_ms: Math.round((performance.now() - started) * 1000) / 1000,
  };
  capture = null;
  currentRequestId = null;
  settlePendingBridge(null);
  writeResponse(response);
}

const reader = readline.createInterface({
  input: process.stdin,
  crlfDelay: Infinity,
});
let queue = Promise.resolve();
reader.on("line", (line) => {
  if (!line.trim()) return;
  let parsed = null;
  let parseError = null;
  try {
    parsed = JSON.parse(line);
  } catch (error) {
    parseError = error;
  }
  if (
    parseError === null &&
    parsed &&
    typeof parsed === "object" &&
    parsed.type === "bridge_result"
  ) {
    // Bridge answers are out-of-band: they settle a pending agent.browsers
    // promise and never enter the evaluation queue.
    settleBridge(parsed);
    return;
  }
  queue = queue
    .then(async () => {
      if (parseError !== null) {
        writeResponse({
          id: null,
          ok: false,
          value: null,
          stdout: "",
          stderr: "",
          error: {
            name: "ProtocolError",
            message: "each stdin line must be one JSON object",
            stack: "",
          },
          timed_out: false,
          duration_ms: 0,
        });
        return;
      }
      const request = parsed;
      if (!request || typeof request !== "object") {
        writeResponse({
          id: null,
          ok: false,
          value: null,
          stdout: "",
          stderr: "",
          error: {
            name: "ProtocolError",
            message: "command must be a JSON object",
            stack: "",
          },
          timed_out: false,
          duration_ms: 0,
        });
        return;
      }
      await handleRequest(request);
    })
    .catch((error) => {
      writeResponse({
        id: null,
        ok: false,
        value: null,
        stdout: "",
        stderr: "",
        error: shapeError(error, false),
        timed_out: false,
        duration_ms: 0,
      });
    });
});
reader.on("close", () => {
  queue.finally(() => process.exit(0));
});
"""


class NodeReplManager:
    """Thread-safe registry of long-lived, stateful Node.js sessions.

    Sessions are keyed by ``session_id`` and each owns one ``node`` process.
    Calls on the same session are serialized; different sessions run
    independently up to ``max_sessions``.
    """

    def __init__(
        self,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        default_timeout: float | None = None,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
        workspace_root: str | os.PathLike[str] | None = None,
        node_path: str | os.PathLike[str] | None = None,
        env: dict[str, str] | None = None,
        clock: Any = time.monotonic,
        fresh_kernel: bool | None = None,
        browser_bridge: Any = None,
        bridge_timeout: float = 30.0,
    ) -> None:
        if max_sessions < 1:
            raise ValueError("max_sessions must be at least 1")
        if max_output_bytes < 1024:
            raise ValueError("max_output_bytes must be at least 1024")
        if default_timeout is None:
            default_timeout = _env_float(
                "ATLAS_NODE_REPL_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS
            )
        if default_timeout <= 0:
            raise ValueError("default_timeout must be greater than zero")
        self._max_sessions = int(max_sessions)
        self._default_timeout = float(default_timeout)
        self._max_output_bytes = int(max_output_bytes)
        self._node_path = str(node_path) if node_path is not None else None
        self._env_overrides = dict(env or {})
        self._clock = clock
        if fresh_kernel is None:
            fresh_kernel = os.environ.get(
                "ATLAS_NODE_REPL_FRESH_KERNEL", ""
            ).strip().casefold() in {"1", "true", "yes", "on"}
        self._fresh_kernel = bool(fresh_kernel)
        if bridge_timeout <= 0:
            raise ValueError("bridge_timeout must be greater than zero")
        self._bridge_timeout = float(bridge_timeout)
        self.browser = BrowserFacade(browser_bridge)
        self._registry_lock = threading.RLock()
        self._sessions: dict[str, _NodeSession] = {}
        if workspace_root is None:
            self._workspace_root: Path | None = None
        else:
            self._workspace_root = self._normalize_workspace(workspace_root)

    # -- public API -----------------------------------------------------

    def evaluate(
        self,
        session_id: str,
        code: str,
        *,
        timeout: float | None = None,
        workspace: str | os.PathLike[str] | None = None,
        fresh_kernel: bool | None = None,
    ) -> NodeReplResult:
        """Evaluate *code* in the persistent session named *session_id*.

        ``fresh_kernel=True`` recreates the ``node:vm`` context for this call
        (ZCode's per-call kernel) while keeping the process, workspace and the
        browser facade attached. ``None`` uses the manager default
        (``ATLAS_NODE_REPL_FRESH_KERNEL`` or the constructor argument).
        """
        self._require_session_id(session_id)
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code must be a non-empty string")
        effective_timeout = self._default_timeout if timeout is None else float(timeout)
        if effective_timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        if workspace is not None:
            effective_workspace = str(self._normalize_workspace(workspace))
        elif self._workspace_root is not None:
            effective_workspace = str(self._workspace_root)
        else:
            effective_workspace = str(Path.cwd())
        last_error: Exception | None = None
        for _attempt in range(_EXEC_ATTEMPTS):
            session = self._obtain_session(session_id, effective_workspace)
            with session.eval_lock:
                if not _session_usable(session):
                    self._discard_session(session)
                    last_error = NodeReplError(
                        f"node repl session {session_id!r} is no longer running"
                    )
                    continue
                return self._run_locked(
                    session,
                    code,
                    effective_timeout,
                    self._fresh_kernel if fresh_kernel is None else bool(fresh_kernel),
                )
        raise last_error or NodeReplError(
            f"could not start a node repl session for {session_id!r}"
        )

    async def aevaluate(
        self,
        session_id: str,
        code: str,
        *,
        timeout: float | None = None,
        workspace: str | os.PathLike[str] | None = None,
        fresh_kernel: bool | None = None,
    ) -> NodeReplResult:
        """Async wrapper: the blocking exchange runs in a worker thread."""
        return await asyncio.to_thread(
            self.evaluate,
            session_id,
            code,
            timeout=timeout,
            workspace=workspace,
            fresh_kernel=fresh_kernel,
        )

    def status(self) -> dict[str, Any]:
        """Manager diagnostics: kernel mode and whether a browser bridge is attached."""
        return {
            "fresh_kernel": bool(self._fresh_kernel),
            "browser": browser_bridge_status(self.browser),
            "max_sessions": self._max_sessions,
        }

    def list_sessions(self) -> list[dict[str, Any]]:
        now = self._clock()
        with self._registry_lock:
            sessions = list(self._sessions.values())
        return [
            {
                "session_id": session.session_id,
                "pid": session.process.pid,
                "cwd": session.workspace,
                "alive": bool(
                    session.alive
                    and session.process.poll() is None
                    and _streams_open(session.process)
                ),
                "idle_seconds": round(max(0.0, now - session.last_used), 3),
            }
            for session in sessions
        ]

    def close(self, session_id: str) -> bool:
        """Kill the named session and return whether it existed."""
        with self._registry_lock:
            session = self._sessions.pop(str(session_id), None)
        if session is None:
            return False
        session.alive = False
        self._terminate(session)
        return True

    def close_all(self) -> int:
        """Kill every live session and return how many were closed."""
        with self._registry_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.alive = False
        for session in sessions:
            self._terminate(session)
        return len(sessions)

    async def aclose_all(self) -> int:
        return await asyncio.to_thread(self.close_all)

    # -- internals ------------------------------------------------------

    @staticmethod
    def _require_session_id(session_id: str) -> None:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string")

    @staticmethod
    def _normalize_workspace(value: str | os.PathLike[str]) -> Path:
        path = Path(value).expanduser()
        try:
            path = path.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            path = Path(os.path.abspath(str(path)))
        if not path.is_dir():
            raise NodeReplError(f"workspace is not an existing directory: {str(path)!r}")
        return path

    def _obtain_session(self, session_id: str, workspace: str) -> _NodeSession:
        stale: _NodeSession | None = None
        with self._registry_lock:
            session = self._sessions.get(session_id)
            if session is not None:
                usable = _session_usable(session)
                same_workspace = os.path.normcase(session.workspace) == os.path.normcase(
                    workspace
                )
                if not usable or not same_workspace:
                    self._sessions.pop(session_id, None)
                    session.alive = False
                    stale = session
                    session = None
            if session is None:
                active = [
                    entry
                    for entry in self._sessions.values()
                    if _session_usable(entry)
                ]
                if len(active) >= self._max_sessions:
                    names = ", ".join(repr(entry.session_id) for entry in active)
                    raise NodeReplSessionLimitError(
                        f"node repl session limit reached: {len(active)} of "
                        f"{self._max_sessions} active session(s) [{names}]; close one "
                        f"before starting {session_id!r}"
                    )
                session = self._spawn_locked(session_id, workspace)
                self._sessions[session_id] = session
        if stale is not None:
            self._terminate(stale)
        return session

    def _resolve_node(self) -> str:
        if self._node_path is not None:
            candidate = Path(self._node_path).expanduser()
            if candidate.is_file():
                return str(candidate)
            raise NodeReplUnavailableError(
                f"configured Node executable does not exist: {str(candidate)!r}"
            )
        from atlas.tools.node_runtime import resolve_node_runtime

        runtime = resolve_node_runtime()
        executable = runtime.executable
        if executable is None or not Path(executable).is_file():
            raise NodeReplUnavailableError(
                "Node.js is not available: Atlas bundled runtime and system "
                "'node' were both not found"
            )
        return str(executable)

    def _build_env(self) -> dict[str, str]:
        env = _scrubbed_env(self._max_output_bytes)
        for name, value in self._env_overrides.items():
            if value is not None:
                env[str(name)] = str(value)
        env["ATLAS_NODE_REPL_BRIDGE_TIMEOUT_MS"] = str(
            max(1000, int(round(self._bridge_timeout * 1000)))
        )
        # The CUA helper broker token is scoped to trusted processes only.
        # Injected after scrubbing and explicit overrides so an inherited
        # *_TOKEN variable can never mask or replace it; no provider (or an
        # unverified/unhealthy helper) simply leaves the child without a token.
        try:
            from atlas.cua.process_tokens import trusted_process_env

            env.update(trusted_process_env("node_repl"))
        except Exception:  # noqa: BLE001 - Computer Use is optional for a REPL
            pass
        return env

    def _spawn_locked(self, session_id: str, workspace: str) -> _NodeSession:
        executable = self._resolve_node()
        try:
            process = subprocess.Popen(
                [executable, "--input-type=commonjs", "-e", _BOOTSTRAP],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=workspace,
                env=self._build_env(),
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=_creation_flags(),
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise NodeReplUnavailableError(
                f"failed to start the Node REPL ({executable}): {exc}"
            ) from exc
        if process.stdin is None or process.stdout is None or process.stderr is None:
            _terminate_process(process)
            raise NodeReplUnavailableError("the Node REPL did not expose all three pipes")
        events: queue.Queue = queue.Queue()
        session = _NodeSession(
            session_id=session_id,
            workspace=workspace,
            process=process,
            events=events,
            eval_lock=threading.Lock(),
            readers=(),
        )
        readers = (
            threading.Thread(
                target=self._read_stdout,
                args=(session,),
                name=f"atlas-node-repl-out-{session_id}",
                daemon=True,
            ),
            threading.Thread(
                target=self._read_stderr,
                args=(session,),
                name=f"atlas-node-repl-err-{session_id}",
                daemon=True,
            ),
        )
        session.readers = readers
        for reader in readers:
            reader.start()
        return session

    def _read_stdout(self, session: _NodeSession) -> None:
        stream = session.process.stdout
        limit = self._max_output_bytes * 4 + 65536 + _PROTOCOL_EXTRA_BYTES
        try:
            while True:
                try:
                    line = stream.readline(limit + 1) if stream is not None else ""
                except (OSError, ValueError):
                    break
                if not line:
                    break
                if len(line) > limit and not line.endswith("\n"):
                    while True:
                        try:
                            chunk = stream.readline(limit)
                        except (OSError, ValueError):
                            chunk = ""
                        if not chunk or chunk.endswith("\n"):
                            break
                    session.events.put(("oversized", None))
                    continue
                session.events.put(("line", line.rstrip("\r\n")))
        finally:
            session.events.put(("eof", None))

    def _read_stderr(self, session: _NodeSession) -> None:
        stream = session.process.stderr
        if stream is None:
            return
        while True:
            try:
                line = stream.readline(4096)
            except (OSError, ValueError):
                break
            if not line:
                break
            text = line.rstrip("\r\n")
            session.stderr_tail.append(text)
            total = sum(len(item) for item in session.stderr_tail)
            while total > self._max_output_bytes and len(session.stderr_tail) > 1:
                total -= len(session.stderr_tail.pop(0))

    def _stderr_tail(self, session: _NodeSession) -> str:
        return "\n".join(session.stderr_tail)

    def _discard_session(self, session: _NodeSession) -> None:
        with self._registry_lock:
            if self._sessions.get(session.session_id) is session:
                self._sessions.pop(session.session_id, None)
        session.alive = False

    def _run_locked(
        self,
        session: _NodeSession,
        code: str,
        timeout_seconds: float,
        fresh_kernel: bool = False,
    ) -> NodeReplResult:
        request_id = uuid.uuid4().hex
        stdin = session.process.stdin
        if stdin is None or stdin.closed:
            self._discard_session(session)
            raise NodeReplError(
                f"node repl session {session.session_id!r} has no stdin pipe"
            )
        # Stray lines can only be output from a previous escaped write or a late
        # async continuation; drop them so this request's response is unambiguous.
        while True:
            try:
                kind, _raw = session.events.get_nowait()
            except queue.Empty:
                break
            if kind == "line":
                logger.debug(
                    "node_repl.stray_stdout", session=session.session_id
                )
        payload = json.dumps(
            {
                "id": request_id,
                "code": code,
                "timeout_ms": max(1, int(round(timeout_seconds * 1000))),
                "fresh_kernel": bool(fresh_kernel),
            },
            ensure_ascii=False,
        )
        started = time.monotonic()
        try:
            stdin.write(payload + "\n")
            stdin.flush()
        except (OSError, ValueError) as exc:
            self._discard_session(session)
            self._terminate(session)
            raise NodeReplError(
                f"node repl session {session.session_id!r} is not writable: {exc}"
            ) from exc
        deadline = started + timeout_seconds + _RESPONSE_GRACE_SECONDS
        bridge_calls = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                stderr_tail, stderr_truncated = _bound_text(
                    self._stderr_tail(session), self._max_output_bytes
                )
                self._discard_session(session)
                self._terminate(session)
                return NodeReplResult(
                    session_id=session.session_id,
                    ok=False,
                    value=None,
                    stdout="",
                    stderr=stderr_tail,
                    error={
                        "name": "TimeoutError",
                        "message": (
                            "node_repl did not answer within "
                            f"{timeout_seconds:g}s; the session was reset."
                        ),
                        "stack": "",
                    },
                    timed_out=True,
                    duration_ms=round((time.monotonic() - started) * 1000.0, 3),
                    stderr_truncated=stderr_truncated,
                )
            try:
                kind, raw = session.events.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if kind == "eof":
                stderr_tail = self._stderr_tail(session)
                exit_code = session.process.poll()
                self._discard_session(session)
                self._terminate(session)
                raise NodeReplError(
                    "the Node REPL process exited unexpectedly"
                    + (f" (code {exit_code})" if exit_code is not None else "")
                    + (f"; stderr: {stderr_tail}" if stderr_tail else "")
                )
            if kind == "oversized":
                self._discard_session(session)
                self._terminate(session)
                raise NodeReplProtocolError(
                    "the Node REPL wrote an oversized protocol line; the session "
                    "was reset"
                )
            text = str(raw)
            try:
                response = json.loads(text)
            except ValueError as exc:
                self._discard_session(session)
                self._terminate(session)
                raise NodeReplProtocolError(
                    f"the Node REPL wrote a non-JSON line: {text[:200]!r}"
                ) from exc
            if not isinstance(response, dict):
                self._discard_session(session)
                self._terminate(session)
                raise NodeReplProtocolError(
                    "the Node REPL protocol line was not a JSON object"
                )
            if response.get("type") == "bridge":
                if response.get("id") == request_id:
                    bridge_calls += 1
                    self._answer_bridge_call(session, response)
                else:
                    logger.debug(
                        "node_repl.late_bridge", session=session.session_id
                    )
                continue
            if response.get("id") != request_id:
                logger.debug(
                    "node_repl.late_response", session=session.session_id
                )
                continue
            result = self._build_result(session, response, started, bridge_calls)
            session.last_used = self._clock()
            if result.timed_out:
                # A vm timeout stops synchronous code, but an async continuation
                # cannot be cancelled. Reset the session so the next call starts
                # from clean state instead of sharing a half-dead context.
                self._discard_session(session)
                self._terminate(session)
            return result

    def _answer_bridge_call(
        self, session: _NodeSession, request: dict[str, Any]
    ) -> None:
        """Answer one ``agent.browsers`` call from the REPL child.

        The child blocks its evaluation on this line; a failure is delivered as
        an ``ok:false`` bridge result (a rejected JS promise), never as a crash
        of the REPL transport. An oversized result is refused rather than
        flooding the protocol pipe.
        """
        bridge_id = request.get("bridge_id")
        method = str(request.get("method") or "")
        params = request.get("params")
        if not isinstance(params, dict):
            params = {}
        try:
            result = self.browser.call(method, params)
            envelope: dict[str, Any] = {
                "type": "bridge_result",
                "bridge_id": bridge_id,
                "ok": True,
                "result": result,
            }
        except BrowserBridgeError as exc:
            envelope = {
                "type": "bridge_result",
                "bridge_id": bridge_id,
                "ok": False,
                "error": {"message": str(exc), "code": exc.code},
            }
        except (TypeError, ValueError, KeyError, RuntimeError, OSError) as exc:
            envelope = {
                "type": "bridge_result",
                "bridge_id": bridge_id,
                "ok": False,
                "error": {
                    "message": f"{type(exc).__name__}: {exc}",
                    "code": "browser_bridge_error",
                },
            }
        payload = json.dumps(envelope, ensure_ascii=False, default=str)
        if len(payload.encode("utf-8")) > MAX_RESPONSE_BYTES + 65536:
            payload = json.dumps({
                "type": "bridge_result",
                "bridge_id": bridge_id,
                "ok": False,
                "error": {
                    "message": "browser bridge result exceeded the 32 MiB cap",
                    "code": "browser_response_too_large",
                },
            })
        stdin = session.process.stdin
        if stdin is None or stdin.closed:
            self._discard_session(session)
            raise NodeReplError(
                f"node repl session {session.session_id!r} lost stdin while answering "
                "a browser bridge call"
            )
        try:
            stdin.write(payload + "\n")
            stdin.flush()
        except (OSError, ValueError) as exc:
            self._discard_session(session)
            raise NodeReplError(
                f"node repl session {session.session_id!r} could not answer a browser "
                f"bridge call: {exc}"
            ) from exc

    def _build_result(
        self,
        session: _NodeSession,
        response: dict[str, Any],
        started: float,
        bridge_calls: int = 0,
    ) -> NodeReplResult:
        stdout, stdout_truncated = _bound_text(
            str(response.get("stdout") or ""), self._max_output_bytes
        )
        stderr, stderr_truncated = _bound_text(
            str(response.get("stderr") or ""), self._max_output_bytes
        )
        raw_error = response.get("error")
        error: dict[str, str] | None = None
        if isinstance(raw_error, dict):
            error = {
                "name": str(raw_error.get("name") or "Error"),
                "message": str(raw_error.get("message") or ""),
                "stack": str(raw_error.get("stack") or ""),
            }
        elif raw_error:
            error = {"name": "Error", "message": str(raw_error), "stack": ""}
        ok = bool(response.get("ok")) and error is None
        value_repr = response.get("value_repr")
        raw_duration = response.get("duration_ms")
        if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool):
            duration_ms = round(float(raw_duration), 3)
        else:
            duration_ms = round((time.monotonic() - started) * 1000.0, 3)
        images: list[dict[str, str]] = []
        raw_images = response.get("images")
        if isinstance(raw_images, list):
            for item in raw_images[:MAX_EMIT_IMAGES]:
                if not isinstance(item, dict):
                    continue
                data_url = str(item.get("data_url") or "")
                if (
                    not data_url.startswith("data:image/")
                    or len(data_url) > MAX_IMAGE_DATA_URL_CHARS
                ):
                    continue
                images.append({
                    "data_url": data_url,
                    "name": str(item.get("name") or "image")[:120],
                })
        return NodeReplResult(
            session_id=session.session_id,
            ok=ok,
            value=response.get("value"),
            stdout=stdout,
            stderr=stderr,
            error=error,
            timed_out=bool(response.get("timed_out")),
            duration_ms=duration_ms,
            value_repr=str(value_repr) if value_repr is not None else None,
            value_truncated=bool(response.get("value_truncated")),
            stdout_truncated=bool(response.get("stdout_truncated")) or stdout_truncated,
            stderr_truncated=bool(response.get("stderr_truncated")) or stderr_truncated,
            images=tuple(images),
            bridge_calls=int(bridge_calls),
        )

    def _terminate(self, session: _NodeSession) -> None:
        session.alive = False
        process = session.process
        _terminate_process(process)
        for reader in session.readers:
            reader.join(timeout=_READER_JOIN_SECONDS)
        if any(reader.is_alive() for reader in session.readers):
            # A descendant may still hold the pipe write end; closing from this
            # thread would block. The daemon readers release it at EOF.
            logger.debug(
                "node_repl.readers_still_blocked", session=session.session_id
            )
            return
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is None or stream.closed:
                continue
            try:
                stream.close()
            except (OSError, ValueError):
                logger.debug(
                    "node_repl.stream_close_failed", session=session.session_id
                )


def _streams_open(process: subprocess.Popen) -> bool:
    return all(
        stream is not None and not stream.closed
        for stream in (process.stdin, process.stdout, process.stderr)
    )


def _session_usable(session: _NodeSession) -> bool:
    return (
        session.alive
        and session.process.poll() is None
        and _streams_open(session.process)
    )


def _terminate_process(process: subprocess.Popen) -> None:
    """Terminate the Node process and any children it spawned."""
    pid = process.pid
    children: list[psutil.Process] = []
    parent: psutil.Process | None
    try:
        parent = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        parent = None
    if parent is not None:
        try:
            children = parent.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            children = []
    for child in children:
        try:
            child.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    if parent is not None:
        try:
            parent.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    if children:
        psutil.wait_procs(children, timeout=_TERMINATE_GRACE_SECONDS)
    try:
        process.wait(timeout=_TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=_TERMINATE_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            logger.warning("node repl pid %s survived kill", pid)
    if os.name == "nt" and children:
        taskkill = shutil.which("taskkill")
        if taskkill:
            try:
                subprocess.run(
                    [taskkill, "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5.0,
                    creationflags=_creation_flags(),
                )
            except (OSError, subprocess.SubprocessError):
                logger.debug("taskkill fallback failed for node repl pid %s", pid)


__all__ = [
    "DEFAULT_MAX_SESSIONS",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_OUTPUT_BYTES",
    "NodeReplError",
    "NodeReplManager",
    "NodeReplProtocolError",
    "NodeReplResult",
    "NodeReplSessionLimitError",
    "NodeReplUnavailableError",
]
