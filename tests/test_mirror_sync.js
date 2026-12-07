// 镜像必须同时校验完整 JS 快照与轻量 JSON 索引的主题集合和详情终审。
const assert = require('assert');
const fs = require('fs/promises');
const os = require('os');
const path = require('path');
const { _private } = require('../cloudfunctions/zhihu-digest-mirror-sync/index.js');

const brief = { date: '2026-12-05', source: 'live', items: [{ title: '热点' }] };
const topic = {
  schema_version: 'deep_read.v1', topic_key: 'topic.1', title: '主题',
  topic: { topic_key: 'topic.1', title: '主题' }, question_ids: ['123'], occurrences: [],
  events: [{ event_key: 'event-1', title: '事件', sources: [] }], viewpoints: [],
  provenance: { final_review: { decision: 'pass', issues: [], reviewed_at: '2026-12-06' }, search_ingests: [] },
};
const index = { ...topic, index_only: true, event_count: 1, occurrence_count: 0 };
delete index.events;
delete index.viewpoints;

function fixture(mutate = () => {}) {
  const files = {
    '/': '<html><div id="brief"></div><div id="headline"></div><div id="stage"></div><div id="stage-status"></div> data.js timeline.js</html>',
    '/data.js': `window.BRIEF_DATA = ${JSON.stringify(brief)};`,
    '/timeline.js': 'window.TIMELINE_DATA = {"archive_files":1,"date":"2026-12-05"};',
    '/weekly/data.js': 'window.WEEKLY_DATA = {"dates":["2026-12-05"]};',
    '/archive/2026-12-05/': '<html><div id="brief"></div><div id="headline"></div><div id="stage"></div><div id="stage-status"></div> data.js timeline.js</html>',
    '/archive/2026-12-05/data.js': `window.BRIEF_DATA = ${JSON.stringify(brief)};`,
    '/archive/2026-12-05/timeline.js': 'window.TIMELINE_DATA = {"archive_files":1};',
    '/deep-read/timeline.js': `window.DEEP_READ_TIMELINE_DATA = ${JSON.stringify({ schema_version: 'deep_read_timeline.v1', topic_count: 1, topics: [topic] })};`,
    '/deep-read/timeline.json': JSON.stringify({ schema_version: 'deep_read_timeline.v1', topic_count: 1, topics: [index] }),
    '/deep-read/topic.1.json': JSON.stringify(topic),
  };
  for (const name of ['idle', 'ball', 'stroll', 'pc', 'hi', 'sleepy']) {
    files[`/assets/ks-${name}.webp`] = Buffer.concat([Buffer.from('RIFF0000WEBP'), Buffer.from('ANIM')]);
  }
  for (const name of ['inter', 'brief-han-sans-sc']) {
    files[`/assets/fonts/${name}.woff2`] = Buffer.concat([Buffer.from('wOF2'), Buffer.alloc(44)]);
  }
  mutate(files);
  return async (url) => {
    const value = files[url.pathname];
    if (value === undefined) return { ok: false, status: 404, arrayBuffer: async () => new ArrayBuffer(0) };
    const raw = Buffer.isBuffer(value) ? value : Buffer.from(value);
    return { ok: true, status: 200, arrayBuffer: async () => raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength) };
  };
}

async function main() {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'digest-mirror-test-'));
  try {
    const summary = await _private.downloadSnapshot('https://origin.example', directory, fixture());
    assert.deepStrictEqual(summary.deepReadTopics, ['topic.1']);
    for (const name of ['inter', 'brief-han-sans-sc']) {
      const asset = `assets/fonts/${name}.woff2`;
      assert.ok(summary.assets.includes(asset));
      const font = await fs.readFile(path.join(directory, ...asset.split('/')));
      assert.strictEqual(font.toString('ascii', 0, 4), 'wOF2');
    }
    await assert.rejects(
      () => _private.downloadSnapshot('https://origin.example', directory, fixture((files) => {
        files['/assets/fonts/inter.woff2'] = '<html>not a font</html>';
      })), /字体不是有效的 WOFF2/);
    await assert.rejects(
      () => _private.downloadSnapshot('https://origin.example', directory, fixture((files) => {
        files['/deep-read/timeline.json'] = JSON.stringify({ topic_count: 1, topics: [{ ...index, topic_key: 'different' }] });
      })), /topic_key 集合不一致/);
    await assert.rejects(
      () => _private.downloadSnapshot('https://origin.example', directory, fixture((files) => {
        files['/deep-read/timeline.json'] = JSON.stringify({ topic_count: 1, topics: [{ topic_key: 'topic.1' }] });
      })), /轻量索引标记或完整事件/);
    console.log('PASS 镜像轻量索引、完整快照、主题集合、终审详情与外置字体校验');
  } finally {
    await fs.rm(directory, { recursive: true, force: true });
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
