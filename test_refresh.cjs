const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync(process.argv[2] || 'about.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const timers = [];
const listeners = {};
const elements = {};
let requests = 0;
let fail = false;
const context = {
  console: { warn() {} }, Intl, Date, Number, String, Math, Promise,
  window: { NEWAPI_MODEL_STATUS_CONFIG: {} },
  document: {
    getElementById(id) {
      return elements[id] ||= { value: '', dataset: {}, style: {}, classList: { toggle() {} },
        addEventListener(event, callback) { listeners[id + ':' + event] = callback; } };
    },
  },
  setInterval(callback, ms) { timers.push({callback, ms}); return timers.length; },
  clearInterval() {},
  fetch() {
    requests++;
    return Promise.resolve({ ok: !fail, status: fail ? 503 : 200,
      json: () => Promise.resolve(fail ? {success:false, message:'temporarily offline'} :
        {success: true, data: requests % 2 ? { refresh_interval: 60, refresh_interval_minutes: 1 } : []}) });
  },
};

vm.runInNewContext(script, context);
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await settle();
  assert.equal(requests, 2);
  assert.equal(timers.at(-1).ms, 1800000);
  await timers.at(-1).callback();
  await settle();
  assert.equal(requests, 4);
  fail = true;
  await timers.at(-1).callback();
  await settle();
  assert.equal(timers.at(-1).ms, 1800000, 'retry also waits 30 minutes');
  fail = false;
  await listeners['ms-refresh:click']();
  await settle();
  assert.equal(timers.at(-1).ms, 1800000);
  console.log('PASS: initial load, 30-minute refresh, error recovery and manual refresh');
})().catch(error => { console.error(error); process.exitCode = 1; });
