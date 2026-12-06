// 评审阅读路径：动态荧光笔、异步深读高亮与来源时间标签。
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, '..', 'demo', 'index.html'), 'utf8');
function extract(name) {
  const match = html.match(new RegExp('function ' + name + '\\([^)]*\\) \\{[\\s\\S]*?\\n\\}'));
  assert(match, '找不到 ' + name);
  return match[0];
}
function node(tag, className = '', text = '') {
  return {
    tag, className, textContent: text, children: [], dataset: {}, attributes: {},
    style: { values: {}, setProperty(key, value) { this.values[key] = value; } },
    classList: { remove() {} },
    append(...children) { this.children.push(...children); },
    prepend(...children) { this.children.unshift(...children); },
    addEventListener(type, handler) { (this.listeners ||= {})[type] = handler; },
    setAttribute(key, value) { this.attributes[key] = value; },
    removeAttribute(key) { delete this.attributes[key]; },
  };
}

// 指针移动应把真实局部坐标写入 CSS 变量；非鼠标不触发。
{
  const article = node('article');
  const context = {
    element: node,
    article,
    reducedMotion: { matches: false },
    canSpotlight: { matches: true },
    v2DeepReadOrigin: 'https://example.com',
    mascot: 'https://example.com/mascot.svg',
    briefText: value => typeof value === 'string' ? value.trim() : '',
    highlightedText(target, text) { target.textContent = text; return target; },
    v2LinkedCard(url, className) { const result = node('a', className); result.href = url; return result; },
    v2StartKanshanMotion(target, story) { target.dataset.motion = story.kanshan.gif; },
  };
  vm.createContext(context);
  vm.runInContext(extract('v2RenderLede') + '\nthis.render = v2RenderLede;', context);
  context.render({ punch: '先看争议焦点', kanshan: { gif: 'assets/ks-idle.webp' } }, { punch: ['争议'] }, 'https://www.zhihu.com/question/1');
  const primary = article.children[0].children[1].children[0];
  assert.strictEqual(primary.className, 'sharp-take');
  primary.getBoundingClientRect = () => ({ left: 100, top: 80 });
  primary.listeners.pointermove({ pointerType: 'mouse', clientX: 137, clientY: 119 });
  assert.deepStrictEqual(primary.style.values, { '--spot-x': '37px', '--spot-y': '39px' });
  primary.listeners.pointermove({ pointerType: 'touch', clientX: 200, clientY: 200 });
  assert.deepStrictEqual(primary.style.values, { '--spot-x': '37px', '--spot-y': '39px' });
  const portrait = article.children[0].children[0].children[0];
  assert.strictEqual(portrait.src, 'https://example.com/mascot.svg', '解码前先显示静态看山');
  assert.strictEqual(portrait.dataset.motion, 'assets/ks-idle.webp', '当前条目必须交给动作调度器');
  console.log('PASS 动态荧光笔真实坐标、触摸隔离与看山调度入口');
}

// 模拟异步索引与详情返回：插入时间轴后必须重新观察，长摘要分段后也必须重新观察。
async function testAsyncEntrance() {
  const observed = [];
  let copy;
  let resolveIndex;
  let resolveDetail;
  const index = { topic_key: 'safe-topic', title: '主题' };
  const detail = { topic_key: 'safe-topic', title: '主题', summary: '审核摘要第一段\n\n审核摘要第二段', events: [{}] };
  const context = {
    element: node,
    section(label, content) { copy = content; copy.isConnected = true; },
    v2LoadPublishedTopics: () => new Promise(resolve => { resolveIndex = resolve; }),
    v2TopicForStory: () => index,
    v2LoadTopicDetail: () => new Promise(resolve => { resolveDetail = resolve; }),
    v2RenderTimelineHistory() { observed.push('timeline'); },
    v2RenderFirstAppearance() { throw new Error('匹配成功时不应渲染首次上榜'); },
    readingEntrance: { observeNew(target) { observed.push(target); } },
  };
  vm.createContext(context);
  vm.runInContext(extract('v2RenderSynthesis') + '\nthis.render = v2RenderSynthesis;', context);
  context.render({ title: '主题' });
  assert.strictEqual(observed.length, 0, 'Promise 未返回前不得伪报高亮就绪');
  resolveIndex([index]);
  await new Promise(resolve => setImmediate(resolve));
  resolveDetail(detail);
  await new Promise(resolve => setImmediate(resolve));
  assert.strictEqual(observed[0], 'timeline');
  assert.strictEqual(observed[1], copy, '异步插入后必须观察实际摘要容器');
  assert.strictEqual(copy.children[0].textContent, '审核摘要第一段');
  assert.strictEqual(copy.children[1].textContent, '审核摘要第二段');
  assert.strictEqual(copy.children[0].attributes.role, undefined);
  console.log('PASS 异步时间轴与摘要插入后的高亮观察');
}

assert(html.includes("source.timeKind === 'answer_updated' ? '回答更新'"), '知乎 EditTime 必须标为回答更新');
assert(html.includes("source.timeKind === 'source_updated' ? '来源更新'"), '其他来源时间必须标为来源更新');
assert(html.includes("published ? (sourceTimeLabel || '来源更新') : '本期收录'"), '不得把 EditTime 冒充事件时间');
console.log('PASS 来源更新时间与事件时间分离');

testAsyncEntrance().catch(error => { console.error(error); process.exitCode = 1; });
