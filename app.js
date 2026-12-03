/* Local Gallery · 前端逻辑
 * 瀑布流：按容器宽度自适应列数 + JS 绝对定位 masonry
 * 卡片本身不绑定点击事件（按需求仅 hover 提供「原图 / 收藏」按钮）
 */
const navEl = document.getElementById('nav');
const galleryEl = document.getElementById('gallery');
const contentEl = document.getElementById('content');
const emptyEl = document.getElementById('empty');
const loadingEl = document.getElementById('loading');
const searchEl = document.getElementById('search');
const galleryView = document.getElementById('galleryView');
const uploadView = document.getElementById('uploadView');

const GAP = 16;
const META_H = 52;
const PAGE = 100;          // 每次渲染进 DOM 的批量 = 一页
const PAGE_SIZE = 100;     // 后端每页条数
const PREFETCH_PAGES = 1;  // 始终让「已加载」领先「已渲染」这么多页（滑到底零等待）

let data = { categories: [], images: [], total: 0, root: '', order: [] };
let state = { cat: '', sub: '', third: '', q: '', sort: 'mtime', view: 'gallery' };
let expanded = new Set();      // 展开的一级分类（手风琴，仅一个）
let expandedSub = new Set();   // 珍藏馆中展开的二级（格式 珍藏馆|二级名）
let current = [];
let shown = 0;
let hasMore = false;       // 后端分页：是否还有更多
let listTotal = 0;         // 当前筛选条件下的总数
let loadingMore = false;
let colHeights = [];
let layoutTimer = null;
let toastTimer = null;

function toast(msg, isError = false) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.className = 'toast show' + (isError ? ' error' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = 'toast'; }, 2200);
}

/* ---------- 缩略图调度：视口优先 + 在途窗口 ----------
   瓶颈在服务端：冷缩略图要解码原图再缩放，实测单张 ~300ms（PNG 源更慢），
   浏览器对同源只有 6 条连接，所以「一次提交多少」直接决定停下后要等多久。

   规则只有两条：
   1) 滚动时只提交「此刻真的在屏幕里」的图，绝不预取屏幕外的 —— 否则沿途几十张请求
      会把 6 条连接占满，停下时视口内那几张反而排在队尾。
   2) 用「在途请求数」当窗口，而不是猜滚动速度：缓存热时在途秒回 0，滚动跟老版本一样
      丝滑；缓存冷时窗口自然限流，不会把服务器压死。

   v18 那版按单次滚动位移判「甩动」并完全停发请求，问题是停下的那一刻整屏都是冷的，
   要连着生成十几张，表现就是「停下后等好几秒」。 */
const pendingImgs = new Set();
const MAX_INFLIGHT = 6;        // 与浏览器同源并发一致，超过只是排队
const FAST_PX_PER_MS = 2.5;    // 约 2500px/s：超过就是甩动，不再给飞过的图抢通道
let inflight = 0;              // 已发请求但还没 load/error 的张数
let scrolling = false;
let scrollFast = false;
let vSamples = [];             // 最近 160ms 的滚动采样，用来算真实速度
let scrollIdleTimer = null;
let scrollTickTimer = null;
let ringTimer = null;
let refillTimer = null;
let healTimer = null;          // 比例自愈的合并重排定时器

function inViewport(el, margin = 0) {
  const r = el.getBoundingClientRect();
  const vh = contentEl ? contentEl.clientHeight : window.innerHeight;
  return r.bottom > -margin && r.top < vh + margin;
}

function centerDist(img) {
  const r = img.getBoundingClientRect();
  const vh = contentEl ? contentEl.clientHeight : window.innerHeight;
  return Math.abs(r.top + r.height / 2 - vh / 2);
}

// 统一的「提交加载」入口：移出队列 + 停止观察 + 真正设置 src
function commitImage(img) {
  pendingImgs.delete(img);
  if (io) io.unobserve(img);
  loadImage(img);
}

// 只提交当前可见的图，按「距视口中心」由近到远；cap = 允许的在途上限
function fillVisible(limit = Infinity, cap = MAX_INFLIGHT) {
  if (!pendingImgs.size) return 0;
  const vis = [];
  for (const img of pendingImgs) {
    if (inViewport(img, 0)) vis.push(img);
  }
  if (!vis.length) return 0;
  vis.sort((a, b) => centerDist(a) - centerDist(b));
  let n = 0;
  for (const img of vis) {
    if (n >= limit) break;
    if (inflight >= cap) break;
    commitImage(img);
    n++;
  }
  return n;
}

// 滚动速度（px/ms，取最近 160ms 的窗口）。单次事件的位移不可靠：
// 触控板惯性滚动时每次事件位移很小但频率极高，按阈值判断会把"甩动"误判成"慢滚"。
function scrollVelocity() {
  const now = performance.now();
  const y = contentEl.scrollTop;
  vSamples.push({ t: now, y });
  while (vSamples.length > 2 && now - vSamples[0].t > 160) vSamples.shift();
  const a = vSamples[0];
  const dt = now - a.t;
  return dt > 0 ? Math.abs(y - a.y) / dt : 0;
}

// 甩动途中被提交、但现在已经飞出视口很远的图：直接撤掉请求。
// 浏览器的 6 条同源连接是全局共享的，飞过去的图占着连接不放，
// 当前屏就得排在它后面 —— 冷缓存时这就是「停下后等几秒」的主因。
function abortFar() {
  const vh = contentEl.clientHeight || 800;
  const far = vh * 1.5;
  const imgs = galleryEl.querySelectorAll('img[data-loading]');
  for (const img of imgs) {
    const r = img.getBoundingClientRect();
    if (r.bottom > -far && r.top < vh + far) continue;
    const full = img.dataset.full;
    delete img.dataset.loading;
    img.removeAttribute('src');        // 中止还没完成的 fetch
    inflight = Math.max(0, inflight - 1);
    if (full) {                        // 留个记号，滚回来时重新排队
      img.dataset.src = full;
      if (io) io.observe(img);
      pendingImgs.add(img);
    }
  }
}

// 屏幕上下各 ring 像素的余量：只在停下后慢慢补，且受在途窗口限制。
// 顺手丢掉离视口 4000px 以外的排队项（滚回来时 IntersectionObserver 会重新收进来），
// 否则一次长距离甩动会留下几百个永不使用的引用。
function fillRing(ring = 600) {
  abortFar();
  if (!pendingImgs.size) return;
  const vh = contentEl.clientHeight;
  const near = [];
  const stale = [];
  for (const img of pendingImgs) {
    const r = img.getBoundingClientRect();
    if (r.bottom > -ring && r.top < vh + ring) near.push(img);
    else if (r.bottom < -4000 || r.top > vh + 4000) stale.push(img);
  }
  for (const img of stale) pendingImgs.delete(img);
  near.sort((a, b) => centerDist(a) - centerDist(b));
  for (const img of near) {
    if (inflight >= MAX_INFLIGHT) break;
    commitImage(img);
  }
}

// 每完成一张就让出窗口，补下一张：形成「6 路持续跑满」的流水线
function scheduleRefill() {
  if (refillTimer) return;
  refillTimer = setTimeout(() => {
    refillTimer = null;
    if (scrolling) return;
    if (!fillVisible(Infinity, MAX_INFLIGHT)) fillRing(900);
  }, 30);
}

let io = null;
if ('IntersectionObserver' in window) {
  io = new IntersectionObserver((entries) => {
    for (const e of entries) {
      if (!e.isIntersecting) continue;
      const img = e.target;
      if (!img.dataset.src) { io.unobserve(img); continue; }  // 已加载过
      // 回调是批量投递的，快速滑动中「一闪而过」的元素也会命中 isIntersecting，
      // 所以必须用当前真实位置再判一次，否则又退化成沿途全部加载。
      if (inViewport(img, 0) && !scrolling) commitImage(img);
      else pendingImgs.add(img);
    }
    if (!scrolling) { fillVisible(Infinity, Infinity); fillRing(900); }
  }, { root: contentEl, rootMargin: '600px 0px' });
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function fmtSize(n) {
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1048576).toFixed(1) + ' MB';
}
function showLoading(v) { loadingEl.hidden = !v; }

/* ---------- 数据加载：分类树 + 分页图片（千万级下毫秒响应） ---------- */
let treeSig = '';        // 上一次落地的分类树指纹，用来「变了才重绘」
let treeFailStreak = 0;  // 连续失败次数：只在真正异常时才打扰用户

// 把 /api/tree 的结果落到界面上。抽出来是为了让「首次加载」和「后台对账」共用同一套逻辑。
function applyTree(j) {
  data.categories = j.categories;
  data.root = j.root;
  data.total = j.total;
  data.order = j.order;
  treeSig = JSON.stringify(j.categories || []);
  document.getElementById('rootPath').textContent = j.root;
  document.getElementById('rootPath').title = j.root;
  document.getElementById('sideTotal').textContent = j.total;
  document.getElementById('sideCats').textContent =
    (j.categories || []).filter(c => c.kind !== 'upload').length;
  if (!expanded.size && j.categories && j.categories.length) {
    const first = j.categories.find(c => c.kind !== 'upload' && (c.subs || []).length);
    if (first) expanded.add(first.name);
  }
  // 上传下拉只是附属功能，它出错绝不能连累左侧导航不刷新
  try { fillUploadForm(); } catch (e) { console.warn('上传下拉刷新失败', e); }
  renderNav();
}

async function loadTree(quiet) {
  try {
    const r = await fetch('/api/tree', { cache: 'no-store' });
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || '接口返回异常');
    applyTree(j);          // 保留已加载的图片，只更新分类树/总数/导航
    treeFailStreak = 0;
    return true;
  } catch (e) {
    treeFailStreak++;
    // 后台轮询失败不该弹 alert 打断用户，安静跳过等下一轮；
    // 但连续失败说明侧栏真的同步不了了，得让用户知道。
    if (!quiet) alert('加载分类失败：' + e.message);
    else if (treeFailStreak === 3) toast('侧栏自动同步失败，正在重试…', true);
    return false;
  }
}

// 兜底对账：直接拉一次树，跟手里的指纹比，不一样才重绘。
// 这是「rev 漏报 / 服务重启 / 扫描异常」的保险丝，正常情况下一句话都不做。
async function syncTreeIfChanged() {
  try {
    const r = await fetch('/api/tree', { cache: 'no-store' });
    const j = await r.json();
    if (!j.ok) return false;
    if (JSON.stringify(j.categories || []) === treeSig) return false;
    applyTree(j);
    return true;
  } catch (_) {
    return false;
  }
}

// 只向服务端要一页，追加到 data.images，不渲染。返回本页实际条数。
async function fetchPage() {
  const offset = data.images.length;
  const params = new URLSearchParams({
    cat: state.cat === '珍藏馆' ? '' : state.cat,
    sub: state.cat === '珍藏馆' ? '' : state.sub,
    fav: state.cat === '珍藏馆' ? '1' : '0',
    q: state.q.trim(), sort: state.sort,
    offset: String(offset), limit: String(PAGE_SIZE),
  });
  // 珍藏馆：按动态二级(原一级分类)/三级(原角色)筛选
  if (state.cat === '珍藏馆') {
    params.set('fav', '1');
    params.set('favcat', state.sub);
    params.set('favsub', state.third);
  }
  const r = await fetch('/api/images?' + params.toString());
  const j = await r.json();
  if (!j.ok) throw new Error(j.error || '加载失败');
  data.images.push(...j.items);
  current = data.images;
  hasMore = j.hasMore;
  listTotal = j.total;
  return j.items.length;
}

// 预取：让「已加载」始终比「已渲染」多出 PREFETCH_PAGES 页，
// 这样滑到底时下一页已经在内存里，可以立刻画出来，不用等网络。
async function prefetch() {
  if (!hasMore || loadingMore) return;
  loadingMore = true;
  try {
    // 目标：已加载条数 = 已渲染条数 + PREFETCH_PAGES 页
    const target = shown + PAGE_SIZE * PREFETCH_PAGES;
    while (hasMore && data.images.length < target) {
      const n = await fetchPage();
      if (!n) break;
    }
    updateHead();
  } catch (_) {
    // 预取失败不打断已经渲染出来的内容，下一次滚动会再试
  } finally {
    loadingMore = false;
  }
}

// 滑到底：本地有货就先渲染（零等待），再回头补缓冲
async function loadMore() {
  if (state.view !== 'gallery') return;
  if (shown < current.length) {
    renderGallery(false);
    prefetch();
    return;
  }
  if (!hasMore || loadingMore) return;
  loadingMore = true;
  try {
    await fetchPage();
    renderGallery(false);
  } catch (e) {
    toast('加载更多失败：' + e.message, true);
  } finally {
    loadingMore = false;
  }
  prefetch();
}

async function loadImages(reset = true) {
  if (!reset) return loadMore();
  // 上一次加载（预取 / 自动刷新）还没结束时不能直接 return —— 那会让「点了分类但瀑布流
  // 还显示上一个分类」变成常态。等它收尾再继续，最多等 4 秒，避免极端情况下卡死。
  if (loadingMore) {
    const t0 = Date.now();
    while (loadingMore && Date.now() - t0 < 4000) {
      await new Promise(r => setTimeout(r, 30));
    }
  }
  loadingMore = true;
  showLoading(true);
  try {
    data.images = [];
    shown = 0;
    hasMore = true;
    // 首屏直接取两页：第一页显示，第二页做缓冲，滑到底时能无缝接上
    await fetchPage();
    if (hasMore) await fetchPage();
    renderGallery(true);
  } catch (e) {
    toast('加载图片失败：' + e.message, true);
  } finally {
    loadingMore = false;
    showLoading(false);
  }
  prefetch();
}

async function load() {
  await loadTree();
  if (state.view === 'gallery') await loadImages(true);
}

/* ---------- 左侧导航：任意层级递归渲染 ----------
   一级目录 = 一级分类，往下每一层子目录都是下一级分类，能一直点下去。
   有子级的行：点行文字或点 ▶ 都是「展开/收起」，且同级只留一个展开（手风琴）。
   没子级的行：点行 = 选中，聚合显示该分类及其所有后代的图片。
   data-key 就是它在 expandedSub 里的键，收起整枝时按它做前缀清理。 */
function catRows(catName, nodes, depth, parentPath = '') {
  let html = '';
  for (const s of nodes) {
    const kids = s.subs || [];
    const key = catName + '|' + s.path;
    const open = expandedSub.has(key);
    const active = state.cat === catName && state.sub === s.path && state.view === 'gallery';
    const pad = 6 + (depth - 1) * 6;   // 主要缩进靠 .nav-kids 的嵌套边距，这里只补一点
    const caret = kids.length
      ? `<span class="caret" data-caret="${esc(key)}">▶</span>`
      : `<span class="caret ghost">▶</span>`;
    const isNew = newKeys.has(key) ? ' nav-new' : '';
    html += `<button class="nav-sub ${active ? 'active' : ''} ${open ? 'open' : ''}${isNew}" data-cat="${esc(catName)}" data-sub="${esc(s.path)}" data-third="" data-key="${esc(key)}" style="padding-left:${pad}px">
        ${caret}<span class="nav-name" title="${esc(s.path)}">${esc(s.name)}</span>
        <span class="nav-cnt">${s.count}</span></button>`;
    if (open && kids.length) html += `<div class="nav-kids" data-scroll-key="SUB|${esc(catName)}|${esc(s.path)}">${catRows(catName, kids, depth + 1, s.path)}</div>`;
  }
  return html;
}

// 珍藏馆：二级 = 原一级分类，三级及更深 = 原始 sub 路径
function favRows(origCat, nodes, depth, parentPath = '') {
  let html = '';
  for (const s of nodes) {
    const kids = s.subs || [];
    const key = origCat + '|' + s.path;
    const open = expandedSub.has(key);
    const active = state.cat === '珍藏馆' && state.sub === origCat
      && state.third === s.path && state.view === 'gallery';
    const pad = 6 + (depth - 1) * 6;   // 主要缩进靠 .nav-kids 的嵌套边距，这里只补一点
    const caret = kids.length
      ? `<span class="caret" data-caret="${esc(key)}">▶</span>`
      : `<span class="caret ghost">▶</span>`;
    const isNew = newKeys.has(key) ? ' nav-new' : '';
    html += `<button class="nav-sub ${active ? 'active' : ''} ${open ? 'open' : ''}${isNew}" data-cat="珍藏馆" data-sub="${esc(origCat)}" data-third="${esc(s.path)}" data-key="${esc(key)}" style="padding-left:${pad}px">
        ${caret}<span class="nav-name" title="${esc(s.path)}">${esc(s.name)}</span>
        <span class="nav-cnt">${s.count}</span></button>`;
    if (open && kids.length) html += `<div class="nav-kids" data-scroll-key="FAV|${esc(origCat)}|${esc(s.path)}">${favRows(origCat, kids, depth + 1, s.path)}</div>`;
  }
  return html;
}

// 在分类树里按相对路径找节点（任意深度）
function findNode(nodes, path) {
  for (const n of (nodes || [])) {
    if (n.path === path) return n;
    const hit = findNode(n.subs, path);
    if (hit) return hit;
  }
  return null;
}

let newKeys = new Set();       // 本次渲染需要打「刚出现」高亮的行键
let knownNavKeys = null;       // 上一次渲染过的节点键；null = 首屏，不做新增提示
let newFlashTimer = 0;

/* renderNav 每次都整块重建 navEl.innerHTML，.nav-subs / .nav-kids 这些
   内部滚动容器会跟着被换掉，scrollTop 直接归零 —— 点列表下面的三级分类时
   表现就是「突然跳回顶部」。渲染前按稳定 key 记下各容器位置，渲染后还回去。 */
function captureNavScroll() {
  const m = new Map();
  m.set('__nav__', navEl.scrollTop);
  navEl.querySelectorAll('[data-scroll-key]').forEach(el => {
    m.set(el.dataset.scrollKey, el.scrollTop);
  });
  return m;
}

function restoreNavScroll(m) {
  if (!m) return;
  navEl.scrollTop = m.get('__nav__') || 0;
  navEl.querySelectorAll('[data-scroll-key]').forEach(el => {
    const v = m.get(el.dataset.scrollKey);
    if (v != null) el.scrollTop = v;
  });
}

/* 手风琴展开/收起会增删几十上百行，同一个滚动容器的内容高度一变，
   就算恢复 scrollTop，被点的那一行也可能上下窜。记下它相对容器的位置，
   重建后把这一行按回原来的屏幕位置 —— 点谁谁不动。 */
function captureRowAnchor(row) {
  if (!row) return null;
  const sc = row.closest('.nav-subs, .nav-kids') || navEl;
  return {
    key: row.dataset.key || '',
    sc: sc.dataset.scrollKey || '__nav__',
    top: row.getBoundingClientRect().top - sc.getBoundingClientRect().top,
  };
}

function restoreRowAnchor(a) {
  if (!a || !a.key) return;
  let row = null;
  navEl.querySelectorAll('[data-key]').forEach(el => { if (el.dataset.key === a.key) row = el; });
  if (!row) return;
  let sc = navEl;
  navEl.querySelectorAll('[data-scroll-key]').forEach(el => {
    if (el.dataset.scrollKey === a.sc) sc = el;
  });
  const nowTop = row.getBoundingClientRect().top - sc.getBoundingClientRect().top;
  const delta = nowTop - a.top;
  if (Math.abs(delta) > 0.5) sc.scrollTop += delta;
}

function renderNav() {
  const scrollMemo = captureNavScroll();
  const cats = data.categories || [];

  // 先算出「这一棵树里有哪些节点」，跟上一次比一比：
  // 新出现的行高亮 + 滚进视口，用户才能确定侧栏真的自动刷新了。
  const freshKeys = new Set();
  const freshLabels = [];
  if (knownNavKeys) {
    const addFresh = (key, label) => {
      if (knownNavKeys.has(key)) return;
      freshKeys.add(key);
      if (freshLabels.length < 4) freshLabels.push(label);
    };
    for (const c of cats) {
      if (c.kind === 'upload') continue;
      addFresh('CAT|' + c.name, c.name);
      const walk = (cat, nodes) => {
        for (const n of (nodes || [])) {
          addFresh(cat + '|' + n.path, n.name);
          walk(cat, n.subs);
        }
      };
      if (c.kind === 'favorite') {
        for (const s of c.subs) { addFresh(s.name + '|', s.name); walk(s.name, s.subs); }
      } else {
        walk(c.name, c.subs);
      }
    }
  }
  newKeys = freshKeys;

  // 全部图片 = 物理图片总量；珍藏馆只是收藏标记视图，不参与扣减。
  // data.total 来自 /api/tree，与当前分页/当前分类无关。
  const allCount = data.total || listTotal || 0;
  let html = `<button class="nav-all ${!state.cat && state.view === 'gallery' ? 'active' : ''}" data-all="1">
      <span class="nav-name">全部图片</span><span class="nav-cnt">${allCount}</span></button>`;

  for (const c of cats) {
    if (c.kind === 'upload') continue; // 上传入口已移到右上角图标按钮
    const open = expanded.has(c.name);
    const activeCat = state.cat === c.name && !state.sub && !state.third && state.view === 'gallery';
    const icon = c.kind === 'favorite' ? '<span class="nav-fav-icon">★</span>' : '<span class="caret">▶</span>';
    const catNew = freshKeys.has('CAT|' + c.name) ? ' nav-new' : '';
    html += `<button class="nav-cat ${activeCat ? 'active' : ''} ${open ? 'open' : ''}${catNew}" data-toggle="${esc(c.name)}">
        ${icon}<span class="nav-name" title="${esc(c.name)}">${esc(c.name)}</span>
        <span class="nav-cnt">${c.count}</span></button>`;
    if (open) {
      html += `<div class="nav-subs" data-scroll-key="L1|${esc(c.name)}">`;
      if (c.kind === 'favorite') {
        // 二级就是这个「原一级分类」节点本身，三级起是它下面的原始 sub 路径
        for (const s of c.subs) html += favRows(s.name, [s], 1);
      } else {
        html += catRows(c.name, c.subs, 1);
      }
      if (!c.subs.length) {
        const hint = c.own > 0 ? `（本级 ${c.own} 张，无子分类）` : '（空分类）';
        html += `<div class="nav-sub nav-empty-hint">${hint}</div>`;
      }
      html += `</div>`;
    }
  }
  navEl.innerHTML = html;
  // 先把滚动位置还回去；下面「新分类高亮」若需要滚进视口，会覆盖这里的恢复。
  restoreNavScroll(scrollMemo);

  // 新出现的分类：高亮一下并滚到可见处。
  // 否则「新文件夹建在列表末尾、正好在视口外」看起来就跟没刷新一样。
  if (freshKeys.size) {
    const first = navEl.querySelector('.nav-new');
    if (first) {
      first.classList.add('nav-new-first');
      first.scrollIntoView({ block: 'nearest' });
    }
    const names = freshLabels.slice(0, 3).join('、') + (freshLabels.length > 3 ? ' 等' : '');
    toast(`已自动刷新分类：${names}`);
    clearTimeout(newFlashTimer);
    newFlashTimer = setTimeout(() => {
      navEl.querySelectorAll('.nav-new').forEach(el => el.classList.remove('nav-new', 'nav-new-first'));
    }, 3200);
  }

  // 记住这一批节点键，下一轮用来判定「哪些是新的」
  const keys = new Set();
  for (const c of cats) {
    if (c.kind === 'upload') continue;
    keys.add('CAT|' + c.name);
    const walk = (cat, nodes) => {
      for (const n of (nodes || [])) { keys.add(cat + '|' + n.path); walk(cat, n.subs); }
    };
    if (c.kind === 'favorite') {
      for (const s of c.subs) { keys.add(s.name + '|'); walk(s.name, s.subs); }
    } else {
      walk(c.name, c.subs);
    }
  }
  knownNavKeys = keys;
}

/* ---------- 展开/收起的统一入口（图标和文字共用） ----------
   1. 收起是「整枝收起」：key 本身 + 它下面所有后代（按 key+"/" 前缀匹配）
   2. 展开前先收起同级兄弟 —— 同级只留一个展开，层级深的同理会一直传下去 */
function closeSubBranch(key) {
  if (!key) return;
  expandedSub.delete(key);
  const pre = key + '/';
  for (const k of [...expandedSub]) if (k.startsWith(pre)) expandedSub.delete(k);
}

function closeSiblings(row) {
  const p = row && row.parentElement;
  if (!p) return;
  for (const sib of p.children) {
    if (sib === row || !sib.classList.contains('nav-sub')) continue;
    closeSubBranch(sib.dataset.key);
  }
}

function toggleSubBranch(key, row) {
  if (!key) return;
  if (expandedSub.has(key)) { closeSubBranch(key); return; }
  closeSiblings(row);
  expandedSub.add(key);
}

navEl.addEventListener('click', (e) => {
  // ▶ 图标：只做展开/收起，不切分类、不重新拉图
  const caret = e.target.closest('.caret[data-caret]');
  if (caret) {
    e.preventDefault();
    e.stopPropagation();
    const anchor = captureRowAnchor(caret.closest('.nav-sub'));
    toggleSubBranch(caret.dataset.caret, caret.closest('.nav-sub'));
    renderNav();
    restoreRowAnchor(anchor);
    return;
  }
  // 任意层级的分类行（普通分类的各级子目录 / 珍藏馆的各层）
  const row = e.target.closest('[data-cat][data-sub]');
  if (row) {
    const cat = row.dataset.cat;
    const hasKids = !!row.querySelector('.caret[data-caret]');
    if (hasKids) {
      // 有下一级：点击只做展开/收起，不切选中分类、不重拉图 —— 瀑布流保持原样
      // 手风琴：只展开当前所属的一级分类
      expanded = new Set([cat]);
      const anchor = captureRowAnchor(row);
      toggleSubBranch(row.dataset.key, row);
      renderNav();
      restoreRowAnchor(anchor);
      return;
    }
    // 叶子分类：真正的选中，切换瀑布流
    if (state.q) {
      state.q = '';
      searchEl.value = '';
    }
    const prev = state.cat + '|' + state.sub + '|' + state.third;
    expanded = new Set([cat]);
    state.cat = cat;
    state.sub = row.dataset.sub;
    state.third = row.dataset.third || '';
    switchView('gallery'); renderNav();
    if (prev !== state.cat + '|' + state.sub + '|' + state.third) loadImages(true);
    return;
  }
  const toggle = e.target.closest('[data-toggle]');
  if (toggle) {
    const name = toggle.dataset.toggle;
    // 一级分类的展开/收起：只动树，不切选中分类、不重拉图
    const wasOpen = expanded.has(name);
    expanded = new Set(wasOpen ? [] : [name]);
    expandedSub = new Set();
    renderNav();
    return;
  }
  if (e.target.closest('[data-all]')) {
    state.cat = ''; state.sub = ''; state.third = ''; expanded.clear(); expandedSub.clear();
    switchView('gallery'); renderNav(); loadImages(true);
  }
});

/* ---------- 通用输入 / 确认弹窗 ----------
   全站不再用 window.prompt / window.confirm：系统弹窗在无头环境会阻塞渲染线程，
   样式也跟界面不搭。这里用同一个 Promise 化的弹窗覆盖两种用法。 */
const uiMask = document.getElementById('uiMask');
const uiTitle = document.getElementById('uiTitle');
const uiDesc = document.getElementById('uiDesc');
const uiInput = document.getElementById('uiInput');
const uiOk = document.getElementById('uiOk');
const uiCancel = document.getElementById('uiCancel');
let uiResolve = null;

function uiDialog({ title, desc = '', input = null, okText = '确定', danger = false }) {
  return new Promise((resolve) => {
    uiResolve = resolve;
    uiTitle.textContent = title;
    uiDesc.textContent = desc;
    uiDesc.hidden = !desc;
    uiOk.textContent = okText;
    uiOk.classList.toggle('danger', !!danger);
    if (input === null) {
      uiInput.hidden = true;
      uiInput.value = '';
    } else {
      uiInput.hidden = false;
      uiInput.value = input;
      setTimeout(() => { uiInput.focus(); uiInput.select(); }, 30);
    }
    uiMask.hidden = false;
  });
}
function uiClose(val) {
  uiMask.hidden = true;
  const r = uiResolve;
  uiResolve = null;
  if (r) r(val);
}
uiOk.addEventListener('click', () => uiClose(uiInput.hidden ? true : uiInput.value.trim()));
uiCancel.addEventListener('click', () => uiClose(null));
uiMask.addEventListener('click', (e) => { if (e.target === uiMask) uiClose(null); });
uiInput.addEventListener('keydown', (e) => {
  e.stopPropagation();
  if (e.key === 'Enter') { e.preventDefault(); uiClose(uiInput.value.trim()); }
  else if (e.key === 'Escape') { e.preventDefault(); uiClose(null); }
});

/* ---------- 分类右键菜单 ----------
   右侧原来只有「分类设置」弹窗能做增删改，左侧导航得绕一圈。这里在导航上直接给
   重命名 / 删除两个动作，系统菜单一律拦掉。 */
const ctxMenu = document.getElementById('ctxMenu');
const ctxHead = document.getElementById('ctxHead');
const ctxTip = document.getElementById('ctxTip');
const CTX_FIXED = ['上传图片', '珍藏馆'];   // 系统分类，没有对应目录，不可改名/删除
let ctxTarget = null;

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !ctxMenu.hidden) hideCtx();
});

function showCtx(x, y, target) {
  ctxTarget = target;
  ctxHead.textContent = target.label;
  ctxHead.title = target.label;
  const blank = target.kind === 'blank';          // 导航空白处：只给「新建一级分类」
  const fixed = !blank && (CTX_FIXED.includes(target.cat) || !!target.fixed);
  const acts = blank ? ['newL1'] : ['rename', 'delete'];
  ctxMenu.querySelectorAll('.ctx-item').forEach(b => {
    b.hidden = !acts.includes(b.dataset.act);
    b.disabled = fixed;
  });
  ctxTip.hidden = !fixed;
  ctxMenu.hidden = false;
  const r = ctxMenu.getBoundingClientRect();
  ctxMenu.style.left = Math.max(6, Math.min(x, window.innerWidth - r.width - 8)) + 'px';
  ctxMenu.style.top = Math.max(6, Math.min(y, window.innerHeight - r.height - 8)) + 'px';
}
function hideCtx() {
  ctxMenu.hidden = true;
  ctxTarget = null;
}

navEl.addEventListener('contextmenu', (e) => {
  // 分类行 → 重命名/删除；空白处 → 新建一级分类。系统菜单一并拦掉。
  e.preventDefault();
  const catRow = e.target.closest('.nav-cat[data-toggle]');
  if (catRow) {
    const name = catRow.dataset.toggle;
    showCtx(e.clientX, e.clientY, { kind: 'l1', cat: name, sub: '', label: name });
    return;
  }
  const subRow = e.target.closest('.nav-sub[data-cat][data-sub]');
  if (subRow) {
    const cat = subRow.dataset.cat;
    const sub = subRow.dataset.sub || '';
    showCtx(e.clientX, e.clientY, { kind: 'l2', cat, sub, label: `${cat} / ${sub}` });
    return;
  }
  showCtx(e.clientX, e.clientY, { kind: 'blank', cat: '', sub: '', label: '左侧导航' });
});
// 点别处就收起；点在菜单里要放过，否则捕获阶段先把 ctxTarget 清空，菜单点了没反应
window.addEventListener('pointerdown', (e) => {
  if (!ctxMenu.hidden && !ctxMenu.contains(e.target)) hideCtx();
}, true);
window.addEventListener('click', (e) => {
  if (!ctxMenu.hidden && !ctxMenu.contains(e.target)) hideCtx();
}, true);
['wheel', 'resize'].forEach(ev =>
  window.addEventListener(ev, () => { if (!ctxMenu.hidden) hideCtx(); }, true));
navEl.addEventListener('scroll', () => { if (!ctxMenu.hidden) hideCtx(); }, true);
// 只认「窗口自己失焦」（切到别的 App）。这里千万别监听元素的 blur：
// 点菜单按钮时焦点从导航行移走，行会派发 blur 并在捕获阶段冒到 window，
// 菜单在 mouseup 之前就被收掉，表现就是「右键菜单点了没反应」。
window.addEventListener('blur', (e) => {
  if (e.target === window && !ctxMenu.hidden) hideCtx();
});

ctxMenu.addEventListener('click', async (e) => {
  const btn = e.target.closest('.ctx-item');
  if (!btn || btn.disabled) return;
  const t = ctxTarget;
  hideCtx();
  if (!t) return;
  if (btn.dataset.act === 'newL1') await ctxNewL1();
  else if (btn.dataset.act === 'rename') await ctxRename(t);
  else if (btn.dataset.act === 'delete') await ctxDelete(t);
});

/* 目录/分类名合法性：和分类设置里那套保持一致 */
function validCatName(name) {
  if (!name) return '分类名不能为空';
  if (/[\/\\\x00-\x1f]/.test(name)) return '分类名不能包含 / \\ 或控制字符';
  if (name === '.' || name === '..') return '该名称不可用';
  if (name.length > 120) return '分类名过长（最多 120 字）';
  if (CTX_FIXED.includes(name)) return `「${name}」是系统保留名，请换一个`;
  return '';
}

/* 从服务端取一份最新的分类配置，改完再整体提交（和分类设置弹窗同一套协议） */
async function fetchCatCfg() {
  const r = await fetch('/api/categories', { cache: 'no-store' });
  const j = await r.json();
  if (!j.ok) throw new Error(j.error || '读取分类失败');
  return {
    order: (j.order || []).filter(x => x !== '上传图片'),
    catalog: JSON.parse(JSON.stringify(j.catalog || {})),
    // 磁盘上真实存在的目录：catalog.json 只记「登记过」的名字，
    // 在 Finder 里新建、还没保存过的子目录只存在于这里。
    dirs: new Set(j.dirs || []),
  };
}
async function postCatCfg(payload) {
  const r = await fetch('/api/categories', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ renames: [], deletes: [], ...payload }),
  });
  const j = await r.json();
  if (!j.ok) throw new Error(j.error || '保存失败');
  return j;
}

/* 新建一级分类：目录就是分类，提交后服务端会把缺失的 images/<名字>/ 建出来 */
async function ctxNewL1() {
  const val = await uiDialog({
    title: '新建一级分类',
    desc: '会在 images/ 下创建同名文件夹，并加到左侧导航末尾。',
    input: '', okText: '创建',
  });
  if (val === null) return;                    // 取消
  const err = validCatName(val);
  if (err) { toast(err, true); return; }

  try {
    const cfg = await fetchCatCfg();
    if (cfg.order.includes(val) || cfg.catalog[val]) throw new Error(`分类「${val}」已存在`);
    cfg.order.push(val);
    cfg.catalog[val] = [];
    await postCatCfg({ order: cfg.order, catalog: cfg.catalog });
    // 建完直接进去，省掉「新建了但不知道在哪」的一步
    state.cat = val; state.sub = ''; state.third = '';
    expanded.add(val);
    await loadTree();
    renderNav();
    if (state.view === 'gallery') await loadImages(true);
    else switchView('gallery');
    toast(`已新建一级分类：${val}`);
  } catch (e) {
    toast('新建失败：' + e.message, true);
  }
}

/* 改名：一级改目录名；子级只换最后一段，后代路径前缀一起平移 */
async function ctxRename(t) {
  const cur = t.kind === 'l1' ? t.cat : (t.sub.includes('/') ? t.sub.slice(t.sub.lastIndexOf('/') + 1) : t.sub);
  const val = await uiDialog({
    title: '重命名分类',
    desc: `当前：${t.label}\n改名会同步磁盘目录、SQLite 索引和收藏路径。`,
    input: cur, okText: '重命名',
  });
  if (val === null) return;                    // 取消
  if (val === cur) return;                     // 没改
  const err = validCatName(val);
  if (err) { toast(err, true); return; }

  try {
    const cfg = await fetchCatCfg();
    const renames = [];
    if (t.kind === 'l1') {
      const i = cfg.order.indexOf(t.cat);
      if (i < 0) throw new Error('该分类已不存在，请刷新后重试');
      if (cfg.order.includes(val)) throw new Error(`一级分类「${val}」已存在`);
      cfg.order[i] = val;
      cfg.catalog[val] = cfg.catalog[t.cat] || [];
      delete cfg.catalog[t.cat];
      renames.push({ kind: 'l1', from: t.cat, to: val });
    } else {
      const arr = cfg.catalog[t.cat] || (cfg.catalog[t.cat] = []);
      let i = arr.indexOf(t.sub);
      if (i < 0) {
        // 磁盘扫描出来、还没登记进 catalog 的子目录：先补登记，再当成改名源。
        // 不补就会误报「分类已不存在」——它明明在磁盘上。
        if (!cfg.dirs.has(`${t.cat}/${t.sub}`)) throw new Error('该分类已不存在，请刷新后重试');
        arr.push(t.sub);
        i = arr.length - 1;
      }
      const i0 = t.sub.lastIndexOf('/');
      const parent = i0 >= 0 ? t.sub.slice(0, i0 + 1) : '';
      const toPath = parent + val;
      if (arr.includes(toPath)) throw new Error(`分类「${toPath}」已存在`);
      cfg.catalog[t.cat] = arr.map(p =>
        p === t.sub ? toPath : (p.startsWith(t.sub + '/') ? toPath + p.slice(t.sub.length) : p));
      renames.push({ kind: 'l2', cat: t.cat, from: t.sub, to: toPath });
    }
    const j = await postCatCfg({ order: cfg.order, catalog: cfg.catalog, renames });
    // 当前正停在被改名的分类上（或它的下级）：把筛选条件平移到新名字
    if (j.renameMap) remapAfterRename(j.renameMap);
    await loadTree();
    renderNav();
    if (state.view === 'gallery') await loadImages(true);
    toast(`已重命名：${t.label} → ${val}`);
  } catch (e) {
    toast('重命名失败：' + e.message, true);
  }
}

/* 删除：真删目录 + 清索引 + 清收藏（不可恢复，所以用自绘弹窗确认一次） */
async function ctxDelete(t) {
  const cnt = t.kind === 'l1'
    ? ((data.categories || []).find(c => c.name === t.cat) || {}).count || 0
    : (() => { const c = (data.categories || []).find(x => x.name === t.cat); const n = c && findNode(c.subs, t.sub); return n ? n.count : 0; })();
  const dir = t.kind === 'l1' ? t.cat : `${t.cat}/${t.sub}`;
  const ok = await uiDialog({
    title: '删除分类',
    desc: `将永久删除目录 images/${dir}/ 及其中 ${cnt} 张图片，\n同时清理索引与收藏标记。此操作不可恢复。`,
    okText: '永久删除', danger: true,
  });
  if (!ok) return;

  try {
    const cfg = await fetchCatCfg();
    if (t.kind === 'l1') {
      cfg.order = cfg.order.filter(x => x !== t.cat);
      delete cfg.catalog[t.cat];
    } else if (Array.isArray(cfg.catalog[t.cat])) {
      cfg.catalog[t.cat] = cfg.catalog[t.cat].filter(p => p !== t.sub && !p.startsWith(t.sub + '/'));
    }
    const j = await postCatCfg({
      order: cfg.order, catalog: cfg.catalog,
      deletes: [{ kind: t.kind, cat: t.cat, sub: t.sub }],
    });
    // 删掉的正好是当前浏览的分类 → 退回「全部图片」
    const gone = t.kind === 'l1'
      ? state.cat === t.cat
      : (state.cat === t.cat && (state.sub === t.sub || state.sub.startsWith(t.sub + '/')));
    if (gone) { state.cat = ''; state.sub = ''; state.third = ''; expanded.clear(); expandedSub.clear(); }
    if (t.kind === 'l1') expanded.delete(t.cat);   // 删的是整棵一级才收起，删子级保持父级展开
    await loadTree();
    renderNav();
    if (state.view === 'gallery') await loadImages(true);
    toast(`已删除分类：${t.label}${j.deleted ? `（${j.deleted} 张图片）` : ''}`);
  } catch (e) {
    toast('删除失败：' + e.message, true);
  }
}

function switchView(view) {
  state.view = view;
  galleryView.hidden = view !== 'gallery';
  uploadView.hidden = view !== 'upload';
  document.getElementById('sortWrap').style.visibility = view === 'gallery' ? 'visible' : 'hidden';
  document.getElementById('hoverWrap').style.visibility = view === 'gallery' ? 'visible' : 'hidden';
  const title = document.getElementById('title');
  const crumb = document.getElementById('crumb');
  const badge = document.getElementById('countBadge');
  if (view === 'upload') {
    title.textContent = '上传图片'; crumb.textContent = '本地图库 / 上传图片'; badge.textContent = '';
  } else {
    badge.textContent = current.length;
    updateHead();
  }
}

/* ---------- 筛选 / 排序：已由后端 SQLite 索引完成 ---------- */
function visibleImages() {
  return current; // loadImages 已从后端按分类/搜索/排序分页取回
}

function updateHead() {
  let title = '全部图片', crumb = '本地图库 / 全部图片';
  if (state.cat === '珍藏馆') {
    // 珍藏馆：一级/二级(原一级分类)/三级(原角色)
    const parts = ['珍藏馆'];
    if (state.sub) parts.push(state.sub);
    if (state.third) parts.push(state.third);
    title = parts[parts.length - 1];
    crumb = '本地图库 / ' + parts.join(' / ');
  } else if (state.cat) {
    // 任意层级：sub 是一级目录之后的相对路径，面包屑按 / 拆开逐级显示
    const segs = state.sub ? state.sub.split('/') : [];
    title = segs.length ? segs[segs.length - 1] : state.cat;
    crumb = '本地图库 / ' + [state.cat, ...segs].join(' / ');
  }
  if (state.q.trim()) crumb += ' · 搜索「' + state.q.trim() + '」';
  document.getElementById('title').textContent = title;
  document.getElementById('crumb').textContent = crumb;
  document.getElementById('countBadge').textContent = listTotal || current.length;
}

/* ---------- 瀑布流：按容器宽度自适应列数 ---------- */
function calcColumns() {
  const W = galleryEl.clientWidth;
  const target = W >= 1500 ? 230 : (W <= 900 ? 165 : 205);
  const cols = Math.max(1, Math.floor((W + GAP) / (target + GAP)));
  const colW = Math.floor((W - GAP * (cols - 1)) / cols);
  return { cols, colW };
}

function relayout(fromIndex = 0) {
  const { cols, colW } = calcColumns();
  // 只有从头发排、首次布局、或列数变化时才重置列高；否则沿用上次的列高做增量排版。
  // 追加的卡片总在末尾，前面卡片的位置不会变，没必要每页都重算全部。
  if (fromIndex === 0 || !colHeights.length || colHeights.length !== cols) {
    colHeights = new Array(cols).fill(0);
    fromIndex = 0;
  }
  const cards = galleryEl.children;
  for (let i = fromIndex; i < cards.length; i++) {
    placeCard(cards[i], colW);
  }
  galleryEl.style.height = Math.max(0, ...colHeights) + 'px';
}

function placeCard(card, colW) {
  const idx = Number(card.dataset.index || 0);
  const it = current[idx];
  if (!it) return;
  card.style.width = colW + 'px';
  layoutCard(card, colW, it);
}

// 按原始宽高比把缩略图缩到列宽：高度 = 列宽 × (原高 / 原宽)。
// 索引里还没算好宽高时先用 3:4 兜底，图片 load 完再由 healAspect() 按真实比例纠正。
function thumbH(colW, it) {
  const w = Number(it.w) || 0;
  const h = Number(it.h) || 0;
  return w > 0 && h > 0 ? Math.round(colW * (h / w)) : Math.round(colW * 0.75);
}

function layoutCard(card, colW, it) {
  const imgH = thumbH(colW, it);
  const thumb = card.querySelector('.thumb');
  if (thumb) thumb.style.height = imgH + 'px';

  // 找最矮列
  let min = 0;
  for (let i = 1; i < colHeights.length; i++) if (colHeights[i] < colHeights[min]) min = i;
  card.style.transform = `translate(${min * (colW + GAP)}px, ${colHeights[min]}px)`;
  colHeights[min] += imgH + META_H + GAP;
  return imgH;
}

/* 比例自愈：索引里 w/h 还没补上时先按 3:4 占位，图片解码完再拿真实宽高纠正。
   逐张改布局会让滚动中的卡片乱跳，所以攒起来在停手后合并成一次重排。 */
function healAspect(img) {
  const card = img.closest('.card');
  if (!card) return;
  const it = current[Number(card.dataset.index)];
  if (!it || (Number(it.w) > 0 && Number(it.h) > 0)) return;
  const w = img.naturalWidth || 0;
  const h = img.naturalHeight || 0;
  if (!w || !h) return;
  it.w = w;
  it.h = h;
  if (!healTimer) healTimer = setTimeout(applyHeal, scrolling ? 180 : 60);
}

function applyHeal() {
  healTimer = null;
  if (scrolling) { healTimer = setTimeout(applyHeal, 180); return; }
  // 重排会让卡片整体位移：先记一张锚点卡片当前在视口里的位置，重排后把滚动量补回去，
  // 否则用户会看到画面突然「跳一下」。
  let anchor = null, anchorTop = 0;
  for (const c of galleryEl.children) {
    const r = c.getBoundingClientRect();
    if (r.bottom > 0) { anchor = c; anchorTop = r.top; break; }
  }
  relayout(0);
  if (anchor) {
    const delta = anchor.getBoundingClientRect().top - anchorTop;
    if (Math.abs(delta) >= 1) contentEl.scrollTop += delta;
  }
}

/* 卡片按钮的图标：按钮上不再写字，含义全靠图标 + title 悬浮提示。
   统一用 24 网格的线性图标，缩到 15px 还能看清笔画的粗细关系。 */
const CARD_ICON = {
  heart: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 1 0-7.8 7.8l1 1.1 7.8 7.7 7.8-7.7 1-1.1a5.5 5.5 0 0 0 0-7.8z"/></svg>',
  copy: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2.2"/><path d="M5 15H4.2A2.2 2.2 0 0 1 2 12.8V4.2A2.2 2.2 0 0 1 4.2 2h8.6A2.2 2.2 0 0 1 15 4.2V5"/></svg>',
  mask: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M17 3.5a2.6 2.6 0 0 1 3.7 3.7L8.2 19.7 3 21l1.3-5.2L16.8 3.9z"/><path d="M14.3 6.2l3.5 3.5"/></svg>',
  trash: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3.5 6h17"/><path d="M8.5 6V4.4a1.9 1.9 0 0 1 1.9-1.9h3.2a1.9 1.9 0 0 1 1.9 1.9V6"/><path d="M18.4 6l-.9 13.2a2 2 0 0 1-2 1.8H8.5a2 2 0 0 1-2-1.8L5.6 6"/><path d="M10.3 10.8v6.2"/><path d="M13.7 10.8v6.2"/></svg>',
};

function renderGallery(reset) {
  if (reset) {
    current = visibleImages();
    shown = 0;
    galleryEl.innerHTML = '';
    galleryEl.style.height = '0px';
    contentEl.scrollTop = 0;
    // 旧卡片连同它们的 <img> 一起被丢弃，在途计数必须归零；
    // 否则遗留的 inflight 会把并发窗口一直占满，后面新卡片的图永远排不上队。
    inflight = 0;
    pendingImgs.clear();
    updateHead();
  }
  emptyEl.hidden = current.length > 0;
  if (shown >= current.length) return;

  const { colW } = calcColumns();
  const startShown = shown;
  const slice = current.slice(shown, shown + PAGE);
  const frag = document.createDocumentFragment();
  for (const it of slice) {
    const card = document.createElement('article');
    card.className = 'card';
    card.dataset.index = String(shown);
    // 遮罩按钮对所有卡片开放：涂抹/围选后合成的新图直接进剪贴板
    const maskBtn = `<button class="card-btn maskbtn" data-mask="${it.id}" title="遮罩：涂抹或围出选区，用纯色盖住" aria-label="遮罩">${CARD_ICON.mask}</button>`;
    card.innerHTML = `
      <div class="thumb">
        <img data-src="${it.thumb}" data-origin="${it.origin}" data-origin-name="${esc(it.name)}" alt="${esc(it.name)}">
        <div class="thumb-fail">加载失败<br><span>点这里重试</span></div>
        <div class="card-actions">
          <button class="card-btn fav ${it.favorite ? 'faved' : ''}" data-fav="${it.id}" title="${it.favorite ? '取消收藏' : '收藏到珍藏馆'}" aria-label="收藏">${CARD_ICON.heart}</button>
          <button class="card-btn copy" data-copy="${it.id}" title="复制图片文件到剪贴板（Finder 里可直接粘贴）" aria-label="复制">${CARD_ICON.copy}</button>
          ${maskBtn}
          <button class="card-btn del" data-del="${it.id}" title="点击即刻删除（不进回收站，不可恢复）" aria-label="删除">${CARD_ICON.trash}</button>
        </div>
      </div>
      <div class="meta">
        <div class="meta-name" title="${esc(it.name)}">${esc(it.name)}</div>
        <div class="meta-sub">${it.sub ? esc(it.cat) + ' / ' + esc(it.sub) : esc(it.cat)} · ${fmtSize(it.size)}</div>
      </div>`;
    frag.appendChild(card);
    shown++;
  }
  galleryEl.appendChild(frag);

  // 初始化列高（若首次）并重排卡片；追加模式只排新增部分
  if (!colHeights.length) colHeights = new Array(calcColumns().cols).fill(0);
  relayout(reset ? 0 : startShown);

  galleryEl.querySelectorAll('img[data-src]').forEach(img => {
    if (io) io.observe(img); else loadImage(img);
  });
}

/* 收藏交互：只改当前 item，不重绘整条瀑布流 */
function setFavButton(btn, fav) {
  // 按钮里只剩图标了，状态靠 class 切换（实心爱心 + 橙色底），文字不再写进按钮
  btn.classList.toggle('faved', !!fav);
  btn.title = fav ? '取消收藏' : '收藏到珍藏馆';
  btn.setAttribute('aria-label', btn.title);
}

function removeGalleryItem(idx) {
  if (idx < 0 || idx >= current.length) return;
  data.images.splice(idx, 1);
  current = data.images;
  const card = galleryEl.querySelector(`.card[data-index="${idx}"]`);
  if (card) card.remove();
  // 后续卡片只更新索引，不重新请求、不替换内容
  Array.from(galleryEl.children).forEach((c, i) => { c.dataset.index = String(i); });
  if (shown > 0) shown--;
  listTotal = Math.max(0, listTotal - 1);
  emptyEl.hidden = current.length > 0;
  relayout();          // 仅重排位置，避免留下空洞
  updateHead();
}

async function refreshNavCountsOnly() {
  try {
    await loadTree();  // loadTree 只更新分类树/总数和左侧导航，不触碰瀑布流数据
  } catch (_) {
    // 收藏已成功；统计刷新失败不影响当前交互结果
  }
}

function loadImage(img) {
  if (!img.dataset.src) return;
  inflight++;
  img.dataset.full = img.dataset.src;   // 留底：飞过视口时可以中止并重新排队
  img.dataset.try = '0';                // 失败计数：0 缩略图 → 1 缩略图重试 → 2 原图
  img.dataset.loading = '1';
  img.src = img.dataset.src;
  delete img.dataset.src;
  bindSettle(img);
}

function bindSettle(img) {
  img.addEventListener('load', () => settleImage(img, true), { once: true });
  img.addEventListener('error', () => settleImage(img, false), { once: true });
}

/* 加载失败的三级降级：缩略图 → 缩略图（穿透缓存重试）→ 原图 → 占位卡片。
   失败常见于缩略图生成进程被杀、传输被中途掐断、原文件被外部改名；
   只要重试或原图能出，就不该让用户看到一块空白。 */
function settleImage(img, ok) {
  if (!img.dataset.loading) return;     // load/error 只结算一次
  if (!ok) {
    const tries = Number(img.dataset.try || 0);
    const full = img.dataset.full || '';
    const origin = img.dataset.origin || '';
    const next = tries === 0
      ? (full ? full + (full.includes('?') ? '&' : '?') + 'r=1' : '')
      : (tries === 1 ? origin : '');
    if (next) {
      img.dataset.try = String(tries + 1);
      img.src = next;
      bindSettle(img);
      return;                           // 还在重试链路里，不结算、不释放并发窗口
    }
    delete img.dataset.loading;
    inflight = Math.max(0, inflight - 1);
    img.classList.add('loaded');
    img.classList.add('failed');
    img.alt = '图片加载失败';
    if (img.parentElement) {
      img.parentElement.classList.add('ready', 'failed');
      img.parentElement.dataset.full = full;
    }
    if (!scrolling) scheduleRefill();
    return;
  }
  delete img.dataset.loading;
  inflight = Math.max(0, inflight - 1);
  img.classList.add('loaded');
  img.classList.remove('failed');
  if (img.parentElement) {
    img.parentElement.classList.add('ready');
    img.parentElement.classList.remove('failed');
  }
  healAspect(img);                      // 索引没给宽高时，用解码后的真实尺寸纠正卡片比例
  if (!scrolling) scheduleRefill();     // 让出窗口，补下一张
}

// 停下来 120ms 后才补图。注意不能只看「120ms 没有 scroll 事件」：
// 主线程被 relayout/追加卡片卡住时，滚动事件会断档 100~300ms，而实际还在飞快滑动，
// 这时候误判成停止去提交当前屏，就变成了「中途的废请求」抢当前屏的连接。
// 所以除了计时，还要确认位置真的没再变；变了就重新计时。
function armIdle() {
  clearTimeout(scrollIdleTimer);
  const yAtArm = contentEl.scrollTop;
  scrollIdleTimer = setTimeout(() => {
    if (contentEl.scrollTop !== yAtArm) { armIdle(); return; }
    scrolling = false;
    scrollFast = false;
    vSamples.length = 0;
    abortFar();                         // 先撤掉飞过去的请求，把连接让给当前屏
    fillVisible(Infinity, Infinity);    // 停下这一刻：屏幕内的无视窗口，全部提交
    scrollIdleTimer = null;
    ringTimer = setTimeout(() => fillRing(900), 90);
  }, 120);
}

// 滚动中持续补「当前屏」；停下来之后先把屏幕内的一次性给全，再慢慢补上下余量
contentEl.addEventListener('scroll', () => {
  scrolling = true;
  scrollFast = scrollVelocity() > FAST_PX_PER_MS;
  clearTimeout(ringTimer);
  if (!scrollTickTimer) {
    scrollTickTimer = setTimeout(() => {
      scrollTickTimer = null;
      if (!scrolling) return;
      // 甩动途中一张都不发：这个速度下（>2500px/s）图根本来不及显示就已经划走了，
      // 发了只是把 6 条连接和服务器 CPU 占满，反而让停下来那一刻排到队尾。
      // 慢滚（读图状态）则把窗口全开，边滚边出图。
      if (scrollFast) return;
      fillVisible(Infinity, MAX_INFLIGHT);
    }, 80);
  }
  armIdle();
}, { passive: true });

// 触底加载：本地有缓冲就直接渲染，没缓冲才等网络。用 rAF 节流避免滚动事件风暴。
let nearBottomQueued = false;
contentEl.addEventListener('scroll', () => {
  if (state.view !== 'gallery' || nearBottomQueued) return;
  if (contentEl.scrollTop + contentEl.clientHeight <= contentEl.scrollHeight - 900) return;
  nearBottomQueued = true;
  requestAnimationFrame(() => { nearBottomQueued = false; loadMore(); });
}, { passive: true });

window.addEventListener('resize', () => {
  clearTimeout(layoutTimer);
  layoutTimer = setTimeout(() => { if (state.view === 'gallery') relayout(); }, 120);
});

/* ---------- 原图弹窗 ---------- */
const lightbox = document.getElementById('lightbox');
const lightboxImg = document.getElementById('lightboxImg');
const lightboxName = document.getElementById('lightboxName');

function openLightbox(src, name) {
  lightboxImg.src = src;
  lightboxImg.alt = name;
  lightboxName.textContent = name;
  lightbox.hidden = false;
  document.body.style.overflow = 'hidden';
}
function closeLightbox() {
  lightbox.hidden = true;
  lightboxImg.src = '';
  document.body.style.overflow = '';
}

galleryEl.addEventListener('click', (e) => {
  // 加载失败的占位图：点一下重新走一遍降级链路（带时间戳穿透缓存）
  const failed = e.target.closest('.thumb.failed');
  if (failed && !e.target.closest('.card-actions')) {
    const img = failed.querySelector('img');
    if (!img) return;
    failed.classList.remove('failed');
    img.classList.remove('failed');
    img.dataset.try = '0';
    img.dataset.loading = '1';
    inflight++;
    const full = img.dataset.full || '';
    img.src = full + (full.includes('?') ? '&' : '?') + 'r=' + Date.now();
    bindSettle(img);
    return;
  }
  const btn = e.target.closest('[data-origin]');
  if (!btn) return;
  e.preventDefault();
  openLightbox(btn.dataset.origin, btn.dataset.originName);
});
document.getElementById('lightboxClose').addEventListener('click', closeLightbox);
lightbox.addEventListener('click', (e) => {
  // 点图片本身不关闭，点空白背景关闭
  if (e.target === lightbox || e.target.id === 'lightboxStage') closeLightbox();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !lightbox.hidden) closeLightbox();
});

/* ---------- 卡片收藏：toggle 收藏/取消收藏（仅打标记，不移动文件） ---------- */
galleryEl.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-fav]');
  if (!btn) return;
  e.preventDefault();
  if (btn.disabled) return;
  btn.disabled = true;
  try {
    const r = await fetch('/api/favorite', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: btn.dataset.fav }),
    });
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || '操作失败');
    const nowFav = !!j.favorite;
    const card = btn.closest('.card');
    const idx = Number(card && card.dataset.index);
    const it = current[idx];

    if (state.cat === '珍藏馆') {
      // 珍藏馆是收藏标记视图：取消收藏只移除当前 item，其他 item 保持原数据和顺序
      if (!nowFav && Number.isInteger(idx) && idx >= 0) {
        removeGalleryItem(idx);
      } else if (it) {
        it.favorite = nowFav;
        setFavButton(btn, nowFav);
      }
    } else {
      // 普通视图：只更新当前卡片按钮状态，其他卡片完全不动
      if (it) it.favorite = nowFav;
      setFavButton(btn, nowFav);
    }

    if (nowFav) toast(`已收藏到 珍藏馆 / ${j.cat} / ${j.sub}`);
    else toast(`已取消收藏：${j.cat} / ${j.sub}`);

    // 只刷新左侧统计，不重新加载瀑布流
    await refreshNavCountsOnly();
  } catch (err) {
    toast('操作失败：' + err.message, true);
  } finally {
    if (btn.isConnected) btn.disabled = false;
  }
});

/* ---------- 卡片复制：把文件引用写进系统剪贴板 ---------- */
galleryEl.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-copy]');
  if (!btn) return;
  e.preventDefault();
  if (btn.disabled) return;
  const id = btn.dataset.copy;
  btn.disabled = true;
  btn.classList.add('busy');
  try {
    const r = await fetch('/api/copy_image', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id }),
    });
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || '复制失败');
    btn.classList.remove('busy');
    btn.classList.add('ok');
    toast('已复制到剪贴板，Finder 里可直接粘贴');
    setTimeout(() => { btn.classList.remove('ok'); btn.disabled = false; }, 1200);
  } catch (err) {
    btn.classList.remove('busy');
    btn.disabled = false;
    toast('复制失败：' + err.message, true);
  }
});

/* ---------- 卡片遮罩：打开涂抹弹窗（目前只在测试分类出现） ---------- */
galleryEl.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-mask]');
  if (!btn) return;
  e.preventDefault();
  if (btn.disabled) return;
  const card = btn.closest('.card');
  const it = card ? current[Number(card.dataset.index)] : null;
  if (!it) return;
  if (typeof window.openMaskEditor !== 'function') {
    toast('遮罩模块没有加载成功，刷新页面试试', true);
    return;
  }
  window.openMaskEditor(it);
});

/* ---------- 卡片删除：点一下直接删，不弹确认 ---------- */
galleryEl.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-del]');
  if (!btn) return;
  e.preventDefault();
  if (btn.disabled) return;        // 连点时只有第一次生效
  const card = btn.closest('.card');
  const id = btn.dataset.del;
  const it = card ? current[Number(card.dataset.index)] : null;
  const short = it ? (it.name.length > 22 ? it.name.slice(0, 22) + '…' : it.name) : '图片';

  btn.disabled = true;
  try {
    const r = await fetch('/api/delete_images', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: [id] }),
    });
    const j = await r.json();
    if (!j.deleted) throw new Error((j.errors && j.errors[0]) || j.error || '删除失败');

    // 按 id 重新定位，而不是用点击那一刻的索引：连着删两张时，前一张删完会重排索引，
    // 后一张记下的 idx 就指向别的卡片了（表现为「删了 A 却消失了 B」）。
    const idx = current.findIndex(x => x.id === id);
    if (idx >= 0) removeGalleryItem(idx);
    // 自己的删除会让索引 rev 变化，接下来 6 秒内别让 rev 轮询再整流重载瀑布流
    localEditRevUntil = Date.now() + 6000;
    // 没有确认框了，提示里带上文件名，让用户清楚刚删掉的是哪张
    toast(`已删除「${short}」${j.freed ? '，释放 ' + fmtSize(j.freed) : ''}${j.favorites ? '（含珍藏馆记录）' : ''}`);
    // 珍藏馆/左侧计数都变了，只刷新导航不动瀑布流
    await refreshNavCountsOnly();
    if (j.errors && j.errors.length) toast('部分未完成：' + j.errors[0], true);
  } catch (err) {
    toast('删除失败：' + err.message, true);
    if (btn.isConnected) btn.disabled = false;
  }
});

/* ---------- 上传面板 ---------- */
function fillUploadForm() {
  const catSel = document.getElementById('upCat');
  // 「珍藏馆」是收藏标记的虚拟视图、「上传图片」是入口本身，两者都没有对应的磁盘目录。
  // 如果让它们出现在这里，选中后只会被后端以「请选择有效的一级分类」拒绝，属于无效选项。
  const cats = (data.categories || []).filter(
    c => c.kind !== 'upload' && c.kind !== 'favorite'
  );
  const prev = catSel.value;
  catSel.innerHTML = cats.length
    ? cats.map(c => `<option value="${esc(c.name)}">${esc(c.name)}</option>`).join('')
    : '<option value="">（暂无可用分类，请先在分类设置里新建）</option>';
  if (prev && cats.some(c => c.name === prev)) catSel.value = prev;
  updateSubList();
}
function updateSubList() {
  const cat = document.getElementById('upCat').value;
  const c = (data.categories || []).find(x => x.name === cat);
  document.getElementById('subList').innerHTML = (c ? c.subs : [])
    .map(s => `<option value="${esc(s.name)}">`).join('');
}
document.getElementById('upCat').addEventListener('change', updateSubList);

const dropzone = document.getElementById('dropzone');
const filesInput = document.getElementById('upFiles');
let selectedFiles = []; // 累积式多选：可多次选择/拖放追加
// 上传策略：单文件一个请求，body 直接是 File（二进制），并发若干路。
// 之前是「base64 塞进 JSON、每批 10 张串行」，实测 26.5MB 数据里 base64 编解码 + JSON
// 序列化/解析吃掉约 90% 的 CPU（写盘只占 10%），所以那样即使并发也没有收益。
// 走二进制后浏览器直接读盘传输，数据量还少 33%。
// 实测（60 张真实素材 / 175MB，localhost 写入 APFS 盘）：
//   并发 1 → 106 MB/s，并发 2 → 133 MB/s，并发 3 → 55 MB/s，并发 6 → 54 MB/s
// 超过 2 路后文件系统元数据与 GIL 争抢会反噬，吞吐直接腰斩，所以这里只开 2 路。
// 真正的提速来自「二进制直传」：旧方案 base64+JSON 串行只有 34.5 MB/s。
const UPLOAD_CONCURRENCY = 2;

async function uploadOne(file, cat, sub, prompt) {
  const qs = new URLSearchParams({ cat, sub: sub || '', name: file.name });
  const headers = { 'Content-Type': 'application/octet-stream' };
  if (prompt) {
    // header 不能带非 ASCII，提示词用 base64 传
    headers['X-Upload-Prompt'] = btoa(unescape(encodeURIComponent(prompt)));
  }
  const r = await fetch('/api/upload_raw?' + qs.toString(), {
    method: 'POST', headers, body: file,
  });
  const j = await r.json();
  if (!j.ok) throw new Error(j.error || '上传失败');
  return j;
}

function addFiles(fileList) {
  const incoming = Array.from(fileList || []);
  let added = 0;
  for (const f of incoming) {
    // 去重：同名 + 同大小 + 同修改时间视为同一张
    const key = `${f.name}|${f.size}|${f.lastModified}`;
    if (selectedFiles.some(x => `${x.name}|${x.size}|${x.lastModified}` === key)) continue;
    selectedFiles.push(f);
    added++;
  }
  filesInput.value = ''; // 允许再次选择同一文件
  renderSelected();
  if (added && added < incoming.length) toast(`已追加 ${added} 张，跳过 ${incoming.length - added} 张重复`);
}
function renderSelected() {
  const files = selectedFiles;
  document.getElementById('fileNames').textContent = files.length
    ? `已选 ${files.length} 张：${files.slice(0, 6).map(f => f.name).join('、')}${files.length > 6 ? ' …' : ''}`
    : '';
  const grid = document.getElementById('previewGrid');
  grid.innerHTML = '';
  grid.hidden = !files.length;
  files.forEach((file, index) => {
    const item = document.createElement('div');
    item.className = 'preview-item';
    const img = document.createElement('img');
    const label = document.createElement('span');
    label.textContent = `${index + 1}. ${file.name}`;
    label.title = file.name;
    const rm = document.createElement('button');
    rm.className = 'preview-remove';
    rm.type = 'button';
    rm.textContent = '×';
    rm.title = '移除这张';
    rm.addEventListener('click', (e) => {
      e.preventDefault(); e.stopPropagation();
      selectedFiles.splice(index, 1);
      renderSelected();
    });
    item.appendChild(img);
    item.appendChild(label);
    item.appendChild(rm);
    grid.appendChild(item);
    const reader = new FileReader();
    reader.onload = () => { img.src = String(reader.result); };
    reader.readAsDataURL(file);
  });
}

dropzone.addEventListener('dragover', (e) => { e.preventDefault(); dropzone.classList.add('dragover'); });
dropzone.addEventListener('dragleave', () => dropzone.classList.remove('dragover'));
dropzone.addEventListener('drop', (e) => {
  e.preventDefault(); dropzone.classList.remove('dragover');
  addFiles(e.dataTransfer.files);
});
filesInput.addEventListener('change', () => addFiles(filesInput.files));

document.getElementById('btnUpload').addEventListener('click', async () => {
  const cat = document.getElementById('upCat').value;
  const sub = document.getElementById('upSub').value.trim();
  const prompt = document.getElementById('upPrompt').value.trim();
  const files = selectedFiles;
  const msg = document.getElementById('uploadMsg');
  const btn = document.getElementById('btnUpload');
  msg.textContent = ''; msg.classList.remove('error');
  if (!cat) { msg.textContent = '请选择一级分类'; msg.classList.add('error'); return; }
  // 「珍藏馆」「上传图片」没有磁盘目录，属于虚拟视图，直接拦在前端，避免走一趟必失败的上传
  const catInfo = (data.categories || []).find(c => c.name === cat);
  if (!catInfo || catInfo.kind !== 'normal') {
    msg.textContent = `「${cat}」是虚拟视图，不支持上传；请选择一个真实的一级分类`;
    msg.classList.add('error');
    return;
  }
  // 二级分类可留空；后端会保存到「未分组」，输入新名称则自动新增二级分类
  if (!files.length) { msg.textContent = '请选择至少一张图片'; msg.classList.add('error'); return; }

  btn.disabled = true;
  let uploaded = 0;
  let last = null;
  const failedFiles = [];
  const totalMB = (files.reduce((s, f) => s + f.size, 0) / 1048576).toFixed(1);
  const concurrency = Math.min(UPLOAD_CONCURRENCY, files.length);
  msg.textContent = `开始上传 ${files.length} 张（${totalMB}MB，并发 ${concurrency}）…`;

  let cursor = 0;
  const refreshProgress = () => {
    const fail = failedFiles.length ? `（失败 ${failedFiles.length}）` : '';
    msg.textContent = `保存中… ${uploaded}/${files.length} 张${fail}`;
  };
  // 并发池：每个 worker 领一张传一张，直到排空
  const worker = async () => {
    for (;;) {
      const idx = cursor++;
      if (idx >= files.length) return;
      const file = files[idx];
      try {
        const j = await uploadOne(file, cat, sub, prompt);
        last = j;
        uploaded++;
      } catch (e) {
        failedFiles.push(file);
        console.warn('上传失败', file.name, e);
      }
      refreshProgress();
    }
  };

  try {
    await Promise.all(Array.from({ length: concurrency }, worker));

    if (uploaded > 0) {
      // 并发下「最后一张」不等于「最后完成的一张」，索引刷新单独调一次
      try {
        await fetch('/api/refresh', { method: 'POST' });
      } catch (_) {}
    }

    if (failedFiles.length) {
      selectedFiles = failedFiles;
      filesInput.value = '';
      renderSelected();
      msg.textContent = `已保存 ${uploaded} 张，还有 ${failedFiles.length} 张失败，已保留在下方可重试`;
      msg.classList.add('error');
    } else {
      selectedFiles = [];
      filesInput.value = ''; renderSelected();
      document.getElementById('upPrompt').value = '';
      const savedCat = (last && last.cat) || cat;
      const savedSub = (last && last.sub) || sub || '未分组';
      msg.textContent = `已保存 ${uploaded} 张到 ${savedCat} / ${savedSub}${last && last.newSub ? '（已新增二级分类）' : ''}`;
    }
    await load();
  } catch (e) {
    msg.textContent = '上传失败：' + e.message;
    msg.classList.add('error');
  } finally {
    btn.disabled = false;
  }
});

/* ---------- 通用交互 ---------- */
let searchTimer = null;
searchEl.addEventListener('input', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.q = searchEl.value;
    // 搜索始终在「全部图片」范围内进行，不受当前一级/二级/三级分类限制
    if (state.q.trim()) {
      state.cat = ''; state.sub = ''; state.third = '';
    }
    switchView('gallery');
    renderNav();
    loadImages(true);
  }, 160);
});
document.getElementById('sort').addEventListener('change', (e) => {
  state.sort = e.target.value;
  loadImages(true);
});
/* 卡片悬停强度：三档，默认「强浮起」，选择记在 localStorage */
const HOVER_KEY = 'gallery.cardHover';
const hoverSel = document.getElementById('cardHover');
function applyCardHover(lv) {
  document.body.dataset.cardhover = lv || 'c';
  if (hoverSel) hoverSel.value = document.body.dataset.cardhover;
}
applyCardHover(localStorage.getItem(HOVER_KEY) || 'c');
if (hoverSel) {
  hoverSel.addEventListener('change', () => {
    localStorage.setItem(HOVER_KEY, hoverSel.value);
    applyCardHover(hoverSel.value);
  });
}
document.getElementById('btnRefresh').addEventListener('click', async () => {
  await load();                 // 分类树 + 当前分类的图片都重新取一遍
  lastTreeCheck = Date.now();
  toast('已重新加载分类与图片');
});
document.getElementById('btnUploadNav').addEventListener('click', () => switchView('upload'));
/* 切换根目录：优先弹 macOS 原生「选择文件夹」面板；
   原生不可用（非 macOS / osascript 报错）时退回手填路径的弹窗，不至于没路可走。 */
const btnRoot = document.getElementById('btnRoot');
async function applyRoot(dir) {
  const r = await fetch('/api/root', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ root: dir }),
  });
  const j = await r.json();
  if (!j.ok) throw new Error(j.error || '切换失败');
  state.cat = ''; state.sub = ''; state.third = ''; state.q = ''; searchEl.value = '';
  expanded.clear(); expandedSub.clear();
  switchView('gallery');
  await load();
  toast('图片目录已切换');
}
async function manualRoot(reason) {
  const val = await uiDialog({
    title: '输入图片目录',
    desc: (reason ? reason + '\n' : '') + '粘贴一个绝对路径，例如 /Users/me/Pictures。',
    input: data.root || '', okText: '切换',
  });
  if (!val) return;
  try { await applyRoot(val.trim()); }
  catch (e) { toast('切换目录失败：' + e.message, true); }
}
async function changeRoot() {
  if (btnRoot.disabled) return;
  const old = btnRoot.textContent;
  btnRoot.disabled = true;
  btnRoot.textContent = '选择中…';
  try {
    const r = await fetch('/api/pick_dir', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    });
    const j = await r.json();
    if (j.ok && j.path) { await applyRoot(j.path); return; }
    if (j.cancelled) return;                       // 用户点了取消，什么都不做
    await manualRoot(j.error || '没能打开系统选择框');
  } catch (e) {
    await manualRoot('调用系统选择框失败：' + e.message);
  } finally {
    btnRoot.disabled = false;
    btnRoot.textContent = old;
    // 系统面板关掉后焦点可能留在 System Events 上，试着把窗口要回来
    try { window.focus(); } catch (_) {}
  }
}
// 只有「切换」按钮会弹面板。整张卡片不绑点击 —— 卡片占了侧栏顶部一大片，
// 用户点空白/点路径只是想看一眼当前目录，不该被弹一个系统面板打断。
document.getElementById('btnRoot').addEventListener('click', (e) => {
  e.stopPropagation();
  changeRoot();
});

/* ---------- 分类设置弹窗 ---------- */
const catMask = document.getElementById('catMask');
const catLevel1 = document.getElementById('catLevel1');
const catLevel2 = document.getElementById('catLevel2');
const FIXED_CATS = ['上传图片', '珍藏馆'];  // 不可删除/改名，且珍藏馆二级由收藏动态生成
let catCfg = { order: [], catalog: {}, fixed: FIXED_CATS, renames: [], deletes: [] };
let catSelectedL1 = '';
// 当前「操作焦点」：相对选中的一级分类的路径（'' = 一级分类本身）。
// 点某一行就把它设为焦点，底部输入框与「＋」都在它下面新建下一级 —— 层级不设上限。
let catActivePath = '';
// 折叠状态（相对路径的 Set），只影响显示，不改数据
let catCollapsed = new Set();

async function openCatSettings() {
  try {
    const r = await fetch('/api/categories');
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || '读取失败');
    // 「上传图片」是上传入口，不在分类设置里展示；保存时后端会固定放回第一位
    const editableOrder = j.order.filter(x => x !== '上传图片');
    catCfg = {
      order: editableOrder,
      catalog: JSON.parse(JSON.stringify(j.catalog)),
      fixed: j.fixed || FIXED_CATS,
      renames: [],          // 改名指令队列，保存时一次性提交给后端
      deletes: [],          // 删除指令队列（磁盘发现的子目录不在 catalog 里，必须显式告知后端）
      dirs: new Set(j.dirs || []),   // 磁盘上真实存在的目录，用来判断「要不要补建文件夹」
    };
    // 关键：catalog.json 只记得「手工登记过」的分类，而现在的分类是扫描磁盘自动发现的。
    // 不把磁盘上真实的子目录并进来，右列的分类树就是一片空白。
    // 注意这里合并的是任意深度的目录，所以本地新建的 A/B/C 也能在树里直接往下建分类。
    for (const cat of editableOrder) {
      if (FIXED_CATS.includes(cat)) continue;
      const list = catCfg.catalog[cat] || (catCfg.catalog[cat] = []);
      for (const p of diskSubPaths(cat)) if (!list.includes(p)) list.push(p);
      normalizeSubs(cat);
    }
    if (!catCfg.order.includes(catSelectedL1) || FIXED_CATS.includes(catSelectedL1)) {
      catSelectedL1 = catCfg.order.find(x => !FIXED_CATS.includes(x)) || '';
    }
    catActivePath = '';
    catCollapsed = new Set();
    // 服务端每次下发前都会对着磁盘核一遍：本地删掉的文件夹，对应分类已经被摘掉
    const pruned = j.pruned || [];
    setCatMsg(pruned.length
      ? `本地已删除的 ${pruned.length} 个分类已同步移除${pruned.length > 1 ? '（如 ' + pruned[0] + '）' : ''}`
      : '', false);
    catMask.hidden = false;
    renderCatLists();
  } catch (e) {
    alert('读取分类配置失败：' + e.message);
  }
}
function closeCatSettings() { catMask.hidden = true; }
function setCatMsg(msg, isError) {
  const el = document.getElementById('catMsg');
  el.textContent = msg;
  el.classList.toggle('error', !!isError);
}

// 子分类按树显示，层级靠缩进和折叠箭头表达，名字只留最后一段
function catLabel(name, kind) {
  if (kind === 'l2') return esc(subBase(name));
  return esc(name);
}

function catItem(name, kind, idx, total, fixed, selected, count = null, exists = null, opt = {}) {
  const item = document.createElement('div');
  const depth = kind === 'l1' ? 0 : (opt.depth || 0);
  item.className = 'cat-item' + (selected ? ' selected' : '');
  item.dataset.kind = kind;
  item.dataset.name = name;
  // 一级分类可拖动排序；子分类是树，跨父级拖动没有意义，只保留 ↑↓ 在兄弟间调序
  item.draggable = kind === 'l1';
  if (depth) item.style.paddingLeft = (8 + depth * 15) + 'px';
  // 珍藏馆（fixed）允许排序，但不可删除、不可改名
  const tip = fixed ? '不可删除' : '删除';
  // 一级在整列里排序；子分类只在「同一个父级」的兄弟之间排序，边界按兄弟序号算
  const atTop = kind === 'l1' ? idx === 0 : (opt.sibIdx || 0) === 0;
  const atBottom = kind === 'l1' ? idx === total - 1 : (opt.sibIdx || 0) === (opt.sibTotal || 1) - 1;
  const hasKids = !!opt.hasKids;
  const caret = kind === 'l1' ? '' :
    `<span class="cat-caret${hasKids ? '' : ' leaf'}" title="${hasKids ? '折叠/展开' : ''}">${
      hasKids ? (opt.collapsed ? '▸' : '▾') : ''}</span>`;
  // 「＋」= 在这个分类下新建下一级；一级分类的这一列由右侧树承担，不重复给
  const addNext = kind === 'l1' ? '' :
    `<button class="cat-act add" title="在「${esc(name)}」下新建下一级分类">＋</button>`;
  item.innerHTML = `
    ${caret}
    <span class="grip" title="拖动排序">⠿</span>
    <span class="cat-name" title="${esc(name)}">${catLabel(name, kind)}${fixed ? ' <span class="cat-lock">（仅排序）</span>' : ''}${
      exists === false ? '<span class="cat-nodir" title="磁盘上还没有这个文件夹">无目录</span>' : ''}</span>
    ${count === null ? '' : `<span class="cat-count" title="图片数（含下级）">${count}</span>`}
    ${addNext}
    <button class="cat-act top" title="置顶" ${atTop ? 'disabled' : ''}>⇤</button>
    <button class="cat-act up" title="上移" ${atTop ? 'disabled' : ''}>↑</button>
    <button class="cat-act down" title="下移" ${atBottom ? 'disabled' : ''}>↓</button>
    <button class="cat-act ren" title="${fixed ? '系统分类不可重命名' : '重命名'}" ${fixed ? 'disabled' : ''}>✎</button>
    <button class="cat-act del" title="${tip}" ${fixed ? 'disabled' : ''}>×</button>`;
  // 点行 = 选中（一级分类还负责切换右侧树；子分类只是把焦点挪过来）
  item.addEventListener('click', (e) => {
    if (e.target.closest('.cat-act') || e.target.closest('.grip') || e.target.closest('.cat-caret')) return;
    if (kind === 'l1') { catSelectedL1 = name; catActivePath = ''; renderCatLists(); }
    else { catActivePath = name; renderCatLists(); }
  });
  const caretEl = item.querySelector('.cat-caret');
  if (caretEl && hasKids) {
    caretEl.addEventListener('click', (e) => {
      e.stopPropagation();
      if (catCollapsed.has(name)) catCollapsed.delete(name); else catCollapsed.add(name);
      renderCatLists();
    });
  }
  const addEl = item.querySelector('.cat-act.add');
  if (addEl) {
    addEl.addEventListener('click', (e) => {
      e.stopPropagation();
      // 焦点切到这一行，底部输入框提示变成「在 xxx 下新建」，回车即加
      catActivePath = name;
      renderCatLists();
      const inp = document.getElementById('catNewL2');
      if (inp && !inp.disabled) { inp.focus(); inp.select(); }
    });
  }
  item.querySelector('.top').addEventListener('click', (e) => {
    e.stopPropagation();
    if (kind === 'l1') moveItem('l1', idx, 0); else moveSubTop(name);
  });
  item.querySelector('.up').addEventListener('click', (e) => {
    e.stopPropagation();
    if (kind === 'l1') moveItem('l1', idx, idx - 1); else moveSub(name, -1);
  });
  item.querySelector('.down').addEventListener('click', (e) => {
    e.stopPropagation();
    if (kind === 'l1') moveItem('l1', idx, idx + 1); else moveSub(name, 1);
  });
  item.querySelector('.ren').addEventListener('click', (e) => {
    e.stopPropagation();
    startRename(kind, name, item);
  });
  item.querySelector('.del').addEventListener('click', (e) => {
    e.stopPropagation();
    if (kind === 'l1') deleteL1(name); else deleteL2(name);
  });
  if (kind === 'l1') {
    item.addEventListener('dragstart', (e) => { e.dataTransfer.setData('text/plain', kind + ':' + name); item.classList.add('dragging'); });
    item.addEventListener('dragend', () => item.classList.remove('dragging'));
    item.addEventListener('dragover', (e) => { e.preventDefault(); item.classList.add('dragover'); });
    item.addEventListener('dragleave', () => item.classList.remove('dragover'));
    item.addEventListener('drop', (e) => {
      e.preventDefault(); item.classList.remove('dragover');
      const data = e.dataTransfer.getData('text/plain');
      if (!data.startsWith(kind + ':')) return;
      moveItem(kind, catCfg.order.indexOf(data.slice(kind.length + 1)), idx);
    });
  }
  return item;
}
function currentSubs() { return catCfg.catalog[catSelectedL1] || []; }

/* ---------- 子分类树：底层仍然是一串「一级之后的相对路径」 ----------
   A、A/B、A/B/C 这种扁平路径存 catalog.json（后端也是这么认的），
   界面上按父子关系画成树，层级不设上限。 */
function subParent(p) { const i = p.lastIndexOf('/'); return i < 0 ? '' : p.slice(0, i); }
function subBase(p) { const i = p.lastIndexOf('/'); return i < 0 ? p : p.slice(i + 1); }

function buildSubTree(paths) {
  const root = { path: '', name: '', depth: 0, children: [], index: new Map() };
  const ensure = (p) => {
    if (!p) return root;
    const hit = root.index.get(p);
    if (hit) return hit;
    const par = ensure(subParent(p));
    const node = { path: p, name: subBase(p), depth: par.depth + 1, children: [], parent: par };
    root.index.set(p, node);
    par.children.push(node);
    return node;
  };
  for (const p of paths) if (p) ensure(p);
  return root;
}
function flattenSubTree(root) {
  const out = [];
  const walk = (n) => { for (const c of n.children) { out.push(c.path); walk(c); } };
  walk(root);
  return out;
}
// 规范成「深度优先」顺序，并补出中间层（只写了 A/B/C 时把 A、A/B 也登记上），
// 这样「无目录」判断、计数、删除前缀匹配全部可靠。
function normalizeSubs(cat) {
  const list = catCfg.catalog[cat];
  if (!Array.isArray(list)) return [];
  const flat = flattenSubTree(buildSubTree(list));
  catCfg.catalog[cat] = flat;
  return flat;
}

// 磁盘上真实存在的子目录（任意深度），返回「一级之后的相对路径」。
// 数据源是 dir_state（扫描器写过的每个目录），比分类树更准：
// 树里还混着 catalog.json 里只有名字、磁盘上没有目录的项。
function diskSubPaths(cat) {
  const pre = cat + '/';
  return [...(catCfg.dirs || [])]
    .filter(d => d.startsWith(pre))
    .map(d => d.slice(pre.length));
}

// 某个分类在磁盘上有没有对应文件夹
function hasDir(cat, sub) {
  if (!catCfg.dirs) return true;              // 还没拿到清单就别误报
  return catCfg.dirs.has(sub ? cat + '/' + sub : cat);
}
function categoryCount(name) {
  const c = (data.categories || []).find(x => x.name === name);
  return c ? c.count : 0;
}
function subCategoryCount(cat, sub) {
  const c = (data.categories || []).find(x => x.name === cat);
  const node = c && findNode(c.subs, sub);
  return node ? node.count : 0;
}
function moveItem(kind, from, to) {
  const arr = kind === 'l1' ? catCfg.order : currentSubs();
  if (!arr || from < 0 || to < 0 || to >= arr.length || from === to) return;
  const [x] = arr.splice(from, 1);
  arr.splice(to, 0, x);
  renderCatLists();
}

// 子分类排序：只在「同一个父级」的兄弟之间换位置，整块（含子树）一起移动。
// 索引 idx 是渲染顺序里的位置，跨父级拖/点没有意义，这里统一换算成兄弟序号。
function moveSub(path, delta) {
  const cat = catSelectedL1;
  const root = buildSubTree(normalizeSubs(cat));
  const node = root.index.get(path);
  if (!node || !node.parent) return;
  const sibs = node.parent.children;
  const i = sibs.indexOf(node);
  const j = i + delta;
  if (j < 0 || j >= sibs.length) return;
  sibs.splice(i, 1);
  sibs.splice(j, 0, node);
  catCfg.catalog[cat] = flattenSubTree(root);
  renderCatLists();
}

// 置顶：挪到同级兄弟的最前面（整棵子树跟着走）
function moveSubTop(path) {
  const cat = catSelectedL1;
  const root = buildSubTree(normalizeSubs(cat));
  const node = root.index.get(path);
  if (!node || !node.parent) return;
  const sibs = node.parent.children;
  const i = sibs.indexOf(node);
  if (i <= 0) return;
  sibs.splice(i, 1);
  sibs.unshift(node);
  catCfg.catalog[cat] = flattenSubTree(root);
  renderCatLists();
}
async function deleteL1(name) {
  if (FIXED_CATS.includes(name)) return;
  const count = categoryCount(name);
  const ok = await uiDialog({
    title: '删除一级分类',
    desc: `images/${name}/ 及其中 ${count} 张图片会被永久删除。\n` +
          '点击「保存设置」后生效，同时清理索引和收藏标记。此操作不可恢复。',
    okText: '标记删除', danger: true,
  });
  if (!ok) return;
  catCfg.order = catCfg.order.filter(x => x !== name);
  delete catCfg.catalog[name];
  catCfg.deletes.push({ kind: 'l1', cat: name });
  if (catSelectedL1 === name) catSelectedL1 = catCfg.order.find(x => !FIXED_CATS.includes(x)) || '';
  setCatMsg(`已标记删除「${name}」（${count} 张图片），点击保存后永久删除`, true);
  renderCatLists();
}
async function deleteL2(name) {
  const cat = catSelectedL1;
  const count = subCategoryCount(cat, name);
  const kids = currentSubs().filter(x => x.startsWith(name + '/')).length;
  const ok = await uiDialog({
    title: '删除分类',
    desc: `images/${cat}/${name}/` + (kids ? ` 及其下 ${kids} 个子分类` : '') +
          ` 和其中 ${count} 张图片会被永久删除。\n` +
          '点击「保存设置」后生效，同时清理索引和收藏标记。此操作不可恢复。',
    okText: '标记删除', danger: true,
  });
  if (!ok) return;
  // 父目录一删，它下面的整棵子树跟着没，名单里必须同步剔除，否则留一堆幽灵路径
  catCfg.catalog[cat] = currentSubs().filter(x => x !== name && !x.startsWith(name + '/'));
  catCfg.deletes.push({ kind: 'l2', cat, sub: name });
  if (catActivePath === name || catActivePath.startsWith(name + '/')) catActivePath = subParent(name);
  setCatMsg(`已标记删除「${cat} / ${name}」${kids ? `（含 ${kids} 个子分类）` : ''}（${count} 张图片），点击保存后永久删除`, true);
  renderCatLists();
}
/* 就地改名：把 .cat-name 换成输入框，回车/失焦提交，Esc 取消。
   只改内存里的 catCfg 并记一条 renames 指令，真正改目录和数据库在「保存」时统一做。 */
function startRename(kind, name, item) {
  if (kind === 'l1' && FIXED_CATS.includes(name)) return;
  const span = item.querySelector('.cat-name');
  if (!span || item.querySelector('.rename-input')) return;

  const input = document.createElement('input');
  input.className = 'rename-input';
  input.value = name;
  input.maxLength = 120;
  input.spellcheck = false;
  span.replaceWith(input);
  item.draggable = false;   // 输入时禁止拖动，否则选中文字会触发 dragstart
  input.focus();
  input.select();

  let done = false;
  const finish = (commit) => {
    if (done) return;
    done = true;
    const val = input.value.trim();
    item.draggable = true;
    if (commit && val && val !== name) {
      const err = applyRename(kind, name, val);
      if (err) { setCatMsg(err, true); renderCatLists(); return; }
    }
    renderCatLists();
  };
  input.addEventListener('keydown', (e) => {
    e.stopPropagation();
    if (e.key === 'Enter') { e.preventDefault(); finish(true); }
    else if (e.key === 'Escape') { e.preventDefault(); finish(false); }
  });
  input.addEventListener('blur', () => finish(true));
  input.addEventListener('click', (e) => e.stopPropagation());
  input.addEventListener('mousedown', (e) => e.stopPropagation());
  input.addEventListener('dragstart', (e) => e.preventDefault());
}

function applyRename(kind, from, to) {
  if (/[\/\\\x00-\x1f]/.test(to)) return '分类名不能包含 / \\ 或控制字符';
  if (to === '.' || to === '..') return '该名称不可用';
  if (to.length > 120) return '分类名过长（最多 120 字）';
  if (FIXED_CATS.includes(to)) return `「${to}」是系统保留名，请换一个`;

  if (kind === 'l1') {
    if (catCfg.order.includes(to)) return `一级分类「${to}」已存在`;
    const i = catCfg.order.indexOf(from);
    if (i < 0) return '源分类不存在，请关闭后重新打开';
    catCfg.order[i] = to;
    catCfg.catalog[to] = catCfg.catalog[from] || [];
    delete catCfg.catalog[from];
    if (catSelectedL1 === from) catSelectedL1 = to;
    catCfg.renames.push({ kind: 'l1', from, to });
  } else {
    const arr = catCfg.catalog[catSelectedL1];
    if (!arr) return '请先选择一个一级分类';
    // 任意层级都只换「最后一段」，父路径保持不变
    const i0 = from.lastIndexOf('/');
    const parent = i0 >= 0 ? from.slice(0, i0 + 1) : '';
    const toPath = parent + to;
    if (arr.includes(toPath)) return `分类「${toPath}」已存在`;
    const i = arr.indexOf(from);
    if (i < 0) return '源分类不存在，请关闭后重新打开';
    // 改父目录要连后代一起改：子项路径前缀跟着换，
    // 否则保存后会出现「磁盘目录已是新名、名单里还留着旧路径」的幽灵项。
    for (let k = 0; k < arr.length; k++) {
      if (arr[k] === from) arr[k] = toPath;
      else if (arr[k].startsWith(from + '/')) arr[k] = toPath + arr[k].slice(from.length);
    }
    // 焦点路径跟着平移，否则改完名再点「＋」会加到一个已不存在的父级下
    if (catActivePath === from) catActivePath = toPath;
    else if (catActivePath.startsWith(from + '/')) catActivePath = toPath + catActivePath.slice(from.length);
    catCfg.renames.push({ kind: 'l2', cat: catSelectedL1, from, to: toPath });
    setCatMsg(`已把「${from}」改为「${toPath}」，点击「保存」后才会真正改名（含磁盘目录与索引）`, false);
    return '';
  }
  setCatMsg(`已把「${from}」改为「${to}」，点击「保存」后才会真正改名（含磁盘目录与索引）`, false);
  return '';
}

function renderCatLists() {
  catLevel1.innerHTML = '';
  catCfg.order.forEach((name, idx) => {
    catLevel1.appendChild(catItem(name, 'l1', idx, catCfg.order.length,
      FIXED_CATS.includes(name), catSelectedL1 === name, categoryCount(name),
      FIXED_CATS.includes(name) ? true : hasDir(name)));
  });
  catLevel2.innerHTML = '';
  const hint = document.getElementById('catL2Hint');
  const l2add = document.getElementById('catNewL2');
  const l2btn = document.getElementById('catAddL2');
  const editable = catSelectedL1 && !FIXED_CATS.includes(catSelectedL1);
  l2add.disabled = !editable;
  l2btn.disabled = !editable;
  // 输入框提示直接写出「在谁下面新建」，避免用户以为只能建二层
  const where = catActivePath ? `${catSelectedL1} / ${catActivePath}` : catSelectedL1;
  l2add.placeholder = editable ? `在「${where}」下新建下一级分类` : '新分类名';
  const addRow = document.querySelector('.cat-col-sub .cat-add-row');
  if (addRow) addRow.hidden = !editable;
  if (hint) hint.textContent = !catSelectedL1 ? '选择左侧一级分类'
    : FIXED_CATS.includes(catSelectedL1) ? '当前：' + catSelectedL1 : `共 ${currentSubs().length} 个子分类`;
  if (!editable) {
    catLevel2.innerHTML = `<div class="cat-empty">${catSelectedL1 ? '该分类由系统动态生成，不可编辑' : '请先在左侧选择一个一级分类'}</div>`;
    return;
  }
  const subs = normalizeSubs(catSelectedL1);
  // 焦点可能因为删除/改名失效，退回一级本身
  if (catActivePath && !subs.includes(catActivePath)) catActivePath = '';
  if (!subs.length) {
    catLevel2.innerHTML = '<div class="cat-empty">该分类下还没有子文件夹，在下方输入名字即可新建下一级</div>';
    return;
  }
  const root = buildSubTree(subs);
  // 渲染顺序 = 深度优先；pos 是该路径在扁平数组里的位置（拖动/排序都按兄弟序号）
  let pos = -1;
  const walk = (node) => {
    node.children.forEach((child, si) => {
      pos += 1;
      const p = child.path;
      const collapsed = catCollapsed.has(p);
      catLevel2.appendChild(catItem(p, 'l2', pos, subs.length, false, p === catActivePath,
        subCategoryCount(catSelectedL1, p), hasDir(catSelectedL1, p),
        {
          depth: child.depth, hasKids: child.children.length > 0, collapsed,
          sibIdx: si, sibTotal: node.children.length,
        }));
      if (!collapsed) walk(child);
    });
  };
  walk(root);
}
function addL1() {
  const inp = document.getElementById('catNewL1');
  const name = inp.value.trim();
  if (!name) return;
  if (catCfg.order.includes(name)) { setCatMsg('该一级分类已存在', true); return; }
  catCfg.order.push(name); // 新增一级分类默认排最后
  catCfg.catalog[name] = [];
  catSelectedL1 = name;
  catActivePath = '';
  inp.value = ''; setCatMsg('', false); renderCatLists();
}
/* 新增子分类：加在「当前焦点」下面，所以任意层级都能继续往下长。
   名字里仍允许写 A/B/C 一次补多层，保存时后端会把整条链的空文件夹都建出来。 */
function addL2() {
  const inp = document.getElementById('catNewL2');
  const cat = catSelectedL1;
  if (!cat || FIXED_CATS.includes(cat)) return;
  const parent = catActivePath || '';
  const raw = inp.value.trim().replace(/^\/+|\/+$/g, '');
  if (!raw) return;
  if (/(^|\/)\.\.?(\/|$)/.test(raw) || /[\\\x00-\x1f]/.test(raw) || raw.includes('//')) {
    setCatMsg('分类名不能包含 \\ 或 .. 之类的非法片段', true); return;
  }
  const full = parent ? parent + '/' + raw : raw;
  let arr = normalizeSubs(cat);
  if (arr.includes(full)) { setCatMsg(`分类「${full}」已存在`, true); return; }
  // 父级可能只是磁盘上扫到的目录、还没进名单：先把整条链登记进来，别把层丢了
  if (parent && !arr.includes(parent)) {
    const segs = parent.split('/');
    for (let i = 1; i <= segs.length; i++) {
      const p = segs.slice(0, i).join('/');
      if (!arr.includes(p)) arr.push(p);
    }
    arr = normalizeSubs(cat);
  }
  // 挂到树上再摊平：新节点排在父级子列表末尾，保证「父 → 子」的深度优先顺序。
  // raw 里写 A/B/C 时按段逐个挂，中间层也要真的登记进名单，否则树里只剩一个 "A/B/C" 叶子。
  const root = buildSubTree(arr);
  let node = parent ? root.index.get(parent) : root;
  if (!node) { setCatMsg('父分类已不存在，请刷新后重试', true); return; }
  const segs = raw.split('/');
  let cur = parent;
  for (const seg of segs) {
    cur = cur ? cur + '/' + seg : seg;
    let child = root.index.get(cur);
    if (!child) {
      child = { path: cur, name: seg, depth: (node.depth || 0) + 1, children: [], parent: node };
      node.children.push(child);
      root.index.set(cur, child);
    }
    node = child;
  }
  catCfg.catalog[cat] = flattenSubTree(root);
  inp.value = '';
  setCatMsg(parent
    ? `已在「${parent}」下新增「${raw}」，保存后会创建对应的空文件夹`
    : `已添加「${raw}」，保存后会创建对应的空文件夹`, false);
  renderCatLists();
}

/* ---------- 抖音同步 ----------
   拆成两个独立动作，互不耦合：

   ① 同步关注列表 —— 只动 SQLite 的 follows 表（清空重建），把当前关注的
      人/主页链接/昵称刷新一遍，保留每个人的解析水位。不下任何图片。
   ② 更新本地图库 —— 从 follows 表读名单，逐个主页解析图文作品并下原图。
      只下比水位新的（第一次是 0 = 全量）。

   这样「名单」和「图片」可以分开重跑：关注变了只点①，想补图只点②。
   两个任务共用服务端的同步状态，同一时间只能跑一个。 */
const dyMask = document.getElementById('dyMask');
const dyNote = document.getElementById('dyNote');
const dyCookieState = document.getElementById('dyCookieState');
const dyCookieBtn = document.getElementById('dyCookieBtn');
const dySyncFollows = document.getElementById('dySyncFollows');
const dySyncGallery = document.getElementById('dySyncGallery');
const dyAutoClassify = document.getElementById('dyAutoClassify');
const dyCloseBtn = document.getElementById('dyClose');
const dyProg = document.getElementById('dyProg');
const dyProgPhase = document.getElementById('dyProgPhase');
const dyProgCount = document.getElementById('dyProgCount');
const dyProgFill = document.getElementById('dyProgFill');
const dyProgCur = document.getElementById('dyProgCur');
const dyStatFollows = document.getElementById('dyStatFollows');
const dyStatWorks = document.getElementById('dyStatWorks');
const dyStatImages = document.getElementById('dyStatImages');
const dyStatSize = document.getElementById('dyStatSize');
const dyTimeFollows = document.getElementById('dyTimeFollows');
const dyTimeGallery = document.getElementById('dyTimeGallery');

let dyPollTimer = null;
let dyActive = '';            // 最近点的任务，决定进度条显示谁
let dySyncKind = '';          // follows / gallery / ''：同步任务（这两个仍互斥）
let dyClassifyRunning = false; // 自动分类可跟同步同时跑

function dyCookieMsg(text, cls) {
  dyCookieState.textContent = text;
  dyCookieState.title = text;
  dyCookieState.className = 'dy-cookie-state' + (cls ? ' ' + cls : '');
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(0) + ' KB';
  if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
  return (n / 1073741824).toFixed(2) + ' GB';
}

function renderDyStats(st) {
  if (!st) return;
  dyStatFollows.textContent = st.follows || 0;
  dyStatWorks.textContent = st.imageWorks || 0;
  dyStatImages.textContent = st.imagesDone || 0;
  dyStatSize.textContent = fmtBytes(st.bytes);
  dyTimeFollows.textContent = st.followsSync || '未同步';
  dyTimeGallery.textContent = st.lastSync || '未同步';
}

const DY_PHASE = {
  idle: '空闲', follows: '同步关注列表', gallery: '更新本地图库',
  users: '解析主页作品', classify: '自动分类', done: '完成', error: '失败',
};

function renderDyProgress(j) {
  const running = !!j.running;
  dyProg.hidden = !running && !j.message;
  dyProgPhase.textContent = DY_PHASE[j.phase] || j.phase || '';
  const total = j.total || 0;
  const done = j.done || 0;
  dyProgCount.textContent = total ? `${done} / ${total}` : (j.follows ? `已读 ${j.follows}` : '');
  let pct = 0;
  if (total) pct = Math.min(100, (done / total) * 100);
  else if (j.phase === 'follows') pct = Math.min(95, (j.follows || 0) / 2);
  else if (j.phase === 'done') pct = 100;
  dyProgFill.style.width = pct.toFixed(1) + '%';
  dyProgFill.className = j.phase === 'error' ? 'err' : (j.phase === 'done' ? 'ok' : '');

  const bits = [];
  if (j.current) bits.push(j.current);
  if (j.message) bits.push(j.message);
  if (j.moved) bits.push(`已移动 ${j.moved} 张`);
  if (j.deduped) bits.push(`已清重复 ${j.deduped} 张`);
  else if (!j.moved && j.imagesDone) bits.push(`已下 ${j.imagesDone} 张`);
  if (j.errors && j.errors.length) bits.push(`失败 ${j.errors.length} 项`);
  dyProgCur.textContent = bits.join(' · ');
  dyProgCur.title = (j.errors && j.errors.slice(-6).join('\n')) || '';
}

/* 按钮状态由两个独立任务决定：
   同步关注列表 / 更新本地图库仍共用一条任务线（互斥，只禁这两颗）；
   自动分类可以跟它们同时跑，任何时候都能点（跑起来就是「停止分类」）。 */
function dyRenderButtons(syncKind, classifyRunning) {
  const syncRunning = !!syncKind;
  dySyncFollows.disabled = syncRunning;
  dySyncGallery.disabled = syncRunning;
  dySyncFollows.textContent = syncKind === 'follows' ? '处理中…' : '同步关注列表';
  dySyncGallery.textContent = syncKind === 'gallery' ? '处理中…' : '更新本地图库';
  dyAutoClassify.disabled = false;
  dyAutoClassify.textContent = classifyRunning ? '停止分类' : '自动分类';
}

/* 从本机 Chrome 直接把抖音登录态读过来（服务端解密 Cookies 库，秒级完成） */
async function fetchDouyinCookie() {
  if (dyCookieBtn.disabled) return;
  dyCookieBtn.disabled = true;
  const old = dyCookieBtn.textContent;
  dyCookieBtn.textContent = '读取中…';
  dyCookieMsg('正在从本机 Chrome 读取抖音登录态…');
  try {
    const r = await fetch('/api/douyin/cookie', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    });
    const j = await r.json();
    if (!j.ok) { dyCookieMsg(j.error || '读取失败', 'err'); return; }
    if (!j.hasSession) {
      dyCookieMsg(`拿到 ${j.count} 个 cookie 但没有 sessionid，可能没登录`, 'err');
      return;
    }
    dyCookieMsg(`已获取 ${j.count} 个 cookie（含 sessionid）· ${j.cookieAt}`, 'ok');
  } catch (e) {
    dyCookieMsg('读取失败：' + e.message, 'err');
  } finally {
    dyCookieBtn.disabled = false;
    dyCookieBtn.textContent = old;
  }
}

async function pollDyStatus() {
  try {
    const [sr, cr] = await Promise.all([
      fetch('/api/douyin/sync/status', { cache: 'no-store' }).then(r => r.json()),
      fetch('/api/auto-classify/status', { cache: 'no-store' }).then(r => r.json()),
    ]);
    renderDyStats(sr.stats);
    dySyncKind = sr.running ? (sr.phase === 'follows' ? 'follows' : 'gallery') : '';
    dyClassifyRunning = !!cr.running;
    dyRenderButtons(dySyncKind, dyClassifyRunning);
    // 两个任务可以同时跑：进度条显示最近点的那个；都停了就显示刚点的结果
    const showClassify = (dyActive === 'classify' && cr.running)
      || (!sr.running && cr.running)
      || (!sr.running && !cr.running && dyActive === 'classify');
    const j = showClassify ? cr : sr;
    renderDyProgress(j);
    if (!sr.running && !cr.running) {
      stopDyPoll();
      if (j.phase === 'done') {
        if (dyActive === 'classify') {
          dyNote.textContent = j.message || '自动分类完成';
          toast(j.message || '自动分类完成');
        } else {
          const st = sr.stats || {};
          const isFollows = (sr.message || '').indexOf('关注列表') >= 0;
          dyNote.textContent = isFollows
            ? `完成 · 关注列表 ${st.follows || 0} 人（${st.followsSync || ''}）`
            : `完成 · 关注 ${st.follows || 0} 人 / 图文作品 ${st.imageWorks || 0} 个 / 已下载 ${st.imagesDone || 0} 张`;
          toast(sr.message || '完成');
        }
      } else if (j.phase === 'error') {
        dyNote.textContent = '失败：' + (j.message || '');
      }
    }
  } catch (e) {
    // 服务重启之类的瞬时错误，不打断轮询节奏
  }
}

function startDyPoll() {
  if (dyPollTimer) return;
  pollDyStatus();
  dyPollTimer = setInterval(pollDyStatus, 1200);
}

function stopDyPoll() {
  if (dyPollTimer) { clearInterval(dyPollTimer); dyPollTimer = null; }
}

async function runDy(kind) {
  if (dySyncFollows.disabled) return;
  dyActive = kind;
  dyRenderButtons(kind, dyClassifyRunning);
  dyNote.textContent = kind === 'follows'
    ? '正在读取关注列表…（会弹出一个 Chrome 窗口，属正常现象，别关掉它）'
    : '正在按本地名单解析主页作品…（会弹出一个 Chrome 窗口，属正常现象）';
  try {
    const r = await fetch(`/api/douyin/sync/${kind}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    const j = await r.json();
    if (!j.ok) {
      dyNote.textContent = j.error || '启动失败';
      dyRenderButtons(dySyncKind, dyClassifyRunning);
      return;
    }
    startDyPoll();
  } catch (e) {
    dyNote.textContent = '启动失败：' + e.message;
    dyRenderButtons(dySyncKind, dyClassifyRunning);
  }
}

async function runAutoClassify() {
  dyActive = 'classify';
  dyRenderButtons(dySyncKind, true);
  dyNote.textContent = '正在按 Coser 最小分类名匹配已下载图片的文件名…';
  try {
    const r = await fetch('/api/auto-classify/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    });
    const j = await r.json();
    if (!j.ok) {
      dyNote.textContent = j.error || '启动失败';
      dyRenderButtons(dySyncKind, false);
      return;
    }
    dyNote.textContent = `已载入 ${j.leaves} 个最小分类，正在整理…（再点按钮可停止）`;
    startDyPoll();
  } catch (e) {
    dyNote.textContent = '启动失败：' + e.message;
    dyRenderButtons(dySyncKind, false);
  }
}

async function stopAutoClassify() {
  try {
    const r = await fetch('/api/auto-classify/stop', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    });
    const j = await r.json();
    if (j.ok) dyNote.textContent = '正在停止自动分类…（本张处理完就停）';
  } catch (e) {
    dyNote.textContent = '停止请求失败：' + e.message;
  }
}

function dyClose() {
  dyMask.hidden = true;
  stopDyPoll();              // 关弹窗就不轮询了，服务端两个任务都照跑
}

async function openDouyin() {
  dyNote.textContent = '';
  dyMask.hidden = false;
  fetchDouyinCookie();
  try {
    const r = await fetch('/api/douyin', { cache: 'no-store' });
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || '读取失败');
    renderDyStats(j.stats);
    dyNote.textContent = j.stats && j.stats.follows
      ? `图片保存在 ${j.stats.folder}`
      : `还没有关注列表。先点「同步关注列表」。图片会存到 ${j.folder}`;
    // 打开时后台若还在跑，直接接上进度
    const [sr, cr] = await Promise.all([
      fetch('/api/douyin/sync/status', { cache: 'no-store' }).then(r => r.json()),
      fetch('/api/auto-classify/status', { cache: 'no-store' }).then(r => r.json()),
    ]);
    renderDyStats(sr.stats);
    dySyncKind = sr.running ? (sr.phase === 'follows' ? 'follows' : 'gallery') : '';
    dyClassifyRunning = !!cr.running;
    dyRenderButtons(dySyncKind, dyClassifyRunning);
    // 两条任务线互不排队：只要有一个在跑，就接上轮询
    if (cr.running) {
      dyActive = 'classify';      // 并行时进度条默认显示分类，点哪个任务就切到哪个
      renderDyProgress(cr);
      startDyPoll();
    } else if (sr.running) {
      dyActive = dySyncKind;
      renderDyProgress(sr);
      startDyPoll();
    }
  } catch (e) {
    dyNote.textContent = '读取失败：' + e.message;
  }
}

document.getElementById('btnDouyin').addEventListener('click', openDouyin);
dyCookieBtn.addEventListener('click', fetchDouyinCookie);
dySyncFollows.addEventListener('click', () => runDy('follows'));
dySyncGallery.addEventListener('click', () => runDy('gallery'));
dyAutoClassify.addEventListener('click', () => {
  if (dyAutoClassify.textContent === '停止分类') stopAutoClassify();
  else runAutoClassify();
});
dyCloseBtn.addEventListener('click', dyClose);
dyMask.addEventListener('click', (e) => { if (e.target === dyMask) dyClose(); });
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !dyMask.hidden) dyClose();
});

document.getElementById('btnSettings').addEventListener('click', openCatSettings);
document.getElementById('catClose').addEventListener('click', closeCatSettings);
document.getElementById('catCancel').addEventListener('click', closeCatSettings);
catMask.addEventListener('click', (e) => { if (e.target === catMask) closeCatSettings(); });
/* 说明：以前这里有「补建文件夹」按钮，用来把「名单里有、磁盘上没有」的分类补成空目录。
   现在语义反过来了 —— 本地删掉文件夹就等于删除分类（服务端 _prune_missing_categories
   会在每次下发配置前摘掉这些名字），所以不再提供「复活」入口。
   /api/mkdir_missing 保留，保存新增分类时仍需要它兜底建目录。 */

document.getElementById('catAddL1').addEventListener('click', addL1);
document.getElementById('catAddL2').addEventListener('click', addL2);
document.getElementById('catNewL1').addEventListener('keydown', (e) => { if (e.key === 'Enter') addL1(); });
document.getElementById('catNewL2').addEventListener('keydown', (e) => { if (e.key === 'Enter') addL2(); });
/* 分类改名后把「当前视图状态」平移到新名字：
   否则重载出来的列表会用旧分类名去筛，直接变空。
   珍藏馆里二级=原一级分类名、三级=原二级名，映射关系要跟着换一套。 */
function remapAfterRename(map) {
  const l1 = map.l1 || {};
  const l2 = map.l2 || {};
  const mapCat = n => (n && l1[n]) || n;
  const mapSub = (parent, s) => (s && l2[parent + '/' + s]) || s;

  if (state.cat === '珍藏馆') {
    const ns = mapCat(state.sub);
    if (state.third) state.third = mapSub(ns, state.third);
    state.sub = ns;
  } else if (state.cat) {
    const nc = mapCat(state.cat);
    if (state.sub) state.sub = mapSub(nc, state.sub);
    state.cat = nc;
  }

  expanded = new Set([...expanded].map(mapCat));
  // 展开键统一是「cat|sub路径」，珍藏馆的 cat 段就是原一级分类名，和普通分类同一套映射
  expandedSub = new Set([...expandedSub].map(k => {
    const i = k.indexOf('|');
    const c = k.slice(0, i), s = k.slice(i + 1);
    const nc = mapCat(c);
    return nc + '|' + mapSub(nc, s);
  }));
}

document.getElementById('catSave').addEventListener('click', async () => {
  try {
    const r = await fetch('/api/categories', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        order: catCfg.order,
        catalog: catCfg.catalog,
        renames: catCfg.renames || [],
        deletes: catCfg.deletes || [],
      }),
    });
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || '保存失败');
    closeCatSettings();

    // 保存后按「改动类型」分级刷新，而不是一律整页重载：
    //   排序 / 新增 / 只改名单 → 图片本身没变，瀑布流一个 Item 都不用重绘，只更新左侧导航；
    //   重命名 → 目录变了，id(=base64(rel)) 跟着变，必须重载图片，但筛选条件要平移到新名字；
    //   删除 → 图片真的少了，必须重载。
    const renamed = Number(j.renamed || 0);
    const deleted = Number(j.deleted || 0);
    const keepScroll = contentEl.scrollTop;

    if (renamed && j.renameMap) remapAfterRename(j.renameMap);

    await loadTree();   // 导航、总数、上传下拉始终要跟上（排序/新增/改名都反映在这）

    // 兜底：当前所在的分类/二级若已不存在（被删了），退回「全部图片」
    let fellBack = false;
    if (state.cat && state.cat !== '珍藏馆') {
      const c = (data.categories || []).find(x => x.name === state.cat);
      if (!c) {
        state.cat = ''; state.sub = ''; state.third = '';
        expanded.clear(); expandedSub.clear(); fellBack = true;
      } else if (state.sub && !findNode(c.subs, state.sub)) {
        state.sub = ''; state.third = ''; fellBack = true;
      }
    }
    if (fellBack) { expanded.clear(); expandedSub.clear(); renderNav(); }

    if (renamed || deleted || fellBack) {
      await loadImages(true);
      // 改名只是换了路径，条数没变，保持在原来的滚动位置；被删了则回到顶部
      if (!fellBack && keepScroll > 0) contentEl.scrollTop = keepScroll;
      renderNav();
    }

    const parts = [];
    if (renamed) parts.push(`已重命名 ${renamed} 项`);
    if (deleted) parts.push(`已删除 ${deleted} 张图片`);
    if (Number(j.created || 0)) parts.push(`新建 ${j.created} 个分类目录`);
    toast(parts.length ? `分类设置已保存，${parts.join('，')}` : '分类设置已保存');
    if (j.warnings && j.warnings.length) {
      toast('部分删除未完成：' + j.warnings.slice(0, 3).join('；'), true);
    }
  } catch (e) {
    setCatMsg('保存失败：' + e.message, true);
  }
});

/* ---------- 磁盘变更监听：在 Finder 里建文件夹 / 粘贴 / 删图片，几秒内反映到页面 ----------
   后台每 2 秒增量扫一次磁盘，这里同样每 2 秒问一次「版本号变了没」，没变就什么都不做。
   刷新的原则是「不动声色」：滚动中、看大图、上传页、正在输名字的时候一律不重排，
   等下一次轮询再补上；变的不是当前分类时，只更新左侧导航，瀑布流一个卡片都不碰。 */
const REV_POLL_MS = 2000;
let lastRev = 0;
let revReady = false;          // 是否已拿到基线版本（rev 可能为 0，不能靠真值判断）
let revDirty = false;          // 有变更还没落到界面上
let revChanged = new Set();    // 攒着这一批变过的一级分类
let revTreeSynced = false;     // 这一批变更的侧栏是否已更新过（避免滚动时每 2 秒重画导航）
let revBusy = false;           // 轮询进行中标记：上一轮没跑完就跳过，避免请求叠罗汉
let softBusy = false;
let lastFallbackToast = 0;   // 一次删除可能连触发两轮扫描，回落提示别刷两遍
let localEditRevUntil = 0;   // 本地刚删过图片的静默期：不吃自己删图触发的整流刷新

function canAutoRefresh() {
  if (state.view !== 'gallery') return false;
  if (scrolling || softBusy) return false;
  if (!lightbox.hidden) return false;
  const ae = document.activeElement;
  if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.isContentEditable)) return false;
  const mask = document.getElementById('catMask');
  if (mask && !mask.hidden) return false;   // 分类设置弹窗开着
  return true;
}

/* 轮询节奏：前台 2 秒一次（返回体只有几十字节）；页面在后台或被窗口遮挡时降到 8 秒。
   以前这里第一行是 `if (document.hidden) return;` —— 在 Finder 里建文件夹时浏览器
   正好被遮住，轮询就彻底停摆，切回来还得等下一轮，体感就是「侧栏不会自己刷新」。
   遮挡只该降频，不该停。 */
const REV_POLL_HIDDEN_MS = 8000;
const TREE_RECONCILE_MS = 12000;   // 兜底对账间隔：rev 漏报也能自己纠回来
let lastPollAt = 0;
let lastTreeCheck = 0;

async function pollRev() {
  const now = Date.now();
  const gap = document.hidden ? REV_POLL_HIDDEN_MS : REV_POLL_MS;
  if (now - lastPollAt < gap - 200) return;   // setInterval 固定 2 秒触发，这里做分频
  if (revBusy) return;                        // 上一轮还没跑完，别叠罗汉
  lastPollAt = now;
  revBusy = true;
  try {
    const r = await fetch(`/api/rev?since=${lastRev}`, { cache: 'no-store' });
    const j = await r.json();
    if (!j.ok) return;
    if (!revReady) { lastRev = j.rev; revReady = true; return; }
    if (j.rev !== lastRev) {
      const localEdit = Date.now() < localEditRevUntil;
      lastRev = j.rev;
      if (localEdit) {
        // 这张图是刚从这里删的，卡片已经由 removeGalleryItem 单独摘掉。
        // 扫描线程随后自增的 rev 只用来同步侧栏计数，不能再把整条瀑布流重载一遍
        // （重载会重新请求所有页、替换所有卡片，看起来就是「删一张全屏闪一下」）。
        revTreeSynced = false;
        revDirty = false;
        await loadTree(true);
        return;
      }
      revDirty = true;
      revTreeSynced = false;
      (j.changed || []).forEach(c => revChanged.add(c));
    }
    if (revDirty) { await flushDiskChange(); return; }

    // 兜底：版本号没变化时，也每隔一会儿跟服务端对一次账。
    // 扫描线程抛异常、服务重启后 rev 回退、或某次变更没打上版本号，都靠这一步救回来。
    if (Date.now() - lastTreeCheck > TREE_RECONCILE_MS) {
      lastTreeCheck = Date.now();
      await syncTreeIfChanged();
    }
  } catch (_) {
    // 网络抖动忽略，下一轮再问
  } finally {
    revBusy = false;
  }
}

async function flushDiskChange() {
  // 侧栏先更新：新建/删除的分类、各分类数量要立刻看得见，这一步不动瀑布流。
  // 滚动中被反复触发时不必每轮都重画导航，同一批变更同步一次就够。
  if (!revTreeSynced) {
    // 失败就保持 false：下一轮 poll 会再试，不会因为一次网络抖动把侧栏永久卡死
    revTreeSynced = await loadTree(true);
  }

  const cats = data.categories || [];
  const catOk = !state.cat || state.cat === '珍藏馆' || cats.some(c => c.name === state.cat);
  if (!catOk) {
    // 外面直接把当前分类的文件夹删了：退回「全部图片」，别停在一个空视图里
    state.cat = ''; state.sub = ''; state.third = '';
    expanded.clear();
    revDirty = false; revChanged.clear();
    if (state.view === 'gallery') await loadImages(true);
    if (Date.now() - lastFallbackToast > 4000) {
      lastFallbackToast = Date.now();
      toast('当前分类已不存在，已切换到「全部图片」');
    }
    return;
  }
  if (state.cat && state.sub && state.cat !== '珍藏馆') {
    const c = cats.find(x => x.name === state.cat);
    if (c && !findNode(c.subs, state.sub)) {
      state.sub = ''; state.third = '';
      revDirty = false; revChanged.clear();
      if (state.view === 'gallery') await loadImages(true);
      if (Date.now() - lastFallbackToast > 4000) {
        lastFallbackToast = Date.now();
        toast('当前分类已不存在，已切回上级分类');
      }
      return;
    }
  }
  if (!canAutoRefresh()) return;      // 等下一轮（revDirty 保持 true，变更不会丢）

  const changed = [...revChanged];
  const hit = !state.cat || state.cat === '珍藏馆' || changed.includes(state.cat);
  revDirty = false;
  revChanged.clear();
  if (!hit) return;                   // 变的不是当前分类：侧栏更新就够了
  await softRefreshGallery();
}

// 保持阅读位置的重载：重新取到和原来同样深度的数据，重排后把视口顶部那张图对回原位。
// 这样新图插到最前面、或某张被删掉时，画面不会突然跳一段。
async function softRefreshGallery() {
  softBusy = true;
  const keep = contentEl.scrollTop;
  let anchorId = null, anchorTop = 0;
  for (const c of galleryEl.children) {
    const r = c.getBoundingClientRect();
    if (r.bottom > 0) {
      const it = current[Number(c.dataset.index)];
      if (it) { anchorId = it.id; anchorTop = r.top; }
      break;
    }
  }
  const want = Math.max(shown, PAGE_SIZE);
  try {
    data.images = [];
    shown = 0;
    hasMore = true;
    let loaded = 0;
    while (loaded < want && hasMore) {
      const n = await fetchPage();
      if (!n) break;
      loaded += n;
    }
    renderGallery(true);
    while (shown < Math.min(want, current.length)) renderGallery(false);

    let restored = false;
    if (anchorId) {
      const card = [...galleryEl.children].find(c => {
        const it = current[Number(c.dataset.index)];
        return it && it.id === anchorId;
      });
      if (card) {
        contentEl.scrollTop += card.getBoundingClientRect().top - anchorTop;
        restored = true;
      }
    }
    if (!restored) contentEl.scrollTop = keep;
    prefetch();
  } catch (_) {
    // 刷新失败就保留现有内容，下一轮再试
  } finally {
    softBusy = false;
  }
}

setInterval(pollRev, REV_POLL_MS);
// 切回前台 / 窗口重新获得焦点时立刻问一次，不用等下一个 2 秒刻度
document.addEventListener('visibilitychange', () => { if (!document.hidden) { lastPollAt = 0; pollRev(); } });
window.addEventListener('focus', () => { lastPollAt = 0; pollRev(); });

load().then(pollRev);
