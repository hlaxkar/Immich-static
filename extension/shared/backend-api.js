/**
 * Immich Static Companion — Backend Daemon API Client
 * Connects to the immich-static server for lossless frame extraction.
 */

class BackendApi {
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
    return (this.config?.backendUrl || "").replace(/\/+$/, "");
  }

  getHeaders() {
    const headers = {
      "Accept": "application/json",
      "Content-Type": "application/json",
    };
    if (this.config?.backendSecret) {
      headers["X-Webhook-Secret"] = this.config.backendSecret.trim();
    }
    return headers;
  }

  async _request(endpoint, options = {}) {
    await this.init();
    const baseUrl = this.getBaseUrl();
    if (!baseUrl) {
      throw new Error("immich-static Backend URL is not configured. Please open extension options.");
    }

    const url = `${baseUrl}${endpoint}`;
    const fetchOptions = {
      method: options.method || "GET",
      headers: { ...this.getHeaders(), ...(options.headers || {}) },
    };

    if (options.body) {
      fetchOptions.body = typeof options.body === "string" ? options.body : JSON.stringify(options.body);
    }

    return new Promise((resolve, reject) => {
      // 60s timeout for heavy extraction operations (seeking / decoding 4K frames)
      const timeoutMs = endpoint.includes("extract-frame") ? 60000 : 20000;
      const timeoutId = setTimeout(() => {
        reject(new Error(`Backend request timed out after ${timeoutMs / 1000}s (${endpoint})`));
      }, timeoutMs);

      chrome.runtime.sendMessage({ type: "PROXY_FETCH", url, options: fetchOptions }, (response) => {
        clearTimeout(timeoutId);
        if (chrome.runtime.lastError) {
          return reject(new Error(chrome.runtime.lastError.message));
        }
        if (!response?.success) {
          return reject(new Error(response?.error || "Backend request failed"));
        }
        resolve(response.data);
      });
    });
  }

  async getStatus() {
    return this._request("/api/status");
  }

  async extractFrame({
    assetId,
    timestamp = 0.0,
    mode = "exact",
    window_s = 0.5,
    format = "jpg",
    quality = 95,
    upload_to_immich = false,
    target_album_id = null,
  }) {
    return this._request("/api/extract-frame", {
      method: "POST",
      body: {
        asset_id: assetId,
        timestamp: parseFloat(timestamp),
        mode,
        window_s: parseFloat(window_s),
        format,
        quality: parseInt(quality, 10),
        upload_to_immich: Boolean(upload_to_immich),
        target_album_id: target_album_id || undefined,
      },
    });
  }

  async triggerPull() {
    return this._request("/webhook/pull", {
      method: "POST",
      body: {},
    });
  }
}

// Expose globally
if (typeof window !== "undefined") {
  window.BackendApi = BackendApi;
}
