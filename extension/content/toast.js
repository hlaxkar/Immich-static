/**
 * Immich Static Companion — Toast & Notification Engine
 * Displays modern floating notifications with animated progress, safe HTML escaping, and functional [Undo].
 */

class ToastManager {
  constructor() {
    this.container = null;
    this.maxToasts = 4;
    this._ensureContainer();
    document.addEventListener("fullscreenchange", () => this._syncContainerHost());
  }

  _syncContainerHost() {
    if (!this.container) return;
    const host = document.fullscreenElement || document.body;
    if (host && this.container.parentElement !== host) {
      host.appendChild(this.container);
    }
  }

  _ensureContainer() {
    const host = document.fullscreenElement || document.body;
    if (!host) return;
    if (!this.container) {
      this.container = document.getElementById("immich-static-toast-container");
    }
    if (!this.container) {
      this.container = document.createElement("div");
      this.container.id = "immich-static-toast-container";
    }
    this._syncContainerHost();
  }

  static escapeHtml(str) {
    if (!str) return "";
    return String(str).replace(/[&<>"']/g, (m) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[m]));
  }

  /**
   * Shows a toast notification.
   * @param {Object} options
   * @param {string} options.message - Notification message
   * @param {boolean} [options.isHtml=false] - If true, allow controlled HTML
   * @param {string} [options.type="info"] - 'success' | 'error' | 'info' | 'loading'
   * @param {number} [options.duration=4500] - Duration in ms (0 for persistent)
   * @param {Function} [options.onUndo=null] - Optional callback if [Undo] is clicked
   * @param {Object} [options.action=null] - { label: string, onClick: Function }
   */
  show({ message, isHtml = false, type = "info", duration = 4500, onUndo = null, action = null }) {
    this._ensureContainer();
    if (!this.container) return null;

    // Prevent toast flooding (cap maximum visible toasts)
    const existing = this.container.querySelectorAll(".ist-toast");
    if (existing.length >= this.maxToasts) {
      for (let i = 0; i <= existing.length - this.maxToasts; i++) {
        if (existing[i] && existing[i]._dismiss) {
          existing[i]._dismiss();
        }
      }
    }

    const toast = document.createElement("div");
    toast.className = `ist-toast ist-toast-${type}`;

    // Icon SVGs
    let iconSvg = "";
    if (type === "success") {
      iconSvg = `<svg class="ist-icon" viewBox="0 0 20 20" fill="currentColor"><path fill-rule="evenodd" d="M16.707 5.293a1 1 0 010 1.414l-8 8a1 1 0 01-1.414 0l-4-4a1 1 0 011.414-1.414L8 12.586l7.293-7.293a1 1 0 011.414 0z" clip-rule="evenodd"/></svg>`;
    } else if (type === "error") {
      iconSvg = `<svg class="ist-icon" viewBox="0 0 20 20" fill="currentColor"><path fill-rule="evenodd" d="M4.293 4.293a1 1 0 011.414 0L10 8.586l4.293-4.293a1 1 0 111.414 1.414L11.414 10l4.293 4.293a1 1 0 01-1.414 1.414L10 11.414l-4.293 4.293a1 1 0 01-1.414-1.414L8.586 10 4.293 5.707a1 1 0 010-1.414z" clip-rule="evenodd"/></svg>`;
    } else if (type === "loading") {
      iconSvg = `<svg class="ist-icon ist-spin" viewBox="0 0 24 24" fill="none"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg>`;
    } else {
      iconSvg = `<svg class="ist-icon" viewBox="0 0 20 20" fill="currentColor"><path fill-rule="evenodd" d="M18 10a8 8 0 11-16 0 8 8 0 0116 0zm-7-4a1 1 0 11-2 0 1 1 0 012 0zM9 9a1 1 0 000 2v3a1 1 0 001 1h1a1 1 0 100-2v-3a1 1 0 00-1-1H9z" clip-rule="evenodd"/></svg>`;
    }

    const contentDiv = document.createElement("div");
    contentDiv.className = "ist-toast-content";

    const iconSpan = document.createElement("span");
    iconSpan.className = "ist-toast-icon-wrap";
    iconSpan.innerHTML = iconSvg;

    const msgSpan = document.createElement("span");
    msgSpan.className = "ist-toast-msg";
    if (isHtml) {
      msgSpan.innerHTML = message;
    } else {
      msgSpan.textContent = message;
    }

    contentDiv.appendChild(iconSpan);
    contentDiv.appendChild(msgSpan);
    toast.appendChild(contentDiv);

    let dismissTimer = null;
    const triggerDismiss = () => {
      if (dismissTimer) {
        clearTimeout(dismissTimer);
        dismissTimer = null;
      }
      this._dismiss(toast);
    };

    // Action button
    if (action && action.label && action.onClick) {
      const actBtn = document.createElement("button");
      actBtn.className = "ist-btn-action";
      actBtn.textContent = action.label;
      actBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        action.onClick();
        triggerDismiss();
      });
      toast.appendChild(actBtn);
    }

    // Undo button
    if (onUndo && typeof onUndo === "function") {
      const undoBtn = document.createElement("button");
      undoBtn.className = "ist-btn-undo";
      undoBtn.textContent = "Undo";
      undoBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        undoBtn.disabled = true;
        undoBtn.textContent = "Undoing...";
        try {
          await onUndo();
          this.show({ message: "Action undone", type: "info", duration: 2500 });
        } catch (err) {
          this.show({ message: `Undo failed: ${err.message}`, type: "error" });
        }
        triggerDismiss();
      });
      toast.appendChild(undoBtn);
    }

    // Close button
    const closeBtn = document.createElement("button");
    closeBtn.className = "ist-toast-close";
    closeBtn.innerHTML = "&times;";
    closeBtn.addEventListener("click", () => triggerDismiss());
    toast.appendChild(closeBtn);

    // Progress bar
    if (duration > 0 && type !== "loading") {
      const prog = document.createElement("div");
      prog.className = "ist-toast-progress";
      prog.style.animationDuration = `${duration}ms`;
      toast.appendChild(prog);
    }

    this.container.appendChild(toast);

    // Animate in
    requestAnimationFrame(() => toast.classList.add("ist-toast-visible"));

    // Auto dismiss timer
    if (duration > 0 && type !== "loading") {
      dismissTimer = setTimeout(triggerDismiss, duration);
    }

    toast._dismiss = triggerDismiss;
    return toast;
  }

  _dismiss(toast) {
    if (!toast || toast._dismissed) return;
    toast._dismissed = true;
    toast.classList.remove("ist-toast-visible");
    toast.classList.add("ist-toast-hiding");
    setTimeout(() => {
      if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, 300);
  }
}

if (typeof window !== "undefined") {
  window.ToastManager = ToastManager;
  window.toast = new ToastManager();
}
