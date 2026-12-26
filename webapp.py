from __future__ import annotations

import math
import hashlib
import sys
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from time import monotonic
from functools import wraps
from typing import NamedTuple

import numpy as np
from flask import Flask, jsonify, request


ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from fit_engine import FitEngine  # noqa: E402
from fit_diagnostics import diagnose, diameter, percentiles, select_model  # noqa: E402


APP_VERSION = "1.3.0"
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_REQUEST_BYTES = 14 * 1024 * 1024
MAX_POINTS = 20_000
MAX_BATCH_POINTS = 60_000
MAX_FILES = 6
ALLOWED_MODELS = {"pseudo_voigt", "skew_normal", "gaussian"}
ALLOWED_AXES = {"linear", "log10", "ln"}

app = Flask(__name__, static_folder="web", static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES

_FIT_CACHE: OrderedDict[str, dict] = OrderedDict()
_FIT_CACHE_LOCK = Lock()
_FIT_CACHE_SIZE = 18
_FIT_SLOT = Lock()


def bounded_fit(view):
    @wraps(view)
    def wrapped():
        if not _FIT_SLOT.acquire(blocking=False):
            return jsonify(error="当前拟合资源正在使用，请稍后重试。"), 503, {"Retry-After": "5"}
        try:
            return view()
        finally:
            _FIT_SLOT.release()
    return wrapped


class ApiError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def parse_two_column_text(text: str) -> tuple[np.ndarray, np.ndarray]:
    rows: list[tuple[float, float]] = []
    for line_number, line in enumerate(text.removeprefix("\ufeff").splitlines(), 1):
        clean = line.strip()
        if not clean or clean.startswith("#"):
            continue
        fields = clean.replace(";", ",").replace("\t", ",")
        parts = fields.split(",", 2) if "," in fields else fields.split(maxsplit=2)
        try:
            x_value = float(parts[0])
        except ValueError:
            if not parts[0].strip():
                raise ApiError(f"第 {line_number} 行缺少横坐标。", 422)
            continue
        try:
            y_value = float(parts[1])
        except (IndexError, ValueError) as exc:
            raise ApiError(f"第 {line_number} 行的第二列无效，请检查空列或分隔符。", 422) from exc
        if not (math.isfinite(x_value) and math.isfinite(y_value)):
            raise ApiError(f"第 {line_number} 行含非有限数值。", 422)
        if len(rows) >= MAX_POINTS:
            raise ApiError(f"数据点不能超过 {MAX_POINTS:,} 个。", 422)
        rows.append((x_value, y_value))
    if len(rows) < 4:
        raise ValueError("文件中有效的两列数值数据少于 4 行。")
    data = np.asarray(rows, dtype=float)
    # np.unique sorts x and retains the first original observation, as in the preview.
    unique_x, unique_indices = np.unique(data[:, 0], return_index=True)
    if unique_x.size < 4:
        raise ApiError("第一列至少需要 4 个不同的数值。", 422)
    return unique_x, data[unique_indices, 1]


def transform_x(x: np.ndarray, y: np.ndarray, axis_mode: str) -> tuple[np.ndarray, np.ndarray]:
    if axis_mode == "linear":
        return x, y
    mask = x > 0
    if np.count_nonzero(mask) < 4:
        raise ApiError("Log10/Ln 模式至少需要 4 个大于 0 的横坐标。", 422)
    x, y = x[mask], y[mask]
    return (np.log10(x), y) if axis_mode == "log10" else (np.log(x), y)


def finite_or_none(value: float) -> float | None:
    number = float(value)
    return number if math.isfinite(number) else None


def compact_curve(x: np.ndarray, y: np.ndarray, maximum: int = 1600) -> dict[str, list[float]]:
    if len(x) > maximum:
        indices = np.linspace(0, len(x) - 1, maximum).round().astype(int)
        x, y = x[indices], y[indices]
    return {"x": x.astype(float).tolist(), "y": y.astype(float).tolist()}


class Options(NamedTuple):
    model: str
    axis: str
    count: int
    fixed: bool
    criterion: str
    max_peaks: int
    min_share: float
    bootstrap: int
    basis: str


def parse_options(payload: dict) -> Options:
    model = str(payload.get("model", "pseudo_voigt"))
    axis_mode = str(payload.get("axis_mode", "linear"))
    count = payload.get("peak_count", 4)
    if isinstance(count, bool) or (isinstance(count, float) and not count.is_integer()):
        raise ApiError("峰数量必须是整数。")
    try:
        peak_count = int(count)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ApiError("峰数量必须是整数。") from exc
    use_fixed_four = payload.get("use_fixed_four", False)
    if not isinstance(use_fixed_four, bool):
        raise ApiError("固定四峰选项必须为布尔值。")
    if model not in ALLOWED_MODELS:
        raise ApiError("未知拟合模型。")
    if axis_mode not in ALLOWED_AXES:
        raise ApiError("未知横坐标模式。")
    if not 1 <= peak_count <= 12:
        raise ApiError("峰数量必须在 1–12 之间。")
    criterion = payload.get("criterion", "manual")
    maximum = payload.get("max_peaks", 5)
    threshold = payload.get("min_share", .5)
    bootstrap = payload.get("bootstrap", 0)
    basis = payload.get("basis", "none")
    if criterion not in ("manual", "aicc", "bic") or (criterion != "manual" and use_fixed_four):
        raise ApiError("请在手动拟合和自动选模之间选择一种模式。")
    if type(maximum) is not int or not 1 <= maximum <= 5:
        raise ApiError("自动选模上限为 1–5 峰。")
    if type(threshold) not in (int, float) or not .05 <= threshold <= 10:
        raise ApiError("弱峰面积阈值须为 0.05%–10%。")
    if type(bootstrap) is not int or bootstrap not in (0, 100, 200) or (bootstrap and criterion == "manual"):
        raise ApiError("自动选模支持关闭或 100、200 次重采样。")
    if basis not in ("none", "mass", "density", "log_density"):
        raise ApiError("请确认纵列的分布口径。")
    return Options(model, axis_mode, 4 if use_fixed_four else peak_count, use_fixed_four,
                   criterion, maximum, threshold, bootstrap, basis)


def parse_item(payload: dict) -> tuple[str, str, np.ndarray, np.ndarray]:
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ApiError("请上传包含两列数值的文本文件。")
    if len(text.encode("utf-8")) > MAX_UPLOAD_BYTES:
        raise ApiError("单个文件不能超过 2 MB。", 413)
    raw_x, raw_y = parse_two_column_text(text)
    return str(payload.get("filename") or "未命名数据"), text, raw_x, raw_y


def fit_item(
    payload: dict,
    options: Options,
    parsed: tuple[str, str, np.ndarray, np.ndarray] | None = None,
    deadline: float | None = None,
) -> dict:
    model, axis_mode, peak_count, use_fixed_four = options[:4]
    filename, text, raw_x, raw_y = parsed or parse_item(payload)
    source_axis = payload.get("source_axis", "linear")
    if not isinstance(source_axis, str) or source_axis not in ALLOWED_AXES:
        raise ApiError("首列编码无效。")
    cache_key = hashlib.sha256(f"{options}|{source_axis}|{text}".encode("utf-8")).hexdigest()
    with _FIT_CACHE_LOCK:
        cached = _FIT_CACHE.get(cache_key)
        if cached is not None:
            _FIT_CACHE.move_to_end(cache_key)
            return {
                **cached,
                "filename": filename,
                "client_id": str(payload.get("client_id") or ""),
                "cache_hit": True,
            }

    raw_d = diameter(raw_x, source_axis)
    if (not np.isfinite(raw_d).all() or np.max(abs(raw_d)) > 1e100 or np.max(abs(raw_y)) > 1e100
            or (source_axis != "linear" and (np.min(raw_d) <= 0 or np.min(np.diff(raw_d)) <= 0))):
        raise ApiError("首列还原或分布量级异常，请检查编码和单位。", 422)
    if axis_mode != "linear" and np.min(raw_d) <= 0:
        raise ApiError("对数拟合要求所有粒径均大于零。若首列已取对数，请先选择首列编码。", 422)
    x, y = transform_x(raw_d, raw_y, axis_mode)
    if np.ptp(y) == 0 or np.ptp(x) <= 1e-9:
        raise ApiError("数据无变化或横坐标跨度不足，请检查输入。", 422)
    automatic = options.criterion != "manual"
    deadline = min(deadline or math.inf, monotonic() + 35.)
    if automatic:
        model, result, selection = select_model(x, y, options.criterion, options.max_peaks,
                                                options.min_share, options.bootstrap, deadline)
    else:
        result = FitEngine.fit(x, y, model, peak_count, use_fixed_four, axis_mode, deadline=deadline)
        selection = None
    residual, diagnostic = diagnose(x, y, result, model, automatic)
    peaks = [
        {
            "index": int(float(row["index"])),
            "center": finite_or_none(row["center"]),
            "diameter": finite_or_none(diameter(row["center"], axis_mode)),
            "fwhm": row["fwhm"],
            "ci": row.get("ci"),
            "height": finite_or_none(row["height"]),
            "width": finite_or_none(row["width"]),
            "area": finite_or_none(row["area"]),
            "area_ratio": finite_or_none(row["area_ratio"]),
            "extra": finite_or_none(row["extra"]),
            "meaning": str(row["meaning"]),
        }
        for row in result.peak_table
    ]
    core = {
        "source_axis": source_axis,
        "model_key": model,
        "selection": selection,
        "diagnostic": diagnostic,
        "residual": compact_curve(x, residual, MAX_POINTS),
        "distribution": percentiles(raw_d, raw_y, options.basis),
        "axis_mode": axis_mode,
        "model": result.model_name,
        "point_count": int(len(x)),
        "r_squared": finite_or_none(result.r_squared),
        "rmse": finite_or_none(result.rmse),
        "raw": compact_curve(x, y),
        "fit": compact_curve(result.x_fit, result.y_fit),
        "baseline": result.baseline,
        "components": [compact_curve(result.x_fit, component) for component in result.components],
        "peaks": peaks,
    }
    if not (selection and selection.get("bootstrap", {}).get("completed", 0) < options.bootstrap):
        store_fit(cache_key, core)
    return {
        **core,
        "filename": filename,
        "client_id": str(payload.get("client_id") or ""),
        "cache_hit": False,
    }


def store_fit(cache_key, core):
    with _FIT_CACHE_LOCK:
        _FIT_CACHE[cache_key] = core
        _FIT_CACHE.move_to_end(cache_key)
        while len(_FIT_CACHE) > _FIT_CACHE_SIZE:
            _FIT_CACHE.popitem(last=False)


def error_response(exc: Exception):
    if isinstance(exc, TimeoutError):
        return jsonify(error=str(exc)), 503
    if isinstance(exc, ApiError):
        return jsonify(error=str(exc)), exc.status
    if isinstance(exc, ValueError) and type(exc) is ValueError and str(exc).startswith(("数据", "有效", "所选", "无法", "至少", "文件")):
        return jsonify(error=str(exc)), 422
    app.logger.exception("GrainPeak fitting failed")
    return jsonify(error="拟合未收敛，请调整峰数量、坐标模式或数据范围后重试。"), 422


@app.get("/")
def index():
    return app.send_static_file("index.html")


@app.get("/health")
@app.get("/api/health")
def health():
    response = jsonify(status="ok", service="grainpeak", version=APP_VERSION)
    response.headers["Access-Control-Allow-Origin"] = "https://zuestian.github.io"
    return response


@app.get("/api/samples")
def samples():
    sample_paths = sorted((ROOT / "data" / "examples").glob("*.txt"))
    return jsonify(
        files=[
            {"filename": path.name, "text": path.read_text(encoding="utf-8-sig"),
             "source_axis": "log10" if path.name == "粒度分析1.txt" else "linear"}
            for path in sample_paths[:MAX_FILES]
        ]
    )


@app.post("/api/fit")
@bounded_fit
def fit():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="请求必须是 JSON。"), 400
    try:
        return jsonify(fit_item(payload, parse_options(payload)))
    except Exception as exc:
        return error_response(exc)


@app.post("/api/batch-fit")
@bounded_fit
def batch_fit():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="请求必须是 JSON。"), 400
    files = payload.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        return jsonify(error=f"批量拟合需要 1–{MAX_FILES} 个文件。"), 400
    if not all(isinstance(item, dict) for item in files):
        return jsonify(error="文件列表格式不正确。"), 400
    try:
        options = parse_options(payload)
    except Exception as exc:
        return error_response(exc)

    prepared: list[tuple[dict, tuple[str, str, np.ndarray, np.ndarray]]] = []
    errors: list[dict[str, str]] = []
    total_points = 0
    for item in files:
        try:
            parsed = parse_item(item)
            if total_points + len(parsed[2]) > MAX_BATCH_POINTS:
                raise ApiError(f"批量数据总点数不能超过 {MAX_BATCH_POINTS:,}。")
            total_points += len(parsed[2])
            prepared.append((item, parsed))
        except Exception as exc:
            errors.append(
                {
                    "client_id": str(item.get("client_id") or ""),
                    "filename": str(item.get("filename") or "未命名数据"),
                    "error": error_response(exc)[0].get_json()["error"],
                }
            )

    results = []
    deadline = monotonic() + 85.
    for item, parsed in prepared:
        try:
            results.append(fit_item(item, options, parsed, deadline))
        except Exception as exc:
            errors.append(
                {
                    "client_id": str(item.get("client_id") or ""),
                    "filename": str(item.get("filename") or "未命名数据"),
                    "error": error_response(exc)[0].get_json()["error"],
                }
            )
    return jsonify(
        requested=len(files),
        succeeded=len(results),
        total_points=total_points,
        results=results,
        errors=errors,
    )


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error="请求总大小不能超过 14 MB；单个文件不能超过 2 MB。"), 413


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8770)
