// Records the milestone 7 end-to-end demo: one ticket the copilot resolves on its own, and one
// it resolves after a person approves, both watched through the console.
//
//   node demo/record.js
//
// Needs the whole stack running (API, worker, simulated systems, OPA, models, Mailpit, the
// console) and the demo staff from `copilot seed-staff`, on a freshly seeded database (the
// script sends the two worked-example tickets itself). Environment:
//   CONSOLE_URL   the console (default http://localhost:5173)
//   API_URL       the API (default http://localhost:8000)
//   DEMO_PASSWORD the seed-staff password (required)
//   OUT_DIR       where the video goes (default demo/out)
// Needs Playwright with Chromium: `npm i -D playwright && npx playwright install chromium`.

const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');

const CONSOLE = process.env.CONSOLE_URL || 'http://localhost:5173';
const API = process.env.API_URL || 'http://localhost:8000';
const PASSWORD = process.env.DEMO_PASSWORD;
const OUT = process.env.OUT_DIR || path.join(__dirname, 'out');
if (!PASSWORD) throw new Error('set DEMO_PASSWORD to the seed-staff password');

const MAYA = { email: 'maya.okafor@northwind.example', subject: 'Charged twice, no access',
  message: 'I was charged twice this month and my team cannot access the dashboard' };
const LIAM = { email: 'liam.novak@globex.example', subject: 'Charged twice',
  message: 'I was charged twice this month, please refund the duplicate payment' };

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function token(email) {
  const r = await fetch(`${API}/v1/auth/token`, { method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ email, password: PASSWORD }) });
  if (!r.ok) throw new Error(`sign-in failed for ${email}: ${r.status}`);
  return (await r.json()).access_token;
}

async function send(ticket) {
  const r = await fetch(`${API}/v1/intake/web-form`, { method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify(ticket) });
  if (!r.ok) throw new Error(`intake failed: ${r.status} ${await r.text()}`);
  const body = await r.json();
  return body.ref || body.ticket_ref || `T-${String(body.ticket_id).padStart(6, '0')}`;
}

async function waitForStatus(ref, auth, wanted, seconds = 120) {
  for (let i = 0; i < seconds; i++) {
    const r = await fetch(`${API}/v1/tickets/${ref}`, { headers: { authorization: `Bearer ${auth}` } });
    if (r.ok) {
      const t = await r.json();
      const status = t.status || (t.ticket && t.ticket.status);
      if (wanted.includes(status)) return status;
    }
    await sleep(1000);
  }
  throw new Error(`${ref} did not reach ${wanted.join(' or ')}`);
}

// A caption bar at the bottom of the page, kept across hash navigations.
async function caption(page, text) {
  await page.evaluate((t) => {
    let el = document.getElementById('demo-caption');
    if (!el) {
      el = document.createElement('div');
      el.id = 'demo-caption';
      Object.assign(el.style, { position: 'fixed', left: '50%', bottom: '24px', transform: 'translateX(-50%)',
        maxWidth: '80%', padding: '12px 20px', borderRadius: '10px', background: 'rgba(17,24,39,0.92)',
        color: '#fff', font: '500 17px/1.4 system-ui, sans-serif', zIndex: 99999,
        boxShadow: '0 6px 24px rgba(0,0,0,0.25)', textAlign: 'center' });
      document.body.appendChild(el);
    }
    el.textContent = t;
  }, text);
}

async function signIn(page, email) {
  await page.evaluate(() => { localStorage.clear(); sessionStorage.clear(); });
  await page.goto(`${CONSOLE}/`);
  await page.reload();
  await page.fill('input[type=email]', email);
  await page.fill('input[type=password]', PASSWORD);
  await page.click('button[type=submit]');
  await page.waitForSelector('text=Live queue');
}

async function scrollThrough(page, ms = 9000) {
  const steps = 18;
  const height = await page.evaluate(() => document.body.scrollHeight - innerHeight);
  for (let i = 1; i <= steps; i++) {
    await page.evaluate((y) => window.scrollTo({ top: y, behavior: 'smooth' }), (height * i) / steps);
    await sleep(ms / steps);
  }
  await page.evaluate(() => window.scrollTo({ top: 0 }));
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 },
    recordVideo: { dir: OUT, size: { width: 1280, height: 800 } } });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const agentToken = await token('max.manager@copilot.example');

  await page.goto(`${CONSOLE}/`);
  await signIn(page, 'max.manager@copilot.example');
  await page.goto(`${CONSOLE}/#/queue`);
  await caption(page, 'Support Ops Copilot — two tickets, end to end. Signed in as a support manager.');
  await sleep(3500);

  // 1. Auto-resolved ---------------------------------------------------------------------------
  await caption(page, '1 · Maya (Business) writes in: charged twice this month, and her team is locked out.');
  const maya = await send(MAYA);
  await sleep(2500);
  await caption(page, 'The worker triages it into two issues, checks billing and access, retrieves policy, asks OPA…');
  await waitForStatus(maya, agentToken, ['resolved']);
  await sleep(1500);
  await caption(page, 'Resolved with no person involved: both actions were within policy.');
  await sleep(3000);
  await page.goto(`${CONSOLE}/#/tickets/${maya}`);
  await page.waitForSelector('text=Audit timeline');
  await caption(page, `${maya}: the cited reply, the refund and the restored workspace, and every step in the audit trail.`);
  await sleep(2500);
  await scrollThrough(page, 12000);

  // 2. Approved ---------------------------------------------------------------------------------
  await page.goto(`${CONSOLE}/#/queue`);
  await caption(page, '2 · Liam (Enterprise) sends the same complaint.');
  const liam = await send(LIAM);
  await waitForStatus(liam, agentToken, ['awaiting_approval']);
  await sleep(1500);
  await caption(page, 'Policy says an Enterprise refund needs a billing approver, so the run pauses and waits.');
  await sleep(3500);
  await page.goto(`${CONSOLE}/#/tickets/${liam}`);
  await page.waitForSelector('text=Audit timeline');
  await sleep(4000);

  await signIn(page, 'bianca.billing@copilot.example');
  await page.goto(`${CONSOLE}/#/approvals`);
  await caption(page, 'Bianca, a billing approver, sees the proposal with its evidence and the policy reasons.');
  const approve = page.getByRole('button', { name: 'Approve', exact: true });
  await approve.first().waitFor();
  await sleep(5000);
  await caption(page, 'She approves. The paused run resumes from its checkpoint: the refund is made, the reply sent.');
  await approve.first().click();
  await waitForStatus(liam, await token('bianca.billing@copilot.example'), ['resolved']);
  await sleep(2000);
  await page.goto(`${CONSOLE}/#/tickets/${liam}`);
  await page.waitForSelector('text=Audit timeline');
  await caption(page, `${liam}: resolved after approval. The audit trail records who approved, and when.`);
  await sleep(2500);
  await scrollThrough(page, 12000);
  await caption(page, 'One ticket automated, one with a person in the loop.');
  await sleep(3000);

  const video = page.video();
  await context.close();
  await browser.close();
  const file = path.join(OUT, 'milestone-7-demo.webm');
  fs.renameSync(await video.path(), file);
  console.log(JSON.stringify({ video: file, maya, liam, errors }, null, 1));
})().catch((e) => { console.error(e); process.exit(1); });
