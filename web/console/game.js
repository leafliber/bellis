"use strict";
(() => {
  const {
    el, api, runAction, setFeedback, setPill, setDisabled, tReason,
    getStatus, onStatus, isSessionEnded, onSessionEnded, onTabChange,
  } = window.BellisConsole;

  const PHASES = {
    idle: "空闲", starting: "启动中", transition_wait: "等待画面过渡",
    advising: "云端规划/会诊中", thinking: "看图思考中", voice_wait: "避让游戏配音",
    acting: "执行动作并核验", decision_wait: "等待人工选择", step_done: "准备下一步",
  };
  const SCREENS = {
    overworld: "大世界", menu: "菜单", dialogue: "剧情对话", choice: "分支选项",
    combat: "战斗中", loading: "加载中", cutscene: "过场动画",
  };
  const VOICES = {busy: "配音中", idle: "安静"};
  const VERIFY = {
    verified: "已核验释放", unverified: "核验中", up_failed: "抬键失败",
    residual: "存在残留按住", unavailable: "核验不可用",
  };
  const STEP_STATUS = {
    verified_changed: ["画面已变化", "ok"], waited: ["等待完成", "off"],
    done: ["已完成", "ok"], resolved: ["已选分支", "ok"],
    no_visual_change: ["画面无变化", "warn"], no_new_frame: ["无新帧", "warn"],
    dead_point_blocked: ["已拦截死点", "warn"],
    vlm_error: ["模型超时/错误", "err"], proposal_error: ["动作格式错误", "err"],
    rejected: ["未获授权被拒", "err"], control_released: ["控制已释放", "warn"],
    stop: ["主动停机", "warn"],
  };
  const AGENDA_STATUS = {
    active: ["进行中", "ok"], done: ["已完成", "ok"],
    pending: ["待执行", "off"], skipped: ["已跳过", "warn"],
  };
  const KNOWLEDGE_STATUS = {
    promoted: ["已晋升", "ok"],
    verified: ["已核验待复现", "warn"],
    quarantined: ["已隔离", "err"],
  };
  const PRESETS = {
    "auto-play": {
      mode: "autonomous", steps: 30, arm: true, desc: "",
    },
    "daily-auto": {
      mode: "continuous", steps: 12, arm: true,
      desc: "打开星际和平指南查看今日每日实训，并逐步推进能安全自动完成的日常任务，完成后停止",
    },
    "daily-open": {
      mode: "single", steps: 8, arm: true,
      desc: "按 f4 打开星际和平指南，确认停留在每日实训页签并查看活跃度",
    },
    observe: {
      mode: "single", steps: 3, arm: false,
      desc: "只观察当前游戏画面处于什么界面，严禁点击或按键，直接汇报当前界面与状态",
    },
  };

  let renderedDecisionId = "";

  function taskMode() {
    return document.querySelector('input[name="task_mode"]:checked')?.value || "autonomous";
  }

  function syncTaskModeUi() {
    const mode = taskMode();
    const isAuto = mode === "autonomous";
    const continuous = mode === "continuous";
    const desc = el("task-desc");
    desc.required = !isAuto;
    el("task-desc-label").textContent = isAuto
      ? "游玩目标（自主模式可留空，按游戏默认议程运行）"
      : "游玩目标";
    el("task-steps-wrap").hidden = isAuto;
    el("steps-label").textContent = continuous ? "最多推进轮数" : "单次最大步数";
    const input = el("task-steps");
    input.max = continuous ? "30" : "20";
    const val = Number(input.value || 0);
    if (continuous && (val < 1 || val > 30)) input.value = "12";
    if (mode === "single" && (val < 1 || val > 20)) input.value = "8";
  }

  function renderAgenda(items) {
    const box = el("game-agenda-box");
    const list = el("game-agenda-list");
    if (!items || !items.length) {
      box.hidden = true;
      list.replaceChildren();
      return;
    }
    box.hidden = false;
    list.replaceChildren(...items.map(item => {
      const li = document.createElement("li");
      li.className = "agenda-item";
      const [label, state] = AGENDA_STATUS[item.status] || [item.status, "off"];
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.dataset.state = state;
      badge.textContent = label;
      const title = document.createElement("strong");
      title.textContent = item.title || item.id;
      li.append(badge, title);
      if (item.note) {
        const note = document.createElement("span");
        note.className = "muted";
        note.textContent = item.note;
        li.append(note);
      }
      return li;
    }));
  }

  function renderFacts(facts) {
    const box = el("game-facts-box");
    const list = el("game-facts-list");
    if (!facts || !facts.length) {
      box.hidden = true;
      list.replaceChildren();
      return;
    }
    box.hidden = false;
    list.replaceChildren(...facts.map(item => {
      const li = document.createElement("li");
      li.className = "fact-chip";
      const key = document.createElement("strong");
      key.textContent = item.key + ":";
      const val = document.createElement("span");
      val.textContent = item.value;
      li.append(key, val);
      return li;
    }));
  }

  function renderSteps(steps) {
    const list = el("game-steps");
    if (!steps || !steps.length) {
      const empty = document.createElement("li");
      empty.className = "muted";
      empty.textContent = "暂无步骤记录";
      list.replaceChildren(empty);
      return;
    }
    const items = steps.slice().reverse().map(item => {
      const li = document.createElement("li");
      li.className = "step-item";
      const head = document.createElement("div");
      head.className = "step-head";
      const title = document.createElement("strong");
      title.textContent = "#" + item.step + " " + (item.action || "步骤") + (item.summary ? " · " + item.summary : "");
      const badge = document.createElement("span");
      const [label, state] = STEP_STATUS[item.status] || [item.status || "完成", "off"];
      badge.className = "badge";
      badge.dataset.state = state;
      badge.textContent = label;
      head.append(title, badge);
      li.append(head);
      if (item.observation) {
        const obs = document.createElement("span");
        obs.className = "muted";
        obs.textContent = item.observation;
        li.append(obs);
      }
      return li;
    });
    list.replaceChildren(...items);
  }

  function renderGameStatus(s) {
    const live = s.mode === "live";
    const permit = s.game_permit || {};
    const game = s.game_link || {};
    const obj = s.game_objective;
    const queued = s.game_queued_goal;
    const unknown = s.unknown_intents || [];

    setPill("pill-core", "游戏核 · " + (permit.connected ? "已连接" : "未连接"), permit.connected ? "ok" : "off");
    setPill("pill-agent", "游戏端 · " + (game.connected ? (game.display_name || "已连接") : "未连接"), game.connected ? "ok" : "off");
    const winExtras = [game.active_mode && ("模式:" + game.active_mode), SCREENS[game.screen_kind], VOICES[game.voice_state]].filter(Boolean).join(" · ");
    if (!permit.connected) {
      setPill("pill-window", "游戏窗口 · 未知", "off");
    } else {
      const label = (permit.target_focused ? "游戏窗口 · 前台聚焦" : "游戏窗口 · 未聚焦") + (winExtras ? "（" + winExtras + "）" : "");
      setPill("pill-window", label, permit.target_focused ? "ok" : "warn");
    }

    const pBadge = el("permit-badge");
    const pDetail = el("permit-detail");
    const pBtn = el("btn-permit");
    const idleSec = permit.human_idle_ms != null ? Math.floor(permit.human_idle_ms / 1000) : 0;
    if (!permit.connected) {
      pBadge.textContent = "未连接"; pBadge.dataset.state = "off";
      pDetail.textContent = "请先启动 game-agent / realtime-core";
      pBtn.textContent = "开启代打"; pBtn.className = "primary";
      setDisabled("btn-permit", true);
    } else if (permit.armed) {
      pBadge.textContent = "代打中 #" + permit.active_token; pBadge.dataset.state = "ok";
      pDetail.textContent = permit.target_focused ? "游戏在前台，可安全执行动作" : "游戏未聚焦，即将自动释放";
      pBtn.textContent = "收回控制权"; pBtn.className = "";
      setDisabled("btn-permit", false);
    } else if (permit.arm_pending) {
      const settle = Math.round(permit.arm_settle_s || 2);
      pBadge.textContent = permit.target_focused ? "准备激活" : "等待切窗"; pBadge.dataset.state = "warn";
      pDetail.textContent = permit.target_focused
        ? "已聚焦游戏，请松开键鼠（" + Math.min(idleSec, settle) + "/" + settle + "s）"
        : "请切回游戏窗口并松开键鼠，松手约 " + settle + " 秒后自动开始";
      pBtn.textContent = "取消等待"; pBtn.className = "";
      setDisabled("btn-permit", false);
    } else {
      const waitingResume = permit.auto_resume && (permit.last_release_reason === "takeover" || permit.last_release_reason === "focus_lost");
      const arSec = Math.round(permit.auto_resume_idle_s || 5);
      pBadge.textContent = waitingResume ? "真人已接管" : "未开启";
      pBadge.dataset.state = waitingResume ? "warn" : "off";
      if (waitingResume) {
        pDetail.textContent = permit.target_focused
          ? "松开键鼠 " + Math.min(idleSec, arSec) + "/" + arSec + "s 后自动接回"
          : "切回游戏并空闲 " + arSec + " 秒后自动接回";
      } else if (permit.last_release_reason) {
        const v = VERIFY[permit.last_release_verification] || permit.last_release_verification || "";
        pDetail.textContent = "上次释放：" + tReason(permit.last_release_reason) + (v ? "（" + v + "）" : "");
      } else {
        pDetail.textContent = live ? "点击「开启代打」后切回游戏即可自动生效" : "请先点击顶部「开始直播」";
      }
      pBtn.textContent = "开启代打"; pBtn.className = "primary";
      setDisabled("btn-permit", !live || unknown.length > 0);
    }

    const arToggle = el("auto-resume-toggle");
    const arIdle = el("auto-resume-idle");
    arToggle.checked = Boolean(permit.auto_resume);
    setDisabled("auto-resume-toggle", !permit.connected);
    if (document.activeElement !== arIdle && permit.auto_resume_idle_s) {
      arIdle.value = String(Math.round(permit.auto_resume_idle_s));
    }

    const hasTask = Boolean(game.active_goal_id || queued || obj);
    const hints = s.game_operator_hints || [];
    setDisabled("btn-hint-send", !game.connected);
    setDisabled("btn-hint-clear", !hints.length);
    setDisabled("add-game-knowledge", false);
    const hintList = el("game-hints-list");
    hintList.hidden = !hints.length;
    hintList.replaceChildren(...hints.map(text => {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
    setDisabled("btn-task-start", !live || !game.connected);
    setDisabled("btn-task-stop", !hasTask);

    const lBadge = el("live-badge");
    const lCount = el("live-step-count");
    const lGoal = el("live-goal");
    if (!game.connected) {
      lBadge.textContent = "未连接"; lBadge.dataset.state = "off";
      lCount.textContent = "";
      lGoal.textContent = "等待 game-agent 接入…";
    } else if (game.active_goal_id) {
      const phase = game.paused ? "已暂缓" : (PHASES[game.phase] || "执行中");
      lBadge.textContent = phase;
      lBadge.dataset.state = game.phase === "decision_wait" || game.phase === "voice_wait" ? "warn" : "ok";
      const stepText = game.max_steps ? "第 " + (game.current_step || 0) + "/" + game.max_steps + " 步" : "";
      const objText = obj ? " · 总进度 " + obj.completed_steps + "/" + obj.max_auto_steps + " 轮" : "";
      lCount.textContent = stepText + objText;
      lGoal.textContent = game.active_goal_description || "执行当前目标";
    } else if (queued) {
      lBadge.textContent = "等待切窗后开跑"; lBadge.dataset.state = "warn";
      lCount.textContent = "最多 " + queued.max_steps + " 步";
      lGoal.textContent = queued.description;
    } else if (obj) {
      const auto = Boolean(obj.autonomous);
      lBadge.textContent = obj.auto_continue
        ? (auto ? "自主游玩中" : "总目标推进中")
        : (obj.paused_for_takeover ? "接管暂缓" : (auto ? "自主已停" : "总目标已停"));
      lBadge.dataset.state = obj.auto_continue ? "ok" : (obj.paused_for_takeover ? "warn" : "off");
      lCount.textContent = "已完成 " + obj.completed_steps + "/" + obj.max_auto_steps + " 轮";
      lGoal.textContent = obj.description;
    } else {
      lBadge.textContent = "空闲"; lBadge.dataset.state = "off";
      lCount.textContent = "";
      lGoal.textContent = "当前无活动任务";
    }

    const outcomes = {goal_completed: "上次结果：目标已完成", goal_stuck: "上次结果：已停住", control_released: "上次结果：控制已释放"};
    el("game-plan").textContent = game.current_plan ? "当前计划：" + game.current_plan : "";
    el("live-outcome").textContent = game.last_outcome
      ? [outcomes[game.last_outcome] || game.last_outcome, tReason(game.last_outcome_detail)].filter(Boolean).join(" · ")
      : "";
    el("game-highlight").textContent = game.last_highlight ? "亮点：" + game.last_highlight : "";
    const lines = game.recent_narrative || [];
    el("game-narrative").textContent = lines.length ? "台词：" + lines[lines.length - 1] : "";
    renderAgenda(game.agenda || []);
    renderFacts(game.session_facts || []);
    renderSteps(game.recent_steps || []);

    const decision = game.connected && game.pending_decision;
    el("game-decision").hidden = !decision;
    if (!decision) {
      renderedDecisionId = "";
    } else if (decision.decision_id !== renderedDecisionId) {
      renderedDecisionId = decision.decision_id;
      el("decision-question").textContent = decision.question;
      el("decision-options").replaceChildren(...decision.options.map((option, i) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "primary";
        btn.textContent = (i + 1) + ". " + option;
        btn.disabled = isSessionEnded();
        btn.addEventListener("click", () => runAction(btn, () => api("game/decision", {
          decision_id: decision.decision_id, chosen_index: i,
        }), "已提交分支选择"));
        return btn;
      }));
    }
  }

  el("btn-permit").addEventListener("click", () => {
    const btn = el("btn-permit");
    const p = getStatus()?.game_permit;
    if (p?.armed || p?.arm_pending) {
      runAction(btn, () => api("game/disarm", {}), p.armed ? "已收回游戏控制权" : "已取消等待切窗");
      return;
    }
    runAction(btn, () => api("game/arm", {wait_for_focus: true}), res => (
      res.status === "waiting_focus"
        ? "请切回游戏窗口并松开键鼠，约 2 秒后自动开启代打并开始游玩"
        : "已开启游戏代打，正在观察画面开始游玩"
    ));
  });

  const syncAutoResume = () => {
    const toggle = el("auto-resume-toggle");
    const idle = Math.min(60, Math.max(2, Number(el("auto-resume-idle").value || 5)));
    runAction(toggle, () => api("game/auto-resume", {enabled: toggle.checked, idle_s: idle}),
      toggle.checked ? "已开启接管后空闲 " + idle + " 秒自动接回" : "已关闭空闲自动接回");
  };
  el("auto-resume-toggle").addEventListener("change", syncAutoResume);
  el("auto-resume-idle").addEventListener("change", () => {
    if (el("auto-resume-toggle").checked) syncAutoResume();
  });

  document.querySelectorAll('input[name="task_mode"]').forEach(r => r.addEventListener("change", syncTaskModeUi));
  document.querySelectorAll("[data-preset]").forEach(chip => {
    chip.addEventListener("click", () => {
      const p = PRESETS[chip.dataset.preset];
      if (!p) return;
      const radio = document.querySelector('input[name="task_mode"][value="' + p.mode + '"]');
      if (radio) radio.checked = true;
      syncTaskModeUi();
      el("task-desc").value = p.desc;
      el("task-steps").value = String(p.steps);
      el("task-auto-arm").checked = p.arm;
      setFeedback("已填入快捷任务「" + chip.textContent + "」，点击「开始执行」即可运行", "info");
    });
  });

  el("game-task").addEventListener("submit", event => {
    event.preventDefault();
    const form = event.target;
    if (!form.reportValidity()) return;
    const desc = el("task-desc").value.trim();
    const steps = Number(el("task-steps").value || 8);
    const mode = taskMode();
    const wantArm = el("task-auto-arm").checked;
    const btn = el("btn-task-start");
    runAction(btn, async () => {
      const status = getStatus();
      let armStatus = status?.game_permit?.armed ? "armed" : "off";
      if (wantArm && !status?.game_permit?.armed) {
        const armed = await api("game/arm", {wait_for_focus: true, auto_play: false});
        armStatus = armed.status || "armed";
      }
      if (mode === "autonomous" || mode === "continuous") {
        const payload = mode === "autonomous"
          ? {autonomous: true, description: desc, auto_continue: true}
          : {autonomous: false, description: desc, auto_continue: true, max_auto_steps: Math.min(30, Math.max(1, steps))};
        const res = await api("game/objective", payload);
        return {...res, _arm: armStatus, _mode: mode};
      }
      if (status?.game_objective) await api("game/objective", {clear: true});
      const res = await api("game/goal", {
        description: desc, max_steps: Math.min(20, Math.max(1, steps)), wait_for_arm: wantArm,
      });
      return {...res, _arm: armStatus, _mode: "single"};
    }, res => {
      if (res._mode === "autonomous" || res._mode === "continuous") {
        const tag = res._mode === "autonomous" ? "自主议程" : "有限连续目标";
        return res._arm === "waiting_focus"
          ? tag + "已就绪，请切回游戏窗口并松开键鼠（约 2 秒后自动开跑）"
          : res._arm === "armed"
            ? tag + "已启动，正在规划第一步…"
            : tag + "已保存（开启代打后自动推进）";
      }
      return res.queued
        ? "目标已排队，请切回游戏窗口并松开键鼠（约 2 秒后自动执行）"
        : "目标已下发，正在执行…";
    });
  });

  el("game-hint-form").addEventListener("submit", async event => {
    event.preventDefault();
    const input = el("game-hint-text");
    const original = input.value;
    if (!original.trim()) return;
    const save = el("game-hint-save-long").checked;
    const result = await runAction(el("btn-hint-send"), () => api("game/hint", {
      text: original.trim(), save_long_term: save,
    }), res => !save ? "已发送纠偏提示" : res.saved_long_term
      ? "已发送提示并保存长期经验" : "已发送提示，长期经验未保存");
    if (result?.ok && input.value === original) input.value = "";
    if (result?.saved_long_term) loadKnowledge();
  });

  let knowledgeRequest = 0;
  async function loadKnowledge() {
    const request = ++knowledgeRequest;
    if (isSessionEnded()) return;
    try {
      const {entries} = await api("game/knowledge");
      if (isSessionEnded() || request !== knowledgeRequest) return;
      const items = entries.map(entry => {
        const row = document.createElement("li");
        const [stLabel, stTone] = KNOWLEDGE_STATUS[entry.status] || [entry.status || "已晋升", "ok"];
        const badge = document.createElement("span");
        badge.className = "badge";
        badge.dataset.state = stTone;
        badge.textContent = stLabel;
        const scope = [entry.game_id, entry.mode_id, entry.screen_anchor].filter(Boolean).join("/");
        const stats = entry.pass_count != null ? ` (✓${entry.pass_count}/✗${entry.fail_count || 0})` : "";
        const label = document.createElement("span");
        label.textContent = ` [${scope} · ${entry.kind} · ${entry.source}${stats}] ${entry.content} `;
        const remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = "删除";
        remove.setAttribute("aria-label", "删除经验 · " + entry.content);
        remove.addEventListener("click", async () => {
          remove.disabled = true;
          try {
            await api("game/knowledge/delete", {id: entry.id});
            row.remove();
            await loadKnowledge();
          } catch (error) { setFeedback(error.message, "err"); }
          finally { remove.disabled = isSessionEnded(); }
        });
        row.append(badge, label, remove);
        return row;
      });
      if (!items.length) {
        const empty = document.createElement("li");
        empty.textContent = "暂无游戏长期经验";
        items.push(empty);
      }
      el("game-knowledge-list").replaceChildren(...items);
    } catch (error) { setFeedback(error.message, "err"); }
  }

  async function loadStoryJournal() {
    const list = el("story-episodes-list");
    if (!list || isSessionEnded()) return;
    try {
      const {story} = await api("game/story");
      const eps = story?.episodes || [];
      if (!eps.length) {
        const empty = document.createElement("li");
        empty.className = "muted";
        empty.textContent = "暂无已落盘剧情幕次";
        list.replaceChildren(empty);
        return;
      }
      list.replaceChildren(...eps.slice().reverse().map(ep => {
        const li = document.createElement("li");
        const sp = (ep.speakers || []).length ? `（${ep.speakers.join("、")}）` : "";
        li.textContent = `#${ep.id}${sp} ${ep.summary}`;
        return li;
      }));
    } catch (error) { setFeedback(error.message, "err"); }
  }

  el("refresh-game-knowledge").addEventListener("click", loadKnowledge);
  el("refresh-story-journal")?.addEventListener("click", loadStoryJournal);
  onTabChange(id => {
    if (id === "tab-data") {
      const gameId = el("knowledge-game-id");
      if (!gameId.value) gameId.value = getStatus()?.game_link?.game_id || "";
      loadKnowledge();
      loadStoryJournal();
    }
  });
  el("game-knowledge-form").addEventListener("submit", async event => {
    event.preventDefault();
    const input = el("knowledge-content");
    const original = input.value;
    const result = await runAction(el("add-game-knowledge"), () => api("game/knowledge", {
      game_id: el("knowledge-game-id").value.trim(),
      kind: el("knowledge-kind").value,
      mode_id: el("knowledge-mode-id")?.value.trim() || "",
      screen_anchor: el("knowledge-anchor")?.value.trim() || "",
      content: original.trim(),
    }), "已保存游戏长期经验");
    if (result?.ok) {
      if (input.value === original) input.value = "";
      await loadKnowledge();
    }
  });
  onSessionEnded(() => {
    el("game-knowledge-list").replaceChildren();
    el("story-episodes-list")?.replaceChildren();
  });

  el("btn-hint-clear").addEventListener("click", () => {
    runAction(el("btn-hint-clear"), () => api("game/hint", {clear: true}), "已清空纠偏提示");
  });

  el("btn-task-stop").addEventListener("click", () => {
    runAction(el("btn-task-stop"), () => api("game/objective", {clear: true, cancel_active: true}), "已停止当前任务并清除连续目标");
  });

  syncTaskModeUi();
  onStatus(renderGameStatus);
})();
