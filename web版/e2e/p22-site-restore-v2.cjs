/**
 * P22 全站备份 / 恢复 v2 卡真机探针（W11 验收门：v2 四组件 + 安全文案 + 交互链路）。
 *
 * 存在理由：v2 把设置页的「全站备份 / 恢复」卡整体换成恢复单元模型（W10 四组件），
 * 而既有 7 个探针没有一个覆盖它——vitest 只测组件接线、不看真实布局与横向溢出。
 *
 * 断言（全部为可观察事实）：
 * ① 设置页 siteBackup 分区渲染 v2 容器（#sec-siteBackup + 三个 panel 都在）；
 * ② R-028-11 安全文案常驻五句（信封两句 / 暂存 / DEK 窗口 / 追溯上限）；
 * ③ 导出区口令 <10 位时按钮禁用、填够后可用；
 * ④ 选到旧版本包（version=2）→ 三段式指路文案、不发上传请求；
 * ⑤ 预检区：未上传暂存时「开始预检」禁用；
 * ⑥ 恢复点区：空列表给明确空态、回滚边界三句逐字在屏上；
 * ⑦ 1440 / 960 / 768 / 390 四视口均无横向溢出；
 * ⑧ 全程 pageerror = 0。
 *
 * 用法：node p22-site-restore-v2.cjs [base]
 * 前置：前端 dev server 已起（默认 http://localhost:5173）。
 */
'use strict';

const path = require('node:path');
const { launch, outDir } = require('./harness.cjs');

const BASE = process.argv[2] || 'http://localhost:5173';
const OUT = outDir('p22-site-restore');

const NOW = '2026-11-11T02:00:00Z';
const STUBS = {
  '/api/auth/me': { authenticated: true, must_change_password: false, user: 'root' },
  '/api/repos/default/status': {
    configured: true, connected: true, locked: false,
    capacity: { size: 343_597_383_680, snaps: 142 }, last_error: null,
  },
  '/api/repos': [],
  '/api/jobs/active': [],
  '/api/system/time': { now: NOW, timezone: 'Asia/Shanghai', drift_seconds: 0 },
  '/api/config': { passfile_status: 'configured', items: [] },
  '/api/site-backup/restore-points': [],
  '/api/site-backup/packs': {
    pack_id: 'p1', sha256: 'a'.repeat(64), size_bytes: 1024,
    ttl_seconds: 1800, expires_at: '2026-11-11T02:30:00Z', created_at: NOW,
  },
};

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: !!ok, detail: detail === undefined ? null : detail });
}

(async () => {
  const browser = await launch();
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 960 }, deviceScaleFactor: 1 });
  await ctx.addInitScript(
    ({ stubs }) => {
      try {
        localStorage.setItem('rw.theme', 'light');
        localStorage.setItem('rw.locale', 'zh-CN');
      } catch {}
      const orig = window.fetch;
      const entries = Object.entries(stubs).sort((a, b) => b[0].length - a[0].length);
      window.fetch = async (input, init) => {
        const url = typeof input === 'string' ? input : input.url;
        const method = (init && init.method) || 'GET';
        if (!url.includes('/api/')) return orig(input, init);
        for (const [prefix, data] of entries) {
          if (url.startsWith(prefix) || url.includes(prefix)) {
            const body = typeof data === 'function' ? data(url, method) : data;
            return new Response(JSON.stringify(body), {
              status: 200, headers: { 'Content-Type': 'application/json' },
            });
          }
        }
        return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
      };
      const style = document.createElement('style');
      style.textContent = '*,*::before,*::after{animation:none !important;transition:none !important}';
      document.addEventListener('DOMContentLoaded', () => document.head.appendChild(style));
    },
    { stubs: STUBS },
  );

  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(page.url() + ' ' + e.message));

  await page.goto(BASE + '/settings#sec-siteBackup', { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1500);
  await page.screenshot({ path: path.join(OUT, 'v2-card-1440.png'), fullPage: true });

  // ① v2 容器与三个 panel
  const card = await page.locator('#sec-siteBackup').count();
  const panelExport = await page.locator('[data-testid="panel-export"]').count();
  const panelPlan = await page.locator('[data-testid="panel-plan"]').count();
  const panelPoints = await page.locator('[data-testid="panel-points"]').count();
  check('①v2 容器 #sec-siteBackup', card === 1, `count=${card}`);
  check('①panel-export 在屏', panelExport === 1, `count=${panelExport}`);
  check('①panel-plan 在屏', panelPlan === 1, `count=${panelPlan}`);
  check('①panel-points 在屏', panelPoints === 1, `count=${panelPoints}`);

  // ② R-028-11 安全文案五句常驻
  const html = await page.locator('#sec-siteBackup').innerHTML();
  const securitySentences = [
    '只有包、没有包口令',
    '包口令也泄露',
    '系统临时目录',
    '解包密钥',
    '追溯上限',
  ];
  for (const sentence of securitySentences) {
    check(`②安全文案「${sentence}」`, html.includes(sentence));
  }

  // ③ 导出口令按钮门
  const exportBtn = page.locator('[data-testid="panel-export"] button', { hasText: '导出' }).first();
  const disabledBefore = await exportBtn.isDisabled();
  check('③口令为空时「导出」禁用', disabledBefore === true);
  const pwd = page.locator('[data-testid="panel-export"] input[type="password"]').first();
  await pwd.fill('short');
  await page.waitForTimeout(200);
  check('③口令不足 10 位仍禁用', (await exportBtn.isDisabled()) === true);
  await pwd.fill('LongEnoughPass2026');
  await page.waitForTimeout(200);
  check('③口令足够后「导出」可用', (await exportBtn.isDisabled()) === false);

  // ④ 旧版本包 → 三段式指路、不请求上传
  let uploadCalls = 0;
  page.on('request', (req) => {
    if (req.method() === 'POST' && req.url().includes('/api/site-backup/packs')) uploadCalls += 1;
  });
  const fileInput = page.locator('[data-testid="panel-export"] input[type="file"]');
  await fileInput.setInputFiles({
    name: 'legacy-pack.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify({ format: 'restic-web-site-backup', version: 2 })),
  });
  await page.waitForTimeout(600);
  const legacyErr = await page.locator('[data-testid="export-error"]').innerText().catch(() => '');
  check('④旧包给三段式指路（这是旧版本导出的包）', legacyErr.includes('这是旧版本导出的包'), legacyErr.slice(0, 60));
  check('④旧包不发起上传请求', uploadCalls === 0, `uploadCalls=${uploadCalls}`);

  // ⑤ 未上传暂存时「开始预检」禁用
  const planBtn = page.locator('[data-testid="panel-plan"] button', { hasText: '开始预检' }).first();
  check('⑤未上传暂存时「开始预检」禁用', (await planBtn.isDisabled()) === true);

  // ⑥ 恢复点空态 + 回滚边界三句逐字
  const emptyState = await page.locator('[data-testid="points-empty"]').count();
  check('⑥恢复点空态可见', emptyState === 1, `count=${emptyState}`);
  const boundary = await page.locator('[data-testid="rollback-boundary"]').innerText().catch(() => '');
  const boundaryOk =
    boundary.includes('本次之后对这些单元的手工改动会丢失') &&
    boundary.includes('未触碰单元的手工改动不受影响') &&
    boundary.includes('也不回退 restic 快照');
  check('⑥回滚边界三句逐字', boundaryOk, boundary.slice(0, 80));

  // ⑥b 卡片标题不得被挤成竖排（2026-11-11 实测缺陷：390px 下一字一行）
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 960 });
    await page.waitForTimeout(400);
    const titleBox = await page.locator('#sec-siteBackup .n-card-header__main').first().boundingBox();
    const okTitle = !!titleBox && titleBox.height <= 40 && titleBox.width >= 80;
    check(
      `⑥b${width}px 标题不竖排`,
      okTitle,
      titleBox ? `w=${Math.round(titleBox.width)} h=${Math.round(titleBox.height)}` : 'no box',
    );
  }

  // ⑦ 四视口横向溢出
  for (const width of [1440, 960, 768, 390]) {
    await page.setViewportSize({ width, height: 960 });
    await page.waitForTimeout(400);
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    check(`⑦${width}px 无横向溢出`, overflow <= 0, `overflow=${overflow}px`);
    await page.screenshot({ path: path.join(OUT, `v2-card-${width}.png`), fullPage: true });
  }

  // ⑧ pageerror
  check('⑧全程 pageerror = 0', errors.length === 0, errors.slice(0, 3).join(' | '));

  await ctx.close();
  await browser.close();

  const failed = results.filter((r) => !r.ok);
  const summary = {
    total: results.length,
    passed: results.length - failed.length,
    failed: failed.length,
    results,
    pageErrors: errors,
  };
  require('node:fs').writeFileSync(path.join(OUT, 'report.json'), JSON.stringify(summary, null, 2), 'utf8');

  for (const r of results) {
    console.log(`${r.ok ? 'PASS' : 'FAIL'}  ${r.name}${r.detail ? '  [' + r.detail + ']' : ''}`);
  }
  console.log(`\n${summary.passed}/${summary.total} PASS`);
  process.exitCode = failed.length === 0 ? 0 : 1;
})().catch((error) => {
  console.error('探针异常：', error);
  process.exitCode = 1;
});
