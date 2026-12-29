'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.resolve(__dirname, '..', '..');
const SCRIPTS = [
  'services/frontend/src/monitoring.js',
];

const fa = new Intl.NumberFormat('fa-IR', {maximumFractionDigits: 1});
const faNum = value => value == null ? '—' : fa.format(Number(value) || 0);
const secs = value => value == null || !Number.isFinite(Number(value)) ? '—' :
  Number(value) < 60 ? `${Number(value).toFixed(1)} ثانیه` :
  Number(value) < 3600 ? `${(Number(value) / 60).toFixed(1)} دقیقه` :
  `${(Number(value) / 3600).toFixed(1)} ساعت`;

function makeElement() {
  const listeners = new Map();
  return {
    innerHTML: '',
    textContent: '',
    value: '',
    checked: false,
    disabled: false,
    hidden: false,
    style: {},
    dataset: {},
    classList: {toggle() {}, add() {}, remove() {}, contains() { return false; }},
    addEventListener(type, fn) { listeners.set(type, fn); },
    insertAdjacentHTML() {},
    _listeners: listeners,
  };
}

function overview(eta) {
  return {
    books: 1,
    statuses: {completed: 0, running: 1},
    chunks: {pending: 2},
    eta,
  };
}

function liveLlm(clients, available = true) {
  return {
    available,
    at: 1700000000,
    capacity: 100,
    active: 0,
    max_concurrency: 100,
    queued: 0,
    slots_available: 100,
    total_completed: 0,
    total_failed: 0,
    total_retries: 0,
    target_reached: false,
    clients: clients || {},
  };
}

function createContext(file, {overviewData, liveLlmData}) {
  const elements = new Map();
  const getElement = id => {
    if (!elements.has(id)) elements.set(id, makeElement());
    return elements.get(id);
  };
  const state = {overview: overviewData, liveLlm: liveLlmData};
  const route = url => {
    const value = String(url);
    if (value.startsWith('/v1/ops/overview')) return state.overview;
    if (value.startsWith('/v1/ops/live-pipeline')) {
      return {
        at: 1700000000, stages: {}, queued: 0, between_stages: 0,
        paused: 0, completed: 0, failed: 0, total_jobs: 0, items: [],
      };
    }
    if (value.startsWith('/v1/ops/live-llm')) return state.liveLlm;
    if (value.startsWith('/v1/ops/services')) {
      return {services: [], workers: [], rabbitmq: {available: false}, telemetry: {}};
    }
    if (value.startsWith('/v1/ops/jobs')) return {items: [], next_cursor: null};
    if (value.startsWith('/v1/ops/analytics')) {
      return {points: [], book_points: [], rejections: []};
    }
    if (value.startsWith('/v1/admin/retention')) return {items: []};
    return {};
  };
  const document = {
    hidden: false,
    body: makeElement(),
    getElementById: getElement,
    querySelectorAll: () => [],
    querySelector: () => makeElement(),
    addEventListener() {},
  };
  const sandbox = {
    console,
    Intl,
    URLSearchParams,
    AbortController,
    crypto: global.crypto,
    fetch: async url => {
      const payload = route(url);
      return {
        ok: true,
        status: 200,
        headers: {get: name => name.toLowerCase() === 'content-type' ? 'application/json' : ''},
        json: async () => payload,
        text: async () => JSON.stringify(payload),
      };
    },
    setTimeout: () => 0,
    clearTimeout() {},
    setInterval: () => 0,
    clearInterval() {},
    document,
    location: {hash: '#monitor'},
    addEventListener() {},
    confirm: () => true,
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(ROOT, file), 'utf8'), sandbox, {filename: file});
  return {get: getElement};
}

async function waitFor(predicate, label, timeoutMs = 2000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    if (predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  assert.fail(`timed out waiting for ${label}`);
}

function clientNames(html) {
  return [...html.matchAll(/<div><strong>([^<]+)<\/strong>/g)].map(match => match[1]);
}

function clickMore(context) {
  const holder = context.get('liveLLMClients');
  const handler = holder._listeners.get('click');
  assert.ok(handler, 'live clients click handler should be registered');
  handler({
    target: {closest: selector => selector === '[data-live-clients-more]' ? {} : null},
  });
}

for (const file of SCRIPTS) {
  test(`${file}: renders attributed ETA details in kpiEtaSub`, async () => {
    const eta = {
      pending_known_chunks: 2,
      books_with_unknown_chunk_count: 1,
      eta_seconds: 125,
      lower_seconds: 100,
      upper_seconds: 160,
      uncertainty: 'approximate 95% Poisson bounds; assumes stationary throughput, excludes unknown books',
    };
    const context = createContext(file, {
      overviewData: overview(eta),
      liveLlmData: liveLlm({}),
    });
    await waitFor(
      () => context.get('kpiEtaSub').textContent.includes('Chunk در انتظار'),
      'ETA text',
    );
    const expected = `Chunk در انتظار: ${faNum(eta.pending_known_chunks)} · ETA: ${secs(eta.eta_seconds)} ثانیه · بازه تقریبی: ${faNum(eta.lower_seconds)} تا ${faNum(eta.upper_seconds)} · ${eta.uncertainty} · کتاب با تعداد Chunk نامعلوم: ${faNum(eta.books_with_unknown_chunk_count)}`;
    assert.equal(context.get('kpiEtaSub').textContent, expected);
    assert.equal(context.get('kpiEta').textContent, secs(eta.eta_seconds));
  });

  test(`${file}: keeps fallback ETA text when pending chunks are unknown`, async () => {
    const context = createContext(file, {
      overviewData: overview({}),
      liveLlmData: liveLlm({}),
    });
    await waitFor(
      () => context.get('kpiEtaSub').textContent.length > 0,
      'fallback ETA text',
    );
    assert.equal(
      context.get('kpiEtaSub').textContent,
      'برآورد فقط برای چانک‌های شناخته‌شده',
    );
    assert.equal(context.get('kpiEta').textContent, '—');
  });

  test(`${file}: shows idle message when all LLM clients are inactive`, async () => {
    const context = createContext(file, {
      overviewData: overview({}),
      liveLlmData: liveLlm({
        'idle-a': {active: 0, queued: 4, completed: 2, failed: 0},
        'idle-b': {active: 0, queued: 0, completed: 0, failed: 1},
      }),
    });
    await waitFor(
      () => context.get('liveLLMClients').innerHTML.length > 0,
      'idle LLM clients message',
    );
    const html = context.get('liveLLMClients').innerHTML;
    assert.match(html, /هیچ Client درخواست فعالی ندارد\./);
    assert.ok(!html.includes('data-live-clients-more'));
    assert.ok(!html.includes('idle-a') && !html.includes('idle-b'));
  });

  test(`${file}: filters inactive clients, sorts by active desc/name, and paginates by 10`, async () => {
    const clients = {};
    for (let i = 1; i <= 23; i += 1) {
      const name = `worker-${String(i).padStart(2, '0')}`;
      clients[name] = {active: i, queued: i % 3, completed: 10 * i, failed: 0, retried: 1};
    }
    clients['tie-b'] = {active: 100, queued: 0, completed: 1, failed: 0};
    clients['tie-a'] = {active: 100, queued: 0, completed: 1, failed: 0};
    clients.top = {active: 101, queued: 0, completed: 1, failed: 0};
    clients['idle-a'] = {active: 0, queued: 4, completed: 2, failed: 0};
    clients['idle-b'] = {active: 0, queued: 0, completed: 0, failed: 0};
    const expected = Object.entries(clients)
      .filter(([, value]) => Number(value.active) > 0)
      .sort((a, b) => Number(b[1].active) - Number(a[1].active) || a[0].localeCompare(b[0]))
      .map(([name]) => name);

    const context = createContext(file, {
      overviewData: overview({}),
      liveLlmData: liveLlm(clients),
    });
    await waitFor(
      () => context.get('liveLLMClients').innerHTML.includes('top'),
      'active LLM clients',
    );

    let html = context.get('liveLLMClients').innerHTML;
    let names = clientNames(html);
    assert.deepEqual(names, expected.slice(0, 10));
    assert.deepEqual(names.slice(0, 3), ['top', 'tie-a', 'tie-b']);
    assert.ok(!html.includes('idle-a') && !html.includes('idle-b'));
    assert.ok(html.includes(`فعال ${faNum(101)}`));
    assert.ok(html.includes(`نمایش ${faNum(10)} دیگر`));
    assert.ok(html.includes(`(${faNum(26)} فعال)`));

    clickMore(context);
    html = context.get('liveLLMClients').innerHTML;
    names = clientNames(html);
    assert.deepEqual(names, expected.slice(0, 20));
    assert.ok(html.includes(`نمایش ${faNum(6)} دیگر`));

    clickMore(context);
    html = context.get('liveLLMClients').innerHTML;
    names = clientNames(html);
    assert.deepEqual(names, expected);
    assert.ok(!html.includes('data-live-clients-more'));
    assert.ok(!html.includes('idle-a') && !html.includes('idle-b'));
  });

  test(`${file}: clears live LLM clients when caller metrics are unavailable`, async () => {
    const context = createContext(file, {
      overviewData: overview({}),
      liveLlmData: liveLlm({}, false),
    });
    await waitFor(
      () => context.get('liveLLMUpdated').textContent.includes('قطع'),
      'unavailable LLM caller state',
    );
    assert.equal(context.get('liveLLMClients').innerHTML, '');
    assert.match(context.get('liveLLMNumbers').innerHTML, /در دسترس نیست/);
  });
}
