// 第二代卡片阅读架构的导航与真实归档路由契约。
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, '..', 'demo', 'index.html'), 'utf8');
[
  'id="brief"', 'id="directory"', 'id="directory-cards"',
  'id="previous"', 'id="next"', 'id="detail"', 'id="close-reading"',
  'id="archive-deck"', 'id="archive-stage"', 'id="v2-archive-issue"', 'id="weekly-list"',
  'function openReading(', 'function openStoryCard(', 'function bindGallery(',
  'ArrowLeft', 'ArrowRight', "stage.addEventListener('pointerdown'",
  "stage.addEventListener('pointerup'", 'prefers-reduced-motion',
  "const isDemo = !hasServiceBrief || serviceBrief?.source === 'demo'",
  'function safeSourceLink(', 'href="#today"',
  'function v2Timeline(story, highlights, original)',
].forEach(marker => assert(html.includes(marker), `缺少当前卡片导航契约：${marker}`));

assert(!html.includes('id="timeline"'), '独立话题时间轴页面必须移除');
assert(!html.includes('href="#timeline"'), '独立话题时间轴导航入口必须移除');
assert(!html.includes('function v2TimelinePage('), '独立话题时间轴加载器必须移除');
assert(!html.includes('id="reader-pages"'), '当前卡片架构不应回退到旧分页阅读器');
assert(!html.includes('独立分页测试版'), '正式版本不得保留测试版提示');
assert(!html.includes('>守卫</'), '导航不得继续使用难懂的“守卫”名称');
assert(html.includes('function updateIssueContext()'), '归档上下文修复不得丢失');
assert(html.includes('link.href = original;'), '时间轴原帖必须使用 safeZhihuLink 返回的安全 URL 字符串');
assert(!html.includes('link.href = original.href'), 'safeZhihuLink 返回字符串，不得拼接成 /undefined');

const oneCard = html.match(/function oneCard\(direction\) \{[\s\S]*?\n\}/);
assert(oneCard, '找不到单卡切换函数');
const calls = [];
const stepContext = { target: 1.4, setTarget: value => calls.push(value) };
vm.createContext(stepContext);
vm.runInContext(oneCard[0] + '\noneCard(1); oneCard(-1);', stepContext);
assert.deepStrictEqual(calls, [2, 0], '下一张与上一张必须基于当前整数位置步进');

const routeSource = html.match(/function v2SetPage\(\) \{[\s\S]*?\n\}/);
assert(routeSource, '找不到 v2SetPage');
function route(hash, records = { '2026-12-06': [{}] }) {
  const links = ['#today', '#directory', '#archive', '#sources'].map(hashValue => ({
    hash: hashValue, attrs: {},
    setAttribute(name, value) { this.attrs[name] = value; },
    removeAttribute(name) { delete this.attrs[name]; },
  }));
  const sections = ['directory', 'archive', 'weekly', 'sources'].map(id => ({
    id, attrs: {}, toggleAttribute(name, force) { this.attrs[name] = force; },
  }));
  const archivePage = { hidden: true, toggleAttribute() {} };
  const body = { dataset: {}, attrs: {}, toggleAttribute(name, force) { this.attrs[name] = force; } };
  const redirects = [];
  const shown = [];
  const context = {
    location: { hash, protocol: 'https:', replace: value => redirects.push(value) },
    hasServiceBrief: true,
    archiveRecords: records,
    homeLinks: links,
    archivePage,
    archiveDeck: { show: value => shown.push(value) },
    document: { body, querySelectorAll: () => sections },
    window: { scrollTo() {} },
    byId: () => ({ focus() {} }),
    v2ArchiveIssue() {},
    renderStage() {},
  };
  vm.createContext(context);
  vm.runInContext(routeSource[0] + '\nv2SetPage();', context);
  return { body, links, sections, redirects, shown };
}

assert.strictEqual(route('#today').body.dataset.page, 'top', '#today 必须归一到首页');
assert.strictEqual(route('').body.dataset.page, 'top', '空哈希必须保持今日首卡');
assert.strictEqual(route('#top').body.dataset.page, 'top', '旧 #top 链接仍须可用');
const removedTimeline = route('#timeline');
assert.strictEqual(removedTimeline.body.dataset.page, 'top', '已删除的 #timeline 必须回落今日首卡');
assert(removedTimeline.sections.every(section => !section.attrs['data-page-active']), '旧时间轴锚点不得激活其他页面');
assert.strictEqual(removedTimeline.links.find(link => link.hash === '#today').attrs['aria-current'], 'page');
const weekly = route('#weekly');
assert.strictEqual(weekly.body.dataset.page, 'weekly');
assert(weekly.sections.find(section => section.id === 'weekly').attrs['data-page-active']);
const archived = route('#archive/2026-12-06');
assert.strictEqual(archived.body.dataset.page, 'archive');
assert.deepStrictEqual(archived.redirects, [], '已有完整记录时不得重复跳转');
const missing = route('#archive/2026-12-05');
assert.deepStrictEqual(missing.redirects, ['/archive/2026-12-05/#directory'], '本地缺少记录时必须读取真实归档');
console.log('PASS 首卡、目录、深读内时间轴、深读弹窗、周报与真实归档导航契约');
console.log('PASS 独立时间轴移除、旧锚点回落、上下卡步进与缺失归档跳转');
