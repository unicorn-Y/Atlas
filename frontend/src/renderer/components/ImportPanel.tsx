import { localizeTable, t } from '../services/i18n';
import { useState } from 'react';
import { CheckSquare, ClipboardList, LoaderCircle, Square } from 'lucide-react';
import type { ExternalImportItem } from '@atlas/backend-adapter';
import { backend, useAtlasStore } from '../store/useAtlasStore';
import { cn } from '../ui/cn';
import { api } from '../services/api';
import styles from '../App.module.css';
import MigrationCandidatesCard from './settings/MigrationCandidatesCard';

type ImportSource = 'claude' | 'codex' | 'openclaw' | 'windsurf' | 'continue' | 'goose' | 'qwen' | 'opencode' | 'trae' | 'kiro' | 'roo' | 'augment' | 'codebuddy';

/** Only these scanners expose transcript history; the rest import extensions only. */
const HISTORY_SOURCES = new Set<ImportSource>(['claude', 'codex', 'openclaw']);

const SOURCE_META: Record<ImportSource, { label: string; hint: string }> = localizeTable({
  claude: { label: t("从 Claude Code 导入"), hint: t("读取 Claude Code 的配置：MCP 服务、Hooks、CLAUDE.md 等规则文件、技能、子 Agent 定义、自定义命令和模型偏好；历史会话可在下方逐条预览后选择导入。不会改动 Claude Code 的文件。") },
  codex: { label: t("从 Codex 导入"), hint: t("读取 Codex 的配置；历史会话可在下方逐条预览后选择导入。不会改动 Codex 的文件。") },
  openclaw: { label: t("从 OpenClaw 导入"), hint: t("扫描 OpenClaw 的 MCP、工作区说明、技能和子 Agent；历史会话会逐条预览后选择导入。只读源文件，不导入源凭据。") },
  windsurf: { label: t("从 Windsurf 导入"), hint: t("扫描 Windsurf 的 MCP 配置、全局规则、技能与工作流；只读源文件。") },
  continue: { label: t("从 Continue 导入"), hint: t("扫描 Continue 的 MCP 配置、规则、提示词与子 Agent；只读源文件。") },
  goose: { label: t("从 Goose 导入"), hint: t("扫描 Goose 的 MCP/扩展配置和规则说明；只读源文件。") },
  qwen: { label: t("从 Qwen Code 导入"), hint: t("扫描 Qwen Code 的 MCP、QWEN.md 规则、技能和命令；只读源文件。") },
  opencode: { label: t("从 OpenCode 导入"), hint: t("扫描 OpenCode 的 MCP、AGENTS.md、命令和 Agent 定义；只读源文件。") },
  trae: { label: t("从 Trae 导入"), hint: t("扫描 Trae 的 MCP、规则、技能和命令；只读源文件。") },
  kiro: { label: t("从 Kiro 导入"), hint: t("扫描 Kiro 的 MCP 与 steering 规则；只读源文件。") },
  roo: { label: t("从 Roo Code 导入"), hint: t("扫描 Roo Code 的 MCP、规则和命令；只读源文件。") },
  augment: { label: t("从 Augment 导入"), hint: t("扫描 Augment 的 MCP、指南和技能；只读源文件。") },
  codebuddy: { label: t("从 CodeBuddy 导入"), hint: t("扫描 CodeBuddy 的 MCP、规则、技能和命令；只读源文件。") },
});

const KIND_LABEL: Record<string, string> = localizeTable({
  mcp: 'MCP 服务',
  hooks: 'Hooks',
  rules: '规则文件',
  skills: '技能',
  agents: '子 Agent',
  commands: '自定义命令',
  prompts: '提示词命令',
  model_preferences: '模型偏好',
  history: '最近对话',
});
const kindLabel = (kind: string) => KIND_LABEL[kind] ?? kind;

type HistorySession = {
  key: string;
  title: string;
  modified_at: string;
  message_count: number;
  preview: string;
  imported: boolean;
  workspace?: string;
  device?: string;
};

type ExternalHistoryScan = {
  sessions: HistorySession[];
  total_files: number;
  omitted_files: number;
  truncated: boolean;
};

type JsonlPreview = {
  format: 'pi' | 'hermes' | 'atlas-cli';
  detected_format: string | null;
  available_fields: string[];
  mapping: Record<string, string>;
  file_key: string;
  message_count: number;
  invalid_lines: number;
  preview: Array<{ role: string; content: string; timestamp?: string }>;
};

/** Scan Claude Code / Codex / OpenClaw, review entries, then import selected files and sessions. */
export default function ImportPanel({ workspace }: { workspace?: string }) {
  const apiBaseUrl = useAtlasStore((state) => state.apiBaseUrl);
  const refreshConversations = useAtlasStore((state) => state.refreshConversations);
  const [source, setSource] = useState<ImportSource | null>(null);
  const [items, setItems] = useState<ExternalImportItem[]>([]);
  const [checked, setChecked] = useState<Set<string>>(new Set());
  const [sources, setSources] = useState<string[] | undefined>(undefined);
  const [scanning, setScanning] = useState(false);
  const [importing, setImporting] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [history, setHistory] = useState<ExternalHistoryScan | null>(null);
  const [historyChecked, setHistoryChecked] = useState<Set<string>>(new Set());
  const [historyScanning, setHistoryScanning] = useState(false);
  const [historyImporting, setHistoryImporting] = useState(false);
  const [historyDays, setHistoryDays] = useState<7 | 30 | 90 | null>(null);
  const [historyLimit, setHistoryLimit] = useState(50);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [historyNotice, setHistoryNotice] = useState<string | null>(null);
  const [jsonlFile, setJsonlFile] = useState<{ name: string; content: string } | null>(null);
  const [jsonlFormat, setJsonlFormat] = useState<'auto' | 'pi' | 'hermes' | 'atlas-cli'>('auto');
  const [jsonlMapping, setJsonlMapping] = useState<Record<string, string>>({});
  const [jsonlPreview, setJsonlPreview] = useState<JsonlPreview | null>(null);
  const [jsonlBusy, setJsonlBusy] = useState(false);
  const [jsonlError, setJsonlError] = useState<string | null>(null);
  const [jsonlNotice, setJsonlNotice] = useState<string | null>(null);

  const keyOf = (item: ExternalImportItem) => `${item.kind}:${item.path}`;

  const scan = async (target: ImportSource) => {
    setSource(target);
    setItems([]);
    setChecked(new Set());
    setNotice(null);
    setError(null);
    setHistory(null);
    setHistoryChecked(new Set());
    setHistoryError(null);
    setHistoryNotice(null);
    setScanning(true);
    try {
      const result = await backend.scanExternalImport(target, workspace || undefined);
      setItems(result.items ?? []);
      setSources(result.sources);
      // 已存在的同名项（conflict）默认不勾，由用户逐条决定要不要覆盖。
      setChecked(new Set((result.items ?? []).filter((item) => !item.conflict).map(keyOf)));
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setScanning(false);
    }
  };

  const scanHistory = async (days: 7 | 30 | 90 | null = historyDays) => {
    if (!source) return;
    setHistoryScanning(true);
    setHistoryError(null);
    setHistoryNotice(null);
    setHistoryChecked(new Set());
    try {
      const result = await api<ExternalHistoryScan & { source: ImportSource }>(
        apiBaseUrl, `/api/import/external/history?source=${source}${days ? `&days=${days}` : ''}${workspace ? `&workspace=${encodeURIComponent(workspace)}` : ''}`,
      );
      setHistory(result);
    } catch (exc) {
      setHistoryError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setHistoryScanning(false);
    }
  };

  const importHistory = async () => {
    if (!source || !historyChecked.size) return;
    setHistoryImporting(true);
    setHistoryError(null);
    setHistoryNotice(null);
    try {
      const result = await api<{
        imported: number;
        messages_imported: number;
        skipped: number;
        results: Array<{ key: string; status: string; error?: string }>;
      }>(apiBaseUrl, '/api/import/external/history/import', {
        method: 'POST',
        json: { source, session_keys: [...historyChecked] },
      });
      const failures = result.results.filter((item) => item.status === 'failed');
      setHistoryNotice(`已导入 ${result.imported} 段会话、${result.messages_imported} 条消息；跳过 ${result.skipped} 段。${failures.length ? `失败：${failures.map((item) => item.error || t('未知错误')).join('；')}` : ''}`);
      setHistoryChecked(new Set());
      await refreshConversations();
      await scanHistory();
    } catch (exc) {
      setHistoryError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setHistoryImporting(false);
    }
  };

  const previewJsonl = async (file: { name: string; content: string }, format = jsonlFormat, mapping?: Record<string, string>) => {
    setJsonlBusy(true); setJsonlError(null); setJsonlNotice(null);
    try {
      const result = await api<JsonlPreview>(apiBaseUrl, '/api/import/external/jsonl/preview', {
        method: 'POST', json: { filename: file.name, content: file.content, format, mapping },
      });
      setJsonlFile(file); setJsonlPreview(result); setJsonlFormat(result.format);
      setJsonlMapping(mapping ?? result.mapping);
    } catch (exc) {
      setJsonlPreview(null); setJsonlError(exc instanceof Error ? exc.message : String(exc));
    } finally { setJsonlBusy(false); }
  };

  const importJsonl = async () => {
    if (!jsonlFile || !jsonlPreview) return;
    setJsonlBusy(true); setJsonlError(null); setJsonlNotice(null);
    try {
      const result = await api<{ status: string; conversation_id: string; messages_imported: number }>(
        apiBaseUrl, '/api/import/external/jsonl/import', {
          method: 'POST', json: { filename: jsonlFile.name, content: jsonlFile.content, format: jsonlPreview.format, mapping: jsonlMapping },
        },
      );
      setJsonlNotice(result.status === 'already_imported' ? '该文件已导入；来源副本未写入或改动。' : `已导入 ${result.messages_imported} 条消息到会话 ${result.conversation_id}。`);
      await refreshConversations();
    } catch (exc) { setJsonlError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setJsonlBusy(false); }
  };

  const runImport = async () => {
    if (!source) return;
    const picked = items.filter((item) => checked.has(keyOf(item)));
    if (!picked.length) { setNotice(t("先勾选要导入的内容")); return; }
    setImporting(true);
    setError(null);
    try {
      const result = await backend.importExternal(source, picked, workspace || undefined);
      const report = typeof result.report === 'string' && result.report.trim() ? `\n${result.report.trim()}` : '';
      setNotice(t(`导入完成：${result.imported} 项成功，${result.skipped} 项跳过。${report}`).trim());
      setItems([]);
      setChecked(new Set());
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setImporting(false);
    }
  };

  return <section className={styles.settingsCard} aria-label={t("从其他工具导入")}>
    <h2>{t(`导入其他工具的配置`)}</h2>
    <p style={{ marginBottom: 12 }}>{t(`把 Claude Code、Codex、OpenClaw、Windsurf、Continue、Qwen Code、OpenCode 等工具里已有的内容搬进 Atlas。导入前先扫描列出清单，勾选之后才会真正导入。`)}</p>
    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
      {(Object.keys(SOURCE_META) as ImportSource[]).map((key) => (
        <button key={key} className={source === key ? styles.settingsAction : styles.settingsActionSecondary} disabled={scanning || importing}
          onClick={() => void scan(key)}>
          {source === key && scanning ? <LoaderCircle size={14} className={styles.settingsSpinner} /> : <ClipboardList size={14} />}
          {SOURCE_META[key].label}
        </button>
      ))}
    </div>
    {source && <p style={{ margin: '10px 0 0', fontSize: 12.5, color: 'var(--fg-3)' }}>{SOURCE_META[source].hint}</p>}
    {sources && sources.length > 0 && <p style={{ margin: '6px 0 0', fontSize: 12.5, color: 'var(--fg-3)' }}>{t(`找到来源：${sources.join('、')}`)}</p>}
    {error && <p className={styles.settingsError} role="alert">{error}</p>}
    {notice && <p role="status" style={{ margin: '10px 0 0', fontSize: 13, color: 'var(--fg-2)', whiteSpace: 'pre-wrap' }}>{notice}</p>}

    {source && items.length > 0 && <div style={{ marginTop: 12 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap', marginBottom: 8 }}>
        <span style={{ fontSize: 13, color: 'var(--fg-2)' }}>{t(`找到 ${items.length} 项，已勾选 ${checked.size} 项。标了「已存在」的不勾，想要才勾。`)}</span>
        <button className={styles.settingsAction} disabled={importing || !checked.size} onClick={() => void runImport()}>
          {importing ? <LoaderCircle size={14} className={styles.settingsSpinner} /> : <CheckSquare size={14} />}
          {t("导入所选")}
        </button>
      </div>
      <ul className={styles.integrationList}>
        {items.map((item) => {
          const key = keyOf(item);
          const on = checked.has(key);
          return <label key={key} style={{ display: 'flex', gap: 10, alignItems: 'flex-start', padding: '8px 12px', borderRadius: 10, background: 'var(--sunken)', cursor: 'pointer' }}>
            <input type="checkbox" checked={on} onChange={(event) => {
              setChecked((previous) => {
                const next = new Set(previous);
                if (event.target.checked) next.add(key); else next.delete(key);
                return next;
              });
            }} style={{ marginTop: 3 }} />
            <span style={{ minWidth: 0, flex: 1 }}>
              <span style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap', fontSize: 13.5 }}>
                {on ? <CheckSquare size={13} className="text-brand" /> : <Square size={13} className="text-fg-3" />}
                <strong style={{ color: 'var(--fg)' }}>{item.name}</strong>
                <span style={{ fontSize: 11.5, color: 'var(--fg-3)' }}>{kindLabel(item.kind)}</span>
                {item.conflict && <span style={{ fontSize: 11, padding: '1px 6px', borderRadius: 6, background: 'var(--danger-soft)', color: 'var(--danger)' }}>{t(`已存在，默认跳过`)}</span>}
                {item.action && <span style={{ fontSize: 11.5, color: 'var(--fg-3)' }}>{t(`动作：${item.action}`)}</span>}
              </span>
              <span className={cn('block truncate')} style={{ fontSize: 12, color: 'var(--fg-3)' }} title={item.path}>{item.path}</span>
              {item.detail && <span className="block" style={{ fontSize: 12, color: 'var(--fg-3)' }}>{item.detail}</span>}
            </span>
          </label>;
        })}
      </ul>
    </div>}
    {source && !scanning && items.length === 0 && !error && <p style={{ margin: '10px 0 0', fontSize: 13, color: 'var(--fg-3)' }}>{t(`没有扫描到可以导入的内容。`)}</p>}

    {source && HISTORY_SOURCES.has(source) && <div style={{ marginTop: 20, paddingTop: 16, borderTop: '1px solid var(--line)' }}>
      <div style={{ display: 'flex', gap: 10, alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap' }}>
        <div>
          <h3 style={{ margin: 0, fontSize: 14 }}>{t(`导入历史会话`)}</h3>
          <p style={{ margin: '4px 0 0', fontSize: 12, color: 'var(--fg-3)' }}>{t(`只扫描本机识别的 Claude Code / Codex 会话目录；每段会话先展示截断预览，选择后追加到新的 Atlas 会话。`)}</p>
        </div>
        <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
          <label style={{ fontSize: 12, color: 'var(--fg-3)' }}>{t("扫描时间")}
            <select aria-label={t("会话历史时间范围")} value={historyDays ?? 'all'} disabled={historyScanning || historyImporting}
              onChange={(event) => {
                const raw = event.target.value;
                const days = raw === 'all' ? null : Number(raw) as 7 | 30 | 90;
                setHistoryDays(days);
                void scanHistory(days);
              }}
              style={{ marginLeft: 6, padding: '5px 8px', borderRadius: 8, border: '1px solid var(--line)', background: 'var(--surface)', color: 'var(--fg)' }}>
              <option value="7">{t(`最近 7 天`)}</option><option value="30">{t(`最近 30 天`)}</option>
              <option value="90">{t(`最近 90 天`)}</option><option value="all">{t(`全部时间`)}</option>
            </select>
          </label>
          <button className={styles.settingsActionSecondary} disabled={historyScanning || historyImporting} onClick={() => void scanHistory()}>
            {historyScanning ? <LoaderCircle size={14} className={styles.settingsSpinner} /> : <ClipboardList size={14} />}
            {t("扫描会话")}
          </button>
        </div>
      </div>
      {historyError && <p className={styles.settingsError} role="alert">{historyError}</p>}
      {historyNotice && <p className={styles.settingsSuccess} role="status">{historyNotice}</p>}
      {history && <>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap', margin: '10px 0 8px' }}>
          <span style={{ fontSize: 12.5, color: 'var(--fg-2)' }}>{t(`
 列出 ${history.sessions.length} 段会话${history.total_files > 0 ? t(`（共发现 ${history.total_files} 个历史文件）`) : ''}，已选 ${historyChecked.size} 段。
 ${history.omitted_files > 0 || history.truncated ? t(` 已省略 ${history.omitted_files} 个无法安全读取或超出扫描上限的文件。`) : ''}
 `)}</span>
          <button className={styles.settingsAction} disabled={historyImporting || !historyChecked.size} onClick={() => void importHistory()}>
            {historyImporting ? <LoaderCircle size={14} className={styles.settingsSpinner} /> : <CheckSquare size={14} />}
            {t("导入选中会话")}
          </button>
        </div>
        {history.sessions.length === 0 ? <p style={{ margin: '8px 0', fontSize: 13, color: 'var(--fg-3)' }}>{t(`没有找到包含可显示文本的历史会话。`)}</p> :
          <MigrationCandidatesCard
            sessions={history.sessions}
            checked={historyChecked}
            busy={historyImporting}
            limit={historyLimit}
            onLimitChange={setHistoryLimit}
            sourceLabel={SOURCE_META[source].label}
            onToggle={(key, checked) => {
              setHistoryChecked((previous) => {
                const next = new Set(previous);
                if (checked) next.add(key); else next.delete(key);
                return next;
              });
            }}
            onToggleAll={(keys, checked) => {
              setHistoryChecked((previous) => {
                const next = new Set(previous);
                for (const key of keys) { if (checked) next.add(key); else next.delete(key); }
                return next;
              });
            }}
          />}
      </>}
    </div>}
    <div style={{ marginTop: 20, paddingTop: 16, borderTop: '1px solid var(--line)' }}>
      <h3 style={{ margin: 0, fontSize: 14 }}>{t(`导入 JSONL 会话`)}</h3>
      <p style={{ margin: '4px 0 9px', fontSize: 12, color: 'var(--fg-3)' }}>{t(`选择 Pi、Hermes 或 Atlas CLI（atlas --print --output-format jsonl）导出的 JSONL 文件。Atlas 只在内存中读取所选文件，不改动源文件；导入前会预览并允许调整字段映射。使用同一数据目录的 \`atlas chat\` 会话已经在 Atlas 会话列表中，无需重复迁移。`)}</p>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <input aria-label={t("选择 JSONL 会话文件")} type="file" accept=".jsonl,.json,.ndjson,text/plain,application/json" disabled={jsonlBusy}
          onChange={(event) => {
            const file = event.target.files?.[0];
            if (!file) return;
            if (file.size > 32 * 1024 * 1024) { setJsonlError('文件超过 32 MiB 上限'); setJsonlPreview(null); return; }
            void file.text().then((content) => previewJsonl({ name: file.name, content })).catch((exc) => setJsonlError(String(exc)));
          }} />
        <label style={{ fontSize: 12, color: 'var(--fg-3)' }}>{t("格式")}
          <select aria-label={t("JSONL 格式")} value={jsonlFormat} disabled={jsonlBusy} onChange={(event) => {
            const format = event.target.value as typeof jsonlFormat; setJsonlFormat(format);
            if (jsonlFile) void previewJsonl(jsonlFile, format);
          }} style={{ marginLeft: 6, padding: '5px 8px', borderRadius: 8, border: '1px solid var(--line)', background: 'var(--surface)', color: 'var(--fg)' }}>
            <option value="auto">{t(`自动检测`)}</option><option value="pi">Pi</option><option value="hermes">Hermes</option><option value="atlas-cli">Atlas CLI JSONL</option>
          </select>
        </label>
        {jsonlPreview && <button className={styles.settingsAction} disabled={jsonlBusy || !jsonlPreview.message_count} onClick={() => void importJsonl()}>
          {jsonlBusy ? <LoaderCircle size={14} className={styles.settingsSpinner} /> : <CheckSquare size={14} />}{t("导入为新会话")}
        </button>}
      </div>
      {jsonlError && <p className={styles.settingsError} role="alert">{jsonlError}</p>}
      {jsonlNotice && <p className={styles.settingsSuccess} role="status">{jsonlNotice}</p>}
      {jsonlPreview && <div style={{ marginTop: 10 }}>
        <p style={{ margin: '0 0 8px', fontSize: 12.5, color: 'var(--fg-2)' }}>{t(`识别为 ${jsonlPreview.format}；${jsonlPreview.message_count} 条文本消息可导入，${jsonlPreview.invalid_lines} 行格式无效。源摘要键 ${jsonlPreview.file_key.slice(0, 12)}…（用于重复导入识别）。`)}</p>
        {jsonlPreview.format !== 'atlas-cli' && <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 8 }}>
          {(['role', 'content', 'timestamp', 'id'] as const).map((field) => <label key={field} style={{ fontSize: 11.5, color: 'var(--fg-3)' }}>{({ role: '角色字段', content: '内容字段', timestamp: '时间字段', id: '消息 ID' })[field]}
            <select aria-label={t(`JSONL ${field} 字段映射`)} value={jsonlMapping[field] ?? ''} disabled={jsonlBusy} onChange={(event) => {
              const next = { ...jsonlMapping, [field]: event.target.value }; setJsonlMapping(next);
              if (jsonlFile) void previewJsonl(jsonlFile, jsonlPreview.format, next);
            }} style={{ display: 'block', marginTop: 3, maxWidth: 220, padding: '4px 7px', borderRadius: 7, border: '1px solid var(--line)', background: 'var(--surface)', color: 'var(--fg)' }}>
              {field !== 'role' && <option value="">{t(`不映射`)}</option>}{jsonlPreview.available_fields.map((path) => <option key={path} value={path}>{path}</option>)}
            </select>
          </label>)}
        </div>}
        <ul className={styles.integrationList}>{jsonlPreview.preview.map((item, index) => <li key={`${item.role}-${index}`} style={{ listStyle: 'none', padding: '8px 12px', borderRadius: 9, background: 'var(--sunken)' }}>
          <strong style={{ fontSize: 12 }}>{item.role === 'user' ? t("用户") : t("助手")}</strong>{item.timestamp && <span style={{ marginLeft: 8, fontSize: 11, color: 'var(--fg-3)' }}>{item.timestamp}</span>}
          <p style={{ margin: '4px 0 0', whiteSpace: 'pre-wrap', fontSize: 12, color: 'var(--fg-2)' }}>{item.content}</p>
        </li>)}</ul>
      </div>}
    </div>
  </section>;
}
