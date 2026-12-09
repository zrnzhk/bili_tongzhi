const kinds = { live: "直播", dynamic: "动态" };
const deliveryStates = {
  sent: ["已提交", "good"],
  partial: ["部分图片未发送", "warn"],
  failed: ["失败", "error"],
  retry: ["等待重试", "warn"],
  blocked: ["屏蔽词已拦截", "warn"],
  test_sent: ["试发已提交", "good"],
  test_partial: ["试发部分图片未发送", "warn"],
  test_failed: ["试发失败", "error"],
};
const dates = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium" });
const manualGroup = "manual";
const groupExample = "例如 napcat:GroupMessage:123456789，第一段为机器人实例 ID。";
const get = (id) => document.getElementById(id);
const accountCookie = get("account-cookie");
const subscriptionForm = get("subscription-form");
const subscriptionDialog = get("subscription-dialog");
const trialDialog = get("trial-dialog");
const templateText = get("template-text");
const blockedKeywords = get("blocked-keywords");
const templatesDraft = new Map();
let bridge;
let connected = false;
let data;
let editingSubscription;
let groupNames = new Map();
let templateKind = "live";
let trialDraft;
let loading = false;
let actionsInProgress = 0;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function feedback(id, message = "", tone = "") {
  const node = get(id);
  node.textContent = message;
  node.dataset.tone = tone;
  node.hidden = !message;
}

function errorMessage(error) {
  return error?.message || "请求未完成，请重试。";
}

async function request(endpoint, body) {
  const response = body === undefined ? await bridge.apiGet(endpoint) : await bridge.apiPost(endpoint, body);
  if (response?.status === "ok") return response.data ?? response;
  if (response == null || ["error", "fail", "failed"].includes(response.status)) {
    throw new Error(response?.message || "插件未返回有效结果。");
  }
  return response;
}

function updateReloadButton() {
  get("reload-dashboard").disabled = loading || actionsInProgress > 0 || !data;
}

async function runAction(control, messageId, pending, action) {
  if (control.disabled) return;
  control.disabled = true;
  actionsInProgress += 1;
  updateReloadButton();
  feedback(messageId, pending);
  try {
    await action();
  } catch (error) {
    feedback(messageId, errorMessage(error), "error");
  } finally {
    control.disabled = false;
    actionsInProgress -= 1;
    updateReloadButton();
  }
}

function renderGroups() {
  groupNames = new Map(data.groups.map(({ target, label }) => [target, label]));
  renderSubscriptions();
  renderActivity();
}

async function loadDashboard() {
  if (loading || actionsInProgress) return;
  loading = true;
  updateReloadButton();
  const workspace = get("workspace");
  workspace.inert = true;
  const pageMessage = get("page-message");
  get("page-state").hidden = false;
  get("retry-dashboard").hidden = true;
  pageMessage.textContent = data ? "正在刷新面板…" : "正在载入通知面板…";
  pageMessage.dataset.tone = "";
  try {
    if (!connected) {
      bridge = window.AstrBotPluginView ?? window.AstrBotPluginPage;
      if (!bridge) throw new Error("请在 AstrBot WebUI 的插件页面中打开此面板。");
      await bridge.ready();
      connected = true;
    }
    data = await request("dashboard");
    accountCookie.value = "";
    feedback("account-message");
    blockedKeywords.value = (data.blocked_keywords ?? []).join("\n");
    feedback("blocked-keyword-message");
    renderAccount();
    renderGroups();
    renderTemplate();
    workspace.hidden = false;
    get("page-state").hidden = true;
  } catch (error) {
    pageMessage.textContent = errorMessage(error);
    pageMessage.dataset.tone = "error";
    get("retry-dashboard").hidden = false;
  } finally {
    loading = false;
    workspace.inert = false;
    updateReloadButton();
  }
}

function timestamp(seconds) {
  const date = new Date(Number(seconds) * 1000);
  return Number(seconds) > 0 && Number.isFinite(date.getTime()) ? date : null;
}

function badge(label, tone = "") {
  const node = element("span", "badge", label);
  node.dataset.tone = tone;
  return node;
}

function profile({ name, uid, avatar }, fallbackName, fallbackInitial) {
  const row = element("div", "profile");
  const portrait = element("span", "portrait", name ? Array.from(name)[0] : fallbackInitial);
  portrait.setAttribute("aria-hidden", "true");
  if (/^https:\/\/(?:[a-z0-9-]+\.)*(?:hdslb\.com|biliimg\.com)\//i.test(avatar ?? "")) {
    const image = element("img");
    image.alt = "";
    image.referrerPolicy = "no-referrer";
    image.loading = "lazy";
    image.addEventListener("error", () => image.remove(), { once: true });
    image.src = avatar;
    portrait.append(image);
  }
  const identity = element("div", "profile-details");
  identity.append(element("strong", "", name || fallbackName));
  if (uid) identity.append(element("div", "muted numeric", `UID ${uid}`));
  row.append(portrait, identity);
  return row;
}

function renderAccount() {
  const account = data.account ?? {};
  const { configured, verified, uid, error } = account;
  const state = get("account-state");
  state.textContent = verified ? "已登录" : error ? "验证失败" : configured ? "已保存，待验证" : "未登录";
  state.dataset.tone = verified ? "good" : error ? "warn" : "";

  const accountProfile = get("account-profile");
  accountProfile.hidden = !uid;
  accountProfile.replaceChildren(...(uid ? [profile(account, "B 站用户", "B")] : []));
  const errorLine = get("account-error");
  errorLine.textContent = error || "";
  errorLine.hidden = !error;
  get("verify-cookie").hidden = !configured;
  get("clear-cookie").hidden = !configured;
}

function updateAccount(action) {
  const controls = get("account-controls");
  const clearing = action === "clear";
  const saving = action === "save";
  const payload = { action };
  if (saving) payload.cookie = accountCookie.value.trim();
  accountCookie.value = "";
  return runAction(controls, "account-message", clearing ? "正在清除 Cookie…" : "正在验证 B 站账号…", async () => {
    const result = await request("account", payload);
    data.account = result.account;
    renderAccount();
    if (!result.account.verified && !clearing) {
      feedback("account-message");
    } else {
      const message = clearing ? "Cookie 已清除。" : saving ? "Cookie 已保存，B 站账号已登录。" : "B 站账号验证通过。";
      feedback("account-message", message, "good");
    }
  });
}

function describeTarget(target) {
  const [instance, , groupId] = String(target ?? "").split(":");
  return { label: groupNames.get(target) || (groupId ? `群 ${groupId}` : target || "未知群"), groupId, instance };
}

function renderActivity() {
  for (const kind of ["live", "dynamic"]) {
    const { checked_at, error } = data.status[kind];
    const checked = timestamp(checked_at);
    const state = get(`${kind}-state`);
    state.textContent = error ? "异常" : checked ? "正常" : "等待检查";
    state.dataset.tone = error ? "error" : checked ? "good" : "";
    get(`${kind}-checked`).textContent = checked ? `上次检查 ${dates.format(checked)}` : "尚无检查记录";
    const errorLine = get(`${kind}-error`);
    errorLine.textContent = error || "";
    errorLine.hidden = !error;
  }
  get("pending-count").textContent = data.status.pending ?? "—";
  get("delivery-empty").hidden = data.recent.length > 0;
  get("delivery-list").replaceChildren(...data.recent.map((entry) => {
    const { kind, target, status, at, images } = entry;
    const [label, tone] = deliveryStates[status] ?? ["状态未知", ""];
    const item = element("li");
    const heading = element("div", "label-row");
    heading.append(element("strong", "", kinds[kind === "end" ? "live" : kind] ?? "通知"), badge(label, tone));
    const recipient = element("p", "muted", describeTarget(target).label);
    recipient.title = target;
    const time = timestamp(at);
    const details = element("p", "muted");
    if (time) {
      const date = element("time", "", dates.format(time));
      date.dateTime = time.toISOString();
      details.append(date);
    } else {
      details.append("时间未知");
    }
    if (Number.isInteger(images)) details.append(` · 图片 ${images} 张`);
    item.append(heading, recipient, details);
    return item;
  }));
}

function renderSubscriptions() {
  get("subscription-summary").textContent = `${data.subscriptions.length} 条订阅 · 已发现 ${data.groups.length} 个 QQ 群`;
  get("subscription-empty").hidden = data.subscriptions.length > 0;
  get("subscription-list").replaceChildren(...data.subscriptions.map((item) => {
    const row = element("li");
    const identity = profile(item, "UP 主", "UP");
    const recipient = describeTarget(item.target);
    const group = element("div", "subscription-group", recipient.label);
    group.title = item.target;
    if (recipient.groupId) {
      const detail = groupNames.has(item.target) ? `${recipient.groupId} · ${recipient.instance}` : recipient.instance;
      group.append(element("div", "muted numeric", detail));
    }
    const switches = element("div", "actions");
    for (const [kind, label] of Object.entries(kinds)) {
      const enabled = Boolean(item[kind]);
      switches.append(badge(`${label}${enabled ? "" : "关"}`, enabled ? "good" : ""));
    }
    const editButton = element("button", "text-button", "编辑");
    editButton.type = "button";
    editButton.setAttribute("aria-label", `编辑 UID ${item.uid} 在${recipient.label}的订阅`);
    editButton.addEventListener("click", () => openSubscription(item));
    row.append(identity, group, switches, editButton);
    return row;
  }));
}

function renderGroupPicker(prefix) {
  const select = get(`${prefix}-group`);
  const targets = new Set(data.groups.map(({ target }) => target));
  if (prefix === "trial") {
    for (const { target } of data.subscriptions) targets.add(target);
  }
  const options = Array.from(targets, (target) => {
    const { label, groupId, instance } = describeTarget(target);
    return new Option(groupId ? `${label}（${groupId} · ${instance}）` : label, target);
  });
  select.replaceChildren(
    new Option(options.length ? "选择 QQ 群" : "暂未发现 QQ 群", ""),
    ...options,
    new Option("手动填写群会话标识…", manualGroup),
  );
  get(`${prefix}-manual`).value = "";
  get(`${prefix}-target-hint`).textContent = groupExample;
  showManualGroup(prefix);
}

function showManualGroup(prefix) {
  const show = get(`${prefix}-group`).value === manualGroup;
  get(`${prefix}-manual-field`).hidden = !show;
  get(`${prefix}-manual`).required = show;
}

function selectedTarget(prefix) {
  const target = get(`${prefix}-group`).value;
  if (target !== manualGroup) return target;
  const value = get(`${prefix}-manual`).value.trim();
  if (!/^[^:\s]+:GroupMessage:[1-9][0-9]*$/.test(value)) {
    throw new Error("请输入完整的群会话标识。" + groupExample);
  }
  return value;
}

function toggleRemoveConfirmation(show) {
  get("remove-confirmation").hidden = !show;
  get("ask-remove").textContent = show ? "返回编辑" : "删除订阅";
  if (show) get("confirm-remove").focus();
}

function openSubscription(item) {
  editingSubscription = item;
  const editing = Boolean(item);
  subscriptionForm.reset();
  get("subscription-dialog-title").textContent = editing ? "编辑订阅" : "新增订阅";
  const uid = get("subscription-uid");
  uid.value = item?.uid ?? "";
  uid.readOnly = editing;
  get("subscription-target-fields").hidden = editing;
  get("subscription-current-field").hidden = !editing;
  get("subscription-group").disabled = editing;
  get("subscription-manual").disabled = editing;
  if (editing) {
    get("subscription-current-group").value = item.target;
    for (const kind of Object.keys(kinds)) subscriptionForm.elements.namedItem(kind).checked = Boolean(item[kind]);
  } else {
    renderGroupPicker("subscription");
  }
  get("ask-remove").hidden = !editing;
  toggleRemoveConfirmation(false);
  feedback("subscription-message");
  subscriptionDialog.showModal();
  (editing ? subscriptionForm.elements.namedItem("live") : uid).focus();
}

function saveSubscription(action) {
  const removing = action === "remove";
  return runAction(get("subscription-controls"), "subscription-message", removing ? "正在删除订阅…" : "正在保存订阅…", async () => {
    const uid = editingSubscription?.uid ?? get("subscription-uid").value.trim();
    const target = editingSubscription?.target ?? selectedTarget("subscription");
    const payload = { action, uid, target, new: !editingSubscription };
    for (const kind of Object.keys(kinds)) payload[kind] = subscriptionForm.elements.namedItem(kind).checked;
    const result = await request("subscriptions", payload);
    data.subscriptions = result.subscriptions;
    subscriptionDialog.close();
    renderSubscriptions();
    get("add-subscription").focus();
    feedback("group-message", removing ? "已删除订阅。" : "已保存订阅。", "good");
  });
}

function currentTemplate() {
  return templatesDraft.get(templateKind) ?? data.templates[templateKind];
}

function templateValues() {
  return { text: templateText.value, images: get("template-images").checked, position: get("image-position").value };
}

function renderDraftState() {
  get("draft-state").textContent = templatesDraft.has(templateKind) ? "有未保存的改动" : "";
  get("image-position").disabled = !get("template-images").checked;
}

function updateDraft() {
  const template = templateValues();
  const saved = data.templates[templateKind];
  if (template.text === saved.text && template.images === saved.images && template.position === saved.position) {
    templatesDraft.delete(templateKind);
  } else {
    templatesDraft.set(templateKind, template);
  }
  renderDraftState();
  get("template-preview").hidden = true;
  feedback("template-message");
}

function writeTemplate(template) {
  templateText.value = template.text;
  get("template-images").checked = template.images;
  get("image-position").value = template.position;
  renderDraftState();
}

function renderTemplate() {
  get("blocked-keyword-form").hidden = templateKind !== "dynamic";
  get("legacy-live-template-note").hidden = templateKind !== "live" || !data.legacy_live_templates;
  writeTemplate(currentTemplate());
  const variables = data.variables[templateKind];
  get("variable-help").textContent = variables.length ? "点击变量可插入当前光标位置。" : "此模板没有可插入的变量。";
  get("template-variables").replaceChildren(...variables.map((name) => {
    const variable = `{${name}}`;
    const button = element("button", "variable numeric", variable);
    button.type = "button";
    button.setAttribute("aria-label", `插入变量 ${variable}`);
    button.addEventListener("click", () => {
      templateText.setRangeText(variable, templateText.selectionStart, templateText.selectionEnd, "end");
      templateText.focus();
      updateDraft();
    });
    return button;
  }));
  get("template-preview").hidden = true;
  feedback("template-message");
}

function renderPreview(result) {
  const images = result.images.filter((source) => typeof source === "string" && source.startsWith("data:image/png;base64,")).map((source, index) => {
    const image = element("img");
    image.src = source;
    image.alt = `预览图片 ${index + 1}`;
    return image;
  });
  const text = result.text ? [element("p", "", result.text)] : [];
  const content = result.position === "before" ? [...images, ...text] : [...text, ...images];
  if (!content.length) content.push(element("p", "muted", "此模板未生成文字或图片。"));
  get("preview-content").replaceChildren(...content);
  get("preview-count").textContent = `图片 ${images.length} 张`;
  get("template-preview").hidden = false;
}

async function templateAction(save) {
  const tabs = get("template-kinds");
  tabs.disabled = true;
  get("template-preview").hidden = true;
  await runAction(get("template-controls"), "template-message", save ? "正在保存模板…" : "正在生成预览…", async () => {
    const kind = templateKind;
    const template = currentTemplate();
    if (save) {
      const result = await request("templates", { kind, template });
      data.templates = result.templates;
      if (kind === "live") data.legacy_live_templates = false;
      templatesDraft.delete(kind);
      renderTemplate();
      feedback("template-message", "已保存模板。", "good");
    } else {
      renderPreview(await request("preview", { kind, template }));
      feedback("template-message");
    }
  });
  tabs.disabled = false;
}

function openTrial() {
  trialDraft = { kind: templateKind, template: currentTemplate() };
  get("trial-description").textContent = `确认后，当前${kinds[trialDraft.kind]}模板将作为一条试发通知发送到选定的 QQ 群。`;
  renderGroupPicker("trial");
  get("trial-form").querySelector('[type="submit"]').disabled = false;
  trialDialog.querySelector("[data-close]").textContent = "取消";
  feedback("trial-message");
  trialDialog.showModal();
  get("trial-group").focus();
}

get("reload-dashboard").addEventListener("click", loadDashboard);
get("retry-dashboard").addEventListener("click", loadDashboard);
get("account-form").addEventListener("submit", (event) => {
  event.preventDefault();
  updateAccount("save");
});
get("verify-cookie").addEventListener("click", () => updateAccount("verify"));
get("clear-cookie").addEventListener("click", () => updateAccount("clear"));
get("refresh-groups").addEventListener("click", (event) => {
  runAction(event.currentTarget, "group-message", "正在获取 QQ 群…", async () => {
    const result = await request("groups/refresh", {});
    data.groups = result.groups;
    renderGroups();
    feedback("group-message", `已发现 ${data.groups.length} 个 QQ 群。`, "good");
  });
});
get("add-subscription").addEventListener("click", () => openSubscription());
subscriptionForm.addEventListener("submit", (event) => {
  event.preventDefault();
  saveSubscription("save");
});
get("ask-remove").addEventListener("click", () => toggleRemoveConfirmation(get("remove-confirmation").hidden));
get("confirm-remove").addEventListener("click", () => saveSubscription("remove"));

for (const [prefix, dialog] of [["subscription", subscriptionDialog], ["trial", trialDialog]]) {
  get(`${prefix}-group`).addEventListener("change", () => showManualGroup(prefix));
  dialog.querySelector("[data-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", (event) => {
    if (get(`${prefix}-controls`).disabled) event.preventDefault();
  });
}

get("template-kinds").addEventListener("change", (event) => {
  templateKind = event.target.value;
  renderTemplate();
});
templateText.addEventListener("input", updateDraft);
get("template-images").addEventListener("change", updateDraft);
get("image-position").addEventListener("change", updateDraft);
get("restore-template").addEventListener("click", () => {
  writeTemplate(data.defaults[templateKind]);
  updateDraft();
});
get("template-form").addEventListener("submit", (event) => {
  event.preventDefault();
  templateAction(true);
});
get("preview-template").addEventListener("click", () => templateAction(false));
get("open-trial").addEventListener("click", openTrial);
get("blocked-keyword-form").addEventListener("submit", (event) => {
  event.preventDefault();
  runAction(get("blocked-keyword-controls"), "blocked-keyword-message", "正在保存屏蔽词…", async () => {
    const keywords = blockedKeywords.value.split("\n").map((line) => line.trim()).filter(Boolean);
    const result = await request("blocked-keywords", { keywords });
    data.blocked_keywords = result.blocked_keywords;
    blockedKeywords.value = data.blocked_keywords.join("\n");
    feedback("blocked-keyword-message", "已保存屏蔽词。", "good");
  });
});
get("trial-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  runAction(get("trial-controls"), "trial-message", "正在发送试发通知…", async () => {
    const target = selectedTarget("trial");
    let summary;
    let tone;
    try {
      const result = await request("test", { ...trialDraft, target });
      if (!["sent", "partial"].includes(result.status)) throw new Error("无法确认试发结果。");
      const partial = result.status === "partial";
      const imageSummary = Number.isInteger(result.images) ? `，已提交 ${result.images} 张图片` : "";
      summary = `${partial ? "试发部分图片未发送" : "试发已提交"}${imageSummary}。`;
      tone = partial ? "warn" : "good";
      form.querySelector('[type="submit"]').disabled = true;
      trialDialog.querySelector("[data-close]").textContent = "关闭";
    } catch (error) {
      summary = errorMessage(error);
      tone = "error";
    }
    feedback("trial-message", summary, tone);
    try {
      const latest = await request("dashboard");
      data.recent = latest.recent;
      data.status = latest.status;
      renderActivity();
    } catch {
      feedback("trial-message", `${summary} 投递记录未能刷新，请稍后刷新面板。`, tone);
    }
  });
});

loadDashboard();
