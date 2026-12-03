/* AI 协同中转 · 统一界面（桌面与手机共用） */
(() => {
  const KEY = new URLSearchParams(location.search).get('k') || '';
  const $ = (sel) => document.querySelector(sel);
  // 页面上只剩两个视图：看板是主界面，任务页从卡片进去、再退回来。
  const views = {
    board: $('#view-board'), task: $('#view-task'),
  };
  let S = null;
  let tab = 'board';
  let busy = false;

  const esc = (text) => String(text ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const url = (path) => (KEY ? `${path}${path.includes('?') ? '&' : '?'}k=${encodeURIComponent(KEY)}` : path);

  let toastTimer = 0;

  /* ---------- 深浅色：跟着系统默认，手动切过就记住 ---------- */
  const THEME_KEY = 'relay-theme';
  function applyTheme(name) {
    const dark = name === 'dark';
    document.documentElement.dataset.theme = dark ? 'dark' : 'light';
    const button = $('#theme');
    if (button) {
      button.textContent = dark ? '☀️' : '🌙';
      button.title = dark ? '切到浅色' : '切到深色';
    }
  }

  function initialTheme() {
    let saved = '';
    try { saved = localStorage.getItem(THEME_KEY) || ''; } catch (e) { saved = ''; }
    if (saved === 'dark' || saved === 'light') return saved;
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }

  function toggleTheme() {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem(THEME_KEY, next); } catch (e) { /* 隐私模式写不了就算了 */ }
    applyTheme(next);
    return next;
  }

  applyTheme(initialTheme());

  function toast(text) {
    const el = $('#toast');
    el.textContent = text;
    el.classList.add('on');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('on'), 2600);
  }

  async function api(path, body) {
    const options = body === undefined ? { credentials: 'same-origin' }
      : { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body) };
    const response = await fetch(url(path), options);
    let data = {};
    try { data = await response.json(); } catch (e) { data = { ok: false, error: '返回不是 JSON' }; }
    if (!response.ok || data.ok === false) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  }

  async function act(cmd, payload = {}, okText = '') {
    if (busy) return null;
    busy = true;
    try {
      const result = await api('/act', { cmd, payload });
      if (result.queued) {
        /* 桌面线程正忙（投递 / 读回复），命令已排队。说清楚，别让人以为按钮坏了。 */
        toast('已排队，等当前动作结束就生效');
        setTimeout(refresh, 2500);
        return result;
      }
      if (result.state) { S = result.state; paint(); }
      if (result.data && result.data.notice) toast(result.data.notice);
      if (okText) toast(okText);
      if (result.data && cmd === 'export') download(result.data);
      return result;
    } catch (error) {
      toast(error.message || '操作失败');
      return null;
    } finally {
      busy = false;
    }
  }

  function download(data) {
    const bytes = Uint8Array.from(atob(data.data), (c) => c.charCodeAt(0));
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([bytes], { type: 'application/zip' }));
    link.download = data.name || 'export.zip';
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 4000);
  }

  /* ---------- 看板（故事是卡，切片是卡里的子任务） ---------- */
  const TYPE = { story: ['US', 'us'], slice: ['SL', 'sl'], workflow: ['WF', 'wf'] };
  const ui = { q: '', wf: '', open: new Set() };
  const STATUS = { backlog: '需求池', design: '方案设计', ready: '待执行', running: '执行中',
    review: '待验收', done: '已完成' };
  const STATUS_SHORT = { backlog: '需求池', design: '设计', ready: '待执行', running: '执行中',
    review: '待验收', done: '完成' };

  /* 显示用 id：老卡片的 id 没带项目前缀（US-01 / SL-08），跨项目看起来全是同号。
     这里按项目补上前缀，只影响显示；按钮带的还是库里那个真 id。 */
  function displayId(id, workflow) {
    const text = String(id || '');
    const prefix = workflow ? `${String(workflow).slice(0, 8)}-` : '';
    return prefix && text && !text.startsWith(prefix) ? prefix + text : text;
  }

  function sliceRow(s, workflow) {
    const id = esc(displayId(s.id, workflow));
    const acts = [];
    const payload = (o) => `data-cmd="item" data-id="${esc(s.id)}" data-payload='${JSON.stringify(o)}'`;
    if (s.task_paused) {
      // 这张卡上还挂着一条没结束的任务：先切到这个项目再带去任务页，别让人自己找。
      acts.push(`<button class="ghost xs warn" data-cmd="taskof" data-wf="${esc(workflow)}">任务暂停</button>`);
    } else if (s.blocked) acts.push(`<button class="ghost xs" ${payload({ unblock: true })}>解除</button>`);
    else if (s.status === 'design') acts.push(`<button class="ghost xs ok" ${payload({ status: 'ready' })}>批准</button>`);
    else if (s.status === 'ready') acts.push(`<button class="ghost xs ok" ${payload({ status: 'running' })}>开始</button>`);
    else if (s.status === 'running') acts.push(`<button class="ghost xs" ${payload({ status: 'review' })}>提验收</button>`);
    else if (s.status === 'review') {
      acts.push(`<button class="ghost xs ok" ${payload({ status: 'done' })}>通过</button>`);
      acts.push(`<button class="ghost xs danger" ${payload({ status: 'ready' })}>退回</button>`);
    } else if (s.status === 'done') {
      acts.push(`<button class="ghost xs" ${payload({ status: 'review' })}>重开</button>`);
    }
    return `<div class="sub${s.blocked ? ' blocked' : ''}" data-cmd="taskof" data-wf="${esc(workflow)}" title="点开这条任务详情">
      <span class="sid">${id}</span>
      <span class="st" title="${esc(s.title)}">${esc(s.title)}</span>
      ${s.executor_label ? `<span class="ex" title="执行端">${esc(s.executor_label)}</span>` : ''}
      <span class="sp ${esc(s.status)}">${esc(STATUS_SHORT[s.status] || s.status_label || '')}</span>
      ${acts.join('')}
    </div>`;
  }

  function storyCard(c) {
    const id = displayId(c.id, c.workflow);
    const prio = `<span class="tag ${String(c.priority || 'p1').toLowerCase()}">${esc(c.priority || '')}</span>`;
    const total = c.children || 0;
    const done = c.children_done || 0;
    const pct = total ? Math.round((done / total) * 100) : 0;
    const open = ui.open.has(String(c.id));
    const acts = [];
    if (c.archivable) acts.push(`<button class="ghost xs" data-cmd="item" data-id="${esc(c.id)}" data-payload='{"archive":true}'>归档</button>`);
    if (total) acts.push(`<button class="ghost xs" data-cmd="fold" data-id="${esc(c.id)}">${open ? '收起切片' : '展开切片'}</button>`);
    return `<div class="bcard${c.blocked ? ' blocked' : ''}${total && done === total ? ' done' : ''}">
      <div class="tags"><span class="tag us">US</span>${prio}<span class="id">${esc(id)}</span></div>
      <div class="t">${esc(c.title || '未命名卡片')}</div>
      ${total ? `<div class="prog"><i style="width:${pct}%"></i></div>
        <div class="m">切片 ${done}/${total}</div>` : '<div class="m">尚未拆分</div>'}
      ${c.blocked ? `<div class="why">阻塞：${esc(c.blocked_reason || '需要人工')}</div>` : ''}
      <div class="acts">${acts.join('')}</div>
      ${open && total ? `<div class="subs">${(c.slices || []).map((s) => sliceRow(s, c.workflow)).join('')}</div>` : ''}
      <div class="wf">${esc(c.workflow_name || '')}${c.executor_label ? ` · <span class="ex">${esc(c.executor_label)}</span>` : ''}</div>
    </div>`;
  }

  /* ---------- 看板：一个项目一条泳道，三段全泳道对齐 ----------
     故事在泳道里右移；切片只在卡里展开。项目只换灯、不换位置，
     所以一次任务抖动不会再让三层卡片一起横跳。 */
  const FOLD_KEY = 'relay-folded-lanes';
  const STAGE = { you: '等你', run: '在跑', queue: '排产', plan: '立项', done: '收口' };
  const STAGE_RANK = { you: 0, run: 1, queue: 2, plan: 3, done: 4 };
  const STAGE_DOT = { you: 'var(--review)', run: 'var(--running)', queue: 'var(--ready)', plan: 'var(--backlog)', done: 'var(--done)' };

  function folded() {
    if (ui.folded) return ui.folded;
    let saved = [];
    try { saved = JSON.parse(localStorage.getItem(FOLD_KEY) || '[]'); } catch (e) { saved = []; }
    ui.folded = new Set(Array.isArray(saved) ? saved : []);
    return ui.folded;
  }

  function saveFolded() {
    try { localStorage.setItem(FOLD_KEY, JSON.stringify([...folded()])); } catch (e) { /* 隐私模式写不了就算了 */ }
  }

  function ageText(seconds) {
    const s = Math.max(0, Math.round(seconds || 0));
    if (s >= 86400) return `${Math.floor(s / 86400)} 天`;
    if (s >= 3600) return `${Math.floor(s / 3600)} 小时`;
    if (s >= 60) return `${Math.floor(s / 60)} 分`;
    return '刚刚';
  }

  /* 项目状态由它自己的故事汇总：没人要你出手、也没在跑，就是排产；故事全完就是收口。 */
  function laneModel(cards, flows) {
    return flows.map((f) => {
      const mine = cards.filter((c) => c.workflow === f.workflow);
      const done = mine.filter((c) => c.status === 'done');
      const design = mine.filter((c) => c.status === 'design');
      const running = mine.filter((c) => c.status === 'running');
      const review = mine.filter((c) => c.status === 'review');
      const todo = mine.filter((c) => c.status === 'backlog' || c.status === 'design' || c.status === 'ready');
      const stuck = mine.filter((c) => c.blocked || c.task_paused);
      const busy = /^(web_running|cli_running|executing|planning|reviewing|pending)$/.test(String(f.state || ''));
      let stage = 'queue';
      // 故事都归档了也算收口；跑过但没故事、停下来的，是等你定返工还是收口，不是“立项”。
      if (!mine.length) {
        if (f.state === 'accepted') stage = 'done';
        else if (f.state === 'stopped' || f.state === 'paused' || f.state === 'failed' || f.attention) stage = 'you';
        else stage = 'plan';
      }
      else if (done.length === mine.length) stage = 'done';
      else if (f.attention || f.blocked || stuck.length || design.length) stage = 'you';
      else if (running.length || busy) stage = 'run';
      const marks = (stuck.length ? stuck : design).map((c) => Number(c.updated || c.created || 0)).filter(Boolean);
      return { flow: f, mine, done, design, running, review, todo, stuck, stage,
        since: marks.length ? Math.min(...marks) : Number(f.since || 0) };
    });
  }

  /* 卡上这句要跟切片对得上：故事自己那个 status 是汇总值，写死“在进行”会跟列的语义打架。 */
  function slicePhase(c) {
    const kids = (c.slices || []).map((s) => s.status);
    if (kids.includes('review')) return '待验收';
    if (kids.includes('running')) return '执行中';
    if (kids.includes('ready')) return '待执行';
    if (kids.includes('design')) return '待批准设计';
    return '待拆';
  }

  function laneCard(c) {
    const total = c.children || 0;
    const done = c.children_done || 0;
    const pct = total ? Math.round((done / total) * 100) : 0;
    const open = ui.open.has(String(c.id));
    const need = c.blocked || c.task_paused;
    const acts = [];
    if (total) acts.push(`<button class="ghost xs" data-cmd="fold" data-id="${esc(c.id)}">${open ? '收起切片' : '展开切片'}</button>`);
    if (c.archivable) acts.push(`<button class="ghost xs" data-cmd="item" data-id="${esc(c.id)}" data-payload='{"archive":true}'>归档</button>`);
    return `<div class="lcard${need ? ' need' : ''}${open ? ' open' : ''}" data-cmd="taskof" data-wf="${esc(c.workflow)}" title="点开这条任务详情">
      <div class="lc-top">
        <span class="tag ${String(c.priority || 'p1').toLowerCase()}">${esc(c.priority || '')}</span>
        <span class="lc-t" title="${esc(c.title || '')}">${esc(c.title || '未命名卡片')}</span>
        ${need ? '<span class="needflag">需你</span>' : ''}
        <span class="lc-go">详情 ›</span>
      </div>
      <div class="lc-meta">
        <span>${total ? `SL ${done}/${total}` : '未拆'}</span>
        <span class="lc-bar"><i style="width:${pct}%"></i></span>
        <span>${!total ? '待拆成切片' : done === total ? '全过' : slicePhase(c)}</span>
      </div>
      ${c.blocked ? `<div class="lc-why">阻塞：${esc(c.blocked_reason || '需要人工')}</div>` : ''}
      ${acts.length ? `<div class="lc-acts">${acts.join('')}</div>` : ''}
      ${open && total ? `<div class="lc-subs">${(c.slices || []).map((s) => sliceRow(s, c.workflow)).join('')}</div>` : ''}
    </div>`;
  }

  function laneCells(lane) {
    const cell = (list) => (list.length
      ? `<div class="lcards">${list.map(laneCard).join('')}</div>`
      : '<div class="lempty">—</div>');
    return `<div class="lbody">
      <div class="lcell">${cell(lane.todo)}</div>
      <div class="lcell">${cell(lane.running)}</div>
      <div class="lcell">${cell(lane.review)}</div>
    </div>`;
  }

  function designIds(lane) {
    const ids = [];
    lane.design.forEach((c) => {
      const kids = (c.slices || []).filter((s) => s.status === 'design').map((s) => s.id);
      if (kids.length) ids.push(...kids); else ids.push(c.id);
    });
    return ids;
  }

  function laneAction(lane, small) {
    const cls = small ? 'sm' : 'sm primary';
    if (lane.stage === 'you' && lane.design.length) {
      return `<button class="${cls}" data-cmd="approveall" data-ids='${JSON.stringify(designIds(lane))}'>批准 ${lane.design.length} 份设计</button>`;
    }
    if (lane.stage === 'you') {
      return `<button class="sm" data-cmd="taskof" data-wf="${esc(lane.flow.workflow)}">去处理</button>`;
    }
    if (lane.stage === 'run' || lane.stage === 'queue') {
      return `<button class="sm" data-cmd="taskof" data-wf="${esc(lane.flow.workflow)}">看任务</button>`;
    }
    if (lane.stage === 'plan') {
      return `<button class="sm" data-cmd="go" data-tab="setup">继续立项</button>`;
    }
    return '';
  }

  function laneHtml(lane) {
    const f = lane.flow;
    // 一条故事都没有的泳道（全归档了）没必要展开三段空格子，行头说清就够。
    const shut = folded().has(f.workflow) || !lane.mine.length;
    const total = lane.mine.length;
    const dots = lane.mine.slice(0, 12).map((c) => `<i class="${c.status === 'done' ? 'on' : ''}"></i>`).join('');
    const execs = (S.executors || []).map((e) => `<option value="${esc(e.kind)}"${e.kind === f.executor ? ' selected' : ''}>${esc(e.label)}</option>`).join('');
    const meta = `${stateText(f.state)}${f.round ? ` · 第 ${f.round} 轮` : ''}`;
    return `<section class="lane s-${lane.stage}">
      <header class="laneh">
        <span class="dot" style="background:${STAGE_DOT[lane.stage]}"></span>
        <b class="lanen">${esc(f.workflow_name || f.title || '')}</b>
        <span class="pill ${lane.stage === 'you' ? 'warn' : 'mute'}">${STAGE[lane.stage]}</span>
        ${execs ? `<select class="laneex" data-wfexec="${esc(f.workflow)}" title="换这个项目的执行端">${execs}</select>` : `<span class="pill mute">${esc(f.executor_label || '')}</span>`}
        <span class="laneprog" title="已完成 ${lane.done.length}/${total} 个故事">${lane.done.length}/${total}<span class="pd">${dots}</span></span>
        <span class="lanemeta" title="${esc(f.blocked_reason || '')}">${esc(meta)}</span>
        <div class="grow"></div>
        ${laneAction(lane)}
        <button class="ghost xs" data-cmd="cancelwf" data-id="${esc(f.workflow)}" title="取消整个项目：没做完的卡全部收起，不再排队">取消</button>
        <button class="ghost xs" data-cmd="foldlane" data-id="${esc(f.workflow)}" title="${shut ? '展开这条泳道' : '收起这条泳道'}">${shut ? '▸' : '▾'}</button>
      </header>
      ${shut ? '' : laneCells(lane)}
    </section>`;
  }

  function inboxWhy(lane) {
    if (lane.design.length) return `${lane.design.length} 份设计等你批准`;
    if (lane.stuck.length) return lane.stuck[0].blocked_reason || '任务暂停，等你决定';
    if (lane.flow.blocked) return lane.flow.blocked_reason || '等你决定';
    return '等你处理';
  }

  function inboxHtml(lanes) {
    const list = lanes.filter((l) => l.stage === 'you').sort((a, b) => a.since - b.since);
    if (!list.length) return '';
    const now = Date.now() / 1000;
    return `<div class="inbox">
      <header>你的待办 · ${list.length}<span>按卡最后变动时间，最老的在上面</span></header>
      ${list.map((l) => `<div class="itask">
        <span class="iage">${esc(l.since ? ageText(now - l.since) : '已停')}</span>
        <b>${esc(l.flow.workflow_name || '')}</b>
        <span class="iwhy">${esc(inboxWhy(l))}</span>
        ${laneAction(l, true)}
      </div>`).join('')}
    </div>`;
  }

  /* ---------- 耗时统计 ---------- */
  const TIMING_STATE = {
    pending: '排队', planning: '等方案', draft: '待发', executing: '执行中',
    cli_running: '等 CLI', web_running: '等网页端', reviewing: '待审阅',
    cli_unknown: '待核对', paused: '暂停', accepted: '已验收', stopped: '已停止', failed: '失败',
  };

  function durText(sec) {
    const s = Math.max(0, Math.round(sec || 0));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m${String(s % 60).padStart(2, '0')}s`;
    return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, '0')}m`;
  }

  function timingHtml() {
    const t = S && S.timing;
    if (!t || !t.rows || !t.rows.length) return '';
    const groups = (t.items || []).map((it) => {
      const mine = t.rows.filter((r) => (r.item || '未挂故事') === it.id);
      const body = mine.map((r) => `<tr>
          <td>${esc(displayId(r.id, t.id))}</td>
          <td>${esc(String(r.title || '').slice(0, 42))}</td>
          <td>${esc(TIMING_STATE[r.state] || r.state)}</td>
          <td>${durText(r.seconds)}</td>
          <td>${durText(r.executor)}</td>
          <td>${durText(r.review)}</td>
          <td><button class="ghost xs" data-cmd="open_output" data-id="${esc(r.id)}">目录</button></td></tr>`).join('');
      return `<details class="tim" ${mine.some((r) => r.running) ? 'open' : ''}>
        <summary><b>${esc(it.title || '未挂故事')}</b>
          <span class="muted">${durText(it.seconds)} · ${it.done}/${it.tasks} 个任务 · 执行 ${durText(it.executor)} · 审阅 ${durText(it.review)}</span></summary>
        <table><thead><tr><th>任务</th><th>目标</th><th>状态</th><th>总耗时</th><th>执行</th><th>审阅</th><th>目录</th></tr></thead>
        <tbody>${body}</tbody></table>
      </details>`;
    }).join('');
    return `<div class="card">
        <div class="row">
          <div class="grow"><h2 style="margin:0 0 4px">耗时统计</h2>
            <div class="muted">当前项目 ${durText(t.seconds)} · 日历跨度 ${durText(t.span)} · ${t.tasks} 个任务（${t.running} 个在跑）· 执行 ${durText(t.executor)} · 审阅 ${durText(t.review)}</div>
            ${historyLine()}</div>
          <button class="sm" data-cmd="settle" data-id="${esc(t.id || 'all')}">结算界面 →</button>
        </div>
        <div style="margin-top:10px">${groups}</div>
      </div>`;
  }

  function historyLine() {
    const h = (S && S.settlements) || {};
    if (!h.count) return '';
    return `<div class="muted">历史 ${h.count} 个项目（收口/归档 ${h.closed}）· 累计 ${durText(h.seconds)} · 执行 ${durText(h.executor)} · 审阅 ${durText(h.review)}　<button class="ghost xs" data-cmd="settle" data-id="all">全部项目 ↗</button></div>`;
  }

  /* ---------- 结算界面：一屏看完一个项目（或全部历史）的账 ---------- */
  const settleUi = { open: '', detail: {}, loading: '' };

  function openSettle(id) {
    const key = id || 'all';
    settleUi.open = key;
    paintSettle();
    if (key === 'all' || settleUi.detail[key]) return;
    settleUi.loading = key;
    paintSettle();
    act('settle', { id: key }).then((result) => {
      const data = result && result.data && result.data.settlement;
      if (data && data.id) settleUi.detail[data.id] = data;
      settleUi.loading = '';
      paintSettle();
    });
  }

  function closeSettle() {
    settleUi.open = '';
    paintSettle();
  }

  function donut(executor, review, wait, center, label) {
    const t = (executor + review + wait) || 1;
    const a = (executor / t) * 100;
    const b = a + (review / t) * 100;
    return `<div class="sdonut" style="background:conic-gradient(#51ad86 0 ${a}%, #da6b7a ${a}% ${b}%, #aab6c8 ${b}% 100%)">
        <div class="dc"><b>${esc(center)}</b><span>${esc(label)}</span></div></div>`;
  }

  function legend(executor, review, wait) {
    return `<div class="slegend">
      <div class="k"><i class="dot seg-exec"></i>执行 <b>${durText(executor)}</b></div>
      <div class="k"><i class="dot seg-review"></i>审阅 <b>${durText(review)}</b></div>
      <div class="k"><i class="dot seg-wait"></i>排队 / 等人 <b>${durText(wait)}</b></div>
    </div>`;
  }

  function bar(seconds, executor, review, wait, max) {
    const m = max || 1;
    return `<div class="sbar"><i class="seg-exec" style="width:${(executor / m) * 100}%"></i><i class="seg-review" style="width:${(review / m) * 100}%"></i><i class="seg-wait" style="width:${(wait / m) * 100}%"></i></div>`;
  }

  function whenText(ts) {
    return ts ? new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false }) : '—';
  }

  function settleDetailHtml(d) {
    if (!d) {
      const loading = settleUi.loading === settleUi.open;
      return `<div class="spanel"><div class="sloading">${loading ? '正在从库里把这个项目的账翻出来…' : '这个项目还没有可结算的数据。'}</div>
        <div class="sacts" style="justify-content:center;padding-bottom:20px"><button class="sm" data-cmd="settleclose">关闭</button></div></div>`;
    }
    const total = Math.max(1, d.seconds);
    const max = Math.max(1, ...d.stories.map((s) => s.seconds));
    const state = d.cancelled ? '<span class="pill warn">已取消</span>'
      : (d.finished ? (d.slices ? '<span class="pill ok">全部验收</span>' : '<span class="pill ok">已收口</span>')
        : (d.archived ? '<span class="pill mute">已归档</span>' : '<span class="pill">进行中</span>'));
    const rows = d.stories.map((s) => `<div class="sline" title="${esc(s.title)}">
        <div class="n">${esc(s.id)} ${esc(String(s.title || ''))} <em>${s.done}/${s.slices}</em></div>
        ${bar(s.seconds, s.executor, s.review, s.wait, max)}
        <div class="v">${durText(s.seconds)}</div>
      </div>`).join('');
    const marks = d.marks || {};
    return `<div class="spanel">
      <div class="shero">
        <div class="srow1">
          <div class="st">${esc(d.name)}</div>${state}
          <span class="pill mute">${esc(String(d.id).slice(0, 8))}</span>
          <button class="sm sclose" data-cmd="settle" data-id="all">‹ 全部项目</button>
          <button class="sm" data-cmd="settleclose">关闭 ✕</button>
        </div>
        <div class="sm">起始 ${esc(whenText(d.started))}　收口 ${esc(d.cancelled ? whenText(d.cancelled) : whenText(d.ended))}
          ${d.cancelled && d.cancel_reason ? '　·　' + esc(d.cancel_reason) : ''}</div>
        <div class="sgrid">
          <div class="sbox"><b class="big">${durText(d.seconds)}</b><span>项目累计</span><em>墙钟含等人</em></div>
          <div class="sbox"><b>${durText(d.executor)}</b><span>执行</span><em>CLI 在跑</em></div>
          <div class="sbox"><b>${durText(d.review)}</b><span>审阅</span><em>等 ChatGPT 判</em></div>
          <div class="sbox"><b>${durText(d.wait)}</b><span>排队 / 等人</span><em>其余时间</em></div>
          <div class="sbox"><b>${d.tasks}</b><span>任务</span><em>${d.rounds} 轮</em></div>
          <div class="sbox"><b>${d.stories_done}/${d.stories_total}</b><span>故事</span><em>切片 ${d.slices_done}/${d.slices}</em></div>
        </div>
      </div>
      <div class="sbody">
        <div class="scharts">
          <div class="scard">
            <h3>时间都花在哪</h3>
            <div class="sdonut-wrap">
              ${donut(d.executor, d.review, d.wait, durText(d.seconds), '累计')}
              ${legend(d.executor, d.review, d.wait)}
            </div>
          </div>
          <div class="scard">
            <h3>每个故事花了多久</h3>
            ${rows || '<div class="muted">这个项目还没有故事。</div>'}
          </div>
        </div>
        <div class="scard">
          <h3>过程账</h3>
          <div class="schips">
            <span class="schip ok">验收 ${d.states.accepted || 0}</span>
            ${d.states.stopped ? `<span class="schip warn">停止 ${d.states.stopped}</span>` : ''}
            ${marks.rework ? `<span class="schip warn">返工 ${marks.rework}</span>` : ''}
            ${marks.paused ? `<span class="schip">暂停 ${marks.paused}</span>` : ''}
            ${marks.quota_wait ? `<span class="schip danger">额度等待 ${marks.quota_wait}</span>` : ''}
            ${d.slices_dropped ? `<span class="schip">收起 ${d.slices_dropped} 张切片</span>` : ''}
            ${d.cancelled ? '<span class="schip danger">已取消</span>' : ''}
          </div>
        </div>
        <div class="scard">
          <h3>执行端</h3>
          <div class="schips">
            <span class="schip ok">${esc((d.executor_info || {}).label || (d.executor_info || {}).kind || '—')}</span>
            <span class="schip">启动 ${(d.executor_info || {}).runs || 0} 轮</span>
            ${(d.executor_info || {}).average ? `<span class="schip">平均每轮 ${durText(d.executor_info.average)}</span>` : ''}
            ${(d.executor_info || {}).last ? `<span class="schip">最近 ${esc(whenText(d.executor_info.last))}</span>` : ''}
          </div>
          <div class="smeta2">
            <span>项目目录</span><b>${esc((d.executor_info || {}).project || '—')}</b>
            <span>会话</span><b>${esc((d.executor_info || {}).session || '—')}</b>
            ${(d.executor_info || {}).model ? `<span>模型</span><b>${esc(d.executor_info.model)}</b>` : ''}
          </div>
        </div>
        <div class="sacts">
          ${d.report && d.report.path ? `<button class="sm primary" data-cmd="report" data-id="${esc(d.id)}" data-payload='{"action":"open"}'>打开结项报告</button>
          <button class="sm" data-cmd="report" data-id="${esc(d.id)}" data-payload='{"action":"make"}'>重新生成</button>`
            : `<button class="sm primary" data-cmd="report" data-id="${esc(d.id)}" data-payload='{"action":"make"}'>生成结项报告</button>`}
        </div>
      </div>
    </div>`;
  }

  function settleAllHtml() {
    const h = (S && S.settlements) || { projects: [] };
    const list = h.projects || [];
    const wait = Math.max(0, (h.seconds || 0) - (h.executor || 0) - (h.review || 0));
    const max = Math.max(1, ...list.map((p) => p.seconds));
    const rows = list.map((p) => `<div class="sline link" data-cmd="settle" data-id="${esc(p.id)}" title="打开 ${esc(p.name)} 的结算">
        <div class="n">${esc(p.name)} <em>${p.tasks} 任务 · ${p.cancelled ? '已取消' : (p.archived ? '已归档' : (p.finished ? '已收口' : '进行中'))} · ${esc(p.executor_label || p.executor_kind || '')}</em></div>
        ${bar(p.seconds, p.executor, p.review, Math.max(0, p.seconds - p.executor - p.review), max)}
        <div class="v">${durText(p.seconds)}</div>
      </div>`).join('');
    return `<div class="spanel">
      <div class="shero">
        <div class="srow1"><div class="st">全部项目 · 历史结算</div><span class="pill mute">${h.count || 0} 个项目</span>
          <button class="sm sclose" data-cmd="settleclose">关闭 ✕</button></div>
        <div class="sm">从库里全部事件算出来的，不只看当前这一屏</div>
        <div class="sgrid">
          <div class="sbox"><b class="big">${durText(h.seconds)}</b><span>累计任务耗时</span></div>
          <div class="sbox"><b>${durText(h.executor)}</b><span>执行</span></div>
          <div class="sbox"><b>${durText(h.review)}</b><span>审阅</span></div>
          <div class="sbox"><b>${durText(wait)}</b><span>排队 / 等人</span></div>
          <div class="sbox"><b>${h.tasks || 0}</b><span>任务</span></div>
          <div class="sbox"><b>${h.closed || 0}</b><span>收口 / 归档</span></div>
        </div>
      </div>
      <div class="sbody">
        <div class="scharts">
          <div class="scard">
            <h3>全部时间构成</h3>
            <div class="sdonut-wrap">${donut(h.executor || 0, h.review || 0, wait, durText(h.seconds), '累计')}
              ${legend(h.executor || 0, h.review || 0, wait)}</div>
          </div>
          <div class="scard">
            <h3>各项目耗时（点开看明细）</h3>
            ${rows || '<div class="muted">还没有项目。</div>'}
          </div>
        </div>
        <div class="scard">
          <h3>按执行端</h3>
          <div class="schips">
            ${(h.executors || []).map((e) => `<span class="schip">${esc(e.label || e.kind)} · ${e.projects} 个项目 · 累计 ${durText(e.seconds)}（执行 ${durText(e.exec_time)}）</span>`).join('') || '<span class="muted">还没有执行记录。</span>'}
          </div>
        </div>
      </div>
    </div>`;
  }

  function paintSettle() {
    const root = document.getElementById('settle');
    if (!root) return;
    if (!settleUi.open) { root.hidden = true; root.innerHTML = ''; return; }
    const panel = root.querySelector('.spanel');
    const top = panel ? panel.scrollTop : 0;
    root.hidden = false;
    root.innerHTML = `<div class="sscrim" data-cmd="settleclose"></div>`
      + (settleUi.open === 'all' ? settleAllHtml() : settleDetailHtml(settleUi.detail[settleUi.open]));
    const next = root.querySelector('.spanel');
    if (next) next.scrollTop = top;
  }

  /* ---------- 结项报告 ---------- */
  function reportHtml() {
    const r = S && S.report;
    const ready = !!(S && S.report_ready);
    if (!r && !ready) return '';
    const when = r && r.at
      ? new Date(r.at * 1000).toLocaleString('zh-CN', { hour12: false })
      : '';
    const body = r
      ? `<details class="rep" open><summary>${esc(r.name || '结项报告')} · ${esc(when)}</summary>
           <pre>${esc(r.text || '')}</pre></details>`
      : '<div class="muted">项目已全部验收，还没有生成结项报告。</div>';
    return `<div class="card">
        <div class="row">
          <div class="grow"><h2 style="margin:0">结项报告</h2>
            <div class="muted">项目收口后自动生成：范围、交付、过程账、产物位置；只写库里的事实</div></div>
          <button class="sm ${r ? '' : 'primary'}" data-cmd="report" data-payload='{"action":"make"}'>${r ? '重新生成' : '生成结项报告'}</button>
          ${r ? '<button class="sm" data-cmd="report" data-payload=\'{"action":"open"}\'>打开文件</button>' : ''}
        </div>
        ${body}
      </div>`;
  }

  function boardHtml() {
    const b = S && S.board;
    if (!b || !b.columns) {
      return `<div class="card"><h2>工作看板</h2><div class="muted">还没有工作流。到「立项」里新建一个用户故事。</div></div>`;
    }
    const q = ui.q.trim().toLowerCase();
    const keep = (c) => (!ui.wf || c.workflow === ui.wf)
      && (!q || `${displayId(c.id, c.workflow)} ${c.title || ''}`.toLowerCase().includes(q));
    const cards = [];
    b.columns.forEach((col) => col.cards.forEach((c) => { if (c.type !== 'slice' && keep(c)) cards.push(c); }));
    const flows = (b.flows || []).filter((f) => !ui.wf || f.workflow === ui.wf);
    const lanes = laneModel(cards, flows)
      .sort((a, c) => (STAGE_RANK[a.stage] - STAGE_RANK[c.stage]) || (a.since - c.since));
    const live = lanes.filter((l) => l.stage !== 'done');
    const closed = lanes.filter((l) => l.stage === 'done');
    const need = lanes.filter((l) => l.stage === 'you').length;
    const running = cards.filter((c) => c.status === 'running').length;
    const next = cards.find((c) => c.status === 'ready');
    return `<div class="card">
        <div class="row">
          <div class="grow"><h2 style="margin:0">工作看板</h2>
            <div class="muted">${b.workflow_count} 个项目 · ${b.count} 条故事 · ${b.slices || 0} 个切片　|　项目只换灯不换位置，切片是唯一在四步里走的对象</div></div>
          ${b.archivable ? `<button class="sm ok" data-cmd="item" data-payload='{"archive_done":true}'>归档已完成 ${b.archivable}</button>` : ''}
          ${b.archived ? `<span class="pill mute">已归档 ${b.archived}</span>` : ''}
          <button class="primary sm" data-cmd="go" data-tab="setup">+ 新建故事</button>
        </div>
        <div class="row filters">
          <input type="search" id="boardQ" value="${esc(ui.q)}" placeholder="搜卡号或标题">
        </div>
      </div>
      <div class="lsum">
        <span class="s you">等你 <b>${need}</b></span>
        <span class="s">在跑 <b>${running}/1</b></span>
        <span class="s">排产 <b>${lanes.filter((l) => l.stage === 'queue').length}</b></span>
        <span class="s">收口 <b>${closed.length}</b></span>
        <span class="s next">下一张 <b>${next ? esc(displayId(next.id, next.workflow)) + ' ' + esc(String(next.title || '').slice(0, 18)) : '暂无待执行切片'}</b></span>
      </div>
      ${inboxHtml(lanes)}
      <div class="lanes">
        <div class="lhead">
          <div>待拆 / 待执行 <b>${cards.filter((c) => ['backlog', 'design', 'ready'].includes(c.status)).length}</b></div>
          <div>执行中 <b>${running}</b><em>全系统同时只跑 1 个</em></div>
          <div>待验收 <b>${cards.filter((c) => c.status === 'review').length}</b></div>
        </div>
        ${live.length ? live.map(laneHtml).join('') : '<div class="lempty" style="padding:18px">没有在推进的泳道</div>'}
      </div>
      ${closed.length ? `<div class="lclosed">
        <span class="t">收口 ${closed.length} 个项目</span>
        ${closed.map((l) => `<span class="item link" data-cmd="settle" data-id="${esc(l.flow.workflow)}" title="打开结算界面">${esc(l.flow.workflow_name)} <em>${l.flow.cancelled ? '已取消' : (l.mine.length ? `${l.done.length}/${l.mine.length} 故事` : '已归档')}</em></span>`).join('')}
        <button class="ghost xs" data-cmd="settle" data-id="all">全部结算 ↗</button>
      </div>` : ''}
      ${timingHtml()}
      ${reportHtml()}`;
  }

  /* ---------- 立项 ---------- */
  function setupHtml() {
    const list = (S && S.setups) || [];
    const cards = list.length ? list.map((s) => {
      const questions = (s.questions || []).filter((q) => q.blocking);
      const stateClass = s.state === 'failed' ? 'warn' : (s.state === 'ready' ? 'ok' : '');
      return `<div class="card">
        <div class="setup-head">
          <span class="name">${esc(s.name)}</span>
          <span class="pill ${stateClass}">${esc(s.label)}</span>
          <span class="pill mute">${esc(s.executor_label || '豆包 CLI')}</span>
          ${s.running ? '<span class="pill mute">后台运行中</span>' : ''}
          <div class="grow"></div>
          <button class="sm" data-cmd="setup_continue" data-id="${esc(s.id)}">继续 / 自动推进</button>
        </div>
        ${s.story ? `<div class="muted" style="margin-top:6px">故事：${esc(s.story)}</div>` : ''}
        ${s.error && s.state !== 'ready' ? `<div class="notice err" style="margin:10px 0 0">${esc(s.error)}</div>` : ''}
        ${s.wait_reason && !s.error ? `<div class="notice warn" style="margin:10px 0 0">${esc(s.wait_reason)}</div>` : ''}
        ${questions.length ? `<div style="margin-top:10px">
            ${questions.map((q) => `<div class="q"><label>${esc(q.id)} · ${esc(q.text)}</label>
              <input type="text" data-q="${esc(q.id)}" data-setup="${esc(s.id)}" placeholder="在这里回答"></div>`).join('')}
            <button class="primary sm" data-cmd="setup_answer" data-id="${esc(s.id)}">提交回答并继续</button>
          </div>` : ''}
      </div>`;
    }).join('') : '<div class="card"><div class="muted">还没有立项。用上面的表单把一句用户诉求变成故事与切片。</div></div>';

    return `<div class="card">
        <h2>新建用户故事立项</h2>
        <div class="q"><label>名称</label><input type="text" id="newName" placeholder="矿区改造"></div>
        <div class="q"><label>项目目录</label><input type="text" id="newProject" placeholder="C:\\workspace\\项目\\project2"></div>
        <div class="q"><label>用户诉求</label><textarea id="newGoal" placeholder="用一两句话写清玩家/用户看到的问题与期望"></textarea></div>
        <div class="q"><label>执行端</label>
          <select id="newExecutor">
            <option value="doubao" selected>豆包 CLI</option>
            <option value="antigravity">Antigravity CLI</option>
            <option value="opencode">OpenCode CLI</option>
          </select>
          <div class="muted">立项阶段的故事与方案固定走豆包；这里选的是之后跑切片的执行端。</div>
        </div>
        <button class="primary" data-cmd="setup_new">开始立项（写故事 → 出方案）</button>
      </div>
      <h3 style="margin:16px 0 8px">立项进度</h3>
      ${cards}`;
  }

  /* ---------- 任务 ---------- */
  // 界面文案跟着实际绑定走：规划端接的是谁就写谁，执行端是 agy 就写 agy。
  function plannerName() { return (S && S.workflow && S.workflow.planner_label) || '规划端'; }
  function executorName() { return (S && S.workflow && (S.workflow.executor_short || S.workflow.executor_label)) || '执行端'; }

  function gap(name) {
    // 中文里夹英文名要留空格（agy），纯中文名不留（豆包）。
    return /^[\x00-\x7F]+$/.test(name) ? ` ${name} ` : name;
  }

  function stateText(state) {
    const P = gap(plannerName());
    const X = gap(executorName());
    return ({ planning: `等待${P}方案`, executing: `等待${X}结果`, reviewing: `等待${P}审阅`,
      draft: '草稿待确认', pending: '发送结果待核对', paused: '暂停', cli_running: '等待本地 CLI',
      cli_unknown: '本地 CLI 待核对', web_running: `发送至${P}网页`, accepted: '验收通过',
      stopped: '已停止' })[state] || state || '暂无任务';
  }

  function fileHtml(f) {
    const isImage = /\.(png|jpe?g|webp|gif|bmp)$/i.test(f.name || '');
    return `<div class="file">
      ${isImage ? `<img src="/file/${esc(f.sha256)}/${encodeURIComponent(f.name)}${KEY ? '?k=' + encodeURIComponent(KEY) : ''}" alt="">` : '<span>📄</span>'}
      <span class="n" title="${esc(f.name)}">${esc(f.name)}</span>
      <button class="ghost sm" data-cmd="remove" data-payload='{"sha256":"${esc(f.sha256)}"}'>×</button>
    </div>`;
  }

  function taskHtml() {
    if (!S) return '<div class="card"><div class="muted">正在连接中转工具…</div></div>';
    const task = S.task || {};
    const draft = S.draft || {};
    const buttons = S.buttons || {};
    // 执行端可能是豆包也可能是 OpenCode，界面文案跟着工作流走。
    const X = executorName();
    const P = plannerName();
    const attention = S.attention ? `<div class="notice warn">
        <div>${esc(S.attention_reason || '这一步需要人工处理')}</div>
        <div class="row" style="margin-top:10px">
          ${buttons.rerun ? '<button class="sm primary" data-cmd="rerun">重跑本轮</button>' : ''}
          <button class="sm primary" data-cmd="retry">重试自动</button>
          <button class="sm" data-cmd="stepmanual">只这一步手动</button>
          <button class="sm danger" data-cmd="control" data-payload='{"action":"stopped"}'>停止本地任务</button>
        </div></div>` : '';
    // 时限到不是内容判失败：给一条一次点击就能接着跑的路，别让人自己去找“延长”在哪。
    const dl = S.deadline || {};
    const expired = dl.over ? `<div class="notice warn">
        <div>这一轮的时间到了（自动续跑过也没跑完），不是验收失败，任务还在原地等你。</div>
        <div class="row" style="margin-top:10px">
          <button class="sm primary" data-cmd="extendresume" data-payload='{"minutes":30}'>延长 30 分钟并继续</button>
          <button class="sm" data-cmd="extend" data-payload='{"minutes":120}'>只要 2 小时</button>
          <button class="sm" data-cmd="control" data-payload='{"action":"stopped"}'>先停着</button>
        </div></div>` : '';
    const act = S.controls || {};
    // 人机验证卡住时窗口已经弹到最前，这里只负责让人知道“现在要你点一下”。
    const challenge = (S.state_text || '').includes('真人验证') ? `<div class="notice warn">
        <div>${esc(S.state_text)}</div>
        <div class="muted" style="margin-top:8px">这是 Cloudflare 的真人验证，只能人点一下；过了这一段会自动接着发，不用重来。</div>
        <div class="row" style="margin-top:10px">
          <button class="sm danger" data-cmd="control" data-payload='{"action":"stopped"}'>先停着，我稍后处理</button>
        </div></div>` : '';
    const controls = (task.id && (act.pause || act.resume || act.extend)) ? `<div class="row" style="margin-top:10px">
        ${buttons.rerun ? '<button class="sm" data-cmd="rerun">重跑本轮</button>' : ''}
        ${act.pause ? '<button class="sm" data-cmd="control" data-payload=\'{"action":"pause"}\'>暂停</button>' : ''}
        ${act.resume ? '<button class="sm primary" data-cmd="control" data-payload=\'{"action":"resume"}\'>继续</button>' : ''}
        ${act.extend ? '<button class="sm" data-cmd="extend" data-payload=\'{"minutes":30}\'>延长 30 分钟</button>' : ''}
      </div>` : '';
    const attention2 = (!S.attention && S.notice) ? `<div class="notice">${esc(S.notice)}</div>` : '';
    const isDraft = task.state === 'draft';
    const waiting = ['planning', 'executing', 'reviewing'].includes(task.state);
    // 卡住、跑偏、想改范围，随时能插一句；只有正在跑的那一步和已结束的任务不给入口。
    const canIntervene = !!task.id && !['accepted', 'stopped', 'cli_running', 'web_running'].includes(task.state);
    const intervene = canIntervene ? `<div class="card">
        <h2>插一句 · 人工介入</h2>
        <div class="muted" style="margin-bottom:8px">改哪、允许动什么文件、验收尺度怎么调，都在这说。会以「人工介入」身份发给 ${esc(P)}，由它决定返工还是停；验收标准只有你能改。</div>
        <textarea id="fixText" rows="3" placeholder="例：允许改 games/qinglan/scenes/mine.tscn 和 region_asset 摆件，不再限制只改 mine.json"></textarea>
        <button class="primary" data-cmd="intervene">发给 AI 并继续</button>
      </div>` : '';
    const repairs = (S.repairs || []).length ? `<div class="card">
        <h2>兜底操作 <span class="muted">异常时自己收拾</span></h2>
        <div class="row">${S.repairs.map((r) => `<button class="sm" data-cmd="repair"
            data-payload='${esc(JSON.stringify({ key: r.key }))}' title="${esc(r.hint || '')}">${esc(r.label)}</button>`).join('')}</div>
        <div class="muted" style="margin-top:8px">${S.repairs.map((r) => esc(r.label + '：' + (r.hint || ''))).join('<br>')}</div>
      </div>` : '';
    return `<div class="backrow">
        <button class="sm" data-cmd="goboard" title="回到看板（Esc 也行）">‹ 返回看板</button>
        <span class="who">${esc(S.workflow?.name || '')}${task.round ? ` · 第 ${task.round} 轮` : ''}</span>
      </div>
      ${attention}${expired}${challenge}${attention2}
      <div class="card">
        <div class="row">
          <div class="grow">
            <h2 style="margin:0">${esc(S.workflow?.name || '未选择工作流')}</h2>
            <div class="muted">${esc(S.state_text || '')}${task.round ? ` · 第 ${task.round} 轮` : ''}${task.id ? ` · ${esc(task.id.slice(0, 8))}` : ''}</div>
          </div>
          <button class="sm ${S.mode === 'auto' ? 'primary' : ''}" data-cmd="mode" data-payload='{"mode":"auto"}'>自动</button>
          <button class="sm ${S.mode === 'manual' ? 'primary' : ''}" data-cmd="mode" data-payload='{"mode":"manual"}'>手动</button>
        </div>
        ${S.status ? `<div class="muted" style="margin-top:8px">${esc(S.status)}</div>` : ''}
        ${dl.round_left !== undefined ? `<div class="muted" style="margin-top:6px">本轮还剩 ${dl.round_left} 分钟 · 整件事还剩 ${dl.total_left} 分钟（单轮 ${dl.round_minutes} 分钟，随时可以先加时间）</div>` : ''}
        ${controls}
        ${task.id ? `<div class="row" style="margin-top:10px">
          <button class="sm" data-cmd="open_output" data-id="${esc(task.id)}" title="在资源管理器里打开这一轮固定的 output 目录">打开本轮输出目录</button>
        </div>` : ''}
        ${(S.parallel || []).length ? `<div class="muted" style="margin-top:6px">并行：${S.parallel.map((p) => esc(p.name + ' · ' + p.state_text)).join(' / ')}</div>` : ''}
      </div>

      ${intervene}

      ${repairs}

      ${isDraft ? `<div class="card">
        <h2>草稿 <span class="muted">${draft.target === 'executor' ? '发给' + X : '发给 ' + P}</span></h2>
        <textarea id="draftText" rows="8">${esc(draft.text || '')}</textarea>
        <div class="row" style="margin-top:8px">
          <button data-cmd="save">保存正文</button>
          ${buttons.send ? '<button class="primary" data-cmd="send" data-refresh="draft">填入并自动发送</button>' : ''}
          ${buttons.sendcli ? `<button class="primary" data-cmd="sendcli">发送到${esc(X)}</button>` : ''}
          <label class="ghost" style="cursor:pointer">+ 附件<input type="file" id="upload" multiple hidden></label>
          ${(S.workflow?.chatgpt) ? '<button class="ghost" data-cmd="fill">只填入不发送</button>' : ''}
        </div>
        ${(draft.files || []).length ? `<div class="files" style="margin-top:10px">${draft.files.map(fileHtml).join('')}</div>` : ''}
      </div>` : ''}

      ${waiting ? `<div class="card">
        <h2>导入来源回复</h2>
        <div class="muted" style="margin-bottom:8px">把 ${task.state === 'executing' ? esc(X) : esc(P)} 那条完整回复粘进来，或者等自动读取。</div>
        <textarea id="incomingText" rows="6" placeholder="整条回复正文"></textarea>
        <div class="row" style="margin-top:8px">
          <button class="primary" data-cmd="capture">核对来源并导入</button>
          <button data-cmd="copy" data-payload='{"manual":true}'>复制草稿</button>
        </div>
      </div>` : ''}

      ${task.state === 'cli_unknown' ? `<div class="card">
        <h2>${esc(X)} 待核对</h2>
        <div class="muted" style="margin-bottom:8px">日志里还没读到结果。可以补收一次，或直接发一句补充。</div>
        <div class="row"><button class="primary" data-cmd="recover">补收结果</button></div>
        <div class="q" style="margin-top:10px"><label>补充说明（可选）</label>
          <textarea id="supplementText" rows="3"></textarea></div>
        <button data-cmd="supplement" data-refresh="supplement">发给${esc(X)}</button>
      </div>` : ''}

      <div class="card">
        <h2>执行记录</h2>
        <ul class="hist">${(S.history || []).length
          ? S.history.map((h) => `<li><span class="h">${esc(h.at)} · ${esc(h.title)}</span>
              ${h.detail ? `<div class="muted" style="white-space:pre-wrap">${esc(h.detail).slice(0, 600)}</div>` : ''}</li>`).join('')
          : '<li class="muted">暂无记录</li>'}</ul>
      </div>

      ${S.latest?.planner ? `<div class="card"><h2>${esc(P)} 原文</h2><pre class="latest">${esc(S.latest.planner)}</pre></div>` : ''}
      ${S.latest?.executor ? `<div class="card"><h2>${esc(X)} 原文</h2><pre class="latest">${esc(S.latest.executor)}</pre></div>` : ''}`;
  }

  function moreHtml() {
    if (!S) return '';
    const archived = S.board?.archived_cards || [];
    const archiveCard = archived.length ? `<div class="card">
        <h2>已归档 ${archived.length}</h2>
        <div class="muted" style="margin-bottom:8px">故事下所有切片都完成后才会自动可归档；归档的卡不占看板，随时能恢复。</div>
        ${archived.map((c) => `<div class="file" style="margin-bottom:6px">
            <span class="n">${esc(c.workflow_name || '')} · ${esc(displayId(c.id, c.workflow))} ${esc(c.title || '')}</span>
            <button class="sm" data-cmd="item" data-id="${esc(c.id)}" data-payload='{"archive":false}'>恢复</button>
          </div>`).join('')}
      </div>` : '';
    return `<div class="card">
        <h2>连接</h2>
        <div class="muted" style="word-break:break-all">${esc(S.binding || '')}</div>
        <div class="row" style="margin-top:10px">
          <button data-cmd="openweb">在浏览器打开</button>
          <button data-cmd="copyurl">复制可用地址</button>
        </div>
      </div>
      ${archiveCard}
      <div class="card">
        <h2>执行端设置</h2>
        <div class="muted">决定本机由谁干活。换执行端会清掉旧会话，首轮开工后自动绑定新会话。</div>
        ${executorForm()}
      </div>
      <div class="card">
        <h2>工作流</h2>
        <div class="row">
          <button data-cmd="export">导出执行记录 ZIP</button>
          ${S.workflow?.chatgpt ? `<button data-cmd="openchatgpt">打开绑定的 ${esc(plannerName())}</button>` : ''}
          <button data-cmd="repair" data-payload='{"key":"clean_browser"}' title="投递报 page closed 时点这里">清理专用浏览器</button>
        </div>
      </div>`;
  }

  function executorForm() {
    if (!S.workflow) return '<div class="muted">先在看板上点一个项目，再回来改它的执行端。</div>';
    const cli = S.workflow.cli || {};
    const kind = S.workflow.executor_type || cli.type || 'doubao';
    const options = (S.executors || []).map((item) =>
      `<option value="${esc(item.kind)}"${item.kind === kind ? ' selected' : ''}>${esc(item.label)}</option>`).join('');
    return `<div class="q"><label>执行端</label><select id="exKind">${options}</select></div>
      <div class="q"><label>CLI 项目目录</label><input type="text" id="exProject" value="${esc(cli.project || '')}" placeholder="C:\\workspace\\项目\\project2"></div>
      <div class="q"><label>会话 ID（可留空，首轮自动绑定）</label><input type="text" id="exSession" value="${esc(cli.session || '')}"></div>
      <div class="q"><label>执行端模型（可留空，写法随执行端）</label><input type="text" id="exModel" value="${esc(cli.model || '')}" placeholder="OpenCode 填 provider/model；Antigravity 填 gemini-4-hydrogen-high"></div>
      <button class="primary sm" data-cmd="workflow_bind">保存执行端</button>`;
  }

  /* ---------- 实时日志（全部工作流的事件流） ---------- */
  const logs = { lines: [], since: 0, live: true, busy: false, timer: 0 };
  const KIND = {
    start: '开工', run_mode: '运行模式', sent: '已发送', captured: '收到回复',
    web_started: '网页投递', web_problem: '网页异常', cli_started: 'CLI 开工',
    cli_problem: 'CLI 异常', paused: '暂停', stopped: '停止', resumed: '继续',
    intervened: '人工介入', attention: '需要人工', resolved: '人工处理',
    skipped: '跳过', extended: '延长', renewed: '续命', accepted: '验收通过',
    item_started: '卡片开工', item_released: '卡片释放', item_blocked: '卡片阻塞',
    item_unblocked: '解除阻塞', item_moved: '卡片移动', web_filled: '已填入网页',
    auto_retry: '自动救场', repair: '要求重发', draft_saved: '草稿已存',
    rerun: '重跑本轮', executor_aborted: '执行端没交结果', executor_delivery: '按交付转审阅',
  };

  const clock = (at) => {
    const d = new Date((at || 0) * 1000);
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`;
  };

  function logHtml() {
    return `<div class="card">
      <div class="logbar">
        <span class="muted" id="logMeta">${logs.lines.length} 条 · 全部工作流</span>
        <div class="grow"></div>
        <button class="sm" data-cmd="loglive">${logs.live ? '暂停' : '继续'}</button>
        <button class="sm" data-cmd="logclear">清屏</button>
      </div>
      <div class="logpane" id="logpane"></div>
    </div>`;
  }

  function lineNode(l) {
    const row = document.createElement('div');
    row.className = `lrow e-${l.kind || 'misc'}`;
    const src = `${String(l.workflow_name || '').slice(0, 6)}·${String(l.task || '').slice(0, 8)}`;
    row.innerHTML = `<span class="lt">${esc(clock(l.at))}</span>`
      + `<span class="lk">${esc(KIND[l.kind] || l.kind || '事件')}</span>`
      + `<span class="lsrc" title="${esc(src)}">${esc(src)}</span>`
      + `<span class="lx" title="${esc(l.text || '')}">${esc(l.text || '')}</span>`;
    return row;
  }

  function renderLogs() {
    const pane = document.getElementById('logpane');
    if (!pane) return;
    const pinned = pane.scrollTop + pane.clientHeight >= pane.scrollHeight - 28;
    for (let i = pane.children.length; i < logs.lines.length; i += 1) pane.appendChild(lineNode(logs.lines[i]));
    const meta = document.getElementById('logMeta');
    if (meta) meta.textContent = `${logs.lines.length} 条 · 全部工作流`;
    if (pinned) pane.scrollTop = pane.scrollHeight;
  }

  async function logTick() {
    if (logs.busy) return;
    if (modal !== 'log' || !logs.live) return;
    logs.busy = true;
    try {
      const result = await api('/act', { cmd: 'logs', payload: { since: logs.since } });
      const data = result.data || {};
      if (Array.isArray(data.lines) && data.lines.length) {
        logs.lines.push(...data.lines);
        if (logs.lines.length > 400) logs.lines = logs.lines.slice(-400);
        renderLogs();
      }
      if (data.cursor) logs.since = data.cursor;
    } catch (error) {
      /* 拉日志失败不该弹提示打断人；下一轮自己会补上。 */
    } finally {
      logs.busy = false;
      clearTimeout(logs.timer);
      logs.timer = setTimeout(logTick, 1500);
    }
  }

  /* ---------- 弹窗：立项 / 日志 / 设置 ---------- */
  // 不再有 tab 菜单：这三个入口是顶栏按钮，点开就在这层里干活，关掉回到原页面。
  const MODALS = {
    setup: { title: '立项', sub: '把一句诉求变成故事与切片' },
    log: { title: '实时日志', sub: '全部工作流的事件流' },
    more: { title: '设置', sub: '执行端 · 连接 · 归档' },
  };
  let modal = '';

  function modalBody(kind) {
    if (kind === 'setup') return setupHtml();
    if (kind === 'log') return logHtml();
    if (kind === 'more') return moreHtml();
    return '';
  }

  function paintModal() {
    const root = $('#modal');
    if (!root) return;
    if (!modal) { root.hidden = true; root.dataset.pane = ''; return; }
    const meta = MODALS[modal] || { title: '', sub: '' };
    root.dataset.pane = modal;
    $('#mtitle').textContent = meta.title;
    $('#msub').textContent = meta.sub;
    const body = $('#mbody');
    // 日志靠增量追加，整块重画会把滚动位置和展开的行冲掉，所以骨架只搭一次。
    if (modal === 'log') {
      if (!document.getElementById('logpane')) { body.innerHTML = logHtml(); renderLogs(); }
    } else {
      body.innerHTML = modalBody(modal);
    }
    if (root.hidden) root.hidden = false;
  }

  function openModal(kind) {
    if (!MODALS[kind]) return;
    modal = kind;
    paintModal();
    // 弹窗里也要能续上正在填的输入
    const first = $('#mbody input:not([type=file]), #mbody textarea');
    if (first && kind !== 'log') setTimeout(() => first.focus({ preventScroll: true }), 30);
    if (kind === 'log') logTick();
  }

  function closeModal() {
    if (!modal) return;
    modal = '';
    paintModal();
  }

  function setTab(next) {
    tab = next === 'task' ? 'task' : 'board';
    location.hash = tab === 'task' ? 'task' : '';
    paint();
    if (tab === 'task') {
      const main = document.querySelector('main');
      if (main) main.scrollTop = 0;
    }
  }

  /* ---------- 渲染 ---------- */
  const FIELD_KEEP = '#newName,#newProject,#newGoal,#newExecutor,#draftText,#incomingText,#supplementText,#boardQ,#fixText,#exProject,#exSession,#exModel';

  /* 轮询每 3 秒重画一次，会把正在编辑的输入框整棵子树换掉：焦点掉、光标回到开头、
     中文输入法的候选词被打断——表现就是「打不进字」。所以有输入框在编辑时只刷顶部
     状态，内容等失焦后再补一次画。 */
  let pendingPaint = false;

  function typing() {
    const el = document.activeElement;
    if (!el) return false;
    // 下拉正在展开时重画会把选项收起来、顺手把选择打回默认值，等她选完再画。
    if (el.tagName === 'SELECT') return true;
    if (el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA') return false;
    if (el.tagName === 'INPUT' && ['checkbox', 'radio', 'file', 'button', 'submit'].includes(el.type)) return false;
    return !el.readOnly && !el.disabled;
  }

  function focusKey(el) {
    if (!el || el === document.body || el === document.documentElement) return null;
    if (el.id) return '#' + el.id;
    if (el.dataset && el.dataset.cmd) return `[data-cmd="${el.dataset.cmd}"]`;
    if (el.dataset && el.dataset.q) return `[data-q="${el.dataset.q}"]`;
    return null;
  }

  function paintHeader() {
    $('#link').textContent = S.task?.id ? '已连接' : '空闲';
    $('#link').className = 'pill ok';
    $('#modePill').textContent = S.mode === 'auto' ? '自动' : '手动';
    $('#modePill').className = 'pill' + (S.mode === 'auto' ? '' : ' mute');
  }

  function paint() {
    if (!S) return;
    paintHeader();
    // 搜索框要跟着打字实时过滤，照旧重画；其它输入框编辑中先不动，免得把焦点和输入法冲掉。
    if (typing() && document.activeElement.id !== 'boardQ') { pendingPaint = true; return; }
    pendingPaint = false;
    // 画之前记住焦点和光标位置，画完放回去。
    const active = document.activeElement;
    const keep = focusKey(active);
    let caret = null;
    try { caret = [active.selectionStart, active.selectionEnd]; } catch (e) { caret = null; }
    // 先记住正在填的内容，画完放回去，别把用户输入冲掉。
    const stash = {};
    document.querySelectorAll(`${FIELD_KEEP},[data-q]`).forEach((el) => {
      const key = el.id || `q:${el.dataset.q}`;
      if (el.value) stash[key] = el.value;
    });
    // 项目不再用下拉切：看板上点卡片就进那个项目，这里只显示当前在哪个项目。
    const label = $('#wfName');
    if (label) label.textContent = S.workflow?.name || '未选项目';

    // 只重画当前这一页；另一页留着旧的，切过去时会重画。
    const draw = { board: boardHtml, task: taskHtml }[tab];
    if (draw) views[tab].innerHTML = draw();
    for (const [key, node] of Object.entries(views)) node.classList.toggle('on', key === tab);
    // 弹窗开着也要跟着数据更新；编辑输入框时上面已经提前 return，不会把字冲掉。
    paintModal();
    paintSettle();
    document.querySelectorAll(`${FIELD_KEEP},[data-q]`).forEach((el) => {
      const key = el.id || `q:${el.dataset.q}`;
      if (el.tagName === 'SELECT') {
        // 下拉永远有值（第一个 option），不能等"空着"才回填，否则每次重画都被打回默认项。
        if (stash[key] && [...el.options].some((o) => o.value === stash[key])) el.value = stash[key];
        return;
      }
      if (!el.value && stash[key]) el.value = stash[key];
    });
    const draftBox = $('#draftText');
    if (draftBox && !draftBox.value && !stash.draftText) draftBox.value = S.draft?.text || '';
    if (keep) {
      const again = document.querySelector(keep);
      if (again && again !== document.activeElement) {
        try { again.focus({ preventScroll: true }); } catch (e) { /* 元素不可聚焦就算了 */ }
        if (caret && 'setSelectionRange' in again) {
          try { again.setSelectionRange(caret[0], caret[1]); } catch (e) { /* 数字框之类不支持就算了 */ }
        }
      }
    }
  }

  /* ---------- 事件 ---------- */
  document.addEventListener('click', async (event) => {
    // 顶栏按钮：dialog 用一个 data-modal 属性就够，不用给每个入口写一套逻辑。
    const opener = event.target.closest('[data-modal]');
    if (opener && opener.dataset.modal) { openModal(opener.dataset.modal); return; }
    const logRow = event.target.closest('#logpane .lrow');
    if (logRow && event.target.classList.contains('lx')) { logRow.classList.toggle('open'); return; }
    const button = event.target.closest('[data-cmd]');
    if (!button) return;
    event.preventDefault();
    const cmd = button.dataset.cmd;
    let payload = {};
    try { payload = button.dataset.payload ? JSON.parse(button.dataset.payload) : {}; } catch (e) { payload = {}; }
    if (button.dataset.id) payload.id = button.dataset.id;

    if (cmd === 'mclose') { closeModal(); return; }
    if (cmd === 'settle') { openSettle(button.dataset.id || 'all'); return; }
    if (cmd === 'settleclose') { closeSettle(); return; }
    if (cmd === 'goboard') { setTab('board'); return; }
    // 老按钮里的 data-tab 还指向 setup/log/more，统一折算成弹窗，免得一个个去改模板。
    if (cmd === 'go') {
      const to = button.dataset.tab || 'board';
      if (MODALS[to]) openModal(to); else setTab(to);
      return;
    }
    if (cmd === 'theme') { toast(toggleTheme() === 'dark' ? '已切到深色' : '已切到浅色'); return; }
    if (cmd === 'loglive') {
      logs.live = !logs.live;
      button.textContent = logs.live ? '暂停' : '继续';
      toast(logs.live ? '继续接收日志' : '已暂停，日志不再刷新');
      if (logs.live) logTick();
      return;
    }
    if (cmd === 'logclear') {
      logs.lines = [];
      const pane = document.getElementById('logpane');
      if (pane) pane.innerHTML = '';
      const meta = document.getElementById('logMeta');
      if (meta) meta.textContent = '0 条 · 全部工作流';
      return;
    }
    if (cmd === 'taskof') {
      if (button.dataset.wf) await act('select', { id: button.dataset.wf });
      setTab('task');
      return;
    }
    if (cmd === 'intervene') {
      const text = ($('#fixText')?.value || '').trim();
      if (!text) { toast('先说一句要改什么'); return; }
      const result = await act('intervene', { text });
      if (result) { const box = $('#fixText'); if (box) box.value = ''; toast(`已交给 ${plannerName()}`); }
      return;
    }
    if (cmd === 'fold') {
      const key = button.dataset.id;
      if (ui.open.has(key)) ui.open.delete(key); else ui.open.add(key);
      paint();
      return;
    }
    if (cmd === 'cancelwf') {
      const name = button.closest('.lane')?.querySelector('.lanen')?.textContent || '这个项目';
      if (!window.confirm(`取消「${name}」？没做完的卡片会全部收起，这个项目不再排队。`)) return;
      await act('cancel', { id: button.dataset.id }, '项目已取消');
      return;
    }
    if (cmd === 'foldlane') {
      const id = button.dataset.id;
      if (folded().has(id)) ui.folded.delete(id); else ui.folded.add(id);
      saveFolded();
      paint();
      return;
    }
    if (cmd === 'approveall') {
      let ids = [];
      try { ids = JSON.parse(button.dataset.ids || '[]'); } catch (e) { ids = []; }
      if (!ids.length) { toast('没有待批准的设计'); return; }
      let ok = 0;
      for (const id of ids) {
        const result = await act('item', { id, status: 'ready' });
        if (result) ok += 1;
      }
      toast(`已批准 ${ok} 份设计`);
      return;
    }
    if (cmd === 'setup_new') {
      const name = ($('#newName')?.value || '').trim();
      const project = ($('#newProject')?.value || '').trim();
      const goal = ($('#newGoal')?.value || '').trim();
      if (!name || !project || !goal) { toast('名称、项目目录、诉求都要填'); return; }
      const executor_type = $('#newExecutor')?.value || 'doubao';
      await act('setup_new', { name, project, goal, executor_type }, '立项已启动');
      return;
    }
    if (cmd === 'workflow_bind') {
      const project = ($('#exProject')?.value || '').trim();
      if (!project) { toast('先填 CLI 项目目录'); return; }
      await act('workflow_bind', {
        executor_type: $('#exKind')?.value || '',
        project,
        session: ($('#exSession')?.value || '').trim(),
        model: ($('#exModel')?.value || '').trim(),
      }, '执行端已保存');
      return;
    }
    if (cmd === 'setup_answer') {
      const answers = {};
      document.querySelectorAll(`[data-setup="${button.dataset.id}"]`).forEach((input) => {
        if (input.value.trim()) answers[input.dataset.q] = input.value.trim();
      });
      if (!Object.keys(answers).length) { toast('先填至少一个回答'); return; }
      await act('setup_answer', { id: button.dataset.id, answers }, '已回答，继续推进');
      return;
    }
    if (cmd === 'save' || cmd === 'send') {
      payload.text = $('#draftText')?.value || '';
    }
    if (cmd === 'capture') {
      payload.text = $('#incomingText')?.value || '';
      if (!payload.text.trim()) { toast('先把回复正文粘进来'); return; }
    }
    if (cmd === 'supplement') {
      payload.text = $('#supplementText')?.value || '';
      if (!payload.text.trim()) { toast('补充说明是空的'); return; }
    }
    if (cmd === 'export') {
      const result = await act('export');
      if (result?.data) download(result.data);
      return;
    }
    if (cmd === 'openchatgpt') {
      const link = S?.workflow?.chatgpt;
      if (link) window.open(link, '_blank');
      return;
    }
    if (cmd === 'openweb') { window.open(location.href, '_blank'); return; }
    if (cmd === 'copyurl') {
      try { await navigator.clipboard.writeText(location.href); toast('地址已复制'); }
      catch (e) { toast(location.href); }
      return;
    }
    if (cmd === 'control') {
      payload = { action: payload.action || 'stop' };
    }
    await act(cmd, payload);
  });

  document.addEventListener('change', async (event) => {
    if (event.target.id === 'wfFilter') { await act('select', { id: event.target.value }); return; }
    // 泳道头上换执行端：只重建这个项目的 CLI 绑定，不动轮次与投递方式。
    if (event.target.dataset && event.target.dataset.wfexec) {
      const kind = event.target.value;
      const hit = (S.executors || []).find((e) => e.kind === kind);
      await act('workflow_bind', { id: event.target.dataset.wfexec, executor_type: kind },
        `执行端已换成 ${(hit && hit.label) || kind}`);
      return;
    }
    if (event.target.id === 'upload') {
      const files = [...event.target.files];
      for (const file of files) {
        const buffer = await file.arrayBuffer();
        let binary = '';
        const bytes = new Uint8Array(buffer);
        const chunk = 0x8000;
        for (let i = 0; i < bytes.length; i += chunk) {
          binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
        }
        await act('upload', { name: file.name, data: btoa(binary) }, `${file.name} 已加入`);
      }
      event.target.value = '';
    }
  });

  document.addEventListener('input', (event) => {
    if (event.target.id === 'boardQ') {
      ui.q = event.target.value;
      const caret = event.target.selectionStart;
      paint();
      const box = $('#boardQ');
      if (box) { box.focus(); try { box.setSelectionRange(caret, caret); } catch (e) { /* search 框不支持就忽略 */ } }
    }
  });

  document.addEventListener('focusout', () => {
    // 编辑时跳过的那些重画，等焦点离开后补上，别让页面一直停在旧数据上。
    if (!pendingPaint) return;
    setTimeout(() => { if (!typing()) paint(); }, 150);
  });

  // 浏览器后退/前进只认两页：看板和任务。旧书签里的 #setup / #log 落到看板。
  window.addEventListener('hashchange', () => { setTab(location.hash.replace('#', '')); });

  // Esc：先关弹窗；没弹窗时从任务页退回看板。一路都有回头路。
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    if (settleUi.open) { closeSettle(); return; }
    if (modal) { closeModal(); return; }
    if (tab === 'task') setTab('board');
  });

  async function poll() {
    try {
      const result = await api('/state');
      if (result.state) {
        const first = !S;
        S = result.state;
        paint();
        if (first) $('#link').className = 'pill ok';
      }
    } catch (error) {
      $('#link').textContent = '连接断开';
      $('#link').className = 'pill warn';
    } finally {
      setTimeout(poll, document.hidden ? 8000 : 3000);
    }
  }

  setTab(location.hash.replace('#', '') === 'task' ? 'task' : 'board');
  poll();
})();
