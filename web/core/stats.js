// Summary statistics shared by the apps (dependency-free).

// Two-sided 95% Student t critical values for 1..30 degrees of freedom (then ~normal).
const T95 = [12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228, 2.201, 2.179, 2.160, 2.145, 2.131,
  2.120, 2.110, 2.101, 2.093, 2.086, 2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042];

export function tCrit95(df) {
  if (!(df >= 1)) return NaN;
  if (df <= 30) return T95[Math.round(df) - 1];
  if (df <= 60) return 2.042 - (df - 30) * (2.042 - 2.000) / 30;
  if (df <= 120) return 2.000 - (df - 60) * (2.000 - 1.980) / 60;
  return 1.96;
}

/** Quantile (type 7, as in R / numpy default) of a sorted array. */
export function quantile(sorted, q) {
  if (!sorted.length) return NaN;
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos), hi = Math.ceil(pos);
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
}

/**
 * n, mean, median, variance (sample, n-1), sd, se, 95% CI of the mean (t), min, max, q1, q3.
 * Non-numbers are ignored.
 */
export function summarize(values) {
  const v = values.filter((x) => typeof x === 'number' && Number.isFinite(x)).sort((a, b) => a - b);
  const n = v.length;
  if (!n) return { n: 0 };
  const mean = v.reduce((a, b) => a + b, 0) / n;
  const variance = n > 1 ? v.reduce((a, b) => a + (b - mean) ** 2, 0) / (n - 1) : 0;
  const sd = Math.sqrt(variance);
  const se = n > 1 ? sd / Math.sqrt(n) : 0;
  const half = n > 1 ? tCrit95(n - 1) * se : 0;
  return {
    n, mean, median: quantile(v, 0.5), variance, sd, se,
    ci95: [mean - half, mean + half], min: v[0], max: v[n - 1], q1: quantile(v, 0.25), q3: quantile(v, 0.75), sum: mean * n,
  };
}

/** The lower and upper bound to draw around the mean for a summary. */
export function bounds(s, kind = 'sd') {
  if (!s || !s.n) return [NaN, NaN];
  switch (kind) {
    case 'ci95': return s.ci95;
    case 'se': return [s.mean - s.se, s.mean + s.se];
    case 'iqr': return [s.q1, s.q3];
    case 'minmax': return [s.min, s.max];
    case '2sd': return [s.mean - 2 * s.sd, s.mean + 2 * s.sd];
    default: return [s.mean - s.sd, s.mean + s.sd];
  }
}

export const BOUND_NAMES = {
  sd: 'mean ± 1 SD', '2sd': 'mean ± 2 SD', se: 'mean ± 1 SE', ci95: '95% CI of the mean', iqr: 'interquartile range', minmax: 'min to max',
};

/** Welch's t-test for two samples: {t, df, p} (two-sided). */
export function welch(a, b) {
  const A = summarize(a), B = summarize(b);
  if (A.n < 2 || B.n < 2) return null;
  const va = A.variance / A.n, vb = B.variance / B.n;
  if (va + vb === 0) return { t: 0, df: A.n + B.n - 2, p: A.mean === B.mean ? 1 : 0 };
  const t = (A.mean - B.mean) / Math.sqrt(va + vb);
  const df = (va + vb) ** 2 / (va ** 2 / (A.n - 1) + vb ** 2 / (B.n - 1));
  return { t, df, p: 2 * (1 - studentCdf(Math.abs(t), df)) };
}

// Student t CDF via the regularized incomplete beta function.
function studentCdf(t, df) {
  const x = df / (df + t * t);
  return 1 - 0.5 * ibeta(x, df / 2, 0.5);
}

function ibeta(x, a, b) {
  if (x <= 0) return 0;
  if (x >= 1) return 1;
  const lbeta = lgamma(a + b) - lgamma(a) - lgamma(b);
  const front = Math.exp(Math.log(x) * a + Math.log(1 - x) * b + lbeta);
  if (x < (a + 1) / (a + b + 2)) return (front * betacf(x, a, b)) / a;
  return 1 - (front * betacf(1 - x, b, a)) / b;
}

function betacf(x, a, b) {
  let c = 1, d = 1 - ((a + b) * x) / (a + 1);
  d = Math.abs(d) < 1e-30 ? 1e-30 : d;
  d = 1 / d;
  let h = d;
  for (let m = 1; m <= 200; m++) {
    const m2 = 2 * m;
    let aa = (m * (b - m) * x) / ((a + m2 - 1) * (a + m2));
    d = 1 + aa * d; d = Math.abs(d) < 1e-30 ? 1e-30 : d;
    c = 1 + aa / c; c = Math.abs(c) < 1e-30 ? 1e-30 : c;
    d = 1 / d; h *= d * c;
    aa = (-(a + m) * (a + b + m) * x) / ((a + m2) * (a + m2 + 1));
    d = 1 + aa * d; d = Math.abs(d) < 1e-30 ? 1e-30 : d;
    c = 1 + aa / c; c = Math.abs(c) < 1e-30 ? 1e-30 : c;
    d = 1 / d;
    const del = d * c;
    h *= del;
    if (Math.abs(del - 1) < 3e-12) break;
  }
  return h;
}

function lgamma(z) {
  const g = 7;
  const c = [0.99999999999980993, 676.5203681218851, -1259.1392167224028, 771.32342877765313, -176.61502916214059,
    12.507343278686905, -0.13857109526572012, 9.9843695780195716e-6, 1.5056327351493116e-7];
  if (z < 0.5) return Math.log(Math.PI / Math.abs(Math.sin(Math.PI * z))) - lgamma(1 - z);
  z -= 1;
  let x = c[0];
  for (let i = 1; i < g + 2; i++) x += c[i] / (z + i);
  const t = z + g + 0.5;
  return 0.5 * Math.log(2 * Math.PI) + (z + 0.5) * Math.log(t) - t + Math.log(x);
}
