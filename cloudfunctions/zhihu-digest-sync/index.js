"use strict";

const serviceBase = (process.env.DIGEST_SERVICE_URL || "").replace(/\/+$/, "");
const jobToken = process.env.DIGEST_JOB_TOKEN || "";
const envId = process.env.CLOUDBASE_ENV_ID || "";
const storageKey = process.env.CLOUDBASE_STORAGE_KEY || "";
const bucketId = process.env.DIGEST_BUCKET || "zhihu-digest-data";
const DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/;
const JOB_TIMEOUT_MS = 14 * 60 * 1000;
const POLL_INTERVAL_MS = 5000;
const POLL_TIMEOUT_MS = 13 * 60 * 1000;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function jsonBuffer(value) {
  return Buffer.from(JSON.stringify(value), "utf8");
}

function canonicalJsonText(value) {
  if (value === null || typeof value === "boolean" || typeof value === "number") {
    return JSON.stringify(value);
  }
  if (typeof value === "string") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJsonText).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().map((key) =>
      `${JSON.stringify(key)}:${canonicalJsonText(value[key])}`).join(",")}}`;
  }
  throw new Error("简报含无法规范化的 JSON 值");
}

function contentSha256(value) {
  return require("node:crypto").createHash("sha256").update(canonicalJsonText(value), "utf8").digest("hex");
}

async function reportPublication(payload) {
  try {
    const result = await requestJson(`${serviceBase}/jobs/publication`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${jobToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(30000),
    });
    return {
      reported: Boolean(result.body && result.body.state_reported),
      error: (result.body && result.body.state_error) || "",
    };
  } catch (error) {
    // 已经发布或即将发布的 JSON 是业务事实，状态回报失败绝不能回滚上传。
    console.warn(`发布状态回报失败（不影响上传）：${error.message || error}`);
    return { reported: false, error: String(error.message || error).slice(0, 300) };
  }
}

async function uploadFilesWithReports({ bucket, files, brief, job, reportFn = reportPublication }) {
  const uploaded = [];
  const reports = [];
  const base = {
    runId: job.run_id || "",
    briefDate: brief.date,
    generatedAt: brief.generated_at || "",
    contentSha256: contentSha256(brief),
  };
  reports.push(await reportFn({
    ...base, status: "uploading", uploaded, enrichment: job.enrichment || null,
  }));
  for (const [key, value] of files) {
    let data;
    try {
      const result = await bucket.upload(key, jsonBuffer(value), {
        contentType: "application/json",
        upsert: true,
        cacheControl: "no-store",
      });
      data = result.data;
      if (result.error) throw new Error(result.error.message || result.error);
    } catch (error) {
      const failure = new Error(`上传 ${key} 失败：${error.message || error}`);
      await reportFn({
        ...base, status: "failed", uploaded, file: { key },
        error: failure.message,
      });
      throw failure;
    }
    const file = { key, fileId: data && data.fileId };
    uploaded.push(file);
    reports.push(await reportFn({ ...base, status: "uploading", uploaded, file }));
  }
  reports.push(await reportFn({
    ...base, status: "uploaded", uploaded, enrichment: job.enrichment || null,
  }));
  return { uploaded, reports };
}

function publicationStateSummary(reports) {
  return {
    state_reported: reports.length > 0 && reports.every((item) => item.reported),
    state_errors: reports.map((item) => item.error).filter(Boolean),
  };
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, options);
  const text = await response.text();
  let body = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch (error) {
    throw new Error(`响应不是 JSON（HTTP ${response.status}）：${text.slice(0, 200)}`);
  }
  if (!response.ok && response.status !== 202) {
    const message = body && body.error ? body.error : `HTTP ${response.status}`;
    throw new Error(message);
  }
  return { status: response.status, body };
}

async function waitForJob() {
  const resultUrl = `${serviceBase}/jobs/daily/result`;
  const startedAt = Date.now();
  while (Date.now() - startedAt < POLL_TIMEOUT_MS) {
    const result = await requestJson(resultUrl, {
      method: "GET",
      headers: { Authorization: `Bearer ${jobToken}` },
      signal: AbortSignal.timeout(JOB_TIMEOUT_MS),
    });
    if (result.status === 202) {
      await sleep(POLL_INTERVAL_MS);
      continue;
    }
    if (!result.body || result.body.ok !== true) {
      throw new Error((result.body && result.body.error) || "离线简报任务失败");
    }
    return result.body;
  }
  throw new Error("等待离线简报任务超时");
}

function deepReadFiles(deepRead) {
  if (!deepRead || deepRead.enabled !== true) return [];
  if (!Array.isArray(deepRead.artifacts)) throw new Error("深读任务未返回有效产物清单");
  const keys = new Set();
  return deepRead.artifacts.map((artifact) => {
    if (!artifact || typeof artifact.key !== "string" || !artifact.payload || typeof artifact.payload !== "object") {
      throw new Error("深读产物格式无效，拒绝上传");
    }
    if (!/^digest\/deep_read\/(?:timeline|[A-Za-z0-9._-]{1,128})\.json$/.test(artifact.key) || keys.has(artifact.key)) {
      throw new Error("深读产物键不合法或重复，拒绝上传");
    }
    keys.add(artifact.key);
    return [artifact.key, artifact.payload];
  });
}

function hasDeepArticle(item) {
  return Array.isArray(item?.deep_article?.sections) && item.deep_article.sections.length > 0;
}

function briefItemKey(item) {
  if (!item || typeof item !== "object") return "";
  const url = String(item.question_url || "").trim();
  const matched = url.match(/\/question\/(\d+)/);
  const questionId = String(item.question_id || (matched && matched[1]) || "").trim();
  if (questionId) return `q:${questionId}`;
  if (url) return `u:${url}`;
  return `t:${String(item.title || "").trim().replace(/\s+/g, "").toLowerCase()}`;
}

function deepArticleRegressions(previous, candidate) {
  if (!previous || previous.date !== candidate.date || !Array.isArray(previous.items) || !Array.isArray(candidate.items)) {
    return [];
  }
  const published = new Map(previous.items.filter(hasDeepArticle).map(item => [briefItemKey(item), item]));
  return candidate.items.filter(item => published.has(briefItemKey(item)) && !hasDeepArticle(item));
}

async function guardDeepArticleSnapshot(bucket, brief, fetchImpl = fetch) {
  // 先读完整快照再上传任何当日对象，避免 brief_日期.json 与 current.json 一起退化。
  const publicUrl = bucket.getPublicUrl("digest/current.json");
  const url = publicUrl && publicUrl.data && publicUrl.data.publicUrl;
  if (!url) throw new Error("无法取得 current.json 公开地址，拒绝覆盖共享简报");
  const response = await fetchImpl(url, {
    headers: { "Cache-Control": "no-cache" }, cache: "no-store",
    signal: AbortSignal.timeout(30000),
  });
  if (response.status === 404) return { checked: false, regressions: 0 };
  if (!response.ok) throw new Error(`无法核验现有 current.json（HTTP ${response.status}），拒绝覆盖共享简报`);
  const previous = await response.json();
  const regressions = deepArticleRegressions(previous, brief);
  if (regressions.length) {
    const titles = regressions.slice(0, 3).map(item => String(item.title || briefItemKey(item))).join("；");
    throw new Error(`检测到 ${regressions.length} 条热点由有深读退化为无深读，拒绝覆盖共享快照：${titles}`);
  }
  return { checked: true, regressions: 0 };
}

exports.main = async (event) => {
  if (!serviceBase || !jobToken || !envId || !storageKey) {
    throw new Error("缺少 DIGEST_SERVICE_URL / DIGEST_JOB_TOKEN / CLOUDBASE_ENV_ID / CLOUDBASE_STORAGE_KEY");
  }
  const cloudbase = require("@cloudbase/js-sdk");
  const manual = event && event.manual === true;
  const enrichOnly = event && event.enrichOnly === true;
  const scheduledFor = event && typeof event.scheduledFor === "string" ? event.scheduledFor : null;

  const trigger = await requestJson(`${serviceBase}/jobs/daily`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${jobToken}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ manual, enrichOnly, scheduledFor }),
    signal: AbortSignal.timeout(30000),
  });
  if (trigger.body && trigger.body.ok !== true) {
    throw new Error((trigger.body && trigger.body.error) || "无法启动离线简报任务");
  }

  const job = await waitForJob();
  const brief = job.brief;
  const weekly = job.weekly;
  if (!brief || !brief.date || !Array.isArray(brief.items) || brief.items.length === 0) {
    throw new Error("离线任务未返回有效 brief");
  }

  const app = cloudbase.init({ env: envId, accessKey: storageKey });
  const bucket = app.storage.from(bucketId);
  await guardDeepArticleSnapshot(bucket, brief);
  const files = [
    [`digest/brief_${brief.date}.json`, brief],
    ["digest/current.json", brief],
  ];
  if (weekly && Array.isArray(weekly.dates) && weekly.dates.length > 0) {
    files.push(["digest/weekly_latest.json", weekly]);
  }
  // 当日归档与重建后的时间线：补齐跨存储断链，容器重建后仍可从共享 JSON 恢复。
  // 键是白名单固定格式，date 校验杜绝路径注入；归档缺失（健康校验未过）跳过即可。
  const archive = job.archive;
  if (archive && typeof archive === "object" && DATE_PATTERN.test(archive.date || "")) {
    files.push([`digest/archive/${archive.date}.json`, archive]);
  }
  const timeline = job.timeline;
  if (timeline && typeof timeline === "object" && Number.isInteger(timeline.archive_files)) {
    files.push(["digest/timeline.json", timeline]);
  }
  // 配额状态（直答/搜索当日计数 + 账本快照）：容器重建后据此恢复计数，防止超额。
  const quota = job.quota;
  if (quota && typeof quota === "object" && (quota.counters || quota.ledger)) {
    files.push(["digest/quota_state.json", quota]);
  }
  const deepRead = job.deep_read;
  files.push(...deepReadFiles(deepRead));

  const publication = await uploadFilesWithReports({ bucket, files, brief, job });
  const publicUrl = bucket.getPublicUrl(`digest/brief_${brief.date}.json`);
  return {
    ok: true,
    manual,
    enrichOnly,
    run_id: job.run_id || "",
    enrichment: job.enrichment || null,
    deep_read: deepRead ? {
      enabled: deepRead.enabled === true, published: deepRead.published || 0,
      rejected: deepRead.rejected || 0, failed: deepRead.failed || 0,
    } : null,
    date: brief.date,
    items: brief.items.length,
    uploaded: publication.uploaded,
    ...publicationStateSummary(publication.reports),
    publicUrl: publicUrl && publicUrl.data ? publicUrl.data.publicUrl : "",
  };
};

exports._private = {
  canonicalJsonText, contentSha256, uploadFilesWithReports, publicationStateSummary, deepReadFiles,
  guardDeepArticleSnapshot, deepArticleRegressions,
};
