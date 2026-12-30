/**
 * Immich Static Companion — Content Script Coordinator
 * Integrates into Immich Web UI:
 * 1. Top action bar icon buttons into [data-testid="asset-viewer-navbar-actions"]
 * 2. Right-side info bar "Quick Add to Album" section
 * 3. Sidebar album chips "×" removal buttons
 */

class ImmichCompanionApp {
  constructor() {
    this.config = null;
    this.immichApi = null;
    this.backendApi = null;
    this.editorApi = null;
    this.videoEditor = null;
    this.shortcuts = null;
    this.currentAssetId = null;
    this.observer = null;
    this.pollInterval = null;
    this.lastUrl = location.href;
    this.isActivated = false;
    this.assetAlbumCache = new Map();
  }

  async init() {
    const localRes = await chrome.storage.local.get(["config"]);
    if (localRes.config) {
      this.config = localRes.config;
    } else {
      const syncRes = await chrome.storage.sync.get(["config"]);
      this.config = syncRes.config || {};
    }

    this._activate();
  }

  _activate() {
    if (this.isActivated) return;
    this.isActivated = true;

    this.immichApi = new ImmichApi(this.config);
    this.backendApi = new BackendApi(this.config);
    this.editorApi = window.EditorApi ? new EditorApi(this.config) : null;
    this.videoEditor = window.VideoEditorModal ? new VideoEditorModal(this) : null;

    if (window.ShortcutsManager) {
      this.shortcuts = new ShortcutsManager(this);
      this.shortcuts.attach();
    }

    // Clean up any legacy floating toolbars
    const oldToolbar = document.getElementById("ist-viewer-toolbar");
    if (oldToolbar) oldToolbar.remove();

    // Set up mutation observer to detect route changes & modal opens
    this._setupObserver();

    // Secondary periodic poll (every 600ms) to guarantee injection even during async renders
    if (this.pollInterval) clearInterval(this.pollInterval);
    this.pollInterval = setInterval(() => this.renderAll(), 600);

    // Listen for storage changes to hot-reload config
    chrome.storage.onChanged.addListener((changes) => {
      if (changes.config) {
        this.config = changes.config.newValue;
        if (this.immichApi) this.immichApi.config = this.config;
        if (this.backendApi) this.backendApi.config = this.config;
        if (this.editorApi) this.editorApi.config = this.config;
        this.renderAll();
      }
    });

    console.log("🚀 [Immich Static Companion] Active and monitoring for [data-testid='asset-viewer-navbar-actions'].");
    this.renderAll();
  }

  _setupObserver() {
    let debounceTimer = null;
    let rafId = null;

    this.observer = new MutationObserver(() => {
      // URL changes
      if (location.href !== this.lastUrl) {
        this.lastUrl = location.href;
        if (debounceTimer) clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => this.renderAll(), 80);
        return;
      }

      // Throttled DOM updates
      if (!rafId) {
        rafId = requestAnimationFrame(() => {
          rafId = null;
          this.renderAll();
        });
      }
    });

    this.observer.observe(document.body || document.documentElement, {
      childList: true,
      subtree: true,
      attributes: false,
    });
  }

  isAssetViewerOpen() {
    return !!document.querySelector('[data-testid="asset-viewer-navbar-actions"]');
  }

  getCurrentAssetId() {
    if (!this.isAssetViewerOpen()) return null;

    // 1. From URL pathname /photos/<uuid>
    const match = location.pathname.match(/\/photos\/([a-zA-Z0-9-]+)/);
    if (match && match[1]) return match[1];

    // 2. From URL pathname /albums/<albumId>/photos/<assetId>
    const albumMatch = location.pathname.match(/\/albums\/[a-zA-Z0-9-]+\/photos\/([a-zA-Z0-9-]+)/);
    if (albumMatch && albumMatch[1]) return albumMatch[1];

    // 3. From URL query param ?assetId=<id> or ?id=<id>
    try {
      const searchParams = new URLSearchParams(location.search);
      const assetIdParam = searchParams.get("assetId") || searchParams.get("id");
      if (assetIdParam && /^[a-zA-Z0-9-]+$/.test(assetIdParam)) return assetIdParam;
    } catch (_) {}

    // 4. From Download link directly inside asset-viewer-navbar-actions
    const navbarDl = document.querySelector('[data-testid="asset-viewer-navbar-actions"] a[href*="/api/assets/"]');
    if (navbarDl) {
      const href = navbarDl.getAttribute("href") || "";
      const dlMatch = href.match(/\/api\/assets\/([a-zA-Z0-9-]+)/);
      if (dlMatch && dlMatch[1]) return dlMatch[1];
    }

    // 5. From active video element on screen
    const mediaEl = document.querySelector('video[src*="/api/assets/"], video source[src*="/api/assets/"]');
    if (mediaEl) {
      const src = mediaEl.currentSrc || mediaEl.src || mediaEl.getAttribute("src") || "";
      const srcMatch = src.match(/\/api\/assets\/([a-zA-Z0-9-]+)/);
      if (srcMatch && srcMatch[1]) return srcMatch[1];
    }

    // 6. From any download link on page (href="/api/assets/<id>/original")
    const downloadLink = document.querySelector('a[href*="/api/assets/"]');
    if (downloadLink) {
      const href = downloadLink.getAttribute("href") || "";
      const dlMatch = href.match(/\/api\/assets\/([a-zA-Z0-9-]+)/);
      if (dlMatch && dlMatch[1]) return dlMatch[1];
    }

    // 7. From any element with data-asset-id
    const dataAsset = document.querySelector("[data-asset-id]");
    if (dataAsset && dataAsset.dataset.assetId) return dataAsset.dataset.assetId;

    return null;
  }

  _findActiveVideo() {
    const videos = document.querySelectorAll("video, hls-video");
    for (const v of videos) {
      const rect = v.getBoundingClientRect();
      if (rect.width > 100 && rect.height > 100 && rect.top < window.innerHeight && rect.bottom > 0) {
        return v;
      }
    }
    return null;
  }

  renderAll() {
    // If asset viewer is NOT open (e.g. user is on /albums or main gallery), clean up all injected UI!
    if (!this.isAssetViewerOpen()) {
      const topActions = document.getElementById("ist-top-actions");
      if (topActions) topActions.remove();

      const oldSidebarCard = document.getElementById("ist-sidebar-pinned-albums");
      if (oldSidebarCard) oldSidebarCard.remove();

      const dropdown = document.getElementById("ist-album-dropdown-container");
      if (dropdown) dropdown.remove();

      document.querySelectorAll(".ist-album-remove-btn").forEach((b) => b.remove());
      return;
    }

    // Asset viewer is open: inject top navbar buttons & sidebar additions
    this._injectTopActionButtons();
    this._injectAlbumDropdown();
    this._checkSidebarAlbumChips();
  }

  // ─────────────────────────────────────────────
  // 1. TOP ACTION BAR INTEGRATION ([data-testid="asset-viewer-navbar-actions"])
  // ─────────────────────────────────────────────

  _injectTopActionButtons() {
    const container = document.querySelector('[data-testid="asset-viewer-navbar-actions"]');
    if (!container) {
      const existing = document.getElementById("ist-top-actions");
      if (existing) existing.remove();
      return;
    }

    let group = document.getElementById("ist-top-actions");

    // Strictly check if current active asset is a video
    const video = this._findActiveVideo();
    if (!video) {
      // Current asset is NOT a video (e.g. photo/image) -> hide extract buttons completely!
      if (group) group.style.display = "none";
      return;
    }

    if (!group) {
      group = document.createElement("div");
      group.id = "ist-top-actions";
      group.className = "ist-top-group";

      // 1. Camera button: Extract Frame (Exact paused timestamp)
      const extractBtn = document.createElement("button");
      extractBtn.id = "ist-btn-extract-exact";
      extractBtn.className = "ist-top-btn";
      extractBtn.type = "button";
      extractBtn.title = "Extract Frame (Paused Position)";
      extractBtn.setAttribute("aria-label", "Extract Frame");
      extractBtn.innerHTML = `
        <svg class="ist-top-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3z"/>
          <circle cx="12" cy="13" r="3"/>
        </svg>
      `;
      extractBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        this.extractCurrentFrame("exact", extractBtn);
      });

      // 2. Sparkles button: Smart Sharp Frame (±0.5s scan)
      const sharpBtn = document.createElement("button");
      sharpBtn.id = "ist-btn-extract-sharp";
      sharpBtn.className = "ist-top-btn";
      sharpBtn.type = "button";
      sharpBtn.title = "Extract Sharpest Frame (±0.5s scan)";
      sharpBtn.setAttribute("aria-label", "Extract Sharpest Frame");
      sharpBtn.innerHTML = `
        <svg class="ist-top-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3L12 3z"/>
          <path d="M5 3v4M3 5h4M19 17v4M17 19h4"/>
        </svg>
      `;
      sharpBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        this.extractCurrentFrame("smart_sharp", sharpBtn);
      });

      // 3. Scissors button: Open Video Editor
      const editBtn = document.createElement("button");
      editBtn.id = "ist-btn-edit-video";
      editBtn.className = "ist-top-btn";
      editBtn.type = "button";
      editBtn.title = "Edit Video (Rotate, Crop, Trim)";
      editBtn.setAttribute("aria-label", "Edit Video");
      editBtn.innerHTML = `
        <svg class="ist-top-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="6" cy="6" r="3"/>
          <circle cx="6" cy="18" r="3"/>
          <line x1="20" y1="4" x2="8.12" y2="15.88"/>
          <line x1="14.47" y1="14.48" x2="20" y2="20"/>
          <line x1="8.12" y1="8.12" x2="12" y2="12"/>
        </svg>
      `;
      editBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        this.openVideoEditor();
      });

      group.appendChild(extractBtn);
      group.appendChild(sharpBtn);
      group.appendChild(editBtn);
      console.log("✨ [Immich Static Companion] Created action buttons for [data-testid='asset-viewer-navbar-actions']");
    }

    // Find the ideal insertion point inside [data-testid="asset-viewer-navbar-actions"]
    // Target: right next to Download or Info icon
    let refChild = null;
    const dlOrInfo = container.querySelector(
      'button[aria-label*="download" i], a[download], a[aria-label*="download" i], button[aria-label*="info" i], [title*="download" i], [title*="info" i]'
    );

    if (dlOrInfo) {
      // Ascend to the direct child of container in case the button is nested in a tooltip/wrapper
      let curr = dlOrInfo;
      while (curr && curr.parentElement !== container) {
        curr = curr.parentElement;
      }
      refChild = curr;
    }

    if (!refChild) {
      refChild = container.children.length > 1 ? container.children[1] : container.firstElementChild;
    }

    // Ensure group is mounted inside container at refChild position
    if (group.parentElement !== container) {
      if (refChild && refChild.parentElement === container && refChild !== group) {
        container.insertBefore(group, refChild);
      } else {
        container.appendChild(group);
      }
    }

    group.style.display = "inline-flex";
  }

  openVideoEditor() {
    if (!this.videoEditor || !this.editorApi) {
      window.toast.show({
        message: "Video Editor module is not loaded. Reload the extension.",
        type: "error",
      });
      return;
    }
    const video = this._findActiveVideo();
    const assetId = this.getCurrentAssetId();
    if (!assetId) {
      window.toast.show({
        message: "Could not identify current asset ID.",
        type: "error",
      });
      return;
    }
    this.videoEditor.open(assetId, video);
  }

  // ─────────────────────────────────────────────
  // 2. FRAME EXTRACTION WORKFLOW
  // ─────────────────────────────────────────────

  async extractCurrentFrame(mode = "exact", sourceBtn = null) {
    const video = this._findActiveVideo();
    if (!video) {
      window.toast.show({
        message: "No active video found on screen. Open a video to extract still frames.",
        type: "error",
      });
      return;
    }

    let assetId = this.getCurrentAssetId();
    if (!assetId) {
      window.toast.show({
        message: "Could not identify current asset ID. Please ensure the asset is open.",
        type: "error",
      });
      return;
    }

    const timestamp = video.currentTime || 0.0;

    // Loading spinner on button
    let originalHtml = "";
    if (sourceBtn) {
      originalHtml = sourceBtn.innerHTML;
      sourceBtn.disabled = true;
      sourceBtn.innerHTML = `
        <svg class="ist-top-icon ist-spin" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="12" cy="12" r="10" stroke-opacity="0.25"></circle>
          <path d="M12 2a10 10 0 0 1 10 10" stroke-linecap="round"></path>
        </svg>
      `;
    }

    const toastLoading = window.toast.show({
      message: mode === "smart_sharp"
        ? `Scanning for sharpest frame near ${timestamp.toFixed(2)}s...`
        : `Extracting 4K original frame at ${timestamp.toFixed(2)}s...`,
      type: "loading",
      duration: 0,
    });

    try {
      const res = await this.backendApi.extractFrame({
        assetId,
        timestamp,
        mode,
        window_s: 0.5,
        format: this.config?.extractFormat || "jpg",
        quality: this.config?.extractQuality || 95,
        upload_to_immich: this.config?.actionUpload || false,
        target_album_id: this.config?.uploadAlbumId || null,
      });

      if (toastLoading && toastLoading._dismiss) toastLoading._dismiss();

      if (res && res.status === "ok") {
        if (this.config?.actionDownload && res.image_data) {
          const ext = this.config?.extractFormat || "jpg";
          const fn = `${res.original_file_name ? res.original_file_name.replace(/\.[^/.]+$/, "") : "frame"}_${Math.round(res.timestamp_s * 1000)}.${ext}`;
          chrome.runtime.sendMessage({
            type: "DOWNLOAD_IMAGE",
            dataUrl: res.image_data,
            filename: fn,
          });
        }

        let msg = `Extracted at ${res.timestamp_s}s`;
        if (res.sharpness) msg += ` (Sharpness: ${res.sharpness})`;
        if (res.uploaded_asset && res.uploaded_asset.id) msg += " & uploaded to Immich";

        window.toast.show({
          message: msg,
          type: "success",
          duration: 4500,
        });
      } else {
        throw new Error(res?.error || "Unknown extraction error");
      }
    } catch (err) {
      if (toastLoading && toastLoading._dismiss) toastLoading._dismiss();
      console.error("Frame extraction error:", err);
      window.toast.show({
        message: `Extraction failed: ${err.message}`,
        type: "error",
        duration: 5000,
      });
    } finally {
      if (sourceBtn && originalHtml) {
        sourceBtn.disabled = false;
        sourceBtn.innerHTML = originalHtml;
      }
    }
  }

  // ─────────────────────────────────────────────
  // 3. RIGHT SIDEBAR "ADD TO ALBUM" SECTION
  // ─────────────────────────────────────────────

  _findInfoSidebar() {
    if (!this.isAssetViewerOpen()) {
      const existing = document.getElementById("ist-sidebar-pinned-albums");
      if (existing) existing.remove();
      return null;
    }

    const directCandidates = [
      document.querySelector('[data-testid="asset-info"]'),
      document.querySelector('[data-testid="info-panel"]'),
      document.getElementById("asset-info"),
      document.querySelector(".asset-info"),
      document.querySelector(".info-panel"),
    ];

    for (const el of directCandidates) {
      if (el) {
        const rect = el.getBoundingClientRect();
        // Info sidebar is on the right half of the screen
        if (rect.width > 120 && rect.right >= window.innerWidth * 0.45) return el;
      }
    }

    // Search only for drawers docked on the right side of the screen (never match left main menu)
    const drawers = document.querySelectorAll("aside, [role='complementary'], div");
    for (const el of drawers) {
      const rect = el.getBoundingClientRect();
      if (
        rect.right >= window.innerWidth - 20 &&
        rect.left >= window.innerWidth * 0.45 &&
        rect.width >= 200 &&
        rect.width <= 650 &&
        rect.height > 300
      ) {
        const text = (el.textContent || "").toLowerCase();
        if (
          text.includes("album") ||
          text.includes("detail") ||
          text.includes("info") ||
          text.includes("description") ||
          text.includes("metadata")
        ) {
          return el;
        }
      }
    }

    return null;
  }

  _findInfoHeaderRow() {
    // 1. Target the exact HTML structure provided by user:
    // <section class="relative p-2"><div class="flex place-items-center gap-2"><button ... aria-label="Close">...</button> <p ...>Info</p></div>
    const pElements = document.querySelectorAll("p, span, h2, h3");
    for (const p of pElements) {
      if ((p.textContent || "").trim() === "Info") {
        const parent = p.parentElement;
        if (
          parent &&
          (parent.classList.contains("place-items-center") ||
            parent.classList.contains("items-center") ||
            parent.closest(".relative.p-2") ||
            parent.closest("aside"))
        ) {
          const rect = parent.getBoundingClientRect();
          if (rect.right > window.innerWidth * 0.45) {
            return { headerRow: parent, infoEl: p };
          }
        }
      }
    }

    // 2. Search by close button in right-side drawer
    const closeBtns = document.querySelectorAll('button[aria-label="Close"], button[title="Close"]');
    for (const b of closeBtns) {
      const rect = b.getBoundingClientRect();
      if (rect.right > window.innerWidth * 0.45) {
        const parent = b.parentElement;
        if (parent) {
          const infoEl = Array.from(parent.children).find((c) => (c.textContent || "").trim() === "Info") || b;
          return { headerRow: parent, infoEl };
        }
      }
    }

    return null;
  }

  _getAssetAlbumIds(assetId) {
    if (!assetId) return new Set();

    if (!this.assetAlbumCache) {
      this.assetAlbumCache = new Map();
    }

    let albumIds = this.assetAlbumCache.get(assetId);
    if (!albumIds) {
      albumIds = new Set();
      this.assetAlbumCache.set(assetId, albumIds);
    }

    // Inspect ONLY the Info drawer's specific "Albums" section (never query page globally)
    const infoSidebar = this._findInfoSidebar();
    if (infoSidebar) {
      const headers = Array.from(infoSidebar.querySelectorAll("h1, h2, h3, h4, h5, p, span, div")).filter((el) => {
        if (el.closest("#ist-album-dropdown-container")) return false;
        const txt = (el.textContent || "").trim().toUpperCase();
        return txt === "ALBUMS" || txt === "ALBUM";
      });

      for (const h of headers) {
        const sec = h.closest("section, div");
        if (sec && !sec.closest("#ist-album-dropdown-container")) {
          const links = sec.querySelectorAll('a[href*="/albums/"]');
          links.forEach((a) => {
            if (a.closest("#ist-album-dropdown-container")) return;
            const href = a.getAttribute("href") || "";
            const m = href.match(/\/albums\/([a-zA-Z0-9-]+)/);
            if (m && m[1]) {
              albumIds.add(m[1]);
            }
          });
        }
      }
    }

    return albumIds;
  }

  _injectAlbumDropdown() {
    // 1. Remove legacy card if present
    const oldCard = document.getElementById("ist-sidebar-pinned-albums");
    if (oldCard) oldCard.remove();

    // 2. Locate the Info drawer header row right next to the Info text
    const target = this._findInfoHeaderRow();
    if (!target) {
      const existing = document.getElementById("ist-album-dropdown-container");
      if (existing) existing.remove();
      return;
    }

    const { headerRow, infoEl } = target;
    let container = document.getElementById("ist-album-dropdown-container");

    if (!container) {
      container = document.createElement("div");
      container.id = "ist-album-dropdown-container";
      container.className = "ist-album-dropdown-container";

      const triggerBtn = document.createElement("button");
      triggerBtn.id = "ist-album-dropdown-trigger";
      triggerBtn.className = "ist-album-dropdown-trigger";
      triggerBtn.type = "button";
      triggerBtn.setAttribute("aria-label", "Add to Album");
      triggerBtn.title = "Add to Album (Hover for list, Hotkeys 1–9)";
      triggerBtn.innerHTML = `
        <svg class="ist-dropdown-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M19 11H5m14 0a2 2 0 012 2v6a2 2 0 01-2 2H5a2 2 0 01-2-2v-6a2 2 0 012-2m14 0V9a2 2 0 00-2-2M5 11V9a2 2 0 012-2m0 0V5a2 2 0 012-2h6a2 2 0 012 2v2M7 7h10"/>
          <line x1="12" y1="13" x2="12" y2="17"/>
          <line x1="10" y1="15" x2="14" y2="15"/>
        </svg>
        <span>+ Album</span>
        <svg class="ist-dropdown-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="m6 9 6 6 6-6"/>
        </svg>
      `;

      // Allow click toggle as well as hover
      triggerBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        container.classList.toggle("ist-open");
      });

      const menu = document.createElement("div");
      menu.id = "ist-album-dropdown-menu";
      menu.className = "ist-album-dropdown-menu";

      container.appendChild(triggerBtn);
      container.appendChild(menu);

      // Close dropdown when clicking outside
      document.addEventListener("click", (e) => {
        if (!container.contains(e.target)) {
          container.classList.remove("ist-open");
        }
      });
    }

    // Ensure container sits inside headerRow right next to infoEl
    if (container.parentElement !== headerRow) {
      if (infoEl && infoEl.parentElement === headerRow) {
        headerRow.insertBefore(container, infoEl.nextSibling);
      } else {
        headerRow.appendChild(container);
      }
    }

    // Render / update menu items
    const menu = container.querySelector("#ist-album-dropdown-menu");
    if (menu) {
      this._renderAlbumDropdownMenu(menu);
    }
  }

  _renderAlbumDropdownMenu(menu) {
    const assetId = this.getCurrentAssetId();
    const currentAlbumIds = this._getAssetAlbumIds(assetId);
    const pinned = this.config?.pinnedAlbums || [];

    let html = `
      <div class="ist-dropdown-header">
        <span>Quick Add to Album</span>
        <span>Keys 1–9</span>
      </div>
    `;

    if (pinned.length === 0) {
      html += `
        <div class="ist-dropdown-empty">
          <span>No pinned albums configured.</span>
          <button type="button" class="ist-dropdown-settings-link" id="ist-btn-open-settings">Open Settings &rarr;</button>
        </div>
      `;
      menu.innerHTML = html;
      const btn = menu.querySelector("#ist-btn-open-settings");
      if (btn) {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          chrome.runtime.openOptionsPage();
        });
      }
      return;
    }

    html += `<div class="ist-dropdown-list"></div>`;
    html += `
      <div class="ist-dropdown-footer">
        <button type="button" class="ist-dropdown-settings-link" id="ist-btn-open-settings">⚙ Manage Pinned Albums</button>
      </div>
    `;
    menu.innerHTML = html;

    const btnSettings = menu.querySelector("#ist-btn-open-settings");
    if (btnSettings) {
      btnSettings.addEventListener("click", (e) => {
        e.stopPropagation();
        chrome.runtime.openOptionsPage();
      });
    }

    const list = menu.querySelector(".ist-dropdown-list");
    pinned.forEach((album, idx) => {
      const isInAlbum = currentAlbumIds.has(album.id);
      const item = document.createElement("button");
      item.type = "button";
      item.className = `ist-dropdown-item ${isInAlbum ? "ist-in-album" : ""}`;
      item.title = isInAlbum
        ? `In '${album.name}' (Click to remove)`
        : `Add to '${album.name}' (Hotkey: ${idx + 1})`;

      item.innerHTML = `
        <span class="ist-dropdown-num">${idx + 1}</span>
        <span class="ist-dropdown-name">${ToastManager.escapeHtml(album.name)}</span>
        <span class="ist-dropdown-badge">${isInAlbum ? "✓" : "+"}</span>
      `;

      item.addEventListener("click", (e) => {
        e.stopPropagation();
        if (isInAlbum) {
          this.removeAssetFromAlbum(album.id, album.name);
        } else {
          this.addCurrentAssetToAlbum(album.id, album.name);
        }
      });

      list.appendChild(item);
    });
  }

  // ─────────────────────────────────────────────
  // 4. ALBUM OPERATIONS (ADD / REMOVE / UNDO)
  // ─────────────────────────────────────────────

  async addCurrentAssetToAlbum(albumId, albumName) {
    const assetId = this.getCurrentAssetId();
    if (!assetId) return;

    try {
      await this.immichApi.addAssetsToAlbum(albumId, [assetId]);

      if (!this.assetAlbumCache) this.assetAlbumCache = new Map();
      if (!this.assetAlbumCache.has(assetId)) {
        this.assetAlbumCache.set(assetId, new Set());
      }
      this.assetAlbumCache.get(assetId).add(albumId);

      const safeAlbumName = ToastManager.escapeHtml(albumName);
      window.toast.show({
        message: `Added to <strong>${safeAlbumName}</strong>`,
        isHtml: true,
        type: "success",
        duration: 4500,
        onUndo: async () => {
          await this.immichApi.removeAssetsFromAlbum(albumId, [assetId]);
          if (this.assetAlbumCache && this.assetAlbumCache.has(assetId)) {
            this.assetAlbumCache.get(assetId).delete(albumId);
          }
          this._injectAlbumDropdown();
        },
      });

      this._injectAlbumDropdown();
    } catch (err) {
      window.toast.show({
        message: `Failed to add to '${albumName}': ${err.message}`,
        type: "error",
      });
    }
  }

  async removeAssetFromAlbum(albumId, albumName, chipElement = null) {
    const assetId = this.getCurrentAssetId();
    if (!assetId) return;

    if (chipElement) {
      chipElement.style.opacity = "0.3";
      chipElement.style.pointerEvents = "none";
    }

    try {
      await this.immichApi.removeAssetsFromAlbum(albumId, [assetId]);

      if (this.assetAlbumCache && this.assetAlbumCache.has(assetId)) {
        this.assetAlbumCache.get(assetId).delete(albumId);
      }

      if (chipElement) {
        chipElement.style.transition = "all 0.2s ease";
        chipElement.style.transform = "scale(0.8)";
        chipElement.style.opacity = "0";
        setTimeout(() => {
          if (chipElement) chipElement.style.display = "none";
        }, 200);
      }

      const safeAlbumName = ToastManager.escapeHtml(albumName);
      window.toast.show({
        message: `Removed from <strong>${safeAlbumName}</strong>`,
        isHtml: true,
        type: "info",
        duration: 5000,
        onUndo: async () => {
          await this.immichApi.addAssetsToAlbum(albumId, [assetId]);
          if (!this.assetAlbumCache) this.assetAlbumCache = new Map();
          if (!this.assetAlbumCache.has(assetId)) {
            this.assetAlbumCache.set(assetId, new Set());
          }
          this.assetAlbumCache.get(assetId).add(albumId);

          if (chipElement) {
            chipElement.style.display = "";
            chipElement.style.pointerEvents = "auto";
            requestAnimationFrame(() => {
              chipElement.style.transform = "scale(1)";
              chipElement.style.opacity = "1";
            });
          }
          this._injectAlbumDropdown();
        },
      });

      this._injectAlbumDropdown();
    } catch (err) {
      if (chipElement) {
        chipElement.style.opacity = "1";
        chipElement.style.pointerEvents = "auto";
      }
      window.toast.show({
        message: `Failed to remove from '${albumName}': ${err.message}`,
        type: "error",
      });
    }
  }

  // ─────────────────────────────────────────────
  // 5. SIDEBAR "×" ALBUM REMOVE INJECTION
  // ─────────────────────────────────────────────

  _checkSidebarAlbumChips() {
    if (!this.config?.enableSidebarRemove) return;

    const sidebar = this._findInfoSidebar();
    if (!sidebar) {
      document.querySelectorAll(".ist-album-remove-btn").forEach((b) => b.remove());
      return;
    }

    // Strictly search only within the info sidebar drawer
    const albumLinks = sidebar.querySelectorAll('a[href*="/albums/"]');
    albumLinks.forEach((link) => {
      // Do not attach remove button to our own pinned album widget buttons
      if (link.closest("#ist-sidebar-pinned-albums") || link.closest("#ist-album-dropdown-container")) return;

      if (link.querySelector(".ist-album-remove-btn")) return;

      const href = link.getAttribute("href") || "";
      const match = href.match(/\/albums\/([a-zA-Z0-9-]+)/);
      if (!match || !match[1]) return;

      const albumId = match[1];
      const albumName = link.innerText.trim() || "Album";

      link.classList.add("ist-album-chip");

      const removeBtn = document.createElement("button");
      removeBtn.className = "ist-album-remove-btn";
      removeBtn.title = `Remove from '${albumName}'`;
      removeBtn.innerHTML = `&times;`;

      removeBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        this.removeAssetFromAlbum(albumId, albumName, link);
      });

      link.appendChild(removeBtn);
    });
  }
}

// Instantiate and start app
if (typeof window !== "undefined") {
  window.immichCompanion = new ImmichCompanionApp();
  window.immichCompanion.init();
}
