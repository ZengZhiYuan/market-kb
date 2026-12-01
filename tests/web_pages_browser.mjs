import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

process.stdin.setEncoding('utf8');
let fixtureText = '';
for await (const chunk of process.stdin) fixtureText += chunk;
const fixture = JSON.parse(fixtureText);
assert.match(fixture.origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const directory = await mkdtemp(join(tmpdir(), 'kb-browser-'));
const chrome = spawn(process.env.KB_BROWSER_BINARY, [
  '--headless=new', '--disable-gpu', '--no-first-run', '--disable-background-networking', '--no-default-browser-check',
  '--remote-debugging-port=0', `--user-data-dir=${directory}`, 'about:blank',
], { stdio: 'ignore', windowsHide: true });
let socket;

async function waitFor(check, description, attempts = 100) {
  for (let retry = 0; retry < attempts; ++retry) {
    const result = await check();
    if (result) return result;
    await delay(75);
  }
  throw new Error(`Browser failed to ${description}`);
}

async function connectDevTools(url) {
  const connection = new WebSocket(url);
  await once(connection, 'open');
  let sequence = 0;
  const pending = new Map();
  connection.addEventListener('message', ({ data }) => {
    const message = JSON.parse(data);
    if (!message.id) return;
    const { resolve, reject, timeout } = pending.get(message.id);
    pending.delete(message.id);
    clearTimeout(timeout);
    if (message.error) reject(new Error(message.error.message));
    else resolve(message.result);
  });
  const call = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++sequence;
    const timeout = setTimeout(() => reject(new Error(`DevTools method timed out: ${method} ${params.expression || ''}`)), 5000);
    pending.set(id, { resolve, reject, timeout });
    connection.send(JSON.stringify({ id, method, params }));
  });
  return { connection, call };
}

try {
  const port = await waitFor(async () => {
    try { return (await readFile(join(directory, 'DevToolsActivePort'), 'utf8')).split('\n')[0]; }
    catch (error) { if (error.code !== 'ENOENT') throw error; return null; }
  }, 'start');
  const inspector = `http://127.0.0.1:${port}`;
  const pages = await (await fetch(`${inspector}/json/list`)).json();
  const { connection, call } = await connectDevTools(pages.find((page) => page.type === 'page').webSocketDebuggerUrl);
  socket = connection;
  const evaluate = async (expression) => {
    const { result, exceptionDetails } = await call('Runtime.evaluate', { expression, returnByValue: true });
    if (exceptionDetails) throw new Error(exceptionDetails.exception.description);
    return result.value;
  };
  const visible = (id) => evaluate(`!document.getElementById(${JSON.stringify(id)})?.hidden && Boolean(document.getElementById(${JSON.stringify(id)}))`);
  const textExists = (selector, text) => evaluate(`document.querySelector(${JSON.stringify(selector)})?.innerText.includes(${JSON.stringify(text)})`);
  const click = (selector, label) => evaluate(`Array.from(document.querySelectorAll(${JSON.stringify(selector)})).find((element) => element.textContent === ${JSON.stringify(label)}).click()`);
  const session = (value) => call('Network.setCookie', { name: 'kb_session', value, httpOnly: true, url: fixture.origin });
  const navigate = (path) => call('Page.navigate', { url: fixture.origin + path });
  const viewport = (width, height) => call('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false });
  const closePreview = () => evaluate('document.querySelector("#preview-dialog form").requestSubmit()');

  async function chooseItemCommand(group, action) {
    await evaluate('document.getElementById("item-menu-trigger").click()');
    await click('#item-menu button', group);
    await click('#item-submenu button', action);
  }

  async function verifyMenuAim() {
    const frame = (selector) => evaluate(`(() => {
      const {left, right, top, bottom} = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
      return {left, right, top, bottom};
    })()`);
    const move = (x, y) => call('Input.dispatchMouseEvent', { type: 'mouseMoved', x: Math.round(x), y: Math.round(y) });
    const expanded = (position) => evaluate(`document.querySelector("#item-menu button:nth-child(${position})").getAttribute("aria-expanded") === "true"`);
    const key = (name) => call('Input.dispatchKeyEvent', { type: 'keyDown', key: name });
    const trigger = await frame('#item-menu-trigger');
    await evaluate('document.activeElement.blur()');
    await move(480, 92);
    assert.equal(await evaluate('getComputedStyle(document.getElementById("item-menu-trigger")).opacity'), '0');
    await move((trigger.left + trigger.right) / 2, (trigger.top + trigger.bottom) / 2);
    assert.equal(await evaluate('getComputedStyle(document.getElementById("item-menu-trigger")).opacity'), '1');
    await evaluate('document.getElementById("item-menu-trigger").click()');
    const versionRow = await frame('#item-menu button:first-child');
    const fileRow = await frame('#item-menu button:nth-child(2)');
    await move(versionRow.right - 12, versionRow.top + 20);
    await delay(72);
    assert.equal(await visible('item-submenu'), false);
    await waitFor(() => expanded(1), 'open the version submenu after hover delay');
    const child = await frame('#item-submenu');
    assert.ok(child.right < versionRow.left);
    // A diagonal route toward the submenu passes through the file-operations row.
    await move(fileRow.left + 8, fileRow.top + 8);
    await delay(320);
    assert.equal(await expanded(1), true);
    assert.equal(await expanded(2), false);
    await move((child.left + child.right) / 2, child.bottom - 12);
    await move(fileRow.right - 12, fileRow.top + 20);
    await waitFor(() => expanded(2), 'switch outside the safe triangle');
    await move(480, 92);
    await delay(80);
    assert.equal(await visible('item-menu'), true);
    await waitFor(async () => !await visible('item-menu'), 'close after pointer leave delay');

    await evaluate('document.getElementById("item-menu-trigger").focus()');
    await key('ArrowDown');
    await key('ArrowRight');
    assert.equal(await visible('item-submenu'), true);
    assert.equal(await evaluate('document.activeElement.parentElement.id'), 'item-submenu');
    await key('Escape');
    assert.equal(await visible('item-submenu'), false);
    await key('Escape');
    assert.equal(await evaluate('document.activeElement.id'), 'item-menu-trigger');
  }

  async function selectDiskFile(path) {
    const { root } = await call('DOM.getDocument');
    const { nodeId } = await call('DOM.querySelector', { nodeId: root.nodeId, selector: 'input[name=file]' });
    await call('DOM.setFileInputFiles', { nodeId, files: [path] });
  }

  async function measureUpload(action) {
    const { webSocketDebuggerUrl, Browser: browserVersion } = await (await fetch(`${inspector}/json/version`)).json();
    const browser = await connectDevTools(webSocketDebuggerUrl);

    async function workingSets() {
      const { processInfo } = await browser.call('SystemInfo.getProcessInfo');
      const pids = processInfo.filter(({ type }) => type === 'renderer').map(({ id }) => id);
      assert.ok(pids.length > 0);
      const response = await fetch(`${fixture.origin}/_fixture/browser-memory`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(pids),
        signal: AbortSignal.timeout(3000),
      });
      assert.equal(response.status, 200, await response.clone().text());
      return response.json();
    }

    try {
      const baseline = await workingSets();
      const peak = { ...baseline };
      let samples = 1;
      let finished = false;
      const monitor = (async () => {
        while (!finished) {
          const current = await workingSets();
          for (const key of Object.keys(peak)) peak[key] = Math.max(peak[key], current[key]);
          samples++;
          await delay(25);
        }
      })();
      const work = action().finally(() => { finished = true; });
      const [, result] = await Promise.all([monitor, work]);
      return {
        ...result, baseline: baseline.workingSet, peak: peak.workingSet, samples, browserVersion,
        backendBaseline: baseline.backendWorkingSet, backendPeak: peak.backendWorkingSet,
      };
    } finally {
      browser.connection.close();
    }
  }

  const submitUpload = () => evaluate("document.getElementById('editor-form').requestSubmit()");

  async function openUpload() {
    await waitFor(() => visible('create-folder'), 'show the upload destination');
    await click('#directory-actions button', '上传文件');
  }

  async function benchmarkHash() {
    assert.equal((await session(fixture.manager)).success, true);
    await navigate('/kb');
    await openUpload();
    await selectDiskFile(fixture.hashBenchmark);
    const measurement = await measureUpload(async () => {
      await evaluate(`(() => {
          const realFetch = window.fetch;
          const start = performance.now();
          window.fetch = (path, options) => {
            if (path !== '/api/v1/uploads' || options?.method !== 'POST') return realFetch(path, options);
            const { sha256, sizeBytes } = JSON.parse(options.body);
            window.hashMeasurement = { sha256, sizeBytes, elapsedMs: performance.now() - start };
            return Promise.resolve(new Response(null, { status: 503 }));
          };
          document.getElementById('editor-form').requestSubmit();
      })()`);
      return waitFor(() => evaluate('window.hashMeasurement'), 'calculate 1 GiB SHA-256', 800);
    });
    console.log(JSON.stringify(measurement));
  }

  async function multipartUpload() {
    assert.equal((await session(fixture.manager)).success, true);
    const prepareFile = async () => {
      await openUpload();
      if (fixture.multipartFile) {
        await selectDiskFile(fixture.multipartFile);
        return;
      }
      await evaluate(`(() => {
        const bytes = new Uint8Array(${fixture.multipart} + 65537).fill(97);
        bytes.fill(98, ${fixture.multipart});
        const selection = new DataTransfer();
        selection.items.add(new File([bytes], 'multipart-fixture.txt', { type: 'text/plain' }));
        document.querySelector('input[name=file]').files = selection.files;
      })()`);
    };
    await navigate('/kb');
    await prepareFile();
    const upload = async () => {
      const start = performance.now();
      await submitUpload();
      await waitFor(() => textExists('#notice', 'HTTP 403'), 'report the second attempt failure', fixture.multipartFile ? 1200 : 100);
      assert.equal(await textExists('#notice', '追踪号'), true);
      await call('Page.reload');
      await waitFor(() => evaluate("!document.querySelector('#notice')?.innerText.includes('HTTP 403')"), 'reload the upload UI');
      await prepareFile();
      await submitUpload();
      if (fixture.multipartFile) {
        await waitFor(async () => {
          const status = await evaluate("document.getElementById('transfer-status').textContent");
          if (status.includes('上传未完成') || status.includes('上传处理遇到错误') || status.includes('上传已中断')) {
            const notice = await evaluate("document.getElementById('notice').textContent");
            throw new Error(`Resumed upload failed: ${status} ${notice}`);
          }
          return status.includes('版本已入库');
        }, 'publish the resumed upload', 1800);
      } else {
        await waitFor(() => textExists('#transfer-status', '正在校验并入库'), 'submit the resumed upload');
      }
      return { elapsedMs: performance.now() - start };
    };
    if (fixture.multipartFile) {
      console.log(JSON.stringify(await measureUpload(upload)));
    } else {
      await upload();
    }
  }

  async function uploadAndManageVersions() {
    const name = 'web-pilot.txt';
    assert.equal((await session(fixture.manager)).success, true);
    await navigate('/kb');
    await openUpload();
    const upload = async (body) => {
      await evaluate(`(() => {
        const transfer = new DataTransfer();
        transfer.items.add(new File([${JSON.stringify(body)}], ${JSON.stringify(name)}, {type:'text/plain'}));
        document.querySelector('input[name=file]').files = transfer.files;
        document.getElementById('editor-form').requestSubmit();
      })()`);
      await waitFor(async () => {
        const state = await evaluate('document.getElementById("transfer-status").textContent');
        if (/上传未完成|处理遇到错误|上传已中断/.test(state)) throw new Error(`Upload failed: ${state}`);
        return state.includes('版本已入库');
      }, 'commit the uploaded version', 240);
      await waitFor(() => textExists('#list', name), 'reload the file directory');
      await click('#list button.link-button', name);
      await waitFor(() => textExists('#detail-title', name), 'show the uploaded file');
    };
    await upload(fixture.versions[0]);
    await chooseItemCommand('版本', '上传新版本');
    await upload(fixture.versions[1]);
    assert.equal(await textExists('#version-meta', 'V2（默认）'), true);

    await call('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: directory });
    await chooseItemCommand('文件操作', '下载原件');
    const downloaded = await waitFor(async () => {
      try { return await readFile(join(directory, name), 'utf8'); }
      catch (error) { if (error.code !== 'ENOENT') throw error; }
    }, 'download the original bytes from the authenticated gateway');
    assert.equal(downloaded, fixture.versions[1]);
    await chooseItemCommand('版本', 'V1');
    await click('#version-actions button', '预览');
    await waitFor(() => textExists('#preview-body', fixture.versions[0]), 'preview the original version after appending');
    await closePreview();
  }

  async function directoryAndSession() {
    assert.equal(await evaluate('location.href'), 'about:blank');
    await viewport(1440, 900);
    assert.equal((await session(fixture.reader)).success, true);
    await navigate(`/kb/items/${fixture.item}?versionId=${fixture.version}`);
    await waitFor(() => textExists('#detail-title', fixture.title), 'open an authorized version');
    assert.equal(await visible('create-folder'), false);
    assert.equal(await evaluate('document.querySelectorAll("#list .row-actions").length'), 0);
    assert.equal(await visible('selection-tools'), false);
    assert.equal(await visible('tabs'), true);
    assert.equal(await visible('admin-tabs'), false);
    assert.equal(await textExists('#spaces', 'B'), false);
    const withoutRole = await call('Page.navigate', { url: fixture.origin + '/kb?spaceId=' + fixture.otherSpace });
    assert.equal(Boolean(withoutRole.errorText), false);
    await waitFor(() => textExists('#notice', '该空间已不可访问'), 'reject the foreign-space deep link');
    await navigate(`/kb/items/${fixture.item}?versionId=${fixture.version}`);
    await waitFor(() => textExists('#detail-title', fixture.title), 'reopen the authorized item');
    await waitFor(() => evaluate('document.fonts.check("500 14px Geist") && document.querySelector(".brand use").getBBox().width > 0'),
      'render the locally served Geist font and Reicon sprite');
    await verifyMenuAim();
    await click('#version-actions button', '预览');
    await waitFor(() => textExists('#preview-body', 'fixture private body'), 'render authorized text preview');
    await closePreview();
    await chooseItemCommand('版本', 'V1');
    assert.equal(await textExists('#version-meta', 'V1'), true);
    await click('#version-actions button', '预览');
    await waitFor(() => textExists('#preview-body', 'fixture previous version'), 'render an authorized historical version');
    await closePreview();
    await evaluate(`document.getElementById('query').value = 'private'; document.getElementById('search-form').requestSubmit()`);
    await waitFor(() => textExists('#list', fixture.title), 'search authorized text');
    await click('#filters button', '会议资料');
    await waitFor(() => textExists('#list', fixture.meetingTitle), 'search for meeting content only');
    assert.equal(await textExists('#list', fixture.title), false);
    await click('#filters button', '文档');
    await waitFor(() => textExists('#list', fixture.title), 'search for documents only');
    assert.equal(await textExists('#list', fixture.meetingTitle), false);
    await click('#list a', fixture.title);
    await waitFor(() => textExists('#preview', '引用摘录'), 'open the cited text');
    await click('#account button', '退出');
    await waitFor(() => visible('login'), 'show the login entry after logout');
    assert.equal(await textExists('body', 'fixture private body'), false);

    assert.equal((await session(fixture.manager)).success, true);
    await navigate('/kb');
    await waitFor(() => visible('create-folder'), 'show directory creation to an administrator');
    await click('#spaces button', 'B');
    await waitFor(() => textExists('#list', 'B 景区浏览器目录'), 'switch to the second authorized park');
    assert.equal(await visible('create-folder'), false);
    assert.equal(await textExists('#list', fixture.title), false);
    await click('#spaces button', 'A');
    await waitFor(() => textExists('#list', fixture.title), 'return to the first park');
    assert.equal(await textExists('#list', fixture.meetingTitle), false);
    assert.equal(await visible('more'), true);
    await click('#filters button', '会议资料');
    await waitFor(() => textExists('#list', fixture.meetingTitle), 'show a meeting outside the unfiltered first page');
    assert.equal(await textExists('#list', fixture.title), false);
    assert.equal(await visible('more'), false);
    await click('#filters button', '聊天记录');
    await waitFor(() => textExists('#empty', '暂无匹配资料'), 'show the empty state for a type without results');
    assert.equal(await visible('list-container'), false);
    await click('#filters button', '文档');
    await waitFor(() => textExists('#list', fixture.title), 'switch to documents and start a new page');
    assert.equal(await textExists('#list', fixture.meetingTitle), false);
    await click('#directory-actions button', '新建文件夹');
    await evaluate(`document.querySelector('input[name=title]').value = '1 浏览器新建目录'; document.getElementById('editor-form').requestSubmit()`);
    await waitFor(() => textExists('#list', '浏览器新建目录'), 'create a directory');
    const rowButton = (id, label) => click('#list tr[data-item-id="' + id + '"] button', label);
    async function rename(id, title) {
      await rowButton(id, '重命名');
      await evaluate('document.querySelector("#editor input[name=title]").value = ' + JSON.stringify(title)
        + '; document.getElementById("editor-form").requestSubmit()');
      await waitFor(() => textExists('#list', title), 'display the renamed item');
    }
    async function move(id, destinations) {
      await rowButton(id, '移动');
      for (const destination of destinations) {
        await waitFor(() => textExists('#editor .move-folders', destination), 'list writable folders');
        await click('#editor .move-folders button', destination);
      }
      await waitFor(() => evaluate('!document.getElementById("confirm").disabled'), 'enable a valid move destination');
      await click('#editor-form button[type=submit]', '移动到这里');
      await waitFor(() => textExists('#notice', '已移动'), 'save the new location');
    }
    const movedFolder = '2 已重命名目录';
    const movedFile = '0 已重命名资料';
    await rename(fixture.moveFolder, movedFolder);
    await rename(fixture.item, movedFile);
    await move(fixture.moveFolder, ['1 归档目的地']);
    assert.equal(await textExists('#list', movedFolder), false);
    await move(fixture.item, ['1 归档目的地', movedFolder]);
    assert.equal(await textExists('#list', movedFile), false);
    await rowButton(fixture.moveTarget, '1 归档目的地');
    await waitFor(() => textExists('#list', movedFolder), 'show the relocated folder');
    await rowButton(fixture.moveFolder, movedFolder);
    await waitFor(() => textExists('#list', movedFile), 'show the relocated file');
    await rowButton(fixture.item, movedFile);
    await waitFor(() => textExists('#version-meta', 'V2'), 'retain the original latest version');
    await chooseItemCommand('版本', 'V1');
    assert.equal(await textExists('#version-meta', 'V1'), true);
    await click('#breadcrumb button', 'A');
    await waitFor(() => textExists('#list', '0a 批量资料'), 'open the source directory for the batch');
    await click('#selection-tools button', '多选');
    const select = (id) => evaluate('document.querySelector("#list input[value=\\"' + id + '\\"]").click()');
    await select(fixture.batchFile);
    await click('#more', '加载更多');
    await waitFor(() => textExists('#list', fixture.meetingTitle), 'load another page without losing selection');
    assert.equal(await textExists('#selection-count', '已选 1 项'), true);
    await select(fixture.batchFolder);
    assert.equal(await textExists('#selection-count', '已选 2 项'), true);
    async function batchMove(destinations) {
      await click('#selection-actions button', '批量移动');
      for (const destination of destinations) {
        await waitFor(() => textExists('#editor .move-folders', destination), 'show the batch destination');
        await click('#editor .move-folders button', destination);
      }
      await waitFor(() => evaluate('!document.getElementById("confirm").disabled'), 'enable the batch destination');
      await click('#editor-form button[type=submit]', '移动到这里');
    }
    await batchMove(['1 归档目的地']);
    await waitFor(() => textExists('#notice', '所有已选资料均留在原目录'), 'show the atomic failure');
    assert.equal(await textExists('#notice', '追踪号'), true);
    assert.equal(await textExists('#selection-count', '已选 2 项'), true);
    assert.equal(await textExists('#list', '0a 批量资料'), true);
    assert.equal(await textExists('#list', '0b 批量文件夹'), true);
    await batchMove(['1 归档目的地', movedFolder]);
    await waitFor(() => textExists('#notice', '已移动 2 项'), 'show the complete batch success');
    assert.equal(await visible('selection-actions'), false);
    assert.equal(await textExists('#list', '0a 批量资料'), false);
    assert.equal(await textExists('#list', '0b 批量文件夹'), false);
    await rowButton(fixture.moveTarget, '1 归档目的地');
    await waitFor(() => textExists('#list', movedFolder), 'show the batch destination parent');
    await rowButton(fixture.moveFolder, movedFolder);
    await waitFor(() => textExists('#list', '0b 批量文件夹'), 'show both relocated items');
    assert.equal(await textExists('#list', '0a 批量资料'), true);
    await click('#admin-tabs button', '审计记录');
    await waitFor(() => textExists('#list', 'ITEM_BATCH_MOVE'), 'show the completed batch audit');
    await viewport(768, 900);
    assert.equal(await evaluate(`(() => {
      const [brand, search, account] = ['.brand', '#search-form', '#account'].map((selector) => document.querySelector(selector).getBoundingClientRect());
      return brand.right <= search.left && search.right <= account.left;
    })()`), true);
    await viewport(390, 844);
    await click('#spaces button', 'A');
    await waitFor(() => textExists('#list', '1 归档目的地'), 'render the directory at phone width');
    assert.equal(await evaluate('document.documentElement.clientWidth === document.documentElement.scrollWidth'), true);
  }

  if (fixture.hashBenchmark) await benchmarkHash();
  else if (fixture.multipart) await multipartUpload();
  else if (fixture.versions) await uploadAndManageVersions();
  else await directoryAndSession();
} finally {
  socket?.close();
  if (chrome.exitCode === null) {
    chrome.kill();
    await once(chrome, 'exit');
  }
  await rm(directory, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
}
