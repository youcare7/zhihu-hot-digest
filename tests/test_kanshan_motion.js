// 看山说：本地多动作序列、加载后替换、闲时预取及完整降级。
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, '..', 'demo', 'index.html'), 'utf8');
const start = html.indexOf('const v2KanshanActionDurations =');
const end = html.indexOf('\nfunction v2RenderLede', start);
assert(start >= 0 && end > start, '找不到看山动作调度实现');
const source = html.slice(start, end);
const flush = async () => {
  for (let index = 0; index < 6; index += 1) await new Promise(resolve => setImmediate(resolve));
};

function setup({ stories = [], failLoad = false, reduced = false, connection } = {}) {
  const timers = new Map();
  const idle = [];
  const requested = [];
  const reducedListeners = new Set();
  let timerId = 0;
  class FakeImage {
    constructor() { this.complete = false; this.naturalWidth = 0; this.listeners = {}; }
    set src(value) {
      this._src = value;
      requested.push(value);
      queueMicrotask(() => {
        if (failLoad) return this.listeners.error?.(new Error('load failed'));
        this.complete = true;
        this.naturalWidth = 320;
        this.listeners.load?.();
      });
    }
    get src() { return this._src; }
    // 复现真实 Chrome：脱离文档的动画 WebP 已 load，但 decode 始终 pending。
    decode() { return new Promise(() => {}); }
    addEventListener(type, handler) { this.listeners[type] = handler; }
  }
  const reducedMotion = {
    matches: reduced,
    addEventListener(type, handler) { if (type === 'change') reducedListeners.add(handler); },
    removeEventListener(type, handler) { reducedListeners.delete(handler); },
  };
  const context = {
    console,
    Image: FakeImage,
    v2DeepReadOrigin: 'https://example.com',
    mascot: 'data:image/svg+xml,static',
    briefText: value => typeof value === 'string' ? value.trim() : '',
    reducedMotion,
    navigator: { connection },
    stories,
    active: 0,
    window: { requestIdleCallback(callback) { idle.push(callback); } },
    setTimeout(callback, delay) { timers.set(++timerId, { callback, delay }); return timerId; },
    clearTimeout(id) { timers.delete(id); },
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  function portrait() {
    return {
      src: '', dataset: {}, listeners: {},
      addEventListener(type, handler) { this.listeners[type] = handler; },
      removeEventListener(type, handler) {
        if (this.listeners[type] === handler) delete this.listeners[type];
      },
    };
  }
  function runTimer(delay) {
    const entry = [...timers.entries()].find(([, timer]) => timer.delay === delay);
    assert(entry, `找不到 ${delay} ms 定时器`);
    timers.delete(entry[0]);
    entry[1].callback();
  }
  return {
    context, portrait, requested, idle, runTimer, timers,
    reduce() {
      reducedMotion.matches = true;
      for (const listener of [...reducedListeners]) listener();
    },
    listenerCount: () => reducedListeners.size,
  };
}

(async () => {
  const sequences = setup();
  const actions = story => Array.from(sequences.context.v2KanshanActions(story));
  assert.deepStrictEqual(
    actions({ type: 'dispute', rank: 1, kanshan: { gif: 'assets/ks-ball.webp' } }),
    ['assets/ks-stroll.webp', 'assets/ks-ball.webp', 'assets/ks-idle.webp'],
  );
  assert.deepStrictEqual(
    actions({ type: 'dispute', rank: 2, kanshan: { gif: 'assets/ks-ball.webp' } }),
    ['assets/ks-ball.webp', 'assets/ks-stroll.webp', 'assets/ks-idle.webp'],
  );
  assert.deepStrictEqual(
    actions({ type: 'verify', rank: 1, kanshan: { actions: ['assets/ks-stroll.webp', 'assets/ks-pc.webp'] } }),
    ['assets/ks-stroll.webp', 'assets/ks-pc.webp'],
    '服务端明确给出的顺序不得再次被前端轮换',
  );
  assert.deepStrictEqual(
    actions({ type: 'unknown', kanshan: { gif: 'https://invalid.example/x.webp', actions: ['assets/not-allowed.webp'] } }),
    [],
    '非白名单路径不得进入加载器',
  );
  console.log('PASS 语境序列、排名轮换与路径白名单');

  const player = setup();
  const portrait = player.portrait();
  player.context.v2StartKanshanMotion(portrait, { type: 'consensus', rank: 1, kanshan: {} });
  assert.strictEqual(portrait.src, 'data:image/svg+xml,static', '解码前必须立即有静态首帧');
  assert.strictEqual(portrait.dataset.motionState, 'loading');
  await flush();
  assert.strictEqual(portrait.src, 'https://example.com/assets/ks-hi.webp');
  assert.strictEqual(portrait.dataset.motionState, 'playing');
  player.runTimer(4000);
  assert.strictEqual(portrait.src, 'data:image/svg+xml,static');
  assert.strictEqual(portrait.dataset.motionState, 'resting');
  player.runTimer(1200);
  await flush();
  assert.strictEqual(portrait.dataset.motion, 'assets/ks-pc.webp');
  player.runTimer(6000);
  player.runTimer(5200);
  await flush();
  assert.strictEqual(portrait.dataset.motion, 'assets/ks-idle.webp');
  player.runTimer(5000);
  assert.strictEqual(portrait.dataset.motionState, 'static');
  assert.strictEqual(player.listenerCount(), 0, '播放结束必须移除减少动态效果监听');
  assert.strictEqual(player.timers.size, 0, '播放结束不得残留定时器');
  console.log('PASS 三动作播放、静态休息与资源清理');

  const failure = setup({ failLoad: true });
  const failedPortrait = failure.portrait();
  failure.context.v2StartKanshanMotion(failedPortrait, { type: 'dispute', rank: 1, kanshan: {} });
  await flush();
  assert.strictEqual(failedPortrait.dataset.motionState, 'fallback');
  assert.strictEqual(failedPortrait.src, 'data:image/svg+xml,static');
  assert.strictEqual(failure.listenerCount(), 0);
  assert(vm.runInContext('v2KanshanAssetCache.size', failure.context) === 0, '失败结果不得留在缓存');

  const reduced = setup();
  const reducedPortrait = reduced.portrait();
  reduced.context.v2StartKanshanMotion(reducedPortrait, { type: 'verify', rank: 1, kanshan: {} });
  await flush();
  assert.strictEqual(reducedPortrait.dataset.motionState, 'playing');
  reduced.reduce();
  assert.strictEqual(reducedPortrait.dataset.motionState, 'static');
  assert.strictEqual(reducedPortrait.src, 'data:image/svg+xml,static');
  assert.strictEqual(reduced.timers.size, 0);
  const initiallyReduced = setup({ reduced: true });
  const staticPortrait = initiallyReduced.portrait();
  initiallyReduced.context.v2StartKanshanMotion(staticPortrait, { type: 'verify', rank: 1, kanshan: {} });
  assert.strictEqual(staticPortrait.dataset.motionState, 'static');
  assert.strictEqual(initiallyReduced.requested.length, 0, '减少动态效果时不得下载动画');
  console.log('PASS 解码失败与减少动态效果完整回退');

  const stories = [
    { type: 'dispute', rank: 1, kanshan: {} },
    { type: 'consensus', rank: 1, kanshan: {} },
    { type: 'verify', rank: 1, kanshan: {} },
  ];
  const preload = setup({ stories });
  preload.context.v2ScheduleKanshanPreload();
  assert.strictEqual(preload.requested.length, 0, '空闲回调前不得下载');
  let turns = 0;
  while (preload.idle.length) {
    preload.idle.shift()();
    await flush();
    assert(++turns <= 6, '动作去重后最多六个预取任务');
  }
  assert.strictEqual(preload.requested.length, 6);
  assert.strictEqual(new Set(preload.requested).size, 6, '相同素材不得重复下载');
  assert.strictEqual(preload.requested[0], 'https://example.com/assets/ks-stroll.webp', '当前首张卡动作优先');

  const saveData = setup({ stories, connection: { saveData: true } });
  saveData.context.v2ScheduleKanshanPreload();
  assert.strictEqual(saveData.idle.length, 0);
  assert.strictEqual(saveData.requested.length, 0);
  console.log('PASS 闲时预取、当前卡优先、去重与省流量限制');
})().catch(error => { console.error(error); process.exitCode = 1; });
