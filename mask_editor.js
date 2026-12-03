/* 遮罩涂抹编辑器
   卡片上的「遮罩」按钮打开：弹窗占屏幕 3/4，图片按自身比例完整显示，
   两种工具都能用纯色盖住图片：
     · 画笔：按住拖动连续涂抹（类似圆形笔刷）
     · 钢笔：逐点单击连成多边形，闭合后自动填色
   点「复制」把「原图 + 遮罩」合成后的 PNG 写进系统剪贴板，成功后弹窗自动关闭。

   坐标系说明（三段，别混）：
     原图像素   naturalW/naturalH —— 只在合成时用得到
     画布像素   cw/ch            —— 涂抹真正画在这里，长边超过 MAX_EDGE 会等比缩放
     屏幕像素   wrap 的 CSS 宽高  —— 画笔半径、光标圆圈都以它为单位，手感才稳定
   换算只走 getBoundingClientRect()，缩放/窗口变化都不会错位。
*/
(function () {
  'use strict';

  const MAX_EDGE = 4096;        // 工作画布长边上限：8K 海报上涂抹也不至于卡死
  const MIN_R = 4;              // 画笔半径下限（屏幕像素）
  const MAX_R = 260;            // 画笔半径上限
  const R0 = 60;                // 初始画笔半径（会被 layout 按图片尺寸覆盖）

  const BRUSH_TIP = '按住拖动涂抹 · 滚轮 / 双指捏合 缩放画笔 · ⌘Z 撤销 · Esc 关闭';
  const PEN_TIP = '逐点单击围出选区 · 点回起点 / 双击 / 回车 闭合填充 · Backspace 退一个点 · Esc 关闭';

  let root, panel, stage, wrap, imgEl, canvas, ctx, pen, penCtx, cursor, loading;
  let brushLabel, brushName, copyBtn, modeBox;
  let colorBtn, colorChip, colorWrap, picker;              // 取色器主色块 + 下拉面板
  let svCanvas, hueCanvas, mpRing, mpR, mpG, mpB, mpHex;   // 取色器内部元素
  let svCtx, hueCtx;
  let tip;                      // 底部提示条
  let built = false;

  let naturalW = 0, naturalH = 0;
  let cw = 0, ch = 0;           // 画布像素
  let k = 1;                    // 画布像素 / 屏幕像素
  let brushR = R0;              // 画笔半径（屏幕像素）
  let brushTouched = false;     // 用户是否亲手调过：没调过就按图片显示尺寸自动给默认值
  let color = '#ffffff';
  let hsv = { h: 0, s: 0, v: 100 };   // 取色器的真身：RGB 是它的派生值，灰度时保住色相不回跳
  let pickerOpen = false;
  let mode = 'pen';             // brush | pen：默认钢笔，选完点就能直接围选区
  let strokes = [];             // 已落实的内容：{type:'free'|'poly', color, w, pts}
  let drawing = null;           // 正在拖的画笔笔画
  let penPts = [];              // 钢笔已点下的顶点（画布坐标）
  let penCursor = null;         // 钢笔橡皮筋的当前指针位置（画布坐标）
  let lastClient = null;        // 最近一次指针位置，滚轮改半径时用它刷新光标
  let loadToken = 0;
  let busy = false;

  /* ---------- DOM ---------- */
  function build() {
    if (built) return;
    root = document.createElement('div');
    root.className = 'mask-mask';
    root.hidden = true;
    root.innerHTML = `
      <div class="mask-panel" role="dialog" aria-label="遮罩图片">
        <header class="mask-head">
          <div class="mask-head-l">
            <h3>遮罩图片</h3>
            <p id="maskName"></p>
          </div>
          <div class="mask-head-r">
            <div class="mask-modes" id="maskModes">
              <button class="mask-mode" data-mode="brush" title="圆形画笔：按住拖动连续涂抹">画笔</button>
              <button class="mask-mode on" data-mode="pen" title="钢笔：逐点单击，闭合后填色">钢笔</button>
            </div>
            <div class="mask-colorwrap" id="maskColorWrap">
              <button class="mask-colorbtn" id="maskColorBtn" title="选择颜色">
                <i class="mask-colorchip" id="maskColorChip"></i>
              </button>
              <div class="mask-picker" id="maskPicker" hidden>
                <div class="mp-top">
                  <canvas class="mp-sv" id="mpSV" width="184" height="132"></canvas>
                  <canvas class="mp-hue" id="mpHue" width="14" height="132"></canvas>
                  <div class="mp-ring" id="mpRing"></div>
                </div>
                <div class="mp-fields">
                  <label>R<input id="mpR" inputmode="numeric" maxlength="3"></label>
                  <label>G<input id="mpG" inputmode="numeric" maxlength="3"></label>
                  <label>B<input id="mpB" inputmode="numeric" maxlength="3"></label>
                  <label class="mp-hex">#<input id="mpHex" maxlength="6"></label>
                </div>
              </div>
            </div>
            <span class="mask-brushinfo"><i id="maskBrushName">画笔</i> <b id="maskBrushVal">60</b> px</span>
            <button class="mask-btn" id="maskUndo" title="撤销上一笔（⌘Z）">撤销</button>
            <button class="mask-btn" id="maskClear" title="清空所有涂抹">清空</button>
            <button class="mask-btn primary" id="maskCopy" title="合成后复制到剪贴板">复制</button>
            <button class="mask-x" id="maskClose" title="关闭（Esc）">×</button>
          </div>
        </header>
        <div class="mask-stage" id="maskStage">
          <div class="mask-wrap" id="maskWrap">
            <img id="maskImg" alt="">
            <canvas id="maskCanvas"></canvas>
            <canvas id="maskPen"></canvas>
            <div class="mask-cursor" id="maskCursor" hidden></div>
          </div>
        </div>
        <footer class="mask-foot" id="maskFoot">${PEN_TIP}</footer>
        <div class="mask-loading" id="maskLoading">读取原图…</div>
      </div>`;
    document.body.appendChild(root);

    panel = root.querySelector('.mask-panel');
    stage = root.querySelector('#maskStage');
    wrap = root.querySelector('#maskWrap');
    imgEl = root.querySelector('#maskImg');
    canvas = root.querySelector('#maskCanvas');
    pen = root.querySelector('#maskPen');
    cursor = root.querySelector('#maskCursor');
    loading = root.querySelector('#maskLoading');
    brushLabel = root.querySelector('#maskBrushVal');
    brushName = root.querySelector('#maskBrushName');
    colorBtn = root.querySelector('#maskColorBtn');
    colorChip = root.querySelector('#maskColorChip');
    colorWrap = root.querySelector('#maskColorWrap');
    picker = root.querySelector('#maskPicker');
    svCanvas = root.querySelector('#mpSV');
    hueCanvas = root.querySelector('#mpHue');
    mpRing = root.querySelector('#mpRing');
    mpR = root.querySelector('#mpR');
    mpG = root.querySelector('#mpG');
    mpB = root.querySelector('#mpB');
    mpHex = root.querySelector('#mpHex');
    copyBtn = root.querySelector('#maskCopy');
    modeBox = root.querySelector('#maskModes');
    tip = root.querySelector('#maskFoot');

    buildPicker();

    modeBox.addEventListener('click', (e) => {
      const b = e.target.closest('[data-mode]');
      if (!b) return;
      setMode(b.dataset.mode);
    });

    root.querySelector('#maskClose').addEventListener('click', close);
    root.querySelector('#maskUndo').addEventListener('click', undo);
    root.querySelector('#maskClear').addEventListener('click', clearAll);
    copyBtn.addEventListener('click', doCopy);

    // 点遮罩背景关掉，点图片区域不关
    root.addEventListener('mousedown', (e) => {
      if (e.target === root) close();
    });

    canvas.addEventListener('pointerdown', onDown);
    canvas.addEventListener('pointermove', onMove);
    canvas.addEventListener('pointerup', onUp);
    canvas.addEventListener('pointercancel', onUp);
    canvas.addEventListener('pointerenter', onEnter);
    canvas.addEventListener('pointerleave', onLeave);
    canvas.addEventListener('dblclick', () => { if (mode === 'pen') closePoly(); });
    canvas.addEventListener('contextmenu', (e) => {
      if (mode !== 'pen' || !penPts.length) return;
      e.preventDefault();
      penPts.pop();
      drawPreview();
    });

    // 滚轮 / 触控板捏合 改画笔半径。捏合在 Chrome 里是 ctrl+wheel，步进给小一点更细腻。
    stage.addEventListener('wheel', (e) => {
      e.preventDefault();
      const up = e.deltaY < 0;                 // 往上推 / 张开 = 变大
      const step = e.ctrlKey ? 0.045 : 0.12;
      setBrush(brushR * (up ? 1 + step : 1 - step), true);
    }, { passive: false });

    document.addEventListener('keydown', onKey);
    window.addEventListener('resize', () => { if (!root.hidden) layout(); });
    // 窗口尺寸/系统字号变化会改 stage 的实际大小，只监听 window 会漏掉这类变化
    if (window.ResizeObserver) {
      new ResizeObserver(() => { if (!root.hidden && naturalW) layout(); }).observe(stage);
    }

    built = true;
  }

  /* ---------- 颜色 / 画笔 / 工具 ---------- */
  /* ---------- 取色器：色相条 + 饱和度/明度方块 + RGB / 十六进制 ---------- */
  // 内部一律用 HSV 存：RGB 灰度（s=0）时色相信息会丢，用户把 S 拉回来就会跳色相，
  // 所以色相单独记住，只在 s>0 时才用 RGB 反推的结果覆盖它。
  function hsvToRgb(h, s, v) {
    h = ((h % 360) + 360) % 360;
    s /= 100; v /= 100;
    const c = v * s;
    const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
    const m = v - c;
    let r = 0, g = 0, b = 0;
    if (h < 60) { r = c; g = x; }
    else if (h < 120) { r = x; g = c; }
    else if (h < 180) { g = c; b = x; }
    else if (h < 240) { g = x; b = c; }
    else if (h < 300) { r = x; b = c; }
    else { r = c; b = x; }
    return {
      r: Math.round((r + m) * 255),
      g: Math.round((g + m) * 255),
      b: Math.round((b + m) * 255),
    };
  }

  function rgbToHsv(r, g, b) {
    r /= 255; g /= 255; b /= 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b);
    const d = max - min;
    let h = 0;
    if (d) {
      if (max === r) h = ((g - b) / d) % 6;
      else if (max === g) h = (b - r) / d + 2;
      else h = (r - g) / d + 4;
      h *= 60;
      if (h < 0) h += 360;
    }
    return { h: Math.round(h), s: Math.round(max ? (d / max) * 100 : 0), v: Math.round(max * 100) };
  }

  function rgbToHex(r, g, b) {
    return '#' + [r, g, b].map(n => Math.max(0, Math.min(255, n | 0)).toString(16).padStart(2, '0')).join('');
  }

  function hexToRgb(str) {
    let v = String(str || '').trim().replace(/^#/, '');
    if (v.length === 3) v = v.split('').map(c => c + c).join('');
    if (!/^[0-9a-fA-F]{6}$/.test(v)) return null;
    return {
      r: parseInt(v.slice(0, 2), 16),
      g: parseInt(v.slice(2, 4), 16),
      b: parseInt(v.slice(4, 6), 16),
    };
  }

  function applyHsv() {
    const { r, g, b } = hsvToRgb(hsv.h, hsv.s, hsv.v);
    color = rgbToHex(r, g, b);
    if (colorChip) colorChip.style.background = color;
    drawSV();
    drawHue();
    placeRing();
    syncFields(r, g, b);
    if (mode === 'pen') drawPreview();      // 钢笔选区的预览填色跟着走
  }

  function setColor(hex) {
    const c = hexToRgb(hex);
    if (!c) return;
    const t = rgbToHsv(c.r, c.g, c.b);
    hsv = { h: t.s === 0 ? hsv.h : t.h, s: t.s, v: t.v };
    applyHsv();
  }

  function drawSV() {
    const w = svCanvas.width, h = svCanvas.height;
    const hue = hsvToRgb(hsv.h, 100, 100);
    svCtx.fillStyle = `rgb(${hue.r},${hue.g},${hue.b})`;
    svCtx.fillRect(0, 0, w, h);
    // 横向：左白 → 右透明（饱和度）；纵向：上透明 → 下黑（明度）
    const gx = svCtx.createLinearGradient(0, 0, w, 0);
    gx.addColorStop(0, 'rgba(255,255,255,1)');
    gx.addColorStop(1, 'rgba(255,255,255,0)');
    svCtx.fillStyle = gx;
    svCtx.fillRect(0, 0, w, h);
    const gy = svCtx.createLinearGradient(0, 0, 0, h);
    gy.addColorStop(0, 'rgba(0,0,0,0)');
    gy.addColorStop(1, 'rgba(0,0,0,1)');
    svCtx.fillStyle = gy;
    svCtx.fillRect(0, 0, w, h);
  }

  function drawHue() {
    const w = hueCanvas.width, h = hueCanvas.height;
    const grd = hueCtx.createLinearGradient(0, 0, 0, h);
    [0, 60, 120, 180, 240, 300, 360].forEach((deg, i) => {
      const c = hsvToRgb(deg % 360, 100, 100);
      grd.addColorStop(i / 6, `rgb(${c.r},${c.g},${c.b})`);
    });
    hueCtx.fillStyle = grd;
    hueCtx.fillRect(0, 0, w, h);
    // 当前色相的位置标一条横线，不另设滑块元素
    const y = Math.max(1.5, Math.min(h - 1.5, (hsv.h / 360) * h));
    hueCtx.fillStyle = 'rgba(255,255,255,.95)';
    hueCtx.fillRect(0, y - 1.6, w, 3.2);
    hueCtx.fillStyle = 'rgba(0,0,0,.5)';
    hueCtx.fillRect(0, y - 0.5, w, 1);
  }

  function placeRing() {
    const w = svCanvas.clientWidth || svCanvas.width;
    const h = svCanvas.clientHeight || svCanvas.height;
    mpRing.style.left = (hsv.s / 100) * w + 'px';
    mpRing.style.top = ((100 - hsv.v) / 100) * h + 'px';
    mpRing.style.borderColor = hsv.v < 55 ? 'rgba(255,255,255,.96)' : 'rgba(0,0,0,.72)';
  }

  // 正在输入的那个框不要被回写，否则每敲一位都会被覆盖
  function syncFields(r, g, b) {
    const set = (el, v) => { if (document.activeElement !== el) el.value = String(v); };
    set(mpR, r);
    set(mpG, g);
    set(mpB, b);
    set(mpHex, color.slice(1).toUpperCase());
  }

  function bindDrag(el, fn) {
    let dragging = false;
    el.addEventListener('pointerdown', (e) => {
      e.preventDefault();
      dragging = true;
      try { el.setPointerCapture(e.pointerId); } catch (_) {}
      fn(e);
    });
    el.addEventListener('pointermove', (e) => { if (dragging) fn(e); });
    const stop = (e) => {
      dragging = false;
      try { el.releasePointerCapture(e.pointerId); } catch (_) {}
    };
    el.addEventListener('pointerup', stop);
    el.addEventListener('pointercancel', stop);
  }

  function togglePicker(open) {
    pickerOpen = !!open;
    picker.hidden = !pickerOpen;
    colorBtn.classList.toggle('open', pickerOpen);
    if (pickerOpen) {
      drawSV();
      drawHue();
      placeRing();
    }
  }

  function buildPicker() {
    svCtx = svCanvas.getContext('2d');
    hueCtx = hueCanvas.getContext('2d');

    colorBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      togglePicker(!pickerOpen);
    });
    picker.addEventListener('mousedown', (e) => e.stopPropagation());

    bindDrag(svCanvas, (e) => {
      const r = svCanvas.getBoundingClientRect();
      const x = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
      const y = Math.min(1, Math.max(0, (e.clientY - r.top) / r.height));
      hsv.s = Math.round(x * 100);
      hsv.v = Math.round((1 - y) * 100);
      applyHsv();
    });

    bindDrag(hueCanvas, (e) => {
      const r = hueCanvas.getBoundingClientRect();
      const y = Math.min(1, Math.max(0, (e.clientY - r.top) / r.height));
      hsv.h = Math.round(y * 360) % 360;
      applyHsv();
    });

    const onNum = () => {
      const r = Math.max(0, Math.min(255, parseInt(mpR.value, 10) || 0));
      const g = Math.max(0, Math.min(255, parseInt(mpG.value, 10) || 0));
      const b = Math.max(0, Math.min(255, parseInt(mpB.value, 10) || 0));
      const t = rgbToHsv(r, g, b);
      hsv = { h: t.s === 0 ? hsv.h : t.h, s: t.s, v: t.v };
      applyHsv();
    };
    [mpR, mpG, mpB].forEach(el => el.addEventListener('input', onNum));

    mpHex.addEventListener('input', () => {
      const c = hexToRgb(mpHex.value);
      if (c) setColor(rgbToHex(c.r, c.g, c.b));
    });

    // 点面板外面收起（只收面板，不关弹窗）
    document.addEventListener('mousedown', (e) => {
      if (!pickerOpen) return;
      if (colorWrap.contains(e.target)) return;
      togglePicker(false);
    });

    setColor('#ffffff');   // 初始色：白
  }


  function setBrush(r, byUser) {
    if (byUser) brushTouched = true;
    brushR = Math.max(MIN_R, Math.min(MAX_R, Math.round(r)));
    brushLabel.textContent = String(brushR);
    updateCursorSize();
    if (lastClient) positionCursor(lastClient);
  }

  function setMode(m) {
    if (m !== 'brush' && m !== 'pen') return;
    mode = m;
    penPts = [];
    penCursor = null;
    wrap.classList.toggle('pen', m === 'pen');
    // 同一个数值两种含义：画笔值是笔刷半径，钢笔值只拿来当「点回起点」的吸附半径
    brushName.textContent = m === 'pen' ? '吸附' : '画笔';
    modeBox.querySelectorAll('[data-mode]').forEach(b => b.classList.toggle('on', b.dataset.mode === m));
    cursor.hidden = true;                  // 钢笔模式用十字光标，不显示圆圈
    clearPenLayer();
    tips(m === 'pen' ? PEN_TIP : BRUSH_TIP);
  }

  function updateCursorSize() {
    cursor.style.width = (brushR * 2) + 'px';
    cursor.style.height = (brushR * 2) + 'px';
  }

  function resetState() {
    strokes = [];
    drawing = null;
    penPts = [];
    penCursor = null;
    lastClient = null;
    brushTouched = false;       // 每张图重新给默认粗细
    cursor.hidden = true;
    togglePicker(false);
    setMode('pen');          // 每次打开都回到默认的钢笔
  }

  function tips(msg, isErr) {
    tip.textContent = msg;
    tip.classList.toggle('err', !!isErr);
  }

  /* ---------- 打开 / 关闭 ---------- */
  function open(item) {
    build();
    resetState();
    setBusy(false);
    root.hidden = false;
    root.querySelector('#maskName').textContent =
      item.name + ' · ' + item.cat + (item.sub ? ' / ' + item.sub : '');
    loading.hidden = false;
    loading.textContent = '读取原图…';
    stage.classList.remove('ready');

    const token = ++loadToken;
    imgEl.onload = () => { if (token === loadToken) onImgLoad(); };
    imgEl.onerror = () => {
      if (token !== loadToken) return;
      loading.textContent = '原图加载失败，试试刷新页面';
    };
    imgEl.src = item.origin || item.thumb;
  }

  function close() {
    if (!root || root.hidden) return;
    root.hidden = true;
    loadToken++;                    // 让在途的 onload 失效
    imgEl.onload = null;
    imgEl.onerror = null;
    imgEl.removeAttribute('src');
    strokes = [];
    drawing = null;
    penPts = [];
    penCursor = null;
    togglePicker(false);
    clearPenLayer();
  }

  function onImgLoad() {
    const nw = imgEl.naturalWidth, nh = imgEl.naturalHeight;
    if (!nw || !nh) { loading.textContent = '读不到图片尺寸'; return; }
    naturalW = nw;
    naturalH = nh;

    // 画布按原图比例建，超长边等比缩放：涂抹发生在画布像素上，导出时同步拿这份尺寸
    const scale = Math.min(1, MAX_EDGE / Math.max(nw, nh));
    cw = Math.max(1, Math.round(nw * scale));
    ch = Math.max(1, Math.round(nh * scale));

    canvas.width = cw;
    canvas.height = ch;
    ctx = canvas.getContext('2d');
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';

    pen.width = cw;               // 预览层与主画布同尺寸，坐标可以直接互用
    pen.height = ch;
    penCtx = pen.getContext('2d');

    strokes = [];
    penPts = [];
    penCursor = null;
    loading.hidden = true;
    stage.classList.add('ready');
    layout();
  }

  // 让图片在弹窗里「按自身比例」尽量铺满：先按宽度顶满，超出高度再按高度顶满
  function layout() {
    const box = stage.getBoundingClientRect();
    const availW = Math.max(80, box.width - 24);
    const availH = Math.max(80, box.height - 24);
    const ratio = naturalW / naturalH;
    let w = availW, h = w / ratio;
    if (h > availH) { h = availH; w = h * ratio; }
    wrap.style.width = w + 'px';
    wrap.style.height = h + 'px';
    k = cw / (w || 1);
    // 默认粗细跟着图片显示尺寸走：竖图窄、横图宽，同一个数值的手感差太远
    if (!brushTouched) {
      brushR = Math.max(MIN_R, Math.min(90, Math.round(Math.min(w, h) * 0.06)));
      brushLabel.textContent = String(brushR);
    }
    updateCursorSize();
    if (lastClient) positionCursor(lastClient);
    drawPreview();                // 尺寸变了，钢笔预览的线宽/顶点也要跟着重画
  }

  /* ---------- 指针 ---------- */
  function toCanvasPt(clientX, clientY) {
    const r = canvas.getBoundingClientRect();
    return {
      x: (clientX - r.left) * (cw / r.width),
      y: (clientY - r.top) * (ch / r.height),
    };
  }

  // 画笔粗细换算成画布像素：屏幕上看着多粗，导出的图里就是同一视觉粗细
  function brushW() {
    const r = canvas.getBoundingClientRect();
    return Math.max(1, brushR * 2 * (cw / (r.width || 1)));
  }

  function onDown(e) {
    if (e.button !== 0 || busy) return;
    e.preventDefault();
    // 合成指针（部分外接设备）和合成事件下手柄可能拿不到，拿不到也不影响涂抹
    try { canvas.setPointerCapture(e.pointerId); } catch (_) {}

    if (mode === 'pen') {
      const p = toCanvasPt(e.clientX, e.clientY);
      // 点回起点就闭合：给一个跟画笔大小挂钩的吸附半径，手指/鼠标都容易命中
      if (penPts.length >= 3) {
        const first = penPts[0];
        const snap = Math.max(12, brushR) * k;
        if (Math.hypot(p.x - first.x, p.y - first.y) <= snap) { closePoly(); return; }
      }
      penPts.push(p);
      penCursor = p;
      drawPreview();
      return;
    }

    const p = toCanvasPt(e.clientX, e.clientY);
    drawing = { type: 'free', color, w: brushW(), pts: [p] };
    strokes.push(drawing);

    // 点一下也要留一个圆点，否则轻点没有反应
    ctx.fillStyle = drawing.color;
    ctx.beginPath();
    ctx.arc(p.x, p.y, drawing.w / 2, 0, Math.PI * 2);
    ctx.fill();
  }

  function onMove(e) {
    lastClient = { clientX: e.clientX, clientY: e.clientY };

    if (mode === 'pen') {
      penCursor = toCanvasPt(e.clientX, e.clientY);
      drawPreview();
      cursor.hidden = true;
      return;
    }

    positionCursor(lastClient);
    cursor.hidden = false;
    if (!drawing) return;
    const p = toCanvasPt(e.clientX, e.clientY);
    const prev = drawing.pts[drawing.pts.length - 1];
    if (Math.hypot(p.x - prev.x, p.y - prev.y) < 0.5) return;
    ctx.strokeStyle = drawing.color;
    ctx.lineWidth = drawing.w;
    ctx.beginPath();
    ctx.moveTo(prev.x, prev.y);
    ctx.lineTo(p.x, p.y);
    ctx.stroke();
    drawing.pts.push(p);
  }

  function onUp(e) {
    if (!drawing) return;
    drawing = null;
    try { canvas.releasePointerCapture(e.pointerId); } catch (_) {}
  }

  function onEnter() { if (mode === 'brush' && lastClient) cursor.hidden = false; }

  function onLeave() {
    if (mode === 'pen') { penCursor = null; drawPreview(); return; }
    if (!drawing) { cursor.hidden = true; lastClient = null; }
  }

  function positionCursor(pt) {
    const r = wrap.getBoundingClientRect();
    cursor.style.left = (pt.clientX - r.left) + 'px';
    cursor.style.top = (pt.clientY - r.top) + 'px';
  }

  /* ---------- 钢笔：预览与闭合 ---------- */
  function tracePath(g, pts) {
    g.moveTo(pts[0].x, pts[0].y);
    for (let i = 1; i < pts.length; i++) g.lineTo(pts[i].x, pts[i].y);
  }

  function clearPenLayer() {
    if (penCtx) penCtx.clearRect(0, 0, cw, ch);
  }

  // 只画在独立的预览层上，主画布不受影响 —— 拖笔时不用为每条已经落实的笔画重绘
  function drawPreview() {
    if (!penCtx) return;
    clearPenLayer();
    if (mode !== 'pen' || !penPts.length) return;

    const lw = Math.max(1, 1.6 * k);
    const dot = Math.max(1, 3.2 * k);

    // 已点的折线
    penCtx.lineWidth = lw;
    penCtx.lineCap = 'round';
    penCtx.lineJoin = 'round';
    penCtx.strokeStyle = 'rgba(79, 99, 233, .95)';
    penCtx.beginPath();
    tracePath(penCtx, penPts);
    if (penCursor) penCtx.lineTo(penCursor.x, penCursor.y);
    penCtx.stroke();

    // ≥2 点：把「指针 → 起点」用虚线连回去，暗示这里闭合
    if (penPts.length >= 2 && penCursor) {
      penCtx.save();
      penCtx.setLineDash([6 * k, 5 * k]);
      penCtx.strokeStyle = 'rgba(79, 99, 233, .55)';
      penCtx.beginPath();
      penCtx.moveTo(penCursor.x, penCursor.y);
      penCtx.lineTo(penPts[0].x, penPts[0].y);
      penCtx.stroke();
      penCtx.restore();
    }

    // ≥3 点：当前颜色半透明铺一层，闭合前就能看出会被盖成什么样
    if (penPts.length >= 3) {
      penCtx.save();
      penCtx.globalAlpha = 0.28;
      penCtx.fillStyle = color;
      penCtx.beginPath();
      tracePath(penCtx, penPts);
      penCtx.closePath();
      penCtx.fill();
      penCtx.restore();
    }

    // 顶点小圆点，起点加一圈白描边方便辨认
    penPts.forEach((p, i) => {
      penCtx.beginPath();
      penCtx.arc(p.x, p.y, dot, 0, Math.PI * 2);
      penCtx.fillStyle = i === 0 ? '#4f63e9' : '#ffffff';
      penCtx.fill();
      penCtx.lineWidth = Math.max(1, 1.2 * k);
      penCtx.strokeStyle = i === 0 ? '#ffffff' : 'rgba(79,99,233,.9)';
      penCtx.stroke();
    });
  }

  function closePoly() {
    if (penPts.length < 3) {
      tips('至少点 3 个点才能围成选区（当前 ' + penPts.length + ' 个）', true);
      return;
    }
    strokes.push({ type: 'poly', color, w: 0, pts: penPts.slice() });
    penPts = [];
    penCursor = null;
    repaint();                    // 填充落到主画布
    clearPenLayer();
    tips('已填充选区 · 继续点下一个多边形');
  }

  /* ---------- 撤销 / 清空 / 重绘 ---------- */
  function repaint() {
    ctx.clearRect(0, 0, cw, ch);
    for (const s of strokes) {
      if (s.type === 'poly') {
        ctx.fillStyle = s.color;
        ctx.beginPath();
        tracePath(ctx, s.pts);
        ctx.closePath();
        ctx.fill();
        continue;
      }
      ctx.fillStyle = s.color;
      ctx.strokeStyle = s.color;
      ctx.lineWidth = s.w;
      if (s.pts.length < 2) {
        ctx.beginPath();
        ctx.arc(s.pts[0].x, s.pts[0].y, s.w / 2, 0, Math.PI * 2);
        ctx.fill();
        continue;
      }
      ctx.beginPath();
      tracePath(ctx, s.pts);
      ctx.stroke();
    }
  }

  function undo() {
    // 钢笔正在画的时候，撤销退的是「刚点的那个点」，符合手绘时的直觉
    if (mode === 'pen' && penPts.length) {
      penPts.pop();
      drawPreview();
      tips('退回一个点，剩 ' + penPts.length + ' 个');
      return;
    }
    if (!strokes.length) { tips('没有可撤销的内容', true); return; }
    strokes.pop();
    repaint();
    tips(mode === 'pen' ? PEN_TIP : BRUSH_TIP);
  }

  function clearAll() {
    if (!strokes.length && !penPts.length) { tips('画布已经是干净的', true); return; }
    strokes = [];
    penPts = [];
    penCursor = null;
    repaint();
    clearPenLayer();
    tips('已清空遮罩');
  }

  function onKey(e) {
    if (!root || root.hidden) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      if (pickerOpen) { togglePicker(false); return; }   // 先收色板，再谈关窗
      close();
      return;
    }
    if (e.key === 'Enter' && mode === 'pen' && penPts.length) {
      e.preventDefault();
      closePoly();
      return;
    }
    if (e.key === 'Backspace' && mode === 'pen' && penPts.length) {
      e.preventDefault();
      penPts.pop();
      drawPreview();
      return;
    }
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') { e.preventDefault(); undo(); }
  }

  /* ---------- 合成 + 复制 ---------- */
  function setBusy(v) {
    busy = v;
    if (!copyBtn) return;
    copyBtn.disabled = v;
    copyBtn.textContent = v ? '合成中…' : '复制';
  }

  // 底图 + 涂抹层叠成一张新画布。尺寸就是画布像素(cw×ch)，导出的图与屏幕上看到的比例一致。
  function compositeCanvas() {
    if (!naturalW || !naturalH) return null;
    const off = document.createElement('canvas');
    off.width = cw;
    off.height = ch;
    const g = off.getContext('2d');
    g.drawImage(imgEl, 0, 0, cw, ch);
    if (strokes.length) g.drawImage(canvas, 0, 0);
    return off;
  }

  async function doCopy() {
    if (busy) return;
    const off = compositeCanvas();
    if (!off) { tips('图片还没加载好', true); return; }
    setBusy(true);
    tips('正在合成…');
    try {
      const blob = await new Promise((res) => off.toBlob(res, 'image/png'));
      if (!blob) throw new Error('合成图片失败');

      const how = await copyBlob(blob);
      // 复制成功就收工：关掉弹窗，用页面级的 toast 给反馈，不占着屏幕
      const msg = `已复制 ${cw}×${ch} 合成图` + (how === 'native' ? '，⌘V 即可粘贴' : '（经系统剪贴板）');
      close();
      if (typeof window.toast === 'function') window.toast(msg);
    } catch (err) {
      tips('复制失败：' + (err && err.message ? err.message : err), true);
    } finally {
      setBusy(false);
    }
  }

  async function copyBlob(blob) {
    // 首选浏览器剪贴板：写进去的是图片数据，粘贴到任何地方都是图
    if (navigator.clipboard && window.ClipboardItem) {
      try {
        await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
        return 'native';
      } catch (_) {
        // 非安全上下文 / 权限被拒 / 焦点丢失 → 落到后端兜底，不打扰用户
      }
    }
    const dataUrl = await new Promise((res, rej) => {
      const fr = new FileReader();
      fr.onload = () => res(String(fr.result));
      fr.onerror = () => rej(new Error('读取合成图失败'));
      fr.readAsDataURL(blob);
    });
    const r = await fetch('/api/copy_png', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ data_url: dataUrl }),
    });
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || '写入剪贴板失败');
    return 'server';
  }

  window.openMaskEditor = open;
  window.closeMaskEditor = close;

  // 自测用：不打开弹窗也能拿到合成结果，方便脚本化验证「涂的东西真的进了导出图」。
  // 正常使用（卡片 → 遮罩 → 复制）走的是同一段 compositeCanvas，不存在两套逻辑。
  window.__maskComposite = function () {
    const off = compositeCanvas();
    return off ? off.toDataURL('image/png') : '';
  };
  window.__maskInfo = function () {
    return {
      cw: cw, ch: ch, natural: [naturalW, naturalH],
      brushR: brushR, mode: mode, k: k,
      canvasW: canvas ? canvas.getBoundingClientRect().width : 0,
      penPts: penPts.length,
      strokes: strokes.map(s => ({ type: s.type || 'free', w: s.w, n: s.pts.length, color: s.color })),
    };
  };
})();
