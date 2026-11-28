/** 只在真正打开 Office 文档时加载 ZIP/XML 解析器与阅读器 chunk。 */
import { t } from '../../../../services/i18n';
import { lazy, Suspense, type ReactNode } from 'react';
import type { DocumentBodyProps } from '../document/contract';
import { LoadingIndicator } from '../components/LoadingIndicator';

const LoadedOfficeBody = lazy(async () => ({ default: (await import('./OfficeBody')).OfficeBody }));

/**
 * Office 的懒加载外壳。
 * @param props - 文档输入。
 * @returns Suspense 包裹的阅读器。
 */
export function LazyOfficeBody(props: DocumentBodyProps): ReactNode {
  return <Suspense fallback={<LoadingIndicator label={t("正在加载 Office 阅读器…")} />}>
    <LoadedOfficeBody {...props} />
  </Suspense>;
}