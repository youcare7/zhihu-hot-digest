"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const { _private } = require("./index");
const { canonicalJsonText, contentSha256, uploadFilesWithReports, publicationStateSummary } = _private;

const brief = {
  date: "2026-12-05",
  generated_at: "2026-12-05 18:57:00",
  source: "live",
  items: [{ rank: 1, title: "热点", background: "完整背景" }],
};
const job = { run_id: "run-node-1", enrichment: { attempted: 0, stop_reason: "quota_exhausted" } };
const files = [
  [`digest/brief_${brief.date}.json`, brief],
  ["digest/current.json", brief],
];

test("规范 JSON 与 Python 后端使用同一内容哈希", () => {
  assert.equal(canonicalJsonText({ b: 1, a: "热" }), '{"a":"热","b":1}');
  assert.equal(contentSha256({ b: 1, a: "热" }), "7b4625e003fa48416fee6142a159076b2f14d7cf0dfd83788382c3bf56393e04");
});

test("逐对象上传并回报，状态接口失败不影响业务上传", async () => {
  const uploadedKeys = [];
  const reports = [];
  const bucket = {
    upload: async (key) => {
      uploadedKeys.push(key);
      return { data: { fileId: `cos://${key}` } };
    },
  };
  const result = await uploadFilesWithReports({
    bucket, files, brief, job,
    reportFn: async (payload) => {
      reports.push(payload);
      // 第一轮模拟数据库已关闭或不可用；上传必须继续。
      return { reported: reports.length > 1, error: reports.length === 1 ? "state offline" : "" };
    },
  });
  assert.deepEqual(uploadedKeys, files.map(([key]) => key));
  assert.equal(result.uploaded.length, 2);
  assert.deepEqual(reports.map((item) => item.status), ["uploading", "uploading", "uploading", "uploaded"]);
  assert.equal(reports[1].file.key, files[0][0]);
  assert.equal(reports[2].file.key, files[1][0]);
  assert.equal(reports[0].enrichment.stop_reason, "quota_exhausted");
  const summary = publicationStateSummary(result.reports);
  assert.equal(summary.state_reported, false);
  assert.deepEqual(summary.state_errors, ["state offline"]);
});

test("第二对象上传失败时保留第一项清单并回报具体失败键", async () => {
  const reports = [];
  const bucket = {
    upload: async (key) => {
      if (key === "digest/current.json") return { error: new Error("COS denied") };
      return { data: { fileId: `cos://${key}` } };
    },
  };
  await assert.rejects(uploadFilesWithReports({
    bucket, files, brief, job,
    reportFn: async (payload) => {
      reports.push(payload);
      return { reported: true, error: "" };
    },
  }), /上传 digest\/current\.json 失败：COS denied/);
  const failure = reports.at(-1);
  assert.equal(failure.status, "failed");
  assert.equal(failure.file.key, "digest/current.json");
  assert.deepEqual(failure.uploaded.map((item) => item.key), [files[0][0]]);
  assert.equal(reports.some((item) => item.status === "uploaded"), false);
});

test("深读上传仅接受启用后的完整合法产物键", () => {
  const { deepReadFiles } = require("./index")._private;
  assert.deepEqual(deepReadFiles({ enabled: false }), []);
  const artifacts = [
    { key: "digest/deep_read/timeline.json", payload: { topic_count: 0, topics: [] } },
    { key: "digest/deep_read/topic-a.json", payload: { topic: { topic_key: "topic-a" } } },
  ];
  assert.deepEqual(deepReadFiles({ enabled: true, artifacts }), artifacts.map((item) => [item.key, item.payload]));
  assert.throws(() => deepReadFiles({ enabled: true }), /有效产物清单/);
  assert.throws(() => deepReadFiles({ enabled: true, artifacts: [{ key: "../secret", payload: {} }] }), /不合法/);
  assert.throws(() => deepReadFiles({ enabled: true, artifacts: [artifacts[0], artifacts[0]] }), /重复/);
});
