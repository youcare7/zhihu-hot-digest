"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");

const DEFAULT_ORIGIN = "https://zhihu-hot-digest-348140-5-1533039364.sh.run.tcloudbase.com";
const DEFAULT_MIRROR = "https://genuine-dove-d8gywlbm2e6dbc1b8-1533039364.tcloudbaseapp.com";
const DEFAULT_ENV_ID = "genuine-dove-d8gywlbm2e6dbc1b8";
const DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/;
const MAX_FILE_BYTES = 10 * 1024 * 1024;
const KANSHAN_ASSETS = [
  "assets/ks-idle.webp", "assets/ks-ball.webp", "assets/ks-stroll.webp",
  "assets/ks-pc.webp", "assets/ks-hi.webp", "assets/ks-sleepy.webp",
];
const FONT_ASSETS = [
  "assets/fonts/inter.woff2", "assets/fonts/brief-han-sans-sc.woff2",
];
const STATIC_ASSETS = [...KANSHAN_ASSETS, ...FONT_ASSETS];

function validateWoff2(raw, relativePath) {
  if (raw.length < 48 || raw.toString("ascii", 0, 4) !== "wOF2") {
    throw new Error(`字体不是有效的 WOFF2 文件：${relativePath}`);
  }
}

function digest(value) {
  return crypto.createHash("md5").update(value).digest("hex");
}

function sha256(value) {
  return crypto.createHash("sha256").update(value).digest("hex");
}

async function reportMirrorState(payload) {
  const token = process.env.DIGEST_JOB_TOKEN || "";
  const serviceBase = (process.env.DIGEST_SERVICE_URL || DEFAULT_ORIGIN).replace(/\/+$/, "");
  if (!token) return { reported: false, error: "DIGEST_JOB_TOKEN 未配置" };
  try {
    const response = await fetch(`${serviceBase}/jobs/mirror`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(30000),
    });
    const text = await response.text();
    let body = null;
    try {
      body = text ? JSON.parse(text) : null;
    } catch (error) {
      throw new Error(`镜像状态回报不是 JSON（HTTP ${response.status}）`);
    }
    if (!response.ok) throw new Error((body && body.error) || `HTTP ${response.status}`);
    return {
      reported: Boolean(body && body.state_reported),
      error: (body && body.state_error) || "",
      associated: body && body.associated,
    };
  } catch (error) {
    // 镜像已经安全发布时，审计接口不可用不能把业务结果改成失败。
    console.warn(`镜像状态回报失败（不影响已发布镜像）：${error.message || error}`);
    return { reported: false, error: String(error.message || error).slice(0, 300) };
  }
}

function parseJs(raw, variable) {
  const text = Buffer.from(raw).toString("utf8").trim();
  const equals = text.indexOf("=");
  if (equals < 1 || text.slice(0, equals).trim() !== `window.${variable}`) {
    throw new Error(`${variable} 的 JS 包装不合法`);
  }
  const payload = text.slice(equals + 1).trim().replace(/;$/, "");
  const data = JSON.parse(payload);
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new Error(`${variable} 的内容不是对象`);
  }
  return data;
}

function collectDates(value, dates = new Set()) {
  if (Array.isArray(value)) {
    for (const item of value) collectDates(item, dates);
  } else if (value && typeof value === "object") {
    for (const [key, item] of Object.entries(value)) {
      if (key === "date" && typeof item === "string" && DATE_PATTERN.test(item)) {
        dates.add(item);
      }
      collectDates(item, dates);
    }
  }
  return dates;
}

function validateBrief(data, expectedDate = "") {
  if (!data || !DATE_PATTERN.test(data.date || "")) throw new Error("简报日期缺失或不合法");
  if (expectedDate && data.date !== expectedDate) {
    throw new Error(`归档日期不一致：期望 ${expectedDate}，实际 ${data.date}`);
  }
  if (!Array.isArray(data.items) || data.items.length === 0) throw new Error("简报没有有效条目");
  if (data.source === "fallback") throw new Error("拒绝发布 fallback 简报");
}

function validateHtml(raw) {
  const text = Buffer.from(raw).toString("utf8");
  for (const marker of ["<html", "data.js", "timeline.js"]) {
    if (!text.includes(marker)) throw new Error(`HTML 壳缺少 ${marker}`);
  }
  const hasLegacyCover = text.includes('id="brief-date"');
  const hasSecondGenerationCover = ['id="brief"', 'id="headline"', 'id="stage"', 'id="stage-status"']
    .every((marker) => text.includes(marker));
  if (!hasLegacyCover && !hasSecondGenerationCover) throw new Error("HTML 壳缺少首页封面挂载点");
}

function parseJson(raw, label) {
  let data = null;
  try {
    data = JSON.parse(Buffer.from(raw).toString("utf8"));
  } catch (error) {
    throw new Error(`${label} 不是合法 JSON`);
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new Error(`${label} 的内容不是对象`);
  }
  return data;
}

async function fetchBuffer(base, route, fetchImpl = fetch, withMetadata = false) {
  const url = new URL(route, `${String(base).replace(/\/+$/, "")}/`);
  url.searchParams.set("_mirror_sync", `${Date.now()}-${Math.random().toString(16).slice(2)}`);
  const response = await fetchImpl(url, {
    headers: { "Cache-Control": "no-cache", "User-Agent": "zhihu-digest-mirror-sync/1.0" },
    signal: AbortSignal.timeout(45000),
    redirect: "follow",
  });
  const raw = Buffer.from(await response.arrayBuffer());
  if (!response.ok) throw new Error(`${url.pathname} 返回 HTTP ${response.status}`);
  if (raw.length === 0) throw new Error(`${url.pathname} 返回空文件`);
  if (raw.length > MAX_FILE_BYTES) throw new Error(`${url.pathname} 超过 10 MB`);
  return withMetadata ? { raw, httpStatus: response.status } : raw;
}

async function writeSnapshotFile(stageDir, relativePath, raw) {
  const parts = relativePath.split("/");
  if (parts.some((part) => !part || part === "." || part === "..")) {
    throw new Error(`非法镜像路径：${relativePath}`);
  }
  const target = path.join(stageDir, ...parts);
  await fs.mkdir(path.dirname(target), { recursive: true });
  await fs.writeFile(target, raw);
}

function validateAnimatedWebp(raw, relativePath) {
  if (raw.length < 12 || raw.toString("ascii", 0, 4) !== "RIFF" ||
      raw.toString("ascii", 8, 12) !== "WEBP") {
    throw new Error(`看山素材不是 WebP：${relativePath}`);
  }
  if (!raw.includes(Buffer.from("ANIM"))) {
    throw new Error(`看山素材不是动画 WebP：${relativePath}`);
  }
}

async function downloadSnapshot(originBase, stageDir, fetchImpl = fetch) {
  await fs.mkdir(stageDir, { recursive: true });
  const rootPaths = ["index.html", "data.js", "timeline.js", "weekly/data.js"];
  const root = {};
  for (const relativePath of rootPaths) {
    const route = relativePath === "index.html" ? "/" : `/${relativePath}`;
    const raw = await fetchBuffer(originBase, route, fetchImpl);
    root[relativePath] = raw;
    await writeSnapshotFile(stageDir, relativePath, raw);
  }

  validateHtml(root["index.html"]);
  const brief = parseJs(root["data.js"], "BRIEF_DATA");
  validateBrief(brief);
  const timeline = parseJs(root["timeline.js"], "TIMELINE_DATA");
  if (!Number.isInteger(timeline.archive_files) || timeline.archive_files < 1) {
    throw new Error("时间线没有有效归档计数");
  }
  const weekly = parseJs(root["weekly/data.js"], "WEEKLY_DATA");
  if (!Array.isArray(weekly.dates) || weekly.dates.length === 0) throw new Error("周报日期为空");

  const dates = [...collectDates(timeline)].sort();
  if (dates.length === 0) throw new Error("时间线未提供归档日期");
  if (dates.length !== timeline.archive_files) {
    throw new Error(`归档计数不一致：timeline=${timeline.archive_files}，实际日期=${dates.length}`);
  }

  const archiveHashes = [];
  for (const date of dates) {
    const prefix = `archive/${date}`;
    const html = await fetchBuffer(originBase, `/${prefix}/`, fetchImpl);
    const dataRaw = await fetchBuffer(originBase, `/${prefix}/data.js`, fetchImpl);
    const timelineRaw = await fetchBuffer(originBase, `/${prefix}/timeline.js`, fetchImpl);
    validateHtml(html);
    validateBrief(parseJs(dataRaw, "BRIEF_DATA"), date);
    parseJs(timelineRaw, "TIMELINE_DATA");
    await writeSnapshotFile(stageDir, `${prefix}/index.html`, html);
    await writeSnapshotFile(stageDir, `${prefix}/data.js`, dataRaw);
    await writeSnapshotFile(stageDir, `${prefix}/timeline.js`, timelineRaw);
    archiveHashes.push(digest(dataRaw));
  }
  if (dates.length > 1 && new Set(archiveHashes).size === 1) {
    throw new Error("所有归档数据完全相同，疑似抓取错误");
  }

  // 深读时间轴同步：空时间轴（topic_count=0）是合法状态，必须通过。
  const deepReadTimelineJsRaw = await fetchBuffer(originBase, "/deep-read/timeline.js", fetchImpl);
  const deepReadTimelineJs = parseJs(deepReadTimelineJsRaw, "DEEP_READ_TIMELINE_DATA");
  const deepReadTimelineJsonRaw = await fetchBuffer(originBase, "/deep-read/timeline.json", fetchImpl);
  const deepReadTimelineJson = parseJson(deepReadTimelineJsonRaw, "deep-read/timeline.json");
  if (deepReadTimelineJson.topic_count !== deepReadTimelineJs.topic_count) {
    throw new Error("deep-read 时间轴两种导出 topic_count 不一致");
  }
  const deepReadTopics = Array.isArray(deepReadTimelineJs.topics) ? deepReadTimelineJs.topics : [];
  const deepReadIndex = Array.isArray(deepReadTimelineJson.topics) ? deepReadTimelineJson.topics : [];
  if (deepReadTimelineJs.topic_count !== deepReadTopics.length ||
      deepReadTimelineJson.topic_count !== deepReadIndex.length) {
    throw new Error("deep-read 时间轴 topic_count 与 topics 不一致");
  }
  const fullKeys = deepReadTopics.map((topic) => String((topic && topic.topic_key) || ""));
  const indexKeys = deepReadIndex.map((topic) => String((topic && topic.topic_key) || ""));
  if (new Set(fullKeys).size !== fullKeys.length || new Set(indexKeys).size !== indexKeys.length ||
      fullKeys.length !== indexKeys.length || fullKeys.some((key) => !indexKeys.includes(key))) {
    throw new Error("deep-read 时间轴两种导出 topic_key 集合不一致");
  }
  for (const topic of deepReadIndex) {
    // 旧完整索引进站时短暂兼容；新索引进站必须明确标记为轻量投影。
    if (topic?.index_only !== true && !Array.isArray(topic?.events)) {
      throw new Error("deep-read/timeline.json 缺少轻量索引标记或完整事件");
    }
  }
  await writeSnapshotFile(stageDir, "deep-read/timeline.js", deepReadTimelineJsRaw);
  await writeSnapshotFile(stageDir, "deep-read/timeline.json", deepReadTimelineJsonRaw);
  const deepReadTopicKeys = [];
  for (const topic of deepReadTopics) {
    const topicKey = String((topic && topic.topic_key) || "");
    if (!/^[A-Za-z0-9._-]{1,128}$/.test(topicKey)) {
      throw new Error(`deep-read topic_key 不合法：${topicKey}`);
    }
    const raw = await fetchBuffer(originBase, `/deep-read/${topicKey}.json`, fetchImpl);
    const payload = parseJson(raw, `deep-read/${topicKey}.json`);
    const review = payload.provenance && payload.provenance.final_review;
    if (!review || review.decision !== "pass") {
      throw new Error(`deep-read ${topicKey} 未通过终审，拒绝镜像`);
    }
    await writeSnapshotFile(stageDir, `deep-read/${topicKey}.json`, raw);
    deepReadTopicKeys.push(topicKey);
  }

  for (const relativePath of KANSHAN_ASSETS) {
    const raw = await fetchBuffer(originBase, `/${relativePath}`, fetchImpl);
    validateAnimatedWebp(raw, relativePath);
    await writeSnapshotFile(stageDir, relativePath, raw);
  }
  for (const relativePath of FONT_ASSETS) {
    const raw = await fetchBuffer(originBase, `/${relativePath}`, fetchImpl);
    validateWoff2(raw, relativePath);
    await writeSnapshotFile(stageDir, relativePath, raw);
  }

  return {
    date: brief.date,
    generatedAt: brief.generated_at || "",
    dates,
    deepReadTopics: deepReadTopicKeys,
    assets: [...STATIC_ASSETS],
    files: rootPaths.length + dates.length * 3 + 2 + deepReadTopicKeys.length + STATIC_ASSETS.length,
    dataMd5: digest(root["data.js"]),
  };
}

async function makeStaging(parentDir, label) {
  await fs.mkdir(parentDir, { recursive: true });
  return fs.mkdtemp(path.join(parentDir, `.${label}-staging-`));
}

async function replaceDirectory(stagingDir, outputDir) {
  const backupDir = `${outputDir}.backup-${process.pid}-${Date.now()}`;
  let movedOld = false;
  try {
    try {
      await fs.rename(outputDir, backupDir);
      movedOld = true;
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
    await fs.rename(stagingDir, outputDir);
    if (movedOld) await fs.rm(backupDir, { recursive: true, force: true });
  } catch (error) {
    if (movedOld) {
      try {
        await fs.rm(outputDir, { recursive: true, force: true });
        await fs.rename(backupDir, outputDir);
      } catch (restoreError) {
        error.message += `；恢复原目录失败：${restoreError.message}`;
      }
    }
    throw error;
  }
}

async function syncLocal({ originBase = DEFAULT_ORIGIN, outputDir, fetchImpl = fetch } = {}) {
  if (!outputDir) throw new Error("outputDir 必填");
  const resolved = path.resolve(outputDir);
  const stagingDir = await makeStaging(path.dirname(resolved), path.basename(resolved));
  let staged = true;
  try {
    const summary = await downloadSnapshot(originBase, stagingDir, fetchImpl);
    await replaceDirectory(stagingDir, resolved);
    staged = false;
    return summary;
  } finally {
    if (staged) await fs.rm(stagingDir, { recursive: true, force: true });
  }
}

async function publishSnapshot(stageDir, envId) {
  const CloudBase = require("@cloudbase/manager-node");
  const app = CloudBase.init({ envId });
  const result = await app.hosting.uploadFiles({
    localPath: stageDir,
    cloudPath: "",
    entryFiles: ["index.html"],
    verify: true,
    safe: true,
    prune: false,
  });
  let backupCleanup = "no_backup";
  if (result && result.backupPrefix) {
    const prefix = String(result.backupPrefix);
    if (!/^\.cloudbase-backup\/\d+\/$/.test(prefix)) {
      throw new Error(`发布备份路径异常：${prefix}`);
    }
    try {
      await app.hosting.deleteFiles({ cloudPath: prefix.replace(/\/$/, ""), isDir: true });
      backupCleanup = "deleted";
    } catch (error) {
      backupCleanup = `failed: ${String(error.message || error).slice(0, 160)}`;
    }
  }
  return {
    verified: Boolean(result && result.verified),
    uploaded: result && Array.isArray(result.uploadedKeys) ? result.uploadedKeys.length : 0,
    backupCleanup,
  };
}

async function verifyPublished(mirrorBase, stageDir, dates, fetchImpl = fetch, deepReadTopics = [], assets = []) {
  const selected = new Set(dates);
  const archiveDates = [...selected];
  const samples = archiveDates.length > 1 ? [archiveDates[0], archiveDates[archiveDates.length - 1]] : archiveDates;
  const deepReadSamples = deepReadTopics.length > 1
    ? [deepReadTopics[0], deepReadTopics[deepReadTopics.length - 1]]
    : deepReadTopics;
  const paths = [
    "index.html", "data.js", "timeline.js", "weekly/data.js",
    "deep-read/timeline.js", "deep-read/timeline.json",
    ...samples.map((date) => `archive/${date}/data.js`),
    ...deepReadSamples.map((topicKey) => `deep-read/${topicKey}.json`),
    ...assets,
  ];
  const checkedFiles = [];
  for (const relativePath of paths) {
    const expected = await fs.readFile(path.join(stageDir, ...relativePath.split("/")));
    const expectedMd5 = digest(expected);
    const expectedSha256 = sha256(expected);
    let lastError = null;
    let lastObservation = null;
    let attempts = 0;
    for (let attempt = 0; attempt < 8; attempt += 1) {
      attempts = attempt + 1;
      try {
        const response = await fetchBuffer(mirrorBase, `/${relativePath}`, fetchImpl, true);
        const actual = response.raw;
        lastObservation = {
          http_status: response.httpStatus,
          actual_md5: digest(actual),
          actual_sha256: sha256(actual),
        };
        if (!actual.equals(expected)) throw new Error("MD5 不一致");
        lastError = null;
        break;
      } catch (error) {
        lastError = error;
        if (attempt < 7) await new Promise((resolve) => setTimeout(resolve, 5000));
      }
    }
    if (lastError) {
      checkedFiles.push({
        path: relativePath, check: "byte_equal", status: "failed", attempts,
        expected_md5: expectedMd5, expected_sha256: expectedSha256,
        ...(lastObservation || {}), error: lastError.message,
      });
      const failure = new Error(`镜像发布校验失败 ${relativePath}：${lastError.message}`);
      failure.checkedFiles = checkedFiles;
      throw failure;
    }
    checkedFiles.push({
      path: relativePath, check: "byte_equal", status: "verified", attempts,
      expected_md5: expectedMd5, expected_sha256: expectedSha256, ...lastObservation,
    });
  }
  try {
    const response = await fetchBuffer(mirrorBase, "/survey/", fetchImpl, true);
    checkedFiles.push({
      path: "survey/", check: "availability", status: "verified", attempts: 1,
      http_status: response.httpStatus, actual_md5: digest(response.raw),
      actual_sha256: sha256(response.raw),
    });
  } catch (error) {
    checkedFiles.push({ path: "survey/", check: "availability", status: "failed", attempts: 1, error: error.message });
    error.checkedFiles = checkedFiles;
    throw error;
  }
  return { count: paths.length, files: checkedFiles };
}

exports.main = async (event = {}) => {
  const envId = process.env.CLOUDBASE_ENV_ID || DEFAULT_ENV_ID;
  const originBase = process.env.DIGEST_SERVICE_URL || DEFAULT_ORIGIN;
  const mirrorBase = process.env.MIRROR_PUBLIC_URL || DEFAULT_MIRROR;
  const triggerSource = event.manual === true || event.triggerSource === "manual" ? "manual" : "scheduled";
  const scheduledFor = typeof event.scheduledFor === "string" ? event.scheduledFor : null;
  const startedAt = new Date().toISOString();
  let stageDir = "";
  let summary = null;
  let published = null;
  try {
    stageDir = await makeStaging(os.tmpdir(), "product-mirror");
    summary = await downloadSnapshot(originBase, stageDir);
    published = await publishSnapshot(stageDir, envId);
    const verified = await verifyPublished(mirrorBase, stageDir, summary.dates, fetch, summary.deepReadTopics, summary.assets);
    const state = await reportMirrorState({
      status: "verified", briefDate: summary.date, generatedAt: summary.generatedAt,
      dataMd5: summary.dataMd5, targetUrl: mirrorBase, triggerSource, scheduledFor,
      startedAt, finishedAt: new Date().toISOString(), checkedFiles: verified.files,
      details: { published, checked: verified.count, files: summary.files, dates: summary.dates },
    });
    return {
      ok: true, ...summary, ...published, checked: verified.count,
      state_reported: state.reported, state_error: state.error || "",
      state_associated: state.associated,
    };
  } catch (error) {
    await reportMirrorState({
      status: "failed", briefDate: summary && summary.date, generatedAt: summary && summary.generatedAt,
      dataMd5: summary && summary.dataMd5, targetUrl: mirrorBase, triggerSource, scheduledFor,
      startedAt, finishedAt: new Date().toISOString(), checkedFiles: error.checkedFiles || [],
      error: String(error.message || error).slice(0, 500),
      details: { published, failed_stage: summary ? "publish_or_verify" : "download" },
    });
    throw error;
  } finally {
    if (stageDir) await fs.rm(stageDir, { recursive: true, force: true });
  }
};

exports._private = {
  parseJs, collectDates, validateBrief, validateHtml, downloadSnapshot, syncLocal,
  verifyPublished, reportMirrorState,
};

if (require.main === module) {
  const outputDir = path.resolve(process.argv[2] || "site-mirror");
  syncLocal({ originBase: process.env.DIGEST_SERVICE_URL || DEFAULT_ORIGIN, outputDir })
    .then((summary) => console.log(JSON.stringify({ ok: true, ...summary }, null, 2)))
    .catch((error) => {
      console.error(error.stack || error);
      process.exitCode = 1;
    });
}
