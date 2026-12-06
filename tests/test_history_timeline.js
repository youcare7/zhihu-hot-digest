// 历史脉络折叠分区门禁：并入 .v2-timeline、details 折叠、safeZhihuLink、!isDemo、零 innerHTML、无新导航胶囊。
// 运行：node tests/test_history_timeline.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'demo', 'index.html'), 'utf8').replace(/\r\n/g, '\n');

const foldStart = html.indexOf('function v2HistoryFold(ht) {');
const timelineStart = html.indexOf('function v2Timeline(story, highlights, original) {');
const timelineEnd = html.indexOf('function v2Discussion()');
assert(foldStart >= 0 && timelineStart > foldStart && timelineEnd > timelineStart, '找不到 v2HistoryFold / v2Timeline');
const foldSrc = html.slice(foldStart, timelineStart);
const timelineSrc = html.slice(timelineStart, timelineEnd);
const src = foldSrc + timelineSrc;

// 静态守卫
assert(!/innerHTML/.test(src), '历史轴渲染严禁 innerHTML');
assert(/safeZhihuLink/.test(foldSrc), '历史轴链接必须走 safeZhihuLink 白名单');
assert(!/nav|capsule|pill/i.test(foldSrc), '不得新增顶部导航胶囊');
assert(/details/.test(foldSrc), '必须使用 details 折叠');
assert(/!isDemo/.test(timelineSrc), '历史轴必须受 !isDemo 门控');

function makeNode(tag) {
  return {
    tag, className: '', textContent: '', children: [], dataset: {}, href: '',
    append(...kids) { for (const k of kids) this.children.push(k); },
    setAttribute() {}, querySelector() { return null; },
  };
}
function walk(n, visit) { if (!n || typeof n !== 'object') return; visit(n); for (const c of n.children || []) walk(c, visit); }

function makeContext(isDemo) {
  const sectionCalls = [];
  const zhihuCalls = [];
  const element = (tag, className, text) => { const n = makeNode(tag); if (className) n.className = className; if (text) n.textContent = text; return n; };
  const safeZhihuLink = (url) => { zhihuCalls.push(url); return /^https:\/\/([a-z0-9-]+\.)*zhihu\.com\//i.test(String(url)) ? { href: url, protocol: 'https:' } : null; };
  const v2HistoryCard = (point) => { const n = makeNode('li'); n.className = 'v2-step v2-event'; n.point = point; return n; };
  const sandbox = {
    element, safeZhihuLink, v2HistoryCard, isDemo,
    v2TimelineOpinions: () => makeNode('li'),
    v2TimelineCitations: () => [],
    v2TimelineNote: () => makeNode('li'),
    highlightedText: (n) => n,
    section: (label, content, className) => sectionCalls.push({ label, content, className }),
  };
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox);
  return { sandbox, sectionCalls, zhihuCalls };
}

const HT = { events: [
  { sort_key: '2017-12-00', display_date: '2017年12月', precision: 'month', text: '比特币大牛市', url: 'https://zhuanlan.zhihu.com/p/2' },
  { sort_key: '2024-01-10', display_date: '2024-01-10', precision: 'day', text: '现货ETF获批', url: 'https://zhuanlan.zhihu.com/p/1' },
] };

// live + 有事件 → details 折叠并入 .v2-timeline
{
  const { sandbox, sectionCalls } = makeContext(false);
  sandbox.v2Timeline({ sides: [], history_timeline: HT }, {}, {});
  const tl = sectionCalls.find(c => c.className === 'v2-timeline');
  assert(tl, '必须并入 .v2-timeline 分区');
  let details = null; walk(tl.content, n => { if (n.tag === 'details') details = n; });
  assert(details, 'live 且有事件时必须渲染 details 折叠');
  assert.strictEqual(details.open, true, '历史脉络须默认展开');
  assert(/历史脉络/.test(details.children[0].textContent), 'summary 标注历史脉络');
  const ol = details.children[1];
  assert(ol.children.length === 2, '事件数=2');
}
// isDemo → 不渲染历史轴
{
  const { sandbox, sectionCalls } = makeContext(true);
  sandbox.v2Timeline({ sides: [], history_timeline: HT }, {}, {});
  const tl = sectionCalls.find(c => c.className === 'v2-timeline');
  let details = null; walk(tl.content, n => { if (n.tag === 'details') details = n; });
  assert(!details, 'isDemo 不得渲染历史轴');
}
// 空事件 → 无空抽屉
{
  const { sandbox, sectionCalls } = makeContext(false);
  sandbox.v2Timeline({ sides: [], history_timeline: { events: [] } }, {}, {});
  const tl = sectionCalls.find(c => c.className === 'v2-timeline');
  let details = null; walk(tl.content, n => { if (n.tag === 'details') details = n; });
  assert(!details, '无事件不得渲染空抽屉');
}
// 非知乎链接被白名单过滤
{
  const { sandbox, zhihuCalls } = makeContext(false);
  sandbox.v2HistoryFold({ events: [{ sort_key: '2020-01-01', display_date: '2020-01-01', precision: 'day', text: 'x', url: 'https://evil.example/x' }] });
  assert(zhihuCalls.length === 1, '必须调用 safeZhihuLink');
}
console.log('test_history_timeline.js: all assertions passed');