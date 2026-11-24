/** PDF Worker 启动/通信失败的结构化错误；是否降级由 Body 决定。 */
export class PdfWorkerFailure extends Error {
  /** 与普通解析错误区分，便于 UI 提示“渲染进程不可用”而不是“文件损坏”。 */
  readonly kind = 'worker';

  /**
   * @param cause - 原生错误或 messageerror 事件；保留用于诊断。
   * @param message - 可选覆盖文案。
   */
  constructor(cause: unknown, message = 'PDF 渲染进程未能启动或已中断') {
    super(message, { cause });
    this.name = 'PdfWorkerFailure';
  }
}

/** 判断一个错误是否来自 Worker 启动/加载失败，而不是文档解析。 */
export function isPdfWorkerFailure(error: unknown): boolean {
  if (error instanceof PdfWorkerFailure) return true;
  const message = error instanceof Error ? error.message : String(error);
  return /worker|fake worker|Failed to fetch dynamically imported module|Cannot read properties of undefined \(reading 'Worker'\)/i.test(message);
}