import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

let input = '';
process.stdin.setEncoding('utf8');
for await (const part of process.stdin) input += part;
const fixture = JSON.parse(input);
assert.match(fixture.origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const tempDirectory = await realpath(tmpdir());
const profile = await mkdtemp(join(tempDirectory, 'kb-identity-browser-'));
const chrome = spawn(process.env.KB_BROWSER_BINARY, [
  '--headless=new', '--disable-gpu', '--no-first-run', '--disable-background-networking',
  '--remote-debugging-pipe', `--user-data-dir=${profile}`, 'about:blank',
], { stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'], windowsHide: true });
const [, , , commands, replies] = chrome.stdio;

async function waitFor(check, description) {
  for (let retry = 0; retry < 100; ++retry) {
    const result = await check();
    if (result) return result;
    await delay(75);
  }
  throw new Error(`Browser did not reach ${description}`);
}

try {
  let sequence = 0;
  let sessionId;
  let remainder = '';
  const pending = new Map();
  replies.setEncoding('utf8');
  replies.on('data', (chunk) => {
    const messages = (remainder + chunk).split('\0');
    remainder = messages.pop();
    for (const message of messages) {
      const response = JSON.parse(message);
      const receiver = pending.get(response.id);
      if (!receiver) continue;
      pending.delete(response.id);
      if (response.error) receiver.reject(new Error(response.error.message));
      else receiver.resolve(response.result);
    }
  });
  const call = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++sequence;
    const timeout = setTimeout(() => { pending.delete(id); reject(new Error(`Timed out running ${method}`)); }, 5000);
    pending.set(id, { resolve: (value) => { clearTimeout(timeout); resolve(value); },
      reject: (error) => { clearTimeout(timeout); reject(error); } });
    commands.write(`${JSON.stringify({ id, method, params, sessionId })}\0`);
  });
  const targetId = await waitFor(async () => {
    const { targetInfos } = await call('Target.getTargets');
    return targetInfos.find(({ type }) => type === 'page')?.targetId;
  }, 'Chrome startup');
  ({ sessionId } = await call('Target.attachToTarget', { targetId, flatten: true }));
  const run = async (expression) => {
    const response = await call('Runtime.evaluate', { expression, returnByValue: true });
    if (response.exceptionDetails) throw new Error('Browser interaction failed');
    return response.result.value;
  };
  const shown = (id) => run(`document.getElementById(${JSON.stringify(id)})?.hidden === false`);
  const click = (selector) => run(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const fill = (selector, values) => run(`(() => {
    const form = document.querySelector(${JSON.stringify(selector)});
    for (const [name, value] of Object.entries(${JSON.stringify(values)})) form.elements[name].value = value;
  })()`);
  const viewport = (width, height) => call('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false });
  async function snapshot(name) {
    if (!process.env.KB_AUTH_SCREENSHOT_DIR) return;
    const { data } = await call('Page.captureScreenshot', { format: 'png' });
    await writeFile(join(process.env.KB_AUTH_SCREENSHOT_DIR, name), Buffer.from(data, 'base64'));
  }

  async function browserConsent(authorize, login, screenshot) {
    await call('Page.navigate', { url: fixture.origin + authorize });
    await waitFor(() => shown('guest'), 'WorkBuddy login form');
    assert.equal(await run('location.pathname'), '/kb/login');
    assert.match(await run('new URLSearchParams(location.search).get("workbuddyResume")'), /^[A-Za-z0-9_-]{43}$/);
    await fill('#sign-in', { loginName: login, password: fixture.password });
    await click('#sign-in button[type=submit]');
    await waitFor(() => run('document.forms[0]?.getAttribute("action") === "/oauth/continue"'),
      'WorkBuddy consent');
    assert.equal(await run('document.documentElement.scrollWidth === innerWidth'), true);
    if (screenshot) await snapshot(screenshot);
    await click('form[action="/oauth/continue"] button');
    const callback = await waitFor(() => run('location.pathname === "/fixture/callback" && location.href'), 'registered callback');
    const params = new URL(callback).searchParams;
    assert.match(params.get('code'), /^[A-Za-z0-9_-]{43}$/);
    assert.equal(params.get('state'), 'fixture-state');
    assert.equal(params.get('iss'), fixture.origin);
    return params.get('code');
  }

  async function workbuddyChecks() {
    const fixtureFlow = fixture.workbuddy;
    await viewport(390, 844);
    await browserConsent(fixtureFlow.authorize, 'browser-reader', 'scai-kb-workbuddy-consent-mobile.png');
    await call('Page.navigate', { url: fixtureFlow.citation });
    await waitFor(() => shown('citation'), 'authorized citation');
    assert.equal(await run('document.getElementById("citation-title").textContent'), '浏览器引用');
    assert.equal(await run('document.getElementById("citation-excerpt").textContent'), '引用固定版本');
    assert.equal(await shown('citation-download'), true);
    assert.equal(await run('document.documentElement.scrollWidth === innerWidth'), true);
    await snapshot('scai-kb-workbuddy-citation-mobile.png');
    const response = await fetch(fixture.origin + fixtureFlow.revoke.path, {
      method: fixtureFlow.revoke.method,
      headers: { 'Content-Type': 'application/json', Origin: fixture.origin, Cookie: `kb_session=${fixtureFlow.adminCookie}`,
        'If-Match': String(fixtureFlow.revoke.revision), 'X-CSRF-Token': fixtureFlow.adminCsrf, 'Idempotency-Key': crypto.randomUUID() },
      body: JSON.stringify(fixtureFlow.revoke.body),
    });
    assert.equal(response.status, 200, await response.text());
    await call('Page.reload', { ignoreCache: true });
    await waitFor(() => run('document.getElementById("notice")?.textContent.includes("追踪号")'), 'revoked citation');
    assert.equal(await shown('citation'), false);
    assert.equal(await run('document.getElementById("citation-excerpt").textContent'), '');
  }

  async function accountChecks() {
    async function openAccount() {
      await waitFor(() => shown('account-link'), 'signed-in knowledge workspace');
      await click('#account summary');
      await click('#account-link');
    }
    await viewport(390, 844);
    await call('Page.navigate', { url: `${fixture.origin}/kb/login` });
    await waitFor(() => shown('guest'), 'login form');
    assert.equal(await run('document.documentElement.scrollWidth === innerWidth'), true);
    await snapshot('scai-kb-local-login-mobile.png');
    await fill('#sign-in', { loginName: 'operator', password: fixture.password });
    await click('#sign-in button[type=submit]');
    await openAccount();
    await waitFor(() => shown('manage-users'), 'administrator profile');
    await viewport(1440, 900);
    await click('#manage-users');
    await waitFor(() => shown('admin-users'), 'account administration');
    await fill('#create-user', { loginName: 'browser-employee', displayName: '浏览器验收员工' });
    await click('#create-user button[type=submit]');
    await waitFor(() => run('document.getElementById("edit-heading").textContent.includes("浏览器验收员工")'), 'new employee');
    await snapshot('scai-kb-local-accounts-desktop.png');
    await fill('#edit-user', { reason: '本地夹具' });
    await click('#issue-token');
    await waitFor(() => shown('issued-credential'), 'activation credential');
    const token = await run('document.getElementById("issued-token").value');
    assert.match(token, /^[A-Za-z0-9_-]{43}$/);
    await click('#sign-out');
    await waitFor(() => shown('guest'), 'signed-out login page');
    await click('#show-enrollment');
    await fill('#enrollment', { token, newPassword: fixture.password });
    await click('#enrollment button[type=submit]');
    await waitFor(() => run('document.getElementById("notice").textContent.includes("密码已设置")'), 'activation result');
    await fill('#sign-in', { loginName: 'browser-employee', password: fixture.password });
    await click('#sign-in button[type=submit]');
    await openAccount();
    await waitFor(() => shown('profile'), 'employee session');
    assert.equal(await run('document.getElementById("profile-name").textContent'), '浏览器验收员工');
    assert.equal(await shown('manage-users'), false);
    await click('#sign-out');
    await waitFor(() => shown('guest'), 'employee logout');

    await fill('#sign-in', { loginName: 'operator', password: fixture.password });
    await click('#sign-in button[type=submit]');
    await openAccount();
    await waitFor(() => shown('manage-users'), 'administrator re-login');
    await click('#manage-users');
    await waitFor(() => run('Array.from(document.querySelectorAll("#user-rows button")).some(button => button.textContent.includes("browser-employee"))'),
      'employee account row');
    await run('Array.from(document.querySelectorAll("#user-rows button")).find(button => button.textContent.includes("browser-employee")).click()');
    await waitFor(() => shown('bind-source'), 'source binding form');
    await fill('#bind-source', { connectionId: fixture.source, externalUserKey: 'browser-identity', verificationRef: '本地核验依据' });
    await click('#bind-source button[type=submit]');
    await waitFor(() => run('document.getElementById("source-link-rows").textContent.includes("已核验")'), 'verified source binding');
    await snapshot('scai-kb-local-source-binding-desktop.png');
    await viewport(390, 844);
    const widths = await run('({ scrollWidth: document.documentElement.scrollWidth, clientWidth: document.documentElement.clientWidth })');
    assert.ok(widths.scrollWidth <= widths.clientWidth, JSON.stringify(widths));
    await run('document.getElementById("source-links").scrollIntoView()');
    await snapshot('scai-kb-local-source-binding-mobile.png');
    await click('#source-link-rows button');
    await waitFor(() => run('document.getElementById("source-link-rows").textContent.includes("已撤销")'), 'revoked source binding');

    await waitFor(() => shown('configure-spaces'), 'space configuration form');
    await run(`(() => {
      document.querySelector('[data-space-id="${fixture.spaces.A}"]').value = 'VIEWER';
      document.querySelector('[data-space-id="${fixture.spaces.GROUP}"]').value = 'EDITOR';
    })()`);
    await fill('#configure-spaces', { reason: '浏览器空间授权夹具' });
    await click('#configure-spaces button[type=submit]');
    await waitFor(() => run('document.getElementById("notice").textContent.includes("空间角色已保存")'), 'saved space roles');
    await viewport(1440, 900);
    await run('document.getElementById("space-role-config").scrollIntoView()');
    await snapshot('scai-kb-local-space-roles-desktop.png');

    await click('#open-module-config');
    await waitFor(() => shown('module-form'), 'module permissions editor');
    await run(`(() => {
      const select = document.getElementById('module-template');
      select.value = Array.from(select.options).find(option => option.textContent === '内容编辑').value;
      select.dispatchEvent(new Event('change'));
    })()`);
    assert.equal(await run('document.querySelector("#module-options input[value=publishing]").checked'), false);
    assert.equal(await run('document.querySelector("#module-options input[value=upload]").checked'), true);
    await fill('#module-form', { reason: '浏览器模板验收', templateName: '浏览器自定义模板' });
    await click('#create-module-template');
    await waitFor(() => noticeIncludes('权限模板已保存'), 'custom template saved');
    await click('#module-form button[type=submit]');
    await waitFor(() => noticeIncludes('员工模块权限已保存'), 'employee module assignment saved');
    await snapshot('scai-kb-module-permissions.png');

    await click('#sign-out');
    await waitFor(() => shown('guest'), 'administrator logout');
    await viewport(1440, 900);
    await fill('#sign-in', { loginName: 'browser-employee', password: fixture.password });
    await click('#sign-in button[type=submit]');
    await waitFor(() => shown('details'), 'initial authorized desktop detail');
    await waitFor(() => run('document.getElementById("list").textContent.includes("A 景区活动资料")'), 'authorized workspace list');
    assert.equal(await run('location.pathname'), '/kb/workspace');
    assert.deepEqual(await run('Array.from(document.querySelectorAll("#spaces button"), node => node.textContent)'), ['景区 A', '集团共享']);
    assert.equal(await shown('upload'), false);
    assert.equal(await run('document.querySelector(\'[data-view="trash"]\').hidden'), true);
    assert.equal(await run('document.getElementById("list-head").rows[0].cells[1].textContent'), '来源');
    assert.equal(await run('document.querySelector("#version-actions button")?.textContent'), '预览');
    await snapshot('scai-kb-prototype-workspace-desktop.png');
    await click('#list .favorite');
    await click('[data-view="starred"]');
    await waitFor(() => run('document.getElementById("list").textContent.includes("夜场运营手册")'), 'favorite resolves through current item access');
    await call('Page.reload');
    await waitFor(() => shown('workspace'), 'reloaded workspace');
    await click('[data-view="starred"]');
    await waitFor(() => run('document.querySelector(\'#list .favorite[aria-pressed="true"]\') !== null'), 'favorite persists for this account and browser');
    await click('#list .favorite');
    await waitFor(() => run('document.getElementById("empty").textContent.includes("暂无可访问的收藏")'), 'favorite removed');
    await click('[data-view="directory"]');
    await waitFor(() => shown('list-container'), 'return from favorites to the directory');
    await viewport(390, 844);
    await waitFor(() => run('innerWidth === 390'), 'mobile viewport resize');
    await snapshot('scai-kb-prototype-workspace-mobile.png');
    const workspaceWidth = await run(`({scroll: document.documentElement.scrollWidth, client: document.documentElement.clientWidth,
      overflowing: [...document.querySelectorAll('body *')].filter(node => node.getBoundingClientRect().right > innerWidth).map(node => node.id || node.className).slice(0, 12)})`);
    assert.ok(workspaceWidth.scroll <= workspaceWidth.client, JSON.stringify(workspaceWidth));
    const workspaceLinks = await run('Array.from(document.querySelectorAll("#tabs > :not([hidden])"), node => node.textContent.trim())');
    assert.deepEqual(workspaceLinks, ['全部资料', '个人资料', '我的收藏']);
    await click('#personal-files');
    await waitFor(() => shown('upload'), 'personal directory upload');
    assert.equal(await run('document.getElementById("heading").textContent'), '个人资料');
    assert.equal(await run('document.getElementById("personal-files").getAttribute("aria-current")'), 'true');
    await openAccount();
    await waitFor(() => shown('my-spaces'), 'employee space list');
    assert.equal(await run('location.pathname'), '/kb/account');
    const labels = await run('Array.from(document.querySelectorAll("#profile-space-rows button span"), node => node.textContent)');
    assert.deepEqual(labels, ['景区 A', '集团共享']);
    await run('document.querySelector("#profile-space-rows button").click()');
    await waitFor(() => run('document.getElementById("directory-rows").textContent.includes("A 景区活动资料")'), 'authorized catalogue');
    await viewport(390, 844);
    const profileWidth = await run('({ scrollWidth: document.documentElement.scrollWidth, clientWidth: document.documentElement.clientWidth })');
    assert.ok(profileWidth.scrollWidth <= profileWidth.clientWidth, JSON.stringify(profileWidth));
    await snapshot('scai-kb-local-space-profile-mobile.png');
  }

  const navigate = (path) => {
    const target = new URL(path, fixture.origin);
    assert.equal(target.origin, fixture.origin);
    return call('Page.navigate', { url: target.href });
  };
  const noticeIncludes = (message) => run(`document.getElementById('notice')?.textContent.includes(${JSON.stringify(message)})`);
  const editor = (title) => run(`document.getElementById('editor')?.open &&
    document.getElementById('editor-title')?.textContent === ${JSON.stringify(title)}`);
  const tableHas = (value) => run(`Array.from(document.querySelectorAll('#list tr')).some(row =>
    row.textContent.includes(${JSON.stringify(value)}))`);

  async function moduleCitationChecks() {
    await navigate('/kb/login');
    await waitFor(() => shown('guest'), 'module citation login');
    await fill('#sign-in', { loginName: 'module-citation', password: fixture.password });
    await click('#sign-in button[type=submit]');
    await waitFor(() => shown('workspace'), 'signed in before opening the assigned module link');
    await navigate(fixture.moduleCitation.preview);
    await waitFor(async () => await shown('citation') && await shown('citation-asset'), 'preview module can open original preview without browse');
    assert.equal(await shown('citation-download'), false);
    await navigate(fixture.moduleCitation.download);
    await waitFor(() => shown('citation-download'), 'download module can open the download link without browse');
    assert.equal(await shown('citation-preview'), false);
  }

  async function chooseFile(name, content) {
    await run(`(() => {
      const selection = new DataTransfer();
      selection.items.add(new File([${JSON.stringify(content)}], ${JSON.stringify(name)}, { type: 'text/plain' }));
      document.querySelector('#editor input[type=file]').files = selection.files;
    })()`);
    await click('#confirm');
    await waitFor(() => run('document.getElementById("transfer-status")?.textContent.includes("版本已入库")'), 'verified upload');
  }

  async function personalFilesChecks() {
    await viewport(1440, 900);
    await navigate('/kb/workspace?view=personal');
    await waitFor(() => shown('login'), 'personal directory requires sign-in');
    await click('#login');
    await waitFor(() => shown('guest'), 'login form');
    await fill('#sign-in', { loginName: 'personal-owner', password: fixture.password });
    await click('#sign-in button[type=submit]');
    await waitFor(() => shown('create-folder'), 'personal folder creation');
    assert.equal(await run('document.getElementById("heading").textContent'), '个人资料');
    assert.equal(await run('document.querySelectorAll("#spaces button").length'), 0);
    await click('#create-folder');
    await waitFor(() => editor('新建文件夹'), 'folder editor');
    await fill('#editor-form', { title: '私有目录' });
    await click('#confirm');
    await waitFor(() => tableHas('私有目录'), 'created personal folder');
    await click('#list .link-button');
    await waitFor(() => run('document.getElementById("heading").textContent === "私有目录"'), 'open personal folder');
    await click('#upload');
    await waitFor(() => editor('上传文件'), 'personal upload editor');
    await chooseFile('personal-check.txt', fixture.personalFiles.body);
    await waitFor(() => tableHas('personal-check.txt'), 'personal file appears in directory');
    await click('#list .link-button');
    await waitFor(() => shown('details'), 'personal file version details');
    await click('#version-actions button');
    await waitFor(() => run(`document.getElementById('preview-body').textContent.includes(${JSON.stringify(fixture.personalFiles.body)})`), 'personal file preview');
    await snapshot('scai-kb-personal-preview.png');
  }

  async function lifecycle(label, state, rowText) {
    await run(`(() => {
      const row = Array.from(document.querySelectorAll('#list tr')).find(entry => entry.textContent.includes(${JSON.stringify(rowText)}));
      Array.from(row.querySelectorAll('button')).find(button => button.textContent === ${JSON.stringify(label)}).click();
    })()`);
    await waitFor(() => editor(label), label + ' dialog');
    await fill('#editor-form', { reason: 'WorkBuddy 浏览器验收' });
    await click('#confirm');
    await waitFor(() => noticeIncludes('当前状态为' + state), state);
  }

  async function actionChecks() {
    const actions = fixture.actions;
    await viewport(1440, 900);
    await navigate(actions.upload);
    await waitFor(() => shown('login'), 'sign-in from plugin link');
    assert.equal(await run('document.getElementById("login").getAttribute("href")'), '/kb/login');
    await click('#login');
    await waitFor(() => shown('guest'), 'local account form');
    await fill('#sign-in', { loginName: 'workspace-manager', password: fixture.password });
    await click('#sign-in button[type=submit]');
    await waitFor(() => editor('上传文件'), 'folder upload action');
    assert.equal(await run('document.getElementById("heading").textContent'), '试点上传目录');
    await snapshot('scai-kb-workbuddy-upload-desktop.png');
    await chooseFile('workbuddy.txt', actions.bytes[0]);

    await navigate(actions.append);
    await waitFor(() => editor('上传新版本'), 'append action');
    await chooseFile('workbuddy-v2.txt', actions.bytes[1]);
    await navigate(actions.append);
    await waitFor(() => noticeIncludes('VERSION_CONFLICT'), 'stale append link');
    assert.equal(await run('document.getElementById("editor").open'), false);

    await navigate(actions.manage);
    await waitFor(() => tableHas('workbuddy.txt'), 'authorized management list');
    assert.equal(await run('document.getElementById("heading").textContent'), '资料管理');
    await snapshot('scai-kb-workbuddy-manage-desktop.png');
    await lifecycle('下架', '已下架', 'workbuddy.txt');
    await click('[data-view="trash"]');
    await waitFor(() => tableHas('已下架'), 'trash view shows the removed item');
    assert.equal(await tableHas('已上架'), false);
    await lifecycle('恢复', '已上架', '已下架');
    await click('[data-view="audit"]');
    await waitFor(() => tableHas('ITEM_RESTORE'), 'space audit');
    assert.equal(await tableHas('ITEM_TRASH'), true);

    const response = await fetch(fixture.origin + actions.revoke.path, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json', Origin: fixture.origin, Cookie: `kb_session=${actions.adminCookie}`,
        'If-Match': String(actions.revoke.revision), 'X-CSRF-Token': actions.adminCsrf, 'Idempotency-Key': crypto.randomUUID() },
      body: JSON.stringify(actions.revoke.body),
    });
    assert.equal(response.status, 200, await response.text());
    await viewport(390, 844);
    await navigate(actions.manage);
    await waitFor(() => noticeIncludes('没有该空间的管理权限'), 'stale management link');
    assert.equal(await shown('admin-tabs'), false);
    assert.equal(await shown('tabs'), true);
    await navigate(actions.upload);
    await waitFor(() => noticeIncludes('没有该位置的上传权限'), 'stale folder upload link');
    assert.equal(await run('document.getElementById("editor").open'), false);
    assert.equal(await run('document.getElementById("upload").hidden'), true);
    await snapshot('scai-kb-workbuddy-denied-mobile.png');
    const width = await run('({scroll: document.documentElement.scrollWidth, visible: document.documentElement.clientWidth})');
    assert.ok(width.scroll <= width.visible, JSON.stringify(width));
  }

  async function dualParkChecks() {
    const { a, b, group, authorize, client, changes, upload } = fixture.dualPark;
    const query = '夜场联验';
    const traces = {};
    const http = (path, options) => fetch(new URL(path, fixture.origin), { ...options, redirect: 'error' });
    const browserHeaders = (cookie) => ({ Cookie: `kb_session=${cookie}` });
    const agentHeaders = (token) => ({ Authorization: `Bearer ${token}` });
    const trace = (response) => {
      const id = response.headers.get('X-Trace-Id');
      assert.match(id, /^[a-f0-9]{32}$/);
      return id;
    };
    const oauth = (fields) => http('/oauth/token', {
      method: 'POST', body: new URLSearchParams({ client_id: client.id, client_secret: client.secret, ...fields }),
    });
    const rpc = (bearer, name, args) => http('/mcp', {
      method: 'POST', headers: { ...agentHeaders(bearer), 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name, arguments: args } }),
    });
    async function tool(bearer, name, args, error = null) {
      const response = await rpc(bearer, name, args);
      assert.equal(response.status, 200, name);
      const { result } = await response.json();
      assert.equal(result.isError, error !== null, name);
      const data = result.structuredContent;
      assert.equal(data.traceId, trace(response));
      if (error !== null) {
        assert.equal(data.code, error);
        for (const field of ['url', 'title', 'text', 'snippet']) assert.equal(Object.hasOwn(data, field), false);
      }
      return data;
    }
    async function signIn(actor) {
      const code = await browserConsent(authorize, actor.login);
      const exchanged = await oauth({ grant_type: 'authorization_code', code, code_verifier: client.verifier, redirect_uri: client.redirect });
      assert.equal(exchanged.status, 200);
      const grant = await exchanged.json();
      const { cookies } = await call('Network.getCookies', { urls: [fixture.origin] });
      const cookie = cookies.find(({ name }) => name === 'kb_session')?.value;
      assert.match(cookie, /^[A-Za-z0-9_-]{43}$/);
      const who = await http('/oauth/userinfo', { headers: agentHeaders(grant.access_token) });
      assert.equal(who.status, 200);
      assert.equal((await who.json()).sub, actor.user);
      const me = await http('/api/v1/me', { headers: browserHeaders(cookie) });
      assert.equal(me.status, 200);
      assert.equal((await me.json()).data.userId, actor.user);
      return { cookie, access: grant.access_token, refresh: grant.refresh_token };
    }
    async function hits(access, expected) {
      const list = (await tool(access, 'search_knowledge', { query })).items;
      assert.deepEqual(list.map((item) => item.itemId).sort(), [...expected].sort());
      return list;
    }
    const address = (actor) => ({ item_id: actor.item, version_id: actor.version });
    async function openCitation(url, actor) {
      assert.equal(new URL(url).origin, fixture.origin);
      assert.equal(new URL(url).searchParams.get('versionId'), actor.version);
      await navigate(url);
      await waitFor(() => shown('citation'), actor.title + ' citation');
      assert.equal(await run('document.getElementById("citation-title")?.textContent'), actor.title);
      assert.equal(await run('document.getElementById("citation-excerpt")?.textContent'), actor.text);
    }
    async function range(actor, cookie, expected, previous = null) {
      const headers = { ...browserHeaders(cookie), Range: previous ? 'bytes=6-' : 'bytes=0-5' };
      if (previous) headers['If-Range'] = previous;
      const response = await http(actor.download, { headers });
      assert.equal(response.status, expected, 'old Range request');
      if (expected === 206) {
        assert.deepEqual(Buffer.from(await response.arrayBuffer()), Buffer.from(actor.text).subarray(0, 6));
        assert.match(response.headers.get('ETag'), /^"[a-f0-9]{64}"$/);
        return response.headers.get('ETag');
      }
      assert.equal(response.headers.get('Content-Range'), null);
      assert.equal(response.headers.get('ETag'), null);
      assert.equal((await response.json()).traceId, trace(response));
      return trace(response);
    }
    async function change(spec) {
      const response = await http(spec.path, {
        method: spec.method, body: JSON.stringify(spec.body), headers: {
          ...browserHeaders(spec.cookie), 'Content-Type': 'application/json', Origin: fixture.origin,
          'If-Match': String(spec.revision), 'X-CSRF-Token': spec.csrf, 'Idempotency-Key': crypto.randomUUID(),
        },
      });
      assert.equal(response.status, 200, spec.path);
      return (await response.json()).traceId;
    }

    await viewport(1440, 900);
    const sessionA = await signIn(a);
    const listA = await hits(sessionA.access, [a.item, group]);
    const oldA = listA.find(({ itemId }) => itemId === a.item).citation.url;
    await tool(sessionA.access, 'get_knowledge_excerpt', address(b), 'RESOURCE_NOT_FOUND');
    await tool(sessionA.access, 'open_knowledge_page', { space_id: b.space, action: 'manage' }, 'RESOURCE_NOT_FOUND');
    await tool(sessionA.access, 'open_knowledge_page', { ...address(a), action: 'upload' }, 'ACTION_FORBIDDEN');
    await openCitation(oldA, a);
    const etagA = await range(a, sessionA.cookie, 206);
    const oldUpload = (await tool(sessionA.access, 'open_knowledge_page', { space_id: a.space, action: 'upload' })).url;
    await navigate(oldUpload);
    await waitFor(() => editor('上传文件'), 'A parks upload');
    await chooseFile(upload.name, upload.text);

    // Both Web sessions stay active in PostgreSQL. Clear Chrome cookies before logging in as B.
    await call('Network.clearBrowserCookies');
    const sessionB = await signIn(b);
    const listB = await hits(sessionB.access, [b.item, group]);
    const oldB = listB.find(({ itemId }) => itemId === b.item).citation.url;
    await tool(sessionB.access, 'get_knowledge_excerpt', address(a), 'RESOURCE_NOT_FOUND');
    await navigate(oldUpload);
    await waitFor(() => noticeIncludes('该空间已不可访问'), "B reusing A's upload link");
    assert.equal(await run('document.getElementById("editor").open'), false);
    await openCitation(oldB, b);
    const etagB = await range(b, sessionB.cookie, 206);
    const oldManage = (await tool(sessionB.access, 'open_knowledge_page', { space_id: b.space, action: 'manage' })).url;
    await navigate(oldManage);
    await waitFor(() => tableHas(b.title), 'B management list');
    await lifecycle('下架', '已下架', b.title);
    const afterTrash = await tool(sessionB.access, 'get_knowledge_excerpt', address(b), 'RESOURCE_NOT_FOUND');
    traces.trashedCitation = afterTrash.traceId;
    await lifecycle('恢复', '已上架', '已下架');
    await click('[data-view="audit"]');
    await waitFor(async () => (await tableHas('ITEM_RESTORE')) && (await tableHas('ITEM_TRASH')), 'B space audit');
    await openCitation(oldB, b);

    traces.aclRevoke = await change(changes.source);
    await hits(sessionA.access, [group]);
    const lostExcerpt = await tool(sessionA.access, 'get_knowledge_excerpt', address(a), 'RESOURCE_NOT_FOUND');
    traces.oldAgentExcerpt = lostExcerpt.traceId;
    traces.oldSourceRange = await range(a, sessionA.cookie, 404, etagA);
    assert.equal((await http('/oauth/userinfo', { headers: agentHeaders(sessionA.access) })).status, 200);
    await hits(sessionB.access, [b.item, group]);
    traces.roleRevoke = await change(changes.aRole);
    await tool(sessionA.access, 'open_knowledge_page', { space_id: a.space, action: 'upload' }, 'ACTION_FORBIDDEN');
    await call('Network.setCookie', { name: 'kb_session', value: sessionA.cookie, httpOnly: true, url: fixture.origin });
    await navigate(oldA);
    await waitFor(() => noticeIncludes('追踪号'), "A's old browser citation denied");
    assert.equal(await shown('citation'), false);
    await navigate(oldUpload);
    await waitFor(() => noticeIncludes('没有该位置的上传权限'), "A's old upload denied");
    assert.equal(await run('document.getElementById("editor").open'), false);

    traces.disabled = await change(changes.bDisable);
    const oldToken = await rpc(sessionB.access, 'search_knowledge', { query });
    assert.equal(oldToken.status, 401);
    assert.equal((await oldToken.json()).error, 'invalid_token');
    traces.oldAccessToken = trace(oldToken);
    const refresh = await oauth({ grant_type: 'refresh_token', refresh_token: sessionB.refresh });
    assert.equal(refresh.status, 400);
    assert.equal((await refresh.json()).error, 'invalid_grant');
    traces.oldRefresh = trace(refresh);
    traces.oldDisabledRange = await range(b, sessionB.cookie, 401, etagB);
    assert.equal((await http(b.audit, { headers: browserHeaders(sessionB.cookie) })).status, 401);
    await call('Network.setCookie', { name: 'kb_session', value: sessionB.cookie, httpOnly: true, url: fixture.origin });
    await navigate(oldB);
    await waitFor(() => shown('guest'), "B's old citation requires login");
    assert.equal(await shown('citation'), false);
    await navigate(oldManage);
    await waitFor(() => shown('login'), "B's old management link requires login");
    assert.equal(await shown('workspace'), false);
    await hits(sessionA.access, [group]);
    process.stdout.write(JSON.stringify(traces));
  }

  async function replayRolloutCitations() {
    for (const { cookie, url, state, text } of fixture.rolloutCitations) {
      await call('Network.setCookie', { name: 'kb_session', value: cookie, httpOnly: true, url: fixture.origin });
      await navigate(url);
      if (state === 'allowed') {
        await waitFor(() => shown('citation'), 'allowed rollout citation');
        assert.equal(await run('document.getElementById("citation-excerpt").textContent'), text);
      } else {
        const verify = state === 'login' ? () => shown('guest') : () => noticeIncludes('追踪号');
        await waitFor(verify, state === 'login' ? 'login after account disable' : 'revoked rollout citation');
        assert.equal(await shown('citation'), false);
        assert.equal(await run('document.getElementById("citation-excerpt").textContent'), '');
      }
    }
  }

  async function ingestChecks() {
    const settings = fixture.ingest;
    const scopeTime = (value) => {
      const date = new Date(value);
      return run(`(() => { const d = new Date(${date.getTime()}); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0,23); })()`);
    };
    const byLabel = (selector, label) => run(`(() => {
      const button = [...document.querySelectorAll(${JSON.stringify(selector + ' button')})].find(b => b.textContent.trim() === ${JSON.stringify(label)});
      if (button) button.click();
      return Boolean(button);
    })()`);
    const clickLabel = (selector, label) => waitFor(() => byLabel(selector, label), label);
    const loginPage = () => run(`location.pathname === '/kb/login' && document.getElementById('guest')?.hidden === false`);
    async function signIn(login) {
      if (!await loginPage()) await navigate('/kb/login');
      await waitFor(loginPage, `${login} login`);
      await fill('#sign-in', { loginName: login, password: fixture.password });
      await click('#sign-in button[type=submit]');
      await waitFor(() => run(`location.pathname === '/kb/workspace' && document.getElementById('workspace')?.hidden === false
        && document.getElementById('username')?.textContent === ${JSON.stringify(login === 'operator' ? 'Fixture administrator' : login)}`), `${login} workspace`);
    }
    async function signOut(selector) {
      await click(selector);
      await waitFor(loginPage, 'completed sign-out');
    }
    async function openOperations() {
      await navigate('/kb/workspace?view=jobs');
      await waitFor(() => shown('source-settings'), 'capture operations workspace');
      await click('#source-settings');
      await waitFor(() => shown('source-details'), 'sources and scopes');
    }
    async function api(path, method = 'GET', body = null, revisions = {}) {
      const expression = `(async () => {
        const path=${JSON.stringify(path)}, method=${JSON.stringify(method)}, body=${JSON.stringify(body)};
        const headers={};
        if (method !== 'GET') {
          const session=await (await fetch('/api/v1/session')).json();
          Object.assign(headers, {'Content-Type':'application/json', 'X-CSRF-Token':session.data.csrfToken, 'Idempotency-Key':crypto.randomUUID()}, ${JSON.stringify(revisions)});
        }
        const result=await fetch(path,{method,headers,body:body === null ? undefined : JSON.stringify(body)});
        return [result.status, await result.json()];
      })()`;
      const result = await call('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
      assert.equal(result.exceptionDetails, undefined, `browser could not request ${path}`);
      return result.result.value;
    }
    await signIn('operator');
    await openOperations();
    await clickLabel('#source-actions', '新建连接');
    await waitFor(() => editor('新建来源连接'), 'new connection form');
    await fill('#editor-form', { provider: 'DINGTALK', providerTenantKey: 'browser-ingest', credentialRef: 'env:KB_DWS_FIXTURE' });
    await click('#confirm');
    await waitFor(() => noticeIncludes('来源连接已保存'), 'connection created');

    async function registerScope(kind, id) {
      await clickLabel('#source-connections', '登记范围');
      await waitFor(() => editor('登记采集范围'), 'scope form');
      await fill('#editor-form', { spaceId: settings.space, selectorKind: kind, ids: id,
        from: await scopeTime(settings.from), to: await scopeTime(settings.to), authorizationRef: 'browser-approved scope' });
      await click('#confirm');
      await waitFor(() => noticeIncludes('采集范围已保存'), 'scope saved');
    }
    await registerScope('CONVERSATION', settings.selector);
    await clickLabel('#source-connections', '发起采集');
    await waitFor(() => editor('发起采集'), 'backfill form');
    await click('#confirm');
    await waitFor(() => noticeIncludes('采集任务已排队'), 'queued run');
    await waitFor(async () => (await api('/api/v1/admin/runs'))[1].data.items[0].state === 'COMPLETED', 'worker archive');
    await clickLabel('#job-actions', '刷新状态');
    await waitFor(() => run('document.getElementById("job-summary").textContent.includes("已归档 2/2")'), 'capture result');
    assert.equal(await run('document.getElementById("job-items").textContent.includes("审核来源授权")'), false);

    const [, currentSources] = await api('/api/v1/admin/sources?includeConfiguration=true');
    const configuredSource = currentSources.data.items[0];
    const [chatScope] = configuredSource.scopes;
    const retryWindow = { kind: 'INCREMENTAL', from: settings.replayFrom, to: settings.replayTo };
    const [accepted, original] = await api(`/api/v1/admin/scopes/${chatScope.id}/runs`, 'POST', retryWindow,
      { 'If-Match': String(chatScope.revision), 'X-Source-Connection-Revision': String(configuredSource.revision) });
    assert.equal(accepted, 202);
    await waitFor(async () => (await api(`/api/v1/admin/runs/${original.data.runId}`))[1].data.state === 'FAILED', 'failed incremental run');
    await navigate('/kb/workspace?view=jobs');
    await clickLabel('#list', '增量采集');
    await clickLabel('#job-summary', '补跑增量窗口');
    await waitFor(() => editor('补跑增量窗口'), 'exact-window replay form');
    await click('#confirm');
    await waitFor(() => noticeIncludes('采集任务已排队'), 'replay queued');
    const [, replayList] = await api('/api/v1/admin/runs');
    const replay = replayList.data.items.find(({ kind, id }) => kind === 'INCREMENTAL' && id !== original.data.runId);
    assert.equal(replay.windowStart, settings.replayFrom);
    assert.equal(replay.windowEnd, settings.replayTo);

    await click('#source-settings');
    await waitFor(() => shown('source-details'), 'sources after collection');
    await registerScope('DOCUMENT_FOLDER', 'browser-folder');
    const [, list] = await api('/api/v1/admin/sources');
    const source = list.data.items[0];
    const [linked] = await api(`/api/v1/admin/sources/${source.id}/user-links`, 'PUT', {
      provider: 'DINGTALK', providerTenantKey: 'browser-ingest', userId: settings.readerId,
      state: 'VERIFIED', externalUserKey: 'approved-reader', verificationRef: 'browser-approved source identity',
    });
    assert.equal(linked, 200);
    await signOut('#logout');
    await signIn('ingest-manager');
    await openOperations();
    assert.equal(await run('document.getElementById("source-actions").textContent.includes("新建连接")'), false);
    const [, beforeImport] = await api('/api/v1/admin/runs');
    const collectedRun = beforeImport.data.items.find(({ kind }) => kind === 'BACKFILL');
    const [, collectedEntries] = await api(`/api/v1/admin/runs/${collectedRun.id}/items`);
    const collected = collectedEntries.data.items.find(({ kind }) => kind === 'CHAT_ATTACHMENT');
    await click('#close-sources');
    await clickLabel('#list', '历史回补');
    await waitFor(() => run(`(() => {
      const row=[...document.querySelectorAll('#job-items tr')].find(entry => entry.cells[0].textContent === '聊天附件');
      const review=row?.querySelector('button');
      if (review) review.click();
      return Boolean(review);
    })()`), 'collected attachment review action');
    await waitFor(() => editor('审核来源授权'), 'backfill review form');
    await fill('#editor-form', { authorizationRef: 'browser permission check for backfill', externalUserKey: 'approved-reader', actions: 'VIEW PREVIEW DOWNLOAD' });
    await click('#confirm');
    await waitFor(() => noticeIncludes('来源授权已保存'), 'backfill version released');
    await click('#source-settings');
    await waitFor(() => shown('source-details'), 'sources before import');
    const folderScope = source.scopes.find(({ selector }) => selector.kind === 'DOCUMENT_FOLDER');
    assert.equal(await run(`(() => {
      const row=[...document.querySelectorAll('#source-connections .actions')].find(entry => entry.textContent.includes(${JSON.stringify(folderScope.id)}));
      const button=[...row.querySelectorAll('button')].find(entry => entry.textContent === '授权导入');
      button.click(); return true;
    })()`), true);
    await waitFor(() => editor('授权导入'), 'authorized import form');
    await fill('#editor-form', { kind: 'DOCUMENT', selectorId: 'browser-folder', sourceId: 'sample-file', sourceRevision: '1',
      sourceTime: await scopeTime(settings.observed), title: '获准的浏览器原件', authorizationRef: 'browser-approved export' });
    await run(`(() => {
      const selection = new DataTransfer();
      selection.items.add(new File(['browser-approved bytes'], 'approved.txt', { type: 'text/plain' }));
      document.querySelector('#editor input[type=file]').files = selection.files;
      const realFetch = window.fetch;
      window.fetch = async (path, options) => {
        const response = await realFetch(path, options);
        if (String(path).endsWith('/imports') && options?.method === 'POST' && response.ok) {
          window.fetch = realFetch;
          throw new TypeError('fixture dropped the import registration response');
        }
        return response;
      };
    })()`);
    await click('#confirm');
    await waitFor(() => shown('editor-error'), 'registration response loss stays in the import form');
    assert.equal(await editor('授权导入'), true);
    assert.equal(await run('document.querySelector("#editor input[type=file]").files[0].name'), 'approved.txt');
    await click('#confirm');
    await waitFor(() => run('document.getElementById("transfer-status")?.textContent.includes("版本已入库")'), 'verified upload');
    await waitFor(() => run('document.getElementById("job-summary").textContent.includes("已归档 1/1")'), 'file archive status');
    await clickLabel('#job-items', '审核来源授权');
    await waitFor(() => editor('审核来源授权'), 'review form');
    await fill('#editor-form', { authorizationRef: 'browser permission check', externalUserKey: 'approved-reader', actions: 'VIEW PREVIEW DOWNLOAD AGENT_READ' });
    await click('#confirm');
    await waitFor(() => noticeIncludes('来源授权已保存'), 'version released');
    const [, runs] = await api('/api/v1/admin/runs');
    const imports = runs.data.items.filter(({ kind }) => kind === 'IMPORT');
    assert.equal(imports.length, 1, 'a response loss may not create a duplicate import');
    const [importRun] = imports;
    const [, entries] = await api(`/api/v1/admin/runs/${importRun.id}/items`);
    const { itemId, versionId } = entries.data.items[0];
    const citation = `/kb/items/${itemId}?versionId=${versionId}`;
    await signOut('#logout');
    await signIn('ingest-outsider');
    await navigate(citation);
    await waitFor(() => noticeIncludes('追踪号'), 'unapproved employee denied');
    await signOut('#sign-out');
    await signIn('ingest-reader');
    await navigate(`/kb/items/${collected.itemId}?versionId=${collected.versionId}`);
    await waitFor(() => run(`location.pathname === '/kb/items/${collected.itemId}' && document.getElementById('citation-download')?.hidden === false`), 'approved reader can download collected attachment');
    await navigate(citation);
    await waitFor(() => run(`location.pathname === '/kb/items/${itemId}' && document.getElementById('citation-download')?.hidden === false`), 'approved reader can download');
    await signOut('#sign-out');
    await signIn('ingest-manager');
    await navigate('/kb/workspace?view=jobs');
    await clickLabel('#list', '授权导入');
    await clickLabel('#job-items', '审核来源授权');
    await fill('#editor-form', { authorizationRef: 'browser revocation check' });
    await clickLabel('#editor-fields', '收回全部授权');
    await click('#confirm');
    await waitFor(() => noticeIncludes('来源授权已保存'), 'version authorization withdrawn');
    await signOut('#logout');
    await signIn('ingest-reader');
    await navigate(citation);
    await waitFor(() => noticeIncludes('追踪号'), 'old reference denied after revocation');
  }

  if (fixture.moduleCitation) await moduleCitationChecks();
  else if (fixture.personalFiles) await personalFilesChecks();
  else if (fixture.ingest) await ingestChecks();
  else if (fixture.rolloutCitations) await replayRolloutCitations();
  else if (fixture.dualPark) await dualParkChecks();
  else if (fixture.actions) await actionChecks();
  else if (fixture.workbuddy) await workbuddyChecks();
  else await accountChecks();
} finally {
  commands.destroy();
  if (chrome.exitCode === null && chrome.signalCode === null) {
    const exit = once(chrome, 'exit');
    chrome.kill();
    await exit;
  }
  const resolvedProfile = await realpath(profile);
  assert.equal(dirname(resolvedProfile), tempDirectory);
  assert.match(basename(resolvedProfile), /^kb-identity-browser-/);
  await rm(resolvedProfile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
}
