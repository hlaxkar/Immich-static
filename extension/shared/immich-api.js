/**
 * Immich Static Companion — Immich REST API Client
 * Uses background proxy to avoid CORS/mixed-content blocks.
 */

class ImmichApi {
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
    return (this.config?.immichUrl || "").replace(/\/+$/, "");
  }

  getHeaders() {
    const headers = {
      "Accept": "application/json",
      "Content-Type": "application/json",
    };
    if (this.config?.immichApiKey) {
      headers["x-api-key"] = this.config.immichApiKey.trim();
    }
    return headers;
  }

  async _request(endpoint, options = {}) {
    await this.init();
    const baseUrl = this.getBaseUrl();
    if (!baseUrl) {
      throw new Error("Immich Server URL is not configured. Please open extension options.");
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
      const timeoutId = setTimeout(() => {
        reject(new Error(`Immich API request timed out after 30s (${endpoint})`));
      }, 30000);

      chrome.runtime.sendMessage({ type: "PROXY_FETCH", url, options: fetchOptions }, (response) => {
        clearTimeout(timeoutId);
        if (chrome.runtime.lastError) {
          return reject(new Error(chrome.runtime.lastError.message));
        }
        if (!response?.success) {
          return reject(new Error(response?.error || "Immich API request failed"));
        }
        resolve(response.data);
      });
    });
  }

  async ping() {
    return this._request("/api/server/version");
  }

  async getAsset(assetId) {
    return this._request(`/api/assets/${assetId}`);
  }

  async getAlbums() {
    return this._request("/api/albums");
  }

  async getAlbum(albumId) {
    return this._request(`/api/albums/${albumId}`);
  }

  async addAssetsToAlbum(albumId, assetIds) {
    const ids = Array.isArray(assetIds) ? assetIds : [assetIds];
    return this._request(`/api/albums/${albumId}/assets`, {
      method: "PUT",
      body: { ids },
    });
  }

  async removeAssetsFromAlbum(albumId, assetIds) {
    const ids = Array.isArray(assetIds) ? assetIds : [assetIds];
    return this._request(`/api/albums/${albumId}/assets`, {
      method: "DELETE",
      body: { ids },
    });
  }
}

// Expose globally for content scripts and extension pages
if (typeof window !== "undefined") {
  window.ImmichApi = ImmichApi;
}
