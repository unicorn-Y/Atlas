// Dev helper: screenshot the running renderer (vite on :5173) in every theme.
// Usage: node frontend/scripts/ui-shots.mjs [outDir] [view...] [--width 1100] [--height 800]
// views: home, chat, agents, code, auto, memory, skills, settings, models,
//        create, workbench, devices, evolution, groups, board, annual-review
//
// The shell is a single-layer sidebar now: the five primary destinations are
// plain buttons, low-frequency pages live behind 更多空间 (older builds name the
// same trigger 更多页面). Every lookup is tolerant — a missing control logs a
// warning and the current page is still captured.
import { chromium } from 'playwright-core';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

const argv = process.argv.slice(2);
const positional = [];
const readSize = (value, fallback) => {
  const size = Number(value);
  return Number.isFinite(size) && size >= 640 ? Math.round(size) : fallback;
};
let width = 1280;
let height = 800;
for (let index = 0; index < argv.length; index += 1) {
  const arg = argv[index];
  if (arg === '--width') { width = readSize(argv[++index], width); continue; }
  if (arg.startsWith('--width=')) { width = readSize(arg.slice('--width='.length), width); continue; }
  if (arg === '--height') { height = readSize(argv[++index], height); continue; }
  if (arg.startsWith('--height=')) { height = readSize(arg.slice('--height='.length), height); continue; }
  positional.push(arg);
}
const out = positional[0] ?? 'ui-shots';
const views = positional.length > 1 ? positional.slice(1) : ['home'];
// 1100px screenshots must not overwrite the 1280px set.
const widthSuffix = width === 1280 ? '' : `-${width}`;
const themes = (process.env.THEMES ?? 'light,aurora,dark').split(',').map((theme) => theme.trim()).filter(Boolean);

const NAV = {
  home: { labels: ['首页'] },
  chat: { labels: ['对话', '聊天'] },
  agents: { labels: ['Agents'] },
  auto: { labels: ['自动化'] },
  memory: { labels: ['记忆'] },
  skills: { labels: ['技能与工具'] },
  code: { labels: ['项目'] },
  create: { labels: ['创作'] },
  workbench: { labels: ['工作台'] },
  devices: { labels: ['设备'] },
  evolution: { labels: ['自动追新'] },
  groups: { labels: ['群聊'] },
  board: { labels: ['看板'] },
  'annual-review': { labels: ['年度回顾'] },
};
const MORE_TRIGGER = /更多(空间|页面)/;

mkdirSync(out, { recursive: true });
const browser = await chromium.launch({ channel: 'msedge', headless: true });
for (const theme of themes) {
  const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1.5 });
  page.setDefaultTimeout(4000);
  await page.addInitScript((value) => localStorage.setItem('atlas.preference.appearance', value), theme);
  await page.goto('http://127.0.0.1:5173', { waitUntil: 'networkidle' });
  await page.waitForTimeout(800);

  const sidebar = page.locator('aside[aria-label="侧边栏"], nav[aria-label="主导航"]');
  const findNavButton = async (label) => {
    const options = { name: label, exact: true };
    if (await sidebar.getByRole('button', options).count()) return sidebar.getByRole('button', options).first();
    if (await page.getByRole('button', options).count()) return page.getByRole('button', options).first();
    const text = page.getByText(label, { exact: true });
    return (await text.count()) ? text.first() : null;
  };
  const openMoreMenu = async () => {
    const trigger = page.getByRole('button', { name: MORE_TRIGGER }).first();
    if (!(await trigger.count())) return false;
    try { await trigger.click({ timeout: 2500 }); } catch { console.warn('[ui-shots] 找不到或点不动「更多空间」'); return false; }
    await page.waitForTimeout(250);
    return true;
  };
  const findMoreItem = async (label) => {
    const item = page.getByRole('menuitem', { name: label, exact: true });
    if (await item.count()) return item.first();
    const fallback = page.locator('[role="menuitem"]').filter({ hasText: label });
    return (await fallback.count()) ? fallback.first() : null;
  };
  const navigate = async (label) => {
    const direct = await findNavButton(label);
    if (direct) {
      try { await direct.click({ timeout: 2500 }); return true; } catch { /* fall through to the menu */ }
    }
    if (await openMoreMenu()) {
      const item = await findMoreItem(label);
      if (item) {
        try { await item.click({ timeout: 2500 }); return true; } catch { /* warn below */ }
      }
      try { await page.keyboard.press('Escape'); } catch { /* menu already closed */ }
    }
    console.warn(`[ui-shots] 没有找到「${label}」导航，继续拍当前页面`);
    return false;
  };

  for (const view of views) {
    if (view === 'chat') {
      await navigate('对话');
      await page.waitForTimeout(1200);
    } else if (view === 'models') {
      await page.keyboard.press('Control+,'); await page.waitForTimeout(700);
    } else if (view === 'settings') {
      const settingsButton = page.getByRole('button', { name: '设置', exact: true }).first();
      if (await settingsButton.count()) { try { await settingsButton.click({ timeout: 2500 }); } catch { await page.keyboard.press('Control+,'); } }
      else await page.keyboard.press('Control+,');
      await page.waitForTimeout(1400);
      const appearance = page.getByRole('button', { name: /外观/ });
      if (await appearance.count()) { try { await appearance.first().click({ timeout: 3000 }); } catch { /* section label may have changed */ } }
      await page.waitForTimeout(700);
    } else if (NAV[view]) {
      await navigate(NAV[view].labels[0]);
      await page.waitForTimeout(900);
    } else {
      console.warn(`[ui-shots] 未知 view：${view}，继续拍当前页面`);
    }
    await page.screenshot({ path: join(out, `${view}-${theme}${widthSuffix}.png`) });
    if (view === 'settings' || view === 'models') { await page.keyboard.press('Escape'); await page.waitForTimeout(300); }
  }
  await page.close();
}
await browser.close();
console.log(`saved ${views.length} view(s) x ${themes.length} theme(s) at ${width}x${height} to ${out}`);