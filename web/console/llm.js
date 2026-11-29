"use strict";
(() => {
  const {api, runAction, setFeedback, refreshPreflight, onStatus, onSessionEnded, isSessionEnded} = window.BellisConsole;
  const byId = id => document.getElementById(id);
  const providerForm = byId("provider-form");
  const modelForm = byId("model-form");
  const {node, button, badge, fill, field} = window.BellisConsole;
  const protocolNames = {openai_chat: "Chat", openai_responses: "Responses", anthropic: "Anthropic", gemini: "Gemini"};
  const slots = new Map();
  let config, selectedId, importSource;
  let fetched = [];
  const checked = new Set();
  let loading = false, busy = false;

  const selected = () => config?.providers.find(p => p.id === selectedId);
  const modelsFor = id => config.models.filter(m => m.provider_id === id);
  const modelById = id => config.models.find(m => m.id === id);
  const providerName = id => config.providers.find(p => p.id === id)?.name || id;

  function lockViews() {
    for (const id of ["settings-panel", "route-slots"]) {
      byId(id).inert = !config || busy || isSessionEnded();
      byId(id).setAttribute("aria-busy", String(loading || busy));
    }
  }
  async function action(work, success) {
    if (!config || busy || isSessionEnded()) return;
    busy = true;
    lockViews();
    try {
      await runAction(null, work, success);
    } finally {
      busy = false;
      lockViews();
    }
  }
  async function save(path, payload, after) {
    const result = await api("llm/" + path, payload);
    if (isSessionEnded()) return;
    config = result.config;
    after?.(result);
    for (const slot of slots.values()) {
      slot.chain = slot.chain.filter(id => modelById(id));
      if (!modelById(slot.primary)) slot.primary = "";
      renderChoices(slot);
    }
    renderProviders();
    renderModels();
    updateHealth(config.status);
    await refreshPreflight();
    return result;
  }

  function populateSelect(select, slot, primary) {
    const current = primary ? slot.primary : select.value;
    const options = [new Option(primary ? "未选主模型" : "选择备用模型", "")];
    const visionOnly = slot.id === "fast_vlm" && field(slot.form, "vision").checked;
    for (const provider of config.providers) {
      const group = node("optgroup");
      group.label = provider.name + " (" + protocolNames[provider.protocol] + ")";
      for (const m of modelsFor(provider.id)) {
        const keep = primary && m.id === slot.primary;
        if (!keep && ((!m.enabled || !provider.enabled) || (visionOnly && !m.supports_vision))) continue;
        if (!primary && (m.id === slot.primary || slot.chain.includes(m.id))) continue;
        const label = (m.supports_vision ? "[视觉] " : "") + m.display_name + (!m.enabled || !provider.enabled ? "（停用）" : "");
        group.append(new Option(label, m.id));
      }
      if (group.childElementCount) options.push(group);
    }
    select.replaceChildren(...options);
    select.value = current;
    if (select.selectedIndex < 0) select.selectedIndex = 0;
  }
  function renderChoices(slot) {
    const {form, chain} = slot;
    populateSelect(field(form, "primary"), slot, true);
    const fallback = field(form, "fallback");
    populateSelect(fallback, slot, false);
    form.querySelector(".add-fallback").disabled = !fallback.value;
    const list = form.querySelector(".chain");
    list.replaceChildren(...chain.map((ref, index) => {
      const m = modelById(ref);
      const row = node("li");
      row.append(node("span", "#" + (index + 1) + "  " + providerName(m.provider_id) + " · " + m.display_name));
      const cooldown = node("small", "", "muted");
      cooldown.dataset.ref = ref;
      row.append(cooldown);
      for (const [label, offset] of [["↑", -1], ["↓", 1], ["移除", 0]]) {
        const btn = button(label, () => {
          chain.splice(index, 1);
          if (offset) chain.splice(index + offset, 0, ref);
          renderChoices(slot);
        });
        btn.disabled = index + offset < 0 || index + offset >= chain.length;
        btn.setAttribute("aria-label", ({ "↑": "上移", "↓": "下移", "移除": "移除" })[label] + " " + m.display_name);
        row.append(btn);
      }
      return row;
    }));
    if (!chain.length) list.append(node("li", "未设置备用模型", "muted"));
    updateSlotHealth(slot, slot.status);
  }
  function updateSlotHealth(slot, status) {
    if (!status) return;
    slot.status = status;
    const {form} = slot;
    const state = form.querySelector(".route-state");
    const seconds = Math.ceil(status.cooldown_remaining_s);
    const active = modelById(status.active_ref)?.display_name || status.active_ref;
    state.dataset.state = status.degraded ? "warn" : status.primary_ref ? "ok" : "off";
    if (status.degraded) {
      const onBackup = active && status.active_ref !== status.primary_ref;
      state.textContent = (onBackup ? "已降级至备用 · " + active : "主模型暂不可用") + (seconds ? " · 冷却 " + seconds + "s" : "");
    } else {
      state.textContent = active ? "运行中: " + active : status.primary_ref ? "主模型就绪" : "未选主模型";
    }
    form.querySelector(".reset-health").hidden = !status.degraded && !seconds;
    if (slot.id === "fast_vlm") {
      const sync = form.querySelector(".sync-state");
      sync.textContent = status.synced ? "已同步游戏端" : slot.connected ? "游戏端未同步" : "待游戏端连接";
      sync.dataset.state = status.synced ? "ok" : "warn";
    }
    for (const item of form.querySelectorAll("[data-ref]")) {
      const remaining = Math.ceil(status.cooldowns?.[item.dataset.ref] || 0);
      item.textContent = remaining ? "冷却 " + remaining + "s" : "";
    }
  }
  function updateHealth(status) {
    for (const slot of slots.values()) updateSlotHealth(slot, status?.[slot.id]);
  }
  function createSlot(id, title) {
    const form = byId("route-template").content.firstElementChild.cloneNode(true);
    const route = config.routes[id];
    const slot = {id, form, primary: route.primary || "", chain: [...route.fallbacks]};
    slots.set(id, slot);
    form.querySelector("h3").textContent = title;
    form.querySelector(".sync-state").hidden = form.querySelector(".vision-filter").hidden = id !== "fast_vlm";
    for (const key of ["cooldown_s", "failure_threshold"]) field(form, key).value = route[key];
    field(form, "vision").addEventListener("change", () => renderChoices(slot));
    field(form, "primary").addEventListener("change", event => {
      slot.primary = event.target.value;
      slot.chain = slot.chain.filter(ref => ref !== slot.primary);
      renderChoices(slot);
    });
    const fallback = field(form, "fallback");
    const add = form.querySelector(".add-fallback");
    fallback.addEventListener("change", () => { add.disabled = !fallback.value; });
    add.addEventListener("click", () => {
      if (fallback.value) slot.chain.push(fallback.value);
      renderChoices(slot);
    });
    form.addEventListener("submit", event => {
      event.preventDefault();
      const route = {primary: slot.primary || null, fallbacks: slot.chain,
        cooldown_s: Number(field(form, "cooldown_s").value), failure_threshold: Number(field(form, "failure_threshold").value)};
      action(() => save("routes/save", {[id]: route}), "槽位选择已保存");
    });
    form.querySelector(".reset-health").addEventListener("click", () =>
      action(() => save("health/reset", {slot: id}), "已清除冷却，下次调用将重新探测主模型"));
    renderChoices(slot);
    byId("route-slots").append(form);
  }

  function renderProviders() {
    const list = byId("provider-list");
    list.replaceChildren(...config.providers.map(p => {
      const row = button("", () => selectProvider(p.id));
      row.className = "provider-row";
      row.setAttribute("aria-pressed", String(p.id === selectedId));
      const head = node("span", undefined, "controls");
      head.append(node("strong", p.name), badge(protocolNames[p.protocol]));
      head.append(badge(p.auth_mode === "none" ? "免密钥" : p.has_api_key ? "已存凭据" : "缺凭据",
        p.auth_mode !== "none" && !p.has_api_key ? "warn" : "ok"));
      if (!p.enabled) head.append(badge("停用"));
      row.append(head, node("small", p.base_url, "muted"));
      return row;
    }));
    if (!list.childElementCount) list.append(node("p", "尚未配置供应商", "muted"));
  }
  function selectProvider(id, keepImport = false) {
    selectedId = id;
    const p = selected();
    providerForm.reset();
    field(providerForm, "api_key").value = "";
    if (p) fill(providerForm, p);
    else field(providerForm, "base_url").value = config.default_base_urls.openai_chat;
    field(providerForm, "id").readOnly = Boolean(p);
    field(providerForm, "cred_target").placeholder = p?.cred_targets[0] || "例如 ark.bellis";
    field(providerForm, "api_key").placeholder = p?.has_api_key ? "已保存，留空保持不变" : "输入 API Key";
    byId("provider-heading").textContent = p ? "编辑供应商" : "新增供应商";
    byId("delete-provider").disabled = !p;
    byId("probe-result").textContent = "";
    modelForm.hidden = true;
    if (!keepImport) closeImport();
    renderProviders();
    renderModels();
  }
  function providerData() {
    const data = Object.fromEntries(new FormData(providerForm));
    data.enabled = field(providerForm, "enabled").checked;
    data.clear_api_key = field(providerForm, "clear_api_key").checked;
    if (!data.cred_target.trim()) delete data.cred_target;
    if (!data.api_key) delete data.api_key;
    return data;
  }
  const sourceOf = p => JSON.stringify([p.protocol, p.base_url.replace(/\/+$/, "")]);
  field(providerForm, "protocol").addEventListener("change", event => {
    if (!selected()) field(providerForm, "base_url").value = config.default_base_urls[event.target.value];
  });
  byId("new-provider").addEventListener("click", () => {
    selectProvider(null);
    field(providerForm, "id").focus();
  });
  providerForm.addEventListener("submit", event => {
    event.preventDefault();
    const data = providerData();
    if (!selected() && config.providers.some(p => p.id === data.id)) {
      setFeedback("供应商 ID 已存在，请从列表选择后编辑", "warn");
      return;
    }
    action(() => save("provider/save", data, () => {
      selectProvider(data.id, importSource === sourceOf(data));
      if (!byId("import-panel").hidden) renderImport();
    }), "供应商已保存");
  });
  byId("delete-provider").addEventListener("click", () => {
    if (!window.confirm("删除供应商及其全部模型？")) return;
    action(() => save("provider/delete", {provider_id: selectedId}, () =>
      selectProvider(config.providers[0]?.id)), "供应商已删除");
  });

  function reportProbe(text, ok) {
    const box = byId("probe-result");
    box.textContent = text;
    box.dataset.state = ok ? "ok" : "err";
  }
  function probe(fetchList, model) {
    const data = model ? {provider_id: selectedId, model} : providerData();
    if (!model) {
      delete data.clear_api_key;
      delete data.enabled;
      if (!field(providerForm, "base_url").reportValidity()) return;
      if (!data.id) delete data.id;
      if (!data.name) delete data.name;
    }
    action(async () => {
      const path = fetchList ? "provider/models/fetch" : "provider/test";
      if (fetchList) closeImport();
      byId("probe-result").textContent = fetchList ? "正在拉取模型…" : "正在测试连通性…";
      let response;
      try {
        response = await api("llm/" + path, data, 18000);
      } catch (error) {
        reportProbe(error.message, false);
        throw error;
      }
      if (isSessionEnded()) return;
      if (fetchList) {
        const detail = response.code + (response.status_code ? " (" + response.status_code + ")" : "");
        reportProbe(response.ok ? "已拉取 " + response.models.length + " 个模型" : "拉取失败 · " + detail, response.ok);
        if (response.ok) {
          fetched = [...new Set(response.models)];
          importSource = sourceOf(providerData());
          byId("import-panel").hidden = false;
          renderImport();
        }
      } else {
        const r = response.result;
        const target = r.tested_model || (r.models_count != null ? r.models_count + " 个模型" : "");
        reportProbe([r.ok ? "连通成功" : "测试失败 · " + r.detail, protocolNames[r.protocol],
          Math.round(r.latency_ms) + " ms", target].filter(Boolean).join(" · "), r.ok);
      }
    });
  }
  byId("test-provider").addEventListener("click", () => probe(false));
  byId("fetch-models").addEventListener("click", () => probe(true));

  function closeImport() {
    fetched = [];
    checked.clear();
    importSource = null;
    byId("import-panel").hidden = true;
    byId("model-filter").value = "";
    byId("import-list").replaceChildren();
  }
  const visibleNames = () => fetched.filter(name => name.toLowerCase().includes(byId("model-filter").value.toLowerCase()));
  function importCount() {
    const saved = selected() && sourceOf(selected()) === importSource;
    byId("import-count").textContent = "已选 " + checked.size + " / 50" + (!saved ? " · 请先保存当前供应商" : "");
    byId("import-models").disabled = !saved || !checked.size || checked.size > 50;
  }
  function renderImport() {
    const existing = new Set(modelsFor(selectedId).map(m => m.model));
    for (const name of existing) checked.delete(name);
    const rows = visibleNames().map(name => {
      const label = node("label", undefined, "inline-row");
      const input = node("input");
      input.type = "checkbox";
      input.checked = checked.has(name);
      input.disabled = existing.has(name);
      input.addEventListener("change", () => {
        if (input.checked) checked.add(name);
        else checked.delete(name);
        importCount();
      });
      label.append(input, node("span", name));
      if (input.disabled) label.append(badge("已添加"));
      return label;
    });
    byId("import-list").replaceChildren(...(rows.length ? rows : [node("p", "无匹配模型", "muted")]));
    importCount();
  }
  byId("model-filter").addEventListener("input", renderImport);
  byId("close-import").addEventListener("click", closeImport);
  for (const id of ["select-models", "invert-models"]) {
    byId(id).addEventListener("click", () => {
      const existing = new Set(modelsFor(selectedId).map(m => m.model));
      for (const name of visibleNames()) {
        if (existing.has(name)) continue;
        if (id === "invert-models" && checked.has(name)) checked.delete(name);
        else checked.add(name);
      }
      renderImport();
    });
  }
  byId("import-models").addEventListener("click", () => action(() =>
    save("model/batch-add", {provider_id: selectedId, models: [...checked],
      supports_vision: byId("import-vision").checked, response_format_json: true}, renderImport),
    res => "已导入 " + res.added + " 个模型，跳过 " + res.skipped + " 个"));

  function editModel(m) {
    modelForm.reset();
    if (m) fill(modelForm, m);
    field(modelForm, "id").readOnly = Boolean(m);
    byId("model-heading").textContent = m ? "编辑模型" : "手动添加模型";
    modelForm.hidden = false;
    field(modelForm, "model").focus();
  }
  function renderModels() {
    const p = selected();
    byId("models-heading").textContent = p ? "模型配置（" + p.name + "）" : "模型配置";
    byId("new-model").disabled = !p;
    const rows = modelsFor(selectedId).map(m => {
      const row = node("article", undefined, "model-row");
      row.append(node("strong", m.display_name), node("small", m.model, "muted"));
      const flags = node("div", undefined, "controls");
      if (!m.enabled) flags.append(badge("停用", "warn"));
      if (m.supports_vision) flags.append(badge("视觉", "ok"));
      if (m.response_format_json) flags.append(badge("JSON"));
      if (m.reasoning_effort) flags.append(badge("推理: " + m.reasoning_effort));
      flags.append(badge("max_tokens " + m.max_tokens), badge("超时 " + m.timeout_s + "s"));
      const actions = node("div", undefined, "controls");
      actions.append(button("编辑", () => editModel(m)), button("删除", () => {
        if (!window.confirm("删除模型「" + m.display_name + "」？")) return;
        action(() => save("model/delete", {model_id: m.id}, () => {
          if (field(modelForm, "id").value === m.id) modelForm.hidden = true;
          if (!byId("import-panel").hidden) renderImport();
        }), "模型已删除");
      }), button("测试此模型", () => probe(false, m.model)));
      row.append(flags, actions);
      return row;
    });
    byId("model-list").replaceChildren(...(rows.length ? rows :
      [node("p", p ? "尚无模型，可手动添加或从供应商导入。" : "请先选择或保存供应商。", "muted")]));
  }
  byId("new-model").addEventListener("click", () => editModel());
  byId("cancel-model").addEventListener("click", () => { modelForm.hidden = true; });
  modelForm.addEventListener("submit", event => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(modelForm));
    if (!field(modelForm, "id").readOnly && data.id && modelById(data.id)) {
      setFeedback("内部条目 ID 已存在", "warn");
      return;
    }
    data.provider_id = selectedId;
    for (const key of ["enabled", "supports_vision", "response_format_json"]) data[key] = field(modelForm, key).checked;
    for (const key of ["temperature", "max_tokens", "timeout_s"]) data[key] = data[key] === "" ? null : Number(data[key]);
    data.reasoning_effort ||= null;
    action(() => save("model/save", data, () => {
      modelForm.hidden = true;
      if (!byId("import-panel").hidden) renderImport();
    }), "模型已保存");
  });

  async function load() {
    loading = true;
    lockViews();
    try {
      const snapshot = await api("llm/config");
      if (isSessionEnded()) return;
      config = snapshot;
      createSlot("slow_director", "主播导演（慢循环 LLM）");
      createSlot("fast_vlm", "游戏视觉（快循环 VLM）");
      updateHealth(config.status);
      selectProvider(config.providers[0]?.id);
      byId("route-loading").hidden = true;
    } catch (error) {
      if (!isSessionEnded()) {
        byId("route-loading").textContent = error.message + " ";
        byId("route-loading").append(button("重新读取", () => { if (!loading) load(); }));
        setFeedback(error.message, "warn");
      }
    } finally {
      loading = false;
      lockViews();
    }
  }
  let initialized = false;
  lockViews();
  onStatus(status => {
    if (!initialized) {
      initialized = true;
      void load();
    }
    if (slots.has("fast_vlm")) slots.get("fast_vlm").connected = status.game_link?.connected;
    updateHealth(status.llm_status);
  });
  onSessionEnded(() => {
    field(providerForm, "api_key").value = "";
    lockViews();
  });
})();
