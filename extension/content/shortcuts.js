/**
 * Immich Static Companion — Keyboard Shortcuts Engine
 * Handles frame-by-frame scrubbing (',' and '.') and number hotkeys ('1'-'9') for pinned albums.
 */

class ShortcutsManager {
  constructor(contentApp) {
    this.app = contentApp;
    this.boundHandler = this._handleKeyDown.bind(this);
    this.enabled = true;
    this.scrubToastTimer = null;
    this.activeScrubToast = null;
  }

  attach() {
    window.addEventListener("keydown", this.boundHandler, true);
  }

  detach() {
    window.removeEventListener("keydown", this.boundHandler, true);
  }

  _isInputActive(target) {
    if (!target) return false;
    const tag = target.tagName ? target.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    if (target.isContentEditable) return true;
    return false;
  }

  _findActiveVideo() {
    // 1. Search inside active viewer modal first
    const modal = document.querySelector('[role="dialog"], .immich-viewer, [data-viewer-container]');
    if (modal) {
      const v = modal.querySelector("video");
      if (v) return v;
    }

    // 2. Fallback to any visible video on screen
    const videos = document.querySelectorAll("video");
    for (const v of videos) {
      if (v.offsetParent !== null && !v.classList.contains("thumbnail-preview")) {
        return v;
      }
    }
    return null;
  }

  _showScrubFeedback(message) {
    // Debounce / update scrub toast so rapid tapping doesn't spawn dozens of popups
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

  _handleKeyDown(e) {
    if (!this.enabled || !this.app.config?.enableHotkeys) return;
    if (this.app.videoEditor?.isOpen) return;
    if (!this.app.isAssetViewerOpen()) return;
    if (this._isInputActive(e.target)) return;
    if (e.ctrlKey || e.altKey || e.metaKey) return;

    // 1. Frame Stepper Hotkeys for active video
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
        this._showScrubFeedback(`Scrub: -${e.shiftKey ? "1.0s" : "1 frame"} (${video.currentTime.toFixed(3)}s)`);
        return;
      }

      if (e.key === "." || e.key === ">") {
        e.preventDefault();
        e.stopPropagation();
        if (!video.paused) video.pause();
        const delta = e.shiftKey ? bigJumpDelta : singleFrameDelta;
        video.currentTime = Math.min(video.duration || 99999, video.currentTime + delta);
        this._showScrubFeedback(`Scrub: +${e.shiftKey ? "1.0s" : "1 frame"} (${video.currentTime.toFixed(3)}s)`);
        return;
      }
    }

    // 2. Number Hotkeys '1' - '9' for Pinned Albums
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
