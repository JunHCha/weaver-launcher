/* Native owns data, revisions, durable commands and undo deadlines. DOM only displays text. */
(() => {
  'use strict';
  const panel = document.getElementById('panel');
  const status = document.getElementById('status');
  const screenInstanceId = decodeURIComponent(location.hash.slice(1));
  const requestPrefix = crypto.randomUUID();
  let nextRequest = 0, stateVersion = -1, generation = null;
  let rows = [], restored = false, saveTimer;
  function saveUiState() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => command("saveUiState", {scrollAnchor:String(Math.round(window.scrollY)), focusTarget:document.activeElement?.dataset?.packageId || ""}), 100);
  }
  window.addEventListener("scroll", saveUiState, {passive:true});
  document.addEventListener("focusin", saveUiState);
  const requests = new Map();
  function node(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }
  function command(type, payload = {}) {
    const requestId = `${requestPrefix}-${++nextRequest}`;
    requests.set(requestId, type);
    try {
      if (!window.ApprovalNative) throw new Error('unavailable');
      window.ApprovalNative.postMessage(JSON.stringify({bridgeVersion:1, requestId, screenInstanceId, type, payload}));
    } catch (_) { requests.delete(requestId); status.textContent = '패널 연결을 확인해 주세요'; }
  }
  let lastHeight = 0;
  function reportHeight() {
    const height = Math.ceil(document.body.getBoundingClientRect().bottom + window.scrollY);
    if (height > 0 && height <= 20000 && height !== lastHeight) {
      lastHeight = height;
      command("reportHeight", {height});
    }
  }
  new ResizeObserver(reportHeight).observe(document.body);
  function action(type, row, extra = {}) {
    command(type, {packageId:row.packageId, expectedRevision:row.revision, ...extra});
  }
  function render(snapshot) {
    if (!Number.isSafeInteger(snapshot.stateVersion) || snapshot.stateVersion <= stateVersion) return;
    if (generation !== null && snapshot.generation !== generation) {
      rows = []; panel.replaceChildren(); status.textContent = '연결이 바뀌었습니다. 패널을 다시 열어 주세요'; return;
    }
    generation = snapshot.generation;
    stateVersion = snapshot.stateVersion;
    rows = snapshot.rows || [];
    panel.replaceChildren();
    const waiting = rows.filter(row => !row.pendingReject);
    const heading = node('div','sh');
    heading.append(node('h3', '', `승인 대기 ${waiting.length}`), node('small','', '‹ 밀어서 거절'));
    panel.append(heading);
    for (const row of rows) {
      if (row.pendingReject) {
        const toast = node('div','toast'); toast.setAttribute('role', 'status');
        toast.append(node('span','', `‘${row.title}’ 거절함 · 문서에 반영 안 함`));
        const undo = node('button','', '되돌리기');
        undo.onclick = () => action('undoReject',row,{undoId:row.pendingReject.undoId});
        toast.append(undo); panel.append(toast); continue;
      }
      const wrapper = node('div','swipe');
      wrapper.append(node('div','under','거절'));
      const button = node('button','ap');
      button.dataset.packageId = row.packageId;
      button.append(node('div','t',row.title));
      const meta = node('div','m'); meta.append(node('span','',row.meta));
      if (row.badge) meta.append(node('span','badge',row.badge));
      const grip = node('span','grip','‹‹'); grip.setAttribute('aria-hidden','true');
      button.append(meta,grip);
      let x = null, y = null, dx = 0, dragged = false;
      button.onclick = () => { if (!dragged && row.readable) action('openReview',row); };
      button.onpointerdown = event => { x = event.clientX; y = event.clientY; dx = 0; dragged = false; };
      button.onpointermove = event => {
        if (x === null || !row.readable) return;
        dx = event.clientX-x;
        if (Math.abs(event.clientY-y) > Math.abs(dx) && !dragged) { x = null; return; }
        if (dx < -12) { dragged = true; button.style.transform = `translateX(${Math.max(-100,dx)}px)`; }
      };
      button.onpointerup = () => {
        if (x !== null && dragged && dx < -64) action('scheduleReject',row,{commandId:crypto.randomUUID()});
        x = null; button.style.transform = '';
      };
      button.onpointercancel = () => { x = null; dx = 0; dragged = false; button.style.transform = ''; };
      // Keyboard and TalkBack alternative to the gesture, available without an extra bridge API.
      button.onkeydown = event => { if (event.key === 'Delete' && row.readable) action('scheduleReject',row,{commandId:crypto.randomUUID()}); };
      button.setAttribute('aria-description','눌러 검토. 왼쪽으로 밀어 거절. 검토 화면에도 거절 버튼이 있습니다.');
      wrapper.append(button); panel.append(wrapper);
    }
    if (!restored) {
      restored = true;
      const state = snapshot.uiState || {};
      document.fonts.ready.then(() => {
        if (state.focusTarget) Array.from(panel.querySelectorAll('button.ap')).find(button => button.dataset.packageId === state.focusTarget)?.focus({preventScroll:true});
        const y = Number(state.scrollAnchor);
        if (Number.isFinite(y) && y >= 0 && y <= 1000000) window.scrollTo(0, y);
      }).catch(() => {});
    }
    status.textContent = snapshot.stale ? '오래된 정보입니다. 새로고침해 주세요' : (snapshot.error ? '승인 목록을 불러오지 못했어요' : '');
    reportHeight();
  }
  window.approvalPanel = Object.freeze({receive(raw) {
    try {
      const message = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (message.type === 'approvalsChanged') { render(message.payload); return; }
      if (message.screenInstanceId !== screenInstanceId || !requests.has(message.requestId)) return;
      const type = requests.get(message.requestId); requests.delete(message.requestId);
      if (!message.ok) { status.textContent = '작업을 완료하지 못했어요. 목록을 다시 확인해 주세요'; return; }
      if (type === 'ready' || type === 'getApprovals') render(message.payload);
    } catch (_) { status.textContent = '패널을 표시하지 못했어요'; }
  }});
  window.addEventListener('error', () => { status.textContent = '패널을 표시하지 못했어요'; });
  window.addEventListener('unhandledrejection', () => { status.textContent = '작업을 완료하지 못했어요'; });
  if (window.ApprovalNative) window.ApprovalNative.onmessage = event => window.approvalPanel.receive(event.data);
  command('ready');
})();
