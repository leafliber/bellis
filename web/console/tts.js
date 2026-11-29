"use strict";
(() => {
  const {api, runAction, refreshPreflight, setFeedback, onStatus, onSessionEnded,
    isSessionEnded, node, button, badge, fill, field} = window.BellisConsole;
  const get = id => document.getElementById("tts-" + id);
  const route = get("route"), providerForm = get("provider-form"), voiceForm = get("voice-form");
  const names = {minimax: "MiniMax WS", openai_pcm: "HTTP 流式 PCM"};
  let config, selectedId, health, primary, chain;
  let busy = false, loading = false, attempted = false;
  let fetched = [], importSource;
  const checked = new Set();
  const provider = () => config.providers.find(p => p.id === selectedId);
  const voice = ref => config.voices.find(v => v.id === ref);
  const voicesFor = id => config.voices.filter(v => v.provider_id === id);
  const source = p => p && JSON.stringify([p.protocol, p.endpoint.trim().replace(/\/+$/, "")]);

  function lock() {
    for (const view of [get("panel"), route]) {
      view.inert = !config || busy || isSessionEnded();
      view.setAttribute("aria-busy", String(busy || loading));
    }
  }
  async function action(work, message) {
    if (busy || !config || isSessionEnded()) return;
    busy = true;
    lock();
    try {
      await runAction(null, work, message);
    } finally {
      busy = false;
      lock();
    }
  }
  async function save(path, payload, after) {
    const res = await api("tts/" + path, payload);
    if (isSessionEnded()) return;
    config = res.config;
    after?.(res);
    renderProviders();
    renderVoices();
    if (!get("import-panel").hidden) renderImport();
    if (!voice(primary)) primary = "";
    chain = chain.filter(ref => voice(ref));
    renderRoute();
    renderHealth(config.status);
    await refreshPreflight();
    return res;
  }

  function options(select, isPrimary) {
    const value = isPrimary ? primary : select.value;
    select.replaceChildren(new Option(isPrimary ? "未选主音色" : "选择备用音色", ""));
    for (const p of config.providers) {
      const group = node("optgroup");
      group.label = p.name + " (" + names[p.protocol] + ")";
      for (const v of voicesFor(p.id)) {
        const disabled = !p.enabled || !v.enabled;
        if (disabled && !(isPrimary && v.id === primary)) continue;
        if (!isPrimary && (v.id === primary || chain.includes(v.id))) continue;
        group.append(new Option(v.display_name + (disabled ? "（停用）" : ""), v.id));
      }
      if (group.childElementCount) select.append(group);
    }
    select.value = value || "";
    if (select.selectedIndex < 0) select.selectedIndex = 0;
  }
  function renderRoute() {
    options(field(route, "primary"), true);
    options(field(route, "fallback"), false);
    get("add-fallback").disabled = !field(route, "fallback").value;
    get("chain").replaceChildren(...chain.map((ref, index) => {
      const v = voice(ref);
      const row = node("li");
      const remaining = node("small", "", "muted");
      remaining.dataset.ref = ref;
      row.append(node("span", (index + 1) + ". " + v.display_name), remaining);
      for (const [label, delta, title] of [["↑", -1, "上移"], ["↓", 1, "下移"], ["移除", 0, "移除"]]) {
        const btn = button(label, () => {
          chain.splice(index, 1);
          if (delta) chain.splice(index + delta, 0, ref);
          renderRoute();
        });
        btn.disabled = index + delta < 0 || index + delta >= chain.length;
        btn.setAttribute("aria-label", title + " " + v.display_name);
        row.append(btn);
      }
      return row;
    }));
    if (!chain.length) get("chain").append(node("li", "未设置备用音色", "muted"));
    renderHealth(health);
  }
  function renderHealth(status) {
    if (!config || !status) return;
    health = status;
    const active = voice(status.active_ref)?.display_name || status.active_ref;
    const seconds = Math.ceil(status.cooldown_remaining_s);
    const state = get("health");
    const main = voice(status.primary_ref);
    const owner = main && config.providers.find(p => p.id === main.provider_id);
    const missingKey = owner && !owner.has_api_key && (owner.auth_mode === "cred" || owner.protocol === "minimax");
    const warning = status.degraded || missingKey || (status.primary_ref && status.primary_issue);
    state.dataset.state = warning ? "warn" : status.primary_ref ? "ok" : "off";
    if (status.degraded) {
      state.textContent = (active && status.active_ref !== status.primary_ref ? "已降级至备用 · " + active : "主音色暂不可用")
        + (seconds ? " · 冷却 " + seconds + "s" : "");
    } else if (!status.primary_ref) state.textContent = "未选主音色";
    else if (status.primary_issue) state.textContent = "主音色已停用";
    else if (missingKey) state.textContent = "主音色缺凭据";
    else state.textContent = active ? "运行中: " + active : "主音色就绪";
    get("reset").hidden = !status.degraded && !Object.keys(status.cooldowns).length;
    for (const label of get("chain").querySelectorAll("[data-ref]")) {
      const left = Math.ceil(status.cooldowns[label.dataset.ref] || 0);
      label.textContent = left ? "冷却 " + left + "s" : "";
    }
  }
  field(route, "primary").addEventListener("change", event => {
    primary = event.target.value;
    chain = chain.filter(ref => ref !== primary);
    renderRoute();
  });
  const fallback = field(route, "fallback");
  fallback.addEventListener("change", () => { get("add-fallback").disabled = !fallback.value; });
  get("add-fallback").addEventListener("click", () => {
    if (fallback.value) chain.push(fallback.value);
    renderRoute();
  });
  route.addEventListener("submit", event => {
    event.preventDefault();
    action(() => save("route/save", {primary: primary || null, fallbacks: chain,
      cooldown_s: field(route, "cooldown_s").valueAsNumber,
      failure_threshold: field(route, "failure_threshold").valueAsNumber}), "语音选择已保存");
  });
  get("reset").addEventListener("click", () =>
    action(() => save("health/reset", {}), "冷却已清除，下次播报将重新尝试主音色"));

  function renderProviders() {
    const rows = config.providers.map(p => {
      const row = button("", () => selectProvider(p.id));
      row.className = "provider-row";
      row.setAttribute("aria-pressed", String(selectedId === p.id));
      const head = node("span", undefined, "controls");
      const anonymous = p.auth_mode === "none";
      head.append(node("strong", p.name), badge(names[p.protocol]),
        badge(anonymous ? "免密钥" : p.has_api_key ? "已存凭据" : "缺凭据", anonymous || p.has_api_key ? "ok" : "warn"));
      if (!p.enabled) head.append(badge("停用"));
      row.append(head, node("small", p.endpoint, "muted"));
      return row;
    });
    get("provider-list").replaceChildren(...rows);
  }
  function protocolControls() {
    get("fetch").disabled = field(providerForm, "protocol").value !== "openai_pcm";
    get("fetch-hint").hidden = !get("fetch").disabled;
  }
  function selectProvider(id, keepImport = false) {
    selectedId = id;
    const p = provider();
    providerForm.reset();
    if (p) fill(providerForm, p);
    else field(providerForm, "endpoint").value = config.default_endpoints[field(providerForm, "protocol").value];
    field(providerForm, "id").readOnly = Boolean(p);
    field(providerForm, "api_key").placeholder = p?.has_api_key ? "已保存，留空保持不变" : "输入 API Key";
    field(providerForm, "cred_target").placeholder = p?.cred_targets[0] || "例如 minimax.bellis";
    get("provider-heading").textContent = p ? "编辑供应商" : "新增供应商";
    get("delete-provider").disabled = !p;
    get("probe-result").textContent = "";
    voiceForm.hidden = true;
    get("minimax-fields").hidden = get("minimax-fields").disabled = p?.protocol !== "minimax";
    protocolControls();
    if (!keepImport) closeImport();
    renderProviders();
    renderVoices();
  }
  field(providerForm, "protocol").addEventListener("change", event => {
    if (!provider()) field(providerForm, "endpoint").value = config.default_endpoints[event.target.value];
    protocolControls();
    closeImport();
  });
  field(providerForm, "endpoint").addEventListener("input", closeImport);
  get("new-provider").addEventListener("click", () => {
    selectProvider(null);
    field(providerForm, "id").focus();
  });
  function providerData() {
    const data = Object.fromEntries(new FormData(providerForm));
    if (!data.cred_target.trim()) delete data.cred_target;
    if (!data.api_key) delete data.api_key;
    return data;
  }
  providerForm.addEventListener("submit", event => {
    event.preventDefault();
    const data = providerData();
    if (!provider() && config.providers.some(p => p.id === data.id)) {
      setFeedback("供应商 ID 已存在，请从列表选择后编辑", "warn");
      return;
    }
    data.clear_api_key = field(providerForm, "clear_api_key").checked;
    data.enabled = field(providerForm, "enabled").checked;
    action(() => save("provider/save", data, () => selectProvider(data.id, source(data) === importSource)), "供应商已保存");
  });
  get("delete-provider").addEventListener("click", () => {
    if (window.confirm("删除供应商及其全部音色？")) action(() =>
      save("provider/delete", {provider_id: selectedId}, () => selectProvider(config.providers[0]?.id)), "供应商已删除");
  });

  function probe(fetchList, ref) {
    const data = ref ? {provider_id: selectedId, voice_ref: ref} : providerData();
    if (!ref) {
      if (!field(providerForm, "endpoint").reportValidity()) return;
      delete data.clear_api_key;
      delete data.enabled;
      if (!data.id) delete data.id;
      if (!data.name) delete data.name;
    }
    action(async () => {
      const box = get("probe-result");
      box.textContent = fetchList ? "正在拉取音色…" : "正在测试连通性…";
      if (fetchList) closeImport();
      const start = performance.now();
      try {
        const res = await api(fetchList ? "tts/provider/voices/fetch" : "tts/provider/test", data, 18000);
        if (isSessionEnded()) return;
        box.dataset.state = res.ok ? "ok" : "err";
        if (fetchList) {
          const detail = res.ok ? "已拉取 " + res.voices.length + " 个音色" : "拉取失败 · " + res.code;
          box.textContent = [detail, names[data.protocol], Math.round(performance.now() - start) + " ms"].join(" · ");
          if (res.ok) {
            fetched = res.voices;
            importSource = source(data);
            get("import-panel").hidden = false;
            renderImport();
          }
        } else {
          const r = res.result;
          box.textContent = [r.ok ? "连通成功" : "测试失败 · " + r.detail, names[r.protocol],
            Math.round(r.latency_ms) + " ms", r.tested_voice, r.sample_rate && r.sample_rate + " Hz",
            r.pcm_bytes && r.pcm_bytes + " PCM 字节", r.voices_count != null && r.voices_count + " 个音色"].filter(Boolean).join(" · ");
        }
      } catch (error) {
        box.dataset.state = "err";
        box.textContent = error.message;
        throw error;
      }
    });
  }
  get("test").addEventListener("click", () => probe(false));
  get("fetch").addEventListener("click", () => probe(true));

  const importModel = () => get("import-model").value.trim();
  const imported = () => new Set(voicesFor(selectedId).filter(v => v.model === importModel()).map(v => v.voice_id));
  function visibleRows() {
    const filter = get("filter").value.toLowerCase();
    return fetched.filter(v => (v.name + " " + v.id).toLowerCase().includes(filter));
  }
  function closeImport() {
    fetched = [];
    checked.clear();
    importSource = null;
    get("import-panel").hidden = true;
    get("import-list").replaceChildren();
    get("filter").value = "";
    get("import-model").value = "cosyvoice-v3";
  }
  function importCount() {
    const saved = provider() && source(provider()) === importSource;
    get("count").textContent = "已选 " + checked.size + " / 50" + (saved ? "" : " · 请先保存当前供应商");
    get("import").disabled = !saved || !importModel() || !checked.size || checked.size > 50;
  }
  function renderImport() {
    const existing = imported();
    for (const id of existing) checked.delete(id);
    const rows = visibleRows().map(v => {
      const row = node("label", undefined, "inline-row");
      const input = node("input");
      input.type = "checkbox";
      input.checked = checked.has(v.id);
      input.disabled = existing.has(v.id);
      input.addEventListener("change", () => {
        if (input.checked) checked.add(v.id);
        else checked.delete(v.id);
        importCount();
      });
      row.append(input, node("span", v.name + " · " + v.id));
      if (input.disabled) row.append(badge("已添加"));
      return row;
    });
    get("import-list").replaceChildren(...(rows.length ? rows : [node("p", "无匹配音色", "muted")]));
    importCount();
  }
  get("filter").addEventListener("input", renderImport);
  get("import-model").addEventListener("input", renderImport);
  get("close-import").addEventListener("click", closeImport);
  for (const mode of ["select", "invert"]) {
    get(mode).addEventListener("click", () => {
      const existing = imported();
      for (const {id} of visibleRows()) {
        if (existing.has(id)) continue;
        if (mode === "invert" && checked.has(id)) checked.delete(id);
        else checked.add(id);
      }
      renderImport();
    });
  }
  get("import").addEventListener("click", () => action(() => save("voice/batch-add", {
    provider_id: selectedId, model: importModel(), voices: fetched.filter(v => checked.has(v.id)),
    sample_rate: 24000, speed: 1
  }), res => "已导入 " + res.added + " 个音色，跳过 " + res.skipped + " 个"));

  function editVoice(v) {
    voiceForm.reset();
    if (v) fill(voiceForm, v);
    field(voiceForm, "id").readOnly = Boolean(v);
    get("voice-heading").textContent = v ? "编辑音色" : "手动添加音色";
    voiceForm.hidden = false;
    field(voiceForm, "model").focus();
  }
  function renderVoices() {
    const p = provider();
    get("voices-heading").textContent = p ? "音色配置（" + p.name + "）" : "音色配置";
    get("new-voice").disabled = !p;
    const rows = voicesFor(selectedId).map(v => {
      const row = node("article", undefined, "model-row");
      const flags = node("div", undefined, "controls"), controls = node("div", undefined, "controls");
      flags.append(badge(v.sample_rate + " Hz"), badge("语速 " + v.speed + "x"), badge("超时 " + v.timeout_s + "s"));
      if (!v.enabled) flags.append(badge("停用", "warn"));
      controls.append(button("编辑", () => editVoice(v)), button("删除", () => {
        if (window.confirm("删除音色「" + v.display_name + "」？")) action(() =>
          save("voice/delete", {voice_id: v.id}, () => {
            if (field(voiceForm, "id").value === v.id) voiceForm.hidden = true;
          }), "音色已删除");
      }), button("试测此音色", () => probe(false, v.id)));
      row.append(node("strong", v.display_name), node("small", v.model + " · " + v.voice_id, "muted"), flags, controls);
      return row;
    });
    get("voice-list").replaceChildren(...(rows.length ? rows : [node("p",
      p ? "尚无音色，可手动添加或从供应商导入。" : "请先选择或保存供应商。", "muted")]));
  }
  get("new-voice").addEventListener("click", () => editVoice());
  get("cancel-voice").addEventListener("click", () => { voiceForm.hidden = true; });
  voiceForm.addEventListener("submit", event => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(voiceForm));
    if (!field(voiceForm, "id").readOnly && voice(data.id)) {
      setFeedback("内部条目 ID 已存在", "warn");
      return;
    }
    data.enabled = field(voiceForm, "enabled").checked;
    for (const key of ["sample_rate", "speed", "timeout_s", "vol", "pitch"]) {
      if (key in data) data[key] = field(voiceForm, key).valueAsNumber;
    }
    action(() => save("voice/save", {...data, provider_id: selectedId}, () => { voiceForm.hidden = true; }), "音色已保存");
  });

  async function load() {
    attempted = loading = true;
    lock();
    try {
      const snapshot = await api("tts/config");
      if (isSessionEnded()) return;
      config = snapshot;
      primary = config.route.primary || "";
      chain = [...config.route.fallbacks];
      fill(route, {cooldown_s: config.route.cooldown_s, failure_threshold: config.route.failure_threshold});
      renderRoute();
      renderHealth(config.status);
      selectProvider(config.providers[0]?.id);
    } catch (error) {
      get("health").textContent = error.message;
      setFeedback(error.message, "warn");
    } finally {
      loading = false;
      lock();
    }
  }
  onStatus(s => {
    if (!loading && !config && (!attempted || s.tts_status)) void load();
    renderHealth(s.tts_status);
  });
  onSessionEnded(() => {
    field(providerForm, "api_key").value = "";
    lock();
  });
})();
