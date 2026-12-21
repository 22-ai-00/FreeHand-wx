// Lightweight canonical assistant entry and Gateway status drawer.
// Displays live Hub/adapter state and pairing approvals without altering Freehand's core panels.
(() => {
  const zh = () => document.documentElement.lang === "zh-CN";
  const tr = (en, cn) => (zh() && cn ? cn : en);

  function draw() {
    const rayBtn = $("ray-session");
    const gwBtn = $("gateway-badge");
    if (!rayBtn && !gwBtn) return;
    const info = view.overview?.assistant || null;
    if (rayBtn) {
      const label = rayBtn.querySelector(".ray-label");
      if (label) label.textContent = info?.label || "主生命流 · Ray";
      const isCurrent = Boolean(info?.session_id && view.session === info.session_id);
      const isBusy = Boolean(info?.busy || (isCurrent && atWork(view.state)));
      rayBtn.classList.toggle("current", isCurrent);
      rayBtn.classList.toggle("busy", isBusy);
      rayBtn.title = isBusy
        ? tr("Canonical assistant session (working)", "主生命流 · Ray（运行中）")
        : tr("Canonical assistant session", "主生命流 · Ray");
    }
    if (gwBtn) {
      const gw = info?.gateway || null;
      const connected = gw ? Number(gw.connected || 0) : 0;
      const total = gw ? Number(gw.total || 0) : 0;
      const active = Boolean(gw && gw.started);
      const persistent = Boolean(info?.persistent);
      gwBtn.classList.toggle("active", active);
      gwBtn.classList.toggle("persistent", persistent);
      const text = gwBtn.querySelector(".ray-gw-text");
      if (text) {
        if (active) text.textContent = total ? `${connected}/${total}` : tr("On", "在线");
        else if (persistent) text.textContent = tr("Daemon", "常驻");
        else text.textContent = tr("GW", "网关");
      }
      gwBtn.title = active
        ? tr(`Gateway active (${connected}/${total} adapters)`, `网关已启用（${connected}/${total} 通道在线）`)
        : persistent
          ? tr("Persistent daemon running (gateway inactive)", "常驻守护运行中（网关未启用）")
          : tr("Gateway status", "网关状态");
    }
  }

  async function openCanonical() {
    const existing = view.overview?.assistant?.session_id;
    let sid = existing;
    if (!sid) {
      const res = await api("/api/assistant/session", {});
      sid = res.id;
    }
    $("app").classList.remove("nav");
    drawSideButtons();
    await openSession(sid);
    await loadOverview().catch(() => {});
  }

  function kvRow(label, value) {
    const row = el("div", "gw-kv");
    row.append(el("span", "gw-k", label), el("span", "gw-v", value));
    return row;
  }

  async function renderDrawer(body) {
    body.replaceChildren(el("p", "empty", tr("Loading…", "加载中…")));
    let data;
    try {
      data = await api("/api/gateway/status");
    } catch (err) {
      body.replaceChildren(el("p", "empty", err.message || String(err)));
      return;
    }
    body.replaceChildren();
    const wrap = el("div", "gw-panel");
    const info = data.assistant || {};

    const overview = el("div", "gw-section");
    overview.append(
      el("h3", "", tr("Daemon & Assistant", "守护进程与主生命流")),
      kvRow(tr("Mode", "模式"), info.persistent ? tr("Persistent", "常驻守护") : tr("Ephemeral", "普通模式")),
      kvRow(tr("Gateway", "网关"), data.enabled ? tr("Active", "运行中") : tr("Inactive", "未启用")),
      kvRow(tr("Assistant home", "助手目录"), info.home || "—"),
      kvRow(tr("Canonical session", "主会话"), info.session_id || tr("Not created yet", "尚未创建")),
    );
    const openBtn = el("button", "btn", tr("Open Ray session", "打开主生命流"));
    openBtn.type = "button";
    openBtn.addEventListener("click", guard(openCanonical));
    overview.append(openBtn);
    wrap.append(overview);

    const mem = info.memory || null;
    if (mem) {
      const memSec = el("div", "gw-section");
      memSec.append(
        el("h3", "", tr("Memory & Epoch", "记忆与纪元")),
        kvRow(tr("Epoch", "当前纪元"), `${mem.epoch_id || 1} (${mem.rollovers || 0} ${tr("rollovers", "次滚动")})`),
        kvRow(tr("Episodes", "记忆条数"), String(mem.episodes || 0)),
        kvRow(
          tr("Snapshots", "快照提交"),
          mem.git_initialized
            ? `${mem.git_commits || 0}${mem.git_head ? ` @ ${mem.git_head}` : ""}`
            : tr("Not initialized", "未初始化"),
        ),
      );
      wrap.append(memSec);
    }

    const wk = info.workers || null;
    if (wk) {
      const wkSec = el("div", "gw-section");
      wkSec.append(
        el("h3", "", tr("Background Workers", "后台 Worker 池")),
        kvRow(
          tr("Pool", "并发池"),
          `${wk.running || 0} ${tr("running", "运行中")}, ${wk.queued || 0} ${tr("queued", "排队")} `
          + `(max ${wk.max_concurrent || 4})`,
        ),
      );
      const recent = Array.isArray(wk.recent) ? wk.recent : [];
      if (!recent.length) {
        wkSec.append(el("p", "empty", tr("No background workers yet.", "暂无后台 Worker 任务。")));
      } else {
        for (const w of recent) {
          const card = el("div", "gw-item");
          const head = el("div", "gw-item-head");
          const dotCls = w.status === "completed" ? "ok"
            : (w.status === "running" || w.status === "queued") ? "warn" : "err";
          head.append(
            el("span", "gw-state-dot " + dotCls),
            el("strong", "", w.title || w.id),
            el("span", "gw-badge", w.status || "unknown"),
          );
          card.append(head);
          const snippet = w.result_summary || w.error || w.cwd || "";
          card.append(el("div", "gw-meta", snippet ? `${w.id} · ${snippet}` : w.id));
          const actions = el("div", "gw-actions");
          if (w.session_id) {
            const jumpBtn = el("button", "btn", tr("Open session", "打开会话"));
            jumpBtn.type = "button";
            jumpBtn.addEventListener("click", guard(async () => {
              $("app").classList.remove("nav");
              drawSideButtons();
              await openSession(w.session_id);
            }));
            actions.append(jumpBtn);
          }
          if (w.status === "running" || w.status === "queued") {
            const cancelBtn = el("button", "btn", tr("Cancel", "取消"));
            cancelBtn.type = "button";
            cancelBtn.addEventListener("click", guard(async () => {
              await api(`/api/assistant/workers/${encodeURIComponent(w.id)}/cancel`, {});
              toast(tr(`Canceled ${w.id}`, `已取消 ${w.id}`));
              await renderDrawer(body);
            }));
            actions.append(cancelBtn);
          }
          if (actions.childNodes.length) card.append(actions);
          wkSec.append(card);
        }
      }
      wrap.append(wkSec);
    }

    const bud = info.budget || null;
    if (bud) {
      const budSec = el("div", "gw-section");
      const unlim = tr("unlimited", "无限制");
      const costMax = bud.daily_max_cost_usd == null ? unlim : `$${Number(bud.daily_max_cost_usd).toFixed(2)}`;
      const turnMax = bud.daily_max_turns == null ? unlim : String(bud.daily_max_turns);
      const runMax = bud.daily_max_runs == null ? unlim : String(bud.daily_max_runs);
      const costText = `$${Number(bud.cost_usd || 0).toFixed(2)} / ${costMax}`;
      const turnText = `${bud.turns || 0} / ${turnMax}`;
      const runText = `${bud.runs || 0} / ${runMax}`;
      const statusText = bud.tripped ? tr("Tripped", "已熔断")
        : bud.wind_down ? tr("Wind-down", "即将达限")
        : bud.unlimited ? tr("Unlimited", "无限制") : tr("OK", "正常");
      budSec.append(
        el("h3", "", tr("Autonomous Budget", "自主预算守卫")),
        kvRow(tr("Status", "状态"), statusText),
        kvRow(tr("Cost", "费用"), costText),
        kvRow(tr("Turns", "轮次"), turnText),
        kvRow(tr("Runs", "运行次数"), runText),
      );
      if (bud.trip_reason) budSec.append(el("div", "gw-err", bud.trip_reason));
      wrap.append(budSec);
    }

    const sch = info.schedules || null;
    if (sch) {
      const schSec = el("div", "gw-section");
      schSec.append(
        el("h3", "", tr("Schedules", "定时与触发器")),
        kvRow(
          tr("Summary", "概况"),
          `${sch.enabled || 0} ${tr("enabled", "启用")}, ${sch.paused || 0} ${tr("paused", "暂停")}`,
        ),
      );
      const recentSch = Array.isArray(sch.recent) ? sch.recent : [];
      if (!recentSch.length) {
        schSec.append(el("p", "empty", tr("No schedules configured yet.", "暂无定时或事件任务。")));
      } else {
        for (const s of recentSch) {
          const card = el("div", "gw-item");
          const head = el("div", "gw-item-head");
          const dotCls = !s.enabled ? "warn"
            : s.last_status === "budget_exceeded" || s.last_status === "failed" ? "err" : "ok";
          head.append(
            el("span", "gw-state-dot " + dotCls),
            el("strong", "", s.name || s.id),
            el("span", "gw-badge", s.kind || "cron"),
          );
          card.append(head);
          const spec = s.expr || (s.interval_s ? `every ${s.interval_s}s` : (s.watch_path || s.run_at_iso || s.kind));
          const metaParts = [s.id, spec, s.target || "worker"];
          if (s.last_status) metaParts.push(`last=${s.last_status}`);
          card.append(el("div", "gw-meta", metaParts.join(" · ")));
          const actions = el("div", "gw-actions");
          const runBtn = el("button", "btn", tr("Run", "立即运行"));
          runBtn.type = "button";
          runBtn.addEventListener("click", guard(async () => {
            await api(`/api/assistant/schedules/${encodeURIComponent(s.id)}/run`, {});
            toast(tr(`Triggered ${s.name || s.id}`, `已触发 ${s.name || s.id}`));
            await renderDrawer(body);
          }));
          const toggleAction = s.enabled ? "disable" : "enable";
          const toggleBtn = el("button", "btn", s.enabled ? tr("Pause", "暂停") : tr("Resume", "恢复"));
          toggleBtn.type = "button";
          toggleBtn.addEventListener("click", guard(async () => {
            await api(`/api/assistant/schedules/${encodeURIComponent(s.id)}/${toggleAction}`, {});
            toast(tr(
              s.enabled ? `Paused ${s.name || s.id}` : `Resumed ${s.name || s.id}`,
              s.enabled ? `已暂停 ${s.name || s.id}` : `已恢复 ${s.name || s.id}`,
            ));
            await renderDrawer(body);
          }));
          actions.append(runBtn, toggleBtn);
          card.append(actions);
          schSec.append(card);
        }
      }
      wrap.append(schSec);
    }

    const ideas = info.ideas || null;
    if (ideas) {
      const ideaSec = el("div", "gw-section");
      ideaSec.append(
        el("h3", "", tr("Ideas", "灵感池")),
        kvRow(
          tr("Pool", "概况"),
          `${ideas.open || 0} ${tr("open", "待探索")}, ${ideas.exploring || 0} ${tr("exploring", "探索中")}, `
          + `${ideas.done || 0} ${tr("done", "已完成")}`,
        ),
      );
      const recentIdeas = Array.isArray(ideas.recent) ? ideas.recent : [];
      if (!recentIdeas.length) {
        ideaSec.append(el("p", "empty", tr("No active ideas yet.", "暂无活跃灵感。")));
      } else {
        for (const item of recentIdeas) {
          const card = el("div", "gw-item");
          const head = el("div", "gw-item-head");
          head.append(
            el("span", "gw-state-dot " + (item.status === "exploring" ? "warn" : "ok")),
            el("strong", "", item.title || item.id),
            el("span", "gw-badge", `p${item.priority || 3} · ${item.status || "open"}`),
          );
          card.append(head);
          const meta = item.tags_text ? `${item.id} · ${item.tags_text}` : item.id;
          card.append(el("div", "gw-meta", meta));
          ideaSec.append(card);
        }
      }
      wrap.append(ideaSec);
    }

    const rsi = info.rsi || null;
    if (rsi) {
      const rsiSec = el("div", "gw-section");
      rsiSec.append(
        el("h3", "", tr("Self-Evolution (RSI)", "代码级自进化 (RSI)")),
        kvRow(tr("Mode", "模式"), rsi.mode || "auto"),
        kvRow(
          tr("Summary", "概况"),
          `${rsi.promoted || 0} ${tr("promoted", "已发布")}, `
          + `${rsi.awaiting_confirm || 0} ${tr("awaiting", "待确认")}, `
          + `${rsi.rolled_back || 0} ${tr("rolled back", "已回滚")}`,
        ),
      );
      if (rsi.latest_promoted) {
        const vetoBtn = el("button", "btn", tr("Veto last code", "回滚上次代码改动"));
        vetoBtn.type = "button";
        vetoBtn.addEventListener("click", guard(async () => {
          await api("/api/assistant/rsi/veto", {});
          toast(tr("Rollback initiated via Watchdog", "已通过 Watchdog 发起代码回滚"));
          await renderDrawer(body);
        }));
        rsiSec.append(vetoBtn);
      }
      const recentRsi = Array.isArray(rsi.recent) ? rsi.recent : [];
      if (!recentRsi.length) {
        rsiSec.append(el("p", "empty", tr("No RSI experiments yet.", "暂无 RSI 实验记录。")));
      } else {
        for (const e of recentRsi) {
          const card = el("div", "gw-item");
          const head = el("div", "gw-item-head");
          const dotCls = e.status === "promoted" ? "ok"
            : (e.status === "awaiting_confirm" || e.status === "running" || e.status === "verifying")
              ? "warn" : "err";
          head.append(
            el("span", "gw-state-dot " + dotCls),
            el("strong", "", e.hypothesis || e.id),
            el("span", "gw-badge", e.status || "planned"),
          );
          card.append(head);
          const metaParts = [e.id];
          if (e.candidate_commit) metaParts.push(e.candidate_commit.slice(0, 8));
          if (e.error) metaParts.push(e.error);
          card.append(el("div", "gw-meta", metaParts.join(" · ")));
          if (e.status === "awaiting_confirm") {
            const actions = el("div", "gw-actions");
            const promoBtn = el("button", "btn", tr("Promote", "发布"));
            promoBtn.type = "button";
            promoBtn.addEventListener("click", guard(async () => {
              await api(`/api/assistant/rsi/${encodeURIComponent(e.id)}/promote`, {});
              toast(tr(`Promoting ${e.id}`, `正在发布 ${e.id}`));
              await renderDrawer(body);
            }));
            const rejBtn = el("button", "btn", tr("Reject", "拒绝"));
            rejBtn.type = "button";
            rejBtn.addEventListener("click", guard(async () => {
              await api(`/api/assistant/rsi/${encodeURIComponent(e.id)}/reject`, {});
              toast(tr(`Rejected ${e.id}`, `已拒绝 ${e.id}`));
              await renderDrawer(body);
            }));
            actions.append(promoBtn, rejBtn);
            card.append(actions);
          }
          rsiSec.append(card);
        }
      }
      wrap.append(rsiSec);
    }

    const prov = info.providers || null;
    if (prov) {
      const provSec = el("div", "gw-section");
      provSec.append(
        el("h3", "", tr("Model Providers", "模型与订阅配置")),
        kvRow(tr("Active profile", "当前配置"), prov.active || tr("None (defaults/env)", "无（默认/环境变量）")),
      );
      const fbs = Array.isArray(prov.fallbacks) ? prov.fallbacks : [];
      if (fbs.length) {
        const cd = Number(prov.fallback_cooldown_seconds || 0);
        provSec.append(kvRow(
          tr("Fallback chain", "备用降级链"),
          `${fbs.join(" → ")} (${tr("Cooldown", "冷却")} ${cd}s)`,
        ));
      }
      const fbState = prov.fallback_state || null;
      if (fbState && fbState.degraded) {
        provSec.append(kvRow(
          tr("Degraded", "降级中"),
          tr(
            `active fallback ${fbState.active_fallback || "none"} (retry in ${fbState.cooldown_remaining_s || 0}s)`,
            `当前备用 ${fbState.active_fallback || "无"}（${fbState.cooldown_remaining_s || 0}s 后重试主模型）`,
          ),
        ));
      }
      const profList = Array.isArray(prov.profiles) ? prov.profiles : [];
      if (!profList.length) {
        provSec.append(el("p", "empty", tr("No saved provider profiles yet.", "暂无已保存的模型配置。")));
      } else {
        for (const p of profList) {
          const card = el("div", "gw-item");
          const head = el("div", "gw-item-head");
          head.append(
            el("span", "gw-state-dot " + (p.active ? "ok" : "warn")),
            el("strong", "", p.name || "profile"),
            el("span", "gw-badge", p.protocol || "openai-chat"),
          );
          card.append(head);
          const keyLabel = p.api_key_masked || (p.api_key_env ? `env:${p.api_key_env}` : (p.auth || "auto"));
          const fbTag = p.fallback_order ? ` · fb#${p.fallback_order}` : "";
          card.append(el("div", "gw-meta", `${p.model || "(unset)"} · ${keyLabel}${fbTag}`));
          if (!p.active) {
            const actions = el("div", "gw-actions");
            const useBtn = el("button", "btn", tr("Use", "切换"));
            useBtn.type = "button";
            useBtn.addEventListener("click", guard(async () => {
              await api("/api/assistant/providers/use", { name: p.name });
              toast(tr(`Switched to ${p.name}`, `已切换至 ${p.name}`));
              await renderDrawer(body);
            }));
            actions.append(useBtn);
            card.append(actions);
          }
          provSec.append(card);
        }
      }
      wrap.append(provSec);
    }

    const adaptersSec = el("div", "gw-section");
    const adaptersHead = el("div", "gw-item-head");
    adaptersHead.append(el("h3", "", tr("Adapters", "通道适配器")));
    const reloadBtn = el("button", "btn", tr("Reload", "热重载"));
    reloadBtn.type = "button";
    reloadBtn.addEventListener("click", guard(async () => {
      await api("/api/gateway/reload", {});
      toast(tr("Gateway adapters reloaded", "网关通道已热重载"));
      await renderDrawer(body);
    }));
    adaptersHead.append(reloadBtn);
    adaptersSec.append(adaptersHead);
    const adapters = data.adapters || [];
    if (!adapters.length) {
      adaptersSec.append(el("p", "empty", tr("No active adapters.", "暂无运行中的适配器。")));
    } else {
      for (const st of adapters) {
        const card = el("div", "gw-item");
        const head = el("div", "gw-item-head");
        const dot = el("span", "gw-state-dot " + (st.state === "connected" ? "ok"
          : st.state === "error" ? "err" : "warn"));
        head.append(dot, el("strong", "", st.platform || "adapter"), el("span", "gw-badge", st.state || "unknown"));
        card.append(head);
        if (st.reconnects) card.append(el("div", "gw-meta", tr(`Reconnects: ${st.reconnects}`, `重连次数：${st.reconnects}`)));
        if (st.error) card.append(el("div", "gw-err", st.error));
        if (st.platform === "feishu" && data.enabled && (data.owners?.feishu || []).length) {
          const actions = el("div", "gw-actions");
          const cardBtn = el("button", "btn", tr("Send secret card", "发送密文录入卡"));
          cardBtn.type = "button";
          cardBtn.addEventListener("click", guard(async () => {
            await api("/api/gateway/secret-card", { kind: "provider" });
            toast(tr("Secret card sent to Feishu", "已向飞书发送密文录入卡"));
          }));
          actions.append(cardBtn);
          card.append(actions);
        }
        adaptersSec.append(card);
      }
    }
    wrap.append(adaptersSec);

    const pairings = data.pairings || [];
    if (pairings.length) {
      const pairSec = el("div", "gw-section");
      pairSec.append(el("h3", "", tr("Pending Pairing Requests", "待审批配对请求")));
      for (const p of pairings) {
        const card = el("div", "gw-item gw-pair");
        const infoBox = el("div", "gw-pair-info");
        infoBox.append(el("strong", "", p.code), el("div", "gw-meta", `${p.platform}:${p.user_id}`));
        const approveBtn = el("button", "btn", tr("Approve", "批准"));
        approveBtn.type = "button";
        approveBtn.addEventListener("click", guard(async () => {
          await api("/api/gateway/approve", { code: p.code, platform: p.platform, user_id: p.user_id });
          toast(tr(`Approved ${p.platform}:${p.user_id}`, `已批准 ${p.platform}:${p.user_id}`));
          await renderDrawer(body);
        }));
        card.append(infoBox, approveBtn);
        pairSec.append(card);
      }
      wrap.append(pairSec);
    }

    const ownersSec = el("div", "gw-section");
    ownersSec.append(el("h3", "", tr("Paired Owners", "已配对主人")));
    const ownerEntries = Object.entries(data.owners || {}).filter(([, ids]) => Array.isArray(ids) && ids.length);
    if (!ownerEntries.length) {
      ownersSec.append(el("p", "empty", tr("No paired owners yet.", "尚未配对主人。")));
    } else {
      for (const [platform, ids] of ownerEntries) {
        ownersSec.append(kvRow(platform, ids.join(", ")));
      }
    }
    wrap.append(ownersSec);

    const bindSec = el("div", "gw-section");
    bindSec.append(el("h3", "", tr("Group Bindings", "群聊绑定")));
    const bindEntries = Object.entries(data.bindings || {});
    if (!bindEntries.length) {
      bindSec.append(el("p", "empty", tr("No group bindings.", "暂无群聊绑定。")));
    } else {
      for (const [key, rec] of bindEntries) {
        bindSec.append(kvRow(key, rec.mode === "project" ? (rec.path || "project") : tr("Canonical", "主生命流")));
      }
    }
    wrap.append(bindSec);

    body.append(wrap);
  }

  function openGatewayDrawer() {
    const body = el("div", "gw-drawer-body");
    const refresh = el("button", "icon", "");
    refresh.type = "button";
    refresh.title = tr("Refresh", "刷新");
    refresh.setAttribute("aria-label", refresh.title);
    refresh.append(icon("refresh"));
    refresh.addEventListener("click", () => renderDrawer(body));
    openDrawer("gateway", tr("Gateway", "网关"), [refresh], body);
    renderDrawer(body);
  }

  const rayBtn = $("ray-session");
  if (rayBtn) rayBtn.addEventListener("click", guard(openCanonical));
  const gwBtn = $("gateway-badge");
  if (gwBtn) gwBtn.addEventListener("click", openGatewayDrawer);

  window.freehandGateway = { draw, openDrawer: openGatewayDrawer, openCanonical };
  draw();
})();
