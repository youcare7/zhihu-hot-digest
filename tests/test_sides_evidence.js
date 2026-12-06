// 双方观点与出处：当前卡片阅读器同时呈现知乎和合规站外材料，拒绝危险链接。
// 运行：node tests/test_sides_evidence.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, '..', 'demo', 'index.html'), 'utf8');
function extract(name) {
  const m = html.match(new RegExp('function ' + name + '\\([^)]*\\) \\{[\\s\\S]*?\\n\\}'));
  assert(m, '找不到 ' + name);
  return m[0];
}
function Node(tag) {
  this.tagName = tag;
  this.children = [];
  this.className = '';
  this.textContent = '';
  this.append = (...nodes) => this.children.push(...nodes);
  this.replaceChildren = (...nodes) => { this.children = nodes; };
}
Object.defineProperty(Node.prototype, 'childElementCount', { get() { return this.children.length; } });

const article = new Node('article');
const renderedCards = [];
const context = {
  URL,
  document: { createElement: tag => new Node(tag) },
  article,
  isDemo: false,
  stateNames: { dispute: '吵翻天' },
  citationHighlight: null,
  byId: () => new Node('span'),
  resetReferenceFocus() {},
  renderLede() {},
  highlightedText: node => node,
  renderVote() {},
  renderDeepArticle() {},
  renderCreator() {},
  renderShare() {},
  renderWebEvidence() {},
  renderPlatformCitations() {},
  sourceList: () => new Node('ul'),
  sourceCard(reference, platform) {
    const card = new Node('a');
    card.href = reference.url;
    card.textContent = reference.title;
    card.platform = platform;
    renderedCards.push(card);
    return card;
  },
};
vm.createContext(context);
vm.runInContext([
  'element', 'safeSourceLink', 'safeZhihuLink', 'citationPlatform', 'section', 'renderArticle',
].map(extract).join('\n') + '\nthis.render = renderArticle;', context);

context.render({
  rank: 1,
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
const sideSection = article.children.find(node => node.children[0]?.textContent === '双方观点与出处');
assert(sideSection, '必须生成双方观点与出处板块');
const panels = sideSection.children[1].children;
assert.strictEqual(panels.length, 3);
assert.strictEqual(panels[0].children[0].textContent, '甲方');
assert.strictEqual(panels[0].children[1].textContent, '观点一');
assert.strictEqual(panels[2].children.length, 2, '旧数据仍显示观点，但不伪造出处列表');
assert(html.includes("section('双方观点与出处', sides)"), '深读文章必须接入双方观点与出处');
assert(html.includes('safeSourceLink(reference.url)'), '每条出处都必须经过链接安全检查');
assert(!html.includes('renderSideEvidence'), '不得回退到已移除的旧原回答渲染器');

console.log('PASS 双方观点保留知乎与站外引证，危险链接和空出处安全处理');
