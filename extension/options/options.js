/**
 * Immich Static Companion — Options Page Logic
 */

let currentConfig = {};
let availableImmichAlbums = [];

function escapeHtml(str) {
  if (!str) return "";
  return String(str).replace(/[&<>"']/g, (m) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[m]));
}

function setStatus(element, text, type = "info") {
  if (!element) return;
  element.textContent = text;
  element.className = `opt-status-text opt-${type}`;
}

document.addEventListener("DOMContentLoaded", async () => {
  await loadSettings();
  setupEventListeners();
  // Try to load albums if Immich URL & API key are already provided
  if (currentConfig.immichUrl && currentConfig.immichApiKey) {
    testImmichConnection(true);
  }
});

async function loadSettings() {
  const localRes = await chrome.storage.local.get(["config"]);
  if (localRes.config) {
    currentConfig = localRes.config;
  } else {
    const syncRes = await chrome.storage.sync.get(["config"]);
    currentConfig = syncRes.config || {};
  }

  const defaults = {
    immichUrl: "http://localhost:2283",
    immichApiKey: "",
    backendUrl: "http://localhost:9001",
    backendSecret: "",
    editorBackendUrl: "http://localhost:9002",
    editorBackendSecret: "",
    editorQuality: "balanced",
    editorTrashOriginal: true,
    pinnedAlbums: [],
    extractMode: "exact",
    extractFormat: "jpg",
    extractQuality: 95,
    actionDownload: true,
    actionUpload: true,
    uploadAlbumId: null,
    enableHotkeys: true,
    enableSidebarRemove: true,
  };

  currentConfig = { ...defaults, ...currentConfig };

  document.getElementById("immichUrl").value = currentConfig.immichUrl || "";
  document.getElementById("immichApiKey").value = currentConfig.immichApiKey || "";
  document.getElementById("backendUrl").value = currentConfig.backendUrl || "";
  document.getElementById("backendSecret").value = currentConfig.backendSecret || "";
  document.getElementById("editorBackendUrl").value = currentConfig.editorBackendUrl || "http://localhost:9002";
  document.getElementById("editorBackendSecret").value = currentConfig.editorBackendSecret || "";
  document.getElementById("editorQuality").value = currentConfig.editorQuality || "balanced";
  document.getElementById("editorTrashOriginal").checked = currentConfig.editorTrashOriginal !== false;

  document.getElementById("extractMode").value = currentConfig.extractMode || "exact";
  document.getElementById("extractFormat").value = currentConfig.extractFormat || "jpg";
  document.getElementById("actionDownload").checked = currentConfig.actionDownload !== false;
  document.getElementById("actionUpload").checked = currentConfig.actionUpload !== false;

  document.getElementById("enableHotkeys").checked = currentConfig.enableHotkeys !== false;
  document.getElementById("enableSidebarRemove").checked = currentConfig.enableSidebarRemove !== false;

  renderPinnedAlbumsList();
}

function setupEventListeners() {
  // Show / Hide API key
  document.getElementById("toggleKeyBtn").addEventListener("click", () => {
    const inp = document.getElementById("immichApiKey");
    const btn = document.getElementById("toggleKeyBtn");
    if (inp.type === "password") {
      inp.type = "text";
      btn.textContent = "Hide";
    } else {
      inp.type = "password";
      btn.textContent = "Show";
    }
  });

  // Test Immich
  document.getElementById("testImmichBtn").addEventListener("click", () => testImmichConnection(false));

  // Test Backend
  document.getElementById("testBackendBtn").addEventListener("click", () => testBackendConnection());

  // Test Editor Server
  document.getElementById("testEditorBtn").addEventListener("click", () => testEditorConnection());

  // Add Pinned Album
  document.getElementById("addPinnedAlbumBtn").addEventListener("click", () => {
    const sel = document.getElementById("albumSelectDropdown");
    const albumId = sel.value;
    if (!albumId) return;

    const opt = sel.options[sel.selectedIndex];
    const albumName = opt.text;

    currentConfig.pinnedAlbums = currentConfig.pinnedAlbums || [];
    if (currentConfig.pinnedAlbums.some((a) => a.id === albumId)) {
      alert("This album is already pinned.");
      return;
    }

    if (currentConfig.pinnedAlbums.length >= 9) {
      alert("You can pin up to 9 albums (mapped to hotkeys 1 through 9).");
      return;
    }

    currentConfig.pinnedAlbums.push({ id: albumId, name: albumName });
    renderPinnedAlbumsList();
  });

  // Save Settings
  document.getElementById("saveBtn").addEventListener("click", () => saveSettings());
}

async function testImmichConnection(silent = false) {
  const statusEl = document.getElementById("immichTestStatus");
  const url = document.getElementById("immichUrl").value.trim().replace(/\/+$/, "");
  const apiKey = document.getElementById("immichApiKey").value.trim();

  if (!url) {
    if (!silent) setStatus(statusEl, "Please enter Immich Web URL", "err");
    return;
  }

  if (!silent) setStatus(statusEl, "Connecting to Immich...", "loading");

  try {
    const api = new ImmichApi({ immichUrl: url, immichApiKey: apiKey });
    const version = await api.ping();
    const verStr = version && version.major !== undefined
      ? `v${version.major}.${version.minor}.${version.patch}`
      : "connected";

    // Fetch user albums
    const albums = await api.getAlbums();
    availableImmichAlbums = Array.isArray(albums) ? albums : [];

    populateAlbumDropdowns(availableImmichAlbums);

    setStatus(statusEl, `✅ Connected (${verStr}, ${availableImmichAlbums.length} albums found)`, "ok");
  } catch (err) {
    if (!silent) {
      setStatus(statusEl, `❌ ${err.message}`, "err");
    }
  }
}

async function testBackendConnection() {
  const statusEl = document.getElementById("backendTestStatus");
  const url = document.getElementById("backendUrl").value.trim().replace(/\/+$/, "");
  const secret = document.getElementById("backendSecret").value.trim();

  if (!url) {
    setStatus(statusEl, "Please enter Backend URL", "err");
    return;
  }

  setStatus(statusEl, "Connecting to immich-static daemon...", "loading");

  try {
    const api = new BackendApi({ backendUrl: url, backendSecret: secret });
    const res = await api.getStatus();
    const mountStr = res.library_mount ? `Mount: ${res.library_mount}` : "Standalone";
    setStatus(statusEl, `✅ Online (Uptime: ${res.uptime_seconds}s | ${mountStr})`, "ok");
  } catch (err) {
    setStatus(statusEl, `❌ ${err.message}`, "err");
  }
}

async function testEditorConnection() {
  const statusEl = document.getElementById("editorTestStatus");
  const url = document.getElementById("editorBackendUrl").value.trim().replace(/\/+$/, "");
  const secret = (document.getElementById("editorBackendSecret").value || document.getElementById("backendSecret").value || "").trim();

  if (!url) {
    setStatus(statusEl, "Please enter Editor Server URL", "err");
    return;
  }

  setStatus(statusEl, "Connecting to video editor server...", "loading");

  try {
    const api = new EditorApi({ editorBackendUrl: url, editorBackendSecret: secret });
    const res = await api.getStatus();
    const mountStr = res.library_mount ? `Mount: ${res.library_mount}` : "API Download";
    setStatus(statusEl, `✅ Online (Uptime: ${res.uptime_seconds}s | ${mountStr})`, "ok");
  } catch (err) {
    setStatus(statusEl, `❌ ${err.message}`, "err");
  }
}

function populateAlbumDropdowns(albums) {
  const selDropdown = document.getElementById("albumSelectDropdown");
  const uploadSel = document.getElementById("uploadAlbumSelect");

  selDropdown.innerHTML = `<option value="">-- Select Immich Album to Pin --</option>`;
  uploadSel.innerHTML = `<option value="">-- Do not add to specific album --</option>`;

  albums.forEach((album) => {
    const opt = document.createElement("option");
    opt.value = album.id;
    opt.textContent = album.albumName || "Untitled Album";
    selDropdown.appendChild(opt);

    const opt2 = document.createElement("option");
    opt2.value = album.id;
    opt2.textContent = album.albumName || "Untitled Album";
    if (currentConfig.uploadAlbumId === album.id) {
      opt2.selected = true;
    }
    uploadSel.appendChild(opt2);
  });
}

function renderPinnedAlbumsList() {
  const listEl = document.getElementById("pinnedAlbumsList");
  listEl.innerHTML = "";

  const pinned = currentConfig.pinnedAlbums || [];
  if (pinned.length === 0) {
    listEl.innerHTML = `<li class="opt-pinned-empty">No albums pinned yet. Select an album above and click "+ Pin Album".</li>`;
    return;
  }

  pinned.forEach((album, idx) => {
    const li = document.createElement("li");
    li.className = "opt-pinned-item";

    const keyBadge = document.createElement("span");
    keyBadge.className = "opt-key-badge";
    keyBadge.textContent = `Key ${idx + 1}`;

    const nameSpan = document.createElement("span");
    nameSpan.className = "opt-album-name";
    nameSpan.textContent = album.name;

    const btnsDiv = document.createElement("div");
    btnsDiv.className = "opt-item-btns";

    // Move Up
    if (idx > 0) {
      const upBtn = document.createElement("button");
      upBtn.className = "opt-icon-btn";
      upBtn.title = "Move Up";
      upBtn.textContent = "▲";
      upBtn.addEventListener("click", () => {
        const temp = pinned[idx];
        pinned[idx] = pinned[idx - 1];
        pinned[idx - 1] = temp;
        renderPinnedAlbumsList();
      });
      btnsDiv.appendChild(upBtn);
    }

    // Move Down
    if (idx < pinned.length - 1) {
      const downBtn = document.createElement("button");
      downBtn.className = "opt-icon-btn";
      downBtn.title = "Move Down";
      downBtn.textContent = "▼";
      downBtn.addEventListener("click", () => {
        const temp = pinned[idx];
        pinned[idx] = pinned[idx + 1];
        pinned[idx + 1] = temp;
        renderPinnedAlbumsList();
      });
      btnsDiv.appendChild(downBtn);
    }

    // Remove
    const delBtn = document.createElement("button");
    delBtn.className = "opt-icon-btn opt-del-btn";
    delBtn.title = "Remove";
    delBtn.innerHTML = "&times;";
    delBtn.addEventListener("click", () => {
      pinned.splice(idx, 1);
      renderPinnedAlbumsList();
    });
    btnsDiv.appendChild(delBtn);

    li.appendChild(keyBadge);
    li.appendChild(nameSpan);
    li.appendChild(btnsDiv);
    listEl.appendChild(li);
  });
}

async function saveSettings() {
  const saveStatus = document.getElementById("saveStatus");
  setStatus(saveStatus, "Saving...", "loading");

  currentConfig.immichUrl = document.getElementById("immichUrl").value.trim().replace(/\/+$/, "");
  currentConfig.immichApiKey = document.getElementById("immichApiKey").value.trim();
  currentConfig.backendUrl = document.getElementById("backendUrl").value.trim().replace(/\/+$/, "");
  currentConfig.backendSecret = document.getElementById("backendSecret").value.trim();
  currentConfig.editorBackendUrl = document.getElementById("editorBackendUrl").value.trim().replace(/\/+$/, "");
  currentConfig.editorBackendSecret = document.getElementById("editorBackendSecret").value.trim();
  currentConfig.editorQuality = document.getElementById("editorQuality").value || "balanced";
  currentConfig.editorTrashOriginal = document.getElementById("editorTrashOriginal").checked;

  currentConfig.extractMode = document.getElementById("extractMode").value;
  currentConfig.extractFormat = document.getElementById("extractFormat").value;
  currentConfig.actionDownload = document.getElementById("actionDownload").checked;
  currentConfig.actionUpload = document.getElementById("actionUpload").checked;
  currentConfig.uploadAlbumId = document.getElementById("uploadAlbumSelect").value || null;

  currentConfig.enableHotkeys = document.getElementById("enableHotkeys").checked;
  currentConfig.enableSidebarRemove = document.getElementById("enableSidebarRemove").checked;

  // Persist to local storage (and sync as secondary backup)
  await chrome.storage.local.set({ config: currentConfig });

  setStatus(saveStatus, "✅ Settings saved successfully!", "ok");
  setTimeout(() => {
    saveStatus.textContent = "";
  }, 3500);
}
