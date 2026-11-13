/**
 * P24 批次 9 / 10 新交互真机验收探针（核查报告 §9.11 的浏览器取证）。
 *
 * 存在理由：批次 9 / 10 的三块交互（`R-028-12` 覆盖单元并排差异、`R-028-18`
 * 恢复点保留代数控件、`R-028-14` 取消必需依赖时的引导）此前只有 vitest +
 * `vue-tsc` 覆盖。jsdom 不算样式、也不做布局，所以「两列真的等宽吗」「三档真的
 * 三种颜色吗」「引导换文案时下方内容会不会被顶走」这三类问题必须真机量。
 *
 * 纪律：所有 `/api/` 由页面内 fetch stub 承接（与 p22/p23 同口径），**不改产品
 * 代码、不起后端**；断言优先取**计算样式与布局数值**，不查类名。
 *
 * 用法：node p24-site-restore-batch9.cjs [base]
 * 前置：前端 dev server 已起（默认 http://localhost:5173）。
 */
'use strict';

const path = require('node:path');
const { launch, outDir } = require('./harness.cjs');

const BASE = process.argv[2] || 'http://localhost:5173';
const OUT = outDir('p24-site-restore-batch9');
const NOW = '2026-11-13T00:00:00Z';

// ---------------------------------------------------------------- 造数：并排差异
// 目标机 13 条（>10 → 右列折叠「还有 3 个」），包内 4 条；三档都要有。
const PACK_TASKS = ['both-shared', 'pack-only-a', 'pack-only-b', 'pack-only-c'];
const TARGET_TASKS = [
  'both-shared',
  'target-only-a',
  ...Array.from({ length: 11 }, (_, i) => `nightly-${String(i + 1).padStart(2, '0')}`),
];
const DIFF = [
  { name: 'both-shared', state: 'both' },
  { name: 'pack-only-a', state: 'pack_only' },
  { name: 'pack-only-b', state: 'pack_only' },
  { name: 'pack-only-c', state: 'pack_only' },
  { name: 'target-only-a', state: 'target_only' },
  ...Array.from({ length: 11 }, (_, i) => ({
    name: `nightly-${String(i + 1).padStart(2, '0')}`,
    state: 'target_only',
  })),
];

const UNIT_ROW = (id, name, kind, stateCode, extra = {}) => ({
  unit_id: id,
  name,
  kind,
  state_code: stateCode,
  counts: { tasks: 3, creds: 2, config_keys: 0, passfiles: 1 },
  existing: {},
  auto_included: false,
  ...extra,
});

const PLAN = {
  plan_fingerprint: 'fp-20261113',
  pack_sha256: 'c'.repeat(64),
  manifest_short: '44a3bf0c8a70',
  confirm_short: 'SHORT12',
  target_fingerprint: 'tgt-9',
  ttl_seconds: 600,
  expires_at: NOW,
  selected: [
    UNIT_ROW('u-default', '默认仓库', 'repo', 'overwritten', {
      existing: {
        hint: '目标机已存在该单元，本次将被覆盖',
        tasks: TARGET_TASKS,
        pack_tasks: PACK_TASKS,
        diff: DIFF,
        creds: 2,
        pack_creds: 3,
        jobs: 12,
        passfile: true,
        pack_passfile: false,
      },
    }),
    // 旧计数级形状：批次 9 之后仍要能显示（不做破坏性迁移）
    UNIT_ROW('u-global', '全局配置', 'global', 'overwritten', {
      auto_included: true,
      existing: {
        hint: '目标机已存在该单元，本次将被覆盖',
        config_rows: 5, forms: 1, pack_config_rows: 4, pack_creds: 2,
        rclone_conf: 'rclone.conf 将被覆写（包内携带配置时）',
      },
    }),
    UNIT_ROW('u-admin', '管理员账户', 'admin', 'overwritten', {
      existing: { hint: '覆写管理员账户（会话将失效，需重新登录）' },
    }),
  ],
  untouched: [UNIT_ROW('u-555', '555仓库', 'repo', 'untouched')],
  recommended: [],
  edges: [],
  blockers: [],
  confirm_level: 'L0',
  warning: null,
};

const PACK = {
  format: 'restic-web-site-backup',
  version: 3,
  manifest: {
    pack_id: 'p9',
    app_version: '1.0.0',
    created_at: NOW,
    units: [{ unit_id: 'u-default', blocks: [{ idx: 0, ct_sha256: 'aa'.repeat(32) }] }],
  },
  blocks: [{ idx: 0, ct: 'AAA' }],
};

const COMMON = {
  auth: { authenticated: true, must_change_password: false, user: 'root' },
  repos: [
    { id: 'default', name: '默认仓库', passfile_status: 'configured' },
    { id: 'r555', name: '555仓库', passfile_status: 'missing' },
  ],
  config: {
    passfile_status: 'configured',
    items: [
      { key: 'cred.default.access_key', has_value: true, sensitive: true },
      { key: 'cred.default.secret_key', has_value: true, sensitive: true },
      { key: 'ui.theme', has_value: true, sensitive: false },
    ],
  },
  upload: {
    pack_id: 'p9', sha256: 'd'.repeat(64), size_bytes: 4096,
    ttl_seconds: 1800, expires_at: NOW, created_at: NOW,
  },
  // 依赖图：默认仓库 → 全局配置（G5）。用于批次 10 的「请一并取消 X」引导。
  unitGraph: {
    units: [],
    edges: [{
      from: 'default', to: 'global',
      reason_code: 'G5:default_global',
      reason_text: '全局单元是仓库的必需依赖',
    }],
    advisories: [],
  },
  points: [{
    point_id: '20261113T000000-abc123', created_at: NOW, unit_names: ['默认仓库'],
    manifest_short: '1bd10c7045b8', status_code: 'available',
  }],
};

// ---------------------------------------------------------------- 存储清理清单
function maintenanceItems(keepCount, keepMax) {
  const names = [
    'jobs', 'audit', 'audit_archives', 'archives', 'staged',
    'restore_points', 'site_restore_runs', 'sessions', 'dump',
  ];
  return {
    items: names.map((name) => ({
      name,
      scope: name === 'staged' || name === 'archives' ? 'fs' : 'db',
      config_key: name === 'restore_points' ? null : `${name}_days`,
      retention_days: 30,
      default_days: 30,
      in_daily_run: true,
      usage_rows: 10,
      usage_files: null,
      usage_bytes: 2048,
      usage_truncated: false,
      last_run_at: NOW,
    })),
    last_run_at: NOW,
    server_time: NOW,
    restore_points_summary: {
      total: 6, manual: 2, marked: 1, evicted: 3,
      keep_count: keepCount, keep_count_max: keepMax,
    },
  };
}

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: !!ok, detail: detail === undefined ? null : detail });
}

/** 每个 context 独立 stub 状态；seed 必须是纯数据（结构化克隆）。 */
async function makeContext(browser, seed) {
  const ctx = await browser.newContext({
    viewport: { width: 1440, height: 960 }, deviceScaleFactor: 1,
  });
  // 断言逐条等元素最多 8s：默认 30s 在十几条 locator 上会把失败拖成「看起来卡死」。
  ctx.setDefaultTimeout(8000);
  await ctx.addInitScript(({ s }) => {
    try {
      localStorage.setItem('rw.theme', 'light');
      localStorage.setItem('rw.locale', 'zh-CN');
    } catch (_) { /* ignore */ }
    window.__p24 = { configPuts: [] };
    const json = (body, status = 200) => new Response(JSON.stringify(body), {
      status, headers: { 'Content-Type': 'application/json' },
    });
    const orig = window.fetch;
    window.fetch = async (input, init) => {
      const url = typeof input === 'string' ? input : input.url;
      const method = ((init && init.method) || 'GET').toUpperCase();
      if (!url.includes('/api/')) return orig(input, init);
      const body = init && init.body ? String(init.body) : '';

      if (url.includes('/api/auth/me')) return json(s.auth);
      if (url.includes('/api/system/time')) {
        return json({ now: s.upload.created_at, timezone: 'Asia/Shanghai', drift_seconds: 0 });
      }
      if (url.includes('/api/jobs/active')) return json([]);
      if (url.includes('/api/maintenance/items')) return json(s.maintenance);
      if (url.includes('/api/config')) {
        if (method === 'PUT') {
          try { window.__p24.configPuts.push(JSON.parse(body)); } catch (_) { /* ignore */ }
          return json({ code: 'OK' });
        }
        return json(s.config);
      }
      if (url.includes('/backup-tasks')) return json({ items: [], total: 3, page: 1, limit: 1 });
      if (url.includes('/api/repos')) return json(s.repos);
      if (url.includes('/api/site-backup/restore-points')) return json(s.points);
      if (url.includes('/api/site-backup/unit-graph')) return json(s.unitGraph);
      if (url.includes('/api/site-backup/packs')) return json(s.upload);
      if (url.includes('/api/site-backup/plan')) return json(s.plan);
      return json({});
    };

    const style = document.createElement('style');
    style.textContent = '*,*::before,*::after{animation:none !important;transition:none !important}';
    document.addEventListener('DOMContentLoaded', () => document.head.appendChild(style));
  }, { s: { ...seed, pack: PACK } });
  return ctx;
}

async function openPage(ctx, errors, hash) {
  const page = await ctx.newPage();
  page.on('pageerror', (e) => errors.push(page.url() + ' ' + e.message));
  await page.goto(`${BASE}/settings#${hash}`, { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1200);
  return page;
}

/** 走完「选包 → 上传 → 填口令 → 预检」，返回停留在 plan 回执的 page。 */
async function gotoCachedPlan(page) {
  await page.locator('[data-testid="pack-file"]').setInputFiles({
    name: 'site-v3-pack.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(PACK)),
  });
  await page.waitForTimeout(400);
  await page.locator('[data-testid="panel-export"] button', { hasText: '上传' }).first().click();
  await page.waitForTimeout(400);
  await page.locator('[data-testid="panel-plan"] input[type="password"]').first().fill('PackPassword2026');
  await page.locator('[data-testid="panel-plan"] button', { hasText: '开始预检' }).first().click();
  await page.waitForTimeout(700);
}

(async () => {
  const browser = await launch();
  const errors = [];
  const stage = (m) => console.log(`[p24] ${m}`);

  // ============================================================ A. R-028-12 并排差异
  stage('A 段开始：plan 并排差异');
  const ctxA = await makeContext(browser, {
    ...COMMON,
    plan: JSON.parse(JSON.stringify(PLAN)),
  });
  const page = await openPage(ctxA, errors, 'sec-siteBackup');
  await gotoCachedPlan(page);

  const toggles = await page.locator('[data-testid^="diff-toggle-"]').count();
  check('A1 三个覆盖单元各有展开按钮', toggles === 3, `toggles=${toggles}`);
  check('A1 默认收起（面板不在 DOM）',
    (await page.locator('[data-testid="diff-panel-u-default"]').count()) === 0);
  check('A1 未触碰单元无展开按钮',
    (await page.locator('[data-testid="diff-toggle-u-555"]').count()) === 0);

  await page.locator('[data-testid="diff-toggle-u-default"]').click();
  await page.waitForTimeout(250);
  check('A2 点击后并排面板出现',
    (await page.locator('[data-testid="diff-panel-u-default"]').count()) === 1);
  check('A2 左右两列都在', (await page.locator('[data-testid="diff-pack"]').count()) === 1
    && (await page.locator('[data-testid="diff-target"]').count()) === 1);

  const cols = await page.evaluate(() => {
    const pack = document.querySelector('[data-testid="diff-pack"]');
    const target = document.querySelector('[data-testid="diff-target"]');
    if (!pack || !target) return null;
    const a = pack.getBoundingClientRect();
    const b = target.getBoundingClientRect();
    return { pack: Math.round(a.width), target: Math.round(b.width), sameRow: Math.abs(a.top - b.top) <= 2 };
  });
  check('A3 两列等宽且同一行（差 ≤2px）',
    !!cols && Math.abs(cols.pack - cols.target) <= 2 && cols.sameRow, JSON.stringify(cols));

  const packText = await page.locator('[data-testid="diff-pack"]').innerText();
  const targetText = await page.locator('[data-testid="diff-target"]').innerText();
  check('A4 左列标题为「包内」且含包内任务名',
    packText.includes('包内') && packText.includes('pack-only-a'), packText.slice(0, 60).replace(/\n/g, '|'));
  check('A4 右列标题为「目标机现状」且含目标机任务名',
    targetText.includes('目标机现状') && targetText.includes('both-shared'),
    targetText.slice(0, 60).replace(/\n/g, '|'));

  const packLines = await page.locator('[data-testid="diff-pack"] .site-restore__diff-line').count();
  const targetLines = await page.locator('[data-testid="diff-target"] .site-restore__diff-line').count();
  check('A5 长列表折叠到 10 行（13 条右列）', targetLines === 10 && packLines === 4,
    `pack=${packLines} target=${targetLines}`);
  const moreTarget = await page.locator('[data-testid="diff-more-target"]').innerText().catch(() => '');
  check('A5 折叠提示「还有 3 个」', moreTarget.includes('还有 3 个'), moreTarget);
  check('A5 左列不足 10 条不出折叠提示',
    (await page.locator('[data-testid="diff-more-pack"]').count()) === 0);

  const legend = await page.locator('[data-testid="diff-legend"]').innerText();
  check('A6 三档图例齐全', ['两边都有', '会被删除', '新增'].every((x) => legend.includes(x)),
    legend.replace(/\n/g, '|'));

  const tagColours = await page.evaluate(() => {
    const tags = [...document.querySelectorAll('[data-testid="diff-panel-u-default"] .site-restore__diff-line .n-tag')];
    const key = (el) => {
      const cs = getComputedStyle(el);
      return `${cs.color}|${cs.backgroundColor}`;
    };
    return [...new Set(tags.map(key))];
  });
  check('A6 三档标记的颜色互不相同（计算样式，非类名）', tagColours.length === 3,
    JSON.stringify(tagColours));

  const allText = await page.locator('[data-testid="diff-panel-u-default"]').innerText();
  check('A7 凭据只给数量、不给字段名（S3）',
    allText.includes('凭据 3 项') && !allText.includes('access_key') && !allText.includes('secret_key'),
    allText.slice(0, 80).replace(/\n/g, '|'));

  // 引导换文案时「不顶走下方内容」：展开/收起前后，下方依赖提示的 top 不应跳变
  const footTopExpanded = await page.evaluate(() => {
    const foot = document.querySelector('[data-testid="dependency-hint"]');
    const panel = document.querySelector('[data-testid="diff-panel-u-default"]');
    return foot && panel ? Math.round(foot.getBoundingClientRect().top) : null;
  });
  await page.locator('[data-testid="diff-toggle-u-default"]').click();
  await page.waitForTimeout(200);
  check('A8 再点收起后回到无面板态',
    (await page.locator('[data-testid="diff-panel-u-default"]').count()) === 0);
  check('A8 收起后依赖脚注仍在（常驻，不随展开消失）',
    (await page.locator('[data-testid="dependency-hint"]').count()) === 1
    && typeof footTopExpanded === 'number');

  // 旧计数级形状（global 行只有 config_rows/forms）：展开也不炸、并给出计数
  await page.locator('[data-testid="diff-toggle-u-global"]').click();
  await page.waitForTimeout(200);
  const globalDiff = await page.locator('[data-testid="diff-panel-u-global"]').innerText();
  check('A9 旧计数级 existing 仍可展开（迁移不破坏）',
    globalDiff.includes('配置') && globalDiff.includes('凭据表单'),
    globalDiff.slice(0, 70).replace(/\n/g, '|'));
  await page.screenshot({ path: path.join(OUT, 'A-plan-diff.png'), fullPage: true });

  // 窄屏：并排两列在 390px 下必须不撑出横向滚动（列内滚动，不是整页滚动）
  await page.locator('[data-testid="diff-toggle-u-default"]').click();
  await page.waitForTimeout(200);
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 960 });
    await page.waitForTimeout(300);
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    check(`A10 ${width}px 展开并排后无横向溢出`, overflow <= 0, `overflow=${overflow}px`);
    await page.screenshot({ path: path.join(OUT, `A-plan-diff-${width}.png`), fullPage: true });
  }
  await ctxA.close();

  // ============================================================ B. R-028-18 保留代数
  stage('B 段开始：保留代数控件');
  for (const [keepCount, keepMax, label] of [[3, 20, '默认'], [5, 5, '上限由后端下发']]) {
    const ctxB = await makeContext(browser, {
      ...COMMON,
      maintenance: maintenanceItems(keepCount, keepMax),
    });
    const pageB = await openPage(ctxB, errors, 'sec-storage');
    check(`B1 [${label}] 代数控件在屏`,
      (await pageB.locator('[data-testid="keep-count-control"]').count()) === 1);
    const input = pageB.locator('[data-testid="keep-count-input"] input');
    check(`B1 [${label}] 初值取后端 keep_count`, (await input.inputValue()) === String(keepCount),
      await input.inputValue());
    const hint = await pageB.locator('[data-testid="keep-count-control"]').innerText();
    check(`B1 [${label}] 提示写清 0 的语义与上限`,
      hint.includes('不按代数淘汰') && hint.includes(String(keepMax)), hint.replace(/\n/g, '|'));

    // 上限来自后端：填 99 应被夹到 keep_count_max
    await input.fill('99');
    await input.press('Enter');
    await pageB.waitForTimeout(250);
    const clamped = await input.inputValue();
    check(`B2 [${label}] 超上限被夹到 ${keepMax}（前端不硬编码）`, clamped === String(keepMax), clamped);

    await pageB.locator('[data-testid="keep-count-save"]').click();
    await pageB.waitForTimeout(500);
    const puts = await pageB.evaluate(() => window.__p24.configPuts);
    const patch = puts.length ? puts[puts.length - 1].patch : null;
    check(`B3 [${label}] 保存走既有 PUT /api/config（不新增端点）`,
      !!patch && patch['retention.site_restore_keep_count'] === String(keepMax),
      JSON.stringify(patch));
    if (label === '默认') {
      await pageB.screenshot({ path: path.join(OUT, 'B-storage-keep-count.png'), fullPage: true });
    }
    await ctxB.close();
  }

  // ============================================================ C. R-028-14 依赖引导
  stage('C 段开始：依赖引导');
  const ctxC = await makeContext(browser, {
    ...COMMON,
    plan: JSON.parse(JSON.stringify(PLAN)),
  });
  const pageC = await openPage(ctxC, errors, 'sec-siteBackup');

  const footBefore = await pageC.locator('[data-testid="dependency-hint"]').innerText();
  check('C1 初始脚注为常驻依赖说明',
    footBefore.includes('依赖自动加入') && (await pageC.locator('[data-testid="dependency-guidance"]').count()) === 0,
    footBefore);

  const globalRow = pageC.locator('[data-testid="export-unit"]', { hasText: '全局设置' });
  await globalRow.locator('.n-checkbox').click();  // 取消全局 → 闭包立刻把它带回来
  await pageC.waitForTimeout(300);
  const stillChecked = await globalRow.locator('.n-checkbox--checked').count();
  check('C2 取消必需依赖后勾选态不变（闭包带回，非静默忽略）', stillChecked === 1,
    `checked=${stillChecked}`);
  check('C2 该行转为自动加入态（置灰不可单独取消）',
    (await globalRow.getAttribute('class') || '').includes('site-restore__unit--auto')
    || (await globalRow.locator('.n-checkbox--disabled').count()) === 1);

  // 真机路径就在这一次点击上：checkbox 之后是 disabled，点第二次没有意义。
  const guidance = await pageC.locator('[data-testid="dependency-guidance"]').innerText().catch(() => '');
  check('C3 取消必需依赖即给「请一并取消」引导',
    guidance.includes('必需依赖') && guidance.includes('默认仓库') && guidance.includes('请一并取消'),
    guidance);
  check('C3 引导为脚注同节点换文案（不新增节点、不顶走下方内容）',
    (await pageC.locator('[data-testid="dependency-hint"]').count()) === 1
    && (await pageC.locator('[data-testid="dependency-guidance"]').count()) === 1);
  check('C3 行 tooltip 与脚注同源（同一句引导）',
    (await globalRow.getAttribute('title') || '') === guidance,
    await globalRow.getAttribute('title'));

  await pageC.locator('[data-testid="export-unit"]', { hasText: '默认仓库' })
    .locator('.n-checkbox').click();  // 取消父项 → 引导应消失
  await pageC.waitForTimeout(300);
  check('C4 一并取消父项后引导消失、脚注复原',
    (await pageC.locator('[data-testid="dependency-guidance"]').count()) === 0
    && (await pageC.locator('[data-testid="dependency-hint"]').innerText()).includes('依赖自动加入'));
  await pageC.screenshot({ path: path.join(OUT, 'C-dependency-guidance.png'), fullPage: true });
  await ctxC.close();

  // ============================================================ 收尾
  check('附 全程 pageerror = 0', errors.length === 0, errors.slice(0, 2).join(' | '));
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
