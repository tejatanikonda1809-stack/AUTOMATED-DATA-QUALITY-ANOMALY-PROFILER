/* api.js — Backend API client (CSV & Excel only) */
const API_BASE = "";

const _stateCache = new Map();
const _stateInFlight = new Map();
const _analysisCache = new Map();
const _analysisInFlight = new Map();

function _cacheKey(dataset = "single") {
  const ds = dataset === "reference" ? "ref" : (dataset === "current" ? "cur" : (dataset || "single"));
  return `${window._sessionId || "none"}::${ds}`;
}

export function invalidateDatasetCache(dataset = null) {
  if (!dataset) {
    _stateCache.clear();
    _stateInFlight.clear();
    _analysisCache.clear();
    _analysisInFlight.clear();
    return;
  }
  const k = _cacheKey(dataset);
  _stateCache.delete(k);
  _stateInFlight.delete(k);
  _analysisCache.delete(k);
  _analysisInFlight.delete(k);
}

export function setCachedAnalysis(dataset = "single", payload = null) {
  if (payload && payload.analysis) {
    _analysisCache.set(_cacheKey(dataset), payload);
  }
}

function _buildHttpError(status, serverMsg = "", path = "") {
  if (status === 413) {
    const err = new Error(
      serverMsg || "This dataset is too large for this server. Please use a smaller file or the local version."
    );
    err.status = 413;
    err.code = "DATASET_TOO_LARGE";
    err.isTooLarge = true;
    return err;
  }
  if (status === 502 || status === 503 || status === 504 || status === 0) {
    const err = new Error("The server is busy or restarting. Please retry in a minute.");
    err.status = status || 503;
    err.isRetryable = true;
    return err;
  }
  if (status === 404 && !path.includes("/upload/status/")) {
    const low = String(serverMsg || "").toLowerCase();
    if (
      low.includes("session not found") ||
      low.includes("no dataset") ||
      low.includes("dataset not found") ||
      low.includes("upload a dataset")
    ) {
      invalidateDatasetCache();
      const err = new Error("No dataset loaded. Please upload a dataset again.");
      err.status = 404;
      err.isSessionLost = true;
      return err;
    }
  }
  const err = new Error(serverMsg || `HTTP ${status}`);
  err.status = status;
  return err;
}

export async function apiFetch(path, options = {}) {
  const sid = window._sessionId;
  const defaultHeaders = { "Content-Type": "application/json" };
  if (sid) defaultHeaders["X-Session-Id"] = sid;

  const timeoutMs = options.timeout ?? 120000;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  let datasetHint = "single";
  if (options.body && typeof options.body === "string") {
    try {
      const parsed = JSON.parse(options.body);
      if (parsed && parsed.dataset) datasetHint = parsed.dataset;
    } catch {}
  } else if (options.body && typeof options.body === "object" && !(options.body instanceof FormData)) {
    if (options.body.dataset) datasetHint = options.body.dataset;
  }

  const opts = {
    headers: defaultHeaders,
    signal: controller.signal,
    cache: "no-store",
    ...options,
  };
  delete opts.timeout;

  if (options.body && typeof options.body !== "string" && !(options.body instanceof FormData)) {
    opts.body = JSON.stringify(options.body);
  }
  if (options.body instanceof FormData) {
    if (options.body.get && options.body.get("dataset")) {
      datasetHint = options.body.get("dataset");
    }
    delete opts.headers["Content-Type"];
  }

  try {
    const res = await fetch(API_BASE + path, opts);
    clearTimeout(timer);
    if (!res.ok) {
      let errMsg = "";
      try {
        const j = await res.json();
        errMsg = j.error || j.message || "";
      } catch {}
      throw _buildHttpError(res.status, errMsg, path);
    }
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) {
      const data = await res.json();
      if (path === "/api/session/new") {
        invalidateDatasetCache();
      } else if (
        path.startsWith("/api/clean/") ||
        path.startsWith("/api/upload/") ||
        path === "/api/analyze" ||
        path === "/api/compare/run"
      ) {
        if (!path.startsWith("/api/upload/status/") && !path.startsWith("/api/upload/config")) {
          invalidateDatasetCache(datasetHint);
          if (data && data.analysis && (path === "/api/analyze" || path.startsWith("/api/clean/"))) {
            setCachedAnalysis(datasetHint, { analysis: data.analysis });
          }
        }
      }
      return data;
    }
    if (ct.includes("text/html") || ct.includes("text/csv")) return res.text();
    return res.blob();
  } catch (err) {
    clearTimeout(timer);
    if (err && (err.status !== undefined || err.isTooLarge || err.isRetryable || err.isSessionLost)) {
      throw err;
    }
    if (err && err.name === "AbortError") {
      throw _buildHttpError(504, "", path);
    }
    if (err && err.name === "TypeError") {
      throw _buildHttpError(0, "", path);
    }
    throw err;
  }
}

export async function newSession() {
  return apiFetch("/api/session/new", { method: "POST" });
}

export async function uploadFile(file, dataset = "single") {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("dataset", dataset);
  return apiFetch("/api/upload/file", { method: "POST", body: fd, timeout: 180000 });
}

export async function getUploadConfig() {
  try {
    return await apiFetch("/api/upload/config", { method: "GET", timeout: 10000 });
  } catch {
    return { max_upload_mb: 50, allowed_extensions: ["csv", "xlsx", "xls"] };
  }
}

export function uploadFileWithProgress(file, dataset = "single", onUploadProgress = null) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API_BASE}/api/upload/file`, true);
    if (window._sessionId) {
      xhr.setRequestHeader("X-Session-Id", window._sessionId);
    }
    // Never abort large file transfers at 20s; let browser transfer complete naturally
    xhr.timeout = 0;

    if (xhr.upload && typeof onUploadProgress === "function") {
      xhr.upload.onprogress = (evt) => {
        if (evt.lengthComputable && evt.total > 0) {
          const percent = Math.min(100, Math.round((evt.loaded / evt.total) * 100));
          onUploadProgress({ loaded: evt.loaded, total: evt.total, percent });
        }
      };
    }

    xhr.onload = () => {
      let data = null;
      try {
        data = xhr.responseText ? JSON.parse(xhr.responseText) : {};
      } catch {
        data = null;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        invalidateDatasetCache(dataset);
        resolve(data || {});
        return;
      }
      const serverMsg = (data && (data.error || data.message)) || "";
      if (xhr.status === 413) {
        reject(_buildHttpError(413, serverMsg, "/api/upload/file"));
        return;
      }
      if (xhr.status === 502 || xhr.status === 503 || xhr.status === 504 || xhr.status === 0) {
        reject(_buildHttpError(xhr.status, "", "/api/upload/file"));
        return;
      }
      const err = new Error(serverMsg || `Upload failed (HTTP ${xhr.status}).`);
      err.status = xhr.status;
      reject(err);
    };

    xhr.onerror = () => {
      reject(_buildHttpError(0, "", "/api/upload/file"));
    };
    xhr.onabort = () => {
      reject(new Error("File upload was cancelled."));
    };

    const fd = new FormData();
    fd.append("file", file);
    fd.append("dataset", dataset);
    fd.append("async", "true");
    xhr.send(fd);
  });
}

export async function loadExcelSheet(sheet, dataset = "single") {
  return apiFetch("/api/upload/excel/load", {
    method: "POST",
    body: { session_id: window._sessionId, sheet, dataset },
    timeout: 180000,
  });
}

export async function loadExcelSheetAsync(sheet, dataset = "single") {
  return apiFetch("/api/upload/excel/load", {
    method: "POST",
    body: { session_id: window._sessionId, sheet, dataset, async: true },
    timeout: 30000,
  });
}

export async function getUploadStatus(jobId) {
  return apiFetch(`/api/upload/status/${encodeURIComponent(jobId)}?_t=${Date.now()}`, {
    method: "GET",
    timeout: 15000,
  });
}

export async function pollUploadJob(jobId, onProgress = null, { intervalMs = 600, maxWaitMs = 900000 } = {}) {
  const startedAt = Date.now();
  let transientErrors = 0;

  while (Date.now() - startedAt < maxWaitMs) {
    try {
      const job = await getUploadStatus(jobId);
      transientErrors = 0;
      if (typeof onProgress === "function") {
        onProgress(job);
      }
      if (job.status === "completed") {
        if (job.dataset) invalidateDatasetCache(job.dataset);
        return job.result || {};
      }
      if (job.status === "failed") {
        const sc = job.status_code || 400;
        if (sc === 413) {
          throw _buildHttpError(413, job.error || job.message, "/api/upload/status");
        }
        const err = new Error(job.error || job.message || "File processing failed.");
        err.status = sc;
        throw err;
      }
    } catch (err) {
      if (err && (err.isTooLarge || err.status === 413)) {
        throw err;
      }
      const isRetryable = Boolean(err && err.isRetryable);
      if (!isRetryable) {
        throw err;
      }
      transientErrors += 1;
      if (transientErrors >= 3) {
        throw _buildHttpError(503, "", "/api/upload/status");
      }
    }
    await new Promise((r) => setTimeout(r, intervalMs));
  }
  throw _buildHttpError(504, "", "/api/upload/status");
}

export async function analyze(dataset = "single") {
  return apiFetch("/api/analyze", {
    method: "POST",
    body: { session_id: window._sessionId, dataset },
  });
}

export async function getAnalysis(dataset = "single", opts = {}) {
  const k = _cacheKey(dataset);
  if (!opts.force && _analysisCache.has(k)) {
    return _analysisCache.get(k);
  }
  if (_analysisInFlight.has(k)) {
    return _analysisInFlight.get(k);
  }
  const p = apiFetch(`/api/analysis/result?session_id=${window._sessionId}&dataset=${encodeURIComponent(dataset)}`)
    .then((res) => {
      _analysisCache.set(k, res);
      return res;
    })
    .finally(() => {
      _analysisInFlight.delete(k);
    });
  _analysisInFlight.set(k, p);
  return p;
}

export async function getDatasetPreview(dataset = "single", { page = 0, pageSize = 50, search = "", sortCol = "", sortAsc = true, which = "working" } = {}) {
  const params = new URLSearchParams({
    session_id: window._sessionId, dataset, page, page_size: pageSize,
    search, sort_col: sortCol, sort_asc: sortAsc, which, _t: Date.now(),
  });
  return apiFetch(`/api/dataset/preview?${params}`);
}

export async function getAffectedRows(dataset, indicesOrOpts, opts = {}) {
  const body = { session_id: window._sessionId, dataset };
  if (Array.isArray(indicesOrOpts)) {
    body.indices = indicesOrOpts;
    Object.assign(body, opts);
  } else if (indicesOrOpts && typeof indicesOrOpts === "object") {
    Object.assign(body, indicesOrOpts);
  } else {
    body.indices = [];
  }
  return apiFetch("/api/dataset/affected-rows", {
    method: "POST",
    body,
  });
}

export async function getDatasetState(dataset = "single", opts = {}) {
  const k = _cacheKey(dataset);
  if (!opts.force && _stateCache.has(k)) {
    return _stateCache.get(k);
  }
  if (_stateInFlight.has(k)) {
    return _stateInFlight.get(k);
  }
  const p = apiFetch(`/api/dataset/state?session_id=${window._sessionId}&dataset=${encodeURIComponent(dataset)}`)
    .then((st) => {
      if (st && st.state && st.state !== "empty") {
        _stateCache.set(k, st);
      }
      return st;
    })
    .finally(() => {
      _stateInFlight.delete(k);
    });
  _stateInFlight.set(k, p);
  return p;
}

// Cleaning
export async function editCell(dataset, rowIndex, column, newValue) {
  return apiFetch("/api/clean/edit-cell", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, row_index: rowIndex, column, new_value: newValue },
  });
}

export async function deleteRows(dataset, rowIndicesOrOpts) {
  const body = { session_id: window._sessionId, dataset };
  if (Array.isArray(rowIndicesOrOpts)) {
    body.row_indices = rowIndicesOrOpts;
  } else if (rowIndicesOrOpts && typeof rowIndicesOrOpts === "object") {
    Object.assign(body, rowIndicesOrOpts);
  }
  return apiFetch("/api/clean/delete-rows", {
    method: "POST",
    body,
  });
}

export async function deleteColumns(dataset, columns) {
  return apiFetch("/api/clean/delete-columns", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, columns },
  });
}

export async function renameColumn(dataset, oldName, newName) {
  return apiFetch("/api/clean/rename-column", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, old_name: oldName, new_name: newName },
  });
}

export async function previewFillMissing(dataset, column, method, manualValue = null) {
  return apiFetch("/api/clean/preview-fill-missing", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, column, method, manual_value: manualValue },
  });
}

export async function fillMissing(dataset, column, method, manualValue = null) {
  return apiFetch("/api/clean/fill-missing", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, column, method, manual_value: manualValue },
  });
}

export async function removeDuplicates(dataset, keep = "first") {
  return apiFetch("/api/clean/remove-duplicates", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, keep },
  });
}

export async function repairType(dataset, column, targetType) {
  return apiFetch("/api/clean/repair-type", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, column, target_type: targetType },
  });
}

export async function previewTypeConversion(dataset, column, targetType) {
  return apiFetch("/api/clean/preview-type-conversion", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, column, target_type: targetType },
  });
}

export async function getTypeIssueRows(dataset, column, page = 0, pageSize = 25) {
  return apiFetch("/api/clean/type-issue-rows", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, column, page, page_size: pageSize },
  });
}

export async function resolveTypeRows(dataset, column, action, options = {}) {
  return apiFetch("/api/clean/resolve-type-rows", {
    method: "POST",
    body: {
      session_id: window._sessionId,
      dataset,
      column,
      action,
      row_indices: options.row_indices || [],
      target_type: options.target_type || "int64",
      manual_value: options.manual_value || null,
    },
  });
}

export async function resetWorking(dataset) {
  return apiFetch("/api/clean/reset", {
    method: "POST",
    body: { session_id: window._sessionId, dataset },
  });
}

export async function finalizeDataset(dataset) {
  return apiFetch("/api/clean/finalize", {
    method: "POST",
    body: { session_id: window._sessionId, dataset },
  });
}

export async function getHistory(dataset = "single") {
  return apiFetch(`/api/clean/history?session_id=${window._sessionId}&dataset=${dataset}`);
}

export async function resolveOutlier(dataset, rowIndex, column, resolution, imputeMethod = null, manualValue = null) {
  const rowIndices = Array.isArray(rowIndex) ? rowIndex : [rowIndex];
  return apiFetch("/api/clean/resolve-outlier", {
    method: "POST",
    body: {
      session_id: window._sessionId, dataset,
      row_index: rowIndices.length === 1 ? rowIndices[0] : rowIndices,
      row_indices: rowIndices,
      column, resolution,
      impute_method: imputeMethod, manual_value: manualValue,
    },
  });
}

// Visualization
export async function getAvailableCharts(dataset = "single") {
  return apiFetch(`/api/viz/available?session_id=${window._sessionId}&dataset=${dataset}`);
}

export async function getDatasetOverview(dataset = "single", which = "working") {
  return apiFetch(`/api/viz/overview?session_id=${window._sessionId}&dataset=${dataset}&which=${encodeURIComponent(which)}`);
}

export async function generateChart(dataset, chartType, config, which = "working") {
  return apiFetch("/api/viz/generate", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, chart_type: chartType, config, which },
  });
}

// Comparison
export async function runComparison() {
  return apiFetch("/api/compare/run", {
    method: "POST",
    body: { session_id: window._sessionId },
  });
}

export async function runPreviewComparison() {
  return apiFetch("/api/compare/preview", {
    method: "POST",
    body: { session_id: window._sessionId },
  });
}

export async function getComparison() {
  return apiFetch(`/api/compare/result?session_id=${window._sessionId}`);
}

export async function deleteMissingRows(dataset) {
  return apiFetch("/api/clean/delete-missing-rows", {
    method: "POST",
    body: { session_id: window._sessionId, dataset },
  });
}

export async function deleteColumnMissingRows(dataset, column) {
  return apiFetch("/api/clean/delete-column-missing-rows", {
    method: "POST",
    body: { session_id: window._sessionId, dataset, column },
  });
}

export async function resolveSuspicious(dataset, rowIndex, column, resolution, imputeMethod = null, manualValue = null) {
  const rowIndices = Array.isArray(rowIndex) ? rowIndex : [rowIndex];
  return apiFetch("/api/clean/resolve-suspicious", {
    method: "POST",
    body: {
      session_id: window._sessionId, dataset,
      row_index: rowIndices.length === 1 ? rowIndices[0] : rowIndices,
      row_indices: rowIndices,
      column, resolution,
      impute_method: imputeMethod, manual_value: manualValue,
    },
  });
}

// Reports & Downloads
export async function downloadHTMLReport(mode = "single", reportType = "analysis") {
  const res = await fetch(`${API_BASE}/api/report/html`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Session-Id": window._sessionId },
    body: JSON.stringify({ session_id: window._sessionId, mode, report_type: reportType }),
  });
  if (!res.ok) {
    let errMsg = `HTTP ${res.status}`;
    try {
      const j = await res.json();
      errMsg = j.error || errMsg;
    } catch {}
    throw new Error(errMsg);
  }
  const text = await res.text();
  const blob = new Blob([text], { type: "text/html" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  if (reportType === "comparison") {
    a.download = "comparison_report.html";
  } else if (reportType === "reference") {
    a.download = "reference_dataset_report.html";
  } else if (reportType === "current") {
    a.download = "current_dataset_report.html";
  } else {
    a.download = "data_quality_report.html";
  }
  document.body.appendChild(a);
  a.click();
  setTimeout(() => {
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }, 100);
}

export async function downloadPDFReport(mode = "single", reportType = "analysis") {
  const res = await fetch(`${API_BASE}/api/report/pdf`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Session-Id": window._sessionId },
    body: JSON.stringify({ session_id: window._sessionId, mode, report_type: reportType }),
  });
  if (!res.ok) {
    let errMsg = `HTTP ${res.status}`;
    try {
      const j = await res.json();
      errMsg = j.error || errMsg;
    } catch {}
    throw new Error(errMsg);
  }
  const ct = res.headers.get("content-type") || "";
  if (!ct.includes("application/pdf")) {
    throw new Error("Invalid response format: expected application/pdf");
  }
  const blob = await res.blob();
  if (blob.size === 0) {
    throw new Error("Received empty PDF file from server.");
  }
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  if (reportType === "comparison") {
    a.download = "comparison_report.pdf";
  } else if (reportType === "reference") {
    a.download = "reference_dataset_report.pdf";
  } else if (reportType === "current") {
    a.download = "current_dataset_report.pdf";
  } else {
    a.download = "data_quality_report.pdf";
  }
  document.body.appendChild(a);
  a.click();
  setTimeout(() => {
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }, 100);
}

export async function downloadDataset(dataset = "single") {
  const url = `${API_BASE}/api/download/dataset?session_id=${window._sessionId}&dataset=${dataset}`;
  const a = document.createElement("a");
  a.href = url;
  a.download = `cleaned_${dataset}.csv`;
  a.click();
}

export async function downloadMissingLog(dataset = "single") {
  const url = `${API_BASE}/api/download/missing-log?session_id=${window._sessionId}&dataset=${dataset}`;
  const a = document.createElement("a");
  a.href = url;
  a.download = `missing_values_log_${dataset}.xlsx`;
  a.click();
}
