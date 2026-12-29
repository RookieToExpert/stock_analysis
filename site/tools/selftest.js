#!/usr/bin/env node
'use strict';

const assert = require('assert');
const { execFileSync } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..', '..');
const HTML_PATH = path.join(ROOT, 'site', 'index.html');
const DATA_JS_PATH = path.join(ROOT, 'site', 'data.js');
const BUILD_PY_PATH = path.join(ROOT, 'site', 'build_data.py');
const HOLDINGS_PATH = path.join(ROOT, 'portfolio', 'paper', 'holdings.json');
const EVENTS_PATH = path.join(ROOT, 'portfolio', 'paper', 'events.jsonl');

function loadPaperLib(html) {
  const matches = [...html.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi)];
  assert(matches.length >= 1, 'Expected inline <script> in site/index.html');
  const scriptCode = matches.map((m) => m[1]).join('\n;\n');
  const sandbox = {
    Intl,
    Date,
    Math,
    Number,
    String,
    Array,
    Object,
    Boolean,
    RegExp,
    Error,
    Promise,
    parseFloat,
    isNaN,
    console,
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.runInNewContext(scriptCode, sandbox, { filename: 'site/index.html' });
  assert(sandbox.PaperLib, 'Expected window.PaperLib to be defined');
  return sandbox.PaperLib;
}

function loadPaperData() {
  const code = fs.readFileSync(DATA_JS_PATH, 'utf8');
  const sandbox = {};
  sandbox.window = sandbox;
  vm.runInNewContext(code, sandbox, { filename: 'site/data.js' });
  assert(sandbox.PAPER, 'Expected window.PAPER in site/data.js');
  return sandbox.PAPER;
}

function approxEqual(actual, expected, eps = 1e-6, msg = '') {
  assert(
    Math.abs(actual - expected) <= eps,
    `${msg} expected ${expected} ± ${eps}, got ${actual}`
  );
}

function assertNoCardBorderRadiusAbove2px(html) {
  const styleBlocks = [...html.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/gi)].map((m) => m[1]).join('\n');
  const decls = [...styleBlocks.matchAll(/border-radius\s*:\s*([^;}\n]+)/gi)];
  for (const m of decls) {
    const val = m[1].trim();
    const nums = [...val.matchAll(/(\d+(?:\.\d+)?)\s*(px|rem|em|%)/gi)];
    for (const n of nums) {
      const amount = parseFloat(n[1]);
      const unit = n[2].toLowerCase();
      if (unit === 'px') {
        assert(amount <= 2, `border-radius exceeds 2px: ${m[0]}`);
      } else {
        assert.fail(`border-radius must not exceed 2px: ${m[0]}`);
      }
    }
  }
}

function testBuildDataPython() {
  // 1. Verify committed site/data.js matches portfolio/paper in read-only --check mode
  execFileSync('python3', ['-I', BUILD_PY_PATH, '--check'], { cwd: ROOT, stdio: 'inherit' });

  // 2. Test build_payload in a temp directory without events.jsonl and with mock events.jsonl
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'paper-build-test-'));
  try {
    const holdingsFile = path.join(tmpDir, 'holdings.json');
    const navFile = path.join(tmpDir, 'nav.csv');
    const eventsFile = path.join(tmpDir, 'events.jsonl');

    fs.writeFileSync(
      holdingsFile,
      JSON.stringify({
        as_of: '2026-12-08',
        cash: 10000.0,
        etf_code: '515080',
        etf_name: '中证红利ETF',
        etf_shares: 10000,
        etf_price: 1.5,
        holdings: [
          { code: '601919', name: '中远海控', shares: 1200, cost: 18.0, buy_date: '2026-12-08' },
          { code: '002415', name: '海康威视', shares: 500, cost: 35.0, buy_date: '2026-12-08' },
        ],
      }),
      'utf8'
    );
    fs.writeFileSync(
      navFile,
      'date,stock_value,etf_value,cash,total,nav,h00922,bench_nav,excess\n' +
        '2026-12-08,39100.00,15000.00,10000.00,64100.00,1.0000,12070.82,1.0000,0.000000\n',
      'utf8'
    );

    const pyCode = [
      'import importlib.util, json, pathlib, sys',
      'spec = importlib.util.spec_from_file_location("build_data", sys.argv[1])',
      'mod = importlib.util.module_from_spec(spec)',
      'spec.loader.exec_module(mod)',
      'p = mod.build_payload(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4]))',
      'print(json.dumps(p, ensure_ascii=False))',
    ].join('\n');

    function buildFixturePayload({ quiet = false } = {}) {
      const outputFile = path.join(tmpDir, 'payload.json');
      const fd = fs.openSync(outputFile, 'w');
      try {
        execFileSync('python3', ['-I', '-c', pyCode, BUILD_PY_PATH, holdingsFile, navFile, eventsFile],
          { stdio: ['ignore', fd, quiet ? 'pipe' : 'inherit'] });
      } finally {
        fs.closeSync(fd);
      }
      return JSON.parse(fs.readFileSync(outputFile, 'utf8'));
    }

    // Case A: events.jsonl and pending files absent
    const payloadA = buildFixturePayload();
    const payloadA2 = buildFixturePayload();
    assert.deepStrictEqual(payloadA.events, [], 'Missing events.jsonl must yield []');
    assert.deepStrictEqual(payloadA.pending_events, [], 'Missing pending files must yield []');
    assert.match(payloadA.content_hash, /^[0-9a-f]{64}$/, 'content_hash must be 64-char lowercase hex SHA-256');
    assert.strictEqual(payloadA.content_hash, payloadA2.content_hash, 'content_hash must be deterministic');
    assert.strictEqual(payloadA.nav.length, 1);
    assert.strictEqual(typeof payloadA.nav[0].nav, 'number');
    for (const field of ['h00300', 'bench300_nav', 'excess300']) {
      assert.strictEqual(payloadA.nav[0][field], null, `old NAV CSV must emit null for ${field}`);
    }
    assert.strictEqual(payloadA.holdings[0].initial_shares, 1200);
    assert.strictEqual(payloadA.holdings[0].dividends_cash, 0);
    assert.strictEqual(payloadA.etf.initial_shares, 10000);
    assert.strictEqual(payloadA.etf.dividends_cash, 0);

    // Case B: events.jsonl present (stock cash + bonus shares, plus ETF cash)
    const [legacyHeader, legacyRow] = fs.readFileSync(navFile, 'utf8').trim().split('\n');
    fs.writeFileSync(navFile, legacyHeader + ',h00300,bench300_nav,excess300\n' +
      legacyRow + '\n2026-12-09,40000.00,15000.00,10000.00,65000.00,1.0140,12191.53,1.0100,0.004000,6502.13,1.0200,-0.005882\n');
    fs.writeFileSync(
      eventsFile,
      JSON.stringify({
        code: '601919',
        ex_date: '2026-12-15',
        booked_on: '2026-12-15',
        cash_per_share: 1.0,
        tax_rate: 0.1,
        net_cash: 900.0,
        extra_shares: 200,
      }) +
        '\n' +
        JSON.stringify({
          code: '515080',
          ex_date: '2026-12-18',
          booked_on: '2026-12-18',
          cash_per_share: 0.05,
          tax_rate: 0.0,
          net_cash: 500.0,
          extra_shares: 0,
        }) +
        '\n',
      'utf8'
    );

    const pendingFile = path.join(tmpDir, 'pending_events.jsonl');
    fs.writeFileSync(
      pendingFile,
      JSON.stringify({
        code: '601919',
        ex_date: '2026-12-15',
        cash_per_share: 1.0,
        tax_rate: 0.1,
        net_cash: 900.0,
        extra_shares: 200,
      }) +
        '\n' +
        JSON.stringify({
          code: '002415',
          ex_date: '2026-12-22',
          cash_per_share: 0.8,
          tax_rate: 0.1,
          net_cash: 360.0,
          extra_shares: 0,
        }) +
        '\n' +
        JSON.stringify({
          code: '515080',
          ex_date: '2026-12-22',
          cash_per_share: 0.04,
          tax_rate: 0.0,
          net_cash: 400.0,
          extra_shares: 0,
        }) +
        '\n',
      'utf8'
    );

    const payloadB = buildFixturePayload();
    assert.match(payloadB.content_hash, /^[0-9a-f]{64}$/, 'payloadB content_hash must be 64-char hex');
    assert.notStrictEqual(payloadB.content_hash, payloadA.content_hash, 'content_hash must change when payload changes');
    assert.strictEqual(payloadB.nav[0].bench300_nav, null);
    assert.strictEqual(payloadB.latest_nav.h00300, 6502.13);
    assert.strictEqual(payloadB.latest_nav.bench300_nav, 1.02);
    assert.strictEqual(payloadB.latest_nav.excess300, -0.005882);
    assert.strictEqual(payloadB.events.length, 2);
    assert.strictEqual(payloadB.events[0].name, '中远海控');
    assert.strictEqual(payloadB.events[1].name, '红利 ETF');
    assert.strictEqual(payloadB.pending_events.length, 2, 'Booked (code, ex_date) must be filtered out of pending_events');
    assert.strictEqual(payloadB.pending_events[0].code, '002415');
    assert.strictEqual(payloadB.pending_events[0].name, '海康威视');
    assert.strictEqual(payloadB.pending_events[1].code, '515080');
    assert.strictEqual(payloadB.pending_events[1].name, '红利 ETF');
    assert.strictEqual(payloadB.holdings[0].initial_shares, 1000);
    approxEqual(payloadB.holdings[0].dividends_cash, 900.0);
    assert.strictEqual(payloadB.holdings[1].initial_shares, 500);
    approxEqual(payloadB.holdings[1].dividends_cash, 0.0);
    assert.strictEqual(payloadB.etf.initial_shares, 10000);
    approxEqual(payloadB.etf.dividends_cash, 500.0);

    // Case C: pending_dividends.json (object wrapper & top-level array, sorting, extra fields, validation)
    fs.unlinkSync(pendingFile);
    const pendingJsonFile = path.join(tmpDir, 'pending_dividends.json');
    fs.writeFileSync(
      pendingJsonFile,
      JSON.stringify({
        pending_events: [
          { code: '515080', ex_date: '2026-12-28', cash_per_share: 0.03, plan: '每10份派0.3元' },
          { code: '002415', ex_date: '2026-12-23', cash_per_share: 0.5, extra_shares: 100 },
          { code: '601919', ex_date: '2026-12-15', cash_per_share: 1.0 },
        ],
      }),
      'utf8'
    );
    const payloadC = buildFixturePayload();
    assert.strictEqual(payloadC.pending_events.length, 2, 'pending_dividends.json must filter booked events');
    assert.strictEqual(payloadC.pending_events[0].code, '002415');
    assert.strictEqual(payloadC.pending_events[0].ex_date, '2026-12-23');
    assert.strictEqual(payloadC.pending_events[0].name, '海康威视');
    assert.strictEqual(payloadC.pending_events[0].extra_shares, 100);
    assert.strictEqual(payloadC.pending_events[1].code, '515080');
    assert.strictEqual(payloadC.pending_events[1].name, '红利 ETF');
    assert.strictEqual(payloadC.pending_events[1].plan, '每10份派0.3元');
    assert.notStrictEqual(payloadC.content_hash, payloadB.content_hash, 'content_hash must reflect pending_dividends.json');

    // Top-level array format
    fs.writeFileSync(
      pendingJsonFile,
      JSON.stringify([
        { code: '002415', name: '自定义名', ex_date: '2026-12-24', cash_per_share: 0.2 },
      ]),
      'utf8'
    );
    const payloadCArray = buildFixturePayload();
    assert.strictEqual(payloadCArray.pending_events.length, 1);
    assert.strictEqual(payloadCArray.pending_events[0].name, '自定义名');

    // Invalid pending_dividends.json structure must raise ValueError
    fs.writeFileSync(pendingJsonFile, JSON.stringify({ invalid: true }), 'utf8');
    assert.throws(() => buildFixturePayload({ quiet: true }), 'Invalid pending_dividends.json must fail');
    fs.unlinkSync(pendingJsonFile);

    // Case D: CLI write & --check read-only verification in temp sandbox + zero-share ETF build_payload
    const cliOutFile = path.join(tmpDir, 'data.js');
    const cliTestPy = [
      'import importlib.util, io, json, pathlib, sys',
      'from contextlib import redirect_stderr',
      'spec = importlib.util.spec_from_file_location("build_data", sys.argv[1])',
      'mod = importlib.util.module_from_spec(spec)',
      'spec.loader.exec_module(mod)',
      'mod.HOLDINGS_PATH = pathlib.Path(sys.argv[2])',
      'mod.NAV_PATH = pathlib.Path(sys.argv[3])',
      'mod.EVENTS_PATH = pathlib.Path(sys.argv[4])',
      'mod.OUT_PATH = pathlib.Path(sys.argv[5])',
      'err1 = io.StringIO()',
      'with redirect_stderr(err1): rc1 = mod.main(["--check"])',
      'assert rc1 == 1 and not mod.OUT_PATH.exists(), f"missing file check failed: {rc1}"',
      'rc2 = mod.main([])',
      'assert rc2 == 0 and mod.OUT_PATH.exists(), f"write failed: {rc2}"',
      'rc3 = mod.main(["--check"])',
      'assert rc3 == 0, f"clean check failed: {rc3}"',
      'tampered = mod.OUT_PATH.read_text(encoding="utf-8") + "// tampered\\n"',
      'mod.OUT_PATH.write_text(tampered, encoding="utf-8")',
      'err4 = io.StringIO()',
      'with redirect_stderr(err4): rc4 = mod.main(["--check"])',
      'assert rc4 == 1, f"tampered check must fail: {rc4}"',
      'assert mod.OUT_PATH.read_text(encoding="utf-8") == tampered, "--check must not rewrite file"',
    ].join('\n');
    execFileSync('python3', ['-I', '-c', cliTestPy, BUILD_PY_PATH, holdingsFile, navFile, eventsFile, cliOutFile], {
      stdio: 'inherit',
    });

    // Case E: zero-share ETF in holdings.json
    const zeroEtfHoldings = path.join(tmpDir, 'holdings_zero_etf.json');
    fs.writeFileSync(
      zeroEtfHoldings,
      JSON.stringify({
        as_of: '2026-12-08',
        cash: 50000.0,
        etf_code: '515080',
        etf_name: '中证红利ETF',
        etf_shares: 0,
        etf_price: 1.566,
        holdings: [
          { code: '601919', name: '中远海控', shares: 1000, cost: 18.0, buy_date: '2026-12-08' },
        ],
      }),
      'utf8'
    );
    const zeroEtfOut = path.join(tmpDir, 'zero_etf_payload.json');
    const fdZero = fs.openSync(zeroEtfOut, 'w');
    try {
      execFileSync('python3', ['-I', '-c', pyCode, BUILD_PY_PATH, zeroEtfHoldings, navFile, path.join(tmpDir, 'no_events.jsonl')],
        { stdio: ['ignore', fdZero, 'inherit'] });
    } finally {
      fs.closeSync(fdZero);
    }
    const payloadZeroEtf = JSON.parse(fs.readFileSync(zeroEtfOut, 'utf8'));
    assert.strictEqual(payloadZeroEtf.etf.shares, 0);
    assert.strictEqual(payloadZeroEtf.etf.initial_shares, 0);
    assert.strictEqual(payloadZeroEtf.etf.dividends_cash, 0);
    assert.strictEqual(payloadZeroEtf.etf.cost_amount, 0);
    assert.strictEqual(payloadZeroEtf.etf.industry, '红利 ETF');

    // Case F1-F4: Offline industry extraction (list.csv + raw.jsonl.gz only, never raw.jsonl),
    // source_result / as_of resolution, path boundary check, fallback to 未分类, and explicit vs fallback cost_amount
    const resultsRoot = path.join(tmpDir, 'results');
    const dirV03 = path.join(resultsRoot, '2026-12-08-v0.3');
    const dirV032 = path.join(resultsRoot, '2026-12-08-v0.3.2');
    const outsideDir = path.join(tmpDir, 'outside');
    fs.mkdirSync(dirV03, { recursive: true });
    fs.mkdirSync(dirV032, { recursive: true });
    fs.mkdirSync(outsideDir, { recursive: true });
    fs.writeFileSync(
      path.join(outsideDir, 'list.csv'),
      '\uFEFF层级,code,name,industry\n主名单,601919,中远海控,Z99越界目录\n',
      'utf8'
    );

    fs.writeFileSync(
      path.join(dirV03, 'list.csv'),
      '\uFEFF层级,code,name,industry\n主名单,601919,中远海控,G55水上运输业\n副名单,600001,测试股,电力热力\n副名单,600002,未知股,未知\n',
      'utf8'
    );
    // Uncompressed raw.jsonl with bogus industry must be ignored
    fs.writeFileSync(
      path.join(dirV03, 'raw.jsonl'),
      JSON.stringify({ code: '002415', industry: 'Z99不应读取未压缩文件' }) + '\n',
      'utf8'
    );
    const zlib = require('zlib');
    fs.writeFileSync(
      path.join(dirV03, 'raw.jsonl.gz'),
      zlib.gzipSync(
        Buffer.from(
          JSON.stringify({ code: '002415', industry: 'C39计算机、通信和其他电子设备制造业' }) + '\n' +
          JSON.stringify({ code: '600002', industry: '未知' }) + '\n',
          'utf8'
        )
      )
    );
    fs.writeFileSync(
      path.join(dirV032, 'list.csv'),
      '\uFEFF层级,code,name,industry\n主名单,601919,中远海控,G55新版水运\n',
      'utf8'
    );

    const indHoldingsFile = path.join(tmpDir, 'holdings_ind.json');
    const pyCodeWithResults = [
      'import importlib.util, json, pathlib, sys',
      'spec = importlib.util.spec_from_file_location("build_data", sys.argv[1])',
      'mod = importlib.util.module_from_spec(spec)',
      'spec.loader.exec_module(mod)',
      'rdir = pathlib.Path(sys.argv[5]) if sys.argv[5] else None',
      'p = mod.build_payload(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4]), results_dir=rdir)',
      'print(json.dumps(p, ensure_ascii=False))',
    ].join('\n');

    function buildWithResults(hObj, rDirArg, evFile = eventsFile, quiet = false) {
      fs.writeFileSync(indHoldingsFile, JSON.stringify(hObj), 'utf8');
      const outPath = path.join(tmpDir, 'ind_payload.json');
      const fd = fs.openSync(outPath, 'w');
      try {
        execFileSync(
          'python3',
          ['-I', '-c', pyCodeWithResults, BUILD_PY_PATH, indHoldingsFile, navFile, evFile, rDirArg],
          { stdio: ['ignore', fd, quiet ? 'pipe' : 'inherit'] }
        );
      } finally {
        fs.closeSync(fd);
      }
      return JSON.parse(fs.readFileSync(outPath, 'utf8'));
    }

    // F1: explicit source_result with "results/" prefix -> uses v0.3 list.csv + raw.jsonl.gz, ignores raw.jsonl, checks explicit & fallback cost_amount
    const payloadF1 = buildWithResults({
      as_of: '2026-12-08',
      source_result: 'results/2026-12-08-v0.3',
      cash: 10000.0,
      etf_code: '515080',
      etf_name: '中证红利ETF',
      etf_shares: 10000,
      etf_price: 1.5,
      etf_cost_amount: 15012.345,
      holdings: [
        { code: '601919', name: '中远海控', shares: 1200, cost: 18.1436, buy_date: '2026-12-08' },
        { code: '002415', name: '海康威视', shares: 500, cost: 35.0, cost_amount: 17512.345, buy_date: '2026-12-08' },
        { code: '600001', name: '测试股', shares: 100, cost: 10.0, buy_date: '2026-12-08' },
        { code: '600002', name: '未知股', shares: 100, cost: 10.0, buy_date: '2026-12-08' },
      ],
    }, resultsRoot);
    assert.strictEqual(payloadF1.holdings[0].industry, '水上运输业');
    assert.strictEqual(payloadF1.holdings[0].industry_code, 'G55');
    assert.strictEqual(payloadF1.holdings[0].industry_raw, 'G55水上运输业');
    approxEqual(payloadF1.holdings[0].cost_amount, 18143.6, 1e-6, 'fallback cost_amount uses initial_shares');
    assert.strictEqual(payloadF1.holdings[1].industry, '计算机、通信和其他电子设备制造业');
    assert.strictEqual(payloadF1.holdings[1].industry_code, 'C39');
    approxEqual(payloadF1.holdings[1].cost_amount, 17512.35, 1e-6, 'explicit holding cost_amount rounded HALF_UP');
    assert.strictEqual(payloadF1.holdings[2].industry, '电力热力');
    assert.strictEqual(payloadF1.holdings[2].industry_code, '');
    assert.strictEqual(payloadF1.holdings[3].industry, '未分类');
    assert.strictEqual(payloadF1.holdings[3].industry_code, '');
    assert.strictEqual(payloadF1.holdings[3].industry_raw, '');
    assert.strictEqual(payloadF1.etf.industry, '红利 ETF');
    approxEqual(payloadF1.etf.cost_amount, 15012.35, 1e-6, 'explicit etf_cost_amount rounded HALF_UP');

    // F2: no source_result -> matches as_of date prefix and picks latest sorted version (v0.3.2)
    const payloadF2 = buildWithResults({
      as_of: '2026-12-08',
      cash: 10000.0,
      etf_code: '515080',
      etf_name: '中证红利ETF',
      etf_shares: 10000,
      etf_price: 1.5,
      holdings: [
        { code: '601919', name: '中远海控', shares: 1200, cost: 18.0, buy_date: '2026-12-08' },
      ],
    }, resultsRoot);
    assert.strictEqual(payloadF2.holdings[0].industry, '新版水运', 'as_of prefix must pick latest sorted version');

    // F3: path traversal in source_result must be rejected safely (never reads outside/list.csv)
    const payloadF3 = buildWithResults({
      as_of: '2026-12-08',
      source_result: '../outside',
      cash: 10000.0,
      etf_code: '515080',
      etf_name: '中证红利ETF',
      etf_shares: 0,
      etf_price: 1.5,
      holdings: [
        { code: '601919', name: '中远海控', shares: 1000, cost: 18.0, buy_date: '2026-12-08' },
      ],
    }, resultsRoot, path.join(tmpDir, 'no_events.jsonl'));
    assert.strictEqual(payloadF3.holdings[0].industry, '未分类', 'path traversal in source_result must be rejected safely');
    assert.strictEqual(payloadF3.holdings[0].selection, null, 'path traversal in source_result must yield selection: null');

    // F4: nonexistent results_dir safely falls back to 未分类
    const payloadF4 = buildWithResults({
      as_of: '2026-12-08',
      cash: 10000.0,
      etf_code: '515080',
      etf_name: '中证红利ETF',
      etf_shares: 0,
      etf_price: 1.5,
      holdings: [
        { code: '601919', name: '中远海控', shares: 1000, cost: 18.0, buy_date: '2026-12-08' },
      ],
    }, path.join(tmpDir, 'nonexistent_results'), path.join(tmpDir, 'no_events.jsonl'));
    assert.strictEqual(payloadF4.holdings[0].industry, '未分类');
    assert.strictEqual(payloadF4.holdings[0].industry_code, '');
    assert.strictEqual(payloadF4.holdings[0].industry_raw, '');

    // Case F5: etf_cost/cost_amount and cleared dividend-paying stock retains Chinese name via event/trades.jsonl
    const clearedDir = path.join(tmpDir, 'cleared');
    fs.mkdirSync(clearedDir);
    const clearedHoldings = path.join(clearedDir, 'holdings.json');
    const clearedEvents = path.join(clearedDir, 'events.jsonl');
    const clearedTrades = path.join(clearedDir, 'trades.jsonl');
    fs.writeFileSync(
      clearedHoldings,
      JSON.stringify({
        as_of: '2026-12-28',
        cash: 50000.0,
        etf_code: '515080',
        etf_name: '中证红利ETF',
        etf_shares: 10000,
        etf_price: 1.566,
        etf_cost: 1.5672,
        etf_cost_amount: 15672.0,
        holdings: [
          { code: '601919', name: '中远海控', shares: 1000, cost: 18.1436, cost_amount: 18143.6, buy_date: '2026-12-08' },
        ],
      }),
      'utf8'
    );
    fs.writeFileSync(
      clearedTrades,
      JSON.stringify({ date: '2026-12-08', code: '600256', name: '广汇能源', asset_type: 'stock', action: 'buy', shares: 7000, price: 7.09, net_amount: 49667.22 }) + '\n' +
      JSON.stringify({ date: '2026-12-28', code: '600256', name: '广汇能源', asset_type: 'stock', action: 'sell', shares: 7000, price: 7.2, net_amount: 50337.0 }) + '\n',
      'utf8'
    );
    fs.writeFileSync(
      clearedEvents,
      JSON.stringify({ code: '515080', name: '中证红利ETF', ex_date: '2026-12-21', booked_on: '2026-12-21', cash_per_share: 0.02, tax_rate: 0.0, net_cash: 200.0, extra_shares: 0 }) + '\n' +
      JSON.stringify({ code: '600256', ex_date: '2026-12-25', booked_on: '2026-12-25', cash_per_share: 0.21, tax_rate: 0.2, net_cash: 1176.0, extra_shares: 0 }) + '\n' +
      JSON.stringify({ code: '600566', name: '济川药业', ex_date: '2026-12-26', booked_on: '2026-12-26', cash_per_share: 0.5, tax_rate: 0.2, net_cash: 600.0, extra_shares: 0 }) + '\n',
      'utf8'
    );
    const clearedOut = path.join(clearedDir, 'payload.json');
    const fdCleared = fs.openSync(clearedOut, 'w');
    try {
      execFileSync('python3', ['-I', '-c', pyCode, BUILD_PY_PATH, clearedHoldings, navFile, clearedEvents],
        { stdio: ['ignore', fdCleared, 'inherit'] });
    } finally {
      fs.closeSync(fdCleared);
    }
    const payloadCleared = JSON.parse(fs.readFileSync(clearedOut, 'utf8'));
    approxEqual(payloadCleared.etf.cost, 1.5672, 1e-6, 'etf.cost must prefer etf_cost');
    approxEqual(payloadCleared.etf.cost_amount, 15672.0, 1e-6, 'etf.cost_amount');
    approxEqual(payloadCleared.holdings[0].cost_amount, 18143.6, 1e-6, 'holdings[0].cost_amount');
    assert.strictEqual(payloadCleared.events[0].name, '红利 ETF', 'ETF event name must remain 红利 ETF');
    assert.strictEqual(payloadCleared.events[1].name, '广汇能源', 'Cleared stock without event name must resolve via trades.jsonl');
    assert.strictEqual(payloadCleared.events[2].name, '济川药业', 'Cleared stock with event name must keep Chinese name');

    // Case G: selection snapshot offline extraction (ignores raw.jsonl, strips industry prefix,
    // Decimal half-up quantization, cycle_peak warning dedup, journal_note extraction, path traversal safety)
    const snapResultsDir = path.join(tmpDir, 'snap_results');
    const snapRunDir = path.join(snapResultsDir, '2026-12-08-v0.3');
    const snapJournalDir = path.join(tmpDir, 'journal');
    fs.mkdirSync(snapRunDir, { recursive: true });
    fs.mkdirSync(snapJournalDir, { recursive: true });

    fs.writeFileSync(
      path.join(snapRunDir, 'list.csv'),
      '\ufeff层级,code,name,industry,price,mv,总分,质量,估值,回报,安全,动作,share_growth_5y,近期状态,人工警示,cycle_peak,cycle_peak_reasons,cycle_peak_missing\n' +
        '主名单,601919,中远海控,G55水上运输业,18.13,275908000000,90,23,30,20,17,人工补查,26.35,,周期高点警示,True,5 年归母净利润最大值/最小值>3,\n' +
        '主名单,601000,唐山港,G55水上运输业,5.29,31348000000,77,15,22,20,20,人工排雷,0.0,,,False,,\n',
      'utf8'
    );
    // Decoy uncompressed raw.jsonl that MUST be ignored
    fs.writeFileSync(
      path.join(snapRunDir, 'raw.jsonl'),
      JSON.stringify({ code: '601919', industry: 'Z99伪造行业', 总分: 1, metrics: { roe_med: 1.0, ep: 1.0, sust_yield: 1.0, payout: 1.0 } }) + '\n',
      'utf8'
    );
    const snapRawLines = [
      JSON.stringify({
        code: '601919',
        industry: 'G55水上运输业',
        总分: 90, 质量: 23, 估值: 30, 回报: 20, 安全: 17,
        cycle_peak: true,
        cycle_peak_reasons: ['5 年归母净利润最大值/最小值>3'],
        人工警示: ['周期高点警示', '存贷双高'],
        排雷: ['存贷双高'],
        近期状态: ['运价波动'],
        metrics: { roe_med: 22.6, ep: 12.4426, sust_yield: 8.1829, payout: 39.7098 },
      }),
      JSON.stringify({
        code: '601000',
        industry: 'G55水上运输业',
        总分: 77, 质量: 15, 估值: 22, 回报: 20, 安全: 20,
        cycle_peak: false,
        cycle_peak_reasons: [],
        人工警示: [],
        排雷: [],
        近期状态: [],
        metrics: { roe_med: 9.76, ep: 6.590076, sust_yield: 4.3478486, payout: 70.397047 },
      }),
    ].join('\n') + '\n';
    const snapPy = [
      'import gzip, importlib.util, json, pathlib, sys',
      'gz_path = pathlib.Path(sys.argv[2])',
      'with gzip.open(gz_path, "wt", encoding="utf-8") as f: f.write(sys.argv[3])',
      'spec = importlib.util.spec_from_file_location("build_data", sys.argv[1])',
      'mod = importlib.util.module_from_spec(spec)',
      'spec.loader.exec_module(mod)',
      'p1 = mod.build_payload(pathlib.Path(sys.argv[4]), pathlib.Path(sys.argv[5]), pathlib.Path(sys.argv[6]), results_dir=pathlib.Path(sys.argv[7]), journal_dir=pathlib.Path(sys.argv[8]))',
      'p2 = mod.build_payload(pathlib.Path(sys.argv[9]), pathlib.Path(sys.argv[5]), pathlib.Path(sys.argv[6]), results_dir=pathlib.Path(sys.argv[7]), journal_dir=pathlib.Path(sys.argv[8]))',
      'print(json.dumps({"normal": p1, "traversal": p2}, ensure_ascii=False))',
    ].join('\n');

    fs.writeFileSync(
      path.join(snapJournalDir, '601919-中远海控.md'),
      '# 601919 中远海控\n\n**结论（初版）：观察运价。**\n\n**定位：周期高点仓 · 控仓 → 严守卖出线，持续跟踪长协运价与分红兑现情况，超过八十字的部分需要自动截断以保持卡片紧凑显示效果。**\n',
      'utf8'
    );
    fs.writeFileSync(path.join(snapJournalDir, 'TEMPLATE.md'), '# 模板\n\n**结论：不应被读取**\n', 'utf8');

    const snapHoldingsFile = path.join(tmpDir, 'holdings_snap.json');
    fs.writeFileSync(
      snapHoldingsFile,
      JSON.stringify({
        as_of: '2026-12-08',
        cash: 10000.0,
        etf_code: '515080',
        etf_name: '中证红利ETF',
        etf_shares: 10000,
        etf_price: 1.5,
        holdings: [
          { code: '601919', name: '中远海控', shares: 1200, cost: 18.0, buy_date: '2026-12-08', missed_main_count: 2 },
          { code: '601000', name: '唐山港', shares: 5000, cost: 5.29, buy_date: '2026-12-08', missed_main_count: 0 },
          { code: '999999', name: '缺失样本', shares: 300, cost: 10.0, buy_date: '2026-12-08', missed_main_count: 1 },
        ],
      }),
      'utf8'
    );
    const traversalHoldingsFile = path.join(tmpDir, 'holdings_traversal.json');
    fs.writeFileSync(
      traversalHoldingsFile,
      JSON.stringify({
        as_of: '2026-12-08',
        source_result: '../outside',
        cash: 10000.0,
        etf_code: '515080',
        etf_name: '中证红利ETF',
        etf_shares: 10000,
        etf_price: 1.5,
        holdings: [
          { code: '601919', name: '中远海控', shares: 1200, cost: 18.0, buy_date: '2026-12-08' },
        ],
      }),
      'utf8'
    );
    const snapOutFile = path.join(tmpDir, 'snap_out.json');
    const fdSnap = fs.openSync(snapOutFile, 'w');
    try {
      execFileSync(
        'python3',
        [
          '-I', '-c', snapPy, BUILD_PY_PATH,
          path.join(snapRunDir, 'raw.jsonl.gz'), snapRawLines,
          snapHoldingsFile, navFile, path.join(tmpDir, 'no_events.jsonl'),
          snapResultsDir, snapJournalDir, traversalHoldingsFile,
        ],
        { stdio: ['ignore', fdSnap, 'inherit'] }
      );
    } finally {
      fs.closeSync(fdSnap);
    }
    const snapRes = JSON.parse(fs.readFileSync(snapOutFile, 'utf8'));
    const h601919 = snapRes.normal.holdings.find((h) => h.code === '601919');
    const h601000 = snapRes.normal.holdings.find((h) => h.code === '601000');
    const h999999 = snapRes.normal.holdings.find((h) => h.code === '999999');
    assert(h601919 && h601919.selection, '601919 must have selection snapshot');
    assert.strictEqual(h601919.selection.snapshot_date, '2026-12-08');
    assert.strictEqual(h601919.selection.industry, '水上运输业', 'must strip industry prefix and ignore raw.jsonl decoy');
    assert.strictEqual(h601919.selection.total_score, 90, 'must read raw.jsonl.gz/list.csv and ignore raw.jsonl');
    assert.strictEqual(h601919.selection.cycle_peak, true);
    assert.deepStrictEqual(h601919.selection.warnings, ['存贷双高'], 'must dedup warnings and strip 周期高点警示 when cycle_peak is true');
    assert.deepStrictEqual(h601919.selection.recent_status, ['运价波动']);
    assert.strictEqual(h601919.selection.missed_main_count, 2);
    assert.strictEqual(h601919.missed_main_count, 2);
    assert(typeof h601919.selection.journal_note === 'string' && h601919.selection.journal_note.startsWith('定位：'), 'must extract last decision line');
    assert(h601919.selection.journal_note.length <= 80, 'journal_note must be truncated to <= 80 chars');
    assert(!h601919.selection.journal_note.includes('·') && !h601919.selection.journal_note.includes('→'), 'journal_note must strip forbidden symbols');

    assert(h601000 && h601000.selection, '601000 must have selection snapshot');
    assert.strictEqual(h601000.selection.roe_med, 9.8);
    assert.strictEqual(h601000.selection.ep, 6.6);
    assert.strictEqual(h601000.selection.sust_yield, 4.3, 'Decimal ROUND_HALF_UP must keep 4.3478 -> 4.3');
    assert.strictEqual(h601000.selection.payout, 70);
    assert.strictEqual(h601000.selection.journal_note, null, 'missing journal file must yield null');

    assert.strictEqual(h999999.selection, null, 'unmatched holding must degrade to selection: null');
    assert.strictEqual(h999999.missed_main_count, 1);

    assert.strictEqual(snapRes.traversal.holdings[0].selection, null, 'path traversal source_result must be rejected safely');
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

function createStaticFixturePaper() {
  const nav = [
    { date: '2026-12-08', stock_value: 884562.0, etf_value: 105391.8, cash: 9303.73, total: 999257.53, nav: 1.0, h00922: 12070.82, bench_nav: 1.0, excess: 0.0, h00300: 6047.49, bench300_nav: 1.0, excess300: 0.0 },
    { date: '2026-12-09', stock_value: 882011.0, etf_value: 104786.1, cash: 9303.73, total: 996100.83, nav: 0.9968, h00922: 12019.94, bench_nav: 0.9958, excess: 0.001061, h00300: 6020.63, bench300_nav: 0.9956, excess300: 0.001288 },
    { date: '2026-12-10', stock_value: 881560.0, etf_value: 105122.6, cash: 9303.73, total: 995986.33, nav: 0.9967, h00922: 12044.27, bench_nav: 0.9978, excess: -0.001076, h00300: 6052.59, bench300_nav: 1.0008, excess300: -0.004113 },
    { date: '2026-12-11', stock_value: 880664.0, etf_value: 104988.0, cash: 9303.73, total: 994955.73, nav: 0.9957, h00922: 12041.13, bench_nav: 0.9975, excess: -0.00185, h00300: 6013.65, bench300_nav: 0.9944, excess300: 0.001298 },
    { date: '2026-12-14', stock_value: 894914.0, etf_value: 106872.4, cash: 9303.73, total: 1011090.13, nav: 1.0118, h00922: 12215.4, bench_nav: 1.012, excess: -0.000135, h00300: 6026.9, bench300_nav: 0.9966, excess300: 0.015298 },
    { date: '2026-12-15', stock_value: 901187.0, etf_value: 107007.0, cash: 9303.73, total: 1017497.73, nav: 1.0183, h00922: 12249.83, bench_nav: 1.0148, excess: 0.003374, h00300: 6016.46, bench300_nav: 0.9949, excess300: 0.023505 },
    { date: '2026-12-16', stock_value: 895371.0, etf_value: 106468.6, cash: 9303.73, total: 1011143.33, nav: 1.0119, h00922: 12182.86, bench_nav: 1.0093, excess: 0.002589, h00300: 6023.07, bench300_nav: 0.996, excess300: 0.015997 },
    { date: '2026-12-17', stock_value: 888415.0, etf_value: 105728.3, cash: 9303.73, total: 1003447.03, nav: 1.0042, h00922: 12091.95, bench_nav: 1.0018, excess: 0.002438, h00300: 6019.07, bench300_nav: 0.9953, excess300: 0.008934 },
    { date: '2026-12-18', stock_value: 896929.0, etf_value: 106266.7, cash: 9303.73, total: 1012499.43, nav: 1.0133, h00922: 12159.99, bench_nav: 1.0074, excess: 0.005821, h00300: 6020.46, bench300_nav: 0.9955, excess300: 0.017801 },
    { date: '2026-12-21', stock_value: 890000.0, etf_value: 104315.0, cash: 10649.73, total: 1004964.73, nav: 1.0057, h00922: 12080.23, bench_nav: 1.0008, excess: 0.004928, h00300: 6015.69, bench300_nav: 0.9947, excess300: 0.011028 },
    { date: '2026-12-22', stock_value: 901042.0, etf_value: 104853.4, cash: 10649.73, total: 1016545.13, nav: 1.0173, h00922: 12158.47, bench_nav: 1.0073, excess: 0.009967, h00300: 5969.06, bench300_nav: 0.987, excess300: 0.030667 },
    { date: '2026-12-23', stock_value: 911787.0, etf_value: 105391.8, cash: 10649.73, total: 1027828.53, nav: 1.0286, h00922: 12221.27, bench_nav: 1.0125, excess: 0.01593, h00300: 5928.25, bench300_nav: 0.9803, excess300: 0.049281 },
    { date: '2026-12-24', stock_value: 907249.0, etf_value: 104920.7, cash: 10649.73, total: 1022819.43, nav: 1.0236, h00922: 12152.73, bench_nav: 1.0068, excess: 0.01668, h00300: 5928.32, bench300_nav: 0.9803, excess300: 0.044155 },
    { date: '2026-12-25', stock_value: 914036.0, etf_value: 105324.5, cash: 11825.73, total: 1031186.23, nav: 1.032, h00922: 12203.8, bench_nav: 1.011, excess: 0.020708, h00300: 5888.24, bench300_nav: 0.9737, excess300: 0.059862 },
  ];
  return {
    as_of: '2026-12-08',
    inception_date: '2026-12-08',
    initial_capital: 1000000.0,
    cash: 11825.73,
    etf: {
      code: '515080',
      name: '中证红利ETF',
      shares: 67300,
      cost: 1.566,
      initial_shares: 67300,
      dividends_cash: 1346.0,
    },
    holdings: [
      { code: '601919', name: '中远海控', shares: 2700, cost: 18.1436, buy_date: '2026-12-08', initial_shares: 2700, dividends_cash: 0.0 },
      { code: '600566', name: '济川药业', shares: 1500, cost: 32.4243, buy_date: '2026-12-08', initial_shares: 1500, dividends_cash: 0.0 },
      { code: '600511', name: '国药股份', shares: 1700, cost: 29.332, buy_date: '2026-12-08', initial_shares: 1700, dividends_cash: 0.0 },
      { code: '601225', name: '陕西煤业', shares: 1700, cost: 28.5414, buy_date: '2026-12-08', initial_shares: 1700, dividends_cash: 0.0 },
      { code: '600741', name: '华域汽车', shares: 3200, cost: 15.3515, buy_date: '2026-12-08', initial_shares: 3200, dividends_cash: 0.0 },
      { code: '603816', name: '顾家家居', shares: 1800, cost: 26.9402, buy_date: '2026-12-08', initial_shares: 1800, dividends_cash: 0.0 },
    ],
    nav,
    events: [
      { code: '515080', name: '红利 ETF', ex_date: '2026-12-21', booked_on: '2026-12-21', cash_per_share: 0.02, tax_rate: 0.0, net_cash: 1346.0, extra_shares: 0 },
      { code: '600256', name: '广汇能源', ex_date: '2026-12-25', booked_on: '2026-12-25', cash_per_share: 0.21, tax_rate: 0.2, net_cash: 1176.0, extra_shares: 0 },
    ],
    pending_events: [],
    latest_nav: nav[nav.length - 1],
    content_hash: '3b6521b9bc083231c8db7f9aba4684914c606bf1ea87e44c2cbe8a91a37855b6',
  };
}

function assertProductionPaperContract(Lib, paper, holdingsRaw, eventsRaw, label = 'prod') {
  const extraSharesByCode = new Map();
  const dividendsCashCentsByCode = new Map();
  for (const ev of eventsRaw) {
    const code = String(ev.code).trim();
    extraSharesByCode.set(code, (extraSharesByCode.get(code) || 0) + Number(ev.extra_shares || 0));
    dividendsCashCentsByCode.set(
      code,
      (dividendsCashCentsByCode.get(code) || 0) + Math.round(Number(ev.net_cash || 0) * 100)
    );
  }

  assert.strictEqual(paper.holdings.length, holdingsRaw.holdings.length, `[${label}] holdings length`);
  assert.match(paper.content_hash, /^[0-9a-f]{64}$/, `[${label}] content_hash must be 64-char hex SHA-256`);
  approxEqual(paper.cash, holdingsRaw.cash, 1e-6, `[${label}] cash`);
  assert.strictEqual(paper.initial_capital, 1000000, `[${label}] initial_capital should be 1,000,000`);
  assert.strictEqual(paper.etf.code, holdingsRaw.etf_code, `[${label}] etf.code`);
  assert.strictEqual(paper.etf.shares, holdingsRaw.etf_shares, `[${label}] etf.shares`);
  assert.strictEqual(
    paper.etf.initial_shares,
    holdingsRaw.etf_shares - (extraSharesByCode.get(holdingsRaw.etf_code) || 0),
    `[${label}] etf.initial_shares`
  );
  approxEqual(
    paper.etf.dividends_cash,
    (dividendsCashCentsByCode.get(holdingsRaw.etf_code) || 0) / 100,
    1e-6,
    `[${label}] etf dividends_cash`
  );
  const expectedEtfCost = holdingsRaw.etf_cost != null ? holdingsRaw.etf_cost : holdingsRaw.etf_price;
  approxEqual(paper.etf.cost, expectedEtfCost, 1e-6, `[${label}] etf cost`);
  assert.strictEqual(paper.etf.industry, '红利 ETF', `[${label}] etf industry must be 红利 ETF`);
  assert.strictEqual(typeof paper.etf.cost_amount, 'number', `[${label}] etf cost_amount must be number`);
  const expectedEtfCostAmount = holdingsRaw.etf_cost_amount != null
    ? holdingsRaw.etf_cost_amount
    : Math.round(expectedEtfCost * paper.etf.initial_shares * 100) / 100;
  approxEqual(paper.etf.cost_amount, expectedEtfCostAmount, 1e-6, `[${label}] etf cost_amount`);
  for (let i = 0; i < holdingsRaw.holdings.length; i++) {
    const code = holdingsRaw.holdings[i].code;
    assert.strictEqual(paper.holdings[i].code, code, `[${label}] holdings[${i}].code`);
    assert.strictEqual(paper.holdings[i].shares, holdingsRaw.holdings[i].shares, `[${label}] holdings[${i}].shares`);
    assert.strictEqual(
      paper.holdings[i].initial_shares,
      holdingsRaw.holdings[i].shares - (extraSharesByCode.get(code) || 0),
      `[${label}] holdings[${i}].initial_shares`
    );
    approxEqual(
      paper.holdings[i].dividends_cash,
      (dividendsCashCentsByCode.get(code) || 0) / 100,
      1e-6,
      `[${label}] dividends_cash[${i}]`
    );
    approxEqual(paper.holdings[i].cost, holdingsRaw.holdings[i].cost, 1e-6, `[${label}] cost[${i}]`);
    assert.strictEqual(typeof paper.holdings[i].cost_amount, 'number', `[${label}] cost_amount[${i}]`);
    const expectedCostAmount = holdingsRaw.holdings[i].cost_amount != null
      ? holdingsRaw.holdings[i].cost_amount
      : Math.round(holdingsRaw.holdings[i].cost * paper.holdings[i].initial_shares * 100) / 100;
    approxEqual(paper.holdings[i].cost_amount, expectedCostAmount, 1e-6, `[${label}] cost_amount[${i}]`);
    assert(typeof paper.holdings[i].industry === 'string' && paper.holdings[i].industry.length > 0, `[${label}] industry[${i}]`);
    assert.strictEqual(typeof paper.holdings[i].industry_code, 'string', `[${label}] industry_code[${i}]`);
    assert.strictEqual(typeof paper.holdings[i].industry_raw, 'string', `[${label}] industry_raw[${i}]`);
  }
  assert(Array.isArray(paper.nav) && paper.nav.length >= 1, `[${label}] nav should be non-empty array`);
  assert.strictEqual(typeof paper.nav[0].nav, 'number', `[${label}] nav[0].nav`);
  assert.strictEqual(typeof paper.nav[0].bench_nav, 'number', `[${label}] nav[0].bench_nav`);
  assert(Array.isArray(paper.events), `[${label}] events should be an array`);
  assert.strictEqual(paper.events.length, eventsRaw.length, `[${label}] events length should match events.jsonl`);
  assert(Array.isArray(paper.pending_events), `[${label}] pending_events should be an array`);
  assert(paper.latest_nav && paper.latest_nav.date, `[${label}] latest_nav should exist`);

  // Dynamic active holdings contract (supports 0 stocks, etf.shares === 0, all-cash, arbitrary codes)
  const activeStocks = holdingsRaw.holdings.filter((h) => Number(h.shares) > 0);
  const hasActiveEtf = Boolean(paper.etf && Number(paper.etf.shares) > 0);
  const expectedTotalCount = activeStocks.length + (hasActiveEtf ? 1 : 0);

  const emptyRes = Lib.computePortfolio(paper, {});
  assert.strictEqual(emptyRes.allFailed, expectedTotalCount > 0, `[${label}] emptyRes.allFailed`);
  assert.strictEqual(emptyRes.quotedCount, 0, `[${label}] emptyRes.quotedCount`);
  assert.strictEqual(emptyRes.totalCount, expectedTotalCount, `[${label}] emptyRes.totalCount`);

  const mockQuotes = {};
  for (const h of paper.holdings) {
    if (!(Number(h.shares) > 0)) continue;
    mockQuotes[h.code] = {
      name: h.name,
      code: h.code,
      price: h.cost * 1.02,
      prevClose: h.cost,
      change: h.cost * 0.02,
      changePct: 0.02,
      timestamp: '20261209143000',
    };
  }
  const etfPrice = Number(paper.etf.cost) > 0 ? Number(paper.etf.cost) : 1.566;
  mockQuotes[paper.etf.code] = {
    name: paper.etf.name,
    code: paper.etf.code,
    price: etfPrice * 0.99,
    prevClose: etfPrice,
    change: -etfPrice * 0.01,
    changePct: -0.01,
    timestamp: '20261209143005',
  };
  mockQuotes['510300'] = {
    name: '沪深300ETF',
    code: '510300',
    price: 4.04,
    prevClose: 4.0,
    change: 0.04,
    changePct: 0.01,
    timestamp: '20261209143005',
  };

  const fullRes = Lib.computePortfolio(paper, mockQuotes);
  assert.strictEqual(fullRes.allFailed, false, `[${label}] fullRes.allFailed`);
  assert.strictEqual(fullRes.quotedCount, expectedTotalCount, `[${label}] fullRes.quotedCount`);
  assert.strictEqual(fullRes.totalCount, expectedTotalCount, `[${label}] fullRes.totalCount`);
  assert.strictEqual(fullRes.latestTimestamp, '20261209143005', `[${label}] fullRes.latestTimestamp`);
  const expectedMv = activeStocks.reduce((acc, h) => acc + h.cost * 1.02 * h.shares, 0) +
    (hasActiveEtf ? etfPrice * 0.99 * paper.etf.shares : 0) + paper.cash;
  approxEqual(fullRes.totalAsset, expectedMv, 1e-4, `[${label}] totalAsset`);

  const alloc = fullRes.allocation;
  approxEqual(alloc.stockValue + alloc.etfValue + alloc.cashValue, fullRes.totalAsset, 1e-4, `[${label}] 3-tier sum`);
  if (fullRes.totalAsset > 0) {
    approxEqual(alloc.stockWeight + alloc.etfWeight + alloc.cashWeight, 1.0, 1e-12, `[${label}] weights sum`);
    const pctSum = parseFloat(alloc.stockPctText) + parseFloat(alloc.etfPctText) + parseFloat(alloc.cashPctText);
    approxEqual(pctSum, 100.0, 1e-9, `[${label}] formatted percentages sum to 100.00%`);
  }
  const degradedAllocText = Lib.formatAllocationSummary(alloc, false);
  assert(degradedAllocText.includes('--（--）') && !degradedAllocText.includes('NaN'),
    `[${label}] Degraded allocation summary must show -- without NaN`);
  const readyAllocText = Lib.formatAllocationSummary(alloc, true);
  assert(readyAllocText.includes(`股票 ${activeStocks.length} / 20 只`) && readyAllocText.includes('红利 ETF') && readyAllocText.includes('现金'),
    `[${label}] Ready allocation summary must show active stock count and all 3 tiers`);

  // Industry aggregation reconciliation contract
  const indRows = Lib.buildIndustryRows(fullRes, 'weight', 'desc');
  const indMvSum = indRows.reduce((acc, r) => acc + (r.marketValue || 0), 0);
  approxEqual(indMvSum + paper.cash, fullRes.totalAsset, 1e-4, `[${label}] industry marketValue sum + cash === totalAsset`);
  const itemPnlSum = fullRes.items.reduce((acc, it) => acc + (it.sincePnl || 0), 0);
  const indPnlSum = indRows.reduce((acc, r) => acc + (r.sincePnl || 0), 0);
  approxEqual(indPnlSum, itemPnlSum, 1e-4, `[${label}] industry sincePnl sum === items sincePnl sum`);
  if (hasActiveEtf) {
    assert.strictEqual(indRows[indRows.length - 1].isEtf, true, `[${label}] ETF industry row must be pinned at bottom`);
  }

  if (expectedTotalCount > 0) {
    const partialQuotes = { ...mockQuotes };
    const firstActiveCode = fullRes.items[0].code;
    delete partialQuotes[firstActiveCode];
    const partialRes = Lib.computePortfolio(paper, partialQuotes);
    assert.strictEqual(partialRes.allFailed, expectedTotalCount === 1, `[${label}] partialRes.allFailed`);
    assert.strictEqual(partialRes.quotedCount, expectedTotalCount - 1, `[${label}] partialRes.quotedCount`);
    assert.strictEqual(partialRes.hasMissingQuotes, true, `[${label}] partialRes.hasMissingQuotes`);
    assert.strictEqual(partialRes.items[0].hasQuote, false, `[${label}] partialRes.items[0].hasQuote`);
  }
  return fullRes;
}

async function run() {
  // 0. Python build_data.py tests (including missing events.jsonl)
  testBuildDataPython();

  const html = fs.readFileSync(HTML_PATH, 'utf8');
  const Lib = loadPaperLib(html);
  const PROD_PAPER = loadPaperData();
  const holdingsRaw = JSON.parse(fs.readFileSync(HOLDINGS_PATH, 'utf8'));
  const eventsRaw = fs.existsSync(EVENTS_PATH)
    ? fs.readFileSync(EVENTS_PATH, 'utf8').split(/\r?\n/).filter((line) => line.trim()).map((line) => JSON.parse(line))
    : [];

  // 1. Production data.js contract against holdings.json, nav.csv, events.jsonl (dynamic active holdings)
  assertProductionPaperContract(Lib, PROD_PAPER, holdingsRaw, eventsRaw, 'production');

  // 1a. Production 2026-12-08 selection snapshot contract (independent of 39a synthetic mutation tests)
  assert.strictEqual(PROD_PAPER.holdings.length, 18, 'production ledger must have 18 holdings');
  const prodByCode = Object.fromEntries(PROD_PAPER.holdings.map((h) => [h.code, h]));
  for (const h of PROD_PAPER.holdings) {
    assert(h.selection && typeof h.selection === 'object', `prod holding ${h.code} must have selection snapshot`);
    assert.strictEqual(h.selection.snapshot_date, '2026-12-08', `${h.code} snapshot_date must be 2026-12-08`);
    assert(h.selection.industry && !/^[A-Za-z]\d+/.test(h.selection.industry), `${h.code} industry must strip code prefix`);
    for (const k of ['total_score', 'quality', 'valuation', 'payout_score', 'safety']) {
      assert.strictEqual(typeof h.selection[k], 'number', `${h.code} ${k} must be number`);
    }
    for (const k of ['roe_med', 'ep', 'sust_yield', 'payout']) {
      assert.strictEqual(typeof h.selection[k], 'number', `${h.code} ${k} must be number`);
    }
    assert.strictEqual(h.selection.journal_note, null, `${h.code} has no journal file so journal_note must be null`);
  }
  for (const cpCode of ['601919', '600295', '600968', '600256']) {
    assert.strictEqual(prodByCode[cpCode].selection.cycle_peak, true, `${cpCode} must have cycle_peak: true`);
    assert(!prodByCode[cpCode].selection.warnings.includes('周期高点警示'), `${cpCode} warnings must not duplicate 周期高点警示`);
  }
  for (const warnCode of ['603565', '600660', '000429']) {
    assert(prodByCode[warnCode].selection.warnings.includes('存贷双高'), `${warnCode} warnings must include 存贷双高`);
  }
  assert.strictEqual(prodByCode['601000'].selection.sust_yield, 4.3, '601000 唐山港 sust_yield must be 4.3');

  // 1b. Pure unit tests for PaperLib.renderHoldingDetailPanel
  {
    const htmlRich = Lib.renderHoldingDetailPanel({
      code: '601919',
      name: '中远海控',
      isEtf: false,
      missedMainCount: 2,
      selection: {
        snapshot_date: '2026-12-08',
        industry: '水上运输业<script>x</script>',
        total_score: 90,
        quality: 23,
        valuation: 30,
        payout_score: 20,
        safety: 17,
        roe_med: 22.6,
        ep: 12.4,
        sust_yield: 8.2,
        payout: 40,
        cycle_peak: true,
        cycle_peak_reasons: ['5 年归母净利润最大值/最小值>3'],
        warnings: ['周期高点警示', '存贷双高', '存贷双高'],
        recent_status: ['扣非下滑<img src=x>'],
        missed_main_count: 2,
        journal_note: '定位：<b>学习仓</b>，严守规则',
      },
    });
    assert(htmlRich.includes('入选快照 2026-12-08'), 'panel must show snapshot date');
    assert(htmlRich.includes('总分 90') && htmlRich.includes('质量 23 / 估值 30 / 回报 20 / 安全 17'), 'panel must show scores');
    assert(htmlRich.includes('ROE中位 22.6%') && htmlRich.includes('可持续股息率 8.2%') && htmlRich.includes('5年分红率 40%'), 'panel must show core metrics');
    assert(htmlRich.includes('周期高点警示：5 年归母净利润最大值/最小值&gt;3'), 'panel must show cycle peak reason');
    assert.strictEqual((htmlRich.match(/周期高点警示/g) || []).length, 1, 'panel must not duplicate 周期高点警示');
    assert.strictEqual((htmlRich.match(/存贷双高/g) || []).length, 1, 'panel must dedup warnings');
    assert(htmlRich.includes('观察期：已连续 2 次未入主名单'), 'panel must show missed_main_count watch tag');
    assert(htmlRich.includes('研究笔记：定位：&lt;b&gt;学习仓&lt;/b&gt;，严守规则'), 'panel must escape journal_note HTML');
    assert(!htmlRich.includes('<script>') && !htmlRich.includes('<img'), 'panel must escape all dynamic HTML');
    assert(htmlRich.includes('查看今日分时对比') && htmlRich.includes('data-intraday-code="601919"'), 'panel must include intraday compare button');
    assert(!htmlRich.includes('·') && !htmlRich.includes('→'), 'panel HTML must not contain forbidden symbols');

    const htmlCleanNoNote = Lib.renderHoldingDetailPanel({
      code: '601000',
      name: '唐山港',
      isEtf: false,
      missedMainCount: 0,
      selection: {
        snapshot_date: '2026-12-08',
        industry: '水上运输业',
        total_score: 77,
        quality: 15,
        valuation: 22,
        payout_score: 20,
        safety: 20,
        roe_med: 9.8,
        ep: 6.6,
        sust_yield: 4.3,
        payout: 70,
        cycle_peak: false,
        cycle_peak_reasons: [],
        warnings: [],
        recent_status: [],
        missed_main_count: 0,
        journal_note: null,
      },
    });
    assert(htmlCleanNoNote.includes('入选排雷无异常'), 'clean stock panel must show 入选排雷无异常');
    assert(!htmlCleanNoNote.includes('暂无笔记') && !htmlCleanNoNote.includes('研究笔记'), 'null journal_note must never render 暂无笔记');

    const htmlFallback = Lib.renderHoldingDetailPanel({
      code: '999999',
      name: '缺失样本',
      isEtf: false,
      missedMainCount: 1,
      selection: null,
    });
    assert(htmlFallback.includes('暂无入选快照'), 'null selection must degrade safely');
    assert(htmlFallback.includes('观察期：已连续 1 次未入主名单'), 'null selection must still show missedMainCount watch tag');

    const htmlEtf = Lib.renderHoldingDetailPanel({
      code: '515080',
      name: '中证红利ETF',
      isEtf: true,
      selection: null,
    });
    assert(htmlEtf.includes('红利 ETF 缓冲池配置'), 'ETF row must show buffer pool description');
    assert(!htmlEtf.includes('暂无笔记'), 'ETF row must not render 暂无笔记');
  }

  // Static frozen fixture paper for all algorithm/component/DOM unit tests (decoupled from production rebalances)
  const PAPER = createStaticFixturePaper();

  // 2. toTencentCode
  assert.strictEqual(Lib.toTencentCode('601919'), 'sh601919');
  assert.strictEqual(Lib.toTencentCode('515080'), 'sh515080');
  assert.strictEqual(Lib.toTencentCode('002415'), 'sz002415');
  assert.strictEqual(Lib.toTencentCode('000429'), 'sz000429');
  assert.strictEqual(Lib.toTencentCode('300750'), 'sz300750');

  // 3. parseQuote (using verified Tencent field layout)
  const makeQuote = (market, name, code, price, prevClose, ts) => {
    const fields = new Array(35).fill('0');
    fields[0] = market;
    fields[1] = name;
    fields[2] = code;
    fields[3] = price;
    fields[4] = prevClose;
    fields[30] = ts;
    return fields.join('~');
  };

  const qSh = Lib.parseQuote(makeQuote('1', '中远海控', '601919', '17.97', '18.13', '20261209113012'));
  assert(qSh, 'SH quote should parse');
  assert.strictEqual(qSh.name, '中远海控');
  assert.strictEqual(qSh.code, '601919');
  approxEqual(qSh.price, 17.97);
  approxEqual(qSh.prevClose, 18.13);
  approxEqual(qSh.change, -0.16);
  approxEqual(qSh.changePct, -0.16 / 18.13);
  assert.strictEqual(qSh.timestamp, '20261209113012');

  const qEtf = Lib.parseQuote(makeQuote('1', '中证红利ETF招商', '515080', '1.561', '1.566', '20261209113000'));
  assert(qEtf, 'ETF quote should parse');
  approxEqual(qEtf.price, 1.561);
  approxEqual(qEtf.prevClose, 1.566);

  const qZero = Lib.parseQuote(makeQuote('51', '海康威视', '002415', '0.00', '35.09', '20261209092000'));
  assert(qZero, 'Zero pre-open price should fallback to prevClose');
  approxEqual(qZero.price, 35.09);
  approxEqual(qZero.changePct, 0);

  assert.strictEqual(Lib.parseQuote(''), null);
  assert.strictEqual(Lib.parseQuote(null), null);
  assert.strictEqual(Lib.parseQuote('1~坏数据~600000~10.00'), null);
  assert.strictEqual(Lib.parseQuote(makeQuote('1', '坏数据', '600000', 'NaN', '10.00', '20261209113000')), null);

  // 4. parseMinute
  const minObj = {
    code: 0,
    msg: '',
    data: {
      sh601919: {
        data: {
          data: [
            '0930 18.30 7390 13523700.00',
            '0931 18.28 35023 64068547.97',
            'bad line',
            '1500 17.97 492620 880000000.00',
          ],
        },
      },
    },
  };
  const parsedMin = Lib.parseMinute(minObj, 'sh601919');
  assert.strictEqual(parsedMin.length, 3);
  assert.deepStrictEqual({ ...parsedMin[0] }, { time: '0930', price: 18.3 });
  assert.deepStrictEqual({ ...parsedMin[2] }, { time: '1500', price: 17.97 });
  assert.strictEqual(Lib.parseMinute(['0930 1.562 100 156.2']).length, 1);
  assert.deepStrictEqual([...Lib.parseMinute(null, 'sh601919')], []);

  // 5. Trading hours & default chart mode
  const cases = [
    ['2026-12-09T00:05:00+08:00', 'pre_open', false, 'since'],
    ['2026-12-09T09:29:59+08:00', 'pre_open', false, 'since'],
    ['2026-12-09T09:30:00+08:00', 'trading', true, 'today'],
    ['2026-12-09T10:45:12+08:00', 'trading', true, 'today'],
    ['2026-12-09T11:30:00+08:00', 'trading', true, 'today'],
    ['2026-12-09T11:30:01+08:00', 'lunch', false, 'today'],
    ['2026-12-09T12:59:59+08:00', 'lunch', false, 'today'],
    ['2026-12-09T13:00:00+08:00', 'trading', true, 'today'],
    ['2026-12-09T15:00:00+08:00', 'trading', true, 'today'],
    ['2026-12-09T15:00:01+08:00', 'closed', false, 'since'],
    ['2026-12-12T10:00:00+08:00', 'closed', false, 'since'], // Saturday
    ['2026-12-13T14:00:00+08:00', 'closed', false, 'since'], // Sunday
  ];
  for (const [iso, expectedPhase, expectedTrading, expectedMode] of cases) {
    const d = new Date(iso);
    assert.strictEqual(Lib.getMarketPhase(d), expectedPhase, `phase for ${iso}`);
    assert.strictEqual(Lib.isTradingTime(d), expectedTrading, `isTradingTime for ${iso}`);
    assert.strictEqual(Lib.getDefaultChartMode(d), expectedMode, `default chart mode for ${iso}`);
  }
  assert.strictEqual(Lib.getShanghaiParts(new Date('2026-12-09T00:05:00+08:00')).hour, 0);
  assert.strictEqual(Lib.formatQuoteTimestamp('20261209150000'), '12-09 15:00');
  assert.strictEqual(Lib.formatQuoteTimestamp('bad'), '');

  // 6. Ribbon color interpolation (±3% cap, dark neutral #1C1E22, up #F2594B, down #3DBE7A)
  assert.strictEqual(Lib.ribbonColor(0), '#1C1E22');
  assert.strictEqual(Lib.ribbonColor(NaN), '#1C1E22');
  assert.strictEqual(Lib.ribbonColor(0.03), '#F2594B');
  assert.strictEqual(Lib.ribbonColor(0.09), '#F2594B');
  assert.strictEqual(Lib.ribbonColor(-0.03), '#3DBE7A');
  assert.strictEqual(Lib.ribbonColor(-0.10), '#3DBE7A');
  assert.strictEqual(Lib.ribbonColor(0.015), '#873C37');
  assert.strictEqual(Lib.ribbonColor(-0.015), '#2D6E4E');

  // 7. Lunch-compressed time -> x coordinate mapping (11:30 and 13:00 share the exact same x)
  assert.strictEqual(Lib.minuteIndex('0930'), 0);
  assert.strictEqual(Lib.minuteIndex('1030'), 60);
  assert.strictEqual(Lib.minuteIndex('1130'), 120);
  assert.strictEqual(Lib.minuteIndex('1300'), 120);
  assert.strictEqual(Lib.minuteIndex('1400'), 180);
  assert.strictEqual(Lib.minuteIndex('1500'), 240);

  const plotLeft = 56;
  const plotWidth = 720;
  approxEqual(Lib.minuteToX('0930', plotLeft, plotWidth), 56, 1e-9, 'x(0930)');
  approxEqual(Lib.minuteToX('1030', plotLeft, plotWidth), 236, 1e-9, 'x(1030)');
  const x1130 = Lib.minuteToX('1130', plotLeft, plotWidth);
  const x1300 = Lib.minuteToX('1300', plotLeft, plotWidth);
  assert.strictEqual(x1130, x1300, '11:30 and 13:00 must map to the exact same x');
  approxEqual(x1130, 416, 1e-9, 'x(1130/1300)');
  approxEqual(Lib.minuteToX('1400', plotLeft, plotWidth), 596, 1e-9, 'x(1400)');
  approxEqual(Lib.minuteToX('1500', plotLeft, plotWidth), 776, 1e-9, 'x(1500)');

  // 8. Intraday portfolio curve (2 stocks + ETF + cash, missing minute carries forward last price)
  const miniPaper = {
    cash: 1000,
    initial_capital: 10000,
    etf: { code: '515080', name: '中证红利ETF', shares: 1000, cost: 2.0, initial_shares: 1000, dividends_cash: 0 },
    holdings: [
      { code: '600001', name: '甲股', shares: 200, cost: 10.0, initial_shares: 200, dividends_cash: 0 },
      { code: '000002', name: '乙股', shares: 250, cost: 20.0, initial_shares: 250, dividends_cash: 0 },
    ],
  };
  const miniQuotes = {
    '600001': { code: '600001', price: 10.5, prevClose: 10.0, changePct: 0.05 },
    '000002': { code: '000002', price: 20.4, prevClose: 20.0, changePct: 0.02 },
    '515080': { code: '515080', price: 2.02, prevClose: 2.0, changePct: 0.01 },
  };
  const miniMinutes = {
    '600001': [
      { time: '0930', price: 10.2 },
      { time: '0931', price: 10.4 },
      { time: '0932', price: 10.5 },
    ],
    '000002': [
      { time: '0930', price: 20.2 },
      // missing 0931 -> must reuse 20.2
      { time: '0932', price: 20.4 },
    ],
    '515080': [
      { time: '0930', price: 2.0 },
      { time: '0931', price: 2.01 },
      { time: '0932', price: 2.02 },
    ],
  };
  const intraday = Lib.buildIntradaySeries(miniPaper, miniQuotes, miniMinutes);
  assert.strictEqual(intraday.points.length, 3);
  approxEqual(intraday.points[0].paperPct, 0.009, 1e-9, 'intraday 0930 paper');
  approxEqual(intraday.points[0].benchPct, 0.0, 1e-9, 'intraday 0930 bench');
  approxEqual(intraday.points[1].paperPct, 0.014, 1e-9, 'intraday 0931 paper (carry-forward)');
  approxEqual(intraday.points[1].benchPct, 0.005, 1e-9, 'intraday 0931 bench');
  approxEqual(intraday.points[1].diffPct, 1.014 / 1.005 - 1, 1e-9, 'intraday 0931 geometric diff');
  approxEqual(intraday.points[2].paperPct, 0.022, 1e-9, 'intraday 0932 paper');
  approxEqual(intraday.points[2].benchPct, 0.01, 1e-9, 'intraday 0932 bench');

  const etf300Code = Lib.BENCH300_ETF;
  assert.strictEqual(etf300Code, '510300');
  assert.strictEqual(Lib.toTencentCode(etf300Code), 'sh510300');
  const etf300Quote = Lib.parseQuote(makeQuote('1', '沪深300ETF', etf300Code, '4.080', '4.000', '20261209093200'));
  assert.strictEqual(etf300Quote.code, etf300Code);
  approxEqual(etf300Quote.changePct, 0.02, 1e-9, '510300 quote change');
  const etf300Minutes = Lib.parseMinute({
    data: { sh510300: { data: { data: ['0930 4.04 200 808', 'bad line', '0932 4.08 300 1224'] } } },
  }, 'sh510300');
  assert.deepStrictEqual([...etf300Minutes.map((p) => p.time)], ['0930', '0932']);
  const with300Quotes = { ...miniQuotes, [etf300Code]: etf300Quote };
  const with300Minutes = { ...miniMinutes, [etf300Code]: etf300Minutes };
  const today300 = Lib.buildIntradaySeries(miniPaper, with300Quotes, with300Minutes);
  assert.deepStrictEqual([...today300.points.map((p) => p.totalAsset)], [...intraday.points.map((p) => p.totalAsset)]);
  approxEqual(today300.points[1].bench300Pct, 0.01, 1e-9, '510300 minutes carry forward');
  approxEqual(today300.points[2].bench300Pct, 0.02, 1e-9, '510300 minutes use quote previous close');
  assert.strictEqual(intraday.points[0].bench300Pct, null);
  const todayModel300 = Lib.renderChartModel('today', miniPaper, Lib.computePortfolio(miniPaper, with300Quotes),
    with300Minutes, new Date('2026-12-09T10:30:00+08:00'));
  assert(todayModel300.hasBench300 && todayModel300.ariaLabel.includes('沪深300 ETF +2.00%'));
  assert(todayModel300.svgHtml.includes('chart-line-bench300'));
  const todayPin300 = Lib.pinnedValues('today', today300.points[2], { prevTotal: today300.prevTotal });
  approxEqual(todayPin300.bench300Value, today300.prevTotal * 1.02, 1e-8, 'today 510300 pin value');

  // 9. Dividend-inclusive since-inception return formula
  approxEqual(Lib.computeHoldingSincePct(10.0, 1200, 10.0, 1000, 500), 0.25, 1e-9, 'div+bonus return');
  approxEqual(Lib.computeHoldingSincePct(19.0, 1000, 20.0, 1000, 1000), 0.0, 1e-9, 'cash-div breakeven');
  const divPaper = {
    cash: 500,
    initial_capital: 10000,
    etf: { code: '515080', name: '中证红利ETF', shares: 100, cost: 1.5, initial_shares: 100, dividends_cash: 15 },
    holdings: [
      { code: '601919', name: '中远海控', shares: 1200, cost: 10.0, initial_shares: 1000, dividends_cash: 500 },
    ],
  };
  const divPort = Lib.computePortfolio(divPaper, {
    '601919': { code: '601919', price: 10.0, prevClose: 10.0, changePct: 0, timestamp: '20261215150000' },
    '515080': { code: '515080', price: 1.5, prevClose: 1.5, changePct: 0, timestamp: '20261215150000' },
  });
  approxEqual(divPort.items[0].sincePct, 0.25, 1e-9, 'holding sincePct with dividends');
  approxEqual(divPort.etfItem.sincePct, 0.10, 1e-9, 'etf sincePct with dividends');

  // 10. nav with 0 rows and 1 row (no errors, sparse notice, >= 8px dots, trading estimate, 3 gridlines)
  function buildCompleteQuotes(paper, timestamp, opts = {}) {
    const quotes = {};
    const stockPct = opts.stockPct != null ? opts.stockPct : 0.01;
    const etfPct = opts.etfPct != null ? opts.etfPct : 0.01;
    for (const h of paper.holdings) {
      const prev = h.cost;
      const price = prev * (1 + stockPct);
      quotes[h.code] = {
        name: h.name,
        code: h.code,
        price,
        prevClose: prev,
        change: price - prev,
        changePct: stockPct,
        timestamp,
      };
    }
    if (paper.etf) {
      const prevEtf = paper.etf.cost;
      const priceEtf = prevEtf * (1 + etfPct);
      quotes[paper.etf.code] = {
        name: paper.etf.name,
        code: paper.etf.code,
        price: priceEtf,
        prevClose: prevEtf,
        change: priceEtf - prevEtf,
        changePct: etfPct,
        timestamp: opts.etfTimestamp !== undefined ? opts.etfTimestamp : timestamp,
      };
    }
    if (opts.etf300Pct !== undefined) {
      const prev300 = 4.0;
      const price300 = prev300 * (1 + opts.etf300Pct);
      quotes[Lib.BENCH300_ETF] = {
        name: '沪深300ETF',
        code: Lib.BENCH300_ETF,
        price: price300,
        prevClose: prev300,
        change: price300 - prev300,
        changePct: opts.etf300Pct,
        timestamp: opts.etf300Timestamp !== undefined ? opts.etf300Timestamp : timestamp,
      };
    }
    return quotes;
  }

  const zeroNavPaper = { ...PAPER, nav: [], latest_nav: null };
  function makeFullTestQuotes(timestamp) {
    const out = {};
    for (const h of PAPER.holdings) {
      out[h.code] = {
        name: h.name,
        code: h.code,
        price: h.cost * 1.01,
        prevClose: h.cost,
        change: h.cost * 0.01,
        changePct: 0.01,
        timestamp,
      };
    }
    out['515080'] = {
      name: PAPER.etf.name,
      code: '515080',
      price: 1.58166,
      prevClose: 1.566,
      change: 0.01566,
      changePct: 0.01,
      timestamp,
    };
    out['510300'] = {
      name: '沪深300ETF',
      code: '510300',
      price: 4.04,
      prevClose: 4.0,
      change: 0.04,
      changePct: 0.01,
      timestamp,
    };
    return out;
  }
  const fullTestQuotes = makeFullTestQuotes('20261209103000');
  const portFull = Lib.computePortfolio(PAPER, buildCompleteQuotes(PAPER, '20261209103000', { etfPct: 0.01 }));
  const portClosed1208 = Lib.computePortfolio(PAPER, buildCompleteQuotes(PAPER, '20261208150000', { etfPct: 0.01 }));
  const since0 = Lib.buildSinceSeries(zeroNavPaper, portFull, new Date('2026-12-09T18:00:00+08:00'));
  assert.strictEqual(since0.points.length, 0);
  const bench0 = Lib.computeBenchmarkSummary(zeroNavPaper, portFull, new Date('2026-12-09T10:30:00+08:00'));
  assert.strictEqual(bench0.pct, null);
  const chart0 = Lib.renderChartModel('since', zeroNavPaper, portFull, {}, new Date('2026-12-09T18:00:00+08:00'));
  assert(chart0.svgHtml.includes('role="img"'), '0-row chart must render accessible SVG');
  assert.strictEqual(chart0.yAxis.ticks.length, 3, 'Chart must draw exactly 3 horizontal gridlines');

  const oneNavPaper = { ...PAPER, nav: [PAPER.nav[0]], latest_nav: PAPER.nav[0] };
  const since1Closed = Lib.buildSinceSeries(oneNavPaper, portClosed1208, new Date('2026-12-08T18:00:00+08:00'));
  assert.strictEqual(since1Closed.points.length, 1);
  assert.strictEqual(since1Closed.isSparse, true);
  assert(
    since1Closed.notice.includes('建仓于 2026-12-08，每个交易日收盘后增加一个点'),
    '1-row nav must show inception sparse notice'
  );
  const chart1Closed = Lib.renderChartModel('since', oneNavPaper, portClosed1208, {}, new Date('2026-12-08T18:00:00+08:00'));
  assert(chart1Closed.svgHtml.includes('r="4.5"'), '1-row nav dots must have radius >= 4 (diameter >= 8px)');
  assert(chart1Closed.svgHtml.includes('#2A2D33'), '0% baseline must use #2A2D33');
  assert(!chart1Closed.svgHtml.includes('chart-pulse-halo'), 'Non-trading chart must not render pulse halo');
  const benchClosed = Lib.computeBenchmarkSummary(oneNavPaper, portClosed1208, new Date('2026-12-08T18:00:00+08:00'));
  approxEqual(benchClosed.pct, 0.0, 1e-9, 'closed bench summary');
  assert.strictEqual(benchClosed.isEstimated, false);

  const tradingTime = new Date('2026-12-09T10:30:00+08:00');
  const since1Trading = Lib.buildSinceSeries(oneNavPaper, portFull, tradingTime);
  assert.strictEqual(since1Trading.points.length, 2);
  assert.strictEqual(since1Trading.points[1].label, '今日估算');
  assert.strictEqual(since1Trading.points[1].isEstimated, true);
  const chart1Trading = Lib.renderChartModel('since', oneNavPaper, portFull, {}, tradingTime);
  assert(chart1Trading.svgHtml.includes('stroke-dasharray="4 4"'), 'trading since chart must connect estimate with dashed line');
  assert(chart1Trading.svgHtml.includes('chart-pulse-halo'), 'trading chart must render live pulse halo');
  assert(chart1Trading.svgHtml.includes('url(#paper-area-grad)'), 'chart must render paper area gradient');
  const benchTrading = Lib.computeBenchmarkSummary(oneNavPaper, portFull, tradingTime);
  approxEqual(benchTrading.pct, 0.01, 1e-9, 'trading estimated bench summary');
  assert.strictEqual(benchTrading.isEstimated, true);

  // 11. Dividends section empty state & populated descending sort
  const emptyDiv = Lib.renderDividendsSection([]);
  assert.strictEqual(emptyDiv.isEmpty, true);
  assert(
    emptyDiv.html.includes('还没有分红到账。除息日当天收盘后自动入账，这里会出现记录。'),
    'Empty events must show exact empty state copy'
  );
  const nullDiv = Lib.renderDividendsSection(null);
  assert.strictEqual(nullDiv.isEmpty, true);

  const populatedDiv = Lib.renderDividendsSection([
    { code: '601919', name: '中远海控', ex_date: '2026-12-10', booked_on: '2026-12-10', cash_per_share: 0.5, tax_rate: 0.1, net_cash: 1215, extra_shares: 0 },
    { code: '515080', name: '红利 ETF', ex_date: '2026-12-20', booked_on: '2026-12-20', cash_per_share: 0.03, tax_rate: 0.0, net_cash: 2019, extra_shares: 0 },
  ]);
  assert.strictEqual(populatedDiv.isEmpty, false);
  assert.strictEqual(populatedDiv.rows[0].ex_date, '2026-12-20', 'Events must be sorted by ex_date descending');
  assert.strictEqual(populatedDiv.rows[1].ex_date, '2026-12-10');
  assert(populatedDiv.html.includes('红利 ETF') && populatedDiv.html.includes('2,019.00'));

  // 12. Portfolio calculation (all failed, partial, all ok) — dynamic against active holdings
  const expectedTotalCount = Lib.getActiveHoldings(PAPER).length;
  const emptyRes = Lib.computePortfolio(PAPER, {});
  assert.strictEqual(emptyRes.allFailed, expectedTotalCount > 0);
  assert.strictEqual(emptyRes.quotedCount, 0);
  assert.strictEqual(emptyRes.totalCount, expectedTotalCount);

  const mockQuotes = {};
  for (const h of PAPER.holdings) {
    mockQuotes[h.code] = {
      name: h.name,
      code: h.code,
      price: h.cost * 1.02,
      prevClose: h.cost,
      change: h.cost * 0.02,
      changePct: 0.02,
      timestamp: '20261209143000',
    };
  }
  mockQuotes[PAPER.etf.code] = {
    name: PAPER.etf.name,
    code: PAPER.etf.code,
    price: PAPER.etf.cost * 0.99,
    prevClose: PAPER.etf.cost,
    change: -PAPER.etf.cost * 0.01,
    changePct: -0.01,
    timestamp: '20261209143005',
  };

  const fullRes = Lib.computePortfolio(PAPER, mockQuotes);
  assert.strictEqual(fullRes.allFailed, false);
  assert.strictEqual(fullRes.quotedCount, expectedTotalCount);
  assert.strictEqual(fullRes.latestTimestamp, '20261209143005');
  const expectedMv = PAPER.holdings.reduce((acc, h) => acc + h.cost * 1.02 * h.shares, 0) +
    PAPER.etf.cost * 0.99 * PAPER.etf.shares + PAPER.cash;
  approxEqual(fullRes.totalAsset, expectedMv, 1e-4, 'totalAsset');

  if (PAPER.holdings.length > 0) {
    delete mockQuotes[PAPER.holdings[0].code];
    const partialRes = Lib.computePortfolio(PAPER, mockQuotes);
    assert.strictEqual(partialRes.allFailed, false);
    assert.strictEqual(partialRes.quotedCount, expectedTotalCount - 1);
    assert.strictEqual(partialRes.items[0].hasQuote, false);
  }

  // 12b. Independent fixtures: variable stock counts (0 / 3 / 20) and zero-share ETF (etf_shares: 0)
  for (const stockCount of [0, 3, 20]) {
    const varHoldings = [];
    const varQuotes = {
      '515080': { code: '515080', name: '中证红利ETF', price: 1.6, prevClose: 1.55, changePct: 0.05 / 1.55, timestamp: '20261209143000' },
    };
    for (let i = 0; i < stockCount; i++) {
      const code = String(600100 + i);
      varHoldings.push({ code, name: `样本股${i + 1}`, shares: 100, cost: 10.0, initial_shares: 100, dividends_cash: 0 });
      varQuotes[code] = { code, name: `样本股${i + 1}`, price: 10.5, prevClose: 10.0, changePct: 0.05, timestamp: '20261209143000' };
    }
    const varPaper = {
      as_of: '2026-12-08',
      cash: 20000,
      initial_capital: 100000,
      etf: { code: '515080', name: '中证红利ETF', shares: 10000, cost: 1.5, initial_shares: 10000, dividends_cash: 0 },
      holdings: varHoldings,
    };
    const varPort = Lib.computePortfolio(varPaper, varQuotes);
    assert.strictEqual(varPort.totalCount, stockCount + 1, `stockCount=${stockCount} totalCount`);
    assert.strictEqual(varPort.quotedCount, stockCount + 1, `stockCount=${stockCount} quotedCount`);
    assert.strictEqual(varPort.allocation.stockCount, stockCount, `stockCount=${stockCount} allocation.stockCount`);
    approxEqual(varPort.totalAsset, stockCount * 1050 + 16000 + 20000, 1e-6, `stockCount=${stockCount} totalAsset`);
    assert.strictEqual(
      varPort.allocation.stockBps + varPort.allocation.etfBps + varPort.allocation.cashBps,
      10000,
      `stockCount=${stockCount} bps must sum to 10000`
    );
    const summary = Lib.formatAllocationSummary(varPort.allocation, true);
    assert(summary.includes(`股票 ${stockCount} / 20 只`), `stockCount=${stockCount} summary text`);
  }

  // Zero-share ETF (etf_shares: 0): marketValue=0, weight=0, sincePct=null, keeps 515080 dayPct & intraday bench
  const zeroEtfPaper = {
    as_of: '2026-12-08',
    cash: 10000,
    initial_capital: 50000,
    etf: { code: '515080', name: '中证红利ETF', shares: 0, cost: 1.566, initial_shares: 0, dividends_cash: 0 },
    holdings: [
      { code: '600001', name: '甲股', shares: 2000, cost: 20.0, initial_shares: 2000, dividends_cash: 0 },
    ],
  };
  const zeroEtfQuotes = {
    '600001': { code: '600001', name: '甲股', price: 21.0, prevClose: 20.0, changePct: 0.05, timestamp: '20261209143000' },
    '515080': { code: '515080', name: '中证红利ETF', price: 1.59, prevClose: 1.566, changePct: 0.024 / 1.566, timestamp: '20261209143000' },
  };
  const zeroEtfPort = Lib.computePortfolio(zeroEtfPaper, zeroEtfQuotes);
  assert.strictEqual(zeroEtfPort.etfItem, null, 'zero-share ETF must be excluded from etfItem');
  assert(!zeroEtfPort.items.some((it) => it.code === '515080'), 'zero-share ETF must be excluded from portfolio.items');
  assert(zeroEtfPort.benchRedQuote && zeroEtfPort.benchRedQuote.code === '515080', 'zero-share ETF quote preserved in benchRedQuote');
  approxEqual(zeroEtfPort.benchRedQuote.changePct, 0.024 / 1.566, 1e-9, 'zero-share ETF changePct preserved for benchmark');
  approxEqual(zeroEtfPort.totalAsset, 52000, 1e-6, 'zero-share ETF totalAsset = stocks + cash');
  assert(!Number.isNaN(zeroEtfPort.dayChangePct) && !Number.isNaN(zeroEtfPort.sinceChangePct), 'no NaN in zero-share ETF');
  assert.strictEqual(zeroEtfPort.allocation.etfValue, 0);
  assert.strictEqual(zeroEtfPort.allocation.etfWeight, 0);

  const zeroEtfIntraday = Lib.buildIntradaySeries(zeroEtfPaper, zeroEtfQuotes, {
    '600001': [{ time: '0930', price: 20.5 }, { time: '0931', price: 21.0 }],
    '515080': [{ time: '0930', price: 1.57 }, { time: '0931', price: 1.59 }],
  });
  assert.strictEqual(zeroEtfIntraday.points.length, 2);
  approxEqual(zeroEtfIntraday.points[1].paperPct, 0.04, 1e-9, 'zero-share ETF intraday paperPct');
  approxEqual(zeroEtfIntraday.points[1].benchPct, 0.024 / 1.566, 1e-9, 'zero-share ETF intraday benchPct');
  assert(zeroEtfIntraday.points.every((p) => Number.isFinite(p.paperPct) && Number.isFinite(p.benchPct)), 'no NaN/Inf in intraday');

  // 13. Range return calculation (2 points, reversed order, missing bench, and 1-point dataset)
  const rangePts = [
    { label: '2026-12-08', paperPct: 0.10, benchPct: 0.05 },
    { label: '2026-12-09', paperPct: 0.21, benchPct: 0.155 },
    { label: '2026-12-10', paperPct: 0.089, benchPct: 0.05 },
  ];
  const r01 = Lib.computeRangeMetrics(rangePts, 0, 1);
  assert.strictEqual(r01.valid, true);
  assert.strictEqual(r01.singlePoint, false);
  approxEqual(r01.paperReturn, 0.10, 1e-9, 'range 0..1 paperReturn (1.21/1.10 - 1)');
  approxEqual(r01.benchReturn, 0.10, 1e-9, 'range 0..1 benchReturn (1.155/1.05 - 1)');
  approxEqual(r01.diffReturn, 0.0, 1e-9, 'range 0..1 diffReturn');

  // Reversed selection indices must normalize to chronological order (start < end)
  const r20 = Lib.computeRangeMetrics(rangePts, 2, 0);
  assert.strictEqual(r20.startIndex, 0);
  assert.strictEqual(r20.endIndex, 2);
  approxEqual(r20.paperReturn, 1.089 / 1.10 - 1, 1e-9, 'reversed range paperReturn');
  approxEqual(r20.benchReturn, 0.0, 1e-9, 'reversed range benchReturn');
  approxEqual(r20.diffReturn, 1.089 / 1.10 - 1, 1e-9, 'reversed range diffReturn');

  // Direct two-point helper with null benchmark
  const rNoBench = Lib.computeRangeReturn(
    { paperPct: 0.02, benchPct: null },
    { paperPct: 0.071, benchPct: null }
  );
  assert.strictEqual(rNoBench.valid, true);
  approxEqual(rNoBench.paperReturn, 1.071 / 1.02 - 1, 1e-9, 'no-bench paperReturn');
  assert.strictEqual(rNoBench.benchReturn, null);
  assert.strictEqual(rNoBench.diffReturn, null);

  // Single-point dataset must return 0 without NaN
  const singlePt = [{ label: '2026-12-08', paperPct: 0.015, benchPct: 0.005 }];
  const rSingle = Lib.computeRangeMetrics(singlePt, 0, 0);
  assert.strictEqual(rSingle.valid, true);
  assert.strictEqual(rSingle.singlePoint, true);
  approxEqual(rSingle.paperReturn, 0.0, 1e-9, 'single point paperReturn');
  approxEqual(rSingle.benchReturn, 0.0, 1e-9, 'single point benchReturn');
  approxEqual(rSingle.diffReturn, 0.0, 1e-9, 'single point diffReturn');
  assert.strictEqual(Lib.computeRangeMetrics([], 0, 0).valid, false);

  // 14. Scrub nearest point lookup by x (including lunch boundary where 11:30 and 13:00 share x)
  const lunchTimes = ['1129', '1130', '1300', '1301'];
  const lunchPts = lunchTimes.map((t) => ({
    time: t,
    x: Lib.minuteToX(t, 0, 960),
  }));
  // With width=960, 1 minute = 4px: 1129 -> 476, 1130 -> 480, 1300 -> 480, 1301 -> 484
  assert.strictEqual(lunchPts[1].x, 480);
  assert.strictEqual(lunchPts[2].x, 480);
  assert.strictEqual(Lib.findNearestPointIndex(lunchPts, 0), 0, 'far left clamps to first point');
  assert.strictEqual(Lib.findNearestPointIndex(lunchPts, 477), 0, 'closer to 11:29');
  assert.strictEqual(Lib.findNearestPointIndex(lunchPts, 479), 1, 'left of shared lunch x selects 11:30');
  assert.strictEqual(Lib.findNearestPointIndex(lunchPts, 480), 1, 'exact shared lunch x selects 11:30');
  assert.strictEqual(Lib.findNearestPointIndex(lunchPts, 481), 2, 'just right of shared lunch x selects 13:00');
  assert.strictEqual(Lib.findNearestPointIndex(lunchPts, 483), 3, 'closer to 13:01');
  assert.strictEqual(Lib.findNearestPointIndex(lunchPts, 999), 3, 'far right clamps to last point');
  assert.strictEqual(Lib.findNearestPointIndex([], 100), -1);
  assert.strictEqual(Lib.findNearestPointIndex([lunchPts[0]], 100), 0);

  // 15. Single-stock intraday return series (carries forward last price on missing minutes) + mini chart
  const stockMins = [
    { time: '0931', price: 10.2 },
    // missing 0932 -> carries forward 10.2
    // missing 0933 -> carries forward 10.2
    { time: '0934', price: 10.5 },
  ];
  const stockGrid = ['0930', '0931', '0932', '0933', '0934'];
  const stockSeries = Lib.buildStockIntradaySeries(stockMins, 10.0, stockGrid);
  assert.strictEqual(stockSeries.length, 5);
  approxEqual(stockSeries[0].pct, 0.0, 1e-9, '0930 before first quote starts at prevClose');
  approxEqual(stockSeries[1].pct, 0.02, 1e-9, '0931 quote');
  approxEqual(stockSeries[2].pct, 0.02, 1e-9, '0932 carry-forward');
  approxEqual(stockSeries[3].pct, 0.02, 1e-9, '0933 carry-forward');
  approxEqual(stockSeries[4].pct, 0.05, 1e-9, '0934 quote');
  assert.strictEqual(Lib.buildStockIntradaySeries([], 10.0, stockGrid).length, 0);

  const miniSvg = Lib.renderMiniChartSvg(intraday.points, stockSeries, '中远海控', { width: 220, height: 80 });
  assert(miniSvg.includes('width="220"') && miniSvg.includes('height="80"'), 'Mini chart must be 220x80');
  assert(miniSvg.includes('#6F8FF5') && miniSvg.includes('#C2924A') && miniSvg.includes('#F2F2F0'), 'Mini chart must overlay all 3 lines');
  assert(miniSvg.includes('中远海控'), 'Mini chart must label stock name');

  // 16. Odometer digit-diff pure function (only changed positions roll)
  const diffSame = Lib.diffFormattedNumber('1,002,345.67', '1,002,345.67');
  assert.deepStrictEqual([...diffSame.changedIndices], []);
  assert.strictEqual(diffSame.direction, 0);

  const diffUp = Lib.diffFormattedNumber('1,002,345.67', '1,002,348.97');
  assert.deepStrictEqual([...diffUp.changedIndices], [8, 10]);
  assert.deepStrictEqual([...diffUp.changedDigitIndices], [8, 10]);
  assert.strictEqual(diffUp.direction, 1);
  assert.strictEqual(diffUp.slots[0].changed, false);
  assert.strictEqual(diffUp.slots[8].prev, '5');
  assert.strictEqual(diffUp.slots[8].next, '8');
  assert.strictEqual(diffUp.slots[9].changed, false); // decimal point stays fixed
  assert.strictEqual(diffUp.slots[10].prev, '6');
  assert.strictEqual(diffUp.slots[10].next, '9');
  assert.strictEqual(diffUp.slots[11].changed, false);

  const diffDown = Lib.diffFormattedNumber('1,002,345.67', '1,002,345.60');
  assert.deepStrictEqual([...diffDown.changedIndices], [11]);
  assert.strictEqual(diffDown.direction, -1);

  // Magnitude crossing preserves unchanged lower-place chars via right alignment
  const diffCarry = Lib.diffFormattedNumber('999,999.90', '1,000,000.10');
  assert.strictEqual(diffCarry.direction, 1);
  assert.strictEqual(diffCarry.slots[5].changed, false);  // comma
  assert.strictEqual(diffCarry.slots[9].changed, false);  // dot
  assert.strictEqual(diffCarry.slots[11].changed, false); // trailing 0
  assert.strictEqual(diffCarry.slots[10].changed, true);  // 9 -> 1
  assert.strictEqual(diffCarry.slots[0].changed, true);   // new leading 1

  // 17. Click-to-pin pure functions: pinnedValues, classifyGesture, formatPinnedAriaLabel
  // 17a. pinnedValues - 'since' view (multi-day & 1-point inception day)
  const pinSinceMulti = Lib.pinnedValues(
    'since',
    { date: '2026-12-15', label: '2026-12-15', totalAsset: 1050000, benchNav: 1.03, benchPct: 0.03 },
    { baseTotal: 999257.53 }
  );
  approxEqual(pinSinceMulti.paperValue, 1050000, 1e-6, 'since pinned paperValue');
  approxEqual(pinSinceMulti.benchValue, 999257.53 * 1.03, 1e-6, 'since pinned benchValue');
  approxEqual(pinSinceMulti.diff, 1050000 - 999257.53 * 1.03, 1e-6, 'since pinned diff');

  const pinSinceSingle = Lib.pinnedValues(
    'since',
    since1Closed.points[0],
    { baseTotal: since1Closed.baseTotal }
  );
  approxEqual(pinSinceSingle.paperValue, PAPER.nav[0].total, 1e-6, '1-point since paperValue');
  approxEqual(pinSinceSingle.benchValue, PAPER.nav[0].total * PAPER.nav[0].bench_nav, 1e-6, '1-point since benchValue');
  approxEqual(pinSinceSingle.diff, 0, 1e-6, '1-point since diff');

  // 17b. pinnedValues - 'today' view (multi-minute & 1-point intraday)
  approxEqual(intraday.prevTotal, 10000, 1e-9, 'intraday prevTotal');
  const pinTodayMid = Lib.pinnedValues('today', intraday.points[1], { prevTotal: intraday.prevTotal });
  approxEqual(pinTodayMid.paperValue, 10140, 1e-6, 'today 0931 paperValue');
  approxEqual(pinTodayMid.benchValue, 10050, 1e-6, 'today 0931 benchValue');
  approxEqual(pinTodayMid.diff, 90, 1e-6, 'today 0931 diff');

  const singleMinIntraday = Lib.buildIntradaySeries(miniPaper, miniQuotes, {
    '600001': [{ time: '0930', price: 10.2 }],
    '000002': [{ time: '0930', price: 20.2 }],
    '515080': [{ time: '0930', price: 2.04 }],
  });
  assert.strictEqual(singleMinIntraday.points.length, 1);
  const pinTodaySingle = Lib.pinnedValues(
    'today',
    singleMinIntraday.points[0],
    { prevTotal: singleMinIntraday.prevTotal }
  );
  approxEqual(pinTodaySingle.paperValue, 10130, 1e-6, '1-point today paperValue');
  approxEqual(pinTodaySingle.benchValue, 10200, 1e-6, '1-point today benchValue');
  approxEqual(pinTodaySingle.diff, -70, 1e-6, '1-point today negative diff');

  const pinNoBench = Lib.pinnedValues('today', { totalAsset: 10100, benchPct: null }, { prevTotal: 10000 });
  approxEqual(pinNoBench.paperValue, 10100, 1e-6, 'no-bench paperValue');
  assert.strictEqual(pinNoBench.benchValue, null);
  assert.strictEqual(pinNoBench.diff, null);
  assert.deepStrictEqual({ ...Lib.pinnedValues('since', null, {}) }, {
    paperValue: null, benchValue: null, diff: null, bench300Value: null, diff300: null,
  });

  // 17c. classifyGesture boundary assertions (mouse 4/5px, touch 8/9px, 299/300ms)
  assert.strictEqual(Lib.classifyGesture({ dx: 4, dy: 0, ms: 120, pointerType: 'mouse' }), 'tap', 'mouse 4px -> tap');
  assert.strictEqual(Lib.classifyGesture({ dx: 5, dy: 0, ms: 120, pointerType: 'mouse' }), 'drag', 'mouse 5px -> drag');
  assert.strictEqual(Lib.classifyGesture({ dx: 3, dy: 4, ms: 120, pointerType: 'mouse' }), 'drag', 'mouse hypot 5px -> drag');
  assert.strictEqual(Lib.classifyGesture({ dx: 0, dy: 4, ms: 400, pointerType: 'mouse' }), 'tap', 'mouse 4px long click -> tap');
  assert.strictEqual(Lib.classifyGesture({ dx: 8, dy: 0, ms: 120, pointerType: 'touch' }), 'tap', 'touch 8px -> tap');
  assert.strictEqual(Lib.classifyGesture({ dx: 9, dy: 0, ms: 120, pointerType: 'touch' }), 'drag', 'touch 9px -> drag');
  assert.strictEqual(Lib.classifyGesture({ dx: 0, dy: 0, ms: 299, pointerType: 'touch' }), 'tap', 'touch 299ms -> tap');
  assert.strictEqual(Lib.classifyGesture({ dx: 0, dy: 0, ms: 300, pointerType: 'touch' }), 'longpress', 'touch 300ms -> longpress');
  assert.strictEqual(Lib.classifyGesture({ dx: 8, dy: 0, ms: 299, pointerType: 'touch' }), 'tap', 'touch 8px 299ms -> tap');
  assert.strictEqual(Lib.classifyGesture({ dx: 8, dy: 0, ms: 300, pointerType: 'touch' }), 'longpress', 'touch 8px 300ms -> longpress');
  assert.strictEqual(Lib.classifyGesture({ dx: 9, dy: 0, ms: 300, pointerType: 'touch' }), 'drag', 'touch 9px 300ms -> drag');

  // 17d. Pinned aria-label & SVG pin layer markup
  const pinAria = Lib.formatPinnedAriaLabel('today', intraday.points[1], pinTodayMid);
  assert(pinAria.includes('09:31') && pinAria.includes('10,140.00') && pinAria.includes('10,050.00') && pinAria.includes('+90.00'),
    'pinned aria-label must describe time, paperValue, benchValue, and diff');
  assert(chart1Closed.svgHtml.includes('class="chart-pin-layer"'), 'chart SVG must contain pin layer');
  assert(chart1Closed.svgHtml.includes('stroke="#F2F2F0" stroke-opacity="0.4"'), 'pin line must be #F2F2F0 at 40% opacity');
  assert(chart1Closed.svgHtml.includes('class="chart-pin-dot-paper" cx="0" cy="0" r="4"'), 'pin paper dot must be 8px (r=4)');
  assert(chart1Closed.svgHtml.includes('class="chart-pin-dot-bench" cx="0" cy="0" r="4"'), 'pin bench dot must be 8px (r=4)');
  assert(html.includes('id="hero-back-live"') && html.includes('回到实时'), 'page must include 回到实时 button');

  // 18. Max drawdown pure function, summary (with trading estimate), and page/SVG markup
  const ddBasic = Lib.maxDrawdown([1, 1.2, 1.02]);
  approxEqual(ddBasic.mdd, -0.15, 1e-9, 'maxDrawdown([1,1.2,1.02]) mdd');
  assert.strictEqual(ddBasic.peakIndex, 1, 'maxDrawdown([1,1.2,1.02]) peakIndex');
  assert.strictEqual(ddBasic.troughIndex, 2, 'maxDrawdown([1,1.2,1.02]) troughIndex');
  approxEqual(ddBasic.current, -0.15, 1e-9, 'maxDrawdown([1,1.2,1.02]) current');

  const ddMono = Lib.maxDrawdown([1, 1.05, 1.15, 1.3]);
  assert.strictEqual(ddMono.mdd, 0, 'monotonic increasing mdd must be 0');
  assert.strictEqual(ddMono.peakIndex, null, 'monotonic increasing peakIndex must be null');
  assert.strictEqual(ddMono.troughIndex, null, 'monotonic increasing troughIndex must be null');
  assert.strictEqual(ddMono.current, 0, 'monotonic increasing current must be 0');

  assert.deepStrictEqual(
    { ...Lib.maxDrawdown([]) },
    { mdd: 0, peakIndex: null, troughIndex: null, current: 0 },
    'empty array maxDrawdown'
  );
  assert.deepStrictEqual(
    { ...Lib.maxDrawdown([1.05]) },
    { mdd: 0, peakIndex: null, troughIndex: null, current: 0 },
    'single-point maxDrawdown'
  );

  // Equal-depth drawdowns must pick the earliest one (even across floating-point noise)
  const ddTie = Lib.maxDrawdown([1, 0.9, 1, 1.2, 1.08]);
  approxEqual(ddTie.mdd, -0.1, 1e-9, 'tie drawdown mdd');
  assert.strictEqual(ddTie.peakIndex, 0, 'tie drawdown must keep earliest peakIndex');
  assert.strictEqual(ddTie.troughIndex, 1, 'tie drawdown must keep earliest troughIndex');
  approxEqual(ddTie.current, -0.1, 1e-9, 'tie drawdown current');

  const ddTieRepeat = Lib.maxDrawdown([1, 1.2, 1.02, 1.2, 1.02]);
  approxEqual(ddTieRepeat.mdd, -0.15, 1e-9, 'repeated tie drawdown mdd');
  assert.strictEqual(ddTieRepeat.peakIndex, 1, 'repeated tie must keep earliest peakIndex');
  assert.strictEqual(ddTieRepeat.troughIndex, 2, 'repeated tie must keep earliest troughIndex');

  // current drawdown calculation (partial recovery & new peak)
  const ddPartial = Lib.maxDrawdown([1, 1.2, 1.02, 1.14]);
  approxEqual(ddPartial.mdd, -0.15, 1e-9, 'partial recovery mdd');
  assert.strictEqual(ddPartial.peakIndex, 1);
  assert.strictEqual(ddPartial.troughIndex, 2);
  approxEqual(ddPartial.current, -0.05, 1e-9, 'partial recovery current');

  const ddNewHigh = Lib.maxDrawdown([1, 1.2, 1.02, 1.25]);
  approxEqual(ddNewHigh.mdd, -0.15, 1e-9, 'new high mdd preserved');
  assert.strictEqual(ddNewHigh.current, 0, 'new high current must be 0');

  const ddSecondPeak = Lib.maxDrawdown([1, 1.2, 1.02, 1.3, 1.17]);
  approxEqual(ddSecondPeak.mdd, -0.15, 1e-9, 'deeper earlier mdd preserved');
  assert.strictEqual(ddSecondPeak.peakIndex, 1);
  assert.strictEqual(ddSecondPeak.troughIndex, 2);
  approxEqual(ddSecondPeak.current, -0.1, 1e-9, 'current relative to new highest peak');

  assert.strictEqual(Lib.formatDrawdownPct(0), '0.00%');
  assert.strictEqual(Lib.formatDrawdownPct(-0.15), '-15.00%');
  assert.strictEqual(Lib.formatDrawdownPct(-0.00001), '0.00%');
  assert.strictEqual(Lib.formatDrawdownPct(null), '--');

  // computeDrawdownSummary: closed vs trading (with estimated point appended)
  const mddPaper = {
    ...PAPER,
    nav: [
      { date: '2026-12-08', total: 1000000, nav: 1.0, bench_nav: 1.0, excess: 0 },
      { date: '2026-12-09', total: 1200000, nav: 1.2, bench_nav: 1.1, excess: 0.1 },
      { date: '2026-12-10', total: 1020000, nav: 1.02, bench_nav: 0.99, excess: 0.03 },
    ],
  };
  const portClosed1210 = Lib.computePortfolio(PAPER, buildCompleteQuotes(PAPER, '20261210150000'));
  const ddClosed = Lib.computeDrawdownSummary(mddPaper, portClosed1210, new Date('2026-12-10T18:00:00+08:00'));
  approxEqual(ddClosed.paper.mdd, -0.15, 1e-9, 'closed paper mdd');
  assert.strictEqual(ddClosed.paper.peakIndex, 1);
  assert.strictEqual(ddClosed.paper.troughIndex, 2);
  approxEqual(ddClosed.bench.mdd, -0.1, 1e-9, 'closed bench mdd');
  assert.strictEqual(ddClosed.bench.peakIndex, 1);
  assert.strictEqual(ddClosed.bench.troughIndex, 2);
  assert.strictEqual(ddClosed.paperEstimated, false);
  assert.strictEqual(ddClosed.benchEstimated, false);

  const portDown = {
    allFailed: false,
    isValuationComplete: true,
    portfolioQuoteDate: '2026-12-11',
    latestQuoteDate: '2026-12-11',
    latestTimestamp: '20261211103000',
    totalAsset: 960000, // est nav = 0.96 -> dd from 1.2 = -0.20
    etfItem: { hasQuote: true, dayPct: -0.05, timestamp: '20261211103000', quoteDate: '2026-12-11' }, // est bench = 0.99 * 0.95 = 0.9405 -> dd from 1.1 = -0.145
  };
  const ddTrading = Lib.computeDrawdownSummary(mddPaper, portDown, new Date('2026-12-11T10:30:00+08:00'));
  approxEqual(ddTrading.paper.mdd, -0.2, 1e-9, 'trading estimated paper mdd');
  assert.strictEqual(ddTrading.paper.peakIndex, 1);
  assert.strictEqual(ddTrading.paper.troughIndex, 3);
  approxEqual(ddTrading.bench.mdd, (0.99 * 0.95) / 1.1 - 1, 1e-9, 'trading estimated bench mdd');
  assert.strictEqual(ddTrading.bench.peakIndex, 1);
  assert.strictEqual(ddTrading.bench.troughIndex, 3);
  assert.strictEqual(ddTrading.paperEstimated, true);
  assert.strictEqual(ddTrading.benchEstimated, true);

  // Page copy, title, and SVG drawdown highlight markup checks
  assert(html.includes('id="hero-drawdown"'), 'page must include #hero-drawdown row');
  assert(
    !html.includes('按每日收盘净值计算'),
    'drawdown row must no longer use misleading static copy 按每日收盘净值计算'
  );
  assert(
    html.includes('按当前区间每日收盘点位计算'),
    'drawdown row must explain range-based close and intraday estimate semantics'
  );
  assert(
    html.includes('最大回撤') && html.includes('id="mdd-paper"') && html.includes('id="mdd-bench"'),
    'drawdown row must include 最大回撤, 模拟盘, and 基准 items'
  );
  const inspectIdx = html.indexOf('id="hero-inspect-metrics"');
  const drawdownIdx = html.indexOf('id="hero-drawdown"');
  assert(
    inspectIdx > 0 && drawdownIdx > inspectIdx,
    '#hero-drawdown must sit outside/below #hero-inspect-metrics so scrub/pin keeps it visible'
  );
  assert(chart1Closed.svgHtml.includes('class="chart-mdd-band-layer"'), 'chart SVG must contain drawdown band layer');
  assert(chart1Closed.svgHtml.includes('class="chart-mdd-band"'), 'chart SVG must contain drawdown band rect');
  assert(chart1Closed.svgHtml.includes('class="chart-mdd-dots-layer"'), 'chart SVG must contain drawdown dots layer');
  assert(
    chart1Closed.svgHtml.includes('class="chart-mdd-dot-peak" cx="0" cy="0" r="3"'),
    'drawdown peak dot must be 6px (r=3)'
  );
  assert(
    chart1Closed.svgHtml.includes('class="chart-mdd-dot-trough" cx="0" cy="0" r="3"'),
    'drawdown trough dot must be 6px (r=3)'
  );

  // 19. Hover must not trigger scrub / crosshair / stock overlay; click pins, left-drag measures range
  assert.deepStrictEqual(
    { ...Lib.resolveChartPointerAction('move', { down: false, dx: 40, dy: 0 }, { inspectMode: 'live', rangeLocked: false }, 2) },
    { type: 'noop' },
    'Mouse hover move in live mode must be noop'
  );
  assert.deepStrictEqual(
    { ...Lib.resolveChartPointerAction('move', { down: false, dx: 40, dy: 0 }, { inspectMode: 'pinned', pinnedIdx: 1, rangeLocked: false }, 2) },
    { type: 'noop' },
    'Mouse hover move in pinned mode must be noop'
  );
  assert.deepStrictEqual(
    { ...Lib.resolveChartPointerAction('leave', { down: false }, { inspectMode: 'live', rangeLocked: false }, -1) },
    { type: 'noop' },
    'Mouse hover leave must be noop'
  );
  assert.deepStrictEqual(
    { ...Lib.resolveChartPointerAction('move', { down: true, dx: 12, dy: 0, anchorIdx: 1, draggingRange: false }, { inspectMode: 'live' }, 3) },
    { type: 'range', anchorIdx: 1, focusIdx: 3 },
    'Left-button drag > 4px must enter range measurement'
  );
  assert.deepStrictEqual(
    { ...Lib.resolveChartPointerAction('up', { down: true, peakDx: 2, peakDy: 1, ms: 90, pointerType: 'mouse', anchorIdx: 2, draggingRange: false }, { inspectMode: 'live', rangeLocked: false }, 2) },
    { type: 'pin', idx: 2 },
    'Left click tap must pin point'
  );
  assert.deepStrictEqual(
    { ...Lib.resolveChartPointerAction('up', { down: true, peakDx: 1, peakDy: 0, ms: 90, pointerType: 'mouse', anchorIdx: 2, draggingRange: false }, { inspectMode: 'pinned', pinnedIdx: 2, rangeLocked: false }, 2) },
    { type: 'clear' },
    'Clicking same pinned point must unpin'
  );
  assert.deepStrictEqual(
    { ...Lib.resolveChartPointerAction('up', { down: true, peakDx: 20, peakDy: 0, ms: 200, pointerType: 'mouse', anchorIdx: 1, draggingRange: true }, { inspectMode: 'range', rangeLocked: false }, 3) },
    { type: 'lock-range' },
    'Releasing after drag must lock range'
  );
  assert(!html.includes('hoveredStockCode'), 'Holdings/ribbon hover must no longer trigger stock overlay');
  const tableLinkageBlock = html.slice(html.indexOf('function bindTableLinkage()'), html.indexOf('function handleChartArrowKey('));
  assert(!tableLinkageBlock.includes('mouseover') && !tableLinkageBlock.includes('mouseenter'),
    'Holdings table must not trigger overlay on mouseover/mouseenter');

  // 20. Permanent refresh scheduler: auto start/stop across trading sessions, post-close final pull, visibility/focus, data.js cadence
  const sched = Lib.createRefreshScheduler({
    quoteIntervalMs: 30000,
    minuteIntervalMs: 120000,
    dataOpenIntervalMs: 600000,
    dataClosedIntervalMs: 1800000,
    focusDebounceMs: 2000,
  });
  sched.markInitialLoad(new Date('2026-12-11T09:20:00+08:00'));

  const tPre = sched.tick(new Date('2026-12-11T09:25:00+08:00'));
  assert.strictEqual(tPre.phase, 'pre_open');
  assert.strictEqual(tPre.fetchQuotes, false, 'Pre-open must not poll quotes');
  assert.strictEqual(tPre.fetchMinutes, false, 'Pre-open must not poll minutes');
  assert.strictEqual(tPre.reloadData, false, 'Only 5 min since load; data.js not due yet');

  const tOpen = sched.tick(new Date('2026-12-11T09:30:00+08:00'));
  assert.strictEqual(tOpen.phase, 'trading');
  assert.strictEqual(tOpen.fetchQuotes, true, 'Entering trading must start polling quotes immediately');
  assert.strictEqual(tOpen.fetchMinutes, true, 'Entering trading must start polling minutes immediately');
  assert.strictEqual(tOpen.reloadData, true, '10 min elapsed during non-closed must reload data.js');

  const tMid30s = sched.tick(new Date('2026-12-11T09:30:30+08:00'));
  assert.strictEqual(tMid30s.fetchQuotes, true, '30s tick during trading polls quotes');
  assert.strictEqual(tMid30s.fetchMinutes, false, 'Minutes wait for 120s interval');
  assert.strictEqual(tMid30s.reloadData, false);

  const tMid2m = sched.tick(new Date('2026-12-11T09:32:00+08:00'));
  assert.strictEqual(tMid2m.fetchQuotes, true);
  assert.strictEqual(tMid2m.fetchMinutes, true, '120s tick during trading polls minutes');

  const tLunch = sched.tick(new Date('2026-12-11T11:30:30+08:00'));
  assert.strictEqual(tLunch.phase, 'lunch');
  assert.strictEqual(tLunch.fetchQuotes, false, 'Lunch break must stop quote polling');
  assert.strictEqual(tLunch.fetchMinutes, false, 'Lunch break must stop minute polling');
  assert.strictEqual(tLunch.isPostClosePull, false);

  const tPmOpen = sched.tick(new Date('2026-12-11T13:00:00+08:00'));
  assert.strictEqual(tPmOpen.phase, 'trading');
  assert.strictEqual(tPmOpen.fetchQuotes, true, 'Afternoon open must resume quote polling');
  assert.strictEqual(tPmOpen.fetchMinutes, true, 'Afternoon open must resume minute polling');

  const tPostClose1 = sched.tick(new Date('2026-12-11T15:00:30+08:00'));
  assert.strictEqual(tPostClose1.phase, 'closed');
  assert.strictEqual(tPostClose1.isPostClosePull, true, 'First check after 15:00 must run post-close pull');
  assert.strictEqual(tPostClose1.fetchQuotes, true, 'Post-close pull must fetch closing quotes');
  assert.strictEqual(tPostClose1.fetchMinutes, true, 'Post-close pull must fetch closing minutes');

  const tPostClose2 = sched.tick(new Date('2026-12-11T15:01:00+08:00'));
  assert.strictEqual(tPostClose2.isPostClosePull, false, 'Second check after 15:00 must not repeat post-close pull');
  assert.strictEqual(tPostClose2.fetchQuotes, false, 'After post-close pull, quote polling stops');
  assert.strictEqual(tPostClose2.fetchMinutes, false);
  assert.strictEqual(tPostClose2.reloadData, false);

  // After close, data.js reloads every 30 min (not 10 min)
  const tClosed10m = sched.tick(new Date('2026-12-11T15:10:30+08:00'));
  assert.strictEqual(tClosed10m.reloadData, false, 'Closed phase uses 30-min data.js cadence, not 10-min');
  const tClosed30m = sched.tick(new Date('2026-12-11T15:30:30+08:00'));
  assert.strictEqual(tClosed30m.reloadData, true, 'Closed phase reloads data.js after 30 min');

  // Immediate refresh on visibilitychange / focus with deduplication (during trading hours)
  const schedFocus = Lib.createRefreshScheduler();
  schedFocus.markInitialLoad(new Date('2026-12-11T14:30:00+08:00'));
  const imm1 = schedFocus.onImmediateRefresh(new Date('2026-12-11T14:35:00+08:00'));
  assert.strictEqual(imm1.throttled, false);
  assert.strictEqual(imm1.fetchQuotes, true);
  assert.strictEqual(imm1.fetchMinutes, true);
  assert.strictEqual(imm1.reloadData, true);
  const imm2 = schedFocus.onImmediateRefresh(new Date('2026-12-11T14:35:00.500+08:00'));
  assert.strictEqual(imm2.throttled, true, 'Focus right after visibilitychange must coalesce');
  assert.strictEqual(imm2.fetchQuotes, false);

  // Page opened after close must not double-trigger post-close pull on next tick
  const schedEvening = Lib.createRefreshScheduler();
  schedEvening.markInitialLoad(new Date('2026-12-11T18:00:00+08:00'));
  const tEve = schedEvening.tick(new Date('2026-12-11T18:00:30+08:00'));
  assert.strictEqual(tEve.isPostClosePull, false);
  assert.strictEqual(tEve.fetchQuotes, false);

  // Weekend must stay idle
  const schedWeekend = Lib.createRefreshScheduler();
  schedWeekend.markInitialLoad(new Date('2026-12-12T10:00:00+08:00'));
  const tSat = schedWeekend.tick(new Date('2026-12-12T10:00:30+08:00'));
  assert.strictEqual(tSat.fetchQuotes, false);
  assert.strictEqual(tSat.isPostClosePull, false);

  // Status updated timestamp formatting (Beijing time HH:MM)
  assert.strictEqual(Lib.formatDataUpdated(new Date('2026-12-11T05:45:00Z')), '数据更新于 13:45');
  assert(html.includes('visibilitychange') && html.includes("addEventListener('focus'"),
    'index.html must bind visibilitychange and window focus immediate refresh');
  assert(!/XMLHttpRequest/i.test(html), 'index.html must not use XMLHttpRequest');

  // 21. data.js hot reload controller (script tag URL with timestamp, rerender on nav change, silent keep on failure)
  let mockGlobalPaper = {
    ...PAPER,
    nav: [
      { date: '2026-12-08', stock_value: 884562, etf_value: 105391.8, cash: 9303.73, total: 999257.53, nav: 1.0, h00922: 12070.82, bench_nav: 1.0, excess: 0 },
    ],
  };
  let nextScriptPayload = null;
  let shouldFailLoad = false;
  const loadedUrls = [];
  let rerenderCount = 0;
  let appliedPaper = null;

  const reloadCtrl = Lib.createDataReloadController({
    initialPaper: mockGlobalPaper,
    loadScript: (url) => {
      loadedUrls.push(url);
      if (shouldFailLoad) return Promise.reject(new Error('network error'));
      mockGlobalPaper = nextScriptPayload;
      return Promise.resolve();
    },
    getGlobalPaper: () => mockGlobalPaper,
    setGlobalPaper: (v) => { mockGlobalPaper = v; },
    onReloadApplied: (p) => {
      rerenderCount += 1;
      appliedPaper = p;
    },
  });

  // 21a. Unchanged nav -> ok=true, changed=false, no rerender
  nextScriptPayload = JSON.parse(JSON.stringify(mockGlobalPaper));
  const resSame = await reloadCtrl.reload(new Date('2026-12-11T17:10:00+08:00'));
  assert.strictEqual(resSame.ok, true);
  assert.strictEqual(resSame.changed, false);
  assert.strictEqual(rerenderCount, 0, 'Unchanged data.js must not trigger rerender');
  assert(/^data\.js\?t=\d+$/.test(loadedUrls[0]), 'data.js reload must append timestamp query string');

  // 21b. Updated nav (new row added) -> ok=true, changed=true, triggers rerender & updates derived state
  const updatedPaper = JSON.parse(JSON.stringify(mockGlobalPaper));
  updatedPaper.nav.push({
    date: '2026-12-09', stock_value: 890000, etf_value: 106000, cash: 9303.73,
    total: 1005303.73, nav: 1.0061, h00922: 12100.0, bench_nav: 1.0024, excess: 0.003691,
  });
  nextScriptPayload = updatedPaper;
  const resChanged = await reloadCtrl.reload(new Date('2026-12-11T17:40:00+08:00'));
  assert.strictEqual(resChanged.ok, true);
  assert.strictEqual(resChanged.changed, true);
  assert.strictEqual(rerenderCount, 1, 'Changed nav in data.js must trigger rerender');
  assert.strictEqual(appliedPaper.nav.length, 2);
  assert.strictEqual(mockGlobalPaper.nav.length, 2);
  const recomputedChart = Lib.renderChartModel('since', appliedPaper, portFull, {}, new Date('2026-12-11T18:00:00+08:00'));
  assert.strictEqual(recomputedChart.points.length, 2, 'Derived chart model must reflect reloaded nav');

  // 21c. Failed reload -> silent retain previous data, no rerender
  shouldFailLoad = true;
  const resFail = await reloadCtrl.reload(new Date('2026-12-11T18:10:00+08:00'));
  assert.strictEqual(resFail.ok, false);
  assert.strictEqual(resFail.changed, false);
  assert.strictEqual(rerenderCount, 1, 'Failed reload must not trigger rerender');
  assert.strictEqual(mockGlobalPaper.nav.length, 2, 'Failed reload must preserve old window.PAPER');
  assert.strictEqual(reloadCtrl.getPaper().nav.length, 2);

  // 22. Daily range views (1w, 1m, 1y, since): calendar slicing, independent rebasing, insufficient notice, single-point rendering, MDD/pin/range per view
  assert.strictEqual(Lib.subtractCalendarRange('2026-12-18', '1w'), '2026-12-11');
  assert.strictEqual(Lib.subtractCalendarRange('2027-03-31', '1m'), '2027-02-28');
  assert.strictEqual(Lib.subtractCalendarRange('2027-01-15', '1m'), '2026-12-15');
  assert.strictEqual(Lib.subtractCalendarRange('2028-02-29', '1y'), '2027-02-28');

  const multiYearPaper = {
    ...PAPER,
    inception_date: '2025-11-01',
    nav: [
      { date: '2025-11-01', total: 1000000, nav: 1.00, bench_nav: 1.00, excess: 0 },
      { date: '2025-12-15', total: 1100000, nav: 1.10, bench_nav: 1.05, excess: 0.0476 },
      { date: '2026-06-01', total: 880000, nav: 0.88, bench_nav: 1.00, excess: -0.12 },   // -20% dd from 1.10
      { date: '2026-11-20', total: 1200000, nav: 1.20, bench_nav: 1.10, excess: 0.0909 },
      { date: '2026-12-14', total: 1250000, nav: 1.25, bench_nav: 1.20, excess: 0.0417 },
      { date: '2026-12-18', total: 1200000, nav: 1.20, bench_nav: 1.26, excess: -0.0476 }, // -4% dd within 1w
      { date: '2026-12-21', total: 1375000, nav: 1.375, bench_nav: 1.32, excess: 0.0417 },
    ],
  };
  const closedRef = new Date('2026-12-21T18:00:00+08:00');

  // 22a. 1w view (2026-12-14 .. 2026-12-21): sliced & independently rebased to 0
  const s1w = Lib.buildDailySeries(multiYearPaper, portFull, closedRef, '1w');
  assert.deepStrictEqual([...s1w.points.map((p) => p.date)], ['2026-12-14', '2026-12-18', '2026-12-21']);
  assert.strictEqual(s1w.isInsufficient, false);
  assert.strictEqual(s1w.notice, '');
  approxEqual(s1w.points[0].paperPct, 0, 1e-9, '1w start paperPct must rebase to 0');
  approxEqual(s1w.points[0].benchPct, 0, 1e-9, '1w start benchPct must rebase to 0');
  approxEqual(s1w.points[2].paperPct, 1.375 / 1.25 - 1, 1e-9, '1w end paperPct rebased (+10%)');
  approxEqual(s1w.points[2].benchPct, 1.32 / 1.20 - 1, 1e-9, '1w end benchPct rebased (+10%)');
  approxEqual(s1w.points[2].diffPct, 0, 1e-9, '1w end diffPct');

  // Pin & MDD & range in 1w use 1w view data (not since-inception)
  const dd1w = Lib.computeDrawdownSummary(multiYearPaper, portFull, closedRef, '1w');
  const ddSinceAll = Lib.computeDrawdownSummary(multiYearPaper, portFull, closedRef, 'since');
  approxEqual(dd1w.paper.mdd, 1.20 / 1.25 - 1, 1e-9, '1w paper mdd must be -4% (not -20%)');
  approxEqual(ddSinceAll.paper.mdd, 0.88 / 1.10 - 1, 1e-9, 'since paper mdd must be -20%');
  const pin1wEnd = Lib.pinnedValues('1w', s1w.points[2], { baseTotal: s1w.baseTotal });
  approxEqual(pin1wEnd.paperValue, 1375000, 1e-6, '1w pinned paperValue');
  approxEqual(pin1wEnd.benchValue, 1250000 * (1.32 / 1.20), 1e-6, '1w pinned benchValue uses 1w start baseTotal');
  approxEqual(pin1wEnd.diff, 0, 1e-6, '1w pinned diff');
  const range1w = Lib.computeRangeMetrics(s1w.points, 0, 1);
  approxEqual(range1w.paperReturn, 1.20 / 1.25 - 1, 1e-9, '1w range measurement paperReturn');
  approxEqual(range1w.benchReturn, 1.26 / 1.20 - 1, 1e-9, '1w range measurement benchReturn');

  // 22b. 1m view (cutoff 2026-11-21 -> anchors on 2026-11-20 close) & 1y view (cutoff 2025-12-21 -> anchors on 2025-12-15 close)
  const s1m = Lib.buildDailySeries(multiYearPaper, portFull, closedRef, '1m');
  assert.strictEqual(s1m.isInsufficient, false);
  assert.strictEqual(s1m.points[0].date, '2026-11-20');
  assert.strictEqual(s1m.rangeStartDate, '2026-11-20');
  approxEqual(s1m.points[0].paperPct, 0, 1e-9, '1m start paperPct');
  approxEqual(s1m.points[0].benchPct, 0, 1e-9, '1m start benchPct');
  approxEqual(s1m.points[s1m.points.length - 1].paperPct, 1.375 / 1.20 - 1, 1e-9, '1m end paperPct rebased');

  const s1y = Lib.buildDailySeries(multiYearPaper, portFull, closedRef, '1y');
  assert.strictEqual(s1y.isInsufficient, false);
  assert.strictEqual(s1y.points[0].date, '2025-12-15');
  assert.strictEqual(s1y.rangeStartDate, '2025-12-15');
  approxEqual(s1y.points[0].paperPct, 0, 1e-9, '1y start paperPct');
  approxEqual(s1y.points[s1y.points.length - 1].paperPct, 1.375 / 1.10 - 1, 1e-9, '1y end paperPct rebased');

  const levels300 = [1.0, 1.10, 0.90, 1.15, 1.20, 1.08, 1.26];
  const paper300 = {
    ...multiYearPaper,
    nav: multiYearPaper.nav.map((row, i) => ({ ...row, bench300_nav: levels300[i] })),
  };
  for (const [mode, baseRed, base300] of [
    ['1w', 1.20, 1.20], ['1m', 1.10, 1.15], ['1y', 1.05, 1.10], ['since', 1.00, 1.00],
  ]) {
    const chart = Lib.renderChartModel(mode, paper300, portFull, {}, closedRef);
    const end = chart.points[chart.points.length - 1];
    assert.strictEqual(chart.points[0].benchPct, 0, `${mode} red starts at zero`);
    assert.strictEqual(chart.points[0].bench300Pct, 0, `${mode} CSI 300 starts at zero`);
    approxEqual(end.benchPct, 1.32 / baseRed - 1, 1e-9, `${mode} red return`);
    approxEqual(end.bench300Pct, 1.26 / base300 - 1, 1e-9, `${mode} CSI 300 return`);
    assert(chart.hasBench300 && chart.ariaLabel.indexOf('中证红利') < chart.ariaLabel.indexOf('沪深300'));
    assert(/class="chart-line chart-line-bench300"[^>]*fill="none" stroke="#8A8F98"/.test(chart.svgHtml));
    assert(chart.tableHtml.includes('沪深300'));
  }
  const dd300 = Lib.computeDrawdownSummary(paper300, portFull, closedRef, '1w');
  assert.strictEqual(dd300.hasBench300, true);
  approxEqual(dd300.bench300.mdd, -0.10, 1e-9, '1w CSI 300 drawdown');
  assert.strictEqual(dd300.bench300.peakIndex, 0);
  assert.strictEqual(dd300.bench300.troughIndex, 1);
  const s300 = Lib.buildDailySeries(paper300, portFull, closedRef, '1w');
  const pin300 = Lib.pinnedValues('1w', s300.points[1], { baseTotal: s300.baseTotal });
  approxEqual(pin300.bench300Value, 1125000, 1e-6, '1w pinned CSI 300 value uses rebased NAV');
  approxEqual(pin300.diff300, 75000, 1e-6, '1w pinned CSI 300 difference');
  assert(Lib.formatPinnedAriaLabel('1w', s300.points[1], pin300).includes('同样的钱买沪深300'));
  const range300 = Lib.computeRangeMetrics(s300.points, 1, 0);
  approxEqual(range300.bench300Return, -0.10, 1e-9, '1w CSI 300 range return');
  approxEqual(range300.diff300Return, (1 + range300.paperReturn) / (1 + range300.bench300Return) - 1, 1e-9, '1w CSI 300 geometric range excess');
  assert.strictEqual(Lib.hasPaperNavChanged(multiYearPaper, paper300), true);
  const tradingRef300 = new Date('2026-12-22T10:30:00+08:00');
  const tradingPort300 = Lib.computePortfolio(
    PAPER,
    buildCompleteQuotes(PAPER, '20261222103000', { etfPct: 0.01, etf300Pct: -0.03 })
  );
  const summary300 = Lib.computeBenchmarkSummary(paper300, tradingPort300, tradingRef300, true);
  assert.strictEqual(summary300.isEstimated, true);
  approxEqual(summary300.pct, 1.26 * 0.97 - 1, 1e-9, 'CSI 300 estimate uses 510300');
  const dd300TradingNotDeeper = Lib.computeDrawdownSummary(paper300, tradingPort300, tradingRef300, 'since');
  assert.strictEqual(dd300TradingNotDeeper.includesEstimate, true);
  assert.strictEqual(dd300TradingNotDeeper.bench300Estimated, false, 'intraday -3% does not breach closed -18.18% MDD');
  const tradingPort300Crash = Lib.computePortfolio(
    PAPER,
    buildCompleteQuotes(PAPER, '20261222103000', { etfPct: 0.01, etf300Pct: -0.25 })
  );
  const dd300TradingDeeper = Lib.computeDrawdownSummary(paper300, tradingPort300Crash, tradingRef300, 'since');
  assert.strictEqual(dd300TradingDeeper.bench300Estimated, true, 'intraday -25% breaches closed MDD');
  approxEqual(dd300TradingDeeper.closed.bench300.mdd, 0.90 / 1.10 - 1, 1e-9, 'closed bench300 MDD preserved');

  const oldModel300 = Lib.renderChartModel('1w', multiYearPaper, portFull, {}, closedRef);
  assert.strictEqual(oldModel300.hasBench300, false);
  assert(oldModel300.points.every((p) => p.bench300Pct === null));
  assert(!oldModel300.svgHtml.includes('bench300') && !oldModel300.tableHtml.includes('沪深300'));
  assert.strictEqual(dd1w.hasBench300, false);
  assert.strictEqual(Lib.computeBenchmarkSummary(multiYearPaper, tradingPort300, tradingRef300, true).pct, null);
  assert.strictEqual(Lib.computeRangeMetrics(oldModel300.points, 0, 1).bench300Return, null);
  const partial300 = { ...paper300, nav: paper300.nav.map((row, i) => i === 5 ? { ...row, bench300_nav: null } : row) };
  const partialModel300 = Lib.renderChartModel('1w', partial300, portFull, {}, closedRef);
  assert(partialModel300.hasBench300);
  assert.strictEqual(partialModel300.points[1].bench300Pct, null);
  assert(!partialModel300.svgHtml.includes('chart-line-bench300'), 'line must leave a gap at a missing close');

  // 22c. Insufficient data (< range) -> draws available from inception, shows "数据自 2026-12-08 起"
  const shortPaper = {
    ...PAPER,
    inception_date: '2026-12-08',
    nav: [
      { date: '2026-12-08', total: 1000000, nav: 1.0, bench_nav: 1.0, excess: 0 },
      { date: '2026-12-09', total: 1010000, nav: 1.01, bench_nav: 1.005, excess: 0.005 },
      { date: '2026-12-10', total: 1020000, nav: 1.02, bench_nav: 1.01, excess: 0.01 },
    ],
  };
  const portTrading1211 = Lib.computePortfolio(PAPER, buildCompleteQuotes(PAPER, '20261211103000'));
  for (const rMode of ['1w', '1m', '1y']) {
    const sShort = Lib.buildDailySeries(shortPaper, portClosed1210, new Date('2026-12-10T18:00:00+08:00'), rMode);
    assert.strictEqual(sShort.points.length, 3, `${rMode} insufficient keeps all 3 points`);
    assert.strictEqual(sShort.points[0].date, '2026-12-08', `${rMode} start never earlier than inception`);
    assert.strictEqual(sShort.isInsufficient, true, `${rMode} marks isInsufficient`);
    assert.strictEqual(sShort.notice, '数据自 2026-12-08 起', `${rMode} notice`);
    approxEqual(sShort.points[0].paperPct, 0, 1e-9);
    approxEqual(sShort.points[2].paperPct, 0.02, 1e-9);
    // Trading hours estimate still appended and dashed in 1w/1m/1y
    const cEst = Lib.renderChartModel(rMode, shortPaper, portTrading1211, {}, new Date('2026-12-11T10:30:00+08:00'));
    assert.strictEqual(cEst.points.length, 4, `${rMode} trading appends estimate point`);
    assert.strictEqual(cEst.points[3].isEstimated, true);
    assert(cEst.svgHtml.includes('stroke-dasharray="4 4"'), `${rMode} trading renders dashed estimate`);
  }

  // 22d. Single-point dataset in all 4 daily modes must still render dots (never blank)
  for (const dMode of ['1w', '1m', '1y', 'since']) {
    const c1 = Lib.renderChartModel(dMode, oneNavPaper, portClosed1208, {}, new Date('2026-12-08T18:00:00+08:00'));
    assert.strictEqual(c1.points.length, 1, `${dMode} 1-point has 1 point`);
    approxEqual(c1.points[0].paperPct, 0, 1e-9, `${dMode} 1-point paperPct`);
    approxEqual(c1.points[0].benchPct, 0, 1e-9, `${dMode} 1-point benchPct`);
    assert(c1.svgHtml.includes('r="4.5"'), `${dMode} 1-point must draw visible dot (not blank)`);
    if (dMode !== 'since') {
      assert.strictEqual(c1.notice, '数据自 2026-12-08 起', `${dMode} 1-point notice`);
    }
  }

  // Verify 5 view tabs and shortcuts 1~5 in HTML
  for (const tabId of ['tab-today', 'tab-1w', 'tab-1m', 'tab-1y', 'tab-since']) {
    assert(html.includes(`id="${tabId}"`), `index.html must include #${tabId}`);
  }
  assert(
    html.includes('1 今日') && html.includes('2 近1周') && html.includes('3 近1月') &&
    html.includes('4 近1年') && html.includes('5 建仓以来'),
    'footer shortcuts must document keys 1~5'
  );

  // 23. Static design, tokens & accessibility constraints
  assert(!/\bfetch\s*\(/.test(html), 'index.html must not use fetch()');
  assert(!html.includes('·'), 'index.html must not use middle dot');
  assert(!html.includes('→'), 'index.html must not use arrow');
  assert(!/monospace/i.test(html), 'index.html must not use monospace font');
  assert(!/box-shadow/i.test(html), 'index.html must not use box-shadow');
  assertNoCardBorderRadiusAbove2px(html);
  assert(!/text-transform\s*:\s*uppercase/i.test(html), 'index.html must not use uppercase transform');
  assert(html.includes('#050505'), 'index.html must use #050505 background');
  assert(html.includes('#1C1E22'), 'index.html must use #1C1E22 divider/grid');
  assert(html.includes('#111215'), 'index.html must use #111215 hover/selection');
  assert(html.includes('#F2F2F0'), 'index.html must use #F2F2F0 primary text');
  assert(html.includes('#8B8F96'), 'index.html must use #8B8F96 secondary text');
  assert(html.includes('#6F8FF5'), 'index.html must use #6F8FF5 paper series color');
  assert(html.includes('#C2924A'), 'index.html must use #C2924A benchmark series color');
  assert(html.includes('#F2594B'), 'index.html must use #F2594B up color');
  assert(html.includes('#3DBE7A'), 'index.html must use #3DBE7A down color');
  assert(html.includes('#2A2D33'), 'index.html must use #2A2D33 0% baseline');
  assert(html.includes('family=Geist:wght@300;400;500'), 'index.html must load Geist 300/400/500');
  assert(html.includes('min-height: 100svh'), 'hero must fill initial viewport with min-height 100svh');
  assert(html.includes('touch-action: pan-y'), 'chart must set touch-action: pan-y');
  assert(html.includes('aria-pressed'), 'chart toggle buttons must use aria-pressed');
  assert(html.includes('查看数据表'), 'page must include expandable data table');
  assert(html.includes('title="含已到账分红"'), 'since column header must include dividend tooltip');
  assert(html.includes('prefers-reduced-motion'), 'index.html must respect prefers-reduced-motion');
  assert(html.includes('stop-opacity="0.18"'), 'paper line area gradient must start at 18% opacity');

  // Verify data table details is placed above holdings table
  const detailsIdx = html.indexOf('id="chart-data-details"');
  const holdingsTableIdx = html.indexOf('class="holdings-table"');
  assert(detailsIdx > 0 && holdingsTableIdx > detailsIdx, '查看数据表 must appear above 持仓清单');

  {
  // 24. Quote cache merging & missing-quote safe degradation
  const tQ1 = new Date('2026-12-09T10:00:00+08:00');
  const tQ2 = new Date('2026-12-09T10:01:00+08:00');
  const tQ3 = new Date('2026-12-09T10:02:00+08:00');
  const allowedTestCodes = ['600001', '000002', '515080'];
  const qState1 = Lib.applyQuotePollResult(
    { quotes: {}, refreshFailed: false, partialRefreshFailed: false, lastSuccessAt: null },
    {
      '600001': { code: '600001', price: 10.5, prevClose: 10.0, changePct: 0.05, timestamp: '20261209100000' },
      '000002': { code: '000002', price: 20.4, prevClose: 20.0, changePct: 0.02, timestamp: '20261209100000' },
      '515080': { code: '515080', price: 2.02, prevClose: 2.0, changePct: 0.01, timestamp: '20261209100000' },
    },
    allowedTestCodes,
    tQ1,
    true
  );
  assert.strictEqual(qState1.refreshFailed, false);
  assert.strictEqual(qState1.partialRefreshFailed, false);
  assert.strictEqual(qState1.lastSuccessAt.getTime(), tQ1.getTime());
  assert.strictEqual(Object.keys(qState1.quotes).length, 3);

  // Full poll failure retains cached quotes & lastSuccessAt
  const qStateFail = Lib.applyQuotePollResult(qState1, null, allowedTestCodes, tQ2, false);
  assert.strictEqual(qStateFail.refreshFailed, true);
  assert.strictEqual(qStateFail.lastSuccessAt.getTime(), tQ1.getTime());
  approxEqual(qStateFail.quotes['600001'].price, 10.5, 1e-9, 'cached 600001 retained on poll failure');
  approxEqual(qStateFail.quotes['000002'].price, 20.4, 1e-9, 'cached 000002 retained on poll failure');
  const failStatusText = Lib.formatStatusText({
    hasLoadedQuotes: true,
    portfolio: { allFailed: false, quotedCount: 3, totalCount: 3, missingCount: 0, latestTimestamp: '20261209100000' },
    phase: 'trading',
    lastDataUpdatedAt: tQ1,
    lastSuccessAt: qStateFail.lastSuccessAt,
    refreshFailed: qStateFail.refreshFailed,
    partialRefreshFailed: qStateFail.partialRefreshFailed,
    now: tQ2,
  });
  assert(
    failStatusText.includes('刷新失败') && failStatusText.includes('上次成功 10:00'),
    `Status text must indicate refresh failure and last success time, got: ${failStatusText}`
  );

  // Partial poll return updates returned symbol, retains missing symbol from cache, marks partialRefreshFailed
  const qStatePartial = Lib.applyQuotePollResult(
    qState1,
    { '600001': { code: '600001', price: 10.8, prevClose: 10.0, changePct: 0.08, timestamp: '20261209100200' } },
    allowedTestCodes,
    tQ3,
    true
  );
  assert.strictEqual(qStatePartial.refreshFailed, false);
  assert.strictEqual(qStatePartial.partialRefreshFailed, true);
  assert.strictEqual(qStatePartial.lastSuccessAt.getTime(), tQ1.getTime());
  approxEqual(qStatePartial.quotes['600001'].price, 10.8, 1e-9, 'returned symbol updated');
  approxEqual(qStatePartial.quotes['000002'].price, 20.4, 1e-9, 'missing symbol kept from cache');

  // Missing quote for an active holding must NOT substitute cost, must block estimate & drawdown pollution, and fallback to latest_nav
  const partialMissingQuotes = { ...fullTestQuotes };
  delete partialMissingQuotes[PAPER.holdings[0].code];
  const portMissingOne = Lib.computePortfolio(PAPER, partialMissingQuotes);
  assert.strictEqual(portMissingOne.hasMissingQuotes, true);
  assert.strictEqual(portMissingOne.missingCount, 1);
  assert.strictEqual(portMissingOne.allFailed, false);
  assert.strictEqual(portMissingOne.items[0].hasQuote, false);
  assert.strictEqual(portMissingOne.items[0].price, null);
  assert.strictEqual(portMissingOne.items[0].prevClose, null);
  assert.strictEqual(portMissingOne.items[0].marketValue, null);
  assert.strictEqual(portMissingOne.items[0].prevMarketValue, null);
  assert.strictEqual(portMissingOne.totalAsset, null);
  assert.strictEqual(portMissingOne.prevTotalAsset, null);
  assert.strictEqual(portMissingOne.dayChangeTotal, null);
  assert.strictEqual(portMissingOne.dayChangePct, null);
  assert.strictEqual(portMissingOne.sinceChangeTotal, null);
  assert.strictEqual(portMissingOne.sinceChangePct, null);
  assert(portMissingOne.items.every((it) => it.weight === null), 'all weights must be null when any holding lacks quote');
  assert.strictEqual(Lib.canEstimatePortfolio(portMissingOne), false);

  const sinceMissing = Lib.buildSinceSeries(mddPaper, portMissingOne, new Date('2026-12-11T10:30:00+08:00'));
  assert.strictEqual(sinceMissing.points.length, mddPaper.nav.length, 'missing quote must not append 今日估算');
  assert(sinceMissing.points.every((p) => !p.isEstimated), 'no estimated point when quotes incomplete');
  const dailyMissing = Lib.buildDailySeries(mddPaper, portMissingOne, new Date('2026-12-11T10:30:00+08:00'), '1w');
  assert(dailyMissing.points.every((p) => !p.isEstimated), 'daily series must not append estimate when quotes incomplete');
  const ddMissing = Lib.computeDrawdownSummary(mddPaper, portMissingOne, new Date('2026-12-11T10:30:00+08:00'), 'since');
  assert.strictEqual(ddMissing.paperEstimated, false, 'drawdown must not be polluted by cost fallback');
  approxEqual(ddMissing.paper.mdd, -0.15, 1e-9, 'drawdown matches official nav only');

  const fallbackSummary = Lib.resolveLiveSummary(mddPaper, portMissingOne, new Date('2026-12-11T10:30:00+08:00'));
  assert.strictEqual(fallbackSummary.mode, 'fallback_nav');
  approxEqual(fallbackSummary.totalAsset, 1020000, 1e-6, 'fallback totalAsset must use latest_nav.total');
  assert.strictEqual(fallbackSummary.dayChangeTotal, null);
  assert.strictEqual(fallbackSummary.bench.isEstimated, false);
  assert(
    fallbackSummary.note.includes('截至 2026-12-10') && fallbackSummary.note.includes('缺 1 只报价'),
    `fallback note must mention latest_nav date and missing count, got: ${fallbackSummary.note}`
  );

  // 25. Intraday cross-day isolation & completeness gate
  assert.strictEqual(Lib.extractQuoteDate('20261209113012'), '2026-12-09');
  assert.strictEqual(Lib.extractQuoteDate('20261209'), '2026-12-09');
  assert.strictEqual(Lib.extractQuoteDate('2026-12-09'), '2026-12-09');
  assert.strictEqual(Lib.extractQuoteDate('bad'), '');

  const parsedMinPayload = Lib.parseMinutePayload({
    data: {
      sh601919: {
        data: {
          date: '20261209',
          data: ['0930 18.30 100 1830'],
        },
      },
    },
  }, 'sh601919');
  assert.strictEqual(parsedMinPayload.date, '2026-12-09');
  assert.strictEqual(parsedMinPayload.points.length, 1);

  const minCache = Lib.createMinuteCache();
  assert.strictEqual(minCache.set('600001', '2026-12-09', [{ time: '0930', price: 10.2 }]), true);
  assert.strictEqual(minCache.set('000002', '2026-12-09', [{ time: '0930', price: 20.2 }]), true);
  assert.strictEqual(minCache.size(), 2);
  // Advancing to next trading day must prune previous day's entries and reject stale day writes
  assert.strictEqual(minCache.set('600001', '2026-12-10', [{ time: '0930', price: 10.6 }]), true);
  assert.strictEqual(minCache.getActiveDate(), '2026-12-10');
  assert.strictEqual(minCache.size(), 1, 'old trading day minutes must be pruned');
  assert.strictEqual(minCache.get('000002', '2026-12-10').length, 0, 'yesterday minute must not leak into today');
  assert.strictEqual(minCache.set('000002', '2026-12-09', [{ time: '0930', price: 20.2 }]), false, 'stale day write rejected');

  // Cross-day mixed minutes must be rejected by buildIntradaySeries
  const crossDayQuotes = {
    '600001': { code: '600001', price: 10.6, prevClose: 10.5, changePct: 0.0095, timestamp: '20261210093500' },
    '000002': { code: '000002', price: 20.5, prevClose: 20.4, changePct: 0.0049, timestamp: '20261210093500' },
    '515080': { code: '515080', price: 2.03, prevClose: 2.02, changePct: 0.0049, timestamp: '20261210093500' },
  };
  const mixedDayMinutes = {
    '600001': { date: '2026-12-10', points: [{ time: '0930', price: 10.6 }] },
    '000002': { date: '2026-12-09', points: [{ time: '0930', price: 20.2 }] }, // stale day!
    '515080': { date: '2026-12-10', points: [{ time: '0930', price: 2.03 }] },
  };
  const crossDayRes = Lib.buildIntradaySeries(miniPaper, crossDayQuotes, mixedDayMinutes, '2026-12-10');
  assert.strictEqual(crossDayRes.hasPaper, false, 'mixed-day minutes must return hasPaper: false');
  assert.strictEqual(crossDayRes.points.length, 0, 'mixed-day minutes must return empty points');

  // Only 510300 or zero-share ETF having minutes must NOT fabricate 0.00% paper curve
  const only300Res = Lib.buildIntradaySeries(
    miniPaper,
    { '510300': etf300Quote },
    { '510300': etf300Minutes }
  );
  assert.strictEqual(only300Res.hasPaper, false, 'only 510300 minutes must not fabricate paper intraday');
  assert.strictEqual(only300Res.points.length, 0);

  const zeroEtfMiniPaper = {
    ...miniPaper,
    etf: { ...miniPaper.etf, shares: 0 },
  };
  const onlyZeroEtfRes = Lib.buildIntradaySeries(
    zeroEtfMiniPaper,
    { '515080': miniQuotes['515080'] },
    { '515080': miniMinutes['515080'] }
  );
  assert.strictEqual(onlyZeroEtfRes.hasPaper, false, 'only zero-share ETF minutes must not fabricate paper intraday');
  assert.strictEqual(onlyZeroEtfRes.points.length, 0);

  // Missing prevClose on an active holding must fail completeness gate (no cost/first-point fallback)
  const missingPrevCloseRes = Lib.buildIntradaySeries(
    miniPaper,
    { '600001': miniQuotes['600001'], '515080': miniQuotes['515080'] }, // 000002 missing quote/prevClose
    miniMinutes
  );
  assert.strictEqual(missingPrevCloseRes.hasPaper, false, 'missing prevClose on active holding must return hasPaper: false');
  assert.strictEqual(missingPrevCloseRes.points.length, 0);

  // Partial missing minute entry (all active holdings have valid same-day quotes, 1 stock suspended/missing minutes)
  // must degrade gracefully instead of wiping out the entire intraday chart and both benchmarks
  const partialMissingMinRes = Lib.buildIntradaySeries(
    miniPaper,
    crossDayQuotes,
    {
      '600001': { date: '2026-12-10', points: [{ time: '0930', price: 10.6 }, { time: '0931', price: 10.7 }] },
      // 000002 omitted (e.g. suspended or fetch failed) while its same-day quote is valid
      '515080': { date: '2026-12-10', points: [{ time: '0930', price: 2.03 }, { time: '0931', price: 2.04 }] },
    },
    '2026-12-10'
  );
  assert.strictEqual(partialMissingMinRes.hasPaper, true, '1 missing stock minute with valid quotes must keep intraday chart');
  assert.strictEqual(partialMissingMinRes.hasBench, true, 'benchmark curve must stay visible');
  assert.strictEqual(partialMissingMinRes.points.length, 2);
  assert.strictEqual(partialMissingMinRes.missingMinuteCount, 1);
  assert(partialMissingMinRes.notice.includes('缺 1 只分时'), 'partial missing minute must emit notice');

  // All active holdings missing minutes (0 holdings with minutes) must still return hasPaper: false
  const zeroHoldingMinRes = Lib.buildIntradaySeries(miniPaper, crossDayQuotes, {}, '2026-12-10');
  assert.strictEqual(zeroHoldingMinRes.hasPaper, false, '0 active holdings with minutes must return hasPaper: false');
  assert.strictEqual(zeroHoldingMinRes.points.length, 0);

  // 26. Post-close pull confirmation & bounded exponential backoff retry
  const retrySched = Lib.createRefreshScheduler({
    postCloseMaxRetries: 3,
    postCloseRetryBaseMs: 30000,
  });
  retrySched.markInitialLoad(new Date('2026-12-11T14:55:00+08:00'));

  const pc0 = retrySched.tick(new Date('2026-12-11T15:00:10+08:00'));
  assert.strictEqual(pc0.isPostClosePull, true, 'first post-close tick triggers pull');
  // While in-flight, must not trigger duplicate concurrent pull
  const pcInFlight = retrySched.tick(new Date('2026-12-11T15:00:40+08:00'));
  assert.strictEqual(pcInFlight.isPostClosePull, false, 'in-flight post-close pull must not duplicate');
  assert.strictEqual(pcInFlight.fetchQuotes, false);

  // Failure #1 -> 30s backoff
  const f1 = retrySched.completePostClosePull(false, new Date('2026-12-11T15:00:15+08:00'));
  assert.strictEqual(f1.confirmed, false);
  assert.strictEqual(f1.exhausted, false);
  assert.strictEqual(retrySched.tick(new Date('2026-12-11T15:00:40+08:00')).isPostClosePull, false, 'before 30s backoff must wait');
  assert.strictEqual(retrySched.tick(new Date('2026-12-11T15:00:45+08:00')).isPostClosePull, true, 'at 30s backoff retry #1 triggers');

  // Failure #2 -> 60s backoff
  retrySched.completePostClosePull(false, new Date('2026-12-11T15:00:50+08:00'));
  assert.strictEqual(retrySched.tick(new Date('2026-12-11T15:01:49+08:00')).isPostClosePull, false, 'before 60s backoff must wait');
  assert.strictEqual(retrySched.tick(new Date('2026-12-11T15:01:50+08:00')).isPostClosePull, true, 'at 60s backoff retry #2 triggers');

  // Failure #3 -> 120s backoff
  retrySched.completePostClosePull(false, new Date('2026-12-11T15:01:55+08:00'));
  assert.strictEqual(retrySched.tick(new Date('2026-12-11T15:03:54+08:00')).isPostClosePull, false, 'before 120s backoff must wait');
  assert.strictEqual(retrySched.tick(new Date('2026-12-11T15:03:55+08:00')).isPostClosePull, true, 'at 120s backoff retry #3 triggers');

  // Failure #4 -> exhausted for today
  const f4 = retrySched.completePostClosePull(false, new Date('2026-12-11T15:04:00+08:00'));
  assert.strictEqual(f4.exhausted, true, 'exceeding max retries must exhaust for today');
  assert.strictEqual(retrySched.tick(new Date('2026-12-11T16:00:00+08:00')).isPostClosePull, false, 'exhausted scheduler stops retrying today');

  // Next trading day (Monday 2026-12-14) recovers normally
  const nextDayPc = retrySched.tick(new Date('2026-12-14T15:00:10+08:00'));
  assert.strictEqual(nextDayPc.isPostClosePull, true, 'next trading day must recover post-close pull');
  const confirmed = retrySched.completePostClosePull(true, new Date('2026-12-14T15:00:15+08:00'));
  assert.strictEqual(confirmed.confirmed, true);
  assert.strictEqual(retrySched.tick(new Date('2026-12-14T15:10:00+08:00')).isPostClosePull, false, 'confirmed post-close pull must not repeat');

  // isPostCloseQuoteConfirmed validates per-holding closing timestamp (>= 15:00) & completeness
  const portClosing = Lib.computePortfolio(PAPER, makeFullTestQuotes('20261209150000'));
  assert.strictEqual(
    Lib.isPostCloseQuoteConfirmed(portClosing, { refreshFailed: false, partialRefreshFailed: false }, new Date('2026-12-09T15:05:00+08:00')),
    true,
    'complete same-day >= 15:00 quotes confirm post-close'
  );
  assert.strictEqual(
    Lib.isPostCloseQuoteConfirmed(portFull, { refreshFailed: false, partialRefreshFailed: false }, new Date('2026-12-09T15:05:00+08:00')),
    false,
    'morning (10:30) quotes must NOT confirm post-close'
  );
  const mixedCloseQuotes = makeFullTestQuotes('20261209150000');
  mixedCloseQuotes[PAPER.holdings[0].code].timestamp = '20261208150000';
  const portMixedDateClose = Lib.computePortfolio(PAPER, mixedCloseQuotes);
  assert.strictEqual(
    Lib.isPostCloseQuoteConfirmed(portMixedDateClose, { refreshFailed: false, partialRefreshFailed: false }, new Date('2026-12-09T15:05:00+08:00')),
    false,
    'mixed same-day 15:00 and yesterday quote must NOT confirm post-close'
  );
  const preCloseQuotes = makeFullTestQuotes('20261209150000');
  preCloseQuotes[PAPER.holdings[0].code].timestamp = '20261209145900';
  const portPreClose = Lib.computePortfolio(PAPER, preCloseQuotes);
  assert.strictEqual(
    Lib.isPostCloseQuoteConfirmed(portPreClose, { refreshFailed: false, partialRefreshFailed: false }, new Date('2026-12-09T15:05:00+08:00')),
    false,
    'holding with 14:59 quote must NOT confirm post-close'
  );
  assert.strictEqual(
    Lib.isPostCloseQuoteConfirmed(portClosing, { refreshFailed: false, partialRefreshFailed: false }, new Date('2026-12-10T15:05:00+08:00')),
    false,
    'stale previous-day quotes (e.g. holiday) must not confirm post-close'
  );
  assert.strictEqual(
    Lib.isPostCloseQuoteConfirmed(portMissingOne, { refreshFailed: false, partialRefreshFailed: false }, new Date('2026-12-09T15:05:00+08:00')),
    false,
    'missing-quote portfolio must not confirm post-close'
  );

  // onImmediateRefresh shares post-close pull gate (in-flight, backoff, exhausted, confirmed)
  // and must block actual fetchQuotes / fetchMinutes network calls when gated
  const immSched = Lib.createRefreshScheduler({
    postCloseMaxRetries: 2,
    postCloseRetryBaseMs: 30000,
    focusDebounceMs: 0,
  });
  let simQuoteReqs = 0;
  let simMinuteReqs = 0;
  let simReloadReqs = 0;
  function dispatchActions(actions) {
    if (actions.fetchQuotes) simQuoteReqs += 1;
    if (actions.fetchMinutes) simMinuteReqs += 1;
    if (actions.reloadData) simReloadReqs += 1;
    return actions;
  }
  immSched.markInitialLoad(new Date('2026-12-11T14:55:00+08:00'));
  const a0 = dispatchActions(immSched.tick(new Date('2026-12-11T15:00:10+08:00')));
  assert.strictEqual(a0.isPostClosePull, true);
  assert.strictEqual(simQuoteReqs, 1);
  assert.strictEqual(simMinuteReqs, 1);

  // 1) In-flight: focus must NOT fire duplicate quote/minute requests
  const aInFlight = dispatchActions(immSched.onImmediateRefresh(new Date('2026-12-11T15:00:12+08:00')));
  assert.strictEqual(aInFlight.isPostClosePull, false, 'onImmediateRefresh during post-close in-flight must not trigger duplicate post-close pull');
  assert.strictEqual(aInFlight.fetchQuotes, false, 'in-flight gate must block fetchQuotes');
  assert.strictEqual(aInFlight.fetchMinutes, false, 'in-flight gate must block fetchMinutes');
  assert.strictEqual(aInFlight.reloadData, true, 'data.js reload remains allowed on focus');
  assert.strictEqual(simQuoteReqs, 1, 'no 2nd quote request while post-close is in-flight');
  assert.strictEqual(simMinuteReqs, 1, 'no 2nd minute request while post-close is in-flight');

  // 2) Backoff: fail #1 -> next retry at 15:00:45; focus at 15:00:30 must NOT fire requests
  immSched.completePostClosePull(false, new Date('2026-12-11T15:00:15+08:00'));
  const aBackoff = dispatchActions(immSched.onImmediateRefresh(new Date('2026-12-11T15:00:30+08:00')));
  assert.strictEqual(aBackoff.isPostClosePull, false, 'onImmediateRefresh during backoff must not bypass post-close backoff');
  assert.strictEqual(aBackoff.fetchQuotes, false, 'backoff gate must block fetchQuotes');
  assert.strictEqual(aBackoff.fetchMinutes, false, 'backoff gate must block fetchMinutes');
  assert.strictEqual(simQuoteReqs, 1, 'request count unchanged during backoff');

  // Exhaust remaining retries (retry #1 at 15:00:45, retry #2 at 15:01:50)
  assert.strictEqual(dispatchActions(immSched.tick(new Date('2026-12-11T15:00:45+08:00'))).isPostClosePull, true);
  immSched.completePostClosePull(false, new Date('2026-12-11T15:00:50+08:00'));
  assert.strictEqual(dispatchActions(immSched.tick(new Date('2026-12-11T15:01:50+08:00'))).isPostClosePull, true);
  assert.strictEqual(immSched.completePostClosePull(false, new Date('2026-12-11T15:01:55+08:00')).exhausted, true);
  assert.strictEqual(simQuoteReqs, 3);

  // 3) Exhausted: focus must NOT fire requests
  const aExhausted = dispatchActions(immSched.onImmediateRefresh(new Date('2026-12-11T15:05:00+08:00')));
  assert.strictEqual(aExhausted.isPostClosePull, false, 'onImmediateRefresh after retries exhausted must not trigger post-close pull');
  assert.strictEqual(aExhausted.fetchQuotes, false, 'exhausted gate must block fetchQuotes');
  assert.strictEqual(aExhausted.fetchMinutes, false, 'exhausted gate must block fetchMinutes');
  assert.strictEqual(simQuoteReqs, 3, 'request count unchanged after retries exhausted');

  // 4) Confirmed: next trading day confirms post-close, subsequent focus must NOT fire requests
  const aNextDay = dispatchActions(immSched.tick(new Date('2026-12-14T15:00:10+08:00')));
  assert.strictEqual(aNextDay.isPostClosePull, true);
  assert.strictEqual(simQuoteReqs, 4);
  assert.strictEqual(immSched.completePostClosePull(true, new Date('2026-12-14T15:00:12+08:00')).confirmed, true);
  const aConfirmed = dispatchActions(immSched.onImmediateRefresh(new Date('2026-12-14T15:10:00+08:00')));
  assert.strictEqual(aConfirmed.isPostClosePull, false);
  assert.strictEqual(aConfirmed.fetchQuotes, false, 'confirmed post-close gate must block fetchQuotes');
  assert.strictEqual(aConfirmed.fetchMinutes, false, 'confirmed post-close gate must block fetchMinutes');
  assert.strictEqual(simQuoteReqs, 4, 'no extra quote request after post-close confirmed');
  assert(simReloadReqs >= 4, 'data.js reload remains active across focus checks');

  // 27. Full hot reload detection & zero-share ETF separation
  const baseReloadPaper = JSON.parse(JSON.stringify(PAPER));
  assert.strictEqual(Lib.hasPaperChanged(baseReloadPaper, JSON.parse(JSON.stringify(baseReloadPaper))), false);

  const etfSharesChanged = JSON.parse(JSON.stringify(baseReloadPaper));
  etfSharesChanged.etf.shares = 0;
  assert.strictEqual(Lib.hasPaperChanged(baseReloadPaper, etfSharesChanged), true, 'changing PAPER.etf.shares must trigger hot reload');

  const etfCostChanged = JSON.parse(JSON.stringify(baseReloadPaper));
  etfCostChanged.etf.cost = etfCostChanged.etf.cost + 0.01;
  assert.strictEqual(Lib.hasPaperChanged(baseReloadPaper, etfCostChanged), true, 'changing PAPER.etf.cost must trigger hot reload');

  const etfDivChanged = JSON.parse(JSON.stringify(baseReloadPaper));
  etfDivChanged.etf.dividends_cash = (etfDivChanged.etf.dividends_cash || 0) + 100;
  assert.strictEqual(Lib.hasPaperChanged(baseReloadPaper, etfDivChanged), true, 'changing PAPER.etf.dividends_cash must trigger hot reload');

  const topSummaryChanged = JSON.parse(JSON.stringify(baseReloadPaper));
  topSummaryChanged.initial_capital = 1000001;
  assert.strictEqual(Lib.hasPaperChanged(baseReloadPaper, topSummaryChanged), true, 'changing top-level summary field must trigger hot reload');

  // Symbol diff when ETF exits to 0 shares and a new stock is added while an old stock exits
  const rebalancedPaper = JSON.parse(JSON.stringify(baseReloadPaper));
  rebalancedPaper.etf.shares = 0;
  const exitedCode = rebalancedPaper.holdings[0].code;
  rebalancedPaper.holdings.shift();
  rebalancedPaper.holdings.push({ code: '600519', name: '贵州茅台', shares: 100, cost: 1500, initial_shares: 100, dividends_cash: 0 });
  const symDiff = Lib.diffPaperSymbols(baseReloadPaper, rebalancedPaper);
  assert(symDiff.removedTracked.includes(exitedCode), 'exited stock must be in removedTracked');
  assert(!symDiff.removedTracked.includes('515080'), 'zero-share 515080 must stay tracked for benchmark');
  assert(symDiff.removedHoldings.includes('515080'), 'zero-share 515080 must be in removedHoldings');
  assert(symDiff.addedTracked.includes('600519'), 'new stock must be in addedTracked');

  // Zero-share ETF: tracked for benchmark, excluded from portfolio.items, table rows, and ribbon segments
  const zeroEtfTracked = Lib.getTrackedSymbols(etfSharesChanged).map((s) => s.code);
  assert(zeroEtfTracked.includes('515080') && zeroEtfTracked.includes('510300'), 'tracked list must keep 515080 and 510300 when etf.shares === 0');
  const zeroEtfReloadPort = Lib.computePortfolio(etfSharesChanged, fullTestQuotes);
  assert.strictEqual(zeroEtfReloadPort.etfItem, null, 'etfItem must be null when etf.shares === 0');
  assert(!zeroEtfReloadPort.items.some((it) => it.code === '515080'), 'portfolio.items must exclude zero-share ETF');
  assert(zeroEtfReloadPort.benchRedQuote && zeroEtfReloadPort.benchRedQuote.code === '515080', 'benchRedQuote must remain available');
  assert(!Lib.buildHoldingsRows(zeroEtfReloadPort, 'weight', 'desc').some((it) => it.code === '515080'), 'holdings table rows must exclude zero-share ETF');
  assert(!Lib.buildRibbonItems(zeroEtfReloadPort).some((it) => it.code === '515080'), 'ribbon items must exclude zero-share ETF');
  const zeroEtfBenchEst = Lib.computeBenchmarkSummary(oneNavPaper, zeroEtfReloadPort, tradingTime, false);
  assert.strictEqual(zeroEtfBenchEst.isEstimated, true, 'zero-share ETF must still estimate red benchmark intraday via 515080');
  approxEqual(zeroEtfBenchEst.pct, 0.01, 1e-9, 'zero-share ETF red benchmark estimate matches 515080 changePct');

  // 28. Round-2 regressions: async version guard, cross-day stale quote isolation, undated data rejection,
  //     reload minute backfill, official NAV fallback basis, and ribbon no-data gate

  // 28a. Async response guard & timestamp freshness prevent stale request overwriting newer state
  assert.strictEqual(Lib.shouldApplyAsyncResponse({ epoch: 1, seq: 1 }, { epoch: 2, latestAppliedSeq: 0 }), false, 'old epoch rejected after reload');
  assert.strictEqual(Lib.shouldApplyAsyncResponse({ epoch: 2, seq: 1 }, { epoch: 2, latestAppliedSeq: 2 }), false, 'out-of-order older seq rejected');
  assert.strictEqual(Lib.shouldApplyAsyncResponse({ epoch: 2, seq: 2 }, { epoch: 2, latestAppliedSeq: 1 }), true, 'current epoch newer seq accepted');
  const newerQuoteState = Lib.applyQuotePollResult(
    { quotes: {}, refreshFailed: false, partialRefreshFailed: false, lastSuccessAt: null },
    { '000002': { code: '000002', price: 20.1, prevClose: 20.0, changePct: 0.005, timestamp: '20261209100500' } },
    ['000002'],
    new Date('2026-12-09T10:05:00+08:00'),
    true
  );
  const olderOverwriteAttempt = Lib.applyQuotePollResult(
    newerQuoteState,
    { '000002': { code: '000002', price: 19.5, prevClose: 20.0, changePct: -0.025, timestamp: '20261209100000' } },
    ['000002'],
    new Date('2026-12-09T10:05:05+08:00'),
    true
  );
  approxEqual(olderOverwriteAttempt.quotes['000002'].price, 20.1, 1e-9, 'older quote timestamp must not overwrite newer quote');

  // 28b. Cross-day poll failure retains cache for display but blocks yesterday quotes from today's estimate/benchmark
  const crossDayBenchPaper = {
    ...miniPaper,
    nav: [
      { date: '2026-12-08', total: 10000, nav: 1.0, bench_nav: 1.0, excess: 0 },
      { date: '2026-12-09', total: 10500, nav: 1.05, bench_nav: 1.10, excess: -0.045455 },
    ],
  };
  const yesterdayQuotes = {
    '600001': { code: '600001', price: 10.5, prevClose: 10.0, changePct: 0.05, timestamp: '20261209150000' },
    '000002': { code: '000002', price: 20.4, prevClose: 20.0, changePct: 0.02, timestamp: '20261209150000' },
    '515080': { code: '515080', price: 2.2, prevClose: 2.0, changePct: 0.10, timestamp: '20261209150000' },
  };
  const yestPort = Lib.computePortfolio(crossDayBenchPaper, yesterdayQuotes);
  const nextMorning = new Date('2026-12-10T10:30:00+08:00');
  const staleBenchSummary = Lib.computeBenchmarkSummary(crossDayBenchPaper, yestPort, nextMorning, false);
  assert.strictEqual(staleBenchSummary.isEstimated, false, 'yesterday ETF quote must not be re-applied as today benchmark estimate');
  approxEqual(staleBenchSummary.pct, 0.10, 1e-9, 'benchmark stays at official 1.10 (+10%), not 1.21 (+21%)');
  const staleSince = Lib.buildSinceSeries(crossDayBenchPaper, yestPort, nextMorning);
  assert.strictEqual(staleSince.points.length, 2, 'yesterday cached quotes must not append fake 今日估算 on next trading day');
  const staleLiveSummary = Lib.resolveLiveSummary(crossDayBenchPaper, yestPort, nextMorning);
  assert.strictEqual(staleLiveSummary.mode, 'fallback_nav', 'during trading hours, yesterday quotes must fall back to official nav');

  // 28c. Undated quotes/minutes rejected at real API entry, minuteCache, and dated intraday series
  assert.strictEqual(
    Lib.parseQuote(makeQuote('1', '缺时间戳', '600001', '10.50', '10.00', '')),
    null,
    'parseQuote must reject quote without valid timestamp date'
  );
  const strictMinCache = Lib.createMinuteCache();
  assert.strictEqual(strictMinCache.set('600001', '', [{ time: '0930', price: 10.2 }]), false, 'minuteCache must reject empty date');
  assert.strictEqual(strictMinCache.set('600001', 'bad', [{ time: '0930', price: 10.2 }]), false, 'minuteCache must reject invalid date');
  const undatedMinObjRes = Lib.buildIntradaySeries(
    miniPaper,
    crossDayQuotes,
    {
      '600001': { date: '', points: [{ time: '0930', price: 10.6 }] },
      '000002': { date: '2026-12-10', points: [{ time: '0930', price: 20.5 }] },
      '515080': { date: '2026-12-10', points: [{ time: '0930', price: 2.03 }] },
    },
    '2026-12-10'
  );
  assert.strictEqual(undatedMinObjRes.hasPaper, false, 'undated minute object must not produce hasPaper=true');
  const missingTsQuoteRes = Lib.buildIntradaySeries(
    miniPaper,
    {
      '600001': { code: '600001', price: 10.6, prevClose: 10.5, changePct: 0.0095 }, // missing timestamp
      '000002': crossDayQuotes['000002'],
      '515080': crossDayQuotes['515080'],
    },
    {
      '600001': { date: '2026-12-10', points: [{ time: '0930', price: 10.6 }] },
      '000002': { date: '2026-12-10', points: [{ time: '0930', price: 20.5 }] },
      '515080': { date: '2026-12-10', points: [{ time: '0930', price: 2.03 }] },
    },
    '2026-12-10'
  );
  assert.strictEqual(missingTsQuoteRes.hasPaper, false, 'missing quote timestamp in dated intraday must return hasPaper=false');

  // 28d. Trade-date tracking on today chartModel & cross-day state reset wiring
  const datedTodayModel = Lib.renderChartModel(
    'today',
    miniPaper,
    Lib.computePortfolio(miniPaper, crossDayQuotes),
    {
      '600001': { date: '2026-12-10', points: [{ time: '0930', price: 10.6 }] },
      '000002': { date: '2026-12-10', points: [{ time: '0930', price: 20.5 }] },
      '515080': { date: '2026-12-10', points: [{ time: '0930', price: 2.03 }] },
    },
    new Date('2026-12-10T10:00:00+08:00')
  );
  assert.strictEqual(datedTodayModel.tradeDate, '2026-12-10', 'today chartModel must carry tradeDate');
  assert(html.includes('function handleTradeDateAdvanced()'), 'index.html must reset today view interaction on trade date advance');

  // 28e. Hot reload backfill when 515080 moves 0 -> positive shares with quote present but minute missing
  const etfZeroToPosDiff = Lib.diffPaperSymbols(etfSharesChanged, baseReloadPaper);
  assert.strictEqual(etfZeroToPosDiff.addedTracked.length, 0, '515080 was already tracked');
  assert(etfZeroToPosDiff.addedHoldings.includes('515080'), '515080 must be in addedHoldings');
  const minutesWithoutEtf = {};
  for (const h of baseReloadPaper.holdings) {
    minutesWithoutEtf[h.code] = { date: '2026-12-09', points: [{ time: '0930', price: h.cost }] };
  }
  const quotesWith300 = { ...fullTestQuotes, '510300': etf300Quote };
  const backfillPlan = Lib.planReloadBackfill(etfZeroToPosDiff, baseReloadPaper, quotesWith300, minutesWithoutEtf, true);
  assert.strictEqual(backfillPlan.needQuotes, false, 'quotes already exist for all tracked symbols including 515080');
  assert.strictEqual(backfillPlan.needMinutes, true, 'missing minute for newly active 515080 holding must trigger minute backfill');

  // 28f. Official NAV fallback basis consistency & empty nav array with valid latest_nav
  const officialFallbackReal = Lib.resolveLiveSummary(PAPER, portMissingOne, new Date('2026-12-25T10:30:00+08:00'));
  assert.strictEqual(officialFallbackReal.mode, 'fallback_nav');
  const firstNavTotal = Number(PAPER.nav[0].total);
  const lastNavRow = PAPER.nav[PAPER.nav.length - 1];
  approxEqual(
    officialFallbackReal.sinceChangeTotal,
    Number(lastNavRow.total) - firstNavTotal,
    1e-6,
    'fallback sinceChangeTotal must use same official first-day NAV base as sinceChangePct'
  );
  approxEqual(
    officialFallbackReal.sinceChangeTotal / firstNavTotal,
    officialFallbackReal.sinceChangePct,
    1e-3,
    'fallback sinceChangeTotal / baseTotal must match sinceChangePct'
  );
  const latestOnlyPaper = {
    ...PAPER,
    nav: [],
    latest_nav: { date: '2026-12-10', total: 1020000, nav: 1.02, bench_nav: 1.01, bench300_nav: 1.005 },
  };
  const latestOnlySummary = Lib.resolveLiveSummary(latestOnlyPaper, portMissingOne, new Date('2026-12-11T10:30:00+08:00'));
  assert.strictEqual(latestOnlySummary.mode, 'fallback_nav', 'empty nav array with valid latest_nav must fallback_nav, not unavailable');
  approxEqual(latestOnlySummary.totalAsset, 1020000, 1e-6);
  approxEqual(latestOnlySummary.sinceChangeTotal, 20000, 1e-6);
  approxEqual(latestOnlySummary.sinceChangePct, 0.02, 1e-9);

  // 28g. Ribbon must not use cost*shares when quotes are incomplete
  assert.deepStrictEqual(
    [...Lib.buildRibbonItems(portMissingOne)],
    [],
    'buildRibbonItems must return empty array when quotes are incomplete (no cost*shares fallback)'
  );
  assert(html.includes('ribbon-empty'), 'index.html must render explicit no-data state for ribbon when quotes incomplete');

  // 29. Round-3 regressions: out-of-order minute batch commit, non-trading mixed-date quote blocking,
  //     and hot-reload concurrency with in-flight quotes

  // 29a. Out-of-order minute batches: batch 2 returns [0930, 0931] first, batch 1 returns [0930] later;
  //      0931 must NOT be overwritten/lost
  const oooMinCache = Lib.createMinuteCache();
  let oooLatestSeq = 0;
  const commit2 = Lib.commitMinuteBatch(
    oooMinCache,
    [{ code: '600001', date: '2026-12-10', points: [{ time: '0930', price: 10.1 }, { time: '0931', price: 10.2 }] }],
    { epoch: 0, seq: 2 },
    { epoch: 0, latestAppliedSeq: oooLatestSeq },
    ['600001']
  );
  assert.strictEqual(commit2.applied, true, 'newer batch 2 commits');
  oooLatestSeq = commit2.latestAppliedSeq;
  const commit1Late = Lib.commitMinuteBatch(
    oooMinCache,
    [{ code: '600001', date: '2026-12-10', points: [{ time: '0930', price: 10.1 }] }],
    { epoch: 0, seq: 1 },
    { epoch: 0, latestAppliedSeq: oooLatestSeq },
    ['600001']
  );
  assert.strictEqual(commit1Late.applied, false, 'older late batch 1 must be rejected');
  const cachedPts = oooMinCache.get('600001', '2026-12-10');
  assert.strictEqual(cachedPts.length, 2, '0931 point from batch 2 must be preserved');
  assert.strictEqual(cachedPts[1].time, '0931');
  assert(html.includes('Lib.commitMinuteBatch('), 'fetchAllMinutes must commit via Lib.commitMinuteBatch');

  // 29b. Mixed trading-day quotes must be blocked in lunch AND post-close (not just trading)
  const twoStockPaper = {
    inception_date: '2026-12-08',
    initial_capital: 200,
    cash: 0,
    holdings: [
      { code: '600001', name: '甲股', shares: 10, cost: 10, initial_shares: 10, dividends_cash: 0 },
      { code: '000002', name: '乙股', shares: 10, cost: 10, initial_shares: 10, dividends_cash: 0 },
    ],
    etf: { code: '515080', name: '中证红利ETF', shares: 0, cost: 1.5, initial_shares: 0, dividends_cash: 0 },
    nav: [
      { date: '2026-12-09', total: 220, nav: 1.1, bench_nav: 1.02, bench300_nav: 1.01, excess: 0.0784 },
    ],
  };
  const mixedLunchQuotes = {
    '600001': { code: '600001', price: 10.0, prevClose: 10.0, changePct: 0.0, timestamp: '20261210113000' },
    '000002': { code: '000002', price: 12.0, prevClose: 10.0, changePct: 0.2, timestamp: '20261209150000' },
  };
  const mixedCloseQuotes2 = {
    '600001': { code: '600001', price: 10.0, prevClose: 10.0, changePct: 0.0, timestamp: '20261210150000' },
    '000002': { code: '000002', price: 12.0, prevClose: 10.0, changePct: 0.2, timestamp: '20261209150000' },
  };
  const portMixedLunch = Lib.computePortfolio(twoStockPaper, mixedLunchQuotes);
  const portMixedClose2 = Lib.computePortfolio(twoStockPaper, mixedCloseQuotes2);
  assert.strictEqual(Lib.hasMixedPortfolioQuoteDates(portMixedLunch), true, 'detects mixed quote dates during lunch');
  assert.strictEqual(Lib.canEstimatePortfolio(portMixedLunch), false, 'mixed quote dates cannot estimate portfolio');
  assert.strictEqual(Lib.canEstimatePortfolio(portMixedClose2), false, 'mixed quote dates cannot estimate portfolio after close');
  assert.deepStrictEqual([...Lib.buildRibbonItems(portMixedClose2)], [], 'ribbon must not render mixed-date market values');

  const lunchMixedSummary = Lib.resolveLiveSummary(twoStockPaper, portMixedLunch, new Date('2026-12-10T12:00:00+08:00'));
  assert.strictEqual(lunchMixedSummary.mode, 'fallback_nav', 'lunch partial refresh with mixed dates must fallback to official nav');
  assert.strictEqual(lunchMixedSummary.dayChangePct, null, 'mixed-date lunch summary must not show fabricated dayChangePct');
  const closeMixedSummary = Lib.resolveLiveSummary(twoStockPaper, portMixedClose2, new Date('2026-12-10T15:05:00+08:00'));
  assert.strictEqual(closeMixedSummary.mode, 'fallback_nav', 'post-close partial refresh with mixed dates must fallback to official nav');
  assert.strictEqual(closeMixedSummary.dayChangePct, null, 'mixed-date post-close summary must not show fabricated +6.67% dayChangePct');

  // 29c. Hot reload concurrency: NAV-only reload does not change tracked symbols so in-flight today quotes still apply;
  //      tracked-symbol removal that invalidates an in-flight quote request must force quote+minute backfill
  const navOnlyNextPaper = JSON.parse(JSON.stringify(twoStockPaper));
  navOnlyNextPaper.nav.push({ date: '2026-12-09', total: 210, nav: 1.05, bench_nav: 1.02, bench300_nav: 1.01, excess: 0.0294 });
  const navOnlyDiff = Lib.diffPaperSymbols(twoStockPaper, navOnlyNextPaper);
  assert.strictEqual(Lib.hasTrackedSymbolsChanged(navOnlyDiff), false, 'NAV-only reload must not mark tracked symbols changed');
  // Because tracked symbols did not change, paperEpoch stays at 0 and in-flight today quote (epoch 0, seq 2 -> total 220) is applied
  assert.strictEqual(
    Lib.shouldApplyAsyncResponse({ epoch: 0, seq: 2 }, { epoch: 0, latestAppliedSeq: 1 }),
    true,
    'in-flight today quote response applies when NAV-only reload kept epoch unchanged'
  );
  const yestCachedState = Lib.applyQuotePollResult(
    { quotes: {}, refreshFailed: false, partialRefreshFailed: false, lastSuccessAt: null },
    {
      '600001': { code: '600001', price: 10.5, prevClose: 10.0, changePct: 0.05, timestamp: '20261209150000' },
      '000002': { code: '000002', price: 10.5, prevClose: 10.0, changePct: 0.05, timestamp: '20261209150000' },
    },
    ['600001', '000002', '515080', '510300'],
    new Date('2026-12-09T15:05:00+08:00'),
    true
  );
  const todayArrivedState = Lib.applyQuotePollResult(
    yestCachedState,
    {
      '600001': { code: '600001', price: 11.0, prevClose: 10.5, changePct: 0.0476, timestamp: '20261210113000' },
      '000002': { code: '000002', price: 11.0, prevClose: 10.5, changePct: 0.0476, timestamp: '20261210113000' },
    },
    ['600001', '000002', '515080', '510300'],
    new Date('2026-12-10T12:00:00+08:00'),
    true
  );
  const portAfterNavReload = Lib.computePortfolio(navOnlyNextPaper, todayArrivedState.quotes);
  approxEqual(portAfterNavReload.totalAsset, 220, 1e-6, 'totalAsset must reach 220 (not stall at yesterday 210)');

  // When a holding is removed (trackedChanged=true) while a quote request was in flight, backfill MUST re-fetch quotes & minutes
  const removedHoldingPaper = JSON.parse(JSON.stringify(twoStockPaper));
  removedHoldingPaper.holdings = [removedHoldingPaper.holdings[0]];
  const removedDiff = Lib.diffPaperSymbols(twoStockPaper, removedHoldingPaper);
  assert.strictEqual(Lib.hasTrackedSymbolsChanged(removedDiff), true, 'removing a tracked holding changes tracked symbols');
  const backfillAfterInvalidation = Lib.planReloadBackfill(
    removedDiff,
    removedHoldingPaper,
    yestCachedState.quotes,
    { '600001': { date: '2026-12-09', points: [{ time: '0930', price: 10.5 }] } },
    true,
    { invalidatedInFlightQuotes: true, invalidatedInFlightMinutes: false }
  );
  assert.strictEqual(backfillAfterInvalidation.needQuotes, true, 'invalidating in-flight quote request must force quote backfill');
  assert.strictEqual(backfillAfterInvalidation.needMinutes, true, 'quote backfill also triggers minute backfill');
  }

  // 29. parseQuoteDate & computePortfolio quoteDate metadata (including 510300 timestamp)
  assert.strictEqual(Lib.parseQuoteDate('20261231150000'), '2026-12-31');
  assert.strictEqual(Lib.parseQuoteDate('20270104103005'), '2027-01-04');
  assert.strictEqual(Lib.parseQuoteDate('00000000000000'), null);
  assert.strictEqual(Lib.parseQuoteDate('20260230150000'), null);
  assert.strictEqual(Lib.parseQuoteDate('20261301150000'), null);
  assert.strictEqual(Lib.parseQuoteDate('bad'), null);
  assert.strictEqual(Lib.parseQuoteDate(''), null);
  assert.strictEqual(Lib.parseQuoteDate(null), null);
  assert.strictEqual(qSh.quoteDate, '2026-12-09');

  const quotesWithLater300 = buildCompleteQuotes(PAPER, '20270104103000', {
    etf300Pct: 0.008,
    etf300Timestamp: '20270104103015',
  });
  const portWith300 = Lib.computePortfolio(PAPER, quotesWithLater300);
  const expectedActiveCount = Lib.getActiveHoldings(PAPER).length;
  assert.strictEqual(portWith300.quotedCount, expectedActiveCount, 'quotedCount remains active portfolio holdings + 515080');
  assert.strictEqual(portWith300.totalCount, expectedActiveCount);
  assert.strictEqual(portWith300.latestTimestamp, '20270104103015', '510300 timestamp contributes to latestTimestamp');
  assert.strictEqual(portWith300.latestQuoteDate, '2027-01-04');
  assert.strictEqual(portWith300.portfolioQuoteDate, '2027-01-04');
  assert.strictEqual(portWith300.isValuationComplete, true);
  assert.strictEqual(portWith300.bench300Quote.quoteDate, '2027-01-04');

  const mixedQuotes = buildCompleteQuotes(PAPER, '20270104103000');
  mixedQuotes[PAPER.holdings[0].code].timestamp = '20261231150000';
  const portMixed = Lib.computePortfolio(PAPER, mixedQuotes);
  assert.strictEqual(portMixed.isValuationComplete, false, 'mismatched quoteDate across holdings must not be complete');
  assert.strictEqual(portMixed.portfolioQuoteDate, null);

  // 25. Weekday holiday stale quote: no false trading status, no pulse halo, no double-compounding, scheduler throttles
  const holidayPaper = {
    ...PAPER,
    inception_date: '2026-12-08',
    nav: [
      { date: '2026-12-08', total: 1000000, nav: 1.0, bench_nav: 1.0, bench300_nav: 1.0, excess: 0 },
      { date: '2026-12-30', total: 1020000, nav: 1.02, bench_nav: 1.01, bench300_nav: 1.015, excess: 0.01 },
      { date: '2026-12-31', total: 1030000, nav: 1.03, bench_nav: 1.02, bench300_nav: 1.025, excess: 0.01 },
    ],
  };
  const holidayPort = Lib.computePortfolio(
    holidayPaper,
    buildCompleteQuotes(holidayPaper, '20261231150000', { stockPct: 0.02, etfPct: 0.02, etf300Pct: 0.015 })
  );
  const holiday1030 = new Date('2027-01-01T10:30:00+08:00');
  const holiday1200 = new Date('2027-01-01T12:00:00+08:00');
  const holidayQuoteCtx = { hasLoadedQuotes: true, latestQuoteDate: holidayPort.latestQuoteDate };

  assert.strictEqual(Lib.getMarketPhase(holiday1030, holidayQuoteCtx), 'closed', 'holiday 10:30 must resolve to closed');
  assert.strictEqual(Lib.getMarketPhase(holiday1200, holidayQuoteCtx), 'closed', 'holiday 12:00 must resolve to closed');
  assert.strictEqual(Lib.isTradingTime(holiday1030, holidayQuoteCtx), false, 'holiday 10:30 is not trading');
  assert.strictEqual(Lib.getDefaultChartMode(holiday1030, holidayQuoteCtx), 'since', 'holiday defaults to since');
  assert.strictEqual(Lib.getDefaultChartMode(holiday1200, holidayQuoteCtx), 'since', 'holiday lunch defaults to since');

  for (const hTime of [holiday1030, holiday1200]) {
    const bMain = Lib.computeBenchmarkSummary(holidayPaper, holidayPort, hTime, false);
    const b300 = Lib.computeBenchmarkSummary(holidayPaper, holidayPort, hTime, true);
    assert.strictEqual(bMain.isEstimated, false, 'holiday must not re-estimate main benchmark');
    assert.strictEqual(b300.isEstimated, false, 'holiday must not re-estimate CSI 300 benchmark');
    approxEqual(bMain.pct, 0.02, 1e-9, 'holiday main benchmark keeps 2026-12-31 official NAV');
    approxEqual(b300.pct, 0.025, 1e-9, 'holiday CSI 300 keeps 2026-12-31 official NAV');

    const hSince = Lib.buildSinceSeries(holidayPaper, holidayPort, hTime);
    const h1w = Lib.buildDailySeries(holidayPaper, holidayPort, hTime, '1w');
    assert.strictEqual(hSince.points.length, 3, 'holiday since series must not append fake estimate point');
    assert(hSince.points.every((p) => !p.isEstimated));
    assert(h1w.points.every((p) => !p.isEstimated));

    const hChart = Lib.renderChartModel('since', holidayPaper, holidayPort, {}, hTime);
    assert(!hChart.svgHtml.includes('chart-pulse-halo'), 'holiday chart must not render pulse halo');
  }

  const holidayStatus = Lib.formatStatusText({
    now: holiday1030,
    hasLoadedQuotes: true,
    portfolio: holidayPort,
    paper: holidayPaper,
  });
  assert(holidayStatus.startsWith('休市'), `holiday status must start with 休市, got: ${holidayStatus}`);
  assert(holidayStatus.includes('行情截至 12-31 15:00') && holidayStatus.includes('净值截至 2026-12-31'));

  // Scheduler throttling on holiday stale quote + low-frequency probe + focus refresh + CDN recovery
  const holidaySched = Lib.createRefreshScheduler({
    quoteIntervalMs: 30000,
    minuteIntervalMs: 120000,
    staleProbeIntervalMs: 600000,
    dataOpenIntervalMs: 600000,
    dataClosedIntervalMs: 1800000,
    focusDebounceMs: 2000,
  });
  holidaySched.markInitialLoad(new Date('2027-01-01T09:30:00+08:00'));
  const repHoliday = holidaySched.reportQuoteDate('2026-12-31', new Date('2027-01-01T09:30:01+08:00'));
  assert.strictEqual(repHoliday.phase, 'closed');
  assert.strictEqual(repHoliday.isStale, true);

  const hTick30s = holidaySched.tick(new Date('2027-01-01T09:30:31+08:00'));
  assert.strictEqual(hTick30s.phase, 'closed');
  assert.strictEqual(hTick30s.trading, false);
  assert.strictEqual(hTick30s.fetchQuotes, false, 'holiday must stop 30s quote polling');
  assert.strictEqual(hTick30s.fetchMinutes, false, 'holiday must stop minute polling');

  const hTick2m = holidaySched.tick(new Date('2027-01-01T09:32:01+08:00'));
  assert.strictEqual(hTick2m.fetchQuotes, false);
  assert.strictEqual(hTick2m.fetchMinutes, false, 'holiday must stop 120s minute polling');

  const hTick10m = holidaySched.tick(new Date('2027-01-01T09:40:01+08:00'));
  assert.strictEqual(hTick10m.fetchQuotes, true, 'holiday keeps 10-min low-frequency quote probe');
  assert.strictEqual(hTick10m.isStaleProbe, true);
  assert.strictEqual(hTick10m.fetchMinutes, false);

  const hFocus = holidaySched.onImmediateRefresh(new Date('2027-01-01T09:42:00+08:00'));
  assert.strictEqual(hFocus.throttled, false);
  assert.strictEqual(hFocus.fetchQuotes, true, 'holiday retains immediate focus refresh');
  assert.strictEqual(hFocus.fetchMinutes, true);
  assert.strictEqual(hFocus.reloadData, true);

  // Recovery when 09:30 CDN cache briefly returns previous trading date, then fresh date arrives
  const cdnSched = Lib.createRefreshScheduler({ staleProbeIntervalMs: 600000 });
  cdnSched.markInitialLoad(new Date('2027-01-04T09:30:00+08:00'));
  cdnSched.reportQuoteDate('2026-12-31', new Date('2027-01-04T09:30:01+08:00'));
  const cdnStaleTick = cdnSched.tick(new Date('2027-01-04T09:30:31+08:00'));
  assert.strictEqual(cdnStaleTick.fetchQuotes, false);
  const repFresh = cdnSched.reportQuoteDate('2027-01-04', new Date('2027-01-04T09:40:01+08:00'));
  assert.strictEqual(repFresh.phase, 'trading');
  assert.strictEqual(repFresh.isStale, false);
  assert.strictEqual(repFresh.needsMinuteCatchup, true);
  const cdnRecoveredTick = cdnSched.tick(new Date('2027-01-04T09:40:31+08:00'));
  assert.strictEqual(cdnRecoveredTick.phase, 'trading');
  assert.strictEqual(cdnRecoveredTick.fetchQuotes, true);
  assert.strictEqual(cdnRecoveredTick.fetchMinutes, true);

  // 26. Lunch (12:00) and post-close (16:00) same-day estimation alignment across holiday first day (2026-12-31 -> 2027-01-04)
  assert.strictEqual(Lib.isAdjacentTradingDate('2026-12-08', '2026-12-09'), true, 'consecutive weekdays');
  assert.strictEqual(Lib.isAdjacentTradingDate('2026-12-11', '2026-12-14'), true, 'Fri to Mon across weekend');
  assert.strictEqual(Lib.isAdjacentTradingDate('2026-12-31', '2027-01-04'), true, 'Thu 12-31 to Mon 01-04 across New Year');
  assert.strictEqual(Lib.isAdjacentTradingDate('2026-12-31', '2026-12-31'), false, 'same date is not adjacent');

  const reopenPortTrading = Lib.computePortfolio(
    holidayPaper,
    buildCompleteQuotes(holidayPaper, '20270104103000', { stockPct: 0.015, etfPct: 0.012, etf300Pct: 0.008 })
  );
  const reopenPortLunch = Lib.computePortfolio(
    holidayPaper,
    buildCompleteQuotes(holidayPaper, '20270104113000', { stockPct: 0.015, etfPct: 0.012, etf300Pct: 0.008 })
  );
  const reopenPortClose = Lib.computePortfolio(
    holidayPaper,
    buildCompleteQuotes(holidayPaper, '20270104150000', { stockPct: 0.015, etfPct: 0.012, etf300Pct: 0.008 })
  );

  for (const [label, refTime, port, expectedEstLabel, expectPulse] of [
    ['trading 10:30', new Date('2027-01-04T10:30:00+08:00'), reopenPortTrading, '今日估算', true],
    ['lunch 12:00', new Date('2027-01-04T12:00:00+08:00'), reopenPortLunch, '今日估算', false],
    ['post-close 16:00', new Date('2027-01-04T16:00:00+08:00'), reopenPortClose, '收盘估算', false],
  ]) {
    const s = Lib.buildSinceSeries(holidayPaper, port, refTime);
    assert.strictEqual(s.points.length, 4, `${label} must keep same-day estimate point`);
    const estPt = s.points[3];
    assert.strictEqual(estPt.date, '2027-01-04', `${label} estimate date must be quoteDate`);
    assert.strictEqual(estPt.label, expectedEstLabel, `${label} estimate label`);
    assert.strictEqual(estPt.isEstimated, true);
    approxEqual(estPt.benchNav, 1.02 * 1.012, 1e-9, `${label} main benchmark estimate`);
    approxEqual(estPt.bench300Nav, 1.025 * 1.008, 1e-9, `${label} CSI 300 benchmark estimate`);

    const sumMain = Lib.computeBenchmarkSummary(holidayPaper, port, refTime, false);
    const sum300 = Lib.computeBenchmarkSummary(holidayPaper, port, refTime, true);
    assert.strictEqual(sumMain.isEstimated, true, `${label} main benchmark summary estimated`);
    assert.strictEqual(sum300.isEstimated, true, `${label} CSI 300 summary estimated`);

    const model = Lib.renderChartModel('since', holidayPaper, port, {}, refTime);
    assert(model.svgHtml.includes(expectedEstLabel), `${label} X-axis must render ${expectedEstLabel}`);
    assert.strictEqual(model.svgHtml.includes('chart-pulse-halo'), expectPulse, `${label} pulse halo state`);
  }

  // Once 2027-01-04 official NAV is booked, estimate point collapses automatically
  const bookedPaper = {
    ...holidayPaper,
    nav: [
      ...holidayPaper.nav,
      { date: '2027-01-04', total: 1045000, nav: 1.045, bench_nav: 1.03224, bench300_nav: 1.0332, excess: 0.012 },
    ],
  };
  const afterBookSince = Lib.buildSinceSeries(bookedPaper, reopenPortClose, new Date('2027-01-04T17:30:00+08:00'));
  assert.strictEqual(afterBookSince.points.length, 4);
  assert(afterBookSince.points.every((p) => !p.isEstimated), 'booked NAV must drop estimate point');
  assert.strictEqual(Lib.computeBenchmarkSummary(bookedPaper, reopenPortClose, new Date('2027-01-04T17:30:00+08:00'), false).isEstimated, false);
  assert.strictEqual(Lib.computeBenchmarkSummary(bookedPaper, reopenPortClose, new Date('2027-01-04T17:30:00+08:00'), true).isEstimated, false);

  // 27. Independent 515080 / 510300 validation, multi-day stale NAV circuit breaker, status text & reloadDataJs
  // 27a. 510300 missing timestamp or stale date does not splice CSI 300 estimate and does not affect 515080
  const port300MissingTs = Lib.computePortfolio(
    holidayPaper,
    buildCompleteQuotes(holidayPaper, '20270104103000', { etfPct: 0.012, etf300Pct: 0.008, etf300Timestamp: '' })
  );
  const port300StaleDate = Lib.computePortfolio(
    holidayPaper,
    buildCompleteQuotes(holidayPaper, '20270104103000', { etfPct: 0.012, etf300Pct: 0.008, etf300Timestamp: '20261231150000' })
  );
  for (const pCase of [port300MissingTs, port300StaleDate]) {
    const tRef = new Date('2027-01-04T10:30:00+08:00');
    assert.strictEqual(Lib.computeBenchmarkSummary(holidayPaper, pCase, tRef, false).isEstimated, true, '515080 remains estimated');
    assert.strictEqual(Lib.computeBenchmarkSummary(holidayPaper, pCase, tRef, true).isEstimated, false, '510300 must not be estimated');
    const sCase = Lib.buildSinceSeries(holidayPaper, pCase, tRef);
    assert.strictEqual(sCase.points.length, 4);
    assert(Number.isFinite(sCase.points[3].benchNav), '515080 estimate present in series');
    assert.strictEqual(sCase.points[3].bench300Nav, null, '510300 estimate omitted in series');
  }

  // 27b. Multi-day stale NAV (>= 2 trading days behind: 2026-12-21 vs 2026-12-24)
  assert.strictEqual(Lib.isAdjacentTradingDate('2026-12-21', '2026-12-24'), false);
  assert.strictEqual(Lib.isNavStaleMultiDay('2026-12-21', '2026-12-24'), true);
  const staleNavPaper = {
    ...PAPER,
    inception_date: '2026-12-08',
    nav: [
      { date: '2026-12-08', total: 1000000, nav: 1.0, bench_nav: 1.0, bench300_nav: 1.0, excess: 0 },
      { date: '2026-12-21', total: 1050000, nav: 1.05, bench_nav: 1.03, bench300_nav: 1.02, excess: 0.02 },
    ],
  };
  const staleNavPort = Lib.computePortfolio(
    staleNavPaper,
    buildCompleteQuotes(staleNavPaper, '20261224103000', { stockPct: 0.01, etfPct: 0.015, etf300Pct: 0.01 })
  );
  const staleNavNow = new Date('2026-12-24T10:30:00+08:00');
  assert.strictEqual(Lib.computeBenchmarkSummary(staleNavPaper, staleNavPort, staleNavNow, false).isEstimated, false);
  assert.strictEqual(Lib.computeBenchmarkSummary(staleNavPaper, staleNavPort, staleNavNow, true).isEstimated, false);
  const staleSince = Lib.buildSinceSeries(staleNavPaper, staleNavPort, staleNavNow);
  assert.strictEqual(staleSince.points.length, 2, 'multi-day stale NAV must not append cross-day estimate');
  const staleStatus = Lib.formatStatusText({
    now: staleNavNow,
    hasLoadedQuotes: true,
    portfolio: staleNavPort,
    paper: staleNavPaper,
  });
  assert(staleStatus.includes('行情截至 12-24 10:30'), `status must show quote time, got: ${staleStatus}`);
  assert(staleStatus.includes('净值截至 2026-12-21'), `status must show official NAV date, got: ${staleStatus}`);

  // 27c. reloadDataJs unchanged (changed === false) does not overwrite status timestamp or mask stale NAV
  let unchangedReloadApplied = 0;
  let staleGlobalPaper = JSON.parse(JSON.stringify(staleNavPaper));
  const staleReloadCtrl = Lib.createDataReloadController({
    initialPaper: staleGlobalPaper,
    loadScript: () => {
      staleGlobalPaper = JSON.parse(JSON.stringify(staleNavPaper));
      return Promise.resolve();
    },
    getGlobalPaper: () => staleGlobalPaper,
    setGlobalPaper: (v) => { staleGlobalPaper = v; },
    onReloadApplied: () => { unchangedReloadApplied += 1; },
  });
  const staleReloadRes = await staleReloadCtrl.reload(new Date('2026-12-24T10:40:00+08:00'));
  assert.strictEqual(staleReloadRes.ok, true);
  assert.strictEqual(staleReloadRes.changed, false);
  assert.strictEqual(unchangedReloadApplied, 0);
  const statusAfterNoChange = Lib.formatStatusText({
    now: new Date('2026-12-24T10:40:00+08:00'),
    hasLoadedQuotes: true,
    portfolio: staleNavPort,
    paper: staleReloadCtrl.getPaper(),
  });
  assert(statusAfterNoChange.includes('净值截至 2026-12-21'), 'unchanged reload must not mask stale NAV date');
  const reloadFnIdx = html.indexOf('function reloadDataJs(');
  const reloadFnEnd = html.indexOf('function fetchSingleMinute(', reloadFnIdx);
  const reloadFnBody = html.slice(reloadFnIdx, reloadFnEnd);
  assert(
    !reloadFnBody.includes('lastDataUpdatedAt') && !reloadFnBody.includes('renderStatus'),
    'reloadDataJs must not overwrite lastDataUpdatedAt or refresh status when data.js is unchanged'
  );

  // 28. Round-2 regression tests: pre-open stale quote -> 09:30 open, transient stale cache -> 15:00 post-close pull,
  //     minute catchup deduplication, pre-open 09:25 quote exclusion, and future quoteDate resilience
  // 28a. Pre-open stale quote at 09:29 must NOT suppress 09:30 open fetch
  const preOpenNormalSched = Lib.createRefreshScheduler({
    quoteIntervalMs: 30000,
    minuteIntervalMs: 120000,
    staleProbeIntervalMs: 600000,
  });
  preOpenNormalSched.markInitialLoad(new Date('2027-01-04T09:29:00+08:00'));
  const repPreOpen = preOpenNormalSched.reportQuoteDate('2026-12-31', new Date('2027-01-04T09:29:01+08:00'));
  assert.strictEqual(repPreOpen.phase, 'pre_open');
  assert.strictEqual(repPreOpen.isStale, false);
  const tickAtOpen = preOpenNormalSched.tick(new Date('2027-01-04T09:30:00+08:00'));
  assert.strictEqual(tickAtOpen.phase, 'trading', '09:30 open must not be suppressed by 09:29 pre-open stale quote');
  assert.strictEqual(tickAtOpen.trading, true);
  assert.strictEqual(tickAtOpen.fetchQuotes, true, '09:30 open must actively fetch quotes');
  assert.strictEqual(tickAtOpen.fetchMinutes, true, '09:30 open must actively fetch minutes');
  const repOpenFresh = preOpenNormalSched.reportQuoteDate('2027-01-04', new Date('2027-01-04T09:30:01+08:00'));
  assert.strictEqual(repOpenFresh.phase, 'trading');
  assert.strictEqual(repOpenFresh.isStale, false);
  const tickAfterOpen = preOpenNormalSched.tick(new Date('2027-01-04T09:30:31+08:00'));
  assert.strictEqual(tickAfterOpen.fetchQuotes, true);
  assert.strictEqual(tickAfterOpen.fetchMinutes, false);

  // Holiday pre-open 09:29 -> 09:30 probes once, then throttles after 09:30 confirms stale quote
  const preOpenHolidaySched = Lib.createRefreshScheduler({ staleProbeIntervalMs: 600000 });
  preOpenHolidaySched.markInitialLoad(new Date('2027-01-01T09:29:00+08:00'));
  preOpenHolidaySched.reportQuoteDate('2026-12-31', new Date('2027-01-01T09:29:01+08:00'));
  const holidayOpenTick = preOpenHolidaySched.tick(new Date('2027-01-01T09:30:00+08:00'));
  assert.strictEqual(holidayOpenTick.fetchQuotes, true, 'holiday 09:30 probes once on session entry');
  const repHolidayOpen = preOpenHolidaySched.reportQuoteDate('2026-12-31', new Date('2027-01-01T09:30:01+08:00'));
  assert.strictEqual(repHolidayOpen.phase, 'closed');
  assert.strictEqual(repHolidayOpen.isStale, true);
  const holidayPostProbeTick = preOpenHolidaySched.tick(new Date('2027-01-01T09:30:31+08:00'));
  assert.strictEqual(holidayPostProbeTick.fetchQuotes, false, 'holiday throttles after in-session stale confirmation');

  // 28b. Transient stale cache at 14:59:31 after seeing today quote at 14:57 must NOT block 15:00:30 post-close pull
  const postCloseSched = Lib.createRefreshScheduler({
    quoteIntervalMs: 30000,
    minuteIntervalMs: 120000,
    staleProbeIntervalMs: 600000,
  });
  postCloseSched.markInitialLoad(new Date('2027-01-04T14:56:30+08:00'));
  postCloseSched.reportQuoteDate('2027-01-04', new Date('2027-01-04T14:57:00+08:00'));
  postCloseSched.reportQuoteDate('2026-12-31', new Date('2027-01-04T14:59:31+08:00'));
  const postCloseTick = postCloseSched.tick(new Date('2027-01-04T15:00:30+08:00'));
  assert.strictEqual(postCloseTick.isPostClosePull, true, 'confirmed trading day must still run post-close pull after transient stale cache');
  assert.strictEqual(postCloseTick.fetchQuotes, true);
  assert.strictEqual(postCloseTick.fetchMinutes, true);
  const postCloseTick2 = postCloseSched.tick(new Date('2027-01-04T15:01:00+08:00'));
  assert.strictEqual(postCloseTick2.isPostClosePull, false);
  assert.strictEqual(postCloseTick2.fetchQuotes, false);
  // True holiday (never saw today quote) still skips post-close pull
  const holidayPostClose = preOpenHolidaySched.tick(new Date('2027-01-01T15:00:30+08:00'));
  assert.strictEqual(holidayPostClose.isPostClosePull, false);
  assert.strictEqual(holidayPostClose.fetchQuotes, false);

  // 28c. Minute catchup deduplication on recovery (focus refresh + next tick) and single-flight guards
  const focusRecSched = Lib.createRefreshScheduler({
    quoteIntervalMs: 30000,
    minuteIntervalMs: 120000,
    staleProbeIntervalMs: 600000,
    focusDebounceMs: 2000,
  });
  focusRecSched.markInitialLoad(new Date('2027-01-04T09:30:00+08:00'));
  focusRecSched.reportQuoteDate('2026-12-31', new Date('2027-01-04T09:30:01+08:00'));
  const focusActions = focusRecSched.onImmediateRefresh(new Date('2027-01-04T09:35:00+08:00'));
  assert.strictEqual(focusActions.fetchQuotes, true);
  assert.strictEqual(focusActions.fetchMinutes, true);
  const focusRep = focusRecSched.reportQuoteDate('2027-01-04', new Date('2027-01-04T09:35:01+08:00'));
  assert.strictEqual(focusRep.needsMinuteCatchup, true);
  assert.strictEqual(focusRecSched.consumeMinuteCatchup(new Date('2027-01-04T09:35:01+08:00')), true);
  assert.strictEqual(focusRecSched.consumeMinuteCatchup(new Date('2027-01-04T09:35:01+08:00')), false);
  const nextTickAfterFocus = focusRecSched.tick(new Date('2027-01-04T09:35:31+08:00'));
  assert.strictEqual(nextTickAfterFocus.phase, 'trading');
  assert.strictEqual(nextTickAfterFocus.fetchQuotes, true);
  assert.strictEqual(nextTickAfterFocus.fetchMinutes, false, 'consumed catchup must not trigger duplicate minute fetch on next tick');

  const fetchQuotesStart = html.indexOf('function runFetchQuotesOnce(');
  const fetchQuotesEnd = html.indexOf('var dataReloadController =', fetchQuotesStart);
  const fetchQuotesBody = html.slice(fetchQuotesStart, fetchQuotesEnd);
  assert(!fetchQuotesBody.includes('fetchAllMinutes('), 'fetchQuotes must not directly invoke fetchAllMinutes');
  assert(fetchQuotesBody.includes('quotesRunner') && fetchQuotesBody.includes('createPhaseAwareRunner'), 'fetchQuotes must use phase-aware single-flight runner');
  assert(fetchQuotesBody.includes('requestStartedAt'), 'fetchQuotes must pass requestStartedAt to reportQuoteDate');
  const fetchMinStart = html.indexOf('function runFetchAllMinutesOnce(');
  const fetchMinEnd = html.indexOf('function computeCurrentPortfolio()', fetchMinStart);
  const fetchMinBody = html.slice(fetchMinStart, fetchMinEnd);
  assert(fetchMinBody.includes('minutesRunner') && fetchMinBody.includes('createPhaseAwareRunner'), 'fetchAllMinutes must use phase-aware single-flight runner');

  // 28d. Pre-open same-day 09:25 quote must NOT be labeled 收盘估算 or enter estimated state; cross-day unbooked close stays
  const preOpenSameDayTime = new Date('2027-01-04T09:26:00+08:00');
  const preOpenSameDayPort = Lib.computePortfolio(
    holidayPaper,
    buildCompleteQuotes(holidayPaper, '20270104092500', { stockPct: 0.01, etfPct: 0.01, etf300Pct: 0.01 }),
    preOpenSameDayTime
  );
  const preOpenStatus = Lib.formatStatusText({
    now: preOpenSameDayTime,
    hasLoadedQuotes: true,
    portfolio: preOpenSameDayPort,
    paper: holidayPaper,
  });
  assert(preOpenStatus.startsWith('未开盘'), `pre-open status must start with 未开盘, got: ${preOpenStatus}`);
  assert.strictEqual(Lib.computeBenchmarkSummary(holidayPaper, preOpenSameDayPort, preOpenSameDayTime, false).isEstimated, false, 'pre-open same-day quote must not estimate main benchmark');
  assert.strictEqual(Lib.computeBenchmarkSummary(holidayPaper, preOpenSameDayPort, preOpenSameDayTime, true).isEstimated, false, 'pre-open same-day quote must not estimate CSI 300');
  const preOpenSince = Lib.buildSinceSeries(holidayPaper, preOpenSameDayPort, preOpenSameDayTime);
  assert.strictEqual(preOpenSince.points.length, 3, 'pre-open same-day quote must not append 收盘估算 point');
  assert(preOpenSince.points.every((p) => !p.isEstimated));
  const preOpenMdd = Lib.computeDrawdownSummary(holidayPaper, preOpenSameDayPort, preOpenSameDayTime, 'since');
  assert.strictEqual(preOpenMdd.paperEstimated, false);
  assert.strictEqual(preOpenMdd.benchEstimated, false);

  const crossDayPreOpenTime = new Date('2027-01-05T09:10:00+08:00');
  const crossDaySince = Lib.buildSinceSeries(holidayPaper, reopenPortClose, crossDayPreOpenTime);
  assert.strictEqual(crossDaySince.points.length, 4, 'cross-day unbooked close estimate must be preserved during next-day pre-open');
  assert.strictEqual(crossDaySince.points[3].date, '2027-01-04');
  assert.strictEqual(crossDaySince.points[3].label, '2027-01-04 收盘估算');
  assert.strictEqual(crossDaySince.points[3].isEstimated, true);
  assert.strictEqual(Lib.computeBenchmarkSummary(holidayPaper, reopenPortClose, crossDayPreOpenTime, false).isEstimated, true);

  // 28e. Future quoteDate on single symbol (510300 = 2026-12-28 on 2026-12-25) must NOT lock out scheduler
  const dec25Time = new Date('2026-12-25T10:30:00+08:00');
  const future300Quotes = buildCompleteQuotes(holidayPaper, '20261225103000', {
    stockPct: 0.005,
    etfPct: 0.004,
    etf300Pct: 0.006,
    etf300Timestamp: '20261228103000',
  });
  const portFutureWithNow = Lib.computePortfolio(holidayPaper, future300Quotes, dec25Time);
  assert.strictEqual(portFutureWithNow.latestQuoteDate, '2026-12-25', 'computePortfolio with now must ignore future 510300 date');
  assert.strictEqual(portFutureWithNow.latestTimestamp, '20261225103000');
  const portFutureNoNow = Lib.computePortfolio(holidayPaper, future300Quotes);
  assert.strictEqual(Lib.getMarketPhase(dec25Time, portFutureNoNow), 'trading', 'getMarketPhase must ignore future quoteDate when valid today date exists');
  const futureStatus = Lib.formatStatusText({
    now: dec25Time,
    hasLoadedQuotes: true,
    portfolio: portFutureNoNow,
    paper: holidayPaper,
  });
  assert(futureStatus.startsWith('交易中'), `status with single future symbol must remain 交易中, got: ${futureStatus}`);

  const futureSched = Lib.createRefreshScheduler({ quoteIntervalMs: 30000, staleProbeIntervalMs: 600000 });
  futureSched.markInitialLoad(new Date('2026-12-25T10:30:00+08:00'));
  const repFuture = futureSched.reportQuoteDate('2026-12-28', new Date('2026-12-25T10:30:01+08:00'));
  assert.strictEqual(repFuture.phase, 'trading', 'future quoteDate must not force scheduler into closed lockout');
  assert.strictEqual(repFuture.isStale, false);
  const tickAfterFuture = futureSched.tick(new Date('2026-12-25T10:30:31+08:00'));
  assert.strictEqual(tickAfterFuture.phase, 'trading');
  assert.strictEqual(tickAfterFuture.trading, true);
  assert.strictEqual(tickAfterFuture.fetchQuotes, true, 'scheduler must continue polling after abnormal future quoteDate');

  // 29. Round-3 regression tests: cross-open / cross-close async requests and phase-aware single-flight runner
  function createDeferred() {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  // 29a. Pre-open focus request (09:29:59) returning stale quote at 09:30:01 + full callback chain must NOT consume open refresh
  {
    let clock = new Date('2027-01-04T09:29:50+08:00');
    const crossOpenSchedA = Lib.createRefreshScheduler({
      quoteIntervalMs: 30000,
      minuteIntervalMs: 120000,
      staleProbeIntervalMs: 600000,
      focusDebounceMs: 2000,
    });
    crossOpenSchedA.markInitialLoad(clock);

    const quoteCalls = [];
    const minuteCalls = [];
    const quoteRunner = Lib.createPhaseAwareRunner((startedAt) => {
      const def = createDeferred();
      quoteCalls.push({ startedAt, def });
      return def.promise.then((qDate) => crossOpenSchedA.reportQuoteDate(qDate, clock, startedAt));
    }, () => clock);
    const minuteRunner = Lib.createPhaseAwareRunner((startedAt) => {
      const def = createDeferred();
      minuteCalls.push({ startedAt, def });
      return def.promise;
    }, () => clock);

    // Mirror page executeRefreshActions callback chain
    function simExecute(actions, refNow) {
      if (actions.fetchQuotes) {
        return quoteRunner.run(refNow).then((report) => {
          if (actions.fetchMinutes || (report && report.needsMinuteCatchup)) {
            const consumed = crossOpenSchedA.consumeMinuteCatchup(clock);
            assert.strictEqual(consumed, !!(report && report.needsMinuteCatchup));
            return minuteRunner.run(clock);
          }
          return null;
        });
      }
      if (actions.fetchMinutes) {
        return minuteRunner.run(refNow);
      }
      return Promise.resolve(null);
    }

    clock = new Date('2027-01-04T09:29:59+08:00');
    const focusActions = crossOpenSchedA.onImmediateRefresh(clock);
    assert.strictEqual(focusActions.throttled, false);
    assert.strictEqual(focusActions.fetchQuotes, true);
    assert.strictEqual(focusActions.fetchMinutes, true);
    const pFocusChain = simExecute(focusActions, clock);
    assert.strictEqual(quoteCalls.length, 1);

    // Pre-open focus request resolves at 09:30:01 with yesterday's quote
    clock = new Date('2027-01-04T09:30:01+08:00');
    quoteCalls[0].def.resolve('2026-12-31');
    await Promise.resolve();
    await Promise.resolve();
    assert.strictEqual(minuteCalls.length, 1, 'focus minute follow-up ran at 09:30:01');
    // Even if consumeMinuteCatchup is called directly with no pending catchup, it must be a no-op
    assert.strictEqual(crossOpenSchedA.consumeMinuteCatchup(clock), false);

    // First post-open tick at 09:30:02 MUST still fetch opening quotes and minutes
    clock = new Date('2027-01-04T09:30:02+08:00');
    const tickOpenA = crossOpenSchedA.tick(clock);
    assert.strictEqual(tickOpenA.phase, 'trading');
    assert.strictEqual(tickOpenA.trading, true);
    assert.strictEqual(tickOpenA.fetchQuotes, true, '09:30:02 first tick must actively fetch post-open quotes');
    assert.strictEqual(tickOpenA.fetchMinutes, true, '09:30:02 first tick must actively fetch post-open minutes');

    const pOpenChain = simExecute(tickOpenA, clock);
    assert.strictEqual(quoteCalls.length, 2, '09:30:02 tick must launch a real post-open quote request');

    clock = new Date('2027-01-04T09:30:03+08:00');
    quoteCalls[1].def.resolve('2027-01-04');
    minuteCalls[0].def.resolve('ok');
    await pFocusChain;
    for (let i = 1; i < minuteCalls.length; i += 1) {
      minuteCalls[i].def.resolve('ok');
    }
    await pOpenChain;
  }

  // Once a real post-open request (started 09:30:02) confirms stale quote on a holiday (2027-01-01), throttling engages
  const crossOpenHoliday = Lib.createRefreshScheduler({ staleProbeIntervalMs: 600000 });
  crossOpenHoliday.markInitialLoad(new Date('2027-01-01T09:29:50+08:00'));
  crossOpenHoliday.onImmediateRefresh(new Date('2027-01-01T09:29:59+08:00'));
  crossOpenHoliday.reportQuoteDate(
    '2026-12-31',
    new Date('2027-01-01T09:30:01+08:00'),
    new Date('2027-01-01T09:29:59+08:00')
  );
  assert.strictEqual(crossOpenHoliday.consumeMinuteCatchup(new Date('2027-01-01T09:30:01+08:00')), false);
  const holidayOpenProbe = crossOpenHoliday.tick(new Date('2027-01-01T09:30:02+08:00'));
  assert.strictEqual(holidayOpenProbe.fetchQuotes, true, 'holiday must still issue one post-open probe after pre-open focus response');
  const repHolidayPostOpen = crossOpenHoliday.reportQuoteDate(
    '2026-12-31',
    new Date('2027-01-01T09:30:03+08:00'),
    new Date('2027-01-01T09:30:02+08:00')
  );
  assert.strictEqual(repHolidayPostOpen.phase, 'closed');
  assert.strictEqual(repHolidayPostOpen.isStale, true);
  assert.strictEqual(crossOpenHoliday.tick(new Date('2027-01-01T09:30:35+08:00')).fetchQuotes, false);

  // Verify executeRefreshActions only consumes catchup when needsMinuteCatchup is set
  {
    const execStart = html.indexOf('function executeRefreshActions(');
    const execEnd = html.indexOf('function triggerImmediateRefresh()', execStart);
    const execBody = html.slice(execStart, execEnd);
    assert(execBody.includes('if (isCatchup)'), 'executeRefreshActions must guard consumeMinuteCatchup with isCatchup');
    const elseBranch = execBody.slice(execBody.indexOf('else if (actions.fetchMinutes)'));
    assert(!elseBranch.includes('consumeMinuteCatchup'), 'non-catchup fetchMinutes branch must not call consumeMinuteCatchup');
  }

  // 29b. Pre-open request (09:29:59) + 09:30:00 tick while in flight: must serially issue a fresh post-open request
  {
    let clock = new Date('2027-01-04T09:29:59+08:00');
    const sched = Lib.createRefreshScheduler({ quoteIntervalMs: 30000, staleProbeIntervalMs: 600000 });
    sched.markInitialLoad(clock);
    const quoteCalls = [];
    const quoteRunner = Lib.createPhaseAwareRunner((startedAt) => {
      const def = createDeferred();
      quoteCalls.push({ startedAt, def });
      return def.promise.then((qDate) => sched.reportQuoteDate(qDate, clock, startedAt));
    }, () => clock);

    const pPreOpen = quoteRunner.run(clock);
    assert.strictEqual(quoteCalls.length, 1);

    clock = new Date('2027-01-04T09:30:00+08:00');
    const tickAt0930 = sched.tick(clock);
    assert.strictEqual(tickAt0930.fetchQuotes, true);
    const pOpen = quoteRunner.run(clock);
    assert.strictEqual(quoteCalls.length, 1, 'follow-up must wait serially until pre-open request finishes');
    assert.strictEqual(quoteRunner.hasPending(), true);

    clock = new Date('2027-01-04T09:30:01+08:00');
    quoteCalls[0].def.resolve('2026-12-31');
    const rep1 = await pPreOpen;
    assert.strictEqual(rep1.isStale, false);
    assert.strictEqual(quoteCalls.length, 2, 'must immediately launch post-open quote request after pre-open settles');
    assert.strictEqual(quoteCalls[1].startedAt.getTime(), clock.getTime());

    clock = new Date('2027-01-04T09:30:02+08:00');
    quoteCalls[1].def.resolve('2027-01-04');
    const rep2 = await pOpen;
    assert.strictEqual(rep2.phase, 'trading');
    assert.strictEqual(rep2.isStale, false);

    clock = new Date('2027-01-04T09:30:31+08:00');
    assert.strictEqual(sched.tick(clock).fetchQuotes, true, 'must keep 30s polling after post-open recovery');
  }

  // 29c. Pre-close focus request (14:59:59) + 15:00:02 post-close pull: must serially fetch closing quotes after 15:00:03
  {
    let clock = new Date('2027-01-04T14:59:59+08:00');
    const sched = Lib.createRefreshScheduler({ quoteIntervalMs: 30000, minuteIntervalMs: 120000 });
    sched.markInitialLoad(new Date('2027-01-04T14:50:00+08:00'));
    sched.reportQuoteDate('2027-01-04', new Date('2027-01-04T14:50:01+08:00'), new Date('2027-01-04T14:50:00+08:00'));

    const quoteCalls = [];
    const quoteRunner = Lib.createPhaseAwareRunner((startedAt) => {
      const def = createDeferred();
      quoteCalls.push({ startedAt, def });
      return def.promise;
    }, () => clock);

    const focusAct = sched.onImmediateRefresh(clock);
    assert.strictEqual(focusAct.fetchQuotes, true);
    const pFocus = quoteRunner.run(clock);
    assert.strictEqual(quoteCalls.length, 1);

    clock = new Date('2027-01-04T15:00:02+08:00');
    const postCloseAct = sched.tick(clock);
    assert.strictEqual(postCloseAct.isPostClosePull, true);
    assert.strictEqual(postCloseAct.fetchQuotes, true);
    const pClose = quoteRunner.run(clock);
    assert.strictEqual(quoteCalls.length, 1, 'post-close pull queues serially behind 14:59:59 request');

    // Another call in the same closed phase while queued must coalesce into the single pending follow-up
    clock = new Date('2027-01-04T15:00:02.500+08:00');
    const pCloseDup = quoteRunner.run(clock);
    assert.strictEqual(pCloseDup, pClose, 'multiple follow-up calls in same phase must coalesce');

    clock = new Date('2027-01-04T15:00:03+08:00');
    quoteCalls[0].def.resolve({ ts: '20270104145958' });
    const resFocus = await pFocus;
    assert.strictEqual(resFocus.ts, '20270104145958');
    assert.strictEqual(quoteCalls.length, 2, 'must fire serial post-close quote fetch once 14:59:59 settles');

    clock = new Date('2027-01-04T15:00:04+08:00');
    quoteCalls[1].def.resolve({ ts: '20270104150000' });
    const resClose = await pClose;
    assert.strictEqual(resClose.ts, '20270104150000', 'post-close caller receives final closing quote');
    assert.strictEqual(quoteCalls.length, 2, 'coalesced follow-up must not trigger a third request');
  }

  // 29d. Minute request crossing 15:00 close + same-phase concurrency deduplication
  {
    let clock = new Date('2027-01-04T14:59:59+08:00');
    const minCalls = [];
    const minRunner = Lib.createPhaseAwareRunner((startedAt) => {
      const def = createDeferred();
      minCalls.push({ startedAt, def });
      return def.promise;
    }, () => clock);

    const pMin1 = minRunner.run(clock);
    // Same-phase concurrent call at 14:59:59.5 must be deduplicated
    clock = new Date('2027-01-04T14:59:59.500+08:00');
    const pMin1Dup = minRunner.run(clock);
    assert.strictEqual(pMin1Dup, pMin1, 'same-phase concurrent minute calls must share in-flight promise');
    assert.strictEqual(minCalls.length, 1);

    // Cross-close minute pull at 15:00:02 must queue a serial follow-up
    clock = new Date('2027-01-04T15:00:02+08:00');
    const pMinClose = minRunner.run(clock);
    assert.notStrictEqual(pMinClose, pMin1);
    assert.strictEqual(minCalls.length, 1);

    clock = new Date('2027-01-04T15:00:03+08:00');
    minCalls[0].def.resolve('pre-close-partial');
    assert.strictEqual(await pMin1, 'pre-close-partial');
    assert.strictEqual(minCalls.length, 2, 'cross-close minute pull must run serially after 15:00');

    clock = new Date('2027-01-04T15:00:04+08:00');
    minCalls[1].def.resolve('post-close-complete');
    assert.strictEqual(await pMinClose, 'post-close-complete');
  }

  // 35. Three-tier allocation (Hamilton 100.00% reconciliation), next eval window, and single-stock >=9% cap review (ETF exempt)
  const allocPaper = {
    as_of: '2026-12-08',
    cash: 10000,
    initial_capital: 100000,
    etf: { code: '515080', name: '中证红利ETF', shares: 10000, cost: 1.5, initial_shares: 10000, dividends_cash: 0 },
    holdings: [
      { code: '600001', name: '甲股', shares: 1000, cost: 10.0, initial_shares: 1000, dividends_cash: 0 },
      { code: '600002', name: '乙股', shares: 1000, cost: 9.0, initial_shares: 1000, dividends_cash: 0 },
      { code: '600003', name: '丙股', shares: 1000, cost: 8.5, initial_shares: 1000, dividends_cash: 0 },
    ],
  };
  const allocQuotes = {
    '600001': { code: '600001', price: 11.0, prevClose: 10.0, changePct: 0.10 },   // 11,000 -> 11.0% (>= 9% -> review)
    '600002': { code: '600002', price: 9.0, prevClose: 9.0, changePct: 0.0 },      // 9,000 -> 9.0% (>= 9% -> review)
    '600003': { code: '600003', price: 8.5, prevClose: 8.5, changePct: 0.0 },      // 8,500 -> 8.5% (< 9% -> no review)
    '515080': { code: '515080', price: 6.15, prevClose: 6.0, changePct: 0.025 },   // 61,500 -> 61.5% (ETF > 10% -> exempt)
  };
  const allocPort = Lib.computePortfolio(allocPaper, allocQuotes);
  const alloc = allocPort.allocation;
  approxEqual(alloc.stockValue + alloc.etfValue + alloc.cashValue, allocPort.totalAsset, 1e-6, '3-tier values sum to totalAsset');
  approxEqual(alloc.stockWeight + alloc.etfWeight + alloc.cashWeight, 1.0, 1e-12, '3-tier raw weights sum to 1');
  assert.strictEqual(alloc.stockBps + alloc.etfBps + alloc.cashBps, 10000, '3-tier bps must sum to 10000');
  assert.strictEqual(alloc.stockCount, 3);
  assert.strictEqual(alloc.stockMaxCount, 20);

  // Repeating-decimal weights (1/3, 1/3, 1/3) must still reconcile to exactly 100.00%
  const thirdBps = Lib.allocatePercentageBps([1 / 3, 1 / 3, 1 / 3]);
  assert.strictEqual(thirdBps.reduce((a, b) => a + b, 0), 10000, '1/3 split bps must sum to 10000');
  const realAlloc = fullRes.allocation;
  approxEqual(realAlloc.stockValue + realAlloc.etfValue + realAlloc.cashValue, fullRes.totalAsset, 1e-4, 'real PAPER 3-tier sum');
  approxEqual(realAlloc.stockWeight + realAlloc.etfWeight + realAlloc.cashWeight, 1.0, 1e-12, 'real PAPER weights sum');
  const realPctSum = parseFloat(realAlloc.stockPctText) + parseFloat(realAlloc.etfPctText) + parseFloat(realAlloc.cashPctText);
  approxEqual(realPctSum, 100.0, 1e-9, 'real PAPER formatted percentages must sum to 100.00%');

  const degradedAllocText = Lib.formatAllocationSummary(realAlloc, false);
  assert(degradedAllocText.includes('--（--）') && !degradedAllocText.includes('NaN'),
    'Degraded allocation summary must show -- when quotes are not loaded');
  const readyAllocText = Lib.formatAllocationSummary(realAlloc, true);
  const fixtureActiveStockCount = PAPER.holdings.filter((h) => Number(h.shares) > 0).length;
  assert(readyAllocText.includes(`股票 ${fixtureActiveStockCount} / 20 只`) && readyAllocText.includes('红利 ETF') && readyAllocText.includes('现金'),
    'Ready allocation summary must show all 3 tiers');

  // Cap review flags: >=9% stock triggers, <9% stock does not, ETF >10% never triggers
  const itemA = allocPort.items.find((x) => x.code === '600001');
  const itemB = allocPort.items.find((x) => x.code === '600002');
  const itemC = allocPort.items.find((x) => x.code === '600003');
  assert.strictEqual(itemA.needsCapReview, true, '11% stock must trigger cap review');
  assert.strictEqual(itemA.isOverCap, true, '11% stock must mark isOverCap');
  assert.strictEqual(itemB.needsCapReview, true, '9% stock must trigger cap review');
  assert.strictEqual(itemB.isOverCap, false, '9% stock is not over 10% cap');
  assert.strictEqual(itemC.needsCapReview, false, '8.5% stock must not trigger cap review');
  assert.strictEqual(allocPort.etfItem.needsCapReview, false, 'ETF above 10% must NOT trigger cap review');
  assert.strictEqual(allocPort.etfItem.isOverCap, false, 'ETF above 10% must NOT mark isOverCap');

  // Exact 9% boundary with binary-float representation drift (17,400 * 4.02 / 777,200 = 0.08999999999999998)
  const boundaryPaper = {
    as_of: '2026-12-08',
    cash: 7252,
    initial_capital: 777200,
    etf: { code: '515080', name: '中证红利ETF', shares: 700000, cost: 1.0, initial_shares: 700000, dividends_cash: 0 },
    holdings: [
      { code: '600009', name: '九分股', shares: 17400, cost: 4.0, initial_shares: 17400, dividends_cash: 0 },
    ],
  };
  const boundaryPort = Lib.computePortfolio(boundaryPaper, {
    '600009': { code: '600009', price: 4.02, prevClose: 4.0, changePct: 0.005 },
    '515080': { code: '515080', price: 1.0, prevClose: 1.0, changePct: 0.0 },
  });
  approxEqual(boundaryPort.totalAsset, 777200, 1e-6, 'boundary totalAsset');
  const boundaryStock = boundaryPort.items.find((x) => x.code === '600009');
  assert.strictEqual(boundaryStock.needsCapReview, true, 'exact 9% stock must trigger cap review despite float drift');
  assert.strictEqual(boundaryStock.isOverCap, false, 'exact 9% stock is not over 10% cap');

  const belowBoundaryPaper = {
    ...boundaryPaper,
    holdings: [
      { code: '600009', name: '九分股', shares: 17399, cost: 4.0, initial_shares: 17399, dividends_cash: 0 },
    ],
  };
  const belowBoundaryPort = Lib.computePortfolio(belowBoundaryPaper, {
    '600009': { code: '600009', price: 4.02, prevClose: 4.0, changePct: 0.005 },
    '515080': { code: '515080', price: 1.0, prevClose: 1.0, changePct: 0.0 },
  });
  assert.strictEqual(
    belowBoundaryPort.items.find((x) => x.code === '600009').needsCapReview,
    false,
    'stock strictly below 9% must not trigger cap review'
  );

  // Next evaluation window across month/year boundaries, A-share Labor Day holiday, and as_of completion
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-04-15T10:00:00+08:00'), '2026-04-14').text,
    '下次评价窗口：2026 年 5 月首个交易日'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-05-01T10:00:00+08:00'), '2026-04-30').text,
    '下次评价窗口：2026 年 5 月首个交易日'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-05-05T10:00:00+08:00'), '2026-04-30').text,
    '下次评价窗口：2026 年 5 月首个交易日'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-05-06T09:00:00+08:00'), '2026-04-30').text,
    '下次评价窗口：2026 年 5 月首个交易日'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-05-06T16:00:00+08:00'), '2026-05-06').text,
    '下次评价窗口：2026 年 9 月首个交易日'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-05-07T09:00:00+08:00'), '2026-04-30').text,
    '下次评价窗口：2026 年 9 月首个交易日'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-06-10T10:00:00+08:00'), '2026-05-06').text,
    '下次评价窗口：2026 年 9 月首个交易日'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-09-01T09:00:00+08:00'), '2026-08-31').text,
    '下次评价窗口：2026 年 9 月首个交易日'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-09-01T16:00:00+08:00'), '2026-09-01').text,
    '下次评价窗口：2027 年 5 月首个交易日'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2026-12-25T10:00:00+08:00'), '2026-12-08').text,
    '下次评价窗口：2027 年 5 月首个交易日'
  );

  // Regression tests for May opening earlier than May 6 (historical actual trading days & unlisted future year)
  const earlyMayCases = [
    { evalDay: '2017-05-02', prevAsOf: '2017-04-28', nextDay: '2017-05-03', prevHoliday: '2017-05-01' },
    { evalDay: '2018-05-02', prevAsOf: '2018-04-27', nextDay: '2018-05-03', prevHoliday: '2018-05-01' },
    { evalDay: '2022-05-05', prevAsOf: '2022-04-29', nextDay: '2022-05-06', prevHoliday: '2022-05-04' },
    { evalDay: '2023-05-04', prevAsOf: '2023-04-28', nextDay: '2023-05-05', prevHoliday: '2023-05-03' },
  ];
  for (const c of earlyMayCases) {
    const y = c.evalDay.slice(0, 4);
    assert.strictEqual(
      Lib.computeNextEvalWindow(new Date(`${c.prevHoliday}T10:00:00+08:00`), c.prevAsOf).text,
      `下次评价窗口：${y} 年 5 月首个交易日`,
      `${c.prevHoliday} holiday before opening must stay on May window`
    );
    assert.strictEqual(
      Lib.computeNextEvalWindow(new Date(`${c.evalDay}T09:00:00+08:00`), c.prevAsOf).text,
      `下次评价窗口：${y} 年 5 月首个交易日`,
      `${c.evalDay} pre-open before as_of update must stay on May window`
    );
    assert.strictEqual(
      Lib.computeNextEvalWindow(new Date(`${c.evalDay}T16:00:00+08:00`), c.evalDay).text,
      `下次评价窗口：${y} 年 9 月首个交易日`,
      `${c.evalDay} post-close with as_of on same day must advance to September window`
    );
    assert.strictEqual(
      Lib.computeNextEvalWindow(new Date(`${c.nextDay}T09:00:00+08:00`), c.prevAsOf).text,
      `下次评价窗口：${y} 年 9 月首个交易日`,
      `${c.nextDay} after early May opening must advance to September window even if as_of lags`
    );
  }
  // Unlisted future year opening earlier than May 6: actual trading-day as_of still advances window
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2028-05-04T16:00:00+08:00'), '2028-05-04').text,
    '下次评价窗口：2028 年 9 月首个交易日',
    'Unlisted future year with actual May trading-day as_of must advance to September window'
  );
  assert.strictEqual(
    Lib.computeNextEvalWindow(new Date('2028-05-03T10:00:00+08:00'), '2028-04-28').text,
    '下次评价窗口：2028 年 5 月首个交易日',
    'Unlisted future year during Labor Day holiday with April as_of must stay on May window'
  );

  const allocSummaryIdx = html.indexOf('id="allocation-summary"');
  const evalWindowIdx = html.indexOf('id="eval-window"');
  assert(allocSummaryIdx > detailsIdx && allocSummaryIdx < holdingsTableIdx,
    '#allocation-summary must sit between #chart-data-details and .holdings-table');
  assert(evalWindowIdx > detailsIdx && evalWindowIdx < holdingsTableIdx,
    '#eval-window must sit between #chart-data-details and .holdings-table');

  // 25. Bonus-share diluted cost, market value formatting & sorting (ETF pinned at bottom)
  const dil = Lib.computeDilutedCost(18.0, 1000, 1200);
  assert.strictEqual(dil.isDiluted, true);
  approxEqual(dil.dilutedCost, 15.0, 1e-9, 'diluted cost = 18 * 1000 / 1200');
  const noDil = Lib.computeDilutedCost(18.0, 1000, 1000);
  assert.strictEqual(noDil.isDiluted, false);
  approxEqual(noDil.dilutedCost, 18.0, 1e-9, 'undiluted cost');

  const dilutedCostCell = Lib.formatHoldingCostCell({
    cost: 18.0, initialShares: 1000, shares: 1200, isEtf: false,
  });
  assert.strictEqual(dilutedCostCell.isDiluted, true);
  assert.strictEqual(dilutedCostCell.mainText, '15.00');
  assert.strictEqual(dilutedCostCell.subText, '原价 18.00');
  assert(dilutedCostCell.title.includes('18.00') && dilutedCostCell.title.includes('15.00'));
  assert(dilutedCostCell.html.includes('15.00') && dilutedCostCell.html.includes('原价 18.00'));

  const etfCostCell = Lib.formatHoldingCostCell({
    cost: 1.566, initialShares: 10000, shares: 10000, isEtf: true,
  });
  assert.strictEqual(etfCostCell.isDiluted, false);
  assert.strictEqual(etfCostCell.mainText, '1.566');
  assert.strictEqual(etfCostCell.subText, '');

  const sortedMvDesc = Lib.sortHoldingsItems(allocPort.items, 'marketValue', 'desc');
  assert.deepStrictEqual(
    [...sortedMvDesc.map((x) => x.code)],
    ['600001', '600002', '600003', '515080'],
    'marketValue desc must sort stocks descending and keep ETF at bottom'
  );
  const sortedMvAsc = Lib.sortHoldingsItems(allocPort.items, 'marketValue', 'asc');
  assert.deepStrictEqual(
    [...sortedMvAsc.map((x) => x.code)],
    ['600003', '600002', '600001', '515080'],
    'marketValue asc must sort stocks ascending and keep ETF at bottom'
  );
  const sortedWeightAsc = Lib.sortHoldingsItems(allocPort.items, 'weight', 'asc');
  assert.deepStrictEqual(
    [...sortedWeightAsc.map((x) => x.code)],
    ['600003', '600002', '600001', '515080'],
    'weight asc must keep ETF at bottom'
  );
  assert.strictEqual(Lib.formatMoney(50412.3), '50,412.30');
  assert(html.includes('id="th-mv"') && html.includes('data-sort="marketValue"'), 'index.html must include sortable #th-mv column');
  assert(html.includes('class="sub-mv"'), 'index.html must include mobile .sub-mv foldout');

  // 26. "分红入账" summary, pending_events display/auto-hide, and hasPaperChanged hot-reload detection
  const divEventsMultiYear = [
    { code: '601919', name: '中远海控', ex_date: '2025-12-20', booked_on: '2025-12-20', cash_per_share: 0.5, tax_rate: 0.1, net_cash: 1000.1, extra_shares: 0 },
    { code: '515080', name: '红利 ETF', ex_date: '2026-06-15', booked_on: '2026-06-15', cash_per_share: 0.03, tax_rate: 0.0, net_cash: 2000.2, extra_shares: 0 },
    { code: '002415', name: '海康威视', ex_date: '2026-12-10', booked_on: '2026-12-10', cash_per_share: 0.4, tax_rate: 0.1, net_cash: 500.7, extra_shares: 0 },
  ];
  const divSum2026 = Lib.computeDividendsSummary(divEventsMultiYear, 1000000, new Date('2026-12-25T10:00:00+08:00'));
  assert.strictEqual(divSum2026.year, 2026);
  assert.strictEqual(divSum2026.totalNetCash, 3501, 'integer-cent accumulation must avoid float drift');
  assert.strictEqual(divSum2026.yearNetCash, 2500.9, '2026 net cash must exclude 2025 events');
  approxEqual(divSum2026.ratioToInitial, 0.003501, 1e-12, 'ratio to initial capital');
  assert.strictEqual(divSum2026.ratioPctText, '0.35%');
  assert(divSum2026.summaryText.includes('占初始本金 0.35%'), 'must clearly label ratio as 占初始本金');
  assert(!divSum2026.summaryText.includes('年化股息率'), 'must not mislead as 年化股息率');

  // Cross-year backfilled booking (ex_date in 2026, booked_on in 2027) & exact half-bp rounding (0.015% -> 0.02%)
  const crossYearEvents = [
    { code: '601919', name: '中远海控', ex_date: '2026-12-31', booked_on: '2027-01-04', cash_per_share: 0.1, tax_rate: 0.0, net_cash: 150.0, extra_shares: 0 },
  ];
  const divSum2027 = Lib.computeDividendsSummary(crossYearEvents, 1000000, new Date('2027-01-05T10:00:00+08:00'));
  assert.strictEqual(divSum2027.yearNetCash, 150, 'cross-year backfilled dividend must count in booked_on year (2027)');
  assert.strictEqual(divSum2027.ratioPctText, '0.02%', '150 / 1,000,000 = 0.015% must round half-up to 0.02%');
  const divSum2026End = Lib.computeDividendsSummary(crossYearEvents, 1000000, new Date('2026-12-31T16:00:00+08:00'));
  assert.strictEqual(divSum2026End.yearNetCash, 0, '2027 booked_on dividend must not count in 2026');
  assert.strictEqual(
    Lib.computeDividendsSummary([{ net_cash: 149.99, booked_on: '2027-01-04' }], 1000000, new Date('2027-01-05T10:00:00+08:00')).ratioPctText,
    '0.01%',
    '149.99 / 1,000,000 must round to 0.01%'
  );
  assert.strictEqual(
    Lib.computeDividendsSummary([{ net_cash: 50.0, booked_on: '2027-01-04' }], 1000000, new Date('2027-01-05T10:00:00+08:00')).ratioPctText,
    '0.01%',
    '50 / 1,000,000 = 0.005% must round half-up to 0.01%'
  );

  const pendingToday = new Date('2026-12-25T10:30:00+08:00');
  const paperWithPending = {
    ...PAPER,
    events: [],
    pending_events: [
      { code: '601919', name: '中远海控', ex_date: '2026-12-25', cash_per_share: 0.5, tax_rate: 0.1, net_cash: 1215.0, extra_shares: 0 },
      { code: '600566', name: '济川药业', ex_date: '2026-12-24', cash_per_share: 0.5, tax_rate: 0.1, net_cash: 675.0, extra_shares: 0 }, // yesterday -> ignored
      { code: '999999', name: '非持仓', ex_date: '2026-12-25', cash_per_share: 1.0, tax_rate: 0.1, net_cash: 900.0, extra_shares: 0 },   // not held -> ignored
    ],
  };
  const activePending = Lib.resolvePendingEvents(paperWithPending, pendingToday);
  assert.strictEqual(activePending.length, 1, 'Only today held unbooked pending event should be active');
  assert.strictEqual(activePending[0].code, '601919');

  // Cleared positions (shares === 0 for ETF or stock) must not trigger pending ex-dividend notices
  const paperClearedPositions = {
    ...PAPER,
    etf: { ...PAPER.etf, shares: 0 },
    holdings: PAPER.holdings.map((h) => (h.code === '601919' ? { ...h, shares: 0 } : h)),
    events: [],
    pending_events: [
      { code: '515080', name: '红利 ETF', ex_date: '2026-12-25', cash_per_share: 0.05, tax_rate: 0.0, net_cash: 0, extra_shares: 0 },
      { code: '601919', name: '中远海控', ex_date: '2026-12-25', cash_per_share: 0.5, tax_rate: 0.1, net_cash: 0, extra_shares: 0 },
    ],
  };
  assert.strictEqual(
    Lib.resolvePendingEvents(paperClearedPositions, pendingToday).length,
    0,
    'Cleared ETF and cleared stock (shares === 0) must be excluded from pending events'
  );

  // Overnight rollover: pre-open tick on next Beijing day must flag dateChanged even without quote polling
  const schedOvernight = Lib.createRefreshScheduler({
    quoteIntervalMs: 30000,
    minuteIntervalMs: 120000,
    dataOpenIntervalMs: 600000,
    dataClosedIntervalMs: 1800000,
  });
  schedOvernight.markInitialLoad(new Date('2026-12-24T20:00:00+08:00'));
  const tSameNight = schedOvernight.tick(new Date('2026-12-24T23:59:30+08:00'));
  assert.strictEqual(tSameNight.dateChanged, false, 'Same Beijing date must not flag dateChanged');
  const tNextMorning = schedOvernight.tick(new Date('2026-12-25T08:30:00+08:00'));
  assert.strictEqual(tNextMorning.phase, 'pre_open');
  assert.strictEqual(tNextMorning.fetchQuotes, false, 'Pre-open does not poll quotes');
  assert.strictEqual(tNextMorning.reloadData, true, 'Overnight pre-open reloads data.js');
  assert.strictEqual(tNextMorning.dateChanged, true, 'Overnight rollover must flag dateChanged to refresh calendar UI');
  const tNextMorning2 = schedOvernight.tick(new Date('2026-12-25T08:35:00+08:00'));
  assert.strictEqual(tNextMorning2.dateChanged, false, 'Subsequent tick on same day must not re-flag dateChanged');

  // Verify calendar-dependent renderers do not rely on stale state.lastQuoteRefresh
  const renderHoldingsHeaderIdx = html.indexOf('function renderHoldingsHeader(');
  const setupHeroObserverIdx = html.indexOf('function setupHeroObserver(');
  const calendarRenderBlock = html.slice(renderHoldingsHeaderIdx, setupHeroObserverIdx);
  assert(
    renderHoldingsHeaderIdx > 0 && setupHeroObserverIdx > renderHoldingsHeaderIdx &&
    !calendarRenderBlock.includes('state.lastQuoteRefresh'),
    'renderHoldingsHeader/renderTable/renderDividends/render must use current Beijing time, not stale state.lastQuoteRefresh'
  );
  assert(
    html.includes('actions.dateChanged') && html.includes('state.lastCalendarDate'),
    'Scheduler action handler must refresh calendar-dependent views on date rollover'
  );
  const pendingNotice = Lib.formatPendingEventsNotice(activePending);
  assert(pendingNotice.includes('中远海控') && pendingNotice.includes('1,215.00') && pendingNotice.includes('除权缺口'),
    'Pending notice must explain unbooked dividend and ex-dividend gap');
  const divWithPending = Lib.renderDividendsSection([], { pendingEvents: activePending });
  assert.strictEqual(divWithPending.isEmpty, true, 'Pending events must not count as booked dividends');
  assert(divWithPending.html.includes('dividends-pending-notice') && divWithPending.html.includes(Lib.DIVIDENDS_EMPTY_TEXT));

  // Once formally booked into PAPER.events, pending notice automatically hides
  const paperAfterBooked = {
    ...paperWithPending,
    events: [
      { code: '601919', name: '中远海控', ex_date: '2026-12-25', booked_on: '2026-12-25', cash_per_share: 0.5, tax_rate: 0.1, net_cash: 1215.0, extra_shares: 0 },
    ],
  };
  assert.strictEqual(Lib.resolvePendingEvents(paperAfterBooked, pendingToday).length, 0,
    'Pending event must auto-hide once present in PAPER.events');

  // hasPaperChanged must detect pending_events additions/removals for data.js hot reload
  const paperNoPending = { ...paperWithPending, pending_events: [] };
  assert.strictEqual(Lib.hasPaperChanged(paperNoPending, paperWithPending), true,
    'hasPaperChanged must detect pending_events addition');
  assert.strictEqual(Lib.hasPaperChanged(paperWithPending, paperNoPending), true,
    'hasPaperChanged must detect pending_events removal');
  assert(html.includes('分红入账') && html.includes('id="dividends-summary"'),
    'index.html must rename section to 分红入账 and include #dividends-summary');
  assert(html.includes('id="metric-since-pending"') && html.includes('id="hero-pending-notice"'),
    'index.html must include hero pending ex-dividend notice elements');
  assert(html.includes('id="hero-capital-pnl"') && html.includes('id="summary-excess"') && html.includes('id="metric-range-label"'),
    'index.html must include hero capital PnL, range label, and excess metric elements');

  // 31. Regression suite: 2026-12-23 benchmark, raw-ratio precision, 4-way consistency, geometric excess, 6-col table, benchmark fallback, prev-day total, drawdown dual口径
  // 31a. 2026-12-23 real PAPER.nav regression
  const navUpToDec23 = PAPER.nav.filter((r) => r.date <= '2026-12-23');
  assert(navUpToDec23.length >= 2 && navUpToDec23[navUpToDec23.length - 1].date === '2026-12-23',
    'Expected PAPER.nav to include 2026-12-23');
  const paperDec23 = { ...PAPER, nav: navUpToDec23, latest_nav: navUpToDec23[navUpToDec23.length - 1] };
  const closedDec23 = new Date('2026-12-23T18:00:00+08:00');
  const dec23Port = { ...portFull, allFailed: false, totalAsset: 1027828.53 };
  const heroSinceDec23 = Lib.computeHeroRangeSummary(paperDec23, dec23Port, closedDec23, 'since');

  approxEqual(heroSinceDec23.paperPct, 1027828.53 / 999257.53 - 1, 1e-12, '2026-12-23 raw paperPct');
  approxEqual(heroSinceDec23.benchPct, 12221.27 / 12070.82 - 1, 1e-12, '2026-12-23 raw benchPct');
  approxEqual(heroSinceDec23.bench300Pct, 5928.25 / 6047.49 - 1, 1e-12, '2026-12-23 raw bench300Pct');
  approxEqual(heroSinceDec23.excessPct, (1 + heroSinceDec23.paperPct) / (1 + heroSinceDec23.benchPct) - 1, 1e-12, '2026-12-23 geometric excess');
  approxEqual(heroSinceDec23.excess300Pct, (1 + heroSinceDec23.paperPct) / (1 + heroSinceDec23.bench300Pct) - 1, 1e-12, '2026-12-23 geometric excess300');
  assert.strictEqual(Lib.formatSignedPct(heroSinceDec23.paperPct), '+2.86%');
  assert.strictEqual(Lib.formatSignedPct(heroSinceDec23.benchPct), '+1.25%');
  assert.strictEqual(Lib.formatSignedPct(heroSinceDec23.excessPct), '+1.59%');
  assert.strictEqual(Lib.formatSignedPct(heroSinceDec23.bench300Pct), '-1.97%');
  assert.strictEqual(Lib.formatSignedPct(heroSinceDec23.excess300Pct), '+4.93%');
  approxEqual(heroSinceDec23.netCapitalPnl, 27828.53, 1e-6, '2026-12-23 net capital PnL');
  assert.strictEqual(Lib.formatSignedMoney(heroSinceDec23.netCapitalPnl), '+27,828.53');
  approxEqual(heroSinceDec23.inceptionFee, 742.47, 1e-6, '2026-12-23 inception fee');

  const chartSinceDec23 = Lib.renderChartModel('since', paperDec23, dec23Port, {}, closedDec23);
  const dec23EndPt = chartSinceDec23.points[chartSinceDec23.points.length - 1];
  const dec23Pin = Lib.pinnedValues('since', dec23EndPt, chartSinceDec23.pinCtx);
  assert.strictEqual(Lib.formatMoney(dec23Pin.paperValue), '1,027,828.53');
  assert.strictEqual(Lib.formatMoney(dec23Pin.benchValue), '1,011,712.22', 'must eliminate 36.03 rounding drift');
  assert.strictEqual(Lib.formatMoney(dec23Pin.bench300Value), '979,554.90');

  // 31b. 4-way exact algebraic consistency across 1w / 1m / 1y / since
  for (const mode of ['1w', '1m', '1y', 'since']) {
    const hero = Lib.computeHeroRangeSummary(paperDec23, dec23Port, closedDec23, mode);
    const chart = Lib.renderChartModel(mode, paperDec23, dec23Port, {}, closedDec23);
    const startPt = chart.points[0];
    const endPt = chart.points[chart.points.length - 1];
    const startPin = Lib.pinnedValues(mode, startPt, chart.pinCtx);
    const endPin = Lib.pinnedValues(mode, endPt, chart.pinCtx);
    const baseTotal = chart.pinCtx.baseTotal;

    approxEqual(hero.paperPct, endPt.paperPct, 1e-12, `${mode} hero vs chart paperPct`);
    approxEqual(hero.benchPct, endPt.benchPct, 1e-12, `${mode} hero vs chart benchPct`);
    approxEqual(hero.bench300Pct, endPt.bench300Pct, 1e-12, `${mode} hero vs chart bench300Pct`);
    approxEqual(hero.excessPct, endPt.diffPct, 1e-12, `${mode} hero vs chart excessPct`);
    approxEqual(hero.excess300Pct, endPt.diff300Pct, 1e-12, `${mode} hero vs chart excess300Pct`);

    approxEqual(endPin.paperValue / baseTotal - 1, hero.paperPct, 1e-12, `${mode} pin paperValue ratio`);
    approxEqual(endPin.benchValue / baseTotal - 1, hero.benchPct, 1e-12, `${mode} pin benchValue ratio`);
    approxEqual(endPin.paperValue / endPin.benchValue - 1, hero.excessPct, 1e-12, `${mode} pin excess ratio`);
    approxEqual(endPin.bench300Value / baseTotal - 1, hero.bench300Pct, 1e-12, `${mode} pin bench300Value ratio`);
    approxEqual(endPin.paperValue / endPin.bench300Value - 1, hero.excess300Pct, 1e-12, `${mode} pin excess300 ratio`);

    assert.strictEqual(startPin.diff, 0, `${mode} range start pin diff must be strictly 0`);
    assert.strictEqual(startPin.diff300, 0, `${mode} range start pin diff300 must be strictly 0`);

    // Verify last row of chart data table matches hero summary formatted values
    const rowMatches = [...chart.tableHtml.matchAll(/<tr>([\s\S]*?)<\/tr>/g)];
    const lastRowCells = [...rowMatches[rowMatches.length - 1][1].matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].map((m) => m[1]);
    assert.strictEqual(lastRowCells.length, 6, `${mode} data table must have 6 columns`);
    assert.strictEqual(lastRowCells[1], Lib.formatSignedPct(hero.paperPct), `${mode} table paperPct`);
    assert.strictEqual(lastRowCells[2], Lib.formatSignedPct(hero.benchPct), `${mode} table benchPct`);
    assert.strictEqual(lastRowCells[3], Lib.formatSignedPct(hero.excessPct), `${mode} table excessPct`);
    assert.strictEqual(lastRowCells[4], Lib.formatSignedPct(hero.bench300Pct), `${mode} table bench300Pct`);
    assert.strictEqual(lastRowCells[5], Lib.formatSignedPct(hero.excess300Pct), `${mode} table excess300Pct`);
  }

  // 31c. Fallback when legacy nav rows omit raw columns (total / h00922 / h00300)
  const legacyNoRawPaper = {
    ...PAPER,
    nav: [
      { date: '2026-12-08', nav: 1.0, bench_nav: 1.0, bench300_nav: null },
      { date: '2026-12-09', nav: 1.02, bench_nav: 1.01, bench300_nav: 0.99 },
    ],
  };
  const legacyHero = Lib.computeHeroRangeSummary(legacyNoRawPaper, { allFailed: true }, new Date('2026-12-09T18:00:00+08:00'), 'since');
  approxEqual(legacyHero.paperPct, 0.02, 1e-12, 'legacy fallback paperPct');
  approxEqual(legacyHero.benchPct, 0.01, 1e-12, 'legacy fallback benchPct');
  approxEqual(legacyHero.bench300Pct, -0.01, 1e-12, 'legacy fallback bench300Pct when row0 is null');
  approxEqual(legacyHero.excessPct, 1.02 / 1.01 - 1, 1e-12, 'legacy fallback geometric excess');

  // 31d. Data table column order (6 columns with 300, 4 columns without 300)
  const extractHeaders = (tableHtml) => [...tableHtml.matchAll(/<th\b[^>]*>([\s\S]*?)<\/th>/g)].map((m) => m[1]);
  assert.deepStrictEqual(
    extractHeaders(chartSinceDec23.tableHtml),
    ['日期', '模拟盘', '中证红利', '对红利超额', '沪深300', '对300超额'],
    'daily data table header order with CSI 300'
  );
  assert.deepStrictEqual(
    extractHeaders(todayModel300.tableHtml),
    ['时间', '模拟盘', '中证红利 ETF', '对红利超额', '沪深300 ETF', '对300超额'],
    'intraday data table header order with CSI 300 ETF'
  );
  const no300TableHtml = Lib.buildChartDataTableHtml('since', [
    { label: '2026-12-08', paperPct: 0, benchPct: 0, diffPct: 0, bench300Pct: null, diff300Pct: null },
  ]);
  assert.deepStrictEqual(
    extractHeaders(no300TableHtml),
    ['日期', '模拟盘', '中证红利', '对红利超额'],
    'data table hides last 2 columns when CSI 300 is absent'
  );

  // 31e. Benchmark fallback when 510300 or 515080 estimate is missing/stale on an estimated day
  for (const pCase of [port300MissingTs, port300StaleDate]) {
    const tRef = new Date('2027-01-04T10:30:00+08:00');
    const b300Fallback = Lib.computeBenchmarkSummary(holidayPaper, pCase, tRef, true);
    assert.strictEqual(b300Fallback.isEstimated, false, '510300 fallback must not be marked estimated');
    approxEqual(b300Fallback.pct, 0.025, 1e-12, '510300 must fall back to last closed return instead of null');
    const heroFallback300 = Lib.computeHeroRangeSummary(holidayPaper, pCase, tRef, 'since');
    assert.strictEqual(heroFallback300.paperEstimated, true, 'paper remains estimated');
    assert.strictEqual(heroFallback300.benchEstimated, true, '515080 remains estimated');
    assert(Number.isFinite(heroFallback300.excessPct), 'excessPct computed when paper and 515080 share estimated point');
    assert.strictEqual(heroFallback300.excessEstimated, true);
    approxEqual(heroFallback300.bench300Pct, 0.025, 1e-12, 'hero bench300Pct falls back to last closed point');
    assert.strictEqual(heroFallback300.bench300Estimated, false, 'hero bench300Estimated is false on fallback');
    assert.strictEqual(heroFallback300.excess300Pct, null, 'excess300Pct must be null to avoid mixing estimated paper with closed 300');
  }
  const zeroEtfFallbackPaper = {
    ...holidayPaper,
    etf: { ...holidayPaper.etf, shares: 0 },
  };
  const port515080Stale = {
    ...Lib.computePortfolio(
      zeroEtfFallbackPaper,
      buildCompleteQuotes(zeroEtfFallbackPaper, '20270104103000', { etfPct: 0.012, etf300Pct: 0.008 })
    ),
    etfItem: { code: zeroEtfFallbackPaper.etf.code, shares: 0, isEtf: true, hasQuote: true, dayPct: 0.012, quoteDate: '2026-12-31' },
  };
  const tRefFallback = new Date('2027-01-04T10:30:00+08:00');
  const heroFallbackMain = Lib.computeHeroRangeSummary(zeroEtfFallbackPaper, port515080Stale, tRefFallback, 'since');
  approxEqual(heroFallbackMain.benchPct, 0.02, 1e-12, 'hero benchPct falls back to last closed point when 515080 is stale');
  assert.strictEqual(heroFallbackMain.benchEstimated, false);
  assert.strictEqual(heroFallbackMain.excessPct, null, 'excessPct must be null when 515080 falls back to closed point');
  assert.strictEqual(heroFallbackMain.excessEstimated, false);

  // 31f. Previous trading day total denominator resolution (adjacent day, Fri->Mon, post-close same-day nav,
  //      non-holding 510300 future date isolation, mixed/future holding dates, official holidays vs missed trading days, 2028+ ex-div, pending ex-div)
  const buildAllQuotesForDate = (yyyymmdd, etfPrevCloseOverride) => {
    const qMap = {};
    for (const h of PAPER.holdings) {
      qMap[h.code] = {
        code: h.code, name: h.name, price: h.cost * 1.01, prevClose: h.cost,
        change: h.cost * 0.01, changePct: 0.01, timestamp: `${yyyymmdd}103000`,
      };
    }
    const etfPrev = etfPrevCloseOverride != null ? etfPrevCloseOverride : PAPER.etf.cost;
    qMap[PAPER.etf.code] = {
      code: PAPER.etf.code, name: PAPER.etf.name, price: etfPrev * 1.01, prevClose: etfPrev,
      change: etfPrev * 0.01, changePct: 0.01, timestamp: `${yyyymmdd}103000`,
    };
    return qMap;
  };

  // Adjacent weekday (2026-12-23 quotes against nav ending 2026-12-22 -> uses 2026-12-22 official total)
  const paperUpToDec22 = { ...PAPER, nav: PAPER.nav.filter((r) => r.date <= '2026-12-22') };
  const dec22Total = paperUpToDec22.nav[paperUpToDec22.nav.length - 1].total;
  const quotesDec23 = buildAllQuotesForDate('20261223');
  const nowDec23 = new Date('2026-12-23T10:30:00+08:00');
  const portDec23Official = Lib.computePortfolio(paperUpToDec22, quotesDec23, nowDec23);
  approxEqual(portDec23Official.prevTotalAsset, dec22Total, 1e-6, 'adjacent weekday uses prev nav total');
  const minsDec23 = {};
  for (const h of PAPER.holdings) minsDec23[h.code] = [{ time: '0930', price: h.cost * 1.01 }];
  minsDec23[PAPER.etf.code] = [{ time: '0930', price: PAPER.etf.cost * 1.01 }];
  const intradayDec23 = Lib.buildIntradaySeries(paperUpToDec22, quotesDec23, minsDec23, nowDec23);
  approxEqual(intradayDec23.prevTotal, dec22Total, 1e-6, 'buildIntradaySeries uses prev nav total');
  const todayModelDec23 = Lib.renderChartModel('today', paperUpToDec22, portDec23Official, minsDec23, nowDec23);
  approxEqual(todayModelDec23.pinCtx.prevTotal, dec22Total, 1e-6, 'renderChartModel(today) uses prev nav total');

  // Post-close same-day nav already written (2026-12-23 quotes against nav ending 2026-12-23 -> still takes 2026-12-22 total)
  const portDec23PostClose = Lib.computePortfolio(paperDec23, quotesDec23, new Date('2026-12-23T17:30:00+08:00'));
  approxEqual(portDec23PostClose.prevTotalAsset, dec22Total, 1e-6, 'post-close same-day nav must take second-to-last row total');

  // Non-holding 510300 reporting future date 2026-12-28 on 2026-12-23 must NOT pollute prevTotalAsset
  const quotesDec23WithFuture300 = {
    ...quotesDec23,
    '510300': {
      code: '510300', name: '沪深300ETF', price: 4.1, prevClose: 4.0,
      change: 0.1, changePct: 0.025, timestamp: '20261228103000',
    },
  };
  const portDec23Future300 = Lib.computePortfolio(paperDec23, quotesDec23WithFuture300, new Date('2026-12-23T17:30:00+08:00'));
  approxEqual(portDec23Future300.prevTotalAsset, dec22Total, 1e-6, 'future 510300 timestamp must not pollute prevTotalAsset');

  // Mixed holding quote dates -> must fallback to null
  const quotesMixedDate = {
    ...quotesDec23,
    [PAPER.holdings[0].code]: { ...quotesDec23[PAPER.holdings[0].code], timestamp: '20261222150000' },
  };
  assert.strictEqual(Lib.resolvePrevTradingDayTotal(paperUpToDec22, quotesMixedDate, { now: nowDec23 }), null, 'mixed holding dates must fallback to null');

  // Future quote date on all holdings relative to now -> must fallback to null
  assert.strictEqual(
    Lib.resolvePrevTradingDayTotal(paperUpToDec22, buildAllQuotesForDate('20261224'), { now: nowDec23 }),
    null,
    'future holding quoteDate > now must fallback to null'
  );

  // Friday -> Monday (2026-12-21 quotes against nav ending 2026-12-18 -> uses 2026-12-18 total)
  const paperUpToDec18 = { ...PAPER, nav: PAPER.nav.filter((r) => r.date <= '2026-12-18') };
  const dec18Total = paperUpToDec18.nav[paperUpToDec18.nav.length - 1].total;
  const quotesDec21 = buildAllQuotesForDate('20261221');
  approxEqual(Lib.resolvePrevTradingDayTotal(paperUpToDec18, quotesDec21), dec18Total, 1e-6, 'Fri->Mon uses Friday nav total');

  // Official CN holiday (2026-12-31 -> 2027-01-04, with 2027-01-01 in CN_MARKET_HOLIDAYS) -> accepted
  const quotesJan04 = buildAllQuotesForDate('20270104');
  approxEqual(
    Lib.resolvePrevTradingDayTotal(holidayPaper, quotesJan04, { now: new Date('2027-01-04T10:30:00+08:00') }),
    1030000,
    1e-6,
    'official holiday gap (2026-12-31 -> 2027-01-04) accepted via CN_MARKET_HOLIDAYS'
  );

  // Custom paper.holidays -> accepted; non-holiday missed trading day (2026-12-23 -> 2026-12-29) -> rejected even if ETF prevClose matches
  const dec23EtfPrice = 105391.8 / PAPER.etf.shares;
  const quotesDec29MatchEtf = buildAllQuotesForDate('20261229', dec23EtfPrice);
  assert.strictEqual(
    Lib.resolvePrevTradingDayTotal(paperDec23, quotesDec29MatchEtf, { now: new Date('2026-12-29T10:30:00+08:00') }),
    null,
    'non-holiday missed trading days (2026-12-23 -> 2026-12-29) must be rejected even when ETF prevClose matches'
  );
  const paperCustomHoliday = {
    ...paperDec23,
    holidays: ['2026-12-24', '2026-12-25', '2026-12-28'],
  };
  approxEqual(
    Lib.resolvePrevTradingDayTotal(paperCustomHoliday, quotesDec29MatchEtf, { now: new Date('2026-12-29T10:30:00+08:00') }),
    1027828.53,
    1e-6,
    'custom paper.holidays gap accepted'
  );

  // 2028+ fallback verifyPrevCloseContinuity with same-day booked ex-dividend event
  const paper2028 = {
    ...PAPER,
    holdings: [{ code: '601919', name: '中远海控', shares: 1000, cost: 10 }],
    etf: { code: '515080', name: '红利ETF', shares: 10000, cost: 1.5 },
    events: [{ code: '515080', ex_date: '2028-01-04', cash_per_share: 0.05, extra_shares: 0, net_cash: 500 }],
    nav: [
      { date: '2027-12-31', total: 26000, stock_value: 10000, etf_value: 15000, nav: 1.0, bench_nav: 1.0, bench300_nav: 1.0 },
    ],
  };
  const quotes2028ExDiv = {
    '601919': { code: '601919', price: 10.1, prevClose: 10.0, change: 0.1, changePct: 0.01, timestamp: '20280104103000' },
    '515080': { code: '515080', price: 1.46, prevClose: 1.45, change: 0.01, changePct: 0.01 / 1.45, timestamp: '20280104103000' },
  };
  approxEqual(
    Lib.resolvePrevTradingDayTotal(paper2028, quotes2028ExDiv, { now: new Date('2028-01-04T10:30:00+08:00') }),
    26000,
    1e-6,
    '2028+ continuity check accounts for same-day booked ex-dividend offset'
  );

  // Historical quote date older than lastNav.date -> fallback null
  const quotesStaleOld = buildAllQuotesForDate('20261210');
  assert.strictEqual(Lib.resolvePrevTradingDayTotal(paperDec23, quotesStaleOld), null, 'quoteDate < lastNav.date must fallback to null');

  // Unbooked pending ex-dividend event on quoteDate -> fallback null
  const paperPendingDec23 = {
    ...paperUpToDec22,
    pending_events: [{ code: '601919', name: '中远海控', ex_date: '2026-12-23', cash_per_share: 0.5, tax_rate: 0.1, net_cash: 1215, extra_shares: 0 }],
  };
  assert.strictEqual(Lib.resolvePrevTradingDayTotal(paperPendingDec23, quotesDec23), null, 'unbooked ex-dividend on quoteDate must fallback to null');

  // 31g. Drawdown dual-metric behavior (intraday estimate not breaching vs breaching closed MDD)
  const portFlat = {
    allFailed: false,
    isValuationComplete: true,
    portfolioQuoteDate: '2026-12-11',
    totalAsset: 1100000, // est nav = 1.10 -> dd from 1.2 = -8.33%, shallower than closed -15%
    etfItem: { hasQuote: true, dayPct: 0.02, quoteDate: '2026-12-11' }, // est bench = 1.0098 -> dd from 1.1 = -8.2%, shallower than closed -10%
  };
  const ddNotBreached = Lib.computeDrawdownSummary(mddPaper, portFlat, new Date('2026-12-11T10:30:00+08:00'));
  assert.strictEqual(ddNotBreached.includesEstimate, true);
  assert.strictEqual(ddNotBreached.paperEstimated, false, 'shallow intraday dip must not flag paperEstimated');
  assert.strictEqual(ddNotBreached.benchEstimated, false, 'shallow intraday dip must not flag benchEstimated');
  approxEqual(ddNotBreached.paper.mdd, ddNotBreached.closed.paper.mdd, 1e-12);
  approxEqual(ddNotBreached.bench.mdd, ddNotBreached.closed.bench.mdd, 1e-12);

  // 31. CSS .metrics[hidden] & non-blocking Google Fonts loading
  const styleContent = [...html.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/gi)].map((m) => m[1]).join('\n');
  assert(
    /\.metrics\[hidden\][\s\S]*?\{[^}]*display\s*:\s*none\b/i.test(styleContent),
    '<style> must declare display: none for .metrics[hidden]'
  );
  const headHtml = html.slice(html.indexOf('<head>'), html.indexOf('</head>'));
  assert(
    /<link[^>]*href="https:\/\/fonts\.googleapis\.com\/css2\?family=Geist:wght@300;400;500&display=swap"[^>]*media="print"[^>]*onload="this\.media='all'"/i.test(headHtml),
    '<head> must load Google Fonts non-blockingly via media="print" + onload'
  );
  assert(
    /<noscript>\s*<link[^>]*href="https:\/\/fonts\.googleapis\.com\/css2\?family=Geist:wght@300;400;500&display=swap"[^>]*rel="stylesheet"[^>]*>\s*<\/noscript>/i.test(headHtml),
    '<head> must include <noscript> stylesheet fallback for Google Fonts'
  );
  assert(
    styleContent.includes('font-variant-numeric: tabular-nums') && styleContent.includes('sans-serif'),
    '<style> must retain tabular-nums and sans-serif fallback'
  );

  // 32. Long holiday (7+ calendar days) natural range slicing for 1w (both intraday estimate & formal close)
  const longHolidayPaper = {
    ...PAPER,
    inception_date: '2026-08-03',
    nav: [
      { date: '2026-08-03', total: 1000000, nav: 1.00, bench_nav: 1.00, bench300_nav: 1.00, excess: 0 },
      { date: '2026-09-29', total: 1050000, nav: 1.05, bench_nav: 1.03, bench300_nav: 1.02, excess: 0.02 },
      { date: '2026-09-30', total: 1060000, nav: 1.06, bench_nav: 1.04, bench300_nav: 1.03, excess: 0.02 },
    ],
  };
  // 32a. First trading day after 8-day National Day holiday (2026-10-08 intraday estimate, matching CN_MARKET_HOLIDAYS)
  const postHolidayPort = {
    allFailed: false,
    isValuationComplete: true,
    portfolioQuoteDate: '2026-10-08',
    latestQuoteDate: '2026-10-08',
    totalAsset: 1081200, // +2% vs 2026-09-30 (1.06 -> 1.0812)
    etfItem: { hasQuote: true, dayPct: 0.01, quoteDate: '2026-10-08', timestamp: '20261008103000' },
    bench300Quote: { changePct: 0.015, quoteDate: '2026-10-08', timestamp: '20261008103000' },
  };
  const sHolidayEst = Lib.buildDailySeries(longHolidayPaper, postHolidayPort, new Date('2026-10-08T10:30:00+08:00'), '1w');
  assert.strictEqual(sHolidayEst.isInsufficient, false, 'post-holiday 1w must not be marked insufficient');
  assert.strictEqual(sHolidayEst.points.length, 2, 'post-holiday intraday 1w must have >= 2 points (pre-holiday close + today est)');
  assert.strictEqual(sHolidayEst.points[0].date, '2026-09-30');
  assert.strictEqual(sHolidayEst.points[0].isEstimated, false);
  approxEqual(sHolidayEst.points[0].paperPct, 0, 1e-9, 'pre-holiday baseline rebased to 0');
  assert.strictEqual(sHolidayEst.points[1].date, '2026-10-08');
  assert.strictEqual(sHolidayEst.points[1].isEstimated, true);
  approxEqual(sHolidayEst.points[1].paperPct, 0.02, 1e-6, 'post-holiday intraday estimate shows real +2% return');
  approxEqual(sHolidayEst.points[1].benchPct, 0.01, 1e-6, 'post-holiday bench estimate shows +1%');
  approxEqual(sHolidayEst.points[1].bench300Pct, 0.015, 1e-6, 'post-holiday bench300 estimate shows +1.5%');

  // 32b. First trading day after 12-day Spring Festival holiday (formal close)
  const springPaper = {
    ...longHolidayPaper,
    nav: [
      ...longHolidayPaper.nav,
      { date: '2027-02-05', total: 1100000, nav: 1.10, bench_nav: 1.08, bench300_nav: 1.05, excess: 0.02 },
      { date: '2027-02-17', total: 1133000, nav: 1.133, bench_nav: 1.0908, bench300_nav: 1.071, excess: 0.0422 },
    ],
  };
  const sSpringClose = Lib.buildDailySeries(springPaper, postHolidayPort, new Date('2027-02-17T18:00:00+08:00'), '1w');
  assert.strictEqual(sSpringClose.isInsufficient, false);
  assert.strictEqual(sSpringClose.points.length, 2, '12-day holiday close 1w must have 2 points');
  assert.strictEqual(sSpringClose.points[0].date, '2027-02-05');
  assert.strictEqual(sSpringClose.points[1].date, '2027-02-17');
  approxEqual(sSpringClose.points[0].paperPct, 0, 1e-9);
  approxEqual(sSpringClose.points[1].paperPct, 0.03, 1e-9, 'post-Spring Festival formal close shows real +3% return');

  // 33. SVG display="none" layers & CSI 300 crosshair dots markup + pointKey / findPointIndexByKey
  const chartWith300 = Lib.renderChartModel('1w', paper300, portFull, {}, closedRef);
  for (const cls of [
    'chart-pin-layer',
    'chart-crosshair',
    'chart-range-layer',
    'chart-mdd-band-layer',
    'chart-mdd-dots-layer',
  ]) {
    assert(
      new RegExp(`<g[^>]*class="${cls}"[^>]*display="none"`).test(chartWith300.svgHtml),
      `SVG parent <g class="${cls}"> must hide via display="none"`
    );
  }
  assert(!chartWith300.svgHtml.includes('visibility="hidden"'), 'Chart SVG must not use visibility="hidden"');
  assert(
    chartWith300.svgHtml.includes('class="chart-dot-bench300"') &&
    chartWith300.svgHtml.includes('class="chart-dot-start-bench300"'),
    'Crosshair SVG must render .chart-dot-bench300 and .chart-dot-start-bench300 when CSI 300 data exists'
  );

  assert.strictEqual(Lib.pointKey('today', { time: '1000', label: '10:00' }), '1000');
  assert.strictEqual(Lib.pointKey('1w', { date: '2026-12-22', isEstimated: true }), '2026-12-22',
    'Daily pointKey must omit :est suffix for smooth est -> formal close transition');
  assert.strictEqual(Lib.pointKey('1w', { date: '2026-12-22', isEstimated: false }), '2026-12-22');
  assert.strictEqual(
    Lib.findPointIndexByKey('1w', [{ date: '2026-12-21' }, { date: '2026-12-22', isEstimated: false }], '2026-12-22'),
    1
  );
  assert.strictEqual(
    Lib.findPointIndexByKey('1w', [{ date: '2026-12-21' }, { date: '2026-12-22' }], '2026-12-10'),
    -1
  );

  // 34. End-to-end interactive UI controller tests in Node vm with lightweight DOM stub
  await testInteractiveDomController(html, PAPER);

  // 38. Round-6 regression: in-flight quotesRunner/minutesRunner during onReloadApplied holdings change + mobile .metric wrap
  {
    assert(
      html.includes('getRunnerPhaseKey') &&
      html.includes('Lib.createPhaseAwareRunner(runFetchQuotesOnce, null, getRunnerPhaseKey)') &&
      html.includes('Lib.createPhaseAwareRunner(runFetchAllMinutesOnce, null, getRunnerPhaseKey)'),
      'quotesRunner and minutesRunner must include state.paperEpoch in their runner phase key'
    );
    const mobileBlockStart = html.indexOf('@media (max-width: 639px)');
    const mobileBlockEnd = html.indexOf('@media (prefers-reduced-motion: reduce)', mobileBlockStart);
    const mobileCss = html.slice(mobileBlockStart, mobileBlockEnd);
    assert(
      mobileCss.includes('.metric {') &&
      mobileCss.includes('white-space: normal;') &&
      mobileCss.includes('flex-wrap: wrap;'),
      'Mobile media query must allow .metric / .metric-note to wrap without horizontal overflow'
    );

    const tradingClock = new Date('2026-12-25T14:30:00+08:00');
    const paperBeforeReload = {
      as_of: '2026-12-24',
      cash: 100000,
      initial_capital: 1000000,
      latest_nav: { date: '2026-12-24', total: 1022819.43, paper_pct: 0.0228, bench_pct: 0.01 },
      nav: [
        { date: '2026-12-08', total: 1000000, paper_pct: 0, bench_pct: 0, bench300_pct: 0 },
        { date: '2026-12-24', total: 1022819.43, paper_pct: 0.0228, bench_pct: 0.01, bench300_pct: 0.005 },
      ],
      etf: { code: '515080', name: '红利 ETF', shares: 10000, cost: 1.5, initial_shares: 10000, dividends_cash: 0 },
      holdings: [
        { code: '600256', name: '广汇能源', shares: 10000, cost: 6.0, initial_shares: 10000, dividends_cash: 0 },
        { code: '601088', name: '中国神华', shares: 5000, cost: 40.0, initial_shares: 5000, dividends_cash: 0 },
      ],
    };
    const paperAfterReload = {
      ...paperBeforeReload,
      etf: { ...paperBeforeReload.etf, shares: 0 },
      holdings: [
        { code: '601088', name: '中国神华', shares: 5000, cost: 40.0, initial_shares: 5000, dividends_cash: 0 },
        { code: '601398', name: '工商银行', shares: 5000, cost: 6.5, initial_shares: 5000, dividends_cash: 0 },
      ],
    };

    const simState = {
      paper: paperBeforeReload,
      paperEpoch: 0,
      quoteRequestSeq: 0,
      latestAppliedQuoteSeq: 0,
      minuteRequestSeq: 0,
      latestAppliedMinuteSeq: 0,
      inFlightQuoteCount: 0,
      inFlightMinuteCount: 0,
      hasLoadedQuotes: true,
      quoteState: { quotes: {}, refreshFailed: false, partialRefreshFailed: false, lastSuccessAt: null, lastAttemptAt: null },
      quotes: {},
      minuteCache: Lib.createMinuteCache(),
      minutes: {},
    };
    const getRunnerKey = (d) => `${Lib.getSessionPhaseKey(d)}#e${simState.paperEpoch}`;

    const quoteReqs = [];
    const quotesRunnerSim = Lib.createPhaseAwareRunner(() => {
      const reqEpoch = simState.paperEpoch;
      const reqSeq = ++simState.quoteRequestSeq;
      const syms = Lib.getTrackedSymbols(simState.paper).map((s) => s.code);
      simState.inFlightQuoteCount += 1;
      const def = createDeferred();
      quoteReqs.push({ reqEpoch, reqSeq, syms, def });
      return def.promise.then((incoming) => {
        simState.inFlightQuoteCount = Math.max(0, simState.inFlightQuoteCount - 1);
        if (!Lib.shouldApplyAsyncResponse(
          { epoch: reqEpoch, seq: reqSeq },
          { epoch: simState.paperEpoch, latestAppliedSeq: simState.latestAppliedQuoteSeq }
        )) {
          return { applied: false, reqEpoch };
        }
        simState.latestAppliedQuoteSeq = reqSeq;
        const allowed = Lib.getTrackedSymbols(simState.paper).map((s) => s.code);
        simState.quoteState = Lib.applyQuotePollResult(simState.quoteState, incoming, allowed, tradingClock, true);
        simState.quotes = simState.quoteState.quotes;
        return { applied: true, reqEpoch };
      });
    }, () => tradingClock, getRunnerKey);

    const minuteReqs = [];
    const minutesRunnerSim = Lib.createPhaseAwareRunner(() => {
      const reqEpoch = simState.paperEpoch;
      const reqSeq = ++simState.minuteRequestSeq;
      const syms = Lib.getTrackedSymbols(simState.paper).map((s) => s.code);
      simState.inFlightMinuteCount += 1;
      const def = createDeferred();
      minuteReqs.push({ reqEpoch, reqSeq, syms, def });
      return def.promise.then((batchItems) => {
        simState.inFlightMinuteCount = Math.max(0, simState.inFlightMinuteCount - 1);
        const allowed = Lib.getTrackedSymbols(simState.paper).map((s) => s.code);
        const commitRes = Lib.commitMinuteBatch(
          simState.minuteCache,
          batchItems,
          { epoch: reqEpoch, seq: reqSeq },
          { epoch: simState.paperEpoch, latestAppliedSeq: simState.latestAppliedMinuteSeq },
          allowed
        );
        if (!commitRes.applied) {
          return { applied: false, reqEpoch };
        }
        simState.latestAppliedMinuteSeq = commitRes.latestAppliedSeq;
        simState.minutes = simState.minuteCache.getForQuotes(simState.quotes).minutes;
        return { applied: true, reqEpoch };
      });
    }, () => tradingClock, getRunnerKey);

    // 1) Start in-flight quote & minute requests during trading session (epoch 0, old symbols)
    const pOldQuote = quotesRunnerSim.run(tradingClock);
    const pOldMinute = minutesRunnerSim.run(tradingClock);
    assert.strictEqual(quoteReqs.length, 1);
    assert.strictEqual(minuteReqs.length, 1);
    assert(quoteReqs[0].syms.includes('600256') && !quoteReqs[0].syms.includes('601398'));

    // 2) While both are in-flight, data.js hot-reloads with changed holdings (removes 600256, adds 601398, etf.shares=0)
    const symDiff = Lib.diffPaperSymbols(simState.paper, paperAfterReload);
    const trackedChanged = Lib.hasTrackedSymbolsChanged(symDiff);
    assert.strictEqual(trackedChanged, true);
    const hadInFlightQuotes = simState.inFlightQuoteCount > 0;
    const hadInFlightMinutes = simState.inFlightMinuteCount > 0;
    simState.paper = paperAfterReload;
    simState.paperEpoch += 1;
    simState.latestAppliedQuoteSeq = 0;
    simState.latestAppliedMinuteSeq = 0;

    const backfill = Lib.planReloadBackfill(
      symDiff,
      simState.paper,
      simState.quotes,
      simState.minutes,
      simState.hasLoadedQuotes,
      {
        invalidatedInFlightQuotes: trackedChanged && hadInFlightQuotes,
        invalidatedInFlightMinutes: trackedChanged && hadInFlightMinutes,
      }
    );
    assert.strictEqual(backfill.needQuotes, true);

    const pBackfillQuote = quotesRunnerSim.run(tradingClock);
    assert.notStrictEqual(pBackfillQuote, pOldQuote, 'epoch-changed backfill must NOT be swallowed by epoch-0 in-flight quote');
    assert.strictEqual(quotesRunnerSim.hasPending(), true);
    const pBackfillMinute = minutesRunnerSim.run(tradingClock);
    assert.notStrictEqual(pBackfillMinute, pOldMinute, 'epoch-changed backfill must NOT be swallowed by epoch-0 in-flight minute');
    assert.strictEqual(minutesRunnerSim.hasPending(), true);

    // 3) Old epoch-0 quote resolves -> discarded -> runner immediately launches epoch-1 quote with 601398
    quoteReqs[0].def.resolve({
      '600256': { code: '600256', price: 6.2, prevClose: 6.0, changePct: 0.0333, timestamp: '20261225143000' },
      '601088': { code: '601088', price: 41.0, prevClose: 40.0, changePct: 0.025, timestamp: '20261225143000' },
      '515080': { code: '515080', price: 1.55, prevClose: 1.5, changePct: 0.0333, timestamp: '20261225143000' },
      '510300': { code: '510300', price: 4.1, prevClose: 4.0, changePct: 0.025, timestamp: '20261225143000' },
    });
    const oldQuoteRes = await pOldQuote;
    assert.strictEqual(oldQuoteRes.applied, false, 'stale epoch-0 quote response must be discarded');
    assert.strictEqual(quoteReqs.length, 2, 'quotesRunner must launch epoch-1 quote request after epoch-0 settles');
    assert.strictEqual(quoteReqs[1].reqEpoch, 1);
    assert(quoteReqs[1].syms.includes('601398') && !quoteReqs[1].syms.includes('600256'));

    // 4) Epoch-1 quote resolves -> applied -> portfolio & ribbon are complete without missing quotes
    quoteReqs[1].def.resolve({
      '601088': { code: '601088', price: 41.0, prevClose: 40.0, changePct: 0.025, timestamp: '20261225143005' },
      '601398': { code: '601398', price: 6.8, prevClose: 6.5, changePct: 0.0462, timestamp: '20261225143005' },
      '515080': { code: '515080', price: 1.55, prevClose: 1.5, changePct: 0.0333, timestamp: '20261225143005' },
      '510300': { code: '510300', price: 4.1, prevClose: 4.0, changePct: 0.025, timestamp: '20261225143005' },
    });
    const newQuoteRes = await pBackfillQuote;
    assert.strictEqual(newQuoteRes.applied, true);
    const portAfterBackfill = Lib.computePortfolio(simState.paper, simState.quotes, tradingClock);
    assert.strictEqual(portAfterBackfill.hasMissingQuotes, false, '601398 must be quoted after epoch-1 backfill');
    assert.strictEqual(portAfterBackfill.items.length, 2, 'zero-share ETF must not be rendered in portfolio.items');
    assert(portAfterBackfill.items.some((it) => it.code === '601398' && it.hasQuote));
    assert(!portAfterBackfill.items.some((it) => it.code === '515080'));
    assert.strictEqual(Lib.resolveLiveSummary(simState.paper, portAfterBackfill, tradingClock).mode, 'live');

    // 5) Old epoch-0 minute batch resolves -> rejected -> runner launches epoch-1 minute batch for 601398
    minuteReqs[0].def.resolve([
      { code: '600256', date: '2026-12-25', points: [{ time: '14:30', price: 6.2 }] },
      { code: '601088', date: '2026-12-25', points: [{ time: '14:30', price: 41.0 }] },
    ]);
    const oldMinRes = await pOldMinute;
    assert.strictEqual(oldMinRes.applied, false, 'stale epoch-0 minute batch must be rejected');
    assert.strictEqual(minuteReqs.length, 2, 'minutesRunner must launch epoch-1 minute request after epoch-0 settles');
    assert.strictEqual(minuteReqs[1].reqEpoch, 1);
    assert(minuteReqs[1].syms.includes('601398') && !minuteReqs[1].syms.includes('600256'));

    minuteReqs[1].def.resolve([
      { code: '601088', date: '2026-12-25', points: [{ time: '14:30', price: 41.0 }] },
      { code: '601398', date: '2026-12-25', points: [{ time: '14:30', price: 6.8 }] },
      { code: '515080', date: '2026-12-25', points: [{ time: '14:30', price: 1.55 }] },
      { code: '510300', date: '2026-12-25', points: [{ time: '14:30', price: 4.1 }] },
    ]);
    const newMinRes = await pBackfillMinute;
    assert.strictEqual(newMinRes.applied, true);
    assert(simState.minutes['601398'] && simState.minutes['601398'].points.length === 1);
    assert(!simState.minutes['600256']);
  }

  // 39. Issue #23 Phase-1 merge-gap regressions
  // 39a. Production holdings decoupling mutations (in-memory clones of PROD_PAPER / holdingsRaw)
  {
    const cloneJson = (obj) => JSON.parse(JSON.stringify(obj));
    const buildMutation = (name, mutateFn) => {
      const mPaper = cloneJson(PROD_PAPER);
      const mHoldings = cloneJson(holdingsRaw);
      const mEvents = cloneJson(eventsRaw);
      mutateFn(mPaper, mHoldings, mEvents);
      assertProductionPaperContract(Lib, mPaper, mHoldings, mEvents, name);
    };

    // (1) Remove 1 stock
    buildMutation('remove-one-stock', (mp, mh) => {
      if (mp.holdings.length > 0) {
        mp.holdings.pop();
        mh.holdings.pop();
      }
    });

    // (2) Sell 601919
    buildMutation('sell-601919', (mp, mh) => {
      mp.holdings = mp.holdings.filter((h) => h.code !== '601919');
      mh.holdings = mh.holdings.filter((h) => h.code !== '601919');
    });

    // (3) Buy 600519
    buildMutation('buy-600519', (mp, mh) => {
      if (!mp.holdings.some((h) => h.code === '600519')) {
        mp.holdings.push({
          code: '600519',
          name: '贵州茅台',
          shares: 100,
          cost: 1500.0,
          cost_amount: 150000.0,
          buy_date: '2026-12-28',
          initial_shares: 100,
          dividends_cash: 0.0,
          cost_amount: 150000.0,
          industry: '酒、饮料和精制茶制造业',
          industry_code: 'C15',
          industry_raw: 'C15酒、饮料和精制茶制造业',
        });
        mh.holdings.push({
          code: '600519',
          name: '贵州茅台',
          shares: 100,
          cost: 1500.0,
          buy_date: '2026-12-28',
        });
      }
    });

    // (4) etf.shares = 0 (zero-share ETF)
    buildMutation('zero-etf-shares', (mp, mh, me) => {
      const etfExtra = me
        .filter((e) => String(e.code).trim() === mp.etf.code)
        .reduce((acc, e) => acc + Number(e.extra_shares || 0), 0);
      mp.etf.shares = 0;
      mp.etf.initial_shares = 0 - etfExtra;
      mh.etf_shares = 0;
    });

    // (5) 0 stocks, ETF only
    buildMutation('zero-stocks-etf-only', (mp, mh) => {
      mp.holdings = [];
      mh.holdings = [];
    });

    // (6) All-cash empty portfolio (0 stocks & etf.shares = 0)
    buildMutation('all-cash-empty', (mp, mh, me) => {
      const etfExtra = me
        .filter((e) => String(e.code).trim() === mp.etf.code)
        .reduce((acc, e) => acc + Number(e.extra_shares || 0), 0);
      mp.holdings = [];
      mh.holdings = [];
      mp.etf.shares = 0;
      mp.etf.initial_shares = 0 - etfExtra;
      mh.etf_shares = 0;
      mp.cash = 1000000;
      mh.cash = 1000000;
    });
  }

  // 39b. Stale quotes & lunch/post-close consistency between resolveLiveSummary and computeHeroRangeSummary
  {
    const alignPaper = {
      ...PAPER,
      initial_capital: 1000000,
      cash: 100000,
      etf: { code: '515080', name: '中证红利ETF', shares: 100000, cost: 1.5, initial_shares: 100000, dividends_cash: 0 },
      holdings: [
        { code: '601919', name: '中远海控', shares: 50000, cost: 15.0, initial_shares: 50000, dividends_cash: 0 },
      ],
      nav: [
        { date: '2026-12-08', stock_value: 750000, etf_value: 150000, cash: 100000, total: 1000000, nav: 1.0, h00922: 12000, bench_nav: 1.0, h00300: 6000, bench300_nav: 1.0 },
        { date: '2026-12-24', stock_value: 760000, etf_value: 155000, cash: 100000, total: 1015000, nav: 1.015, h00922: 12120, bench_nav: 1.01, h00300: 6030, bench300_nav: 1.005 },
        { date: '2026-12-25', stock_value: 770000, etf_value: 161186.23, cash: 100000, total: 1031186.23, nav: 1.0312, h00922: 12240, bench_nav: 1.02, h00300: 6060, bench300_nav: 1.01 },
      ],
      latest_nav: { date: '2026-12-25', total: 1031186.23, nav: 1.0312, bench_nav: 1.02, bench300_nav: 1.01 },
    };

    const makeAlignedQuotes = (yyyymmdd, hhmmss, stockPrice, etfPrice) => ({
      '601919': { code: '601919', name: '中远海控', price: stockPrice, prevClose: 15.4, changePct: stockPrice / 15.4 - 1, timestamp: `${yyyymmdd}${hhmmss}` },
      '515080': { code: '515080', name: '中证红利ETF', price: etfPrice, prevClose: 1.61, changePct: etfPrice / 1.61 - 1, timestamp: `${yyyymmdd}${hhmmss}` },
      '510300': { code: '510300', name: '沪深300ETF', price: 4.08, prevClose: 4.0, changePct: 0.02, timestamp: `${yyyymmdd}${hhmmss}` },
    });

    // Stale 2026-12-25 close quotes (deliberately different totalAsset = 1,045,000 vs official lastNav.total = 1,031,186.23)
    const stalePrevPort = Lib.computePortfolio(alignPaper, makeAlignedQuotes('20261225', '150000', 15.7, 1.6));
    approxEqual(stalePrevPort.totalAsset, 1045000, 1e-6);

    // Weekday holiday / cross-day stale quotes at 10:30 (trading), 12:00 (lunch), 16:00 (post-close)
    for (const iso of ['2026-12-28T10:30:00+08:00', '2026-12-28T12:00:00+08:00', '2026-12-28T16:00:00+08:00']) {
      const t = new Date(iso);
      const live = Lib.resolveLiveSummary(alignPaper, stalePrevPort, t);
      const hero = Lib.computeHeroRangeSummary(alignPaper, stalePrevPort, t, 'since');
      assert.strictEqual(live.mode, 'fallback_nav', `stale quote at ${iso} must fallback_nav`);
      approxEqual(live.totalAsset, 1031186.23, 1e-6, `stale quote at ${iso} must use lastNav.total`);
      assert(!live.note.includes('等待今日报价'), `confirmed stale quote at ${iso} must not falsely say 等待今日报价`);
      approxEqual(
        hero.netCapitalPnl + hero.initialCapital,
        live.totalAsset,
        1e-6,
        `hero netCapitalPnl + initialCapital must match resolveLiveSummary().totalAsset at ${iso}`
      );
    }

    // Weekend & pre-open with adjacent previous trading day's closing quotes (already booked into lastNav) must stay live
    for (const iso of ['2026-12-26T10:00:00+08:00', '2026-12-28T09:00:00+08:00']) {
      const t = new Date(iso);
      const live = Lib.resolveLiveSummary(alignPaper, stalePrevPort, t);
      const hero = Lib.computeHeroRangeSummary(alignPaper, stalePrevPort, t, 'since');
      assert.strictEqual(live.mode, 'live', `adjacent weekend/pre-open at ${iso} must stay live`);
      assert.notStrictEqual(live.dayChangeTotal, null, `adjacent weekend/pre-open at ${iso} must preserve dayChangeTotal`);
      approxEqual(live.totalAsset, stalePrevPort.totalAsset, 1e-6);
      approxEqual(
        hero.netCapitalPnl + hero.initialCapital,
        live.totalAsset,
        1e-6,
        `hero netCapitalPnl + initialCapital must match resolveLiveSummary().totalAsset at ${iso}`
      );
    }

    // Post-holiday pre-open (2027-01-04 09:00 after 2027-01-01 New Year holiday) holding 2026-12-31 close quotes & booked nav must stay live
    {
      const holidayPaper = {
        ...alignPaper,
        nav: [
          ...alignPaper.nav,
          { date: '2026-12-31', stock_value: 785000, etf_value: 160000, cash: 100000, total: 1045000, nav: 1.045, h00922: 12300, bench_nav: 1.025, h00300: 6090, bench300_nav: 1.015 },
        ],
        latest_nav: { date: '2026-12-31', total: 1045000, nav: 1.045, bench_nav: 1.025, bench300_nav: 1.015 },
      };
      const dec31ClosePort = Lib.computePortfolio(holidayPaper, makeAlignedQuotes('20261231', '150000', 15.7, 1.6));
      const postHolidayPreOpen = new Date('2027-01-04T09:00:00+08:00');
      const liveHol = Lib.resolveLiveSummary(holidayPaper, dec31ClosePort, postHolidayPreOpen);
      const heroHol = Lib.computeHeroRangeSummary(holidayPaper, dec31ClosePort, postHolidayPreOpen, 'since');
      assert.strictEqual(liveHol.mode, 'live', 'post-holiday pre-open with adjacent 2026-12-31 close must stay live');
      assert.notStrictEqual(liveHol.dayChangeTotal, null, 'post-holiday pre-open must preserve dayChangeTotal');
      approxEqual(liveHol.totalAsset, dec31ClosePort.totalAsset, 1e-6);
      approxEqual(heroHol.netCapitalPnl + heroHol.initialCapital, liveHol.totalAsset, 1e-6);

      // Skipping an actual trading day (2027-01-04 missed -> 2027-01-05 09:00 pre-open still holding 2026-12-31) must fallback_nav
      const missedDayPreOpen = new Date('2027-01-05T09:00:00+08:00');
      const liveMissed = Lib.resolveLiveSummary(holidayPaper, dec31ClosePort, missedDayPreOpen);
      const heroMissed = Lib.computeHeroRangeSummary(holidayPaper, dec31ClosePort, missedDayPreOpen, 'since');
      assert.strictEqual(liveMissed.mode, 'fallback_nav', 'pre-open skipping an actual trading day must fallback_nav');
      approxEqual(liveMissed.totalAsset, 1045000, 1e-6);
      approxEqual(heroMissed.netCapitalPnl + heroMissed.initialCapital, liveMissed.totalAsset, 1e-6);
    }

    // Quote strictly older than lastNav.date (2026-12-24 < 2026-12-25)
    const olderThanNavPort = Lib.computePortfolio(alignPaper, makeAlignedQuotes('20261224', '150000', 15.2, 1.55));
    for (const iso of ['2026-12-25T16:00:00+08:00', '2026-12-28T16:00:00+08:00']) {
      const t = new Date(iso);
      const live = Lib.resolveLiveSummary(alignPaper, olderThanNavPort, t);
      const hero = Lib.computeHeroRangeSummary(alignPaper, olderThanNavPort, t, 'since');
      assert.strictEqual(live.mode, 'fallback_nav', `quoteDate < lastNav.date at ${iso} must fallback_nav`);
      approxEqual(live.totalAsset, 1031186.23, 1e-6);
      approxEqual(hero.netCapitalPnl + hero.initialCapital, live.totalAsset, 1e-6);
    }

    // Normal trading day lunch 12:00 and post-close 16:00 before NAV booked (quoteDate === todayStr > lastNav.date)
    const freshTodayPort = Lib.computePortfolio(alignPaper, makeAlignedQuotes('20261228', '113000', 15.8, 1.62));
    const lunchNow = new Date('2026-12-28T12:00:00+08:00');
    const liveLunch = Lib.resolveLiveSummary(alignPaper, freshTodayPort, lunchNow);
    const heroLunch = Lib.computeHeroRangeSummary(alignPaper, freshTodayPort, lunchNow, 'since');
    const seriesLunch = Lib.buildSinceSeries(alignPaper, freshTodayPort, lunchNow);
    assert.strictEqual(liveLunch.mode, 'live', 'normal trading day lunch 12:00 must remain live');
    approxEqual(liveLunch.totalAsset, freshTodayPort.totalAsset, 1e-6);
    approxEqual(heroLunch.netCapitalPnl + heroLunch.initialCapital, liveLunch.totalAsset, 1e-6);
    assert.strictEqual(seriesLunch.points[seriesLunch.points.length - 1].isEstimated, true, 'normal lunch retains today estimate point');

    const freshClosePort = Lib.computePortfolio(alignPaper, makeAlignedQuotes('20261228', '150003', 15.9, 1.63));
    const postCloseNow = new Date('2026-12-28T16:00:00+08:00');
    const livePostClose = Lib.resolveLiveSummary(alignPaper, freshClosePort, postCloseNow);
    const heroPostClose = Lib.computeHeroRangeSummary(alignPaper, freshClosePort, postCloseNow, 'since');
    const seriesPostClose = Lib.buildSinceSeries(alignPaper, freshClosePort, postCloseNow);
    assert.strictEqual(livePostClose.mode, 'live', 'post-close unbooked today quotes must remain live');
    approxEqual(livePostClose.totalAsset, freshClosePort.totalAsset, 1e-6);
    approxEqual(heroPostClose.netCapitalPnl + heroPostClose.initialCapital, livePostClose.totalAsset, 1e-6);
    assert.strictEqual(seriesPostClose.points[seriesPostClose.points.length - 1].isEstimated, true, 'post-close unbooked retains close estimate point');
  }

  // 39c. Post-close dual-benchmark confirmation (515080 including zero-share ETF + 510300)
  {
    const okState = { refreshFailed: false, partialRefreshFailed: false };
    const confirmClock = new Date('2026-12-28T15:05:00+08:00');
    const zeroEtfDualPaper = {
      ...PAPER,
      etf: { ...PAPER.etf, shares: 0 },
      holdings: [{ code: '601919', name: '中远海控', shares: 2700, cost: 18.0, initial_shares: 2700, dividends_cash: 0 }],
    };
    const baseDualQuotes = {
      '601919': { code: '601919', name: '中远海控', price: 18.5, prevClose: 18.0, changePct: 0.5 / 18.0, timestamp: '20261228150000' },
      '515080': { code: '515080', name: '中证红利ETF', price: 1.60, prevClose: 1.58, changePct: 0.02 / 1.58, timestamp: '20261228150000' },
      '510300': { code: '510300', name: '沪深300ETF', price: 4.10, prevClose: 4.05, changePct: 0.05 / 4.05, timestamp: '20261228150000' },
    };

    // Complete dual-benchmark closing quotes -> true
    assert.strictEqual(
      Lib.isPostCloseQuoteConfirmed(Lib.computePortfolio(zeroEtfDualPaper, baseDualQuotes), okState, confirmClock, zeroEtfDualPaper),
      true,
      'complete holding + 515080 (zero-share) + 510300 closing quotes must confirm'
    );

    // 515080 missing / 14:59 / previous-day close -> false
    const no515080 = { '601919': baseDualQuotes['601919'], '510300': baseDualQuotes['510300'] };
    assert.strictEqual(
      Lib.isPostCloseQuoteConfirmed(Lib.computePortfolio(zeroEtfDualPaper, no515080), okState, confirmClock, zeroEtfDualPaper),
      false,
      'missing 515080 when etf.shares === 0 must NOT confirm post-close'
    );
    const pre515080 = { ...baseDualQuotes, '515080': { ...baseDualQuotes['515080'], timestamp: '20261228145900' } };
    assert.strictEqual(
      Lib.isPostCloseQuoteConfirmed(Lib.computePortfolio(zeroEtfDualPaper, pre515080), okState, confirmClock, zeroEtfDualPaper),
      false,
      '515080 stuck at 14:59 must NOT confirm post-close'
    );
    const old515080 = { ...baseDualQuotes, '515080': { ...baseDualQuotes['515080'], timestamp: '20261225150000' } };
    assert.strictEqual(
      Lib.isPostCloseQuoteConfirmed(Lib.computePortfolio(zeroEtfDualPaper, old515080), okState, confirmClock, zeroEtfDualPaper),
      false,
      'previous-day 515080 close must NOT confirm post-close'
    );

    // 510300 missing / 14:59 / previous-day close on paper with bench300_nav -> false
    const no510300 = { '601919': baseDualQuotes['601919'], '515080': baseDualQuotes['515080'] };
    assert.strictEqual(
      Lib.isPostCloseQuoteConfirmed(Lib.computePortfolio(zeroEtfDualPaper, no510300), okState, confirmClock, zeroEtfDualPaper),
      false,
      'missing 510300 when paper has bench300_nav must NOT confirm post-close'
    );
    const pre510300 = { ...baseDualQuotes, '510300': { ...baseDualQuotes['510300'], timestamp: '20261228145900' } };
    assert.strictEqual(
      Lib.isPostCloseQuoteConfirmed(Lib.computePortfolio(zeroEtfDualPaper, pre510300), okState, confirmClock, zeroEtfDualPaper),
      false,
      '510300 stuck at 14:59 must NOT confirm post-close'
    );
    const old510300 = { ...baseDualQuotes, '510300': { ...baseDualQuotes['510300'], timestamp: '20261225150000' } };
    assert.strictEqual(
      Lib.isPostCloseQuoteConfirmed(Lib.computePortfolio(zeroEtfDualPaper, old510300), okState, confirmClock, zeroEtfDualPaper),
      false,
      'previous-day 510300 close must NOT confirm post-close'
    );

    // Legacy paper without bench300_nav / h00300 and without bench300Quote must NOT be falsely blocked
    const legacyNo300Paper = {
      ...zeroEtfDualPaper,
      nav: [
        { date: '2026-12-08', total: 1000000, nav: 1.0, bench_nav: 1.0, excess: 0 },
        { date: '2026-12-25', total: 1030000, nav: 1.03, bench_nav: 1.01, excess: 0.02 },
      ],
    };
    assert.strictEqual(
      Lib.isPostCloseQuoteConfirmed(Lib.computePortfolio(legacyNo300Paper, no510300), okState, confirmClock, legacyNo300Paper),
      true,
      'legacy paper without bench300_nav must confirm without 510300 quote'
    );
  }

  // 39d. Pending ex-dividend day drawdown & daily estimate protection
  {
    const exDivDay = new Date('2026-12-28T10:30:00+08:00');
    const pendingDdPaper = {
      ...PAPER,
      cash: 100000,
      etf: { code: '515080', name: '中证红利ETF', shares: 100000, cost: 1.5, initial_shares: 100000, dividends_cash: 0 },
      holdings: [
        { code: '601919', name: '中远海控', shares: 50000, cost: 15.0, initial_shares: 50000, dividends_cash: 0 },
      ],
      nav: [
        { date: '2026-12-08', total: 1000000, nav: 1.0, bench_nav: 1.0, bench300_nav: 1.0 },
        { date: '2026-12-24', total: 1050000, nav: 1.05, bench_nav: 1.02, bench300_nav: 1.01 },
        { date: '2026-12-25', total: 1040000, nav: 1.04, bench_nav: 1.015, bench300_nav: 1.005 },
      ],
      events: [],
      pending_events: [
        { code: '601919', name: '中远海控', ex_date: '2026-12-28', cash_per_share: 1.6, tax_rate: 0.1, net_cash: 72000, extra_shares: 0 },
      ],
    };

    // Simulate ex-dividend price drop (-8% totalAsset gap before cash dividend is booked)
    const exDivQuotes = {
      '601919': { code: '601919', name: '中远海控', price: 14.0, prevClose: 15.6, changePct: 14.0 / 15.6 - 1, timestamp: '20261228103000' },
      '515080': { code: '515080', name: '中证红利ETF', price: 1.60, prevClose: 1.60, changePct: 0, timestamp: '20261228103000' },
      '510300': { code: '510300', name: '沪深300ETF', price: 4.05, prevClose: 4.05, changePct: 0, timestamp: '20261228103000' },
    };
    const exDivPort = Lib.computePortfolio(pendingDdPaper, exDivQuotes, exDivDay);

    // Pending banner / notice still active
    const activePendingList = Lib.resolvePendingEvents(pendingDdPaper, exDivDay);
    assert.strictEqual(activePendingList.length, 1, 'pending ex-div event must stay active for UI notices');
    assert(Lib.formatPendingEventsNotice(activePendingList).includes('今日除息'), 'pending notice text must remain intact');

    // buildSinceSeries & buildDailySeries must NOT append estimated point on pending ex-dividend day
    const sincePending = Lib.buildSinceSeries(pendingDdPaper, exDivPort, exDivDay);
    assert.strictEqual(sincePending.points.length, 3, 'pending ex-div day must not append daily estimate point');
    assert.strictEqual(sincePending.points.some((p) => p.isEstimated), false);
    for (const mode of ['1w', '1m', '1y', 'since']) {
      const sMode = Lib.buildDailySeries(pendingDdPaper, exDivPort, exDivDay, mode);
      assert.strictEqual(sMode.points.some((p) => p.isEstimated), false, `${mode} must not include estimate on pending ex-div day`);
    }

    // computeDrawdownSummary must stay at official closed MDD without fake ex-div drawdown
    const ddPending = Lib.computeDrawdownSummary(pendingDdPaper, exDivPort, exDivDay, 'since');
    assert.strictEqual(ddPending.includesEstimate, false, 'drawdown includesEstimate must be false on pending ex-div day');
    assert.strictEqual(ddPending.paperEstimated, false, 'drawdown paperEstimated must be false on pending ex-div day');
    approxEqual(ddPending.paper.mdd, ddPending.closed.paper.mdd, 1e-12, 'paper MDD must not be polluted by ex-dividend gap');

    // Cross-day pre-open unbooked ex-div quote (pQuoteDate 2026-12-28 on 2026-12-29 09:00) also protected
    const nextPreOpen = new Date('2026-12-29T09:00:00+08:00');
    const sinceCrossDayPending = Lib.buildSinceSeries(pendingDdPaper, exDivPort, nextPreOpen);
    assert.strictEqual(sinceCrossDayPending.points.some((p) => p.isEstimated), false, 'unbooked cross-day pending ex-div quote must not append estimate');

    // Once formally booked into paper.events, daily estimate & drawdown resume automatically
    const bookedDdPaper = {
      ...pendingDdPaper,
      events: [
        { code: '601919', name: '中远海控', ex_date: '2026-12-28', booked_on: '2026-12-28', cash_per_share: 1.6, tax_rate: 0.1, net_cash: 72000, extra_shares: 0 },
      ],
    };
    assert.strictEqual(Lib.resolvePendingEvents(bookedDdPaper, exDivDay).length, 0);
    const sinceBooked = Lib.buildSinceSeries(bookedDdPaper, exDivPort, exDivDay);
    assert.strictEqual(sinceBooked.points.length, 4, 'once booked in events, daily estimate point resumes');
    assert.strictEqual(sinceBooked.points[3].isEstimated, true);
    const ddBooked = Lib.computeDrawdownSummary(bookedDdPaper, exDivPort, exDivDay, 'since');
    assert.strictEqual(ddBooked.includesEstimate, true, 'once booked in events, drawdown estimate resumes');
    assert.strictEqual(ddBooked.paperEstimated, true);
  }

  // 40. Issue #28: Single-stock sincePnl, industry aggregation, cap dual-threshold, and missing/mixed quote degradation
  {
    // (1) Single-stock sincePnl & sincePct: dividends, bonus shares, explicit vs fallback cost_amount, formatting & sorting
    const mFallback = Lib.computeHoldingSinceMetrics(12.0, 1200, 10.0, 1000, 500);
    approxEqual(mFallback.costAmount, 10000, 1e-9, 'fallback costAmount');
    approxEqual(mFallback.sincePnl, 4900, 1e-9, 'div+bonus sincePnl');
    approxEqual(mFallback.sincePct, 0.49, 1e-9, 'div+bonus sincePct');
    assert.strictEqual(Lib.formatSignedMoney(mFallback.sincePnl), '+4,900.00');
    assert.strictEqual(Lib.trendClass(mFallback.sincePnl), 'up');

    const mExplicit = Lib.computeHoldingSinceMetrics(9.0, 1000, 10.0, 1000, 200, 10100.5);
    approxEqual(mExplicit.costAmount, 10100.5, 1e-9, 'explicit costAmount takes precedence');
    approxEqual(mExplicit.sincePnl, -900.5, 1e-9, 'negative sincePnl');
    approxEqual(mExplicit.sincePct, -900.5 / 10100.5, 1e-9, 'negative sincePct');
    assert.strictEqual(Lib.formatSignedMoney(mExplicit.sincePnl), '-900.50');
    assert.strictEqual(Lib.trendClass(mExplicit.sincePnl), 'down');

    const mFlat = Lib.computeHoldingSinceMetrics(19.0, 1000, 20.0, 1000, 1000);
    approxEqual(mFlat.sincePnl, 0, 1e-9, 'breakeven sincePnl');
    approxEqual(mFlat.sincePct, 0, 1e-9, 'breakeven sincePct');
    assert.strictEqual(Lib.formatSignedMoney(mFlat.sincePnl), '0.00');
    assert.strictEqual(Lib.trendClass(mFlat.sincePnl), 'flat');

    // (2) Independent static fixture for sorting + industry aggregation reconciliation
    const indPaper = {
      as_of: '2026-12-08',
      inception_date: '2026-12-08',
      initial_capital: 1000000,
      cash: 100000,
      etf: {
        code: '515080',
        name: '中证红利ETF',
        shares: 200000,
        cost: 1.5,
        cost_amount: 300000,
        initial_shares: 200000,
        dividends_cash: 2000,
        industry: '红利 ETF',
      },
      holdings: [
        { code: '601919', name: '航运甲', shares: 12000, cost: 10.0, initial_shares: 10000, dividends_cash: 1000, industry: '水上运输业', industry_code: 'G55', industry_raw: 'G55水上运输业' },
        { code: '603565', name: '航运乙', shares: 5000, cost: 10.0, cost_amount: 50500, initial_shares: 5000, dividends_cash: 0, industry: '水上运输业', industry_code: 'G55', industry_raw: 'G55水上运输业' },
        { code: '601225', name: '煤炭丙', shares: 10000, cost: 10.0, initial_shares: 10000, dividends_cash: 500, industry: '煤炭开采', industry_code: 'B06', industry_raw: 'B06煤炭开采' },
      ],
      nav: [{ date: '2026-12-08', total: 1000000, nav: 1.0, h00922: 12000, bench_nav: 1.0 }],
      events: [],
      pending_events: [],
      latest_nav: { date: '2026-12-08', total: 1000000, nav: 1.0, h00922: 12000, bench_nav: 1.0 },
    };
    const indQuotes = {
      '601919': { code: '601919', name: '航运甲', price: 11.0, prevClose: 10.0, changePct: 0.10, timestamp: '20261209140000' },
      '603565': { code: '603565', name: '航运乙', price: 9.0, prevClose: 10.0, changePct: -0.10, timestamp: '20261209140000' },
      '601225': { code: '601225', name: '煤炭丙', price: 10.5, prevClose: 10.0, changePct: 0.05, timestamp: '20261209140000' },
      '515080': { code: '515080', name: '中证红利ETF', price: 1.6, prevClose: 1.5, changePct: 0.1 / 1.5, timestamp: '20261209140000' },
    };
    const indPort = Lib.computePortfolio(indPaper, indQuotes, new Date('2026-12-09T14:05:00+08:00'));

    const pnlDesc = Lib.buildHoldingsRows(indPort, 'sincePnl', 'desc');
    assert.deepStrictEqual([...pnlDesc.map((x) => x.code)], ['601919', '601225', '603565', '515080'], 'sincePnl desc order with ETF at bottom');
    const pnlAsc = Lib.buildHoldingsRows(indPort, 'sincePnl', 'asc');
    assert.deepStrictEqual([...pnlAsc.map((x) => x.code)], ['603565', '601225', '601919', '515080'], 'sincePnl asc order with ETF at bottom');

    const aggRows = Lib.buildIndustryRows(indPort, 'weight', 'desc');
    assert.strictEqual(aggRows.length, 3, '2 stock industries + 1 ETF row');
    assert.strictEqual(aggRows[0].industry, '水上运输业');
    assert.strictEqual(aggRows[0].count, 2);
    approxEqual(aggRows[0].marketValue, 177000, 1e-6, '水上运输业 marketValue');
    approxEqual(aggRows[0].sincePnl, 27500, 1e-6, '水上运输业 sincePnl = 33000 - 5500');
    approxEqual(aggRows[0].sincePct, 27500 / 150500, 1e-9, '水上运输业 cost-weighted sincePct');
    approxEqual(aggRows[0].dayPct, (177000 - 170000) / 170000, 1e-9, '水上运输业 prevClose-MV-weighted dayPct');
    approxEqual(aggRows[0].weight, 177000 / indPort.totalAsset, 1e-9, '水上运输业 weight');

    const etfRow = aggRows[aggRows.length - 1];
    assert.strictEqual(etfRow.isEtf, true);
    assert.strictEqual(etfRow.industry, '红利 ETF');
    assert(etfRow.weight > 0.25, 'fixture ETF weight > 25%');
    assert.strictEqual(etfRow.needsCapReview, false, '红利 ETF > 25% must NEVER trigger industry cap review');
    assert.strictEqual(etfRow.isOverCap, false);

    const sumIndMv = aggRows.reduce((acc, r) => acc + r.marketValue, 0);
    approxEqual(sumIndMv + indPaper.cash, indPort.totalAsset, 1e-6, 'sum(industry mv) + cash === totalAsset');
    const sumIndPnl = aggRows.reduce((acc, r) => acc + r.sincePnl, 0);
    const sumItemPnl = indPort.items.reduce((acc, it) => acc + it.sincePnl, 0);
    approxEqual(sumIndPnl, sumItemPnl, 1e-6, 'sum(industry sincePnl) === sum(item sincePnl)');

    // (3) Industry cap review dual threshold (>= 5 stocks OR >= 22.50% weight, including float boundary)
    const capPaper = {
      as_of: '2026-12-08',
      inception_date: '2026-12-08',
      initial_capital: 1000000,
      cash: 100000,
      etf: { code: '515080', name: '中证红利ETF', shares: 200000, cost: 1.5, initial_shares: 200000, dividends_cash: 0, industry: '红利 ETF' },
      holdings: [
        { code: '600001', name: 'A1', shares: 3000, cost: 10, initial_shares: 3000, dividends_cash: 0, industry: '行业A' },
        { code: '600002', name: 'A2', shares: 3000, cost: 10, initial_shares: 3000, dividends_cash: 0, industry: '行业A' },
        { code: '600003', name: 'A3', shares: 3000, cost: 10, initial_shares: 3000, dividends_cash: 0, industry: '行业A' },
        { code: '600004', name: 'A4', shares: 3000, cost: 10, initial_shares: 3000, dividends_cash: 0, industry: '行业A' },
        { code: '600005', name: 'A5', shares: 3000, cost: 10, initial_shares: 3000, dividends_cash: 0, industry: '行业A' },
        { code: '600011', name: 'B1', shares: 11250, cost: 10, initial_shares: 11250, dividends_cash: 0, industry: '行业B' },
        { code: '600012', name: 'B2', shares: 11250, cost: 10, initial_shares: 11250, dividends_cash: 0, industry: '行业B' },
        { code: '600021', name: 'C1', shares: 5625, cost: 10, initial_shares: 5625, dividends_cash: 0, industry: '行业C' },
        { code: '600022', name: 'C2', shares: 5625, cost: 10, initial_shares: 5625, dividends_cash: 0, industry: '行业C' },
        { code: '600023', name: 'C3', shares: 5625, cost: 10, initial_shares: 5625, dividends_cash: 0, industry: '行业C' },
        { code: '600024', name: 'C4', shares: 5615, cost: 10, initial_shares: 5615, dividends_cash: 0, industry: '行业C' },
        { code: '600031', name: 'D1', shares: 10, cost: 10, initial_shares: 10, dividends_cash: 0, industry: '行业D' },
      ],
      nav: [{ date: '2026-12-08', total: 1000000, nav: 1.0, h00922: 12000, bench_nav: 1.0 }],
      events: [],
      pending_events: [],
      latest_nav: { date: '2026-12-08', total: 1000000, nav: 1.0, h00922: 12000, bench_nav: 1.0 },
    };
    const capQuotes = {};
    for (const h of capPaper.holdings) {
      capQuotes[h.code] = { code: h.code, name: h.name, price: 10, prevClose: 10, changePct: 0, timestamp: '20261209140000' };
    }
    capQuotes['515080'] = { code: '515080', name: '中证红利ETF', price: 1.5, prevClose: 1.5, changePct: 0, timestamp: '20261209140000' };
    const capPort = Lib.computePortfolio(capPaper, capQuotes);
    approxEqual(capPort.totalAsset, 1000000, 1e-6);
    const capRows = Lib.buildIndustryRows(capPort, 'weight', 'desc');
    const byInd = Object.fromEntries(capRows.map((r) => [r.industry, r]));
    assert.strictEqual(byInd['行业A'].needsCapReview, true, 'count >= 5 must trigger cap review');
    assert.strictEqual(byInd['行业A'].isOverCap, true, 'count >= 5 is over cap');
    assert.strictEqual(byInd['行业B'].needsCapReview, true, 'exact 22.50% weight must trigger cap review');
    assert.strictEqual(byInd['行业B'].isOverCap, false, '22.50% is near cap, not over 25%');
    assert.strictEqual(byInd['行业C'].needsCapReview, false, '4 stocks & 22.49% must not trigger cap review');
    assert.strictEqual(byInd['红利 ETF'].needsCapReview, false, 'ETF 30% must not trigger cap review');

    // (4) Missing quote & mixed quoteDate safe degradation
    const missingQuotes = { ...indQuotes };
    delete missingQuotes['603565'];
    const missingPort = Lib.computePortfolio(indPaper, missingQuotes);
    assert.strictEqual(missingPort.items.find((x) => x.code === '603565').sincePnl, null, 'missing quote stock sincePnl must be null');
    assert.strictEqual(missingPort.items.find((x) => x.code === '603565').marketValue, null, 'missing quote stock marketValue must be null');
    const missingIndRows = Lib.buildIndustryRows(missingPort, 'weight', 'desc');
    const missingShip = missingIndRows.find((r) => r.industry === '水上运输业');
    const missingCoal = missingIndRows.find((r) => r.industry === '煤炭开采');
    assert.strictEqual(missingShip.hasQuote, false);
    assert.strictEqual(missingShip.marketValue, null, 'industry with missing constituent must degrade marketValue to null');
    assert.strictEqual(missingShip.dayPct, null, 'industry with missing constituent must degrade dayPct to null');
    assert.strictEqual(missingShip.sincePnl, null, 'industry with missing constituent must degrade sincePnl to null');
    assert.strictEqual(missingShip.sincePct, null, 'industry with missing constituent must degrade sincePct to null');
    assert.strictEqual(missingShip.weight, null, 'industry with missing constituent must degrade weight to null');
    assert.strictEqual(missingCoal.weight, null, 'ALL industries must degrade weight to null when any holding lacks quote');
    approxEqual(missingCoal.marketValue, 105000, 1e-6, 'complete industry retains marketValue when another industry misses quote');

    const mixedDateQuotes = {
      ...indQuotes,
      '603565': { ...indQuotes['603565'], timestamp: '20261208150000' },
    };
    const mixedPort = Lib.computePortfolio(indPaper, mixedDateQuotes);
    const mixedIndRows = Lib.buildIndustryRows(mixedPort, 'weight', 'desc');
    const mixedShip = mixedIndRows.find((r) => r.industry === '水上运输业');
    assert.strictEqual(mixedShip.hasMixedDates, true);
    assert.strictEqual(mixedShip.marketValue, null, 'mixed-date industry must degrade marketValue to null');
    assert.strictEqual(mixedShip.dayPct, null, 'mixed-date industry must degrade dayPct to null');
    assert.strictEqual(mixedShip.sincePnl, null, 'mixed-date industry must degrade sincePnl to null');
    assert.strictEqual(mixedShip.sincePct, null, 'mixed-date industry must degrade sincePct to null');
    for (const r of mixedIndRows) {
      assert.strictEqual(r.weight, null, `mixed portfolio quoteDate must degrade ${r.industry} weight to null`);
    }
  }

  // 41. Upcoming dividends (ex_date > todayStr): resolveUpcomingDividends, section rendering,
  // strict isolation from today's ex-div gap protection, and full lifecycle transition
  {
    const dayBefore = new Date('2026-12-27T10:30:00+08:00');
    const exDivToday = new Date('2026-12-28T10:30:00+08:00');
    const upcomingPaper = {
      initial_capital: 1000000,
      cash: 20000,
      etf: { code: '515080', name: '中证红利ETF', shares: 100000, cost: 1.60, initial_shares: 100000, dividends_cash: 0 },
      holdings: [
        { code: '601919', name: '中远海控', shares: 50000, cost: 15.6, buy_date: '2026-12-08', initial_shares: 50000, dividends_cash: 0 },
        { code: '600566', name: '济川药业', shares: 0, cost: 32.0, buy_date: '2026-12-08', initial_shares: 0, dividends_cash: 0 },
      ],
      nav: [
        { date: '2026-12-08', total: 1000000, nav: 1.0, bench_nav: 1.0, bench300_nav: 1.0 },
        { date: '2026-12-24', total: 1050000, nav: 1.05, bench_nav: 1.02, bench300_nav: 1.01 },
        { date: '2026-12-25', total: 1040000, nav: 1.04, bench_nav: 1.015, bench300_nav: 1.005 },
      ],
      events: [],
      pending_events: [
        // Unsorted order to verify (ex_date, code) ascending sort
        { code: '515080', name: '红利 ETF', ex_date: '2026-12-30', cash_per_share: 0.02, tax_rate: 0.0, net_cash: 2000, extra_shares: 0 },
        { code: '601919', name: '中远海控', ex_date: '2026-12-28', cash_per_share: 1.6, tax_rate: 0.1, net_cash: 72000, extra_shares: 5000 },
        { code: '601919', name: '中远海控', ex_date: '2026-12-28', cash_per_share: 1.6, tax_rate: 0.1, net_cash: 72000, extra_shares: 5000 }, // duplicate
        { code: '600566', name: '济川药业', ex_date: '2026-12-29', cash_per_share: 0.5, tax_rate: 0.2, net_cash: 0, extra_shares: 0 }, // cleared (shares=0)
        { code: '999999', name: '非持仓', ex_date: '2026-12-29', cash_per_share: 1.0, tax_rate: 0.2, net_cash: 100, extra_shares: 0 }, // not held
      ],
    };

    // (1) On 2026-12-27 (ex_date > todayStr): resolved as upcoming, sorted by (ex_date, code) asc
    const upcomingList = Lib.resolveUpcomingDividends(upcomingPaper, dayBefore);
    assert.strictEqual(upcomingList.length, 2, 'resolveUpcomingDividends must return held unbooked future events');
    assert.strictEqual(upcomingList[0].code, '601919');
    assert.strictEqual(upcomingList[0].ex_date, '2026-12-28');
    assert.strictEqual(upcomingList[1].code, '515080');
    assert.strictEqual(upcomingList[1].ex_date, '2026-12-30');

    // Render upcoming section with empty booked events & non-empty booked events
    const divUpcomingOnly = Lib.renderDividendsSection([], { pendingEvents: [], upcomingEvents: upcomingList });
    assert.strictEqual(divUpcomingOnly.isEmpty, true, 'upcoming dividends must not make booked isEmpty false');
    assert(divUpcomingOnly.html.includes('dividends-upcoming'), 'must render .dividends-upcoming container');
    assert(divUpcomingOnly.html.includes('近期分红预告'), 'must include 近期分红预告 heading');
    assert(divUpcomingOnly.html.includes('按当前持仓测算，除息日收盘后自动入账'), 'must include upcoming disclaimer note');
    assert(divUpcomingOnly.html.includes('+5,000'), 'must format positive bonus shares');
    assert(divUpcomingOnly.html.includes('<td class="col-num">--</td>'), 'must render -- when extra_shares is 0');
    assert(divUpcomingOnly.html.indexOf('601919') < divUpcomingOnly.html.indexOf('515080'), 'upcoming rows must be ordered by (ex_date, code) asc');

    const divNoUpcoming = Lib.renderDividendsSection([], { pendingEvents: [], upcomingEvents: [] });
    assert(!divNoUpcoming.html.includes('dividends-upcoming'), 'must not render empty upcoming container when none');

    // (2) Future pending_events must NOT trigger today's ex-div banner or block daily estimate / drawdown
    assert.strictEqual(Lib.resolvePendingEvents(upcomingPaper, dayBefore).length, 0,
      'future pending_events must not trigger resolvePendingEvents');
    const preDayQuotes = {
      '601919': { code: '601919', name: '中远海控', price: 14.0, prevClose: 15.6, changePct: 14.0 / 15.6 - 1, timestamp: '20261227103000' },
      '515080': { code: '515080', name: '中证红利ETF', price: 1.60, prevClose: 1.60, changePct: 0, timestamp: '20261227103000' },
      '510300': { code: '510300', name: '沪深300ETF', price: 4.05, prevClose: 4.05, changePct: 0, timestamp: '20261227103000' },
    };
    const preDayPort = Lib.computePortfolio(upcomingPaper, preDayQuotes, dayBefore);
    const sinceBeforeEx = Lib.buildSinceSeries(upcomingPaper, preDayPort, dayBefore);
    assert.strictEqual(sinceBeforeEx.points.length, 4, 'future pending_events must not block buildSinceSeries estimate');
    assert.strictEqual(sinceBeforeEx.points[3].isEstimated, true);
    for (const mode of ['1w', '1m', '1y', 'since']) {
      const sMode = Lib.buildDailySeries(upcomingPaper, preDayPort, dayBefore, mode);
      assert.strictEqual(sMode.points.some((p) => p.isEstimated), true, `${mode} estimate must not be blocked by future pending_events`);
    }
    const ddBeforeEx = Lib.computeDrawdownSummary(upcomingPaper, preDayPort, dayBefore, 'since');
    assert.strictEqual(ddBeforeEx.includesEstimate, true, 'future pending_events must not block intraday drawdown estimate');
    assert.strictEqual(ddBeforeEx.paperEstimated, true);

    // (3) Clock advances to 2026-12-28 (ex_date === todayStr, unbooked):
    // 601919 moves from upcoming -> active pending protection; 515080 (2026-12-30) stays upcoming
    const upcomingOnExDay = Lib.resolveUpcomingDividends(upcomingPaper, exDivToday);
    assert.strictEqual(upcomingOnExDay.length, 1);
    assert.strictEqual(upcomingOnExDay[0].code, '515080');
    const activeOnExDay = Lib.resolvePendingEvents(upcomingPaper, exDivToday);
    assert.strictEqual(activeOnExDay.length, 1);
    assert.strictEqual(activeOnExDay[0].code, '601919');

    const exDayQuotes = {
      '601919': { code: '601919', name: '中远海控', price: 14.0, prevClose: 15.6, changePct: 14.0 / 15.6 - 1, timestamp: '20261228103000' },
      '515080': { code: '515080', name: '中证红利ETF', price: 1.60, prevClose: 1.60, changePct: 0, timestamp: '20261228103000' },
      '510300': { code: '510300', name: '沪深300ETF', price: 4.05, prevClose: 4.05, changePct: 0, timestamp: '20261228103000' },
    };
    const exDayPort = Lib.computePortfolio(upcomingPaper, exDayQuotes, exDivToday);
    const sinceOnExDay = Lib.buildSinceSeries(upcomingPaper, exDayPort, exDivToday);
    assert.strictEqual(sinceOnExDay.points.some((p) => p.isEstimated), false,
      'on ex_date === todayStr, daily estimate must be paused');

    // Once 601919 is booked into PAPER.events, it disappears from both upcoming & active pending and shows in booked table
    const bookedPaper = {
      ...upcomingPaper,
      events: [
        { code: '601919', name: '中远海控', ex_date: '2026-12-28', booked_on: '2026-12-28', cash_per_share: 1.6, tax_rate: 0.1, net_cash: 72000, extra_shares: 5000 },
      ],
    };
    assert.strictEqual(Lib.resolvePendingEvents(bookedPaper, exDivToday).length, 0);
    assert.strictEqual(Lib.resolveUpcomingDividends(bookedPaper, exDivToday).length, 1);
    assert.strictEqual(Lib.resolveUpcomingDividends(bookedPaper, exDivToday)[0].code, '515080');
    const divAfterBooked = Lib.renderDividendsSection(bookedPaper.events, {
      pendingEvents: Lib.resolvePendingEvents(bookedPaper, exDivToday),
      upcomingEvents: Lib.resolveUpcomingDividends(bookedPaper, exDivToday),
    });
    assert.strictEqual(divAfterBooked.isEmpty, false);
    assert(!divAfterBooked.html.includes('dividends-pending-notice'));
    assert(divAfterBooked.html.includes('dividends-upcoming') && divAfterBooked.html.includes('515080'));
    assert(divAfterBooked.html.includes('aria-label="分红入账记录"') && divAfterBooked.html.includes('72,000.00'));
  }

  console.log('selftest passed: all assertions succeeded.');
}

function createDomHarness(html, initialPaper, initialNowIso) {
  let currentNowMs = new Date(initialNowIso).getTime();
  class MockDate extends Date {
    constructor(...args) {
      if (args.length === 0) super(currentNowMs);
      else super(...args);
    }
    static now() {
      return currentNowMs;
    }
  }

  function makeClassList(el) {
    const set = new Set();
    return {
      add(...names) { names.forEach((n) => n && set.add(n)); el._syncClass(set); },
      remove(...names) { names.forEach((n) => set.delete(n)); el._syncClass(set); },
      toggle(name, force) {
        if (force === undefined) {
          if (set.has(name)) set.delete(name); else set.add(name);
        } else if (force) set.add(name);
        else set.delete(name);
        el._syncClass(set);
      },
      contains(name) { return set.has(name); },
      _setFromString(str) {
        set.clear();
        String(str || '').trim().split(/\s+/).filter(Boolean).forEach((n) => set.add(n));
      },
    };
  }

  function matchesSelector(node, sel) {
    if (!node || !sel) return false;
    if (sel.startsWith('.')) {
      const cls = sel.slice(1);
      return node.classList.contains(cls);
    }
    if (sel.startsWith('#')) {
      return node.id === sel.slice(1);
    }
    if (sel === 'tr[data-code]') {
      return node.tagName === 'TR' && Boolean(node.dataset.code);
    }
    if (sel === 'tr[data-industry]') {
      return node.tagName === 'TR' && Boolean(node.dataset.industry);
    }
    if (sel === 'tr[data-detail-for]') {
      return node.tagName === 'TR' && Boolean(node.dataset.detailFor);
    }
    if (sel === '[data-intraday-code]') {
      return Boolean(node.dataset.intradayCode);
    }
    return node.tagName === sel.toUpperCase();
  }

  const byId = new Map();
  let doc;

  function createEl(tag, opts = {}) {
    const el = {
      tagName: String(tag).toUpperCase(),
      id: opts.id || '',
      attributes: Object.create(null),
      dataset: Object.create(null),
      style: Object.create(null),
      hidden: Boolean(opts.hidden),
      textContent: '',
      _innerHTML: '',
      children: [],
      parentNode: null,
      listeners: Object.create(null),
      clientWidth: opts.clientWidth != null ? opts.clientWidth : 1000,
      clientHeight: opts.clientHeight != null ? opts.clientHeight : 400,
      offsetWidth: 100,
      offsetLeft: 0,
      _syncClass(set) {
        this.attributes.class = [...set].join(' ');
      },
      get className() { return this.attributes.class || ''; },
      set className(v) {
        this.attributes.class = String(v || '');
        this.classList._setFromString(v);
      },
      get innerHTML() { return this._innerHTML; },
      set innerHTML(v) {
        this._innerHTML = String(v || '');
        this.children = [];
        parseFragmentInto(this, this._innerHTML);
      },
      setAttribute(k, v) {
        this.attributes[k] = String(v);
        if (k === 'id') { this.id = String(v); byId.set(this.id, this); }
        if (k === 'class') this.classList._setFromString(v);
        if (k.startsWith('data-')) {
          const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
          this.dataset[camel] = String(v);
        }
      },
      getAttribute(k) {
        return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null;
      },
      removeAttribute(k) {
        delete this.attributes[k];
      },
      appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        if (child.id) byId.set(child.id, child);
        return child;
      },
      insertBefore(child, ref) {
        const idx = this.children.indexOf(child);
        if (idx >= 0) this.children.splice(idx, 1);
        child.parentNode = this;
        const refIdx = ref ? this.children.indexOf(ref) : -1;
        if (refIdx >= 0) this.children.splice(refIdx, 0, child);
        else this.children.push(child);
        return child;
      },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx >= 0) this.children.splice(idx, 1);
        child.parentNode = null;
        return child;
      },
      contains(target) {
        if (!target) return false;
        let cur = target;
        while (cur) {
          if (cur === this) return true;
          cur = cur.parentNode;
        }
        return false;
      },
      closest(sel) {
        let cur = this;
        while (cur) {
          if (matchesSelector(cur, sel)) return cur;
          cur = cur.parentNode;
        }
        return null;
      },
      querySelector(sel) {
        for (const ch of this.children) {
          if (matchesSelector(ch, sel)) return ch;
          const found = ch.querySelector(sel);
          if (found) return found;
        }
        return null;
      },
      querySelectorAll(sel) {
        const out = [];
        (function walk(node) {
          for (const ch of node.children) {
            if (matchesSelector(ch, sel)) out.push(ch);
            walk(ch);
          }
        })(this);
        return out;
      },
      addEventListener(type, fn) {
        if (!this.listeners[type]) this.listeners[type] = [];
        this.listeners[type].push(fn);
      },
      dispatch(type, eventObj = {}) {
        const ev = {
          type,
          target: eventObj.target || this,
          defaultPrevented: false,
          propagationStopped: false,
          preventDefault() { this.defaultPrevented = true; },
          stopPropagation() { this.propagationStopped = true; },
          ...eventObj,
        };
        const list = (this.listeners[type] || []).slice();
        for (const fn of list) fn.call(this, ev);
        if (!ev.propagationStopped && (type === 'click' || type === 'keydown')) {
          if (this.parentNode) {
            this.parentNode.dispatch(type, ev);
          } else if (this === rootBody && doc) {
            doc.dispatch(type, ev);
          }
        }
        return ev;
      },
      focus() { doc.activeElement = this; },
      getBoundingClientRect() {
        return { left: 0, top: 0, width: this.clientWidth, height: this.clientHeight, right: this.clientWidth, bottom: this.clientHeight };
      },
      scrollIntoView() {},
    };
    el.classList = makeClassList(el);
    if (opts.className) el.className = opts.className;
    if (opts.dataset) Object.assign(el.dataset, opts.dataset);
    if (el.id) byId.set(el.id, el);
    return el;
  }

  function parseFragmentInto(rootEl, markup) {
    const stack = [rootEl];
    const tagRe = /<(\/?)([a-zA-Z0-9-]+)([^>]*?)(\/?)>/g;
    let m;
    while ((m = tagRe.exec(markup)) !== null) {
      const isClose = m[1] === '/';
      const tag = m[2];
      const attrStr = m[3] || '';
      const selfClose = m[4] === '/';
      if (isClose) {
        if (stack.length > 1) stack.pop();
        continue;
      }
      const node = createEl(tag);
      const attrRe = /([a-zA-Z0-9:-]+)="([^"]*)"/g;
      let am;
      while ((am = attrRe.exec(attrStr)) !== null) {
        node.setAttribute(am[1], am[2]);
      }
      stack[stack.length - 1].appendChild(node);
      if (!selfClose && tag !== 'line' && tag !== 'circle' && tag !== 'rect' && tag !== 'path' && tag !== 'stop') {
        stack.push(node);
      }
    }
  }

  const rootBody = createEl('body');
  const chartTabs = ['today', '1w', '1m', '1y', 'since'].map((mode) =>
    createEl('button', { id: `tab-${mode}`, className: 'chart-tab', dataset: { mode } })
  );
  const holdingsViewTabsWrap = createEl('div', { id: 'holdings-view-tabs', className: 'holdings-view-tabs' });
  const holdingsViewTabs = [
    createEl('button', { id: 'view-stocks', className: 'holdings-view-tab', dataset: { holdingsView: 'stocks' } }),
    createEl('button', { id: 'view-industry', className: 'holdings-view-tab', dataset: { holdingsView: 'industry' } }),
  ];
  holdingsViewTabs[0].setAttribute('aria-pressed', 'true');
  holdingsViewTabs[1].setAttribute('aria-pressed', 'false');
  for (const btn of holdingsViewTabs) holdingsViewTabsWrap.appendChild(btn);
  rootBody.appendChild(holdingsViewTabsWrap);

  const holdingsTable = createEl('table', { id: 'holdings-table', className: 'holdings-table' });
  rootBody.appendChild(holdingsTable);
  const thName = createEl('th', { id: 'th-name' });
  thName.textContent = '名称';
  holdingsTable.appendChild(thName);
  const sortBtns = ['dayPct', 'sincePnl', 'sincePct', 'marketValue', 'weight'].map((sort) =>
    createEl('button', { className: 'sort-btn', dataset: { sort } })
  );
  for (const [id, tag, opts] of [
    ['hero', 'section', {}],
    ['status', 'div', {}],
    ['error-banner', 'div', {}],
    ['total-asset', 'div', {}],
    ['hero-back-live', 'button', { hidden: true }],
    ['hero-flash-line', 'span', {}],
    ['hero-metrics', 'div', { className: 'metrics', hidden: false }],
    ['hero-inspect-metrics', 'div', { className: 'metrics', hidden: true }],
    ['hero-drawdown', 'div', { className: 'metrics drawdown-metrics' }],
    ['mdd-paper', 'span', {}],
    ['mdd-bench', 'span', {}],
    ['mdd-bench300', 'span', { hidden: true }],
    ['metric-mdd-paper', 'span', {}],
    ['metric-mdd-bench', 'span', {}],
    ['metric-mdd-bench300', 'span', {}],
    ['metric-day', 'span', {}],
    ['metric-since', 'span', {}],
    ['metric-since-pending', 'span', { hidden: true }],
    ['hero-pending-notice', 'p', { hidden: true }],
    ['metric-bench', 'span', {}],
    ['summary-bench300', 'span', { hidden: true }],
    ['metric-bench300', 'span', {}],
    ['legend-bench-name', 'span', {}],
    ['legend-bench300', 'span', { hidden: true }],
    ['legend-bench300-name', 'span', {}],
    ['chart-notice', 'p', {}],
    ['chart-stage', 'div', { clientWidth: 1000, clientHeight: 400 }],
    ['chart-svg-host', 'div', {}],
    ['chart-live', 'div', {}],
    ['chart-data-wrap', 'div', {}],
    ['scroll-holdings', 'button', {}],
    ['scroll-holdings-label', 'span', {}],
    ['below-fold', 'div', {}],
    ['ribbon', 'div', {}],
    ['ribbon-tooltip', 'div', {}],
    ['allocation-summary', 'div', {}],
    ['eval-window', 'div', {}],
    ['holdings-body', 'tbody', {}],
    ['dividends-summary', 'div', {}],
    ['dividends-content', 'div', {}],
    ['footer-text', 'p', {}],
    ['mini-chart-dock', 'div', {}],
  ]) {
    const el = createEl(tag, { id, ...opts });
    if (id === 'holdings-body') holdingsTable.appendChild(el);
    else if (id !== 'chart-svg-host') rootBody.appendChild(el);
  }
  byId.get('chart-stage').appendChild(byId.get('chart-svg-host'));
  const ribbonWrap = createEl('div', { className: 'ribbon-wrap' });
  rootBody.appendChild(ribbonWrap);
  const sortThMap = {
    dayPct: 'th-day',
    sincePnl: 'th-pnl',
    sincePct: 'th-since',
    marketValue: 'th-mv',
    weight: 'th-weight',
  };
  for (const btn of sortBtns) {
    const th = createEl('th', { id: sortThMap[btn.dataset.sort] });
    th.appendChild(btn);
    btn.appendChild(createEl('span', { className: 'sort-indicator' }));
    holdingsTable.appendChild(th);
  }
  const outsideEl = createEl('div', { id: 'outside-blank' });
  rootBody.appendChild(outsideEl);

  const pendingTimers = [];
  let nextTimerId = 1;
  function mockSetTimeout(fn, ms) {
    const id = nextTimerId++;
    pendingTimers.push({ id, fn, ms: ms || 0, active: true });
    return id;
  }
  function mockClearTimeout(id) {
    const t = pendingTimers.find((x) => x.id === id);
    if (t) t.active = false;
  }
  function flushTimers() {
    const batch = pendingTimers.splice(0);
    for (const t of batch) {
      if (t.active) t.fn();
    }
  }

  let scriptHandler = () => false;
  const head = {
    appendChild(script) {
      const runLoad = () => {
        const ok = scriptHandler(script.src, sandbox);
        if (ok !== false && typeof script.onload === 'function') script.onload();
        else if (typeof script.onerror === 'function') script.onerror();
      };
      if (String(script.src || '').startsWith('data.js')) {
        Promise.resolve().then(runLoad);
      } else {
        setImmediate(runLoad);
      }
    },
  };

  const docListeners = Object.create(null);
  doc = {
    body: rootBody,
    head,
    activeElement: rootBody,
    visibilityState: 'visible',
    getElementById(id) { return byId.get(id) || null; },
    querySelector(sel) {
      if (sel === '.ribbon-wrap') return ribbonWrap;
      return rootBody.querySelector(sel);
    },
    querySelectorAll(sel) {
      if (sel === '.chart-tab') return chartTabs;
      if (sel === '.holdings-view-tab') return holdingsViewTabs;
      if (sel === '.sort-btn') return sortBtns;
      return rootBody.querySelectorAll(sel);
    },
    createElement(tag) { return createEl(tag); },
    addEventListener(type, fn) {
      if (!docListeners[type]) docListeners[type] = [];
      docListeners[type].push(fn);
    },
    dispatch(type, eventObj = {}) {
      const ev = {
        type,
        target: eventObj.target || rootBody,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
        ...eventObj,
      };
      for (const fn of (docListeners[type] || []).slice()) fn(ev);
      return ev;
    },
  };

  const winListeners = Object.create(null);
  const sandbox = {
    Intl,
    Date: MockDate,
    Math,
    Number,
    String,
    Array,
    Object,
    Boolean,
    RegExp,
    Error,
    Promise,
    parseFloat,
    isNaN,
    console,
    document: doc,
    PAPER: JSON.parse(JSON.stringify(initialPaper)),
    innerHeight: 800,
    setTimeout: mockSetTimeout,
    clearTimeout: mockClearTimeout,
    setInterval: () => 999999,
    clearInterval: () => {},
    requestAnimationFrame: (fn) => { fn(1000); return 1; },
    cancelAnimationFrame: () => {},
    matchMedia: () => ({ matches: true }), // reduced-motion for deterministic sync state
    addEventListener(type, fn) {
      if (!winListeners[type]) winListeners[type] = [];
      winListeners[type].push(fn);
    },
    dispatchWindow(type, ev = {}) {
      for (const fn of (winListeners[type] || []).slice()) fn(ev);
    },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;

  // Expose click bubbling from elements inside rootBody to document
  rootBody.addEventListener('click', (ev) => {
    if (!ev.propagationStopped) doc.dispatch('click', ev);
  });

  const matches = [...html.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi)];
  const scriptCode = matches.map((m) => m[1]).join('\n;\n');

  return {
    sandbox,
    doc,
    byId,
    chartTabs,
    holdingsViewTabs,
    sortBtns,
    outsideEl,
    setNow(iso) { currentNowMs = new Date(iso).getTime(); },
    setScriptHandler(fn) { scriptHandler = fn; },
    flushTimers,
    async boot() {
      vm.runInNewContext(scriptCode, sandbox, { filename: 'site/index.html' });
      await new Promise((r) => setImmediate(r));
      await new Promise((r) => setImmediate(r));
    },
    async settle() {
      await new Promise((r) => setImmediate(r));
      await new Promise((r) => setImmediate(r));
      await new Promise((r) => setImmediate(r));
    },
  };
}

function assertAllOverlayLayersHidden(svg, contextLabel) {
  for (const sel of [
    '.chart-pin-layer',
    '.chart-crosshair',
    '.chart-range-layer',
    '.chart-mdd-band-layer',
    '.chart-mdd-dots-layer',
  ]) {
    const node = svg.querySelector(sel);
    assert(node, `${contextLabel}: expected ${sel} in SVG`);
    assert.strictEqual(node.getAttribute('display'), 'none', `${contextLabel}: ${sel} must have display="none"`);
  }
  for (const dotSel of [
    '.chart-pin-dot-paper',
    '.chart-pin-dot-bench',
    '.chart-pin-dot-bench300',
    '.chart-dot-paper',
    '.chart-dot-bench',
    '.chart-dot-bench300',
    '.chart-dot-start-paper',
    '.chart-dot-start-bench',
    '.chart-dot-start-bench300',
  ]) {
    const dot = svg.querySelector(dotSel);
    if (dot) {
      assert.strictEqual(dot.getAttribute('display'), 'none', `${contextLabel}: ${dotSel} must have display="none"`);
    }
  }
}

async function testInteractiveDomController(html, basePaper) {
  const testPaper = {
    ...basePaper,
    inception_date: '2026-12-08',
    cash: 10000,
    initial_capital: 100000,
    etf: { code: '515080', name: '中证红利ETF', shares: 10000, cost: 1.5, initial_shares: 10000, dividends_cash: 0 },
    holdings: [
      { code: '601919', name: '中远海控', shares: 5000, cost: 15.0, initial_shares: 5000, dividends_cash: 0 },
    ],
    nav: [
      { date: '2026-12-14', total: 100000, nav: 1.00, bench_nav: 1.00, bench300_nav: 1.00, excess: 0 },
      { date: '2026-12-16', total: 103000, nav: 1.03, bench_nav: 1.01, bench300_nav: null, excess: 0.02 },
      { date: '2026-12-18', total: 101000, nav: 1.01, bench_nav: 1.02, bench300_nav: 1.01, excess: -0.01 },
      { date: '2026-12-21', total: 105000, nav: 1.05, bench_nav: 1.03, bench300_nav: 1.04, excess: 0.02 },
    ],
  };

  let quotePrice = 16.0; // stock=80000, etf=15000, cash=10000 => total=105000
  let minutePoints = ['0930 15.00', '0945 15.50', '1000 16.00'];
  let minute300Points = ['0930 4.00', '0945 4.04', '1000 4.08'];
  let reloadPaperPayload = null;

  const h = createDomHarness(html, testPaper, '2026-12-22T10:30:00+08:00');
  h.setScriptHandler((src, sb) => {
    if (src.includes('qt.gtimg.cn')) {
      sb.v_sh601919 = `1~中远海控~601919~${quotePrice.toFixed(2)}~15.00~15.00~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261222103000~0~0`;
      sb.v_sh515080 = '1~中证红利ETF~515080~1.530~1.500~1.500~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261222103000~0~0';
      sb.v_sh510300 = '1~沪深300ETF~510300~4.080~4.000~4.000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261222103000~0~0';
      return true;
    }
    if (src.includes('minute/query')) {
      const mVar = /_var=([^&]+)/.exec(src)[1];
      const mCode = /code=([^&]+)/.exec(src)[1];
      const pts = mCode === 'sh510300' ? minute300Points : (mCode === 'sh515080' ? minutePoints.map((x) => x.replace(/1[56]\.\d+/, '1.53')) : minutePoints);
      sb[mVar] = { data: { [mCode]: { data: { date: '20261222', data: pts } } } };
      return true;
    }
    if (src.startsWith('data.js?t=')) {
      if (reloadPaperPayload) {
        sb.PAPER = JSON.parse(JSON.stringify(reloadPaperPayload));
        return true;
      }
      return false;
    }
    return false;
  });

  await h.boot();

  const svgHost = h.byId.get('chart-svg-host');
  const heroMetrics = h.byId.get('hero-metrics');
  const heroInspect = h.byId.get('hero-inspect-metrics');
  const heroBackLive = h.byId.get('hero-back-live');
  const totalAsset = h.byId.get('total-asset');

  // A. Initial live state: heroMetrics visible, heroInspect & heroBackLive hidden, all SVG overlays hidden
  assert.strictEqual(heroMetrics.hidden, false, 'live: #hero-metrics visible');
  assert.strictEqual(heroInspect.hidden, true, 'live: #hero-inspect-metrics hidden');
  assert.strictEqual(heroBackLive.hidden, true, 'live: #hero-back-live hidden');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'initial live');

  // B. ArrowLeft / ArrowRight when focus is OUTSIDE #chart-stage must NOT scrub or preventDefault
  h.doc.activeElement = h.outsideEl;
  const evUnfocusedRight = h.doc.dispatch('keydown', { key: 'ArrowRight' });
  assert.strictEqual(evUnfocusedRight.defaultPrevented, false, 'ArrowRight outside chart must not preventDefault');
  assert.strictEqual(heroInspect.hidden, true, 'ArrowRight outside chart must not enter scrub');
  const evUnfocusedShiftLeft = h.doc.dispatch('keydown', { key: 'ArrowLeft', shiftKey: true });
  assert.strictEqual(evUnfocusedShiftLeft.defaultPrevented, false, 'Shift+ArrowLeft outside chart must not preventDefault');
  assert.strictEqual(heroInspect.hidden, true, 'Shift+ArrowLeft outside chart must not enter range');

  // C. Focus SVG -> ArrowRight enters keyboard scrub -> #hero-back-live visible, bench300 dot visible
  let svg = svgHost.querySelector('svg');
  svg.focus();
  const evFocusedRight = h.doc.dispatch('keydown', { key: 'ArrowRight' });
  assert.strictEqual(evFocusedRight.defaultPrevented, true, 'ArrowRight on focused chart must preventDefault');
  assert.strictEqual(heroMetrics.hidden, true, 'keyboard scrub hides #hero-metrics');
  assert.strictEqual(heroInspect.hidden, false, 'keyboard scrub shows #hero-inspect-metrics');
  assert.strictEqual(heroBackLive.hidden, false, 'keyboard scrub shows #hero-back-live');
  assert.strictEqual(svg.querySelector('.chart-crosshair').getAttribute('display'), null, 'scrub shows crosshair');
  assert.strictEqual(svg.querySelector('.chart-dot-bench300').getAttribute('display'), null, 'scrub shows bench300 dot');

  // Click #hero-back-live -> exits scrub cleanly
  heroBackLive.dispatch('click');
  assert.strictEqual(heroMetrics.hidden, false, 'click #hero-back-live restores #hero-metrics');
  assert.strictEqual(heroInspect.hidden, true, 'click #hero-back-live hides #hero-inspect-metrics');
  assert.strictEqual(heroBackLive.hidden, true, 'click #hero-back-live hides #hero-back-live');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'after #hero-back-live click');

  // Keyboard scrub via End -> click outside #chart-stage exits scrub
  svg = svgHost.querySelector('svg');
  svg.focus();
  h.doc.dispatch('keydown', { key: 'End' });
  assert.strictEqual(heroBackLive.hidden, false, 'End key scrub shows #hero-back-live');
  h.doc.dispatch('click', { target: h.outsideEl });
  assert.strictEqual(heroMetrics.hidden, false, 'click outside #chart-stage exits keyboard scrub');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'after outside click from scrub');

  // Keyboard scrub via Home -> Escape exits scrub
  svg = svgHost.querySelector('svg');
  svg.focus();
  h.doc.dispatch('keydown', { key: 'Home' });
  assert.strictEqual(heroBackLive.hidden, false, 'Home key scrub shows #hero-back-live');
  h.doc.dispatch('keydown', { key: 'Escape' });
  assert.strictEqual(heroMetrics.hidden, false, 'Escape exits keyboard scrub');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'after Escape from scrub');

  // D. Touch horizontal swipe scrub: #hero-back-live stays hidden and touchend restores live
  svg = svgHost.querySelector('svg');
  svg.dispatch('touchstart', { touches: [{ clientX: 50, clientY: 100 }] });
  svg.dispatch('touchmove', { touches: [{ clientX: 120, clientY: 102 }] });
  assert.strictEqual(heroInspect.hidden, false, 'touch horizontal scrub shows inspect metrics');
  assert.strictEqual(heroBackLive.hidden, true, 'touch horizontal scrub keeps #hero-back-live hidden');
  svg.dispatch('touchend', { touches: [] });
  assert.strictEqual(heroMetrics.hidden, false, 'touchend restores live metrics');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'after touch scrub end');

  // E. Range mode with CSI 300: start & end bench300 dots visible, single-point hides start dot, clear hides all
  svg = svgHost.querySelector('svg');
  svg.focus();
  h.doc.dispatch('keydown', { key: 'Home' });
  h.doc.dispatch('keydown', { key: 'ArrowRight', shiftKey: true });
  assert.strictEqual(svg.querySelector('.chart-range-layer').getAttribute('display'), null, 'range layer visible');
  assert.strictEqual(svg.querySelector('.chart-dot-bench300').getAttribute('display'), null, 'range end bench300 dot visible');
  assert.strictEqual(svg.querySelector('.chart-dot-start-bench300').getAttribute('display'), null, 'range start bench300 dot visible');
  // Collapse range to single point -> start dots hidden
  h.doc.dispatch('keydown', { key: 'ArrowLeft', shiftKey: true });
  assert.strictEqual(svg.querySelector('.chart-dot-start-bench300').getAttribute('display'), 'none',
    'single-point range must hide .chart-dot-start-bench300');
  // Clear via #hero-clear-range button
  const clearRangeBtn = h.doc.getElementById('hero-clear-range');
  assert(clearRangeBtn, 'range mode must render #hero-clear-range');
  clearRangeBtn.dispatch('click');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'after clearing range');

  // F. Today mode: pin last minute point (1000), append new minute (1001) -> pin stays anchored at 1000 (no drift!)
  svg = svgHost.querySelector('svg');
  svg.focus();
  h.doc.dispatch('keydown', { key: 'End' }); // 10:00
  h.doc.dispatch('keydown', { key: 'Enter' }); // pin 10:00
  assert(heroInspect.innerHTML.includes('10:00'), 'pinned on 10:00');
  minutePoints = ['0930 15.00', '0945 15.50', '1000 16.00', '1001 16.50'];
  minute300Points = ['0930 4.00', '0945 4.04', '1000 4.08', '1001 4.12'];
  h.setNow('2026-12-22T10:32:00+08:00');
  h.sandbox.dispatchWindow('focus');
  await h.settle();
  assert(heroInspect.innerHTML.includes('10:00') && !heroInspect.innerHTML.includes('10:01'),
    'today pin on last minute must stay anchored on 10:00 when 10:01 arrives');

  // Unpin via #hero-back-live -> hides all pin/crosshair layers & dots cleanly
  heroBackLive.dispatch('click');
  assert.strictEqual(heroMetrics.hidden, false, 'unpin via #hero-back-live restores live metrics');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'after unpinning via #hero-back-live');

  // Re-pin then switch chart mode to 1w -> clears selection & hides all SVG layers
  svg = svgHost.querySelector('svg');
  svg.focus();
  h.doc.dispatch('keydown', { key: 'End' });
  h.doc.dispatch('keydown', { key: 'Enter' });
  h.chartTabs.find((t) => t.dataset.mode === '1w').dispatch('click');
  assert.strictEqual(heroMetrics.hidden, false, 'switching mode clears pin to live');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'after switching to 1w');

  // G. Daily 1w mode: missing CSI 300 on 2026-12-16 hides .chart-dot-bench300 while keeping .chart-dot-paper visible
  svg = svgHost.querySelector('svg');
  svg.focus();
  h.doc.dispatch('keydown', { key: 'Home' }); // 2026-12-14 (has bench300)
  assert.strictEqual(svg.querySelector('.chart-dot-bench300').getAttribute('display'), null,
    '1w point with bench300 shows .chart-dot-bench300');
  h.doc.dispatch('keydown', { key: 'ArrowRight' }); // 2026-12-16 (bench300_nav === null)
  assert.strictEqual(svg.querySelector('.chart-dot-paper').getAttribute('display'), null,
    '1w point missing bench300 still shows .chart-dot-paper');
  assert.strictEqual(svg.querySelector('.chart-dot-bench300').getAttribute('display'), 'none',
    '1w point missing bench300 must hide .chart-dot-bench300');

  // Pin today's estimated point (2026-12-22), refresh quote & resize -> recalculates pinnedSnapshot.vals
  h.doc.dispatch('keydown', { key: 'End' }); // 今日估算 (2026-12-22)
  h.doc.dispatch('keydown', { key: 'Enter' }); // pin 2026-12-22 est
  const assetBeforeQuote = totalAsset.textContent;
  assert.strictEqual(assetBeforeQuote, '105,300.00', 'initial est pin total asset (5000*16 + 10000*1.53 + 10000)');

  // Quote refresh changes stock price 16.00 -> 17.00 (+5000 => 110,300.00)
  quotePrice = 17.0;
  h.setNow('2026-12-22T10:35:00+08:00');
  h.sandbox.dispatchWindow('focus');
  await h.settle();
  assert.strictEqual(totalAsset.textContent, '110,300.00',
    'daily estimated pin must recalculate pinnedSnapshot.vals and hero on quote refresh');

  // Window resize recalculates and preserves pin
  h.sandbox.dispatchWindow('resize');
  h.flushTimers();
  assert.strictEqual(totalAsset.textContent, '110,300.00', 'daily estimated pin preserved & updated on resize');
  assert.strictEqual(svgHost.querySelector('svg').querySelector('.chart-pin-layer').getAttribute('display'), null,
    'pin layer stays visible after resize');

  // H. data.js reload converts 2026-12-22 from estimated to formal close -> smooth transition on same date key
  reloadPaperPayload = {
    ...testPaper,
    nav: [
      ...testPaper.nav,
      { date: '2026-12-22', total: 112000, nav: 1.12, bench_nav: 1.05, bench300_nav: 1.06, excess: 0.07 },
    ],
  };
  h.setNow('2026-12-22T16:30:00+08:00');
  h.sandbox.dispatchWindow('focus');
  await h.settle();
  assert.strictEqual(heroInspect.hidden, false, 'formal close on same date keeps pin active');
  assert.strictEqual(totalAsset.textContent, '112,000.00',
    'est -> formal close transition must update pinned value to formal 112,000.00');

  // I. Pinned date slides out of 1w window on data.js reload -> explicitly clears selection to live (no old-index fallback)
  reloadPaperPayload = {
    ...testPaper,
    nav: [
      ...testPaper.nav,
      { date: '2026-12-22', total: 112000, nav: 1.12, bench_nav: 1.05, bench300_nav: 1.06, excess: 0.07 },
      { date: '2026-12-25', total: 113000, nav: 1.13, bench_nav: 1.06, bench300_nav: 1.07, excess: 0.07 },
      { date: '2027-01-05', total: 115000, nav: 1.15, bench_nav: 1.07, bench300_nav: 1.08, excess: 0.08 },
    ],
  };
  h.setNow('2027-01-05T18:00:00+08:00');
  h.sandbox.dispatchWindow('focus');
  await h.settle();
  assert.strictEqual(heroMetrics.hidden, false, 'pinned date sliding out of 1w window must clear selection back to live');
  assert.strictEqual(heroInspect.hidden, true, 'inspect metrics hidden after out-of-window unpin');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'after out-of-window unpin');

  // J. Range selection: remaps by date key when in-window, clears to live when start slides out of window
  svg = svgHost.querySelector('svg');
  svg.focus();
  h.doc.dispatch('keydown', { key: 'Home' }); // 2026-12-25
  h.doc.dispatch('keydown', { key: 'ArrowRight', shiftKey: true }); // 2026-12-25 .. 2027-01-05
  assert(heroInspect.innerHTML.includes('2026-12-25') && heroInspect.innerHTML.includes('2027-01-05'),
    'range locked on 2026-12-25 .. 2027-01-05');
  // Add 2027-01-06: 1w cutoff 2026-12-30 -> anchors on 2026-12-25, so both 2026-12-25 and 2027-01-05 still exist!
  reloadPaperPayload = {
    ...reloadPaperPayload,
    nav: [
      ...reloadPaperPayload.nav,
      { date: '2027-01-06', total: 116000, nav: 1.16, bench_nav: 1.08, bench300_nav: 1.09, excess: 0.08 },
    ],
  };
  h.setNow('2027-01-06T18:00:00+08:00');
  h.sandbox.dispatchWindow('focus');
  await h.settle();
  assert.strictEqual(heroInspect.hidden, false, 'range stays active when both endpoints remain in window');
  assert(heroInspect.innerHTML.includes('2026-12-25') && heroInspect.innerHTML.includes('2027-01-05'),
    'range endpoints must stay anchored by date key (not drift to 2027-01-06)');

  // Now advance to 2027-01-15: 1w cutoff 2027-01-08 -> anchors on 2027-01-06, so 2026-12-25 & 2027-01-05 slide out!
  reloadPaperPayload = {
    ...reloadPaperPayload,
    nav: [
      ...reloadPaperPayload.nav,
      { date: '2027-01-15', total: 118000, nav: 1.18, bench_nav: 1.09, bench300_nav: 1.10, excess: 0.09 },
    ],
  };
  h.setNow('2027-01-15T18:00:00+08:00');
  h.sandbox.dispatchWindow('focus');
  await h.settle();
  assert.strictEqual(heroMetrics.hidden, false, 'range endpoint sliding out of window must clear selection to live');
  assertAllOverlayLayersHidden(svgHost.querySelector('svg'), 'after out-of-window range clear');

  // K. Multi-host minute failover (proxy.finance.qq.com -> web.ifzq.gtimg.cn -> ifzq.gtimg.cn),
  //    cache-buster (_t=), stale-date retry, trading-day lunch default 'today', and today re-click backfill
  const lunchPaper = {
    ...testPaper,
    holdings: [
      { code: '601919', name: '中远海控', shares: 3000, cost: 15.0, initial_shares: 3000, dividends_cash: 0 },
      { code: '600566', name: '济川药业', shares: 1000, cost: 30.0, initial_shares: 1000, dividends_cash: 0 },
    ],
  };
  const minuteUrlsSeen = [];
  let retryCount601919 = 0;
  let fail600566 = true;
  const hl = createDomHarness(html, lunchPaper, '2026-12-28T12:08:00+08:00');
  hl.setScriptHandler((src, sb) => {
    if (src.includes('qt.gtimg.cn')) {
      sb.v_sh601919 = '1~中远海控~601919~18.72~18.33~18.42~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261228120541~0~0';
      sb.v_sh600566 = '1~济川药业~600566~31.63~32.00~31.80~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261228120550~0~0';
      sb.v_sh515080 = '1~中证红利ETF~515080~1.561~1.565~1.564~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261228120545~0~0';
      sb.v_sh510300 = '1~沪深300ETF~510300~3.973~3.978~3.975~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261228120535~0~0';
      return true;
    }
    if (src.includes('minute/query')) {
      minuteUrlsSeen.push(src);
      // Simulate primary host blocked on attempt 0 for 601919 so failover to secondary host is exercised
      const mVar = /_var=([^&]+)/.exec(src)[1];
      const mCode = /code=([^&]+)/.exec(src)[1];
      if (mCode === 'sh601919') {
        retryCount601919 += 1;
        if (retryCount601919 === 1 && src.includes('proxy.finance.qq.com')) {
          return false;
        }
        // Second response returns stale Friday date (20261225); third host returns fresh 20261228
        const dt = retryCount601919 === 2 ? '20261225' : '20261228';
        sb[mVar] = { data: { [mCode]: { data: { date: Number(dt), data: ['0930 18.42', '1130 18.72'] } } } };
        return true;
      }
      if (mCode === 'sh600566') {
        if (fail600566) return false;
        sb[mVar] = { data: { [mCode]: { data: { date: '20261228', data: ['0930 31.80', '1130 31.63'] } } } };
        return true;
      }
      const pts = mCode === 'sh510300' ? ['0930 3.975', '1130 3.973'] : ['0930 1.564', '1130 1.561'];
      sb[mVar] = { data: { [mCode]: { data: { date: '20261228', data: pts } } } };
      return true;
    }
    return false;
  });
  await hl.boot();
  for (let step = 0; step < 8; step++) {
    await hl.settle();
    hl.flushTimers();
  }
  await hl.settle();
  assert.strictEqual(hl.byId.get('tab-today').getAttribute('aria-pressed'), 'true',
    'trading-day lunch break must default directly to today view');
  assert(minuteUrlsSeen.length > 0 && minuteUrlsSeen.every((u) => /[?&]_t=\d+_\d+/.test(u)),
    'minute/query URLs must include _t= cache-buster');
  assert(
    minuteUrlsSeen.some((u) => u.includes('proxy.finance.qq.com')) &&
    minuteUrlsSeen.some((u) => u.includes('web.ifzq.gtimg.cn')),
    'minute fetcher must fail over across distinct hosts when one host fails'
  );
  assert(retryCount601919 >= 3, 'host failure + stale date must rotate across hosts');

  // Re-click today tab during lunch while 600566 was missing -> chart already rendered with notice, and re-click triggers backfill
  const svgPartialLunch = hl.byId.get('chart-svg-host').innerHTML;
  assert(!svgPartialLunch.includes('暂无今日分时数据'), 'lunch today view must not blank out when 1 holding minute is missing');
  assert(hl.byId.get('chart-notice').textContent.includes('缺 1 只分时'), 'lunch today view must display missing-minute notice');
  fail600566 = false;
  hl.byId.get('tab-today').dispatch('click');
  for (let step = 0; step < 6; step++) {
    await hl.settle();
    hl.flushTimers();
  }
  await hl.settle();
  assert.strictEqual(hl.byId.get('chart-notice').textContent, '', 'backfill on clicking today tab must clear missing-minute notice');

  // L. Holdings view switch (按个股 / 按行业), sincePnl sorting, industry expand/collapse, and preserving pinnedStockCode + stock sort state
  {
    const viewPaper = {
      ...testPaper,
      cash: 10000,
      etf: {
        code: '515080',
        name: '中证红利ETF',
        shares: 20000,
        cost: 1.5,
        cost_amount: 30000,
        initial_shares: 20000,
        dividends_cash: 200,
        industry: '红利 ETF',
      },
      holdings: [
        { code: '601919', name: '中远海控', shares: 2000, cost: 15.0, cost_amount: 30000, initial_shares: 2000, dividends_cash: 500, industry: '水上运输业', industry_code: 'G55', industry_raw: 'G55水上运输业' },
        { code: '603565', name: '中谷物流', shares: 1000, cost: 12.0, cost_amount: 12000, initial_shares: 1000, dividends_cash: 0, industry: '水上运输业', industry_code: 'G55', industry_raw: 'G55水上运输业' },
        { code: '600566', name: '济川药业', shares: 1000, cost: 30.0, cost_amount: 30000, initial_shares: 1000, dividends_cash: 0, industry: '医药制造业', industry_code: 'C27', industry_raw: 'C27医药制造业' },
      ],
    };
    const hv = createDomHarness(html, viewPaper, '2026-12-28T10:30:00+08:00');
    hv.setScriptHandler((src, sb) => {
      if (src.includes('qt.gtimg.cn')) {
        sb.v_sh601919 = '1~中远海控~601919~18.00~17.50~17.60~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261228103000~0~0';
        sb.v_sh603565 = '1~中谷物流~603565~11.00~11.50~11.20~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261228103000~0~0';
        sb.v_sh600566 = '1~济川药业~600566~31.00~30.50~30.60~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261228103000~0~0';
        sb.v_sh515080 = '1~中证红利ETF~515080~1.55~1.50~1.51~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261228103000~0~0';
        sb.v_sh510300 = '1~沪深300ETF~510300~4.00~3.98~3.99~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261228103000~0~0';
        return true;
      }
      if (src.includes('minute/query')) {
        const mVar = /_var=([^&]+)/.exec(src)[1];
        const mCode = /code=([^&]+)/.exec(src)[1];
        const pts = mCode === 'sh601919'
          ? ['0930 17.60', '1030 18.00']
          : mCode === 'sh603565'
            ? ['0930 11.20', '1030 11.00']
            : mCode === 'sh600566'
              ? ['0930 30.60', '1030 31.00']
              : mCode === 'sh510300'
                ? ['0930 3.99', '1030 4.00']
                : ['0930 1.51', '1030 1.55'];
        sb[mVar] = { data: { [mCode]: { data: { date: '20261228', data: pts } } } };
        return true;
      }
      return false;
    });
    await hv.boot();
    await hv.settle();

    const viewStocksBtn = hv.byId.get('view-stocks');
    const viewIndustryBtn = hv.byId.get('view-industry');
    const holdingsTableEl = hv.byId.get('holdings-table');
    const thNameEl = hv.byId.get('th-name');
    const thPnlEl = hv.byId.get('th-pnl');
    const tbodyEl = hv.byId.get('holdings-body');
    const pnlSortBtn = hv.sortBtns.find((b) => b.dataset.sort === 'sincePnl');

    assert.strictEqual(viewStocksBtn.getAttribute('aria-pressed'), 'true', 'default view must be 按个股');
    assert.strictEqual(viewIndustryBtn.getAttribute('aria-pressed'), 'false');
    assert.strictEqual(thNameEl.textContent, '名称');
    assert(!holdingsTableEl.classList.contains('is-industry-view'));

    pnlSortBtn.dispatch('click');
    assert.strictEqual(thPnlEl.getAttribute('aria-sort'), 'descending');
    let stockRows = tbodyEl.querySelectorAll('tr[data-code]');
    assert.deepStrictEqual(stockRows.map((r) => r.dataset.code), ['601919', '600566', '603565', '515080'], 'DOM stock sort sincePnl desc');

    pnlSortBtn.dispatch('click');
    assert.strictEqual(thPnlEl.getAttribute('aria-sort'), 'ascending');
    stockRows = tbodyEl.querySelectorAll('tr[data-code]');
    assert.deepStrictEqual(stockRows.map((r) => r.dataset.code), ['603565', '600566', '601919', '515080'], 'DOM stock sort sincePnl asc');

    const row601919 = stockRows.find((r) => r.dataset.code === '601919');
    row601919.dispatch('click');
    const linked601919 = tbodyEl.querySelectorAll('tr[data-code]').find((r) => r.dataset.code === '601919');
    assert(linked601919 && linked601919.classList.contains('is-linked'), 'clicking stock row must mark is-linked');
    const overlayAfterPin = hv.byId.get('chart-svg-host').querySelector('.chart-overlay-layer');
    assert(overlayAfterPin && overlayAfterPin.classList.contains('visible'), 'intraday overlay must be visible after pinning stock');

    viewIndustryBtn.dispatch('click');
    assert.strictEqual(viewStocksBtn.getAttribute('aria-pressed'), 'false');
    assert.strictEqual(viewIndustryBtn.getAttribute('aria-pressed'), 'true');
    assert.strictEqual(thNameEl.textContent, '行业');
    assert(holdingsTableEl.classList.contains('is-industry-view'));
    assert.strictEqual(hv.byId.get('th-weight').getAttribute('aria-sort'), 'descending', 'industry view keeps its own default sort');

    let indRows = tbodyEl.querySelectorAll('tr[data-industry]');
    assert.deepStrictEqual(indRows.map((r) => r.dataset.industry), ['水上运输业', '医药制造业', '红利 ETF'], 'industry rows default weight desc with ETF at bottom');
    assert.strictEqual(indRows[0].getAttribute('aria-expanded'), 'false');

    pnlSortBtn.dispatch('click');
    pnlSortBtn.dispatch('click');
    assert.strictEqual(thPnlEl.getAttribute('aria-sort'), 'ascending');
    indRows = tbodyEl.querySelectorAll('tr[data-industry]');
    assert.deepStrictEqual(indRows.map((r) => r.dataset.industry), ['医药制造业', '水上运输业', '红利 ETF'], 'industry sort sincePnl asc');

    const shipRow = indRows.find((r) => r.dataset.industry === '水上运输业');
    shipRow.dispatch('click');
    const expandedShipRow = tbodyEl.querySelectorAll('tr[data-industry]').find((r) => r.dataset.industry === '水上运输业');
    assert.strictEqual(expandedShipRow.getAttribute('aria-expanded'), 'true', 'clicking industry row must set aria-expanded=true');
    const memberRows = tbodyEl.querySelectorAll('.industry-member-row');
    assert.strictEqual(memberRows.length, 2, 'expanding 水上运输业 must render 2 member sub-rows');
    assert.deepStrictEqual(memberRows.map((r) => r.dataset.code), ['601919', '603565'], 'members sorted by marketValue desc');

    expandedShipRow.dispatch('click');
    const collapsedShipRow = tbodyEl.querySelectorAll('tr[data-industry]').find((r) => r.dataset.industry === '水上运输业');
    assert.strictEqual(collapsedShipRow.getAttribute('aria-expanded'), 'false', 'clicking again must collapse industry row');
    assert.strictEqual(tbodyEl.querySelectorAll('.industry-member-row').length, 0, 'collapsed industry must hide member sub-rows');

    viewStocksBtn.dispatch('click');
    assert.strictEqual(viewStocksBtn.getAttribute('aria-pressed'), 'true');
    assert.strictEqual(thPnlEl.getAttribute('aria-sort'), 'ascending', 'stock sort state must be preserved after returning from industry view');
    const restoredStockRows = tbodyEl.querySelectorAll('tr[data-code]');
    assert.deepStrictEqual(restoredStockRows.map((r) => r.dataset.code), ['603565', '600566', '601919', '515080'], 'stock sort order preserved');
    const restored601919 = restoredStockRows.find((r) => r.dataset.code === '601919');
    assert(restored601919.classList.contains('is-linked'), 'pinnedStockCode is-linked must be preserved after switching views');
    const overlayAfterReturn = hv.byId.get('chart-svg-host').querySelector('.chart-overlay-layer');
    assert(overlayAfterReturn && overlayAfterReturn.classList.contains('visible'), 'intraday overlay must remain visible after switching views');
  }

  // M. Inline holding detail panel: daily click/keyboard expand & collapse, accordion switch,
  // sort & poll persistence, focus retention, jump to today intraday compare, and today linkage regression
  const detailPaper = {
    ...testPaper,
    holdings: [
      {
        code: '601919',
        name: '中远海控',
        shares: 3000,
        cost: 15.0,
        initial_shares: 3000,
        dividends_cash: 0,
        missed_main_count: 0,
        selection: {
          snapshot_date: '2026-12-08',
          industry: '水上运输业',
          total_score: 90,
          quality: 23,
          valuation: 30,
          payout_score: 20,
          safety: 17,
          roe_med: 22.6,
          ep: 12.4,
          sust_yield: 8.2,
          payout: 40,
          cycle_peak: true,
          cycle_peak_reasons: ['5 年归母净利润最大值/最小值>3'],
          warnings: [],
          recent_status: [],
          missed_main_count: 0,
          journal_note: null,
        },
      },
      {
        code: '603565',
        name: '中谷物流',
        shares: 2000,
        cost: 13.0,
        initial_shares: 2000,
        dividends_cash: 0,
        missed_main_count: 2,
        selection: {
          snapshot_date: '2026-12-08',
          industry: '水上运输业',
          total_score: 82,
          quality: 23,
          valuation: 22,
          payout_score: 20,
          safety: 17,
          roe_med: 18.7,
          ep: 7.4,
          sust_yield: 5.5,
          payout: 75,
          cycle_peak: false,
          cycle_peak_reasons: [],
          warnings: ['存贷双高'],
          recent_status: [],
          missed_main_count: 2,
          journal_note: '定位：高股息航运观察仓',
        },
      },
      {
        code: '999999',
        name: '无快照标的',
        shares: 1000,
        cost: 10.0,
        initial_shares: 1000,
        dividends_cash: 0,
        missed_main_count: 0,
        selection: null,
      },
    ],
  };
  const hd = createDomHarness(html, detailPaper, '2026-12-22T10:30:00+08:00');
  hd.setScriptHandler((src, sb) => {
    if (src.includes('qt.gtimg.cn')) {
      sb.v_sh601919 = '1~中远海控~601919~18.50~18.10~18.20~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261222103000~0~0';
      sb.v_sh603565 = '1~中谷物流~603565~13.40~13.00~13.10~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261222103000~0~0';
      sb.v_sz999999 = '1~无快照标的~999999~10.20~10.00~10.05~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261222103000~0~0';
      sb.v_sh515080 = '1~中证红利ETF~515080~1.580~1.566~1.570~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261222103000~0~0';
      sb.v_sh510300 = '1~沪深300ETF~510300~4.000~3.980~3.990~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261222103000~0~0';
      return true;
    }
    if (src.includes('minute/query')) {
      const mVar = /_var=([^&]+)/.exec(src)[1];
      const mCode = /code=([^&]+)/.exec(src)[1];
      const map = {
        sh601919: ['0930 18.20', '1030 18.50'],
        sh603565: ['0930 13.10', '1030 13.40'],
        sz999999: ['0930 10.05', '1030 10.20'],
        sh515080: ['0930 1.570', '1030 1.580'],
        sh510300: ['0930 3.990', '1030 4.000'],
      };
      sb[mVar] = { data: { [mCode]: { data: { date: '20261222', data: map[mCode] || ['0930 10.00', '1030 10.10'] } } } };
      return true;
    }
    return false;
  });
  await hd.boot();
  for (let i = 0; i < 4; i++) {
    await hd.settle();
    hd.flushTimers();
  }
  await hd.settle();

  // Switch to daily view (since)
  hd.byId.get('tab-since').dispatch('click');
  const tbody = hd.byId.get('holdings-body');
  const findRow = (code) => tbody.querySelectorAll('tr[data-code]').find((r) => r.dataset.code === code);

  // (1) Click to expand 601919 in daily view
  let row601919 = findRow('601919');
  assert.strictEqual(row601919.getAttribute('aria-expanded'), 'false', 'collapsed row must have aria-expanded=false');
  row601919.dispatch('click');
  let detailRows = tbody.querySelectorAll('.holding-detail-row');
  assert.strictEqual(detailRows.length, 1, 'clicking row in daily view must expand 1 detail row');
  assert.strictEqual(detailRows[0].dataset.detailFor, '601919');
  assert.strictEqual(detailRows[0].dataset.code, undefined, 'detail row must NOT have data-code attribute');
  assert.strictEqual(findRow('601919').getAttribute('aria-expanded'), 'true', 'expanded row must have aria-expanded=true');
  assert(tbody.innerHTML.includes('入选快照 2026-12-08') && tbody.innerHTML.includes('周期高点警示'), 'expanded panel must render snapshot and cycle peak');
  assert(!tbody.innerHTML.includes('暂无笔记'), 'must never render 暂无笔记');

  // Click same row again to collapse
  findRow('601919').dispatch('click');
  assert.strictEqual(tbody.querySelectorAll('.holding-detail-row').length, 0, 'clicking expanded row again must collapse');
  assert.strictEqual(findRow('601919').getAttribute('aria-expanded'), 'false');

  // Keyboard Enter to expand & preserve focus, Space to collapse & preserve focus
  row601919 = findRow('601919');
  row601919.focus();
  row601919.dispatch('keydown', { key: 'Enter' });
  assert.strictEqual(tbody.querySelectorAll('.holding-detail-row').length, 1, 'Enter key must expand focused row');
  assert.strictEqual(hd.doc.activeElement && hd.doc.activeElement.dataset && hd.doc.activeElement.dataset.code, '601919', 'Enter expand must retain focus on row');
  assert.strictEqual(hd.doc.activeElement.getAttribute('aria-expanded'), 'true');

  hd.doc.activeElement.dispatch('keydown', { key: ' ' });
  assert.strictEqual(tbody.querySelectorAll('.holding-detail-row').length, 0, 'Space key must collapse focused row');
  assert.strictEqual(hd.doc.activeElement && hd.doc.activeElement.dataset && hd.doc.activeElement.dataset.code, '601919', 'Space collapse must retain focus on row');
  assert.strictEqual(hd.doc.activeElement.getAttribute('aria-expanded'), 'false');

  // Accordion switch from 601919 to 603565
  findRow('601919').dispatch('click');
  findRow('603565').dispatch('click');
  detailRows = tbody.querySelectorAll('.holding-detail-row');
  assert.strictEqual(detailRows.length, 1, 'accordion must keep only 1 detail row open');
  assert.strictEqual(detailRows[0].dataset.detailFor, '603565');
  assert.strictEqual(findRow('601919').getAttribute('aria-expanded'), 'false');
  assert.strictEqual(findRow('603565').getAttribute('aria-expanded'), 'true');
  assert(tbody.innerHTML.includes('存贷双高') && tbody.innerHTML.includes('观察期：已连续 2 次未入主名单') && tbody.innerHTML.includes('研究笔记：定位：高股息航运观察仓'),
    '603565 panel must show warning, missed_main_count watch tag, and journal_note');

  // Sort header click preserves expanded row
  const sortBtnsDom = hd.doc.querySelectorAll('.sort-btn');
  findRow('603565').focus();
  sortBtnsDom[0].dispatch('click');
  assert.strictEqual(tbody.querySelectorAll('.holding-detail-row').length, 1, 'sorting must preserve expanded detail row');
  assert.strictEqual(tbody.querySelectorAll('.holding-detail-row')[0].dataset.detailFor, '603565');
  assert.strictEqual(findRow('603565').getAttribute('aria-expanded'), 'true');

  // Quote poll refresh preserves expanded row and focus
  findRow('603565').focus();
  hd.setNow('2026-12-22T10:30:35+08:00');
  hd.flushTimers();
  await hd.settle();
  assert.strictEqual(tbody.querySelectorAll('.holding-detail-row').length, 1, 'quote poll re-render must preserve expanded detail row');
  assert.strictEqual(tbody.querySelectorAll('.holding-detail-row')[0].dataset.detailFor, '603565');
  assert.strictEqual(hd.doc.activeElement && hd.doc.activeElement.dataset && hd.doc.activeElement.dataset.code, '603565', 'quote poll re-render must retain row focus');

  // Fallback (selection: null) and ETF row expand safely
  findRow('999999').dispatch('click');
  assert(tbody.innerHTML.includes('暂无入选快照'), 'selection: null row must expand fallback panel');
  findRow('515080').dispatch('click');
  assert(tbody.innerHTML.includes('红利 ETF 缓冲池配置'), 'ETF row must expand buffer pool panel');

  // (2) Click 查看今日分时对比 inside expanded 601919 panel -> switches to today & overlays 601919
  findRow('601919').dispatch('click');
  const intradayBtn = tbody.querySelector('[data-intraday-code]');
  assert(intradayBtn && intradayBtn.dataset.intradayCode === '601919', 'expanded 601919 panel must expose intraday compare button');
  intradayBtn.dispatch('click');
  await hd.settle();
  assert.strictEqual(hd.byId.get('tab-today').getAttribute('aria-pressed'), 'true', 'clicking 查看今日分时对比 must switch chart mode to today');
  assert(findRow('601919').classList.contains('is-linked'), '601919 row must be linked after jumping to today compare');
  const mainSvgAfterJump = hd.byId.get('chart-svg-host').querySelector('svg');
  const overlayLayerAfterJump = mainSvgAfterJump && mainSvgAfterJump.querySelector('.chart-overlay-layer');
  assert(overlayLayerAfterJump && overlayLayerAfterJump.innerHTML.includes('path'), 'main SVG must overlay 601919 intraday curve');

  // (3) Today view existing linkage regression: clicking another row switches overlay; clicking outside clears pinnedStockCode
  findRow('603565').dispatch('click');
  assert(findRow('603565').classList.contains('is-linked'), 'clicking 603565 in today view must link 603565');
  assert(!findRow('601919').classList.contains('is-linked'), 'clicking 603565 must unlink 601919');
  assert.strictEqual(tbody.querySelectorAll('.holding-detail-row')[0].dataset.detailFor, '603565');

  hd.byId.get('outside-blank').dispatch('click');
  assert(!findRow('603565').classList.contains('is-linked'), 'clicking outside in today view must clear pinnedStockCode linkage');
  assert.strictEqual(tbody.querySelectorAll('.holding-detail-row').length, 1, 'clicking outside must not unexpectedly collapse expanded detail panel');
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
