"""Bounded model selection and conditional inference for the GrainPeak web app."""
from __future__ import annotations

import math
from time import monotonic

import numpy as np
from scipy.optimize import least_squares, minimize_scalar
from scipy.signal import find_peaks
from scipy.special import erf

from fit_engine import FitEngine
from models import FitResult
from peaks import gaussian_mixture, pseudo_voigt_mixture, skew_normal_mixture, skew_normal_peak

FAMILIES = {
    "gaussian": ("标准高斯混合", 3, gaussian_mixture, FitEngine.gaussian_components),
    "pseudo_voigt": ("伪沃伊特函数", 4, pseudo_voigt_mixture, FitEngine.pseudo_voigt_components),
    "skew_normal": ("偏斜高斯混合", 4, skew_normal_mixture, FitEngine.skew_components),
}
MAX_AUTO_POINTS = 2000
MAX_AUTO_PEAKS = 5


def diameter(x, axis):
    with np.errstate(over="ignore", under="ignore"):
        if axis == "log10":
            return np.power(10., x)
        if axis == "ln":
            return np.exp(x)
    return x


def percentiles(d, y, basis):
    """No inference from intensity alone. Integrate the declared density in its own measure."""
    if basis == "none":
        return {"basis": basis, "reason": "请先声明纵列的分布口径。"}
    if np.any(d <= 0) or np.any(y < 0) or not np.any(y > 0):
        return {"basis": basis, "reason": "分位径要求正粒径、非负分布且总量大于零。"}
    y = y / y.max()
    if basis == "mass":
        cdf = y.cumsum()
        quantiles = d[np.searchsorted(cdf, cdf[-1] * np.array([.1, .5, .9]))]
    else:
        u = np.log10(d) if basis == "log_density" else d
        widths = np.diff(u)
        areas = widths * (y[1:] + y[:-1]) / 2
        cdf = np.r_[0., areas.cumsum()]
        if not np.isfinite(cdf[-1]) or cdf[-1] <= 0:
            return {"basis": basis, "reason": "积分范围或数值超出有效精度。"}
        quantiles = []
        for q in (.1, .5, .9):
            target = q * cdf[-1]
            i = max(0, int(np.searchsorted(cdf, target)) - 1)
            # Solve the local trapezoid integral with linear interpolation of the density.
            area = (target - cdf[i]) / widths[i]
            end_y = math.sqrt(max(0., y[i]**2 + 2 * area * (y[i+1] - y[i])))
            fraction = 2 * area / (y[i] + end_y) if area else 0.
            z = u[i] + widths[i] * np.clip(fraction, 0., 1.)
            quantiles.append(10**z if basis == "log_density" else z)
    d10, d50, d90 = map(float, quantiles)
    span = (d90 - d10) / d50
    if not math.isfinite(span):
        return {"basis": basis, "reason": "粒径跨度超出有效范围。"}
    return {"basis": basis, "d10": d10, "d50": d50, "d90": d90, "span": span}


def scores(rss, n, k):
    """Gaussian errors; k counts all curve parameters, intercept and estimated variance."""
    deviance = n * math.log(max(rss/n, np.finfo(float).tiny))
    return {
        "aicc": deviance + 2*k + 2*k*(k+1)/(n-k-1) if n > k + 1 else None,
        "bic": deviance + k*math.log(n),
        "k": k,
    }


def _profile(t, p, model):
    """Value and analytic Jacobian in normalized coordinates, including a fitted intercept."""
    size = FAMILIES[model][1]
    y = np.full(t.size, p[-1])
    jac = np.empty((len(t), len(p)))
    jac[:, -1] = 1.
    for i in range(0, len(p)-1, size):
        amp, loc, width = p[i:i+3]
        z = (t - loc) / width
        if model == "pseudo_voigt":
            eta = p[i+3]
            g = np.exp(-4*math.log(2)*z*z)
            l = 1/(1+4*z*z)
            shape = (1-eta)*g + eta*l
            minus_derivative = 8*z*((1-eta)*math.log(2)*g + eta*l*l)
            jac[:, i+3] = amp*(l-g)
        else:
            shape = np.exp(-.5*z*z)
            minus_derivative = z*shape
            if model == "skew_normal":
                alpha = p[i+3]
                extra = shape * math.sqrt(2/math.pi) * np.exp(-.5*(alpha*z)**2)
                shape = shape * (1 + erf(alpha*z/math.sqrt(2)))
                minus_derivative = z*shape - alpha*extra
                jac[:, i+3] = amp*z*extra
        y += amp*shape
        jac[:, i] = shape
        jac[:, i+1] = amp*minus_derivative/width
        jac[:, i+2] = z*jac[:, i+1]
    return y, jac


def _solve(t, signal, model, initial, bounds, deadline, evaluations):
    last, pred, jac = None, None, None

    def evaluate(p):
        nonlocal last, pred, jac
        if monotonic() > deadline:
            raise TimeoutError("拟合超过计算时限，请减少峰数、点数或重采样次数。")
        if last is None or not np.array_equal(last, p):
            last = p.copy()
            pred, jac = _profile(t, p, model)
        return pred, jac

    sol = least_squares(lambda p: evaluate(p)[0] - signal, initial,
                        jac=lambda p: evaluate(p)[1], bounds=bounds,
                        max_nfev=evaluations, ftol=1e-7, gtol=1e-8)
    if not sol.success or not np.isfinite(sol.x).all():
        return None
    return sol.x, float(2*sol.cost)


def _seeds(t, y, count, model):
    base = y.min()
    contrast = y-base
    strength = contrast.max()
    peaks, props = find_peaks(contrast, prominence=strength*.01)
    best = list(t[peaks[np.argsort(-props["prominences"])[:count]]])
    while len(best) < count:
        if not best:
            best.append(t[np.argmax(y)])
        else:
            distances = np.min(np.abs(t[:, None]-best), axis=1)
            best.append(t[np.argmax(distances*(contrast + .05*strength))])
    best = np.sort(best)
    # Weighted marginal quantiles are deliberately independent of the detected maxima.
    mass = np.cumsum(contrast*np.gradient(t))
    quantiles = np.interp((np.arange(count)+.5)/count*mass[-1], mass, t)
    gap = np.minimum(np.diff(np.r_[-1., best]), np.diff(np.r_[best, 2.]))
    w = np.clip(gap*.32, .008, .10)
    factor = 2.35 if model == "pseudo_voigt" else 1.
    extra = {"gaussian": [], "pseudo_voigt": [(.25, 0., 1.)], "skew_normal": [(.8, -20., 20.)]}[model]
    box = [(0., 5.), (0., 1.), (1e-5, 1.)] + [v[1:] for v in extra]
    bounds = np.array(box*count + [(-2., 1.)]).T
    for j, (centers, widths) in enumerate(((best, w), (quantiles, w*1.4), (best+w*.45, w*.65))):
        params = []
        for center, width in zip(centers, widths):
            center = float(np.clip(center, .00001, .99999))
            params.extend([max(np.interp(center, t, contrast), strength/count), center, width*factor])
            if extra:
                params.append(-1.1 if model == "skew_normal" and j else extra[0][0])
        yield np.array(params + [base]), bounds


def _build(x, y, model, p, scale):
    name, size, mixture, builder = FAMILIES[model]
    span = float(np.ptp(x))
    params = p[:-1].copy().reshape(-1, size)
    params[:, 0] *= scale
    params[:, 1] = params[:, 1]*span + x.min()
    params[:, 2] *= span
    params = params[np.argsort(params[:, 1])].ravel()
    baseline = float(p[-1] * scale)
    line = np.linspace(x.min(), x.max(), 1000)
    parts = builder(line, params)
    pred = mixture(x, *params) + baseline
    rss = float(np.sum((pred-y)**2))
    table = FitEngine.build_peak_table(line, parts, params, size)
    return FitResult(name, line, np.sum(parts, axis=0)+baseline, parts, params, table,
                     1-rss/float(np.sum((y-y.mean())**2)), math.sqrt(rss/len(y)), baseline)


def _describe(result, model, x):
    """Refine the modal coordinate, especially for skew profiles and narrow confidence intervals."""
    size = FAMILIES[model][1]
    for i, row in enumerate(result.peak_table):
        group = result.params[i*size:(i+1)*size]
        height, center, width = group[:3]
        if model == "skew_normal":
            alpha = group[-1]
            mode = minimize_scalar(lambda z: -skew_normal_peak(z, 1., 0., 1., alpha),
                                   bounds=(-1., 1.), method="bounded")
            center += width * mode.x
            height *= -mode.fun
        row.update(center=float(center), height=float(height))
        component = result.components[i]
        indices = np.flatnonzero(component >= height/2)
        fwhm = None
        if len(indices) and indices[0] > 0 and indices[-1] < len(component)-1:
            a, b = indices[0], indices[-1]
            left = np.interp(height/2, component[a-1:a+1], result.x_fit[a-1:a+1])
            right = np.interp(height/2, component[b:b+2][::-1], result.x_fit[b:b+2][::-1])
            fwhm = float(right-left)
            row["sample_count"] = int(np.count_nonzero((x >= left) & (x <= right)))
        row["fwhm"] = fwhm
        row["meaning"] = ""


def _unstable(result, threshold):
    reasons = []
    rows = sorted(result.peak_table, key=lambda p: p["center"])
    if min(p["area_ratio"] for p in rows) < threshold:
        reasons.append("弱峰面积低于阈值")
    if any(p["fwhm"] is None or p["sample_count"] < 3 for p in rows):
        reasons.append("半高区触边或采样不足")
    elif any(b["center"] - a["center"] < .25*min(a["fwhm"], b["fwhm"]) for a,b in zip(rows,rows[1:])):
        reasons.append("分峰高度重叠")
    return reasons


def _similar(first, other):
    def ordered(fit):
        return sorted(fit.peak_table, key=lambda row: row["center"])
    return all(a["fwhm"] and abs(a["center"]-b["center"]) <= .35*a["fwhm"]
               and abs(a["area_ratio"]-b["area_ratio"]) <= 5
               for a,b in zip(ordered(first), ordered(other)))


def select_model(x, y, criterion, max_peaks, min_share, bootstrap, deadline):
    if not 12 <= len(x) <= MAX_AUTO_POINTS:
        raise ValueError("数据点数须在 12–2,000 之间才能自动选模。")
    scale = float(np.max(abs(y)))
    if not np.isfinite(scale) or np.ptp(y) <= max(1e-14*scale, 1e-130) or scale > 1e100:
        raise ValueError("数据无有效起伏或量级超出范围，请检查纵列。")
    span = float(np.ptp(x))
    if not 1e-4 <= span <= 1e100:
        raise ValueError("数据横轴跨度超出范围，请更换粒径单位。")
    t, signal = (x-x.min())/span, y/scale
    null = scores(float(np.sum((y-y.mean())**2)), len(x), 2)
    candidates, accepted = [], []
    for count in range(1, max_peaks+1):
        for model, (name, size, _, _) in FAMILIES.items():
            k = count*size + 2
            entry = {"model": name, "key": model, "peaks": count, "k": k,
                     "stable_starts": 0, "attempts": 0, "reasons": []}
            candidates.append(entry)
            if len(x) <= k+1:
                entry["reasons"].append("样本数不足")
                continue
            fits = []
            for initial, bounds in _seeds(t, signal, count, model):
                entry["attempts"] += 1
                solved = _solve(t, signal, model, initial, bounds, deadline, 130)
                if solved is None:
                    continue
                p, rss = solved
                result = _build(x, y, model, p, scale)
                _describe(result, model, x)
                fits.append((rss, p, result))
                fits.sort(key=lambda f: f[0])
                best_rss, best_p, best = fits[0]
                stable = sum(r <= best_rss*1.05+len(x)*1e-14 and _similar(best, fit)
                             for r, _, fit in fits)
                if stable >= 2:
                    break
            if not fits:
                entry["reasons"].append("未收敛")
                continue
            # A relative noise floor avoids ranking round-off differences for exact synthetic fits.
            entry.update(scores(max(best_rss, len(x)*1e-24)*scale**2, len(x), k))
            entry["min_share"] = min(p["area_ratio"] for p in best.peak_table)
            entry["stable_starts"] = int(stable)
            entry["reasons"] = _unstable(best, min_share)
            if entry[criterion] >= null[criterion]:
                entry["reasons"].append("未优于常数基线")
            if min(p["height"] for p in best.peak_table) < 3 * best.rmse:
                entry["reasons"].append("峰高不足残差均方根的 3 倍")
            if stable < 2:
                entry["reasons"].append("多初值不稳定")
            if not entry["reasons"]:
                accepted.append((entry, best, best_p, bounds))
    if not accepted:
        raise ValueError("无法确认优于常数基线且稳定、可分辨的峰组。请检查信噪比、横轴和采样密度。")
    accepted.sort(key=lambda f: f[0][criterion])
    chosen, result, params, bounds = accepted[0]
    chosen["selected"] = True
    reasons = []
    if len(accepted) > 1 and accepted[1][0][criterion] - chosen[criterion] < 2:
        reasons.append("前两组可用候选的判据差小于 2，模型选择存在歧义。")
    if any(c.get(criterion, math.inf) < chosen[criterion] and c["reasons"] for c in candidates):
        reasons.append("得分更低的候选未通过弱峰、分辨率或稳定性检查。")
    if chosen["peaks"] == max_peaks:
        reasons.append("所选峰数达到搜索上限，请检查残差和拟合范围。")
    if chosen[criterion] >= null[criterion] - 2:
        reasons.append("与常数基线的判据差小于 2，峰的证据较弱。")
    summary = {"criterion": criterion, "min_share": min_share, "candidates": candidates,
               "selected": chosen, "constant": null, "warnings": reasons}
    model = chosen["key"]
    if bootstrap:
        summary["bootstrap"] = _bootstrap(x, y, t, params, bounds, model, scale, bootstrap, deadline, result)
        if not summary["bootstrap"]["available"]:
            reasons.append("重采样收敛不足或超时，未报告区间。")
    return model, result, summary


def _bootstrap(x, y, t, params, bounds, model, scale, runs, deadline, result):
    """Circular moving-block residual bootstrap conditional on the selected peak family/count."""
    rng = np.random.default_rng(20261227)
    fitted = _profile(t, params, model)[0]
    residual = y/scale - fitted
    residual -= residual.mean()
    block = max(2, round(len(t)**(1/3)))
    info = {"requested": runs, "block": block, "completed": 0, "converged": 0,
            "available": False}
    samples = []
    order = np.argsort([row["center"] for row in result.peak_table])
    if np.std(residual) <= 1e-12:
        return info
    for _ in range(runs):
        starts = rng.integers(len(t), size=math.ceil(len(t)/block))
        index = ((starts[:, None] + np.arange(block)) % len(t)).ravel()[:len(t)]
        signal = fitted + residual[index]
        try:
            solved = _solve(t, signal, model, params, bounds, deadline, 150)
        except TimeoutError:
            break
        info["completed"] += 1
        if solved is None:
            continue
        boot = _build(x, signal*scale, model, solved[0], scale)
        _describe(boot, model, x)
        samples.append([[p["center"], p["area"], p["area_ratio"], p["width"]]
                        for p in sorted(boot.peak_table, key=lambda row: row["center"])])
    info["converged"] = len(samples)
    if info["completed"] == runs and len(samples) >= runs*.8:
        info["available"] = True
        limits = np.percentile(samples, [2.5, 97.5], axis=0)
        for i, peak_id in enumerate(order):
            result.peak_table[peak_id]["ci"] = {
                key: limits[:, i, j].tolist() for j, key in enumerate(("center","area","area_ratio","width"))
            }
    return info


def diagnose(x, y, result, model, auto):
    mixture = FAMILIES[model][2]
    residual = y - (mixture(x, *result.params) + result.baseline)
    if not auto:
        _describe(result, model, x)
    warnings = []
    rss = float(residual @ residual)
    dw, rho = None, None
    if rss > np.finfo(float).eps**2*float(y@y):
        dw = float(np.sum(np.diff(residual)**2)/rss)
        centered = residual-residual.mean()
        norm = float(centered @ centered)
        if norm > 0:
            rho = float(centered[1:] @ centered[:-1]/norm)
            if abs(rho) > .4:
                warnings.append("相邻残差相关较强，独立误差假设存疑。请核对峰型、背景和分峰数。")
    if len(x) <= 4*(len(result.params)+2):
        warnings.append("相对参数数量，采样点偏少，存在过拟合风险。")
    if np.min(y) >= 0 and result.baseline < -max(result.rmse, .01*float(np.ptp(y))):
        warnings.append("估计基线为负，请核实背景与拟合范围，避免过度解卷积。")
    if not auto:
        warnings.extend(_unstable(result, .5))
    return residual, {"durbin_watson": dw, "lag1": rho,
                      "max_abs": float(np.max(np.abs(residual))), "warnings": warnings}
