/* ============================================================
   MC Link 控制台前端逻辑（无依赖）
   ============================================================ */
"use strict";

const $ = (id) => document.getElementById(id);

let S = null;                 // 最近一次 /api/state 快照
let logsSince = 0;            // 控制台日志游标
let logsReady = false;        // 是否已收到过第一次日志响应
let tlogSince = 0;            // 房间日志游标
let propsLoaded = false;
let formInited = false;
let restartPending = false;
let busyStart = false;
let busyBackup = false;
let lanKey = "";
let playersKey = "";
let cmdHistory = [];
let cmdHistoryIdx = -1;
const MAX_CONSOLE_LINES = 700;

/* ---------------------------------------------------------- 基础工具 */
async function api(path, body) {
  const opt = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, opt);
  let data;
  try { data = await res.json(); } catch (e) { data = { ok: false, error: "响应解析失败" }; }
  return data;
}

function toast(msg, type = "", ms = 3200) {
  const box = $("toasts");
  const el = document.createElement("div");
  el.className = "toast " + type;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => {
    el.classList.add("out");
    setTimeout(() => el.remove(), 280);
  }, ms);
}

async function copyText(text, label) {
  let ok = false;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch (e) { ok = false; }
  if (!ok) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    ta.remove();
  }
  if (ok) toast(`${label || "内容"}已复制：${text}`, "ok", 2200);
  else toast("复制失败，请手动选择复制", "err");
}

function fmtUptime(sec) {
  if (!sec || sec < 0) return "";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) return `已运行 ${h} 小时 ${m} 分`;
  if (m > 0) return `已运行 ${m} 分 ${s} 秒`;
  return `已运行 ${s} 秒`;
}

function setSelectValue(sel, val) {
  const v = String(val);
  if (![...sel.options].some((o) => o.value === v)) {
    const opt = document.createElement("option");
    opt.value = v;
    opt.textContent = /^\d+$/.test(v) ? `${v} MB` : v;
    sel.appendChild(opt);
  }
  sel.value = v;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* ---------------------------------------------------------- 数据加载 */
async function loadVersions() {
  try {
    const r = await api("/api/versions");
    if (!r.ok) return;
    const sel = $("sel-version");
    const current = sel.value;
    sel.innerHTML = "";
    const latest = (r.latest && r.latest.release) || "";
    sel.add(new Option(latest ? `最新正式版（${latest}）` : "最新正式版", ""));
    (r.releases || []).forEach((v) => sel.add(new Option(v.id, v.id)));
    if (current && [...sel.options].some((o) => o.value === current)) sel.value = current;
  } catch (e) { /* 忽略，使用默认选项 */ }
}

async function loadProperties() {
  try {
    const r = await api("/api/properties");
    if (!r.ok) return;
    fillProps(r.properties || {});
    propsLoaded = true;
  } catch (e) { /* ignore */ }
}

function fillProps(p) {
  $("prop-motd").value = p.motd || "";
  $("prop-max-players").value = p["max-players"] || "10";
  $("prop-gamemode").value = p.gamemode || "survival";
  $("prop-difficulty").value = p.difficulty || "normal";
  $("prop-view-distance").value = p["view-distance"] || "8";
  $("prop-pvp").checked = p.pvp === "true";
  $("prop-allow-nether").checked = p["allow-nether"] !== "false";
  $("prop-white-list").checked = p["white-list"] === "true";
  $("prop-allow-flight").checked = p["allow-flight"] === "true";
  $("in-port").value = p["server-port"] || "25565";
  applyModeUI((p["online-mode"] || "false") !== "true");
}

function applyModeUI(offline) {
  const box = $("mode-box");
  box.classList.toggle("offline", offline);
  box.classList.toggle("online", !offline);
  $("mode-name").textContent = offline ? "离线模式" : "正版验证";
  $("mode-desc").textContent = offline
    ? "离线账号 / 第三方启动器（PCL2、HMCL、BakaXL 等）可以直接进服，不需要正版。"
    : "只允许正版账号登录，离线账号会被拒绝进入（适合只和正版朋友玩）。";
  $("seg-mode").querySelectorAll("button[data-mode]").forEach((b) => {
    b.classList.toggle("active", (b.dataset.mode === "offline") === offline);
  });
}

async function loadBackups() {
  try {
    const r = await api("/api/backups");
    if (!r.ok) return;
    renderBackups(r.backups || []);
  } catch (e) { /* ignore */ }
}

function renderBackups(list) {
  const box = $("backup-list");
  box.innerHTML = "";
  if (!list.length) {
    box.innerHTML = '<div class="empty">还没有备份，点右上角「立即备份」</div>';
    return;
  }
  list.forEach((b) => {
    const item = document.createElement("div");
    item.className = "backup-item";
    const meta = document.createElement("div");
    meta.className = "meta";
    const name = document.createElement("div");
    name.className = "name";
    name.textContent = b.name;
    const sub = document.createElement("div");
    sub.className = "sub";
    sub.textContent = `${b.time} · ${b.size_text}`;
    meta.appendChild(name);
    meta.appendChild(sub);
    const btn = document.createElement("button");
    btn.className = "btn btn-small btn-ghost";
    btn.textContent = "恢复";
    btn.addEventListener("click", async () => {
      if (!confirm(`确定用备份「${b.name}」覆盖当前存档吗？\n当前存档会被替换，无法撤销。`)) return;
      const r = await api("/api/backup/restore", { name: b.name });
      if (r.ok) toast("存档已恢复，启动服务器即可生效", "ok");
      else toast(r.error || "恢复失败", "err");
      loadBackups();
    });
    item.appendChild(meta);
    item.appendChild(btn);
    box.appendChild(item);
  });
}

/* ---------------------------------------------------------- 轮询 */
let connFailCount = 0;

function setConnLost(lost) {
  const el = $("conn-lost");
  if (el) el.classList.toggle("hidden", !lost);
}

async function pollState() {
  try {
    const r = await api("/api/state");
    if (!r || !r.ok) throw new Error("bad state");
    connFailCount = 0;
    setConnLost(false);
    S = r.state;
    render();
    // 重启流程：等服务器停稳后再启动
    if (restartPending && S.server.status === "stopped") {
      restartPending = false;
      startServer();
    }
  } catch (e) {
    // 连续失败 3 次（约 3 秒）才提示，避免偶发抖动
    connFailCount += 1;
    if (connFailCount >= 3) setConnLost(true);
  }
}

async function pollLogs() {
  try {
    const r = await api("/api/logs?since=" + logsSince);
    if (!r || !r.ok) return;
    if (!logsReady) {
      logsReady = true;
      const ph = $("console").querySelector(".console-empty");
      if (ph) ph.textContent = "暂无日志。启动服务器后，这里会实时显示服务端输出。";
    }
    if (r.lines && r.lines.length) appendLogs(r.lines);
    logsSince = r.last;
  } catch (e) { /* ignore */ }
}

async function pollTunnelLogs() {
  try {
    const r = await api("/api/tunnel/logs?since=" + tlogSince);
    if (!r || !r.ok) return;
    if (r.lines && r.lines.length) appendTunnelLogs(r.lines);
    tlogSince = r.last;
  } catch (e) { /* ignore */ }
}

function appendLogs(lines) {
  const box = $("console");
  const empty = box.querySelector(".console-empty");
  if (empty) empty.remove();
  const frag = document.createDocumentFragment();
  lines.forEach((ln) => {
    const row = document.createElement("div");
    row.className = "log-line lv-" + (ln.level || "info");
    const t = document.createElement("span");
    t.className = "t";
    t.textContent = ln.t;
    const text = document.createElement("span");
    text.className = "text";
    text.textContent = ln.text;
    row.appendChild(t);
    row.appendChild(text);
    frag.appendChild(row);
  });
  box.appendChild(frag);
  while (box.childElementCount > MAX_CONSOLE_LINES) box.firstElementChild.remove();
  if ($("chk-autoscroll").checked) box.scrollTop = box.scrollHeight;
}

function appendTunnelLogs(lines) {
  const box = $("tunnel-log");
  const frag = document.createDocumentFragment();
  lines.forEach((ln) => {
    const row = document.createElement("div");
    const t = document.createElement("span");
    t.className = "t";
    t.textContent = ln.t;
    row.appendChild(t);
    row.appendChild(document.createTextNode(ln.text));
    frag.appendChild(row);
  });
  box.appendChild(frag);
  while (box.childElementCount > 120) box.firstElementChild.remove();
  box.scrollTop = box.scrollHeight;
}

/* ---------------------------------------------------------- 渲染 */
function render() {
  const srv = S.server;
  const tun = S.tunnel;
  const cfg = S.config;
  const st = srv.status;

  // 顶栏
  $("app-version").textContent = "v" + S.app.version;
  const pill = $("pill-server");
  let pillCls = "pill pill-off ";
  let pillTxt = "服务器未启动";
  if (st === "running") { pillCls = "pill pill-on"; pillTxt = "服务器运行中"; }
  else if (st === "starting") { pillCls = "pill pill-warn"; pillTxt = srv.download ? "正在下载运行环境…" : "正在启动…"; }
  else if (st === "stopping") { pillCls = "pill pill-warn"; pillTxt = "正在停止…"; }
  pill.className = pillCls;
  $("pill-server-text").textContent = pillTxt;

  const java = srv.java || {};
  const jp = $("pill-java");
  if (java.found) {
    jp.textContent = `Java ${java.major}`;
    jp.className = "pill pill-ghost ok";
  } else {
    jp.textContent = "Java 启动时自动下载";
    jp.className = "pill pill-ghost";
  }
  $("java-warning").classList.toggle("hidden", !!java.found);

  const offline = srv.offline_mode !== false;
  const mp = $("pill-mode");
  mp.textContent = offline ? "离线模式 · 离线账号可进" : "正版验证";
  mp.className = "pill pill-ghost" + (offline ? " ok" : "");
  $("guide-version").textContent = srv.jar_version || srv.version || "最新正式版";

  // 首次填充表单
  if (!formInited && propsLoaded) {
    setSelectValue($("sel-version"), cfg.version || "");
    setSelectValue($("sel-memory"), cfg.memory_mb || 2048);
    $("chk-eula").checked = !!srv.accept_eula;
    $("in-relay-host").value = cfg.relay_host || "";
    $("in-relay-port").value = cfg.relay_port || 7000;
    $("in-room-code").value = cfg.room_code || "";
    $("in-public-host").value = cfg.public_host || "";
    formInited = true;
  }

  // 启动 / 停止按钮
  const startBtn = $("btn-start");
  startBtn.disabled = st !== "stopped" || busyStart;
  startBtn.textContent = st === "starting" ? "正在启动…" : "▶ 启动服务器";
  $("btn-stop").disabled = !(st === "running" || st === "starting");
  $("btn-restart").disabled = st !== "running" || restartPending;
  $("server-uptime").textContent = st === "running" ? fmtUptime(srv.uptime) : "";

  // 下载进度
  const dl = srv.download;
  const dlBox = $("download-box");
  if (dl) {
    dlBox.classList.remove("hidden");
    $("download-label").textContent = dl.label || "下载中…";
    $("download-pct").textContent = (dl.percent || 0) + "%";
    $("download-bar").style.width = Math.max(2, Math.min(100, dl.percent || 0)) + "%";
  } else {
    dlBox.classList.add("hidden");
  }

  // 错误提示
  const errBox = $("server-error");
  if (srv.last_error && st === "stopped") {
    errBox.textContent = "⚠ " + srv.last_error;
    errBox.classList.remove("hidden");
  } else {
    errBox.classList.add("hidden");
  }

  // 联机大厅
  const active = !!tun.running;
  $("lobby-idle").classList.toggle("hidden", active);
  $("lobby-active").classList.toggle("hidden", !active);
  const badge = $("lobby-badge");
  if (!active) { badge.textContent = "未开启"; badge.className = "badge"; }
  else if (tun.connected) { badge.textContent = "已开启"; badge.className = "badge on"; }
  else { badge.textContent = "连接中…"; badge.className = "badge warn"; }
  if (active) {
    $("tunnel-address").textContent = tun.address || "等待中继分配端口…";
    $("tunnel-code").textContent = tun.code || "—";
    $("tunnel-conns").textContent = tun.connections ?? 0;
    $("tunnel-total").textContent = tun.total ?? 0;
    $("tunnel-relay").textContent = tun.relay || "—";
    $("tunnel-latency").textContent = tun.latency_ms != null ? `${tun.latency_ms} ms` : "—";
    const te = $("tunnel-err");
    if (tun.error) {
      te.textContent = "⚠ " + tun.error + "（正在自动重连…）";
      te.classList.remove("hidden");
    } else {
      te.classList.add("hidden");
    }
    // 服务器没开时提醒：房间开着但朋友进来会失败
    const sw = $("lobby-server-warn");
    if (st !== "running") {
      sw.textContent = st === "starting"
        ? "⏳ 服务器还在启动中，等顶栏变成「服务器运行中」再让朋友进。"
        : "⚠ 本地服务器还没启动：朋友现在连会失败。先点下方「启动服务器」。";
      sw.classList.remove("hidden");
    } else {
      sw.classList.add("hidden");
    }
    // 玩家接入失败提示（如本机服务端没开、端口改过）；没开服时上方已有通用提示
    const pe = $("tunnel-player-err");
    if (st === "running" && tun.last_player_error) {
      pe.textContent = "⚠ " + tun.last_player_error;
      pe.classList.remove("hidden");
    } else {
      pe.classList.add("hidden");
    }
  }

  // 局域网地址
  const lanList = S.lan_ips || [];
  const key = lanList.join(",") + "|" + srv.port;
  if (key !== lanKey) {
    lanKey = key;
    const box = $("lan-list");
    box.innerHTML = "";
    if (!lanList.length) {
      box.innerHTML = '<span class="muted small">未检测到局域网地址</span>';
    } else {
      lanList.forEach((ip) => {
        const addr = `${ip}:${srv.port}`;
        const el = document.createElement("span");
        el.className = "lan-item";
        const txt = document.createElement("span");
        txt.textContent = addr;
        const btn = document.createElement("button");
        btn.textContent = "复制";
        btn.addEventListener("click", () => copyText(addr, "地址"));
        el.appendChild(txt);
        el.appendChild(btn);
        box.appendChild(el);
      });
    }
  }

  // 玩家
  const pl = srv.players || { online: 0, max: 0, names: [] };
  $("player-count").textContent = pl.online || 0;
  $("player-max").textContent = pl.max || "—";
  const motd = $("motd-line");
  if (st === "running") {
    if (srv.ping && srv.ping.online) {
      motd.textContent = `${srv.ping.motd || "（无标语）"}  ·  ${srv.ping.version}  ·  ${srv.ping.latency_ms} ms`;
    } else {
      motd.textContent = "服务器启动中，正在等待就绪…";
    }
  } else if (st === "starting") {
    motd.textContent = "正在准备服务端…";
  } else {
    motd.textContent = "服务器未启动";
  }
  const names = pl.names || [];
  const pkey = names.join(",") + "|" + st;
  if (pkey !== playersKey) {
    playersKey = pkey;
    const box = $("player-list");
    box.innerHTML = "";
    if (!names.length) {
      const e = document.createElement("div");
      e.className = "empty";
      e.textContent = st === "running" ? "暂无玩家在线" : "服务器未启动";
      box.appendChild(e);
    } else {
      names.forEach((name) => {
        const item = document.createElement("span");
        item.className = "player";
        const av = document.createElement("span");
        av.className = "avatar";
        av.textContent = (name[0] || "?").toUpperCase();
        av.style.background = avatarColor(name);
        const nm = document.createElement("span");
        nm.textContent = name;
        item.appendChild(av);
        item.appendChild(nm);
        box.appendChild(item);
      });
    }
  }
}

function avatarColor(name) {
  let h = 0;
  for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0;
  const hue = h % 360;
  return `linear-gradient(160deg, hsl(${hue}, 72%, 68%), hsl(${(hue + 28) % 360}, 62%, 52%))`;
}

/* ---------------------------------------------------------- 操作 */
let eulaHintTimer = 0;

function flagEula() {
  if ($("chk-eula").checked) return;
  toast("请先勾选同意 Minecraft EULA 再启动", "err", 4500);
  const line = $("eula-line");
  const hint = $("eula-hint");
  hint.classList.remove("hidden");
  line.classList.remove("eula-flag");
  void line.offsetWidth;            // 重置动画
  line.classList.add("eula-flag");
  $("chk-eula").focus();
  try { line.scrollIntoView({ block: "center", behavior: "smooth" }); } catch (e) { /* ignore */ }
  clearTimeout(eulaHintTimer);
  eulaHintTimer = setTimeout(() => { hint.classList.add("hidden"); line.classList.remove("eula-flag"); }, 6000);
}

async function startServer() {
  if (busyStart) return;
  if (!$("chk-eula").checked) {
    flagEula();
    return;
  }
  busyStart = true;
  if (S) render();
  $("btn-start").disabled = true;
  try {
    const r = await api("/api/server/start", {
      version: $("sel-version").value || null,
      memory_mb: parseInt($("sel-memory").value, 10) || 2048,
      accept_eula: true,
    });
    if (!r.ok) toast(r.error || "启动失败", "err", 7000);
    else toast("已开始启动服务器，首次启动需要生成世界，请稍等", "ok");
  } catch (e) {
    toast("启动请求失败：连不上控制台后台，请确认 run.bat 的黑色窗口没有关掉", "err", 7000);
  } finally {
    busyStart = false;
    pollState();
  }
}

async function sendCommand(cmd) {
  cmd = (cmd || "").trim();
  if (!cmd) return;
  try {
    const r = await api("/api/server/command", { command: cmd });
    if (!r.ok) {
      toast(r.error || "发送失败", "err");
      return false;
    }
    return true;
  } catch (e) {
    toast("发送失败：" + e.message, "err");
    return false;
  }
}

/* ---------------------------------------------------------- 事件绑定 */
function bindEvents() {
  // 联机大厅
  $("btn-relay-help").addEventListener("click", () => $("relay-help").classList.toggle("hidden"));
  $("btn-tunnel-test").addEventListener("click", async () => {
    const host = $("in-relay-host").value.trim();
    const msg = $("tunnel-test-msg");
    if (!host) {
      toast("请先填写中继服务器地址", "err");
      $("in-relay-host").focus();
      return;
    }
    const port = parseInt($("in-relay-port").value, 10) || 7000;
    const btn = $("btn-tunnel-test");
    btn.disabled = true;
    msg.className = "test-msg";
    msg.textContent = "正在测试到中继服务器的连接…";
    msg.classList.remove("hidden");
    try {
      const r = await api("/api/tunnel/test", { relay_host: host, relay_port: port });
      if (r.ok) {
        msg.className = "test-msg ok";
        msg.textContent = `✓ 中继可达，TCP 延迟 ${r.latency_ms} ms`;
      } else {
        msg.className = "test-msg err";
        msg.textContent = "✗ " + (r.error || "连接失败");
      }
    } catch (e) {
      msg.className = "test-msg err";
      msg.textContent = "✗ 测试请求失败：" + e.message;
    } finally {
      btn.disabled = false;
    }
  });
  $("btn-tunnel-start").addEventListener("click", async () => {
    const host = $("in-relay-host").value.trim();
    if (!host) {
      toast("请先填写中继服务器地址", "err");
      $("in-relay-host").focus();
      return;
    }
    const port = parseInt($("in-relay-port").value, 10) || 7000;
    const code = $("in-room-code").value.trim().toUpperCase();
    const publicHost = $("in-public-host").value.trim();
    if (code && !/^[A-Z0-9]{4,8}$/.test(code)) {
      toast("房间码需为 4-8 位字母或数字", "err");
      return;
    }
    const btn = $("btn-tunnel-start");
    btn.disabled = true;
    try {
      const r = await api("/api/tunnel/start", {
        relay_host: host,
        relay_port: port,
        code: code,
        public_host: publicHost,
      });
      if (!r.ok) toast(r.error || "开启失败", "err", 4500);
      else toast("正在连接中继服务器…", "ok");
    } catch (e) {
      toast("请求失败：" + e.message, "err");
    } finally {
      btn.disabled = false;
      pollState();
    }
  });
  $("btn-tunnel-stop").addEventListener("click", async () => {
    const r = await api("/api/tunnel/stop", {});
    if (r.ok) toast("联机房间已关闭", "ok");
    pollState();
  });
  $("btn-copy-address").addEventListener("click", () => {
    const addr = $("tunnel-address").textContent.trim();
    if (!addr || addr === "—" || addr.includes("等待")) {
      toast("地址还没准备好", "err");
      return;
    }
    copyText(addr, "服务器地址");
  });
  $("btn-copy-invite").addEventListener("click", () => {
    const addr = $("tunnel-address").textContent.trim();
    if (!addr || addr === "—" || addr.includes("等待")) {
      toast("地址还没准备好", "err");
      return;
    }
    const version = (S && (S.server.jar_version || S.server.version)) || "最新正式版";
    const text = [
      "【MC Link 联机房间】来玩 Minecraft！",
      "1. PCL2 / HMCL 等启动器选「离线登录」，名字随便起",
      `2. 启动游戏版本 ${version}`,
      "3. 多人游戏 → 添加服务器，地址填：" + addr,
      "（房间开着就能直接进）",
    ].join("\n");
    copyText(text, "邀请文案");
  });

  // 服务端控制
  $("btn-java-recheck").addEventListener("click", async () => {
    const r = await api("/api/java");
    if (r.ok && r.java.found) toast(`已检测到 Java ${r.java.major}（${r.java.path}）`, "ok", 4200);
    else toast("仍未检测到 Java，不用管，启动服务器时会自动下载对应版本的便携版 Java", "", 4200);
    pollState();
  });
  $("sel-version").addEventListener("change", async () => {
    const r = await api("/api/config", { updates: { version: $("sel-version").value || null } });
    if (r.ok) toast($("sel-version").value ? `已切换到 ${$("sel-version").value}，启动时自动下载服务端` : "已切换为最新正式版", "ok");
  });
  $("sel-memory").addEventListener("change", async () => {
    const r = await api("/api/config", { updates: { memory_mb: parseInt($("sel-memory").value, 10) } });
    if (r.ok) toast(`内存已设置为 ${$("sel-memory").value} MB，下次启动生效`, "ok");
  });
  $("in-port").addEventListener("change", async () => {
    const port = parseInt($("in-port").value, 10);
    if (!(port >= 1 && port <= 65535)) {
      toast("端口需在 1-65535 之间", "err");
      $("in-port").value = (S && S.server.port) || 25565;
      return;
    }
    const r = await api("/api/properties", { updates: { "server-port": String(port) } });
    if (r.ok) {
      toast(`端口已改为 ${port}，重启服务器后生效`, "ok");
      if (S && S.tunnel && S.tunnel.running) toast("联机房间仍在转发旧端口，请关闭后重新开启房间", "err", 5000);
    }
  });
  $("seg-mode").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-mode]");
    if (!btn || btn.classList.contains("active")) return;
    const offline = btn.dataset.mode === "offline";
    const r = await api("/api/mode", { offline });
    if (!r.ok) {
      toast(r.error || "切换失败", "err");
      return;
    }
    applyModeUI(offline);
    toast(
      offline
        ? "已切换为离线模式：离线账号 / 第三方启动器都能进服"
        : "已切换为正版验证：仅正版账号可进入",
      "ok",
      4200
    );
    if (S && (S.server.status === "running" || S.server.status === "starting")) {
      toast("需要重启服务器后生效", "", 4200);
    }
    pollState();
  });
  $("chk-eula").addEventListener("change", async () => {
    if ($("chk-eula").checked) {
      $("eula-hint").classList.add("hidden");
      $("eula-line").classList.remove("eula-flag");
    }
    await api("/api/config", { updates: { accept_eula: $("chk-eula").checked } });
  });
  $("btn-start").addEventListener("click", startServer);
  $("btn-stop").addEventListener("click", async () => {
    const r = await api("/api/server/stop", {});
    if (r.ok) toast("正在保存并停止服务器…");
    else toast(r.error || "停止失败", "err");
    pollState();
  });
  $("btn-restart").addEventListener("click", async () => {
    if (!S || S.server.status !== "running") return;
    restartPending = true;
    const r = await api("/api/server/stop", {});
    if (r.ok) toast("正在重启服务器…");
    else { restartPending = false; toast(r.error || "重启失败", "err"); }
    render();
  });
  $("btn-open-server").addEventListener("click", async () => {
    const r = await api("/api/open", { which: "server" });
    if (!r.ok) toast(r.error || "无法打开目录", "err");
  });

  // 控制台
  $("form-command").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("in-command");
    const cmd = input.value.trim();
    if (!cmd) return;
    const ok = await sendCommand(cmd);
    if (ok) {
      cmdHistory.push(cmd);
      if (cmdHistory.length > 50) cmdHistory.shift();
      cmdHistoryIdx = cmdHistory.length;
      input.value = "";
    }
  });
  $("in-command").addEventListener("keydown", (e) => {
    if (e.key === "ArrowUp") {
      if (!cmdHistory.length) return;
      e.preventDefault();
      cmdHistoryIdx = Math.max(0, cmdHistoryIdx - 1);
      $("in-command").value = cmdHistory[cmdHistoryIdx] || "";
    } else if (e.key === "ArrowDown") {
      if (!cmdHistory.length) return;
      e.preventDefault();
      cmdHistoryIdx = Math.min(cmdHistory.length, cmdHistoryIdx + 1);
      $("in-command").value = cmdHistory[cmdHistoryIdx] || "";
    }
  });
  document.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", async () => {
      const ok = await sendCommand(chip.dataset.cmd || "");
      if (!ok) toast("服务器没有在运行，无法发送指令", "err");
    });
  });
  $("btn-clear-console").addEventListener("click", () => {
    $("console").innerHTML = '<div class="console-empty">控制台已清屏（新的日志仍会继续显示）</div>';
  });

  // 备份
  $("btn-backup").addEventListener("click", async () => {
    if (busyBackup) return;
    busyBackup = true;
    $("btn-backup").disabled = true;
    try {
      const r = await api("/api/backup/create", {});
      if (r.ok) toast(r.hot ? "热备份完成：" + r.name + "（已先落盘，被占用文件自动跳过）" : "备份完成：" + r.name, "ok");
      else toast(r.error || "备份失败", "err", 4200);
      loadBackups();
    } finally {
      busyBackup = false;
      $("btn-backup").disabled = false;
    }
  });

  // 世界配置
  ["prop-motd", "prop-max-players", "prop-gamemode", "prop-difficulty", "prop-view-distance",
    "prop-pvp", "prop-allow-nether", "prop-white-list", "prop-allow-flight"].forEach((id) => {
    $(id).addEventListener("input", () => {});
  });
  $("btn-save-props").addEventListener("click", async () => {
    const maxP = parseInt($("prop-max-players").value, 10);
    const view = parseInt($("prop-view-distance").value, 10);
    if (!(maxP >= 1 && maxP <= 100)) { toast("最大玩家数需在 1-100 之间", "err"); return; }
    if (!(view >= 2 && view <= 32)) { toast("视距需在 2-32 之间", "err"); return; }
    const updates = {
      motd: $("prop-motd").value.trim(),
      "max-players": String(maxP),
      gamemode: $("prop-gamemode").value,
      difficulty: $("prop-difficulty").value,
      "view-distance": String(view),
      pvp: $("prop-pvp").checked ? "true" : "false",
      "allow-nether": $("prop-allow-nether").checked ? "true" : "false",
      "white-list": $("prop-white-list").checked ? "true" : "false",
      "allow-flight": $("prop-allow-flight").checked ? "true" : "false",
    };
    const r = await api("/api/properties", { updates });
    if (r.ok) {
      toast("世界配置已保存，重启服务器后生效", "ok");
      if (S && S.server.status === "running") toast("服务器正在运行，记得重启才能生效", "", 4200);
    } else {
      toast(r.error || "保存失败", "err");
    }
  });
}

/* ---------------------------------------------------------- 启动 */
(function init() {
  bindEvents();
  $("console").innerHTML = '<div class="console-empty">正在连接控制台…</div>';
  // 先拉状态，保证页面尽快可操作；版本列表、配置等并行加载，不阻塞「启动」按钮
  pollState();
  pollLogs();
  pollTunnelLogs();
  loadProperties();
  loadBackups();
  loadVersions();
  setInterval(pollState, 1000);
  setInterval(pollLogs, 600);
  setInterval(pollTunnelLogs, 1000);
})();
