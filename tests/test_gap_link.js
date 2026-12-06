// 证据缺口：新版时间轴保留原始待核实语义，高亮使用安全 DOM。
// 运行：node tests/test_gap_link.js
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
  this.append = (...nodes) => this.children.push(...nodes);
  this.replaceChildren = (...nodes) => { this.children = nodes; };
}
const context = { document: {
  createElement: tag => new Node(tag),
  createDocumentFragment: () => new Node('#fragment'),
} };
vm.createContext(context);
vm.runInContext(extract('element') + '\n' + extract('highlightedText') + '\nthis.highlight = highlightedText;', context);

const gap = '需要核对 <img src=x onerror=alert(1)> 对应的正式文件，目前尚未取得原文。';
const node = context.highlight(new Node('p'), gap, ['正式文件']);
const allText = value => typeof value === 'string' ? value : (value.textContent || '') + value.children.map(allText).join('');
assert.strictEqual(allText(node), gap, '高亮不得改写证据缺口文本');
const hasHighlight = value => typeof value !== 'string' && (value.tagName === 'mark' && value.textContent === '正式文件' || value.children.some(hasHighlight));
assert(hasHighlight(node));
assert(!html.includes('innerHTML'), '缺口与引证不得使用 innerHTML 拼接');
assert(html.includes("section('还缺什么证据',"), '深读文章必须保留证据缺口板块');
assert(html.includes("story.gap || '本期暂无可明确列出的证据缺口。'"), '缺失时必须明确显示空态而非伪造内容');
assert(html.includes("['.v2-gap', '证据缺口'"), '阅读进度必须能定位新版证据缺口');
assert(!html.includes('renderGapLink'), '不得回退到已移除的旧缺口链接卡片');
assert(!html.includes('已补上这块拼图'), '不得把候选材料自动宣称为已补齐证据');
assert(!html.includes('gap-ask'), '追问按钮已撤掉');
console.log('PASS 新版证据缺口原文、安全高亮与空态保留');
