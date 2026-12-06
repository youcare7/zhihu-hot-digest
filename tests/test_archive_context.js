// 历史归档必须显示对应日期和“归档”栏目，不得沿用首页“今日”上下文。
// 运行：node tests/test_archive_context.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, '..', 'demo', 'index.html'), 'utf8');
const source = html.match(/function updateIssueContext\(\) \{[\s\S]*?\n\}/);
assert(source, '找不到 updateIssueContext');
assert(source[0].includes("document.getElementById('guard-summary')"),
  '初始化阶段不得提前访问尚未初始化的 byId，否则整页脚本会因 TDZ 中断');
assert(!source[0].includes("byId('guard-summary')"),
  '防幻觉摘要必须在完整页面上安全初始化');

function render(pathname) {
  const nodes = {
    'insight-title': { textContent: '今日洞察' },
    'directory-title': { textContent: '今日目录' },
    'guard-summary': { textContent: '', hidden: true },
  };
  const homeLink = { href: '#today' };
  const context = {
    date: '2026-12-04',
    location: { pathname },
    serviceDigest: {},
    briefText: value => typeof value === 'string' ? value.trim() : '',
    byId(id) { return nodes[id]; },
    document: {
      title: '热榜深潜简报 · 今日热点',
      getElementById(id) { return nodes[id]; },
      querySelectorAll() { return [homeLink]; },
    },
  };
  vm.createContext(context);
  vm.runInContext(source[0] + '\nupdateIssueContext();', context);
  return { title: context.document.title, nodes };
}

const archive = render('/archive/2026-12-04/');
assert.strictEqual(archive.title, '2026-12-04 归档 · 热榜深潜简报');
assert.strictEqual(archive.nodes['insight-title'].textContent, '归档洞察');
assert.strictEqual(archive.nodes['directory-title'].textContent, '归档目录');
assert(!archive.title.includes('今日'), '历史归档标题不能写成今日热点');

const today = render('/');
assert.strictEqual(today.title, '热榜深潜简报 · 今日热点');
assert.strictEqual(today.nodes['insight-title'].textContent, '今日洞察');
assert.strictEqual(today.nodes['directory-title'].textContent, '今日目录');

assert(html.includes("bindGallery(directory, byId('directory-title').textContent)"),
  '目录滑动手势的无障碍名称必须跟随归档上下文');
assert(html.includes("label: byId('insight-title').textContent"), '阅读进度必须跟随洞察标题');
assert(html.includes("label: byId('directory-title').textContent"), '阅读进度必须跟随目录标题');
console.log('PASS 归档日期、页面标题、栏目和导航上下文；首页保持今日语义');
