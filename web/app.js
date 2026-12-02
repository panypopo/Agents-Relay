/* AI 协同中转 · 统一界面（桌面与手机共用） */
(() => {
  const KEY = new URLSearchParams(location.search).get('k') || '';
  const $ = (sel) => document.querySelector(sel);
  const views = {
    board: $('#view-board'), setup: $('#view-setup'),
    task: $('#view-task'), log: $('#view-log'), more: $('#view-more'),
  };
  let S = null;
  let tab = location.hash.replace('#', '') || 'board';
  let busy = false;

  const esc = (text) => String(text ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const url = (path) => (KEY ? `${path}${path.includes('?') ? '&' : '?'}k=${encodeURIComponent(KEY)}` : path);

  let toastTimer = 0;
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
    return `<div class="sub${s.blocked ? ' blocked' : ''}">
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

  function boardHtml() {
    const b = S && S.board;
    if (!b || !b.columns) {
      return `<div class="card"><h2>工作看板</h2><div class="muted">还没有工作流。到「立项」里新建一个用户故事。</div></div>`;
    }
    const q = ui.q.trim().toLowerCase();
    const keep = (c) => (!ui.wf || c.workflow === ui.wf)
      && (!q || `${displayId(c.id, c.workflow)} ${c.title || ''}`.toLowerCase().includes(q));
    const cols = b.columns.map((col) => {
      const cards = col.cards.filter(keep);
      const over = col.key === 'running' && cards.length > 1;
      return `<section class="col${cards.length ? '' : ' empty'}">
        <header><span class="dot" style="background:var(--${col.key})"></span>${esc(col.label)}
          <b>${cards.length}</b>${col.wip ? `<em class="${over ? 'over' : ''}">WIP ${cards.length}/${col.wip}</em>` : ''}</header>
        ${cards.length ? cards.map((c) => (c.type === 'story' ? storyCard(c) : storyCard(c))).join('') : '<div class="col-empty">暂无卡片</div>'}
      </section>`;
    }).join('');
    const flows = b.flows || [];
    const flowStrip = flows.length ? `<div class="flowstrip">
      ${flows.map((f) => `<button class="flow${f.blocked ? ' blocked' : ''}" data-cmd="go" data-tab="task" title="${esc(f.blocked_reason || '')}">
        <span class="dot" style="background:var(--${f.status})"></span>${esc(f.name || f.title || '')}
        <em>${esc(stateText(f.state))}${f.round ? ` · 第 ${f.round} 轮` : ''}</em>
      </button>`).join('')}
    </div>` : '';
    const wfOptions = [`<option value="">全部项目</option>`]
      .concat((S.workflows || []).map((w) => `<option value="${esc(w.id)}"${ui.wf === w.id ? ' selected' : ''}>${esc(w.name)}</option>`)).join('');
    return `<div class="card">
        <div class="row">
          <div class="grow"><h2 style="margin:0">工作看板</h2>
            <div class="muted">${b.count} 条需求 · ${b.slices || 0} 个切片 · ${b.workflow_count} 个项目 · 阻塞 ${b.blocked}</div></div>
          ${b.archivable ? `<button class="sm ok" data-cmd="item" data-payload='{"archive_done":true}'>归档已完成 ${b.archivable}</button>` : ''}
          ${b.archived ? `<span class="pill mute">已归档 ${b.archived}</span>` : ''}
          <button class="primary sm" data-cmd="go" data-tab="setup">+ 新建故事</button>
        </div>
        <div class="row filters">
          <input type="search" id="boardQ" value="${esc(ui.q)}" placeholder="搜卡号或标题">
          <select id="boardWf">${wfOptions}</select>
        </div>
      </div>
      ${flowStrip}
      <div class="board" style="margin-top:12px">${cols}</div>`;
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
    return `${attention}${expired}${challenge}${attention2}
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
          ${S.workflow?.chatgpt ? `<button data-cmd="openchatgpt">打开绑定的 ${esc(P)}</button>` : ''}
          <button data-cmd="repair" data-payload='{"key":"clean_browser"}' title="投递报 page closed 时点这里">清理专用浏览器</button>
        </div>
      </div>`;
  }

  function executorForm() {
    if (!S.workflow) return '<div class="muted">先在顶部选一个工作流。</div>';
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
  };

  const clock = (at) => {
    const d = new Date((at || 0) * 1000);
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`;
  };

  function logHtml() {
    return `<div class="card">
      <div class="logbar">
        <b>实时日志</b>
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
    if (tab !== 'log' || !logs.live) return;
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

  /* ---------- 渲染 ---------- */
  const FIELD_KEEP = '#newName,#newProject,#newGoal,#draftText,#incomingText,#supplementText,#boardQ,#fixText,#exProject,#exSession,#exModel';

  /* 轮询每 3 秒重画一次，会把正在编辑的输入框整棵子树换掉：焦点掉、光标回到开头、
     中文输入法的候选词被打断——表现就是「打不进字」。所以有输入框在编辑时只刷顶部
     状态，内容等失焦后再补一次画。 */
  let pendingPaint = false;

  function typing() {
    const el = document.activeElement;
    if (!el) return false;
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
    const select = $('#wf');
    const current = S.workflow?.id || '';
    const names = (S.workflows || []).map((w) => w.id + '|' + w.name).join(',');
    if (select.dataset.signature !== names) {
      select.dataset.signature = names;
      select.innerHTML = (S.workflows || []).map((w) =>
        `<option value="${esc(w.id)}">${esc(w.name)}</option>`).join('') || '<option>暂无工作流</option>';
    }
    if (current && select.value !== current) select.value = current;

    // 只重画当前这一页；其余页留着旧的，切过去时 setTab 会重画。
    const draw = { board: boardHtml, setup: setupHtml, task: taskHtml, more: moreHtml }[tab];
    if (draw) views[tab].innerHTML = draw();
    // 日志页只在第一次进来时搭骨架：之后靠增量往 <div id=logpane> 里追加，
    // 整页重画会把滚动位置和选中内容冲掉。
    if (tab === 'log' && !document.getElementById('logpane')) {
      views.log.innerHTML = logHtml();
      renderLogs();
    }
    for (const [key, node] of Object.entries(views)) node.classList.toggle('on', key === tab);
    document.querySelectorAll('[data-tab]').forEach((b) => b.classList.toggle('on', b.dataset.tab === tab));
    document.querySelectorAll(`${FIELD_KEEP},[data-q]`).forEach((el) => {
      const key = el.id || `q:${el.dataset.q}`;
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

  function setTab(next) {
    tab = next;
    location.hash = next;
    paint();
    if (next === 'log') logTick();
  }

  /* ---------- 事件 ---------- */
  document.addEventListener('click', async (event) => {
    const tabButton = event.target.closest('[data-tab]');
    if (tabButton) { setTab(tabButton.dataset.tab); return; }
    const logRow = event.target.closest('#logpane .lrow');
    if (logRow && event.target.classList.contains('lx')) { logRow.classList.toggle('open'); return; }
    const button = event.target.closest('[data-cmd]');
    if (!button) return;
    event.preventDefault();
    const cmd = button.dataset.cmd;
    let payload = {};
    try { payload = button.dataset.payload ? JSON.parse(button.dataset.payload) : {}; } catch (e) { payload = {}; }
    if (button.dataset.id) payload.id = button.dataset.id;

    if (cmd === 'go') { setTab(button.dataset.tab || 'board'); return; }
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
    if (cmd === 'setup_new') {
      const name = ($('#newName')?.value || '').trim();
      const project = ($('#newProject')?.value || '').trim();
      const goal = ($('#newGoal')?.value || '').trim();
      if (!name || !project || !goal) { toast('名称、项目目录、诉求都要填'); return; }
      await act('setup_new', { name, project, goal }, '立项已启动');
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
    if (event.target.id === 'wf') { await act('select', { id: event.target.value }); return; }
    if (event.target.id === 'boardWf') { ui.wf = event.target.value; paint(); return; }
    if (event.target.id === 'wfFilter') { await act('select', { id: event.target.value }); return; }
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

  window.addEventListener('hashchange', () => { setTab(location.hash.replace('#', '') || 'board'); });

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

  if (!['board', 'setup', 'task', 'log', 'more'].includes(tab)) tab = 'board';
  poll();
  if (tab === 'log') logTick();
})();
