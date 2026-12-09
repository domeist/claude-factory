// Screen checks for the builder: starts the app, signs in as the test account if there is one,
// runs your steps at desktop and phone width, saves screenshots, then stops everything.
//
//   node <this file> <steps.mjs> [--signed-out]
//
// steps.mjs:  export default async ({ page, shot, size, url }) => {
//               await page.goto(url('/charts'));
//               await shot('charts');               // saves charts-desktop.png / charts-phone.png
//             };
// Everything runs inside this one command, so the app and browser never outlive it.
import { spawn, spawnSync } from 'node:child_process';
import { mkdirSync } from 'node:fs';
import net from 'node:net';
import { createRequire } from 'node:module';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const env = process.env;
const [stepsFile, ...flags] = process.argv.slice(2);
if (!stepsFile || !env.FACTORY_BROWSER_START) {
  console.error(stepsFile ? 'Screen checks are not set up for this project.' : 'usage: node browse.mjs <steps.mjs> [--signed-out]');
  process.exit(2);
}
const { chromium } = createRequire(import.meta.url)(env.FACTORY_PLAYWRIGHT);
const port = env.FACTORY_BROWSER_PORT;
const base = `http://localhost:${port}`;
const out = env.FACTORY_SHOTS;
mkdirSync(out, { recursive: true });
const signIn = env.FACTORY_SIGN_IN && !flags.includes('--signed-out') ? JSON.parse(env.FACTORY_SIGN_IN) : null;
const SIZES = { desktop: { width: 1280, height: 800 }, phone: { width: 390, height: 844 } };

// Always the job's own copy, never the folder the caller happens to be in (that can be the real project).
const win = process.platform === 'win32';
const server = spawn(env.FACTORY_BASH || 'bash', ['-c', env.FACTORY_BROWSER_START], {
  cwd: env.FACTORY_APP_DIR || process.cwd(), env: { ...env, PORT: port, BROWSER: 'none', CI: '1' }, detached: !win, stdio: ['ignore', 'pipe', 'pipe'],
});
let serverLog = '';
server.stdout.on('data', d => { serverLog = (serverLog + d).slice(-4000); });
server.stderr.on('data', d => { serverLog = (serverLog + d).slice(-4000); });
const stop = () => {
  try {
    if (win) spawnSync('taskkill', ['/pid', String(server.pid), '/T', '/F']);  // the app and everything it started
    else process.kill(-server.pid, 'SIGKILL');
  } catch {}
};
process.on('exit', stop);
for (const s of ['SIGINT', 'SIGTERM', 'SIGHUP']) process.on(s, () => process.exit(1));

async function waitForServer() {
  for (let i = 0; i < 240; i++) {
    if (server.exitCode !== null) throw new Error(`The app stopped while starting:\n${serverLog}`);
    try { if ((await fetch(base)).status < 500) return; } catch {}
    await new Promise(r => setTimeout(r, 1000));
  }
  throw new Error(`The app did not start within 4 minutes:\n${serverLog}`);
}

// The sandbox's proxy wants a login. Chromium drops it (inside the address, and on CORS pre-flight requests),
// so a local relay adds the login to each tunnel it opens. Returns the relay's address for Chromium.
async function relay(proxy) {
  const up = new URL(proxy);
  const auth = up.username ? 'Proxy-Authorization: Basic ' +
    Buffer.from(`${decodeURIComponent(up.username)}:${decodeURIComponent(up.password)}`).toString('base64') + '\r\n' : '';
  const server = net.createServer(client => {
    client.once('data', head => {
      const line = head.toString('latin1').split('\r\n')[0], m = line.match(/^CONNECT (\S+) HTTP/);
      if (!m) return client.end('HTTP/1.1 405 Only tunnels\r\n\r\n');
      const upstream = net.connect(Number(up.port) || 80, up.hostname, () => {
        upstream.write(`CONNECT ${m[1]} HTTP/1.1\r\nHost: ${m[1]}\r\n${auth}\r\n`);
        upstream.pipe(client); client.pipe(upstream);
      });
      upstream.on('error', () => client.destroy()); client.on('error', () => upstream.destroy());
    });
  });
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  server.unref();
  return `http://127.0.0.1:${server.address().port}`;
}

const problems = [];
let browser;
try {
  await waitForServer();
  const proxy = env.HTTPS_PROXY || env.https_proxy || env.HTTP_PROXY || env.http_proxy;
  browser = await chromium.launch({ proxy: proxy ? { server: await relay(proxy), bypass: 'localhost,127.0.0.1' } : undefined });
  const steps = (await import(pathToFileURL(resolve(stepsFile)).href)).default;
  for (const [size, viewport] of Object.entries(SIZES)) {
    const context = await browser.newContext({ viewport, isMobile: size === 'phone', hasTouch: size === 'phone' });
    const page = await context.newPage();
    page.setDefaultTimeout(30000);
    page.setDefaultNavigationTimeout(180000);  // the first page load also builds the app
    page.on('console', m => m.type() === 'error' && problems.push(`[${size}] console: ${m.text()}`));
    page.on('pageerror', e => problems.push(`[${size}] page error: ${e.message}`));
    page.on('requestfailed', r => problems.push(`[${size}] request failed: ${r.url()} (${r.failure()?.errorText})`));
    if (signIn) {
      await page.goto(base + signIn.path);
      const email = page.locator(signIn.email_field).first(), password = page.locator(signIn.password_field).first();
      // The app can still be starting up and clear the boxes, so fill until both keep their text.
      for (let i = 0; i < 10; i++) {
        await email.fill(env.FACTORY_TEST_EMAIL);
        await password.fill(env.FACTORY_TEST_PASSWORD);
        await page.waitForTimeout(500);
        if (await email.inputValue() === env.FACTORY_TEST_EMAIL && await password.inputValue() === env.FACTORY_TEST_PASSWORD) break;
      }
      await page.locator(signIn.submit).first().click();
      await page.waitForURL(u => !u.pathname.startsWith(signIn.path), { timeout: 30000 })
        .catch(async () => {
          await page.screenshot({ path: join(out, `sign-in-failed-${size}.png`) });
          throw new Error(`Signing in as the test account failed (still on the sign-in page; see sign-in-failed-${size}.png).`);
        });
    }
    const shot = async name => {
      const file = join(out, `${String(name).replace(/[^\w-]/g, '_')}-${size}.png`);
      await page.screenshot({ path: file, fullPage: true });
      console.log(`saved ${file}`);
    };
    await steps({ page, shot, size, url: p => base + p });
    await context.close();
  }
  console.log(problems.length ? `Problems seen in the browser:\n${problems.join('\n')}` : 'No browser errors seen.');
} catch (e) {
  console.error(`Screen check failed: ${e.message}`);
  if (problems.length) console.error(problems.join('\n'));
  process.exitCode = 1;
} finally {
  await browser?.close().catch(() => {});
  stop();
}
