const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const { chromium } = require('playwright-core');
const { conversationKey, openConversation, submit, readLatest } = require('./chatgpt_web.cjs');

test('reads the latest assistant reply together with its images', async () => {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'ai-relay-read-'));
  const browser = await chromium.launch({ channel: 'chrome', chromiumSandbox: true });
  try {
    const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a418AAAAASUVORK5CYII=', 'base64');
    const page = await browser.newPage();
    const url = 'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
    await page.route(url, route => route.fulfill({
      contentType: 'text/html; charset=utf-8',
      body: '<main>' +
        '<div data-message-author-role="assistant"><div class="markdown">旧回复</div></div>' +
        '<div data-message-author-role="assistant"><div class="markdown"><p>最新回复</p>' +
        '<figure><img src="https://chatgpt.com/backend-api/estuary/content?id=figure" width="128" height="128"></figure>' +
        '</div></div>' +
        '<form><div role="textbox" contenteditable="true"></div>' +
        '<button type="button" aria-label="发送">Send</button></form></main>',
    }));
    await page.route('https://chatgpt.com/backend-api/estuary/content?id=figure', route => route.fulfill({
      contentType: 'image/png', body: png,
    }));
    const targetMatches = await openConversation(page, url);
    const message = await readLatest(page, targetMatches, folder);
    assert.equal(message.role, 'assistant');
    assert.match(message.text, /最新回复/);
    assert.doesNotMatch(message.text, /旧回复/);
    assert.equal(message.images.length, 1);
    assert.deepEqual(await fs.readFile(path.join(folder, message.images[0])), png);
    assert.deepEqual(message.warnings, []);
  } finally {
    await browser.close();
    await fs.rm(folder, { recursive: true });
  }
});

test('reads the newest 2026-layout reply without the writing header', async () => {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'ai-relay-read-'));
  const browser = await chromium.launch({ channel: 'chrome', chromiumSandbox: true });
  try {
    const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a418AAAAASUVORK5CYII=', 'base64');
    const page = await browser.newPage();
    const url = 'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
    await page.route(url, route => route.fulfill({
      contentType: 'text/html; charset=utf-8',
      body: '<main><div data-turn-key="turn">' +
        '<div class="block"><h4 data-conversation-role="assistant"><span>ChatGPT 说：</span></h4>' +
        '<div data-content-search-unit-key="aaa:2:assistant">' +
        '<div data-response-body="1"><div data-markdown-text-style="assistant-message">写作文档</div>' +
        '<figure><img src="https://chatgpt.com/backend-api/estuary/content?id=inline" width="128" height="128"></figure>' +
        '<div data-testid="chatgpt-writing-block" data-markdown-copy-text="# 交付&#10;&#10;正文"></div>' +
        '</div></div></div></div>' +
        '<form><div role="textbox" contenteditable="true"></div>' +
        '<button type="button" aria-label="发送">Send</button></form></main>',
    }));
    await page.route('https://chatgpt.com/backend-api/estuary/content?id=inline', route => route.fulfill({
      contentType: 'image/png', body: png,
    }));
    const targetMatches = await openConversation(page, url);
    const message = await readLatest(page, targetMatches, folder);
    assert.equal(message.role, 'assistant');
    assert.equal(message.text, '# 交付\n\n正文');
    assert.equal(message.images.length, 1);
    assert.deepEqual(await fs.readFile(path.join(folder, message.images[0])), png);
  } finally {
    await browser.close();
    await fs.rm(folder, { recursive: true });
  }
});

test('reads the newest user message with its screenshots', async () => {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'ai-relay-read-'));
  const browser = await chromium.launch({ channel: 'chrome', chromiumSandbox: true });
  try {
    const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a418AAAAASUVORK5CYII=', 'base64');
    const page = await browser.newPage();
    const url = 'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
    await page.route(url, route => route.fulfill({
      contentType: 'text/html; charset=utf-8',
      body: '<main><div data-turn-key="turn"><div class="block">' +
        '<h4 data-conversation-role="user"><span>你说：</span></h4>' +
        '<div data-user-message-bubble="true">这轮截图在下面</div>' +
        '<div><button type="button" aria-label="用户附件">' +
        '<img src="https://chatgpt.com/backend-api/estuary/content?id=shot" width="80" height="80">' +
        '</button></div></div></div>' +
        '<form><div role="textbox" contenteditable="true"></div>' +
        '<button type="button" aria-label="发送">Send</button></form></main>',
    }));
    await page.route('https://chatgpt.com/backend-api/estuary/content?id=shot', route => route.fulfill({
      contentType: 'image/png', body: png,
    }));
    const targetMatches = await openConversation(page, url);
    const message = await readLatest(page, targetMatches, folder);
    assert.equal(message.role, 'user');
    assert.equal(message.text, '这轮截图在下面');
    assert.equal(message.images.length, 1);
    assert.deepEqual(await fs.readFile(path.join(folder, message.images[0])), png);
  } finally {
    await browser.close();
    await fs.rm(folder, { recursive: true });
  }
});

test('only targets a private URL on ChatGPT', () => {
  const id = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
  assert.equal(conversationKey('https://chatgpt.com/c/' + id), id);
  assert.equal(conversationKey('https://chatgpt.com/g/g-p-work/c/' + id + '/'), id);
  assert.equal(conversationKey('https://chatgpt.com/share/' + id), null);
  assert.equal(conversationKey('https://chatgpt.com.example.com/c/' + id), null);
  assert.equal(conversationKey('https://username@chatgpt.com/c/' + id), null);
  assert.equal(conversationKey('https://chatgpt.com/c/' + id + '?unexpected=1'), null);
  assert.equal(conversationKey('https://chatgpt.com/c/' + id + '?view=focused', true), id);
  assert.equal(conversationKey('https://chatgpt.com/c/' + id + '?__cf_chl_tk=test', true), null);
});

test('stops at a web verification challenge and leaves the page available', async () => {
  const browser = await chromium.launch({ channel: 'chrome', chromiumSandbox: true });
  try {
    const page = await browser.newPage();
    const url = 'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
    await page.route(url, route => route.fulfill({
      status: 403, headers: { 'cf-mitigated': 'challenge' }, contentType: 'text/html',
      body: '<main>Verification fixture</main>',
    }));
    await assert.rejects(() => openConversation(page, url), /要求完成网页验证/);
    assert.equal(page.url(), url);
    assert.equal(page.isClosed(), false);
  } finally {
    await browser.close();
  }
});

test('recognizes a composer without a fixed ID and ignores editors outside its form', async () => {
  const browser = await chromium.launch({ channel: 'chrome', chromiumSandbox: true });
  try {
    const page = await browser.newPage();
    const url = 'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
    const unavailable = 'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-ffffffffffff';
    await page.route('https://chatgpt.com/c/*', route => route.fulfill({
      contentType: 'text/html; charset=utf-8',
      body: (route.request().url() === unavailable ? '<div role="alert">无法加载对话</div>' : '') +
        '<section><div role="textbox" contenteditable="true">Existing note</div></section>' +
        '<form><div role="textbox" contenteditable="true"></div>' +
        '<button type="button" aria-label="发送">Send</button></form>',
    }));
    const targetMatches = await openConversation(page, url);
    assert.ok(targetMatches());
    await page.evaluate(() => {
      const editor = document.querySelector('form [role=textbox]');
      const button = document.querySelector('form button');
      const busy = document.createElement('button');
      busy.type = 'button';
      busy.setAttribute('aria-label', '停止回复');
      busy.textContent = '停止';
      editor.closest('form').append(busy);
      setTimeout(() => busy.remove(), 300);
      editor.addEventListener('input', () => { window.filledWhileGenerating = busy.isConnected; });
      button.addEventListener('click', () => {
        window.submitted = editor.innerText;
        editor.textContent = '';
        button.dataset.testid = 'stop-button';
      });
    });
    await submit(page, targetMatches, 'Test in the active composer', [], () => {});
    assert.equal(await page.evaluate(() => window.submitted), 'Test in the active composer');
    assert.equal(await page.evaluate(() => window.filledWhileGenerating), false);
    assert.equal(await page.locator('section [role=textbox]').innerText(), 'Existing note');
    await assert.rejects(() => openConversation(page, unavailable), /无法加载绑定的会话/);
  } finally {
    await browser.close();
  }
});

test('places multiline text and both original files before a single click', async () => {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'ai-relay-web-'));
  const browser = await chromium.launch({ channel: 'chrome', chromiumSandbox: true });
  try {
    const png = path.join(folder, 'picture.png');
    const txt = path.join(folder, 'notes.txt');
    const bytes = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a418AAAAASUVORK5CYII=', 'base64');
    await fs.writeFile(png, bytes);
    await fs.writeFile(txt, '测试文件\n', 'utf8');
    const page = await browser.newPage();
    await page.setContent('<main><section id="thread-bottom"><div id="prompt-textarea" contenteditable="true"></div>' +
      '<input hidden type="file" accept="image/*"><input hidden type="file" multiple accept="image/*,video/*">' +
      '<input hidden type="file" multiple accept="image/*"><input hidden id="files" type="file" multiple accept="">' +
      '<div id="attachments"></div>' +
      '<button data-testid="send-button" id="send" type="button">Send</button></section></main>');
    await page.evaluate(() => {
      window.submissions = [];
      const input = document.getElementById('files');
      const send = document.getElementById('send');
      const editor = document.getElementById('prompt-textarea');
      editor.style.whiteSpace = 'pre-wrap';
      editor.addEventListener('paste', event => {
        editor.textContent = event.clipboardData.getData('text/plain');
        event.preventDefault();
      });
      input.addEventListener('change', () => {
        send.disabled = true;
        const progress = document.createElement('div');
        progress.setAttribute('role', 'progressbar');
        document.getElementById('thread-bottom').append(progress);
        Promise.all(Array.from(input.files, async file => {
          const remove = document.createElement('button');
          remove.type = 'button';
          remove.setAttribute('aria-label', 'Remove file ' + file.name);
          document.getElementById('attachments').append(remove);
          return { name: file.name, bytes: Array.from(new Uint8Array(await file.arrayBuffer())) };
        })).then(result => {
          setTimeout(() => {
            window.readyFiles = result;
            progress.remove();
            send.disabled = false;
          }, 300);
        });
      });
      send.addEventListener('click', () => {
        window.submissions.push({ text: editor.innerText, files: window.readyFiles });
        editor.textContent = '';
        send.dataset.testid = 'stop-button';
      });
    });
    await assert.rejects(() => submit(page, () => false, 'wrong target', [txt], () => assert.fail()), /地址与绑定/);
    await page.locator('#prompt-textarea').fill('Existing unsent draft');
    await assert.rejects(() => submit(page, () => true, 'overwrite', [], () => assert.fail()), /已有未发送/);
    await page.locator('#prompt-textarea').fill('');
    const body = '请核对以下附件。\n\n    保留缩进';
    let started = false;
    await submit(page, () => true, body, [png, txt], () => { started = true; });
    assert.ok(started);
    const [post] = await page.evaluate(() => window.submissions);
    assert.equal(post.text.trimEnd(), body);
    assert.equal(post.files[0].name, 'picture.png');
    assert.deepEqual(Buffer.from(post.files[0].bytes), bytes);
    assert.equal(post.files[1].name, 'notes.txt');
    assert.equal(Buffer.from(post.files[1].bytes).toString('utf8'), '测试文件\n');
    assert.equal(await page.evaluate(() => window.submissions.length), 1);
  } finally {
    await browser.close();
    await fs.rm(folder, { recursive: true });
  }
});

test('replaces an identical leftover draft in fill mode without sending', async () => {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'ai-relay-reset-'));
  const browser = await chromium.launch({ channel: 'chrome', chromiumSandbox: true });
  try {
    const png = path.join(folder, 'draft.png');
    await fs.writeFile(png, Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a418AAAAASUVORK5CYII=', 'base64'));
    await fs.writeFile(path.join(folder, 'old.txt'), 'old', 'utf8');
    const page = await browser.newPage();
    await page.setContent('<main><section id="thread-bottom"><div id="prompt-textarea" contenteditable="true">旧草稿正文</div>' +
      '<div id="attachments"><button type="button" aria-label="移除“old.txt”">x</button></div>' +
      '<input hidden id="files" type="file" multiple accept="">' +
      '<button data-testid="send-button" id="send" type="button">Send</button></section></main>');
    await page.evaluate(() => {
      window.submissions = [];
      const editor = document.getElementById('prompt-textarea');
      const send = document.getElementById('send');
      const input = document.getElementById('files');
      editor.addEventListener('paste', event => {
        editor.textContent = event.clipboardData.getData('text/plain');
        event.preventDefault();
      });
      document.querySelector('#attachments button').addEventListener('click', event => event.target.remove());
      input.addEventListener('change', () => {
        for (const file of input.files) {
          const remove = document.createElement('button');
          remove.type = 'button';
          remove.setAttribute('aria-label', '移除“' + file.name + '”');
          document.getElementById('attachments').append(remove);
        }
      });
      send.addEventListener('click', () => {
        window.submissions.push(editor.innerText);
        editor.textContent = '';
      });
    });
    const body = '旧草稿正文';
    await submit(page, () => true, body, [png], () => {}, undefined, false);
    assert.equal(await page.evaluate(() => window.submissions.length), 0);
    assert.equal(await page.locator('#prompt-textarea').innerText(), body);
    assert.equal(await page.locator('#attachments button').count(), 1);
    assert.match(await page.locator('#attachments button').getAttribute('aria-label'), /draft\.png/);
    await page.locator('#prompt-textarea').fill('别人的未发送内容');
    await assert.rejects(() => submit(page, () => true, body, [], () => {}, undefined, false), /已有未发送/);
  } finally {
    await browser.close();
    await fs.rm(folder, { recursive: true });
  }
});

test('fills text and attachments into the composer without pressing send', async () => {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'ai-relay-fill-'));
  const browser = await chromium.launch({ channel: 'chrome', chromiumSandbox: true });
  try {
    const png = path.join(folder, 'draft.png');
    await fs.writeFile(png, Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a418AAAAASUVORK5CYII=', 'base64'));
    const page = await browser.newPage();
    await page.setContent('<main><section id="thread-bottom"><div id="prompt-textarea" contenteditable="true"></div>' +
      '<input hidden type="file" accept="image/*"><input hidden type="file" multiple accept="image/*,video/*">' +
      '<input hidden type="file" multiple accept="image/*"><input hidden id="files" type="file" multiple accept="">' +
      '<div id="attachments"></div>' +
      '<button data-testid="send-button" id="send" type="button">Send</button></section></main>');
    await page.evaluate(() => {
      window.submissions = [];
      const input = document.getElementById('files');
      const send = document.getElementById('send');
      const editor = document.getElementById('prompt-textarea');
      editor.style.whiteSpace = 'pre-wrap';
      editor.addEventListener('paste', event => {
        editor.textContent = event.clipboardData.getData('text/plain');
        event.preventDefault();
      });
      input.addEventListener('change', () => {
        Promise.all(Array.from(input.files, async file => {
          const remove = document.createElement('button');
          remove.type = 'button';
          remove.setAttribute('aria-label', 'Remove file ' + file.name);
          document.getElementById('attachments').append(remove);
          await file.arrayBuffer();
        }));
      });
      send.addEventListener('click', () => {
        window.submissions.push(editor.innerText);
        editor.textContent = '';
      });
    });
    let touched = 0;
    const body = '本轮草稿正文\n\n请核对附件';
    await submit(page, () => true, body, [png], () => { touched += 1; }, undefined, false);
    assert.ok(touched >= 1);
    assert.equal(await page.locator('#prompt-textarea').innerText(), body);
    assert.equal(await page.locator('#attachments button').count(), 1);
    assert.equal(await page.evaluate(() => window.submissions.length), 0);
    assert.equal(await page.locator('#send').getAttribute('data-testid'), 'send-button');
  } finally {
    await browser.close();
    await fs.rm(folder, { recursive: true });
  }
});
