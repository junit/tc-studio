// Trusted broker, copied by the host into a network=none container.
// Only this process speaks the host's bounded fetch protocol; npm uses loopback.
const fs = require('node:fs');
const http = require('node:http');
const readline = require('node:readline');
const { spawn } = require('node:child_process');
const path = require('node:path');
const config = JSON.parse(fs.readFileSync('/opt/tc-mcp/config.json', 'utf8'));
const root = '/opt/tc-mcp/work';
const pending = new Map(); let serial = 0;
const send = value => process.stdout.write(JSON.stringify(value) + '\n');
readline.createInterface({ input: process.stdin, crlfDelay: Infinity }).on('line', line => {
  const value = JSON.parse(line), response = pending.get(value.id);
  if (!response) throw new Error('Unknown broker request');
  if (value.type === 'headers') response.writeHead(value.status, value.headers);
  else if (value.type === 'chunk') response.write(Buffer.from(value.data, 'base64'));
  else if (value.type === 'end') { response.end(); pending.delete(value.id); }
});
const server = http.createServer((request, response) => {
  if (request.method !== 'GET' || request.url.length > 8192) { response.writeHead(405); response.end(); return; }
  const id = ++serial; pending.set(id, response);
  send({ type: 'fetch', id, path: request.url });
});
async function npm(args) {
  const child = spawn('/usr/local/bin/npm', ['--registry=http://127.0.0.1:8123/registry/', '--cache=/tmp/npm-cache', '--ignore-scripts', '--no-audit', '--no-fund', ...args], {
    cwd: root, env: { PATH: '/usr/local/bin:/usr/bin:/bin', HOME: '/tmp', npm_config_update_notifier: 'false', npm_config_ignore_scripts: 'true' }, stdio: ['ignore', 'pipe', 'pipe'],
  });
  // Drain without retaining or publishing package-controlled logs.
  child.stdout.resume(); child.stderr.resume();
  const code = await new Promise((resolve, reject) => { child.on('error', reject); child.on('close', resolve); });
  if (code !== 0) throw new Error('Package operation failed');
}
function remote(value) {
  if (typeof value === 'string' && value.startsWith('http://127.0.0.1:8123/fetch/')) return Buffer.from(value.split('/fetch/')[1].split('/')[0], 'base64url').toString();
  if (Array.isArray(value)) return value.map(remote);
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, remote(item)]));
  return value;
}
function localize(value, key = '') {
  if (key === 'resolved' && typeof value === 'string' && value.startsWith('https://registry.npmjs.org/')) return 'http://127.0.0.1:8123/fetch/' + Buffer.from(value).toString('base64url') + '/' + new URL(value).pathname.split('/').pop();
  if (Array.isArray(value)) return value.map(item => localize(item));
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, localize(item, name)]));
  return value;
}
server.listen(8123, '127.0.0.1', async () => {
  try {
    fs.mkdirSync(root, { recursive: true });
    fs.writeFileSync(root + '/package.json', JSON.stringify({ name: 'tc-studio-mcp-runtime', version: '1.0.0', private: true, dependencies: { [config.identifier]: config.version } }));
    send({ type: 'phase', state: 'resolving' });
    if (config.locked) fs.writeFileSync(root + '/package-lock.json', JSON.stringify(localize(config.locked)));
    else await npm(['install', '--package-lock-only', '--omit=dev']);
    let lock = JSON.parse(fs.readFileSync(root + '/package-lock.json', 'utf8'));
    if (Object.keys(lock.packages || {}).length > 512) throw new Error('Too many dependencies');
    send({ type: 'lock', lock: remote(lock) });
    send({ type: 'phase', state: 'installing' });
    await npm(['ci', '--omit=dev']);
    const location = root + '/node_modules/' + config.identifier;
    const pkg = JSON.parse(fs.readFileSync(location + '/package.json', 'utf8'));
    const bins = typeof pkg.bin === 'string' ? { [config.identifier.split('/').pop()]: pkg.bin } : (pkg.bin || {});
    const names = Object.keys(bins);
    const entry = config.entrypoint || (names.length === 1 ? names[0] : names.includes(config.identifier.split('/').pop()) ? config.identifier.split('/').pop() : '');
    if (!entry || !Object.hasOwn(bins, entry)) { send({ type: 'failure', code: 'entrypoint', entries: names.slice(0, 16) }); process.exitCode = 1; return; }
    const target = path.resolve(location, bins[entry]);
    if (!target.startsWith(location + '/') || fs.realpathSync(target) !== target) throw new Error('Invalid executable path');
    lock = remote(lock);
    fs.writeFileSync(root + '/package-lock.json', JSON.stringify(lock));
    fs.rmSync('/tmp/npm-cache', { recursive: true, force: true });
    send({ type: 'result', version: pkg.version, command: ['/usr/local/bin/node', target], lock });
  } catch (_) {
    send({ type: 'failure', code: 'package' }); process.exitCode = 1;
  } finally {
    server.close(); process.stdin.destroy();
  }
});
