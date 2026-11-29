/** Wire types shared by every Atlas client transport. */

export const ATLAS_PROTOCOL_VERSION = 1 as const;

export type JsonRpcId = string | number;

export interface JsonRpcRequest<P = unknown> {
  jsonrpc: '2.0';
  id: JsonRpcId;
  method: string;
  params?: P;
}

export interface JsonRpcNotification<P = unknown> {
  jsonrpc: '2.0';
  method: string;
  params?: P;
}

export interface JsonRpcErrorObject {
  code: number;
  message: string;
  data?: unknown;
}

export interface JsonRpcSuccess<R = unknown> {
  jsonrpc: '2.0';
  id: JsonRpcId;
  result: R;
}

export interface JsonRpcFailure {
  jsonrpc: '2.0';
  id: JsonRpcId | null;
  error: JsonRpcErrorObject;
}

export type JsonRpcMessage = JsonRpcSuccess | JsonRpcFailure | JsonRpcNotification;

export interface AppServerInfo {
  protocolVersion: number;
  serverInfo: { name: string; version: string };
  capabilities: Record<string, unknown>;
}

export interface AppServerSession {
  session_id: string;
  conversation_id: string;
  workspace: string;
}

export type PromptStatus = 'completed' | 'failed' | 'cancelled';

export interface PromptResult {
  session_id: string;
  text: string;
  status: PromptStatus;
}

/** One Atlas run event delivered through `session/event`. */
export interface AtlasAgentEvent {
  type?: string;
  event?: string;
  run_id?: string;
  runId?: string;
  sequence?: number;
  timestamp?: string;
  data?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface SessionEventNotification {
  session_id: string;
  event: AtlasAgentEvent;
}

export interface ApprovalRequest {
  session_id: string;
  event_id: string;
  tool_name: string;
  arguments: Record<string, unknown>;
}

export interface InputRequest {
  session_id: string;
  call_id: string;
  request_id: string;
  prompt: string;
  options?: Array<{ id: string; label: string }>;
}

export interface UserQuestionCancelled {
  requestId: string;
  sessionId: string;
}

/** Runtime Event Protocol 1.2 frames (backend `/ws/chat`). */
export type RuntimeClientFrame =
  | { type: 'run.start'; run_id: string; content: string; conversation_id?: string; model?: string }
  | { type: 'resume'; run_id: string; after_sequence?: number }
  | { type: 'run.cancel' | 'run.pause' | 'run.resume' | 'run.background' | 'run.foreground'; run_id: string }
  | { type: 'approval.response'; event_id: string; choice: 'allow_once' | 'allow_always' | 'deny' }
  | { type: 'input.response'; event_id: string; value: string }
  | { type: 'rules.trust'; run_id: string; event_id: string; trust: boolean };

export interface RuntimeAgentEventFrame {
  type: 'agent_event';
  run_id: string;
  event_id?: string;
  sequence: number;
  timestamp?: string;
  event: string;
  data: Record<string, unknown>;
}

export interface RuntimeRunStateFrame {
  type: 'run_state' | 'run.started' | 'run.completed' | 'run.failed' | 'run.cancelled' | 'error';
  run_id?: string;
  [key: string]: unknown;
}

export type RuntimeServerFrame = RuntimeAgentEventFrame | RuntimeRunStateFrame;

export interface ConversationSummary {
  id: string;
  title?: string;
  created_at?: string;
  updated_at?: string;
  [key: string]: unknown;
}

export interface ModelSummary {
  id: string;
  name?: string;
  provider?: string;
  [key: string]: unknown;
}