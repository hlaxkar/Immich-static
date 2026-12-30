/**
 * Immich Static Companion — Keyboard Shortcuts Engine
 * Handles frame-by-frame scrubbing (',' and '.'), previous/next navigation ('a' and 'd'),
 * slideshow video loop toggle ('r'), and number hotkeys ('1'-'9') for pinned albums.
 */

class ShortcutsManager {
  constructor(contentApp) {
    this.app = contentApp;
    this.boundHandler = this._handleKeyDown.bind(this);
    this.enabled = true;
    this.scrubToastTimer = null;
    this.activeScrubToast = null;
    this._loopedVideo = null;
    this._boundClearLoop = () => this._clearVideoLoop();
  }

  attach() {
    window.addEventListener("keydown", this.boundHandler, true);
  }

  detach() {
    window.removeEventListener("keydown", this.boundHandler, true);
    this._clearVideoLoop();
  }

  _isInputActive(target) {
    if (!target) return false;
    const tag = target.tagName ? target.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    if (target.isContentEditable) return true;
    return false;
  }

  _findActiveVideo() {
    // 1. Search inside active viewer / slideshow / modal first
    const modal = document.querySelector('#immich-asset-viewer, [data-testid="viewer-content"], [role="dialog"], .immich-viewer, [data-viewer-container]');
    if (modal) {
      const v = modal.querySelector("video, hls-video");
      if (v) return v;
    }

    // 2. Fallback to any visible video on screen
    const videos = document.querySelectorAll("video, hls-video");
    for (const v of videos) {
      if (v.offsetParent !== null && !v.classList.contains("thumbnail-preview")) {
        return v;
      }
    }
    return null;
  }

  _hasOpenDialog() {
    return !!document.querySelector('[role="dialog"], dialog[open]');
  }

  _clearVideoLoop() {
    if (!this._loopedVideo) return;
    try {
      this._loopedVideo.removeEventListener("emptied", this._boundClearLoop);
      this._loopedVideo.loop = false;
    } catch (_) {}
    this._loopedVideo = null;
  }

  _toggleVideoLoop(video) {
    if (this._loopedVideo && this._loopedVideo !== video) {
      this._clearVideoLoop();
    }

    const enable = !video.loop;
    if (enable) {
      video.loop = true;
      this._loopedVideo = video;
      video.addEventListener("emptied", this._boundClearLoop, { once: true });
      if (video.ended || (video.paused && video.duration && video.currentTime >= video.duration - 0.1)) {
        const p = video.play?.();
        if (p && typeof p.catch === "function") p.catch(() => {});
      }
      this._showFeedbackToast("Loop: ON (current video)");
    } else {
      video.removeEventListener("emptied", this._boundClearLoop);
      video.loop = false;
      this._loopedVideo = null;
      this._showFeedbackToast("Loop: OFF");
    }
  }

  _showFeedbackToast(message) {
    // Debounce / update toast so rapid tapping doesn't spawn dozens of popups
    if (this.activeScrubToast && this.activeScrubToast._dismiss) {
      this.activeScrubToast._dismiss();
    }
    if (window.toast) {
      this.activeScrubToast = window.toast.show({
        message,
        type: "info",
        duration: 900,
      });
    }
  }

  _isSlideshowOpen() {
    return (
      !this.app.isAssetViewerOpen() &&
      !document.querySelector('[data-testid="detail-panel"]') &&
      (!!document.getElementById("immich-asset-viewer") ||
        !!document.querySelector('[data-testid="viewer-content"]'))
    );
  }

  _isAssetViewerOrSlideshowOpen() {
    return this.app.isAssetViewerOpen() || this._isSlideshowOpen();
  }

  _dispatchArrowKey(key) {
    const keyCode = key === "ArrowLeft" ? 37 : 39;
    const event = new KeyboardEvent("keydown", {
      key,
      code: key,
      keyCode,
      which: keyCode,
      bubbles: true,
      cancelable: true,
    });
    const target = document.getElementById("immich-asset-viewer") || document.body || document;
    target.dispatchEvent(event);
  }

  _handleKeyDown(e) {
    if (!this.enabled || this.app.config?.enableHotkeys === false) return;
    if (this.app.videoEditor?.isOpen) return;
    if (this._isInputActive(e.target)) return;
    if (e.ctrlKey || e.altKey || e.metaKey) return;

    // Drop stale detached reference if Immich unmounted the previous <video>
    if (this._loopedVideo && this._loopedVideo.isConnected === false) {
      this._clearVideoLoop();
    }

    // Do not intercept keys while a modal dialog (e.g. SlideshowSettingsModal) is open
    if (this._hasOpenDialog()) return;

    const key = (e.key || "").toLowerCase();

    // Clear single-video loop if the user navigates away or exits via arrow keys / Escape
    if (this._loopedVideo && (e.key === "ArrowLeft" || e.key === "ArrowRight" || e.key === "Escape")) {
      this._clearVideoLoop();
      return;
    }

    // 1. Previous / Next Navigation ('a' / 'd' -> ArrowLeft / ArrowRight)
    // Works in both normal viewer and slideshow mode (where asset-viewer-navbar-actions is unmounted).
    if (!e.shiftKey && this._isAssetViewerOrSlideshowOpen()) {
      if (key === "a" || key === "d") {
        e.preventDefault();
        e.stopPropagation();
        this._clearVideoLoop();
        this._dispatchArrowKey(key === "a" ? "ArrowLeft" : "ArrowRight");
        return;
      }

      // Slideshow-only: toggle looping for the current video ('r')
      if (key === "r" && this._isSlideshowOpen()) {
        const video = this._findActiveVideo();
        if (video && document.body.contains(video)) {
          e.preventDefault();
          e.stopPropagation();
          this._toggleVideoLoop(video);
          return;
        }
      }
    }

    if (!this.app.isAssetViewerOpen()) return;

    // 2. Frame Stepper Hotkeys for active video
    const video = this._findActiveVideo();
    if (video && document.body.contains(video)) {
      const fps = 30.0;
      const singleFrameDelta = 1.0 / fps;
      const bigJumpDelta = 1.0;

      if (e.key === "," || e.key === "<") {
        e.preventDefault();
        e.stopPropagation();
        if (!video.paused) video.pause();
        const delta = e.shiftKey ? bigJumpDelta : singleFrameDelta;
        video.currentTime = Math.max(0, video.currentTime - delta);
        this._showFeedbackToast(`Scrub: -${e.shiftKey ? "1.0s" : "1 frame"} (${video.currentTime.toFixed(3)}s)`);
        return;
      }

      if (e.key === "." || e.key === ">") {
        e.preventDefault();
        e.stopPropagation();
        if (!video.paused) video.pause();
        const delta = e.shiftKey ? bigJumpDelta : singleFrameDelta;
        video.currentTime = Math.min(video.duration || 99999, video.currentTime + delta);
        this._showFeedbackToast(`Scrub: +${e.shiftKey ? "1.0s" : "1 frame"} (${video.currentTime.toFixed(3)}s)`);
        return;
      }
    }

    // 3. Number Hotkeys '1' - '9' for Pinned Albums
    const num = parseInt(e.key, 10);
    if (!isNaN(num) && num >= 1 && num <= 9) {
      const pinned = this.app.config?.pinnedAlbums || [];
      const albumIndex = num - 1;
      if (albumIndex < pinned.length) {
        const targetAlbum = pinned[albumIndex];
        const currentAssetId = this.app.getCurrentAssetId();
        if (currentAssetId && targetAlbum) {
          e.preventDefault();
          e.stopPropagation();
          const currentAlbumIds = this.app._getAssetAlbumIds(currentAssetId);
          if (currentAlbumIds.has(targetAlbum.id)) {
            this.app.removeAssetFromAlbum(targetAlbum.id, targetAlbum.name);
          } else {
            this.app.addCurrentAssetToAlbum(targetAlbum.id, targetAlbum.name);
          }
        }
      }
    }
  }
}

if (typeof window !== "undefined") {
  window.ShortcutsManager = ShortcutsManager;
}
