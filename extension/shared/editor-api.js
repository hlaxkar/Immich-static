/**
 * Immich Static Companion — Video Editor Server API Client
 * Communicates with the separate `immich-static editor-serve` process via PROXY_FETCH.
 */

class EditorApi {
  constructor(config = null) {
    this.config = config;
  }

  async init() {
    if (!this.config) {
      const localRes = await chrome.storage.local.get(["config"]);
      if (localRes.config) {
        this.config = localRes.config;
      } else {
        const syncRes = await chrome.storage.sync.get(["config"]);
        this.config = syncRes.config || {};
      }
    }
    return this;
  }

  getBaseUrl() {
    return (this.config?.editorBackendUrl || "http://localhost:9002").replace(/\/+$/, "");
  }

  getSecret() {
    return (this.config?.editorBackendSecret || this.config?.backendSecret || "").trim();
  }

  getHeaders() {
    const headers = {
      Accept: "application/json",
      "Content-Type": "application/json",
    };
    const secret = this.getSecret();
    if (secret) {
      headers["X-Webhook-Secret"] = secret;
    }
    return headers;
  }

  async _request(endpoint, options = {}) {
    await this.init();
    const baseUrl = this.getBaseUrl();
    if (!baseUrl) {
      throw new Error("Video Editor Server URL is not configured. Please open extension options.");
    }

    const url = `${baseUrl}${endpoint}`;
    const fetchOptions = {
      method: options.method || "GET",
      headers: { ...this.getHeaders(), ...(options.headers || {}) },
    };

    if (options.body !== undefined) {
      fetchOptions.body = typeof options.body === "string" ? options.body : JSON.stringify(options.body);
    }

    const timeoutMs = options.timeoutMs || 30000;

    return new Promise((resolve, reject) => {
      const timeoutId = setTimeout(() => {
        reject(new Error(`Editor server request timed out after ${timeoutMs / 1000}s (${endpoint})`));
      }, timeoutMs);

      chrome.runtime.sendMessage({ type: "PROXY_FETCH", url, options: fetchOptions }, (response) => {
        clearTimeout(timeoutId);
        if (chrome.runtime.lastError) {
          return reject(new Error(chrome.runtime.lastError.message));
        }
        if (!response?.success) {
          return reject(new Error(response?.error || "Video Editor server request failed"));
        }
        resolve(response.data);
      });
    });
  }

  async getStatus() {
    return this._request("/api/editor/health", { timeoutMs: 10000 });
  }

  async probeAsset(assetId) {
    return this._request(`/api/editor/assets/${encodeURIComponent(assetId)}`, { timeoutMs: 180000 });
  }

  async createJob({ assetId, operations, output }) {
    return this._request("/api/editor/jobs", {
      method: "POST",
      body: { assetId, operations, output },
      timeoutMs: 60000,
    });
  }

  async getJob(jobId) {
    return this._request(`/api/editor/jobs/${encodeURIComponent(jobId)}`, { timeoutMs: 15000 });
  }

  async cancelJob(jobId) {
    return this._request(`/api/editor/jobs/${encodeURIComponent(jobId)}/cancel`, {
      method: "POST",
      body: {},
      timeoutMs: 15000,
    });
  }

  async commitJob(jobId, trashOriginal = true, asyncMode = true) {
    return this._request(`/api/editor/jobs/${encodeURIComponent(jobId)}/commit`, {
      method: "POST",
      body: { trashOriginal: Boolean(trashOriginal), async: Boolean(asyncMode) },
      timeoutMs: asyncMode ? 30000 : 300000,
    });
  }

  async deleteJob(jobId) {
    return this._request(`/api/editor/jobs/${encodeURIComponent(jobId)}`, {
      method: "DELETE",
      timeoutMs: 15000,
    });
  }

  getPreviewUrl(jobId, previewToken = null) {
    const baseUrl = this.getBaseUrl();
    const url = `${baseUrl}/api/editor/jobs/${encodeURIComponent(jobId)}/preview`;
    return previewToken ? `${url}?token=${encodeURIComponent(previewToken)}` : url;
  }
}

if (typeof window !== "undefined") {
  window.EditorApi = EditorApi;
}
