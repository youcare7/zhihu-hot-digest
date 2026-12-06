// 轻量索引按主题懒加载详情：同源、缓存、Promise 去重与 file:// 完整快照。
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
function payload() {
  return {
    schema_version: 'deep_read.v1', topic_key: 'topic-1', title: '主题',
    topic: { topic_key: 'topic-1', title: '主题' }, question_ids: ['123'], occurrences: [],
    events: [{ event_key: 'event-1', title: '事件', sources: [] }],
    provenance: { final_review: { decision: 'pass', issues: [], reviewed_at: '2026-12-06' }, search_ingests: [] },
  };
}
const index = payload();
delete index.events;
index.index_only = true;
index.event_count = 1;
index.occurrence_count = 0;

async function main() {
  let calls = 0;
  const context = {
    location: { protocol: 'https:' }, window: {}, AbortSignal,
    fetch(url) {
      calls += 1;
      assert.strictEqual(url, '/deep-read/topic-1.json');
      return Promise.resolve({ ok: true, json: () => Promise.resolve(payload()) });
    },
  };
  vm.createContext(context);
  vm.runInContext('const v2TopicDetailCache = new Map(); const v2TopicDetailRequests = new Map();\n' +
    extract('v2TopicForStory') + '\n' + extract('v2LoadTopicDetail') + '\nthis.loadDetail = v2LoadTopicDetail;', context);
  const [first, second] = await Promise.all([context.loadDetail(index), context.loadDetail(index)]);
  assert.strictEqual(first, second, '并发请求必须复用同一详情');
  assert.strictEqual(calls, 1, '并发请求只能拉取一次');
  assert.strictEqual(await context.loadDetail(index), first, '内存缓存不得重复拉取');
  assert.strictEqual(calls, 1);
  await assert.rejects(() => context.loadDetail({ ...index, topic_key: '../secret' }), /Invalid deep read topic/);
  assert.strictEqual(calls, 1, '非法主题键不得发起请求');

  const fileContext = {
    location: { protocol: 'file:' },
    window: { DEEP_READ_TIMELINE_DATA: { topics: [payload()] } },
    fetch() { throw new Error('file:// 不得跨域 fetch 详情'); },
  };
  vm.createContext(fileContext);
  vm.runInContext('const v2TopicDetailCache = new Map(); const v2TopicDetailRequests = new Map();\n' +
    extract('v2TopicForStory') + '\n' + extract('v2LoadTopicDetail') + '\nthis.loadDetail = v2LoadTopicDetail;', fileContext);
  const offline = await fileContext.loadDetail(index);
  assert.strictEqual(offline.topic_key, 'topic-1', 'file:// 必须读取完整 JS 快照');
  console.log('PASS 单主题同源懒加载、缓存、并发去重、安全主题键与 file:// 快照回退');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
