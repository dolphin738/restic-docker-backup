/**
 * P25 全站备份「备份→落盘→下载」链路真机探针（ADR 0005）。
 *
 * 用 page.route 在 Node 侧拦截 /api/（真实 request 出口；调用在 window.__P25_CALLS 记录，
 * 跨 reload 持久化，Node 侧无网络监听问题），验证：
 *   ①「备份」按钮文案 + 双口令一致门；② POST /backup → 回执 + 下载按钮；
 *   ③ 下载 href 指向 E86 且文件名编码；④ 保存路径 PUT /api/config 带 site.backup_output_dir；
 *   ⑤ reload 后 E87 回执恢复下载按钮；⑥ 1440/390 零溢出、零 pageerror。
 *
 * 用法：node p25-backup-landing.cjs [base]；前置：dev server :5173。
 */
'use strict';

const path = require('node:path');
const { launch, outDir } = require('./harness.cjs');

const BASE = process.argv[2] || 'http://localhost:5173';
const OUT = outDir('p25-backup-landing');
const BACKUP_NAME = 'restic-web-site-v3-0123456789ab.json';
const SHORT = '0123456789ab';
const NEW_DIR = '/srv/backup-new';
const RECEIPT = {
  backup_filename: BACKUP_NAME, manifest_short: SHORT, units: 3, blocks: 2,
};

// 所有 API 的默认响应；未列出的端点回 {}（与 harness fallback 同口径）。
const RESPONSES = {
  '/api/auth/me': { authenticated: true, must_change_password: false, user: 'root' },
  '/api/repos/default/status': {
    configured: true, connected: true, locked: false,
    capacity: { size: 1000, snaps: 5 }, last_error: null,
  },
  '/api/repos': [],
  '/api/jobs/active': [],
  '/api/config': { passfile_status: 'configured', items: [] },
  '/api/site-backup/units': [],
  '/api/site-backup/unit-graph': { units: [], edges: [], advisories: [] },
  '/api/site-backup/restore-points': [],
  '/api/system/time': { now: '2026-11-21T00:00:00Z', timezone: 'Asia/Shanghai', drift_seconds: 0 },
  '/api/site-backup/backup': RECEIPT,
  '/api/site-backup/last-backup': RECEIPT,
};

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: !!ok, detail: detail === undefined ? null : detail });
}

(async () => {
  const browser = await launch();
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 960 }, deviceScaleFactor: 1 });
  await ctx.addInitScript(() => {
    localStorage.setItem('rw.theme', 'light');
    localStorage.setItem('rw.locale', 'zh-CN');
    window.__P25_CALLS = [];
  });

  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(page.url() + ' ' + e.message));
  await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const p = new URL(url).pathname;
    await page.evaluate((c) => window.__P25_CALLS.push(c), { p, method, body: route.request().postData() });
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(RESPONSES[p] !== undefined ? RESPONSES[p] : {}),
    });
  });

  await page.goto(BASE + '/settings#sec-siteBackup', { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1200);

  const panel = page.locator('[data-testid="panel-export"]');
  const backupBtn = panel.locator('[data-testid="backup-btn"]');
  check('①备份按钮文案', (await backupBtn.innerText()).includes('备份'));
  check('①口令为空时禁用', await backupBtn.isDisabled() === true);
  await panel.locator('[data-testid="pack-password"] input[type="password"]').fill('LongEnoughPass2026');
  await page.waitForTimeout(150);
  check('①只填主口令仍禁用', await backupBtn.isDisabled() === true);
  await panel.locator('[data-testid="pack-password-confirm"] input[type="password"]').fill('LongEnoughPass2026');
  await page.waitForTimeout(150);
  check('①双口令一致后可用', await backupBtn.isDisabled() === false);

  await backupBtn.click();
  await page.waitForTimeout(500);
  const calls = await page.evaluate(() => window.__P25_CALLS);
  check('②POST /backup 已发出', calls.some((c) => c.p === '/api/site-backup/backup' && c.method === 'POST'));
  check('②下载按钮出现', await panel.locator('[data-testid="download-btn"]').count() === 1);
  const receiptText = await panel.locator('[data-testid="export-receipt"]').innerText().catch(() => '');
  check('②回执显示文件名与短码', receiptText.includes(BACKUP_NAME) && receiptText.includes(SHORT), receiptText.slice(0, 80));

  const href = await panel.locator('[data-testid="download-btn"]').getAttribute('href');
  const expectedHref = '/api/site-backup/exports/' + encodeURIComponent(BACKUP_NAME) + '/download';
  check('③下载 href 指向 E86', href === expectedHref, href);

  await panel.locator('[data-testid="backup-dir-input"] input').fill(NEW_DIR);
  await page.waitForTimeout(150);
  await panel.locator('[data-testid="backup-dir-save"]').click();
  await page.waitForTimeout(400);
  const allCalls = await page.evaluate(() => window.__P25_CALLS);
  const put = allCalls.find((c) => c.p === '/api/config' && c.method === 'PUT');
  check('④PUT /api/config 已发出', !!put, put && put.body);
  check('④配置体含 site.backup_output_dir', !!put && put.body.includes('site.backup_output_dir'), put && put.body);

  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1200);
  const afterReload = await page.evaluate(() => window.__P25_CALLS);
  check('⑤刷新后 E87 被调用', afterReload.some((c) => c.p === '/api/site-backup/last-backup' && c.method === 'GET'));
  check('⑤刷新后下载按钮仍在', await panel.locator('[data-testid="download-btn"]').count() === 1);

  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 960 });
    await page.waitForTimeout(300);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    check('⑥' + width + 'px 零横向溢出', overflow <= 1, 'overflow=' + overflow);
  }
  check('⑥全程零 pageerror', errors.length === 0, errors.join(' | '));

  await browser.close();
  await require('node:fs/promises').writeFile(
    path.join(OUT, 'results.json'), JSON.stringify(results, null, 2),
  );
  const failed = results.filter((r) => !r.ok);
  for (const r of results) console.log((r.ok ? 'PASS ' : 'FAIL ') + r.name + (r.detail ? ' — ' + r.detail : ''));
  console.log('');
  console.log((results.length - failed.length) + '/' + results.length + ' passed');
  process.exit(failed.length ? 1 : 0);
})().catch((err) => {
  console.error('FATAL', err);
  process.exit(1);
});
