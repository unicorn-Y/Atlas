/** Office 解析失败类别。 */
export class OfficePreviewError extends Error {
  /**
   * @param code - `legacy` 表示旧二进制格式需要降级；`unsupported` 表示容器/特性不支持。
   * @param options - 原始错误。
   */
  constructor(readonly code: 'invalid' | 'tooLarge' | 'unsupported' | 'legacy' | 'cancelled', message?: string, options?: ErrorOptions) {
    super(message ?? code, options);
    this.name = 'OfficePreviewError';
  }
}