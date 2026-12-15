"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const pad = $("pad"), points = $("points");
  const fragment = new URLSearchParams(location.hash.slice(1));
  let token = fragment.get("token") || (location.hash.slice(1).includes("=") ? "" : location.hash.slice(1));
  try {
    token = token || sessionStorage.getItem("touch-relay-token") || "";
    if (token) sessionStorage.setItem("touch-relay-token", token);
  } catch (_) { /* Fragment remains sufficient when browser storage is unavailable. */ }
  if (location.hash) history.replaceState(null, "", location.pathname);
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  const controller = Array.from(bytes, x => x.toString(16).padStart(2, "0")).join("");
  const local = new Map();
  let nextId = 1, localMax = 0, lease = "", running = false, busy = false, mode = null;
  let queue = [], sending = false, requestAbort = null, generation = 0, polling = false;
  let lastConfirmedSeq = 0;

  const message = text => { $("message").textContent = text; };
  function controls() {
    $("start").disabled = running || busy || !token || !mode;
    $("release").disabled = !running || busy;
    $("stop").disabled = !running || busy;
  }
  function renderMode(nextMode) {
    if (!["probe", "game"].includes(nextMode) || nextMode === mode) return;
    mode = nextMode;
    const game = mode === "game";
    document.title = game ? "原神触控测试" : "iPhone 多点触控验证";
    $("title").textContent = game ? "原神触控测试" : "多点触控验证";
    $("mode-label").textContent = game ? "仅触控输入 · 画面看 Mac" : "iPhone → Windows 独立探针";
    $("start").textContent = game ? "开始游戏触控" : "开始测试";
    $("note").textContent = game
      ? "手机计数不代表游戏已处理。切换后台、断连或停止后自动释放；本页只传触控输入，画面看 Mac。"
      : "手机计数不代表 Windows 已收到。切换后台、断连或停止后自动释放；本页不控制游戏。";
    if (!running) message(game
      ? "点击“开始游戏触控”后，在下方区域操作；实际游戏效果请看 Mac。"
      : "点击开始，再在下方区域放入两根手指。");
    controls();
  }
  function clearLocal() { local.clear(); renderLocal(); }
  function renderLocal() {
    $("local").textContent = local.size;
    localMax = Math.max(localMax, local.size);
    $("local-max").textContent = localMax;
    const rect = pad.getBoundingClientRect();
    points.setAttribute("viewBox", `0 0 ${rect.width} ${rect.height}`);
    points.replaceChildren();
    for (const p of local.values()) {
      const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
      circle.setAttribute("cx", p.x * rect.width); circle.setAttribute("cy", p.y * rect.height);
      circle.setAttribute("r", "25");
      const label = document.createElementNS("http://www.w3.org/2000/svg", "text");
      label.setAttribute("x", p.x * rect.width); label.setAttribute("y", p.y * rect.height);
      label.textContent = p.id;
      points.append(circle, label);
    }
  }
  function renderStatus(data) {
    renderMode(data.mode);
    const ack = data.ack;
    $("remaining").textContent = `剩余 ${Math.ceil(data.remaining_seconds)} 秒`;
    if (!ack) {
      $("remote").textContent = "未到达";
      $("remote-detail").textContent = "等待真实 WM_TOUCH 回执";
    } else if (ack.selftest) {
      $("remote").textContent = "模拟回执";
      $("remote-detail").textContent = "不计入手机 → Windows 验收";
    } else if (data.ack_age_ms > 1000) {
      $("remote").textContent = "确认已过期";
      $("remote-detail").textContent = `最后确认 ${ack.active_count} 指 · 最多 ${ack.max_active} 指`;
    } else {
      lastConfirmedSeq = ack.seq;
      $("remote").textContent = `${ack.active_count} 指`;
      const reason = ack.reason === "timeout" ? " · 超时释放" : ack.reason === "shutdown" ? " · 探针退出" : "";
      const recovered = ack.phase_recovered ? " · 相位已恢复" : "";
      $("remote-detail").textContent = `Windows 最多 ${ack.max_active} 指 · #${ack.seq}${reason}${recovered}`;
    }
    $("transport").textContent = running ? `中继 #${data.last_seq} · Windows #${lastConfirmedSeq || "—"}` : "已停止";
  }
  async function api(path, body, opts = {}) {
    const abort = new AbortController();
    if (opts.frame) requestAbort = abort;
    const timer = setTimeout(() => abort.abort(), opts.keepalive ? 700 : 600);
    try {
      const headers = { "X-Session-Token": token, "X-Controller-Id": controller };
      if (opts.lease !== undefined ? opts.lease : lease) headers["X-Session-Lease"] = opts.lease !== undefined ? opts.lease : lease;
      if (body !== undefined) headers["Content-Type"] = "application/json";
      const response = await fetch(path, { method: body === undefined ? "GET" : "POST", headers,
        body: body === undefined ? undefined : JSON.stringify(body), cache: "no-store", credentials: "omit",
        signal: abort.signal, keepalive: Boolean(opts.keepalive) });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      return data;
    } finally { clearTimeout(timer); if (opts.frame && requestAbort === abort) requestAbort = null; }
  }
  function snapshot(changedId, phase) {
    return Array.from(local.values(), p => ({id: p.id, phase: p.id === changedId ? phase : 2, x: p.x, y: p.y}));
  }
  function enqueue(contacts, kind) {
    if (!running || busy) return;
    if (kind === "move" && queue.length && queue[queue.length - 1].kind === "move") queue[queue.length - 1] = {contacts, kind};
    else queue.push({contacts, kind});
    if (queue.length > 32) { stopWith("触控请求积压，已停止并释放。请重新开始。"); return; }
    pump();
  }
  async function pump() {
    if (sending || !running || busy || !queue.length) return;
    sending = true;
    const mine = generation;
    try {
      while (running && !busy && mine === generation && queue.length) {
        const frame = queue.shift();
        const data = await api("/frame", {contacts: frame.contacts}, {frame: true});
        if (mine === generation) renderStatus(data);
      }
    } catch (_) {
      if (mine === generation) stopWith("连接中断，已停止；中继与 Windows 看门狗将释放触点。");
    } finally {
      sending = false;
      if (running && !busy && queue.length) pump();
    }
  }
  async function reset(stop, text, keepalive = false) {
    if (!lease) { running = false; controls(); return; }
    busy = true; generation++; queue = [];
    if (requestAbort) requestAbort.abort();
    clearLocal();
    const oldLease = lease;
    if (stop) running = false;
    controls();
    try {
      const data = await api("/reset", {stop}, {lease: oldLease, keepalive});
      lease = data.lease || "";
      renderStatus(data);
      message(text);
    } catch (_) {
      running = false; lease = "";
      message("释放请求未确认；800 毫秒失联保护会释放。请重新开始。");
    } finally { busy = false; controls(); }
  }
  function stopWith(text) { if (running && !busy) void reset(true, text); }
  $("start").addEventListener("click", async () => {
    busy = true; controls();
    try {
      const data = await api("/session", {});
      lease = data.lease; running = true; generation++; clearLocal();
      localMax = 0; $("local-max").textContent = "0";
      renderStatus(data); message(mode === "game"
        ? "已开始游戏触控。右侧显示 Windows 回执；实际游戏效果请看 Mac。"
        : "已开始。放入两根手指，观察右侧 Windows 确认。");
    } catch (error) {
      message(error.message === "controller_busy" ? "另一个页面正在控制；停止该页面后重试。" : "无法开始，请使用本次测试的新链接。");
    } finally { busy = false; controls(); }
  });
  $("release").addEventListener("click", () => void reset(false, "已释放。请抬起所有手指，再重新触碰。"));
  $("stop").addEventListener("click", () => void reset(true, "已停止。"));

  function position(x, y) {
    const r = pad.getBoundingClientRect();
    return {x: Math.min(1, Math.max(0, (x - r.left) / r.width)), y: Math.min(1, Math.max(0, (y - r.top) / r.height))};
  }
  function contact(kind, key, x, y) {
    if (!running || busy) return;
    if (kind === "down") {
      if (local.has(key) || local.size >= 10) return;
      const p = {id: nextId++, ...position(x, y)};
      local.set(key, p); enqueue(snapshot(p.id, 1), "edge");
    } else {
      const p = local.get(key);
      if (!p) return;
      Object.assign(p, position(x, y));
      if (kind === "move") enqueue(snapshot(), "move");
      else { enqueue(snapshot(p.id, 3), "edge"); local.delete(key); }
    }
    renderLocal();
  }
  if (window.PointerEvent) {
    pad.addEventListener("pointerdown", event => {
      if (event.pointerType !== "touch") return;
      event.preventDefault();
      if (!running || busy) return;
      try { pad.setPointerCapture(event.pointerId); } catch (_) {}
      contact("down", event.pointerId, event.clientX, event.clientY);
    });
    for (const [eventName, kind] of [["pointermove", "move"], ["pointerup", "up"], ["pointercancel", "up"]]) {
      pad.addEventListener(eventName, event => {
        if (event.pointerType !== "touch") return;
        event.preventDefault(); contact(kind, event.pointerId, event.clientX, event.clientY);
      });
    }
    pad.addEventListener("lostpointercapture", event => {
      const p = local.get(event.pointerId);
      if (p && running) { enqueue(snapshot(p.id, 3), "edge"); local.delete(event.pointerId); renderLocal(); }
    });
  } else {
    for (const [eventName, kind] of [["touchstart", "down"], ["touchmove", "move"], ["touchend", "up"], ["touchcancel", "up"]]) {
      pad.addEventListener(eventName, event => {
        event.preventDefault();
        for (const t of event.changedTouches) contact(kind, t.identifier, t.clientX, t.clientY);
      }, {passive: false});
    }
  }
  setInterval(() => { if (running && !busy) enqueue(snapshot(), "move"); }, 180);
  setInterval(async () => {
    if (!token || polling || document.hidden) return;
    polling = true;
    try {
      const data = await api("/status"); renderStatus(data);
      if (running && !data.running && !busy) stopWith("中继已超时释放，请重新开始。");
    } catch (_) {
      if (running) stopWith("状态连接中断，已停止；失联保护会释放触点。");
      $("remote").textContent = "未到达";
      $("remote-detail").textContent = "状态连接不可用";
    } finally { polling = false; }
  }, 250);
  const background = () => { if (running && !busy) void reset(true, "页面离开前台，已停止。", true); };
  document.addEventListener("visibilitychange", () => { if (document.hidden) background(); });
  window.addEventListener("pagehide", background);
  window.addEventListener("resize", () => { if (local.size) stopWith("触控区域尺寸改变，已释放；请重新开始。"); renderLocal(); });
  if (!token) message("链接缺少本次会话令牌，请打开 Mac 提供的完整测试链接。");
  controls(); renderLocal();
})();
