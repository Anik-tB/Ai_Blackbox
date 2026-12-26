/**
 * aidbg agent for Node.js 16+, without dependencies.
 * `aidbg run node app.js` loads it with NODE_OPTIONS=--require.
 * It only watches: the program ends, or goes on, exactly as it would without it.
 */
'use strict';
const fs = require('fs');
const os = require('os');
const { fileURLToPath } = require('url');
const { spawnSync } = require('child_process');

const ENDPOINT = process.env.AIDBG_ENDPOINT || 'http://127.0.0.1:8765/api/v1/ingest';
const TOKEN = process.env.AIDBG_TOKEN || '';
const SERVICE = process.env.AIDBG_SERVICE || 'app';
const HIDDEN = '[REDACTED]';
const SECRET = /^(password|passwd|passphrase|pwd|secrets?|tokens?|auth|authorization|cookies?|session|sessionid|csrf|jwt|bearer|credentials?|cvv|cvc|ssn|otp|pin|dsn|apikey|privkey|signature)$/;
const PAIRS = /(^| )(api|private|access|secret|signing|encryption) key( |$)|(^| )(credit card|card number|connection string|database url|db url)( |$)/;
const NAME = '[\\w-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization)[\\w-]*';
const PATTERNS = [
  [/-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)/g, HIDDEN],
  [/\b(Bearer|Basic)\s+[A-Za-z0-9\-._~+/]{6,}=*/gi, `$1 ${HIDDEN}`],
  [/\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*/g, HIDDEN],
  [/\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{16,}|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}|\bAIza[\w-]{30,}|\bxox[abprs]-[\w-]{10,}/g, HIDDEN],
  [/(\b[a-z][a-z0-9+.-]*:\/\/[^\s:/@]*:)[^\s@/]+(@)/gi, `$1${HIDDEN}$2`],
  [new RegExp(`(["']?${NAME}["']?\\s*(?::|=(?!=))\\s*)(["'\`])(?:\\\\.|(?!\\2).)*\\2`, 'gi'), `$1$2${HIDDEN}$2`],
  [new RegExp(`(${NAME}=)(?![=\\s"'\\[])[^\\s&;,"')]+(?=[\\s&;,"')]|$)`, 'gi'), `$1${HIDDEN}`],
];

const isSecret = name => {
  const words = (String(name).match(/[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+/g) || []).map(w => w.toLowerCase());
  return words.some(w => SECRET.test(w)) || PAIRS.test(words.join(' '));
};
function cleanText(text, limit = 1000) {
  text = String(text).slice(0, limit * 4);
  for (const [pattern, replacement] of PATTERNS) text = text.replace(pattern, replacement);
  return text.length > limit ? text.slice(0, limit) + '... (cut)' : text;
}
function clean(value, depth = 4) {
  if (typeof value === 'string') return cleanText(value, 300);
  if (value === null || typeof value === 'number' || typeof value === 'boolean' || value === undefined) return value;
  if (typeof value !== 'object') return `<${typeof value}>`;
  if (depth <= 0) return '<object>';
  if (Array.isArray(value)) return value.slice(0, 20).map(v => clean(v, depth - 1));
  const result = {};
  for (const key of Object.keys(value).slice(0, 40)) result[key] = isSecret(key) ? HIDDEN : clean(value[key], depth - 1);
  return result;
}

const breadcrumbs = [];
function addBreadcrumb(message, category = 'custom', level = 'info') {
  breadcrumbs.push({ time: Date.now() / 1000, category, level, message: cleanText(message, 300), data: {} });
  if (breadcrumbs.length > 50) breadcrumbs.shift();
}

/** The frames of a stack, outermost first, like in Python. */
function parseStack(stack) {
  const frames = [];
  for (const line of String(stack || '').split('\n')) {
    const match = line.match(/^\s*at (?:(.*?) \()?((?:file:\/\/|node:|[A-Za-z]:[\\/])?[^()]*?):(\d+):(\d+)\)?$/);
    if (!match) continue;
    let filename = match[2];
    if (filename.startsWith('file://')) { try { filename = fileURLToPath(filename); } catch { continue; } }
    const lineno = Number(match[3]);
    const own = !filename.startsWith('node:') && !/[\\/]node_modules[\\/]/.test(filename) && fs.existsSync(filename);
    const frame = { filename, lineno, column: Number(match[4]), function: (match[1] || '<module>').replace(/^async /, ''), own, code: '' };
    if (own) {
      try {
        const lines = fs.readFileSync(filename, 'utf8').split('\n');
        const first = Math.max(1, lineno - 4);
        frame.code = cleanText((lines[lineno - 1] || '').trim(), 400);
        frame.context = { first, lines: lines.slice(first - 1, lineno + 4).map(l => cleanText(l, 300)) };
      } catch {}
    }
    frames.push(frame);
  }
  return frames.reverse().slice(-40);
}

function describe(error, request) {
  const causes = [];
  for (let c = error && error.cause; c && causes.length < 5; c = c.cause) causes.push({ error_type: c.name || 'Error', error_message: cleanText(c.message || c), direct: true, place: null });
  const isError = error && typeof error === 'object' && 'message' in error;
  return {
    error_type: (isError && error.name) || 'Error', error_message: cleanText(isError ? error.message : error, 2000), frames: parseStack(isError && error.stack), causes, hint: {},
    request: request || null, breadcrumbs: breadcrumbs.slice(), tags: { service: SERVICE, language: 'javascript' }, extra: {},
    system: { node: process.version, os: os.type(), pid: process.pid, cwd: process.cwd(), command: cleanText(process.argv.slice(1).join(' '), 300) }, timestamp: Date.now() / 1000,
  };
}

function send(event, wait) {
  const url = new URL(ENDPOINT), body = JSON.stringify(event);
  const options = { method: 'POST', timeout: 2000, headers: { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body), ...(TOKEN && { 'X-Aidbg-Token': TOKEN }) } };
  if (wait) {
    // The program is about to end, so a short helper process sends the report
    const script = `const u=new URL(process.env.AIDBG_ENDPOINT);const r=require(u.protocol==='https:'?'https':'http').request(u,JSON.parse(process.env.AIDBG_SEND),x=>x.resume());r.on('error',()=>{});r.on('timeout',()=>r.destroy());process.stdin.pipe(r)`;
    spawnSync(process.execPath, ['-e', script], { input: body, timeout: 3000, stdio: ['pipe', 'ignore', 'ignore'], env: { ...process.env, NODE_OPTIONS: '', AIDBG_ENDPOINT: ENDPOINT, AIDBG_SEND: JSON.stringify(options) } });
    return;
  }
  const request = require(url.protocol === 'https:' ? 'https' : 'http').request(url, options, response => response.resume());
  request.on('error', () => {});
  request.on('timeout', () => request.destroy());
  request.on('socket', socket => socket.unref());
  request.end(body);
}

const seen = new WeakSet();
let last = { text: '', time: 0 };
function captureException(error, { request, wait = false } = {}) {
  try {
    if (error && typeof error === 'object') { if (seen.has(error)) return false; seen.add(error); last = { text: `${error.name}: ${error.message}`, time: Date.now() }; }
    send(describe(error, request), wait);
    return true;
  } catch { return false; }
}

const describeRequest = req => {
  const url = new URL(req.originalUrl || req.url || '/', 'http://localhost');
  return { method: req.method, path: cleanText(url.pathname, 300), query: clean(Object.fromEntries(url.searchParams)), headers: clean(req.headers || {}) };
};
/** For Express: app.use(require(process.env.AIDBG_NODE_AGENT).aidbgMiddleware) after the routes. */
const aidbgMiddleware = (error, req, res, next) => { captureException(error, { request: describeRequest(req) }); next(error); };

if (process.env.AIDBG_ENDPOINT && !process.env.AIDBG_NODE_QUIET) {
  // The monitor sees the error without handling it, so Node still ends the program as usual.
  // Rejected promises without a handler arrive here too.
  process.on('uncaughtExceptionMonitor', error => captureException(error, { wait: true }));
  // Express prints the errors of a request with console.error
  const print = console.error;
  console.error = function (...args) {
    try { for (const a of args) if (a instanceof Error) captureException(a); else if (typeof a === 'string') { if (/^\w*Error: .*\n\s+at /.test(a)) captureStackText(a); else addBreadcrumb(a, 'console', 'error'); } } catch {}
    return print.apply(this, args);
  };
}
function captureStackText(text) {
  const [first] = text.split('\n'), at = first.indexOf(': ');
  if (last.text.startsWith(first) && Date.now() - last.time < 1000) return; // the middleware already reported it
  const event = describe({ name: first.slice(0, at), message: first.slice(at + 2), stack: text });
  send(event, false);
}

module.exports = { captureException, addBreadcrumb, aidbgMiddleware, clean, cleanText, parseStack };
