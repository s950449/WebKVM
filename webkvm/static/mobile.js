'use strict';

// 手機 / 平板的觸控介面：系統鍵盤輸入、特殊鍵列與觸控手勢。
// 在 app.js 之後載入，共用它的 send()、KEYMAP 與滑鼠狀態。
if (touchUI) (() => {
  const osk = $('#osk');
  const stage = $('#stage');
  document.body.classList.add('touch');

  // ---------- 版面 ----------

  // iOS 彈出鍵盤時只縮小 visualViewport，版面要自己跟上
  const vv = window.visualViewport;
  function layout() {
    const st = document.body.style;
    st.setProperty('--vv-height', Math.round(vv.height * vv.scale) + 'px');
    st.setProperty('--vv-top', Math.max(0, Math.round(vv.offsetTop)) + 'px');
  }
  if (vv) {
    vv.addEventListener('resize', layout);
    vv.addEventListener('scroll', layout);
    layout();
  }

  const setMenu = (on) => {
    document.body.classList.toggle('menu', on);
    $('#btn-menu').setAttribute('aria-expanded', String(on));
  };
  $('#btn-menu').addEventListener('click', () => setMenu(!document.body.classList.contains('menu')));
  // iPhone 的 Safari 不支援一般元素全螢幕
  if (!document.documentElement.requestFullscreen) $('#btn-fs').hidden = true;

  // ---------- 修飾鍵與按鍵 ----------

  const SHIFT = 0xe1;
  const DOUBLE_TAP = 400;
  // usage → { el, state: 0 放開 / 1 只對下一個鍵有效 / 2 鎖定, at }
  const mods = new Map();

  function setMod(u, state) {
    const m = mods.get(u);
    if (!m.state !== !state) send({ t: state ? 'kd' : 'ku', c: u });
    m.state = state;
    m.el.setAttribute('aria-pressed', String(state > 0));
    m.el.classList.toggle('locked', state === 2);
  }

  function tapMod(u) {
    const m = mods.get(u);
    const now = performance.now();
    if (m.state === 0) setMod(u, 1);
    else if (m.state === 1 && now - m.at < DOUBLE_TAP) setMod(u, 2);
    else setMod(u, 0);
    m.at = now;
  }

  const anyMod = () => [...mods.values()].some((m) => m.state);

  function endOneShot() {
    for (const [u, m] of mods) if (m.state === 1) setMod(u, 0);
  }

  function tapKey(u, shift = false) {
    const addShift = shift && !mods.get(SHIFT).state;
    if (addShift) send({ t: 'kd', c: SHIFT });
    send({ t: 'kd', c: u });
    send({ t: 'ku', c: u });
    if (addShift) send({ t: 'ku', c: SHIFT });
    endOneShot();
  }

  // 被控端的按鍵已全部放開（按鈕、切到背景、斷線），只需同步畫面狀態
  document.addEventListener('webkvm:release', () => {
    for (const m of mods.values()) {
      m.state = 0;
      m.el.setAttribute('aria-pressed', 'false');
      m.el.classList.remove('locked');
    }
    clearTimeout(upTimer);
    upTimer = null;
    gesture = null;
  });

  // ---------- 特殊鍵列 ----------

  const REPEAT_DELAY = 400;
  const REPEAT_EVERY = 60;

  function makeButton(row, label, title) {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = label;
    if (title) {
      b.title = title;
      b.setAttribute('aria-label', title);
    }
    row.append(b);
    return b;
  }

  function onPress(b, fn, repeat) {
    let timer = null;
    const stop = () => {
      clearTimeout(timer);
      timer = null;
    };
    const again = () => {
      fn();
      timer = setTimeout(again, REPEAT_EVERY);
    };
    b.addEventListener('pointerdown', () => {
      fn();
      stop();
      if (repeat) timer = setTimeout(again, REPEAT_DELAY);
    });
    for (const t of ['pointerup', 'pointercancel', 'lostpointercapture']) b.addEventListener(t, stop);
    document.addEventListener('visibilitychange', stop);
    // 輔助工具觸發的 click 沒有 pointer 事件
    b.addEventListener('click', (e) => { if (e.detail === 0) fn(); });
  }

  const keys = $('#keys');
  // 按按鍵列時不要搶走輸入框的焦點，否則系統鍵盤會收起
  keys.addEventListener('mousedown', (e) => e.preventDefault());
  keys.addEventListener('contextmenu', (e) => e.preventDefault());

  function makeRow(cls) {
    const row = document.createElement('div');
    row.className = 'row' + (cls ? ' ' + cls : '');
    keys.append(row);
    return row;
  }
  const comboRow = makeRow('wide');
  const fnRow = makeRow();
  const mainRow = makeRow();
  comboRow.hidden = fnRow.hidden = true;

  const addKey = (row, label, code, repeat = false, title = '') =>
    onPress(makeButton(row, label, title), () => tapKey(KEYMAP[code]), repeat);

  function addMod(label, code) {
    const el = makeButton(mainRow, label);
    el.setAttribute('aria-pressed', 'false');
    mods.set(KEYMAP[code], { el, state: 0, at: 0 });
    onPress(el, () => tapMod(KEYMAP[code]));
  }

  function addPanel(label, title, row, other) {
    const b = makeButton(mainRow, label, title);
    b.setAttribute('aria-expanded', 'false');
    row.toggleButton = b;
    onPress(b, () => {
      row.hidden = !row.hidden;
      other.hidden = true;
      b.setAttribute('aria-expanded', String(!row.hidden));
      if (other.toggleButton) other.toggleButton.setAttribute('aria-expanded', 'false');
    });
  }

  const kbdButton = makeButton(mainRow, '⌨', '系統鍵盤');
  kbdButton.setAttribute('aria-pressed', 'false');
  addKey(mainRow, 'Esc', 'Escape');
  addKey(mainRow, 'Tab', 'Tab', true);
  addMod('Ctrl', 'ControlLeft');
  addMod('Shift', 'ShiftLeft');
  addMod('Alt', 'AltLeft');
  addMod('Win', 'MetaLeft');
  addPanel('Fn', '功能鍵', fnRow, comboRow);
  addPanel('⋯', '組合鍵', comboRow, fnRow);
  addKey(mainRow, '←', 'ArrowLeft', true, '左');
  addKey(mainRow, '↑', 'ArrowUp', true, '上');
  addKey(mainRow, '↓', 'ArrowDown', true, '下');
  addKey(mainRow, '→', 'ArrowRight', true, '右');
  addKey(mainRow, 'Del', 'Delete', true);

  for (let i = 1; i <= 12; i++) addKey(fnRow, 'F' + i, 'F' + i);
  for (const [label, code, repeat] of [
    ['Home', 'Home'], ['End', 'End'], ['PgUp', 'PageUp', true], ['PgDn', 'PageDown', true],
    ['Ins', 'Insert'], ['PrtSc', 'PrintScreen'], ['Pause', 'Pause'], ['Caps', 'CapsLock'], ['Menu', 'ContextMenu'],
  ]) addKey(fnRow, label, code, repeat);

  for (const [label, ...codes] of [
    ['Ctrl+Alt+Del', 'ControlLeft', 'AltLeft', 'Delete'],
    ['Ctrl+Shift+Esc', 'ControlLeft', 'ShiftLeft', 'Escape'],
    ['Alt+Tab', 'AltLeft', 'Tab'],
    ['Alt+F4', 'AltLeft', 'F4'],
    ['Win', 'MetaLeft'],
    ['Win+L', 'MetaLeft', 'KeyL'],
    ['Win+D', 'MetaLeft', 'KeyD'],
    ['Win+R', 'MetaLeft', 'KeyR'],
    ['Ctrl+Alt+T', 'ControlLeft', 'AltLeft', 'KeyT'],
  ]) {
    onPress(makeButton(comboRow, label), () => {
      send({ t: 'combo', c: codes.map((c) => KEYMAP[c]) });
      endOneShot();
    });
  }

  // ---------- 系統鍵盤 ----------
  // 虛擬鍵盤的 keydown 不可靠，改為比對輸入框內容的變化。
  // 框內預先放填充文字，讓 Backspace 永遠有東西可刪；分成短單字，長按時的整字刪除才不會一次刪光。

  const FILL = '0 '.repeat(60) + '\n';
  const FILL_LOW = 40;
  let last = '';
  let composing = false;
  let idleTimer = null;

  function resetOsk() {
    clearTimeout(idleTimer);
    osk.value = last = FILL;
    osk.setSelectionRange(FILL.length, FILL.length);
  }

  const PUNCT = {
    ' ': ['Space'], '\n': ['Enter'], '\t': ['Tab'],
    '-': ['Minus'], _: ['Minus', 1], '=': ['Equal'], '+': ['Equal', 1],
    '[': ['BracketLeft'], '{': ['BracketLeft', 1], ']': ['BracketRight'], '}': ['BracketRight', 1],
    '\\': ['Backslash'], '|': ['Backslash', 1], ';': ['Semicolon'], ':': ['Semicolon', 1],
    "'": ['Quote'], '"': ['Quote', 1], '`': ['Backquote'], '~': ['Backquote', 1],
    ',': ['Comma'], '<': ['Comma', 1], '.': ['Period'], '>': ['Period', 1],
    '/': ['Slash'], '?': ['Slash', 1],
  };

  // US 鍵盤配置下的字元 → [KEYMAP 名稱, 是否需要 Shift]
  function charKey(ch) {
    if (/^[a-z]$/i.test(ch)) return ['Key' + ch.toUpperCase(), ch < 'a'];
    if (/^[0-9]$/.test(ch)) return ['Digit' + ch, false];
    const d = ')!@#$%^&*('.indexOf(ch);
    return d >= 0 ? ['Digit' + d, true] : PUNCT[ch];
  }

  // iOS 的智慧標點與中文鍵盤的全形符號換回 ASCII
  const toAscii = (s) => s
    .replace(/[‘’]/g, "'").replace(/[“”]/g, '"')
    .replace(/—/g, '--').replace(/–/g, '-').replace(/…/g, '...')
    .replace(/[\u{3000}\u{a0}]/gu, ' ')
    .replace(/[！-～]/g, (c) => String.fromCharCode(c.charCodeAt(0) - 0xfee0));

  function typeText(text) {
    let s = toAscii(text);
    // 伺服器的 txt 會忽略按住的修飾鍵，所以有修飾鍵時逐鍵送
    while (s && anyMod()) {
      const k = charKey(s[0]);
      s = s.slice(1);
      if (k) tapKey(KEYMAP[k[0]], !!k[1]);
    }
    for (; s; s = s.slice(5000)) send({ t: 'txt', s: s.slice(0, 5000) });
  }

  function syncOsk() {
    const v = osk.value;
    if (v === last) return;
    const min = Math.min(v.length, last.length);
    let p = 0;
    while (p < min && v[p] === last[p]) p++;
    let tail = 0;
    // 改到填充文字代表游標不在結尾，只取真正變動的部分
    if (p < FILL.length) while (tail < min - p && v[v.length - 1 - tail] === last[last.length - 1 - tail]) tail++;
    const typed = Math.max(0, last.length - FILL.length);
    const del = Math.min(last.length - p - tail, typed + 8); // 全選後刪除時不要送出一長串 Backspace
    const add = v.slice(p, v.length - tail);
    last = v;
    for (let i = 0; i < del; i++) tapKey(KEYMAP.Backspace);
    if (add) typeText(add);

    clearTimeout(idleTimer);
    if (v.length < FILL_LOW || v.length > FILL.length + 500) resetOsk();
    else idleTimer = setTimeout(() => { if (!composing) resetOsk(); }, 1000);
  }

  osk.addEventListener('compositionstart', () => {
    composing = true;
    clearTimeout(idleTimer);
  });
  osk.addEventListener('compositionend', () => {
    composing = false;
    setTimeout(() => { if (!composing) syncOsk(); });
  });
  osk.addEventListener('input', () => { if (!composing) syncOsk(); });

  // 外接鍵盤的方向鍵、Esc、Ctrl+C 等不會改變輸入框內容，直接送出；一般文字仍由 input 處理
  const FROM_INPUT = ['Backspace', 'Enter', 'NumpadEnter', 'Space'];
  osk.addEventListener('keydown', (e) => {
    const u = KEYMAP[e.code];
    if (u === undefined || u >= 0xe0 || e.isComposing) return;
    const chord = e.ctrlKey || e.altKey || e.metaKey;
    if (!chord && (e.key.length === 1 || FROM_INPUT.includes(e.code))) return;
    if (!chord && ['Process', 'Unidentified', 'Dead'].includes(e.key)) return;
    e.preventDefault();
    const held = [[e.ctrlKey, 0xe0], [e.shiftKey, SHIFT], [e.altKey, 0xe2], [e.metaKey, 0xe3]]
      .filter(([on, m]) => on || mods.get(m).state).map(([, m]) => m);
    send({ t: 'combo', c: [...held, u] });
    endOneShot();
  });

  osk.addEventListener('focus', () => {
    resetOsk();
    setMenu(false);
    document.body.classList.add('kbd');
    kbdButton.setAttribute('aria-pressed', 'true');
  });
  osk.addEventListener('blur', () => {
    composing = false;
    clearTimeout(idleTimer);
    document.body.classList.remove('kbd');
    kbdButton.setAttribute('aria-pressed', 'false');
  });

  // iOS 只有在 click 這類使用者手勢中呼叫 focus() 才會彈出鍵盤
  kbdButton.addEventListener('click', () => {
    if (document.activeElement === osk) osk.blur();
    else osk.focus({ preventScroll: true });
  });

  // ---------- 觸控手勢 ----------

  const SLOP = 8; // 移動超過這個距離（px）就不算輕點
  const TAP_MS = 300;
  const DRAG_MS = 220; // 輕點後左鍵保持按住這麼久，期間再碰就是拖曳或連點
  const SCROLL_PX = 24; // 每格滾輪對應的手指距離

  let touchMode = 'pad';
  try { if (localStorage.getItem('webkvm.touch') === 'direct') touchMode = 'direct'; } catch { /* 無法讀取偏好 */ }
  $('#sel-touch').value = touchMode;
  $('#sel-touch').addEventListener('change', (e) => {
    touchMode = e.target.value;
    try { localStorage.setItem('webkvm.touch', touchMode); } catch { /* 無法儲存偏好 */ }
  });
  // 相對滑鼠無法指定位置，一律當觸控板用
  const isDirect = () => touchMode === 'direct' && mouseMode === 'abs';

  const cur = { x: 2048, y: 2048 }; // 觸控板模式的游標位置（0–4095）
  let fracX = 0;
  let fracY = 0;
  let gesture = null;
  let upTimer = null;

  function setButtons(b) {
    buttons = b;
    flushMouse();
    if (mouseMode === 'abs') send({ t: 'ma', x: Math.round(cur.x), y: Math.round(cur.y), b });
    else send({ t: 'mr', dx: 0, dy: 0, b });
    if (!b) endOneShot(); // Ctrl + 點按之後放開 Ctrl
  }

  function finishClick() {
    if (!upTimer) return;
    clearTimeout(upTimer);
    upTimer = null;
    setButtons(0);
  }

  function click(b, holdMs) {
    finishClick();
    setButtons(b);
    upTimer = setTimeout(finishClick, holdMs);
  }

  function moveTo(t) {
    Object.assign(cur, absPos(t));
    pendingAbs = { x: cur.x, y: cur.y };
    scheduleMouse();
  }

  function moveBy(dx, dy, dt) {
    const r = canvas.getBoundingClientRect();
    const speed = Math.hypot(dx, dy) / Math.max(dt, 1);
    const k = Math.min(0.5 + speed * 1.2, 3); // 慢速精準、快速跨越畫面
    if (mouseMode === 'abs') {
      const clamp = (v) => Math.min(Math.max(v, 0), 4095);
      cur.x = clamp(cur.x + dx * k / r.width * 4095);
      cur.y = clamp(cur.y + dy * k / r.height * 4095);
      pendingAbs = { x: Math.round(cur.x), y: Math.round(cur.y) };
    } else {
      fracX += dx * k * canvas.width / r.width;
      fracY += dy * k * canvas.height / r.height;
      const ix = Math.trunc(fracX);
      const iy = Math.trunc(fracY);
      fracX -= ix;
      fracY -= iy;
      relX += ix;
      relY += iy;
    }
    scheduleMouse();
  }

  function center(touches) {
    let x = 0;
    let y = 0;
    for (const t of touches) {
      x += t.clientX / touches.length;
      y += t.clientY / touches.length;
    }
    return { clientX: x, clientY: y };
  }

  // 手指數量改變時中心點會跳動，重新取基準
  function rebase(g, e) {
    const c = center(e.targetTouches);
    g.x = g.x0 = c.clientX;
    g.y = g.y0 = c.clientY;
    g.t = e.timeStamp;
  }

  stage.addEventListener('touchstart', (e) => {
    e.preventDefault(); // 不產生模擬滑鼠事件，避免焦點離開輸入框
    setMenu(false);
    if (document.activeElement !== osk) canvas.focus({ preventScroll: true }); // 讓外接鍵盤可用
    const n = e.targetTouches.length;
    if (!gesture) {
      gesture = { t0: e.timeStamp, fingers: 0, moved: false, held: false, scroll: 0, first: center(e.targetTouches) };
      if (upTimer && buttons === 1 && !isDirect()) { // 輕點後馬上再碰：左鍵保持按住
        clearTimeout(upTimer);
        upTimer = null;
        gesture.held = true;
      } else {
        finishClick();
      }
    }
    if (n > 1 && gesture.held) {
      gesture.held = false;
      setButtons(0);
    }
    gesture.fingers = Math.max(gesture.fingers, n);
    rebase(gesture, e);
  }, { passive: false });

  stage.addEventListener('touchmove', (e) => {
    e.preventDefault();
    const g = gesture;
    if (!g) return;
    const c = center(e.targetTouches);
    if (!g.moved) {
      if (Math.hypot(c.clientX - g.x0, c.clientY - g.y0) < SLOP) return;
      g.moved = true;
      if (g.fingers === 1 && isDirect()) { // 從手指按下的位置開始拖曳
        Object.assign(cur, absPos(g.first));
        setButtons(1);
        g.held = true;
      }
    }
    const dx = c.clientX - g.x;
    const dy = c.clientY - g.y;
    if (g.fingers === 1) {
      if (isDirect()) moveTo(c);
      else moveBy(dx, dy, e.timeStamp - g.t);
    } else if (g.fingers === 2 && e.targetTouches.length === 2) {
      g.scroll += dy;
      const steps = Math.trunc(g.scroll / SCROLL_PX);
      if (steps) {
        g.scroll -= steps * SCROLL_PX;
        send({ t: 'mw', d: Math.max(-10, Math.min(10, steps)) }); // 內容跟著手指走；HID 正值為向上
      }
    }
    g.x = c.clientX;
    g.y = c.clientY;
    g.t = e.timeStamp;
  }, { passive: false });

  stage.addEventListener('touchend', (e) => {
    e.preventDefault();
    const g = gesture;
    if (!g) return;
    if (e.targetTouches.length) {
      rebase(g, e);
      return;
    }
    gesture = null;
    const tap = !g.moved && e.timeStamp - g.t0 < TAP_MS;
    if (g.held) setButtons(0);
    if (!tap || g.fingers > 2) return;
    if (isDirect()) Object.assign(cur, absPos(g.first));
    if (g.fingers === 2) click(2, 50);
    else click(1, isDirect() ? 50 : DRAG_MS);
  }, { passive: false });

  stage.addEventListener('touchcancel', () => {
    gesture = null;
    finishClick();
    if (buttons) setButtons(0);
  });

  flashHint('單指移動 · 輕點左鍵 · 雙指輕點右鍵 · 雙指滑動捲動\n輕點後再按住可拖曳');
})();
