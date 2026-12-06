// 第二代卡片：真实 pointer 手势、首卡默认值、触摸提示与站内归档路由。
// 运行：node tests/test_mobile_interactions.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, '..', 'demo', 'index.html'), 'utf8');
const start = html.indexOf("stage.addEventListener('pointerdown'");
const end = html.indexOf('\nlet wheelDelta = 0;', start);
assert(start >= 0 && end > start, '找不到新版卡片 pointer 手势代码');
const interactionSource = html.slice(start, end);
assert(html.includes('let active = 0;'), '首页必须默认第一张真实热榜卡');
assert(!html.includes('const holdPreviewDelay = 400;'), '不得回退到已移除的长按计时器');
assert(!html.includes('DeviceOrientationEvent'), '新版不得保留无入口的陀螺仪权限代码');

class FakeTarget {
  constructor() {
    this.listeners = new Map();
    this.attributes = new Map();
    this.classList = new Set();
    this.classList.remove = this.classList.delete.bind(this.classList);
    this.clientWidth = 375;
  }
  addEventListener(type, listener) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(listener);
  }
  emit(type, properties = {}) {
    const event = { type, target: this, ...properties };
    for (const listener of this.listeners.get(type) || []) listener(event);
  }
  setAttribute(name, value = '') { this.attributes.set(name, String(value)); }
  removeAttribute(name) { this.attributes.delete(name); }
  hasAttribute(name) { return this.attributes.has(name); }
  closest(selector) { return selector === '.card' ? this : null; }
  setPointerCapture(id) { this.captured = id; }
}

function setup() {
  const stage = new FakeTarget();
  const cards = [new FakeTarget(), new FakeTarget(), new FakeTarget()];
  const timers = new Map();
  const opens = [];
  const targets = [];
  let timerId = 0;
  const context = {
    stage, cards, console,
    detail: { open: false },
    reducedMotion: { matches: false },
    pointer: null,
    target: 0,
    draggedClick: false,
    resetCardTilt() {},
    tiltCardAt() {},
    openStoryCard(index) { opens.push(index); },
    setTarget(next) { targets.push(next); context.target = next; },
    setTimeout(callback, delay) { timers.set(++timerId, { callback, delay }); return timerId; },
  };
  vm.createContext(context);
  vm.runInContext(interactionSource, context);
  const event = (target, type, properties = {}) => ({
    type, target, pointerId: 7, isPrimary: true, pointerType: 'touch', button: 0,
    clientX: 180, clientY: 500, timeStamp: 100, ...properties,
  });
  return {
    context, stage, cards, opens, targets, event,
    state: () => vm.runInContext('({ pointer, draggedClick })', context),
    runTimer(delay) {
      const entry = [...timers.entries()].find(([, timer]) => timer.delay === delay);
      if (!entry) return false;
      timers.delete(entry[0]);
      entry[1].callback();
      return true;
    },
  };
}

{
  const h = setup();
  h.stage.emit('pointerdown', h.event(h.cards[0], 'pointerdown'));
  assert(h.cards[0].hasAttribute('data-card-held'), '触摸首卡应有即时按压反馈');
  h.stage.emit('pointerup', h.event(h.cards[0], 'pointerup'));
  assert.deepStrictEqual(h.opens, [0], '短按必须打开当前第一张卡');
  assert.strictEqual(h.cards[0].hasAttribute('data-card-held'), false);
  assert.strictEqual(h.state().pointer, null);
  assert.strictEqual(h.state().draggedClick, false);
  console.log('PASS 默认首卡与短按打开');
}

{
  const h = setup();
  h.stage.emit('pointerdown', h.event(h.cards[0], 'pointerdown'));
  h.stage.emit('pointermove', h.event(h.cards[0], 'pointermove', { clientX: 250, timeStamp: 140 }));
  assert.strictEqual(h.state().pointer.dragging, true);
  assert(h.targets.length > 0 && h.targets[0] < 0, '横向手势必须驱动换卡');
  assert.strictEqual(h.stage.captured, 7);
  h.stage.emit('pointerup', h.event(h.cards[0], 'pointerup', { timeStamp: 600 }));
  assert.deepStrictEqual(h.opens, [], '拖动后不得误开文章');
  assert.strictEqual(h.state().pointer, null);
  assert.strictEqual(h.state().draggedClick, true);
  assert.strictEqual(h.stage.classList.has('is-dragging'), false);
  assert(h.runTimer(120));
  assert.strictEqual(h.state().draggedClick, false);
  console.log('PASS 横向换卡、兼容点击抑制与清理');
}

for (const action of ['scroll', 'pointercancel', 'lostpointercapture']) {
  const h = setup();
  h.stage.emit('pointerdown', h.event(h.cards[0], 'pointerdown'));
  if (action === 'scroll') {
    h.stage.emit('pointermove', h.event(h.cards[0], 'pointermove', { clientY: 540, timeStamp: 140 }));
    assert.strictEqual(h.state().pointer.scrolling, true);
    h.stage.emit('pointerup', h.event(h.cards[0], 'pointerup', { timeStamp: 600 }));
  } else {
    const target = action === 'lostpointercapture' ? h.stage : h.cards[0];
    h.stage.emit(action, h.event(target, action, { timeStamp: 600 }));
  }
  assert.deepStrictEqual(h.opens, [], action + ' 后不得打开文章');
  assert.strictEqual(h.state().pointer, null, action + ' 后不得残留 pointer');
  assert.strictEqual(h.cards[0].hasAttribute('data-card-held'), false);
}
console.log('PASS 纵向滚动、取消和丢失捕获均安全清理');

{
  const h = setup();
  h.stage.emit('pointerdown', h.event(h.cards[0], 'pointerdown'));
  h.stage.emit('pointerdown', h.event(h.cards[1], 'pointerdown', { isPrimary: false, pointerId: 9 }));
  assert.strictEqual(h.state().pointer.id, 7, '第二根手指不得覆盖当前手势');
  h.stage.emit('pointerup', h.event(h.cards[1], 'pointerup', { pointerId: 9 }));
  assert.strictEqual(h.state().pointer.id, 7, '非当前触点松开不得结束手势');
}
console.log('PASS 非主触点隔离');

{
  const hint = { textContent: '' };
  const source = html.match(/function updateHint\(\) \{[\s\S]*?\n\}/);
  assert(source, '找不到 updateHint');
  const context = { finePointer: { matches: false }, byId: () => hint };
  vm.createContext(context);
  vm.runInContext(source[0] + '\nupdateHint();', context);
  assert.match(hint.textContent, /左右滑动/);
  context.finePointer.matches = true;
  vm.runInContext('updateHint();', context);
  assert.match(hint.textContent, /拖动/);
}
console.log('PASS 触摸与桌面提示匹配实际手势');

assert(html.includes("location.assign('/archive/' + encodeURIComponent(issueDate) + '/#directory')"),
  '真实归档必须进入同日完整简报路由');
assert(!html.includes('archiveRepo'), '归档不得依赖 GitHub 源码地址');
assert(!html.includes("repo + '/data/archive/'"), '归档不得使用内嵌旧提交');
console.log('PASS 真实归档站内路由');

// 状态文字必须在卡片舞台之外参与正常布局，不能回到会被卡面覆盖的绝对定位层。
assert(html.includes('class="stage-status" id="stage-status"'),
  '封面必须保留状态文字');
assert(html.indexOf('id="stage-status"') < html.indexOf('id="stage"'),
  '状态文字必须位于卡片舞台之前');
assert(html.includes('.stage-status{display:block;position:static;'),
  '状态文字必须参与正常文档流，不能与卡片堆叠');
assert(html.includes('font-size:clamp(2.25rem,4.2vw,3.5rem)'),
  '桌面封面状态文字不得超出卡片上方安全区');
assert(html.includes('.stage-status{font-size:clamp(1.75rem,8vw,2.25rem)}'),
  '移动封面状态文字不得超出卡片上方安全区');
console.log('PASS 封面状态文字不被卡面遮挡');

// 看山按条目恢复动画，归档使用根域名资源，并为减少动态效果与加载失败保留静态图。
assert(html.includes('!reducedMotion.matches && /^assets\\/ks-[a-z0-9-]+\\.webp$/i.test(kanshanGif)'),
  '看山动画必须校验本地 WebP 路径并尊重减少动态效果偏好');
assert(html.includes('? `${v2DeepReadOrigin}/${kanshanGif}` : \'\';'),
  '看山动画必须在首页、归档和独立 HTML 中使用可达资源根路径');
assert(html.includes('portrait.src = animatedMascot || mascot;'),
  '看山必须优先使用条目动画并保留静态图兜底');
assert(html.includes("portrait.addEventListener('error'"),
  '看山动画加载失败必须回退静态图');
console.log('PASS 看山按条目播放动画且可安全降级');
