"use strict";

const byId = (id) => document.getElementById(id);
const control = (form, name) => form.elements.namedItem(name);
const loginView = byId("login-view");
const dashboard = byId("dashboard");
const loginForm = byId("login-form");
const loginButton = loginForm.querySelector("button");
const loginError = byId("login-error");
const globalForm = byId("global-form");
const listenerForm = byId("listener-form");
const passwordForm = byId("password-form");
const sharedImage = byId("shared-image");
const batchButton = byId("test-selected");
const tabs = [...document.querySelectorAll('[role="tab"]')];
const rows = new Map();
const defaultOptions = new Map();
let state = null;
let mutations = Promise.resolve();
let cooldownTimer = 0;
let cooldownEnd = 0;

function textNode(tag, text = "", className = "") {
  const el = document.createElement(tag);
  el.textContent = text;
  if (className) el.className = className;
  return el;
}

function badge(el, text, tone) {
  el.textContent = text;
  el.classList.remove("ok", "warning", "error", "off");
  el.classList.add("badge", tone);
}

function toast(message, tone = "ok") {
  const entry = textNode("div", "", "toast " + tone);
  const close = textNode("button", "×");
  close.type = "button";
  close.setAttribute("aria-label", "关闭提示");
  close.addEventListener("click", () => entry.remove());
  entry.append(textNode("span", message), close);
  const stack = byId("toasts");
  const limit = window.matchMedia("(max-width: 600px)").matches ? 2 : 3;
  while (stack.children.length >= limit) stack.firstElementChild.remove();
  stack.append(entry);
  window.setTimeout(() => entry.remove(), tone === "error" ? 6800 : 4200);
}

async function request(path, method = "GET", data) {
  const options = {method, cache: "no-store", credentials: "same-origin"};
  if (method !== "GET") {
    options.headers = {"X-Imgsearch-Request": "1"};
    if (data instanceof Blob) {
      options.headers["Content-Type"] = "application/octet-stream";
      options.body = data;
    } else {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(data ?? {});
    }
  }
  const response = await fetch(path, options);
  const payload = await response.json().catch(() => ({}));
  if (response.ok) return payload;

  const error = new Error(payload.error || "请求失败，请稍后重试。");
  error.status = response.status;
  error.retryAfter = payload.retry_after || 0;
  if (response.status === 401 && state && error.message.startsWith("会话已失效")) {
    showLogin(error.message);
    error.silent = true;
  }
  throw error;
}

function save(path, method, payload) {
  const job = mutations.then(async () => {
    const data = await request(path, method, payload);
    if (data.engines) updateState(data);
    return data;
  });
  mutations = job.catch(() => {});
  return job;
}

async function withButton(button, busyLabel, job) {
  if (button.disabled) return;
  const original = button.textContent;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.textContent = busyLabel;
  try {
    return await job();
  } catch (error) {
    if (!error.silent) toast(error.message || "请求未完成。", "error");
  } finally {
    button.textContent = original;
    button.removeAttribute("aria-busy");
    button.disabled = false;
  }
}

function checkForm(form, message) {
  const invalid = form.querySelector(":invalid");
  if (!invalid) return true;
  toast(message, "error");
  invalid.focus();
  return false;
}

function activeTab(selected) {
  for (const tab of tabs) {
    const active = tab === selected;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    byId(tab.getAttribute("aria-controls")).hidden = !active;
  }
}

tabs.forEach((tab, index) => {
  tab.addEventListener("click", () => activeTab(tab));
  tab.addEventListener("keydown", (event) => {
    const target = {
      ArrowRight: (index + 1) % tabs.length,
      ArrowLeft: (index + tabs.length - 1) % tabs.length,
      Home: 0,
      End: tabs.length - 1,
    }[event.key];
    if (target !== undefined) {
      event.preventDefault();
      activeTab(tabs[target]);
      tabs[target].focus();
    }
  });
});

function showLogin(message = "") {
  state = null;
  dashboard.hidden = true;
  loginView.hidden = false;
  loginForm.reset();
  globalForm.reset();
  listenerForm.reset();
  passwordForm.reset();
  sharedImage.value = "";
  for (const id of ["engine-list", "default-engines", "enabled-table", "toasts"]) {
    byId(id).replaceChildren();
  }
  rows.clear();
  updateBatchButton();
  defaultOptions.clear();
  loginError.textContent = message;
  loginError.hidden = !message;
  byId("login-password").focus();
}

function showDashboard(data) {
  renderEngines(data.engines);
  fillGlobal(data.config);
  fillListener(data.config.webui);
  updateState(data);
  loginForm.reset();
  loginError.hidden = true;
  loginView.hidden = true;
  activeTab(tabs[0]);
  dashboard.hidden = false;
}

function showCooldown(message, seconds) {
  window.clearInterval(cooldownTimer);
  cooldownEnd = Date.now() + seconds * 1000;
  const tick = () => {
    const remaining = Math.max(0, Math.ceil((cooldownEnd - Date.now()) / 1000));
    loginError.textContent = remaining ? message + " 剩余 " + remaining + " 秒。" : "现在可以重新尝试登录。";
    loginButton.disabled = remaining > 0;
    loginButton.textContent = remaining ? "请稍候" : "登录";
    if (!remaining) window.clearInterval(cooldownTimer);
  };
  loginError.hidden = false;
  tick();
  cooldownTimer = window.setInterval(tick, 250);
}

loginForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (loginButton.disabled) return;
  loginError.hidden = true;
  loginButton.disabled = true;
  loginButton.setAttribute("aria-busy", "true");
  loginButton.textContent = "登录中…";
  try {
    const data = await request("/api/login", "POST", {password: byId("login-password").value});
    showDashboard(data);
  } catch (error) {
    if (error.retryAfter) showCooldown(error.message, error.retryAfter);
    else {
      loginError.textContent = error.message || "登录失败。";
      loginError.hidden = false;
    }
  } finally {
    loginButton.removeAttribute("aria-busy");
    if (Date.now() >= cooldownEnd) {
      loginButton.disabled = false;
      loginButton.textContent = "登录";
    }
  }
});

byId("logout").addEventListener("click", () => withButton(byId("logout"), "退出中…", async () => {
  await save("/api/logout", "POST", {});
  showLogin();
}));

function shownList(value) {
  return value.join("，");
}

function splitList(value) {
  return value.split(/[,，\r\n]+/u).map((entry) => entry.trim()).filter(Boolean);
}

function normalize(value) {
  return value.trim().toLowerCase().split(/\s+/u).join(" ").replaceAll("ß", "ss").replaceAll("ς", "σ");
}

function aliasError(row) {
  const aliases = splitList(row.aliasInput.value);
  const used = new Set();
  for (const engine of state.engines) {
    used.add(normalize(engine.id));
    used.add(normalize(engine.name));
    if (engine.id !== row.id) engine.aliases.forEach((alias) => used.add(normalize(alias)));
  }
  let message = "";
  for (const alias of aliases) {
    const key = normalize(alias);
    if (used.has(key)) {
      message = "别名「" + alias + "」与现有引擎名称、ID 或别名冲突。";
      break;
    }
    used.add(key);
  }
  row.aliasMessage.textContent = message;
  row.aliasMessage.hidden = !message;
  row.aliasInput.setAttribute("aria-invalid", String(Boolean(message)));
  return message;
}

function enginePath(id) {
  return "/api/engines/" + encodeURIComponent(id);
}

function testPayload(row, sharedOnly = false) {
  if (row.requiresImageUrl) {
    const input = control(row.testForm, "image_url");
    const url = input.value.trim();
    if (!/^https?:\/\//i.test(url) || !input.validity.valid) {
      if (!sharedOnly) {
        row.details.open = true;
        input.focus();
      }
      throw new Error(row.name + " 需要可公开访问的 HTTP 或 HTTPS 图片 URL。");
    }
    return {image_url: url};
  }

  const localFile = sharedOnly ? null : control(row.testForm, "image").files[0];
  const image = localFile || sharedImage.files[0];
  if (!image) {
    throw new Error(sharedOnly ? "请先选择公用测试图。" : "请先选择公用测试图或此引擎的测试图。");
  }
  if (image.size > 20 * 1024 * 1024) throw new Error("测试图片不能超过 20 MiB。");
  return image;
}

function showTestResult(row, outcome) {
  const passed = outcome.status === "success";
  const status = textNode("span");
  badge(status, passed ? "成功" : "失败", passed ? "ok" : "error");
  row.testResult.replaceChildren(status, textNode("span", outcome.elapsed_ms + " ms", "latency"),
    textNode("span", outcome.summary));
  row.testResult.hidden = false;
  return passed;
}

function runEngineTest(row, payload) {
  return withButton(row.testButton, "测试中…", async () => {
    const data = payload ?? testPayload(row);
    row.testResult.hidden = true;
    const start = performance.now();
    let outcome;
    try {
      outcome = await request(enginePath(row.id) + "/test", "POST", data);
    } catch (error) {
      if (error.silent) return false;
      outcome = {
        status: "failure",
        elapsed_ms: Math.round(performance.now() - start),
        summary: error.status ? error.message : "请求未完成，请稍后重试。",
      };
    }
    return showTestResult(row, outcome);
  });
}

function updateBatchButton() {
  batchButton.disabled = batchButton.hasAttribute("aria-busy") ||
    ![...rows.values()].some((row) => row.testSelected.checked);
}

batchButton.addEventListener("click", async () => {
  await withButton(batchButton, "批量测试中…", async () => {
    const selected = [...rows.values()].filter((row) => row.testSelected.checked);
    const results = await Promise.all(selected.map(async (row) => {
      row.details.open = true;
      if (row.testButton.disabled) return "skipped";
      let payload;
      try {
        payload = testPayload(row, true);
      } catch (error) {
        showTestResult(row, {status: "failure", elapsed_ms: 0, summary: error.message});
        return "failure";
      }
      return await runEngineTest(row, payload) ? "success" : "failure";
    }));
    if (selected.some((row) => row.testButton.isConnected)) {
      const successes = results.filter((result) => result === "success").length;
      const failures = results.filter((result) => result === "failure").length;
      const skipped = results.length - successes - failures;
      const status = skipped ? `，${skipped} 项因正在测试而跳过` : "";
      toast(`测试完成，${successes} 项成功，${failures} 项失败${status}。`, failures || skipped ? "warning" : "ok");
    }
  });
  updateBatchButton();
});

function updateCredentialField(field, configured) {
  badge(field.status, configured ? "已设置" : "未设置", configured ? "ok" : "off");
  field.clear.disabled = !configured;
}

function mountCredential(row, field, parent) {
  const wrapper = textNode("div", "", "credential-field");
  const label = textNode("label", field.label + " ");
  const status = textNode("span");
  const input = document.createElement("input");
  input.type = "password";
  input.name = field.key;
  input.placeholder = "留空保持不变";
  input.autocomplete = "new-password";
  label.append(status, input);
  const clear = textNode("button", "清除", "danger-button");
  clear.type = "button";
  clear.setAttribute("aria-label", "清除 " + field.label);
  const entry = {status, input, clear};
  row.fields.set(field.key, entry);
  updateCredentialField(entry, field.configured);
  clear.addEventListener("click", async () => {
    await withButton(clear, "清除中…", async () => {
      await save(enginePath(row.id), "PATCH", {clear_credentials: [field.key]});
      input.value = "";
      toast("凭据已清除。");
    });
    if (state) {
      const updated = state.engines.find((engine) => engine.id === row.id);
      updateCredentialField(entry, updated.fields.find((item) => item.key === field.key).configured);
    }
  });
  wrapper.append(label, clear);
  parent.append(wrapper);
}

function mountEngine(engine) {
  const card = byId("engine-template").content.firstElementChild.cloneNode(true);
  card.dataset.engine = engine.id;
  card.querySelector(".engine-name").textContent = engine.name;
  card.querySelector(".engine-id code").textContent = engine.id;
  const toggleLabel = card.querySelector(".engine-switch");
  const toggle = toggleLabel.querySelector("input");
  toggle.setAttribute("aria-label", "启用 " + engine.name);
  toggle.checked = engine.enabled;
  const aliasForm = card.querySelector(".alias-form");
  const aliasInput = control(aliasForm, "aliases");
  aliasInput.value = shownList(engine.aliases);
  const test = card.querySelector(".test-form");
  const testSelected = card.querySelector(".test-select input");
  testSelected.setAttribute("aria-label", "待测 " + engine.name);
  testSelected.addEventListener("change", updateBatchButton);
  const row = {
    id: engine.id, toggle, aliasInput, aliasSaved: aliasInput.value,
    aliasMessage: card.querySelector(".alias-error"),
    badge: card.querySelector(".credential-badge"), fields: new Map(),
    name: engine.name, requiresImageUrl: engine.requires_image_url, testSelected,
    details: card.querySelector("details"), testForm: test,
    testButton: test.querySelector("button"), testResult: test.querySelector(".test-result"),
  };
  rows.set(row.id, row);

  toggleLabel.addEventListener("click", (event) => event.stopPropagation());
  toggleLabel.addEventListener("keydown", (event) => event.stopPropagation());
  toggle.addEventListener("change", async () => {
    const enabled = toggle.checked;
    toggle.disabled = true;
    toggleLabel.setAttribute("aria-busy", "true");
    try {
      await save(enginePath(row.id), "PATCH", {enabled});
      toast(enabled ? "引擎已启用。" : "引擎已停用。", enabled ? "ok" : "off");
    } catch (error) {
      if (!error.silent) toast(error.message, "error");
    } finally {
      if (state) toggle.checked = state.engines.find((item) => item.id === row.id).enabled;
      toggleLabel.removeAttribute("aria-busy");
      toggle.disabled = false;
    }
  });

  aliasInput.addEventListener("input", () => aliasError(row));
  aliasForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (aliasError(row)) {
      toast(row.aliasMessage.textContent, "error");
      return;
    }
    const aliases = splitList(aliasInput.value);
    withButton(event.submitter, "保存中…", async () => {
      const data = await save(enginePath(row.id), "PATCH", {aliases});
      row.aliasInput.value = shownList(data.engines.find((item) => item.id === row.id).aliases);
      aliasError(row);
      toast("别名已保存。");
    });
  });

  const credentials = card.querySelector(".credentials-form");
  credentials.hidden = !engine.fields.length;
  for (const field of engine.fields) mountCredential(row, field, credentials.querySelector(".credential-fields"));
  credentials.addEventListener("submit", (event) => {
    event.preventDefault();
    const values = Object.fromEntries([...row.fields].map(([key, field]) => [key, field.input.value]));
    withButton(event.submitter, "保存中…", async () => {
      await save(enginePath(row.id), "PATCH", {credentials: values});
      for (const field of row.fields.values()) field.input.value = "";
      toast("凭据已保存。");
    });
  });

  test.querySelector(".test-file").hidden = engine.requires_image_url;
  test.querySelector(".test-url").hidden = !engine.requires_image_url;
  test.addEventListener("submit", (event) => {
    event.preventDefault();
    runEngineTest(row);
  });
  mountGuide(card.querySelector(".credential-guide"), engine.guide);
  byId("engine-list").append(card);
}

function mountGuide(panel, guide) {
  if (!guide) return;
  const site = new URL(guide.url);
  if (site.protocol === "https:") {
    const link = panel.querySelector(".guide-site");
    link.href = site.href;
    link.hidden = false;
  }
  const steps = panel.querySelector(".guide-steps");
  for (const step of guide.steps) steps.append(textNode("li", step));
  panel.hidden = false;
}

function mountDefaultOption(engine) {
  const option = textNode("div", "", "engine-option");
  const label = textNode("label", "", "check-label");
  const check = document.createElement("input");
  check.type = "checkbox";
  check.value = engine.id;
  label.append(check, textNode("span", engine.name));
  const status = textNode("span");
  defaultOptions.set(engine.id, {check, status});
  option.append(label, status);
  byId("default-engines").append(option);
}

function renderEngines(engines) {
  for (const engine of engines) {
    mountEngine(engine);
    mountDefaultOption(engine);
  }
}

function setOpen(value) {
  for (const details of byId("engine-list").querySelectorAll(".engine-card > details")) {
    details.open = value;
  }
}
byId("expand-all").addEventListener("click", () => setOpen(true));
byId("collapse-all").addEventListener("click", () => setOpen(false));

function fillGlobal(config) {
  control(globalForm, "trigger_words").value = shownList(config.trigger_words);
  control(globalForm, "llm_tool_enabled").checked = config.llm_tool_enabled;
  for (const key of ["session_timeout_seconds", "engine_timeout_seconds", "image_similarity_threshold"]) {
    control(globalForm, key).value = config[key];
  }
  for (const [id, {check}] of defaultOptions) check.checked = config.default_engines.includes(id);
  control(globalForm, "proxy").value = "";
  control(globalForm, "clear_proxy").checked = false;
  control(globalForm, "imgbb_api_key").value = "";
  control(globalForm, "clear_imgbb_api_key").checked = false;
}

function fillListener(config) {
  control(listenerForm, "host").value = config.host;
  control(listenerForm, "port").value = config.port;
}

function boundAddress(binding) {
  const host = binding.host.includes(":") ? "[" + binding.host + "]" : binding.host;
  return host + ":" + binding.port;
}

function updateState(data) {
  state = data;
  for (const engine of data.engines) {
    const row = rows.get(engine.id);
    if (!row.toggle.disabled) row.toggle.checked = engine.enabled;
    const aliases = shownList(engine.aliases);
    if (row.aliasInput.value === row.aliasSaved) row.aliasInput.value = aliases;
    row.aliasSaved = aliases;
    aliasError(row);
    const presentation = {
      ready: ["已配置", "ok"], missing: ["未配置", "warning"], none: ["免凭据", "off"],
    }[engine.credential_state];
    badge(row.badge, ...presentation);
    for (const field of engine.fields) {
      const entry = row.fields.get(field.key);
      if (!entry.clear.hasAttribute("aria-busy")) updateCredentialField(entry, field.configured);
    }
    badge(defaultOptions.get(engine.id).status, engine.enabled ? "已启用" : "停用", engine.enabled ? "ok" : "off");
  }

  const config = data.config;
  badge(byId("proxy-status"), config.proxy_set ? "已设置" : "直连", config.proxy_set ? "ok" : "off");
  badge(byId("imgbb-status"), config.imgbb_api_key_set ? "已设置" : "未设置", config.imgbb_api_key_set ? "ok" : "off");
  const notice = byId("pending-binding");
  const binding = data.binding;
  const pending = binding && (binding.host !== config.webui.host || binding.port !== config.webui.port);
  notice.hidden = !pending;
  if (pending) {
    notice.textContent = "新设置已保存。当前仍监听 " + boundAddress(binding) +
      "。在 AstrBot 中重载插件可重启 WebUI。";
  }
  updateGuide(data);
}

function updateGuide(data) {
  const config = data.config;
  const enabled = data.engines.filter((item) => item.enabled);
  const triggers = config.trigger_words.map((word) => "「" + word + "」").join("、");
  byId("keyword-instructions").textContent = triggers
    ? "当前触发词为 " + triggers + "。发送图片和触发词，或引用图片发送触发词，再回复引擎名称、ID 或别名。也可以在同一条消息中点名引擎。"
    : "当前未配置触发词。可在全局配置添加触发词。";
  badge(byId("tool-status"), config.llm_tool_enabled ? "已启用" : "停用", config.llm_tool_enabled ? "ok" : "off");
  const namedExample = enabled.length ? "例如「用 " + enabled[0].name + " 搜这张图」。" : "";
  byId("tool-instructions").textContent = config.llm_tool_enabled
    ? "发送图片并问「这张图出自哪里？」。点名时使用相应引擎。" + namedExample
    : "在全局配置启用 LLM 工具后，可发送图片并问「这张图出自哪里？」。";

  const table = byId("enabled-table");
  table.replaceChildren();
  for (const engine of enabled) {
    const row = document.createElement("tr");
    const id = document.createElement("td");
    id.append(textNode("code", engine.id));
    row.append(textNode("td", engine.name), id, textNode("td", shownList(engine.aliases) || "无"));
    table.append(row);
  }
  if (!table.children.length) {
    const row = document.createElement("tr");
    const cell = textNode("td", "当前没有已启用的引擎。");
    cell.colSpan = 3;
    row.append(cell);
    table.append(row);
  }
}

for (const form of [globalForm, listenerForm, passwordForm]) form.noValidate = true;

globalForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!checkForm(globalForm, "请检查超时时间和相似度阈值。")) return;
  const checked = [...defaultOptions].filter(([, option]) => option.check.checked).map(([id]) => id);
  const order = state.config.default_engines.filter((id) => checked.includes(id));
  const payload = {
    trigger_words: splitList(control(globalForm, "trigger_words").value),
    default_engines: [...new Set([...order, ...checked])],
    llm_tool_enabled: control(globalForm, "llm_tool_enabled").checked,
  };
  for (const key of ["session_timeout_seconds", "engine_timeout_seconds", "image_similarity_threshold"]) {
    payload[key] = control(globalForm, key).valueAsNumber;
  }
  const proxy = control(globalForm, "proxy").value.trim();
  const clearProxy = control(globalForm, "clear_proxy").checked;
  if (proxy && clearProxy) {
    toast("请在替换代理与清除代理中选择一项。", "error");
    return;
  }
  if (proxy || clearProxy) payload.proxy = proxy;
  const imgbbKey = control(globalForm, "imgbb_api_key").value.trim();
  const clearImgbbKey = control(globalForm, "clear_imgbb_api_key").checked;
  if (imgbbKey && clearImgbbKey) {
    toast("请在替换 imgbb key 与清除 imgbb key 中选择一项。", "error");
    return;
  }
  if (imgbbKey || clearImgbbKey) payload.imgbb_api_key = imgbbKey;

  withButton(event.submitter, "保存中…", async () => {
    const data = await save("/api/config", "PATCH", payload);
    fillGlobal(data.config);
    toast("全局配置已保存并生效。");
  });
});

listenerForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!checkForm(listenerForm, "请检查监听地址和端口。")) return;
  const webui = {
    host: control(listenerForm, "host").value,
    port: control(listenerForm, "port").valueAsNumber,
  };
  withButton(event.submitter, "保存中…", async () => {
    const data = await save("/api/config", "PATCH", {webui});
    fillListener(data.config.webui);
    if (data.restart_required) toast("监听设置已保存，重启 WebUI 后生效。", "warning");
    else toast("监听设置已保存。");
  });
});

passwordForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!checkForm(passwordForm, "请输入旧密码和新密码。")) return;
  const payload = {
    old_password: control(passwordForm, "old_password").value,
    new_password: control(passwordForm, "new_password").value,
  };
  withButton(event.submitter, "更新中…", async () => {
    await save("/api/password", "POST", payload);
    passwordForm.reset();
    toast("管理密码已更改。");
  });
});

request("/api/state").then(showDashboard).catch((error) => {
  showLogin(error.status === 401 ? "" : (error.message || "管理服务暂不可用。"));
});
