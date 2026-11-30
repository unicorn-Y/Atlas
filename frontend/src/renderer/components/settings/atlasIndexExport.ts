import { t } from '../../services/i18n';
import type { AtlasIndexData, AtlasIndexEntry, AtlasIndexSection } from './atlasIndexModel';

/**
 * Static export of the Atlas index.
 *
 * The same merged data the panel renders becomes a Markdown or JSON file, so it
 * can be read offline or handed to another agent without booting the app.
 */

function cell(value: unknown): string {
  return String(value ?? '')
    .replace(/\|/g, '\\|')
    .replace(/\r?\n/g, ' ')
    .trim();
}

function entriesByKind(entries: ReadonlyArray<AtlasIndexEntry>): Map<string, AtlasIndexEntry[]> {
  const grouped = new Map<string, AtlasIndexEntry[]>();
  for (const entry of entries) {
    const bucket = grouped.get(entry.kind);
    if (bucket) bucket.push(entry);
    else grouped.set(entry.kind, [entry]);
  }
  return grouped;
}

function visibleSections(data: AtlasIndexData): Array<AtlasIndexSection & { entries: AtlasIndexEntry[] }> {
  const grouped = entriesByKind(data.entries);
  return data.sections
    .map((section) => ({ ...section, entries: grouped.get(section.kind) ?? [] }))
    .filter((section) => section.entries.length > 0 || section.status === 'unavailable' || section.status === 'error');
}

export function buildAtlasIndexMarkdown(data: AtlasIndexData, now: Date = new Date()): string {
  const sections = visibleSections(data);
  const lines: string[] = [];

  lines.push(`# ${t('Atlas 索引')}`, '');
  lines.push(`> ${t('生成时间')}: ${now.toISOString()}`);
  lines.push(`> ${t('条目总数')}: ${data.entries.length} · ${t('类别数')}: ${sections.length}`);
  lines.push('');

  lines.push(`## ${t('类别汇总')}`, '');
  lines.push(`| ${t('类别')} | ${t('数量')} | ${t('分组')} | ${t('真源')} |`);
  lines.push('| --- | ---: | --- | --- |');
  for (const section of sections) {
    lines.push(`| ${cell(section.title)} | ${section.entries.length} | ${cell(section.group)} | ${cell(section.source)} |`);
  }
  lines.push('');

  for (const section of sections) {
    lines.push(`## ${section.title} (${section.entries.length})`, '');
    lines.push(`${t('真源')}: \`${section.source}\``);
    if (section.note) lines.push(`${t('说明')}: ${section.note}`);
    if (section.status === 'unavailable' || section.status === 'error') {
      lines.push(`${t('状态')}: ${section.status}`);
    }
    lines.push('');
    if (section.entries.length) {
      lines.push(`| ${t('名称')} | ${t('分组')} | ${t('位置')} | ${t('说明')} | ${t('状态')} |`);
      lines.push('| --- | --- | --- | --- | --- |');
      for (const entry of section.entries) {
        lines.push(
          `| ${cell(entry.name)} | ${cell(entry.group)} | ${cell(entry.location)} | ${cell(entry.description)} | ${cell(entry.status)} |`,
        );
      }
      lines.push('');
    }
  }

  const withGuides = sections.filter((section) => (section.how_to_add?.length ?? 0) > 0);
  if (withGuides.length) {
    lines.push(`## ${t('新增东西时改哪里')}`, '');
    for (const section of withGuides) {
      lines.push(`### ${section.title}`);
      for (const step of section.how_to_add ?? []) lines.push(`- ${step}`);
      lines.push('');
    }
  }

  return `${lines.join('\n').trimEnd()}\n`;
}

export function buildAtlasIndexJson(data: AtlasIndexData): string {
  return JSON.stringify(data, null, 2);
}

export function exportFileName(extension: 'json' | 'md', now: Date = new Date()): string {
  const date = now.toISOString().slice(0, 10);
  return `atlas-index-${date}.${extension}`;
}
