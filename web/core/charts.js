// Small dependency-free SVG / HTML charts shared by the apps (ML workbench, sporophyte site).

const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function niceTicks(min, max, n = 5) {
  if (!(isFinite(min) && isFinite(max))) return [0, 1];
  if (min === max) { min -= 0.5; max += 0.5; }
  const span = max - min;
  const step0 = span / n;
  const mag = 10 ** Math.floor(Math.log10(step0));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => span / s <= n) || mag * 10;
  const out = [];
  for (let v = Math.ceil(min / step) * step; v <= max + step * 1e-6; v += step) out.push(+v.toFixed(10));
  return out;
}

const fmt = (v) => (Math.abs(v) >= 100 ? v.toFixed(0) : Math.abs(v) >= 10 ? v.toFixed(1) : +v.toFixed(3));

/**
 * Line chart. series: [{name, color, points: [[x, y], ...], dash}]
 * markers: [{x, label, color}] vertical lines (e.g. best epoch).
 */
export function lineChart({ series, width = 460, height = 190, xLabel = '', yLabel = '', yMin, yMax, markers = [], xTickFormat }) {
  const pts = series.flatMap((s) => s.points.filter((p) => p[1] !== null && p[1] !== undefined && isFinite(p[1])));
  if (!pts.length) return '<p class="muted small">No data yet.</p>';
  const m = { l: 44, r: 10, t: 22, b: 30 };
  const W = width - m.l - m.r, H = height - m.t - m.b;
  let x0 = Math.min(...pts.map((p) => p[0])), x1 = Math.max(...pts.map((p) => p[0]));
  if (x0 === x1) x1 = x0 + 1;
  let y0 = yMin ?? Math.min(...pts.map((p) => p[1])), y1 = yMax ?? Math.max(...pts.map((p) => p[1]));
  if (y0 === y1) { y0 -= 0.5; y1 += 0.5; }
  const pad = (y1 - y0) * 0.05;
  if (yMin === undefined) y0 -= pad;
  if (yMax === undefined) y1 += pad;
  const X = (v) => m.l + ((v - x0) / (x1 - x0)) * W;
  const Y = (v) => m.t + H - ((v - y0) / (y1 - y0)) * H;
  const xt = niceTicks(x0, x1, 6), yt = niceTicks(y0, y1, 4);
  let svg = `<svg class="chart" viewBox="0 0 ${width} ${height}" width="100%" preserveAspectRatio="xMidYMid meet" role="img">`;
  for (const v of yt) if (v >= y0 && v <= y1) svg += `<line x1="${m.l}" x2="${m.l + W}" y1="${Y(v)}" y2="${Y(v)}" class="grid"/><text x="${m.l - 5}" y="${Y(v) + 4}" text-anchor="end" class="tick">${fmt(v)}</text>`;
  for (const v of xt) if (v >= x0 && v <= x1) svg += `<text x="${X(v)}" y="${m.t + H + 14}" text-anchor="middle" class="tick">${esc(xTickFormat ? xTickFormat(v) : fmt(v))}</text>`;
  svg += `<line x1="${m.l}" x2="${m.l}" y1="${m.t}" y2="${m.t + H}" class="axis"/><line x1="${m.l}" x2="${m.l + W}" y1="${m.t + H}" y2="${m.t + H}" class="axis"/>`;
  for (const mk of markers) {
    if (mk.x < x0 || mk.x > x1) continue;
    svg += `<line x1="${X(mk.x)}" x2="${X(mk.x)}" y1="${m.t}" y2="${m.t + H}" stroke="${mk.color || '#888'}" stroke-dasharray="3 3"/><text x="${X(mk.x) + 3}" y="${m.t + 9}" class="tick">${esc(mk.label)}</text>`;
  }
  series.forEach((s) => {
    const p = s.points.filter((q) => q[1] !== null && q[1] !== undefined && isFinite(q[1]));
    if (!p.length) return;
    const d = p.map((q, i) => `${i ? 'L' : 'M'}${X(q[0]).toFixed(1)},${Y(q[1]).toFixed(1)}`).join('');
    svg += `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="${s.width || 1.8}" ${s.dash ? `stroke-dasharray="${s.dash}"` : ''}><title>${esc(s.name)}</title></path>`;
    if (p.length < 40) p.forEach((q) => { svg += `<circle cx="${X(q[0])}" cy="${Y(q[1])}" r="2.2" fill="${s.color}"><title>${esc(s.name)}: ${fmt(q[1])} @ ${fmt(q[0])}</title></circle>`; });
  });
  let lx = m.l;
  series.forEach((s) => {
    svg += `<line x1="${lx}" x2="${lx + 14}" y1="10" y2="10" stroke="${s.color}" stroke-width="2" ${s.dash ? `stroke-dasharray="${s.dash}"` : ''}/><text x="${lx + 17}" y="13" class="legend">${esc(s.name)}</text>`;
    lx += 24 + s.name.length * 5.6;
  });
  if (xLabel) svg += `<text x="${m.l + W / 2}" y="${height - 2}" text-anchor="middle" class="label">${esc(xLabel)}</text>`;
  if (yLabel) svg += `<text transform="translate(10 ${m.t + H / 2}) rotate(-90)" text-anchor="middle" class="label">${esc(yLabel)}</text>`;
  return svg + '</svg>';
}

/** Vertical bars (e.g. attention per month). rows: [{label, value, color}] */
export function columnChart(rows, { width = 460, height = 150, color = '#5b7a2e', yLabel = '' } = {}) {
  if (!rows.length) return '<p class="muted small">No data.</p>';
  const m = { l: 40, r: 6, t: 10, b: 30 };
  const W = width - m.l - m.r, H = height - m.t - m.b;
  const max = Math.max(...rows.map((r) => r.value), 1e-9);
  const bw = W / rows.length;
  let svg = `<svg class="chart" viewBox="0 0 ${width} ${height}" width="100%">`;
  for (const v of niceTicks(0, max, 3)) if (v <= max) svg += `<line x1="${m.l}" x2="${m.l + W}" y1="${m.t + H - (v / max) * H}" y2="${m.t + H - (v / max) * H}" class="grid"/><text x="${m.l - 4}" y="${m.t + H - (v / max) * H + 4}" text-anchor="end" class="tick">${fmt(v)}</text>`;
  rows.forEach((r, i) => {
    const h = (r.value / max) * H;
    svg += `<rect x="${m.l + i * bw + 1}" y="${m.t + H - h}" width="${Math.max(1, bw - 2)}" height="${h}" fill="${r.color || color}"><title>${esc(r.label)}: ${fmt(r.value)}</title></rect>`;
    if (rows.length <= 14 || i % Math.ceil(rows.length / 12) === 0) svg += `<text x="${m.l + i * bw + bw / 2}" y="${m.t + H + 13}" text-anchor="middle" class="tick">${esc(r.label)}</text>`;
  });
  if (yLabel) svg += `<text transform="translate(9 ${m.t + H / 2}) rotate(-90)" text-anchor="middle" class="label">${esc(yLabel)}</text>`;
  return svg + '</svg>';
}

/** Horizontal bar list (feature importance). */
export function barList(rows, { color = '#5b7a2e', format = (v) => v.toFixed(3), max } = {}) {
  if (!rows.length) return '<p class="muted small">No data.</p>';
  const top = max ?? Math.max(...rows.map((r) => Math.abs(r.value)), 1e-9);
  return `<ul class="bars">${rows.map((r) => `
    <li><div class="bar-label"><span>${esc(r.label)}</span><span class="muted">${format(r.value)}</span></div>
    <div class="bar-track"><div class="bar" style="width:${Math.max(0, (r.value / top) * 100)}%;background:${r.color || color}"></div></div></li>`).join('')}</ul>`;
}

/** Confusion matrix as an HTML table (rows = true class, columns = predicted). */
export function confusionMatrix(cm, classes) {
  if (!cm || !cm.length) return '<p class="muted small">No predictions.</p>';
  const rowSum = cm.map((r) => r.reduce((a, b) => a + b, 0));
  let h = '<div class="grid-wrap"><table class="cm"><thead><tr><th class="corner">true ↓ / predicted →</th>';
  classes.forEach((c) => { h += `<th title="${esc(c)}">${esc(c)}</th>`; });
  h += '<th>n</th></tr></thead><tbody>';
  cm.forEach((row, i) => {
    h += `<tr><th>${esc(classes[i])}</th>`;
    row.forEach((v, j) => {
      const f = rowSum[i] ? v / rowSum[i] : 0;
      const bg = i === j ? `rgba(46,125,50,${0.12 + f * 0.75})` : v ? `rgba(179,38,30,${0.1 + f * 0.7})` : 'transparent';
      h += `<td style="background:${bg}" title="${v} of ${rowSum[i]} (${(f * 100).toFixed(0)}%)">${v || ''}</td>`;
    });
    h += `<td class="muted">${rowSum[i]}</td></tr>`;
  });
  return h + '</tbody></table></div>';
}

/** A colour-blind-friendly categorical palette (Okabe-Ito, then extras). */
export const PALETTE = ['#0072b2', '#e69f00', '#009e73', '#cc79a7', '#56b4e9', '#d55e00', '#f0e442', '#555555',
  '#7570b3', '#66a61e', '#a6761d', '#e7298a'];

// Deterministic jitter in [-0.5, 0.5] so a chart doesn't move between redraws.
const jitter = (i) => { const x = Math.sin(i * 12.9898 + 78.233) * 43758.5453; return x - Math.floor(x) - 0.5; };

/**
 * Distribution of one value per item, side by side for each group (e.g. sporophytes per image, per folder).
 * groups: [{name, color, values: [number], stats: summarize(values)}] (stats from web/core/stats.js)
 * style: 'box' (box = quartiles, line = median, ◆ = mean, whisker = bounds), 'bar' (mean bar + bounds), 'points'
 * bounds: [lo, hi] per group, from stats.bounds(s, kind); boundsLabel names them in the legend.
 */
export function groupStatsChart({ groups, style = 'box', showPoints = true, width = 640, height = 300, yLabel = '',
  yMin, boundsOf, boundsLabel = 'mean ± 1 SD', title = '' }) {
  const gs = groups.filter((g) => g.stats && g.stats.n);
  if (!gs.length) return '<p class="muted small">No data.</p>';
  const m = { l: 52, r: 12, t: title ? 34 : 26, b: 46 };
  const W = width - m.l - m.r, H = height - m.t - m.b;
  const bnds = gs.map((g) => (boundsOf ? boundsOf(g.stats) : [g.stats.mean - g.stats.sd, g.stats.mean + g.stats.sd]));
  const all = gs.flatMap((g, i) => [...(showPoints || style === 'points' ? g.values : []), g.stats.min, g.stats.max, ...bnds[i]])
    .filter((v) => Number.isFinite(v));
  let y0 = yMin ?? Math.min(0, ...all), y1 = Math.max(...all);
  if (y0 === y1) y1 = y0 + 1;
  y1 += (y1 - y0) * 0.06;
  const Y = (v) => m.t + H - ((v - y0) / (y1 - y0)) * H;
  const band = W / gs.length, bw = Math.min(70, band * 0.5);
  let svg = `<svg class="chart" viewBox="0 0 ${width} ${height}" width="100%" preserveAspectRatio="xMidYMid meet" role="img">`;
  if (title) svg += `<text x="${m.l}" y="14" class="legend" font-weight="600">${esc(title)}</text>`;
  for (const v of niceTicks(y0, y1, 5)) if (v >= y0 && v <= y1) svg += `<line x1="${m.l}" x2="${m.l + W}" y1="${Y(v)}" y2="${Y(v)}" class="grid"/><text x="${m.l - 5}" y="${Y(v) + 4}" text-anchor="end" class="tick">${fmt(v)}</text>`;
  svg += `<line x1="${m.l}" x2="${m.l}" y1="${m.t}" y2="${m.t + H}" class="axis"/><line x1="${m.l}" x2="${m.l + W}" y1="${m.t + H}" y2="${m.t + H}" class="axis"/>`;
  gs.forEach((g, gi) => {
    const s = g.stats, cx = m.l + band * gi + band / 2, col = g.color || PALETTE[gi % PALETTE.length];
    const [lo, hi] = bnds[gi];
    const tip = `${g.name}: n=${s.n}, mean ${fmt(s.mean)}, median ${fmt(s.median)}, SD ${fmt(s.sd)}, variance ${fmt(s.variance)}, range ${fmt(s.min)}–${fmt(s.max)}`;
    svg += `<g><title>${esc(tip)}</title>`;
    if (style === 'bar') {
      svg += `<rect x="${cx - bw / 2}" y="${Y(Math.max(s.mean, y0))}" width="${bw}" height="${Math.max(0, Y(y0) - Y(s.mean))}" fill="${col}" fill-opacity=".35" stroke="${col}"/>`;
    } else if (style === 'box') {
      svg += `<rect x="${cx - bw / 2}" y="${Y(s.q3)}" width="${bw}" height="${Math.max(1, Y(s.q1) - Y(s.q3))}" fill="${col}" fill-opacity=".18" stroke="${col}"/>`;
      svg += `<line x1="${cx - bw / 2}" x2="${cx + bw / 2}" y1="${Y(s.median)}" y2="${Y(s.median)}" stroke="${col}" stroke-width="2.5"/>`;
    }
    if (showPoints || style === 'points') {
      g.values.forEach((v, i) => {
        if (!Number.isFinite(v)) return;
        svg += `<circle cx="${(cx + jitter(i + gi * 1000) * bw * 0.9).toFixed(1)}" cy="${Y(v).toFixed(1)}" r="2.6" fill="${col}" fill-opacity=".55"/>`;
      });
    }
    if (Number.isFinite(lo) && Number.isFinite(hi)) {
      const wx = cx + (style === 'points' ? 0 : bw / 2 + 9);
      svg += `<line x1="${wx}" x2="${wx}" y1="${Y(hi)}" y2="${Y(lo)}" stroke="#333" stroke-width="1.4"/>`
        + `<line x1="${wx - 5}" x2="${wx + 5}" y1="${Y(hi)}" y2="${Y(hi)}" stroke="#333" stroke-width="1.4"/>`
        + `<line x1="${wx - 5}" x2="${wx + 5}" y1="${Y(lo)}" y2="${Y(lo)}" stroke="#333" stroke-width="1.4"/>`;
      svg += `<path d="M${wx},${Y(s.mean) - 5} l5,5 l-5,5 l-5,-5 z" fill="#fff" stroke="#333" stroke-width="1.4"/>`;
    } else {
      svg += `<path d="M${cx},${Y(s.mean) - 5} l5,5 l-5,5 l-5,-5 z" fill="#fff" stroke="#333" stroke-width="1.4"/>`;
    }
    svg += '</g>';
    const name = g.name.length > 22 ? `${g.name.slice(0, 21)}…` : g.name;
    svg += `<text x="${cx}" y="${m.t + H + 15}" text-anchor="middle" class="tick" style="font-size:10.5px;fill:#333">${esc(name)}</text>`;
    svg += `<text x="${cx}" y="${m.t + H + 28}" text-anchor="middle" class="tick">n=${s.n} · x̄ ${fmt(s.mean)} · med ${fmt(s.median)}</text>`;
  });
  const lg = style === 'box' ? 'box: quartiles, bar: median, ◆: mean, whisker: ' : style === 'bar' ? 'bar and ◆: mean, whisker: ' : '◆: mean, whisker: ';
  svg += `<text x="${m.l + W}" y="${title ? 28 : 14}" text-anchor="end" class="legend">${esc(lg + boundsLabel)}</text>`;
  if (yLabel) svg += `<text transform="translate(12 ${m.t + H / 2}) rotate(-90)" text-anchor="middle" class="label">${esc(yLabel)}</text>`;
  return svg + '</svg>';
}

export { esc, fmt, niceTicks };
