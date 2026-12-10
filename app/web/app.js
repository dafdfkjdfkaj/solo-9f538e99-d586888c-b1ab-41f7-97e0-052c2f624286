/* 真空管签放台前端（原生 JS，无外部依赖） */
"use strict";

const $ = (id) => document.getElementById(id);
const api = async (path, method = "GET", payload) => {
  const opt = { method, headers: { "Content-Type": "application/json" } };
  if (payload !== undefined) opt.body = JSON.stringify(payload);
  const resp = await fetch(path, opt);
  let body = null;
  try { body = await resp.json(); } catch (e) { body = { ok: false, error: { message: "响应解析失败" } }; }
  if (!resp.ok) {
    const err = new Error((body && body.error && body.error.message) || `HTTP ${resp.status}`);
    err.status = resp.status; err.body = body;
    throw err;
  }
  return body;
};

let lastCurve = null; // {tag, points:[[t,p]], pm}

/* ---------------- toast ---------------- */
let toastTimer = null;
function toast(msg, isError = false, ms = 3600) {
  const el = $("toast");
  el.textContent = msg;
  el.className = "toast" + (isError ? " error" : "");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, ms);
}

/* ---------------- 状态渲染 ---------------- */
function fmt(v, d = 4) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  if (Math.abs(v) >= 1e4 || (Math.abs(v) < 1e-4 && v !== 0)) return v.toExponential(2);
  return Number(v).toFixed(d);
}

function renderState(st) {
  $("stP").textContent = fmt(st.p, 5);
  $("stL").textContent = fmt(st.L, 5);
  const badge = $("stVerdict");
  badge.className = "badge ";
  if (st.verdict === "qualified") { badge.textContent = "合格 · 准予签放"; badge.classList.add("badge-qualified"); }
  else if (st.verdict === "seal_forbidden") { badge.textContent = "禁封"; badge.classList.add("badge-forbidden"); }
  else { badge.textContent = "未检"; badge.classList.add("badge-unchecked"); }
  const be = st.balance_error_last;
  $("stBalance").textContent = be === null || be === undefined ? "—" : fmt(be, 2);
  $("stBackend").textContent = `${st.backend} · ${st.grid}阶`;
  $("fieldTag").textContent = `${st.grid}×${st.grid}`;
  document.querySelectorAll(".grid-btn").forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.grid) === st.grid);
    b.disabled = false;
  });
  renderAudit(st.history || []);
}

function renderAudit(history) {
  const ul = $("auditList");
  if (!history.length) { ul.innerHTML = '<li class="muted">暂无操作</li>'; return; }
  ul.innerHTML = history.slice(0, 40).map((h) => {
    const t = (h.time || "").slice(11, 19);
    const detail = Object.entries(h)
      .filter(([k]) => !["time", "action"].includes(k))
      .map(([k, v]) => `${k}=${typeof v === "number" ? fmt(v, 4) : String(v).slice(0, 60)}`)
      .join("  ");
    return `<li><span class="t">${t}</span><span class="a">${h.action}</span><span class="d">${detail}</span></li>`;
  }).join("");
}

async function refreshState() {
  const st = await api("/api/state");
  renderState(st);
  return st;
}

/* ---------------- 热图 ---------------- */
const LUT = (() => {
  // 0..1 -> 深蓝->蓝->青->黄->红
  const stops = [
    [0.00, [18, 32, 58]],
    [0.25, [37, 99, 235]],
    [0.50, [34, 211, 238]],
    [0.75, [250, 204, 21]],
    [1.00, [239, 68, 68]],
  ];
  const lut = new Uint8ClampedArray(256 * 3);
  for (let k = 0; k < 256; k++) {
    const x = k / 255;
    let a = stops[0], b = stops[stops.length - 1];
    for (let s = 0; s < stops.length - 1; s++) {
      if (x >= stops[s][0] && x <= stops[s + 1][0]) { a = stops[s]; b = stops[s + 1]; break; }
    }
    const f = (x - a[0]) / Math.max(1e-9, b[0] - a[0]);
    for (let c = 0; c < 3; c++) lut[k * 3 + c] = a[1][c] + (b[1][c] - a[1][c]) * f;
  }
  return lut;
})();

function renderHeatmap(field) {
  const n = field.n;
  const c = field.c;
  const canvas = $("heatmap");
  const ctx = canvas.getContext("2d");
  const off = document.createElement("canvas");
  off.width = n; off.height = n;
  const octx = off.getContext("2d");
  const img = octx.createImageData(n, n);
  for (let r = 0; r < n; r++) {           // 画布行（上→下）对应物理 j 从大到小
    const j = n - 1 - r;
    for (let i = 0; i < n; i++) {
      let v = c[i * n + j];
      v = Math.max(0, Math.min(1, v));
      const k = Math.round(v * 255);
      const p = (r * n + i) * 4;
      img.data[p] = LUT[k * 3];
      img.data[p + 1] = LUT[k * 3 + 1];
      img.data[p + 2] = LUT[k * 3 + 2];
      img.data[p + 3] = 255;
    }
  }
  octx.putImageData(img, 0, 0);
  const W = canvas.width, H = canvas.height;
  ctx.imageSmoothingEnabled = false;
  ctx.clearRect(0, 0, W, H);
  ctx.drawImage(off, 0, 0, W, H);
  const X = (x) => x * W;
  const Y = (y) => (1 - y) * H;
  // 芯区 [1/4,3/4]^2
  ctx.lineWidth = 3;
  ctx.strokeStyle = "#fbbf24";
  ctx.setLineDash([10, 6]);
  ctx.strokeRect(X(0.25), Y(0.75), X(0.75) - X(0.25), Y(0.25) - Y(0.75));
  ctx.setLineDash([]);
  ctx.fillStyle = "#fbbf24";
  ctx.font = "bold 15px sans-serif";
  ctx.fillText("芯 D=0.02", X(0.27), Y(0.75) - 8);
  // x=0 出壁面
  ctx.lineWidth = 4;
  ctx.strokeStyle = "#38bdf8";
  ctx.beginPath(); ctx.moveTo(2, 0); ctx.lineTo(2, H); ctx.stroke();
  ctx.save();
  ctx.translate(16, H / 2); ctx.rotate(-Math.PI / 2);
  ctx.fillStyle = "#7dd3fc"; ctx.font = "bold 14px sans-serif";
  ctx.textAlign = "center";
  ctx.fillText("x=0 出壁 q=2(c−p)", 0, 0);
  ctx.restore();
}

async function refreshField() {
  try {
    const f = await api("/api/field");
    renderHeatmap(f);
  } catch (e) { /* 热图失败不阻塞 */ }
}

/* ---------------- 曲线图 ---------------- */
function renderChart(points, tag, pm = null) {
  const canvas = $("chart");
  const ctx = canvas.getContext("2d");
  const W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const pad = { l: 52, r: 16, t: 16, b: 30 };
  const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;
  if (!points || points.length < 1) {
    ctx.fillStyle = "#93a9bd"; ctx.font = "14px sans-serif"; ctx.textAlign = "center";
    ctx.fillText("暂无曲线", W / 2, H / 2);
    $("chartTag").textContent = tag || "等待动作";
    return;
  }
  const ts = points.map((q) => q[0]), ps = points.map((q) => q[1]);
  const tmin = 0, tmax = Math.max(1e-9, ...ts);
  let pmin = Math.min(...ps), pmax = Math.max(...ps);
  if (pm !== null) { pmin = Math.min(pmin, pm); pmax = Math.max(pmax, pm); }
  const padv = (pmax - pmin) * 0.12 + 1e-6;
  pmin = Math.max(0, pmin - padv); pmax = pmax + padv;
  const X = (t) => pad.l + (t - tmin) / (tmax - tmin) * pw;
  const Y = (p) => pad.t + (1 - (p - pmin) / (pmax - pmin)) * ph;
  // 网格与刻度
  ctx.strokeStyle = "#22364a"; ctx.lineWidth = 1; ctx.fillStyle = "#93a9bd";
  ctx.font = "11px sans-serif"; ctx.textAlign = "right";
  for (let k = 0; k <= 4; k++) {
    const p = pmin + (pmax - pmin) * k / 4;
    const y = Y(p);
    ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(W - pad.r, y); ctx.stroke();
    ctx.fillText(fmt(p, pmax < 1 ? 3 : 2), pad.l - 6, y + 4);
  }
  ctx.textAlign = "center";
  for (let k = 0; k <= 4; k++) {
    const t = tmin + (tmax - tmin) * k / 4;
    const x = X(t);
    ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, pad.t + ph); ctx.stroke();
    ctx.fillText(fmt(t, 2), x, H - 10);
  }
  // pm 阈值线
  if (pm !== null) {
    ctx.strokeStyle = "#fbbf24"; ctx.setLineDash([7, 5]); ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(pad.l, Y(pm)); ctx.lineTo(W - pad.r, Y(pm)); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#fbbf24"; ctx.textAlign = "left";
    ctx.fillText(`pm=${pm}`, W - pad.r - 70, Y(pm) - 6);
  }
  // 曲线
  const grad = ctx.createLinearGradient(0, pad.t, 0, pad.t + ph);
  grad.addColorStop(0, "rgba(56,189,248,.35)");
  grad.addColorStop(1, "rgba(56,189,248,0)");
  ctx.beginPath();
  points.forEach((q, i) => { const x = X(q[0]), y = Y(q[1]); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
  ctx.strokeStyle = "#38bdf8"; ctx.lineWidth = 2.2; ctx.stroke();
  ctx.lineTo(X(tmax), pad.t + ph); ctx.lineTo(X(0), pad.t + ph); ctx.closePath();
  ctx.fillStyle = grad; ctx.fill();
  // 最大值点
  let mi = 0; ps.forEach((p, i) => { if (p > ps[mi]) mi = i; });
  ctx.fillStyle = "#f87171";
  ctx.beginPath(); ctx.arc(X(ts[mi]), Y(ps[mi]), 4, 0, Math.PI * 2); ctx.fill();
  ctx.fillStyle = "#fca5a5"; ctx.textAlign = "left"; ctx.font = "bold 12px sans-serif";
  ctx.fillText(`max p=${fmt(ps[mi], 4)} @t=${fmt(ts[mi], 2)}`, pad.l + 8, pad.t + 16);
  $("chartTag").textContent = tag || "";
}

/* ---------------- 结果面板 ---------------- */
function showResult(id, cls, html) {
  const el = $(id);
  el.hidden = false;
  el.className = "result " + cls;
  el.innerHTML = html;
}
function setBusy(btn, busy, text) {
  if (!btn) return;
  btn.disabled = busy;
  if (busy) { btn.dataset.label = btn.textContent; btn.textContent = text || "计算中…"; }
  else if (btn.dataset.label) { btn.textContent = btn.dataset.label; }
}

/* ---------------- 动作 ---------------- */
async function doReset() {
  setBusy($("btnReset"), true);
  try {
    const st = await api("/api/reset", "POST", {});
    renderState(st); await refreshField();
    renderChart([[0, st.p], [0.01, st.p]], "复位：c=p=1");
    toast("已复位到初态（网格选择保留）");
  } catch (e) { toast("复位失败：" + e.message, true); }
  finally { setBusy($("btnReset"), false); }
}

async function doGrid(g) {
  document.querySelectorAll(".grid-btn").forEach((b) => (b.disabled = true));
  try {
    const st = await api("/api/grid", "POST", { grid: Number(g) });
    renderState(st); await refreshField();
    toast(`已切换到 ${g} 阶网格（场已重采样，状态保留）`);
  } catch (e) {
    toast("网格切换失败：" + e.message, true);
    await refreshState();
  } finally {
    document.querySelectorAll(".grid-btn").forEach((b) => (b.disabled = false));
  }
}

async function doPump() {
  const S = parseFloat($("pumpS").value), tau = parseFloat($("pumpTau").value);
  if (!(S > 0 && S <= 20)) { toast("S 必须在 (0,20]", true); return; }
  if (!(tau > 0 && tau <= 5)) { toast("τ 必须在 (0,5]", true); return; }
  setBusy($("btnPump"), true);
  try {
    const r = await api("/api/pump", "POST", { S, tau });
    showResult("pumpResult", "ok",
      `<h3>抽排完成 <span class="pass">p_end = ${fmt(r.p_end, 5)}</span></h3>
       <dl class="kv">
         <dt>S / τ</dt><dd>${S} / ${tau}</dd>
         <dt>推进步数</dt><dd>${r.steps}</dd>
         <dt>质量收支残差</dt><dd class="${r.balance_error <= 1e-7 ? "pass" : "fail"}">${fmt(r.balance_error, 2)}（≤1e-7）</dd>
         <dt>耗时</dt><dd>${r.wall_s} s</dd>
       </dl>`);
    renderState(r.state); await refreshField();
    lastCurve = { tag: `抽排 S=${S}, τ=${tau}`, points: r.curve };
    renderChart(r.curve, lastCurve.tag);
    toast(`抽排完成：p_end=${fmt(r.p_end, 4)}`);
  } catch (e) {
    showResult("pumpResult", "bad", `<h3>抽排被拒收</h3>${e.message}`);
    toast(e.message, true);
  } finally { setBusy($("btnPump"), false); }
}

async function doCheck(pOverride) {
  const p = pOverride !== undefined ? pOverride : parseFloat($("checkP").value);
  if (!(p >= 0)) { toast("末压必须 ≥ 0", true); return; }
  $("checkP").value = p;
  setBusy($("btnCheck"), true);
  try {
    const r = await api("/api/check", "POST", { p_end: p });
    if (r.verdict === "qualified") {
      showResult("checkResult", "ok",
        `<h3>✅ 检漏合格 · 准予签放</h3>
         <dl class="kv">
           <dt>实测末压 p_end</dt><dd>${p}</dd>
           <dt>反演漏率 L</dt><dd class="pass">${fmt(r.L, 5)}（≤ 0.012）</dd>
           <dt>提交后末压</dt><dd>${fmt(r.p_end, 5)}</dd>
           <dt>质量收支残差</dt><dd class="pass">${fmt(r.balance_error, 2)}</dd>
         </dl>`);
      renderChart(r.curve || [], `关阀检漏 τ=1（L=${fmt(r.L, 4)}）`);
    } else {
      showResult("checkResult", "bad",
        `<h3>⛔ 禁封 · 拒收保原态</h3>
         <dl class="kv">
           <dt>实测末压 p_end</dt><dd>${p}</dd>
           <dt>反演漏率 L</dt><dd class="fail">${fmt(r.L, 5)}（&gt; 0.012）</dd>
           <dt>下限 p(L=0)</dt><dd>${fmt(r.diagnostics.p_floor_L0, 5)}</dd>
         </dl><p class="muted">${r.message}</p>`);
    }
    renderState(r.state); await refreshField();
    toast(r.message || "检漏完成", r.verdict === "seal_forbidden");
  } catch (e) {
    const b = e.body || {};
    const res = b.result || {};
    if (e.status === 422 && b.error && b.error.code === "no_feasible_leak") {
      showResult("checkResult", "warn",
        `<h3>⚠ 无解拒收（L≥0 约束不满足）· 原态保留</h3>
         <dl class="kv">
           <dt>填入末压</dt><dd>${p}</dd>
           <dt>关阀反弹下限 p(L=0)</dt><dd>${fmt(res.p_floor_L0, 5)}</dd>
           <dt>线性反演 L_raw</dt><dd class="fail">${fmt(res.L_raw, 5)}（&lt; 0）</dd>
         </dl><p class="muted">${b.error.message}</p>`);
      toast("检 0.5 被拒：反演 L<0，无可行解，状态未改", true, 5000);
    } else {
      showResult("checkResult", "bad", `<h3>请求被拒收</h3>${e.message}`);
      toast(e.message, true);
    }
    await refreshState();
  } finally { setBusy($("btnCheck"), false); }
}

async function doPlan(pOverride) {
  const pm = pOverride !== undefined ? pOverride : parseFloat($("planPm").value);
  if (!(pm > 0)) { toast("pm 必须 > 0", true); return; }
  $("planPm").value = pm;
  setBusy($("btnPlan"), true);
  try {
    const r = await api("/api/plan", "POST", { pm });
    showResult("planResult", "ok",
      `<h3>最小补抽 τ = <span class="big-tau">${fmt(r.tau_min, 3)}</span> （S=10）</h3>
       <dl class="kv">
         <dt>pm 阈值</dt><dd>${pm}</dd>
         <dt>存定漏率 L</dt><dd>${fmt(r.L, 5)}</dd>
         <dt>静置全程最大 p</dt><dd class="${r.max_p <= pm + 1e-9 ? "pass" : "fail"}">${fmt(r.max_p, 5)} @t=${fmt(r.max_p_time, 2)}（≤pm）</dd>
         <dt>搜索区间</dt><dd>[${fmt(r.bracket[0], 3)}, ${fmt(r.bracket[1], 3)}]，${r.evaluations} 次评估</dd>
         <dt>计算耗时</dt><dd>${r.wall_s} s</dd>
       </dl><p class="muted">${r.message}；本规划不改变站台状态。</p>`);
    renderChart(r.curve || [], `补抽 τ=${fmt(r.tau_min, 2)} 后关阀静置 3`, pm);
    renderState(r.state);
    toast(`pm=${pm}：最小 τ=${fmt(r.tau_min, 3)}`);
  } catch (e) {
    const b = e.body || {};
    if (e.status === 409 && b.error && b.error.code === "not_qualified") {
      showResult("planResult", "warn", `<h3>尚不能规划</h3><p>${b.error.message}</p>`);
    } else if (e.status === 422 && b.error && b.error.code === "no_solution") {
      showResult("planResult", "bad", `<h3>无解 · 拒收保原态</h3><p>${b.error.message}</p>`);
    } else {
      showResult("planResult", "bad", `<h3>规划失败</h3>${e.message}`);
    }
    toast(e.message, true, 5000);
    await refreshState();
  } finally { setBusy($("btnPlan"), false); }
}

async function doCalibration() {
  setBusy($("btnCalib"), true, "自检中…");
  $("calibResult").innerHTML = '<p class="muted">正在沙箱引擎中复现标定序列（约数秒）…</p>';
  try {
    const r = await api("/api/calibration", "POST", {});
    const rows = r.trace.map((t) => {
      let val = "—", exp = "—", ok = true, judge = "";
      if (t.step === "pump") {
        val = `p=${fmt(t.p_end, 5)}`; exp = "0.045 ±0.003"; ok = t.pass_p; judge = "抽(10,0.6)";
      } else if (t.step === "check_reject_0.5") {
        val = `L_raw=${fmt(t.L_raw, 5)}`; exp = "L<0 → 拒收"; ok = t.pass_reject; judge = "检 0.5";
      } else if (t.step === "check_pass_0.529") {
        val = `L=${fmt(t.L, 5)}，p_end=${fmt(t.p_end, 4)}`; exp = "0.008 ±0.002 合格"; ok = t.pass_L; judge = "检 0.529";
      } else if (t.step === "pm_plan_0.18") {
        val = `τ*=${fmt(t.tau_min, 4)}，maxp=${fmt(t.max_p, 4)}`; exp = "1.48 ±0.03"; ok = t.pass_tau; judge = "pm=0.18";
      } else if (t.step === "check_forbid_0.574") {
        val = `L=${fmt(t.L, 5)}`; exp = "0.02 ±0.002 禁封"; ok = t.pass_L; judge = "再检 0.574";
      }
      return `<tr><td>${judge}</td><td class="num">${val}</td><td class="num muted">${exp}</td>
        <td>${ok ? '<span class="pass">通过</span>' : '<span class="fail">超差</span>'}</td></tr>`;
    }).join("");
    $("calibResult").innerHTML =
      `<h3>${r.all_pass ? '<span class="pass">✔ 标定序列全部在容差内</span>' : '<span class="fail">✘ 存在超差项</span>'}
        <span class="muted" style="font-size:.78rem">（${r.grid} 阶 / ${r.backend} / 总耗时 ${r.wall_s}s）</h3>
       <table class="calib"><thead><tr><th>序列</th><th style="text-align:right">实测复算</th><th style="text-align:right">题给目标</th><th>判定</th></tr></thead>
       <tbody>${rows}</tbody></table>`;
    toast(r.all_pass ? "标定自检全部通过" : "标定自检存在超差，请检查", !r.all_pass, 6000);
  } catch (e) {
    $("calibResult").innerHTML = `<p class="fail">自检请求失败：${e.message}</p>`;
    toast("标定自检失败：" + e.message, true);
  } finally { setBusy($("btnCalib"), false); }
}

/* ---------------- 绑定与初始化 ---------------- */
$("btnReset").addEventListener("click", doReset);
$("btnPump").addEventListener("click", doPump);
$("btnCheck").addEventListener("click", () => doCheck());
$("btnPlan").addEventListener("click", () => doPlan());
$("btnCalib").addEventListener("click", doCalibration);
document.querySelectorAll(".grid-btn").forEach((b) => b.addEventListener("click", () => doGrid(b.dataset.grid)));
document.querySelectorAll("[data-check]").forEach((b) =>
  b.addEventListener("click", () => doCheck(parseFloat(b.dataset.check))));
document.querySelectorAll("[data-pm]").forEach((b) =>
  b.addEventListener("click", () => doPlan(parseFloat(b.dataset.pm))));
// 回车提交
$("pumpTau").addEventListener("keydown", (e) => { if (e.key === "Enter") doPump(); });
$("checkP").addEventListener("keydown", (e) => { if (e.key === "Enter") doCheck(); });
$("planPm").addEventListener("keydown", (e) => { if (e.key === "Enter") doPlan(); });

(async function init() {
  try {
    const st = await refreshState();
    await refreshField();
    renderChart([[0, st.p], [0.02, st.p]], "初始/当前 p");
  } catch (e) {
    toast("无法连接签放台服务：" + e.message, true, 8000);
  }
})();
