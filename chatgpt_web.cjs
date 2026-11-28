const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright-core');

const HOME = 'https://chatgpt.com/';
const EDITOR = '#prompt-textarea[contenteditable]:not([contenteditable="false"]), textarea#prompt-textarea, form [role="textbox"][contenteditable="true"]';
const COMPOSER = 'form, [role="form"], [data-testid="composer-root"], [data-testid="composer"], #thread-bottom';
const COMPOSER_ANCESTOR = 'xpath=ancestor::*[self::form or @role="form" or @data-testid="composer-root" or @data-testid="composer" or @id="thread-bottom"][1]';
const SEND = 'button[data-testid="send-button"], button[aria-label="Send prompt"], button[aria-label="Send message"], button[aria-label="Send"], button[aria-label="发送提示词"], button[aria-label="发送消息"], button[aria-label="发送"]';
const STOP = 'button[data-testid="stop-button"], button[aria-label="Stop generating"], button[aria-label="Stop responding"], button[aria-label="Stop streaming"], button[aria-label="停止生成"], button[aria-label="停止回答"], button[aria-label="停止回复"], button[aria-label="停止"]';
const REMOVE = 'button[data-testid="remove-attachment"], button[data-testid="delete-file"], button[data-testid="remove-file"], button[aria-label^="Remove"], button[aria-label^="移除"], button[aria-label^="删除"]';
const MESSAGE = '[data-conversation-role], [data-message-author-role]';
const IMAGE_TYPES = {
  'image/png': '.png', 'image/jpeg': '.jpg', 'image/webp': '.webp',
  'image/gif': '.gif', 'image/bmp': '.bmp', 'image/tiff': '.tiff',
};
const IMAGE_SUFFIXES = new Set([...Object.values(IMAGE_TYPES), '.jpeg', '.tif']);
const MAX_IMAGE_BYTES = 20 * 1024 * 1024;
const MAX_IMAGES = 12;

class HandoffError extends Error {}

const UNAVAILABLE = /unable to load conversation|conversation (?:not found|unavailable)|does not exist|无法加载(?:该|此)?(?:会话|对话)|(?:会话|对话)(?:不存在|不可用|未找到)/i;

const normalizeText = value => value.replace(/\r\n?/g, '\n').replace(/\u00a0/g, ' ').trim();

function conversationKey(value, allowPresentation = false) {
  let url;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  const conversation = /^\/(?:g\/[a-z0-9_-]+\/)?c\/([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\/?$/i;
  if (url.origin !== new URL(HOME).origin || url.username || url.password ||
      (!allowPresentation && (url.search || url.hash)) || challengeAddress(url)) {
    return null;
  }
  return conversation.exec(url.pathname)?.[1].toLowerCase() ?? null;
}

function challengeAddress(url) {
  return [...url.searchParams.keys()].some(key => /^__cf_chl/i.test(key));
}

async function openConversation(page, url, timeout = 25000) {
  const key = conversationKey(url);
  if (!key) throw new HandoffError('保存的地址不是有效的 ChatGPT 私有会话地址。');
  let response;
  try {
    response = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
  } catch {
    throw new HandoffError('ChatGPT 网页未能打开。请检查保留的 Chrome 窗口和网络。');
  }
  const status = response?.status();
  if (await response?.headerValue('cf-mitigated') === 'challenge' || challengeAddress(new URL(page.url()))) {
    throw new HandoffError('ChatGPT 要求完成网页验证。请查看保留的 Chrome 窗口。');
  }
  if (status >= 400) {
    throw new HandoffError('ChatGPT 网页返回 HTTP ' + status + '。请在保留的 Chrome 窗口查看登录或访问提示。');
  }
  const targetMatches = () => conversationKey(page.url(), true) === key;
  try {
    await page.waitForURL(address => conversationKey(address.href, true) === key, { timeout });
  } catch {
    if (challengeAddress(new URL(page.url()))) {
      throw new HandoffError('ChatGPT 要求完成网页验证。请查看保留的 Chrome 窗口。');
    }
    throw new HandoffError('ChatGPT 未打开已绑定的会话。请查看保留的页面，并核对登录账户与绑定链接。');
  }
  const editor = page.locator(EDITOR).filter({ visible: true });
  const warning = page.getByRole('alert').filter({ hasText: UNAVAILABLE }).first();
  await editor.waitFor({ state: 'visible', timeout }).catch(() => {
    throw new HandoffError('已打开绑定地址，但 ChatGPT 输入框还不可用。请查看页面提示。');
  });
  if (await warning.isVisible()) {
    throw new HandoffError('ChatGPT 提示无法加载绑定的会话。请核对该会话的访问权限。');
  }
  if (!targetMatches()) throw new HandoffError('ChatGPT 页面离开了绑定会话。请查看保留的 Chrome 窗口。');
  return targetMatches;
}

async function controls(page, selectors) {
  return page.locator(selectors.editor).filter({ visible: true }).evaluate((element, selectors) => {
    const form = element.closest(selectors.composer);
    if (!form) return null;
    const text = (element instanceof HTMLTextAreaElement ? element.value : element.innerText)
      .replace(/\r\n?/g, '\n').trimEnd();
    return {
      text,
      files: form.querySelectorAll(selectors.remove).length,
      running: [...form.querySelectorAll(selectors.stop)].some(button => button.getClientRects().length &&
        getComputedStyle(button).visibility !== 'hidden'),
    };
  }, { ...selectors, composer: COMPOSER });
}

async function upload(page, form, files, targetMatches) {
  const collect = async scope => {
    const inputs = scope.locator('input[type=file]:not([webkitdirectory]):not([disabled])');
    const result = [];
    for (let index = 0; index < await inputs.count(); index += 1) {
      const input = inputs.nth(index);
      result.push({
        input,
        accept: ((await input.getAttribute('accept')) || '').trim().toLowerCase(),
        multiple: (await input.getAttribute('multiple')) !== null,
      });
    }
    return result;
  };
  const imagesOnly = files.every(file => IMAGE_SUFFIXES.has(path.extname(file).toLowerCase()));
  let candidates = await collect(form);
  if (!candidates.length) candidates = await collect(page);
  if (!candidates.length) {
    const plus = form.getByRole('button', { name: /添加文件|附加文件|添加照片|Add files/i }).first();
    await plus.click({ timeout: 7000 }).catch(() => {});
    await page.waitForTimeout(600);
    candidates = await collect(page);
  }
  const generic = candidates.filter(item => !item.accept || item.accept === '*/*');
  const direct = generic.find(item => item.multiple) || generic[0] ||
    candidates.find(item => item.multiple && imagesOnly && item.accept.includes('image'));
  if (process.env.RELAY_UPLOAD_DEBUG) {
    fs.appendFileSync(process.env.RELAY_UPLOAD_DEBUG,
      JSON.stringify({ files: files.length, candidates: candidates.map(item => item.accept + (item.multiple ? '|multi' : '')),
        direct: Boolean(direct) }) + '\n');
  }
  if (direct && (files.length === 1 || direct.multiple)) {
    if (!targetMatches()) throw new HandoffError('会话在上传前发生变化，请核对后再操作。');
    await direct.input.setInputFiles(files);
    return;
  }
  const plus = form.locator('button[data-testid="composer-plus-btn"]').or(
    form.getByRole('button', { name: /^(add files and more|添加文件(?:等内容|(?:及|和)更多(?:内容)?))$/i }),
  );
  await plus.click({ timeout: 7000 });
  const name = /^(add photos\s*(?:&|and)\s*files|add files|upload files|(?:添加|上传)(?:照片|图片)(?:和|及)文件|添加文件|上传文件)$/i;
  const menu = page.getByRole('menuitem', { name }).or(page.getByRole('button', { name })).filter({ visible: true });
  let chooser;
  try {
    [chooser] = await Promise.all([page.waitForEvent('filechooser', { timeout: 10000 }), menu.click({ timeout: 8000 })]);
  } catch {
    throw new HandoffError('未识别到 ChatGPT 的本地文件选择器。请在保留的网页中查看附件状态。');
  }
  if (!targetMatches()) throw new HandoffError('会话在上传前发生变化，请核对后再操作。');
  await chooser.setFiles(files);
}

async function removeAttachments(page, form, selectors) {
  for (let pass = 0; pass < 4; pass += 1) {
    const clicked = await form.evaluate((node, remove) => {
      const buttons = [...node.querySelectorAll(remove)];
      buttons.forEach(button => button.click());
      return buttons.length;
    }, selectors.remove).catch(() => 0);
    await page.waitForTimeout(700);
    if (!clicked) break;
  }
  await page.waitForFunction(({ composer, remove }) => {
    const editor = document.querySelector('#prompt-textarea') || document.querySelector('form [role=textbox]');
    const element = editor?.closest(composer);
    if (!element) return true;
    return !element.querySelectorAll(remove).length && !element.querySelector('[role=progressbar]');
  }, { composer: COMPOSER, remove: selectors.remove }, { timeout: 30000 }).catch(() => {});
  await page.waitForTimeout(500);
}

function composerState({ selectors, composer, expected, count, filenames }) {
  const candidates = [...document.querySelectorAll(selectors.editor)].filter(node => node.getClientRects().length &&
    getComputedStyle(node).visibility !== 'hidden');
  const element = candidates.length === 1 ? candidates[0] : null;
  const form = element?.closest(composer);
  if (!form || [...form.querySelectorAll(selectors.stop)].some(button => button.getClientRects().length &&
    getComputedStyle(button).visibility !== 'hidden')) return false;
  const normalize = text => text.replace(/\r\n?/g, '\n').replace(/\u00a0/g, ' ').trimEnd();
  function inline(node) {
    if (node.nodeType === Node.TEXT_NODE) return node.nodeValue;
    if (node.nodeName === 'BR') return '\n';
    return [...node.childNodes].map(inline).join('');
  }
  const paragraphs = [];
  let plain = '';
  for (const node of element.childNodes) {
    if (node.nodeName === 'P' || node.nodeName === 'DIV') {
      if (plain) paragraphs.push(plain);
      plain = '';
      paragraphs.push(node.childNodes.length === 1 && node.firstChild.nodeName === 'BR' ? '' : inline(node));
    } else {
      plain += inline(node);
    }
  }
  if (plain || !paragraphs.length) paragraphs.push(plain);
  const current = normalize(element instanceof HTMLTextAreaElement ? element.value : paragraphs.join('\n'));
  const senders = [...form.querySelectorAll(selectors.send)].filter(button => button.getClientRects().length);
  if (current !== normalize(expected) || senders.length !== 1 || senders[0].disabled ||
      senders[0].getAttribute('aria-disabled') === 'true' ||
      form.querySelector('[role="progressbar"], [aria-busy="true"]')) return false;
  const visibleWarnings = [...document.querySelectorAll('[role="alert"]')].filter(item => item.getClientRects().length);
  if (visibleWarnings.some(item => /upload failed|upload limit|unsupported file|上传失败|上传限额|不支持的文件/i.test(item.innerText))) return false;
  const removers = form.querySelectorAll(selectors.remove).length;
  if (removers !== count) return false;
  if (!count) return true;
  const labels = [...form.querySelectorAll('[title], img[alt], [aria-label]')]
    .filter(item => !element.contains(item))
    .flatMap(item => [item.getAttribute('title'), item.getAttribute('alt'), item.getAttribute('aria-label')]);
  const captions = [];
  const walker = document.createTreeWalker(form, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (!element.contains(node) && node.parentElement?.getClientRects().length) {
      captions.push(node.nodeValue.trim());
    }
  }
  const flat = value => value.replace(/\s*[(（]\d+[)）]/g, '').replace(/\u00a0/g, ' ').trim();
  return filenames.every(name => [...labels, ...captions]
    .some(value => typeof value === 'string' && value && flat(value).includes(flat(name))));
}

async function composerReady(page, selectors, expected, filenames, timeout) {
  try {
    await page.waitForFunction(composerState,
      { selectors, composer: COMPOSER, expected, count: filenames.length, filenames }, { timeout });
    return true;
  } catch {
    return false;
  }
}

async function submit(page, targetMatches, text, files, onMutation, selectors = {
  editor: EDITOR, send: SEND, stop: STOP, remove: REMOVE,
}, commit = true) {
  const editor = page.locator(selectors.editor).filter({ visible: true });
  await editor.waitFor({ state: 'visible', timeout: 15000 }).catch(() => {
    throw new HandoffError('ChatGPT 输入框未就绪。请在专用浏览器中完成登录或网页验证。');
  });
  if (!targetMatches()) throw new HandoffError('当前地址与绑定的 ChatGPT 会话不一致。');
  const form = editor.locator(COMPOSER_ANCESTOR);
  let before = await controls(page, selectors);
  if (!before) throw new HandoffError('找到了 ChatGPT 输入框，但未识别到它的发送区域。');
  if (before.running && !before.text.trim() && !before.files) {
    await form.locator(selectors.stop).filter({ visible: true }).first()
      .waitFor({ state: 'hidden', timeout: 45000 }).catch(() => {
        throw new HandoffError('绑定的 ChatGPT 会话仍在生成。请等待当前回复完成后重试。');
      });
    if (!targetMatches()) throw new HandoffError('等待期间页面离开了绑定的 ChatGPT 会话。');
    before = await controls(page, selectors);
  }
  if (!before || before.running) {
    throw new HandoffError('ChatGPT 输入区域尚未就绪。请在保留的浏览器窗口中核对。');
  }
  if (before.text.trim() || before.files) {
    await page.waitForFunction(({ composer }) => {
      const editor = document.querySelector('#prompt-textarea') || document.querySelector('form [role=textbox]');
      const element = editor?.closest(composer);
      return !element || !element.querySelector('[role=progressbar]');
    }, { composer: COMPOSER }, { timeout: 60000 }).catch(() => {});
    before = await controls(page, selectors);
  }
  const expected = text.replace(/\r\n?/g, '\n').trimEnd();
  const filenames = files.map(file => path.basename(file));
  if (before.text.trim() || before.files) {
    const sameDraft = !before.text.trim() || normalizeText(before.text) === normalizeText(text || '');
    if (commit !== false || !text || !sameDraft) {
      throw new HandoffError('ChatGPT 输入框内已有未发送的正文或附件，请在保留的窗口中核对。');
    }
    if (await composerReady(page, selectors, expected, filenames, 8000)) return;
    await removeAttachments(page, form, selectors);
    before = await controls(page, selectors);
    if (!before || before.running || before.files) {
      throw new HandoffError('ChatGPT 输入框里还有没清掉的旧附件，请在保留的窗口中核对。');
    }
  }
  if (text) {
    if (!targetMatches()) throw new HandoffError('绑定会话在填写正文前发生变化。');
    onMutation();
    await editor.focus();
    if ((await controls(page, selectors))?.text.trim()) {
      await page.keyboard.press('Control+A').catch(() => {});
      await page.keyboard.press('Delete').catch(() => {});
      await page.waitForTimeout(300);
    }
    await editor.evaluate((element, value) => {
      if (element instanceof HTMLTextAreaElement) return;
      const clipboardData = new DataTransfer();
      clipboardData.setData('text/plain', value);
      element.dispatchEvent(new ClipboardEvent('paste', { clipboardData, bubbles: true, cancelable: true }));
    }, text);
    if (!(await controls(page, selectors))?.text.trim()) await editor.fill(text);
  }
  if (files.length) {
    onMutation();
    await upload(page, form, files, targetMatches);
  }
  if (!await composerReady(page, selectors, expected, filenames, 180000)) {
    throw new HandoffError('无法确认正文和所有附件均已就绪，请在 ChatGPT 中核对。');
  }
  if (!targetMatches()) throw new HandoffError('绑定会话在发送前发生变化。');
  if (!commit) return;
  onMutation();
  const sending = page.waitForFunction(({ selectors, composer }) => {
    const candidates = [...document.querySelectorAll(selectors.editor)].filter(node => node.getClientRects().length &&
      getComputedStyle(node).visibility !== 'hidden');
    const element = candidates.length === 1 ? candidates[0] : null;
    const stops = element?.closest(composer)?.querySelectorAll(selectors.stop);
    if (!stops || ![...stops].some(button => button.getClientRects().length &&
      getComputedStyle(button).visibility !== 'hidden')) return false;
    return !(element instanceof HTMLTextAreaElement ? element.value : element.innerText).trim();
  }, { selectors, composer: COMPOSER }, { timeout: 22000 });
  try {
    await Promise.all([sending, form.locator(selectors.send).filter({ visible: true }).click({ timeout: 8000 })]);
  } catch {
    throw new HandoffError('已尝试发送，页面未给出可确认的回执。请在 ChatGPT 核对后再操作。');
  }
  if (!targetMatches()) throw new HandoffError('发送后地址发生变化，请在 ChatGPT 核对。');
}

async function latestMessage(page) {
  return page.evaluate(() => {
    const visible = node => node.getClientRects().length > 0;
    const markers = [...document.querySelectorAll('[data-conversation-role], [data-message-author-role]')]
      .filter(visible);
    if (!markers.length) return null;
    const marker = markers.at(-1);
    const role = marker.getAttribute('data-conversation-role') ||
      marker.getAttribute('data-message-author-role') || '';
    const container = marker.hasAttribute('data-message-author-role') ? marker : marker.parentElement;
    const clean = root => {
      const clone = root.cloneNode(true);
      for (const node of clone.querySelectorAll(
        'button, svg, script, style, [data-conversation-role], [data-testid="chatgpt-writing-block"]')) {
        node.remove();
      }
      return (clone.innerText || '').replace(/\r\n?/g, '\n').replace(/\u00a0/g, ' ').trim();
    };
    const writing = [...container.querySelectorAll('[data-testid="chatgpt-writing-block"]')]
      .map(node => (node.getAttribute('data-markdown-copy-text') || '').replace(/\r\n?/g, '\n').trim())
      .filter(Boolean);
    const bubble = container.querySelector('[data-user-message-bubble]');
    let text;
    if (writing.length) {
      text = writing.join('\n\n');
    } else if (bubble) {
      text = (bubble.innerText || '').replace(/\r\n?/g, '\n').replace(/\u00a0/g, ' ').trim();
    } else {
      text = clean(container.querySelector('.markdown, [data-markdown-text-style]') ?? container);
    }
    const sources = [...container.querySelectorAll('img')]
      .filter(img => {
        const box = img.getBoundingClientRect();
        return (box.width >= 64 && box.height >= 64) || (img.naturalWidth >= 64 && Boolean(img.alt));
      })
      .map(img => img.currentSrc || img.src)
      .filter(source => source && !source.startsWith('data:'));
    return { role, text, images: [...new Set(sources)] };
  });
}

function imageSuffix(type, source) {
  if (IMAGE_TYPES[type]) return IMAGE_TYPES[type];
  let name;
  try {
    name = new URL(source).pathname;
  } catch {
    return null;
  }
  const match = /\.(png|jpe?g|webp|gif|bmp|tiff?)$/i.exec(name);
  if (!match) return null;
  const extension = '.' + match[1].toLowerCase();
  return IMAGE_SUFFIXES.has(extension) ? extension : null;
}

async function fetchImage(page, source) {
  let payload = null;
  try {
    payload = await page.evaluate(async ({ src, limit }) => {
      const response = await fetch(src, { credentials: 'include' });
      if (!response.ok) return { error: 'HTTP ' + response.status };
      const type = (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
      const buffer = await response.arrayBuffer();
      if (!buffer.byteLength) return { error: '图片为空' };
      if (buffer.byteLength > limit) return { error: '图片超过 20 MiB' };
      const bytes = new Uint8Array(buffer);
      let binary = '';
      for (let offset = 0; offset < bytes.length; offset += 0x8000) {
        binary += String.fromCharCode.apply(null, bytes.subarray(offset, offset + 0x8000));
      }
      return { type, base64: btoa(binary) };
    }, { src: source, limit: MAX_IMAGE_BYTES });
  } catch {
    payload = null;
  }
  if (payload && !payload.error) return payload;
  try {
    const response = await page.request.get(source, { timeout: 15000, headers: { accept: 'image/*' } });
    if (!response.ok()) throw new Error('HTTP ' + response.status());
    const body = await response.body();
    if (!body.length) throw new Error('图片为空');
    if (body.length > MAX_IMAGE_BYTES) throw new Error('图片超过 20 MiB');
    const type = (response.headers()['content-type'] || '').split(';')[0].trim().toLowerCase();
    return { type, base64: body.toString('base64') };
  } catch {
    throw new Error(payload?.error || '无法读取图片');
  }
}

async function readLatest(page, targetMatches, folder) {
  await page.locator(MESSAGE).filter({ visible: true }).first().waitFor({ state: 'visible', timeout: 30000 })
    .catch(() => {
      throw new HandoffError('绑定的 ChatGPT 会话中还没有可读取的消息。');
    });
  const stop = page.locator(STOP).filter({ visible: true }).first();
  if (await stop.isVisible().catch(() => false)) {
    await stop.waitFor({ state: 'hidden', timeout: 90000 }).catch(() => {
      throw new HandoffError('ChatGPT 仍在生成回复。请等待本轮完成后再读取。');
    });
  }
  if (!targetMatches()) throw new HandoffError('ChatGPT 页面离开了绑定会话。请查看保留的 Chrome 窗口。');
  let message = null;
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    const current = await latestMessage(page);
    if (current && (current.text.trim() || current.images.length)) {
      await page.waitForTimeout(1200);
      const settled = await latestMessage(page);
      if (settled && settled.text === current.text && settled.images.length === current.images.length) {
        message = settled;
        break;
      }
    } else {
      await page.waitForTimeout(600);
    }
  }
  if (!message) {
    message = await latestMessage(page);
    if (!message) throw new HandoffError('绑定的 ChatGPT 会话中还没有可读取的消息。');
    if (!message.text.trim() && !message.images.length) {
      throw new HandoffError('ChatGPT 最新一条消息里没有可读取的正文或图片。');
    }
  }
  const images = [];
  const warnings = [];
  fs.mkdirSync(folder, { recursive: true });
  if (message.images.length > MAX_IMAGES) {
    warnings.push(`图片超过 ${MAX_IMAGES} 张，其余图片请手动补加。`);
  }
  for (const [index, source] of message.images.slice(0, MAX_IMAGES).entries()) {
    try {
      const payload = await fetchImage(page, source);
      const suffix = imageSuffix(payload.type, source);
      if (!suffix) throw new Error('图片格式不受支持');
      const name = `chatgpt-image-${String(index + 1).padStart(2, '0')}${suffix}`;
      fs.writeFileSync(path.join(folder, name), Buffer.from(payload.base64, 'base64'));
      images.push(name);
    } catch (error) {
      warnings.push(`图片 ${index + 1} · ${error instanceof Error ? error.message : '无法读取图片'}`);
    }
  }
  return { role: message.role, text: message.text, images, warnings };
}

function waitForClose(page, timeout) {
  return new Promise(resolve => {
    if (page.isClosed()) {
      resolve();
      return;
    }
    const timer = setTimeout(resolve, timeout);
    page.once('close', () => {
      clearTimeout(timer);
      resolve();
    });
  });
}

function writeResult(filename, payload) {
  const temporary = filename + '.tmp';
  fs.writeFileSync(temporary, JSON.stringify(payload), { encoding: 'utf8', flag: 'wx' });
  fs.renameSync(temporary, filename);
}

async function main() {
  const request = JSON.parse(fs.readFileSync(0, 'utf8'));
  const key = conversationKey(request.url);
  if (!key) throw new Error('Invalid ChatGPT conversation URL');

  let context;
  let page;
  let touched = false;
  try {
    context = await chromium.launchPersistentContext(request.profile, {
      channel: 'chrome', headless: false, viewport: null, acceptDownloads: false, chromiumSandbox: true, timeout: 20000,
      ignoreDefaultArgs: ['--password-store=basic', '--use-mock-keychain', '--unsafely-disable-devtools-self-xss-warnings'],
    });
    page = context.pages()[0] ?? await context.newPage();
    const targetMatches = await openConversation(page, request.url);
    if (request.mode === 'read') {
      const message = await readLatest(page, targetMatches, request.output);
      writeResult(request.result, {
        status: 'read', reason: '', role: message.role,
        text: message.text, images: message.images, warnings: message.warnings,
      });
    } else if (request.mode === 'compose') {
      await submit(page, targetMatches, request.text, request.files, () => { touched = true; }, undefined, false);
      writeResult(request.result, { status: 'filled', reason: '' });
      await waitForClose(page, 30 * 60 * 1000);
    } else {
      await submit(page, targetMatches, request.text, request.files, () => { touched = true; });
      writeResult(request.result, { status: 'sent', reason: '' });
      await page.locator(STOP).filter({ visible: true }).first().waitFor({ state: 'hidden', timeout: 45000 })
        .catch(() => {});
    }
  } catch (error) {
    const reason = error instanceof HandoffError ? error.message :
      '浏览器操作未完成。请检查专用 Chrome 窗口、账户状态与网络。';
    const keepOpen = request.mode !== 'read' && Boolean(page && !page.isClosed());
    if (!fs.existsSync(request.result)) {
      writeResult(request.result, { status: touched ? 'uncertain' : 'clean', reason, keep_open: keepOpen });
    }
    if (keepOpen && !page.isClosed()) await new Promise(resolve => page.once('close', resolve));
  } finally {
    await context?.close().catch(() => {});
  }
}

module.exports = { conversationKey, openConversation, submit, readLatest, latestMessage };
if (require.main === module) {
  main().catch(() => { process.exitCode = 1; });
}
