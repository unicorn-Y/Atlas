import { loadStagedAttachment, readFileBytes, storeStagedAttachment, type StagedAttachment } from './attachmentStaging';

/** Per-item lifecycle for composer attachments. */
export type AttachmentItemState = 'waiting' | 'reading' | 'uploading' | 'submitting' | 'done' | 'error';

export interface AttachmentTask {
  readonly id: string;
  /** Conversation id for a real conversation, or a blank-draft scope key. */
  readonly ownerKey: string;
  readonly file: File;
  readonly name: string;
  readonly mime: string;
  readonly size: number;
  readonly kind: 'image' | 'file';
  state: AttachmentItemState;
  loaded: number;
  total: number;
  error?: string;
  staged?: StagedAttachment;
  /** Image data URL once the task is done. */
  dataUrl?: string;
  /** Document payload once the task is done. */
  fileData?: { name: string; mime: string; data_base64: string; size: number; stagingId: string };
}

export interface AttachmentQueueDeps {
  read(file: File, signal: AbortSignal, onProgress: (loaded: number, total: number) => void): Promise<Uint8Array>;
  store(file: File, bytes: Uint8Array, kind: AttachmentTask['kind'], signal: AbortSignal): Promise<StagedAttachment>;
  load(id: string): Promise<Blob | null>;
  encode(blob: Blob): Promise<string>;
}

const base64FromBytes = (bytes: Uint8Array): string => {
  let binary = '';
  for (let offset = 0; offset < bytes.length; offset += 0x8000) binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  return btoa(binary);
};

const defaultDeps: AttachmentQueueDeps = {
  read: readFileBytes,
  store: storeStagedAttachment,
  load: loadStagedAttachment,
  encode: async (blob) => base64FromBytes(new Uint8Array(await blob.arrayBuffer())),
};

const isAbort = (error: unknown, signal: AbortSignal) => signal.aborted
  || (error instanceof DOMException && error.name === 'AbortError');

/**
 * A small per-composer attachment pipeline. Tasks survive conversation switches
 * because the queue lives above React state; callers read a snapshot per owner
 * and therefore never leak files into another conversation's draft.
 */
export class AttachmentQueue {
  private readonly tasks = new Map<string, AttachmentTask>();
  private readonly controllers = new Map<string, AbortController>();
  private readonly listeners = new Set<() => void>();
  private readonly deps: AttachmentQueueDeps;
  private running = 0;
  private disposed = false;

  constructor(deps: Partial<AttachmentQueueDeps> = {}, private readonly concurrency = 3) {
    this.deps = { ...defaultDeps, ...deps };
  }

  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  list(ownerKey: string): AttachmentTask[] {
    return [...this.tasks.values()].filter((task) => task.ownerKey === ownerKey);
  }

  enqueue(ownerKey: string, inputs: ReadonlyArray<{ file: File; kind: AttachmentTask['kind'] }>): AttachmentTask[] {
    if (this.disposed) return [];
    const created: AttachmentTask[] = [];
    for (const input of inputs) {
      const task: AttachmentTask = {
        id: crypto.randomUUID(),
        ownerKey,
        file: input.file,
        name: input.file.name,
        mime: input.file.type || 'application/octet-stream',
        size: input.file.size,
        kind: input.kind,
        state: 'waiting',
        loaded: 0,
        total: input.file.size,
      };
      this.tasks.set(task.id, task);
      created.push(task);
    }
    if (created.length) this.notify();
    this.pump();
    return created;
  }

  retry(taskId: string): boolean {
    const task = this.tasks.get(taskId);
    if (!task || task.state !== 'error') return false;
    this.tasks.set(taskId, { ...task, state: 'waiting', loaded: 0, total: task.size, error: undefined, staged: undefined, dataUrl: undefined, fileData: undefined });
    this.notify();
    this.pump();
    return true;
  }

  /** Cancel one item without touching its siblings. */
  cancel(taskId: string): boolean {
    const task = this.tasks.get(taskId);
    if (!task) return false;
    this.controllers.get(taskId)?.abort(new DOMException('Attachment read cancelled', 'AbortError'));
    this.controllers.delete(taskId);
    this.tasks.delete(taskId);
    this.notify();
    return true;
  }

  /** Cancel every queued/running item for one conversation or blank draft. */
  cancelOwner(ownerKey: string): number {
    let count = 0;
    for (const task of [...this.tasks.values()]) {
      if (task.ownerKey !== ownerKey) continue;
      count += 1;
      this.controllers.get(task.id)?.abort(new DOMException('Attachment read cancelled', 'AbortError'));
      this.controllers.delete(task.id);
      this.tasks.delete(task.id);
    }
    if (count) this.notify();
    return count;
  }

  /** Drop finished/leftover tasks after their message has been sent. */
  clear(ownerKey: string): void {
    let changed = false;
    for (const task of [...this.tasks.values()]) {
      if (task.ownerKey !== ownerKey) continue;
      changed = true;
      this.controllers.get(task.id)?.abort(new DOMException('Attachment draft disposed', 'AbortError'));
      this.controllers.delete(task.id);
      this.tasks.delete(task.id);
    }
    if (changed) this.notify();
  }

  dispose(): void {
    this.disposed = true;
    for (const controller of this.controllers.values()) controller.abort(new DOMException('Attachment queue disposed', 'AbortError'));
    this.controllers.clear();
    this.tasks.clear();
    this.listeners.clear();
  }

  private notify(): void {
    for (const listener of this.listeners) listener();
  }

  private patch(taskId: string, patch: Partial<AttachmentTask>): void {
    const task = this.tasks.get(taskId);
    if (!task) return;
    this.tasks.set(taskId, { ...task, ...patch });
    this.notify();
  }

  private pump(): void {
    while (!this.disposed && this.running < this.concurrency) {
      const next = [...this.tasks.values()].find((task) => task.state === 'waiting');
      if (!next) return;
      void this.run(next);
    }
  }

  private async run(task: AttachmentTask): Promise<void> {
    this.running += 1;
    const controller = new AbortController();
    this.controllers.set(task.id, controller);
    this.patch(task.id, { state: 'reading', loaded: 0, total: task.size });
    try {
      const bytes = await this.deps.read(task.file, controller.signal, (loaded, total) => {
        this.patch(task.id, { state: 'reading', loaded: Math.min(loaded, total || task.size), total: total || task.size });
      });
      if (controller.signal.aborted) throw new DOMException('Attachment read cancelled', 'AbortError');
      this.patch(task.id, { state: 'uploading', loaded: task.size, total: task.size });
      const staged = await this.deps.store(task.file, bytes, task.kind, controller.signal);
      if (controller.signal.aborted) throw new DOMException('Attachment staging cancelled', 'AbortError');
      this.patch(task.id, { state: 'submitting' });
      const blob = await this.deps.load(staged.id);
      if (!blob) throw new Error('暂存附件找不到');
      const encoded = await this.deps.encode(blob);
      if (controller.signal.aborted) throw new DOMException('Attachment read cancelled', 'AbortError');
      this.patch(task.id, {
        state: 'done', staged, loaded: staged.size, total: staged.size,
        ...(task.kind === 'image'
          ? { dataUrl: `data:${staged.mime};base64,${encoded}` }
          : { fileData: { name: staged.name, mime: staged.mime, data_base64: encoded, size: staged.size, stagingId: staged.id } }),
      });
    } catch (error) {
      if (this.tasks.has(task.id) && !isAbort(error, controller.signal)) {
        this.patch(task.id, { state: 'error', error: error instanceof Error ? error.message : String(error) });
      }
    } finally {
      this.running -= 1;
      this.controllers.delete(task.id);
      this.pump();
    }
  }
}
