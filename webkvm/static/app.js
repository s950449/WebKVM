'use strict';

const $ = (s) => document.querySelector(s);

// 別的網頁可用 window.open('…/#screen') 讓畫面一開啟就取得焦點，再誘騙使用者打字送到被控端。
// 本頁不使用網址片段，所以一律清掉，並取消它造成的焦點；要先點一下畫面才會開始送出按鍵
function dropFragment() {
  if (!location.hash) return;
  history.replaceState(null, '', location.pathname + location.search);
  if (document.activeElement) document.activeElement.blur();
}
dropFragment();
window.addEventListener('hashchange', dropFragment);
const canvas = $('#screen');
const ctx = canvas.getContext('2d', { alpha: false, desynchronized: true });
const overlay = $('#overlay');
const hint = $('#hint');
// 主要輸入是手指的裝置（手機、平板）改用 mobile.js 的觸控介面
const touchUI = matchMedia('(pointer: coarse)').matches;
const wsUrl = (p) => (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + p;

let overlayTimer = null;

// delay：短暫中斷時先保留最後的畫面，超過這段時間（毫秒）才蓋上訊息
function showOverlay(text, delay = 0) {
  clearTimeout(overlayTimer);
  overlayTimer = null;
  if (text && delay && overlay.hidden) {
    overlayTimer = setTimeout(() => showOverlay(text), delay);
    return;
  }
  overlay.textContent = text || '';
  overlay.hidden = !text;
}

function setPill(el, cls, title) {
  el.className = 'pill' + (cls ? ' ' + cls : '');
  if (title !== undefined) el.title = title;
}

async function checkAuth() {
  try {
    const r = await fetch('/api/session');
    if (r.status === 401) location.href = '/login';
  } catch { /* 伺服器暫時離線 */ }
}

// ---------- 連線 ----------

const RETRY_MS = [250, 500, 1000, 2000, 3500, 5000];
const CONNECT_TIMEOUT = 8000;
const PROBE_TIMEOUT = 3000; // 回到前景或網路恢復時，這麼久沒有回應就換一條連線
const WS_SESSION_ENDED = 4401; // 與 server.py 相同

const links = [];

// 會自動重連的 WebSocket。每秒 ping 一次：網路無聲中斷時瀏覽器可能要好幾分鐘才發現，
// 所以 deadAfter 毫秒內沒有收到任何資料就自行放棄並重連。
// on.up()、on.down()、on.text(obj)、on.data(ArrayBuffer)；on.background 為 true 時背景分頁也會重連
function makeLink(path, deadAfter, on) {
  let ws = null;
  let wanted = false;
  let tries = 0;
  let timer = null;
  let probeTimer = null;
  let openedAt = 0;
  let lastRx = 0;

  const link = {
    rtt: null,
    get open() { return !!ws && ws.readyState === WebSocket.OPEN; },
    get buffered() { return ws ? ws.bufferedAmount : 0; },
    send(m) { if (link.open) ws.send(JSON.stringify(m)); },
    start() {
      wanted = true;
      if (!ws && !timer) connect();
    },
    stop() {
      wanted = false;
      clearTimeout(timer);
      timer = null;
      detach();
    },
    // 收到有用的資料才算連線成功；只看 open 的話，一開就斷的連線會不停快速重試
    ok() { tries = 0; },
    reconnect() {
      detach();
      on.down();
      clearTimeout(timer);
      timer = null;
      if (wanted) schedule();
    },
    // 使用者回到頁面或網路恢復：立刻重試；看似正常的連線則確認是否還活著
    kick() {
      if (!wanted) return;
      if (!ws) {
        tries = 0;
        clearTimeout(timer);
        timer = null;
        connect();
        return;
      }
      if (!link.open || probeTimer) return;
      lastRx = performance.now();
      const since = lastRx;
      ping();
      probeTimer = setTimeout(() => {
        probeTimer = null;
        if (lastRx === since) link.reconnect();
      }, PROBE_TIMEOUT);
    },
    check(now) {
      if (!ws) return;
      if (ws.readyState === WebSocket.CONNECTING) {
        if (now - openedAt > CONNECT_TIMEOUT) link.reconnect();
      } else if (now - lastRx > deadAfter * 2 ** Math.min(tries, 3)) {
        // 訊息要整則收完才看得到；極慢的網路可能是大影格還在傳，所以每次失敗都多等一些
        link.reconnect();
      } else {
        ping();
      }
    },
  };

  function ping() {
    link.send({ t: 'ping', id: performance.now() });
  }

  // 先解除事件再關閉：斷掉的連線可能很久以後才觸發 onclose，不能影響新的連線
  function detach() {
    clearTimeout(probeTimer);
    probeTimer = null;
    link.rtt = null;
    if (!ws) return;
    ws.onopen = ws.onmessage = ws.onclose = null;
    ws.close();
    ws = null;
  }

  function schedule() {
    if (document.hidden && !on.background) return; // 回到前景時由 kick() 重試
    const ms = RETRY_MS[Math.min(tries++, RETRY_MS.length - 1)];
    timer = setTimeout(connect, ms * (0.8 + Math.random() * 0.4));
  }

  function connect() {
    timer = null;
    ws = new WebSocket(wsUrl(path()));
    ws.binaryType = 'arraybuffer';
    openedAt = lastRx = performance.now();
    let opened = false;
    ws.onopen = () => {
      opened = true;
      lastRx = performance.now();
      if (on.up) on.up();
      ping();
    };
    ws.onmessage = (ev) => {
      lastRx = performance.now();
      if (typeof ev.data !== 'string') {
        on.data(ev.data);
        return;
      }
      const m = JSON.parse(ev.data);
      if (m.t === 'pong') link.rtt = performance.now() - m.id;
      else on.text(m);
    };
    ws.onclose = (ev) => {
      if (ev.code === WS_SESSION_ENDED) {
        location.href = '/login';
        return;
      }
      if (!opened) checkAuth(); // 握手被拒時瀏覽器不會告訴我們 HTTP 狀態碼
      link.reconnect();
    };
  }

  links.push(link);
  return link;
}

setInterval(() => {
  if (document.hidden) return; // 背景分頁的計時器會被節流，判斷不準
  const now = performance.now();
  for (const l of links) l.check(now);
}, 1000);

const kickAll = () => links.forEach((l) => l.kick());
document.addEventListener('visibilitychange', () => { if (!document.hidden) kickAll(); });
window.addEventListener('online', kickAll);
window.addEventListener('pageshow', (e) => { if (e.persisted) kickAll(); });

// ---------- 版面 ----------

function fit() {
  const s = $('#stage');
  const k = Math.min(s.clientWidth / canvas.width, s.clientHeight / canvas.height);
  canvas.style.width = Math.floor(canvas.width * k) + 'px';
  canvas.style.height = Math.floor(canvas.height * k) + 'px';
}
new ResizeObserver(fit).observe($('#stage'));

// ---------- 影像 (AV1 / H.264 over WebSocket → WebCodecs) ----------

let decoder = null;
let codec = null;
let streamCodec = 'h264';
let waitKey = true;
let noAv1 = false; // 此瀏覽器無法解碼 AV1，請伺服器改用 H.264
let decodeFails = 0; // 連續解碼失敗次數，成功輸出影格後歸零
let fedAt = 0; // 上次輸出影格後，第一個送進解碼器的時間；0 表示沒有在等
let fed = 0;
let lastFrameAt = 0;
let videoTitle = '';
let videoError = false; // 狀態燈顯示錯誤中，直到下一個影格成功解碼
let frames = 0;
let bytes = 0;

function avcCodec(au) {
  for (let i = 0; i + 6 < au.length; i++) {
    if (au[i] === 0 && au[i + 1] === 0 && au[i + 2] === 1 && (au[i + 3] & 0x1f) === 7) {
      return 'avc1.' + [au[i + 4], au[i + 5], au[i + 6]]
        .map((b) => b.toString(16).padStart(2, '0')).join('');
    }
  }
  return null;
}

function resetDecoder() {
  if (decoder && decoder.state !== 'closed') decoder.close();
  decoder = null;
  codec = null;
  waitKey = true;
  fed = fedAt = 0;
}

// 丟棄目前的解碼狀態並向伺服器要求關鍵影格
function recoverDecoder() {
  resetDecoder();
  videoLink.send({ t: 'key' });
}

function decodeFailed(reason) {
  console.warn('decoder error', reason);
  decodeFails++;
  if (streamCodec !== 'h264' && decodeFails >= 2 && !noAv1) {
    // 宣稱支援但實際上解不出來：重新連線，請伺服器改用 H.264
    noAv1 = true;
    decodeFails = 0;
    resetDecoder();
    videoLink.reconnect();
    return;
  }
  if (decodeFails < 3) {
    recoverDecoder();
    return;
  }
  resetDecoder();
  videoError = true;
  showOverlay('瀏覽器無法解碼此影像格式: ' + streamCodec);
  setPill($('#st-video'), 'bad', '解碼失敗');
  setTimeout(() => { if (!decoder) recoverDecoder(); }, 5000);
}

function newDecoder(c) {
  const d = new VideoDecoder({
    output: (f) => {
      if (canvas.width !== f.displayWidth || canvas.height !== f.displayHeight) {
        canvas.width = f.displayWidth;
        canvas.height = f.displayHeight;
        fit();
      }
      ctx.drawImage(f, 0, 0);
      f.close();
      frames++;
      fed = fedAt = decodeFails = 0;
      lastFrameAt = performance.now();
      canvas.classList.remove('stale');
      videoLink.ok();
      videoError = false;
      if (!overlay.hidden || overlayTimer) showOverlay('');
    },
    error: (e) => { if (d === decoder) decodeFailed(e); },
  });
  d.configure({ codec: c, optimizeForLatency: true });
  return d;
}

function onVideoData(buf) {
  const u8 = new Uint8Array(buf);
  const key = (u8[0] & 1) === 1;
  const ts = Number(new DataView(buf).getBigUint64(1));
  const data = u8.subarray(9);
  bytes += buf.byteLength;
  // 每個影格都要回報，伺服器靠它判斷網路是否塞車
  videoLink.send({ t: 'ack', ts });

  if (key) {
    const c = streamCodec === 'h264' ? avcCodec(data) : streamCodec;
    if (c && (c !== codec || !decoder)) {
      resetDecoder();
      try {
        decoder = newDecoder(c);
        codec = c;
      } catch (e) {
        decodeFailed(e);
        return;
      }
    }
    waitKey = false;
  }
  if (waitKey || !decoder) return;
  if (!key && decoder.decodeQueueSize > 8) {
    waitKey = true; // 解碼跟不上，跳到下一個關鍵影格
    videoLink.send({ t: 'key' });
    return;
  }
  decoder.decode(new EncodedVideoChunk({ type: key ? 'key' : 'delta', timestamp: ts, data }));
  fed++;
  if (!fedAt) fedAt = performance.now();
}

const videoLink = makeLink(() => '/ws/video' + (noAv1 ? '?av1=0' : ''), 10000, {
  data: onVideoData,
  up() {
    if (videoPaused) videoLink.send({ t: 'pause' }); // 背景分頁換了新連線，伺服器不知道要暫停
  },
  text(m) {
    if (m.t === 'probe') {
      videoLink.send(m);
    } else if (m.t === 'info') {
      videoError = false;
      resetDecoder();
      streamCodec = m.codec || 'h264';
      videoTitle = `${m.width}x${m.height}@${m.fps} · ${m.encoder}`;
      showOverlay('等待畫面…', 1500);
      setPill($('#st-video'), 'ok', videoTitle);
    } else if (m.t === 'error') {
      videoError = true;
      showOverlay('影像擷取錯誤：\n' + m.msg);
      setPill($('#st-video'), 'bad', m.msg);
    } else if (m.t === 'flow' && !videoError) {
      const slow = m.q > 100 || m.skips > 0;
      setPill($('#st-video'), slow ? 'warn' : 'ok', `${videoTitle} · ${m.rate / 1000} Mbps`
        + (slow ? `\n網路壅塞：排隊延遲 ${m.q} ms${m.skips ? '，已略過部分影格' : ''}` : ''));
    }
  },
  down() {
    resetDecoder();
    canvas.classList.add('stale');
    setPill($('#st-video'), 'bad', '連線中斷');
    showOverlay('影像連線中斷，重新連線中…', 1500);
  },
});

async function startVideo() {
  if (!('VideoDecoder' in window)) {
    showOverlay(window.isSecureContext
      ? '此瀏覽器不支援 WebCodecs，請使用新版 Chrome / Edge / Firefox / Safari'
      : '需要以 HTTPS 開啟才能解碼影像');
    setPill($('#st-video'), 'bad');
    return;
  }
  try {
    noAv1 = !(await VideoDecoder.isConfigSupported({ codec: 'av01.0.08M.08', optimizeForLatency: true })).supported;
  } catch {
    noAv1 = true;
  }
  videoLink.start();
}

// 畫面停住時的偵測：有資料卻解不出來就重建解碼器；完全沒有資料則標示畫面已過時
setInterval(() => {
  if (document.hidden || !videoLink.open) return;
  const now = performance.now();
  if (fedAt && fed >= 10 && now - fedAt > 3000) decodeFailed('沒有輸出影格');
  if (lastFrameAt && now - lastFrameAt > 2000) canvas.classList.add('stale');
}, 1000);

// 分頁切到背景一陣子後暫停影像，省下頻寬與編碼器；鍵盤滑鼠連線與聲音不受影響
const HIDDEN_PAUSE = 10000;
let pauseTimer = null;
let videoPaused = false;
function updatePause() {
  clearTimeout(pauseTimer);
  if (document.hidden) {
    pauseTimer = setTimeout(() => {
      videoPaused = true;
      videoLink.send({ t: 'pause' });
    }, HIDDEN_PAUSE);
    return;
  }
  fed = fedAt = 0;
  if (videoPaused) {
    videoPaused = false;
    waitKey = true;
    videoLink.send({ t: 'resume' });
  }
}
document.addEventListener('visibilitychange', updatePause);

setInterval(() => {
  const rtt = hidLink.rtt === null ? '' : ` · ${Math.round(hidLink.rtt)} ms`;
  $('#stats').textContent = `${frames} fps · ${(bytes * 8 / 1e6).toFixed(1)} Mbps${rtt}`;
  frames = 0;
  bytes = 0;
}, 1000);

// ---------- 音訊 (Opus over WebSocket → WebCodecs → Web Audio) ----------

const AUDIO_TARGET = 0.06; // 播放緩衝目標（秒）
const AUDIO_MAX = 0.3; // 緩衝超過這個值就丟掉重來，避免延遲累積

let audioOn = false;
let actx = null;
let gain = null;
let adec = null;
let nextTime = 0;

function playAudio(ad) {
  const buf = actx.createBuffer(ad.numberOfChannels, ad.numberOfFrames, ad.sampleRate);
  for (let ch = 0; ch < ad.numberOfChannels; ch++) {
    ad.copyTo(buf.getChannelData(ch), { planeIndex: ch, format: 'f32-planar' });
  }
  ad.close();
  const now = actx.currentTime;
  if (nextTime < now + 0.01 || nextTime > now + AUDIO_MAX) nextTime = now + AUDIO_TARGET;
  const src = actx.createBufferSource();
  src.buffer = buf;
  src.connect(gain);
  src.start(nextTime);
  nextTime += buf.duration;
}

function newAudioDecoder() {
  const d = new AudioDecoder({
    output: playAudio,
    error: (e) => {
      console.warn('audio decoder error', e);
      adec = audioOn ? newAudioDecoder() : null;
    },
  });
  d.configure({ codec: 'opus', sampleRate: 48000, numberOfChannels: 2 });
  return d;
}

const audioLink = makeLink(() => '/ws/audio', 5000, {
  background: true,
  text(m) {
    if (m.t === 'error') flashHint('音訊錯誤：' + m.msg);
  },
  data(buf) {
    audioLink.ok();
    if (!adec || adec.state !== 'configured') return;
    if (adec.decodeQueueSize > 10) return;
    const ts = Number(new DataView(buf).getBigUint64(1));
    adec.decode(new EncodedAudioChunk({ type: 'key', timestamp: ts, data: new Uint8Array(buf, 9) }));
  },
  down() {},
});

function setAudio(on) {
  if (on && !('AudioDecoder' in window)) {
    flashHint('此瀏覽器不支援 WebCodecs 音訊解碼');
    on = false;
  }
  audioOn = on;
  const btn = $('#btn-audio');
  btn.textContent = on ? '聲音：開' : '聲音：關';
  btn.setAttribute('aria-pressed', String(on));
  try { localStorage.setItem('webkvm.audio', on ? '1' : '0'); } catch { /* 無法儲存偏好 */ }

  if (on) {
    if (!actx) {
      actx = new AudioContext({ sampleRate: 48000, latencyHint: 'interactive' });
      gain = actx.createGain();
      gain.gain.value = $('#volume').value / 100;
      gain.connect(actx.destination);
    }
    actx.resume();
    if (!adec) adec = newAudioDecoder();
    audioLink.start();
  } else {
    audioLink.stop();
    if (adec && adec.state !== 'closed') adec.close();
    adec = null;
    if (actx) actx.suspend();
  }
}

$('#btn-audio').addEventListener('click', () => setAudio(!audioOn));

$('#volume').addEventListener('input', (e) => {
  if (gain) gain.gain.value = e.target.value / 100;
  try { localStorage.setItem('webkvm.volume', e.target.value); } catch { /* 無法儲存偏好 */ }
});

// 瀏覽器要求使用者互動後才能播放聲音：上次有開聲音的話，在第一次點擊時恢復
function restoreAudioOnGesture() {
  let saved = null;
  try {
    saved = localStorage.getItem('webkvm.audio');
    const vol = localStorage.getItem('webkvm.volume');
    if (vol !== null) $('#volume').value = vol;
  } catch { /* 無法讀取偏好 */ }
  if (saved !== '1') return;
  const once = (e) => {
    document.removeEventListener('pointerdown', once, true);
    document.removeEventListener('keydown', once, true);
    // 直接點聲音按鈕時交給按鈕本身切換，否則會開了又被關掉
    if (e.target.closest && e.target.closest('#btn-audio')) return;
    if (!audioOn) setAudio(true);
  };
  document.addEventListener('pointerdown', once, true);
  document.addEventListener('keydown', once, true);
}

// ---------- 麥克風 (getUserMedia → AudioWorklet → WebCodecs Opus → WebSocket) ----------

const MIC_BITRATE = 64000;
const MIC_FRAMES = 960; // 每次交給編碼器的取樣數（48 kHz 下 20 ms）
const MIC_WORKLET = `
class Tap extends AudioWorkletProcessor {
  constructor() { super(); this.buf = new Float32Array(${MIC_FRAMES}); this.n = 0; }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    for (let i = 0; ch && i < ch.length;) {
      const k = Math.min(ch.length - i, this.buf.length - this.n);
      this.buf.set(ch.subarray(i, i + k), this.n);
      this.n += k;
      i += k;
      if (this.n === this.buf.length) {
        this.port.postMessage(this.buf, [this.buf.buffer]);
        this.buf = new Float32Array(${MIC_FRAMES});
        this.n = 0;
      }
    }
    return true;
  }
}
registerProcessor('webkvm-mic', Tap);`;

let mic = null; // { ws, stream, ctx, enc }

function setMicButton(on) {
  const btn = $('#btn-mic');
  btn.textContent = on ? '麥克風：開' : '麥克風：關';
  btn.setAttribute('aria-pressed', String(on));
}

// 可重複呼叫：startMic 被取消時，非同步步驟之後才建立的資源也要靠它釋放
function releaseMic(m) {
  if (m.ws) m.ws.close();
  if (m.stream) for (const t of m.stream.getTracks()) t.stop();
  if (m.enc && m.enc.state !== 'closed') m.enc.close();
  if (m.ctx && m.ctx.state !== 'closed') m.ctx.close();
}

function stopMic() {
  const m = mic;
  mic = null;
  setMicButton(false);
  if (m) releaseMic(m);
}

async function startMic() {
  if (!('AudioEncoder' in window) || !navigator.mediaDevices || !window.AudioWorkletNode) {
    flashHint(window.isSecureContext ? '此瀏覽器不支援 WebCodecs 音訊編碼' : '需要以 HTTPS 開啟才能使用麥克風');
    return;
  }
  const m = mic = {};
  setMicButton(true);
  // 在點擊當下建立 AudioContext，等權限對話框結束後才建立可能會被自動播放政策擋下
  m.ctx = new AudioContext({ sampleRate: 48000, latencyHint: 'interactive' });
  try {
    m.stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    if (mic !== m) throw new Error('canceled');
    let src;
    try {
      src = m.ctx.createMediaStreamSource(m.stream);
    } catch {
      // Firefox 不允許與麥克風取樣率不同的 AudioContext 相接，改用麥克風的取樣率
      const trackRate = m.stream.getAudioTracks()[0].getSettings().sampleRate;
      if (!trackRate) throw new Error('無法取得麥克風取樣率');
      m.ctx.close();
      m.ctx = new AudioContext({ sampleRate: trackRate });
      src = m.ctx.createMediaStreamSource(m.stream);
    }
    const rate = m.ctx.sampleRate;
    const encCfg = { codec: 'opus', sampleRate: rate, numberOfChannels: 1, bitrate: MIC_BITRATE,
      opus: { frameDuration: 20000 } };
    if (!(await AudioEncoder.isConfigSupported(encCfg)).supported) throw new Error(`不支援 ${rate} Hz 的 Opus 編碼`);
    if (mic !== m) throw new Error('canceled');

    m.enc = new AudioEncoder({
      output: (chunk) => {
        const ws = m.ws;
        if (!ws || ws.readyState !== WebSocket.OPEN || !m.ready || ws.bufferedAmount > 16384) return;
        const buf = new Uint8Array(chunk.byteLength);
        chunk.copyTo(buf);
        ws.send(buf);
      },
      error: (e) => {
        console.warn('audio encoder error', e);
        if (mic === m) {
          flashHint('麥克風編碼錯誤');
          stopMic();
        }
      },
    });
    m.enc.configure(encCfg);

    const url = URL.createObjectURL(new Blob([MIC_WORKLET], { type: 'text/javascript' }));
    try {
      await m.ctx.audioWorklet.addModule(url);
    } finally {
      URL.revokeObjectURL(url);
    }
    if (mic !== m) throw new Error('canceled');
    const node = new AudioWorkletNode(m.ctx, 'webkvm-mic', { numberOfInputs: 1, numberOfOutputs: 0 });
    let ts = 0;
    node.port.onmessage = (e) => {
      if (mic !== m || m.enc.state !== 'configured') return;
      const ad = new AudioData({ format: 'f32', sampleRate: rate, numberOfFrames: e.data.length,
        numberOfChannels: 1, timestamp: ts, data: e.data });
      ts += e.data.length * 1e6 / rate;
      m.enc.encode(ad);
      ad.close();
    };
    src.connect(node);
    await m.ctx.resume();
    if (mic !== m) throw new Error('canceled');

    const ws = m.ws = new WebSocket(wsUrl('/ws/mic'));
    ws.onmessage = (ev) => {
      if (typeof ev.data !== 'string') return;
      const msg = JSON.parse(ev.data);
      if (msg.t === 'ready') m.ready = true;
      else if (msg.t === 'error') flashHint('麥克風錯誤：' + msg.msg);
    };
    ws.onclose = () => {
      if (mic === m) stopMic();
    };
  } catch (e) {
    if (mic !== m) {
      releaseMic(m); // 期間已被關閉：stopMic 當時還沒拿到的 stream 等資源在這裡釋放
      return;
    }
    console.warn('mic start failed', e);
    flashHint('無法開啟麥克風：' + (e.name === 'NotAllowedError' ? '未取得權限' : e.message));
    stopMic();
  }
}

$('#btn-mic').addEventListener('click', () => (mic ? stopMic() : startMic()));

// ---------- HID ----------

let hidWasDown = false;

const hidLink = makeLink(() => '/ws/hid', 4000, {
  up() {
    // 輸入連線斷過表示網路也斷過，影像連線可能還沒發現
    if (hidWasDown) videoLink.kick();
    hidWasDown = false;
  },
  text(m) {
    hidLink.ok();
    if (m.t === 'status') renderStatus(m);
    else if (m.t === 'released') inputReleased();
    else if (m.t === 'typed' && m.skipped) flashHint(`有 ${m.skipped} 個非 ASCII 字元無法輸入，已略過`);
  },
  down() {
    hidWasDown = true;
    inputReleased();
    renderStatus(null);
  },
});

// 斷線或太久沒有回應時，伺服器會放開這個連線按住的按鍵；同步本機狀態
function inputReleased() {
  pressed.clear();
  buttons = 0;
  pendingAbs = null;
  relX = relY = 0;
  document.dispatchEvent(new Event('webkvm:release'));
}

function send(m) {
  // 還沒送出的滑鼠移動要排在按鍵與滾輪之前，否則會作用在舊的位置
  if (m.t !== 'ma' && m.t !== 'mr') flushMouse();
  hidLink.send(m);
}

function renderStatus(s) {
  setPill($('#st-hid'), s && s.chip ? 'ok' : 'bad',
    s ? `${s.port || '無序列埠'} ${s.version || ''}` : '未連線');
  setPill($('#st-usb'), s && s.chip ? (s.usb ? 'ok' : 'warn') : '');
  for (const k of ['num', 'caps', 'scroll']) $('#led-' + k).classList.toggle('on', !!(s && s[k]));
  const jb = $('#btn-jiggle');
  jiggleOn = !!(s && s.jiggle);
  jb.disabled = !s;
  jb.textContent = jiggleOn ? '防休眠：開' : '防休眠：關';
  jb.setAttribute('aria-pressed', String(jiggleOn));
  jb.title = s ? `被控端閒置 ${s.jiggle_interval} 秒後把滑鼠移動 1 單位再移回，防止螢幕保護與休眠（關閉瀏覽器後仍持續）` : '';
}

let jiggleOn = false;

// KeyboardEvent.code → USB HID usage
const KEYMAP = (() => {
  const m = {};
  for (let i = 0; i < 26; i++) m['Key' + String.fromCharCode(65 + i)] = 0x04 + i;
  for (let i = 1; i <= 9; i++) m['Digit' + i] = 0x1d + i;
  m.Digit0 = 0x27;
  for (let i = 1; i <= 12; i++) m['F' + i] = 0x39 + i;
  for (let i = 13; i <= 24; i++) m['F' + i] = 0x68 + i - 13;
  for (let i = 1; i <= 9; i++) m['Numpad' + i] = 0x58 + i;
  m.Numpad0 = 0x62;
  Object.assign(m, {
    Enter: 0x28, Escape: 0x29, Backspace: 0x2a, Tab: 0x2b, Space: 0x2c,
    Minus: 0x2d, Equal: 0x2e, BracketLeft: 0x2f, BracketRight: 0x30, Backslash: 0x31,
    IntlHash: 0x32, Semicolon: 0x33, Quote: 0x34, Backquote: 0x35, Comma: 0x36,
    Period: 0x37, Slash: 0x38, CapsLock: 0x39,
    PrintScreen: 0x46, ScrollLock: 0x47, Pause: 0x48, Insert: 0x49, Home: 0x4a,
    PageUp: 0x4b, Delete: 0x4c, End: 0x4d, PageDown: 0x4e,
    ArrowRight: 0x4f, ArrowLeft: 0x50, ArrowDown: 0x51, ArrowUp: 0x52,
    NumLock: 0x53, NumpadDivide: 0x54, NumpadMultiply: 0x55, NumpadSubtract: 0x56,
    NumpadAdd: 0x57, NumpadEnter: 0x58, NumpadDecimal: 0x63, NumpadEqual: 0x67,
    IntlBackslash: 0x64, ContextMenu: 0x65, Power: 0x66,
    IntlRo: 0x87, KanaMode: 0x88, IntlYen: 0x89, Convert: 0x8a, NonConvert: 0x8b,
    Lang1: 0x90, Lang2: 0x91,
    ControlLeft: 0xe0, ShiftLeft: 0xe1, AltLeft: 0xe2, MetaLeft: 0xe3,
    ControlRight: 0xe4, ShiftRight: 0xe5, AltRight: 0xe6, MetaRight: 0xe7,
  });
  return m;
})();

const pressed = new Set();

canvas.addEventListener('keydown', (e) => {
  const u = KEYMAP[e.code];
  if (u === undefined) return;
  e.preventDefault();
  if (pressed.has(u)) return;
  pressed.add(u);
  send({ t: 'kd', c: u });
});

canvas.addEventListener('keyup', (e) => {
  const u = KEYMAP[e.code];
  if (u === undefined) return;
  e.preventDefault();
  pressed.delete(u);
  send({ t: 'ku', c: u });
});

// all：連同其他瀏覽器按住的按鍵一起放開
function releaseAll(all = false) {
  pressed.clear();
  buttons = 0;
  send({ t: 'release', all });
  document.dispatchEvent(new Event('webkvm:release'));
}

canvas.addEventListener('focus', () => {
  canvas.classList.add('captured');
  hint.hidden = true;
});
canvas.addEventListener('blur', (e) => {
  canvas.classList.remove('captured');
  // 叫出手機鍵盤時焦點只是換到輸入框，保留已按下的修飾鍵
  if (e.relatedTarget && e.relatedTarget.id === 'osk') return;
  releaseAll();
  showHint();
});
document.addEventListener('visibilitychange', () => { if (document.hidden) releaseAll(); });

// ---------- 滑鼠 ----------

let mouseMode = 'abs';
let buttons = 0;
let pendingAbs = null;
let relX = 0;
let relY = 0;
let wheelAcc = 0;
let rafQueued = false;

function absPos(e) {
  const r = canvas.getBoundingClientRect();
  const clamp = (v) => Math.min(Math.max(v, 0), 1);
  return {
    x: Math.round(clamp((e.clientX - r.left) / r.width) * 4095),
    y: Math.round(clamp((e.clientY - r.top) / r.height) * 4095),
  };
}

function flushMouse() {
  rafQueued = false;
  if (pendingAbs) {
    send({ t: 'ma', x: pendingAbs.x, y: pendingAbs.y, b: buttons });
    pendingAbs = null;
  }
  if (relX || relY) {
    send({ t: 'mr', dx: relX, dy: relY, b: buttons });
    relX = relY = 0;
  }
}

// 網路塞住時不要堆積移動，等前一筆送出後只送最新的位置（相對移動則累加）
function pumpMouse() {
  if (hidLink.open && hidLink.buffered > 0) requestAnimationFrame(pumpMouse);
  else flushMouse();
}

function scheduleMouse() {
  if (!rafQueued) {
    rafQueued = true;
    requestAnimationFrame(pumpMouse);
  }
}

const relLocked = () => document.pointerLockElement === canvas;

function sendButtons(e) {
  buttons = e.buttons & 7; // 瀏覽器與 HID 的按鍵位元相同：左=1 右=2 中=4
  flushMouse();
  if (mouseMode === 'abs') {
    const p = absPos(e);
    send({ t: 'ma', x: p.x, y: p.y, b: buttons });
  } else {
    send({ t: 'mr', dx: 0, dy: 0, b: buttons });
  }
}

// 觸控介面的手指操作由 mobile.js 的手勢處理
const byGesture = (e) => touchUI && e.pointerType !== 'mouse';

canvas.addEventListener('pointerdown', (e) => {
  if (byGesture(e)) return;
  canvas.focus();
  if (mouseMode === 'rel' && !relLocked()) {
    canvas.requestPointerLock();
    return;
  }
  e.preventDefault();
  canvas.setPointerCapture(e.pointerId);
  sendButtons(e);
});

canvas.addEventListener('pointerup', (e) => {
  if (byGesture(e)) return;
  if (mouseMode === 'rel' && !relLocked()) return;
  e.preventDefault();
  sendButtons(e);
});

// 瀏覽器中途接管指標時不會有 pointerup，要自己放開以免卡鍵
canvas.addEventListener('pointercancel', (e) => {
  if (byGesture(e) || !buttons) return;
  buttons = 0;
  flushMouse();
  if (mouseMode === 'abs') {
    const p = absPos(e);
    send({ t: 'ma', x: p.x, y: p.y, b: 0 });
  } else {
    send({ t: 'mr', dx: 0, dy: 0, b: 0 });
  }
});

canvas.addEventListener('pointermove', (e) => {
  if (byGesture(e)) return;
  if (mouseMode === 'rel' && !relLocked()) return;
  if ((e.buttons & 7) !== buttons) { // 同時按多個鍵時只會觸發 pointermove
    sendButtons(e);
    return;
  }
  if (mouseMode === 'abs') {
    pendingAbs = absPos(e);
  } else {
    relX += e.movementX;
    relY += e.movementY;
  }
  scheduleMouse();
});

canvas.addEventListener('wheel', (e) => {
  e.preventDefault();
  const px = e.deltaMode === 1 ? e.deltaY * 40 : e.deltaMode === 2 ? e.deltaY * 800 : e.deltaY;
  wheelAcc += px;
  let n = Math.trunc(wheelAcc / 100);
  if (!n) return;
  wheelAcc -= n * 100;
  n = Math.max(-10, Math.min(10, n));
  send({ t: 'mw', d: -n }); // HID 正值為向上
}, { passive: false });

canvas.addEventListener('contextmenu', (e) => e.preventDefault());

document.addEventListener('pointerlockchange', () => {
  if (!relLocked() && buttons) {
    buttons = 0;
    send({ t: 'mr', dx: 0, dy: 0, b: 0 });
  }
  showHint();
});

// ---------- 提示 ----------

let hintTimer = null;

function showHint() {
  if (touchUI) {
    hint.hidden = true;
    return;
  }
  if (document.activeElement !== canvas) {
    hint.textContent = '點擊畫面開始操作鍵盤與滑鼠';
  } else if (mouseMode === 'rel' && !relLocked()) {
    hint.textContent = '相對滑鼠模式：點擊畫面鎖定游標，按 Esc 解除';
  } else {
    hint.hidden = true;
    return;
  }
  hint.hidden = false;
}

function flashHint(text) {
  hint.textContent = text;
  hint.hidden = false;
  clearTimeout(hintTimer);
  hintTimer = setTimeout(showHint, 4000);
}

// ---------- 工具列 ----------

let state = null;
let autoRate = false;

async function loadState() {
  const r = await fetch('/api/state');
  if (r.status === 401) {
    location.href = '/login';
    return;
  }
  state = await r.json();
  const v = state.video;

  const dev = $('#sel-device');
  dev.replaceChildren(new Option('自動選擇擷取卡', 'auto'));
  for (const d of state.devices) dev.add(new Option(d.name, d.path));
  dev.value = v.device;

  const mode = $('#sel-mode');
  mode.replaceChildren();
  const modes = state.modes.length ? state.modes : [{ width: v.width, height: v.height, fps: [v.fps] }];
  for (const m of modes) {
    for (const f of m.fps) mode.add(new Option(`${m.width}×${m.height} @ ${f}`, `${m.width}x${m.height}@${f}`));
  }
  mode.value = `${v.width}x${v.height}@${v.fps}`;

  const br = $('#sel-bitrate');
  if (![...br.options].some((o) => +o.value === v.bitrate)) br.add(new Option(`${v.bitrate / 1000} Mbps`, v.bitrate));
  br.value = v.bitrate;
  autoRate = v.auto_bitrate;
  $('#btn-auto').setAttribute('aria-pressed', String(autoRate));
  renderStatus(state.hid);

  const mb = $('#btn-mic');
  mb.disabled = !state.mic.available && !mic;
  mb.title = state.mic.available ? '把本機麥克風送到被控端' : state.mic.reason;
}

async function applyVideo() {
  const [wh, fps] = $('#sel-mode').value.split('@');
  const [width, height] = wh.split('x').map(Number);
  const r = await fetch('/api/video', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      device: $('#sel-device').value, width, height, fps: +fps, bitrate: +$('#sel-bitrate').value,
      auto_bitrate: autoRate,
    }),
  });
  if (!r.ok) flashHint('設定失敗：' + await r.text());
  await loadState();
}

$('#sel-device').addEventListener('change', async () => {
  // 換裝置後支援的模式可能不同，先套用再重新載入模式清單
  await applyVideo();
});
$('#sel-mode').addEventListener('change', applyVideo);
$('#sel-bitrate').addEventListener('change', applyVideo);
$('#btn-auto').addEventListener('click', () => {
  autoRate = !autoRate;
  applyVideo();
});

$('#sel-mouse').addEventListener('change', (e) => {
  mouseMode = e.target.value;
  if (mouseMode === 'abs' && relLocked()) document.exitPointerLock();
  canvas.style.cursor = mouseMode === 'abs' ? '' : 'default';
  canvas.focus();
  showHint();
});

$('#btn-cad').addEventListener('click', () => {
  send({ t: 'combo', c: [0xe0, 0xe2, 0x4c] });
  canvas.focus();
});

$('#btn-release').addEventListener('click', () => {
  releaseAll(true);
  canvas.focus();
});

$('#btn-jiggle').addEventListener('click', () => {
  send({ t: 'jiggle', on: !jiggleOn });
  canvas.focus();
});

$('#btn-paste').addEventListener('click', () => {
  $('#paste-text').value = '';
  // 以 Esc 或返回手勢關閉時 returnValue 不會變，不清掉就會沿用上次的 'send'
  $('#dlg-paste').returnValue = '';
  $('#dlg-paste').showModal();
});

$('#dlg-paste').addEventListener('close', () => {
  const dlg = $('#dlg-paste');
  if (dlg.returnValue === 'send' && $('#paste-text').value) send({ t: 'txt', s: $('#paste-text').value });
  $('#paste-text').value = ''; // 可能是密碼，不留在頁面裡
  canvas.focus();
});

$('#btn-fs').addEventListener('click', async () => {
  // 觸控介面的按鍵列在 #stage 外面，要整頁一起全螢幕
  await (touchUI ? document.documentElement : $('#stage')).requestFullscreen();
  // 全螢幕時鎖定鍵盤，讓 Esc、Alt+Tab、Win 等按鍵也能送到被控端（Chromium 支援）
  if (navigator.keyboard && navigator.keyboard.lock) navigator.keyboard.lock().catch(() => {});
  canvas.focus();
});

document.addEventListener('fullscreenchange', () => {
  if (!document.fullscreenElement && navigator.keyboard && navigator.keyboard.unlock) navigator.keyboard.unlock();
});

// ---------- 啟動 ----------

fit();
showHint();
loadState().catch(() => {});
restoreAudioOnGesture();
startVideo();
updatePause(); // 可能一開始就在背景分頁中開啟
hidLink.start();
