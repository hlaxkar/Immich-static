/**
 * Immich Static Companion — Background Service Worker
 * Handles cross-origin API proxies, downloads, and connection health caching.
 */

const DEFAULT_CONFIG = {
  immichUrl: "http://localhost:2283",
  immichApiKey: "",
  backendUrl: "http://localhost:9001",
  backendSecret: "",
  editorBackendUrl: "http://localhost:9002",
  editorBackendSecret: "",
  editorQuality: "balanced",
  editorTrashOriginal: true,
  pinnedAlbums: [],
  extractMode: "exact", // "exact" | "smart_sharp"
  extractFormat: "jpg", // "jpg" | "png"
  extractQuality: 95,
  actionDownload: true,
  actionUpload: true,
  uploadAlbumId: null,
  enableHotkeys: true,
  enableSidebarRemove: true,
};

chrome.runtime.onInstalled.addListener(async () => {
  console.log("Immich Static Companion installed / updated.");
  
  // Migrate from sync storage to local storage if present, and merge with defaults
  let localRes = await chrome.storage.local.get(["config"]);
  let existingConfig = localRes.config;

  if (!existingConfig) {
    const syncRes = await chrome.storage.sync.get(["config"]);
    existingConfig = syncRes.config;
  }

  const mergedConfig = { ...DEFAULT_CONFIG, ...(existingConfig || {}) };
  await chrome.storage.local.set({ config: mergedConfig });
});

// Helper to get active configuration
async function getConfig() {
  const res = await chrome.storage.local.get(["config"]);
  return { ...DEFAULT_CONFIG, ...(res.config || {}) };
}

// Message listener for proxying API calls, downloads, and health checks
chrome.runtime.onMessage.addListener((request, sender, sendResponse) => {
  if (request.type === "PROXY_FETCH") {
    handleProxyFetch(request.url, request.options, sender)
      .then((data) => sendResponse({ success: true, data }))
      .catch((err) => sendResponse({ success: false, error: err.message }));
    return true; // Keep channel open for async response
  }

  if (request.type === "DOWNLOAD_IMAGE") {
    chrome.downloads.download(
      {
        url: request.dataUrl,
        filename: request.filename || `extracted_frame_${Date.now()}.jpg`,
        saveAs: false,
      },
      (downloadId) => {
        if (chrome.runtime.lastError) {
          sendResponse({ success: false, error: chrome.runtime.lastError.message });
        } else {
          sendResponse({ success: true, downloadId });
        }
      }
    );
    return true;
  }

  if (request.type === "CHECK_HEALTH") {
    checkAllHealth()
      .then((health) => sendResponse({ success: true, health }))
      .catch((err) => sendResponse({ success: false, error: err.message }));
    return true;
  }
});

/**
 * Executes a fetch request inside the background service worker
 * to bypass CORS and mixed-content limitations, with strict origin whitelisting.
 */
async function handleProxyFetch(url, options = {}, sender = null) {
  const config = await getConfig();

  // Security Guard: Validate destination origin against configured endpoints
  let targetOrigin;
  try {
    targetOrigin = new URL(url).origin;
  } catch {
    throw new Error("Invalid request URL");
  }

  // Extension pages (e.g. options.html testing unsaved URLs) are trusted; content scripts are strictly allowlisted.
  const isTrustedExtensionPage = Boolean(sender && sender.id === chrome.runtime.id && !sender.tab);

  const allowedOrigins = [];
  if (config.immichUrl) {
    try { allowedOrigins.push(new URL(config.immichUrl).origin); } catch (_) {}
  }
  if (config.backendUrl) {
    try { allowedOrigins.push(new URL(config.backendUrl).origin); } catch (_) {}
  }
  if (config.editorBackendUrl) {
    try { allowedOrigins.push(new URL(config.editorBackendUrl).origin); } catch (_) {}
  }

  const isAllowed = isTrustedExtensionPage || allowedOrigins.some((origin) => origin === targetOrigin);
  if (!isAllowed) {
    throw new Error(`Unauthorized fetch destination: ${targetOrigin}. Requests can only be sent to configured Immich or Backend URLs.`);
  }

  const resp = await fetch(url, options);
  const contentType = resp.headers.get("content-type") || "";

  let data;
  if (contentType.includes("application/json")) {
    data = await resp.json();
  } else {
    data = await resp.text();
  }

  if (!resp.ok) {
    const errorMsg = (typeof data === "object" && data !== null && (data.error || data.message))
      ? (data.error || data.message)
      : (typeof data === "string" && data.length < 300 && data.trim())
        ? data.trim()
        : `HTTP ${resp.status} ${resp.statusText}`;
    throw new Error(errorMsg);
  }

  return data;
}

/**
 * Checks connection status for both Immich Server and immich-static backend.
 */
async function checkAllHealth() {
  const config = await getConfig();
  const results = {
    immich: { online: false, version: null, error: null },
    backend: { online: false, uptime: null, libraryMount: null, error: null },
    editor: { online: false, uptime: null, libraryMount: null, error: null },
  };

  if (config?.immichUrl) {
    try {
      const headers = {};
      if (config.immichApiKey) headers["x-api-key"] = config.immichApiKey.trim();
      const resp = await fetch(`${config.immichUrl.replace(/\/+$/, "")}/api/server/version`, { headers });
      if (resp.ok) {
        results.immich.online = true;
        results.immich.version = await resp.json();
      } else {
        results.immich.error = `HTTP ${resp.status}`;
      }
    } catch (e) {
      results.immich.error = e.message;
    }
  }

  if (config?.backendUrl) {
    try {
      const headers = {};
      if (config.backendSecret) headers["X-Webhook-Secret"] = config.backendSecret.trim();
      const resp = await fetch(`${config.backendUrl.replace(/\/+$/, "")}/api/status`, { headers });
      if (resp.ok) {
        const body = await resp.json();
        results.backend.online = true;
        results.backend.uptime = body.uptime_seconds;
        results.backend.libraryMount = body.library_mount;
      } else {
        results.backend.error = `HTTP ${resp.status}`;
      }
    } catch (e) {
      results.backend.error = e.message;
    }
  }

  if (config?.editorBackendUrl) {
    try {
      const headers = {};
      const secret = (config.editorBackendSecret || config.backendSecret || "").trim();
      if (secret) headers["X-Webhook-Secret"] = secret;
      const resp = await fetch(`${config.editorBackendUrl.replace(/\/+$/, "")}/api/editor/health`, { headers });
      if (resp.ok) {
        const body = await resp.json();
        results.editor.online = true;
        results.editor.uptime = body.uptime_seconds;
        results.editor.libraryMount = body.library_mount;
      } else {
        results.editor.error = `HTTP ${resp.status}`;
      }
    } catch (e) {
      results.editor.error = e.message;
    }
  }

  // Update extension badge
  try {
    if (results.immich.online && results.backend.online) {
      chrome.action.setBadgeBackgroundColor({ color: "#10b981" }); // Green
      chrome.action.setBadgeText({ text: "OK" });
    } else if (results.immich.online) {
      chrome.action.setBadgeBackgroundColor({ color: "#f59e0b" }); // Amber
      chrome.action.setBadgeText({ text: "IMM" });
    } else {
      chrome.action.setBadgeBackgroundColor({ color: "#ef4444" }); // Red
      chrome.action.setBadgeText({ text: "ERR" });
    }
  } catch (_) {}

  return results;
}
