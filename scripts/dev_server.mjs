// 零依赖预览服务器：兼容 --host、--host 0.0.0.0、--host=0.0.0.0 及端口参数。
import http from 'node:http';
import { readFile, stat } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const root = path.join(projectRoot, 'demo');
const args = process.argv.slice(2);
let host = '127.0.0.1';
let port = 7100;

for (let i = 0; i < args.length; i += 1) {
  const arg = args[i];
  if (arg === '--host') {
    const next = args[i + 1];
    if (next && !next.startsWith('--')) {
      host = next;
      i += 1;
    } else {
      host = '0.0.0.0';
    }
  } else if (arg.startsWith('--host=')) {
    host = arg.slice('--host='.length) || '0.0.0.0';
  } else if (arg === '--port' && args[i + 1]) {
    port = Number(args[i + 1]);
    i += 1;
  } else if (arg.startsWith('--port=')) {
    port = Number(arg.slice('--port='.length));
  }
}

if (!Number.isInteger(port) || port < 1 || port > 65535) {
  console.error(`无效端口：${port}`);
  process.exit(1);
}

const contentTypes = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp'
};

function send(response, body, type = 'text/plain; charset=utf-8', status = 200) {
  response.writeHead(status, {
    'Content-Type': type,
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff'
  });
  response.end(body);
}

function safeJson(data) {
  return JSON.stringify(data).replaceAll('<', '\\u003c').replaceAll('>', '\\u003e')
    .replaceAll('\u2028', '\\u2028').replaceAll('\u2029', '\\u2029');
}

const server = http.createServer(async (request, response) => {
  try {
    const pathname = decodeURIComponent(new URL(request.url, 'http://localhost').pathname);
    if (pathname === '/deep-read/timeline.json' || pathname === '/deep-read/timeline.js') {
      let data;
      try {
        const candidate = JSON.parse(await readFile(path.join(projectRoot, 'data', 'deep_read', 'timeline.json'), 'utf8'));
        if (candidate?.schema_version === 'deep_read_timeline.v1' && Array.isArray(candidate.topics)
            && candidate.topic_count === candidate.topics.length) data = candidate;
      } catch { /* 本地没有已发布审核快照时，保持明确空态。 */ }
      data ||= { schema_version: 'deep_read_timeline.v1', generated_at: '', topic_count: 0, topics: [] };
      if (pathname.endsWith('.json')) send(response, safeJson(data), contentTypes['.json']);
      else send(response, 'window.DEEP_READ_TIMELINE_DATA = ' + safeJson(data) + ';', contentTypes['.js']);
      return;
    }
    const topicRoute = pathname.match(/^\/deep-read\/([A-Za-z0-9._-]{1,128})\.json$/);
    if (topicRoute) {
      try {
        const topic = JSON.parse(await readFile(path.join(projectRoot, 'data', 'deep_read', topicRoute[1] + '.json'), 'utf8'));
        send(response, safeJson(topic), contentTypes['.json']);
      } catch {
        send(response, 'Not Found', undefined, 404);
      }
      return;
    }
    const archiveRoute = pathname.match(/^\/archive\/(\d{4}-\d{2}-\d{2})\/(|data\.js|timeline\.js)$/);
    if (archiveRoute) {
      const [, issueDate, asset] = archiveRoute;
      const parsedDate = new Date(issueDate + 'T00:00:00Z');
      if (Number.isNaN(parsedDate.getTime()) || parsedDate.toISOString().slice(0, 10) !== issueDate) {
        send(response, 'Not Found', undefined, 404);
        return;
      }
      let archive;
      try {
        archive = JSON.parse(await readFile(path.join(projectRoot, 'data', 'archive', issueDate + '.json'), 'utf8'));
      } catch { /* 不存在的归档必须保持 404，不能回落到今日。 */ }
      if (!archive || archive.date !== issueDate || !Array.isArray(archive.items) || !archive.items.length) {
        send(response, 'Not Found', undefined, 404);
        return;
      }
      if (asset === 'data.js') {
        send(response, 'window.BRIEF_DATA = ' + safeJson(archive) + ';', contentTypes['.js']);
      } else if (asset === 'timeline.js') {
        send(response, await readFile(path.join(root, 'timeline.js')), contentTypes['.js']);
      } else {
        send(response, await readFile(path.join(root, 'index.html')), contentTypes['.html']);
      }
      return;
    }
    let filePath = path.resolve(root, `.${pathname === '/' ? '/index.html' : pathname}`);
    if (!filePath.startsWith(root + path.sep)) {
      send(response, 'Forbidden', undefined, 403);
      return;
    }
    if ((await stat(filePath)).isDirectory()) filePath = path.join(filePath, 'index.html');
    const body = await readFile(filePath);
    send(response, body, contentTypes[path.extname(filePath).toLowerCase()] || 'application/octet-stream');
  } catch (error) {
    send(response, error.code === 'ENOENT' ? 'Not Found' : 'Internal Server Error', undefined,
      error.code === 'ENOENT' ? 404 : 500);
  }
});

server.on('error', error => {
  console.error(`预览启动失败：${error.message}`);
  process.exit(1);
});
server.listen(port, host, () => {
  const shownHost = host === '0.0.0.0' ? 'localhost' : host;
  console.log(`Local: http://${shownHost}:${port}/`);
});

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => server.close(() => process.exit(0)));
}
