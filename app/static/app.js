/* APNG 选帧台前端：上传 → 渲染清单 → 来回选帧 → 下载。无第三方依赖。 */
"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  job: null,
  picker: [],      // 选帧列表（封面规则后的动画帧）
  cover: null,     // 独立封面条目
  cur: 0,          // 当前 picker 下标
  mode: "anim",   // 'anim' | 'cover'
  playing: false,
  playTimer: null,
};

// ---------------------------------------------------------------- 健康检查
async function checkHealth() {
  const chip = $("health-chip");
  try {
    const r = await fetch("/healthz");
    if (r.ok) {
      chip.textContent = "● 服务正常";
      chip.classList.add("ok");
    } else {
      throw new Error("bad status");
    }
  } catch (e) {
    chip.textContent = "● 服务不可达";
    chip.classList.add("bad");
  }
}
checkHealth();
setInterval(checkHealth, 15000);

// 页脚 RSS 心跳
async function refreshRss() {
  try {
    const r = await fetch("/api/runtime");
    const d = (await r.json()).runtime;
    if (d && d.rss_peak_mib != null) {
      const over = d.rss_peak_mib > 160;
      $("footer-rss").textContent =
        `服务进程峰值 RSS ${d.rss_peak_mib} MiB / 预算 160 MiB` +
        (d.rss_current_mib != null ? `（当前 ${d.rss_current_mib} MiB）` : "") +
        (over ? " ⚠ 超预算" : " ✓");
      $("footer-rss").style.color = over ? "#ff6b6b" : "#3ddc97";
    }
  } catch (e) { /* 忽略 */ }
}
refreshRss();
setInterval(refreshRss, 5000);

// ---------------------------------------------------------------- 上传交互
const dropzone = $("dropzone");
const fileInput = $("file-input");
const uploadBtn = $("upload-btn");
let selectedFile = null;

function setSelectedFile(file) {
  selectedFile = file;
  $("selected-name").textContent = file ? `已选择：${file.name}（${(file.size / 1024 / 1024).toFixed(2)} MiB）` : "";
  uploadBtn.disabled = !file;
  hideError();
}

$("pick-btn").addEventListener("click", (e) => { e.stopPropagation(); fileInput.click(); });
dropzone.addEventListener("click", () => fileInput.click());
dropzone.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); }
});
fileInput.addEventListener("change", () => setSelectedFile(fileInput.files[0] || null));

["dragenter", "dragover"].forEach((ev) =>
  dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.add("dragover"); }));
["dragleave", "drop"].forEach((ev) =>
  dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.remove("dragover"); }));
dropzone.addEventListener("drop", (e) => {
  const f = e.dataTransfer.files && e.dataTransfer.files[0];
  if (f) setSelectedFile(f);
});

function showError(err) {
  $("error-box").hidden = false;
  $("error-code").textContent = err.code || "ERROR";
  $("error-msg").textContent = err.message || "未知错误";
  const hints = {
    BAD_SIGNATURE: "请确认文件确实是 PNG/APNG（可用 scripts/generate_samples.py 重新生成），不要只改扩展名。",
    CRC_MISMATCH: "文件块在传输或生成过程中损坏；请重新导出/重新上传该 APNG。",
    RECT_OUT_OF_BOUNDS: "生成 APNG 的工具可能写出了非法帧矩形；请用随附脚本的好样片或修正导出参数。",
    TRUNCATED: "上传可能中断或文件本身被截断；请重新生成/重新上传完整文件。",
    UNSUPPORTED_FORMAT: "请将素材导出为非隔行、8 位、RGBA（color type 6）的 PNG/APNG。",
    NO_FILE: "请先在上方选择一个 .apng 文件。",
    FILE_TOO_LARGE: "文件超过 300 MiB 上限。",
  };
  $("error-hint").textContent = hints[err.code] || "该文件已整片拒收；服务仍在运行，可以直接选择下一份文件上传。";
  $("success-box").hidden = true;
}
function hideError() { $("error-box").hidden = true; }

function setProgress(pct, text, indeterminate = false) {
  $("progress-wrap").hidden = false;
  const fill = $("progress-fill");
  fill.style.width = indeterminate ? "100%" : `${Math.max(0, Math.min(100, pct))}%`;
  fill.classList.toggle("indeterminate", !!indeterminate);
  $("progress-text").textContent = text;
}

uploadBtn.addEventListener("click", () => {
  if (!selectedFile) return;
  stopPlay();
  hideError();
  uploadBtn.disabled = true;
  setProgress(0, `上传 ${selectedFile.name} … 0%`);

  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/upload");
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) {
      const pct = Math.round((e.loaded / e.total) * 100);
      setProgress(pct, `上传中… ${pct}%（${(e.loaded / 1024 / 1024).toFixed(1)}/${(e.total / 1024 / 1024).toFixed(1)} MiB）`);
    }
  };
  xhr.onload = () => {
    uploadBtn.disabled = false;
    let data = null;
    try { data = JSON.parse(xhr.responseText); } catch (e) { /* ignore */ }
    if (xhr.status >= 200 && xhr.status < 300 && data && data.ok) {
      setProgress(100, "解析还原完成 ✓");
      renderJob(data.job);
      setTimeout(() => { $("progress-wrap").hidden = true; }, 1200);
    } else {
      setProgress(0, "上传失败", true);
      const err = (data && data.error) || { code: `HTTP_${xhr.status}`, message: `服务器返回 ${xhr.status}` };
      showError(err);
      setTimeout(() => { $("progress-wrap").hidden = true; }, 4000);
    }
  };
  xhr.onerror = () => {
    uploadBtn.disabled = false;
    setProgress(0, "网络错误", true);
    showError({ code: "NETWORK", message: "无法连接选帧服务（网络中断或服务已停止）。请确认 Docker Compose 服务正在运行。" });
    setTimeout(() => { $("progress-wrap").hidden = true; }, 4000);
  };
  const fd = new FormData();
  fd.append("file", selectedFile, selectedFile.name);
  // 处理 2048²×120 帧需要一些时间，给足超时（XHR 无默认超时）
  xhr.timeout = 600000;
  xhr.ontimeout = () => {
    uploadBtn.disabled = false;
    showError({ code: "TIMEOUT", message: "解析超过 10 分钟未完成，已终止等待。请检查服务日志或使用更小的样片。" });
  };
  setProgress(0, "上传中…");
  xhr.send(fd);
});

// ---------------------------------------------------------------- 渲染任务
function renderJob(job) {
  state.job = job;
  state.picker = job.picker_frames || [];
  state.cover = job.cover;
  state.cur = 0;
  state.mode = "anim";

  $("workspace").hidden = false;
  $("success-box").hidden = false;
  $("success-msg").innerHTML =
    `任务 <code>${job.job_id}</code>：${escapeHtml(job.filename)} 已还原 ` +
    `<strong>${job.all_frames.length}</strong> 个 APNG 帧；选帧列表 ` +
    `<strong>${job.animation_frame_count}</strong> 个动画帧` +
    (job.cover_excluded_from_numbering ? "（独立封面不计入帧号）" : "（首帧即默认封面）") +
    `。`;

  const c = job.canvas || {};
  $("meta-filename").textContent = job.filename;
  $("meta-canvas").textContent = `${c.width}×${c.height} · ${c.color_model || "RGBA"} · ${c.bit_depth || 8} 位 · ${c.interlace === 0 ? "非隔行" : "隔行"}`;
  $("meta-frames").textContent = `${job.animation_frame_count} 帧（APNG 共 ${job.all_frames.length} 个 fcTL）`;
  $("meta-plays").textContent = job.apng && job.apng.num_plays ? `${job.apng.num_plays} 次` : "无限循环 (0)";
  $("meta-jobid").textContent = job.job_id;
  $("jump-input").max = String(state.picker.length);
  $("jump-total").textContent = `/ ${state.picker.length}`;

  // 封面卡（下载按钮的监听器在文件下方统一绑定）
  if (state.cover) {
    $("cover-img").src = state.cover.urls.full;
    $("cover-meta").innerHTML =
      `APNG 帧索引 #${state.cover.index}（IDAT 默认图）<br>` +
      `矩形 ${state.cover.rect.width}×${state.cover.rect.height} @ (${state.cover.rect.x}, ${state.cover.rect.y})<br>` +
      `SHA-256(原始 RGBA) <code>${(state.cover.raw_sha256 || "").slice(0, 20)}…</code>`;
  }

  buildStrip();
  showAnim(0, { scroll: false });
  $("workspace").scrollIntoView({ behavior: "smooth", block: "start" });
  refreshRss();
}

function buildStrip() {
  const strip = $("filmstrip");
  strip.innerHTML = "";

  // 封面磁贴（特殊样式）
  if (state.cover) {
    const t = document.createElement("div");
    t.className = "tile cover-tile";
    t.dataset.kind = "cover";
    t.setAttribute("role", "option");
    t.innerHTML =
      `<span class="tile-tag">封面</span>` +
      `<img loading="lazy" src="${state.cover.urls.thumb}" alt="独立封面缩略图">` +
      `<span class="tile-no">独立封面</span>`;
    t.addEventListener("click", () => showCover());
    strip.appendChild(t);
  }

  state.picker.forEach((f, i) => {
    const t = document.createElement("div");
    t.className = "tile";
    t.dataset.kind = "anim";
    t.dataset.i = String(i);
    t.setAttribute("role", "option");
    t.setAttribute("aria-selected", "false");
    const op = f.dispose_op;
    const opLabel = op === 0 ? "D0" : op === 1 ? "D1" : "D2";
    t.innerHTML =
      `<span class="tile-op" title="${escapeHtml(f.dispose)} / ${escapeHtml(f.blend)}">${opLabel}·B${f.blend_op}</span>` +
      `<img loading="lazy" src="${f.urls.thumb}" alt="动画帧 ${f.frame_no} 缩略图">` +
      `<span class="tile-no">#${f.frame_no} · idx${f.index}</span>`;
    t.addEventListener("click", () => { stopPlay(); showAnim(i); });
    strip.appendChild(t);
  });
}

function currentDownloadUrl() {
  if (state.mode === "cover" && state.cover) return state.cover.urls.download;
  const f = state.picker[state.cur];
  return f ? (f.urls.picker_download || f.urls.download) : null;
}

function downloadUrl(url) {
  const a = document.createElement("a");
  a.href = url;
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
  toast("已开始下载整幅 PNG（含透明度）");
}

$("download-btn").addEventListener("click", () => {
  const url = currentDownloadUrl();
  if (url) downloadUrl(url);
});
$("cover-download-btn").addEventListener("click", () => {
  if (state.cover) downloadUrl(state.cover.urls.download);
});

// ---------------------------------------------------------------- 选帧显示
let imgToken = 0;
function setMainImage(url) {
  const img = $("main-img");
  const token = ++imgToken;
  $("viewer-loading").hidden = false;
  $("viewer-loading").textContent = "加载中…";
  const tmp = new Image();
  tmp.onload = () => {
    if (token !== imgToken) return;  // 快速来回切帧时丢弃过期结果
    img.src = tmp.src;
    $("viewer-loading").hidden = true;
  };
  tmp.onerror = () => {
    if (token !== imgToken) return;
    $("viewer-loading").textContent = "图片加载失败";
  };
  tmp.src = url + (url.includes("?") ? "&" : "?") + "t=" + Date.now();
}

function markActiveTile(shouldScroll = true) {
  document.querySelectorAll(".tile").forEach((t) => t.classList.remove("active"));
  if (state.mode === "cover") {
    const ct = document.querySelector('.tile[data-kind="cover"]');
    if (ct) ct.classList.add("active");
  } else {
    const t = document.querySelector(`.tile[data-kind="anim"][data-i="${state.cur}"]`);
    if (t) {
      t.classList.add("active");
      t.setAttribute("aria-selected", "true");
      if (shouldScroll) t.scrollIntoView({ behavior: "smooth", inline: "center", block: "nearest" });
    }
  }
}

function showAnim(i, opts = {}) {
  if (!state.picker.length) return;
  state.mode = "anim";
  state.cur = (i + state.picker.length) % state.picker.length;
  const f = state.picker[state.cur];
  setMainImage(f.urls.full);
  $("jump-input").value = f.frame_no;
  $("frame-badges").innerHTML =
    `<span class="badge b-rect">矩形 ${f.rect.width}×${f.rect.height} @(${f.rect.x},${f.rect.y})</span>` +
    `<span class="badge b-dispose" title="${escapeHtml(f.dispose)}">处置 D${f.dispose_op}</span>` +
    `<span class="badge b-blend" title="${escapeHtml(f.blend)}">混合 B${f.blend_op}</span>` +
    `<span class="badge">延迟 ${f.delay_ms} ms</span>`;
  $("frame-caption").innerHTML =
    `动画帧 <strong>#${f.frame_no}</strong> / ${state.picker.length}` +
    `（APNG 全序列索引 <code>#${f.index}</code>，fcTL 序列号 ${f.sequence}）` +
    ` <span class="muted">— 导出为 ${$("meta-canvas").textContent.split(" · ")[0]} 整幅 RGBA PNG</span>`;
  $("download-note").textContent =
    `将下载动画帧 #${f.frame_no} 还原后的整幅 PNG（含透明度），文件名 apng-frame-${state.job.job_id}-anim-${String(f.frame_no).padStart(3, "0")}.png`;
  markActiveTile(opts.scroll !== false);
}

function showCover() {
  if (!state.cover) return;
  stopPlay();
  state.mode = "cover";
  setMainImage(state.cover.urls.full);
  $("jump-input").value = 1;
  $("frame-badges").innerHTML =
    `<span class="badge b-rect">封面矩形 ${state.cover.rect.width}×${state.cover.rect.height}</span>` +
    `<span class="badge" style="color:#ffd9a8;border-color:#6e5426">独立封面 · 不计入动画帧号</span>`;
  $("frame-caption").innerHTML =
    `<strong>独立封面</strong>（APNG IDAT 默认图，全序列索引 #${state.cover.index}）` +
    ` <span class="muted">— 静态看图器与旧字幕机看到的默认画面</span>`;
  $("download-note").textContent = "将下载独立封面的整幅 RGBA PNG。";
  markActiveTile(true);
}

// ---------------------------------------------------------------- 控制按钮
$("first-btn").addEventListener("click", () => { stopPlay(); showAnim(0); });
$("last-btn").addEventListener("click", () => { stopPlay(); showAnim(state.picker.length - 1); });
$("prev-btn").addEventListener("click", () => { stopPlay(); showAnim(state.mode === "cover" ? 0 : state.cur - 1); });
$("next-btn").addEventListener("click", () => { stopPlay(); showAnim(state.mode === "cover" ? 0 : state.cur + 1); });
$("jump-btn").addEventListener("click", jumpFromInput);
$("jump-input").addEventListener("keydown", (e) => { if (e.key === "Enter") jumpFromInput(); });
function jumpFromInput() {
  const no = parseInt($("jump-input").value, 10);
  if (!Number.isFinite(no) || no < 1 || no > state.picker.length) {
    toast(`帧号需在 1..${state.picker.length} 之间`);
    return;
  }
  stopPlay();
  // picker 中 frame_no 从 1 开始且与数组顺序一致
  const idx = state.picker.findIndex((f) => f.frame_no === no);
  showAnim(idx >= 0 ? idx : no - 1);
}

document.addEventListener("keydown", (e) => {
  if ($("workspace").hidden) return;
  const tag = (document.activeElement && document.activeElement.tagName) || "";
  if (tag === "INPUT" || tag === "TEXTAREA") return;
  if (e.key === "ArrowLeft") { e.preventDefault(); $("prev-btn").click(); }
  else if (e.key === "ArrowRight") { e.preventDefault(); $("next-btn").click(); }
  else if (e.key === "Home") { e.preventDefault(); $("first-btn").click(); }
  else if (e.key === "End") { e.preventDefault(); $("last-btn").click(); }
});

// ---------------------------------------------------------------- 自动播放
function stopPlay() {
  state.playing = false;
  if (state.playTimer) { clearTimeout(state.playTimer); state.playTimer = null; }
  $("play-btn").textContent = "▶ 播放";
}
$("play-btn").addEventListener("click", () => {
  if (state.playing) { stopPlay(); return; }
  if (!state.picker.length) return;
  state.playing = true;
  $("play-btn").textContent = "⏸ 暂停";
  const tick = () => {
    if (!state.playing) return;
    if (state.mode === "cover") showAnim(0);
    else showAnim(state.cur + 1);
    const f = state.picker[state.cur];
    const delay = Math.max(30, f ? f.delay_ms : 100);
    state.playTimer = setTimeout(tick, delay);
  };
  tick();
});

// ---------------------------------------------------------------- Toast
let toastTimer = null;
function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 2600);
}

function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}
