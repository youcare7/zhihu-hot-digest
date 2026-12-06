// 深读文章详情区块门禁：渲染顺序、引用编号按钮、来源链接校验与示例降级、
// 点击滚动、XSS（零 innerHTML）、与 deep_read 边界、以及 test:frontend 链接线（防漏接）。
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

// ---- DOM / 依赖 mock ----
function makeNode(tag) {
  return {
    tag, className: '', textContent: '', children: [], dataset: {},
    id: '', href: '', target: '', rel: '', type: '', _listeners: {}, _scrolled: false,
    append(...kids) { for (const k of kids) this.children.push(k); },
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

// 2. 正常渲染：正文区块先于依据区块，免责声明常驻
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle(validStory);
  assert.strictEqual(h.sectionCalls.length, 2, '应渲染正文与依据两个区块');
  assert.strictEqual(h.sectionCalls[0].label, '深读文章');
  assert.strictEqual(h.sectionCalls[0].className, 'deep-article');
  assert.strictEqual(h.sectionCalls[1].label, '深读文章 · 依据');
  assert.strictEqual(h.sectionCalls[1].className, 'deep-article-sources-section');
  const body = h.sectionCalls[0].content;
  const disclaimer = body.children[0];
  assert.strictEqual(disclaimer.className, 'deep-article-disclaimer');
  assert.ok(disclaimer.textContent.includes('3'), '免责声明须带回答条数');
  assert.ok(disclaimer.textContent.includes('AI'), '免责声明须标明 AI 生成');
  assert.ok(body.children.some((n) => n.className === 'deep-article-lead'), '须渲染导语');
  assert.ok(body.children.some((n) => n.className === 'deep-article-boundary'), '须渲染结语');
}

// 3. 引用编号按钮：dataset.refTarget 与文本正确
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle(validStory);
  const buttons = collectButtons(h.sectionCalls[0].content);
  assert.strictEqual(buttons.length, 2, '两个 [n] 应各生成一个按钮');
  assert.deepStrictEqual(buttons.map((b) => b.dataset.refTarget), ['1', '2']);
  assert.deepStrictEqual(buttons.map((b) => b.textContent), ['[1]', '[2]']);
  assert.strictEqual(buttons[0].type, 'button');
}

// 4. 点击引用按钮 → 停滚 + 定位滚动到对应来源
{
  const h = makeContext(false);
  const target = makeNode('li');
  h.docTargets['deep-ref-1'] = target;
  h.ctx.renderDeepArticle(validStory);
  const btn = collectButtons(h.sectionCalls[0].content)[0];
  btn._listeners.click();
  assert.strictEqual(h.getStopWheelCalls(), 1, '点击须先停滚');
  assert.strictEqual(target._scrolled, true, '须滚动到 deep-ref-1');
}

// 5. 合法来源 → 可点击链接（https zhihu，noopener）
{
  const h = makeContext(false);
  h.ctx.renderDeepArticle(validStory);
  const list = h.sectionCalls[1].content;
  const links = [];
  walk(list, (n) => { if (n.tag === 'a') links.push(n); });
  assert.strictEqual(links.length, 2, '两条合法来源都应是链接');
  assert.strictEqual(links[0].href, 'https://www.zhihu.com/question/1/answer/1');
  assert.strictEqual(links[0].target, '_blank');
  assert.strictEqual(links[0].rel, 'noopener noreferrer');
  const rows = list.children.filter((n) => n.tag === 'li');
  assert.deepStrictEqual(rows.map((r) => r.id), ['deep-ref-1', 'deep-ref-2']);
}

// 6. 非法来源（javascript: / 站外）→ 不可点击占位，编号连续
{
  const h = makeContext(false);
  const story = JSON.parse(JSON.stringify(validStory));
  story.deep_article.sources = [
    { n: 1, title: '恶意', url: 'javascript:alert(1)' },
    { n: 2, title: '站外', url: 'https://example.com/x' },
  ];
  h.ctx.renderDeepArticle(story);
  const list = h.sectionCalls[1].content;
  const links = []; const spans = [];
  walk(list, (n) => { if (n.tag === 'a') links.push(n); if (n.tag === 'span' && n.className === 'citation-card is-demo') spans.push(n); });
  assert.strictEqual(links.length, 0, '非法链接不得渲染为 a');
  assert.strictEqual(spans.length, 2, '非法链接应降级为占位 span');
  assert.ok(spans[0].textContent.startsWith('[1]'), '占位须保留编号');
}

// 7. 示例模式 isDemo=true → 即便合法链接也降级占位
{
  const h = makeContext(true);
  h.ctx.renderDeepArticle(validStory);
  const links = [];
  walk(h.sectionCalls[1].content, (n) => { if (n.tag === 'a') links.push(n); });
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
  })(h.sectionCalls[0].content);
  assert.ok(texts.some((t) => t.includes('<script>alert(1)</script>')), '脚本标签须原样作为文本保留');
  assert.strictEqual(scriptNode, null, '不得把脚本解析成元素节点');
}

// ---- 接线静态断言（防漏接 / 防越界）----
assert(html.includes('renderDeepArticle(story);'), 'renderArticle 内必须调用 renderDeepArticle');
assert(html.includes('deep_article: briefObject(item.deep_article)'), 'stories 归一化必须带 deep_article');
assert(html.includes("['.deep-article', '深读文章'"), 'readingChapters 必须登记深读文章章节');
const pkg = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
assert(pkg.scripts['test:frontend'].includes('test_deep_article.js'),
  'test_deep_article.js 必须接入 test:frontend 链（防漏接教训）');

console.log('PASS 深读文章区块：渲染顺序/引用按钮/来源校验/示例降级/点击滚动/零innerHTML/与deep_read隔离/门禁接线');