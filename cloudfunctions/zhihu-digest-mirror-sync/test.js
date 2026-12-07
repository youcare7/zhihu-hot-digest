"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");

const { _private } = require("./index");
const { parseJs, collectDates, syncLocal, verifyPublished, validateHtml } = _private;

const html = '<html><body><section id="brief"><h1 id="headline"></h1><div id="stage"></div><span id="stage-status"></span></section><script src="data.js"></script><script src="timeline.js"></script></body></html>';
const dates = ["2026-12-01", "2026-12-02"];
const timeline = { archive_files: 2, topics: [{ nodes: dates.map((date) => ({ date })) }] };
const weekly = { dates: [...dates].reverse() };
const deepReadTopicKey = "topic-a";
const deepReadTopic = { provenance: { final_review: { decision: "pass" } } };

function js(variable, value) {
  return `window.${variable} = ${JSON.stringify(value)};`;
}

function deepReadTimeline(topics) {
  return { topic_count: topics.length, topics };
}

async function fixtureServer({ failArchive = "", deepReadTopics = [deepReadTopicKey] } = {}) {
  const drTimeline = deepReadTimeline(deepReadTopics.map((topicKey) => ({ topic_key: topicKey })));
  const drIndex = deepReadTimeline(deepReadTopics.map((topicKey) => ({ topic_key: topicKey, index_only: true })));
  const server = http.createServer((request, response) => {
    const route = new URL(request.url, "http://localhost").pathname;
    if (route === "/" || route === "/index.html" || /^\/archive\/\d{4}-\d{2}-\d{2}\/$/.test(route)) {
      response.end(html);
      return;
    }
    if (route === "/data.js") {
      response.end(js("BRIEF_DATA", { date: "2026-12-02", source: "cache", items: [{ title: "today" }] }));
      return;
    }
    if (route === "/timeline.js" || /^\/archive\/\d{4}-\d{2}-\d{2}\/timeline\.js$/.test(route)) {
      response.end(js("TIMELINE_DATA", timeline));
      return;
    }
    if (route === "/weekly/data.js") {
      response.end(js("WEEKLY_DATA", weekly));
      return;
    }
    if (route === "/deep-read/timeline.js") {
      response.end(js("DEEP_READ_TIMELINE_DATA", drTimeline));
      return;
    }
    if (route === "/deep-read/timeline.json") {
      response.end(JSON.stringify(drIndex));
      return;
    }
    if (/^\/deep-read\/[A-Za-z0-9_-]+\.json$/.test(route)) {
      response.end(JSON.stringify(deepReadTopic));
      return;
    }
    if (/^\/assets\/ks-[a-z]+\.webp$/.test(route)) {
      response.end(Buffer.from("RIFF0000WEBPANIM" + route));
      return;
    }
    if (/^\/assets\/fonts\/(inter|brief-han-sans-sc)\.woff2$/.test(route)) {
      response.end(Buffer.concat([Buffer.from("wOF2"), Buffer.alloc(44), Buffer.from(route)]));
      return;
    }
    if (route === "/survey/") {
      response.end("<html><body>survey preserved</body></html>");
      return;
    }
    const match = route.match(/^\/archive\/(\d{4}-\d{2}-\d{2})\/data\.js$/);
    if (match) {
      if (match[1] === failArchive) {
        response.statusCode = 500;
        response.end("failed");
      } else {
        response.end(js("BRIEF_DATA", { date: match[1], source: "cache", items: [{ title: match[1] }] }));
      }
      return;
    }
    response.statusCode = 404;
    response.end("not found");
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  return { server, origin: `http://127.0.0.1:${address.port}` };
}

test("parseJs 校验变量名并解析 JSON", () => {
  assert.deepEqual(parseJs(js("BRIEF_DATA", { date: "2026-12-02" }), "BRIEF_DATA"), { date: "2026-12-02" });
  assert.throws(() => parseJs(js("WRONG", {}), "BRIEF_DATA"), /包装不合法/);
});

test("HTML 校验兼容旧版与第二代首页并拒绝空壳", () => {
  assert.doesNotThrow(() => validateHtml(html));
  assert.doesNotThrow(() => validateHtml('<html><div id="brief-date"></div><script src="data.js"></script><script src="timeline.js"></script></html>'));
  assert.throws(() => validateHtml("<html><script src=\"data.js\"></script><script src=\"timeline.js\"></script></html>"), /封面挂载点/);
});

test("collectDates 只收集合法日期并去重", () => {
  const found = collectDates({ date: "2026-12-02", nested: [{ date: "2026-12-01" }, { date: "bad" }, { date: "2026-12-02" }] });
  assert.deepEqual([...found].sort(), dates);
});

test("syncLocal 完整重建镜像且归档数据不同", async (t) => {
  const { server, origin } = await fixtureServer();
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), "mirror-test-"));
  t.after(() => fs.rm(temp, { recursive: true, force: true }));
  const output = path.join(temp, "site-mirror");
  const summary = await syncLocal({ originBase: origin, outputDir: output });
  // 13 个页面/数据文件 + 6 个看山动画素材 + 2 个外置字体
  assert.equal(summary.files, 21);
  assert.deepEqual(summary.dates, dates);
  assert.deepEqual(summary.deepReadTopics, [deepReadTopicKey]);
  assert.equal(summary.assets.length, 8);
  const kanshan = await fs.readFile(path.join(output, "assets", "ks-idle.webp"));
  assert.ok(kanshan.includes(Buffer.from("ANIM")));
  for (const filename of ["inter.woff2", "brief-han-sans-sc.woff2"]) {
    const font = await fs.readFile(path.join(output, "assets", "fonts", filename));
    assert.equal(font.toString("ascii", 0, 4), "wOF2");
    assert.ok(font.length >= 48);
    assert.ok(summary.assets.includes(`assets/fonts/${filename}`));
  }
  const first = await fs.readFile(path.join(output, "archive", dates[0], "data.js"), "utf8");
  const second = await fs.readFile(path.join(output, "archive", dates[1], "data.js"), "utf8");
  assert.notEqual(first, second);
  const topic = JSON.parse(await fs.readFile(path.join(output, "deep-read", `${deepReadTopicKey}.json`), "utf8"));
  assert.equal(topic.provenance.final_review.decision, "pass");
});

test("空的 deep-read 时间轴是合法状态且可通过同步", async (t) => {
  const { server, origin } = await fixtureServer({ deepReadTopics: [] });
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), "mirror-empty-dr-test-"));
  t.after(() => fs.rm(temp, { recursive: true, force: true }));
  const output = path.join(temp, "site-mirror");
  const summary = await syncLocal({ originBase: origin, outputDir: output });
  assert.equal(summary.files, 20);
  assert.deepEqual(summary.deepReadTopics, []);
});

test("抓取失败时保留原有镜像，不发布半成品", async (t) => {
  const { server, origin } = await fixtureServer({ failArchive: dates[1] });
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), "mirror-failure-test-"));
  t.after(() => fs.rm(temp, { recursive: true, force: true }));
  const output = path.join(temp, "site-mirror");
  await fs.mkdir(output);
  await fs.writeFile(path.join(output, "keep.txt"), "unchanged");
  await assert.rejects(syncLocal({ originBase: origin, outputDir: output }), /HTTP 500/);
  assert.equal(await fs.readFile(path.join(output, "keep.txt"), "utf8"), "unchanged");
  assert.equal((await fs.readdir(output)).length, 1);
});

test("镜像字节不变也产出逐文件验证证据", async (t) => {
  const { server, origin } = await fixtureServer();
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), "mirror-evidence-test-"));
  t.after(() => fs.rm(temp, { recursive: true, force: true }));
  const output = path.join(temp, "site-mirror");
  const summary = await syncLocal({ originBase: origin, outputDir: output });
  const first = await verifyPublished(origin, output, dates, fetch, [deepReadTopicKey], summary.assets);
  const second = await verifyPublished(origin, output, dates, fetch, [deepReadTopicKey], summary.assets);
  assert.equal(first.count, 17);
  assert.equal(first.files.length, 18); // 十七个字节校验 + survey 可用性校验
  const kanshanFile = first.files.find((item) => item.path === "assets/ks-idle.webp");
  assert.equal(kanshanFile.status, "verified");
  assert.equal(kanshanFile.expected_md5, kanshanFile.actual_md5);
  assert.equal(kanshanFile.expected_sha256, kanshanFile.actual_sha256);
  const fontFile = first.files.find((item) => item.path === "assets/fonts/inter.woff2");
  assert.equal(fontFile.status, "verified");
  assert.equal(fontFile.expected_sha256, fontFile.actual_sha256);
  const dataFile = first.files.find((item) => item.path === "data.js");
  assert.equal(dataFile.status, "verified");
  assert.equal(dataFile.http_status, 200);
  assert.equal(dataFile.expected_md5, dataFile.actual_md5);
  assert.equal(dataFile.expected_sha256, dataFile.actual_sha256);
  assert.match(dataFile.actual_sha256, /^[0-9a-f]{64}$/);
  assert.equal(first.files.find((item) => item.path === "survey/").status, "verified");
  assert.equal(first.files.find((item) => item.path === "deep-read/timeline.json").status, "verified");
  assert.deepEqual(second.files, first.files); // 相同字节仍能独立执行并通过第二次验证
});
