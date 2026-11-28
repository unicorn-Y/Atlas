/** 图片预览的注册入口。 */
import { t } from '../../../../services/i18n';
import type { DocumentPreviewDefinition } from '../document/contract';
import { IMAGE_EXTENSIONS, ImageBody } from './ImageBody';

export { IMAGE_EXTENSIONS, imageMediaType } from './ImageBody';

/** 图片实现的稳定 id。 */
export const IMAGE_PREVIEW_ID = 'document-preview/image';

/** @returns 图片预览定义；这些后缀的字节按二进制处理。 */
export function imagePreviewDefinition(): DocumentPreviewDefinition {
  return {
    id: IMAGE_PREVIEW_ID,
    extensions: IMAGE_EXTENSIONS,
    binaryExtensions: IMAGE_EXTENSIONS,
    priority: 'builtin',
    title: () => t('图片'),
    loading: 'bytes',
    renderer: ImageBody,
  };
}