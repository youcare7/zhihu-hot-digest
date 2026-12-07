// 深读文章详情区块门禁：渲染顺序、编号引用直链（带答主/赞数提示）、链接校验与示例降级、
// 证据边界保留、折叠式来源索引、XSS（零 innerHTML）、与 deep_read 边界、test:frontend 接线。
// 运行：node tests/test_deep_article.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'demo', 'index.html'), 'utf8').replace(/\r\n/g, '\n');

// ---- 提取被测函数源码 ----
const start = html.indexOf('function renderDeepArticle(story) {');
const end = html.indexOf('function renderArticle(story) {');
assert(start >= 0 && end > start, '找不到 renderDeepArticle 函数');
const fnSrc = html.slice(start, end);

// ---- XSS 与边界静态守卫 ----
assert(!/innerHTML/.test(fnSrc), 'renderDeepArticle 严禁使用 innerHTML');
assert(!/deep-read|DEEP_READ_TIMELINE|timeline\.json|#timeline/.test(fnSrc),
  '深读文章区块不得触碰 deep_read 时间轴资源');
assert(html.includes("['.deep-article', '补充 AI 综述', '默认展开 · 不替代知乎原帖'"),
  '目录提示必须与 AI 综述默认展开的真实行为一致');
assert(!html.includes("['.deep-article', '补充 AI 综述', '默认折叠 · 不替代知乎原帖'"),
  '不得残留默认折叠的旧目录提示');

// ---- DOM / 依赖 mock ----
function makeNode(tag) {
  return {
    tag, className: '', textContent: '', children: [], dataset: {},
    id: '', href: '', target: '', rel: '', type: '', _listeners: {}, _scrolled: false,
    append(...kids) { for (const k of kids) this.children.push(k); },
    setAttribute(name, value) { this[name] = String(value); },
    addEventListener(ev, fn) { this._listeners[ev] = fn; },
    scrollIntoView() { this._scrolled = true; },
  };
}
function walk(node, visit) {
  if (!node || typeof node !== 'object') return;
  visit(node);
  for (const c of node.children || []) walk(c, visit);
}
function collectButtons(rootNode) {
  const out = [];
  walk(rootNode, (n) => { if (n.className === 'deep-ref-btn') out.push(n); });
  return out;
}
function articleBody(h) {
  let body = null;
  walk(h.sectionCalls[0].content, (n) => { if (n.className === 'deep-article-body') body = n; });
  assert(body, '长文正文必须位于外层折叠详情内');
  return body;
}

function makeContext(isDemo) {
  const article = makeNode('article');
  const sectionCalls = [];
  const docTargets = {};
  let stopWheelCalls = 0;
  const document = {
    createElement: (tag) => makeNode(tag),
    createDocumentFragment: () => makeNode('#fragment'),
    getElementById: (id) => docTargets[id] || null,
  };
  const element = (tag, className, text) => {
    const n = makeNode(tag);
    if (className) n.className = className;
    if (text) n.textContent = text;
    return n;
  };
  const section = (label, content, className) => {
    const c = makeNode('section');
    c.className = className; c.label = label;
    c.append(makeNode('h3'), content);
    article.children.push(c);
    sectionCalls.push({ label, className, content });
  };
  const briefObject = (x) => (x && typeof x === 'object' && !Array.isArray(x) ? x : null);
  const safeZhihuLink = (url) => {
    try {
      const u = new URL(url);
      return u.protocol === 'https:' && /(?:^|\.)zhihu\.com$/.test(u.hostname) ? u.href : null;
    } catch { return null; }
  };
  const ctx = {
    document, element, section, briefObject, safeZhihuLink, article,
    isDemo, stopWheelScroll: () => { stopWheelCalls += 1; },
    console,
  };
  vm.createContext(ctx);
  vm.runInContext(fnSrc + '\nthis.renderDeepArticle = renderDeepArticle;', ctx);
  return { ctx, article, sectionCalls, docTargets, getStopWheelCalls: () => stopWheelCalls };
}

const validStory = {
  deep_article: {
    answer_count: 3,
    lead: '这是导语，概述双方分歧。',
    sections: [
      { heading: '谨慎一派', body: '第一派认为应谨慎[1]，理由充分。', refs: [1] },
      { heading: '乐观一派', body: '第二派更乐观[2]，分歧在事实认定。', refs: [2] },
    ],
    boundary: '核心分歧在于事实认定，仍缺一手数据。',
    sources: [
      { n: 1, title: '回答一', url: 'https://www.zhihu.com/question/1/answer/1', author: '甲' },
      { n: 2, title: '回答二', url: 'https://zhuanlan.zhihu.com/p/2', author: '乙' },
    ],
  },
};

// 1. 无 deep_article / 空 sections → 不渲染
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle({});
  h.ctx.renderDeepArticle({ deep_article: { sections: [] } });
  assert.strictEqual(h.sectionCalls.length, 0, '无内容不得渲染区块');
}

// 2. 正常渲染：正文＋折叠来源内嵌于单一区块，免责声明与证据边界常驻
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle(validStory);
  assert.strictEqual(h.sectionCalls.length, 1, '折叠来源内嵌正文，仅一个 section 区块');
  assert.strictEqual(h.sectionCalls[0].label, '补充 AI 综述');
  assert.strictEqual(h.sectionCalls[0].className, 'deep-article');
  const body = articleBody(h);
  const disclaimer = body.children[0];
  assert.strictEqual(disclaimer.className, 'deep-article-disclaimer');
  assert.ok(disclaimer.textContent.includes('3'), '免责声明须带回答条数');
  assert.ok(disclaimer.textContent.includes('AI'), '免责声明须标明 AI 生成');
  assert.ok(body.children.some((n) => n.className === 'deep-article-lead'), '须渲染导语');
  assert.ok(body.children.some((n) => n.className === 'deep-article-boundary'), '须渲染证据边界');
}

// 3. 编号引用 → 直链知乎原文（a 标签，文本与编号正确）
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle(validStory);
  const refs = collectButtons(articleBody(h));
  assert.strictEqual(refs.length, 2, '两个 [n] 应各生成一个引用');
  assert.deepStrictEqual(refs.map((b) => b.textContent), ['[1]', '[2]']);
  assert.deepStrictEqual(refs.map((b) => b.tag), ['a', 'a'], '引用须为可点击链接而非按钮');
}

// 4. 合法引用 → https zhihu 直链，noopener；来源以折叠索引内嵌，不另起 section
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle(validStory);
  const refs = collectButtons(articleBody(h));
  assert.strictEqual(refs[0].href, 'https://www.zhihu.com/question/1/answer/1');
  assert.strictEqual(refs[1].href, 'https://zhuanlan.zhihu.com/p/2');
  assert.strictEqual(refs[0].target, '_blank');
  assert.strictEqual(refs[0].rel, 'noopener noreferrer');
  assert.strictEqual(h.sectionCalls.length, 1, '来源折叠内嵌，不另起 section 区块');
}

// 5. 证据边界保留：boundary 文本原样渲染在正文区块内
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle(validStory);
  const body = articleBody(h);
  const boundary = body.children.find((n) => n.className === 'deep-article-boundary');
  assert.ok(boundary, '须保留证据边界');
  assert.strictEqual(boundary.textContent, '核心分歧在于事实认定，仍缺一手数据。');
}

// 6. 非法来源（javascript: / 站外）→ 引用降级为不可点击占位，编号保留
{
  const h = makeContext(false);
  const story = JSON.parse(JSON.stringify(validStory));
  story.deep_article.sources = [
    { n: 1, title: '恶意', url: 'javascript:alert(1)' },
    { n: 2, title: '站外', url: 'https://example.com/x' },
  ];
  h.ctx.renderDeepArticle(story);
  const links = []; const spans = [];
  walk(articleBody(h), (n) => { if (n.tag === 'a') links.push(n); if (n.tag === 'span' && n.className === 'deep-ref-btn is-demo') spans.push(n); });
  assert.strictEqual(links.length, 0, '非法链接不得渲染为 a');
  assert.strictEqual(spans.length, 2, '非法链接应降级为占位 span');
  assert.ok(spans[0].textContent.startsWith('[1]'), '占位须保留编号');
}

// 7. 示例模式 isDemo=true → 即便合法链接也降级占位
{
  const h = makeContext(true);
  h.ctx.renderDeepArticle(validStory);
  const links = [];
  walk(articleBody(h), (n) => { if (n.tag === 'a') links.push(n); });
  assert.strictEqual(links.length, 0, '示例模式不得渲染真实外链');
}

// 8. XSS：正文含 <script> 原样作为文本，不被解析成元素
{
  const h = makeContext(false);
  const story = JSON.parse(JSON.stringify(validStory));
  story.deep_article.sections[0].body = '危险<script>alert(1)</script>内容[1]';
  h.ctx.renderDeepArticle(story);
  const texts = [];
  let scriptNode = null;
  (function collectText(node) {
    if (typeof node === 'string') { texts.push(node); return; }
    if (!node || typeof node !== 'object') return;
    if (node.tag === 'script') scriptNode = node;
    if (typeof node.textContent === 'string' && node.textContent) texts.push(node.textContent);
    for (const c of node.children || []) collectText(c);
  })(articleBody(h));
  assert.ok(texts.some((t) => t.includes('<script>alert(1)</script>')), '脚本标签须原样作为文本保留');
  assert.strictEqual(scriptNode, null, '不得把脚本解析成元素节点');
}

// 9. 折叠式来源索引：details 默认展开、带来源条数与答主/赞数；[n] 直链带 title/aria 提示
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle(validStory);
  const body = articleBody(h);
  let details = null;
  walk(body, (n) => { if (n.tag === 'details') details = n; });
  assert.ok(details, '须渲染折叠式来源索引 details');
  assert.strictEqual(details.className, 'deep-article-sources-wrap');
  assert.strictEqual(details.open, true, '来源索引须默认展开');
  const summary = details.children.find((n) => n.tag === 'summary');
  assert.ok(summary && summary.textContent.includes('2'), 'summary 须带来源条数');
  const sourceLinks = [];
  walk(details, (n) => { if (n.className === 'deep-source-link') sourceLinks.push(n); });
  assert.strictEqual(sourceLinks.length, 2, '两条来源各一个链接');
  assert.strictEqual(sourceLinks[0].href, 'https://www.zhihu.com/question/1/answer/1');
  assert.strictEqual(sourceLinks[0].target, '_blank');
  const refs = collectButtons(body);
  assert.ok(refs[0].title && refs[0].title.includes('甲'), '[n] 直链须带答主 title 提示');
  assert.ok(refs[0].ariaLabel, '[n] 直链须带 aria-label');
}

// 10. 整篇长文默认展开，仍保留手动收起能力；位置保持在原帖阅读路径之后
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle(validStory);
  const fold = h.sectionCalls[0].content;
  assert.strictEqual(fold.tag, 'details');
  assert.strictEqual(fold.className, 'deep-article-fold');
  assert.strictEqual(fold.open, true, 'AI 综述须默认展开');
  const summary = fold.children.find((n) => n.tag === 'summary');
  assert(summary && summary.textContent.includes('AI') && summary.textContent.includes('知乎原帖'));
  assert.strictEqual(fold.children[1], articleBody(h));
}

// 11. 创作灵感卡默认展开，提纲与操作直接可见
{
  const creatorStart = html.indexOf('function renderCreator(lou, original) {');
  const creatorEnd = html.indexOf('function wrapCanvasText(', creatorStart);
  assert(creatorStart >= 0 && creatorEnd > creatorStart, '找不到 renderCreator 函数');
  const h = makeContext(false);
  h.ctx.readingButton = (text, className) => {
    const node = makeNode('button');
    node.textContent = text;
    node.className = className;
    return node;
  };
  vm.runInContext(html.slice(creatorStart, creatorEnd) + '\nthis.renderCreator = renderCreator;', h.ctx);
  h.ctx.renderCreator({ angle: '写作角度', tips: ['第一条提纲'] }, null);
  const card = h.article.children[0];
  assert.strictEqual(card.tag, 'details');
  assert.strictEqual(card.className, 'creator');
  assert.strictEqual(card.open, true, '创作灵感卡须默认展开');
  assert(card.children.some((node) => node.className === 'creator-angle'));
}

// 12. 网格与操作区不得覆盖 details 的原生收起行为
assert(html.includes('.deep-article-fold:not([open]) > :not(summary), .creator:not([open]) > :not(summary) { display: none; }'),
  'AI 综述与创作灵感收起后必须隐藏全部非 summary 内容');

// ---- 接线静态断言（防漏接 / 防越界）----
const renderStart = html.indexOf('function renderArticle(story) {');
const renderEnd = html.indexOf('\nfunction openReading(', renderStart);
const renderSource = html.slice(renderStart, renderEnd);
assert(html.includes('renderDeepArticle(story);'), 'renderArticle 内必须调用 renderDeepArticle');
assert(html.includes('deep_article: briefObject(item.deep_article)'), 'stories 归一化必须带 deep_article');
assert(html.includes("['.deep-article', '补充 AI 综述'"), 'readingChapters 必须登记深读文章章节');
for (const required of ['v2RenderLede(story', 'v2Timeline(story', 'v2Discussion();', 'renderDeepArticle(story)']) {
  assert(renderSource.includes(required), '缺少或错接 ' + required);
}
assert(renderSource.indexOf('v2Discussion();') < renderSource.indexOf('renderDeepArticle(story);'),
  '长文必须位于看山锐评、时间轴、双方引证和讨论区之后');
assert(renderSource.indexOf('v2Timeline(story') < renderSource.indexOf('v2Discussion();'),
  '时间轴必须优先于长文');
const chapterSource = html.slice(html.indexOf('function readingChapters(story) {'), html.indexOf('function v2HeadlineLine('));
assert(chapterSource.indexOf("['.v2-timeline'") < chapterSource.indexOf("['.deep-article'"),
  '章节目录也必须把长文放在时间轴之后');
const pkg = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
assert(pkg.scripts['test:frontend'].includes('test_deep_article.js'),
  'test_deep_article.js 必须接入 test:frontend 链（防漏接教训）');

console.log('PASS 深读文章与创作灵感默认展开、原帖优先顺序、引用直链、证据边界、XSS 防线与门禁接线');