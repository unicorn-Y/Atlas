/** 电子表格解析失败类别；UI 按类别给文案。 */
export class ExcelPreviewError extends Error {
  /**
   * @param code - 可行动的失败类别。
   * @param options - 原始错误。
   */
  constructor(readonly code: 'invalid' | 'tooLarge' | 'timeout' | 'encoding' | 'cancelled', options?: ErrorOptions) {
    super(code, options);
    this.name = 'ExcelPreviewError';
  }
}