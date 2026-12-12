// ── 全局形态约定（跨区块共用；各处不再重复解释）──
// 本文件是同源 classic script：插件前端注入后与它共享同一全局作用域。因此
// ①对外可复用的助手一律写成顶层 function 声明（会挂 window），不得改成
//   const 箭头 / ESM / IIFE 包裹——都不挂 window，插件会 ReferenceError；
// ②接线按区块拆成 bindXxxEvents()，setupEvents 只按序派发。
// 完整约束与失败模式见 docs/architecture.md 的前端形态小节。
//
// ── localStorage 单源 ──
// 隐私模式/配额耗尽/站点存储被策略禁用时，localStorage 的读写都会抛异常。此前
// 24 个调用点里只有一半带 try——未包的那些一旦抛出会中断整个事件处理函数，导致
// 「持久化失败」升级成「功能不响应」：主题芯片不再调 applyTheme()、折叠开关不重
// 渲染、隐藏已截止开关连按钮态都不更新。故读写一律经此四个助手，异常在此吞掉，
// 调用点只需处理"取不到值"这一种情况（返回 fallback）。
// 写成 function 声明（见文件头的全局形态约定），以便插件前端复用。
function lsGet(key, fallback = null) {
  try {
    const v = localStorage.getItem(key);
    return v === null ? fallback : v;
  } catch { return fallback; }
}

function lsSet(key, value) {
  try { localStorage.setItem(key, value); return true; } catch { return false; }
}

// JSON 形态：解析失败与读取失败同样退回 fallback（坏数据不该让功能崩掉）。
// fallback 按值返回，调用点若要改写请自行传新对象。
function lsGetJson(key, fallback = null) {
  const raw = lsGet(key, null);
  if (raw === null) return fallback;
  try { return JSON.parse(raw); } catch { return fallback; }
}

function lsSetJson(key, value) {
  try { return lsSet(key, JSON.stringify(value)); } catch { return false; }
}

// ── State ──
let currentCategory = "全部";
let currentVerified = "unverified"; // "all" | "unverified" | "memo" | "ignored"
let currentSearch = ""; // 搜索词，非空时进入跨分类搜索模式
let preSearchCategory = ""; // 进入搜索前浏览的分类，清空搜索后恢复
let searchDebounceTimer = null;
let refreshIntervalSec = 300;
let catColor = new Map(); // 类别 → 颜色（/api/items 的 allCategories 携带）
let refreshTimer = null;
let selectAllBusy = false;
let saveBusy = false; // 设置弹窗保存防重入
let isSyncing = false; // 最近一次 fetchData 响应中的 status.syncing
let pendingChanges = null; // 同步中保存的待应用操作列表（同步完成后执行）
// 基准暂停标志：由公告列表推导（见 renderAnnouncements）。基准运行期间消息处理
// 会被暂停（界面照常可用），结束时提示用户补一次同步。
let benchmarkPaused = false;
let fetchSeq = 0;
let stream = null;
let streamReconnectTimer = null;
let sseBackoffMs = 2000;        // 重连退避：2s 指数增长至 30s，连接成功即复位
let streamRefreshDebounceTimer = null;
// 列表显示模式（按钮文案：按主体/按群聊/逐条）：merged=同主体折叠 / group=按来源群聊折叠 / flat=逐条平铺。
// 旧两态键 briefdesk.collapseGroups（collapsed/expanded）迁移读取后不再写入；
// 不删除旧键，回滚旧版本时仍能读到上次的折叠偏好
const legacyCollapseGroups = lsGet("briefdesk.collapseGroups");
let listMode = lsGet("briefdesk.listMode");
if (listMode !== "merged" && listMode !== "group" && listMode !== "flat") {
  listMode = legacyCollapseGroups === "expanded" ? "flat" : "merged"; // 历史默认=折叠
}
let lastVisibleItems = []; // 最近一次渲染的可见卡（显示模式切换时重渲染）
let viewSourceItems = [];   // 当前查询已加载的全部卡片（分页追加/模式切换的渲染基准）
let groupMap = new Map(); // 按主体模式=subject\x01category、按群模式=群名 → members（当前响应，浮层/批量/组高亮数据源）
let animateOnNextRender = false; // 折叠/展开切换后列表错落浮现（非切换刷新不做动画）

// ── 增量渲染与交互状态 ──
let currentItems = [];          // 当前已渲染（过滤后）的卡片数据，增量 diff 基准
let newItemIds = new Set();     // 自动刷新到达、尚未被用户确认的新卡片 id
let lastQueryKey = "";          // 上次完整查询签名，决定重置分页还是保留已加载页数
let searchCats = [];            // 搜索过滤条用的启用类别（含颜色）
let searchGroups = [];          // 搜索过滤条用的完整来源群选项（不受分页截断）
let searchFilterCat = "";       // 搜索模式下选中的类别过滤（"" = 全部类别）
let searchFilterRange = "";     // 搜索模式下的时间范围过滤："" | "1d" | "3d" | "7d"
let searchHistory = [];         // 搜索历史（localStorage briefdesk.searchHistory，条数上限见 SEARCH_HISTORY_MAX）
let searchHistIndex = -1;       // 历史下拉中当前高亮项下标（-1 = 无）
let timeTicker = null;          // 相对时间每分钟刷新定时器
let manualSyncWait = false;     // 手动点击同步后等待 items_updated 事件（payload.synced）
let syncWaitTimer = null;       // 手动同步兜底超时
let lastUndo = null;            // 最近一次可撤销的卡片操作 { id, prevValue }

// ── 操控层级状态（二级/三级界面）──
let overlayKey = "";            // 当前打开的浮层键 (subject + category)
let overlayNeedsSync = false;   // 浮层内做过操作，关闭时需刷新主列表
let overlayScrolls = new Map(); // subjectKey -> 浮层滚动位置（重开恢复）
let overlayExpandedIds = new Set(); // 浮层内展开详情行的 id
let currentViewKey = "";        // 当前视图键（分类+验证态+搜索词）
let currentExpandedIds = new Set(); // 当前视图展开的卡片 id
let quoteExpandedIds = new Set();   // 原文引用已展开全部内容的卡片 id（跨视图保留）
let kbFocusIndex = -1;        // 键盘焦点卡片下标（kbUnits，-1 = 无焦点）
let kbUnits = [];             // 当前可见卡片单元（主列表 .item-card，折叠模式为代表卡）
let kbFadeTimer = null;       // 焦点淡出定时器（无键盘操作一段时间后自动淡出）
const KB_FOCUS_FADE_MS = 4000;         // 无操作多少毫秒后开始淡出
const KB_FOCUS_FADE_TRANSITION_MS = 400; // 淡出过渡时长
let viewStates = new Map();     // viewKey -> { expandedIds:Set, scrollTop:number }
let contextCache = new Map();   // "source|session|t" -> /api/context 的 messages 数组（高亮按卡片现渲染）
let pendingScrollTop = 0;       // 全量渲染后要恢复的滚动位置
// 灯箱缩放/拖拽
let lightboxScale = 1;
let lightboxTx = 0;
let lightboxTy = 0;
let lightboxDrag = null;        // { startX, startY, tx, ty }

// ── 设置弹窗草稿（点"保存"才应用）──
let catDraft = null; // 类别草稿行 [{key, id|null, name, prompt, color, enabled, item_count}]
let catOriginal = []; // 打开弹窗时的服务端类别快照（diff 基准）
let catDeleted = []; // 待删除类别 [{key, row, purgeItems}]
let sessionOriginal = []; // 打开弹窗时的服务端会话快照（diff 基准）
// 会话筛选（类型/源/搜索/时间）的状态收敛进 createSessionFilter 实例，
// 设置侧 sessionFilter 与向导侧 onboardFilter 各持一份；此处只留两侧真共享的量
let sessionDefaultBackfill = 24; // 服务端默认回填窗口（BACKFILL_HOURS，来自 /api/sessions backfillHours）
const SESSION_TIME_PRESETS = { "6": 6, "12": 12, "24": 24, "48": 48, "72": 72, "168": 168 };
let enabledSources = []; // 实际启用消息源（/api/status 的 sources keys，决定筛选芯片）
let catSeq = 0; // 新增类别行的临时 key 计数器

// ── 列表与批量操作状态 ──
let batchMode = false;          // 批量操作模式
let selectedIds = new Set();    // 批量模式已选卡片 id
let hasMore = false;            // /api/items 是否还有下一页
let nextOffset = 0;             // 服务端返回的下一页偏移（不使用过滤后卡片数推导）
let loadedPageCount = 1;        // 当前已加载页数；自动刷新按此页数重新获取
let pageLoading = false;        // “加载更多”请求互斥/按钮状态
let listRefreshing = false;     // 自动/SSE 刷新多页期间禁止并发加载下一页
let activeItemQuery = null;     // 最近成功列表查询的参数快照（加载更多必须复用）
let searchFilterGroup = "";     // 搜索模式下的来源群过滤（"" = 全部来源）
// 订阅 / 黑名单的条目状态在 subsList / blockList 实例内（createKeywordList）
let notifyMode = "off";         // 桌面通知模式：off | all | keywords
let lastNotifyAt = 0;           // 通知节流时间戳

// ── 时效 / 时间线状态 ──
let hideExpired = false;            // 隐藏截止时间已过的卡片
let timeline = null;                // 主体时间线 {subject, items, offset, hasMore, count, expandedIds}
const PAGE_SIZE = 100;          // 每页卡片数（后端 limit 上限 200）
const TITLE_BASE = "简报台 (BRIEFDESK)";

// ── Elements ──
const $nav = document.getElementById("category-nav");
const $itemSearch = document.getElementById("item-search");
const $itemSearchClear = document.getElementById("item-search-clear");
const $content = document.getElementById("content");
const $itemsContainer = document.getElementById("items-container");
const $loadingState = document.getElementById("loading-state");
const $emptyState = document.getElementById("empty-state");
const $filteredEmptyState = document.getElementById("filtered-empty-state");
const $statusText = document.getElementById("status-text");
const $statusProgress = document.getElementById("status-progress");
const $statusIndicator = document.getElementById("status-indicator");
const $settingsModal = document.getElementById("settings-modal");
const $settingsMenu = document.getElementById("settings-menu");
const $refreshInterval = document.getElementById("refresh-interval");
const $memoLink = document.getElementById("memo-link");
const $ignoredLink = document.getElementById("ignored-link");
const $settingsSave = document.getElementById("settings-save");
const $settingsClose = document.getElementById("settings-close");
const $syncBtn = document.getElementById("sync-btn");
const $settingsLink = document.getElementById("settings-link");
const $sessionList = document.getElementById("session-list");
const $onboardSessionList = document.getElementById("onboard-sessions");
// 筛选控件（搜索框/类型芯片/源芯片/时间下拉+输入框）不在此取：
// 两侧都由 createSessionFilter 按 id 现取，避免同一控件两处引用各自漂移
const $categoryToggles = document.getElementById("category-toggles");
const $categoryAdd = document.getElementById("category-add");
const $catAddForm = document.getElementById("cat-add-form");
const $catAddName = document.getElementById("cat-add-name");
const $catAddPrompt = document.getElementById("cat-add-prompt");
const $catAddPalette = document.getElementById("cat-add-palette");
const $lightbox = document.getElementById("lightbox");
const $lightboxImg = document.getElementById("lightbox-img");
const $lightboxPrev = document.getElementById("lightbox-prev");
const $lightboxNext = document.getElementById("lightbox-next");
const $lightboxClose = document.getElementById("lightbox-close");
const $lightboxCounter = document.getElementById("lightbox-counter");
const $collapseToggle = document.getElementById("collapse-toggle");
const $groupOverlay = document.getElementById("group-overlay");
const $groupOverlayTitle = document.getElementById("group-overlay-title");
const $groupOverlayList = document.getElementById("group-overlay-list");

let lightboxSrcs = [];
let lightboxIndex = 0;

const $toastContainer = document.getElementById("toast-container");
const $kbHelpModal = document.getElementById("kb-help-modal");
const $onboardModal = document.getElementById("onboard-modal");
const $newItemsBar = document.getElementById("new-items-bar");
const $newItemsBarText = document.getElementById("new-items-bar-text");
const $newItemsBarBtn = document.getElementById("new-items-bar-btn");
const $filterBar = document.getElementById("filter-bar");
const $groupOverlayContent = document.querySelector("#group-overlay .modal-content");
const $listCount = document.getElementById("list-count");
const $subsLink = document.getElementById("subs-link");
const $batchToggle = document.getElementById("batch-toggle");
const $batchBar = document.getElementById("batch-bar");
const $batchCount = document.getElementById("batch-count");
const $batchSelectAll = document.getElementById("batch-select-all");
const $batchMemo = document.getElementById("batch-memo");
const $batchIgnore = document.getElementById("batch-ignore");
const $batchUnverify = document.getElementById("batch-unverify");
const $batchDelete = document.getElementById("batch-delete");
const $batchExit = document.getElementById("batch-exit");
const $batchConfirmModal = document.getElementById("batch-confirm-modal");
const $batchConfirmN = document.getElementById("batch-confirm-n");
const $batchConfirmDelete = document.getElementById("batch-confirm-delete");
const $batchConfirmCancel = document.getElementById("batch-confirm-cancel");
const $loadMoreWrap = document.getElementById("load-more-wrap");
const $statusPopover = document.getElementById("status-popover");
const $themeToggle = document.getElementById("theme-toggle");
const $notifyMode = document.getElementById("notify-mode");
// 订阅/黑名单的 8 个控件不在此取：两侧都由 createKeywordList 按 id 前缀现取，
// 避免同一控件两处引用各自漂移（同 createSessionFilter 的取法）
const $hideExpiredToggle = document.getElementById("hide-expired-toggle");
const $timelineModal = document.getElementById("subject-timeline-modal");
const $timelineTitle = document.getElementById("timeline-title");
const $timelineList = document.getElementById("timeline-list");
const $timelineLoadMoreWrap = document.getElementById("timeline-load-more-wrap");
const $pluginsList = document.getElementById("plugins-list");

// ── Init ──
document.addEventListener("DOMContentLoaded", () => {
  inlineSvgIcons();
  preloadSvgIcons();
  loadSettings();
  initTheme();
  applyRandomFavicon();
  loadSearchHistory();
  loadSubscriptions();
  loadBlocklist();
  initOnboarding(); // 首次使用向导（异步检查，不阻塞首屏）
  initViewFromHash();
  // 先装配插件前端（注入 ui.js / 注册行内扩展等）再拉首屏数据：
  // 行内扩展（提醒按钮等）注册完成前不渲染列表，避免竞态导致按钮缺失
  // （此前 /api/items 先于插件装配返回时，首屏无提醒按钮，须等重渲染才出现）
  loadPluginFrontends().finally(() => fetchData());
  startRefreshTimer();
  startTimeTicker();
  connectRealtimeStream();
  setupEvents();
});

// ── Inline SVG Icons ──
// <img> 引用的外部 SVG 中 fill="currentColor" 不继承父元素颜色（浏览器渲染为黑色），
// 因此把图标 fetch 后内联进 DOM（<span> 包裹），颜色由 CSS color 统一控制。
const _svgCache = new Map();

// SVG 内容校验：接受可选的前置 XML 注释（lucide-static 文件自带 license 注释）后跟
// <svg> 根标签；仍拒绝 <!DOCTYPE html>/<html> 开头的 SPA fallback 误返回。
// 校验失败的文件会静默退回 <img> 形态，currentColor 无法继承页面颜色（深色模式恒黑）
const _SVG_CONTENT_RE = /^\s*(?:<!--[\s\S]*?-->\s*)*<svg[\s>]/;

// 预取 UI 用到的全部图标，使后续渲染内联命中缓存（同步替换，不闪黑）
function preloadSvgIcons() {
  const paths = new Set();
  document.querySelectorAll("img[src$='.svg']").forEach((img) => {
    const src = img.getAttribute("src");
    if (src) paths.add(src);
  });
  Object.values(_CAT_ICONS).forEach((p) => p && paths.add(p));
  _CAT_PALETTE.forEach((c) => paths.add(c.icon));
  Object.values(_STATUS_ICONS).forEach((p) => paths.add(p));
  paths.add("/icons/chevron-up.svg");
  paths.add("/icons/chevron-down.svg");
  paths.add("/icons/copy.svg");   // 卡片"复制"按钮（动态渲染）
  paths.add("/icons/arrow-left-right.svg");    // 卡片"修正分类"按钮（动态渲染）
  paths.add("/icons/alarm-clock.svg");    // 卡片"提醒"按钮（动态渲染）
  paths.add("/icons/calendar-days.svg");   // 侧边栏"日历"入口（calendar 插件动态注入）
  paths.add("/icons/message-circle.svg");  // 侧边栏"问一问"入口（rag 插件动态注入）
  paths.add("/icons/users.svg");   // 按群聊折叠块组头图标（动态渲染）
  for (const src of paths) {
    if (_svgCache.has(src)) continue;
    fetch(src)
      .then((res) => (res.ok ? res.text() : null))
      .then((t) => {
        if (t && _SVG_CONTENT_RE.test(t)) _svgCache.set(src, t);
      })
      .catch(() => { });
  }
}

async function inlineSvgIcons(root = document) {
  root.querySelectorAll("img.icon, img.icon-sm, img.icon-lg").forEach((img) => {
    const src = img.getAttribute("src") || "";
    if (!src.endsWith(".svg")) return;
    _loadInlineSvg(img, src);
  });
}

async function _loadInlineSvg(img, src) {
  try {
    let svgText = _svgCache.get(src);
    if (svgText === undefined) {
      const res = await fetch(src);
      if (!res.ok) return;
      svgText = await res.text();
      // SPA fallback 对不存在的路径会返回 index.html，防御性跳过
      if (!_SVG_CONTENT_RE.test(svgText)) return;
      _svgCache.set(src, svgText);
    }
    if (!img.isConnected) return; // 等待期间该节点已被替换/移除
    const span = document.createElement("span");
    span.className = img.className;
    if (img.id) span.id = img.id;
    if (img.alt) span.setAttribute("aria-label", img.alt);
    // SVG 文本先经 DOMParser 解析取根节点再插入 DOM——不再把未解析
    // 字符串直接 innerHTML；_SVG_CONTENT_RE 形状校验保留在上游，此处拒绝
    // 解析失败（parsererror）与非 svg 根节点
    const doc = new DOMParser().parseFromString(svgText, "image/svg+xml");
    const svgRoot = doc.documentElement;
    if (!svgRoot || svgRoot.nodeName !== "svg" || svgRoot.querySelector("parsererror")) {
      throw new Error("invalid svg document");
    }
    span.appendChild(document.importNode(svgRoot, true));
    img.replaceWith(span);
  } catch {
    // 保留原始 <img>（黑色兜底），不阻断页面
  }
}

// 动态渲染（innerHTML 更新）后立即内联新增图标：
// MutationObserver 回调在浏览器渲染前执行，缓存命中时替换是同步的，
// 渲染与替换落在同一帧，不会出现黑色图标闪烁。
//
// 只扫新增子树，不做全文档 querySelectorAll：回调本身不能延后（放到
// rAF/setTimeout 里会先绘制出黑色 <img> 再替换，反而闪烁），所以优化点
// 在缩小扫描范围。列表整屏重渲染时原实现会对整个文档反复全扫，
// 卡片数越多越明显。
const _svgObserver = new MutationObserver((records) => {
  for (const rec of records) {
    for (const node of rec.addedNodes) {
      if (node.nodeType !== 1) continue; // 只看元素节点
      // 新增节点自身也可能就是图标
      if (node.matches && node.matches("img.icon, img.icon-sm, img.icon-lg")) {
        const src = node.getAttribute("src") || "";
        if (src.endsWith(".svg")) _loadInlineSvg(node, src);
      }
      if (node.querySelectorAll) inlineSvgIcons(node);
    }
  }
});
_svgObserver.observe(document.body, { childList: true, subtree: true });

window.addEventListener("beforeunload", () => {
  if (stream) {
    stream.close();
    stream = null;
  }
  if (streamReconnectTimer) {
    clearTimeout(streamReconnectTimer);
    streamReconnectTimer = null;
  }
});

// ── 深色模式：跟随系统时监听系统主题变化 ──
window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
  if (lsGet("briefdesk.theme", "light") === "system") applyTheme();
});

// ── 标签页重新可见：恢复标题（保留新卡片高亮，待用户滚动确认）──
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && document.title !== TITLE_BASE) document.title = TITLE_BASE;
});

// ── Events ──
// 接线按区块拆成 bindXxxEvents()，setupEvents 只做派发。三条纪律：
// 1) 必须是顶层 function 声明（理由见文件头的全局形态约定）：嵌套定义等于没拆。
// 2) setupEvents 里的调用顺序 = 注册顺序 = 同 target 同事件类型的触发顺序。
//    document 上有多个 click/keydown（状态面板、引用折叠、「⋯」菜单、Esc、
//    搜索历史 mousedown），换顺序会改行为，且没有任何 gate 能发现：
//    tests/ui_harness.mjs 的 addEventListener 是空函数，pytest 不启浏览器。
//    新增区块只往后追加，不要插队。
// 3) 区块局部的 $元素常量留在各自函数内，不要提到顶层。跨区块引用就该报
//    ReferenceError —— 这是拆分换来的唯一结构性保证。
function setupEvents() {
  bindNavEvents();
  bindSidebarSearchEvents();
  bindSettingsEntryEvents();
  bindCategoryEvents();
  bindSessionEvents();
  bindSettingsFormEvents();
  bindSyncButtonEvents();
  bindItemActionEvents();
  bindLightboxEvents();
  bindCollapseToggleEvents();
  bindGroupOverlayEvents();
  bindEscapeEvents();
  bindKbShortcutEvents();
  bindHashRouteEvents();
  bindStatusRetryEvents();
  bindAboutPanelEvents();
  bindOnboardingEvents();
  bindNewItemsBarEvents();
  bindFilterBarEvents();
  bindSubsLinkEvents();
  bindStatusPanelEvents();
  bindBatchEvents();
  bindQuoteExpandEvents();
  bindMoreMenuEvents();
  bindPreferenceEvents();
  bindKeywordListEvents();
  bindTimelineEvents();
}

function bindNavEvents() {
  $nav.addEventListener("click", (e) => {
    const link = e.target.closest(".cat-link");
    if (!link) return;
    e.preventDefault();
    exitPluginViews(); // 插件视图（日历等）→ 列表视图
    clearSearch();
    currentCategory = link.dataset.category;
    currentVerified = link.dataset.verified || "unverified";
    updateActiveNav();
    syncHash();
    fetchData();
  });

  // "查看全部" link in filtered-empty-state
  $content.addEventListener("click", (e) => {
    const link = e.target.closest(".reset-filter-link");
    // fetch-retry-btn 借用本类做样式（fetch 失败态重试），但不得触发清筛选：
    // 否则点「重试」会静默清空搜索词与分类上下文
    if (!link || link.id === "fetch-retry-btn") return;
    e.preventDefault();
    exitPluginViews();
    clearSearch();
    currentCategory = "全部";
    currentVerified = "unverified";
    updateActiveNav();
    syncHash();
    fetchData();
  });

  $memoLink.addEventListener("click", (e) => {
    e.preventDefault();
    exitPluginViews();
    clearSearch();
    currentCategory = "全部";
    currentVerified = "memo";
    updateActiveNav();
    syncHash();
    fetchData();
  });

  $ignoredLink.addEventListener("click", (e) => {
    e.preventDefault();
    exitPluginViews();
    clearSearch();
    currentCategory = "全部";
    currentVerified = "ignored";
    updateActiveNav();
    syncHash();
    fetchData();
  });
}

function bindSidebarSearchEvents() {
  // ── Sidebar search ──
  $itemSearch.addEventListener("input", () => {
    if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
    searchDebounceTimer = setTimeout(() => {
      searchDebounceTimer = null;
      applySearch($itemSearch.value.trim());
    }, 300);
  });

  // 搜索框键盘：历史导航（↑/↓）+ Enter 提交/选择历史项
  $itemSearch.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      const items = Array.from($searchHistoryDropdown.querySelectorAll(".search-history-item"));
      if (!items.length) return;
      e.preventDefault();
      const delta = e.key === "ArrowDown" ? 1 : -1;
      searchHistIndex = (searchHistIndex + delta + items.length) % items.length;
      items.forEach((el, i) => el.classList.toggle("active", i === searchHistIndex));
      if (items[searchHistIndex]) items[searchHistIndex].scrollIntoView({ block: "nearest" });
      return;
    }
    if (e.key !== "Enter") return;
    // 历史下拉开着且高亮某项 → 选择该项
    if (!$searchHistoryDropdown.classList.contains("hidden") && searchHistIndex >= 0) {
      const item = $searchHistoryDropdown.querySelectorAll(".search-history-item")[searchHistIndex];
      if (item) { $itemSearch.value = item.textContent.trim(); applySearch($itemSearch.value); }
      return;
    }
    const first = $itemsContainer.querySelector(".item-card, .group-collapsed, .group-header");
    if (first) first.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  // 搜索历史下拉：聚焦为空时显示，点击项选择（mousedown 先于 blur 触发，防下拉先隐藏）
  $itemSearch.addEventListener("focus", () => renderSearchHistoryDropdown(true));
  $itemSearch.addEventListener("blur", () => setTimeout(() => renderSearchHistoryDropdown(false), 200));
  $itemSearch.addEventListener("input", () => {
    renderSearchHistoryDropdown(false); // 有输入时隐藏历史
  });
  // 点击下拉/输入框之外任意处 → 关闭（mousedown 兜底，不依赖 blur 时序）
  document.addEventListener("mousedown", (e) => {
    if ($searchHistoryDropdown.classList.contains("hidden")) return;
    if (e.target.closest("#search-history-dropdown") || e.target.closest("#item-search")) return;
    renderSearchHistoryDropdown(false);
  });
  $searchHistoryDropdown.addEventListener("mousedown", (e) => {
    const item = e.target.closest(".search-history-item");
    if (!item) return;
    e.preventDefault(); // 保持输入框焦点
    $itemSearch.value = item.textContent.trim();
    applySearch($itemSearch.value);
  });

  $itemSearchClear.addEventListener("click", () => {
    $itemSearch.value = "";
    applySearch("");
  });
}

function bindSettingsEntryEvents() {
  // 打开设置弹窗并切到指定面板（默认「常规」）。作为模块级函数供状态横幅等
  // 外部入口直接跳转（如零源降级横幅的「去启用」直达「插件」面板）。
  $settingsLink.addEventListener("click", (e) => openSettingsModal(e));
  // 二级菜单切换：仅显示选中分组的面板，草稿跨分组保留（保存时统一提交）
  $settingsMenu.addEventListener("click", (e) => {
    const btn = e.target.closest(".settings-menu-item");
    if (!btn) return;
    setSettingsPanel(btn.dataset.panel);
  });
}

function openSettingsModal(e, { panel = "general" } = {}) {
  if (e && e.preventDefault) e.preventDefault();
  $settingsModal.classList.remove("hidden");
  syncBodyScrollLock();
  setSettingsPanel(panel); // 二级菜单：按需直达分组（默认「常规」）
  // 每次打开重置搜索与两组多选（回到"全部"）；时间档位随后由 loadSessions →
  // initSessionTimeFilter 从 localStorage/服务端默认恢复，故此处的 'all' 只是过渡值
  sessionFilter.reset();
  sessionFilter.renderSourceChips(); // 按 /api/status 实际启用源渲染多选芯片
  loadSessions();
  loadCategories();
  loadAboutSources();
  loadEnvConfig(); // 插件面板（逐插件开关）与启动配置共用本次数据
  pushModalFocus($settingsModal, { initialFocus: $refreshInterval });
}

function bindCategoryEvents() {
  // ── Category management (delegation on #category-toggles) ──
  // 草稿模式：勾选只改本地草稿（catDraft），点设置弹窗"保存"后才调 API
  $categoryToggles.addEventListener("change", (e) => {
    const cb = e.target.closest("input[type=checkbox][data-cat-id]");
    if (!cb) return;
    const item = catDraft && catDraft.find(c => c.key === cb.dataset.catId);
    if (item) item.enabled = cb.checked ? 1 : 0;
  });

  // 类别行按钮委托（行渲染在 #category-toggles 内，冒泡可达）
  $categoryToggles.addEventListener("click", (e) => {
    const btn = e.target.closest("button");
    if (!btn) return;
    const row = btn.closest(".cat-row");
    const key = row ? row.dataset.catId : null;

    if (btn.classList.contains("cat-edit")) {
      enterCategoryEdit(row, btn);
    } else if (btn.classList.contains("cat-edit-save")) {
      confirmEditCategory(row);
    } else if (btn.classList.contains("cat-edit-cancel")) {
      renderCategoryToggles(); // 重渲染退出编辑态
    } else if (btn.classList.contains("cat-del")) {
      if (row.dataset.isNew === "1") {
        markDelete(key, false); // 新增行无历史卡片，直接移除
      } else {
        row.querySelector(".cat-del-confirm").classList.remove("hidden");
        btn.classList.add("hidden");
      }
    } else if (btn.classList.contains("cat-del-cancel")) {
      row.querySelector(".cat-del-confirm").classList.add("hidden");
      row.querySelector(".cat-del").classList.remove("hidden");
    } else if (btn.classList.contains("cat-del-keep")) {
      markDelete(key, false);
    } else if (btn.classList.contains("cat-del-purge")) {
      markDelete(key, true);
    } else if (btn.classList.contains("cat-undo")) {
      undoDelete(key);
    }
  });

  // 行内编辑表单的色板选择（在 #category-toggles 内，冒泡可达）
  $categoryToggles.addEventListener("click", (e) => {
    const swatch = e.target.closest(".cat-swatch");
    if (!swatch) return;
    const palette = swatch.closest(".cat-palette");
    palette.querySelectorAll(".cat-swatch").forEach(s => {
      s.classList.toggle("selected", s === swatch);
    });
  });

  $categoryAdd.addEventListener("click", () => {
    $catAddForm.classList.remove("hidden");
    $categoryAdd.classList.add("hidden");
    $catAddName.value = "";
    $catAddPrompt.value = "";
    renderPalette($catAddPalette, "#6B7280");
    $catAddName.focus();
  });

  // 添加表单（#cat-add-form）是 #category-toggles 的兄弟元素，委托绑在
  // #category-toggles 上收不到其内部事件，须直接绑定到表单自身
  $catAddForm.addEventListener("click", (e) => {
    const btn = e.target.closest("button");
    if (!btn) return;
    if (btn.id === "cat-add-save") {
      confirmAddCategory();
    } else if (btn.id === "cat-add-cancel") {
      $catAddForm.classList.add("hidden");
      $categoryAdd.classList.remove("hidden");
    }
  });

  // 添加表单色板选择
  $catAddPalette.addEventListener("click", (e) => {
    const swatch = e.target.closest(".cat-swatch");
    if (!swatch) return;
    $catAddPalette.querySelectorAll(".cat-swatch").forEach(s => {
      s.classList.toggle("selected", s === swatch);
    });
  });
}

function bindSessionEvents() {
  // Session toggle (draft mode): 勾选只改本地 checkbox 状态，不调 API；
  // 点设置弹窗"保存"后按 sessionOriginal 快照 diff 统一应用
  $sessionList.addEventListener("change", (e) => {
    const cb = e.target.closest("input[type=checkbox]");
    if (!cb) return;
    sessionFilter.updateSelectAll(); // 全选框三态（全选/半选/未选）随勾选实时更新
  });

  // Refresh sessions from source
  document.getElementById("session-refresh").addEventListener("click", async () => {
    const btn = document.getElementById("session-refresh");
    const icon = document.getElementById("session-refresh-icon");
    const text = document.getElementById("session-refresh-text");
    btn.disabled = true;
    icon.classList.add("icon-spin");
    text.textContent = "发现中...";
    try {
      // 走 postJson：此前不检查 res.ok，500 响应也会进 res.json()，解析失败落进
      // catch 后只打 console，按钮恢复成"发现新群聊"，用户看不出任何失败迹象。
      const data = await postJson("/api/sessions/refresh");
      await loadEnabledSources(); // 刷新后按最新启用源裁剪（防残留源会话混入）
      renderSessions(data.sessions || []);
      fetchData();
    } catch (err) {
      console.error("Refresh sessions error:", err);
      showWriteError(err, "发现新群聊失败，请稍后重试");
    } finally {
      btn.disabled = false;
      icon.classList.remove("icon-spin");
      text.textContent = "发现新群聊";
    }
  });

  // 群聊筛选（名称搜索 / 类型多选 / 消息源多选 / 时间窗口，四者 AND 叠加，仅显示层）
  sessionFilter.bindEvents();
}

// 选项 b（保守）：类别新增/行内编辑表单打开中即视为有未保存修改——
// 未确认的输入不进入保存链路（保存也不会保留），但静默丢弃半截输入
// 属可避免错误，宁多问一次
function _inlineEditorOpen() {
  return !!document.querySelector('.cat-edit-form:not(.hidden), #cat-add-form:not(.hidden)');
}

// 全局未保存草稿计数——保存按钮文案与关闭确认的单一事实源，与统一保存
// 路径的提交内容一一对应：类别/会话 ops + 刷新间隔 + env/PLUGINS 暂存差异
// （PLUGINS 整组开关序列化为一行暂存，计 1 项）
function _pendingChangeCount() {
  let n = _diffCategoryOps().length;
  // 与 saveSettings 同口径：空值/非法值回落 300 后再比
  if (Math.max(30, parseInt($refreshInterval.value) || 300) !== refreshIntervalSec) n += 1;
  if (envData) n += Object.keys({ ..._collectEnvChanges(), ..._pluginChanges() }).length;
  return n;
}

function _hasPendingChanges() {
  // 关闭确认在计数之上追加选项 b 保守项：行内编辑表单打开中（未确认输入
  // 不进保存链路，但静默丢弃半截输入属可避免错误，宁多问一次）
  return _pendingChangeCount() > 0 || _inlineEditorOpen();
}

function bindSettingsFormEvents() {
  // 统一保存：一次点击提交全部未保存草稿——刷新间隔（localStorage）+
  // 类别/会话草稿 ops（同步进行中时延迟到同步完成后应用，本次同步按旧
  // 配置跑）+ 启动配置/插件暂存（写 .env 暂存文件，重启生效）。
  // 编排见 saveAllSettings；计数与关闭确认同源（_pendingChangeCount）
  $settingsSave.addEventListener("click", saveAllSettings);

  $settingsClose.addEventListener("click", closeSettingsModal);

  // 「启动配置」面板：恢复默认/密钥读写/搜索过滤（委托在面板容器上）；
  // 「保存」为弹窗底部全局按钮，所有面板统一语义（编排见 saveAllSettings）
  const $envItems = document.getElementById("env-items");
  const $envSecrets = document.getElementById("env-secrets");
  const $envFilter = document.getElementById("env-filter");
  if ($envItems) {
    $envItems.addEventListener("click", (e) => {
      const restore = e.target.closest("[data-env-restore]");
      if (restore) restoreEnvKey(restore.dataset.envRestore);
    });
    // :has() 功能态兜底：不支持 :has 的环境由 JS 同步 .checked（CSS 双选择器）。
    // 选中态是功能信息，装饰性降级可接受、这个不行。
    $envItems.addEventListener("change", (e) => {
      if (!e.target.matches(".env-chip input[type=checkbox]")) return;
      const chip = e.target.closest(".env-chip");
      if (chip) chip.classList.toggle("checked", e.target.checked);
    });
    // 显式编辑意图（见 _envExplicitEdits）：input 覆盖数字/文本输入，
    // change 覆盖下拉与勾选；两者都委托在面板容器上。
    $envItems.addEventListener("input", _markEnvExplicitEdit);
    $envItems.addEventListener("change", _markEnvExplicitEdit);
  }
  if ($envSecrets) {
    $envSecrets.addEventListener("click", (e) => {
      const setBtn = e.target.closest("[data-sec-set]");
      if (setBtn) { setEnvSecret(setBtn.dataset.secSet); return; }
      const clearBtn = e.target.closest("[data-sec-clear]");
      if (clearBtn) clearEnvSecret(clearBtn.dataset.secClear);
      // 「替换」：展开已配置密钥的隐藏输入框（换 key 不必先清除）
      const replaceBtn = e.target.closest("[data-sec-replace]");
      if (replaceBtn) {
        const row = replaceBtn.closest(".env-row");
        const box = row ? row.querySelector(".env-secret-input") : null;
        if (box) {
          box.classList.remove("hidden");
          const input = box.querySelector("input");
          if (input) input.focus();
        }
        replaceBtn.classList.add("hidden");
      }
      // 「取消」：收起输入框并还原「替换」入口，半输入值一并清掉（纯前端态，无请求）
      const cancelBtn = e.target.closest("[data-sec-cancel]");
      if (cancelBtn) {
        const row = cancelBtn.closest(".env-row");
        const box = row ? row.querySelector(".env-secret-input") : null;
        if (box) {
          const input = box.querySelector("input");
          if (input) input.value = "";
          box.classList.add("hidden");
        }
        const replace = row ? row.querySelector("[data-sec-replace]") : null;
        if (replace) {
          replace.classList.remove("hidden");
          replace.focus();
        }
      }
    });
  }
  if ($envFilter) $envFilter.addEventListener("input", _applyEnvFilter);

  // 任意草稿控件输入/变更 → 刷新全局保存计数。算的是真实差异，无需排除
  // 清单：即时提交型控件（密钥框/订阅/通知模式等）不影响任何草稿源，天然计 0
  $settingsModal.addEventListener("input", _updateSaveButton);
  $settingsModal.addEventListener("change", _updateSaveButton);

  // 「插件」面板：逐插件开关（草稿态；保存时并入 PLUGINS 差异统一提交）+
  // 「清除本机插件启用与必选」恢复按钮（预期名单无法解析时的出口）：
  // 一次 PUT 双 null 原子清除 PLUGINS 与 PLUGINS_REQUIRED 两键，等价于
  // 按行「恢复默认」两次但单请求原子生效。坏值来自环境变量/项目 .env 时
  // 清暂存层救不了——错误文案已指引修正该来源，按钮不是那条路的解。
  if ($pluginsList) {
    $pluginsList.addEventListener("change", (e) => {
      const input = e.target.closest("input[data-plugin-toggle]");
      if (input) _onPluginToggle(input.dataset.pluginToggle, input.checked, input);
    });
    const clearBtn = document.getElementById("plugins-clear-staged");
    if (clearBtn) {
      clearBtn.addEventListener("click", async () => {
        if (clearBtn.disabled) return;
        if (!confirm("清除本机暂存的插件启用与必选名单？（恢复为默认值，重启生效；环境变量 / 项目 .env 的配置不受影响）")) return;
        clearBtn.disabled = true;
        try {
          // data-plugins-clear：请求体是原子双 null——一次请求同时清两键
          await putJson("/api/settings/env", { items: { PLUGINS: null, PLUGINS_REQUIRED: null } });
          showToast("本机插件启用与必选已清除（重启生效）", { type: "success", duration: 4000 });
          await loadEnvConfig();
        } catch (err) {
          console.error("Clear staged plugins error:", err);
          // 409（组合复检失败）逐条明示，与暂存失败同一套文案模式
          const issues = err && err.payload && err.payload.detail && err.payload.detail.issues;
          if (Array.isArray(issues) && issues.length) {
            showToast("无法清除：" + issues.map(i => i.plugin + "：" + i.detail).join("；"),
              { type: "error", duration: 8000 });
          } else {
            showToast("清除失败，请重试", { type: "error", duration: 6000 });
          }
        } finally {
          clearBtn.disabled = false;
        }
      });
    }
  }

  $settingsModal.addEventListener("click", (e) => {
    if (e.target === $settingsModal) closeSettingsModal();
  });
}

function bindSyncButtonEvents() {
  // 立即同步：接后端真实状态——409 提示已在同步；成功则等 items_updated SSE 事件
  // （payload.synced，或 120s 兜底超时）恢复按钮，不再假装转 2 秒
  $syncBtn.addEventListener("click", async () => {
    if ($syncBtn.disabled) return;
    try {
      // 保留裸 fetch：409（已在同步中）要按状态码分流成 info 提示而非错误，
      // reqJson 把所有非 2xx 抹平成同一个 Error，拿不回状态码（约定见 HTTP 单源段）。
      const res = await fetch("/api/sync", { method: "POST" });
      if (res.status === 409) {
        showToast("同步已在后台进行中，无需重复触发", { type: "info", duration: 4000 });
        return;
      }
      if (!res.ok) throw new Error("HTTP " + res.status);
      manualSyncWait = true;
      setSyncButton(true);
      if (syncWaitTimer) clearTimeout(syncWaitTimer);
      syncWaitTimer = setTimeout(() => {
        syncWaitTimer = null;
        manualSyncWait = false;
        setSyncButton(false);
        showToast("同步耗时较长，仍在后台进行中", { type: "info", duration: 4000 });
      }, 120000);
    } catch (err) {
      console.error("Sync error:", err);
      showToast("同步失败，请检查后端状态后重试", { type: "error", duration: 5000 });
    }
  });
}

function bindItemActionEvents() {
  // Item actions delegation
  $itemsContainer.addEventListener("click", (e) => {
    // 批量模式：折叠组 = 整组选择单元（点组头或代表卡任意位置切换整组）；
    // 逐条/单卡 = 单卡选择；勾选框自身走 change 事件
    if (batchMode) {
      const coll = e.target.closest(".group-collapsed");
      if (coll && coll.dataset.key) {
        if (e.target.closest(".batch-check")) return; // 勾选框：change 事件处理
        toggleGroupSelect(coll.dataset.key, coll);
        return;
      }
      const ghead = e.target.closest(".group-header");
      if (ghead && ghead.dataset.key) {
        if (e.target.closest(".batch-check")) return; // 勾选框：change 事件处理
        toggleGroupSelect(ghead.dataset.key, ghead);
        return;
      }
      const card = e.target.closest(".item-card");
      if (!card) return;
      if (e.target.closest(".batch-check")) return;
      toggleSelect(String(card.dataset.id), card);
      return;
    }

    // 类别标签 → 跳转到该分类视图（chip 样式暗示可点）
    const catChip = e.target.closest(".card-category");
    if (catChip && catChip.dataset.cat) {
      gotoCategory(catChip.dataset.cat);
      return;
    }

    // 主体名 → 打开主体时间线（折叠/逐条组头与单卡主体链接）
    const subjLink = e.target.closest(".subject-link");
    if (subjLink && subjLink.dataset.subject) {
      openSubjectTimeline(subjLink.dataset.subject);
      return;
    }

    // Image click → lightbox
    const imgBtn = e.target.closest(".card-img-btn");
    if (imgBtn) {
      const card = imgBtn.closest(".item-card");
      const srcs = Array.from(card.querySelectorAll(".card-img-btn img")).map(el => el.src);
      openLightbox(srcs, srcs.indexOf(imgBtn.querySelector("img").src));
      return;
    }

    const toggle = e.target.closest(".card-quote-toggle");
    if (toggle) {
      const card = toggle.closest(".item-card");
      const quote = card.querySelector(".card-quote");
      const isOpen = !quote.classList.contains("open");
      quote.classList.toggle("open");
      toggle.setAttribute("aria-expanded", String(isOpen));
      // 保留原标签：无原文的卡片标签是「查看上下文」，此前一律被改写成「原文引用」
      setQuoteToggleLabel(toggle, isOpen);

      // 展开状态记入视图状态，视图切换后恢复
      if (isOpen) currentExpandedIds.add(card.dataset.id);
      else currentExpandedIds.delete(card.dataset.id);

      if (isOpen) expandQuoteContext(card); // 首次展开才装载上下文
      return;
    }

    const btn = e.target.closest("button");
    if (!btn) return;

    // 折叠组入口：打开同主体浮层（按群块组头带 data-chat → 打开按群浮层）
    if (btn.classList.contains("group-more-btn")) {
      if (btn.dataset.chat) {
        openChatOverlay(btn.dataset.chat);
        return;
      }
      openGroupOverlay(btn.dataset.subject, btn.dataset.cat);
      return;
    }

    const card = btn.closest(".item-card");
    if (!card) return;

    if (handleRowAction(e, {
      rowOf: () => card,
      closeRowMenusOnMore: true, // 列表卡：开「⋯」时一并收起插件行内菜单（提醒等）
      copyItemOf: () => currentItems.find(x => String(x.id) === card.dataset.id),
      recatOption: (id, cat) => doRecategorize(id, cat),
      verify: (id, btn, row) => {
        const isActive = btn.classList.contains("active");
        const value = btn.classList.contains("btn-memo") ? (isActive ? 0 : 1) : (isActive ? 0 : -1);
        // 折叠组内的代表卡操作后重拉整组（组结构/代表卡可能变化）
        verifyItem(id, value, row, { refresh: !!row.closest(".group-collapsed") });
      },
    })) return;
  });
}

function bindLightboxEvents() {
  // Lightbox controls
  $lightboxClose.addEventListener("click", closeLightbox);
  $lightboxPrev.addEventListener("click", () => lightboxStep(-1));
  $lightboxNext.addEventListener("click", () => lightboxStep(1));
  $lightbox.addEventListener("click", (e) => {
    if (e.target === $lightbox) closeLightbox();
  });

  // 灯箱缩放：滚轮放大/缩小（围绕中心），双击复位
  $lightboxImg.addEventListener("wheel", (e) => {
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
    lightboxScale = Math.min(6, Math.max(1, lightboxScale * factor));
    if (lightboxScale === 1) { lightboxTx = 0; lightboxTy = 0; }
    applyLightboxTransform();
  }, { passive: false });
  $lightboxImg.addEventListener("dblclick", () => {
    lightboxScale = 1; lightboxTx = 0; lightboxTy = 0;
    applyLightboxTransform();
  });
  // 放大后拖拽平移
  $lightboxImg.addEventListener("mousedown", (e) => {
    if (lightboxScale <= 1) return;
    e.preventDefault();
    lightboxDrag = { startX: e.clientX, startY: e.clientY, tx: lightboxTx, ty: lightboxTy };
    if (e.pointerId !== undefined) $lightboxImg.setPointerCapture(e.pointerId);
    $lightboxImg.classList.add("dragging");
  });
  $lightboxImg.addEventListener("mousemove", (e) => {
    if (!lightboxDrag) return;
    lightboxTx = lightboxDrag.tx + (e.clientX - lightboxDrag.startX);
    lightboxTy = lightboxDrag.ty + (e.clientY - lightboxDrag.startY);
    applyLightboxTransform();
  });
  const endLightboxDrag = () => {
    lightboxDrag = null;
    $lightboxImg.classList.remove("dragging");
  };
  $lightboxImg.addEventListener("mouseup", endLightboxDrag);
  $lightboxImg.addEventListener("mouseleave", endLightboxDrag);
}

function bindCollapseToggleEvents() {
  // Collapse toggle（按主体/按群聊/逐条三态分段控制，状态存 localStorage）
  $collapseToggle.addEventListener("click", (e) => {
    const segBtn = e.target.closest(".seg-btn");
    if (!segBtn) return;
    const wantMode = segBtn.dataset.mode;
    if (!wantMode || wantMode === listMode) return;
    listMode = wantMode;
    lsSet("briefdesk.listMode", listMode);
    updateCollapseToggle(); // 立即同步按钮选中态（不依赖渲染路径，空视图/异常时也即时响应）
    animateOnNextRender = true; // 模式切换 → 列表错落浮现
    renderItems(viewSourceItems, { full: true });
  });
}

function bindGroupOverlayEvents() {
  // Group overlay（同主体卡片浮层）
  document.getElementById("group-overlay-close").addEventListener("click", closeGroupOverlay);
  $groupOverlay.addEventListener("click", (e) => {
    if (e.target === $groupOverlay) {
      closeGroupOverlay();
      return;
    }
    // 类别标签 → 关闭浮层并跳转到该分类
    const catChip = e.target.closest(".card-category");
    if (catChip && catChip.dataset.cat) {
      closeGroupOverlay();
      gotoCategory(catChip.dataset.cat);
      return;
    }
    // 图片 → 放大查看
    const imgBtn = e.target.closest(".card-img-btn");
    if (imgBtn) {
      const row = imgBtn.closest(".ov-row");
      const srcs = Array.from(row.querySelectorAll(".card-img-btn img")).map(el => el.src);
      openLightbox(srcs, srcs.indexOf(imgBtn.querySelector("img").src));
      return;
    }
    const btn = e.target.closest("button");
    if (btn) {
      handleRowAction(e, {
        rowOf: (b) => b.closest(".ov-row"),
        closeRowMenusOnMore: false, // 浮层：开「⋯」只收起同类菜单，插件菜单不动
        copyItemOf: (row) => currentItems.find(x => String(x.id) === row.dataset.id),
        recatOption: (id, cat) => doRecategorize(id, cat),
        verify: (id, btn, row) => {
          const isMemo = row.classList.contains("memo");
          const isIgnored = row.classList.contains("ignored");
          const value = btn.classList.contains("btn-memo") ? (isMemo ? 0 : 1) : (isIgnored ? 0 : -1);
          // 浮层内连续处理：仅本地更新该行，不关浮层、不整页重拉；
          // 主列表在浮层关闭时一次性收敛
          verifyItem(id, value, row, { overlay: true });
        },
      });
      return;
    }
    // 点行主体区展开/收起完整内容（原文引用/图片/上下文）
    // isOpen = 切换前详情是否已展开；!isOpen 即"本次点击是展开动作"
    const row = e.target.closest(".ov-row");
    if (!row) return;
    toggleRowDetail(row, overlayExpandedIds);
  });

  // 浮层滚动位置记忆（按主体）
  $groupOverlayContent.addEventListener("scroll", () => {
    if (overlayKey) overlayScrolls.set(overlayKey, $groupOverlayContent.scrollTop || 0);
  });
}

function bindEscapeEvents() {
  // ── Esc 统一关闭：灯箱 → 快捷键帮助 → 批量确认 → 同主体浮层 → 时间线 → 插件浮层（日历等）→ 设置弹窗 → 状态面板 → 搜索历史 → 清空搜索 ──
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!$lightbox.classList.contains("hidden")) { closeLightbox(); return; }
    if (!$kbHelpModal.classList.contains("hidden")) { closeKbHelp(); return; }
    if (!$batchConfirmModal.classList.contains("hidden")) { closeBatchConfirm(); return; }
    if (!$groupOverlay.classList.contains("hidden")) { closeGroupOverlay(); return; }
    if (!$timelineModal.classList.contains("hidden")) { closeSubjectTimeline(); return; }
    if (consumePluginEsc()) return; // 插件视图浮层（calendar 详情/当日事件）优先于设置弹窗
    if (!$onboardModal.classList.contains("hidden")) { closeOnboarding({ skip: true }); return; }
    if (batchMode) { exitBatchMode(); return; } // 批量模式：Esc 先退批量（确认弹窗已在上面处理）
    if (!$settingsModal.classList.contains("hidden")) { closeSettingsModal(); return; }
    if (!$statusPopover.classList.contains("hidden")) { closeStatusPanel(); return; }
    if (!$searchHistoryDropdown.classList.contains("hidden")) { renderSearchHistoryDropdown(false); return; }
    if (document.activeElement === $itemSearch && $itemSearch.value) {
      $itemSearch.value = "";
      applySearch("");
    }
  });
}

function bindKbShortcutEvents() {
  // ── 键盘快捷键（j/k 导航、m/i/u/c/Enter 操作、/ 搜索、? 帮助）──
  document.addEventListener("keydown", handleKbShortcut);
  const $kbHelpClose = document.getElementById("kb-help-close");
  if ($kbHelpClose) $kbHelpClose.addEventListener("click", closeKbHelp);
  const $kbHelpBtn = document.getElementById("kb-help-btn");
  if ($kbHelpBtn) $kbHelpBtn.addEventListener("click", openKbHelp);
}

function bindHashRouteEvents() {
  // ── Hash 路由：前进/后退或手动改地址栏时同步视图 ──
  window.addEventListener("hashchange", () => {
    const v = parseHash();
    // 主体时间线
    if (v && v.subject) {
      if (!timeline || timeline.subject !== v.subject) {
        openSubjectTimeline(v.subject, { syncHash: false });
      }
      return;
    }
    if (timeline) closeSubjectTimeline({ syncHash: false });
    // 插件视图（calendar 等）：匹配 hash → 通知进入；其它/空 hash → 通知退出
    if (v && v.view) { notifyPluginViews("hash", v); return; }
    notifyPluginViews("hash", null);
    // 列表视图
    if (v) {
      applyHashView(v);
    } else {
      // 清空走 clearSearch()：与其余退出搜索路径同一条同步链（含 body.searching
      // 摘牌与防抖计时器清理），避免浏览器后退后搜索框已空、导航仍「已停用」。
      clearSearch();
      currentCategory = "全部";
      currentVerified = "unverified";
      updateActiveNav();
    }
    fetchData();
  });
}

function bindStatusRetryEvents() {
  // 连接失败时的"重试"按钮（status-text 由 updateStatus 频繁重写，事件委托在容器上）
  $statusText.addEventListener("click", (e) => {
    if (e.target.closest(".status-retry")) fetchData();
  });
}

function bindAboutPanelEvents() {
  // ── 数据导出（关于面板）──
  const $exportItems = document.getElementById("export-items-btn");
  const $exportRecat = document.getElementById("export-recat-btn");
  if ($exportItems) $exportItems.addEventListener("click", () => {
    const query = makeItemQuery(); // 复用当前筛选条件
    downloadExport("/api/export/items?" + itemPageParams(query, 0).toString());
  });
  if ($exportRecat) $exportRecat.addEventListener("click", () => {
    downloadExport("/api/export/recat-samples?format=jsonl");
  });

  // ── 数据备份 / 恢复（关于面板）──
  const $backupBtn = document.getElementById("backup-download");
  const $restoreBtn = document.getElementById("restore-upload");
  const $restoreFile = document.getElementById("restore-file");
  if ($backupBtn) $backupBtn.addEventListener("click", () => downloadExport("/api/backup"));
  if ($restoreBtn && $restoreFile) $restoreBtn.addEventListener("click", () => $restoreFile.click());
  if ($restoreFile) $restoreFile.addEventListener("change", async (e) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = ""; // 允许再次选择同一文件
    if (!f) return;
    if (!window.confirm("将用所选备份替换当前数据（上传校验通过后，重启应用生效）。\n确定继续？")) return;
    const fd = new FormData();
    fd.append("file", f);
    try {
      // 保留裸 fetch：multipart/FormData 上传，reqJson 只处理 JSON 请求体
      const res = await fetch("/api/restore", { method: "POST", body: fd });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast("恢复失败：" + (data.detail || ("HTTP " + res.status)), { type: "error", duration: 6000 });
        return;
      }
      showToast(data.message || "校验通过，重启后生效", { type: "success", duration: 6000 });
    } catch (err) {
      console.error("Restore error:", err);
      showToast("恢复上传失败，请重试", { type: "error", duration: 5000 });
    }
  });
}

function bindOnboardingEvents() {
  // ── 首次使用向导：按钮与步骤流转 ──
  const $onbSkip = document.getElementById("onboard-skip");
  const $onb1Next = document.getElementById("onboard-1-next");
  const $onb2Back = document.getElementById("onboard-2-back");
  const $onb2Next = document.getElementById("onboard-2-next");
  const $onb3Back = document.getElementById("onboard-3-back");
  const $onb3Start = document.getElementById("onboard-3-start");
  if ($onbSkip) $onbSkip.addEventListener("click", () => closeOnboarding({ skip: true }));
  if ($onb1Next) $onb1Next.addEventListener("click", () => {
    renderOnboardSessions();
    showOnboardStep(2);
  });
  if ($onb2Back) $onb2Back.addEventListener("click", () => showOnboardStep(1));
  if ($onb2Next) $onb2Next.addEventListener("click", async () => {
    const btn = $onb2Next;
    btn.disabled = true; btn.textContent = "保存中...";
    const { fail } = await saveOnboardSessions();
    btn.disabled = false; btn.textContent = "保存并继续";
    if (fail) showToast("部分会话保存失败，可稍后在设置中重试", { type: "error", duration: 5000 });
    fillOnboardBackfill(); // step3 回填窗口显示当前 BACKFILL_HOURS（config）
    showOnboardStep(3);
  });
  if ($onb3Back) $onb3Back.addEventListener("click", () => showOnboardStep(2));
  if ($onb3Start) $onb3Start.addEventListener("click", async () => {
    const btn = $onb3Start;
    btn.disabled = true; btn.textContent = "同步中...";
    try { await postJson("/api/sync"); } catch { /* 已触发同步 */ }
    // 轮询等待同步结束（syncing=false）；超时 60s 仍关闭（同步在后台继续）
    const t0 = Date.now();
    while (Date.now() - t0 < 60000) {
      await new Promise(r => setTimeout(r, 1500));
      try {
        if (!(await getJson("/api/status")).syncing) break;
      } catch { break; }
    }
    btn.disabled = false;
    markOnboarded(); // 完整走完向导（无论是否启用会话）都标记完成，避免刷新后向导重现
    closeOnboarding(); // 不跳过：刷新主列表
  });

  // 向导 step2 会话筛选（与设置「群聊筛选」同规则、独立状态）
  onboardFilter.bindEvents();

  // 向导 step2 全选框：仅作用于当前可见会话，不调 API；保存时统一应用
  if ($onboardSessionList) $onboardSessionList.addEventListener("change", (e) => {
    const cb = e.target.closest("input[type=checkbox]");
    if (!cb) return;
    if (cb.id === "onboard-select-all") {
      const check = cb.checked;
      $onboardSessionList.querySelectorAll("input[data-session-id]").forEach(one => {
        const row = one.closest(".session-row");
        if (row && row.style.display !== "none") one.checked = check;
      });
    }
    onboardFilter.updateSelectAll();
  });
}

function bindNewItemsBarEvents() {
  // 新消息浮条：点击滚动回顶部并确认新卡片
  $newItemsBarBtn.addEventListener("click", () => {
    confirmNewItems();
    const scroller = document.scrollingElement || document.documentElement;
    scroller.scrollTo({ top: 0, behavior: "smooth" });
  });
  // "现在不处理"选项：× 仅收起浮条，保留 card-new 高亮与计数（用户控制权）
  const $newItemsBarDismiss = document.getElementById("new-items-bar-dismiss");
  if ($newItemsBarDismiss) $newItemsBarDismiss.addEventListener("click", dismissNewItemsBar);

  // 滚动到顶部附近 → 自动确认新卡片；滚离顶部且有未确认新卡片 → 重新显示浮条
  // （实际滚动容器是文档根：.main-layout 仅 min-height，内容高时由页面整体滚动）
  window.addEventListener("scroll", () => {
    if (!newItemIds.size) return;
    const top = (document.scrollingElement && document.scrollingElement.scrollTop) || 0;
    if (top < 150) confirmNewItems();
    else updateNewItemsBar();
  });
}

function bindFilterBarEvents() {
  // 搜索过滤条：类别 chips + 时间范围
  $filterBar.addEventListener("click", (e) => {
    const chip = e.target.closest(".filter-chip");
    if (!chip) return;
    searchFilterCat = chip.dataset.cat === "全部类别" ? "" : chip.dataset.cat;
    fetchData();
  });
  $filterBar.addEventListener("change", (e) => {
    if (e.target.classList.contains("filter-group")) {
      searchFilterGroup = e.target.value;
      fetchData();
    } else if (e.target.classList.contains("filter-range")) {
      searchFilterRange = e.target.value;
      fetchData();
    }
  });
}

function bindSubsLinkEvents() {
  // ── 订阅入口：以全部启用关键词发起跨分类搜索 ──
  $subsLink.addEventListener("click", (e) => {
    e.preventDefault();
    const kws = enabledSubKeywords();
    if (!kws) {
      showToast("尚未设置订阅关键词，可在设置中添加", { type: "info", duration: 4000 });
      return;
    }
    $itemSearch.value = kws;
    applySearch(kws);
  });
}

function bindStatusPanelEvents() {
  // ── 状态指示器：点击展开运行状态详情面板 ──
  $statusIndicator.addEventListener("click", (e) => {
    if (e.target.closest(".status-retry")) return; // 重试按钮不触发面板
    e.stopPropagation();
    if (!$statusPopover.classList.contains("hidden")) { closeStatusPanel(); return; }
    openStatusPanel();
  });
  $statusIndicator.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openStatusPanel(); }
  });
  document.addEventListener("click", (e) => {
    if ($statusPopover.classList.contains("hidden")) return;
    if (!e.target.closest("#status-popover") && !e.target.closest("#status-indicator")) closeStatusPanel();
  });
}

function bindBatchEvents() {
  // ── 批量操作控制 ──
  $batchToggle.addEventListener("click", () => {
    if (batchMode) exitBatchMode(); else enterBatchMode();
  });
  $batchExit.addEventListener("click", exitBatchMode);
  $batchMemo.addEventListener("click", () => batchApply("memo"));
  $batchIgnore.addEventListener("click", () => batchApply("ignore"));
  $batchUnverify.addEventListener("click", () => batchApply("unverify"));
  $batchDelete.addEventListener("click", openBatchConfirm);
  $batchSelectAll.addEventListener("click", toggleSelectAll);
  $batchConfirmDelete.addEventListener("click", () => batchApply("delete"));
  $batchConfirmCancel.addEventListener("click", closeBatchConfirm);
  $batchConfirmModal.addEventListener("click", (e) => {
    if (e.target === $batchConfirmModal) closeBatchConfirm();
  });

  // 批量模式：勾选框变更（折叠组 → 整组切换；逐条组头 → 整组切换；单卡 → 单卡）
  $itemsContainer.addEventListener("change", (e) => {
    if (!e.target.matches(".batch-check input")) return;
    const coll = e.target.closest(".group-collapsed");
    if (coll && coll.dataset.key) {
      toggleGroupSelect(coll.dataset.key, coll);
      return;
    }
    const ghead = e.target.closest(".group-header");
    if (ghead && ghead.dataset.key) {
      toggleGroupSelect(ghead.dataset.key, ghead);
      return;
    }
    const card = e.target.closest(".item-card");
    if (!card) return;
    const id = card.dataset.id;
    if (e.target.checked) selectedIds.add(id); else selectedIds.delete(id);
    card.classList.toggle("selected", e.target.checked);
    syncBatchGroupStates(); // 成员卡变化会联动组头半选态
    updateBatchBar();
  });
}

function bindQuoteExpandEvents() {
  // ── 原文引用折叠/展开（主列表/浮层/时间线通用）──
  // 折叠态由 .quote-text.is-collapsed 单一状态类控制（CSS 显隐 preview/full），
  // 避免多个 hidden class 切换不一致导致的"点击无效"。
  document.addEventListener("click", (e) => {
    const btn = e.target.closest(".quote-expand-btn");
    if (!btn) return;
    const root = btn.closest(".item-card, .ov-row");
    if (!root) return;
    const qt = root.querySelector(".quote-text");
    const preview = root.querySelector(".quote-preview");
    const full = root.querySelector(".quote-full");
    if (!qt || !preview || !full) return;
    const id = btn.dataset.id;
    const expanding = qt.classList.contains("is-collapsed");
    qt.classList.toggle("is-collapsed", !expanding);
    btn.textContent = expanding ? btn.dataset.labelExpanded : btn.dataset.labelCollapsed;
    if (expanding) quoteExpandedIds.add(id); else quoteExpandedIds.delete(id);
  });
}

function bindMoreMenuEvents() {
  // ── 「⋯」菜单：点击其它区域关闭；插件行内菜单（提醒等）一并委托 ──
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".btn-more") && !e.target.closest(".card-more-menu")) {
      document.querySelectorAll(".card-more-menu").forEach(m => m.classList.add("hidden"));
    }
    closeItemRowMenus(e);
  });
}

function bindPreferenceEvents() {
  // ── 外观模式切换（立即生效并持久化）──
  $themeToggle.addEventListener("click", (e) => {
    const chip = e.target.closest(".filter-chip");
    if (!chip || !chip.dataset.mode) return;
    lsSet("briefdesk.theme", chip.dataset.mode);
    applyTheme();
  });

  // ── 桌面通知模式（立即生效并持久化；授权在切换时请求）──
  $notifyMode.addEventListener("change", () => {
    const mode = $notifyMode.value;
    lsSet("briefdesk.notifyMode", mode);
    notifyMode = mode;
    if (mode !== "off" && "Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().then((p) => {
        if (p === "denied") {
          $notifyMode.value = "off";
          lsSet("briefdesk.notifyMode", "off");
          notifyMode = "off";
          showToast("通知权限被拒绝，请在浏览器设置中开启", { type: "error", duration: 6000 });
        }
      });
    }
  });
}

function bindKeywordListEvents() {
  // ── 关键词订阅 / 降噪黑名单（同一套添加·启停·删除，均立即生效并持久化）──
  subsList.bindEvents();
  blockList.bindEvents();

  // 隐藏已截止开关（持久化 + 重渲染）
  $hideExpiredToggle.addEventListener("click", () => {
    hideExpired = !hideExpired;
    lsSet("briefdesk.hideExpired", hideExpired ? "1" : "0");
    $hideExpiredToggle.classList.toggle("active", hideExpired);
    $hideExpiredToggle.setAttribute("aria-pressed", String(hideExpired));
    fetchData();
  });
}

function bindTimelineEvents() {
  // ── 主体时间线浮层 ──
  document.getElementById("timeline-close").addEventListener("click", () => closeSubjectTimeline());
  $timelineModal.addEventListener("click", (e) => {
    if (e.target === $timelineModal) {
      closeSubjectTimeline();
      return;
    }
    const catChip = e.target.closest(".card-category");
    if (catChip && catChip.dataset.cat) {
      closeSubjectTimeline();
      gotoCategory(catChip.dataset.cat);
      return;
    }
    const imgBtn = e.target.closest(".card-img-btn");
    if (imgBtn) {
      const row = imgBtn.closest(".tl-row");
      const srcs = Array.from(row.querySelectorAll(".card-img-btn img")).map(el => el.src);
      openLightbox(srcs, srcs.indexOf(imgBtn.querySelector("img").src));
      return;
    }
    const btn = e.target.closest("button");
    if (btn) {
      handleRowAction(e, {
        rowOf: (b) => b.closest(".tl-row"),
        closeRowMenusOnMore: false, // 时间线：开「⋯」只收起同类菜单，插件菜单不动
        copyItemOf: (row) => (timeline ? timeline.items : []).find(x => String(x.id) === row.dataset.id),
        recatOption: (id, cat) => { doRecategorize(id, cat); if (timeline) loadTimelinePage(); },
        verify: (id, btn, row) => {
          const isMemo = row.classList.contains("memo");
          const isIgnored = row.classList.contains("ignored");
          const value = btn.classList.contains("btn-memo") ? (isMemo ? 0 : 1) : (isIgnored ? 0 : -1);
          timelineVerify(id, value, row);
        },
      });
      return;
    }
    // 点行主体区展开/收起详情
    const row = e.target.closest(".tl-row");
    if (!row) return;
    toggleRowDetail(row, timeline.expandedIds);
  });

  // 组浮层标题 → 主体时间线（关闭组浮层后打开）
  $groupOverlayTitle.addEventListener("click", (e) => {
    const subj = $groupOverlayTitle.dataset.subject;
    if (!subj) return;
    closeGroupOverlay();
    openSubjectTimeline(subj);
  });
}

// ── Sidebar Search ──
const SEARCH_HISTORY_MAX = 10;
const $searchHistoryDropdown = document.getElementById("search-history-dropdown");

function loadSearchHistory() {
  const saved = lsGetJson("briefdesk.searchHistory", []);
  searchHistory = Array.isArray(saved) ? saved.filter(t => typeof t === "string" && t.trim()).slice(0, SEARCH_HISTORY_MAX) : [];
}

function saveSearchHistory() {
  lsSetJson("briefdesk.searchHistory", searchHistory);
}

function addSearchHistory(term) {
  const t = (term || "").trim();
  if (!t) return;
  searchHistory = [t].concat(searchHistory.filter(x => x !== t)).slice(0, SEARCH_HISTORY_MAX);
  saveSearchHistory();
}

function renderSearchHistoryDropdown(show) {
  // 仅当输入框为空且聚焦时展示历史（有输入时是普通搜索模式）
  const visible = !!show && !$itemSearch.value && searchHistory.length > 0;
  $searchHistoryDropdown.classList.toggle("hidden", !visible);
  if (!visible) return;
  searchHistIndex = -1;
  $searchHistoryDropdown.innerHTML =
    '<div class="search-history-head">搜索历史<button type="button" id="search-history-clear" class="search-history-clear">清除</button></div>' +
    searchHistory.map((t, i) =>
      `<button type="button" class="search-history-item" data-index="${i}" title="搜索「${escAttr(t)}」">${esc(t)}</button>`
    ).join("");
  const clearBtn = document.getElementById("search-history-clear");
  if (clearBtn) clearBtn.addEventListener("click", () => {
    searchHistory = [];
    saveSearchHistory();
    renderSearchHistoryDropdown(true);
  });
}

// `body.searching` 是「分类导航停用」的唯一开关，必须与 currentSearch 同真假。
// 会改 currentSearch 的只有三处——applySearch / clearSearch / applyHashView——
// 全部经本函数同步。此前只有 applySearch 切换它：clearSearch()（备忘录/已忽略/
// 分类入口等退出路径）与 applyHashView（hash 恢复）清空搜索后不摘牌，导航停在
// 「已停用」且 pointer-events:none，搜索框却已是空的，侧栏整段无法操作。
function updateSearchingClass() {
  document.body.classList.toggle("searching", !!currentSearch);
}

function applySearch(term) {
  exitPluginViews(); // 搜索 → 列表视图（退出插件视图）
  const hadTerm = !!currentSearch;
  if (term && !hadTerm) {
    preSearchCategory = currentCategory;
    searchFilterCat = "";      // 新一次搜索：重置本地过滤
    searchFilterRange = "";
    searchFilterGroup = "";
  }
  currentSearch = term;
  // 搜索态全局标记：侧栏分类导航禁用并给说明。此前导航可点且第一步就
  // clearSearch()——点击侧栏会静默丢弃整个搜索，且与过滤条同名 chip 语义相反。
  updateSearchingClass();
  if (term) {
    // 搜索跨全部分类
    currentCategory = "全部";
    addSearchHistory(term); // 用户主动搜索才记历史
  } else if (hadTerm) {
    // 清空搜索后恢复之前浏览的分类；哈希恢复路径可能未记录分类（空串）→ 兜底"全部"
    currentCategory = preSearchCategory || "全部";
  }
  $itemSearchClear.classList.toggle("hidden", !term);
  updateActiveNav();
  syncHash();
  fetchData();
}

function clearSearch() {
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = null;
  }
  $itemSearch.value = "";
  currentSearch = "";
  preSearchCategory = "";
  searchFilterCat = "";
  searchFilterRange = "";
  searchFilterGroup = "";
  $itemSearchClear.classList.add("hidden");
  updateSearchingClass(); // 退出搜索路径必须同步摘牌，否则导航停在「已停用」
}

// ── 点类别标签跳转到该分类视图（单源）──
// 主列表卡片、组浮层行、主体时间线行、calendar 详情浮层四处的类别标签都可点，
// 落到同一套动作：清搜索 → 切分类 → 回「未处理」→ 同步导航态/hash → 重拉。
// 各处的「先关掉自己」（closeGroupOverlay / closeSubjectTimeline / closeCalDetail
// 等）留在调用点，因为关什么只有调用点知道。
// 写成 function 声明供插件前端复用（见文件头的全局形态约定）：calendar 原先直接改
// 核心的 currentCategory / currentVerified 两个模块级 let，这层耦合没有任何守卫
// 兜底（改名只在用户点到日历里的类别标签时才炸），改为经此入口。
function gotoCategory(cat) {
  if (!cat) return;
  clearSearch();
  currentCategory = cat;
  currentVerified = "unverified";
  updateActiveNav();
  syncHash();
  fetchData();
}

function connectRealtimeStream() {
  if (stream) {
    stream.close();
    stream = null;
  }

  stream = new EventSource("/api/stream");
  // 连接成功即复位退避（下次断开从 2s 重新开始），并恢复状态栏常规文案
  // （断线期间被「实时推送已断开」占位）
  stream.addEventListener("open", () => {
    sseBackoffMs = 2000;
    updateStatus(lastStatusInfo || {});
  });

  stream.addEventListener("items_updated", (ev) => {
    // 同步完成事件（payload {"synced":true}）：恢复同步按钮；手动触发时给完成提示
    try {
      const payload = JSON.parse(ev.data || "{}");
      if (payload.synced) {
        const wasManual = manualSyncWait;
        manualSyncWait = false;
        if (syncWaitTimer) { clearTimeout(syncWaitTimer); syncWaitTimer = null; }
        setSyncButton(false);
        if (wasManual) showToast("同步完成", { type: "success", duration: 2500 });
      }
    } catch { /* 非 JSON 负载忽略 */ }
    if (streamRefreshDebounceTimer) return;
    streamRefreshDebounceTimer = setTimeout(() => {
      streamRefreshDebounceTimer = null;
      fetchData();
    }, 200);
  });

  // 同步进度：新增消息数（含处理中的实时消息）；突发收尾短暂展示后淡出
  stream.addEventListener("sync_progress", (ev) => {
    try { renderSyncProgress(JSON.parse(ev.data || "{}")); } catch { /* 忽略 */ }
  });

  // 公告：嵌入不可用等持续条件（后端条件解除自动撤销，前端即时刷新）
  stream.addEventListener("announcements_updated", (ev) => {
    try { onAnnouncementsPushed((JSON.parse(ev.data || "{}")).announcements || []); } catch { /* 忽略 */ }
  });

  stream.addEventListener("error", () => {
    if (stream) {
      stream.close();
      stream = null;
    }
    if (streamReconnectTimer) return;
    // 断线可见性：静默重连会让界面退化成长间隔兜底轮询而
    // 用户毫不知情；状态栏明示，重连成功的 open 事件复位
    $statusText.classList.remove("hidden");
    $statusText.innerHTML = '实时推送已断开，重连中…';
    streamReconnectTimer = setTimeout(() => {
      streamReconnectTimer = null;
      connectRealtimeStream();
    }, sseBackoffMs);
    sseBackoffMs = Math.min(sseBackoffMs * 2, 30000);
  });
}

// ── Fetch ──
// total/groups 是当前完整查询的服务端计数（不受已加载页数影响）；
// chatGroups 是按群模式渲染时由前端统计的来源群数（口径=已加载卡片，后端无对应计数）
let viewCounts = { total: 0, groups: 0, chatGroups: 0 };

// 消费 /api/items 响应中的侧边栏/颜色/状态数据（fetchData 正常路径与
// 日历模式补拉共用；先设 catColor 再 renderNav——图标派生依赖颜色）
function applySidebarData(data) {
  catColor = new Map((data.allCategories || []).map(c => [c.name, c.color]));
  if (typeof data.totalCount === "number") viewCounts.total = data.totalCount;
  if (typeof data.groupCount === "number") viewCounts.groups = data.groupCount;
  updateStatus(data.status);
  restoreSyncProgress(data.status && data.status.syncProgress);
  renderNav(data.categories, data.ignoredCount, data.memoCount);
}

// 插件视图（如日历）模式下补拉侧边栏/颜色数据（/api/items 的 limit=1 变体，
// 只消费侧边栏字段，不渲染列表）：修复刷新插件视图 hash 时侧边栏空白、
// 视图 chip 颜色丢失。数据就绪后通知各插件视图（sidebarReady）自行重渲染。
async function fetchSidebarData() {
  try {
    applySidebarData(await getJson("/api/items?verified=unverified&limit=1"));
    // 颜色/计数就绪后通知插件视图重渲染（用缓存数据，不重复请求）：
    // 修复视图先于侧边栏数据返回时 chip 无色的竞态（两种到达顺序均安全）
    notifyPluginViews("sidebarReady");
  } catch { /* 忽略：插件视图主体不受影响 */ }
}

function itemQueryKeyNow() {
  return JSON.stringify([
    currentCategory,
    currentVerified,
    currentSearch,
    searchFilterCat,
    searchFilterGroup,
    searchFilterRange,
    hideExpired,
  ]);
}

function makeItemQuery() {
  const ranges = { "1d": 86400, "3d": 259200, "7d": 604800 };
  const rangeSeconds = currentSearch ? ranges[searchFilterRange] : 0;
  return {
    key: itemQueryKeyNow(),
    category: currentSearch ? searchFilterCat : (currentCategory === "全部" ? "" : currentCategory),
    verified: currentVerified,
    q: currentSearch,
    sourceGroup: currentSearch ? searchFilterGroup : "",
    minMsgTime: rangeSeconds ? Math.floor(Date.now() / 1000 - rangeSeconds) : 0,
    hideExpired: hideExpired,
    filterNow: "",
  };
}

function itemPageParams(query, offset) {
  const params = new URLSearchParams();
  if (query.category) params.set("category", query.category);
  params.set("verified", query.verified);
  if (query.q) params.set("q", query.q);
  if (query.sourceGroup) params.set("sourceGroup", query.sourceGroup);
  if (query.minMsgTime) params.set("minMsgTime", String(query.minMsgTime));
  if (query.hideExpired) params.set("hideExpired", "true");
  if (query.hideExpired && query.filterNow) params.set("filterNow", query.filterNow);
  params.set("limit", String(PAGE_SIZE));
  params.set("offset", String(offset));
  return params;
}

async function requestItemPage(query, offset) {
  return getJson(`/api/items?${itemPageParams(query, offset)}`);
}

function appendUniqueItems(target, incoming, seen) {
  for (const item of (incoming || [])) {
    const id = String(item.id);
    if (seen.has(id)) continue;
    seen.add(id);
    target.push(item);
  }
}

async function fetchData() {
  if (consumePluginRefresh()) return; // 插件视图活跃（日历等）：委派视图自刷新
  const seq = ++fetchSeq;
  $emptyState.classList.add("hidden");
  $filteredEmptyState.classList.add("hidden");

  const query = makeItemQuery();
  const queryChanged = query.key !== lastQueryKey;
  const targetPages = queryChanged ? 1 : Math.max(1, loadedPageCount);
  const isFull = queryChanged;
  listRefreshing = true;
  if (queryChanged) {
    hasMore = false;
    activeItemQuery = null;
  }
  updateLoadMore();

  try {
    const data = await requestItemPage(query, 0);
    if (seq !== fetchSeq) return; // Discard stale response

    // 同步完成 → 应用挂起的设置变更（syncing 已复位为 false）
    if (pendingChanges && !data.status.syncing) {
      const ops = pendingChanges;
      pendingChanges = null;
      try {
        await runSettingsOps(ops);
        // 应用后若设置弹窗打开，重载草稿与服务端对齐，
        // 否则弹窗内基于应用前快照的过期草稿二次保存会 409 冲突
        if (!$settingsModal.classList.contains("hidden")) {
          await loadCategories();
          await loadSessions();
        }
        fetchData(); // 应用后刷新界面（计数/卡片/侧边栏）
        return;
      } catch (err) {
        console.error("Apply pending settings error:", err);
        showToast("同步后应用设置失败，请重新在设置中保存", { type: "error", duration: 6000 });
        // 重载草稿对齐服务端真相，避免重复应用已成功的操作
        await loadCategories();
        await loadSessions();
      }
    }

    // 守卫：当前选中类别已从服务器消失（被删/改名/停用，如另一标签页操作）→ 重置为全部。
    // categories 只含"有未审核卡片"的类别（供侧边栏计数），缺项 ≠ 类别不存在；
    // allCategories（启用类别全集，含 0 卡片）才是存在性与颜色的权威。
    if (currentCategory !== "全部" && !(data.allCategories || []).some(c => c.name === currentCategory)) {
      currentCategory = "全部";
      syncHash();
      return fetchData(); // 旧类别已删/改名/停用 → 重新拉取全部；fetchSeq 守卫丢弃旧响应
    }
    if (currentSearch && searchFilterCat
      && !(data.allCategories || []).some(c => c.name === searchFilterCat)) {
      searchFilterCat = "";
      return fetchData();
    }

    const loaded = [];
    const seen = new Set();
    appendUniqueItems(loaded, data.items, seen);
    let pagesFetched = 1;
    let pageData = data;
    let offset = Number.isInteger(data.nextOffset) ? data.nextOffset : loaded.length;
    if (query.hideExpired && typeof data.filterNow === "string" && data.filterNow) {
      query.filterNow = data.filterNow;
    }

    // 自动刷新保留用户已加载的页数：从第一页重新获取相同页数，确保新增、
    // 删除和跨页分组都以当前服务端结果为准。
    while (pagesFetched < targetPages && pageData.hasMore) {
      pageData = await requestItemPage(query, offset);
      if (seq !== fetchSeq) return;
      appendUniqueItems(loaded, pageData.items, seen);
      const fallbackOffset = offset + (pageData.items || []).length;
      offset = Number.isInteger(pageData.nextOffset) ? pageData.nextOffset : fallbackOffset;
      pagesFetched += 1;
    }

    // 全部目标页成功后再原子更新列表状态，避免刷新中途失败留下半套数据。
    applySidebarData(data);
    renderStatusBanner(data.status);
    renderAnnouncements(data.status && data.status.announcements);
    hasMore = !!pageData.hasMore;
    nextOffset = offset;
    loadedPageCount = pagesFetched;
    activeItemQuery = query;
    lastQueryKey = query.key;
    searchCats = currentSearch ? (data.allCategories || []) : [];
    searchGroups = currentSearch ? (data.sourceGroups || []) : [];
    viewSourceItems = loaded;

    renderItems(loaded, { full: isFull });
    renderFilterBar();
  } catch (err) {
    if (seq !== fetchSeq) return; // 过期请求的失败不覆盖最新状态
    console.error("Fetch error:", err);
    $statusIndicator.className = "status offline";
    $statusText.innerHTML = '连接失败 <button type="button" class="status-retry">重试</button>';
    renderStatusBanner({ lastError: "无法连接服务器，请确认应用仍在运行（python main.py）" });
    // 骨架屏只在 renderItems() 里被隐藏，而失败路径不会走到那里：
    // 首屏请求失败时三张骨架卡会永久脉冲，看起来像"一直在加载"而非"加载失败"。
    // 仅在列表还没有任何内容时替换为失败态，避免抹掉已经渲染好的旧数据。
    $loadingState.classList.add("hidden");
    if (!$itemsContainer.querySelector(".item-card, .group-block")) {
      $emptyState.innerHTML =
        '<p>无法连接服务器</p>' +
        '<p class="text-muted">请确认应用仍在运行（python main.py），然后重试。</p>' +
        '<button type="button" class="reset-filter-link" id="fetch-retry-btn">重试</button>';
      $emptyState.classList.remove("hidden");
      const retry = document.getElementById("fetch-retry-btn");
      if (retry) retry.addEventListener("click", () => {
        $emptyState.classList.add("hidden");
        $loadingState.classList.remove("hidden");
        fetchData();
      });
    }
  } finally {
    if (seq === fetchSeq) {
      listRefreshing = false;
      updateLoadMore();
    }
  }
}

// ── Render Nav ──
const _CAT_ICONS = {
  "全部": "/icons/layout-grid.svg",
  "活动通知": "/icons/calendar.svg",
  "社团招新": "/icons/users.svg",
  "学术": "/icons/book.svg",
  "交易": "/icons/arrow-left-right.svg",
  "实习": "/icons/clock.svg",
};

function renderNav(categories, ignoredCount, memoCount) {
  let html = "";
  for (const cat of categories) {
    const isActive = !currentSearch && cat.key === currentCategory && currentVerified === "unverified";
    // 图标：硬编码默认五类 → 按类别颜色从预设色板映射（自定义/改名类别）→ 空
    const icon = _CAT_ICONS[cat.key] || _paletteIcon(catColor.get(cat.key)) || "";
    // 颜色数据驱动：内联 --cat（遗留类别无 color → 空，回退 CSS 默认）；
    // 类别名/颜色均为用户可控输入，属性插值一律 escAttr（与 filterBar 同纪律）
    const colorStyle = catColor.get(cat.key) ? ` style="--cat:${escAttr(catColor.get(cat.key))}"` : "";
    html += `
      <button type="button" class="cat-link${isActive ? " active" : ""}"${colorStyle} data-category="${escAttr(cat.key)}" data-verified="unverified">
        ${icon ? `<img src="${icon}" class="icon-sm cat-icon" alt="">` : ""}${esc(cat.key)}
        <span class="cat-count">${escAttr(cat.count)}</span>
      </button>`;
  }
  $nav.innerHTML = html;

  if (memoCount !== undefined) {
    $memoLink.innerHTML = `<span class="cat-link-main"><img src="/icons/bookmark-check.svg" class="icon-sm cat-icon" alt="">备忘录<span class="cat-count">${escAttr(memoCount)}</span></span>`;
  }
  if (ignoredCount !== undefined) {
    $ignoredLink.innerHTML = `<span class="cat-link-main"><img src="/icons/ban.svg" class="icon-sm cat-icon" alt="">已忽略<span class="cat-count">${escAttr(ignoredCount)}</span></span>`;
  }
}

function updateActiveNav() {
  document.querySelectorAll(".cat-link").forEach(el => {
    const match = !currentSearch && el.dataset.category === currentCategory && el.dataset.verified === currentVerified;
    el.classList.toggle("active", match);
    // 读屏"当前在哪"：aria-current（设置菜单已有同款先例）
    if (match) el.setAttribute("aria-current", "true");
    else el.removeAttribute("aria-current");
  });
}

// ── Render Items ──
function renderItems(items, { full = false } = {}) {
  viewSourceItems = items;
  $loadingState.classList.add("hidden");
  $emptyState.classList.add("hidden");
  $filteredEmptyState.classList.add("hidden");


  // 黑名单（显示层过滤）：命中卡片从可见集剔除，工具栏提示隐藏数；
  // 不改变服务端分页/计数口径（「共 N 条」仍是服务端总数）
  const blockedVisible = items.filter(isBlocked);
  if (blockedVisible.length) {
    items = items.filter(it => !isBlocked(it));
  }
  updateBlockedHint(blockedVisible.length);

  // /api/items 已按全部有效条件分页；此处不再做会改变 offset/总数口径的二次过滤。
  // 按群模式走 full 渲染（多群卡多份渲染 + 群键组块使主体组增量 diff 失效），
  // 新卡提示链路由 renderByChat 补齐；其余模式维持增量渲染不打断阅读
  let out;
  if (full) out = fullRenderItems(items);
  else if (listMode === "group") out = renderByChat(items);
  else out = incrementalRenderItems(items);
  updateListCount();
  updateLoadMore();
  updateSubsBadge();
  syncBatchGroupStates();
  rebuildKbUnits();
  return out;
}

// 黑名单隐藏计数提示（工具栏右侧）
function updateBlockedHint(n) {
  const $hint = document.getElementById("blocked-hint");
  if (!$hint) return;
  $hint.classList.toggle("hidden", !n);
  $hint.textContent = `已隐藏 ${n} 条（黑名单）`;
}

// 头部计数：merged/flat 用当前完整查询的服务端总数（与已加载页数无关）；
// group 模式无服务端组数口径，用渲染时统计的已加载卡片来源群数
function updateListCount() {
  if (currentSearch) {
    let n;
    if (listMode === "merged") n = viewCounts.groups + " 组";
    else if (listMode === "group") n = viewCounts.chatGroups + " 群";
    else n = viewCounts.total + " 条";
    $listCount.textContent = `关键词「${currentSearch}」命中 ${n}`;
    return;
  }
  if (listMode === "merged") {
    $listCount.textContent = "共 " + viewCounts.groups + " 组";
    return;
  }
  if (listMode === "group") {
    $listCount.textContent = "共 " + viewCounts.chatGroups + " 群";
    return;
  }
  $listCount.textContent = "共 " + viewCounts.total + " 条";
}

// ── 键盘快捷键：焦点卡片导航与操作 ──
// 在 renderItems 后重建 kbUnits（主列表 .item-card；折叠模式代表卡即组内最新卡）。
function rebuildKbUnits() {
  kbUnits = Array.from($itemsContainer.querySelectorAll(".item-card"));
  if (kbFocusIndex >= kbUnits.length) {
    kbFocusIndex = -1; // 列表刷新后不自动聚焦
    if (kbFadeTimer) { clearTimeout(kbFadeTimer); kbFadeTimer = null; }
  }
  if (kbFocusIndex >= 0) {
    const el = kbUnits[kbFocusIndex];
    if (el) el.classList.add("kb-focus");
  }
}

function _kbFocusEl() {
  if (kbFocusIndex < 0 || kbFocusIndex >= kbUnits.length) return null;
  const el = kbUnits[kbFocusIndex];
  if (!el || !el.isConnected) return null;
  return el;
}

// 重置/启动焦点淡出计时：每次键盘交互后调用，无操作 KB_FOCUS_FADE_MS 后
// 焦点高亮平滑淡出（.kb-focus-fading 过渡），随后清除焦点索引。
function scheduleKbFade() {
  if (kbFadeTimer) clearTimeout(kbFadeTimer);
  kbFadeTimer = setTimeout(fadeOutKbFocus, KB_FOCUS_FADE_MS);
}

function fadeOutKbFocus() {
  kbFadeTimer = null;
  const el = _kbFocusEl();
  if (!el) return;
  el.classList.add("kb-focus-fading"); // 触发 box-shadow 过渡（淡出）
  setTimeout(() => {
    el.classList.remove("kb-focus", "kb-focus-fading");
  }, KB_FOCUS_FADE_TRANSITION_MS);
  kbFocusIndex = -1;
}

function moveKbFocus(delta) {
  if (!kbUnits.length) return;
  const prev = _kbFocusEl();
  if (prev) prev.classList.remove("kb-focus", "kb-focus-fading");
  const dir = delta > 0 ? 1 : -1;
  kbFocusIndex = Math.min(kbUnits.length - 1, Math.max(0, (kbFocusIndex < 0 ? (dir > 0 ? -1 : kbUnits.length) : kbFocusIndex) + dir));
  const el = _kbFocusEl();
  if (el) {
    el.classList.add("kb-focus");
    // roving tabindex：真实移动焦点读屏才会跟随播报；preventScroll 避免
    // 与 scrollIntoView(block:nearest) 叠加出双段滚动
    el.focus({ preventScroll: true });
    el.scrollIntoView({ block: "nearest" });
  }
  scheduleKbFade();
}

function _kbFocusItem() {
  const el = _kbFocusEl();
  if (!el) return null;
  const id = el.dataset.id;
  return viewSourceItems.find(it => String(it.id) === id) || null;
}

// 快捷键帮助浮层（? 开关，Esc 关闭）
function openKbHelp() {
  const modal = document.getElementById("kb-help-modal");
  if (!modal) return;
  modal.classList.remove("hidden");
  syncBodyScrollLock();
  pushModalFocus(modal, { initialFocus: document.getElementById("kb-help-close") });
}
function closeKbHelp() {
  const modal = document.getElementById("kb-help-modal");
  if (!modal) return;
  modal.classList.add("hidden");
  syncBodyScrollLock();
  popModalFocus(modal);
}

// ── 首次使用向导：环境检查 → 启用群聊 → 触发同步（三步，可跳过）──
// step3 的 BACKFILL_HOURS 当前值复用 GET /api/sessions 的 backfillHours 字段
// （renderOnboardSessions 拉取时缓存；缺失时由 fillOnboardBackfill 补拉）
let onboardBackfillHours = null;
function markOnboarded() {
  lsSet("briefdesk.onboarded", "1");
}

async function initOnboarding() {
  if (lsGet("briefdesk.onboarded")) return;
  // 已有启用会话 → 视为已使用，不再打扰
  try {
    const data = await getJson("/api/sessions"); // 抛错落进下方 catch，同为"不弹"
    await loadEnabledSources(); // 残留停用源会话不应触发「已使用」判定
    if (
      filterSessionsByEnabledSources(data.sessions).some(s => s.enabled)
    ) {
      markOnboarded();
      return;
    }
  } catch { return; } // 后端不可用不弹
  openOnboarding();
}

function openOnboarding() {
  if (!$onboardModal) return;
  $onboardModal.classList.remove("hidden");
  syncBodyScrollLock();
  showOnboardStep(1);
  renderOnboardEnv();
  pushModalFocus($onboardModal);
}

function showOnboardStep(n) {
  for (let i = 1; i <= 3; i++) {
    const el = document.getElementById("onboard-step-" + i);
    if (el) el.classList.toggle("hidden", i !== n);
  }
}

function closeOnboarding({ skip = false } = {}) {
  if (!$onboardModal) return;
  $onboardModal.classList.add("hidden");
  syncBodyScrollLock();
  if (skip) markOnboarded();
  popModalFocus($onboardModal);
  if (!skip) fetchData(); // 完整走完向导后刷新主列表
}

async function renderOnboardEnv() {
  const el = document.getElementById("onboard-env");
  if (!el) return;
  el.innerHTML = '<p class="text-muted">检查中...</p>';
  const status = await getJson("/api/status").catch(() => null);
  if (!status) {
    el.innerHTML = '<div class="onboard-warn">无法连接后端，请确认应用正在运行（python main.py）。</div>';
    return;
  }
  const srcs = Object.entries(status.sources || {});
  const srcHtml = srcs.length
    ? srcs.map(([name, s]) => {
        // 收敛白名单 + 转义（与 _statusParts / openStatusPanel 同口径）
        const raw = s.status || "offline";
        const st = Object.prototype.hasOwnProperty.call(_STATUS_LABELS, raw) ? raw : "offline";
        return `<span class="onboard-chip">${esc(name)} · ${esc(_STATUS_LABELS[st] || raw)}</span>`;
      }).join("")
    : '<span class="onboard-chip onboard-warn">未启用任何消息源</span>';
  const warn = status.lastError || status.lastWarning;
  const warnHtml = warn
    ? `<div class="onboard-warn">⚠ ${esc(warn)}<br>常见原因：.env 中的必填配置不完整（AI 或消息源的 Token / Key），或消息源未启动；修改配置后需重启应用。</div>`
    : "";
  el.innerHTML = '<div class="onboard-env-row"><span class="onboard-label">消息源</span>' + srcHtml + '</div>' + warnHtml;
}

// step3 回填窗口说明：显示 BACKFILL_HOURS 当前值（复用 /api/sessions 的
// backfillHours 字段——与设置「群聊筛选」默认时间过滤同一通道）
function fillOnboardBackfill() {
  const el = document.getElementById("onboard-backfill-val");
  if (!el) return;
  const render = (hours) => {
    el.textContent = hours === -1 ? "全部历史" : hours + " 小时";
  };
  if (onboardBackfillHours !== null) {
    render(onboardBackfillHours);
    return;
  }
  // 会话接口尚未拉取成功：异步补拉一次再填
  // 失败与字段缺失共用"未知"分支（原先失败时保留"…"占位，读起来像还在加载）
  getJson("/api/sessions").catch(() => null).then(d => {
    if (d && typeof d.backfillHours === "number" && Number.isFinite(d.backfillHours)) {
      onboardBackfillHours = d.backfillHours;
      render(d.backfillHours);
    } else {
      el.textContent = "未知";
    }
  });
}

async function renderOnboardSessions() {
  const el = document.getElementById("onboard-sessions");
  if (!el) return;
  el.innerHTML = '<p class="text-muted">加载中...</p>';
  const data = await getJson("/api/sessions").catch(() => null);
  // 会话接口携带配置值：缓存 backfillHours 供 step3 展示（复用同一通道）
  onboardBackfillHours =
    data && typeof data.backfillHours === "number" && Number.isFinite(data.backfillHours)
      ? data.backfillHours
      : null;
  const sessions = Array.isArray(data && data.sessions) ? data.sessions : [];
  await loadEnabledSources(); // 裁剪依据：实际启用源（单源部署过滤残留停用源会话）
  const visibleSessions = filterSessionsByEnabledSources(sessions);
  // 进入 step2 重置筛选状态（与设置每次打开重置类型筛选一致）
  onboardFilter.reset();
  if (!visibleSessions.length) {
    el.innerHTML = '<p class="text-muted">暂未发现会话，可稍后在 设置 → 群聊筛选 中「发现新群聊」。</p>';
    return;
  }
  // 行结构与设置「群聊筛选」一致（data-is-group/data-is-official/data-source/data-last-active），
  // 共用 sessionRowMatches 过滤规则；群聊默认勾选，私聊/公众号不勾（避免无意监控私聊）
  const allChecked = visibleSessions.length > 0 && visibleSessions.every(s => s.is_group);
  const html = [
    `<label class="session-row session-row-all">
      <input type="checkbox" id="onboard-select-all" ${allChecked ? "checked" : ""}>
      <span>全选</span>
    </label>`,
    ...visibleSessions.map(s => {
      const kindTag = s.is_official ? '公' : (s.is_group ? '群' : '私');
      const checked = s.is_group ? "checked" : "";
      return `
      <label class="session-row" data-is-group="${s.is_group ? "1" : "0"}" data-is-official="${s.is_official ? "1" : "0"}" data-source="${escAttr(s.source)}" data-last-active="${escAttr(s.last_active || "")}">
        <input type="checkbox" data-source="${escAttr(s.source)}" data-session-id="${escAttr(s.session_id)}" ${checked}>
        <span class="session-name">${esc(s.name || s.session_id)}</span>
        <span class="text-muted" style="font-size:11px">${esc(kindTag)} · ${esc(s.source)} · ${esc(s.session_id.substring(0, 15))}...</span>
      </label>`;
    })
  ].join("");
  el.innerHTML = html + '<p class="text-muted onboard-filter-empty hidden" style="padding:10px 12px">无匹配的会话</p>';
  await onboardFilter.renderSourceChips();
  onboardFilter.apply();
}

async function saveOnboardSessions() {
  const checked = Array.from($onboardModal.querySelectorAll("#onboard-sessions input[data-session-id]:checked"));
  let ok = 0, fail = 0;
  for (const cb of checked) {
    try {
      const res = await postJson(`/api/sessions/${encodeURIComponent(cb.dataset.source)}/${encodeURIComponent(cb.dataset.sessionId)}/toggle`);
      if (res && res.success) ok++; else fail++;
    } catch { fail++; }
  }
  return { ok, fail };
}

function handleKbShortcut(e) {
  // 输入态与模态打开时不处理列表快捷键
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
  // 单一事实源：焦点栈里有任何浮层（灯箱/组浮层/时间线/设置/批量确认/快捷键
  // 帮助/首次向导）都不处理列表快捷键。此前硬编码六容器，kb-help 入栈后漏判——
  // 帮助弹窗下 j/k/m/i 仍会操作被遮挡列表（inert 只挡用户输入，挡不住 JS 调用）。
  // 状态面板不进焦点栈，保留显式判断。
  if (modalFocusStack.length > 0 || !$statusPopover.classList.contains("hidden")) return;

  const key = e.key;
  if (key === "/") { // 聚焦搜索
    e.preventDefault();
    $itemSearch.focus();
    return;
  }
  if (key === "?") { // 帮助浮层
    e.preventDefault();
    openKbHelp();
    return;
  }
  if (key === "b" || key === "B") { // 批量模式进/出（此前批量条键盘不可达）
    e.preventDefault();
    if (batchMode) exitBatchMode(); else enterBatchMode();
    return;
  }
  if (key === "j" || key === "k") {
    e.preventDefault();
    moveKbFocus(key === "j" ? 1 : -1);
    return;
  }
  const item = _kbFocusItem();
  const el = _kbFocusEl();
  if (!item || !el) return;
  if (key === "m") {
    e.preventDefault();
    verifyItem(String(item.id), item.is_verified === 1 ? 0 : 1, el, { refresh: true });
  } else if (key === "i") {
    e.preventDefault();
    verifyItem(String(item.id), item.is_verified === -1 ? 0 : -1, el, { refresh: true });
  } else if (key === "u") {
    e.preventDefault();
    if (lastUndo) undoVerify(lastUndo);
  } else if (key === "c") {
    e.preventDefault();
    copyItem(item);
  } else if (key === "Enter") {
    e.preventDefault();
    const toggle = el.querySelector(".card-quote-toggle");
    if (toggle) toggle.click();
  } else {
    return; // 非快捷键键位不重置淡出计时
  }
  scheduleKbFade(); // 操作后继续无操作计时（下次淡出）
}

function showEmptyState() {
  $itemsContainer.innerHTML = "";
  // 两个空态互斥：先统一隐藏，再只显示当前分支需要的那个，
  // 避免直接调用 renderItems（搜索过滤/批量模式切换）时残留旧空态
  $emptyState.classList.add("hidden");
  $filteredEmptyState.classList.add("hidden");
  if (currentSearch) {
    $filteredEmptyState.innerHTML = '<p>未找到相关卡片</p><a href="#" class="reset-filter-link">查看全部</a>';
    $filteredEmptyState.classList.remove("hidden");
  } else if (currentCategory === "全部" && currentVerified === "unverified") {
    $emptyState.classList.remove("hidden");
    renderEmptyStateGuide(); // 异步填充新手引导（会话未启用等）
  } else {
    // 每次全权重写：搜索空态曾覆写 innerHTML 后此分支不恢复，导致空分类
    // 永久显示"未找到相关卡片"。"查看全部"为事件委托，重建元素不丢行为。
    $filteredEmptyState.innerHTML = '<p>该分类下暂无信息</p><a href="#" class="reset-filter-link">查看全部</a>';
    $filteredEmptyState.classList.remove("hidden");
  }
}

// 首屏空态引导：按会话发现/启用情况给出可操作的下一步（新用户友好）。
// 失败或已被后续渲染隐藏时静默保留默认文案。
async function renderEmptyStateGuide() {
  $emptyState.innerHTML = '<p>暂无信息，等待新消息中...</p>';
  const data = await getJson("/api/sessions").catch(() => null);
  const failed = data === null; // 与下方"拉取失败"文案共用同一判据
  if ($emptyState.classList.contains("hidden")) return; // 已被后续渲染隐藏（新数据到达等）
  // 拉取失败时不能沿用"暂未发现任何会话"——那会把一次网络故障说成
  // "你还没有任何群聊"，把用户引向错误的排查方向。
  if (failed) {
    $emptyState.innerHTML =
      '<p>无法读取会话列表</p>' +
      '<p class="text-muted">接口 /api/sessions 请求失败，暂时无法判断是否已启用群聊。</p>' +
      '<button type="button" class="empty-guide-btn" id="empty-guide-retry">重试</button>';
    const again = document.getElementById("empty-guide-retry");
    if (again) again.addEventListener("click", () => renderEmptyStateGuide());
    return;
  }
  await loadEnabledSources(); // 空态统计同样按实际启用源裁剪残留停用源会话
  const sessions = filterSessionsByEnabledSources(
    Array.isArray(data && data.sessions) ? data.sessions : []
  );
  const enabled = sessions.filter(s => s.enabled).length;
  if (!sessions.length) {
    $emptyState.innerHTML =
      '<p>暂未发现任何会话（群聊/私聊）。</p>' +
      '<button type="button" class="empty-guide-btn" id="empty-refresh-sessions">去「群聊筛选」发现会话</button>';
  } else if (!enabled) {
    $emptyState.innerHTML =
      '<p>已发现 ' + sessions.length + ' 个会话，但尚未启用任何会话，消息不会被拉取。</p>' +
      '<button type="button" class="empty-guide-btn" id="empty-open-settings">去设置启用群聊</button>';
  } else {
    $emptyState.innerHTML =
      '<p>已启用 ' + enabled + ' 个会话，等待新消息中...</p>' +
      '<button type="button" class="empty-guide-btn" id="empty-sync-now">立即同步</button>';
  }
  const openBtn = document.getElementById("empty-open-settings");
  if (openBtn) openBtn.addEventListener("click", () => {
    const link = document.getElementById("settings-link");
    if (link) link.click();
    setSettingsPanel("sessions"); // openSettings 默认进「常规」，这里直达「群聊筛选」
  });
  const refreshBtn = document.getElementById("empty-refresh-sessions");
  if (refreshBtn) refreshBtn.addEventListener("click", () => {
    const link = document.getElementById("settings-link");
    if (link) link.click();
    const btn = document.getElementById("session-refresh");
    if (btn) setTimeout(() => btn.click(), 300); // 等设置弹窗打开后再触发发现
  });
  const syncBtn = document.getElementById("empty-sync-now");
  if (syncBtn) syncBtn.addEventListener("click", () => {
    const btn = document.getElementById("sync-btn");
    if (btn) btn.click();
  });
}

// 卡片/分组的时间戳（秒）：msg_time 优先，回退 created_at
function itemTime(it) {
  if (it.msg_time) return it.msg_time;
  if (it.created_at) return Math.floor(new Date(it.created_at).getTime() / 1000);
  return 0;
}

function groupKeyOf(item) {
  const subject = (item.subject || "").trim();
  if (!subject) return "";
  return subject + "\x01" + (item.category || "");
}

function fullRenderItems(visible) {
  // 仅当视图真正切换（分类/验证态/搜索词变化）时才保存旧现场、恢复新现场；
  // 同视图的全量渲染（撤销恢复、折叠切换、本地过滤）不保存现场——
  // 否则瞬态 DOM（如撤销前已淡出的卡片）会覆盖掉已保存的展开状态
  const newKey = viewKeyNow();
  const viewChanged = newKey !== currentViewKey;
  if (viewChanged) {
    saveViewState();
    currentViewKey = newKey;
    // 展开状态全局共享（跟随卡片），仅恢复本视图的滚动位置
    const st = viewStates.get(currentViewKey);
    pendingScrollTop = st ? st.scrollTop : 0;
  }

  currentItems = visible;
  lastVisibleItems = visible;
  confirmNewItems(); // 视图切换：清除新卡片标记与浮条

  if (visible.length === 0) {
    showEmptyState();
    groupMap.clear(); // 空视图：清陈旧分组，避免浮层打开时渲染已不属于当前视图的成员
    viewCounts.chatGroups = 0; // 按群口径同步归零，防「共 N 群」读到陈旧值
    updateCollapseToggle(); // 空视图也要同步显示模式按钮态（否则无数据时按钮点击无响应）
    syncOverlayWithData();
    return [];
  }

  $itemsContainer.innerHTML = buildListHtml(visible);

  // 折叠/展开切换后：卡片错落浮现（--rise-i 驱动错峰动画，封顶 12 步防长列表拖沓）
  if (animateOnNextRender) {
    animateOnNextRender = false;
    const els = $itemsContainer.children;
    for (let i = 0; i < els.length; i++) {
      els[i].style.setProperty("--rise-i", Math.min(i, 12));
    }
    $itemsContainer.classList.add("rising");
  } else {
    $itemsContainer.classList.remove("rising");
  }

  applyExpandedState();
  if (viewChanged) restoreScroll(); // 同视图渲染不重置滚动位置
  updateCollapseToggle();
  syncOverlayWithData();
  return visible;
}

function viewKeyNow() {
  return JSON.stringify([currentCategory, currentVerified, currentSearch]);
}

// 按群模式渲染：强制全量重建（多群卡多份渲染 + 群键组块令主体组增量 diff 失效）。
// fullRenderItems 内部 confirmNewItems 会清空新卡集合 → 渲染后按渲染前 diff 重建
// 新卡提示链路（组块高亮 / 浮条 / 后台标签页计数与通知），对齐增量渲染路径的体验
function renderByChat(items) {
  const oldIds = new Set(currentItems.map(it => String(it.id)));
  const added = items.filter(it => !oldIds.has(String(it.id)));
  const addedIds = added.map(it => String(it.id));
  fullRenderItems(items);
  if (addedIds.length) {
    newItemIds = new Set([...newItemIds, ...addedIds]);
    markNewCards(addedIds); // groupMap 已按群填充 → 多群卡的每一份与所在群块都高亮
    if (document.hidden) {
      document.title = "(" + newItemIds.size + ") BRIEFDESK";
      const addedSet = new Set(addedIds);
      notifyNewItems(items.filter(it => addedSet.has(String(it.id))));
    }
    updateNewItemsBar();
  }
  return items;
}

function saveViewState() {
  if (!currentViewKey) return; // 首次渲染无旧视图
  // 只保存滚动位置：展开状态是卡片的属性（currentExpandedIds 全局共享，跨视图保留）
  const top = (document.scrollingElement && document.scrollingElement.scrollTop) || 0;
  viewStates.set(currentViewKey, { scrollTop: top });
}

function restoreScroll() {
  const scroller = document.scrollingElement || document.documentElement;
  requestAnimationFrame(() => {
    scroller.scrollTop = pendingScrollTop || 0;
  });
}

// 恢复本视图此前展开的卡片（引用 + 已缓存的上下文）
function applyExpandedState() {
  for (const id of currentExpandedIds) {
    // 按群模式下同一卡在其每个来源群各渲染一份（data-id 重复）→ 全部恢复
    const cards = $itemsContainer.querySelectorAll('.item-card[data-id="' + CSS.escape(id) + '"]');
    for (const card of cards) {
      const quote = card.querySelector(".card-quote");
      const toggle = card.querySelector(".card-quote-toggle");
      if (quote && !quote.classList.contains("open")) {
        quote.classList.add("open");
        if (toggle) { toggle.setAttribute("aria-expanded", "true"); setQuoteToggleLabel(toggle, true); }
        expandQuoteContext(card);
      }
    }
  }
}

// 浮层打开期间数据变化 → 按最新 groupMap 重渲染浮层行（保留展开态与滚动位置）
function syncOverlayWithData() {
  if ($groupOverlay.classList.contains("hidden") || !overlayKey) return;
  const before = $groupOverlayContent ? $groupOverlayContent.scrollTop : 0;
  renderOverlayList(overlayKey);
  if ($groupOverlayContent) $groupOverlayContent.scrollTop = before;
}

// 列表 HTML：单卡与分组统一按时间倒序排列（时间线单调，日期分隔条才有意义），
// 插入日期分隔条
function buildListHtml(visible) {
  if (listMode === "group") return buildListHtmlByChat(visible);
  const { groups, singles } = groupVisibleItems(visible);
  groupMap.clear();
  const blocks = [];
  for (const item of singles) {
    blocks.push({ t: itemTime(item), html: renderCard(item) });
  }
  for (const group of groups) {
    groupMap.set(group.key, group.members);
    const rep = group.members[0];
    // 只剩一张 → 直接平铺单卡，不显示折叠/分组头 UI
    if (group.members.length < 2) {
      blocks.push({ t: itemTime(rep), html: renderCard(rep, group.key) });
    } else if (listMode === "merged") {
      blocks.push({ t: itemTime(rep), html: renderCollapsedGroup(group) });
    } else {
      blocks.push({ t: itemTime(rep), html: renderGroupHeader(group) + group.members.map(m => renderCard(m, group.key)).join("") });
    }
  }
  return renderBlocksHtml(blocks);
}

// 块按时间降序排序 + 插入日期分隔条（按主体/按群两种列表的共用收尾）
function renderBlocksHtml(blocks) {
  blocks.sort((a, b) => b.t - a.t);
  let html = "";
  let lastLabel = "";
  for (const b of blocks) {
    const label = dayLabel(b.t);
    if (label && label !== lastLabel) {
      html += renderDayDivider(label);
      lastLabel = label;
    }
    html += b.html;
  }
  return html;
}

// ── 增量渲染：diff 后仅移除/插入/重建受影响节点，不打断用户阅读 ──
function incrementalRenderItems(visible) {
  const oldMap = new Map(currentItems.map(it => [String(it.id), it]));
  const newMap = new Map(visible.map(it => [String(it.id), it]));
  const added = visible.filter(it => !oldMap.has(String(it.id)));
  const removed = currentItems.filter(it => !newMap.has(String(it.id)));
  currentItems = visible;
  lastVisibleItems = visible;

  if (added.length === 0 && removed.length === 0) {
    updateCollapseToggle();
    return visible;
  }

  // 首屏尚未渲染（异常兜底）→ 直接全量
  if ($itemsContainer.childElementCount === 0) {
    return fullRenderItems(visible);
  }

  // 1) 移除：组内成员 → 标记整组重建；独立卡片 → 淡出
  const rebuiltKeys = new Set();
  for (const it of removed) {
    const key = groupKeyOf(it);
    if (key && (findGroupHead(key) || (groupMap.get(key) || []).length > 0)) {
      rebuiltKeys.add(key);
    } else {
      fadeOutCard(String(it.id));
    }
  }

  // 2) 新增：单卡插入 / 并入已有组 / 全新组
  const addedIds = [];
  const addedGroupKeys = new Set();
  const { groups, singles } = groupVisibleItems(added);
  for (const item of singles) {
    insertBlockAtTime(renderCard(item), itemTime(item));
    addedIds.push(String(item.id));
  }
  for (const g of groups) {
    const existing = !!findGroupHead(g.key) || (groupMap.get(g.key) || []).length > 0;
    if (existing) {
      addedGroupKeys.add(g.key);
      addedIds.push(...g.members.map(m => String(m.id)));
    } else if (g.members.length < 2) {
      insertBlockAtTime(renderCard(g.members[0], g.key), itemTime(g.members[0]));
      addedIds.push(String(g.members[0].id));
    } else {
      const html = listMode === "merged"
        ? renderCollapsedGroup(g)
        : renderGroupHeader(g) + g.members.map(m => renderCard(m, g.key)).join("");
      insertBlockAtTime(html, itemTime(g.members[0]));
      addedIds.push(...g.members.map(m => String(m.id)));
    }
  }

  // 3) 以最新数据重建 groupMap，再重建受影响组（新成员并入 / 成员被移除）
  const { groups: allGroups } = groupVisibleItems(visible);
  groupMap.clear();
  for (const g of allGroups) groupMap.set(g.key, g.members);
  for (const key of new Set([...rebuiltKeys, ...addedGroupKeys])) {
    rebuildGroup(key);
  }

  // 4) 新卡片高亮 + 浮条 + 日期分隔条
  if (addedIds.length) {
    newItemIds = new Set([...newItemIds, ...addedIds]);
    markNewCards(addedIds);
    // 标签页未读计数 + 桌面通知（仅页面在后台时，避免前台打扰）
    if (document.hidden) {
      document.title = "(" + newItemIds.size + ") BRIEFDESK";
      const addedSet = new Set(addedIds.map(String));
      notifyNewItems(visible.filter(it => addedSet.has(String(it.id))));
    }
  }
  rebuildDayDividers();
  updateNewItemsBar();
  updateCollapseToggle();
  syncOverlayWithData();

  // 全部移除后兜底空态
  if ($itemsContainer.childElementCount === 0) showEmptyState();
  return visible;
}

function fadeOutCard(id) {
  const el = $itemsContainer.querySelector(".item-card[data-id=\"" + CSS.escape(id) + "\"]");
  if (!el) return;
  el.style.transition = "opacity 0.3s";
  el.style.opacity = "0";
  setTimeout(() => {
    el.remove();
    cleanupOrphanDividers();
  }, 300);
}

// 按 msg_time DESC 找到插入位置并插入（跳过日期分隔条）
// 返回插入后的首个元素；插入 DocumentFragment 会把它的子节点搬进 DOM
// 并清空自身，所以必须在插入前取好引用——原实现在插入后才读
// frag.firstElementChild，因此恒返回 null。
function insertBlockAtTime(html, timeSec) {
  const tpl = document.createElement("template");
  tpl.innerHTML = html.trim();
  const frag = tpl.content;
  const first = frag.firstElementChild;
  if (!first) return null;
  const children = Array.from($itemsContainer.children);
  for (const child of children) {
    if (child.classList.contains("day-divider")) continue;
    if (timeSec > parseFloat(child.dataset.msgtime || "0")) {
      $itemsContainer.insertBefore(frag, child);
      return first;
    }
  }
  $itemsContainer.appendChild(frag);
  return first;
}

function findGroupHead(key) {
  for (const el of $itemsContainer.children) {
    if ((el.classList.contains("group-collapsed") || el.classList.contains("group-header")) && el.dataset.key === key) {
      return el;
    }
  }
  return null;
}

function removeGroupNodes(key) {
  const head = findGroupHead(key);
  if (!head) {
    // 曾以单卡渲染的同主体（groupKey 挂在卡片上）
    $itemsContainer.querySelectorAll(".item-card[data-key]").forEach(el => {
      if (el.dataset.key === key) el.remove();
    });
    return;
  }
  if (head.classList.contains("group-collapsed")) { head.remove(); return; }
  const toRemove = [head];
  let sib = head.nextElementSibling;
  while (sib && !sib.classList.contains("day-divider") && !sib.classList.contains("group-header") && sib.dataset.key === key) {
    toRemove.push(sib);
    sib = sib.nextElementSibling;
  }
  toRemove.forEach(el => el.remove());
}

function rebuildGroup(key) {
  removeGroupNodes(key);
  const g = groupVisibleItems(currentItems).groups.find(x => x.key === key);
  if (!g || g.members.length === 0) return;
  if (g.members.length < 2) {
    insertBlockAtTime(renderCard(g.members[0], key), itemTime(g.members[0]));
    return;
  }
  const html = listMode === "merged"
    ? renderCollapsedGroup(g)
    : renderGroupHeader(g) + g.members.map(m => renderCard(m, key)).join("");
  insertBlockAtTime(html, itemTime(g.members[0]));
}

function markNewCards(ids) {
  const idSet = new Set(ids.map(String));
  $itemsContainer.querySelectorAll(".item-card").forEach(el => {
    if (idSet.has(String(el.dataset.id))) el.classList.add("card-new");
  });
  // 折叠组/组头：组内任一成员是新卡片 → 组整体高亮
  $itemsContainer.querySelectorAll(".group-collapsed, .group-header").forEach(el => {
    const members = groupMap.get(el.dataset.key || "") || [];
    if (members.some(m => idSet.has(String(m.id)))) el.classList.add("card-new");
  });
}

// ── 新消息浮条 ──
let newItemsBarDismissedCount = -1; // × 关闭后同数量内不再打扰；数量有更新才再现
function dismissNewItemsBar() {
  newItemsBarDismissedCount = newItemIds.size;
  $newItemsBar.classList.add("hidden");
}
function updateNewItemsBar() {
  const count = newItemIds.size;
  const top = (document.scrollingElement && document.scrollingElement.scrollTop) || 0;
  if (!count || top < 150 || count === newItemsBarDismissedCount) {
    $newItemsBar.classList.add("hidden");
    return;
  }
  $newItemsBarText.textContent = "有 " + count + " 条新信息";
  $newItemsBar.classList.remove("hidden");
}

function confirmNewItems() {
  newItemsBarDismissedCount = -1;
  newItemIds.clear();
  document.querySelectorAll(".card-new").forEach(el => el.classList.remove("card-new"));
  $newItemsBar.classList.add("hidden");
}

// ── 同步进度（新增消息数，含处理中；并入状态指示器胶囊） ──
// 数据源：sync_progress SSE 事件（实时权威）+ /api/status/.syncProgress 快照
// （页面刷新时机突发中途恢复）。处理中：胶囊仅显示「＋N 条新消息 · 处理中 M」
// （源状态文本隐藏、连接圆点保留）；收尾：「✓ 已同步 N 条」约 3s 后恢复
// 「源状态 · 上次同步」。updateStatus 在进度非空闲时不覆盖进度文本。
const SYNC_PROGRESS_DISMISS_MS = 3000;
let syncProgressDismissTimer = null;
let syncProgressPhase = "idle"; // "idle" | "active" | "done"
let lastStatusInfo = null;

function renderSyncProgress(p) {
  if (!p || typeof p.newCount !== "number" || typeof p.pendingCount !== "number") return;
  if (syncProgressDismissTimer) { clearTimeout(syncProgressDismissTimer); syncProgressDismissTimer = null; }
  if (p.pendingCount > 0) {
    syncProgressPhase = "active";
    $statusText.classList.add("hidden");
    $statusProgress.classList.remove("hidden");
    $statusProgress.innerHTML =
      '<span class="sp-dot" aria-hidden="true"></span>＋' + p.newCount
      + " 条新消息 · 处理中 " + p.pendingCount;
    return;
  }
  // 突发收尾（pending 归 0）：短暂展示"已同步 N 条"后恢复源状态文案
  if (p.done && p.newCount > 0) {
    syncProgressPhase = "done";
    $statusText.classList.add("hidden");
    $statusProgress.classList.remove("hidden");
    $statusProgress.textContent = "✓ 已同步 " + p.newCount + " 条新消息";
    syncProgressDismissTimer = setTimeout(restoreStatusTextAfterProgress, SYNC_PROGRESS_DISMISS_MS);
  }
}

function restoreStatusTextAfterProgress() {
  syncProgressPhase = "idle";
  $statusProgress.classList.add("hidden");
  $statusProgress.innerHTML = "";
  $statusText.classList.remove("hidden");
  // 用最近一次状态重渲染源状态文案（进度期间 updateStatus 只缓存未渲染）
  if (lastStatusInfo) updateStatus(lastStatusInfo);
}

function restoreSyncProgress(sp) {
  // 仅当进度区当前未显示且确有处理中消息时恢复（页面刷新中途突发）；
  // 实时事件正在驱动时不覆盖，避免 plain 刷新复活过期"已同步"态
  if (!sp || typeof sp.pendingCount !== "number" || sp.pendingCount <= 0) return;
  if (!$statusProgress.classList.contains("hidden")) return;
  renderSyncProgress(sp);
}

// ── 日期分组 ──
function dayLabel(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const now = new Date();
  const dayStart = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diffDays = Math.round((dayStart(now) - dayStart(d)) / 86400000);
  if (diffDays <= 0) return "今天";
  if (diffDays === 1) return "昨天";
  const year = d.getFullYear() === now.getFullYear() ? "" : d.getFullYear() + "年";
  return year + (d.getMonth() + 1) + "月" + d.getDate() + "日";
}

function renderDayDivider(label) {
  return '<div class="day-divider"><span>' + esc(label) + '</span></div>';
}

function rebuildDayDividers() {
  $itemsContainer.querySelectorAll(".day-divider").forEach(el => el.remove());
  let lastLabel = "";
  for (const child of Array.from($itemsContainer.children)) {
    const ts = parseFloat(child.dataset.msgtime || "0");
    if (!ts) continue;
    const label = dayLabel(ts);
    if (label && label !== lastLabel) {
      lastLabel = label;
      child.insertAdjacentHTML("beforebegin", renderDayDivider(label));
    }
  }
}

function cleanupOrphanDividers() {
  const kids = Array.from($itemsContainer.children);
  if (kids.length === 0) return;
  if (kids.every(c => c.classList.contains("day-divider"))) {
    showEmptyState();
    return;
  }
  let prev = null;
  for (const c of kids) {
    if (c.classList.contains("day-divider") && prev && prev.classList.contains("day-divider")) {
      c.remove();
    }
    prev = c;
  }
}

// ── Collapse Groups ──
function groupVisibleItems(items) {
  const groups = [];
  const singles = [];
  const map = new Map();
  for (const item of items) {
    const subject = (item.subject || "").trim();
    if (!subject) {
      singles.push(item);
      continue;
    }
    const key = subject + "\x01" + (item.category || "");
    if (!map.has(key)) {
      const g = { key, subject, category: item.category || "", members: [] };
      map.set(key, g);
      groups.push(g);
    }
    map.get(key).members.push(item);
  }
  return { groups, singles };
}

function renderCollapsedGroup(group) {
  // items 已按 msg_time DESC 排序，members[0] 即组内最新一张 → 代表卡
  const rep = group.members[0];
  const n = group.members.length;
  // 批量模式：组是不可分的选择单元，初始渲染即还原整组选中态
  const allSelected = batchMode && group.members.every(m => selectedIds.has(String(m.id)));
  const colorStyle = catColor.get(group.category) ? `--cat:${escAttr(catColor.get(group.category))}` : "";
  return `
    <div class="group-collapsed${allSelected ? " selected" : ""}" data-key="${escAttr(group.key)}" data-msgtime="${escAttr(itemTime(rep))}" data-subject="${escAttr(group.subject)}" data-category="${escAttr(group.category)}" style="${colorStyle}">
      <button class="group-more-btn group-head" data-subject="${escAttr(group.subject)}" data-cat="${escAttr(group.category)}" title="${batchMode ? "选择 / 取消选择该主体全部卡片（" + n + " 张）" : "查看该主体全部卡片"}" aria-label="${escAttr(group.subject)}，共 ${n} 条，${batchMode ? "选择或取消选择整组" : "查看全部"}">
        <span class="group-subject subject-link" data-subject="${escAttr(group.subject)}" title="查看该主体全部记录">${esc(group.subject)}</span>
        <span class="group-count">${n} 条</span>
        <span class="group-more">${batchMode ? "选择整组" : "查看全部"}<img src="/icons/chevron-right.svg" class="icon-sm chev" alt=""></span>
      </button>
      ${renderCard(rep, group.key)}
    </div>`;
}

function renderGroupHeader(group) {
  const n = group.members.length;
  const allSelected = batchMode && group.members.every(m => selectedIds.has(String(m.id)));
  const colorStyle = catColor.get(group.category) ? `--cat:${escAttr(catColor.get(group.category))}` : "";
  return `
    <div class="group-header" data-key="${escAttr(group.key)}" data-msgtime="${escAttr(itemTime(group.members[0]))}" style="${colorStyle}">
      ${batchMode ? `<label class="batch-check" title="选择 / 取消选择该主体全部卡片"><input type="checkbox" aria-label="选择整组：${escAttr(group.subject)}" ${allSelected ? "checked" : ""}></label>` : ""}
      <h3 class="group-subject subject-link" data-subject="${escAttr(group.subject)}" title="查看该主体全部记录">${esc(group.subject)}</h3>
      <span class="group-count">${n} 条</span>
    </div>`;
}

// ── Group by chat（按来源群聊折叠）──
// 卡片可来自多个群（去重合并，source_group 为 ", " 拼接串）→ 按「每个来源群各出现一次」
// 展开：同一张卡在其每个来源群的组内各渲染一份，操作同一张卡。分组键 = 群名显示串：
// 多群卡的第二个群只有显示名、没有会话标识，这是该语义下唯一可行口径（跨源同名群会并组）；
// 私聊卡的 source_group 是对方昵称，按会话名统一成组（实为"按会话折叠"）。
function chatGroupsOfSourceGroup(item) {
  const names = String(item.source_group || "").split(",").map(s => s.trim()).filter(Boolean);
  return names.length ? names : ["未知来源"];
}

function groupVisibleItemsByChat(items) {
  const map = new Map();
  for (const item of items) {
    for (const name of chatGroupsOfSourceGroup(item)) {
      if (!map.has(name)) map.set(name, { key: name, name, members: [] });
      map.get(name).members.push(item);
    }
  }
  // items 已按 msg_time DESC 排序 → members[0] 即组内最新；组块按组内最新成员时间降序
  const groups = Array.from(map.values());
  groups.sort((a, b) => itemTime(b.members[0]) - itemTime(a.members[0]));
  return groups;
}

// 按群模式列表 HTML：组内 ≥2 张 → 折叠块（群组头 + 代表卡），单卡群平铺不显组头。
// groupMap 以群名为键填充 → 浮层/批量整组选择/新卡组高亮/组头半选与按主体模式共用同一数据源
function buildListHtmlByChat(visible) {
  const groups = groupVisibleItemsByChat(visible);
  groupMap.clear();
  const blocks = [];
  for (const group of groups) {
    groupMap.set(group.key, group.members);
    const rep = group.members[0];
    if (group.members.length < 2) {
      blocks.push({ t: itemTime(rep), html: renderCard(rep, group.key) });
    } else {
      blocks.push({ t: itemTime(rep), html: renderCollapsedGroupByChat(group) });
    }
  }
  viewCounts.chatGroups = groups.length;
  return renderBlocksHtml(blocks);
}

function renderCollapsedGroupByChat(group) {
  const rep = group.members[0];
  const n = group.members.length;
  // 批量模式：组是不可分的选择单元，初始渲染即还原整组选中态
  const allSelected = batchMode && group.members.every(m => selectedIds.has(String(m.id)));
  // 跨类别组无单一类别色 → 不设 --cat，组块整体回退默认强调色
  return `
    <div class="group-collapsed by-chat${allSelected ? " selected" : ""}" data-key="${escAttr(group.key)}" data-msgtime="${escAttr(itemTime(rep))}" data-chat="${escAttr(group.name)}">
      <button class="group-more-btn group-head" data-chat="${escAttr(group.name)}" title="${batchMode ? "选择 / 取消选择该群全部卡片（" + n + " 张）" : "查看该群全部卡片"}" aria-label="${escAttr(group.name)}，共 ${n} 条，${batchMode ? "选择或取消选择整组" : "查看全部"}">
        <img src="/icons/users.svg" class="icon-sm" alt="">
        <span class="group-subject">${esc(group.name)}</span>
        <span class="group-count">${n} 条</span>
        <span class="group-more">${batchMode ? "选择整组" : "查看全部"}<img src="/icons/chevron-right.svg" class="icon-sm chev" alt=""></span>
      </button>
      ${renderCard(rep, group.key)}
    </div>`;
}

function updateCollapseToggle() {
  if (!$collapseToggle) return;
  const mode = listMode; // "merged" | "group" | "flat"，与 seg-btn 的 data-mode 同值域
  $collapseToggle.dataset.active = mode; // 驱动 .seg-pill 滑动
  $collapseToggle.querySelectorAll(".seg-btn").forEach((b) => {
    const sel = b.dataset.mode === mode;
    b.classList.toggle("active", sel);
    b.setAttribute("aria-checked", sel ? "true" : "false");
  });
}

function openGroupOverlay(subject, category) {
  const key = subject + "\x01" + (category || "");
  const members = groupMap.get(key) || [];
  if (members.length < 2) return;
  overlayKey = key;
  overlayNeedsSync = false;
  // overlayExpandedIds 跨开关持久：重开浮层时恢复展开行（配合滚动位置记忆）
  $groupOverlayTitle.textContent = subject;
  $groupOverlayTitle.dataset.subject = subject;
  $groupOverlayTitle.classList.add("subject-link");
  renderOverlayList(key);
  $groupOverlay.classList.remove("hidden");
  syncBodyScrollLock();
  pushModalFocus($groupOverlay, { initialFocus: document.getElementById("group-overlay-close") });
  // 恢复上次关闭时的滚动位置
  const saved = overlayScrolls.get(key);
  if ($groupOverlayContent && saved) $groupOverlayContent.scrollTop = saved;
}

// 按群浮层：与主体浮层共用 #group-overlay 与 renderOverlayList（overlayKey=群名，
// groupMap 按群模式下即以群名为键）。群名不是主体 → 标题不带 subject-link、
// 不设 dataset.subject，标题点击进主体时间线的分支因无 subject 自然跳过
function openChatOverlay(name) {
  const members = groupMap.get(name) || [];
  if (members.length < 2) return;
  overlayKey = name;
  overlayNeedsSync = false;
  $groupOverlayTitle.textContent = name;
  delete $groupOverlayTitle.dataset.subject; // 对称清理：主体浮层可能先开过
  $groupOverlayTitle.classList.remove("subject-link");
  renderOverlayList(name);
  $groupOverlay.classList.remove("hidden");
  syncBodyScrollLock();
  pushModalFocus($groupOverlay, { initialFocus: document.getElementById("group-overlay-close") });
  const saved = overlayScrolls.get(name);
  if ($groupOverlayContent && saved) $groupOverlayContent.scrollTop = saved;
}

function closeGroupOverlay() {
  if (overlayKey && $groupOverlayContent) {
    overlayScrolls.set(overlayKey, $groupOverlayContent.scrollTop || 0); // 记忆滚动位置
  }
  const needSync = overlayNeedsSync;
  overlayNeedsSync = false;
  overlayKey = "";
  $groupOverlay.classList.add("hidden");
  syncBodyScrollLock();
  popModalFocus($groupOverlay);
  if (needSync) fetchData(); // 浮层内处理过卡片 → 收敛主列表（组结构/代表卡）
}

// 渲染浮层行（数据刷新时保留各行展开状态）
function renderOverlayList(key) {
  const members = groupMap.get(key) || [];
  if (members.length === 0) {
    $groupOverlayList.innerHTML = '<div class="ov-empty">已全部处理，关闭后主列表将更新</div>';
    return;
  }
  $groupOverlayList.innerHTML = members.map(item => renderItemRow(item, { showSubscribed: true })).join("");
  // 恢复此前展开的行（含缓存的上下文）
  for (const id of overlayExpandedIds) {
    const row = $groupOverlayList.querySelector('.ov-row[data-id="' + CSS.escape(id) + '"]');
    if (!row) continue;
    const detail = row.querySelector(".ov-detail");
    if (detail) detail.classList.remove("hidden");
    // 浮层行的 ctxDiv 在 .ov-detail 里，data-source 等在 .ov-row 上，故传两个参数
    if (detail) expandQuoteContext(detail, row);
  }
}

// 弹窗打开时锁定背景滚动，防止层级穿透
// 通用判定：任一 .modal（含插件创建的浮层）未隐藏即锁定——插件浮层自动纳入
function syncBodyScrollLock() {
  const anyOpen = !!document.querySelector(".modal:not(.hidden)");
  document.body.classList.toggle("modal-open", anyOpen);
}

// ══ 浮层焦点管理 ══
// 此前每个浮层各自 lastModalFocus = document.activeElement + 手工还原，导致：
//   1) 单变量被嵌套浮层互相覆盖（浮层内开灯箱 → 浮层的触发元素丢失）；
//   2) 无焦点圈闭，Tab 会漏到背景（批量删除确认尤其危险：焦点可能停在
//      背景某张卡片的按钮上，盲按 Enter 触发意外操作）；
//   3) 背景未 inert，读屏可继续朗读被遮挡的内容。
// 这里改为栈式管理，配合 aria-modal 与背景 inert 统一处理。
const modalFocusStack = [];
// 背景容器（浮层之外的一切）——打开任一浮层时置 inert
const _INERT_ROOTS = [".top-bar", ".main-layout"];

function _focusables(root) {
  const sel = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]),' +
    'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  return Array.from(root.querySelectorAll(sel)).filter(el => {
    if (el.closest(".hidden")) return false;
    // offsetParent 为 null ⇒ display:none 链上（position:fixed 元素例外）
    return el.offsetParent !== null || getComputedStyle(el).position === "fixed";
  });
}

// Tab 圈闭：只在栈顶浮层内循环
function _onModalTabKeydown(e) {
  if (e.key !== "Tab") return;
  const top = modalFocusStack[modalFocusStack.length - 1];
  if (!top || !document.contains(top.modal)) return;
  const items = _focusables(top.modal);
  if (!items.length) { e.preventDefault(); return; }
  const first = items[0];
  const last = items[items.length - 1];
  const active = document.activeElement;
  if (e.shiftKey) {
    if (active === first || !top.modal.contains(active)) { e.preventDefault(); last.focus(); }
  } else if (active === last || !top.modal.contains(active)) {
    e.preventDefault(); first.focus();
  }
}

function _syncInertBackground() {
  const anyOpen = modalFocusStack.length > 0;
  for (const sel of _INERT_ROOTS) {
    const el = document.querySelector(sel);
    if (!el) continue;
    if (anyOpen) el.setAttribute("inert", "");
    else el.removeAttribute("inert");
  }
}

// 打开浮层：登记触发元素 → 移焦到 initialFocus（危险对话框应传"取消"按钮）→ 开启圈闭
// modal 需为 .modal 容器元素；dialog 为承载 role=dialog/aria-modal 的内层（缺省取 modal 自身）
function pushModalFocus(modal, { initialFocus = null, dialog = null } = {}) {
  if (!modal) return;
  const dlg = dialog || modal.querySelector(".modal-content") || modal;
  dlg.setAttribute("role", dlg.getAttribute("role") || "dialog");
  dlg.setAttribute("aria-modal", "true");
  modalFocusStack.push({ modal: modal, trigger: document.activeElement });
  if (modalFocusStack.length === 1) document.addEventListener("keydown", _onModalTabKeydown, true);
  _syncInertBackground();
  // inert 会让当前焦点元素失焦，需在其之后移焦
  const target = initialFocus || _focusables(dlg)[0] || dlg;
  setTimeout(() => {
    if (!document.contains(target)) return;
    if (target === dlg && !dlg.hasAttribute("tabindex")) dlg.setAttribute("tabindex", "-1");
    target.focus();
  }, 0);
}

// 关闭浮层：还原触发元素焦点。按 modal 精确出栈，嵌套浮层乱序关闭也不串位。
function popModalFocus(modal) {
  const idx = modal ? modalFocusStack.findIndex(e => e.modal === modal) : modalFocusStack.length - 1;
  if (idx < 0) return;
  const entry = modalFocusStack.splice(idx, 1)[0];
  const dlg = (modal && (modal.querySelector(".modal-content") || modal)) || null;
  if (dlg) dlg.removeAttribute("aria-modal");
  if (!modalFocusStack.length) document.removeEventListener("keydown", _onModalTabKeydown, true);
  _syncInertBackground();
  const t = entry.trigger;
  if (t && document.contains(t) && typeof t.focus === "function") {
    // 背景刚解除 inert，同步 focus 可能被忽略，推到下一个宏任务再聚焦
    setTimeout(() => { if (document.contains(t)) t.focus(); }, 0);
  }
}

// 多来源合并卡片的 source_group 为 ", " 连接的字符串，拆成多个来源 chip 展示
// 返回数组而非拼接字符串：此前多个来源被 join("") 直接粘连（"A群B群"），
// 而同级的关键信息用 " · " 分隔，同一行里出现两种拼法。改由调用方统一处理。
function sourceGroupChipList(source_group) {
  return (source_group || "").split(", ").filter(Boolean)
    .map(g => `<span>${esc(g)}</span>`);
}

// 引用区等纯文本上下文用：无来源时返回空串
function sourceGroupChips(source_group) {
  return sourceGroupChipList(source_group).join(" · ");
}

// ── 统一行渲染：组浮层(overlay) / 日历详情(detail) / 主体时间线(timeline) 共用 ──
// opts: { cls, showSubject, showSubscribed, collapsible, showArticleLink }
function renderItemRow(item, { cls = "", showSubject = false, showSubscribed = false, collapsible = true, showArticleLink = true } = {}) {
  const verifiedClass = item.is_verified === 1 ? "memo" : item.is_verified === -1 ? "ignored" : "";
  const keyPoints = (item.key_info || "")
    .replaceAll("，", ",").split(",").map(s => s.trim()).filter(Boolean);
  const meta = [];
  for (const p of keyPoints) meta.push(`<span>${highlight(p)}</span>`);
  // 此前无条件 push：source_group 为空时压入空串，join(" · ") 会留下尾部孤立圆点
  meta.push(...sourceGroupChipList(item.source_group));

  let imagesHtml = "";
  if (item.image_urls) {
    try {
      const urls = JSON.parse(item.image_urls);
      if (Array.isArray(urls) && urls.length > 0) {
        // img 包 button：灯箱对键盘/读屏可达（WCAG 2.1.1）；src 由委托方从内部 img 取
        imagesHtml = '<div class="card-images">' +
          urls.map((url, i) => `<button type="button" class="card-img-btn" aria-label="查看第 ${i + 1} 张图片"><img src="/api/media/${escAttr(item.source || "")}/${escAttr(url)}" loading="lazy" alt="消息图片 ${i + 1}"></button>`).join("") +
          '</div>';
      }
    } catch { /* ignore parse errors */ }
  }

  const msgTime = item.msg_time
    ? new Date(item.msg_time * 1000).toLocaleString("zh-CN")
    : (item.created_at ? new Date(item.created_at).toLocaleString("zh-CN") : "");
  const catColorStyle = catColor.get(item.category) ? `--cat:${escAttr(catColor.get(item.category))};` : "";
  // 按钮标签随卡片状态变化，避免"点忽略=取消忽略"的反直觉
  const memoLabel = item.is_verified === 1 ? "移出备忘录" : "加入备忘录";
  const ignoreLabel = item.is_verified === -1 ? "取消忽略" : "忽略";
  const subscribed = isSubscribed(item);

  // 详情块：collapsible 模式下包 .ov-detail（初始收起，展开时加载上下文）；
  // 日历详情（detail 模式）常显且不包外层
  const detailBlock = collapsible
    ? `<div class="ov-detail hidden">${imagesHtml}<div class="quote-meta">${esc(item.sender_name || "未知")} · ${msgTime} · ${sourceGroupChips(item.source_group)}</div>${quoteTextHtml(item)}${showArticleLink ? articleLinkHtml(item.article_url) : ""}<div class="card-quote-context hidden"><p class="text-muted">加载上下文中...</p></div></div>`
    : `${imagesHtml}<div class="quote-meta">${esc(item.sender_name || "未知")} · ${msgTime} · ${sourceGroupChips(item.source_group)}</div>${quoteTextHtml(item)}<div class="card-quote-context"><p class="text-muted">加载上下文中...</p></div>`;

  return `
    <div class="ov-row${cls ? " " + cls : ""} ${verifiedClass}" style="${catColorStyle}" data-id="${escAttr(item.id)}" data-source="${escAttr(item.source || "")}" data-session-id="${escAttr(item.session_id || "")}" data-msgtime="${escAttr(item.msg_time || "")}" data-msgid="${escAttr(item.source_msg_id || "")}">
      <div class="ov-row-head">
        <span class="card-category" data-cat="${escAttr(item.category)}">${esc(item.category)}</span>
        ${timeBadgeHtml(item)}
        ${showSubject && item.subject ? `<button class="subject-chip subject-link" data-subject="${escAttr(item.subject)}" title="查看该主体全部记录">${esc(item.subject)}</button>` : ""}
        ${showSubscribed && subscribed ? '<span class="subs-badge" title="命中订阅关键词">已订阅</span>' : ""}
        <span class="ov-time">${esc(itemRelativeTime(item))}</span>
        <button class="btn-copy btn-copy-icon" title="复制标题与关键信息" aria-label="复制标题与关键信息"><img src="/icons/copy.svg" class="icon-sm" alt="复制"></button>
      </div>
      <h3 class="ov-title">${highlight(item.title)}</h3>
      ${meta.length ? `<div class="ov-meta">${meta.join("")}</div>` : ""}
      ${detailBlock}
      <div class="ov-actions">
        <span class="btn-more-wrap">
          <button class="btn-more" title="更多操作（复制 / 修改分类）" aria-label="更多操作">⋯</button>
          ${renderMoreMenu(item)}
        </span>
        ${renderItemRowButtons(item)}
        <button type="button" class="btn-memo${item.is_verified === 1 ? " active" : ""}" title="${memoLabel}" aria-pressed="${item.is_verified === 1}">${memoLabel}</button>
        <button type="button" class="btn-ignore${item.is_verified === -1 ? " active" : ""}" title="${ignoreLabel}" aria-pressed="${item.is_verified === -1}">${ignoreLabel}</button>
      </div>
      ${renderItemRowMenus(item)}
    </div>`;
}

// ── 统一行内动作处理（分类/复制/提醒/备忘/忽略），四个上下文共用 ──
// ctx: { rowOf(btn), closeRowMenusOnMore, copyItemOf(row), recatOption(id, cat), verify(id, btn, row) }
// 返回 true 表示已处理按钮（调用方应停止后续行展开等逻辑）。
function handleRowAction(e, ctx) {
  const btn = e.target.closest("button");
  if (!btn) return false;
  const row = ctx.rowOf(btn);
  const id = row ? row.dataset.id : "";
  // 插件行内按钮（提醒等）优先委派
  if (consumeItemRowExtension(e, ctx)) return true;
  // 「⋯」菜单：切换显示，并关闭其它菜单
  if (btn.classList.contains("btn-more")) {
    if (!row) return true;
    const menu = row.querySelector(".card-more-menu");
    if (!menu) return true;
    const wasHidden = menu.classList.contains("hidden");
    document.querySelectorAll(".card-more-menu").forEach(m => m.classList.add("hidden"));
    if (ctx.closeRowMenusOnMore) closeItemRowMenus(e); // 插件行内菜单（提醒等）
    menu.classList.toggle("hidden", !wasHidden);
    return true;
  }
  if (btn.classList.contains("more-copy")) {
    if (!row) return true;
    const it = ctx.copyItemOf(row);
    if (it) copyItem(it);
    return true;
  }
  if (btn.classList.contains("more-recat")) {
    if (!row) return true;
    ctx.recatOption(id, btn.dataset.cat);
    return true;
  }
  if (btn.classList.contains("btn-copy")) {
    if (!row) return true;
    const it = ctx.copyItemOf(row);
    if (it) copyItem(it);
    return true;
  }
  if (btn.classList.contains("btn-memo") || btn.classList.contains("btn-ignore")) {
    if (!row) return true;
    ctx.verify(id, btn, row);
    return true;
  }
  return false;
}

// 行主体区展开/收起完整内容（原文引用/图片/上下文），组浮层与时间线共用
function toggleRowDetail(row, expandedIds) {
  const detail = row.querySelector(".ov-detail");
  if (!detail) return;
  const isOpen = !detail.classList.contains("hidden");
  detail.classList.toggle("hidden");
  if (!isOpen) expandedIds.add(row.dataset.id);
  else expandedIds.delete(row.dataset.id);
  // 展开时才装载上下文；ctxDiv 在 detail 里，dataset 在 row 上
  if (!isOpen) expandQuoteContext(detail, row);
}

// 首次展开原文引用时装载上下文：主列表卡片、键盘定位、浮层行、时间线行四处共用。
// scope 是含 .card-quote-context 的容器，srcEl 是带 data-source/session-id/msgtime/
// msgid 的元素——浮层行两者不同（ctxDiv 在 .ov-detail 里，dataset 在 .ov-row 上）。
// 已可见即直接返回（幂等，重复展开不重复请求）。
function expandQuoteContext(scope, srcEl = scope) {
  const ctxDiv = scope && scope.querySelector(".card-quote-context");
  if (!ctxDiv || !ctxDiv.classList.contains("hidden")) return;
  ctxDiv.classList.remove("hidden");
  const { source, sessionId, msgtime, msgid } = srcEl.dataset;
  if (!source || !sessionId) {
    ctxDiv.innerHTML = '<p class="text-muted">缺少会话ID，无法加载上下文（旧数据不支持）</p>';
    return;
  }
  fetchContext(ctxDiv, source, sessionId, parseInt(msgtime) || 0, msgid);
}

// 文章卡片原文链接：仅渲染合法 http(s) 链接，新窗口打开（url 来自 items/raw_messages.article_url）
function articleLinkHtml(url, extraCls = "") {
  const safe = typeof url === "string" ? url.trim() : "";
  if (!/^https?:\/\//i.test(safe)) return "";
  return `<a class="article-link${extraCls ? " " + extraCls : ""}" href="${escAttr(safe)}" target="_blank" rel="noopener noreferrer" title="打开原文">原文链接 ↗</a>`;
}

// 原文引用折叠：消息原文超过 _QUOTE_CLAMP_LINES 行（或单行超长文本估算超行）
// 时默认折叠——按整行截断显示开头部分、末尾以省略号收尾（不拦腰断句），
// 按钮「更多[N行]」/「查看全部内容」；点击展开显示全部原文（含省略号消失），
// 再次点击收起。主列表/浮层/时间线共用。
const _QUOTE_CLAMP_LINES = 6;
const _QUOTE_CLAMP_CHARS = 240; // 无换行长文本估算：卡片宽度下约 6 行的字符量

function quoteTextHtml(item) {
  const raw = item.source_quote || "";
  if (!raw.trim()) return ""; // 无原文：不渲染空引用框（按钮仍可加载上下文）
  const lines = raw.split("\n");
  const hiddenLines = lines.length - _QUOTE_CLAMP_LINES;
  const longSingle = hiddenLines <= 0 && raw.length > _QUOTE_CLAMP_CHARS;
  const needCollapse = hiddenLines > 0 || longSingle;
  const collapsed = needCollapse && !quoteExpandedIds.has(String(item.id));
  const fullHtml = `<span class="quote-full">${highlight(raw)}</span>`;
  if (!needCollapse) {
    return `<div class="quote-text">${fullHtml}</div>`;
  }
  // 折叠预览：整行截断（保留完整行），最后一行以省略号收尾
  let preview = "";
  if (hiddenLines > 0) {
    preview = lines.slice(0, _QUOTE_CLAMP_LINES).join("\n") + "\n…";
  } else {
    preview = raw.slice(0, _QUOTE_CLAMP_CHARS) + "…";
  }
  const label = collapsed
    ? (hiddenLines > 0 ? "更多[" + hiddenLines + "行]" : "查看全部内容")
    : "收起";
  const btn = `<button type="button" class="quote-expand-btn" data-id="${escAttr(item.id)}" data-label-collapsed="${escAttr(label)}" data-label-expanded="收起">${label}</button>`;
  return `<div class="quote-text${collapsed ? " is-collapsed" : ""}">` +
    `<span class="quote-preview">${highlight(preview)}</span>` +
    fullHtml +
    `</div>` + btn;
}

function renderCard(item, groupKey = "") {
  const verifiedClass = item.is_verified === 1 ? "memo" : item.is_verified === -1 ? "ignored" : "";
  const subscribed = isSubscribed(item);
  const batchSel = batchMode && selectedIds.has(String(item.id));
  const badge = timeBadgeInfo(item);
  const metaParts = [];
  const keyInfoRaw = item.key_info || "";
  if (keyInfoRaw) {
    const keyPoints = keyInfoRaw
      .replaceAll("，", ",")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    for (const p of keyPoints) {
      metaParts.push(`<span>${highlight(p)}</span>`);
    }
  }
  metaParts.push(...sourceGroupChipList(item.source_group));

  const msgTime = item.msg_time
    ? new Date(item.msg_time * 1000).toLocaleString("zh-CN")
    : (item.created_at ? new Date(item.created_at).toLocaleString("zh-CN") : "");

  // 渲染图片
  let imagesHtml = "";
  if (item.image_urls) {
    try {
      const urls = JSON.parse(item.image_urls);
      if (Array.isArray(urls) && urls.length > 0) {
        // img 包 button：灯箱对键盘/读屏可达（WCAG 2.1.1）；src 由委托方从内部 img 取
        imagesHtml = '<div class="card-images">' +
          urls.map((url, i) => `<button type="button" class="card-img-btn" aria-label="查看第 ${i + 1} 张图片"><img src="/api/media/${escAttr(item.source || "")}/${escAttr(url)}" loading="lazy" alt="消息图片 ${i + 1}"></button>`).join("") +
          '</div>';
      }
    } catch { /* ignore parse errors */ }
  }

  const catColorStyle = catColor.get(item.category) ? `--cat:${escAttr(catColor.get(item.category))};` : "";
  // 按钮标签随卡片状态变化，避免"点忽略=取消忽略"的反直觉
  const memoLabel = item.is_verified === 1 ? "移出备忘录" : "加入备忘录";
  const ignoreLabel = item.is_verified === -1 ? "取消忽略" : "忽略";
  // 无原文时按钮承担「查看上下文」职能，避免空引用框
  const hasQuote = !!(item.source_quote && item.source_quote.trim());

  return `
    <div tabindex="-1" class="item-card ${verifiedClass}${batchMode ? " batch-selectable" : ""}${batchSel ? " selected" : ""}${subscribed ? " card-subscribed" : ""}${badge && badge.expired ? " card-expired" : ""}" style="${catColorStyle}" data-id="${escAttr(item.id)}" data-key="${escAttr(groupKey)}" data-category="${escAttr(item.category)}" data-source="${escAttr(item.source || "")}" data-session-id="${escAttr(item.session_id || "")}" data-msgtime="${escAttr(item.msg_time || (item.created_at ? Math.floor(new Date(item.created_at).getTime() / 1000) : ""))}" data-msgid="${escAttr(item.source_msg_id || "")}">
      <div class="card-header">
        ${batchMode ? `<label class="batch-check"><input type="checkbox" aria-label="选择：${escAttr((item.title || "").slice(0, 30))}" ${batchSel ? "checked" : ""}></label>` : ""}
        <span class="card-category" data-cat="${escAttr(item.category)}">${esc(item.category)}</span>
        ${timeBadgeHtml(item)}
        ${item.subject && !groupKey ? `<button class="subject-chip subject-link" data-subject="${escAttr(item.subject)}" title="查看该主体全部记录">${esc(item.subject)}</button>` : ""}
        ${subscribed ? '<span class="subs-badge" title="命中订阅关键词">已订阅</span>' : ""}
        <span class="card-time"${msgTime ? ` title="${escAttr(msgTime)}"` : ""}>${esc(itemRelativeTime(item))}</span>
        <button class="btn-copy btn-copy-icon" title="复制标题与关键信息" aria-label="复制标题与关键信息"><img src="/icons/copy.svg" class="icon-sm" alt="复制"></button>
      </div>
      <h3 class="card-title">${highlight(item.title)}</h3>
      ${metaParts.length ? `<div class="card-meta">${metaParts.join("")}</div>` : ""}
      ${imagesHtml}
      <button type="button" class="card-quote-toggle" aria-expanded="false"><img src="/icons/chevron-down.svg" class="icon-sm" alt="">${hasQuote ? "原文引用" : "查看上下文"}</button>
      <div class="card-quote">
        <div class="card-quote-main">
          <div class="quote-meta">${esc(item.sender_name || "未知")} · ${msgTime} · ${sourceGroupChips(item.source_group)}</div>
          ${quoteTextHtml(item)}
          ${articleLinkHtml(item.article_url)}
        </div>
        <div class="card-quote-context hidden">
          <p class="text-muted">加载上下文中...</p>
        </div>
      </div>
      <div class="card-actions">
        <span class="btn-more-wrap">
          <button class="btn-more" title="更多操作（复制 / 修改分类）" aria-label="更多操作">⋯</button>
          ${renderMoreMenu(item)}
        </span>
        ${renderItemRowButtons(item)}
        <button type="button" class="btn-memo${item.is_verified === 1 ? " active" : ""}" title="${memoLabel}" aria-pressed="${item.is_verified === 1}">${memoLabel}</button>
        <button type="button" class="btn-ignore${item.is_verified === -1 ? " active" : ""}" title="${ignoreLabel}" aria-pressed="${item.is_verified === -1}">${ignoreLabel}</button>
      </div>
      ${renderItemRowMenus(item)}
    </div>`;
}

// 备忘/忽略按钮的视觉态与无障碍态、文案必须一起改：
// 此前各处只 toggle 了 .active，渲染时写入的 aria-pressed 与 title
// 在用户点击后就永久停留在初始值上（读屏播报与实际状态相反）。
function setToggleBtnState(btn, on, labelOn, labelOff) {
  if (!btn) return;
  btn.classList.toggle("active", on);
  btn.setAttribute("aria-pressed", String(on));
  const label = on ? labelOn : labelOff;
  btn.textContent = label;
  btn.title = label;
}

function syncVerifyButtons(root, value) {
  setToggleBtnState(root.querySelector(".btn-memo"), value === 1, "移出备忘录", "加入备忘录");
  setToggleBtnState(root.querySelector(".btn-ignore"), value === -1, "取消忽略", "忽略");
}

// 切换「原文引用 / 查看上下文」箭头方向，保留原有文案
// （此前两处 innerHTML 硬编码为「原文引用」，无原文的卡片一展开就丢掉「查看上下文」标签）
function setQuoteToggleLabel(toggle, isOpen) {
  const label = (toggle.textContent || "").trim() || "原文引用";
  const icon = isOpen ? "chevron-up" : "chevron-down";
  toggle.innerHTML = '<img src="/icons/' + icon + '.svg" class="icon-sm" alt="">' + esc(label);
}

// ── Lightbox ──
function openLightbox(srcs, index) {
  lightboxSrcs = srcs;
  lightboxIndex = index;
  lightboxScale = 1; lightboxTx = 0; lightboxTy = 0;
  updateLightbox();
  $lightbox.classList.remove("hidden");
  syncBodyScrollLock();
  // 灯箱此前既不存触发元素也不还原焦点：从组浮层内打开再关闭时，
  // 焦点会落到 body，键盘用户需从头 Tab。纳入统一栈后可正确回到原图片按钮。
  pushModalFocus($lightbox, { initialFocus: document.getElementById("lightbox-close") });
  document.addEventListener("keydown", onLightboxKeydown);
}

function closeLightbox() {
  $lightbox.classList.add("hidden");
  lightboxSrcs = [];
  syncBodyScrollLock();
  popModalFocus($lightbox);
  document.removeEventListener("keydown", onLightboxKeydown);
}

function updateLightbox() {
  $lightboxImg.src = lightboxSrcs[lightboxIndex];
  // 换图同步读屏语义（此前 alt 永远是静态"放大图片"）
  $lightboxImg.alt = "图片放大查看 " + (lightboxIndex + 1) + " / " + lightboxSrcs.length;
  lightboxScale = 1; lightboxTx = 0; lightboxTy = 0; // 换图复位缩放
  applyLightboxTransform();
  const multi = lightboxSrcs.length > 1;
  $lightboxPrev.classList.toggle("hidden", !multi);
  $lightboxNext.classList.toggle("hidden", !multi);
  $lightboxCounter.textContent = multi ? `${lightboxIndex + 1} / ${lightboxSrcs.length}` : "";
}

function applyLightboxTransform() {
  $lightboxImg.style.transform = "translate(" + lightboxTx + "px, " + lightboxTy + "px) scale(" + lightboxScale + ")";
}

function lightboxStep(delta) {
  lightboxIndex = (lightboxIndex + delta + lightboxSrcs.length) % lightboxSrcs.length;
  updateLightbox();
}

function onLightboxKeydown(e) {
  if (e.key === "Escape") {
    closeLightbox();
  } else if (e.key === "ArrowLeft" && lightboxSrcs.length > 1) {
    e.preventDefault();
    lightboxStep(-1);
  } else if (e.key === "ArrowRight" && lightboxSrcs.length > 1) {
    e.preventDefault();
    lightboxStep(1);
  }
}

// ── Verify ──
async function verifyItem(id, value, cardEl, { refresh = false, overlay = false } = {}) {
  const prev = cardEl.classList.contains("memo") ? 1 : cardEl.classList.contains("ignored") ? -1 : 0;
  if (prev === value) return;
  try {
    const data = await postVerify(id, value);

    // 自动提醒：加入备忘录后委派插件行内扩展（reminders 插件按需自动设提醒）
    notifyItemRowVerify(id, value, { overlay: overlay });

    // 操作使卡片离开当前视图 → 提供撤销入口（点击撤销恢复原状态）
    const leaving = (currentVerified === "memo" && value !== 1)
      || (currentVerified === "ignored" && value !== -1)
      || (currentVerified === "unverified" && value !== 0);
    if (leaving) {
      const label = value === 1 ? "加入备忘录"
        : value === -1 ? "忽略"
        : (prev === 1 ? "移出备忘录" : "取消忽略");
      showUndoToast(id, prev, label);
    }

    // 刷新边栏徽章数字
    if (data.categories) {
      renderNav(data.categories, data.ignoredCount, data.memoCount);
      updateActiveNav();
    }

    // 浮层内连续处理：仅本地更新该行（淡出移除），不关浮层、不整页重拉；
    // 主列表在浮层关闭时一次性收敛（closeGroupOverlay → fetchData）
    if (overlay) {
      overlayNeedsSync = true;
      cardEl.style.transition = "opacity 0.25s";
      cardEl.style.opacity = "0";
      setTimeout(() => {
        cardEl.remove();
        if (!$groupOverlayList.querySelector(".ov-row")) {
          $groupOverlayList.innerHTML = '<div class="ov-empty">已全部处理，关闭后主列表将更新</div>';
        }
      }, 250);
      return;
    }

    // 折叠组内的代表卡：组结构（成员数、代表卡）会变，重拉整组
    if (refresh) {
      fetchData();
      return;
    }

    if (value === 0) {
      // Deactivated — remove all styling
      cardEl.classList.remove("memo", "ignored");
      syncVerifyButtons(cardEl, 0);
      // If on memo or ignored view, card no longer matches filter
      if (currentVerified === "memo" || currentVerified === "ignored") {
        cardEl.style.transition = "opacity 0.3s";
        cardEl.style.opacity = "0";
        setTimeout(() => { cardEl.remove(); cleanupOrphanDividers(); }, 300);
      }
    } else if (value === 1) {
      // Marked as memo
      syncVerifyButtons(cardEl, 1);
      if (currentVerified === "memo") {
        cardEl.classList.add("memo");
        cardEl.classList.remove("ignored");
      } else {
        // On unverified or ignored view — card no longer matches filter
        cardEl.style.transition = "opacity 0.3s";
        cardEl.style.opacity = "0";
        setTimeout(() => { cardEl.remove(); cleanupOrphanDividers(); }, 300);
      }
    } else if (value === -1) {
      // Marked as ignored
      syncVerifyButtons(cardEl, -1);
      if (currentVerified === "ignored") {
        cardEl.classList.add("ignored");
        cardEl.classList.remove("memo");
      } else {
        // On unverified or memo view — card no longer matches filter
        cardEl.style.transition = "opacity 0.3s";
        cardEl.style.opacity = "0";
        setTimeout(() => { cardEl.remove(); cleanupOrphanDividers(); }, 300);
      }
    }

    // 状态变更可能改变当前查询的成员数；重新拉取当前已加载页数，
    // 让卡片、总数和组数重新使用同一套服务端筛选结果。
    fetchData();
  } catch (err) {
    console.error("Verify error:", err);
    showWriteError(err, "操作失败，请重试");
  }
}

// ── Status ──
const _STATUS_ICONS = {
  online: "/icons/check.svg",
  reconnecting: "/icons/refresh-cw.svg",
  offline: "/icons/x.svg",
  syncing: "/icons/loader-circle.svg",
};
const _STATUS_LABELS = { online: "在线", reconnecting: "重连中", offline: "离线" };

// 各消息源在线状态 → { overall, parts }（指示器圆点颜色与文字共用；parts 是文案数组）
function _statusParts(status) {
  const sources = Object.entries(status.sources || {});
  if (!sources.length) {
    // 零源降级启动：明示采集不可用，替代含混的「未连接」
    return { overall: "offline", parts: ["无消息源（检查插件配置，降级运行）"] };
  }
  const states = sources.map(([, s]) => s.status || "offline");
  const overall = states.every(st => st === "online") ? "online"
    : states.some(st => st === "reconnecting") ? "reconnecting"
    : "offline";
  const parts = sources.map(([name, s]) => {
    // 状态值收敛到已知白名单，未知一律按 offline 呈现（避免
    // _STATUS_ICONS/_STATUS_LABELS 查表得 undefined）；与 openStatusPanel 同口径。
    const raw = s.status || "offline";
    const st = Object.prototype.hasOwnProperty.call(_STATUS_LABELS, raw) ? raw : "offline";
    const icon = _STATUS_ICONS[st] || _STATUS_ICONS.offline;
    return `<img src="${icon}" class="icon" alt="">${esc(name)} ${esc(_STATUS_LABELS[st] || raw)}`;
  });
  return { overall, parts };
}

function updateStatus(status) {
  // 记录同步状态：保存设置时据此决定立即应用或延迟到同步完成后
  lastStatusInfo = status;
  isSyncing = !!status.syncing;
  const { overall, parts } = _statusParts(status);
  $statusIndicator.className = `status ${overall}`;
  if (syncProgressPhase !== "idle") {
    // 同步进度展示中：不覆盖进度文本（源状态文案等收尾后由
    // restoreStatusTextAfterProgress 用 lastStatusInfo 重渲染）；
    // 按钮态照常维护，圆点颜色仍反映连接状态
    setSyncButton(status.syncing || manualSyncWait);
    return;
  }
  $statusText.classList.remove("hidden");
  if (status.syncing) {
    // 同步中不隐藏源在线状态：各源状态照常显示，末尾追加"正在同步"
    $statusText.innerHTML = (parts.length ? parts.join(" · ") : "未连接")
      + ` · <img src="${_STATUS_ICONS.syncing}" class="icon icon-spin" alt="">正在同步`;
    setSyncButton(true);
    return;
  }
  $statusText.innerHTML = (parts.length ? parts.join(" · ") : "未连接") + ` · 上次同步 ${syncRelativeText(status.lastSync)}`;
  setSyncButton(manualSyncWait);
}

// ── 错误/警告横幅：同步失败（lastError）、阶段缺失/无类别（lastWarning）、
// 零源降级（sources 为空）显式提示 ──
// 关闭仅当前会话生效（下次 fetchData 若状态仍在会重现）；重试按钮复用同步入口。
function renderStatusBanner(status) {
  const banner = document.getElementById("error-banner");
  if (!banner) return;
  const err = status && status.lastError;
  const warn = status && status.lastWarning;
  const zeroSource = status && !Object.keys(status.sources || {}).length;
  banner.classList.toggle("hidden", !err && !warn && !zeroSource);
  if (!err && !warn && !zeroSource) {
    banner.innerHTML = "";
    return;
  }
  // 零源降级是独立提示：与 lastError/lastWarning 不同源、可共存提示——
  // 无 err/warn 时单独显示，有 err/warn 时让位给更具体的报错（零源信息
  // 已在状态文字「无消息源（检查插件配置，降级运行）」中可见）。
  let action = null;
  let isErr = false;
  let text = "";
  if (err) {
    isErr = true;
    text = err;
    action = { label: "重试同步", data: "retry" };
  } else if (warn) {
    text = warn;
    action = { label: "去设置", data: "settings" };
  } else if (zeroSource) {
    text = "未启用任何消息源，消息采集不可用";
    action = { label: "去启用", data: "settings-plugins" };
  }
  const actionBtn = action
    ? '<button type="button" class="error-banner-btn" data-action="' + action.data + '">' + action.label + "</button>"
    : "";
  banner.className = "error-banner " + (isErr ? "error" : "warning");
  banner.innerHTML =
    '<span class="error-banner-text">' + esc(text) + '</span>' + actionBtn +
    '<button type="button" class="error-banner-close" title="关闭" aria-label="关闭">'
    + '<img src="/icons/x.svg" class="icon-sm" alt=""></button>';
  banner.querySelector(".error-banner-close").addEventListener("click", () => {
    banner.classList.add("hidden");
    banner.innerHTML = "";
  });
  banner.querySelector(".error-banner-btn").addEventListener("click", () => {
    const btn = banner.querySelector(".error-banner-btn");
    if (btn.dataset.action === "retry") {
      const syncBtn = document.getElementById("sync-btn");
      if (syncBtn) syncBtn.click();
    } else if (btn.dataset.action === "settings-plugins") {
      openSettingsModal(null, { panel: "plugins" }); // 直达「插件」面板
    } else {
      const link = document.getElementById("settings-link");
      if (link) link.click();
    }
  });
}

// ── 公告条：持续条件通知（嵌入未启用/不可用等），条件解除自动消失 ──
// 数据两路：/api/status.announcements（fetchData 轮询兜底）+
// announcements_updated SSE（增删即时推送）。× 仅本会话隐藏；
// 后端撤销公告后前端自然清除，不做本地过期推断。
const _dismissedAnnouncements = new Set();

function renderAnnouncements(announcements) {
  const box = document.getElementById("announcements");
  if (!box) return;
  const raw = Array.isArray(announcements)
    ? announcements.filter(a => a && a.message)
    : null;
  if (raw) {
    // 标志取**未过滤**的原始列表：用户点掉横幅只是本会话隐藏它，暂停状态本身不变
    const wasPaused = benchmarkPaused;
    benchmarkPaused = raw.some(a => a.code === "benchmark_paused");
    if (wasPaused && !benchmarkPaused) {
      // 标志由有变无 = 基准刚结束：暂停期消息需一次同步补齐（默认无周期同步）
      showToast("基准已结束；如未开启周期同步，建议点一次同步",
        { type: "info", duration: 6000 });
    }
  }
  const list = (raw || []).filter(
    a => !_dismissedAnnouncements.has(a.code)
  );
  if (!list.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = list.map(a =>
    '<div class="error-banner warning" data-code="' + esc(a.code || "") + '">' +
    '<span class="error-banner-text">' + esc(a.message) + '</span>' +
    '<button type="button" class="error-banner-close" title="关闭" aria-label="关闭">' +
    '<img src="/icons/x.svg" class="icon-sm" alt=""></button>' +
    '</div>'
  ).join("");
  box.querySelectorAll(".error-banner-close").forEach(btn => {
    btn.addEventListener("click", () => {
      const banner = btn.closest(".error-banner");
      if (banner && banner.dataset.code) _dismissedAnnouncements.add(banner.dataset.code);
      banner.remove();
      if (!box.querySelector(".error-banner")) box.classList.add("hidden");
    });
  });
}

// 公告的 SSE 推送入口：暂停标志切换时列表区立即重绘。
// renderAnnouncements 在 fetchData 中途也会被调用（那里其后本就跟着 renderItems），
// 所以刷新只能挂在这条**不走 fetchData** 的推送上——否则要等下一次定时刷新
// （默认 300s），期间用户会看到「基准已结束」提示却仍是暂停期的旧列表。
// 只重新拉取、不做本地重渲染。
function onAnnouncementsPushed(announcements) {
  const wasPaused = benchmarkPaused;
  renderAnnouncements(announcements);
  if (wasPaused !== benchmarkPaused) fetchData();
}

// ── Timer ──
function startRefreshTimer() {
  if (refreshTimer) clearInterval(refreshTimer);
  refreshTimer = setInterval(fetchData, refreshIntervalSec * 1000);
}

// ── Context ──

function renderContextHtml(msgs, sourceMsgId) {
  if (msgs.length === 0) {
    return '<p class="text-muted">无上下文</p>';
  }
  return '<div class="ctx-label">附近消息</div>' + msgs.map(m => {
    const t = new Date(m.time * 1000).toLocaleString("zh-CN");
    const text = (m.content || "").replace(/<[^>]*>/g, "").split("\n")[0].trim();
    if (!text) return "";
    const isTarget = !!sourceMsgId && m.msg_id === sourceMsgId;
    const cls = isTarget ? "ctx-msg ctx-target" : "ctx-msg";
    const link = articleLinkHtml(m.article_url, "ctx-article-link");
    // 链接位于消息内容（文本行）末尾，而非发送者/时间行
    return `<div class="${cls}"><span class="ctx-sender">${esc(m.sender)}</span> <span class="ctx-time">${t}</span><br>${esc(text)}${link}</div>`;
  }).join("");
}

async function fetchContext(ctxDiv, source, sessionId, aroundTime, sourceMsgId) {
  const cacheKey = source + "|" + sessionId + "|" + (aroundTime || 0);
  // 缓存只存与卡片无关的原始消息列表；高亮目标按当前卡片的 sourceMsgId 现渲染，
  // 避免同秒多条消息命中同一份已渲染 HTML 而互相串高亮。
  // 后端以 t 为锚点双向取数并接收 msgId 兜底，保证目标消息必达（高活跃会话
  // 中窗口内最早 30 条会截掉目标，见 get_context_messages）。
  let msgs = contextCache.get(cacheKey);
  if (msgs === undefined) {
    try {
      const data = await getJson(`/api/context?source=${encodeURIComponent(source)}&session_id=${encodeURIComponent(sessionId)}&t=${aroundTime || 0}&msgId=${encodeURIComponent(sourceMsgId || "")}`);
      msgs = data.messages || [];
      if (contextCache.size > 50) contextCache.delete(contextCache.keys().next().value);
      contextCache.set(cacheKey, msgs);
    } catch {
      ctxDiv.innerHTML = '<p class="text-muted">加载失败</p>';
      return;
    }
  }
  ctxDiv.innerHTML = renderContextHtml(msgs, sourceMsgId);
}

// ── Sessions ──

// 设置侧时间档位初始值：localStorage 存值优先，否则服务端默认
// （BACKFILL_HOURS；<=0 视为“全部”）。向导侧不持久化，进入时直接 reset() 回 'all'。
function initSessionTimeFilter() {
  const saved = lsGet("briefdesk.sessionTimeFilter");
  const raw = saved !== null ? saved : (sessionDefaultBackfill > 0 ? sessionDefaultBackfill : "all");
  sessionFilter.setTime(raw);
}

// 按「实际启用源」裁剪会话列表：后端 /api/sessions 会返回库里全部会话
// （含历史上曾启用、现已停用源的残留行，如仅启用 qqflow 时的 weflow-legacy 会话）。
// enabledSources 为空（/api/status 尚未加载或加载失败）时保守放行全部，避免误伤。
function filterSessionsByEnabledSources(sessions) {
  if (!Array.isArray(sessions)) return [];
  if (enabledSources.length === 0) return sessions;
  return sessions.filter(s => enabledSources.includes(s.source));
}

async function loadSessions() {
  try {
    await loadEnabledSources(); // 确保裁剪依据（启用源列表）在渲染前就绪
    const data = await getJson("/api/sessions");
    if (typeof data.backfillHours === "number" && Number.isFinite(data.backfillHours)) {
      sessionDefaultBackfill = data.backfillHours;
    }
    initSessionTimeFilter();
    renderSessions(data.sessions || []);
  } catch (err) {
    $sessionList.innerHTML = '<p class="text-muted">加载失败</p>';
  }
}

function renderSessions(sessions) {
  // 只显示「实际启用源」的会话，剔除残留的已停用源会话（见 filterSessionsByEnabledSources）
  sessions = filterSessionsByEnabledSources(sessions);
  // 快照服务端启用状态，作为保存时 diff 基准（草稿模式）
  sessionOriginal = sessions.map(s => ({ source: s.source, session_id: s.session_id, enabled: s.enabled }));
  if (sessions.length === 0) {
    $sessionList.innerHTML = '<p class="text-muted">暂无群聊，等待同步后自动发现</p>';
    return;
  }
  const allEnabled = sessions.every(s => s.enabled);
  const html = [
    `<label class="session-row session-row-all">
      <input type="checkbox" id="session-select-all" ${allEnabled ? "checked" : ""}>
      <span>全选</span>
    </label>`,
    ...sessions.map(s => {
      const kindTag = s.is_official ? '公' : (s.is_group ? '群' : '私');
      return `
      <label class="session-row" data-is-group="${s.is_group ? "1" : "0"}" data-is-official="${s.is_official ? "1" : "0"}" data-source="${escAttr(s.source)}" data-last-active="${escAttr(s.last_active || "")}">
        <input type="checkbox" data-source="${escAttr(s.source)}" data-session-id="${escAttr(s.session_id)}" ${s.enabled ? "checked" : ""}>
        <span class="session-name">${esc(s.name)}</span>
        <span class="text-muted" style="font-size:11px">${esc(kindTag)} · ${esc(s.source)} · ${esc(s.session_id.substring(0, 15))}...</span>
      </label>
    `;
    })
  ].join("");
  $sessionList.innerHTML = html;

  // Select all (draft mode): 只作用于当前可见行，不调 API；保存时统一应用
  document.getElementById("session-select-all").addEventListener("change", (e) => {
    if (selectAllBusy) return;
    selectAllBusy = true;
    try {
      const check = e.target.checked;
      $sessionList.querySelectorAll("input[data-session-id]").forEach(cb => {
        const row = cb.closest(".session-row");
        if (row && row.style.display !== "none") cb.checked = check;
      });
    } finally {
      selectAllBusy = false;
      sessionFilter.updateSelectAll();
    }
  });
  sessionFilter.apply(); // 内含 updateSelectAll
}

// 会话行过滤判定：设置「群聊筛选」与首次使用向导 step2 共用同一规则。
// 类型多选（空集=全部，类型内 OR）+ 消息源多选（空集=全部，源内 OR）+
// 名称搜索 + 时间过滤（last_active 窗口），四者叠加 AND。
function sessionRowMatches(row, { types, sources, query, cutoff }) {
  const isGroup = row.dataset.isGroup === "1";
  const isOfficial = row.dataset.isOfficial === "1";
  const rowKind = isOfficial ? "official" : (isGroup ? "group" : "private");
  const typeOk = types.size === 0 || types.has(rowKind);
  const sourceOk = sources.size === 0 || sources.has(row.dataset.source);
  const text = row.textContent?.toLowerCase() || "";
  const textOk = !query || text.includes(query);
  const lastActive = parseInt(row.dataset.lastActive || "", 10);
  const timeOk = cutoff === 0 || (lastActive > 0 && lastActive >= cutoff);
  return typeOk && sourceOk && textOk && timeOk;
}

// ── 会话筛选控制器工厂 ──
// 设置「群聊筛选」与向导 step2 是同一套筛选（sessionRowMatches 的四维 AND），
// 此前两侧各自维护 4 个状态变量、8 个函数、2 组事件处理，改一处漏一处的成本极高
// （向导侧的自定义小时数就漏了 normalize：输入非数字会得到 NaN cutoff 而全表隐藏）。
// 现两侧都由本工厂产出实例，差异只剩三个显式选项：
//   storageKey  时间档位是否持久化（设置持久化，向导每次进入重置）
//   emptyHint   无匹配时是否显示提示行（向导有，设置无——保持各自现状）
//   pruneSources 源列表变化时是否清理已选中的失效源（仅设置侧的芯片会重渲染）
// 状态收敛进实例后，模块级只剩 enabledSources / sessionDefaultBackfill 两个真共享量。
function createSessionFilter({ ids, storageKey = null, emptyHint = null, pruneSources = false }) {
  const $ = (id) => (id ? document.getElementById(id) : null);
  const state = { types: new Set(), sources: new Set(), time: "all" };

  // 时间档位规范化：'all' 或正数小时；空/0/非数字一律退化为 'all'（不筛选）
  const normalizeTime = (v) => {
    if (v === "all") return "all";
    const n = Number(v);
    return !Number.isFinite(n) || n <= 0 ? "all" : n;
  };

  // 控件与 state.time 同步：输入框是值的唯一事实来源，下拉是快捷设置 + 档位指示；
  // 命中预设则下拉选中该档并回填输入框，否则下拉显示“自定义”
  function syncTimeControls() {
    const preset = $(ids.timePreset);
    const custom = $(ids.timeCustom);
    if (!preset || !custom) return;
    if (state.time === "all") {
      preset.value = "all";
      custom.value = "";
    } else if (SESSION_TIME_PRESETS[String(state.time)] !== undefined) {
      preset.value = String(state.time);
      custom.value = String(state.time);
    } else {
      preset.value = "custom";
      custom.value = String(state.time);
    }
  }

  // 全选框三态：全选 / 部分勾选（半选）/ 未选（仅统计当前可见行）
  function updateSelectAll() {
    const all = $(ids.selectAll);
    const list = $(ids.list);
    if (!all || !list) return;
    const boxes = Array.from(list.querySelectorAll("input[data-session-id]"))
      .filter(b => {
        const row = b.closest(".session-row");
        return row && row.style.display !== "none";
      });
    const checked = boxes.filter(b => b.checked).length;
    all.checked = boxes.length > 0 && checked === boxes.length;
    all.indeterminate = checked > 0 && checked < boxes.length;
  }

  // 四维叠加过滤当前列表；搜索词从输入框现读（输入框即事实来源，无需另存状态）
  function apply() {
    const list = $(ids.list);
    if (!list) return;
    const search = $(ids.search);
    const query = search ? search.value.toLowerCase().trim() : "";
    // 时间窗口起点（秒）：会话最近消息时间（last_active）>= 起点才显示
    const cutoff = state.time === "all" ? 0 : (Date.now() / 1000) - state.time * 3600;
    let visible = 0;
    list.querySelectorAll(".session-row:not(.session-row-all)").forEach(row => {
      const show = sessionRowMatches(row, {
        types: state.types,
        sources: state.sources,
        query,
        cutoff,
      });
      row.style.display = show ? "" : "none";
      if (show) visible++;
    });
    if (emptyHint) {
      const hint = list.querySelector(emptyHint);
      if (hint) hint.classList.toggle("hidden", visible > 0);
    }
    updateSelectAll();
  }

  // 芯片激活态：'all' 芯片在空集时点亮，其余按是否入选
  function paintChips(containerId, key, attr) {
    const box = $(containerId);
    if (!box) return;
    box.querySelectorAll(".filter-chip").forEach(c => {
      const v = c.dataset[attr];
      const active = (!v || v === "all") ? state[key].size === 0 : state[key].has(v);
      c.classList.toggle("active", active);
      c.setAttribute("aria-pressed", String(active));
    });
  }
  const paintTypes = () => paintChips(ids.typeFilter, "types", "type");
  const paintSources = () => paintChips(ids.sourceFilter, "sources", "source");

  // 多选开关：点“全部”清空（=不筛选），否则该项独立切换；
  // 取消最后一个选中项后回到空集，不会出现空列表
  function toggle(key, value) {
    if (!value || value === "all") state[key].clear();
    else if (state[key].has(value)) state[key].delete(value);
    else state[key].add(value);
  }

  function setTime(v) {
    state.time = normalizeTime(v);
    if (storageKey) {
      lsSet(storageKey, state.time);
    }
    syncTimeControls();
    apply();
  }

  // 消息源芯片：芯片 = 实际启用源（/api/status 的 sources keys），
  // 仅 1 个源时筛选无意义，整组隐藏；与类型/搜索 AND 叠加，不参与保存 diff
  async function renderSourceChips() {
    const box = $(ids.sourceFilter);
    const group = $(ids.sourceGroup);
    if (!box || !group) return;
    if (!enabledSources.length) await loadEnabledSources();
    group.classList.toggle("hidden", enabledSources.length < 2);
    box.innerHTML =
      `<button type="button" class="filter-chip" data-source="all">全部</button>` +
      enabledSources.map(s =>
        `<button type="button" class="filter-chip" data-source="${escAttr(s)}">${esc(s)}</button>`
      ).join("");
    if (pruneSources) {
      // 源列表变化（异常场景）时清理残留选中项，避免选中已不存在的源
      for (const s of state.sources) {
        if (!enabledSources.includes(s)) state.sources.delete(s);
      }
    }
    paintSources();
  }

  // 重置为初始态：清空多选与搜索框，时间档位回到 initial（设置侧传 localStorage/
  // 服务端默认，向导侧不传 = 'all'）
  function reset(initial = "all") {
    state.types.clear();
    state.sources.clear();
    state.time = normalizeTime(initial);
    const search = $(ids.search);
    if (search) search.value = "";
    syncTimeControls();
    paintTypes();
    paintSources();
  }

  // 事件绑定：搜索输入 / 类型芯片 / 源芯片 / 时间预设 + 自定义。
  // 元素可能不存在（向导 DOM 是可选的），逐个判空。
  function bindEvents() {
    const search = $(ids.search);
    if (search) search.addEventListener("input", apply);

    const typeBox = $(ids.typeFilter);
    if (typeBox) typeBox.addEventListener("click", (e) => {
      const chip = e.target.closest(".filter-chip");
      if (!chip) return;
      toggle("types", chip.dataset.type);
      paintTypes();
      apply();
    });

    const sourceBox = $(ids.sourceFilter);
    if (sourceBox) sourceBox.addEventListener("click", (e) => {
      const chip = e.target.closest(".filter-chip");
      if (!chip) return;
      toggle("sources", chip.dataset.source);
      paintSources();
      apply();
    });

    const preset = $(ids.timePreset);
    const custom = $(ids.timeCustom);
    if (preset) preset.addEventListener("change", () => {
      // 选中“自定义”仅聚焦输入框，保留当前值等用户修改
      if (preset.value === "custom") { if (custom) custom.focus(); return; }
      setTime(preset.value);
    });
    if (custom) custom.addEventListener("input", () => setTime(custom.value)); // 空/0 → all
  }

  return { state, apply, reset, setTime, bindEvents, renderSourceChips, paintTypes, paintSources, updateSelectAll, syncTimeControls };
}

// 设置「群聊筛选」：时间档位持久化，源芯片重渲染时清理失效选中项，无空态提示行
const sessionFilter = createSessionFilter({
  ids: {
    list: "session-list",
    selectAll: "session-select-all",
    search: "session-search",
    typeFilter: "session-type-filter",
    sourceFilter: "session-source-filter",
    sourceGroup: "session-source-group",
    timePreset: "session-time-preset",
    timeCustom: "session-time-custom",
  },
  storageKey: "briefdesk.sessionTimeFilter",
  pruneSources: true,
});

// 向导 step2：与设置同规则、独立状态；不持久化时间档位，无匹配时显示提示行
const onboardFilter = createSessionFilter({
  ids: {
    list: "onboard-sessions",
    selectAll: "onboard-select-all",
    search: "onboard-session-search",
    typeFilter: "onboard-type-filter",
    sourceFilter: "onboard-source-filter",
    sourceGroup: "onboard-source-group",
    timePreset: "onboard-time-preset",
    timeCustom: "onboard-time-custom",
  },
  emptyHint: ".onboard-filter-empty",
});

// 拉取启用源列表（设置与向导 step2 共用，也是会话列表按启用源裁剪的依据）：
// 失败时退化为空列表（不阻断）
async function loadEnabledSources() {
  try {
    const status = await getJson("/api/status");
    enabledSources = Object.keys(status.sources || {}).sort();
  } catch (err) {
    console.error("Load source filter chips error:", err);
    enabledSources = [];
  }
}

// ── Categories ──

// 预设色板（颜色 + 图标组合）：默认五类沿用原颜色与图标（视觉不变）；
// 补充色块从 briefdesk/ui/icons/ 目录挑选语义合理的通用图标；默认灰配通用"文件"图标
const _CAT_PALETTE = [
  { color: "#2563EB", icon: "/icons/calendar.svg" },
  { color: "#7C3AED", icon: "/icons/users.svg" },
  { color: "#059669", icon: "/icons/book.svg" },
  { color: "#D97706", icon: "/icons/arrow-left-right.svg" },
  { color: "#DB2777", icon: "/icons/clock.svg" },
  { color: "#0EA5E9", icon: "/icons/info.svg" },
  { color: "#F59E0B", icon: "/icons/tag.svg" },
  { color: "#10B981", icon: "/icons/file-text.svg" },
  { color: "#EF4444", icon: "/icons/bell.svg" },
  { color: "#8B5CF6", icon: "/icons/bookmark.svg" },
  { color: "#6B7280", icon: "/icons/file.svg" },
  // 默认十三类的后八类：失物招领/求助互助/组队拼团/兼职家教/免费福利/房屋租售/志愿公益/奖助申报
  { color: "#DC2626", icon: "/icons/search.svg" },
  { color: "#EA580C", icon: "/icons/info.svg" },
  { color: "#0891B2", icon: "/icons/users.svg" },
  { color: "#CA8A04", icon: "/icons/tag.svg" },
  { color: "#16A34A", icon: "/icons/check.svg" },
  { color: "#9333EA", icon: "/icons/layout-grid.svg" },
  { color: "#0D9488", icon: "/icons/bell-plus.svg" },
  { color: "#BE185D", icon: "/icons/file-text.svg" },
];
const _CAT_PALETTE_DEFAULT_COLOR = "#6B7280";

// 类别图标与预设颜色映射：图标不入库，渲染时按类别的 color 从色板派生
function _paletteIcon(color) {
  const p = _CAT_PALETTE.find(c => c.color === color);
  return p ? p.icon : "";
}

async function loadCategories() {
  try {
    const data = await getJson("/api/categories");
    const cats = data.categories || [];
    catOriginal = cats;
    catDraft = cats.map(c => ({ ...c, key: `s${c.id}` }));
    catDeleted = [];
    renderCategoryToggles();
  } catch (err) {
    $categoryToggles.innerHTML = '<p class="text-muted">加载失败</p>';
  }
}

function renderCategoryToggles() {
  if (!catDraft) return;
  const draftKeys = new Set(catDraft.map(c => c.key));
  // 待删除行已从草稿移除，追加在列表末尾展示（灰化 + 撤销）
  const pendingDel = catDeleted.filter(d => !draftKeys.has(d.key));
  const allRows = [...catDraft, ...pendingDel.map(d => d.row)];
  if (allRows.length === 0) {
    $categoryToggles.innerHTML = '<p class="text-muted">暂无类别，点击上方"添加类别"</p>';
    return;
  }
  $categoryToggles.innerHTML = allRows.map(c => {
    const isNew = c.id === null;
    const delRec = catDeleted.find(d => d.key === c.key);
    const isPendingDel = !!delRec;
    const delMarkup = isPendingDel ? `
      <span class="cat-pending-tag">保存后删除${delRec.purgeItems ? "（含卡片）" : ""}</span>
      <button class="cat-undo">撤销</button>` : `
      <label class="cat-toggle-label">
        <input type="checkbox" data-cat-id="${c.key}" ${c.enabled ? "checked" : ""}>
        <span class="cat-name">${esc(c.name)}${isNew ? ' <em class="cat-new-tag">新增</em>' : ""}</span>
        <span class="text-muted" style="font-size:11px">(${escAttr(c.item_count)})</span>
      </label>
      <button class="cat-edit">编辑</button>
      <button class="cat-del">删除</button>`;
    const rowIcon = _paletteIcon(c.color);
    return `
    <div class="cat-row${isPendingDel ? " cat-row-pending-del" : ""}" data-cat-id="${c.key}" data-is-new="${isNew ? "1" : ""}" data-color="${escAttr(c.color || "")}" style="--cat:${escAttr(c.color || "")}">
      <div class="cat-row-main">
        ${rowIcon ? `<img class="icon-sm cat-icon" src="${rowIcon}" alt="">` : ""}
        ${delMarkup}
      </div>
      ${isPendingDel ? "" : `
      <div class="cat-edit-form hidden">
        <input type="text" class="cat-edit-name" value="${escAttr(c.name)}" maxlength="20">
        <textarea class="cat-edit-prompt" rows="3" maxlength="400">${esc(c.prompt)}</textarea>
        <div class="cat-palette"></div>
        <div class="cat-edit-actions">
          <button class="cat-edit-save">确认</button>
          <button class="cat-edit-cancel">取消</button>
        </div>
      </div>
      <div class="cat-del-confirm hidden">
        <span class="text-muted">${isNew ? "该类别尚未保存到服务器" : `该类别有 ${c.item_count} 张卡片`}（删除将在保存后生效）</span>
        <div class="cat-del-actions">
          ${isNew ? `<button class="cat-del-keep">移除</button>` : `
          <button class="cat-del-keep">仅删除类别</button>
          <button class="cat-del-purge">删除类别及卡片</button>`}
          <button class="cat-del-cancel">取消</button>
        </div>
      </div>`}
    </div>`;
  }).join("");
}

// 色板：每个色块 = 颜色 + 图标 组合，点击选中；按颜色匹配选中态
function renderPalette(el, selectedColor) {
  el.innerHTML = _CAT_PALETTE.map(c =>
    `<span class="cat-swatch${c.color === selectedColor ? " selected" : ""}" data-color="${c.color}" data-icon="${c.icon}" style="background:${c.color}" title="${c.color}">
      <img class="cat-swatch-icon" src="${c.icon}" alt="">
    </span>`
  ).join("");
}

function getPaletteColor(el) {
  const sel = el.querySelector(".cat-swatch.selected");
  return sel ? sel.dataset.color : _CAT_PALETTE_DEFAULT_COLOR;
}

function enterCategoryEdit(row, btn) {
  btn.closest(".cat-row-main").classList.add("hidden");
  const form = row.querySelector(".cat-edit-form");
  form.classList.remove("hidden");
  renderPalette(form.querySelector(".cat-palette"), row.dataset.color || "#6B7280");
}

// 添加表单"确认"：暂存为新草稿行（id=null），点设置"保存"后才创建
function confirmAddCategory() {
  const name = $catAddName.value.trim();
  if (!name) {
    showToast("类别名称不能为空", { type: "error", duration: 4000 });
    return;
  }
  if (!catDraft) {
    showToast("类别列表尚未加载，请稍后重试", { type: "error", duration: 4000 });
    return;
  }
  catDraft.push({
    key: `n${++catSeq}`,
    id: null,
    name,
    prompt: $catAddPrompt.value.trim(),
    color: getPaletteColor($catAddPalette),
    enabled: 1,
    item_count: 0,
  });
  $catAddForm.classList.add("hidden");
  $categoryAdd.classList.remove("hidden");
  renderCategoryToggles();
  _updateSaveButton(); // click 驱动的草稿变更不经 input/change 事件，显式刷新计数
}

// 行内编辑"确认"：把表单值写回草稿行，点设置"保存"后才更新
function confirmEditCategory(row) {
  const name = row.querySelector(".cat-edit-name").value.trim();
  if (!name) {
    showToast("类别名称不能为空", { type: "error", duration: 4000 });
    return;
  }
  const item = catDraft && catDraft.find(c => c.key === row.dataset.catId);
  if (item) {
    item.name = name;
    item.prompt = row.querySelector(".cat-edit-prompt").value.trim();
    item.color = getPaletteColor(row.querySelector(".cat-palette"));
  }
  renderCategoryToggles();
  _updateSaveButton(); // click 驱动的草稿变更不经 input/change 事件，显式刷新计数
}

// 删除确认：从草稿移除（id=null 的新行直接丢弃；已有类别记入 catDeleted 待保存时删除）
function markDelete(key, purge) {
  if (!catDraft) return; // 草稿未加载时行渲染不出来，纯防御
  const idx = catDraft.findIndex(c => c.key === key);
  if (idx === -1) return;
  const [c] = catDraft.splice(idx, 1);
  if (c.id !== null) {
    catDeleted.push({ key: c.key, row: c, purgeItems: purge });
  }
  renderCategoryToggles();
  _updateSaveButton(); // click 驱动的草稿变更不经 input/change 事件，显式刷新计数
}

// 撤销待删除：恢复完整草稿行（含未保存的编辑）
function undoDelete(key) {
  if (!catDraft) return; // 草稿未加载时撤销按钮不可达，纯防御
  const idx = catDeleted.findIndex(d => d.key === key);
  if (idx === -1) return;
  const [d] = catDeleted.splice(idx, 1);
  catDraft.push(d.row);
  renderCategoryToggles();
  _updateSaveButton(); // click 驱动的草稿变更不经 input/change 事件，显式刷新计数
}

// 收集类别/会话草稿与基线的差异操作列表（纯函数：不改状态、不弹窗）。
// 脏检查（_hasPendingChanges）与保存（collectAllOps）共用本函数——
// 保证「关闭时问的」与「保存时存的」永远一致，杜绝两套事实源漂移。
function _diffCategoryOps() {
  if (!catDraft) return []; // 类别草稿未加载 = 无草稿可言（不阻塞其它源保存）
  const ops = [];
  // 类别顺序：先删、再改、后增（改名先于同名新建执行，释放旧名避免 UNIQUE 冲突；
  // 会话开关与类别无关，放最后）
  for (const d of catDeleted) {
    // name 用服务端原名称：行可能先被改名再删除，草稿名不是服务端名，
    // currentCategory 跟随与最终名称校验都需要原名
    const orig = catOriginal.find(o => o.id === d.row.id);
    ops.push({ type: "delete", id: d.row.id, name: orig ? orig.name : d.row.name, purgeItems: d.purgeItems });
  }
  for (const c of catDraft) {
    if (c.id === null) continue;
    const orig = catOriginal.find(o => o.id === c.id);
    if (!orig) continue;
    const body = {};
    if (c.name !== orig.name) body.name = c.name;
    if (c.prompt !== orig.prompt) body.prompt = c.prompt;
    if (c.color !== orig.color) body.color = c.color;
    if (Object.keys(body).length) {
      ops.push({ type: "update", id: c.id, origName: orig.name, ...body });
    }
    if (c.enabled !== orig.enabled) {
      ops.push({ type: "toggle", id: c.id });
    }
  }
  for (const c of catDraft) {
    if (c.id !== null) continue;
    ops.push({ type: "create", name: c.name, prompt: c.prompt, color: c.color, enabled: c.enabled });
  }
  // 会话：对比 sessionOriginal 快照，翻转变更项
  $sessionList.querySelectorAll("input[data-session-id]").forEach(cb => {
    const orig = sessionOriginal.find(s => s.source === cb.dataset.source && s.session_id === cb.dataset.sessionId);
    if (!orig) return;
    if (orig.enabled !== (cb.checked ? 1 : 0)) {
      ops.push({ type: "sessionToggle", source: cb.dataset.source, sessionId: cb.dataset.sessionId });
    }
  });
  return ops;
}

// 保存时刻快照收集全部设置变更操作——即使同步中挂起、之后弹窗重开重载
// 草稿，操作依然有效；最终名称集合冲突时返回 null（已弹窗说明）。
function collectAllOps() {
  const ops = _diffCategoryOps();
  // 最终名称集合校验：改名 A→B 且新建 B、两类别改名为同一新名等在服务端必然
  // 409，提前拦截并指明冲突名，避免操作执行到一半才失败。
  // 新建名撞"正在被删除/改名的旧名"不算冲突（先删后建/先改后建可成功）。
  const nameCounts = new Map(); // name → 最终出现次数（现有类别各计 1）
  for (const c of catOriginal) nameCounts.set(c.name, 1);
  const addCount = (name, delta) => nameCounts.set(name, (nameCounts.get(name) || 0) + delta);
  for (const op of ops) {
    if (op.type === "delete") addCount(op.name, -1);
    else if (op.type === "update" && op.name) {
      addCount(op.origName, -1);
      addCount(op.name, +1);
    } else if (op.type === "create") addCount(op.name, +1);
  }
  for (const [name, cnt] of nameCounts) {
    if (cnt > 1) {
      showToast("类别名称冲突：\"" + name + "\" 会被多个类别占用，请先调整", { type: "error", duration: 6000 });
      return null;
    }
  }
  return ops;
}

// ── HTTP 单源：全部 JSON 接口调用只走这一层 ──
// 此前各调用点手抄 fetch + res.ok 判断，错误形状各自为政（状态码格式不一、
// 有的静默返回 null、有的只 console 不抛），同一个 500 在不同入口表现不同，
// 排障时无从对齐。现在错误形状
// 只有一种：非 2xx 抛 `HTTP <code>`。「失败静默降级」的调用点写
// `.catch(() => null)`——把降级意图摊在调用点上，而非藏进各自的 res.ok 分支。
async function reqJson(url, { method = "GET", body } = {}) {
  const res = await fetch(url, {
    method,
    // 无体请求显式不带 Content-Type（GET/DELETE 及纯触发式 POST）
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    const err = new Error(`HTTP ${res.status}`);
    // 结构化错误体挂到 payload（如 PLUGINS 校验 409 的 {detail:{issues}}）；
    // 无体/非 JSON 响应静默忽略，调用点按需取用
    try { err.payload = await res.json(); } catch { /* 忽略 */ }
    throw err;
  }
  return res.json();
}

// 以下薄封装刻意用 function 声明而非 const 箭头（见文件头的全局形态约定）：
// 插件以裸名或 window.postJson 取用，收敛内部实现不该顺手收窄这层对外契约。
function getJson(url) {
  return reqJson(url);
}

// body 为 undefined 时不带请求体（部分接口是纯触发式 POST）
function postJson(url, body) {
  return reqJson(url, { method: "POST", body });
}

function putJson(url, body) {
  return reqJson(url, { method: "PUT", body });
}

function deleteJson(url) {
  return reqJson(url, { method: "DELETE" });
}

// 写操作失败的统一出口：保留调用点原文案与 error 级别（errorDuration 供长文案
// 调用点沿用原时长）。
function showWriteError(err, fallbackMsg, errorDuration = 4000) {
  showToast(fallbackMsg, { type: "error", duration: errorDuration });
}

// 卡片标记（备忘录 1 / 忽略 -1 / 未处理 0）的唯一写入口：4 处调用点
// （单卡 verifyItem、撤销 undoVerify、批量撤销 restoreBatch、时间线
// timelineVerify）曾各自手抄同一 POST，其中 3 处漏了 id 的 encodeURIComponent。
function postVerify(id, value) {
  return postJson("/api/items/" + encodeURIComponent(id) + "/verify", { verified: value });
}

// 执行设置变更操作列表（保存时或同步完成后共用）；失败抛错由调用方处理
async function runSettingsOps(ops) {
  for (const op of ops) {
    switch (op.type) {
      case "delete":
        await postJson(`/api/categories/${encodeURIComponent(op.id)}/delete`, { purgeItems: op.purgeItems });
        if (currentCategory === op.name) currentCategory = "全部";
        break;
      case "create":
        await postJson("/api/categories", { name: op.name, prompt: op.prompt, color: op.color, enabled: op.enabled });
        break;
      case "update":
        await postJson(`/api/categories/${encodeURIComponent(op.id)}/update`, { name: op.name, prompt: op.prompt, color: op.color });
        // 当前选中的就是被改名的类别 → 跟随新名，避免死选中
        if (currentCategory === op.origName) currentCategory = op.name;
        break;
      case "toggle":
        await postJson(`/api/categories/${encodeURIComponent(op.id)}/toggle`);
        break;
      case "sessionToggle":
        await postJson(`/api/sessions/${encodeURIComponent(op.source)}/${encodeURIComponent(op.sessionId)}/toggle`);
        break;
    }
  }
}

// ── Settings ──
// 类别启用/停用已由后端持久化（categories.enabled），localStorage 只存刷新间隔
function loadSettings() {
  // 存值可能是任意 JSON（含 null/数组/标量），故 || {} 兜住非对象后再取字段；
  // 键名统一为点分风格，旧连字符键一次性搬迁
  const saved = (lsGetJson("briefdesk.settings", null)
    ?? lsGetJson("briefdesk-settings", {})) || {};
  refreshIntervalSec = Math.max(30, parseInt(saved.refreshInterval, 10) || 300);
  $refreshInterval.value = refreshIntervalSec;
  notifyMode = lsGet("briefdesk.notifyMode", "off");
  if ($notifyMode) $notifyMode.value = notifyMode;
  hideExpired = lsGet("briefdesk.hideExpired") === "1";
  if ($hideExpiredToggle) {
    $hideExpiredToggle.classList.toggle("active", hideExpired);
    $hideExpiredToggle.setAttribute("aria-pressed", String(hideExpired));
  }
}

function saveSettings() {
  refreshIntervalSec = Math.max(30, parseInt($refreshInterval.value) || 300);
  $refreshInterval.value = refreshIntervalSec;
  lsSetJson("briefdesk.settings", { refreshInterval: refreshIntervalSec });
}

// 统一保存：一次点击提交全部未保存草稿——暂存（env/PLUGINS）、类别/会话
// ops（含同步中延迟）、刷新间隔（localStorage 立即生效）。原「按面板分流」
// 的两个保存路径就此合并：按钮计数（_pendingChangeCount）、关闭确认
// （_hasPendingChanges）、实际提交内容三者同源，任一面板点击行为一致。
async function saveAllSettings() {
  if (saveBusy) return;
  saveBusy = true;
  $settingsSave.disabled = true;
  // 暂存段的结果必须在 try 外声明：catch 需要知道它是否已提交。
  // 暂存失败时保留接口返回的配置校验、依赖或互斥错误。
  let staged = "skipped";
  try {
    // 刷新间隔与同步数据无关，立即生效（先记是否变更，saveSettings 会更新基准）
    const intervalChanged =
      Math.max(30, parseInt($refreshInterval.value) || 300) !== refreshIntervalSec;
    saveSettings();

    // 1) 暂存（env/PLUGINS）：409（依赖/互斥）或警示确认取消 → 中止整个保存
    staged = await stagePendingEnvChanges();
    if (staged === "aborted") return;

    // 2) 类别/会话 ops：保存时快照，弹窗重开/草稿重载不影响挂起
    const ops = collectAllOps();
    if (!ops) {
      // 名称冲突中止：暂存段若已提交仍需明示并刷新面板，避免用户不知道
      // 配置已暂存（数据已在服务端，只是缺反馈）
      if (staged === "committed") {
        // 整批保存的受众是混合时点的批量（含 benchmark 的 next_run/next_cleanup 项），
        // 统一写「重启生效」会把运行参数误标成要重启——措辞中性化，行内徽章已按
        // 各项 applyWhen 精确标注时点。
        showToast("已暂存，按各配置项时点生效", { type: "success", duration: 4000 });
        await loadEnvConfig();
      }
      return; // 名称冲突已弹窗说明，中止本次保存
    }
    let opsApplied = false;
    let opsDeferred = false;
    if (ops.length) {
      // 实时查询同步状态（isSyncing 是缓存值，另一标签页/启动首轮可能已开始同步）
      let syncingNow = isSyncing;
      const liveStatus = await getJson("/api/status").catch(() => null); // 失败回退缓存值
      if (liveStatus) syncingNow = !!liveStatus.syncing;
      if (syncingNow) {
        pendingChanges = ops; // 覆盖旧挂起项，最新意图为准
        opsDeferred = true;
        showToast("当前正在同步，更改将在同步完成后自动应用", { type: "info", duration: 6000 });
      } else {
        pendingChanges = null; // 直接应用时丢弃历史挂起项（最新保存为准），
                               // 否则 fetchData 会在其后再应用一遍旧操作
        await runSettingsOps(ops);
        opsApplied = true;
      }
    }

    // 3) 收尾：双改共存 → 关闭双 toast；仅暂存 → 保持打开继续调配置；
    //    仅 ops/仅刷新间隔 → 关闭；皆无更改 → 静默关闭（「保存」即完成键）
    if (staged === "committed" && (opsApplied || opsDeferred)) {
      closeSettingsModal({ force: true });
      showToast("设置已保存", { type: "success", duration: 2500 });
      showToast("启动配置已暂存，按各配置项时点生效", { type: "success", duration: 4000 });
      startRefreshTimer();
      fetchData();
    } else if (staged === "committed") {
      showToast("已暂存，按各配置项时点生效", { type: "success", duration: 4000 });
      await loadEnvConfig(); // 刷新面板显示已暂存徽标（并复位开关草稿）
    } else if (opsApplied || opsDeferred || intervalChanged) {
      closeSettingsModal({ force: true });
      showToast("设置已保存", { type: "success", duration: 2500 });
      startRefreshTimer();
      fetchData();
    } else {
      closeSettingsModal({ force: true });
    }
  } catch (err) {
    console.error("Save settings error:", err);
    showWriteError(err, "保存失败，部分更改可能未生效，请重试", 6000);
    // 已应用的前缀操作（如删除）不可回滚：重载草稿对齐服务端真相，
    // 避免基于过期草稿重复操作（对已删类别再删 → 404）；暂存若已提交
    // 也一并刷新面板显示
    await loadCategories();
    await loadSessions();
    await loadEnvConfig();
  } finally {
    saveBusy = false;
    $settingsSave.disabled = false;
  }
}

// ── 启动配置（.env 暂存）──
// 数据来自 GET /api/settings/env；暂存写入用户配置目录的 settings.env
// （重启应用才生效，统一保存流程的第一段见 stagePendingEnvChanges），
// 密钥走系统钥匙串（POST/DELETE /api/settings/secrets），服务端不回传明文。
let envData = null;
// 用户显式编辑过的启动配置键：数值控件显示的是「当前生效值」，用户把角色并发
// 明确改成与展示相同的数字（如显示缺省 1、输入 1）时，仅靠新旧值比较会被当成
// 「未修改」丢弃，生成通道就永远不会被「仅并发」激活。保存后/重绘时清空。
const _envExplicitEdits = new Set();

function _markEnvExplicitEdit(e) {
  const target = e && e.target;
  if (!target || typeof target.matches !== "function") return;
  if (!target.matches("[data-env-key]")) return;
  const key = target.dataset && target.dataset.envKey;
  if (key) _envExplicitEdits.add(key);
}

async function loadEnvConfig() {
  envData = await getJson("/api/settings/env").catch(() => null);
  _pluginSets(); // 插件开关草稿以本次加载的服务端期望值为基准（重载即重置草稿）
  renderEnvConfig();
  renderPluginToggles();
}

// 来源层名 → 界面措辞（与后端 settings_env.SOURCE_* 一一对应）
function _envSourceLabel(source) {
  const labels = { env: "环境变量", dotenv: "项目 .env", override: "暂存文件", default: "默认值", run: "本次基准运行采用" };
  return labels[source] || String(source || "");
}

// 采用时点 → 界面措辞（与后端 schema 的 applyWhen 一一对应；缺省 restart 兼容
// 未带该字段的旧响应）。基准参数是「下次运行采用」、keep_runs 是「下次清理采用」，
// 写死「重启生效」会把暂存的运行参数误标成要重启。
function _applyWhenLabel(item) {
  const labels = { restart: "重启生效", next_run: "下次基准运行采用", next_cleanup: "下次运行目录清理时采用" };
  return labels[item && item.applyWhen] || "重启生效";
}

// 草稿生效行的前缀（_envEffectiveHtml 用）：restart 的既有契约措辞是
// 「下次启动生效」（该行展示的 expected_* 本就是「下次启动」值），与徽章/
// toast 的短文案「重启生效」不同形——两处混用一个映射会改掉既有契约措辞。
function _applyWhenEffectivePrefix(item) {
  if (!item || !item.applyWhen || item.applyWhen === "restart") return "下次启动生效";
  return _applyWhenLabel(item);
}

function _envValueText(value) {
  if (value === null || value === undefined) return "—";
  if (Array.isArray(value)) return value.length ? value.join("、") : "（空）";
  if (typeof value === "boolean") return value ? "开" : "关";
  return String(value);
}

function _envBadges(item, { skipPluginBadge = false } = {}) {
  const badges = [];
  if (item.staged !== null && item.staged !== undefined) {
    badges.push('<span class="env-badge env-badge-staged">已暂存 · ' + esc(_applyWhenLabel(item)) + "</span>");
  }
  // 被更高优先层（环境变量 / 项目 .env）压住：按来源措辞提示，取代旧的「环境变量
  // 优先」——两者是同一套覆盖规则，插件面板顶部警示也用这套措辞。
  if (item.overridden) {
    badges.push('<span class="env-badge env-badge-env">已被「' + esc(_envSourceLabel(item.override_source)) + "」覆盖</span>");
  }
  // 未装配 / 装配失败 / 无运行实例：显式「无运行值」，不拿下次启动值冒充运行值
  if (item.running === false) {
    badges.push('<span class="env-badge">无运行值</span>');
  }
  // 组级「未启用」已在分组标题上展示时，行内不再重复
  if (!skipPluginBadge && item.plugin && item.pluginStatus && item.pluginStatus !== "loaded") {
    badges.push('<span class="env-badge">插件' + esc(item.pluginStatus === "disabled" ? "未启用" : "不可用") + '</span>');
  }
  return badges.join("");
}

// 覆盖态 + 下次启动值：只在有草稿或确实被覆盖时出现，避免每行都堆提示
function _envEffectiveHtml(item) {
  const parts = [];
  if (item.overridden) {
    // 被覆盖：只报「谁在生效」，草稿本身已在输入框里，再报一遍会重复
    parts.push("实际生效：" + esc(_envValueText(item.override_value))
      + "（来源：" + esc(_envSourceLabel(item.override_source)) + "）");
  } else if (item.staged !== null && item.staged !== undefined) {
    if (item.expectedAvailable === false) {
      parts.push("下次启动值不可用：" + esc(item.expectedError || "配置解析失败"));
    } else if (item.expected_value !== undefined) {
      // benchmark 的 expected_* 语义是「下次运行/下次清理采用」（后端按模型时点
      // 解析），前缀按时点措辞，统一写「下次启动」会与实际采用时点矛盾。
      parts.push(esc(_applyWhenEffectivePrefix(item)) + "：" + esc(_envValueText(item.expected_value))
        + "（来源：" + esc(_envSourceLabel(item.expected_source)) + "）");
    }
  }
  return parts.length ? '<p class="text-muted settings-hint env-effective">' + parts.join("；") + "</p>" : "";
}

function _envControl(item) {
  const key = item.key;
  const keyAttr = escAttr(key);
  const cur = _envInputValue(item);
  const displayValue = cur === null || cur === undefined ? "" : cur;
  if (item.type === "boolean") {
    // 开关形态：checkbox appearance:none 自绘轨道（CSS），原生勾选状态不丢
    return '<label class="env-switch"><input type="checkbox" data-env-key="' + keyAttr + '"'
      + (cur ? " checked" : "") + '><span class="env-switch-text">启用</span></label>';
  }
  if (item.type === "select") {
    const options = Array.isArray(item.options) ? item.options.slice() : [];
    // 当前值不在选项内（手改 .env 写了小写 log_level 等）时补一条同值 option：
    // 否则浏览器回落到第一项，而收集侧比对的是 el.value——保存会把「显示的那
    // 一项」当成用户改动写回，静默改写配置。
    const shown = String(displayValue);
    if (shown !== "" && !options.includes(shown)) options.unshift(shown);
    // 空选项的展示文案：角色枚举与隐私开关的「空」各有准确含义（继承主通道 /
    // 自动），留白会让下拉里出现一行看不见的选项。缺省仍给出通用说明。
    const emptyLabel = item.emptyOptionLabel || "（继承/自动）";
    return '<select class="settings-select" data-env-key="' + keyAttr + '">'
      + options.map(o => '<option value="' + escAttr(o) + '"'
        + (String(displayValue) === o ? " selected" : "") + ">" + esc(o === "" ? emptyLabel : o) + "</option>").join("")
      + "</select>";
  }
  if (item.type === "multi") {
    // 选项 = 已发现插件 ∪ 当前值（保证既有值不回丢）；无通配语义
    const current = Array.isArray(cur) ? cur : [];
    const opts = current.slice();
    for (const name of (envData.pluginOptions || [])) {
      if (!opts.includes(name)) opts.push(name);
    }
    return '<div class="env-multi" data-env-key="' + keyAttr + '">'
      + opts.map(o => '<label class="env-chip' + (current.includes(o) ? " checked" : "") + '">'
        + '<input type="checkbox" value="' + escAttr(o) + '"'
        + (current.includes(o) ? " checked" : "") + "><span>" + esc(o) + "</span></label>").join("")
      + "</div>";
  }
  if (item.type === "number") {
    return '<input type="number" class="env-input" data-env-key="' + keyAttr + '"'
      + (item.min !== undefined ? ' min="' + item.min + '"' : "")
      + (item.max !== undefined ? ' max="' + item.max + '"' : "")
      + (item.step !== undefined ? ' step="' + item.step + '"' : "")
      + (item.allowEmptyInherit ? ' placeholder="留空 = 继承"' : "")
      + ' value="' + escAttr(String(displayValue)) + '">';
  }
  return '<input type="text" class="env-input" data-env-key="' + keyAttr + '" value="' + escAttr(String(displayValue)) + '">';
}

function _envInputValue(item) {
  if (item.staged === null || item.staged === undefined) return item.current;
  if (item.type === "boolean") return item.staged === true || item.staged === "true";
  if (item.type === "multi") return Array.isArray(item.staged) ? item.staged : item.current;
  return item.staged;
}

function _groupByPlugin(entries) {
  const groups = [];
  const groupMap = new Map();
  for (const entry of entries) {
    const group = entry.plugin || "core";
    if (!groupMap.has(group)) {
      const item = { name: group, items: [] };
      groupMap.set(group, item);
      groups.push(item);
    }
    groupMap.get(group).items.push(entry);
  }
  return groups;
}

function _envGroupHead(name, count, { disabled = false } = {}) {
  const label = name === "core" ? "核心配置" : "插件：" + esc(name);
  const disabledBadge = disabled ? '<span class="env-badge">未启用</span>' : "";
  return '<span class="env-group-title">' + label + "</span>" + disabledBadge
    + '<span class="env-group-count">' + count + " 项</span>";
}

function _envRowHtml(item, groupDisabled) {
  const restore = item.staged !== null && item.staged !== undefined
    ? '<button type="button" class="env-restore" data-env-restore="' + escAttr(item.key) + '">恢复默认</button>'
    : "";
  // label 的 title 放原始 ENV KEY，方便对照 .env 文件而不占版面
  return '<div class="env-row" data-env-key="' + escAttr(item.key) + '">'
    + '<div class="env-row-head"><label class="env-label" title="' + escAttr(item.key) + '">' + esc(item.label) + "</label>"
    + _envBadges(item, { skipPluginBadge: groupDisabled }) + restore + "</div>"
    + _envControl(item)
    + _envEffectiveHtml(item)
    + (item.hint ? '<p class="text-muted settings-hint">' + esc(item.hint) + "</p>" : "")
    + "</div>";
}

function _envItemsHtml() {
  // PLUGINS（hidden）由「插件」面板逐插件开关编辑，不在本面板渲染
  return _groupByPlugin(envData.items.filter(i => !i.hidden)).map(group => {
    const disabled = _envGroupDisabled(group);
    return '<details class="env-group"' + (disabled ? "" : " open")
      + ' data-env-default-open="' + (disabled ? "0" : "1") + '">'
      // summary 必须挂 env-group-head：挂上后 display:flex 会同时干掉 UA 默认的
      // list-item 三角标记（漏挂时标记回退到文字左侧、叠在卡片边界上）
      + '<summary class="env-group-head">' + _envGroupHead(group.name, group.items.length, { disabled }) + "</summary>"
      + '<div class="env-group-body">'
      + group.items.map(item => _envRowHtml(item, disabled)).join("")
      + "</div></details>";
  }).join("");
}

// 整组未加载/未启用 → 默认折叠（仍可展开预配置），头部徽章示意，行内不再
// 重复「未启用」徽章；正文不做容器级 opacity 调光（对比度守卫测试禁止）。
// _envItemsHtml 与行级贴片（_patchEnvItem）共用同一判定，避免两处漂移
function _envGroupDisabled(group) {
  return group.name !== "core"
    && group.items.every(i => i.pluginStatus && i.pluginStatus !== "loaded");
}

function _envSecretRowHtml(s) {
  const keyringConfigured = s.keyringConfigured !== undefined
    ? !!s.keyringConfigured
    : !!s.configured;
  const state = keyringConfigured
    ? '<span class="env-badge env-badge-ok">已配置（钥匙串）</span>'
    : s.configured
      ? '<span class="env-badge">已配置（环境变量/.env）</span>'
      : '<span class="env-badge">未配置</span>';
  // 已配置时输入框藏起但不销毁：「替换」展开它，免去「先清除再输入」的断层；
  // 「取消」仅在钥匙串托管行出现——只有这行存在可还原的「替换」态，未配置行
  // 的输入框是常驻配置入口，收起就再无门路
  const input = '<div class="env-secret-input' + (keyringConfigured ? " hidden" : "") + '">'
    + '<input type="password" class="env-input" data-sec-input="' + escAttr(s.name) + '" placeholder="输入 ' + esc(s.label) + '" autocomplete="off">'
    + '<button type="button" class="settings-outline-btn" data-sec-set="' + escAttr(s.name) + '">保存</button>'
    + (keyringConfigured
      ? '<button type="button" class="settings-outline-btn" data-sec-cancel="' + escAttr(s.name) + '">取消</button>'
      : "")
    + "</div>";
  // 「替换/清除」与输入框行内的「保存/取消」同款轮廓按钮（settings-outline-btn），
  // 右置与防平分推力的对齐规则见 style.css 行头小节
  const managed = keyringConfigured
    ? '<button type="button" class="settings-outline-btn" data-sec-replace="' + escAttr(s.name) + '">替换</button>'
      + '<button type="button" class="settings-outline-btn" data-sec-clear="' + escAttr(s.name) + '">清除</button>'
    : "";
  return '<div class="env-row" data-sec-name="' + escAttr(s.name) + '"><div class="env-row-head">'
    + '<label class="env-label">' + esc(s.label) + "</label>" + state + managed + "</div>"
    + input + "</div>";
}

function _envSecretsHtml() {
  return _groupByPlugin(envData.secrets || []).map(group => {
    // 密钥组无需折叠（每组仅 1-3 项），但同样包卡片并参与搜索过滤的整组显隐
    return '<div class="env-group">'
      + '<div class="env-group-head">' + _envGroupHead(group.name, group.items.length) + "</div>"
      + '<div class="env-group-body">'
      + group.items.map(_envSecretRowHtml).join("")
      + "</div></div>";
  }).join("") || '<p class="text-muted">无</p>';
}

// ── 行级贴片：行内动作（恢复默认/密钥写清）后只更新受影响的行 ──
// 写端点响应携带该键的最新状态（staged/source 或密钥两布尔），前端就地
// 替换对应行的 outerHTML——不再整面 loadEnvConfig()：整面重载会丢其它行
// 的未暂存编辑、「插件」面板的开关草稿，还会丢搜索过滤态。极端情况
// （贴片漏更）由下次打开弹窗的 loadEnvConfig() 全量重同步兜底。
function _patchEnvItem(key, fresh) {
  if (!envData || !fresh) return;
  const item = envData.items.find(i => i.key === key);
  if (!item) return;
  _envExplicitEdits.delete(key); // 该行已重绘，旧编辑意图不再适用
  Object.assign(item, fresh); // staged / source
  const group = _groupByPlugin(envData.items.filter(i => !i.hidden))
    .find(g => g.items.some(i => i.key === key));
  const $row = document.querySelector('#env-items .env-row[data-env-key="' + CSS.escape(key) + '"]');
  if ($row && group) $row.outerHTML = _envRowHtml(item, _envGroupDisabled(group));
  _applyEnvFilter();
  _updateSaveButton();
}

function _patchSecretRow(name, fresh) {
  if (!envData || !fresh) return;
  const secret = (envData.secrets || []).find(s => s.name === name);
  if (!secret) return;
  Object.assign(secret, fresh); // configured / keyringConfigured
  const $row = document.querySelector('#env-secrets .env-row[data-sec-name="' + CSS.escape(name) + '"]');
  if ($row) $row.outerHTML = _envSecretRowHtml(secret);
  _applyEnvFilter();
}

// 角色通道启动快照：生效模型/脱敏端点/JSON/推理强度/预算与继承状态。
// 数据来自 GET /api/settings/env 的 aiChannels（服务端核心侧纯数据解析），
// 只展示、不参与暂存提交；Key 永不下发，判定用 has_api_key 布尔也不渲染。
const _CHANNEL_LABELS = { judge: "判官通道", gen: "生成通道" };

function _channelBudgetText(channel) {
  if (channel.concurrency_state === "inherit") return "继承主并发";
  if (channel.max_concurrency === null || channel.max_concurrency === undefined || channel.max_concurrency === 0) {
    return "仅受全局并发限制";
  }
  return String(channel.max_concurrency);
}

function _envAiChannelsHtml() {
  const channels = (envData && envData.aiChannels) || {};
  const rows = Object.keys(channels).map(role => {
    const channel = channels[role] || {};
    const badge = channel.active
      ? '<span class="env-badge env-badge-ok">生效</span>'
      : '<span class="env-badge">未激活 · 回退主通道</span>';
    const parts = [];
    if (channel.active) {
      parts.push("模型：" + _envValueText(channel.model)
        + (channel.model_inherited ? "（继承主）" : ""));
      parts.push("端点：" + (channel.api_endpoint || "—")
        + (channel.api_base_inherited ? "（继承主）" : ""));
      parts.push("JSON：" + _envValueText(channel.json_mode));
      parts.push("推理：" + _envValueText(channel.reasoning_effort));
      parts.push("并发：" + _channelBudgetText(channel));
    }
    return '<div class="env-ai-channel">'
      + '<span class="env-group-title">' + esc(_CHANNEL_LABELS[role] || role) + "</span>" + badge
      + '<p class="text-muted settings-hint">'
      + esc(parts.length ? parts.join("；") : "未配置独立通道参数") + "</p></div>";
  }).join("");
  return rows ? '<div class="env-ai-channels">' + rows + "</div>" : "";
}

function renderEnvConfig() {
  const $path = document.getElementById("env-file-path");
  const $items = document.getElementById("env-items");
  const $secrets = document.getElementById("env-secrets");
  const $channels = document.getElementById("env-ai-channels");
  if (!envData) {
    if ($items) $items.innerHTML = '<p class="text-muted">加载失败，请刷新页面重试</p>';
    // 全局「保存」无需禁用：暂存段对 envData 为空按 skipped 处理，不影响类别/会话保存
    return;
  }
  if ($path) $path.textContent = "暂存文件：" + envData.filePath;
  // 整面重绘即回到服务端权威状态：旧的显式编辑意图一并清掉（打开面板直接保存
  // 不得把未修改的展示值写进暂存）。
  _envExplicitEdits.clear();
  if ($channels) $channels.innerHTML = _envAiChannelsHtml();
  if ($items) $items.innerHTML = _envItemsHtml();
  if ($secrets) $secrets.innerHTML = _envSecretsHtml();
  _updateSaveButton();
}

// 搜索过滤：行级显隐 + 组级整组显隐；details 组在过滤时自动展开命中组，
// 清空搜索后恢复渲染时的默认展开态
function _applyEnvFilter() {
  const $filter = document.getElementById("env-filter");
  const q = (($filter && $filter.value) || "").trim().toLowerCase();
  for (const root of [document.getElementById("env-items"), document.getElementById("env-secrets")]) {
    if (!root) continue;
    for (const group of root.querySelectorAll(".env-group")) {
      let visible = 0;
      for (const row of group.querySelectorAll(".env-row")) {
        const hit = q === "" || row.textContent.toLowerCase().includes(q);
        row.classList.toggle("hidden", !hit);
        if (hit) visible++;
      }
      group.classList.toggle("hidden", visible === 0);
      if (group instanceof HTMLDetailsElement) {
        group.open = q === "" ? group.dataset.envDefaultOpen === "1" : visible > 0;
      }
    }
  }
}

// 底部全局「保存」按钮的差异数联动：全面板显示合并未保存差异数
// （保存（N 项））——统一保存语义下一次点击提交全部草稿，计数与实际
// 提交项一致；无差异时还原为纯「保存」
function _updateSaveButton() {
  const $save = document.getElementById("settings-save");
  if (!$save) return;
  const n = _pendingChangeCount();
  $save.textContent = n > 0 ? "保存（" + n + " 项）" : "保存";
}

function _collectEnvChanges() {
  const changes = {};
  const $items = document.getElementById("env-items");
  for (const item of envData.items) {
    const key = item.key;
    const row = [...$items.querySelectorAll(".env-row")]
      .find(el => el.dataset.envKey === key);
    if (!row) continue;
    let newVal;
    let oldVal;
    if (item.type === "boolean") {
      const el = row.querySelector('input[type="checkbox"]');
      if (!el) continue;
      newVal = el.checked;
      oldVal = !!_envInputValue(item);
      // 与 text/multi 分支对齐：未变化的布尔项不算差异。
      // 此前缺失该检查——每次「暂存更改」都会把所有布尔项重写进暂存文件，
      // 且「没有需要暂存的更改」永远不会触发；差异计数也会常驻虚高。
      if (newVal === oldVal) continue;
    } else if (item.type === "multi") {
      newVal = [...row.querySelectorAll("input:checked")].map(c => c.value);
      const current = _envInputValue(item);
      oldVal = Array.isArray(current) ? current.slice().sort() : [];
      newVal = newVal.slice().sort();
      if (JSON.stringify(newVal) === JSON.stringify(oldVal)) continue;
      changes[key] = JSON.stringify(newVal);
      continue;
    } else {
      const el = row.querySelector("[data-env-key]");
      if (!el) continue;
      newVal = el.value;
      // 与 _envControl 同一套归一：未装配插件的条目不下发 current（running:false），
      // 输入框渲染成空串，而 String(undefined) 是 "undefined"——不归一就会把
      // 「没动过」判成改动：数字项提交空串被服务端按「须为数字（留空不等于恢复默认）」422 拦下，
      // 整次保存失败（界面只显示笼统的「暂存失败，请检查输入后重试」）。
      const raw = _envInputValue(item);
      oldVal = raw === null || raw === undefined ? "" : String(raw);
      if (item.type === "number") {
        // badInput：<input type=number> 对非法输入返回空串。它是「输入到一半」，
        // 不是「空 = 继承」，本轮不采集——否则会把用户输入的残值静默清成继承。
        if (el.validity && el.validity.badInput) continue;
        if (newVal.trim() === "") {
          // 只有角色并发这类 allowEmptyInherit 字段允许真空值提交（显式继承主
          // 预算）；其它数字仍按旧规则跳过，清掉已有草稿请用行内「恢复默认」。
          if (!item.allowEmptyInherit) continue;
          if (newVal !== oldVal) changes[key] = "";
          continue;
        }
      }
      // 显式输入与展示值相同也要提交：角色并发框展示的是当前生效值（生成通道
      // 未激活时显示缺省 1），用户明确输入 1 是想「固定/激活该通道的并发」；
      // 只按新旧值比较会把它当未修改丢弃，通道永远无法被「仅并发」激活。
      if (item.allowEmptyInherit && newVal === oldVal && _envExplicitEdits.has(key)) {
        changes[key] = String(newVal);
        continue;
      }
      if (newVal === oldVal) continue;
    }
    if (item.type === "boolean") changes[key] = newVal ? "true" : "false";
    else changes[key] = String(newVal);
  }
  return changes;
}

// 暂存 env/PLUGINS 未暂存差异（统一保存流程的第一段）。
// 返回 "committed"（已提交）/"skipped"（无差异）/"aborted"（警示确认取消
// 或写入失败——调用方应中止整个保存流程，弹窗保留、草稿不动）
async function stagePendingEnvChanges() {
  if (!envData) return "skipped";
  // 启动配置项差异 + 插件开关草稿（PLUGINS）一并提交
  const changes = { ..._collectEnvChanges(), ..._pluginChanges() };
  if (!Object.keys(changes).length) return "skipped";
  const warnItem = envData.items.find(i => i.warn && changes[i.key] !== undefined);
  if (warnItem && !confirm(warnItem.label + "：" + warnItem.warn + "。确定暂存？")) return "aborted";
  try {
    await putJson("/api/settings/env", { items: changes });
    return "committed";
  } catch (err) {
    console.error("Save env config error:", err);
    // 409（PLUGINS 依赖/互斥复检失败）服务端返回 {detail:{issues}}，逐条明示
    const issues = err && err.payload && err.payload.detail && err.payload.detail.issues;
    if (Array.isArray(issues) && issues.length) {
      showToast("无法暂存：" + issues.map(i => i.plugin + "：" + i.detail).join("；"),
        { type: "error", duration: 8000 });
    } else {
      showToast("暂存失败，请检查输入后重试", { type: "error", duration: 6000 });
    }
    return "aborted";
  }
}

async function restoreEnvKey(key) {
  try {
    const res = await putJson("/api/settings/env", { items: { [key]: null } });
    _patchEnvItem(key, res.items && res.items[key]);
    showToast(key + " 已恢复默认（" + _applyWhenLabel(res.items && res.items[key]) + "）", { type: "success", duration: 3000 });
  } catch {
    showToast("操作失败，请重试", { type: "error", duration: 4000 });
  }
}

async function setEnvSecret(name) {
  const input = document.querySelector('[data-sec-input="' + CSS.escape(name) + '"]');
  const value = input ? input.value.trim() : "";
  if (!value) {
    showToast("请输入密钥值", { type: "error", duration: 3000 });
    return;
  }
  try {
    const res = await postJson("/api/settings/secrets", { name, value });
    _patchSecretRow(name, res);
    showToast(name + " 已写入钥匙串（重启生效）", { type: "success", duration: 4000 });
  } catch (err) {
    console.error("Set secret error:", err);
    showToast("密钥写入失败", { type: "error", duration: 5000 });
  }
}

async function clearEnvSecret(name) {
  try {
    const res = await deleteJson("/api/settings/secrets/" + encodeURIComponent(name));
    _patchSecretRow(name, res);
    showToast(name + " 已从钥匙串清除", { type: "success", duration: 3000 });
  } catch {
    showToast("清除失败，请重试", { type: "error", duration: 4000 });
  }
}

// ── Toast ──
function showToast(message, { type = "info", duration = 3500, actionLabel = "", actionFn = null } = {}) {
  const el = document.createElement("div");
  el.className = "toast " + type;
  // 容器是 aria-live="polite"，读屏会等当前朗读结束才播报。
  // 错误提示需要打断（操作已失败，继续听完无意义），因此错误 toast
  // 自带 role="alert"（等效 assertive），其余保持 polite 不打扰。
  if (type === "error") el.setAttribute("role", "alert");
  const msg = document.createElement("span");
  msg.className = "toast-msg";
  msg.textContent = message;
  el.appendChild(msg);
  if (actionLabel && actionFn) {
    const btn = document.createElement("button");
    btn.className = "toast-action";
    btn.type = "button";
    btn.textContent = actionLabel;
    btn.addEventListener("click", () => { dismissToast(el); actionFn(); });
    el.appendChild(btn);
  }
  const close = document.createElement("button");
  close.className = "toast-close";
  close.type = "button";
  close.setAttribute("aria-label", "关闭");
  close.title = "关闭";
  // 图标形态与全站一致；MutationObserver 会把它内联成跟随主题色的 SVG
  close.innerHTML = '<img src="/icons/x.svg" class="icon-sm" alt="">';
  close.addEventListener("click", () => dismissToast(el));
  el.appendChild(close);
  $toastContainer.appendChild(el);
  while ($toastContainer.children.length > 5) dismissToast($toastContainer.firstElementChild, true);
  el._timer = setTimeout(() => dismissToast(el), duration);
  return el;
}

function dismissToast(el, immediate = false) {
  if (!el || !el.isConnected) return;
  clearTimeout(el._timer);
  if (immediate) { el.remove(); return; }
  el.classList.add("toast-out");
  setTimeout(() => el.remove(), 260);
}

// ── 撤销（忽略/备忘录）──
function showUndoToast(id, prevValue, label) {
  const undo = { id, prevValue };
  lastUndo = undo;
  showToast("已" + label, {
    type: "info",
    duration: 6000,
    actionLabel: "撤销",
    actionFn: () => {
      if (lastUndo !== undo) return; // 已有更新的操作，本次撤销失效
      lastUndo = null;
      undoVerify(undo);
    },
  });
}

async function undoVerify(u) {
  try {
    await postVerify(u.id, u.prevValue);
    showToast("已撤销", { type: "success", duration: 2000 });
    fetchData();
  } catch (err) {
    console.error("Undo verify error:", err);
    showWriteError(err, "撤销失败，请重试");
  }
}

// ── 插件视图钩子：核心视图路由的可扩展点 ──
// 插件（如 calendar）注册视图后，核心的 hash 路由 / fetchData / Esc / 侧边栏
// 数据联动自动委派；视图前端（DOM/样式/交互）全部由插件包提供（ui/ui.js）。
// 视图对象约定：
//   { name, matches(v), hash(v), isActive(), refresh(), onEsc(), buildHash(), sidebarReady() }
// - matches(v)：v 是否属于本视图（parseHash 产出的视图字面量 { view: "..." }）
// - hash(v)：hash 变化委派——匹配本视图时进入，否则退出（v 可能为 null）
// - isActive()：当前是否处于该视图（fetchData 据此委派 refresh）
// - onEsc()：Esc 优先于设置弹窗消费；返回 true 表示已处理
// - buildHash()：返回本视图的 hash（如 "#calendar"）或 null
// - sidebarReady()：侧边栏/颜色数据就绪（fetchSidebarData 末尾）通知
const pluginViews = [];
function registerPluginView(view) { pluginViews.push(view); }
function exitPluginViews() { pluginViews.forEach(v => v.hash && v.hash(null)); }
function notifyPluginViews(method, arg) {
  pluginViews.forEach(v => { const f = v[method]; if (f) f(arg); });
}
function consumePluginEsc() {
  for (const v of pluginViews) if (v.onEsc && v.onEsc()) return true;
  return false;
}
function consumePluginRefresh() {
  for (const v of pluginViews) {
    if (v.isActive && v.isActive()) {
      if (v.refresh) v.refresh();
      return true;
    }
  }
  return false;
}

// ── 插件行内扩展：卡片行动作区按钮由插件注册 ──
// 插件（如 reminders）注册后，renderItemRow / renderCard 会在动作区末尾渲染
// 其按钮（renderButton）与行末菜单（renderMenu），handleRowAction 先委派插件
// 处理（handle 返回 true = 已消费），文档级点击关闭行内菜单时一并通知
// （closeMenus），核心 verifyItem 成功后通知 onVerify。
// 扩展对象约定：
//   { name, renderButton(item), renderMenu(item), handle(e, ctx), closeMenus(e), onVerify(id, value, opts) }
const itemRowExtensions = [];
function registerItemRowExtension(ext) { itemRowExtensions.push(ext); }
function renderItemRowButtons(item) {
  return itemRowExtensions.map(ext => (ext.renderButton ? ext.renderButton(item) : "")).join("");
}
function renderItemRowMenus(item) {
  return itemRowExtensions.map(ext => (ext.renderMenu ? ext.renderMenu(item) : "")).join("");
}
function consumeItemRowExtension(e, ctx) {
  for (const ext of itemRowExtensions) {
    if (ext.handle && ext.handle(e, ctx)) return true;
  }
  return false;
}
function closeItemRowMenus(e) {
  itemRowExtensions.forEach(ext => ext.closeMenus && ext.closeMenus(e));
}
function notifyItemRowVerify(id, value, opts) {
  itemRowExtensions.forEach(ext => ext.onVerify && ext.onVerify(id, value, opts));
}

// ── Hash 路由（视图可分享 / 刷新保留）──
function parseHash() {
  let h = "";
  try {
    h = decodeURIComponent((location.hash || "").replace(/^#/, "")).trim();
  } catch { return null; }
  if (!h) return null;
  if (h === "memo") return { category: "全部", verified: "memo", q: "" };
  if (h === "ignored") return { category: "全部", verified: "ignored", q: "" };
  if (h === "calendar") return { view: "calendar" }; // 插件视图字面量（兼容预装配期解析）
  // 通用插件视图：任何已注册插件的 matches 命中即视为该插件视图字面量
  // （calendar/rag/… 均走此路径，避免核心为每个插件硬编码 hash）
  for (const _pv of pluginViews) {
    if (_pv.matches && _pv.matches({ view: h })) return { view: h };
  }
  if (h.startsWith("subject=")) return { subject: h.slice(8) };
  if (h.startsWith("cat=")) return { category: h.slice(4), verified: "unverified", q: "" };
  if (h.startsWith("q=")) return { category: "全部", verified: "unverified", q: h.slice(2) };
  return null;
}

function buildHash() {
  for (const v of pluginViews) { // 插件视图优先（calendar 等）
    const h = v.buildHash && v.buildHash();
    if (h) return h;
  }
  if (currentSearch) return "#q=" + encodeURIComponent(currentSearch);
  if (currentVerified === "memo") return "#memo";
  if (currentVerified === "ignored") return "#ignored";
  if (currentCategory !== "全部") return "#cat=" + encodeURIComponent(currentCategory);
  return "";
}

function syncHash(mode = "push") {
  // push：视图切换进入历史，浏览器后退可逐步回到上一视图；
  // replace：仅初始化/守卫复位时使用，不产生历史条目
  const h = timeline ? "#subject=" + encodeURIComponent(timeline.subject) : buildHash();
  history[mode + "State"](null, "", location.pathname + location.search + h);
  if (!currentSearch) {
    try {
      lsSetJson("briefdesk.lastView", { category: currentCategory, verified: currentVerified });
    } catch { /* ignore */ }
  }
}

function applyHashView(v) {
  if (searchDebounceTimer) { clearTimeout(searchDebounceTimer); searchDebounceTimer = null; }
  currentCategory = v.category;
  currentVerified = v.verified;
  currentSearch = v.q;
  preSearchCategory = "";
  searchFilterCat = "";
  searchFilterRange = "";
  searchFilterGroup = "";
  $itemSearch.value = v.q;
  $itemSearchClear.classList.toggle("hidden", !v.q);
  updateSearchingClass(); // hash 恢复也可能带/不带搜索词，与 currentSearch 同步
  updateActiveNav();
}

function initViewFromHash() {
  const v = parseHash();
  if (v) {
    if (v.view) { notifyPluginViews("hash", v); return; } // 插件视图（calendar 等）
    if (v.subject) { openSubjectTimeline(v.subject, { syncHash: false }); return; }
    applyHashView(v);
    return;
  }
  // 无 hash：回退 localStorage 记忆的上次视图
  const last = lsGetJson("briefdesk.lastView");
  if (last && typeof last === "object") {
    if (last.verified === "memo" || last.verified === "ignored") {
      currentCategory = "全部";
      currentVerified = last.verified;
    } else if (last.category && last.category !== "全部") {
      currentCategory = last.category;
      currentVerified = "unverified";
    }
  }
  syncHash("replace");
}

// ── 相对时间（前端计算）──
function relativeTimeStr(pastTs, nowTs) {
  const diff = Math.floor(nowTs - pastTs);
  if (diff < 60) return "刚刚";
  if (diff < 3600) return Math.floor(diff / 60) + "分钟前";
  if (diff < 86400) return Math.floor(diff / 3600) + "小时前";
  return Math.floor(diff / 86400) + "天前";
}

// 卡片行的相对时间：msg_time（UNIX 秒）优先，回退 created_at（ISO）；
// 脏值统一兜底"刚刚"（与后端原 with_relative 语义一致，避免渲染异常）
function itemRelativeTime(item) {
  let ts = null;
  if (item.msg_time) {
    const n = parseFloat(item.msg_time);
    if (!isNaN(n)) ts = n;
  }
  if (ts === null) {
    const d = new Date(String(item.created_at || "").replace(" ", "T"));
    ts = isNaN(d.getTime()) ? Date.now() / 1000 : d.getTime() / 1000;
  }
  return relativeTimeStr(ts, Date.now() / 1000);
}

// 上次同步的相对时间（/api/status 只下发 lastSync ISO 串）
function syncRelativeText(lastSync) {
  if (!lastSync) return "从未同步";
  const d = new Date(String(lastSync).replace(" ", "T"));
  if (isNaN(d.getTime())) return "从未同步";
  return relativeTimeStr(d.getTime() / 1000, Date.now() / 1000);
}

function startTimeTicker() {
  if (timeTicker) clearInterval(timeTicker);
  timeTicker = setInterval(() => {
    const now = Date.now() / 1000;
    document.querySelectorAll("[data-msgtime]").forEach(el => {
      const ts = parseFloat(el.getAttribute("data-msgtime"));
      if (!ts) return;
      const span = el.querySelector(".card-time, .ov-time");
      if (span) span.textContent = relativeTimeStr(ts, now);
    });
  }, 60000);
}

// ── 搜索过滤条 ──
function renderFilterBar() {
  const show = !!currentSearch;
  $filterBar.classList.toggle("hidden", !show);
  if (!show) return;
  const cats = [{ name: "全部类别", color: "" }].concat((searchCats || []).map(c => ({ name: c.name, color: c.color })));
  let chips = "";
  for (const c of cats) {
    const active = c.name === "全部类别" ? !searchFilterCat : searchFilterCat === c.name;
    let dot = "";
    if (c.color) dot = '<span class="filter-dot" style="background:' + escAttr(c.color) + '"></span>';
    chips += '<button type="button" class="filter-chip' + (active ? " active" : "") +
      '" aria-pressed="' + active + '" data-cat="' + escAttr(c.name) + '">' + dot + esc(c.name) + '</button>';
  }
  let group = '<select class="filter-range filter-group" aria-label="按来源群过滤">';
  group += '<option value="">全部来源</option>';
  for (const g of searchGroups) {
    group += '<option value="' + escAttr(g) + '"' + (searchFilterGroup === g ? " selected" : "") + '>' + esc(g) + '</option>';
  }
  group += '</select>';
  let range = '<select class="filter-range" aria-label="按时间范围过滤">';
  range += '<option value="">全部时间</option>';
  const ranges = [["1d", "24 小时内"], ["3d", "3 天内"], ["7d", "7 天内"]];
  for (const [v, label] of ranges) {
    range += '<option value="' + v + '"' + (searchFilterRange === v ? " selected" : "") + '>' + label + '</option>';
  }
  range += '</select>';
  $filterBar.innerHTML = '<div class="filter-chips" role="group" aria-label="按类别过滤">' + chips + '</div>' + group + range;
}

// ── 弹窗与同步按钮 ──
function setSettingsPanel(name) {
  // 二级菜单切换：菜单项高亮 + 面板显隐
  // 菜单是 <nav> 内的单选导航（互斥、非开关），用 aria-current 而非
  // aria-pressed：此前只有 .active 高亮，读屏用户无法得知当前在哪一组。
  $settingsMenu.querySelectorAll(".settings-menu-item").forEach(b => {
    const on = b.dataset.panel === name;
    b.classList.toggle("active", on);
    if (on) b.setAttribute("aria-current", "true");
    else b.removeAttribute("aria-current");
  });
  $settingsModal.querySelectorAll(".settings-panel").forEach(p => {
    p.classList.toggle("hidden", p.dataset.panel !== name);
  });
  // 底部全局「保存」对所有面板语义一致（统一提交全部草稿），差异数由
  // _updateSaveButton 维护在按钮文案上
  _updateSaveButton();
}

async function loadAboutSources() {
  // 「关于」页启用消息源：复用 /api/status，失败不阻塞弹窗
  const el = document.getElementById("about-sources");
  if (!el) return;
  try {
    const status = await getJson("/api/status");
    const srcs = Object.keys(status.sources || {}).sort();
    el.innerHTML = srcs.length
      ? srcs.map(s => '<span class="about-source-chip">' + esc(s) + "</span>").join("")
      : '<p class="text-muted">未启用任何消息源</p>';
  } catch {
    el.innerHTML = '<p class="text-muted">加载失败</p>';
  }
}

// ── 插件面板（逐插件启停）──
// 数据复用 GET /api/settings/env 的 plugins 数组（声明元数据 + 期望启用态 +
// 当前进程装配状态）。开关只改本地草稿集，点「保存」才写 PLUGINS 暂存
// （重启生效）；核心插件恒装配、无开关，仅展示状态。

let pluginBaseSet = null;   // 服务端期望启用的可选插件名集合（加载时快照）
let pluginDraftSet = null;  // 草稿启用集合；null = 尚未改动

let pluginExpectedUnknown = false;

function _pluginSets() {
  const plugins = (envData && envData.plugins) || [];
  // enabled===null 是服务端显式「预期未知」（名单解析失败），不是关闭：
  // 不能把未知折进空集合并自动提交 PLUGINS=[] 清空名单。
  pluginExpectedUnknown = plugins.some(p => !p.core && p.enabled === null);
  pluginBaseSet = new Set(plugins.filter(p => !p.core && p.enabled).map(p => p.name));
  pluginDraftSet = null;
}

function _pluginByName(name) {
  return (((envData || {}).plugins) || []).find(p => p.name === name) || null;
}

function _pluginEnabledInDraft(name) {
  const p = _pluginByName(name);
  if (!p) return false;
  if (p.core) return true; // 核心插件恒装配：依赖指向它视为恒满足
  return pluginDraftSet ? pluginDraftSet.has(name) : pluginBaseSet.has(name);
}

function _pluginChanges() {
  // 草稿 → PLUGINS 期望列表（仅可选插件名，按名排序稳定序列化）
  if (!pluginDraftSet) return {};
  // 预期未知时开关整体禁用，不应有草稿；防御：不产生清空名单的假更改
  if (pluginExpectedUnknown) return {};
  const draft = [...pluginDraftSet].sort();
  const base = [...pluginBaseSet].sort();
  if (JSON.stringify(draft) === JSON.stringify(base)) return {};
  return { PLUGINS: JSON.stringify(draft) };
}

// 开关校验（阻止并逐步提示，绝不隐式改动其它插件）：
// 启用 → 互斥对已启用 / 依赖未启用则拒；禁用 → 被启用中的可选插件或核心
// 插件依赖则拒。通过后仅更新本插件草稿态。
function _onPluginToggle(name, wantOn, input) {
  const p = _pluginByName(name);
  if (!p || p.core) return;
  if (!pluginDraftSet) pluginDraftSet = new Set(pluginBaseSet);
  if (pluginDraftSet.has(name) === wantOn) return;
  if (wantOn) {
    const conflicts = (p.conflicts || []).filter(n => _pluginEnabledInDraft(n));
    if (conflicts.length) {
      input.checked = !wantOn;
      showToast("无法启用 " + name + "：与 " + conflicts.join("、") + " 互斥，请先禁用",
        { type: "error", duration: 6000 });
      return;
    }
    const missing = (p.dependencies || []).filter(d => !_pluginEnabledInDraft(d));
    if (missing.length) {
      input.checked = !wantOn;
      showToast("无法启用 " + name + "：需先启用 " + missing.join("、"),
        { type: "error", duration: 6000 });
      return;
    }
    pluginDraftSet.add(name);
  } else {
    const optionalDependents = [];
    const coreDependents = [];
    for (const q of (envData.plugins || [])) {
      if (q.name === name || !(q.dependencies || []).includes(name)) continue;
      if (q.core) coreDependents.push(q.name);
      else if (_pluginEnabledInDraft(q.name)) optionalDependents.push(q.name);
    }
    if (coreDependents.length || optionalDependents.length) {
      input.checked = !wantOn;
      const parts = [];
      if (coreDependents.length) parts.push("核心插件 " + coreDependents.join("、") + " 依赖它");
      if (optionalDependents.length) parts.push("请先禁用 " + optionalDependents.join("、"));
      showToast("无法禁用 " + name + "：" + parts.join("；"), { type: "error", duration: 6000 });
      return;
    }
    pluginDraftSet.delete(name);
  }
  renderPluginToggles();
  _updateSaveButton();
}

function _pluginStatusBadge(p) {
  // loaded/disabled/failed 为启动装配后的常态；discovered 仅在 GET 时
  // manager 尚未装配的极端场景出现（正常启动后不会出现）
  const states = {
    loaded: { cls: "plugin-status-ok", label: "已加载" },
    disabled: { cls: "plugin-status-warn", label: "未启用" },
    failed: { cls: "plugin-status-err", label: "不可用" },
    discovered: { cls: "plugin-status-warn", label: "未装配" },
  };
  const state = states[p.status] || { cls: "plugin-status-err", label: p.status || "未装配" };
  return '<span class="plugin-status ' + state.cls + '">' + esc(state.label) + "</span>";
}

function _pluginRowHtml(p) {
  // enabled===null（预期未知）不参与集合运算：开关禁用，显示不可信而非「关」
  const unknownExpected = p.enabled === null;
  const on = unknownExpected ? false : (pluginDraftSet ? pluginDraftSet.has(p.name) : pluginBaseSet.has(p.name));
  const badges = [];
  if (p.core) {
    badges.push('<span class="env-badge">核心 · 始终启用</span>');
  } else if (pluginDraftSet && pluginDraftSet.has(p.name) !== pluginBaseSet.has(p.name)) {
    badges.push('<span class="env-badge env-badge-staged">'
      + (pluginDraftSet.has(p.name) ? "重启后启用" : "重启后禁用") + "</span>");
  }
  badges.push(_pluginStatusBadge(p));
  if (p.reason) badges.push('<span class="plugin-reason text-muted">' + esc(p.reason) + "</span>");
  const control = p.core || unknownExpected ? ""
    : '<label class="env-switch"><input type="checkbox" data-plugin-toggle="' + escAttr(p.name) + '"'
      + (on ? " checked" : "") + (envData && envData.pluginsOverridden ? " disabled" : "")
      + '><span class="env-switch-text">启用</span></label>';
  const deps = p.dependencies || [];
  const depsHint = deps.length
    ? '<p class="text-muted settings-hint">依赖：' + deps.map(esc).join("、") + "（核心插件恒满足）</p>"
    : "";
  return '<div class="plugin-row" data-plugin="' + escAttr(p.name) + '">'
    + '<div class="plugin-row-head">'
    + '<span class="plugin-name">' + esc(p.name) + "</span>"
    + '<span class="plugin-version">v' + esc(p.version || "?") + "</span>"
    + badges.join("")
    + '<span class="plugin-row-spacer"></span>'
    + control + "</div>"
    + depsHint + "</div>";
}

function renderPluginToggles() {
  if (!$pluginsList) return;
  // 恢复出口的显隐必须先于任何提前 return 收口：名单解析失败时 plugins 常为
  // 空列表、envData 也可能刚加载失败——这两个分支 return 会跳过函数末尾，
  // 按钮永远不出现，恰在最需要出口的场景失明。
  const clearBtnEarly = document.getElementById("plugins-clear-staged");
  if (clearBtnEarly) {
    clearBtnEarly.classList.toggle(
      "hidden", !(envData && envData.pluginsExpectedError)
    );
  }
  if (!envData) {
    $pluginsList.innerHTML = '<p class="text-muted">加载失败，请刷新页面重试</p>';
    return;
  }
  const plugins = envData.plugins || [];
  if (!plugins.length) {
    $pluginsList.innerHTML = '<p class="text-muted">未发现任何插件</p>';
    return;
  }
  // 覆盖态：来源链 env > 项目 .env > 暂存 > 默认，面板开关写入的是暂存文件。
  // 被 env 或项目 .env 压住时开关重启不生效：顶部警示 + 开关置灰（与启动配置
  // 面板的「已被…覆盖」徽章同一套规则）。仅置灰不禁用数据：用户仍可借此核对
  // 当前生效值，或在移除高层配置后再改。
  const pluginsOverridden = !!envData.pluginsOverridden
    || envData.pluginsSource === "env" || envData.pluginsSource === "dotenv";
  // 预期名单不可用：顶部错误说明（不是「全部关闭」的推断）
  // 错误块只追加指引、不改写前缀（「插件预期名单无法解析」是既有文案契约）：坏值可能
  // 落在 env / 项目 .env / 本机配置三层中的任意一层——本机暂存层的出口是下方按钮
  // （一次 PUT 双 null 原子清除两键）；坏值在 env / 项目 .env 时清暂存层救不了，
  // 指引必须保留「修正该来源」。
  const expectedErrorNotice = envData.pluginsExpectedError
    ? '<div class="plugins-env-notice">插件预期名单无法解析：' + esc(envData.pluginsExpectedError)
      + "——请修正该来源（环境变量 / 项目 .env）后刷新。开关已停用。"
      + "若坏值在本机配置（" + esc(envData.filePath) + "），可点下方"
      + "「清除本机插件启用与必选」按钮恢复默认。</div>"
    : "";
  const envNotice = pluginsOverridden
    ? '<div class="plugins-env-notice">PLUGINS 当前由「' + esc(_envSourceLabel(envData.pluginsSource))
      + "」控制（优先于本机配置），此处的开关重启后不会生效——请修改该来源后重启。</div>"
    : "";
  // 7b：无任何可选插件启用 → 面板顶部引导（覆盖零源降级最常见成因：新装
  // 复制 .env.example 默认 PLUGINS=[] / 旧版升级无 PLUGINS 行）。消息源等
  // 可选插件默认禁用，须逐个启用并重启生效。预期未知时不做「全关」推断。
  const optionalAllOff = !pluginExpectedUnknown && !plugins.some(p => !p.core && p.enabled);
  const optionalHint = optionalAllOff
    ? '<p class="text-muted settings-hint plugins-empty-hint">当前未启用任何可选插件'
      + "（消息源等默认禁用）。消息采集不可用——请在上方启用至少一个消息源，"
      + "保存后重启应用生效。</p>"
    : "";
  // 核心在前、可选在后（各保持服务端返回序）；空分组不渲染标题
  const section = (title, rows) => rows.length
    ? '<div class="plugin-section"><div class="plugin-section-title">' + title + "</div>"
      + rows.map(_pluginRowHtml).join("") + "</div>"
    : "";
  $pluginsList.innerHTML = expectedErrorNotice + envNotice
    + (optionalHint ? '<div class="plugin-section">' + optionalHint + "</div>" : "")
    + section("核心插件（始终启用）", plugins.filter(p => p.core))
    + section("可选插件", plugins.filter(p => !p.core));
}

async function loadPluginFrontends() {
  // 插件前端加载器：插件的前端部分（ui.js / ui.css）随插件包分发、
  // 由本加载器统一装配。核心不写死任何插件功能入口。
  // 1) 读取 /api/plugins 元数据，取已加载（loaded）插件名单；
  // 2) 声明式入口：index.html 中带 [data-plugin-entry="<name>"] 的元素默认隐藏，
  //    显隐由对应插件 ui.js 决定。**当前仓库内零实例**（index.html 与内置插件的
  //    ui.js 都自己注入 DOM，不用静态入口），选择器因此恒空转——它是给「插件要往
  //    核心页面放静态入口」预留的约定，不是现有插件的装配路径。
  // 3) 只对声明了前端资源的插件（has_frontend=true）注入
  //    /plugin-assets/<name>/ui.css（样式）与 ui.js（脚本）——无前端资源的
  //    插件（如 weflow-legacy/ai_provider）不请求，避免 404 触发浏览器严格 MIME
  //    检查告警；has_frontend 缺失（旧版元数据）时保守注入，404 静默；
  // 4) 注入完成后调用 window.briefdeskPlugins.<name>.init({ isLoaded }),
  //    init 抛错只 console.warn，不阻断页面其余初始化。
  const data = await getJson("/api/plugins").catch(() => null); // 元数据不可用
  if (!data) return; // 拿不到插件状态：不干预入口可见性（保持默认）
  const loadedPlugins = (Array.isArray(data.plugins) ? data.plugins : [])
    .filter(p => p.status === "loaded");
  const loaded = new Set(loadedPlugins.map(p => p.name));

  // 声明式入口默认隐藏：未加载插件的入口不显示（当前无元素命中，见上方步骤 2）
  document.querySelectorAll("[data-plugin-entry]").forEach(el => el.classList.add("hidden"));

  for (const p of loadedPlugins) {
    if (p.has_frontend === false) continue; // 插件未声明前端资源：跳过注入
    await injectPluginStyle(p.name);
    await injectPluginScript(p.name);
  }

  const plugins = window.briefdeskPlugins || {};
  Object.keys(plugins).forEach(name => {
    const p = plugins[name];
    if (!p || typeof p.init !== "function") return;
    try {
      p.init({ isLoaded: n => loaded.has(n) });
    } catch (e) {
      console.warn("插件前端初始化失败: " + name, e);
    }
  });

  // 行内扩展（提醒按钮等）就绪后补渲染：hash 直达（如 #subject=）时时间线浮层
  // 可能在插件装配前已用 renderItemRow 渲染，需重渲染以补齐插件按钮
  if (timeline) renderTimelineList();
}

function injectPluginStyle(name) {
  // 注入插件前端样式 /plugin-assets/<name>/ui.css；404/加载失败静默跳过
  return new Promise(resolve => {
    const l = document.createElement("link");
    l.rel = "stylesheet";
    l.href = "/plugin-assets/" + encodeURIComponent(name) + "/ui.css";
    l.onload = resolve;
    l.onerror = resolve;
    document.head.appendChild(l);
  });
}

function injectPluginScript(name) {
  // 注入插件前端脚本 /plugin-assets/<name>/ui.js；404/加载失败静默跳过
  // （同源注入，CSP script-src 'self' 允许；不阻塞后续插件装配）
  return new Promise(resolve => {
    const s = document.createElement("script");
    s.src = "/plugin-assets/" + encodeURIComponent(name) + "/ui.js";
    s.onload = resolve;
    s.onerror = resolve;
    document.head.appendChild(s);
  });
}

function closeSettingsModal({ force = false } = {}) {
  // 显式保存模型下，Esc/取消/点遮罩静默丢弃全部草稿属可避免错误（Nielsen #5）。
  // 判据是真实差异（与保存共用 diff 函数），而非「发生过事件」的累积标记：
  // 改了又改回、行内动作后的残留等不再误问；无状态可复位（差异即算即用）
  if (!force && _hasPendingChanges() && !window.confirm("有未保存的修改，确定放弃并关闭？")) return;
  $settingsModal.classList.add("hidden");
  syncBodyScrollLock();
  popModalFocus($settingsModal);
}

function setSyncButton(busy) {
  const want = busy ? "busy" : "idle";
  if ($syncBtn.dataset.state === want) return;
  $syncBtn.dataset.state = want;
  $syncBtn.disabled = busy;
  $syncBtn.innerHTML = busy
    ? '<img src="/icons/loader-circle.svg" class="icon icon-spin" alt="">同步中...'
    : '<img src="/icons/refresh-cw.svg" class="icon" alt="">同步消息';
}

// ── Helpers ──
// 在已转义文本中高亮全部匹配的搜索词（多词 OR：每个词的所有出现都高亮）。
// 搜索词同样先经 esc() 转义再匹配：转义后文本中的 & < > 等实体（&amp;、&lt;）
// 不会被搜索词命中破坏；正则元字符再单独转义。
// 全部词必须合并为单个交替正则一次替换：逐词对上一步结果重复 replace 会命中
// 上一轮插入的字面 <mark> 标签文本，产出 <m<mark>…</mark>rk> 标签汤（实证 bug）。
function highlight(str) {
  const escaped = esc(str);
  if (!currentSearch) return escaped;
  const terms = currentSearch.toLowerCase().split(/\s+/).filter(Boolean);
  const alts = terms
    .map((t) => esc(t).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
    .filter(Boolean);
  if (!alts.length) return escaped;
  const re = new RegExp(alts.join("|"), "gi");
  return escaped.replace(re, (m) => "<mark>" + m + "</mark>");
}

function esc(str) {
  // 仅 null/undefined 归空（0 等 falsy 值原样转义为 "0"）：数字字段（计数、
  // 时间戳）也走统一转义口径，esc(0)==="" 的旧守卫会把 0 计数吞掉
  if (str == null) return "";
  const div = document.createElement("div");
  div.textContent = str;
  return div.innerHTML;
}

// 属性专用转义：esc() 基于 textContent→innerHTML，不会转义双/单引号，
// 用于带引号属性时需追加引号转义，防止属性闭合注入。
function escAttr(str) {
  return esc(str)
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// ── 深色模式 ──
function initTheme() {
  applyTheme();
}

// ── 网页图标（favicon）：素材库图标 + 随机主题色 ──
// 直接使用 briefdesk/ui/icons/ 的 Lucide SVG（stroke="currentColor"），加载后把颜色
// 替换为随机主题色并以内联 data URI 呈现；加载失败保留默认 favicon。
const _FAVICON_ICON = "/icons/layout-grid.svg";
const _FAVICON_COLORS = [
  "#2563EB", "#7C3AED", "#059669", "#D97706", "#DB2777",
  "#0EA5E9", "#F59E0B", "#10B981", "#EF4444", "#8B5CF6", "#1B5E41",
];

async function applyRandomFavicon() {
  const color = _FAVICON_COLORS[Math.floor(Math.random() * _FAVICON_COLORS.length)];
  try {
    const res = await fetch(_FAVICON_ICON);
    if (!res.ok) return;
    let svg = await res.text();
    if (!_SVG_CONTENT_RE.test(svg)) return; // SPA fallback 防御
    // 素材库图标统一 fill="currentColor"：替换为随机主题色；
    // 无 fill 属性时兜底注入内联 style
    if (svg.includes('fill="currentColor"')) {
      svg = svg.split('fill="currentColor"').join('fill="' + color + '"');
    } else {
      svg = svg.replace(/<svg/, '<svg style="fill:' + color + '"');
    }
    let link = document.querySelector('link[rel="icon"]');
    if (!link) {
      link = document.createElement("link");
      link.rel = "icon";
      document.head.appendChild(link);
    }
    link.type = "image/svg+xml";
    link.href = "data:image/svg+xml;utf8," + encodeURIComponent(svg);
  } catch {
    /* 保留 index.html 默认 favicon */
  }
}

function resolveTheme(mode) {
  if (mode === "system") {
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  return mode === "dark" ? "dark" : "light";
}

function applyTheme() {
  const mode = lsGet("briefdesk.theme", "light");
  document.documentElement.dataset.theme = resolveTheme(mode);
  updateThemeChips();
}

function updateThemeChips() {
  if (!$themeToggle) return;
  const mode = lsGet("briefdesk.theme", "light");
  // 三档互斥 ⇒ 语义是单选组而非独立开关，用 role=radio + aria-checked
  $themeToggle.setAttribute("role", "radiogroup");
  $themeToggle.querySelectorAll(".filter-chip").forEach(c => {
    const on = c.dataset.mode === mode;
    c.classList.toggle("active", on);
    c.setAttribute("role", "radio");
    c.setAttribute("aria-checked", String(on));
  });
}

// ── 桌面通知 ──
function notifyNewItems(items) {
  if (!document.hidden || !items.length) return;
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  if (notifyMode === "off") return;
  if (notifyMode === "keywords") {
    items = items.filter(isSubscribed);
    if (!items.length) return;
  }
  items = items.filter(it => !isBlocked(it)); // 黑名单优先：命中不通知
  if (!items.length) return;
  const now = Date.now();
  if (now - lastNotifyAt < 30000) return; // 30 秒节流，避免批量回填刷屏
  lastNotifyAt = now;
  const first = items[0];
  const body = (first.category ? first.category + " · " : "") + (first.title || "");
  try {
    const n = new Notification("收到 " + items.length + " 条新信息", {
      body: body.slice(0, 120),
      tag: "briefdesk-new-items",
    });
    n.onclick = () => { window.focus(); n.close(); };
  } catch { /* 忽略通知失败 */ }
}

// ── 关键词清单控制器工厂（订阅 / 降噪黑名单）──
// 两侧本是同一套东西：localStorage 存 [{id, keywords, enabled}]、渲染同款 .subs-row、
// 添加/启停/删除三组事件、命中判定都是"启用组的空格分词 OR 命中即真"。此前各写一份
// load/save/matches/render + 三个事件处理，共 8 函数 6 处理，改一处漏一处。
// 差异全部收进选项：
//   key        localStorage 键
//   ids        DOM id 前缀（订阅 subs / 黑名单 block，index.html 里两套 id 严格平行）
//   idPrefix   新条目 id 前缀（s / b，仅为可读性）
//   fields     命中判定读哪些字段——黑名单多读 sender_name（按发送人降噪），订阅不读
//   emptyHtml / addedToast  空态与添加成功的文案
// matches 的空集语义：无任何启用组即恒 false（不筛选），与 sessionRowMatches 一致。
function createKeywordList({ key, ids, idPrefix, fields, emptyHtml, addedToast }) {
  const $ = (suffix) => document.getElementById(ids + suffix);
  // items 引用全程稳定：删除走 splice 原地改，不重新赋值，故外部持有的引用不会失效
  const items = [];

  const load = () => {
    const saved = lsGetJson(key, []);
    items.length = 0;
    if (Array.isArray(saved)) {
      items.push(...saved.filter(s => s && typeof s.keywords === "string"));
    }
    render();
  };

  const save = () => lsSetJson(key, items);

  const enabledKeywords = () => items
    .filter(s => s.enabled && (s.keywords || "").trim())
    .map(s => s.keywords.trim())
    .join(" ");

  const matches = (item) => {
    if (!items.some(s => s.enabled)) return false;
    const text = fields.map(f => item[f]).join("\n").toLowerCase();
    for (const s of items) {
      if (!s.enabled) continue;
      const kws = (s.keywords || "").toLowerCase().split(/\s+/).filter(Boolean);
      if (kws.some(k => text.includes(k))) return true;
    }
    return false;
  };

  function render() {
    const $list = $("-list");
    if (!$list) return;
    if (!items.length) {
      $list.innerHTML = emptyHtml;
      return;
    }
    // 两侧共用 .subs-row 类名（样式一致），仅复选框/删除按钮的类名按前缀区分
    $list.innerHTML = items.map(s => `
    <div class="subs-row" data-id="${escAttr(s.id)}">
      <label><input type="checkbox" class="${ids}-enabled" ${s.enabled ? "checked" : ""}> <span>${esc(s.keywords)}</span></label>
      <button class="${ids}-del">删除</button>
    </div>`).join("");
  }

  const bindEvents = () => {
    const $add = $("-add");
    const $form = $("-add-form");
    const $kw = $("-add-kw");
    const $list = $("-list");
    if (!$add || !$form || !$kw || !$list) return;

    const closeForm = () => {
      $form.classList.add("hidden");
      $add.classList.remove("hidden");
    };

    $add.addEventListener("click", () => {
      $form.classList.remove("hidden");
      $add.classList.add("hidden");
      $kw.focus();
    });

    $form.addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      if (btn.id === ids + "-add-save") {
        const kw = $kw.value.trim();
        if (!kw) { showToast("请输入关键词", { type: "error", duration: 4000 }); return; }
        items.push({ id: idPrefix + Date.now(), keywords: kw, enabled: true });
        save();
        render();
        $kw.value = "";
        closeForm();
        showToast(addedToast, { type: "success", duration: 2000 });
        fetchData(); // 重新标记命中卡片
      } else if (btn.id === ids + "-add-cancel") {
        closeForm();
      }
    });

    $list.addEventListener("change", (e) => {
      if (!e.target.classList.contains(ids + "-enabled")) return;
      const row = e.target.closest(".subs-row");
      const entry = row && items.find(s => s.id === row.dataset.id);
      if (!entry) return;
      entry.enabled = e.target.checked;
      save();
      fetchData();
    });

    $list.addEventListener("click", (e) => {
      const btn = e.target.closest("." + ids + "-del");
      if (!btn) return;
      const row = btn.closest(".subs-row");
      const i = items.findIndex(s => s.id === row.dataset.id);
      if (i === -1) return;
      items.splice(i, 1); // 原地删，保持 items 引用稳定
      save();
      render();
      fetchData();
    });
  };

  return { items, load, save, matches, render, bindEvents, enabledKeywords };
}

// 关键词订阅：命中卡片打「已订阅」徽章，并可在订阅视图单独查看
const subsList = createKeywordList({
  key: "briefdesk.subscriptions",
  ids: "subs",
  idPrefix: "s",
  fields: ["title", "key_info", "subject", "source_quote"],
  emptyHtml: '<p class="text-muted">暂无订阅，点击上方添加</p>',
  addedToast: "订阅已添加",
});

// 降噪黑名单：命中卡片在渲染层隐藏，不触碰后端。
// 比订阅多读 sender_name——按发送人降噪是黑名单的主要用法，订阅按发送人则无意义。
const blockList = createKeywordList({
  key: "briefdesk.blocklist",
  ids: "block",
  idPrefix: "b",
  fields: ["title", "key_info", "subject", "source_quote", "sender_name"],
  emptyHtml: '<p class="text-muted">暂无黑名单，命中关键词的卡片将在列表中隐藏</p>',
  addedToast: "黑名单已添加，命中卡片将隐藏",
});

// 以下五个保持 function 声明（见文件头的全局形态约定）：渲染路径（renderCard/renderItemRow）
// 与查询构造大量调用，且需要对插件前端可见。
function enabledSubKeywords() { return subsList.enabledKeywords(); }
function isSubscribed(item) { return subsList.matches(item); }
function isBlocked(item) { return blockList.matches(item); }
function loadSubscriptions() { subsList.load(); }
function loadBlocklist() { blockList.load(); }

// 订阅徽章：当前列表内命中订阅的卡片数
function updateSubsBadge() {
  const $c = document.getElementById("subs-count");
  if (!$c) return;
  // 导航徽章是"目的地路标"：此前显示当前视图内命中数（随视图漂移，
  // "交易"分类里显示 0 但点进去非 0，制造"订阅坏了"错觉）。改显启用的
  // 订阅关键词组数——订阅视图的稳定规模，与备忘录/已忽略的全局口径一致。
  const enabled = subsList.items.filter(s => s.enabled).length;
  $c.textContent = enabled;
  const $link = document.getElementById("subs-link");
  if ($link) $link.title = enabled ? `${enabled} 组订阅关键词生效中` : "查看订阅关键词命中的卡片";
}

// ── 数据导出下载（Content-Disposition 文件名）──
// 保留裸 fetch：要读响应头取文件名 + 取 blob（reqJson 只见 JSON 体，约定见 HTTP 单源段）
async function downloadExport(url) {
  try {
    const res = await fetch(url);
    if (!res.ok) {
      throw new Error("HTTP " + res.status);
    }
    const blob = await res.blob();
    const cd = res.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename="?([^";]+)"?/i);
    const filename = m ? m[1] : "briefdesk-export.csv";
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    showToast("导出已开始", { type: "success", duration: 2000 });
  } catch (err) {
    console.error("Export error:", err);
    showToast("导出失败，请重试", { type: "error", duration: 4000 });
  }
}

// ── 一键复制 ──
async function copyItem(item) {  const lines = [];
  if (item.title) lines.push(item.title);
  if (item.key_info) lines.push(item.key_info);
  if (item.source_quote) lines.push(item.source_quote);
  const text = lines.join("\n");
  if (!text) return;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    showToast("已复制", { type: "success", duration: 2000 });
  } catch {
    showToast("复制失败，请手动选择文本", { type: "error", duration: 3000 });
  }
}

// ── 手动修正分类 ──
// 操作区收纳：「⋯」菜单内容 = 复制 + 分类列表（主操作备忘录/忽略仍在动作区直显）
function renderMoreMenu(item) {
  const cats = Array.from(catColor.keys());
  const catItems = cats.map(c =>
    `<button type="button" class="more-option more-recat" data-cat="${escAttr(c)}">` +
    `<span class="more-dot" style="background:${escAttr(catColor.get(c) || "#999")}"></span>${esc(c)}` +
    (c === item.category ? '<span class="more-current">✓</span>' : "") +
    '</button>'
  ).join("");
  return `
    <div class="card-more-menu hidden">
      <div class="more-group-label">更换类别</div>
      ${cats.length ? catItems : '<div class="more-empty">暂无类别</div>'}
    </div>`;
}

async function doRecategorize(id, category) {
  try {
    await postJson("/api/items/" + encodeURIComponent(id) + "/recategorize", { category });
    showToast("已改为「" + category + "」", { type: "success", duration: 2500 });
    lastQueryKey = ""; // 分组键 (subject+category) 变化 → 强制全量渲染
    fetchData();
  } catch (err) {
    console.error("Recategorize error:", err);
    showWriteError(err, "分类修改失败，请重试");
  }
}

// ── 批量操作 ──
function enterBatchMode() {
  batchMode = true;
  selectedIds.clear();
  $batchBar.classList.remove("hidden");
  updateBatchToggle();
  updateBatchBar();
  renderItems(viewSourceItems, { full: true });
  // 键盘进入即落批量条首个动作：B 进入 / Esc 退出，全程不离键盘
  const $all = document.getElementById("batch-select-all");
  if ($all) $all.focus();
}

function exitBatchMode() {
  batchMode = false;
  selectedIds.clear();
  $batchBar.classList.add("hidden");
  updateBatchToggle();
  renderItems(viewSourceItems, { full: true });
  const $toggle = document.getElementById("batch-toggle");
  if ($toggle) $toggle.focus();
}

function updateBatchToggle() {
  $batchToggle.classList.toggle("active", batchMode);
  $batchToggle.setAttribute("aria-pressed", String(batchMode));
}

function toggleSelect(id, card) {
  if (selectedIds.has(id)) selectedIds.delete(id); else selectedIds.add(id);
  const chk = card && card.querySelector(".batch-check input");
  if (chk) chk.checked = selectedIds.has(id);
  if (card) card.classList.toggle("selected", selectedIds.has(id));
  syncBatchGroupStates(); // 逐条模式：成员变化联动组头半选态
  updateBatchBar();
}

// 折叠组/逐条组头 = 组级选择单元：全选 ⇄ 全不选整组成员
function toggleGroupSelect(key, containerEl) {
  const members = groupMap.get(key) || [];
  if (!members.length) return;
  const ids = members.map(m => String(m.id));
  const allSelected = ids.every(id => selectedIds.has(id));
  if (allSelected) ids.forEach(id => selectedIds.delete(id));
  else ids.forEach(id => selectedIds.add(id));
  syncBatchGroupStates();
  updateBatchBar();
}

// 统一组态同步：折叠组整组高亮 + 勾选框全选/半选；逐条组头半选；单卡勾选
function syncBatchGroupStates() {
  if (!batchMode) return;
  $itemsContainer.querySelectorAll(".group-collapsed[data-key]").forEach(el => {
    const members = groupMap.get(el.dataset.key) || [];
    const sel = members.filter(m => selectedIds.has(String(m.id))).length;
    const all = members.length > 0 && sel === members.length;
    const partial = sel > 0 && !all;
    el.classList.toggle("selected", all);
    el.querySelectorAll(".batch-check input").forEach(chk => {
      chk.checked = all;
      chk.indeterminate = partial;
    });
    // 代表卡绿框跟随组态而非单卡 id：折叠组的选择粒度=视觉粒度，组头/容器/
    // 代表卡必须一致。此前代表卡被单卡分支跳过而组分支从不改其类名，跨视图
    // 切换后取消全选时组容器绿框消失、代表卡绿框残留
    el.querySelectorAll(".item-card").forEach(card => {
      card.classList.toggle("selected", all);
    });
  });
  $itemsContainer.querySelectorAll(".group-header[data-key]").forEach(el => {
    const members = groupMap.get(el.dataset.key) || [];
    const sel = members.filter(m => selectedIds.has(String(m.id))).length;
    const all = members.length > 0 && sel === members.length;
    const partial = sel > 0 && !all;
    const chk = el.querySelector(".batch-check input");
    if (chk) { chk.checked = all; chk.indeterminate = partial; }
    el.classList.toggle("selected", all); // 整组选中 → 组头高亮（与折叠组一致）
  });
  $itemsContainer.querySelectorAll(".item-card[data-id]").forEach(el => {
    if (el.closest(".group-collapsed")) return; // 折叠组代表卡由上方组分支按组态同步
    const sel = selectedIds.has(String(el.dataset.id));
    const chk = el.querySelector(".batch-check input");
    if (chk) chk.checked = sel;
    el.classList.toggle("selected", sel); // 整组勾选/半选联动时同步卡片绿框
  });
}

function toggleSelectAll() {
  const all = lastVisibleItems.map(i => String(i.id));
  if (all.length && selectedIds.size === all.length) selectedIds.clear();
  else selectedIds = new Set(all);
  syncBatchGroupStates();
  updateBatchBar();
}

function updateBatchBar() {
  const n = selectedIds.size;
  $batchCount.textContent = "已选 " + n + " 条 / 共 " + lastVisibleItems.length + " 条";
  $batchSelectAll.textContent = (lastVisibleItems.length && n === lastVisibleItems.length)
    ? "取消全选" : "全选当前";
}

function openBatchConfirm() {
  if (!selectedIds.size) { showToast("请先勾选卡片", { type: "info", duration: 3000 }); return; }
  $batchConfirmN.textContent = selectedIds.size;
  $batchConfirmModal.classList.remove("hidden");
  syncBodyScrollLock();
  // 破坏性对话框默认聚焦"取消"，避免盲按 Enter 直接删除
  pushModalFocus($batchConfirmModal, { initialFocus: document.getElementById("batch-confirm-cancel") });
}

function closeBatchConfirm() {
  $batchConfirmModal.classList.add("hidden");
  syncBodyScrollLock();
  popModalFocus($batchConfirmModal);
}

// 批量撤销：操作前快照各卡 verified 值。批量影响 N 张卡、风险高于单卡，
// 撤销保护必须对等（单卡已有撤销）。恢复走逐张 verify（本地量级通常 <100）。
async function restoreBatch(prev) {
  let restored = 0;
  for (const [id, value] of prev) {
    try {
      await postVerify(id, value);
      restored++;
    } catch {
      // 单张失败不中断，结束统一汇报
    }
  }
  lastQueryKey = "";
  fetchData();
  const ok = restored === prev.size;
  showToast(ok ? `已撤销 ${restored} 条` : `已撤销 ${restored}/${prev.size} 条，其余失败`,
    { type: ok ? "success" : "error", duration: 3000 });
}

async function batchApply(action) {
  if (!selectedIds.size) { showToast("请先勾选卡片", { type: "info", duration: 3000 }); return; }
  closeBatchConfirm();
  // 快照当前 verified（当前列表找不到的卡按 0 处理）
  const prev = new Map([...selectedIds].map(id => {
    const it = currentItems.find(x => String(x.id) === id);
    return [id, it ? (it.is_verified || 0) : 0];
  }));
  const label = action === "memo" ? "加入备忘录" : action === "ignore" ? "忽略" : "恢复未处理";
  try {
    const res = await postJson("/api/items/batch", { ids: [...selectedIds], action });
    const affected = res.affected || 0;
    showToast(`已${label} ${affected} 条`, {
      type: "success", duration: 6000,
      actionLabel: "撤销",
      actionFn: () => restoreBatch(prev),
    });
    selectedIds.clear();
    lastQueryKey = ""; // 强制全量渲染：组结构/计数/勾选状态收敛
    fetchData();
  } catch (err) {
    console.error("Batch error:", err);
    showWriteError(err, "批量操作失败，请重试");
  }
}

// ── 状态详情面板 ──
async function openStatusPanel() {
  $statusPopover.innerHTML = '<p class="text-muted">加载中...</p>';
  $statusPopover.classList.remove("hidden");
  $statusPopover.setAttribute("aria-busy", "true");
  $statusIndicator.setAttribute("aria-expanded", "true");
  const status = await getJson("/api/status").catch(() => null);
  $statusPopover.removeAttribute("aria-busy");
  if (!status) {
    $statusPopover.innerHTML = '<p class="text-muted">状态获取失败</p>' +
      '<button type="button" class="status-retry" id="status-panel-retry">重试</button>';
    const retry = document.getElementById("status-panel-retry");
    if (retry) retry.addEventListener("click", () => { openStatusPanel(); });
    return;
  }
  const sources = Object.entries(status.sources || {});
  const rows = sources.map(([name, s]) => {
    const raw = s.status || "offline";
    // st 直接来自接口，此前被原样拼进 class 与文本：未知状态会造出一个
    // 匹配不到任何规则的类名（徽章失去配色），文本也未转义。
    // 收敛到已知状态白名单，未知一律按 offline 呈现并转义原值。
    const st = Object.prototype.hasOwnProperty.call(_STATUS_LABELS, raw) ? raw : "offline";
    const icon = _STATUS_ICONS[st] || _STATUS_ICONS.offline;
    return '<div class="status-row"><img src="' + icon + '" class="icon-sm" alt="">' + esc(name) +
      ' <span class="status ' + st + '">' + esc(_STATUS_LABELS[st] || raw) + '</span></div>';
  }).join("");
  const lastAbs = status.lastSync ? new Date(status.lastSync).toLocaleString("zh-CN") : "";
  const warnHtml = status.lastWarning
    ? '<div class="status-warning">' + esc(status.lastWarning) + '</div>'
    : "";
  const errHtml = status.lastError
    ? '<div class="status-error">' + esc(status.lastError) + '</div>'
    : "";
  $statusPopover.innerHTML =
    '<div class="status-popover-head"><span>运行状态</span>'
    + '<button id="status-popover-close" class="modal-close" title="关闭 (Esc)" aria-label="关闭">'
    + '<img src="/icons/x.svg" class="icon" alt=""></button></div>' +
    (rows || '<div class="text-muted">未连接消息源</div>') +
    '<div class="status-line">上次同步：' + esc(syncRelativeText(status.lastSync)) + (lastAbs ? '（' + esc(lastAbs) + '）' : '') + '</div>' +
    warnHtml +
    errHtml;
  document.getElementById("status-popover-close").addEventListener("click", closeStatusPanel);
}

function closeStatusPanel() {
  $statusPopover.classList.add("hidden");
  $statusIndicator.setAttribute("aria-expanded", "false");
}

// ── 分页加载更多 ──
function updateLoadMore() {
  if (!$loadMoreWrap) return;
  const show = hasMore && !batchMode;
  if (!show) { $loadMoreWrap.innerHTML = ""; return; }
  const busy = pageLoading || listRefreshing;
  $loadMoreWrap.innerHTML = '<button id="load-more-btn" class="load-more-btn" type="button"'
    + (busy ? " disabled" : "") + '>' + (busy ? "加载中..." : "加载更多") + '</button>';
  document.getElementById("load-more-btn").addEventListener("click", loadMore);
}

async function loadMore() {
  if (pageLoading || listRefreshing || !hasMore || !activeItemQuery) return;
  const seq = fetchSeq;
  const query = activeItemQuery;
  const offset = nextOffset;
  pageLoading = true;
  updateLoadMore();
  try {
    const data = await requestItemPage(query, offset);
    if (seq !== fetchSeq || query.key !== itemQueryKeyNow()) return;

    applySidebarData(data);
    hasMore = !!data.hasMore;
    nextOffset = Number.isInteger(data.nextOffset)
      ? data.nextOffset
      : offset + (data.items || []).length;
    loadedPageCount += 1;

    const combined = [];
    const seen = new Set();
    appendUniqueItems(combined, viewSourceItems, seen);
    appendUniqueItems(combined, data.items, seen);
    viewSourceItems = combined;
    searchGroups = currentSearch ? (data.sourceGroups || searchGroups) : [];
    renderItems(combined);
    renderFilterBar();
  } catch (err) {
    console.error("Load more error:", err);
    showToast("加载更多失败，请重试", { type: "error", duration: 4000 });
  } finally {
    pageLoading = false;
    updateLoadMore();
  }
}
// ── 时效徽章与时间工具 ──
function fmtDate(d) {
  // 本地日期 → "YYYY-MM-DD"（date-only 比较/查询参数通用）
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-"
    + String(d.getDate()).padStart(2, "0");
}

function parseLocalTime(s) {
  if (!s || typeof s !== "string") return null;
  const m = s.match(/^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}))?$/);
  if (!m) return null;
  // date-only 按当日 00:00 解析（过期/徽章逻辑另行区分有无时刻）
  return new Date(+m[1], +m[2] - 1, +m[3], m[4] ? +m[4] : 0, m[5] ? +m[5] : 0);
}

function isDateOnly(s) {
  return typeof s === "string" && /^\d{4}-\d{2}-\d{2}$/.test(s.trim());
}

function timeExpired(t) {
  // 单个时间点是否已过期（date-only 按日比较：截止当天不过期）
  if (!t) return false;
  const dateOnly = isDateOnly(t);
  const d = parseLocalTime(t);
  if (!d) return false;
  return dateOnly ? t < fmtDate(new Date()) : d.getTime() < Date.now();
}

function hhmm(d) {
  return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
}

function fmtMonthDay(d) {
  return (d.getMonth() + 1) + "月" + d.getDate() + "日";
}

function toLocalInput(d) {
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-"
    + String(d.getDate()).padStart(2, "0") + "T" + hhmm(d);
}

// 时效徽章：end 优先，其次 start；返回 {cls, label, expired, time} 或 null
// date-only（YYYY-MM-DD）：过期按日期比较（截止当天不过期），徽章不带时刻
function allTimePoints(item) {
  // 主字段 + extra_times 全部时间点 [{time, type}]，按时间升序
  const pts = [];
  const push = (t, type) => { if (typeof t === "string" && t) pts.push({ time: t, type }); };
  push(item.start, "start");
  push(item.end, "end");
  for (const e of parseExtraTimes(item)) push(e.time, e.type);
  pts.sort((a, b) => a.time.localeCompare(b.time));
  return pts;
}

function nextUpcomingTime(item, { needTime = false } = {}) {
  // 最早的未过期时间点；needTime=true 时要求带时刻（HH:MM，供提醒用）
  for (const p of allTimePoints(item)) {
    if (!parseLocalTime(p.time)) continue;
    if (timeExpired(p.time)) continue;
    if (needTime && !p.time.slice(11, 16)) continue;
    return p.time;
  }
  return "";
}

function timeBadgeInfo(item) {
  const now = new Date();
  const todayStr = fmtDate(now);
  const dlRaw = typeof item.end === "string" ? item.end.trim() : "";
  const dlDateOnly = isDateOnly(dlRaw);
  const dl = parseLocalTime(dlRaw);
  if (dl) {
    const expired = dlDateOnly ? dlRaw < todayStr : dl.getTime() < now.getTime();
    const diff = dl.getTime() - now.getTime();
    if (expired) {
      // 部分截止：主截止已过但卡片仍有未过的时间点（后续任务/场次），
      // 不算整卡过期（不置灰、不被「隐藏已截止」过滤）
      if (nextUpcomingTime(item)) return { cls: "partial", label: "部分截止", expired: false, time: dl };
      return { cls: "expired", label: "已截止", expired: true, time: dl };
    }
    if (dlDateOnly) {
      if (dlRaw === todayStr) return { cls: "urgent", label: "今天截止", expired: false, time: dl };
      const days = Math.ceil(diff / 86400000);
      if (days <= 3) return { cls: "soon", label: days + " 天后截止", expired: false, time: dl };
      return { cls: "later", label: "截止 " + fmtMonthDay(dl), expired: false, time: dl };
    }
    const minutes = Math.floor(diff / 60000);
    if (minutes < 60) return { cls: "urgent", label: (minutes <= 0 ? "即将截止" : Math.max(minutes, 1) + " 分钟后截止"), expired: false, time: dl };
    if (minutes < 1440) return { cls: "urgent", label: Math.floor(minutes / 60) + " 小时后截止", expired: false, time: dl };
    if (minutes < 4320) return { cls: "soon", label: Math.floor(minutes / 1440) + " 天后截止", expired: false, time: dl };
    return { cls: "later", label: "截止 " + fmtMonthDay(dl), expired: false, time: dl };
  }
  const stRaw = typeof item.start === "string" ? item.start.trim() : "";
  const stDateOnly = isDateOnly(stRaw);
  const st = parseLocalTime(stRaw);
  if (st) {
    const diff = st.getTime() - now.getTime();
    if (stDateOnly) {
      if (stRaw < todayStr) return { cls: "started", label: "已开始", expired: false, time: st };
      if (stRaw === todayStr) return { cls: "today", label: "今天", expired: false, time: st };
      return { cls: "later", label: fmtMonthDay(st), expired: false, time: st };
    }
    if (diff < 0) return { cls: "started", label: "已开始", expired: false, time: st };
    if (st.toDateString() === now.toDateString()) return { cls: "today", label: "今天 " + hhmm(st), expired: false, time: st };
    return { cls: "later", label: fmtMonthDay(st) + " " + hhmm(st), expired: false, time: st };
  }
  return null;
}

function parseExtraTimes(item) {
  // extra_times JSON → [{type, time, label}]；脏数据项丢弃
  if (typeof item.extra_times !== "string" || !item.extra_times) return [];
  try {
    const list = JSON.parse(item.extra_times);
    if (!Array.isArray(list)) return [];
    return list
      .filter(e => e && (e.type === "start" || e.type === "end")
        && typeof e.time === "string" && e.time)
      .map(e => ({ type: e.type, time: e.time, label: typeof e.label === "string" ? e.label : "" }));
  } catch { return []; }
}

function extraTimesHtml(item) {
  // 多时间点徽章：主字段之外的每个时间点各一枚（截止 8月15日·部门宣传视频）
  const list = parseExtraTimes(item);
  if (!list.length) return "";
  const now = new Date();
  const todayStr = fmtDate(now);
  return list.map(e => {
    const d = parseLocalTime(e.time);
    if (!d) return "";
    const dateOnly = isDateOnly(e.time);
    const expired = dateOnly ? e.time < todayStr : d.getTime() < now.getTime();
    const prefix = e.type === "end" ? "截止 " : "开始 ";
    let dayLabel = fmtMonthDay(d);
    if (!dateOnly) dayLabel += " " + hhmm(d);
    const text = prefix + dayLabel + (e.label ? "·" + e.label : "");
    return '<span class="time-badge time-extra ' + (expired ? "expired" : "later")
      + '" title="' + escAttr(text) + '">' + esc(text) + "</span>";
  }).join("");
}

function timeBadgeHtml(item) {
  const b = timeBadgeInfo(item);
  const primary = b ? '<span class="time-badge ' + b.cls + '" title="' + escAttr(b.label) + '">' + esc(b.label) + "</span>" : "";
  return primary + extraTimesHtml(item);
}

// ── 主体时间线 ──
async function openSubjectTimeline(subject, { syncHash: sh = true } = {}) {
  if (!subject) return;
  timeline = { subject: subject, items: [], offset: 0, hasMore: false, count: 0, expandedIds: new Set() };
  $timelineTitle.textContent = subject;
  $timelineList.innerHTML = '<p class=\'text-muted\'>加载中...</p>';
  $timelineLoadMoreWrap.innerHTML = "";
  $timelineModal.classList.remove("hidden");
  syncBodyScrollLock();
  pushModalFocus($timelineModal, { initialFocus: document.getElementById("timeline-close") });
  if (sh) syncHash("push");
  await loadTimelinePage();
}

function closeSubjectTimeline({ syncHash: sh = true } = {}) {
  if (!timeline) return;
  timeline = null;
  $timelineModal.classList.add("hidden");
  syncBodyScrollLock();
  popModalFocus($timelineModal);
  if (sh) { syncHash("push"); fetchData(); } // 时间线内可能做过处理，收敛主列表
}

async function loadTimelinePage() {
  if (!timeline) return;
  try {
    const data = await getJson("/api/subject/items?subject=" + encodeURIComponent(timeline.subject) + "&limit=50&offset=" + timeline.offset);
    if (!timeline) return;
    const items = data.items || [];
    timeline.items = timeline.offset === 0 ? items : timeline.items.concat(items);
    timeline.offset += items.length;
    timeline.count = data.count;
    timeline.hasMore = data.hasMore;
    renderTimelineList();
  } catch (err) {
    console.error("Timeline error:", err);
    $timelineList.innerHTML = '<p class=\'text-muted\'>加载失败</p>';
  }
}

function renderTimelineList() {
  if (!timeline) return;
  if (!timeline.items.length) {
    $timelineList.innerHTML = '<div class=\'ov-empty\'>该主体下暂无未忽略的信息</div>';
    $timelineLoadMoreWrap.innerHTML = "";
    return;
  }
  let html = '<div class="tl-meta">共 ' + timeline.count + " 条记录</div>";
  let lastLabel = "";
  for (const item of timeline.items) {
    const label = dayLabel(itemTime(item));
    if (label && label !== lastLabel) {
      html += '<div class="day-divider"><span>' + esc(label) + "</span></div>";
      lastLabel = label;
    }
    html += renderItemRow(item, { cls: "tl-row", showArticleLink: false });
  }
  $timelineList.innerHTML = html;
  // 恢复展开态
  for (const id of timeline.expandedIds) {
    const row = $timelineList.querySelector('.tl-row[data-id="' + CSS.escape(id) + '"]');
    if (!row) continue;
    const detail = row.querySelector(".ov-detail");
    if (detail) detail.classList.remove("hidden");
  }
  if (timeline.hasMore) {
    $timelineLoadMoreWrap.innerHTML = '<button id="timeline-more-btn" class="load-more-btn" type="button">加载更多</button>';
    document.getElementById("timeline-more-btn").addEventListener("click", loadTimelinePage);
  } else {
    $timelineLoadMoreWrap.innerHTML = "";
  }
}

async function timelineVerify(id, value, row) {
  const prev = row.classList.contains("memo") ? 1 : row.classList.contains("ignored") ? -1 : 0;
  if (prev === value) return;
  try {
    const data = await postVerify(id, value);
    renderNav(data.categories, data.ignoredCount, data.memoCount);
    updateActiveNav();
    if (value === -1) {
      row.style.transition = "opacity 0.25s";
      row.style.opacity = "0";
      setTimeout(() => {
        row.remove();
        if (timeline) timeline.items = timeline.items.filter(i => String(i.id) !== id);
        if (!$timelineList.querySelector(".tl-row")) renderTimelineList();
      }, 250);
    } else {
      row.classList.toggle("memo", value === 1);
      row.classList.remove("ignored");
      syncVerifyButtons(row, value === 1 ? 1 : 0);
    }
  } catch (err) {
    console.error("Timeline verify error:", err);
    showWriteError(err, "操作失败，请重试");
  }
}
