// Browserless deterministic network/timer harness for the actual Vue setup code.
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const {withModules} = require('./load_modules.cjs');
const source = fs.readFileSync(path.join(__dirname, '../../app/static/app.js'), 'utf8');
const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
const response = (body = {}, headers = {}, status = 200) => ({
  ok: status >= 200 && status < 300, status, json: async () => body,
  headers: {get(name) {return headers[name.toLowerCase()] ?? null;}},
});
function createUI({code = source, url = 'http://localhost:8768/'} = {}) {
  let ui, timerId = 0;
  const requests = [], timers = new Map(), watchers = [], mounts = [], unmounts = [];
  const events = new Map();
  const document = {hidden: false, body: {style: {}},
    documentElement: {setAttribute() {}, classList: {add() {}, remove() {}}},
    querySelector() {return null;}, getElementById() {return null;},
    addEventListener: (name, callback) => events.set(name, callback),
    removeEventListener: (name, callback) => {if (events.get(name) === callback) events.delete(name);},
  };
  const window = {location: new URL(url), scrollTo() {}, innerWidth: 1200, innerHeight: 900,
    matchMedia: () => ({matches: true, addEventListener() {}, removeEventListener() {}}),
    addEventListener() {}, removeEventListener() {},
    history: {pushState() {}, replaceState() {}},
  };
  const setTimer = (fn, delay) => {timers.set(++timerId, {fn, delay}); return timerId;};
  vm.runInNewContext(withModules(code), {
    Vue: {nextTick: () => Promise.resolve(), ref: value => ({value}), reactive: value => value,
      computed: fn => ({get value() {return fn();}}), watch: (value, callback) => watchers.push({value, callback}),
      onMounted: fn => mounts.push(fn), onBeforeUnmount: fn => unmounts.push(fn),
      createApp: options => ({mount() {ui = options.setup();}})},
    localStorage: {getItem() {}, setItem() {}}, sessionStorage: {getItem() {}, setItem() {}},
    console: {log() {}, error() {}}, URLSearchParams, AbortController, URL, window, document,
    setTimeout: setTimer, clearTimeout: id => timers.delete(id),
    setInterval: setTimer, clearInterval: id => timers.delete(id),
    fetch: (url, options) => new Promise((resolve, reject) => {
      const request = {url, options, done: false,
        resolve: value => {request.done = true; resolve(value);},
        reject: value => {request.done = true; reject(value);}};
      requests.push(request);
    }),
  });
  return {
    ui, requests, timers, document, window,
    async mount() {mounts.forEach(fn => fn()); await flush();},
    async tab(name) {
      ui.currentTab.value = name;
      watchers.filter(w => w.value === ui.currentTab).forEach(w => w.callback(name));
      await flush();
    },
    async visible(visible) {document.hidden = !visible; events.get('visibilitychange')?.(); await flush();},
    async unmount() {unmounts.forEach(fn => fn()); await flush();},
    pending(prefix) {return requests.filter(r => !r.done && r.url.startsWith(prefix));},
    async settle(body = {}) {
      for (let round = 0; round < 5; round++) {
        const pending = requests.filter(r => !r.done);
        if (!pending.length) return;
        pending.forEach(r => r.resolve(response(typeof body === 'function' ? body(r) : body)));
        await flush();
      }
    },
    fire(delay) {
      const found = [...timers].find(([, timer]) => timer.delay === delay);
      if (!found) throw new Error('No timer at ' + delay);
      timers.delete(found[0]);
      return found[1].fn();
    },
  };
}
module.exports = {createUI, response, flush};
