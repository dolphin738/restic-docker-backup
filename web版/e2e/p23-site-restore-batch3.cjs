/**
 * P23 批次 3「前端 12 条」真机验收探针（核查报告 §12.6 / §9 批次 3 的完成判据）。
 *
 * 存在理由：p22 只覆盖 v2 卡的静态骨架（容器 / 安全文案 / 口令门 / 旧包 / 空态 /
 * 四视口），批次 3 的 12 条（单元勾选、影响面、倒计时、环境类、包摘要、进度区、
 * 报告表格、会话警告、指纹、回滚入口、401 抑制位）全部没有真机证据。
 *
 * 纪律：所有 /api/ 请求由页面内 fetch stub 承接（与 p22 同口径），SSE 用假
 * EventSource 发一帧 progress 验证帧消费；**不改产品代码、不起后端**。
 * 反向断言：到期禁用、环境类 ✗、401 不清报告，各用独立 context，避免互相污染。
 *
 * 用法：node p23-site-restore-batch3.cjs [base]
 * 前置：前端 dev server 已起（默认 http://localhost:5173）。
 */
'use strict';

const path = require('node:path');
const { launch, outDir } = require('./harness.cjs');

const BASE = process.argv[2] || 'http://localhost:5173';
const OUT = outDir('p23-site-restore-batch3');
const NOW = '2026-11-12T00:00:00Z';

// ---------------------------------------------------------------- 造数（纯数据，可结构化克隆）
const PACK = {
  format: 'restic-web-site-backup',
  version: 3,
  manifest: {
    pack_id: 'p1',
    app_version: '1.0.0',
    created_at: NOW,
    units: [
      { unit_id: 'u-default', blocks: [{ idx: 0, ct_sha256: 'aa'.repeat(32) }] },
      { unit_id: 'u-global', blocks: [{ idx: 1, ct_sha256: 'bb'.repeat(32) }] },
    ],
  },
  blocks: [{ idx: 0, ct: 'AAA' }, { idx: 1, ct: 'BBB' }],
  signature: 'sig-placeholder',
};

// 打磨 #10 之后三态是机读码（site_restore_plan.py STATE_ADDED/STATE_OVERWRITTEN/
// STATE_UNTOUCHED = added/overwritten/untouched），中文文案由前端 i18n 决定；
// existing 字段名与 _existing_objects 逐字对齐——不按英文臆造。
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
  plan_fingerprint: 'fp-20261112',
  pack_sha256: 'c'.repeat(64),
  manifest_short: '44a3bf0c8a70',
  confirm_short: 'SHORT12',
  target_fingerprint: 'tgt-1',
  ttl_seconds: 100,
  expires_at: NOW,
  selected: [
    UNIT_ROW('u-default', '默认仓库', 'repo', 'overwritten', {
      existing: {
        hint: '目标机已存在该单元，本次将被覆盖',
        tasks: 3, jobs: 12, creds: 2, passfile: '该仓库的密码文件将被覆写',
      },
    }),
    UNIT_ROW('u-global', '全局配置', 'global', 'overwritten', {
      auto_included: true,
      existing: {
        hint: '目标机已存在该单元，本次将被覆盖',
        config_rows: 5, forms: 1, rclone_conf: 'rclone.conf 将被覆写（包内携带配置时）',
      },
    }),
    UNIT_ROW('u-admin', '管理员账户', 'admin', 'overwritten', {
      existing: { hint: '覆写管理员账户（会话将失效，需重新登录）' },
    }),
  ],
  untouched: [UNIT_ROW('u-555', '555仓库', 'repo', 'untouched')],
  recommended: [],
  edges: [{ from: 'u-default', to: 'u-global', reason: 'G5:default_global' }],
  blockers: [],
  confirm_level: 'L0',
  warning: null,
};

// label 与后端 site_restore_apply.py:916/947 的 f"单元 {index}/{total}" 一致（真机口径）。
const PROGRESS_MID = {
  current: 2, total: 3, label: '单元 2/3', phase: 'writing',
  current_unit: '全局配置', completed: ['默认仓库'],
};

const REPORT_ROWS = [
  { name: '默认仓库', status: 'ok', write_counts: { repos: 1, backup_tasks: 3 } },
  { name: '全局配置', status: 'ok', write_counts: { config: 2 } },
  { name: '管理员账户', status: 'ok', write_counts: { admin: 1 } },
];

const APPLY = {
  run_id: 'r1',
  status: 'running',
  manifest_short: '44a3bf0c8a70',
  restore_point_id: '20261112-000000-abc123',
  units: REPORT_ROWS,
  write_counts: { repos: 1, backup_tasks: 3, config: 2, admin: 1 },
  untouched_ok: true,
  error: null,
  logged_out: true,
  unit_names: ['默认仓库', '全局配置', '管理员账户'],
  confirm_level: 'L0',
  progress: PROGRESS_MID,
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
      { key: 'dump.password', has_value: true, sensitive: true },
      { key: 'ui.theme', has_value: true, sensitive: false },
    ],
  },
  upload: {
    pack_id: 'p1', sha256: 'd'.repeat(64), size_bytes: 4096,
    ttl_seconds: 1800, expires_at: NOW, created_at: NOW,
  },
  unitGraph: { units: [], edges: [], advisories: [] },
  points: [{
    point_id: '20261112T000000-abc123', created_at: NOW, unit_names: ['默认仓库'],
    manifest_short: '1bd10c7045b8', status_code: 'available',
  }],
};

function seedFor(overrides) {
  return { ...COMMON, plan: JSON.parse(JSON.stringify(PLAN)), apply: JSON.parse(JSON.stringify(APPLY)), ...overrides };
}

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: !!ok, detail: detail === undefined ? null : detail });
}

/** 每个 context 自带独立 stub 状态；seed 必须是纯数据。 */
async function makeContext(browser, seed) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 960 }, deviceScaleFactor: 1 });
  await ctx.addInitScript(({ s }) => {
    try {
      localStorage.setItem('rw.theme', 'light');
      localStorage.setItem('rw.locale', 'zh-CN');
    } catch (_) { /* ignore */ }
    window.__p23 = { exportBody: null, runCalls: 0, applyCalls: 0, planCalls: 0, unauthorized: 0 };
    const json = (body, status = 200) => new Response(JSON.stringify(body), {
      status, headers: { 'Content-Type': 'application/json' },
    });
    let runCalls = 0;
    const orig = window.fetch;
    window.fetch = async (input, init) => {
      const url = typeof input === 'string' ? input : input.url;
      const method = (init && init.method) || 'GET';
      if (!url.includes('/api/')) return orig(input, init);
      const body = init && init.body ? String(init.body) : '';

      if (url.includes('/api/auth/me')) return json(s.auth);
      if (url.includes('/api/system/time')) return json({ now: s.upload.created_at, timezone: 'Asia/Shanghai', drift_seconds: 0 });
      if (url.includes('/api/jobs/active')) return json([]);
      if (url.includes('/api/config')) return json(s.config);
      if (url.includes('/backup-tasks')) return json({ items: [], total: 3, page: 1, limit: 1 });
      if (url.includes('/api/repos/') && url.includes('/status')) {
        return json({ configured: true, connected: true, locked: false, last_error: null });
      }
      if (url.includes('/api/repos')) return json(s.repos);
      if (url.includes('/api/site-backup/restore-points')) return json(s.points);
      // 批次 4 S1-4：owner 级依赖图（探针默认给空图；edges 用例另由前端单测覆盖）。
      if (url.includes('/api/site-backup/unit-graph')) return json(s.unitGraph);
      if (url.includes('/api/site-backup/packs/') && method === 'DELETE') return json({ ok: true });
      if (url.includes('/api/site-backup/packs')) return json(s.upload);
      if (url.includes('/api/site-backup/plan')) {
        window.__p23.planCalls += 1;
        return json(s.plan);
      }
      if (url.includes('/api/site-backup/apply')) {
        window.__p23.applyCalls += 1;
        return json(s.apply);
      }
      if (url.includes('/api/site-backup/runs/r1/stream')) return json({});
      if (url.includes('/api/site-backup/runs/r1')) {
        runCalls += 1;
        window.__p23.runCalls = runCalls;
        if (s.runUnauthorized) {
          window.__p23.unauthorized += 1;
          return json({ code: 'UNAUTHORIZED' }, 401);
        }
        if (runCalls <= 2) {
          return json({
            id: 'r1', kind: 'site_restore', status: 'running', plan_fingerprint: 'fp-20261112',
            write_set_json: '{}', report_json: JSON.stringify(s.apply),
            restore_point_id: s.apply.restore_point_id, error: null,
            started_at: s.upload.created_at, finished_at: null, created_at: s.upload.created_at,
          });
        }
        return json({
          id: 'r1', kind: 'site_restore', status: 'success', plan_fingerprint: 'fp-20261112',
          write_set_json: '{}',
          report_json: JSON.stringify({ ...s.apply, status: 'success', progress: { current: 3, total: 3, label: '单元 3/3', phase: 'done', current_unit: '', completed: ['默认仓库', '全局配置', '管理员账户'] } }),
          restore_point_id: s.apply.restore_point_id, error: null,
          started_at: s.upload.created_at, finished_at: s.upload.created_at, created_at: s.upload.created_at,
        });
      }
      if (url.includes('/api/site-backup/export')) {
        try { window.__p23.exportBody = JSON.parse(body); } catch (_) { /* ignore */ }
        return json(s.pack || {});
      }
      return json({});
    };

    // 假 SSE：只发一帧 progress，不发 done（终态由轮询给出），验证 #7 帧消费。
    window.EventSource = class {
      constructor(url) {
        this.url = url;
        this._l = {};
        setTimeout(() => {
          const ev = { data: JSON.stringify({ status: 'running', progress: s.apply.progress }) };
          (this._l.progress || []).forEach((fn) => fn(ev));
        }, 80);
      }
      addEventListener(type, fn) { (this._l[type] ||= []).push(fn); }
      close() { /* no-op */ }
    };

    const style = document.createElement('style');
    style.textContent = '*,*::before,*::after{animation:none !important;transition:none !important}';
    document.addEventListener('DOMContentLoaded', () => document.head.appendChild(style));
  }, { s: { ...seed, pack: PACK } });
  return ctx;
}

async function gotoCard(ctx, errors) {
  const page = await ctx.newPage();
  page.on('pageerror', (e) => errors.push(page.url() + ' ' + e.message));
  await page.goto(BASE + '/settings#sec-siteBackup', { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1200);
  return page;
}

(async () => {
  const browser = await launch();
  const errors = [];

  // ============================================================ 主流程：#1 #6 → plan → apply → 报告
  const ctxA = await makeContext(browser, seedFor({}));
  const page = await gotoCard(ctxA, errors);
  await page.screenshot({ path: path.join(OUT, '01-export-units.png'), fullPage: true });

  // #1 单元清单：4 行 / 默认全选 3 / 1 行置灰 / 依赖提示常驻
  const unitRows = await page.locator('[data-testid="export-unit"]').count();
  const checked = await page.locator('[data-testid="export-unit"] .n-checkbox--checked').count();
  const disabledRows = await page.locator('[data-testid="unit-disabled"]').count();
  check('#1 单元清单含 2 仓 + global + admin', unitRows === 4, `rows=${unitRows}`);
  check('#1 默认全选可选项（3/4）', checked === 3, `checked=${checked}`);
  check('#1 缺口令仓库置灰且不可选', disabledRows === 1, `disabled=${disabledRows}`);
  check('#1 依赖提示常驻', (await page.locator('[data-testid="dependency-hint"]').count()) === 1);

  // 批次 4 S1-3（定版布局）：分组折叠 / 工具条；列宽与高度是固定样式，**不给用户调节**
  check('S1-3 全局与仓库两组组头', (await page.locator('[data-testid="group-global"]').count()) === 1
    && (await page.locator('[data-testid="group-repos"]').count()) === 1);
  check('S1-3 固定工具条四项', (await page.locator('[data-testid="units-clear"]').count()) === 1
    && (await page.locator('[data-testid="units-fold-all"]').count()) === 1
    && (await page.locator('[data-testid="units-search"]').count()) === 1
    && (await page.locator('[data-testid="units-title"]').count()) === 1);
  check('S1-3 无列宽/高度调节条（定版反向断言）',
    (await page.locator('input[type="range"]').count()) === 0
    && (await page.locator('[data-testid="pref-col-min"]').count()) === 0
    && (await page.locator('[data-testid="pref-max-height"]').count()) === 0);
  check('S1-3 仓库组头带单元总数', (await page.locator('[data-testid="group-name-repos"]').innerText()).includes('2'));
  await page.locator('[data-testid="group-repos"]').click();
  await page.waitForTimeout(150);
  const folded = await page.locator('[data-testid="export-unit"]').count();
  check('S1-3 折叠仓库组后行数下降（不撑高卡片）', folded === 2, `rows=${folded}`);
  await page.locator('[data-testid="units-fold-all"]').click();
  await page.waitForTimeout(150);
  check('S1-3 收起全部后列表为空', (await page.locator('[data-testid="export-unit"]').count()) === 0);
  await page.locator('[data-testid="units-fold-all"]').click();
  await page.waitForTimeout(150);
  check('S1-3 再点展开全部后行数复原', (await page.locator('[data-testid="export-unit"]').count()) === 4);
  check('S1-2 口令保存提示常驻', (await page.locator('[data-testid="password-save-hint"]').count()) === 1);

  // 批次 4 S1-6 追加（owner 2026-11-12 实测反馈）：状态位必须紧跟标题文案、且按语义分色。
  // 位置用结构化断言（nextElementSibling + 不在工具条内），颜色用暖色判据（防「又变回灰」）。
  const slotPos = await page.evaluate(() => {
    const title = document.querySelector('[data-testid="units-title"]');
    const slot = document.querySelector('[data-testid="units-status"]');
    if (!title || !slot) return null;
    return {
      next: title.nextElementSibling === slot,
      inTools: !!slot.closest('.site-restore__tools'),
      height: Math.round(slot.getBoundingClientRect().height),
    };
  });
  check('S1-6 状态位紧跟标题文案（不在工具条末端）',
    !!slotPos && slotPos.next && slotPos.inTools === false, JSON.stringify(slotPos));
  check('S1-6 状态位行高固定 22px（勾选时不改高度）', !!slotPos && slotPos.height === 22, JSON.stringify(slotPos));

  // 清空勾选 → 状态位切「未选择任何单元」，取语义色；随后恢复全选，后续断言仍按 3/4 可选项
  await page.locator('[data-testid="units-clear"]').click();
  await page.waitForTimeout(150);
  const slotColour = await page.evaluate(() => {
    const rgb = (el) => getComputedStyle(el).color.match(/[\d.]+/g).map(Number);
    const none = document.querySelector('[data-testid="units-none"]');
    const meta = document.querySelector('[data-testid="units-selected"]');
    if (!none || !meta) return null;
    return { none: rgb(none), meta: rgb(meta) };
  });
  check('S1-6 未选提示为警示暖色（语义色生效，非灰）',
    !!slotColour && slotColour.none[0] > slotColour.none[2] + 60, JSON.stringify(slotColour));
  check('S1-6 状态位颜色与普通次要文本不同',
    !!slotColour && slotColour.none.join(',') !== slotColour.meta.join(','), JSON.stringify(slotColour));
  await page.locator('[data-testid="units-all"]').click();
  await page.waitForTimeout(150);

  const selectedBefore = await page.locator('[data-testid="units-selected"]').innerText().catch(() => '');

  // 取消一个可选项 → 计数变化；再点「全选所有单元」→ 复原
  await page.locator('[data-testid="export-unit"] .n-checkbox').first().click();
  await page.waitForTimeout(150);
  const selectedAfter = await page.locator('[data-testid="units-selected"]').innerText().catch(() => '');
  check('#1 取消勾选后已选计数变化', selectedBefore !== selectedAfter, `${selectedBefore} -> ${selectedAfter}`);
  const allBtn = page.locator('[data-testid="units-all"]').first();
  await allBtn.click();
  await page.waitForTimeout(150);

  // 导出请求体：显式数组 + 置灰仓库永不进 payload
  const pwdInputs = page.locator('[data-testid="panel-export"] input[type="password"]');
  await pwdInputs.nth(0).fill('LongEnoughPass2026');
  await pwdInputs.nth(1).fill('LongEnoughPass2026');
  check('打磨#1 口令强度条在屏', (await page.locator('[data-testid="password-strength"]').count()) === 1);
  check('打磨#1 口令 + 确认两个输入框', (await pwdInputs.count()) === 2);
  await page.locator('[data-testid="panel-export"] button', { hasText: '导出 v3 包' }).first().click();
  await page.waitForTimeout(400);
  const receipt = await page.locator('[data-testid="export-receipt"]').innerText().catch(() => '');
  check('打磨#2 导出回执含 12 位指纹', /[0-9a-f]{12}/.test(receipt), receipt.slice(0, 90));
  const exportBody = await page.evaluate(() => window.__p23.exportBody);
  const payloadUnits = exportBody && exportBody.units;
  check('#1 导出传显式 units 数组', Array.isArray(payloadUnits) && payloadUnits.length === 3, JSON.stringify(payloadUnits));
  check('#1 置灰仓库不进 payload', Array.isArray(payloadUnits) && !payloadUnits.includes('r555'), JSON.stringify(payloadUnits));

  // 打磨 #9：恢复点时间按本地时区显示（MM-DD HH:mm），原始 ISO 留给 title
  const pointTime = await page.locator('[data-testid="point-time"]').first().innerText().catch(() => '');
  check('打磨#9 恢复点时间为本地 MM-DD HH:mm', /^\d{2}-\d{2} \d{2}:\d{2}$/.test(pointTime), pointTime);

  // 打磨 #10 / P2-8：状态判定只看机读码；桩数据已删掉中文 status 字段
  check('打磨#10 恢复点状态按 status_code 渲染', (await page.locator('[data-testid="point-row"]').first().innerText()).includes('可回滚'));
  check('打磨#10 恢复点区有 site-restore.key 运维提示',
    (await page.locator('[data-testid="points-key-hint"]').innerText()).includes('site-restore.key'));

  // #6 包摘要 7 项 + 清单短码
  await page.locator('[data-testid="pack-file"]').setInputFiles({
    name: 'site-v3-pack.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(PACK)),
  });
  await page.waitForTimeout(700);
  const packSummaryText = (await page.locator('[data-testid="pack-summary"]').innerText().catch(() => ''))
    + (await page.locator('[data-testid="pack-details"]').innerText().catch(() => ''));
  check('#6 包摘要在屏', packSummaryText.length > 0, packSummaryText.slice(0, 80).replace(/\n/g, '|'));
  check('#6 包摘要含格式版本', packSummaryText.includes('3'), packSummaryText.slice(0, 80).replace(/\n/g, '|'));
  check('#6 包摘要含导出时间', packSummaryText.includes('2026-11-12'), packSummaryText.slice(0, 120).replace(/\n/g, '|'));
  check('#6 包摘要含单元/块数', packSummaryText.includes('2'), packSummaryText.slice(0, 120).replace(/\n/g, '|'));
  check('S1-5 摘要含自动加入行', (await page.locator('[data-testid="pack-auto-included"]').count()) === 1);
  const shortText = await page.locator('[data-testid="pack-short"]').innerText().catch(() => '');
  check('#6 12 位清单短码（非整包回退）', /[0-9a-f]{12}/.test(shortText) && !shortText.includes('整包'), shortText.slice(0, 60));

  // 上传 → 预检
  await page.locator('[data-testid="panel-export"] button', { hasText: '上传' }).first().click();
  await page.waitForTimeout(500);
  check('打磨#4 预检前提示只能看到不透明句柄',
    (await page.locator('[data-testid="unit-name-hint"]').count()) === 1);
  const planPwd = page.locator('[data-testid="panel-plan"] input[type="password"]').first();
  await planPwd.fill('PackPassword2026');
  await page.locator('[data-testid="panel-plan"] button', { hasText: '开始预检' }).first().click();
  await page.waitForTimeout(600);
  check('plan 回执已渲染', (await page.locator('[data-testid="plan-ttl"]').count()) === 1);
  await page.screenshot({ path: path.join(OUT, '02-plan-impact.png'), fullPage: true });

  // #2 影响面三列 + 将被替换明细
  check('#2 单元行逐行渲染', (await page.locator('[data-testid="unit-row"]').count()) === 3);
  const targetStates = await page.locator('[data-testid="target-state"]').allInnerTexts();
  check('#2 目标机现状列显示「已存在」', targetStates.length === 3 && targetStates.every((x) => x.includes('已存在')), targetStates.join('|'));
  const replaceText = await page.locator('[data-testid="replace-detail"]').allInnerTexts();
  const joinedReplace = replaceText.join('|');
  check('#2 覆盖项「将被替换」明细可见', replaceText.length === 3 && joinedReplace.includes('将被替换'), joinedReplace.slice(0, 110));
  check('#2 替换明细取目标机现状数字', joinedReplace.includes('3 个任务') && joinedReplace.includes('12 条执行历史') && joinedReplace.includes('5 项配置'), joinedReplace.slice(0, 140));
  check('#2 未触碰正面清单', (await page.locator('[data-testid="untouched-list"]').innerText()).includes('555仓库'));
  // 打磨 #10：桩数据只给 state_code、不给任何中文 state —— 仍渲染成「覆盖」才说明判定已解耦
  const stateTags = await page.locator('[data-testid="state-tag"]').allInnerTexts();
  check('打磨#10 只给 state_code 也渲染出覆盖态', stateTags.length === 3 && stateTags.every((x) => x === '覆盖'), stateTags.join('/'));

  // #3 admin 行会话警告
  check('#3 admin 行会话警告', (await page.locator('[data-testid="admin-warning"]').count()) === 1);
  // #3b 依赖自动加入标记（plan.dependency hint）
  check('#2b 因依赖自动加入标记 + 提示', (await page.locator('[data-testid="auto-included"]').count()) === 1
    && (await page.locator('[data-testid="plan-dependency-hint"]').count()) === 1);

  // #4 倒计时 + ≤120s 预警
  const ttlText = await page.locator('[data-testid="plan-ttl"]').innerText();
  check('#4 倒计时显示剩余秒数', /100|9[0-9]/.test(ttlText), ttlText.replace(/\n/g, '|').slice(0, 70));
  check('#4 ≤120s 预警在屏', (await page.locator('[data-testid="panel-plan"]').innerText()).includes('预检即将过期'));

  // #5 环境类 ✓ 两项
  const envPass = await page.locator('[data-testid="env-passfile"]').innerText();
  const envConf = await page.locator('[data-testid="env-conf"]').innerText();
  check('#5 密码目录可写 ✓', envPass.includes('✓'), envPass);
  check('#5 网盘加密态一致 ✓', envConf.includes('✓'), envConf);

  // 执行 → #7 进度区
  await page.locator('[data-testid="panel-plan"] button', { hasText: '开始恢复' }).first().click();
  await page.waitForTimeout(450);
  check('#7 进度条在屏', (await page.locator('[data-testid="progress-bar"]').count()) === 1);
  check('#7 单元 x/y 文案', (await page.locator('[data-testid="progress-label"]').innerText()).includes('单元 2/3'));
  check('#7 正在写入单元名', (await page.locator('[data-testid="progress-writing"]').innerText()).includes('全局配置'));
  check('#7 已完成清单', (await page.locator('[data-testid="progress-completed"]').innerText()).includes('默认仓库'));
  check('打磨#7 可离开本页提示', (await page.locator('[data-testid="can-leave-hint"]').count()) === 1);
  check('打磨#7 日志折叠块在屏', (await page.locator('[data-testid="progress-log"]').count()) === 1);
  await page.screenshot({ path: path.join(OUT, '03-progress.png'), fullPage: true });

  // 等轮询终态 → #8 #9 #10 #11
  await page.waitForTimeout(3200);
  check('#8 报告表格在屏', (await page.locator('[data-testid="report-table"]').count()) === 1);
  check('#8 报告逐单元行', (await page.locator('[data-testid="report-row"]').count()) === 3);
  check('#8 写入计数', (await page.locator('[data-testid="report-writes"]').innerText()).length > 3);
  check('#8 未触碰字节未变', (await page.locator('[data-testid="report-untouched"]').innerText()).includes('字节未变'));
  check('#9 会话警告', (await page.locator('[data-testid="session-warning"]').count()) === 1);
  check('#9 前往登录入口', (await page.locator('[data-testid="go-login"]').count()) === 1);
  const shortRow = await page.locator('[data-testid="report-short"]').innerText();
  check('#10 包指纹 + 恢复点名同屏', shortRow.includes('44a3bf0c8a70') && shortRow.includes('20261112-000000-abc123'), shortRow.replace(/\n/g, '|'));
  check('#11 报告区回滚按钮', (await page.locator('[data-testid="report-rollback"]').count()) === 1);
  check('打磨#8 报告导出按钮在屏', (await page.locator('[data-testid="report-export"]').count()) === 1);
  check('打磨#6 报告自检三态 tag', (await page.locator('[data-testid="verify-tag"]').count()) === 3);
  const boundary = await page.locator('[data-testid="rollback-boundary-report"]').innerText();
  check('#11 边界三句紧邻按钮', boundary.includes('手工改动会丢失') && boundary.includes('未触碰单元') && boundary.includes('restic 快照'), boundary.slice(0, 90));
  await page.screenshot({ path: path.join(OUT, '04-report.png'), fullPage: true });

  // 视口与 pageerror
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 960 });
    await page.waitForTimeout(300);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    check(`附 ${width}px 无横向溢出`, overflow <= 0, `overflow=${overflow}px`);
    await page.screenshot({ path: path.join(OUT, `05-report-${width}.png`), fullPage: true });
  }
  check('附 全程 pageerror = 0', errors.length === 0, errors.slice(0, 2).join(' | '));
  await ctxA.close();

  // ============================================================ 反向：#4 到期禁用 / #5 环境类 ✗
  const shortPlan = JSON.parse(JSON.stringify(PLAN));
  shortPlan.ttl_seconds = 1;
  shortPlan.blockers = [{ code: 'PASSFILE_DIR_NOT_WRITABLE', detail: '密码目录不可写' }];
  const ctxB = await makeContext(browser, seedFor({ plan: shortPlan }));
  const pageB = await gotoCard(ctxB, errors);
  await pageB.locator('[data-testid="pack-file"]').setInputFiles({
    name: 'site-v3-pack.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(PACK)),
  });
  await pageB.waitForTimeout(300);
  await pageB.locator('[data-testid="panel-export"] button', { hasText: '上传' }).first().click();
  await pageB.waitForTimeout(350);
  await pageB.locator('[data-testid="panel-plan"] input[type="password"]').first().fill('PackPassword2026');
  await pageB.locator('[data-testid="panel-plan"] button', { hasText: '开始预检' }).first().click();
  await pageB.waitForTimeout(1900);
  check('#4 反向 到期提示在屏', (await pageB.locator('[data-testid="plan-expired"]').count()) === 1);
  const applyBtnB = pageB.locator('[data-testid="panel-plan"] button', { hasText: '开始恢复' }).first();
  check('#4 反向 到期后「开始恢复」禁用', (await applyBtnB.isDisabled()) === true);
  const envBad = await pageB.locator('[data-testid="env-passfile"]').innerText();
  check('#5 反向 blocker → 环境类 ✗', envBad.includes('✗'), envBad);
  const envConfB = await pageB.locator('[data-testid="env-conf"]').innerText();
  check('#5 反向 未命中项仍为 ✓', envConfB.includes('✓'), envConfB);
  await pageB.screenshot({ path: path.join(OUT, '06-expired-blocker.png'), fullPage: true });
  await ctxB.close();

  // ============================================================ 反向：#12 401 抑制位
  const ctxC = await makeContext(browser, seedFor({ runUnauthorized: true, plan: { ...PLAN, ttl_seconds: 900 } }));
  const pageC = await gotoCard(ctxC, errors);
  await pageC.locator('[data-testid="pack-file"]').setInputFiles({
    name: 'site-v3-pack.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(PACK)),
  });
  await pageC.waitForTimeout(300);
  await pageC.locator('[data-testid="panel-export"] button', { hasText: '上传' }).first().click();
  await pageC.waitForTimeout(350);
  await pageC.locator('[data-testid="panel-plan"] input[type="password"]').first().fill('PackPassword2026');
  await pageC.locator('[data-testid="panel-plan"] button', { hasText: '开始预检' }).first().click();
  await pageC.waitForTimeout(500);
  await pageC.locator('[data-testid="panel-plan"] button', { hasText: '开始恢复' }).first().click();
  await pageC.waitForTimeout(1800);
  const urlC = pageC.url();
  check('#12 401 后未跳登录页', !urlC.includes('/login'), urlC);
  check('#12 401 后报告仍在屏', (await pageC.locator('[data-testid="apply-report"]').count()) === 1);
  check('#12 401 确实发生过', (await pageC.evaluate(() => window.__p23.unauthorized)) > 0);
  await pageC.screenshot({ path: path.join(OUT, '07-401-report-kept.png'), fullPage: true });
  await ctxC.close();

  await browser.close();

  const failed = results.filter((r) => !r.ok);
  const summary = { total: results.length, passed: results.length - failed.length, failed: failed.length, results, pageErrors: errors };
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
