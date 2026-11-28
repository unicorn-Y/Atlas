/** 只在真正打开表格时加载 SheetJS 与表格阅读器 chunk。 */
import { t } from '../../../../services/i18n';
import { lazy, Suspense, type ReactNode } from 'react';
import type { DocumentBodyProps } from '../document/contract';
import { LoadingIndicator } from '../components/LoadingIndicator';

const LoadedExcelBody = lazy(async () => ({ default: (await import('./ExcelBody')).ExcelBody }));

/**
 * 表格的懒加载外壳。
 * @param props - 文档输入。
 * @returns Suspense 包裹的表格阅读器。
 */
export function LazyExcelBody(props: DocumentBodyProps): ReactNode {
  return <Suspense fallback={<LoadingIndicator label={t("正在加载表格阅读器…")} />}>
    <LoadedExcelBody {...props} />
  </Suspense>;
}