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

function testBuildDataPython() {
  // 1. Run build_data.py directly (works when portfolio/paper/events.jsonl does not exist)
  execFileSync('python3', ['-I', BUILD_PY_PATH], { cwd: ROOT, stdio: 'pipe' });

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

    // Case A: events.jsonl absent
    const outNoEvents = execFileSync(
      'python3',
      ['-I', '-c', pyCode, BUILD_PY_PATH, holdingsFile, navFile, eventsFile],
      { encoding: 'utf8' }
    );
    const payloadA = JSON.parse(outNoEvents);
    assert.deepStrictEqual(payloadA.events, [], 'Missing events.jsonl must yield []');
    assert.strictEqual(payloadA.nav.length, 1);
    assert.strictEqual(typeof payloadA.nav[0].nav, 'number');
    assert.strictEqual(payloadA.holdings[0].initial_shares, 1200);
    assert.strictEqual(payloadA.holdings[0].dividends_cash, 0);
    assert.strictEqual(payloadA.etf.initial_shares, 10000);
    assert.strictEqual(payloadA.etf.dividends_cash, 0);

    // Case B: events.jsonl present (stock cash + bonus shares, plus ETF cash)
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

    const outWithEvents = execFileSync(
      'python3',
      ['-I', '-c', pyCode, BUILD_PY_PATH, holdingsFile, navFile, eventsFile],
      { encoding: 'utf8' }
    );
    const payloadB = JSON.parse(outWithEvents);
    assert.strictEqual(payloadB.events.length, 2);
    assert.strictEqual(payloadB.events[0].name, '中远海控');
    assert.strictEqual(payloadB.events[1].name, '红利 ETF');
    assert.strictEqual(payloadB.holdings[0].initial_shares, 1000);
    approxEqual(payloadB.holdings[0].dividends_cash, 900.0);
    assert.strictEqual(payloadB.holdings[1].initial_shares, 500);
    approxEqual(payloadB.holdings[1].dividends_cash, 0.0);
    assert.strictEqual(payloadB.etf.initial_shares, 10000);
    approxEqual(payloadB.etf.dividends_cash, 500.0);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

function run() {
  // 0. Python build_data.py tests (including missing events.jsonl)
  testBuildDataPython();

  const html = fs.readFileSync(HTML_PATH, 'utf8');
  const Lib = loadPaperLib(html);
  const PAPER = loadPaperData();
  const holdingsRaw = JSON.parse(fs.readFileSync(HOLDINGS_PATH, 'utf8'));

  // 1. data.js consistency with holdings.json, nav.csv, events
  assert.strictEqual(PAPER.holdings.length, 18, 'Expected 18 stock holdings');
  assert.strictEqual(PAPER.holdings.length, holdingsRaw.holdings.length);
  approxEqual(PAPER.cash, holdingsRaw.cash, 1e-6, 'cash');
  assert.strictEqual(PAPER.initial_capital, 1000000, 'initial_capital should be 1,000,000');
  assert.strictEqual(PAPER.etf.code, holdingsRaw.etf_code);
  assert.strictEqual(PAPER.etf.shares, holdingsRaw.etf_shares);
  assert.strictEqual(PAPER.etf.initial_shares, holdingsRaw.etf_shares);
  approxEqual(PAPER.etf.dividends_cash, 0, 1e-6, 'etf dividends_cash');
  approxEqual(PAPER.etf.cost, holdingsRaw.etf_price, 1e-6, 'etf cost');
  for (let i = 0; i < holdingsRaw.holdings.length; i++) {
    assert.strictEqual(PAPER.holdings[i].code, holdingsRaw.holdings[i].code);
    assert.strictEqual(PAPER.holdings[i].shares, holdingsRaw.holdings[i].shares);
    assert.strictEqual(PAPER.holdings[i].initial_shares, holdingsRaw.holdings[i].shares);
    approxEqual(PAPER.holdings[i].dividends_cash, 0, 1e-6, `dividends_cash[${i}]`);
    approxEqual(PAPER.holdings[i].cost, holdingsRaw.holdings[i].cost, 1e-6, `cost[${i}]`);
  }
  assert(Array.isArray(PAPER.nav) && PAPER.nav.length >= 1, 'PAPER.nav should be non-empty array');
  assert.strictEqual(typeof PAPER.nav[0].nav, 'number');
  assert.strictEqual(typeof PAPER.nav[0].bench_nav, 'number');
  assert(Array.isArray(PAPER.events), 'PAPER.events should be an array');
  assert(PAPER.latest_nav && PAPER.latest_nav.date, 'latest_nav should exist');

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
    ['2026-12-09T11:30:01+08:00', 'lunch', false, 'since'],
    ['2026-12-09T12:59:59+08:00', 'lunch', false, 'since'],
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

  // 6. Ribbon color interpolation (±3% cap, neutral #D4D8DE)
  assert.strictEqual(Lib.ribbonColor(0), '#D4D8DE');
  assert.strictEqual(Lib.ribbonColor(NaN), '#D4D8DE');
  assert.strictEqual(Lib.ribbonColor(0.03), '#C8312B');
  assert.strictEqual(Lib.ribbonColor(0.09), '#C8312B');
  assert.strictEqual(Lib.ribbonColor(-0.03), '#1E8A5A');
  assert.strictEqual(Lib.ribbonColor(-0.10), '#1E8A5A');
  assert.strictEqual(Lib.ribbonColor(0.015), '#CE8585');
  assert.strictEqual(Lib.ribbonColor(-0.015), '#79B19C');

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
  // Prev total = 200*10 + 250*20 + 1000*2 + 1000 = 2000 + 5000 + 2000 + 1000 = 10000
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
  // 0930: 200*10.2 + 250*20.2 + 1000*2.0 + 1000 = 2040 + 5050 + 2000 + 1000 = 10090 => +0.009
  approxEqual(intraday.points[0].paperPct, 0.009, 1e-9, 'intraday 0930 paper');
  approxEqual(intraday.points[0].benchPct, 0.0, 1e-9, 'intraday 0930 bench');
  // 0931 (000002 missing -> keeps 20.2): 200*10.4 + 250*20.2 + 1000*2.01 + 1000 = 2080 + 5050 + 2010 + 1000 = 10140 => +0.014
  approxEqual(intraday.points[1].paperPct, 0.014, 1e-9, 'intraday 0931 paper (carry-forward)');
  approxEqual(intraday.points[1].benchPct, 0.005, 1e-9, 'intraday 0931 bench');
  approxEqual(intraday.points[1].diffPct, 0.009, 1e-9, 'intraday 0931 diff');
  // 0932: 200*10.5 + 250*20.4 + 1000*2.02 + 1000 = 2100 + 5100 + 2020 + 1000 = 10220 => +0.022
  approxEqual(intraday.points[2].paperPct, 0.022, 1e-9, 'intraday 0932 paper');
  approxEqual(intraday.points[2].benchPct, 0.01, 1e-9, 'intraday 0932 bench');

  // 9. Dividend-inclusive since-inception return formula
  // (price * shares + dividends_cash) / (cost * initial_shares) - 1
  // Example: initial 1000 shares @ cost 10.0, got 200 bonus shares (now 1200) and 500 net cash dividend; price now 10.0 => (12000 + 500)/10000 - 1 = +25%
  approxEqual(Lib.computeHoldingSincePct(10.0, 1200, 10.0, 1000, 500), 0.25, 1e-9, 'div+bonus return');
  // Cash-only dividend: 1000 shares @ cost 20.0, 1000 cash div, price 19.0 => (19000 + 1000)/20000 - 1 = 0%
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

  // 10. nav with 0 rows and 1 row (no errors, sparse notice, >= 8px dots, trading estimate)
  const zeroNavPaper = { ...PAPER, nav: [], latest_nav: null };
  const portFull = Lib.computePortfolio(PAPER, {
    '515080': { code: '515080', price: 1.58166, prevClose: 1.566, changePct: 0.01, timestamp: '20261209103000' },
  });
  const since0 = Lib.buildSinceSeries(zeroNavPaper, portFull, new Date('2026-12-09T18:00:00+08:00'));
  assert.strictEqual(since0.points.length, 0);
  const bench0 = Lib.computeBenchmarkSummary(zeroNavPaper, portFull, new Date('2026-12-09T10:30:00+08:00'));
  assert.strictEqual(bench0.pct, null);
  const chart0 = Lib.renderChartModel('since', zeroNavPaper, portFull, {}, new Date('2026-12-09T18:00:00+08:00'));
  assert(chart0.svgHtml.includes('role="img"'), '0-row chart must render accessible SVG');

  // 1-row nav (non-trading)
  const oneNavPaper = { ...PAPER, nav: [PAPER.nav[0]], latest_nav: PAPER.nav[0] };
  const since1Closed = Lib.buildSinceSeries(oneNavPaper, portFull, new Date('2026-12-09T18:00:00+08:00'));
  assert.strictEqual(since1Closed.points.length, 1);
  assert.strictEqual(since1Closed.isSparse, true);
  assert(
    since1Closed.notice.includes('建仓于 2026-12-08，每个交易日收盘后增加一个点'),
    '1-row nav must show inception sparse notice'
  );
  const chart1Closed = Lib.renderChartModel('since', oneNavPaper, portFull, {}, new Date('2026-12-09T18:00:00+08:00'));
  assert(chart1Closed.svgHtml.includes('r="4.5"'), '1-row nav dots must have radius >= 4 (diameter >= 8px)');
  const benchClosed = Lib.computeBenchmarkSummary(oneNavPaper, portFull, new Date('2026-12-09T18:00:00+08:00'));
  approxEqual(benchClosed.pct, 0.0, 1e-9, 'closed bench summary');
  assert.strictEqual(benchClosed.isEstimated, false);

  // 1-row nav (trading time: adds dashed "今日估算" point & estimated benchmark summary)
  const tradingTime = new Date('2026-12-09T10:30:00+08:00');
  const since1Trading = Lib.buildSinceSeries(oneNavPaper, portFull, tradingTime);
  assert.strictEqual(since1Trading.points.length, 2);
  assert.strictEqual(since1Trading.points[1].label, '今日估算');
  assert.strictEqual(since1Trading.points[1].isEstimated, true);
  const chart1Trading = Lib.renderChartModel('since', oneNavPaper, portFull, {}, tradingTime);
  assert(chart1Trading.svgHtml.includes('stroke-dasharray="4 4"'), 'trading since chart must connect estimate with dashed line');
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

  // 12. Portfolio calculation (all failed, partial, all ok)
  const emptyRes = Lib.computePortfolio(PAPER, {});
  assert.strictEqual(emptyRes.allFailed, true);
  assert.strictEqual(emptyRes.quotedCount, 0);
  assert.strictEqual(emptyRes.totalCount, 19);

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
  assert.strictEqual(fullRes.quotedCount, 19);
  assert.strictEqual(fullRes.latestTimestamp, '20261209143005');
  const expectedMv = PAPER.holdings.reduce((acc, h) => acc + h.cost * 1.02 * h.shares, 0) +
    PAPER.etf.cost * 0.99 * PAPER.etf.shares + PAPER.cash;
  approxEqual(fullRes.totalAsset, expectedMv, 1e-4, 'totalAsset');

  delete mockQuotes[PAPER.holdings[0].code];
  const partialRes = Lib.computePortfolio(PAPER, mockQuotes);
  assert.strictEqual(partialRes.allFailed, false);
  assert.strictEqual(partialRes.quotedCount, 18);
  assert.strictEqual(partialRes.items[0].hasQuote, false);

  // 13. Static design & accessibility constraints
  assert(!/\bfetch\s*\(/.test(html), 'index.html must not use fetch()');
  assert(!html.includes('·'), 'index.html must not use middle dot ·');
  assert(!html.includes('→'), 'index.html must not use arrow →');
  assert(!/monospace/i.test(html), 'index.html must not use monospace font');
  assert(!/box-shadow/i.test(html), 'index.html must not use box-shadow');
  assert(!/border-radius/i.test(html), 'index.html must not use border-radius');
  assert(!/gradient/i.test(html), 'index.html must not use gradients');
  assert(!/text-transform\s*:\s*uppercase/i.test(html), 'index.html must not use uppercase transform');
  assert(html.includes('#2F55B0'), 'index.html must use paper series color #2F55B0');
  assert(html.includes('#A8792A'), 'index.html must use benchmark series color #A8792A');
  assert(html.includes('IBM Plex Sans'), 'index.html must load IBM Plex Sans');
  assert(html.includes('aria-pressed'), 'chart toggle buttons must use aria-pressed');
  assert(html.includes('查看数据表'), 'chart must include expandable data table');
  assert(html.includes('title="含已到账分红"'), 'since column header must include dividend tooltip');
  assert(html.includes('prefers-reduced-motion'), 'index.html must respect prefers-reduced-motion');

  console.log('selftest passed: all assertions succeeded.');
}

run();
