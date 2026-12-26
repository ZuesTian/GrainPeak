"use strict";

// Shared presentation math. The data and fitted values stay in the workbench.
function nice(value, digits = 5) {
  if (value == null || value === "") return "—";
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  const magnitude = Math.abs(number);
  if (magnitude && (magnitude >= 10000 || magnitude < 0.001)) return number.toExponential(3);
  // Trim only fractional zeros. An integer tick such as 1400 must keep both zeros.
  return String(Number(number.toFixed(digits)));
}

function chartFrame(svg, { xMin, xMax, yMin, yMax }) {
  const W = Math.max(350, Math.min(1120, Math.round(svg.clientWidth * 1.25)));
  const H = Math.max(312, Math.round(W * 500 / 1120));
  const L = 86, R = 28, T = 26, B = 61;
  const width = W - L - R, height = H - T - B;
  const viewBox = `0 0 ${W} ${H}`;
  if (svg.getAttribute("viewBox") !== viewBox) svg.setAttribute("viewBox", viewBox);
  return {
    W, H, L, R, T, B, xMin, xMax, yMin, yMax,
    sx: x => L + (x - xMin) / (xMax - xMin || 1) * width,
    sy: y => T + (yMax - y) / (yMax - yMin || 1) * height,
    ux: px => xMin + (px - L) / width * (xMax - xMin),
    uy: py => yMax - (py - T) / height * (yMax - yMin),
  };
}

function chartAxes({ W, H, L, R, T, B, xMin, xMax, yMin, yMax }, xTitle) {
  const xSteps = Math.min(5, Math.floor((W - L - R) / 105));
  const ySteps = 5;
  const tick = (value, step) => {
    if (Math.abs(value) < Math.abs(step) * 1e-10) return "0";
    const digits = 1 - Math.floor(Math.log10(Math.abs(step) || 1));
    return nice(value, Math.min(10, Math.max(2, digits)));
  };
  let html = "";
  for (let i = 0; i <= xSteps; i++) {
    const x = L + i / xSteps * (W - L - R);
    const step = (xMax - xMin) / xSteps;
    const value = tick(xMin + i * step, step);
    const anchor = i === xSteps && value.length > 5 ? "end" : "middle";
    html += `<line class="grid" x1="${x}" y1="${T}" x2="${x}" y2="${H-B}"/><text class="axis" x="${x}" y="${H-36}" text-anchor="${anchor}">${value}</text>`;
  }
  for (let i = 0; i <= ySteps; i++) {
    const y = T + i / ySteps * (H - T - B);
    const step = (yMax - yMin) / ySteps;
    const value = tick(yMax - i * step, step);
    html += `<line class="grid" x1="${L}" y1="${y}" x2="${W-R}" y2="${y}"/><text class="axis" x="${L-8}" y="${y+5}" text-anchor="end">${value}</text>`;
  }
  return html + `<text class="axis" text-anchor="middle" x="${(L+W-R)/2}" y="${H-9}">${xTitle}</text>`;
}

function svgPoint(event) {
  const inverse = event.currentTarget.getScreenCTM().inverse();
  return new DOMPoint(event.clientX, event.clientY).matrixTransform(inverse);
}

function watchChart(svg, redraw) {
  let previousWidth = 0;
  new ResizeObserver(() => {
    if (!svg.clientWidth || previousWidth === svg.clientWidth) return;
    previousWidth = svg.clientWidth;
    redraw();
  }).observe(svg);
}
