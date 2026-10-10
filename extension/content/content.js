/**
 * Immich Static Companion — Content Script Coordinator
 * Injects UI elements into Immich Web UI:
 * 1. Video frame extraction buttons (Exact seek & Smart Sharp)
 * 2. Pinned album quick-add bar
 * 3. Sidebar album chips "×" removal buttons
 */

class ImmichCompanionApp {
  constructor() {
    this.config = null;
    this.immichApi = null;
    this.backendApi = null;
    this.shortcuts = null;
    this.currentAssetId = null;
    this.observer = null;
    this.lastUrl = location.href;
    this.injectedToolbar = null;
    this.isActivated = false;
  }

  async init() {
    // Read local configuration with fallback to sync storage
    const localRes = await chrome.storage.local.get(["config"]);
    if (localRes.config) {
      this.config = localRes.config;
    } else {
      const syncRes = await chrome.storage.sync.get(["config"]);
      this.config = syncRes.config || {};
    }

    // Origin & Instance Gatekeeper: Verify if this tab is an Immich instance
    if (!this._isImmichInstance()) {
      // Listen for storage changes in case user sets this URL in options
      chrome.storage.onChanged.addListener((changes) => {
        if (changes.config && this._isImmichInstance()) {
          this._activate();
        }
      });
      return;
    }

    this._activate();
  }

  _isImmichInstance() {
    if (this.config?.immichUrl) {
      try {
        const targetOrigin = new URL(this.config.immichUrl).origin;
        if (location.origin === targetOrigin) return true;
      } catch (_) {}
    }

    // Heuristics for self-hosted instances / custom ports
    if (document.querySelector('meta[name="application-name"][content="Immich"]')) return true;
    if (document.querySelector('link[rel*="icon"][href*="immich"]')) return true;
    if (document.title && document.title.toLowerCase().includes("immich")) return true;
    return false;
  }

  _activate() {
    if (this.isActivated) return;
    this.isActivated = true;

    this.immichApi = new ImmichApi(this.config);
    this.backendApi = new BackendApi(this.config);

    if (window.ShortcutsManager) {
      this.shortcuts = new ShortcutsManager(this);
      this.shortcuts.attach();
    }

    // Set up throttled mutation observer to detect route changes & modal opens
    this._setupObserver();

    // Listen for storage changes to hot-reload config
    chrome.storage.onChanged.addListener((changes) => {
      if (changes.config) {
        this.config = changes.config.newValue;
        if (this.immichApi) this.immichApi.config = this.config;
        if (this.backendApi) this.backendApi.config = this.config;
        this._rebuildToolbar();
      }
    });

    console.log("📸 Immich Static Companion active on Immich instance.");
    this.renderAll();
  }

  _setupObserver() {
    let debounceTimer = null;
    let rafId = null;

    this.observer = new MutationObserver(() => {
      // Route / URL changes
      if (location.href !== this.lastUrl) {
        this.lastUrl = location.href;
        if (debounceTimer) clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => this.renderAll(), 150);
        return;
      }

      // Throttled DOM updates via requestAnimationFrame to avoid scrolling jank
      if (!rafId) {
        rafId = requestAnimationFrame(() => {
          rafId = null;
          this._checkSidebarAlbumChips();
          this._checkViewerVideo();
        });
      }
    });

    this.observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: false,
    });
  }

  getCurrentAssetId() {
    // 1. From URL pathname /photos/<uuid>
    const match = location.pathname.match(/\/photos\/([a-zA-Z0-9-]+)/);
    if (match && match[1]) {
      return match[1];
    }

    // 2. From URL pathname /albums/<albumId>/photos/<assetId>
    const albumMatch = location.pathname.match(/\/albums\/[a-zA-Z0-9-]+\/photos\/([a-zA-Z0-9-]+)/);
    if (albumMatch && albumMatch[1]) {
      return albumMatch[1];
    }

    // 3. From URL query param ?assetId=<id> (widely used in Immich Web modal routing)
    try {
      const searchParams = new URLSearchParams(location.search);
      const assetIdParam = searchParams.get("assetId");
      if (assetIdParam && /^[a-zA-Z0-9-]+$/.test(assetIdParam)) {
        return assetIdParam;
      }
    } catch (_) {}

    // 4. Fallback: query strictly within an open viewer dialog/modal
    const viewerModal = document.querySelector('[role="dialog"], .immich-viewer, [data-viewer-container], #immich-asset-viewer');
    if (viewerModal) {
      const mediaEl = viewerModal.querySelector('img[src*="/api/assets/"], video[src*="/api/assets/"], source[src*="/api/assets/"]');
      if (mediaEl && mediaEl.src) {
        const srcMatch = mediaEl.src.match(/\/api\/assets\/([a-zA-Z0-9-]+)/);
        if (srcMatch && srcMatch[1]) return srcMatch[1];
      }
    }

    return null;
  }

  renderAll() {
    const assetId = this.getCurrentAssetId();
    this.currentAssetId = assetId;

    if (assetId) {
      this._injectViewerToolbar(assetId);
      this._checkSidebarAlbumChips();
    } else {
      this._removeViewerToolbar();
    }
  }

  _rebuildToolbar() {
    this._removeViewerToolbar();
    if (this.currentAssetId) {
      this._injectViewerToolbar(this.currentAssetId);
    }
  }

  // ─────────────────────────────────────────────
  // 1. VIEWER ACTION TOOLBAR
  // ─────────────────────────────────────────────

  _injectViewerToolbar(assetId) {
    if (document.getElementById("ist-viewer-toolbar")) {
      this._updateToolbarVisibility();
      return;
    }

    const toolbar = document.createElement("div");
    toolbar.id = "ist-viewer-toolbar";
    toolbar.className = "ist-toolbar";

    // Frame Extractor (if video is present or might be loaded)
    const extractWrap = document.createElement("div");
    extractWrap.className = "ist-toolbar-group ist-extract-group";

    const extractBtn = document.createElement("button");
    extractBtn.className = "ist-btn ist-btn-primary";
    extractBtn.title = "Extract original quality frame at current video position";
    extractBtn.innerHTML = `
      <svg class="ist-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"></path>
        <circle cx="12" cy="13" r="4"></circle>
      </svg>
      <span class="ist-btn-text">Extract Frame</span>
    `;
    extractBtn.addEventListener("click", () => this.extractCurrentFrame("exact"));

    const sharpBtn = document.createElement("button");
    sharpBtn.className = "ist-btn ist-btn-secondary";
    sharpBtn.title = "Smart Sharpness: samples ±0.5s to find the clearest, non-blurry frame";
    sharpBtn.innerHTML = `<span>✨ Sharpest</span>`;
    sharpBtn.addEventListener("click", () => this.extractCurrentFrame("smart_sharp"));

    extractWrap.appendChild(extractBtn);
    extractWrap.appendChild(sharpBtn);
    toolbar.appendChild(extractWrap);

    // Pinned Albums Quick-Add Row
    const pinned = this.config?.pinnedAlbums || [];
    if (pinned.length > 0) {
      const albumGroup = document.createElement("div");
      albumGroup.className = "ist-toolbar-group ist-albums-group";

      const label = document.createElement("span");
      label.className = "ist-group-label";
      label.textContent = "+ Album:";
      albumGroup.appendChild(label);

      pinned.forEach((album, index) => {
        const btn = document.createElement("button");
        btn.className = "ist-btn ist-btn-album";
        btn.title = `Add to '${album.name}' (Hotkey: ${index + 1})`;
        btn.innerHTML = `<span class="ist-hotkey-badge">${index + 1}</span> ${ToastManager.escapeHtml(album.name)}`;
        btn.addEventListener("click", () => this.addCurrentAssetToAlbum(album.id, album.name));
        albumGroup.appendChild(btn);
      });

      toolbar.appendChild(albumGroup);
    }

    document.body.appendChild(toolbar);
    this.injectedToolbar = toolbar;
    this._updateToolbarVisibility();
  }

  _checkViewerVideo() {
    this._updateToolbarVisibility();
  }

  _findActiveVideo() {
    const modal = document.querySelector('[role="dialog"], .immich-viewer, [data-viewer-container]');
    if (modal) {
      const v = modal.querySelector("video");
      if (v) return v;
    }
    const videos = document.querySelectorAll("video");
    for (const v of videos) {
      if (v.offsetParent !== null && !v.classList.contains("thumbnail-preview")) return v;
    }
    return null;
  }

  _updateToolbarVisibility() {
    const toolbar = document.getElementById("ist-viewer-toolbar");
    if (!toolbar) return;

    const video = this._findActiveVideo();
    const extractGroup = toolbar.querySelector(".ist-extract-group");
    if (extractGroup) {
      extractGroup.style.display = video ? "flex" : "none";
    }
  }

  _removeViewerToolbar() {
    const tb = document.getElementById("ist-viewer-toolbar");
    if (tb && tb.parentNode) {
      tb.parentNode.removeChild(tb);
    }
    this.injectedToolbar = null;
  }

  // ─────────────────────────────────────────────
  // 2. FRAME EXTRACTION WORKFLOW
  // ─────────────────────────────────────────────

  async extractCurrentFrame(mode = "exact") {
    const assetId = this.getCurrentAssetId();
    if (!assetId) {
      window.toast.show({ message: "No active video asset found", type: "error" });
      return;
    }

    const video = this._findActiveVideo();
    const timestamp = video ? video.currentTime : 0.0;

    const toastLoading = window.toast.show({
      message: mode === "smart_sharp"
        ? `Scanning for sharpest calm frame near ${timestamp.toFixed(2)}s...`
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
        // Trigger download if configured
        if (this.config?.actionDownload && res.image_data) {
          const ext = this.config?.extractFormat || "jpg";
          const fn = `${res.original_file_name ? res.original_file_name.replace(/\.[^/.]+$/, "") : "frame"}_${Math.round(res.timestamp_s * 1000)}.${ext}`;
          chrome.runtime.sendMessage({
            type: "DOWNLOAD_IMAGE",
            dataUrl: res.image_data,
            filename: fn,
          });
        }

        let msg = `Frame extracted at ${res.timestamp_s}s`;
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
    }
  }

  // ─────────────────────────────────────────────
  // 3. ALBUM OPERATIONS (ADD / REMOVE / UNDO)
  // ─────────────────────────────────────────────

  async addCurrentAssetToAlbum(albumId, albumName) {
    const assetId = this.getCurrentAssetId();
    if (!assetId) return;

    try {
      await this.immichApi.addAssetsToAlbum(albumId, [assetId]);
      const safeAlbumName = ToastManager.escapeHtml(albumName);
      window.toast.show({
        message: `Added to <strong>${safeAlbumName}</strong>`,
        isHtml: true,
        type: "success",
        duration: 4500,
        onUndo: async () => {
          await this.immichApi.removeAssetsFromAlbum(albumId, [assetId]);
        },
      });
    } catch (err) {
      window.toast.show({
        message: `Failed to add to '${albumName}': ${err.message}`,
        type: "error",
      });
    }
  }

  async removeAssetFromAlbum(albumId, albumName, chipElement) {
    const assetId = this.getCurrentAssetId();
    if (!assetId) return;

    // Visual optimistic hide
    if (chipElement) {
      chipElement.style.opacity = "0.3";
      chipElement.style.pointerEvents = "none";
    }

    try {
      await this.immichApi.removeAssetsFromAlbum(albumId, [assetId]);
      if (chipElement) {
        chipElement.style.transition = "all 0.2s ease";
        chipElement.style.transform = "scale(0.8)";
        chipElement.style.opacity = "0";
        // Hide with display: none instead of removeChild to prevent Svelte Virtual DOM crashes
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
          if (chipElement) {
            chipElement.style.display = "";
            chipElement.style.pointerEvents = "auto";
            requestAnimationFrame(() => {
              chipElement.style.transform = "scale(1)";
              chipElement.style.opacity = "1";
            });
          }
          this.renderAll();
        },
      });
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
  // 4. SIDEBAR "×" ALBUM REMOVE INJECTION
  // ─────────────────────────────────────────────

  _checkSidebarAlbumChips() {
    if (!this.config?.enableSidebarRemove) return;

    // Look for album links in sidebar: e.g. <a href="/albums/<uuid>"> or cards
    const albumLinks = document.querySelectorAll('a[href*="/albums/"]');
    albumLinks.forEach((link) => {
      // Avoid injecting into navigation links (like main left-nav sidebar or footer)
      if (link.closest("nav") || link.closest("header") || link.closest(".sidebar-nav") || link.closest("footer")) {
        return;
      }

      // Check if button already injected
      if (link.querySelector(".ist-album-remove-btn")) return;

      const href = link.getAttribute("href") || "";
      const match = href.match(/\/albums\/([a-zA-Z0-9-]+)/);
      if (!match || !match[1]) return;

      const albumId = match[1];
      const albumName = link.innerText.trim() || "Album";

      // Style link as relative container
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
