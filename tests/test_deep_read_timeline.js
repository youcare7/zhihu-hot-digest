// 审核深读时间轴：终审门禁、主题唯一匹配、真实事件、HTTPS 来源与日期空态。
// 运行：node tests/test_deep_read_timeline.js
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

class Node {
  constructor(tagName) {
    this.tagName = tagName;
    this.children = [];
    this.className = '';
    this.textContent = '';
    this.dataset = {};
    this.href = '';
    this.classList = {
      add: (...names) => {
        const classes = new Set(this.className.split(/\s+/).filter(Boolean));
        names.forEach(name => classes.add(name));
        this.className = [...classes].join(' ');
      },
    };
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  matches(selector) {
    const classes = this.className.split(/\s+/).filter(Boolean);
    return selector.split(',').some(part => {
      const value = part.trim();
      return value.startsWith('.') && classes.includes(value.slice(1));
    });
  }
  querySelector(selector) {
    for (const child of this.children) {
      if (!child || typeof child !== 'object') continue;
      if (child.matches(selector)) return child;
      const nested = child.querySelector(selector);
      if (nested) return nested;
    }
    return null;
  }
  querySelectorAll(selector) {
    const result = [];
    for (const child of this.children) {
      if (!child || typeof child !== 'object') continue;
      if (child.matches(selector)) result.push(child);
      result.push(...child.querySelectorAll(selector));
    }
    return result;
  }
  insertBefore(fragment, before) {
    const nodes = fragment.tagName === '#fragment' ? fragment.children : [fragment];
    const index = before ? this.children.indexOf(before) : -1;
    this.children.splice(index < 0 ? this.children.length : index, 0, ...nodes);
    if (fragment.tagName === '#fragment') fragment.children = [];
    return fragment;
  }
}

const document = {
  createElement: tag => new Node(tag),
  createDocumentFragment: () => new Node('#fragment'),
};
const context = {
  URL,
  document,
  date: '2026-12-06',
  location: { protocol: 'https:' },
  claimTypeNames: { fact: '事实可裁决', inference: '推测之争', impression: '观感差异', value: '价值立场' },
  isDemo: false,
  briefText: (...values) => values.find(value => typeof value === 'string' && value.trim())?.trim() || '',
  highlightedText(node, text) { node.textContent = text; return node; },
  readingEntrance: { observeNew() {} },
};
vm.createContext(context);
vm.runInContext([
  'element', 'safeSourceLink', 'v2TopicForStory', 'v2LinkedCard', 'v2HistoryCard',
  'v2OccurrenceCard', 'v2RenderFirstAppearance', 'v2RenderTimelineHistory',
].map(extract).join('\n') + '\nthis.matchTopic = v2TopicForStory; this.renderHistory = v2RenderTimelineHistory; this.firstAppearance = v2RenderFirstAppearance;', context);

function topic() {
  return {
    schema_version: 'deep_read.v1',
    topic_key: 'topic-1',
    title: '测试主题',
    topic: { topic_key: 'topic-1', title: '测试主题', normalized_title: '测试主题' },
    summary: '审核后的真实摘要',
    provenance: {
      final_review: { decision: 'pass', issues: [], reviewed_at: '2026-12-06T01:00:00+08:00' },
      search_ingests: [],
    },
    events: [
      {
        title: '已核实的历史节点',
        summary: '事件摘要',
        occurred_on: '2026-12-01',
        sources: [{ author_name: '示例作者', url: 'https://news.example.com/history' }],
      },
      {
        title: '日期与来源待核实',
        summary: '<img src=x onerror=alert(1)> 仅作为文本',
        sources: [{ url: 'javascript:alert(1)' }, { url: 'http://news.example.com/insecure' }],
      },
    ],
  };
}
const story = { title: '测试主题' };

function render(topics, currentStory = story) {
  const list = new Node('ol');
  list.className = 'v2-events';
  const current = new Node('li');
  current.className = 'v2-background';
  list.append(current);
  const article = new Node('article');
  article.append(list);
  context.article = article;
  context.renderHistory(currentStory, topics);
  return { list, current, events: list.querySelectorAll('.v2-event') };
}

const empty = render([]);
assert.strictEqual(empty.events.length, 0, 'topic_count=0 对应空主题列表，不得生成历史事件');
assert.strictEqual(empty.list.children[0], empty.current, '空态仍保留当前讨论背景');
assert.strictEqual(context.matchTopic(story, []), null);

const accepted = topic();
accepted.question_ids = ['123'];
const result = render([accepted]);
assert.strictEqual(context.matchTopic(story, [accepted]), accepted, '合格 pass 主题必须唯一匹配');
assert.strictEqual(result.events.length, 2, '审核通过的真实事件应进入时间轴');
assert.strictEqual(result.list.children[3], result.current, '审核状态与历史事件应排在当前讨论背景之前');
const firstLink = result.events[0].querySelector('.v2-history-link');
assert.strictEqual(firstLink.tagName, 'a');
assert.strictEqual(firstLink.href, 'https://news.example.com/history');
assert.strictEqual(firstLink.target, '_blank');
assert.strictEqual(firstLink.rel, 'noopener noreferrer');
assert.strictEqual(result.events[0].querySelector('.v2-event-date').textContent, '2026.12.01');
const unknown = result.events[1];
assert.strictEqual(unknown.querySelector('.v2-event-date').textContent, '日期待核实');
assert.strictEqual(unknown.querySelector('.v2-history-link').tagName, 'div', '非法或非 HTTPS 来源不得发布为链接');
assert.strictEqual(unknown.querySelector('.v2-event-summary').textContent.includes('<img src=x'), true, '不可信内容仅作为文本');
context.renderHistory(story, [accepted]);
assert.strictEqual(result.list.querySelectorAll('.v2-event').length, 2, '重复回调不得重复插入历史事件');
console.log('PASS 空主题与审核通过主题、真实事件、HTTPS 引用、日期空态及幂等渲染');

const index = topic();
delete index.events;
index.index_only = true;
index.event_count = 2;
index.occurrences = [];
index.occurrence_count = 0;
assert.strictEqual(context.matchTopic(story, [index]), index, '轻量索引不含 events 也可唯一匹配');
assert.strictEqual(context.matchTopic({ title: '测试主题 - 知乎' }, [accepted]), accepted, '标题匹配前清理知乎后缀');
assert.strictEqual(context.matchTopic({ title: '其他标题', question_url: 'https://www.zhihu.com/question/123/answer/9' }, [accepted]), accepted, '问题 ID 优先于标题');
assert.strictEqual(context.matchTopic({ topic_key: 'missing', title: '测试主题' }, [accepted]), null, '显式主题键失效不得错配其他主题');

const withOccurrences = topic();
withOccurrences.question_ids = ['123'];
withOccurrences.occurrences = [
  { date: '2026-12-05', rank: 8, type: 'verify', claim_type: '', archive_url: '/archive/2026-12-05/' },
  { date: '2026-12-06', rank: 3, type: 'dispute', claim_type: 'fact', archive_url: '/archive/2026-12-06/' },
];
const archived = render([withOccurrences], { title: '测试主题', archive_date: '2026-12-05', rank: 8 });
assert.strictEqual(archived.events.length, 4, '事件与在榜轨迹应合并呈现');
assert.strictEqual(archived.list.querySelectorAll('.is-current-archive').length, 1, '当前归档日必须高亮');
assert(archived.events.some(node => node.dataset.date === '2026-12-06'), '历史归档仍能看到后续进展');
assert.strictEqual(archived.list.querySelector('.v2-review-proof').querySelector('.v2-event-summary').textContent,
  '双阶段原文核对 · 关联 3 期记录');
const first = render([]);
context.firstAppearance({ title: '没有历史', rank: 4 });
assert.strictEqual(first.list.querySelector('.v2-first-appearance').querySelector('.v2-event-summary').textContent,
  '今日首次上榜 · 热榜第 4 位');
console.log('PASS 轻量索引、三级唯一匹配、归档高亮、后续进展与首次上榜状态');

const revised = topic();
revised.provenance.final_review.decision = 'revise';
assert.strictEqual(context.matchTopic(story, [revised]), null, 'revise 不得公开');
const withIssues = topic();
withIssues.provenance.final_review.issues = ['仍需修复'];
assert.strictEqual(context.matchTopic(story, [withIssues]), null, '带终审 issues 不得公开');
const unreviewed = topic();
delete unreviewed.provenance.final_review.reviewed_at;
assert.strictEqual(context.matchTopic(story, [unreviewed]), null, '缺 reviewed_at 不得公开');
const ambiguous = [topic(), topic()];
assert.strictEqual(context.matchTopic(story, ambiguous), null, '多主题歧义不得公开');
const acceptanceOnly = topic();
acceptanceOnly.provenance.search_ingests = [{ acceptance_only: true }];
assert.strictEqual(context.matchTopic(story, [acceptanceOnly]), null, 'acceptance-only 材料不得公开');
const wrongSchema = topic();
wrongSchema.schema_version = 'other';
assert.strictEqual(context.matchTopic(story, [wrongSchema]), null, '其他 schema 不得混入');
console.log('PASS revise、issues、缺审核时间、主题歧义、acceptance-only 与 schema 门禁');

assert(html.includes("fetch('/deep-read/timeline.json'"), '普通站点必须读取同源审核时间轴 JSON');
assert(html.includes("script.src = v2DeepReadOrigin + '/deep-read/timeline.js'"), '独立 HTML 必须回退公开 JS 快照');
assert(html.includes("data?.schema_version !== 'deep_read_timeline.v1'"), '必须验证时间轴 schema');
assert(html.includes('data.topic_count !== data.topics.length'), '必须验证 topic_count 与 topics 一致');
assert(!html.includes('rocketTimeline'), '不得保留硬编码火箭历史');
assert(!html.includes('innerHTML'), '时间轴不得通过 innerHTML 渲染不可信输入');
console.log('PASS JSON/JS 接口接线、结构校验与零伪造历史/零 innerHTML');
