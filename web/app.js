"use strict";

const MAX_FILES = 6;
const MAX_BYTES = 2 * 1024 * 1024;
const palette = ["#146bea", "#9057dc", "#d47a32", "#b54f79", "#00889a", "#70933d"];
const state = { docs: [], activeId: null, busy: false, drawFrame: 0 };
const $ = (selector) => document.querySelector(selector);
const fileInput = $("#fileInput");
const dropzone = $("#dropzone");

function uid() {
  return globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function activeDoc() {
  return state.docs.find((doc) => doc.id === state.activeId) || null;
}

function visibleDocs() {
  return state.docs.filter((doc) => doc.visible);
}

function setMessage(text = "", kind = "error") {
  const element = $("#message");
  element.textContent = text;
  element.dataset.kind = kind;
  element.hidden = !text;
}


function escapeHtml(text) {
  const element = document.createElement("span");
  element.textContent = String(text ?? "");
  return element.innerHTML.replaceAll('"', "&quot;");
}

function parseText(text) {
  const rows = [];
  for (const [index, line] of text.split(/\r\n?|\n/).entries()) {
    const clean = line.trim();
    if (!clean || clean.startsWith("#")) continue;
    const parts = /[,;\t]/.test(clean) ? clean.split(/[,;\t]/, 2).map(v => v.trim()) : clean.split(/\s+/, 2);
    const x = Number(parts[0]);
    const y = Number(parts[1]);
    if (parts[0] && parts[1] && Number.isFinite(x) && Number.isFinite(y)) rows.push([x, y]);
    else if (Number.isFinite(x) || /^(?:[+-]?Infinity|NaN)$/i.test(parts[0])) throw new Error(`第 ${index + 1} 行的粒径或强度无效，请检查空列或非数值。`);
    if (rows.length > 20000) throw new Error("单个文件不能超过 20,000 个数据点。");
  }
  rows.sort((a, b) => a[0] - b[0]);
  const unique = [];
  let lastX;
  for (const row of rows) {
    if (row[0] !== lastX) unique.push(row);
    lastX = row[0];
  }
  if (unique.length < 4) throw new Error("有效的两列数值数据少于 4 行。");
  return { x: unique.map((row) => row[0]), y: unique.map((row) => row[1]) };
}

function downsample(curve, maximum = 1500) {
  if (curve.x.length <= maximum) return curve;
  const x = [], y = [];
  const step = (curve.x.length - 1) / (maximum - 1);
  for (let index = 0; index < maximum; index += 1) {
    const source = Math.round(index * step);
    x.push(curve.x[source]);
    y.push(curve.y[source]);
  }
  return { x, y };
}

function transformedPreview(doc) {
  const mode = $("#axisMode").value;
  const x = [], y = [];
  doc.raw.x.forEach((value, index) => {
    if (mode === "linear") {
      x.push(value); y.push(doc.raw.y[index]);
    } else if (value > 0) {
      x.push(mode === "log10" ? Math.log10(value) : Math.log(value));
      y.push(doc.raw.y[index]);
    }
  });
  if (x.length < 4) throw new Error(`${doc.name} 在对数坐标下没有足够的正横坐标。`);
  return downsample({ x, y });
}

function optionsSignature() {
  return [$("#axisMode").value, $("#model").value, $("#fixedFour").checked ? 4 : Number($("#peakCount").value), $("#fixedFour").checked].join("|");
}

function statusFor(doc) {
  if (doc.error) return "错误";
  if (!doc.result) return "待拟合";
  return doc.fitSignature === optionsSignature() ? "已拟合" : "参数已变";
}

function currentFit(doc) {
  return !doc.error && doc.fitSignature === optionsSignature() ? doc.result : null;
}

function addDocument(filename, text, parsedRaw = null) {
  if (state.docs.length >= MAX_FILES) throw new Error(`最多同时管理 ${MAX_FILES} 个文件。`);
  const raw = parsedRaw || parseText(text);
  const doc = { id: uid(), name: filename, text, raw, visible: true, result: null, fitSignature: "", error: "", color: palette[state.docs.length % palette.length] };
  document.dispatchEvent(new Event("cnt-data-imported"));
  state.docs.push(doc);
  state.activeId = doc.id;
}

function pastedFilename(defaultStem, extension) {
  const requested = $("#pasteName").value.trim().replace(/[\\/:*?"<>|]/g, "_").slice(0, 80);
  const stem = requested || `${defaultStem}-${new Date().toISOString().replace(/[-:TZ.]/g, "").slice(0, 14)}`;
  return /\.[a-z0-9]+$/i.test(stem) ? stem : `${stem}.${extension}`;
}

const pasteCache = { text: "", data: null, timer: 0 };

function pastedPreview() {
  const text = $("#pasteText").value.trim();
  if (!text) throw new Error("请先粘贴两列粒度数据。");
  if (new Blob([text]).size > MAX_BYTES) throw new Error("粘贴内容超过 2 MB。");
  if (pasteCache.text !== text || !pasteCache.data) {
    pasteCache.text = text;
    pasteCache.data = parseText(text);
  }
  return { text, data: pasteCache.data };
}

function schedulePastePreview() {
  clearTimeout(pasteCache.timer);
  pasteCache.text = "";
  pasteCache.data = null;
  $("#addPastedButton").disabled = true;
  pasteCache.timer = setTimeout(updatePastePreview, 140);
}

function updatePastePreview() {
  const status = $("#pasteStatus");
  const button = $("#addPastedButton");
  try {
    const { data } = pastedPreview();
    status.textContent = `已识别 ${data.x.length.toLocaleString()} 点 · X ${nice(data.x[0])}–${nice(data.x[data.x.length - 1])}`;
    status.dataset.state = "ready";
    button.disabled = state.busy || state.docs.length >= MAX_FILES;
  } catch (error) {
    status.textContent = $("#pasteText").value.trim() ? error.message : "支持制表符、逗号、分号和空格分隔。";
    status.dataset.state = $("#pasteText").value.trim() ? "error" : "";
    button.disabled = true;
  }
}

async function readPastedText() {
  try {
    if (!navigator.clipboard?.readText) throw new Error("当前浏览器不允许直接读取剪贴板，请在粘贴框中按 Ctrl+V。");
    const text = await navigator.clipboard.readText();
    if (!text.trim()) throw new Error("剪贴板中没有文本数据。");
    $("#pasteText").value = text;
    updatePastePreview();
  } catch (error) {
    setMessage(error.name === "NotAllowedError" ? "浏览器未授权读取剪贴板，请在粘贴框中按 Ctrl+V。" : error.message);
  }
}

function addPastedDocument() {
  if (state.busy) return;
  try {
    const { text, data } = pastedPreview();
    const filename = pastedFilename("粘贴粒度", "csv");
    addDocument(filename, text, data);
    $("#pasteText").value = "";
    $("#pasteName").value = "";
    $("#pastePanel").open = false;
    pasteCache.text = "";
    pasteCache.data = null;
    renderAll();
    setMessage(`${filename} 已加入数据队列。`, "success");
  } catch (error) {
    setMessage(error.message);
    updatePastePreview();
  }
}

async function readFiles(fileList) {
  if (state.busy) return;
  setMessage();
  const files = [...fileList];
  if (!files.length) return;
  const remaining = MAX_FILES - state.docs.length;
  if (files.length > remaining) setMessage(`只添加前 ${remaining} 个文件；工作台最多同时管理 ${MAX_FILES} 个。`, "warning");
  for (const file of files.slice(0, remaining)) {
    try {
      if (file.size > MAX_BYTES) throw new Error(`${file.name} 超过 2 MB。`);
      addDocument(file.name, await file.text());
    } catch (error) {
      setMessage(error.message);
    }
  }
  fileInput.value = "";
  renderAll();
}

fileInput.addEventListener("change", () => readFiles(fileInput.files));
$("#openData").addEventListener("click", () => $("#fileInput").click());
$("#openPaste").addEventListener("click", () => {
  $("#pastePanel").open = true;
  $("#pasteText").focus();
});
for (const zone of [dropzone, $("#emptyState")]) {
  zone.addEventListener("dragover", (event) => {
    event.preventDefault();
    zone.classList.add("dragging");
  });
  zone.addEventListener("dragleave", () => zone.classList.remove("dragging"));
  zone.addEventListener("drop", (event) => {
    event.preventDefault();
    zone.classList.remove("dragging");
    readFiles(event.dataTransfer.files);
  });
}
$("#pasteText").addEventListener("input", schedulePastePreview);
$("#readClipboardButton").addEventListener("click", readPastedText);
$("#addPastedButton").addEventListener("click", addPastedDocument);

$("#sampleButton").addEventListener("click", async () => {
  if (state.busy) return;
  if (state.docs.length && !window.confirm("载入示例会替换当前文件和分析结果，继续吗？")) return;
  setMessage();
  setBusy(true, "正在载入示例…");
  try {
    const response = await fetch("api/samples", { cache: "no-store" });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || "示例数据暂不可用。");
    state.docs = [];
    for (const sample of body.files.slice(0, MAX_FILES)) addDocument(sample.filename, sample.text);
    state.activeId = state.docs[0]?.id || null;
    // The supplied examples span different x domains. Start with one readable curve.
    for (const doc of state.docs) doc.visible = doc.id === state.activeId;
    setMessage("两份示例的横坐标范围不同，默认显示第一份。可切换文件或选择全部叠加。", "success");
    renderAll();
  } catch (error) { setMessage(error.message); }
  finally { setBusy(false); updatePastePreview(); }
});

$("#fileList").addEventListener("click", (event) => {
  const row = event.target.closest("[data-id]");
  if (!row || event.target.closest(".visibility")) return;
  const id = row.dataset.id;
  if (event.target.closest("[data-remove]")) {
    setMessage();
    state.docs = state.docs.filter((doc) => doc.id !== id);
    if (state.activeId === id) state.activeId = state.docs[0]?.id || null;
  } else {
    const solo = visibleDocs().length === 1 && activeDoc()?.visible;
    state.activeId = id;
    if (solo) for (const doc of state.docs) doc.visible = doc.id === id;
  }
  renderAll();
});

$("#fileList").addEventListener("change", (event) => {
  if (!event.target.matches("input[type=checkbox]")) return;
  const doc = state.docs.find((item) => item.id === event.target.closest("[data-id]")?.dataset.id);
  if (doc) doc.visible = event.target.checked;
  renderAll();
});

$("#showAll").addEventListener("click", () => {
  for (const doc of state.docs) doc.visible = true;
  renderAll();
});
$("#showCurrent").addEventListener("click", () => {
  for (const doc of state.docs) doc.visible = doc.id === state.activeId;
  renderAll();
});

$("#fixedFour").addEventListener("change", () => {
  $("#peakCount").value = $("#fixedFour").checked ? "4" : $("#peakCount").value;
  $("#peakCount").disabled = $("#fixedFour").checked;
  renderAll();
});

$("#axisMode").addEventListener("change", () => {
  for (const doc of state.docs) { doc.error = ""; }
  renderAll();
});
["#model", "#peakCount"].forEach((selector) => $(selector).addEventListener("input", renderAll));
$("#showLabels").addEventListener("change", scheduleDraw);

function requestOptions() {
  return { axis_mode: $("#axisMode").value, model: $("#model").value, peak_count: Number($("#peakCount").value), use_fixed_four: $("#fixedFour").checked };
}

async function fitOne(doc) {
  const signature = optionsSignature();
  const response = await fetch("api/fit", {
    signal: AbortSignal.timeout(150000),
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...requestOptions(), client_id: doc.id, filename: doc.name, text: doc.text }),
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "拟合失败。");
  doc.result = body;
  doc.fitSignature = signature;
  doc.error = "";
}

function setBusy(busy, text = "") {
  state.busy = busy;
  $(".control-fields").disabled = busy;
  for (const id of ["#axisMode", "#model", "#fixedFour", "#sampleButton"]) $(id).disabled = busy;
  $("#peakCount").disabled = busy || $("#fixedFour").checked;
  $("#progressLine").hidden = !busy;
  $("#progressText").textContent = text || "计算中";
  updateButtons();
}

$("#fitActiveButton").addEventListener("click", async () => {
  const doc = activeDoc();
  if (!doc || state.busy) return;
  setMessage(); setBusy(true, `正在拟合 ${doc.name}`);
  try {
    await fitOne(doc);
    setMessage(`${doc.name} 拟合完成。`, "success");
  } catch (error) { doc.error = error.message; setMessage(error.message); }
  finally { setBusy(false); renderAll(); }
});

$("#fitVisibleButton").addEventListener("click", async () => {
  const docs = visibleDocs();
  if (!docs.length || state.busy) return;
  setMessage(); setBusy(true, `正在独立拟合 ${docs.length} 个可见文件`);
  try {
    const signature = optionsSignature();
    const response = await fetch("api/batch-fit", {
      signal: AbortSignal.timeout(150000),
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...requestOptions(), files: docs.map((doc) => ({ client_id: doc.id, filename: doc.name, text: doc.text })) }),
    });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || "批量拟合失败。");
    for (const result of body.results) {
      const doc = state.docs.find((item) => item.id === result.client_id);
      if (doc) { doc.result = result; doc.fitSignature = signature; doc.error = ""; }
    }
    for (const failure of body.errors) {
      const doc = state.docs.find((item) => item.id === failure.client_id);
      if (doc) doc.error = failure.error;
    }
    const cacheHits = body.results.filter((item) => item.cache_hit).length;
    const note = body.errors.length ? `；${body.errors.length} 个失败` : "";
    setMessage(`完成 ${body.succeeded}/${body.requested} 个文件${note}${cacheHits ? `；${cacheHits} 个命中缓存` : ""}。`, body.errors.length ? "warning" : "success");
  } catch (error) {
    for (const doc of docs) doc.error = error.message;
    setMessage(error.message);
  }
  finally { setBusy(false); renderAll(); }
});

$("#clearFitButton").addEventListener("click", () => {
  const doc = activeDoc();
  if (!doc) return;
  doc.result = null; doc.fitSignature = ""; doc.error = "";
  setMessage(`已清除 ${doc.name} 的拟合结果。`, "success");
  renderAll();
});

function renderFileList() {
  $("#fileCount").textContent = `${state.docs.length} / ${MAX_FILES}`;
  if (!state.docs.length) {
    $("#fileList").innerHTML = '<p class="list-empty">尚未添加数据文件</p>';
    return;
  }
  $("#fileList").innerHTML = state.docs.map((doc) => `
    <div class="file-row ${doc.id === state.activeId ? "active" : ""}" data-id="${doc.id}">
      <label class="visibility" title="显示 / 隐藏"><input type="checkbox" aria-label="叠加 ${escapeHtml(doc.name)}" ${doc.visible ? "checked" : ""}/><i style="--file-color:${doc.color}"></i></label>
      <button class="file-name" type="button"><b>${escapeHtml(doc.name)}</b><small class="status-${statusFor(doc)}">${statusFor(doc)} · ${doc.raw.x.length.toLocaleString()} 点</small></button>
      <button class="remove" data-remove type="button" title="移除文件">×</button>
    </div>`).join("");
}

function updateButtons() {
  const doc = activeDoc();
  $("#showAll").disabled = $("#showCurrent").disabled = !doc;
  $("#fitActiveButton").disabled = state.busy || !doc;
  $("#fitVisibleButton").disabled = state.busy || !visibleDocs().length;
  $("#clearFitButton").disabled = state.busy || !doc?.result;
  $("#exportButton").disabled = !state.docs.length || state.busy;
}

function renderResult() {
  const doc = activeDoc();
  $("#emptyState").hidden = Boolean(state.docs.length);
  $("#resultContent").hidden = !state.docs.length;
  const stale = doc?.result && doc.fitSignature !== optionsSignature();
  $("#activeFileLabel").dataset.stale = String(Boolean(stale));
  $("#activeFileLabel").textContent = doc ? doc.name + (stale ? " · 参数已更改，请重新拟合" : "") : "";
  if (!doc) return;
  const result = currentFit(doc);
  $("#rSquared").textContent = result ? nice(result.r_squared, 6) : "—";
  $("#rmse").textContent = result ? nice(result.rmse, 6) : "—";
  $("#pointCount").textContent = (result?.point_count || doc.raw.x.length).toLocaleString();
  $("#modelName").textContent = result?.model || "原始数据";
  $("#tableHint").textContent = result ? `${doc.name} · ${result.peaks.length} 个峰` : "拟合后显示";
  $("#peakRows").innerHTML = result?.peaks.length
    ? result.peaks.map((peak) => `<tr><td><b>${peak.index}</b></td><td>${nice(peak.center)}</td><td>${nice(peak.height)}</td><td>${nice(peak.width)}</td><td>${nice(peak.area)}</td><td>${nice(peak.area_ratio, 2)}%</td><td>${nice(peak.extra)}</td><td>${escapeHtml(peak.meaning || "—")}</td></tr>`).join("")
    : '<tr><td colspan="8">尚无拟合参数；可先查看原始曲线，再运行拟合。</td></tr>';
  scheduleDraw();
}

function scheduleDraw() {
  cancelAnimationFrame(state.drawFrame);
  state.drawFrame = requestAnimationFrame(drawChart);
}

function drawChart() {
  const svg = $("#chart");
  const docs = visibleDocs();
  const plotted = [];
  $("#peakKey").replaceChildren();
  for (const doc of docs) {
    try {
      const currentResult = currentFit(doc);
      plotted.push({ doc, raw: currentResult?.raw || transformedPreview(doc), result: currentResult });
    } catch (error) { doc.error = error.message; }
  }
  if (!plotted.length) {
    svg.innerHTML = '<text class="chart-empty" x="50%" y="50%" text-anchor="middle">没有可见曲线</text>';
    $("#chartLegend").innerHTML = "";
    return;
  }

  let xMin = Infinity, xMax = -Infinity, yMinRaw = Infinity, yMaxRaw = -Infinity;
  for (const item of plotted) {
    const curves = [item.raw, ...(item.result ? [item.result.fit, ...item.result.components] : [])];
    for (const curve of curves) {
      for (const value of curve.x) { if (value < xMin) xMin = value; if (value > xMax) xMax = value; }
      for (const value of curve.y) { if (Number.isFinite(value)) { if (value < yMinRaw) yMinRaw = value; if (value > yMaxRaw) yMaxRaw = value; } }
    }
  }
  const pad = Math.max((yMaxRaw - yMinRaw) * 0.08, 1e-9);
  const yMin = yMinRaw - pad, yMax = yMaxRaw + pad;
  const g = chartFrame(svg, { xMin, xMax, yMin, yMax });
  const { sx, sy, T, W, R } = g;
  const path = (curve) => curve.x.map((x, index) => `${index ? "L" : "M"}${sx(x).toFixed(2)},${sy(curve.y[index]).toFixed(2)}`).join(" ");
  const axis = { linear: "粒径坐标", log10: "log10(粒径)", ln: "ln(粒径)" }[$("#axisMode").value];
  let html = chartAxes(g, axis);
  for (const { doc, raw, result } of plotted) {
    html += `<path class="chart-raw" style="stroke:${doc.color}" d="${path(raw)}"/>`;
    if (!result) continue;
    result.components.forEach((curve) => { html += `<path class="chart-part" style="stroke:${doc.color}" d="${path({x:curve.x, y:curve.y.map(y => y + result.baseline)})}"/>`; });
    html += `<path class="chart-fit" style="stroke:${doc.color}" d="${path(result.fit)}"/>`;
    if ($("#showLabels").checked && doc.id === state.activeId) {
      const labels = [];
      for (const peak of result.peaks) {
        if (!Number.isFinite(peak.center) || !Number.isFinite(peak.height)) continue;
        const x = sx(peak.center), y = sy(peak.height + result.baseline);
        const tx = Math.min(x + 6, W - R - 32);
        let ty = Math.max(T + 14, y - 20);
        while (labels.some(label => Math.abs(label.x - tx) < 40 && Math.abs(label.y - ty) < 20)) ty += 22;
        labels.push({x: tx, y: ty});
        html += `<line class="peak-link" stroke="${doc.color}" x1="${x}" y1="${y}" x2="${tx}" y2="${ty}"/><text class="peak-label" fill="${doc.color}" x="${tx}" y="${ty}">P${peak.index}</text>`;
        if (peak.meaning) {
          const item = document.createElement("span");
          item.textContent = `P${peak.index}  ${peak.meaning}`;
          $("#peakKey").append(item);
        }
      }
    }
  }
  svg.innerHTML = html;
  $("#chartLegend").innerHTML = plotted.map(({ doc, result }) => `<span style="--file-color:${doc.color}"><i></i>${escapeHtml(doc.name)}${result ? " · 拟合" : " · 原始"}</span>`).join("");
}

function csvCell(value) {
  if (typeof value === "string" && /^\s*[=+@-]/.test(value)) value = "'" + value;
  return `"${String(value ?? "").replaceAll('"', '""')}"`;
}

$("#exportButton").addEventListener("click", () => {
  if (!state.docs.length) return;
  const rows = [["axis_mode", $("#axisMode").value], ["file_count", state.docs.length], [], ["RAW_DATA"], ["file", "visible", "x_raw", "y_raw"]];
  for (const doc of state.docs) doc.raw.x.forEach((x, index) => rows.push([doc.name, doc.visible, x, doc.raw.y[index]]));
  rows.push([], ["FIT_SUMMARY"], ["file", "model", "r_squared", "rmse"]);
  for (const doc of state.docs) if (currentFit(doc)) rows.push([doc.name, doc.result.model, doc.result.r_squared, doc.result.rmse]);
  rows.push([], ["PEAK_PARAMS"], ["file", "peak", "center", "height", "width", "area", "area_ratio", "extra", "meaning"]);
  for (const doc of state.docs) for (const peak of currentFit(doc)?.peaks || []) rows.push([doc.name, peak.index, peak.center, peak.height, peak.width, peak.area, peak.area_ratio, peak.extra, peak.meaning]);
  rows.push([], ["FIT_CURVES"], ["file", "x_fit", "y_fit", "component_index", "component_y"]);
  for (const doc of state.docs) {
    const result = currentFit(doc);
    if (!result) continue;
    result.fit.x.forEach((x, index) => {
      rows.push([doc.name, x, result.fit.y[index], "total", ""]);
      result.components.forEach((component, componentIndex) => rows.push([doc.name, x, "", componentIndex + 1, component.y[index]]));
    });
  }
  rows.push([], ["FIT_STATUS"], ["file", "status", "error"]);
  for (const doc of state.docs) rows.push([doc.name, statusFor(doc), doc.error]);
  const csv = rows.map((row) => row.map(csvCell).join(",")).join("\r\n");
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob(["\ufeff", csv], { type: "text/csv;charset=utf-8" }));
  link.download = "grain_comparison_result.csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 0);
});

function renderAll() {
  renderFileList();
  updateButtons();
  renderResult();
  updatePastePreview();
}

renderAll();
watchChart($("#chart"), scheduleDraw);
