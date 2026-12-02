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

// Cloudflare 的 JS 挑战大多几秒钟自己就过了；以前这里一看到挑战就判“要人工”，
// 于是每次抖动都甩给人。先等它自己过去，等不过去才算真的要人点。
//
// 但“静静等 75 秒”本身就是个体验问题：窗口可能压在别的程序后面，人根本不知道它在等。
// 所以卡住 6 秒就把窗口提到最前，并落一个标记文件，界面据此告诉用户「去点一下」。
let CURRENT_RESULT = '';

function challengeFlag(path, payload) {
  if (!CURRENT_RESULT) return;
  const file = require('path').join(require('path').dirname(CURRENT_RESULT), 'challenge.json');
  try {
    if (payload) require('fs').writeFileSync(file, JSON.stringify(payload));
    else require('fs').rmSync(file, { force: true });
  } catch {
    // 标记只是给人看的，写不进去不能影响投递本身。
  }
}

async function passChallenge(page, timeout = 60000) {
  const started = Date.now();
  const deadline = started + timeout;
  let announced = false;
  while (Date.now() < deadline) {
    // 光看地址栏不够：Cloudflare 现在会挂在 "请稍候…" 上，URL 里却已经没有 __cf_chl 参数，
    // 旧写法会立刻认为“已通过”，然后拿 403 去报错。改成看页面到底能不能用。
    const usable = await page.evaluate(selector => {
      const title = (document.title || '').toLowerCase();
      const shell = /just a moment|请稍候|attention required|verify you are human|验证/.test(title);
      if (document.querySelector(selector)) return true;
      const body = document.body ? document.body.innerText.trim() : '';
      return !shell && body.length > 40;
    }, EDITOR).catch(() => false);
    if (usable) {
      if (announced) challengeFlag('', null);
      return true;
    }
    if (!announced && Date.now() - started > 6000) {
      announced = true;
      // 只提一次窗口，反复抢焦点会打断用户正在做的事。
      await page.bringToFront().catch(() => {});
      challengeFlag('', { at: Date.now(), hint: 'ChatGPT 网页停在人机验证，窗口已提到最前，点一下就好' });
    }
    await page.waitForTimeout(1500).catch(() => {});
  }
  return false;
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
  const mitigated = await response?.headerValue('cf-mitigated');
  if (status >= 400 || mitigated === 'challenge' || challengeAddress(new URL(page.url()))) {
    // 403 往往就是校验页的第一跳，先陪着等，等不过去才算过不去。
    if (!await passChallenge(page, status === 403 ? 75000 : 45000)) {
      throw new HandoffError(status >= 400
        ? 'ChatGPT 要求完成网页验证：网页返回 HTTP ' + status + '，页面停在人机校验。请在保留的 Chrome 窗口完成一次校验。'
        : 'ChatGPT 要求完成网页验证。请查看保留的 Chrome 窗口。');
    }
  }
  const targetMatches = () => conversationKey(page.url(), true) === key;
  try {
    await page.waitForURL(address => conversationKey(address.href, true) === key, { timeout });
  } catch {
    if (challengeAddress(new URL(page.url())) && !await passChallenge(page)) {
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
  // 本轮不带附件时，输入框里别的东西（比如 @ 提到的插件卡片）不算附件，不该拦着发送。
  if (!count) return true;
  const removers = [...form.querySelectorAll(selectors.remove)].filter(button => button.getClientRects().length).length;
  if (removers !== count) return false;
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
  // ChatGPT 上传后会把 png 转成 webp、给重名文件补 (1)，所以只比文件名主干，不比后缀。
  const stem = value => flat(String(value)).replace(/\.[A-Za-z0-9]{1,5}$/, '').toLowerCase();
  return filenames.every(name => [...labels, ...captions]
    .some(value => typeof value === 'string' && value && stem(value).includes(stem(name))));
}

// 只问一件事：现在能不能点发送。按钮在、可点、页面没在生成、框里有本轮正文，就算能发。
function sendableState({ selectors, composer, expected }) {
  const candidates = [...document.querySelectorAll(selectors.editor)].filter(node => node.getClientRects().length &&
    getComputedStyle(node).visibility !== 'hidden');
  const element = candidates.length === 1 ? candidates[0] : null;
  const form = element?.closest(composer);
  if (!form) return false;
  if ([...form.querySelectorAll(selectors.stop)].some(button => button.getClientRects().length &&
    getComputedStyle(button).visibility !== 'hidden')) return false;
  if (form.querySelector('[role="progressbar"], [aria-busy="true"]')) return false;
  const senders = [...form.querySelectorAll(selectors.send)].filter(button => button.getClientRects().length);
  if (senders.length !== 1) return false;
  if (senders[0].disabled || senders[0].getAttribute('aria-disabled') === 'true') return false;
  const raw = element instanceof HTMLTextAreaElement ? element.value : element.innerText;
  const body = String(raw || '').replace(/\s+/g, '');
  if (!body) return false;
  const head = String(expected || '').replace(/\s+/g, '').slice(0, 60);
  return !head || body.includes(head);
}

async function sendable(page, selectors, expected, timeout) {
  try {
    await page.waitForFunction(sendableState, { selectors, composer: COMPOSER, expected }, { timeout });
    return true;
  } catch {
    return false;
  }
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

async function composerDiagnostic(page, selectors, expected, filenames) {
  return page.evaluate(({ selectors, composer, expected, count, filenames }) => {
    const candidates = [...document.querySelectorAll(selectors.editor)].filter(node => node.getClientRects().length &&
      getComputedStyle(node).visibility !== 'hidden');
    const element = candidates.length === 1 ? candidates[0] : null;
    const form = element?.closest(composer);
    if (!element) return { summary: `输入框可见数量异常（${candidates.length}）` };
    if (!form) return { summary: '未识别到输入框所在的发送区域' };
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
    const actual = normalize(element instanceof HTMLTextAreaElement ? element.value : paragraphs.join('\n'));
    const warnings = [];
    if (actual !== normalize(expected)) warnings.push(`正文不一致（页面${actual.length}字，应为${normalize(expected).length}字）`);
    const senders = [...form.querySelectorAll(selectors.send)].filter(button => button.getClientRects().length);
    if (senders.length !== 1) warnings.push(`发送按钮数量异常（${senders.length}）`);
    else if (senders[0].disabled || senders[0].getAttribute('aria-disabled') === 'true') warnings.push('发送按钮不可用');
    if ([...form.querySelectorAll(selectors.stop)].some(button => button.getClientRects().length &&
      getComputedStyle(button).visibility !== 'hidden')) warnings.push('会话仍在生成回复');
    if (form.querySelector('[role="progressbar"], [aria-busy="true"]')) warnings.push('页面仍在上传或处理');
    const formText = form.innerText.replace(/\s+/g, ' ');
    const uploading = (formText.match(/正在处理|正在上传/g) || []).length;
    if (uploading) warnings.push(`仍有 ${uploading} 个附件在上传或处理`);
    const removers = [...form.querySelectorAll(selectors.remove)].filter(button => button.getClientRects().length).length;
    if (removers !== count) warnings.push(`附件计数 ${removers}/${count}`);
    if (count) {
      const labels = [...form.querySelectorAll('[title], img[alt], [aria-label]')]
        .filter(item => !element.contains(item))
        .flatMap(item => [item.getAttribute('title'), item.getAttribute('alt'), item.getAttribute('aria-label')]);
      const captions = [];
      const walker = document.createTreeWalker(form, NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) {
        const node = walker.currentNode;
        if (!element.contains(node) && node.parentElement?.getClientRects().length) captions.push(node.nodeValue.trim());
      }
      const flat = value => value.replace(/\s*[(（]\d+[)）]/g, '').replace(/\u00a0/g, ' ').trim();
      const all = [...labels, ...captions];
      const missing = filenames.filter(name => !all.some(value => typeof value === 'string' && value &&
        flat(value).includes(flat(name))));
      if (missing.length) warnings.push(`缺少附件：${missing.join('、')}`);
    }
    const alerts = [...document.querySelectorAll('[role="alert"]')].filter(item => item.getClientRects().length);
    if (alerts.length) warnings.push(`页面提示：${alerts.map(item => item.innerText.replace(/\s+/g, ' ').trim()).join(' / ')}`);
    return { summary: warnings.join('；') };
  }, { selectors, composer: COMPOSER, expected, count: filenames.length, filenames });
}

async function submit(page, targetMatches, text, files, onMutation, selectors = {
  editor: EDITOR, send: SEND, stop: STOP, remove: REMOVE,
}, commit = true) {
  const editor = page.locator(selectors.editor).filter({ visible: true });
  await editor.waitFor({ state: 'visible', timeout: 15000 }).catch(() => {
    throw new HandoffError('ChatGPT 输入框未就绪。请在专用浏览器中完成登录或网页验证。');
  });
  if (!targetMatches()) throw new HandoffError('当前地址与绑定的 ChatGPT 会话不一致。');
  const quota = await page.evaluate(() => {
    const alerts = [...document.querySelectorAll('[role="alert"]')].filter(item => item.getClientRects().length);
    const hit = alerts.map(item => item.innerText.replace(/\s+/g, ' ').trim())
      .find(text => /文件附件数量限制|附件数量上限|file attachment limit|attachment limit/i.test(text));
    return hit || '';
  });
  if (quota) throw new HandoffError(`ChatGPT 附件配额已满（${quota}）。本轮先不要重复上传，等配额重置后再发。`);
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
    // innerText 会把粘贴后的空行放大，逐字比对会误判，这里只比去掉所有空白后的内容。
    const squash = value => String(value || '').replace(/\s+/g, '');
    const sameText = Boolean(text) && (!before.text.trim() || squash(before.text) === squash(text));
    // 自动模式下框里有残留就交给人核对；只填不发模式下，正文对得上才接着处理旧附件。
    if (commit !== false || !sameText) {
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
  // 就绪判定放宽：发送按钮可见可点、页面不在生成、框里有本轮正文，就发。
  // 不再等「每个附件名都对上」——那个条件一不满足就整条链卡死，只能人工救。
  if (!await sendable(page, selectors, expected, files.length ? 120000 : 45000)) {
    const detail = await composerDiagnostic(page, selectors, expected, filenames);
    throw new HandoffError(`发送按钮一直不可用（${detail.summary || '状态未知'}）。请在 ChatGPT 中核对。`);
  }
  if (!targetMatches()) throw new HandoffError('绑定会话在发送前发生变化。');
  if (!commit) return;
  onMutation();
  const watchSending = (timeout) => page.waitForFunction(({ selectors, composer }) => {
    const candidates = [...document.querySelectorAll(selectors.editor)].filter(node => node.getClientRects().length &&
      getComputedStyle(node).visibility !== 'hidden');
    const element = candidates.length === 1 ? candidates[0] : null;
    const stops = element?.closest(composer)?.querySelectorAll(selectors.stop);
    if (!stops || ![...stops].some(button => button.getClientRects().length &&
      getComputedStyle(button).visibility !== 'hidden')) return false;
    return !(element instanceof HTMLTextAreaElement ? element.value : element.innerText).trim();
  }, { selectors, composer: COMPOSER }, { timeout });
  const clickSend = async () => {
    // 发送按钮偶尔会同时命中多个（新旧界面并存），取第一个可见的，点不动就用回车兜底。
    const target = form.locator(selectors.send).filter({ visible: true }).first();
    const clicked = await target.click({ timeout: 8000 }).then(() => true).catch(() => false);
    if (!clicked) await editor.press('Enter').catch(() => {});
  };
  try {
    await clickSend();
    await watchSending(22000);
  } catch {
    // 附件多、按钮刚活过来的时候第一次点击可能没吃上：再补一次，别直接判死把人推回手动。
    try {
      await clickSend();
      await watchSending(15000);
    } catch {
      throw new HandoffError('已尝试发送，页面未给出可确认的回执。请在 ChatGPT 核对后再操作。');
    }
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
    const oldLayout = marker.hasAttribute('data-message-author-role');
    const container = oldLayout ? marker : marker.parentElement;
    const turn = marker.closest('[data-testid^="conversation-turn-"]') ||
      marker.closest('[data-turn-key]') || container;
    const scope = oldLayout ? container
      : (role === 'user' ? (turn && turn.contains(container) ? turn : container)
        : (container?.parentElement || container));
    const idHolder = marker.closest('[data-message-id]') || scope?.closest('[data-message-id]');
    const searchHolder = marker.closest('[data-chatgpt-search-message-ids]') ||
      container?.closest('[data-chatgpt-search-message-ids]');
    const turnHolder = marker.closest('[data-turn-key]') || container?.closest('[data-turn-key]');
    const testidHolder = marker.closest('[data-testid^="conversation-turn-"]') ||
      container?.closest('[data-testid^="conversation-turn-"]');
    const searchId = (searchHolder?.getAttribute('data-chatgpt-search-message-ids') || '')
      .trim().split(/\s+/).filter(Boolean)[0] || '';
    const messageId = idHolder?.getAttribute('data-message-id') || searchId ||
      turnHolder?.getAttribute('data-turn-key') ||
      testidHolder?.getAttribute('data-testid') || '';
    const clean = root => {
      const clone = root.cloneNode(true);
      for (const node of clone.querySelectorAll(
        'button, svg, script, style, [data-conversation-role], [data-message-author-role], [data-testid="chatgpt-writing-block"]')) {
        node.remove();
      }
      const host = document.createElement('div');
      host.style.cssText = 'position:absolute;left:-10000px;top:0;width:800px;';
      host.appendChild(clone);
      document.body.appendChild(host);
      const text = clone.innerText || '';
      host.remove();
      return text.replace(/\r\n?/g, '\n').replace(/\u00a0/g, ' ').trim();
    };
    const writing = [...scope.querySelectorAll('[data-testid="chatgpt-writing-block"]')]
      .map(node => (node.getAttribute('data-markdown-copy-text') || '').replace(/\r\n?/g, '\n').trim())
      .filter(Boolean);
    const bubble = scope.querySelector('[data-user-message-bubble]');
    const candidates = [...scope.querySelectorAll('.markdown, [data-markdown-text-style]')]
      .filter(visible);
    const markdowns = candidates.filter(node => !candidates.some(other => other !== node && other.contains(node)));
    if (scope?.matches?.('.markdown, [data-markdown-text-style]')) markdowns.unshift(scope);
    let text;
    if (writing.length) {
      text = writing.join('\n\n');
    } else if (role === 'user' && bubble) {
      text = (bubble.innerText || '').replace(/\r\n?/g, '\n').replace(/\u00a0/g, ' ').trim();
    } else {
      text = clean(markdowns[0] || scope);
    }
    const imageScope = container?.parentElement || turn || scope;
    let sources = [...imageScope.querySelectorAll('img')];
    if (!sources.length && turn) {
      sources = [...turn.querySelectorAll('img')]
        .filter(node => !node.closest('[data-user-message-bubble]'));
    }
    sources = sources
      .filter(img => {
        const box = img.getBoundingClientRect();
        return (box.width >= 64 && box.height >= 64) || (img.naturalWidth >= 64 && Boolean(img.alt));
      })
      .map(img => img.currentSrc || img.src)
      .filter(source => source && !source.startsWith('data:'));
    return { role, text, images: [...new Set(sources)], message_id: messageId };
  });
}

function sniffType(base64) {
  const head = Buffer.from(base64.slice(0, 24), 'base64');
  const hex = head.toString('hex');
  if (hex.startsWith('89504e470d0a1a0a')) return 'image/png';
  if (hex.startsWith('ffd8ff')) return 'image/jpeg';
  if (hex.startsWith('474946')) return 'image/gif';
  if (hex.startsWith('52494646') && hex.slice(16, 24) === '57454250') return 'image/webp';
  if (hex.startsWith('424d')) return 'image/bmp';
  if (hex.startsWith('49492a00') || hex.startsWith('4d4d002a')) return 'image/tiff';
  return null;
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

async function expandLatest(page) {
  const markers = page.locator(MESSAGE).filter({ visible: true });
  if (!await markers.count().catch(() => 0)) return;
  const last = markers.last();
  const role = await last.getAttribute('data-conversation-role') ||
    await last.getAttribute('data-message-author-role') || '';
  if (role !== 'assistant') return;
  const container = last.locator('xpath=..');
  for (let round = 0; round < 3; round++) {
    const more = container.locator('button, [role="button"]')
      .filter({ hasText: /显示更多|Show more/i });
    if (!await more.count().catch(() => 0)) break;
    const target = more.last();
    if (!await target.isVisible().catch(() => false)) break;
    await target.click({ timeout: 3000 }).catch(() => {});
    await page.waitForTimeout(700);
  }
}

function stillGenerating(page) {
  return page.evaluate(() => Boolean(
    document.querySelector('[data-testid="stop-button"]')
    || document.querySelector('button[aria-label="停止生成"], button[aria-label="Stop streaming"]')
    || document.querySelector('.result-streaming')
    || document.querySelector('[data-message-author-role="assistant"] [class*="streaming"]')
  )).catch(() => false);
}

async function settledMessage(page, { quiet = 4500, total = 180000 } = {}) {
  const deadline = Date.now() + total;
  let last = null;
  let since = Date.now();
  let key = '';
  while (Date.now() < deadline) {
    const current = await latestMessage(page);
    const busy = await stillGenerating(page);
    const next = current
      ? `${current.message_id}|${current.role}|${current.text.length}|${current.images.length}` : '';
    if (next && next === key && !busy) {
      if (Date.now() - since >= quiet) return { message: current, timedOut: false };
    } else {
      key = next;
      last = current;
      since = Date.now();
    }
    await page.waitForTimeout(700);
  }
  return { message: last, timedOut: true };
}

async function readLatest(page, targetMatches, folder) {
  await page.locator(MESSAGE).filter({ visible: true }).first().waitFor({ state: 'visible', timeout: 30000 })
    .catch(() => {
      throw new HandoffError('绑定的 ChatGPT 会话中还没有可读取的消息。');
    });
  const stop = page.locator(STOP).filter({ visible: true }).first();
  if (await stop.isVisible().catch(() => false)) {
    await stop.waitFor({ state: 'hidden', timeout: 90000 }).catch(() => {});
  }
  if (!targetMatches()) throw new HandoffError('ChatGPT 页面离开了绑定会话。请查看保留的 Chrome 窗口。');
  await expandLatest(page);
  let message = null;
  const { message: settled, timedOut } = await settledMessage(page);
  if (settled && (settled.text.trim() || settled.images.length)) {
    if (timedOut) {
      throw new HandoffError('ChatGPT 这条回复还在增长，没有等到稳定版本。请稍后重试读取。');
    }
    await expandLatest(page);
    message = (await latestMessage(page)) || settled;
  }
  if (!message) {
    message = (await latestMessage(page)) || null;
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
      // 服务端声明的类型可能和真字节不一致（ChatGPT 会把上传的 GIF 转成单帧 PNG 却仍报 image/gif），
      // 以真字节为准，否则会存出一个“名字叫 .gif、打开只有一帧”的文件。
      const suffix = imageSuffix(sniffType(payload.base64) || payload.type, source);
      if (!suffix) throw new Error('图片格式不受支持');
      const name = `chatgpt-image-${String(index + 1).padStart(2, '0')}${suffix}`;
      fs.writeFileSync(path.join(folder, name), Buffer.from(payload.base64, 'base64'));
      images.push(name);
    } catch (error) {
      warnings.push(`图片 ${index + 1} · ${error instanceof Error ? error.message : '无法读取图片'}`);
    }
  }
  return {
    role: message.role, text: message.text, images, warnings,
    message_id: message.message_id || '',
  };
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

async function bootstrap(page, request) {
  await page.goto(HOME, { waitUntil: 'domcontentloaded', timeout: 30000 }).catch(() => {
    throw new HandoffError('ChatGPT 首页未能打开。请检查专用 Chrome 窗口和网络。');
  });
  if (challengeAddress(new URL(page.url())) && !await passChallenge(page)) {
    throw new HandoffError('ChatGPT 要求完成网页验证。请查看保留的 Chrome 窗口。');
  }
  const editor = page.locator(EDITOR).filter({ visible: true });
  await editor.waitFor({ state: 'visible', timeout: 25000 }).catch(() => {
    throw new HandoffError('ChatGPT 首页输入框不可用，请先在专用 Chrome 完成登录。');
  });
  const newChat = page.getByRole('button', { name: /^(new chat|新对话|新聊天)$/i }).first();
  if (await newChat.isVisible().catch(() => false)) await newChat.click({ timeout: 7000 }).catch(() => {});
  const targetMatches = () => true;
  await submit(page, targetMatches, request.text, request.files || [], () => {}, undefined, true);
  try {
    await page.waitForURL(address => conversationKey(address.href, true) !== null, { timeout: 60000 });
  } catch {
    throw new HandoffError('首条消息已发送，但没有拿到 /c/<uuid> 对话地址，未保存立项。');
  }
  const url = page.url();
  if (request.meta) {
    fs.mkdirSync(path.dirname(request.meta), { recursive: true });
    fs.writeFileSync(request.meta, JSON.stringify({ url, at: Date.now() }), 'utf8');
  }
  try {
    const message = await readLatest(page, targetMatches, request.output);
    writeResult(request.result, {
      status: 'bootstrapped', reason: '', url, role: message.role,
      message_id: message.message_id, text: message.text,
      images: message.images, warnings: message.warnings,
    });
  } catch (error) {
    writeResult(request.result, {
      status: 'bootstrapped_no_reply', reason: error instanceof Error ? error.message : '未读到回复',
      url, role: 'assistant', message_id: '', text: '', images: [], warnings: [],
    });
  }
}

async function ask(page, request) {
  const key = conversationKey(request.url);
  if (!key) throw new HandoffError('保存的 ChatGPT 会话地址无效。');
  const targetMatches = await openConversation(page, request.url);
  await submit(page, targetMatches, request.text, request.files || [], () => {}, undefined, true);
  const message = await readLatest(page, targetMatches, request.output);
  writeResult(request.result, {
    status: 'ask', reason: '', url: page.url(), role: message.role,
    message_id: message.message_id, text: message.text,
    images: message.images, warnings: message.warnings,
  });
}

async function probeMessage(page, needle) {
  // 只回答一个问题：会话里有没有一条用户消息，开头就是这次要发的那段正文。
  // 有 → 其实已经发出去了，别再去问人；没有 → 可以放心重发。
  const target = String(needle || '').replace(/\s+/g, ' ').trim();
  if (!target) return null;
  // 刚打开会话时消息还没渲染完，先等骨架出来再找，否则永远判“没发出去”。
  await page.waitForSelector(MESSAGE, { timeout: 20000 }).catch(() => {});
  await page.evaluate(() => {
    const main = document.querySelector('main') || document.scrollingElement;
    if (main) main.scrollTop = main.scrollHeight;
  }).catch(() => {});
  await page.waitForTimeout(600).catch(() => {});
  return page.evaluate((wanted) => {
    const visible = node => node.getClientRects().length > 0;
    const markers = [...document.querySelectorAll('[data-message-author-role="user"], [data-conversation-role="user"]')]
      .filter(visible)
      // 输入框里正在编辑的草稿也会被当成 user 消息，必须排掉，否则「没发出去」会被判成「已经发了」。
      .filter(node => !node.closest('form, [data-testid="composer-root"], [data-testid="composer"], #thread-bottom'));
    const squash = text => (text || '').replace(/\s+/g, ' ').trim();
    for (let index = markers.length - 1; index >= 0; index -= 1) {
      const marker = markers[index];
      const turn = marker.closest('[data-testid^="conversation-turn-"]') ||
        marker.closest('[data-turn-key]');
      if (!turn) continue;
      const text = squash(turn.innerText);
      if (text.includes(wanted)) {
        const holder = marker.closest('[data-message-id]') || turn.closest('[data-message-id]');
        return { found: true, message_id: holder?.getAttribute('data-message-id') || '' };
      }
    }
    return { found: false, message_id: '' };
  }, target);
}

async function main() {
  const request = JSON.parse(fs.readFileSync(0, 'utf8'));
  CURRENT_RESULT = request.result || '';
  const key = request.mode === 'bootstrap' ? null : conversationKey(request.url);
  if (request.mode !== 'bootstrap' && !key) throw new Error('Invalid ChatGPT conversation URL');

  let context;
  let page;
  let touched = false;
  try {
    context = await chromium.launchPersistentContext(request.profile, {
      channel: 'chrome', headless: false, viewport: null, acceptDownloads: false, chromiumSandbox: true, timeout: 20000,
      ignoreDefaultArgs: ['--password-store=basic', '--use-mock-keychain', '--unsafely-disable-devtools-self-xss-warnings', '--enable-automation'],
      args: ['--disable-blink-features=AutomationControlled', '--no-default-browser-check'],
    });
    page = context.pages()[0] ?? await context.newPage();
    if (request.mode === 'bootstrap') {
      await bootstrap(page, request);
    } else if (request.mode === 'ask') {
      await ask(page, request);
    } else if (request.mode === 'open') {
      // 只把会话摆到人面前：过验证、看状态都行，什么都别提交，也别自动关。
      // 关键：这个窗口必须独占 profile，否则下一次投递会再开一个同 profile 的浏览器，
      // 两边抢同一份 cookie，验证就永远过不去、无限重弹。
      await page.goto(request.url, { waitUntil: 'domcontentloaded', timeout: 30000 }).catch(() => {});
      const dir = require('path').dirname(request.result);
      const usableFile = require('path').join(dir, 'usable.json');
      const stopFile = require('path').join(dir, 'close.now');
      const deadline = Date.now() + 30 * 60 * 1000;
      let usable = false;
      while (Date.now() < deadline) {
        usable = await page.evaluate(selector => {
          const title = (document.title || '').toLowerCase();
          const shell = /just a moment|请稍候|attention required|verify you are human|验证/.test(title);
          if (document.querySelector(selector)) return true;
          const body = document.body ? document.body.innerText.trim() : '';
          return !shell && body.length > 40;
        }, EDITOR).catch(() => false);
        try {
          require('fs').writeFileSync(usableFile, JSON.stringify({ usable, at: Date.now() }));
        } catch {}
        if (require('fs').existsSync(stopFile)) break;
        await page.waitForTimeout(1000);
      }
      challengeFlag('', null);
      writeResult(request.result, { status: 'opened', reason: '', usable, keep_open: false });
    } else {
      const targetMatches = await openConversation(page, request.url);
      if (request.mode === 'read') {        const message = await readLatest(page, targetMatches, request.output);
        writeResult(request.result, {
          status: 'read', reason: '', role: message.role, message_id: message.message_id,
          text: message.text, images: message.images, warnings: message.warnings,
        });
      } else if (request.mode === 'probe') {
        const hit = await probeMessage(page, request.needle);
        writeResult(request.result, {
          status: 'probe', reason: '', found: Boolean(hit?.found),
          message_id: hit?.message_id || '',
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
    }
  } catch (error) {
    const detail = error instanceof Error ? error.message.split('\n')[0].slice(0, 300) : '';
    const reason = error instanceof HandoffError ? error.message :
      `浏览器操作未完成：${detail || '未知原因'}。请检查专用 Chrome 窗口、账户状态与网络。`;
    // 自动段（bootstrap/ask）不等待人工关闭窗口，否则一次卡住会拖满整轮超时。
    // 投递（send）失败也一律关窗：留一个占着 profile 的窗口，下一次就会再开一个抢同一份 cookie，
    // 验证就会无限重弹。
    const keepOpen = !['read', 'probe', 'send'].includes(request.mode) && Boolean(page && !page.isClosed());
    if (!fs.existsSync(request.result)) {
      writeResult(request.result, { status: touched ? 'uncertain' : 'clean', reason, keep_open: keepOpen });
    }
    // 自动段（bootstrap/ask）不等待人工关闭窗口，否则一次卡住会拖满整轮超时。
    const handoff = request.mode === 'compose' || request.mode === 'send';
    if (keepOpen && handoff && !page.isClosed()) await new Promise(resolve => page.once('close', resolve));
  } finally {
    await context?.close().catch(() => {});
  }
}

module.exports = { conversationKey, openConversation, submit, readLatest, latestMessage, bootstrap, ask };
if (require.main === module) {
  main().catch(() => { process.exitCode = 1; });
}
