/** 源码预览的注册入口。 */
import { t } from '../../../../services/i18n';
import type { DocumentPreviewDefinition } from '../document/contract';
import { CodeBody } from './CodeBody';
import { CODE_EXTENSIONS } from './language';

export { CODE_EXTENSIONS };

/** 源码实现的稳定 id。 */
export const CODE_PREVIEW_ID = 'document-preview/code';

/** @returns 覆盖所有可高亮源码后缀的定义。 */
export function codePreviewDefinition(): DocumentPreviewDefinition {
  return {
    id: CODE_PREVIEW_ID,
    extensions: CODE_EXTENSIONS,
    priority: 'builtin',
    title: () => t('源码'),
    loading: 'text',
    wrap: true,
    sourceLines: true,
    renderer: CodeBody,
  };
}