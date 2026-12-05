// 当前首页三态统计与防幻觉展示边界；guard_stats 的后端计数由 test_guard_stats.py 覆盖。
// 运行：node tests/test_guard_stats.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, '..', 'demo', 'index.html'), 'utf8').replace(/\r\n/g, '\n');
const names = html.match(/const stateNames = \{[^\n]+\};/);
const counting = html.match(/const stateCounts = \{[^\n]+\};\nfor \(const story of stories\) stateCounts\[story\.type\]\+\+;/);
assert(names, '找不到三态名称');
assert(counting, '找不到三态统计逻辑');
const context = { stories: [
  { type: 'dispute' }, { type: 'verify' }, { type: 'dispute' }, { type: 'consensus' }, { type: 'verify' },
] };
vm.createContext(context);
vm.runInContext(names[0] + '\n' + counting[0] + '\nthis.names = stateNames; this.counts = stateCounts;', context);
assert.deepStrictEqual({ ...context.names }, { dispute: '真分歧', consensus: '已共识', verify: '待验证' });
assert.deepStrictEqual({ ...context.counts }, { dispute: 2, consensus: 1, verify: 2 });
assert(html.includes('id="insight-breakdown"'), '首页必须有洞察三态统计容器');
assert(html.includes('for (const [state, name] of Object.entries(stateNames))'), '三态名称与统计必须共用同一数据源');
assert(html.includes("count.dataset.state = state"), '统计项必须携带三态样式标识');
assert(!html.includes('guardStatsLines'), '不得回退到已移除的旧透明度面板');
assert(!html.includes('renderSideQuote'), '不得回退到已移除的旧单方摘录面板');
assert(!/guard_stats\s*[:=]/.test(html.replace(/<script id="brief-data"[\s\S]*?<\/script>/, '')), '页面脚本不得自行编造 guard_stats');

console.log('PASS 首页三态统计与名称一致，旧防幻觉面板未混入新阅读器');
