// 启动配置（设置 → 启动配置/插件）面板逻辑回归（Node vm 加载真实 briefdesk/ui/app.js）。
//
// 守十二件事：
// 1. _collectEnvChanges 的布尔分支必须跳过未变化项——此前缺失相等性检查，
//    每次「暂存更改」都会把所有布尔项重写进暂存文件，「没有需要暂存的更改」
//    永不触发，差异计数常驻虚高；
// 2. 分组渲染：未启用插件组默认折叠并在组头标注「未启用」（行内徽章不再
//    重复）；布尔项渲染为开关；已配置（钥匙串）的密钥提供「替换/取消」入口；
//    hidden 标记项（PLUGINS）不渲染进启动配置面板；
// 3. 「保存」按钮的全局合并计数联动（类别/会话/刷新间隔/暂存差异一并计入）。
// 4. 脏检查差异派生：_hasPendingChanges 与保存共用同一 diff 函数——改了
//    又改回、行内动作后的残留不再误问「是否放弃」；类别新增/行内编辑
//    表单打开中（选项 b 保守项）仍视为有未保存修改。
// 5. 插件面板渲染：核心插件无开关（恒启用徽章）、可选插件开关 + 依赖提示。
// 6. 插件开关草稿：依赖/互斥阻止并提示（不隐式改其它插件），通过后仅更新
//    本插件草稿态；_pluginChanges 把草稿 diff 成单个 PLUGINS JSON 值。
// 7. 行内动作（恢复默认/密钥写清）行级贴片：不整面重载 loadEnvConfig——
//    整面重载会丢其它行的未暂存编辑、「插件」面板开关草稿与搜索过滤态。
// 8. 无运行值条目（未装配插件不下发 current）不得产生假差异，且仍可预配置；
//    select 的当前值不在选项内时必须渲染为选中项。
// 9. 插件预期未知（enabled===null）不得折进空集合，恢复出口按钮随坏值显隐。
// 10-11. 恢复出口按钮：点击即一次 PUT 双 null 原子清除；取消确认不发请求、
//        失败逐条明示并复位按钮。
// 12. 密钥行「取消」是纯前端态还原：不发请求、不整面重绘、不碰其它行。
//
// 数据一律虚构（见 AGENTS.md）。

import assert from "node:assert/strict";
import vm from "node:vm";

import { loadAppJs, makeElement } from "./ui_harness.mjs";

const { sandbox, getElement } = loadAppJs();

// setupEvents 挂在 DOMContentLoaded 回调里，vm 永远不触发——需要按钮点击流的
// 用例手动执行绑定（幂等性由各 listener 只挂一次保证）。
sandbox.bindSettingsFormEvents();

// envData 是 app.js 顶层 let（全局词法绑定，不在 globalThis 上），
// 但同一 context 的后续 script 可以对它赋值——借此注入测试夹具。
function setEnvData(data) {
  vm.runInContext(`envData = ${JSON.stringify(data)};`, sandbox);
}

// 构造 _collectEnvChanges 可检索的行桩：dataset.envKey 定位 + 按需的控件桩。
function makeRow(key, { checkbox = null, control = null, text = "" } = {}) {
  const row = makeElement();
  row.dataset.envKey = key;
  row.textContent = text;
  row.querySelector = (sel) => {
    if (sel === 'input[type="checkbox"]') return checkbox;
    if (sel === "[data-env-key]") return control;
    return null;
  };
  return row;
}

// ── 1. 布尔差异检查：未变化项不算差异，变化项产出 "true"/"false" ──
setEnvData({
  filePath: "C:/tmp/settings.env",
  pluginOptions: [],
  items: [
    { key: "CORE_FLAG", type: "boolean", label: "核心开关", plugin: "", staged: null, current: true },
    { key: "ALPHA_FLAG", type: "boolean", label: "插件开关", plugin: "", staged: null, current: false },
  ],
  secrets: [],
});
{
  const rows = [
    makeRow("CORE_FLAG", { checkbox: { checked: true } }),   // 与 current 一致 → 应跳过
    makeRow("ALPHA_FLAG", { checkbox: { checked: true } }),  // current=false → 差异
  ];
  getElement("env-items").querySelectorAll = () => rows;
  assert.deepEqual(
    JSON.parse(JSON.stringify(sandbox._collectEnvChanges())),
    { ALPHA_FLAG: "true" },
    "未变化的布尔项不应进入差异集",
  );

  rows[1].querySelector('input[type="checkbox"]').checked = false;
  assert.deepEqual(
    Object.keys(sandbox._collectEnvChanges()),
    [],
    "全部未变化时差异集应为空（「没有需要暂存的更改」可触发）",
  );
}

// ── 2. 保存按钮联动：差异出现时文案带计数，归零后还原为「保存」──
// （统一保存语义下一次点击提交全部草稿，计数与实际提交项一致）
{
  const rows = [
    makeRow("CORE_FLAG", { checkbox: { checked: true } }),
    makeRow("ALPHA_FLAG", { checkbox: { checked: false } }), // current=false → 无差异
  ];
  getElement("env-items").querySelectorAll = () => rows;
  const saveEl = getElement("settings-save");
  sandbox._updateSaveButton();
  assert.equal(saveEl.textContent, "保存", "无差异时应显示纯「保存」");

  rows[1].querySelector('input[type="checkbox"]').checked = true;
  sandbox._updateSaveButton();
  assert.equal(saveEl.textContent, "保存（1 项）", "有差异时应显示差异数");
}

// ── 3. 分组渲染：折叠、组头徽章、行内徽章去重、布尔开关 ──
setEnvData({
  filePath: "C:/tmp/settings.env",
  pluginOptions: ["alpha"],
  items: [
    { key: "CORE_FLAG", type: "boolean", label: "核心开关", plugin: "", staged: null, current: true },
    { key: "ALPHA_MODE", type: "boolean", label: "Alpha 开关", plugin: "alpha", staged: null, current: false, pluginStatus: "disabled" },
  ],
  secrets: [],
});
sandbox.renderEnvConfig();
{
  const html = getElement("env-items").innerHTML;
  assert.ok(html.includes('data-env-default-open="1"'), "core 组应默认展开");
  assert.ok(html.includes('data-env-default-open="0"'), "未启用插件组应默认折叠");
  assert.ok(html.includes('<summary class="env-group-head">'), "配置组应为 details 折叠结构（summary 挂组头类以启用 flex 并去除 UA 标记）");
  assert.ok(html.includes('<span class="env-badge">未启用</span>'), "未启用组应在组头标注");
  assert.ok(!html.includes("插件未启用"), "组头已标注时行内不应重复徽章");
  assert.ok(html.includes('class="env-switch"'), "布尔项应渲染为开关");
}

// ── 4. 密钥渲染：钥匙串已配置给「替换」入口且藏起输入框 ──
setEnvData({
  filePath: "C:/tmp/settings.env",
  pluginOptions: [],
  items: [],
  secrets: [
    { name: "ALPHA_TOKEN", label: "Alpha 令牌", plugin: "", configured: true, keyringConfigured: true },
    { name: "BETA_KEY", label: "Beta 密钥", plugin: "", configured: false },
  ],
});
sandbox.renderEnvConfig();
{
  const html = getElement("env-secrets").innerHTML;
  assert.ok(html.includes('data-sec-replace="ALPHA_TOKEN"'), "已配置密钥应有「替换」入口");
  assert.ok(html.includes('data-sec-clear="ALPHA_TOKEN"'), "已配置密钥应有「清除」");
  // 「替换/清除」与输入框行内的「保存/取消」同款轮廓按钮（行头右置与
  // 防平分推力的对齐规则按该类名生效）
  assert.ok(html.includes('class="settings-outline-btn" data-sec-replace="ALPHA_TOKEN"'), "「替换」应与「保存/取消」同款轮廓按钮");
  assert.ok(html.includes('class="settings-outline-btn" data-sec-clear="ALPHA_TOKEN"'), "「清除」应与「保存/取消」同款轮廓按钮");
  assert.ok(html.includes('class="env-secret-input hidden"'), "已配置密钥的输入框应藏起");
  assert.ok(html.includes('class="env-secret-input">'), "未配置密钥的输入框应直接可见");
  assert.ok(!html.includes('data-sec-replace="BETA_KEY"'), "未配置密钥无需「替换」入口");
  // 「取消」只属于钥匙串托管行：它还原的是「替换」展开态；非托管行的
  // 输入框是常驻配置入口，收起就没有配置门路了
  const replaceIdx = html.indexOf('data-sec-replace="ALPHA_TOKEN"');
  const cancelIdx = html.indexOf('data-sec-cancel="ALPHA_TOKEN"');
  assert.ok(cancelIdx !== -1, "钥匙串托管密钥应有「取消」");
  assert.ok(cancelIdx > replaceIdx, "「取消」应在「替换」之后渲染（输入框行内、保存旁）");
  assert.ok(html.indexOf('data-sec-set="ALPHA_TOKEN"') < cancelIdx, "「取消」应与「保存」同在输入框行内");
  assert.ok(!html.includes('data-sec-cancel="BETA_KEY"'), "非钥匙串密钥不应有「取消」");
}

// ── 5. 搜索过滤：行级显隐、组级整组显隐、details 组自动展开/还原 ──
{
  // instanceof 判定发生在 vm realm：类与实例都必须在该 realm 内创建
  vm.runInContext("globalThis.HTMLDetailsElement = class HTMLDetailsElement {};", sandbox);
  const Details = sandbox.HTMLDetailsElement;

  const hitRow = makeRow("ALPHA_MODE", { text: "Alpha 开关 提示一" });
  const missRow = makeRow("BETA_MODE", { text: "Beta 开关 提示二" });
  const hitGroup = new Details();
  hitGroup.classList = makeElement().classList;
  hitGroup.dataset = { envDefaultOpen: "0" };
  hitGroup.querySelectorAll = () => [hitRow];
  const missGroup = new Details();
  missGroup.classList = makeElement().classList;
  missGroup.dataset = { envDefaultOpen: "1" };
  missGroup.querySelectorAll = () => [missRow];

  getElement("env-items").querySelectorAll = (sel) =>
    sel === ".env-group" ? [hitGroup, missGroup] : [];
  getElement("env-secrets").querySelectorAll = () => [];

  const filterEl = getElement("env-filter");
  filterEl.value = "alpha";
  sandbox._applyEnvFilter();
  assert.equal(hitRow.classList.contains("hidden"), false, "命中行应可见");
  assert.equal(missRow.classList.contains("hidden"), true, "未命中行应隐藏");
  assert.equal(hitGroup.classList.contains("hidden"), false, "有命中的组应可见");
  assert.equal(hitGroup.open, true, "过滤时应自动展开命中组");
  assert.equal(missGroup.classList.contains("hidden"), true, "无命中的组应整组隐藏");

  filterEl.value = "";
  sandbox._applyEnvFilter();
  assert.equal(hitRow.classList.contains("hidden"), false, "清空后全部行可见");
  assert.equal(missRow.classList.contains("hidden"), false, "清空后全部行可见");
  assert.equal(hitGroup.open, false, "清空后按默认展开态还原（该组默认折叠）");
  assert.equal(missGroup.open, true, "清空后按默认展开态还原（该组默认展开）");
}

// ── 6. 脏检查差异派生：_hasPendingChanges 按五类草稿源的真实差异判定 ──
// 与保存路径共用同一 diff 函数：改了又改回/行内动作后的残留不再误报；
// 选项 b 保守项：类别新增/行内编辑表单打开中即视为有未保存修改。
{
  // 类别/会话草稿源注入（app.js 顶层 let，同一 context 的后续 script 可赋值）
  const catRow = { key: "c1", id: 7, name: "类别甲", prompt: "p", color: "#111111", enabled: 1, item_count: 0 };
  vm.runInContext(
    `catDraft = [${JSON.stringify(catRow)}]; catOriginal = [${JSON.stringify(catRow)}];`
      + `catDeleted = []; sessionOriginal = [{ source: "qq", session_id: "123", enabled: 0 }];`,
    sandbox,
  );
  const cb = { checked: false, dataset: { source: "qq", sessionId: "123" } };
  getElement("session-list").querySelectorAll = () => [cb];

  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      { key: "ALPHA_KEY", type: "text", label: "Alpha 项", plugin: "", staged: null, current: "base" },
    ],
    secrets: [],
    plugins: [
      { name: "weflow", version: "1.0.0", dependencies: [], conflicts: [], core: false, enabled: false, status: "disabled", reason: "" },
    ],
  });
  sandbox._pluginSets();
  const rows = [makeRow("ALPHA_KEY", { control: { value: "base" } })];
  getElement("env-items").querySelectorAll = () => rows;
  const refreshEl = getElement("refresh-interval");
  refreshEl.value = vm.runInContext("String(refreshIntervalSec)", sandbox);

  // harness 的 document.querySelector 恒返回真值元素，会让 _inlineEditorOpen
  // 恒真——本段专用桩化：行内编辑表默认收起，选项 b 断言时再模拟打开
  const realQuery = sandbox.document.querySelector;
  const editorSel = ".cat-edit-form:not(.hidden), #cat-add-form:not(.hidden)";
  sandbox.document.querySelector = (sel) => (sel === editorSel ? null : realQuery(sel));

  assert.equal(sandbox._hasPendingChanges(), false, "初始无草稿不脏");

  // env 输入：改了又改回 → 不脏（旧「任一事件即置位」布尔机制会误报）
  rows[0].querySelector("[data-env-key]").value = "changed";
  assert.ok(sandbox._hasPendingChanges(), "env 真实差异 → 脏");
  rows[0].querySelector("[data-env-key]").value = "base";
  assert.equal(sandbox._hasPendingChanges(), false, "env 改回原值 → 不脏");

  // 插件开关：拨开再拨回 → 不脏
  sandbox._onPluginToggle("weflow", true, { checked: false });
  assert.ok(sandbox._hasPendingChanges(), "插件草稿 → 脏");
  sandbox._onPluginToggle("weflow", false, { checked: true });
  assert.equal(sandbox._hasPendingChanges(), false, "插件拨回 → 不脏");

  // 类别：改名后改回 → 不脏
  vm.runInContext("catDraft[0].name = '类别乙'", sandbox);
  assert.ok(sandbox._hasPendingChanges(), "类别真实差异 → 脏");
  vm.runInContext("catDraft[0].name = '类别甲'", sandbox);
  assert.equal(sandbox._hasPendingChanges(), false, "类别改回 → 不脏");

  // 会话勾选：翻转后翻回 → 不脏
  cb.checked = true;
  assert.ok(sandbox._hasPendingChanges(), "会话勾选真实差异 → 脏");
  cb.checked = false;
  assert.equal(sandbox._hasPendingChanges(), false, "会话勾选改回 → 不脏");

  // 刷新间隔：改了又改回 → 不脏
  refreshEl.value = "999";
  assert.ok(sandbox._hasPendingChanges(), "刷新间隔真实差异 → 脏");
  refreshEl.value = vm.runInContext("String(refreshIntervalSec)", sandbox);
  assert.equal(sandbox._hasPendingChanges(), false, "刷新间隔改回 → 不脏");

  // 选项 b 保守项：行内编辑表单打开中 → 脏（未确认输入不进保存链路，但
  // 静默丢弃半截输入属可避免错误，宁多问一次）
  sandbox.document.querySelector = (sel) => (sel === editorSel ? makeElement() : realQuery(sel));
  assert.ok(sandbox._hasPendingChanges(), "行内编辑表单打开中 → 脏（选项 b）");
  // 段尾保持「编辑态收起」桩（还原 harness 默认会让 _inlineEditorOpen 恒真）
  sandbox.document.querySelector = (sel) => (sel === editorSel ? null : realQuery(sel));
  assert.equal(sandbox._hasPendingChanges(), false, "表单收起后恢复按真实差异判定");
}

// ── 7. hidden 标记项（PLUGINS）不渲染进启动配置面板（由插件面板编辑）──
setEnvData({
  filePath: "C:/tmp/settings.env",
  pluginOptions: [],
  items: [
    { key: "PLUGINS", type: "multi", label: "启用的可选插件", plugin: "", staged: null, current: [], hidden: true },
    { key: "OTHER_KEY", type: "text", label: "普通项", plugin: "", staged: null, current: "x" },
  ],
  secrets: [],
});
sandbox.renderEnvConfig();
{
  const html = getElement("env-items").innerHTML;
  assert.ok(!html.includes('data-env-key="PLUGINS"'), "hidden 项（PLUGINS）不应渲染进启动配置面板");
  assert.ok(html.includes('data-env-key="OTHER_KEY"'), "未标记 hidden 的项照常渲染");
}

// ── 8/9 共用夹具：核心行无开关、可选行开关 + 依赖提示；开关草稿校验 ──
setEnvData({
  filePath: "C:/tmp/settings.env",
  pluginOptions: [],
  items: [],
  secrets: [],
  plugins: [
    { name: "ai_provider", version: "1.0.0", dependencies: [], conflicts: [], core: true, enabled: true, status: "loaded", reason: "" },
    { name: "coresink", version: "1.0.0", dependencies: ["weflow"], conflicts: [], core: true, enabled: true, status: "loaded", reason: "" },
    { name: "pending", version: "1.0.0", dependencies: [], conflicts: [], core: false, enabled: false, status: "discovered", reason: "" },
    { name: "weflow", version: "1.0.0", dependencies: [], conflicts: ["weflow-legacy"], core: false, enabled: true, status: "loaded", reason: "" },
    { name: "weflow-legacy", version: "1.0.0", dependencies: [], conflicts: ["weflow"], core: false, enabled: false, status: "disabled", reason: "未启用：在 PLUGINS 中列出或经「插件」面板开关即可启用" },
    { name: "qqflow", version: "1.0.1", dependencies: [], conflicts: [], core: false, enabled: false, status: "disabled", reason: "" },
    { name: "stage", version: "1.0.0", dependencies: ["src"], conflicts: [], core: false, enabled: false, status: "disabled", reason: "" },
    { name: "src", version: "1.0.0", dependencies: [], conflicts: [], core: false, enabled: false, status: "disabled", reason: "" },
    { name: "dependent", version: "1.0.0", dependencies: ["weflow"], conflicts: [], core: false, enabled: true, status: "loaded", reason: "" },
  ],
});
sandbox._pluginSets();
sandbox.renderPluginToggles();
{
  const html = getElement("plugins-list").innerHTML;
  assert.ok(html.includes("核心插件（始终启用）"), "核心分组标题应渲染");
  assert.ok(html.includes("核心 · 始终启用"), "核心插件应带恒启用徽章");
  assert.ok(!html.includes('data-plugin-toggle="ai_provider"'), "核心插件不应渲染开关");
  assert.ok(html.includes('data-plugin-toggle="weflow" checked'), "已启用可选插件开关应为勾选态");
  assert.ok(html.includes('data-plugin-toggle="qqflow"'), "禁用可选插件也渲染开关");
  assert.ok(html.includes("依赖："), "依赖提示应渲染");
  assert.ok(html.includes("未装配"), "discovered 状态应映射为中文「未装配」（warn 色而非红色不可用）");
  assert.ok(!html.includes("重启后启用"), "未改草稿时不应有草稿徽章");
  assert.ok(!html.includes("未启用任何可选插件"), "有已启用可选插件时不应显示空态引导");
}

// ── 7b. 无可选插件启用 → 面板顶部空态引导（零源降级最常见成因） ──
// 注意：envData/_pluginSets 是后续用例共享的可变状态，本块结束前恢复原夹具。
{
  const savedEnv = vm.runInContext("envData", sandbox);
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [],
    secrets: [],
    plugins: [
      { name: "ai_provider", version: "1.0.0", dependencies: [], conflicts: [], core: true, enabled: true, status: "loaded", reason: "" },
      { name: "weflow", version: "1.0.0", dependencies: [], conflicts: ["weflow-legacy"], core: false, enabled: false, status: "disabled", reason: "未启用" },
      { name: "qqflow", version: "1.0.1", dependencies: [], conflicts: [], core: false, enabled: false, status: "disabled", reason: "未启用" },
    ],
  });
  sandbox._pluginSets();
  sandbox.renderPluginToggles();
  const html = getElement("plugins-list").innerHTML;
  assert.ok(html.includes("未启用任何可选插件"), "全可选禁用时应显示空态引导");
  assert.ok(html.includes("启用至少一个消息源"), "引导应指向启用消息源");
  assert.ok(html.includes("重启应用生效"), "引导应说明重启生效");
  vm.runInContext(`envData = ${JSON.stringify(savedEnv)};`, sandbox);
  sandbox._pluginSets();
}

// ── 8a. PLUGINS 被更高层压住（env / 项目 .env）→ 顶部警示 + 开关置灰 ──
// 来源链 env > 项目 .env > 暂存 > 默认；被压住时面板开关写入的是暂存文件，
// 重启不生效。开关仍渲染（保留核对当前生效组合的入口），但置灰。
{
  const savedEnv = vm.runInContext("envData", sandbox);
  const base = {
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [],
    secrets: [],
    plugins: [
      { name: "ai_provider", version: "1.0.0", dependencies: [], conflicts: [], core: true, enabled: true, status: "loaded", reason: "" },
      { name: "weflow", version: "1.0.0", dependencies: [], conflicts: ["weflow-legacy"], core: false, enabled: false, status: "disabled", reason: "未启用" },
    ],
  };

  setEnvData({ ...base, pluginsSource: "env", pluginsOverridden: true });
  sandbox._pluginSets();
  sandbox.renderPluginToggles();
  let html = getElement("plugins-list").innerHTML;
  assert.ok(html.includes("PLUGINS 当前由「环境变量」控制"), "env 来源应显示覆盖警示");
  assert.ok(html.includes("重启后不会生效"), "警示应说明开关不生效");
  assert.ok(html.includes('data-plugin-toggle="weflow"'), "被覆盖时开关仍渲染（可核对生效组合）");
  assert.ok(html.includes("disabled"), "被 env 覆盖时开关置灰");

  setEnvData({ ...base, pluginsSource: "dotenv", pluginsOverridden: true });
  sandbox._pluginSets();
  sandbox.renderPluginToggles();
  html = getElement("plugins-list").innerHTML;
  assert.ok(html.includes("PLUGINS 当前由「项目 .env」控制"), "项目 .env 高于暂存：同样警示");
  assert.ok(html.includes("disabled"), "被项目 .env 覆盖时开关置灰");

  setEnvData({ ...base, pluginsSource: "override" });
  sandbox._pluginSets();
  sandbox.renderPluginToggles();
  html = getElement("plugins-list").innerHTML;
  assert.ok(!html.includes("PLUGINS 当前由"), "暂存来源不显示覆盖警示");
  assert.ok(!html.includes("disabled"), "暂存来源下开关可用");

  vm.runInContext(`envData = ${JSON.stringify(savedEnv)};`, sandbox);
  sandbox._pluginSets();
}

// ── 9. 插件开关草稿：阻止并提示 + 通过后仅改本插件 + PLUGINS 差异 ──
{
  const toasts = [];
  sandbox.showToast = (msg) => toasts.push(msg);
  getElement("env-items").querySelectorAll = () => []; // 成功路径联动 _updateSaveButton 用

  // 互斥阻止：weflow 已启用，启用 weflow-legacy 被拒
  const blockedInput = { checked: false };
  sandbox._onPluginToggle("weflow-legacy", true, blockedInput);
  assert.equal(blockedInput.checked, false, "被拒后开关应回弹");
  assert.equal(toasts.length, 1, "被拒应提示一次");
  assert.ok(toasts[0].includes("互斥"), "互斥提示应说明原因");
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox._pluginChanges())), {}, "被拒不改草稿（差异仍为空）");

  // 缺依赖阻止：stage 依赖 src（未启用）
  sandbox._onPluginToggle("stage", true, { checked: true });
  assert.ok(toasts.at(-1).includes("需先启用 src"), "缺依赖应提示先启用什么");
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox._pluginChanges())), {}, "缺依赖不改草稿");

  // 禁用被下游阻止：weflow 被启用中的可选插件 dependent 依赖，
  // 且被核心插件 coresink 依赖——两类下游都点名
  sandbox._onPluginToggle("weflow", false, { checked: true });
  assert.ok(toasts.at(-1).includes("核心插件 coresink 依赖它"), "核心下游应单独点名");
  assert.ok(toasts.at(-1).includes("请先禁用 dependent"), "可选下游应提示先禁用");
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox._pluginChanges())), {}, "禁用被阻不改草稿");

  // 通过：启用无冲突无依赖的 qqflow → 草稿 diff 成单个 PLUGINS JSON
  sandbox._onPluginToggle("qqflow", true, { checked: false });
  assert.deepEqual(
    JSON.parse(JSON.stringify(sandbox._pluginChanges())),
    { PLUGINS: JSON.stringify(["dependent", "qqflow", "weflow"]) },
    "草稿应 diff 成排序稳定的 PLUGINS 期望列表",
  );
  const html = getElement("plugins-list").innerHTML;
  assert.ok(html.includes("重启后启用"), "草稿变更应显示「重启后启用」徽章");

  // 回退草稿：再次关闭 qqflow → 与基准一致，差异清空
  sandbox._onPluginToggle("qqflow", false, { checked: true });
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox._pluginChanges())), {}, "草稿回退后差异应清空");
}

// ── 10. 行内动作行级贴片：不整面重载（保住插件草稿），只更新受影响行 ──
{
  // 行桩：outerHTML 赋值记录（makeElement 无该属性，defineProperty 捕获）
  const rowStub = makeElement();
  let rowHtml = "";
  Object.defineProperty(rowStub, "outerHTML", {
    set(v) { rowHtml = v; },
    get() { return rowHtml; },
  });

  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      { key: "ALPHA_KEY", type: "text", label: "Alpha 项", plugin: "", staged: "old", current: "base", source: "override" },
    ],
    secrets: [],
    plugins: [
      { name: "weflow", version: "1.0.0", dependencies: [], conflicts: [], core: false, enabled: false, status: "disabled", reason: "" },
    ],
  });
  sandbox._pluginSets();
  sandbox.renderPluginToggles();

  const realQuery = sandbox.document.querySelector;
  sandbox.document.querySelector = (sel) =>
    sel === '#env-items .env-row[data-env-key="ALPHA_KEY"]' ? rowStub : realQuery(sel);
  const filterCalls = [];
  const realFilter = sandbox._applyEnvFilter;
  sandbox._applyEnvFilter = () => { filterCalls.push(1); realFilter(); };
  const loadCalls = [];
  const realLoad = sandbox.loadEnvConfig;
  sandbox.loadEnvConfig = () => { loadCalls.push(1); return realLoad(); };
  // harness 无 fetch 桩：供 reqJson 走通成功路径
  sandbox.fetch = async () => ({
    ok: true,
    json: async () => ({ ok: true, items: { ALPHA_KEY: { staged: null, source: "default" } } }),
  });

  // 前置：拨一个插件开关制造草稿
  sandbox._onPluginToggle("weflow", true, { checked: false });
  assert.deepEqual(
    JSON.parse(JSON.stringify(sandbox._pluginChanges())),
    { PLUGINS: JSON.stringify(["weflow"]) },
    "前置：插件草稿已建立",
  );

  await sandbox.restoreEnvKey("ALPHA_KEY");

  assert.equal(loadCalls.length, 0, "行内恢复默认不应整面重载 loadEnvConfig");
  assert.deepEqual(
    JSON.parse(JSON.stringify(sandbox._pluginChanges())),
    { PLUGINS: JSON.stringify(["weflow"]) },
    "行内动作后「插件」面板开关草稿应保留",
  );
  assert.ok(rowHtml.includes('data-env-key="ALPHA_KEY"'), "受影响行应被重绘");
  assert.ok(!rowHtml.includes("恢复默认"), "恢复后该行不应再有「恢复默认」按钮（staged 已清）");
  assert.ok(filterCalls.length > 0, "贴片后应重放搜索过滤");

  sandbox.document.querySelector = realQuery;
  sandbox._applyEnvFilter = realFilter;
  sandbox.loadEnvConfig = realLoad;
  delete sandbox.fetch;
}

// ── 11. 密钥行贴片：两布尔更新 + 按 data-sec-name 定位重绘 ──
{
  const secRow = makeElement();
  let secHtml = "";
  Object.defineProperty(secRow, "outerHTML", {
    set(v) { secHtml = v; },
    get() { return ""; },
  });

  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [],
    secrets: [
      { name: "ALPHA_TOKEN", label: "Alpha 令牌", plugin: "", configured: false, keyringConfigured: false },
    ],
    plugins: [],
  });

  const realQuery = sandbox.document.querySelector;
  sandbox.document.querySelector = (sel) =>
    sel === '#env-secrets .env-row[data-sec-name="ALPHA_TOKEN"]' ? secRow : realQuery(sel);
  sandbox._patchSecretRow("ALPHA_TOKEN", { configured: true, keyringConfigured: true });
  assert.ok(secHtml.includes('data-sec-name="ALPHA_TOKEN"'), "密钥行应按 data-sec-name 重绘");
  assert.ok(secHtml.includes("已配置（钥匙串）"), "写入后应显示钥匙串已配置徽章");

  secHtml = "";
  sandbox._patchSecretRow("ALPHA_TOKEN", { configured: false, keyringConfigured: false });
  assert.ok(!secHtml.includes("已配置"), "清除后不应再显示已配置徽章");
  assert.ok(!secHtml.includes("data-sec-replace"), "未托管行不应有「替换」入口");

  sandbox.document.querySelector = realQuery;
}

// ── 12. 保存按钮合并计数：env 差异 + 插件草稿一并计入（与合并提交一致） ──
{
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      { key: "CORE_FLAG", type: "boolean", label: "核心开关", plugin: "", staged: null, current: false },
    ],
    secrets: [],
    plugins: [
      { name: "weflow", version: "1.0.0", dependencies: [], conflicts: [], core: false, enabled: false, status: "disabled", reason: "" },
    ],
  });
  sandbox._pluginSets();
  sandbox.renderPluginToggles();
  const rows = [makeRow("CORE_FLAG", { checkbox: { checked: true } })]; // current=false → env 差异 1 项
  getElement("env-items").querySelectorAll = () => rows;
  const saveEl = getElement("settings-save");

  sandbox._updateSaveButton();
  assert.equal(saveEl.textContent, "保存（1 项）", "仅 env 差异 → 1 项");

  // 拨一个插件开关：成功路径内部会联动刷新保存按钮
  sandbox._onPluginToggle("weflow", true, { checked: false });
  assert.equal(saveEl.textContent, "保存（2 项）", "env 差异 + 插件草稿应合并计数（与统一保存提交口径一致）");

  // 草稿回退 → 计数回落到仅 env 差异
  sandbox._onPluginToggle("weflow", false, { checked: true });
  assert.equal(saveEl.textContent, "保存（1 项）", "插件草稿回退后计数回落");
}

// ── 13. 统一保存：一次点击提交全部草稿（暂存 PUT + 类别 ops 同一次生效）──
{
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      { key: "ALPHA_KEY", type: "text", label: "Alpha 项", plugin: "", staged: null, current: "base" },
    ],
    secrets: [],
    plugins: [],
  });
  sandbox._pluginSets();
  const rows = [makeRow("ALPHA_KEY", { control: { value: "changed" } })];
  getElement("env-items").querySelectorAll = () => rows;
  // 类别草稿：名字与基线不同 → 一个 update op
  vm.runInContext(
    `catDraft = [{ key: "c1", id: 7, name: "类别乙", prompt: "p", color: "#111111", enabled: 1, item_count: 0 }];`
      + `catOriginal = [{ key: "c1", id: 7, name: "类别甲", prompt: "p", color: "#111111", enabled: 1, item_count: 0 }];`
      + `catDeleted = []; sessionOriginal = [];`,
    sandbox,
  );
  getElement("session-list").querySelectorAll = () => [];

  const calls = [];
  sandbox.fetch = async (url, opts = {}) => {
    calls.push({ url: String(url), method: opts.method || "GET" });
    if (url === "/api/settings/env" && (opts.method || "GET") === "PUT") {
      return { ok: true, json: async () => ({ ok: true, items: {} }) };
    }
    if (url === "/api/status") return { ok: true, json: async () => ({ syncing: false }) };
    if (String(url).startsWith("/api/categories/")) return { ok: true, json: async () => ({}) };
    return { ok: false, status: 404, json: async () => ({}) };
  };
  const toasts = [];
  sandbox.showToast = (msg) => toasts.push(msg);
  sandbox.startRefreshTimer = () => {};
  sandbox.fetchData = () => {};

  await sandbox.saveAllSettings();

  assert.ok(
    calls.some(c => c.url === "/api/settings/env" && c.method === "PUT"),
    "暂存差异应提交（旧面板分流下类别面板点保存不会提交暂存）",
  );
  assert.ok(
    calls.some(c => c.url.includes("/api/categories/7/update")),
    "类别 ops 应同一次点击提交",
  );
  assert.ok(
    getElement("settings-modal").classList.contains("hidden"),
    "双改共存保存成功后应关闭弹窗",
  );
  assert.ok(toasts.some(t => t.includes("已暂存")), "双改共存应同时提示暂存待重启");

  // 皆无更改：静默关闭（「保存」即完成键，不再 toast「没有需要暂存的更改」）
  rows[0].querySelector("[data-env-key]").value = "base";
  vm.runInContext("catDraft[0].name = '类别甲'", sandbox);
  const realQuery13 = sandbox.document.querySelector;
  sandbox.document.querySelector = (sel) =>
    sel === ".cat-edit-form:not(.hidden), #cat-add-form:not(.hidden)" ? null : realQuery13(sel);
  calls.length = 0;
  const modalEl = getElement("settings-modal");
  modalEl.classList.remove("hidden");
  await sandbox.saveAllSettings();
  assert.equal(modalEl.classList.contains("hidden"), true, "皆无更改时点保存应静默关闭");
  assert.deepEqual(calls.filter(c => c.method === "PUT" || c.url.includes("/api/categories")), [],
    "皆无更改时不应发出任何提交请求");
  sandbox.document.querySelector = realQuery13;
}

// ── 14. 中止路径：暂存成功遇名称冲突仍需明示；警示确认取消不发 PUT ──
{
  // 夹具：env 一项差异 + 类别「改名甲→乙」撞「新建乙」（名称冲突 → ops = null）
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      { key: "ALPHA_KEY", type: "text", label: "Alpha 项", plugin: "", staged: null, current: "base" },
    ],
    secrets: [],
    plugins: [],
  });
  sandbox._pluginSets();
  const rows = [makeRow("ALPHA_KEY", { control: { value: "changed" } })];
  getElement("env-items").querySelectorAll = () => rows;
  vm.runInContext(
    `catDraft = [{ key: "c1", id: 7, name: "类别乙", prompt: "p", color: "#111111", enabled: 1, item_count: 0 },`
      + `{ key: "n1", id: null, name: "类别乙", prompt: "", color: "#6B7280", enabled: 1, item_count: 0 }];`
      + `catOriginal = [{ key: "c1", id: 7, name: "类别甲", prompt: "p", color: "#111111", enabled: 1, item_count: 0 }];`
      + `catDeleted = []; sessionOriginal = [];`,
    sandbox,
  );
  getElement("session-list").querySelectorAll = () => [];

  const calls = [];
  sandbox.fetch = async (url, opts = {}) => {
    calls.push({ url: String(url), method: opts.method || "GET" });
    if (url === "/api/settings/env" && (opts.method || "GET") === "PUT") {
      return { ok: true, json: async () => ({ ok: true, items: {} }) };
    }
    // 名称冲突中止后的 loadEnvConfig 重载
    if (url === "/api/settings/env") {
      return {
        ok: true,
        json: async () => ({ ok: true, filePath: "C:/tmp/settings.env", items: [], secrets: [], plugins: [], pluginOptions: [] }),
      };
    }
    if (url === "/api/status") return { ok: true, json: async () => ({ syncing: false }) };
    return { ok: false, status: 404, json: async () => ({}) };
  };
  const toasts = [];
  sandbox.showToast = (msg) => toasts.push(msg);
  sandbox.startRefreshTimer = () => {};
  sandbox.fetchData = () => {};
  const modalEl = getElement("settings-modal");
  modalEl.classList.remove("hidden");

  await sandbox.saveAllSettings();

  assert.ok(calls.some(c => c.url === "/api/settings/env" && c.method === "PUT"), "暂存应已提交");
  assert.ok(!calls.some(c => String(c.url).startsWith("/api/categories")),
    "名称冲突中止时类别 ops 不应执行");
  assert.ok(toasts.some(t => t.includes("类别名称冲突")), "名称冲突应有提示");
  assert.ok(toasts.some(t => t.includes("已暂存")), "中止时已提交的暂存仍应明示（不因中止被吞掉）");
  assert.equal(modalEl.classList.contains("hidden"), false, "中止时弹窗应保留");

  // 警示确认取消 → aborted：confirm 返回 false 时不发 PUT
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      { key: "SERVER_PORT", type: "number", label: "服务端口", plugin: "", staged: null, current: 3000, warn: "重启后访问地址将变为新端口" },
    ],
    secrets: [],
    plugins: [],
  });
  sandbox._pluginSets();
  getElement("env-items").querySelectorAll = () => [makeRow("SERVER_PORT", { control: { value: "3001" } })];
  const realConfirm = sandbox.confirm;
  let confirmAsked = false;
  sandbox.confirm = () => { confirmAsked = true; return false; };
  calls.length = 0;
  assert.equal(await sandbox.stagePendingEnvChanges(), "aborted", "警示确认取消应返回 aborted");
  assert.ok(confirmAsked, "含 warn 项的暂存应先弹确认");
  assert.ok(!calls.some(c => c.method === "PUT"), "确认取消后不应发 PUT");
  delete sandbox.confirm;
}

// ── 12. 覆盖态渲染：草稿被更高层压住时报覆盖来源，未装配插件报「无运行值」 ──
setEnvData({
  filePath: "C:/tmp/settings.env",
  pluginOptions: [],
  items: [
    {
      key: "LOG_LEVEL", type: "select", label: "日志级别", plugin: "", staged: "DEBUG",
      current: "INFO", source: "default", overridden: true, override_source: "dotenv",
      override_value: "INFO", expected_value: "INFO", expected_source: "dotenv",
      expectedAvailable: true, expectedError: "", running: true,
    },
    {
      key: "SERVER_PORT", type: "number", label: "服务端口", plugin: "", staged: null,
      current: 3000, source: "default", overridden: false, override_source: null,
      override_value: null, expected_value: 3000, expected_source: "default",
      expectedAvailable: true, expectedError: "", running: true,
    },
    {
      key: "WEFLOW_API_BASE", type: "text", label: "weflow API 基址", plugin: "weflow",
      pluginStatus: "disabled", staged: null, source: null, overridden: false,
      override_source: null, override_value: null, expected_value: "http://127.0.0.1:5033",
      expected_source: "default", expectedAvailable: true, expectedError: "", running: false,
    },
  ],
  secrets: [],
});
{
  const [overridden, plain, notRunning] = vm.runInContext("envData.items", sandbox);
  const overriddenHtml = sandbox._envRowHtml(overridden, false);
  assert.ok(overriddenHtml.includes("已被「项目 .env」覆盖"), "被覆盖的草稿必须标注覆盖来源");
  assert.ok(overriddenHtml.includes("实际生效：INFO"), "被覆盖时必须显示实际生效值");
  assert.ok(!overriddenHtml.includes("下次启动生效"), "被覆盖时不再重复报下次启动值");

  const plainHtml = sandbox._envRowHtml(plain, false);
  assert.ok(!plainHtml.includes("已被"), "未被覆盖的行不得出现覆盖徽章");
  assert.ok(!plainHtml.includes("实际生效"), "无草稿且未覆盖的行不得出现生效值提示");

  const notRunningHtml = sandbox._envRowHtml(notRunning, false);
  assert.ok(notRunningHtml.includes("无运行值"), "未装配插件必须显式标注「无运行值」");
  assert.ok(!notRunningHtml.includes("实际生效"), "无运行值不得显示生效值");
}

// ── 13. 无运行值条目：服务端不下发 current（running:false），渲染成空输入 ──
// 收集侧若拿 String(undefined) 当基准，就会把「没动过」判成改动并提交空串：
// 数字项被服务端按「须为数字（留空不等于恢复默认）」422 拦下，整次保存失败。
setEnvData({
  filePath: "C:/tmp/settings.env",
  pluginOptions: [],
  items: [
    { key: "OFF_NUM", type: "number", label: "未启用插件的数字项", plugin: "off", staged: null, running: false, numberKind: "integer", min: 1 },
    { key: "OFF_TEXT", type: "text", label: "未启用插件的文本项", plugin: "off", staged: null, running: false },
    { key: "OFF_FLAG", type: "boolean", label: "未启用插件的开关", plugin: "off", staged: null, running: false },
    { key: "OFF_MULTI", type: "multi", label: "未启用插件的多选", plugin: "off", staged: null, running: false },
  ],
  secrets: [],
});
{
  const multiRow = makeRow("OFF_MULTI", {});
  multiRow.querySelectorAll = () => [];
  const rows = [
    makeRow("OFF_NUM", { control: { value: "" } }),
    makeRow("OFF_TEXT", { control: { value: "" } }),
    makeRow("OFF_FLAG", { checkbox: { checked: false } }),
    multiRow,
  ];
  getElement("env-items").querySelectorAll = () => rows;
  assert.deepEqual(
    JSON.parse(JSON.stringify(sandbox._collectEnvChanges())),
    {},
    "无运行值且未改动时必须无差异（否则每次保存都提交空串 → 422）",
  );

  // 无运行值不等于不可配置：用户填了值仍要提交（下次启动生效）
  rows[0].querySelector("[data-env-key]").value = "3";
  rows[1].querySelector("[data-env-key]").value = "http://127.0.0.1:5031";
  assert.deepEqual(
    JSON.parse(JSON.stringify(sandbox._collectEnvChanges())),
    { OFF_NUM: "3", OFF_TEXT: "http://127.0.0.1:5031" },
    "无运行值条目填了值必须进入差异集",
  );

  // 清空数字项不入 payload（空串必 422）；恢复默认走行内按钮
  rows[0].querySelector("[data-env-key]").value = "";
  assert.deepEqual(
    Object.keys(sandbox._collectEnvChanges()),
    ["OFF_TEXT"],
    "空数字项不得进入差异集",
  );

  // select 兜底：当前值不在选项内时补同值 option，否则浏览器回落到第一项，
  // 收集侧比对 el.value 会把「显示的那一项」当成用户改动写回
  assert.match(
    sandbox._envControl({ key: "LOG_LEVEL", type: "select", options: ["DEBUG", "INFO"], current: "info" }),
    /value="info" selected/,
    "不在选项内的当前值必须渲染为选中项",
  );
  assert.match(
    sandbox._envControl({ key: "LOG_LEVEL", type: "select", options: ["DEBUG", "INFO"], current: "INFO" }),
    /value="INFO" selected/,
    "在选项内的当前值照常选中",
  );
}

console.log("ui_env_panel_test: all assertions passed");

// ── 9. 插件预期未知（enabled===null）：开关禁用、不产生 PLUGINS 假更改 ──
// 名单解析失败时服务端把可选插件 enabled 置 null（显式未知，不是关闭）：
// UI 若把未知折进空集合，会把「未知」自动提交成 PLUGINS=[] 清空名单。
setEnvData({
  filePath: "C:/tmp/settings.env",
  pluginOptions: [],
  pluginsExpectedError: "PLUGINS 不是合法 JSON",
  pluginsSource: "default",
  pluginsOverridden: false,
  items: [],
  secrets: [],
  plugins: [
    { name: "alpha", core: false, enabled: null, dependencies: [], conflicts: [], status: "disabled", reason: "" },
    { name: "core-a", core: true, enabled: true, dependencies: [], conflicts: [], status: "loaded", reason: "" },
  ],
});
sandbox._pluginSets(); // 与 loadEnvConfig 同序：先算期望集再渲染
sandbox.renderPluginToggles();
{
  const html = getElement("plugins-list").innerHTML;
  assert.match(html, /无法解析/, "预期未知必须显示错误说明，不能显示「全关」引导");
  assert.doesNotMatch(html, /当前未启用任何可选插件/, "不得做「全部关闭」的推断");
  assert.ok(html.includes("C:/tmp/settings.env"), "错误说明必须给出本机配置的文件路径");
  assert.ok(
    html.includes("清除本机插件启用与必选"),
    "坏值可能在本机暂存层：指引必须指向专用恢复按钮，不再让用户手拼 PUT 载荷",
  );
  // 恢复出口按钮：预期未知时解除隐藏、坏值排除后重新隐藏（renderPluginToggles 收口）
  const clearBtn = getElement("plugins-clear-staged");
  assert.ok(!clearBtn.classList.contains("hidden"), "预期未知时恢复按钮必须可见");
  // 防御断言：未知时 _pluginChanges 不得产出 PLUGINS 假更改
  vm.runInContext("pluginDraftSet = new Set();", sandbox);
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox._pluginChanges())), {}, "预期未知不得提交清空名单的假更改");
}

// ── 10. 恢复出口按钮：坏值排除后隐藏；点击即一次 PUT 双 null 原子清除 ──
{
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    pluginsSource: "default",
    pluginsOverridden: false,
    items: [],
    secrets: [],
    plugins: [
      { name: "alpha", core: false, enabled: false, dependencies: [], conflicts: [], status: "disabled", reason: "" },
    ],
  });
  sandbox._pluginSets();
  sandbox.renderPluginToggles();
  const clearBtn = getElement("plugins-clear-staged");
  assert.ok(clearBtn.classList.contains("hidden"), "坏值排除后恢复按钮必须重新隐藏");

  // 点击流：确认 → PUT 双 null → 成功 toast → loadEnvConfig 重取
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    pluginsExpectedError: "PLUGINS 不是合法 JSON",
    pluginsSource: "default",
    pluginsOverridden: false,
    items: [],
    secrets: [],
    plugins: [],
  });
  sandbox._pluginSets();
  sandbox.renderPluginToggles();
  assert.ok(!clearBtn.classList.contains("hidden"), "重新渲染后按钮再次解除隐藏");

  const calls = [];
  sandbox.confirm = () => true;
  sandbox.putJson = async (url, payload) => {
    calls.push({ url, payload });
    return { items: {} };
  };
  const reloads = [];
  sandbox.loadEnvConfig = async () => reloads.push(true);
  const toasts = [];
  sandbox.showToast = (msg, opts) => toasts.push({ msg, opts });
  await clearBtn.click();
  assert.equal(calls.length, 1, "清除必须恰好发一次 PUT");
  assert.equal(calls[0].url, "/api/settings/env");
  // 不用 deepEqual：跨 vm 实例的对象原型不同，deepStrictEqual 会误报。
  // 改断言两键存在且值恰为 null——「原子双 null」的实质是键集与值。
  assert.deepEqual(
    Object.keys(calls[0].payload.items).sort(),
    ["PLUGINS", "PLUGINS_REQUIRED"],
    "载荷必须恰好只清这两键",
  );
  assert.ok(
    calls[0].payload.items.PLUGINS === null && calls[0].payload.items.PLUGINS_REQUIRED === null,
    "两键值必须都是 null（服务端语义：null = 移除暂存项）",
  );
  assert.ok(toasts.some(t => t.msg.includes("已清除")), "成功后必须明示已清除");
  assert.equal(reloads.length, 1, "清除后必须重取面板数据");
  assert.ok(!clearBtn.disabled, "完成后按钮必须恢复可用");
}
// ── 11. 恢复出口按钮：用户取消确认不发请求；PUT 失败显式报错且按钮复位 ──
{
  const calls = [];
  sandbox.confirm = () => false;
  sandbox.putJson = async (url, payload) => {
    calls.push({ url, payload });
    return { items: {} };
  };
  const clearBtn = getElement("plugins-clear-staged");
  await clearBtn.click();
  assert.equal(calls.length, 0, "取消确认不得发出清除请求");

  sandbox.confirm = () => true;
  sandbox.putJson = async () => {
    const err = new Error("409");
    err.payload = { detail: { issues: [{ plugin: "weflow", detail: "必选但未启用" }] } };
    throw err;
  };
  const toasts = [];
  sandbox.showToast = (msg, opts) => toasts.push({ msg, opts });
  await clearBtn.click();
  assert.ok(
    toasts.some(t => t.opts && t.opts.type === "error" && t.msg.includes("weflow")),
    "409 明细必须逐条明示（与暂存失败同一套文案模式）",
  );
  assert.ok(!clearBtn.disabled, "失败后按钮必须恢复可用，允许重试");
}

// ── 12. 密钥行「取消」：纯前端态还原（不发请求、不整面重绘、不碰其它行）──
// 「取消」只随钥匙串托管行渲染：它把「替换」展开的输入框收回、清掉半输入、
// 还原「替换」入口。任一步走偏都会让该行既无输入框也无入口（行内再无配置
// 门路）；把它实现成「清掉该键暂存值」而走 PUT，语义上是很容易犯的误解——
// 用户点「取消」绝不该产生任何写入。
{
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [],
    secrets: [
      { name: "ALPHA_TOKEN", label: "Alpha 令牌", plugin: "", configured: true, keyringConfigured: true },
      { name: "BETA_TOKEN", label: "Beta 令牌", plugin: "", configured: true, keyringConfigured: true },
    ],
  });
  sandbox.renderEnvConfig();

  // harness 不解析 innerHTML，点击流的行树只能手工搭——树与渲染结果之间没有
  // 解析器做桥，「取消按钮是否真渲染在含输入框的 .env-row 内」这类结构回归
  // 本用例看不见，渲染面由第 4 节的字符串断言钉住。
  const mkSecretRow = () => {
    const input = makeElement();
    const box = makeElement();
    box.classList.add("hidden"); // 钥匙串托管行：输入框初始收起
    box.querySelector = (sel) => (sel === "input" ? input : null);
    const replace = makeElement(); // 「替换」入口初始可见
    const cancel = makeElement();
    const row = makeElement();
    row.querySelector = (sel) => {
      if (sel === ".env-secret-input") return box;
      if (sel === "[data-sec-replace]") return replace;
      return null;
    };
    replace.closest = (sel) => (sel === ".env-row" ? row : null);
    cancel.closest = (sel) => (sel === ".env-row" ? row : null);
    return { row, box, input, replace, cancel };
  };
  const alpha = mkSecretRow();
  const beta = mkSecretRow();

  // 「取消」的 handler 是委托在 #env-secrets 上的（靠 e.target.closest 分流
  // set→clear→replace→cancel），harness 的 click() 以 {target: this} 派发——
  // 因此把「命中哪个按钮」表达成容器 closest 的路由表。非目标选择器一律返回
  // null：否则会顺带命中 set/clear（它们发请求）或 replace（把刚展开的又收起）。
  const secRoot = getElement("env-secrets");
  const route = (spec) => { secRoot.closest = (sel) => spec[sel] || null; };
  secRoot.querySelectorAll = (sel) => (sel === ".env-row" ? [alpha.row, beta.row] : []);

  const calls = [];
  sandbox.fetch = async (url, opts = {}) => {
    calls.push({ url: String(url), method: opts.method || "GET" });
    return { ok: true, json: async () => ({}) };
  };
  const toasts = [];
  const realToast = sandbox.showToast;
  sandbox.showToast = (msg) => toasts.push(msg);
  const renders = [];
  const realRender = sandbox.renderEnvConfig;
  sandbox.renderEnvConfig = (...a) => { renders.push(1); return realRender(...a); };
  const reloads = [];
  const realLoad = sandbox.loadEnvConfig;
  sandbox.loadEnvConfig = async (...a) => { reloads.push(1); return realLoad(...a); };

  // 前置：走真实「替换」分支展开（不手工置态——顺带钉住展开/取消互逆）
  route({ "[data-sec-replace]": alpha.replace });
  await secRoot.click();
  assert.equal(alpha.box.classList.contains("hidden"), false, "「替换」应展开输入框");
  assert.equal(alpha.replace.classList.contains("hidden"), true, "展开后「替换」入口应隐藏");

  alpha.input.value = "半截输入";
  beta.box.classList.remove("hidden");
  beta.input.value = "另一行的半截输入";
  calls.length = 0; renders.length = 0; reloads.length = 0;

  route({ "[data-sec-cancel]": alpha.cancel });
  await secRoot.click();

  assert.deepEqual(calls, [], "「取消」是纯前端态还原：不得发出任何请求（含 PUT /api/settings/env）");
  assert.equal(alpha.input.value, "", "「取消」应清掉本行半输入值");
  assert.equal(alpha.box.classList.contains("hidden"), true, "「取消」应收起本行输入框");
  assert.equal(alpha.replace.classList.contains("hidden"), false, "「取消」应还原本行「替换」入口");
  assert.deepEqual(renders, [], "「取消」不得整面重绘（renderEnvConfig 重绘会丢其它行的编辑态）");
  assert.deepEqual(reloads, [], "「取消」不得重取面板数据（loadEnvConfig 整面重载同害）");
  assert.equal(beta.input.value, "另一行的半截输入", "「取消」不得清其它行的半输入");
  assert.equal(beta.box.classList.contains("hidden"), false, "「取消」不得收起其它行的输入框");
  assert.deepEqual(toasts, [], "「取消」不得提示成功/失败");

  // 还原共享桩，后续块不受本块的容器覆写影响
  delete sandbox.fetch;
  sandbox.showToast = realToast;
  sandbox.renderEnvConfig = realRender;
  sandbox.loadEnvConfig = realLoad;
  secRoot.closest = () => null;
  secRoot.querySelectorAll = () => [];
}

// ── 13. 角色并发字段的空值语义：只有 allowEmptyInherit 允许真空值提交 ──
// 生成/判官并发字段的「空」是显式继承主预算，必须真的进 payload；普通数字
// 字段仍按旧规则跳过空值。number 输入的 badInput（输入到一半）不得被当成空值
// 提交——那会把用户输入的残值静默清成继承。
function makeNumberRow(key, value, { badInput = false } = {}) {
  const control = { value, validity: { badInput } };
  return makeRow(key, { control });
}
{
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      {
        key: "AI_GEN_MAX_CONCURRENCY",
        type: "number",
        allowEmptyInherit: true,
        label: "生成通道并发上限",
        plugin: "",
        staged: null,
        current: 1,
      },
      {
        key: "AI_JUDGE_MAX_CONCURRENCY",
        type: "number",
        allowEmptyInherit: true,
        label: "判官通道并发上限",
        plugin: "",
        staged: 2,
        current: 0,
      },
      {
        key: "SERVER_PORT",
        type: "number",
        label: "服务端口",
        plugin: "",
        staged: null,
        current: 3000,
      },
    ],
    secrets: [],
  });
  const genRow = makeNumberRow("AI_GEN_MAX_CONCURRENCY", "");
  const judgeRow = makeNumberRow("AI_JUDGE_MAX_CONCURRENCY", "");
  const portRow = makeNumberRow("SERVER_PORT", "");
  getElement("env-items").querySelectorAll = () => [genRow, judgeRow, portRow];
  assert.deepEqual(
    JSON.parse(JSON.stringify(sandbox._collectEnvChanges())),
    { AI_GEN_MAX_CONCURRENCY: "", AI_JUDGE_MAX_CONCURRENCY: "" },
    "只有 allowEmptyInherit 字段把空串当作「继承」提交",
  );

  // AI 输入到一半（badInput）返回空串：不得提交为继承
  const badRow = makeNumberRow("AI_GEN_MAX_CONCURRENCY", "", { badInput: true });
  getElement("env-items").querySelectorAll = () => [badRow];
  assert.deepEqual(
    Object.keys(sandbox._collectEnvChanges()),
    [],
    "validity.badInput 不是「空 = 继承」，不得提交",
  );

  // 与当前渲染值相同的空值不是改动（避免每次保存都重写暂存文件）
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      {
        key: "AI_GEN_MAX_CONCURRENCY",
        type: "number",
        allowEmptyInherit: true,
        label: "生成通道并发上限",
        plugin: "",
        staged: null,
        current: null,
      },
    ],
    secrets: [],
  });
  const unchanged = makeNumberRow("AI_GEN_MAX_CONCURRENCY", "");
  getElement("env-items").querySelectorAll = () => [unchanged];
  assert.deepEqual(Object.keys(sandbox._collectEnvChanges()), []);
}

// ── 14. 下拉空选项文案 + 角色通道启动快照（不含 Key）──
{
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      {
        key: "AI_JUDGE_JSON_MODE",
        type: "select",
        options: ["", "auto", "on", "off"],
        emptyOptionLabel: "条件默认或继承主通道",
        label: "判官通道 JSON 模式",
        plugin: "",
        staged: null,
        current: "",
      },
    ],
    secrets: [],
  });
  sandbox.renderEnvConfig();
  const itemsHtml = getElement("env-items").innerHTML;
  assert.ok(
    itemsHtml.includes(">条件默认或继承主通道</option>") &&
      itemsHtml.includes('<option value="" selected>'),
    "下拉的空选项必须显示继承文案并选中当前空值",
  );

  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [],
    aiChannels: {
      judge: {
        active: true,
        model: "judge-model",
        api_endpoint: "https://judge.invalid/v1",
        model_inherited: false,
        api_base_inherited: false,
        json_mode: "on",
        reasoning_effort: "off",
        max_concurrency: 2,
        concurrency_state: "explicit",
        has_api_key: true,
      },
      gen: {
        active: false,
        model: "main-model",
        api_endpoint: "https://main.invalid/v1",
        model_inherited: true,
        api_base_inherited: true,
        json_mode: "auto",
        reasoning_effort: "auto",
        max_concurrency: null,
        concurrency_state: "unset",
        has_api_key: false,
      },
    },
    secrets: [],
  });
  sandbox.renderEnvConfig();
  const channelsHtml = getElement("env-ai-channels").innerHTML;
  assert.ok(channelsHtml.includes("判官通道"), "快照应渲染判官通道");
  assert.ok(channelsHtml.includes("生成通道"), "快照应渲染生成通道");
  assert.ok(channelsHtml.includes("judge-model"), "快照应展示生效模型");
  assert.ok(channelsHtml.includes("生效"), "激活角色应显示生效徽章");
  assert.ok(channelsHtml.includes("未激活 · 回退主通道"), "未激活角色应显式说明回退");
  assert.ok(channelsHtml.includes("并发：2"), "激活角色应展示通道预算");
  assert.ok(!channelsHtml.includes("api_key"), "快照不得渲染 Key 字段名");
  assert.ok(!channelsHtml.includes("judge-key"), "快照不得渲染 Key 值");
}

// ── 15. 显式编辑意图：数值与展示值相同也要能被用户「固定」──
// 生成通道未激活时并发框显示缺省 1（当前生效值）。用户明确输入 1 想的是
// 「用 1 激活该通道」，只按新旧值比较会当成未修改丢弃；而打开面板直接保存
// 仍不得把未修改的展示值写进暂存。
{
  setEnvData({
    filePath: "C:/tmp/settings.env",
    pluginOptions: [],
    items: [
      {
        key: "AI_GEN_MAX_CONCURRENCY",
        type: "number",
        allowEmptyInherit: true,
        label: "生成通道并发上限",
        plugin: "",
        staged: null,
        current: 1,
      },
    ],
    secrets: [],
  });
  sandbox.renderEnvConfig(); // 整面重绘清空显式编辑意图
  const row = makeNumberRow("AI_GEN_MAX_CONCURRENCY", "1");
  getElement("env-items").querySelectorAll = () => [row];

  const realPut = sandbox.putJson;
  const calls = [];
  sandbox.putJson = async (url, payload) => {
    calls.push({ url, payload });
    return { items: {} };
  };
  try {
    // 打开后直接保存：没有任何显式编辑 → 不提交未修改字段
    assert.equal(await sandbox.stagePendingEnvChanges(), "skipped");
    assert.deepEqual(calls, [], "未修改的数值不得进入 payload");

    // 显式输入与展示相同的 1 → 必须进 payload（表达「固定/激活该通道并发」）
    sandbox._markEnvExplicitEdit({
      target: {
        dataset: { envKey: "AI_GEN_MAX_CONCURRENCY" },
        matches: (sel) => sel === "[data-env-key]",
      },
    });
    assert.deepEqual(
      JSON.parse(JSON.stringify(sandbox._collectEnvChanges())),
      { AI_GEN_MAX_CONCURRENCY: "1" },
      "显式输入与展示值相同时也应算改动",
    );
    assert.equal(await sandbox.stagePendingEnvChanges(), "committed");
    assert.deepEqual(
      JSON.parse(JSON.stringify(calls)),
      [{ url: "/api/settings/env", payload: { items: { AI_GEN_MAX_CONCURRENCY: "1" } } }],
      "显式输入 1 的保存请求必须携带该字段",
    );
  } finally {
    sandbox.putJson = realPut;
  }
}
