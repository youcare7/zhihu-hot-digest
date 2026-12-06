// 平台引证已合并进话题时间轴：继续验收链接安全、跨平台去重和安全 DOM 接线。
// 运行：node tests/test_crosscheck_panel.js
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
const context = { URL, isDemo: false };
vm.createContext(context);
vm.runInContext(['safeSourceLink', 'citationPlatform', 'platformSources'].map(extract).join('\n') +
  '\nthis.sources = platformSources;', context);

const zhihu = 'https://www.zhihu.com/question/1/answer/2?utm_source=test#answer';
const duplicate = 'https://www.zhihu.com/question/1/answer/2?utm_medium=email';
const story = {
  title: '原始问题',
  highlights: { title: ['原始'] },
  sides: [{ evidence: [
    { title: '原回答 - 知乎', url: zhihu, excerpt: '知乎摘录', published_at: '2026-12-05' },
    { title: '重复链接', url: duplicate },
    { title: '危险协议', url: 'javascript:alert(1)' },
    { title: '带凭据', url: 'https://user:pass@example.com/a' },
    { title: '非标端口', url: 'https://example.com:8443/a' },
  ] }],
  cross_platform: { evidence: [
    { title: '', url: 'https://weibo.com/1/2', excerpt: '第一句。第二句' },
    { title: '<img src=x onerror=alert(1)>', url: 'https://news.example.com/a', platform: '示例媒体' },
    { title: '空白', url: '   ' },
  ] },
};

const sources = context.sources(story, 'https://www.zhihu.com/question/1');
assert.strictEqual(sources.length, 3, '无效链接应丢弃，规范化后的重复链接只保留一次');
assert.deepStrictEqual(Array.from(sources, source => source.platform), ['知乎', '微博', '示例媒体']);
assert.strictEqual(sources[0].title, '原回答', '知乎标题后缀应移除');
assert.strictEqual(sources[0].published, '2026-12-05', '时间轴必须保留真实发布日期');
assert.strictEqual(sources[1].title, '第一句', '缺标题时使用摘录首句');
assert.strictEqual(sources[2].title, '<img src=x onerror=alert(1)>', '恶意标题只能作为普通文本保留');
assert.deepStrictEqual(Array.from(context.sources({}, null)), [], '空数据不生成引证');
assert.deepStrictEqual(
  Array.from(context.sources({ title: '只有原问题' }, 'https://www.zhihu.com/question/9'), source => source.platform),
  ['知乎'], '没有知乎引证时补原问题入口');
assert.strictEqual(context.sources({
  title: '已有知乎', sides: [{ evidence: [{ title: '原回答', url: zhihu }] }],
}, 'https://www.zhihu.com/question/9').length, 1, '已有知乎引证时不重复补原问题');

const timeline = extract('v2TimelineCitations');
assert(timeline.includes('platformSources(story, original)'), '时间轴必须读取去重后的真实平台来源');
assert(timeline.includes('v2SourceCard(source, source.platform'), '平台来源必须经统一安全卡片渲染');
assert(html.includes('list.append(...v2TimelineCitations(story, original))'), '平台来源必须接入当前话题时间轴');
assert(!html.includes('innerHTML'), '不可信数据不得通过 innerHTML 渲染');
assert(!html.includes('renderPlatformCitations'), '不得重复渲染已合并的旧平台引证板块');
console.log('PASS 平台引证链接过滤、规范化去重、发布日期与时间轴安全接线');
