// 双方观点与出处：新版时间轴同时呈现知乎和合规站外材料，拒绝危险链接。
// 运行：node tests/test_sides_evidence.js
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
function Node(tag) {
  this.tagName = tag;
  this.children = [];
  this.className = '';
  this.textContent = '';
  this.dataset = {};
  this.append = (...nodes) => this.children.push(...nodes);
  this.replaceChildren = (...nodes) => { this.children = nodes; };
}
Object.defineProperty(Node.prototype, 'childElementCount', { get() { return this.children.length; } });

const renderedCards = [];
const context = {
  URL,
  isDemo: false,
  document: { createElement: tag => new Node(tag) },
  v2SourceCard(reference, platform) {
    const card = new Node('a');
    card.href = reference.url;
    card.textContent = reference.title;
    card.platform = platform;
    renderedCards.push(card);
    return card;
  },
};
vm.createContext(context);
vm.runInContext(['element', 'safeSourceLink', 'citationPlatform', 'v2TimelineOpinions'].map(extract).join('\n') +
  '\nthis.render = v2TimelineOpinions;', context);

const step = context.render({
  title: '测试争议',
  type: 'dispute',
  sides: [
    { label: '甲方', claim: '观点一', evidence: [
      { title: '知乎原回答', url: 'https://www.zhihu.com/question/1/answer/11' },
      { title: '站外报道', url: 'https://news.example.com/report', platform: '示例媒体' },
      { title: '危险协议', url: 'javascript:alert(1)' },
      { title: '仿冒链接', url: 'https://www.zhihu.com.evil.example/question/1' },
    ] },
    { label: '乙方', claim: '观点二', evidence: [
      { title: '贴吧讨论', url: 'https://tieba.baidu.com/p/1' },
    ] },
    { label: '旧数据', claim: '没有出处' },
  ],
});

assert.strictEqual(renderedCards.length, 4, '危险协议不得渲染，仿冒知乎域名只能按普通站外主机处理');
assert.deepStrictEqual(Array.from(renderedCards, card => card.platform), ['知乎', '示例媒体', 'www.zhihu.com.evil.example', '百度贴吧']);
assert.deepStrictEqual(Array.from(renderedCards, card => card.textContent), ['知乎原回答', '站外报道', '仿冒链接', '贴吧讨论']);
assert.strictEqual(step.className, 'v2-step v2-opinions');
assert.strictEqual(step.children[0].textContent, '双方观点与出处');
const sides = step.children.find(node => node.className === 'sides');
assert(sides, '必须生成双方观点容器');
assert.strictEqual(sides.children.length, 3);
assert.strictEqual(sides.children[0].children[0].textContent, '甲方');
assert.strictEqual(sides.children[0].children[1].textContent, '观点一');
assert.strictEqual(sides.children[2].children.length, 2, '旧数据仍显示观点，但不伪造出处列表');
assert(html.includes('list.append(v2TimelineOpinions(story))'), '双方观点必须接入当前话题时间轴');
assert(html.includes('v2Timeline(story, highlights, original);'), '当前深读必须调用新版时间轴');
assert(html.includes('safeSourceLink(reference.url)'), '每条出处都必须经过链接安全检查');
assert(!html.includes('renderSideEvidence'), '不得回退到已移除的旧原回答渲染器');
console.log('PASS 双方观点保留知乎与站外引证，危险链接和空出处安全处理');
