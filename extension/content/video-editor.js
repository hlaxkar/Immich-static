/**
 * Immich Static Companion — Shadow DOM Video Editor Overlay
 * Provides interactive rotation (0/90/180/270), crop canvas overlay, trim timeline,
 * server FFmpeg progress tracking, result preview, and metadata-safe Save & Replace.
 */

class VideoEditorModal {
  constructor(app) {
    this.app = app;
    this.host = null;
    this.shadow = null;
    this.isOpen = false;

    this.assetId = null;
    this.probeInfo = null;
    this.originalSrc = null;
    this.previewUrl = null;
    this.previewMode = "source"; // "source" | "rendered"

    this.rotation = 0; // 0 | 90 | 180 | 270
    this.trimStart = 0;
    this.trimEnd = 0;
    this.crop = null; // { x, y, width, height } in post-rotation display source pixels
    this.aspectPreset = "free";
    this.removeAudio = false;
    this.losslessMode = true;
    this.quality = "balanced";
    this.trashOriginal = true;
    this.loopTrim = true;

    this.currentJob = null;
    this.pollTimer = null;
    this.dragState = null;
    this.viewportSize = { dispW: 0, dispH: 0, postW: 0, postH: 0 };
    this._resizeObserver = null;
    this._keyHandler = this._onKeyDown.bind(this);
  }

  async open(assetId, sourceVideoEl) {
    if (this.isOpen) return;
    this.isOpen = true;
    this.assetId = assetId;
    const rawSrc = sourceVideoEl?.currentSrc || sourceVideoEl?.src || "";
    const base = (location.origin || this.app.config?.immichUrl || "").replace(/\/+$/, "");
    // MSE blob: URLs (e.g. from <hls-video>) cannot be reused on a new <video> element
    this.originalSrc = rawSrc && !rawSrc.startsWith("blob:")
      ? rawSrc
      : (base ? `${base}/api/assets/${encodeURIComponent(assetId)}/video/playback` : "");
    if (sourceVideoEl && !sourceVideoEl.paused) {
      sourceVideoEl.pause();
    }

    const cfg = this.app.config || {};
    this.quality = cfg.editorQuality || "balanced";
    this.trashOriginal = cfg.editorTrashOriginal !== false;

    this._resetEditState();
    this._mountShadowDom();
    this._setLoading(true, "Probing video & metadata from editor server...");

    const video = this.shadow.getElementById("ive-video");
    video.addEventListener("loadedmetadata", () => {
      if (!this.isOpen || !this.shadow) return;
      if (!this.trimEnd || this.trimEnd <= 0) {
        this.trimEnd = video.duration || 0;
      }
      this._layoutStage();
      this._updateTransportUI();
    }, { once: true });
    if (this.originalSrc) {
      video.src = this.originalSrc;
    }

    try {
      const editorApi = this.app.editorApi;
      const probeInfo = await editorApi.probeAsset(assetId);
      if (!this.isOpen || !this.shadow) return;
      this.probeInfo = probeInfo;

      this.trimStart = 0;
      this.trimEnd = Number(this.probeInfo.duration || video.duration || 0);
      this._renderMetadataSummary();
      this._updateTransportUI();

      this._setLoading(false);
      this._layoutStage();
      this._renderCropCanvas();
      this._updateEditButtonsState();
    } catch (err) {
      if (!this.isOpen || !this.shadow) return;
      this._setLoading(false);
      this._showError(`Failed to initialize editor: ${err.message}. Ensure 'immich-static editor-serve' is running.`);
    }
  }

  close() {
    if (!this.isOpen) return;
    const activeStatuses = ["queued", "snapshotting", "resolving", "downloading", "processing", "tagging_file", "validating"];
    const discardableStatuses = ["ready_to_commit", "failed", "cancelled"];
    const jid = this.currentJob?.job_id;
    const st = this.currentJob?.status;
    if (jid && activeStatuses.includes(st)) {
      this.app.editorApi?.cancelJob(jid).catch(() => {});
    } else if (jid && discardableStatuses.includes(st)) {
      this.app.editorApi?.deleteJob(jid).catch(() => {});
    }
    this._stopPolling();
    window.removeEventListener("keydown", this._keyHandler, true);
    if (this._resizeObserver) {
      this._resizeObserver.disconnect();
      this._resizeObserver = null;
    }
    if (this.host && this.host.parentNode) {
      this.host.remove();
    }
    this.host = null;
    this.shadow = null;
    this.isOpen = false;
    this.currentJob = null;
    this.previewUrl = null;
  }

  _resetEditState() {
    this.rotation = 0;
    this.crop = null;
    this.aspectPreset = "free";
    this.removeAudio = false;
    this.losslessMode = true;
    this.previewMode = "source";
    this.currentJob = null;
    this.previewUrl = null;
    this.trimStart = 0;
    this.trimEnd = Number(this.probeInfo?.duration || 0);
  }

  _mountShadowDom() {
    const existing = document.getElementById("ist-video-editor-host");
    if (existing) existing.remove();

    this.host = document.createElement("div");
    this.host.id = "ist-video-editor-host";
    this.shadow = this.host.attachShadow({ mode: "open" });

    const cssUrl = chrome.runtime.getURL("content/video-editor.css");
    this.shadow.innerHTML = `
      <link rel="stylesheet" href="${cssUrl}">
      <div class="ive-backdrop" id="ive-backdrop">
        <div class="ive-modal" role="dialog" aria-modal="true" aria-label="Immich Video Editor">
          <div class="ive-header">
            <div class="ive-title-group">
              <h2 class="ive-title">✂️ Video Editor</h2>
              <span class="ive-subtitle" id="ive-filename">Loading...</span>
              <span class="ive-badge" id="ive-source-badge">Checking mount...</span>
              <span class="ive-badge ive-badge-warn" id="ive-warn-badge" style="display:none;"></span>
            </div>
            <button type="button" class="ive-close-btn" id="ive-close-btn" title="Close (Esc)">&times;</button>
          </div>

          <div class="ive-body">
            <div class="ive-stage-col">
              <div class="ive-stage" id="ive-stage">
                <div class="ive-viewport" id="ive-viewport">
                  <video class="ive-video" id="ive-video" playsinline preload="metadata"></video>
                  <canvas class="ive-crop-canvas" id="ive-crop-canvas"></canvas>
                </div>
                <div class="ive-loading-overlay" id="ive-loading" style="display:none;">
                  <div id="ive-loading-text">Loading...</div>
                </div>
              </div>

              <div class="ive-timeline-bar">
                <div class="ive-transport-row">
                  <button type="button" class="ive-btn" id="ive-play-btn">▶ Play</button>
                  <button type="button" class="ive-btn" id="ive-step-back" title="Step back 1 frame">-1f</button>
                  <button type="button" class="ive-btn" id="ive-step-fwd" title="Step forward 1 frame">+1f</button>
                  <button type="button" class="ive-btn" id="ive-set-start" title="Set Trim Start ([)">[ Set Start</button>
                  <button type="button" class="ive-btn" id="ive-set-end" title="Set Trim End (])">Set End ]</button>
                  <label class="ive-checkbox-row" style="margin-left:6px;">
                    <input type="checkbox" id="ive-loop-trim" checked>
                    <span>Loop trim</span>
                  </label>
                  <span class="ive-time-readout" id="ive-time-readout">00:00.00 / 00:00.00</span>
                </div>

                <div class="ive-range-wrap">
                  <div class="ive-range-track" id="ive-range-track">
                    <div class="ive-range-selected" id="ive-range-selected"></div>
                    <div class="ive-playhead" id="ive-playhead"></div>
                    <div class="ive-handle" id="ive-handle-start" data-handle="start" title="Trim Start"></div>
                    <div class="ive-handle" id="ive-handle-end" data-handle="end" title="Trim End"></div>
                  </div>
                </div>

                <div class="ive-trim-inputs">
                  <span>Start: <strong id="ive-start-label">0.00s</strong></span>
                  <span>Selection: <strong id="ive-sel-dur-label">0.00s</strong></span>
                  <span>End: <strong id="ive-end-label">0.00s</strong></span>
                </div>
              </div>
            </div>

            <aside class="ive-sidebar">
              <div class="ive-section">
                <div class="ive-section-title">Rotate (Clockwise)</div>
                <div class="ive-btn-row">
                  <button type="button" class="ive-btn" id="ive-rot-left">↺ -90°</button>
                  <button type="button" class="ive-btn" id="ive-rot-right">↻ +90°</button>
                  <button type="button" class="ive-btn" id="ive-rot-180">180°</button>
                </div>
                <div style="font-size:12px;color:#9ca3af;">Current rotation: <strong id="ive-rot-label">0°</strong></div>
              </div>

              <div class="ive-section">
                <div class="ive-section-title">Crop</div>
                <div class="ive-btn-row">
                  <select class="ive-select" id="ive-aspect-select" style="flex:1;">
                    <option value="free">Free Aspect</option>
                    <option value="original">Original Aspect</option>
                    <option value="16:9">16:9 Landscape</option>
                    <option value="9:16">9:16 Portrait</option>
                    <option value="4:5">4:5 Social</option>
                    <option value="1:1">1:1 Square</option>
                  </select>
                  <button type="button" class="ive-btn" id="ive-crop-reset">Reset</button>
                </div>
                <div style="font-size:12px;color:#9ca3af;" id="ive-crop-label">Full frame (drag on video to crop)</div>
              </div>

              <div class="ive-section">
                <div class="ive-section-title">Audio</div>
                <label class="ive-checkbox-row">
                  <input type="checkbox" id="ive-remove-audio">
                  <span>Remove audio track (mute)</span>
                </label>
                <div style="font-size:11px;color:#9ca3af;" id="ive-audio-hint"></div>
              </div>

              <div class="ive-section">
                <div class="ive-section-title">Output Mode &amp; Quality</div>
                <div style="font-size:11px;color:#34d399;" id="ive-mode-hint">⚡ Lossless stream copy (zero quality loss)</div>
                <label class="ive-checkbox-row" id="ive-lossless-row">
                  <input type="checkbox" id="ive-lossless-toggle" checked>
                  <span>Lossless when no crop is applied</span>
                </label>
                <select class="ive-select" id="ive-quality-select">
                  <option value="high">High (CRF 18)</option>
                  <option value="balanced">Balanced (CRF 20)</option>
                  <option value="compact">Compact (CRF 24)</option>
                </select>
              </div>

              <div class="ive-section">
                <div class="ive-section-title">Metadata Preserved on Replace</div>
                <div class="ive-meta-box" id="ive-meta-box">Loading asset metadata...</div>
              </div>

              <div class="ive-progress-wrap" id="ive-progress-wrap" style="display:none;">
                <div style="display:flex;justify-content:space-between;font-size:12px;">
                  <strong id="ive-job-stage">Processing</strong>
                  <span id="ive-job-pct">0%</span>
                </div>
                <div class="ive-progress-bar">
                  <div class="ive-progress-fill" id="ive-progress-fill"></div>
                </div>
                <div style="font-size:11px;color:#9ca3af;" id="ive-job-msg"></div>
              </div>

              <div class="ive-error-box" id="ive-error-box" style="display:none;"></div>

              <div class="ive-footer-actions">
                <label class="ive-checkbox-row">
                  <input type="checkbox" id="ive-trash-original">
                  <span>Move original to Immich Trash</span>
                </label>

                <div class="ive-btn-row" id="ive-preview-toggle-row" style="display:none;">
                  <button type="button" class="ive-btn" id="ive-mode-source" style="flex:1;">Original</button>
                  <button type="button" class="ive-btn ive-active" id="ive-mode-rendered" style="flex:1;">Edited Result</button>
                </div>

                <button type="button" class="ive-btn ive-btn-primary" id="ive-process-btn">Render Edited Video</button>
                <button type="button" class="ive-btn ive-btn-danger" id="ive-cancel-btn" style="display:none;">Cancel Processing</button>
                <button type="button" class="ive-btn ive-btn-success" id="ive-commit-btn" style="display:none;">Save &amp; Replace in Immich</button>
                <button type="button" class="ive-btn" id="ive-reset-all-btn">Reset All Edits</button>
              </div>
            </aside>
          </div>
          <div class="ive-confirm-overlay" id="ive-confirm-overlay" style="display:none;">
            <div class="ive-confirm-card" role="alertdialog" aria-modal="true" aria-labelledby="ive-confirm-title">
              <h3 class="ive-confirm-title" id="ive-confirm-title">Confirm Save &amp; Replace</h3>
              <div class="ive-confirm-list" id="ive-confirm-summary"></div>
              <div class="ive-confirm-warn" id="ive-confirm-warn" style="display:none;"></div>
              <div class="ive-confirm-actions">
                <button type="button" class="ive-btn" id="ive-confirm-cancel">Cancel</button>
                <button type="button" class="ive-btn ive-btn-success" id="ive-confirm-ok">Confirm &amp; Replace</button>
              </div>
            </div>
          </div>
        </div>
      </div>
    `;

    document.body.appendChild(this.host);
    this._bindEvents();
  }

  _bindEvents() {
    const s = this.shadow;
    s.getElementById("ive-close-btn").addEventListener("click", () => this.close());
    s.getElementById("ive-quality-select").value = this.quality;
    s.getElementById("ive-remove-audio").checked = this.removeAudio;
    s.getElementById("ive-lossless-toggle").checked = this.losslessMode;
    s.getElementById("ive-trash-original").checked = this.trashOriginal;

    s.getElementById("ive-remove-audio").addEventListener("change", (e) => {
      this.removeAudio = e.target.checked;
      const vid = s.getElementById("ive-video");
      if (vid) vid.muted = this.removeAudio;
      this._invalidateProcessedJob();
      this._updateEditButtonsState();
    });
    s.getElementById("ive-lossless-toggle").addEventListener("change", (e) => {
      this.losslessMode = e.target.checked;
      this._invalidateProcessedJob();
      this._updateEditButtonsState();
    });
    s.getElementById("ive-quality-select").addEventListener("change", (e) => {
      this.quality = e.target.value;
      this._invalidateProcessedJob();
      this._updateEditButtonsState();
    });
    s.getElementById("ive-trash-original").addEventListener("change", (e) => {
      this.trashOriginal = e.target.checked;
    });

    // Video transport
    const video = s.getElementById("ive-video");
    const playBtn = s.getElementById("ive-play-btn");
    playBtn.addEventListener("click", () => {
      if (video.paused) {
        if (!video.currentSrc && !video.getAttribute("src")) {
          this._showError("Video source is not loaded yet.");
          return;
        }
        if (
          this.previewMode === "source" &&
          video.readyState >= 1 &&
          (video.currentTime < this.trimStart || video.currentTime >= this.trimEnd)
        ) {
          video.currentTime = this.trimStart;
        }
        const playPromise = video.play();
        if (playPromise && typeof playPromise.catch === "function") {
          playPromise.catch((err) => {
            if (err?.name === "AbortError") return;
            this._showError(`Could not play video: ${err?.message || "No supported source"}`);
          });
        }
      } else {
        video.pause();
      }
    });
    video.addEventListener("play", () => { playBtn.textContent = "⏸ Pause"; });
    video.addEventListener("pause", () => { playBtn.textContent = "▶ Play"; });
    video.addEventListener("timeupdate", () => {
      if (this.previewMode === "source" && this.loopTrim && !video.paused && this.trimEnd > this.trimStart) {
        if (video.currentTime >= this.trimEnd) {
          video.currentTime = this.trimStart;
        }
      }
      this._updateTransportUI();
    });

    const fps = () => Number(this.probeInfo?.fps || 30);
    s.getElementById("ive-step-back").addEventListener("click", () => {
      video.pause();
      video.currentTime = Math.max(0, video.currentTime - 1 / fps());
    });
    s.getElementById("ive-step-fwd").addEventListener("click", () => {
      video.pause();
      video.currentTime = Math.min(video.duration || 99999, video.currentTime + 1 / fps());
    });
    s.getElementById("ive-set-start").addEventListener("click", () => {
      this.trimStart = Math.min(video.currentTime, Math.max(0, this.trimEnd - 0.1));
      this._invalidateProcessedJob();
      this._updateTransportUI();
      this._updateEditButtonsState();
    });
    s.getElementById("ive-set-end").addEventListener("click", () => {
      this.trimEnd = Math.max(video.currentTime, this.trimStart + 0.1);
      this._invalidateProcessedJob();
      this._updateTransportUI();
      this._updateEditButtonsState();
    });
    s.getElementById("ive-loop-trim").addEventListener("change", (e) => {
      this.loopTrim = e.target.checked;
    });

    // Timeline scrubbing & trim handle dragging
    this._bindTimelineEvents();

    // Rotation
    s.getElementById("ive-rot-left").addEventListener("click", () => this._rotateBy(270));
    s.getElementById("ive-rot-right").addEventListener("click", () => this._rotateBy(90));
    s.getElementById("ive-rot-180").addEventListener("click", () => this._rotateBy(180));

    // Crop
    s.getElementById("ive-aspect-select").addEventListener("change", (e) => {
      this.aspectPreset = e.target.value;
      if (this.crop) {
        this._applyAspectPresetToCrop();
        this._renderCropCanvas();
        this._invalidateProcessedJob();
        this._updateEditButtonsState();
      }
    });
    s.getElementById("ive-crop-reset").addEventListener("click", () => {
      this.crop = null;
      this._renderCropCanvas();
      this._invalidateProcessedJob();
      this._updateEditButtonsState();
    });
    this._bindCropCanvasEvents();

    // Job actions
    s.getElementById("ive-process-btn").addEventListener("click", () => this._startProcessing());
    s.getElementById("ive-cancel-btn").addEventListener("click", () => this._cancelProcessing());
    s.getElementById("ive-commit-btn").addEventListener("click", () => this._openConfirmDialog());
    s.getElementById("ive-confirm-cancel").addEventListener("click", () => this._closeConfirmDialog());
    s.getElementById("ive-confirm-ok").addEventListener("click", () => {
      this._closeConfirmDialog();
      this._commitReplacement();
    });
    s.getElementById("ive-reset-all-btn").addEventListener("click", () => {
      this._switchPreviewMode("source");
      this._resetEditState();
      s.getElementById("ive-aspect-select").value = "free";
      s.getElementById("ive-remove-audio").checked = false;
      s.getElementById("ive-lossless-toggle").checked = true;
      const vid = s.getElementById("ive-video");
      if (vid) vid.muted = false;
      s.getElementById("ive-progress-wrap").style.display = "none";
      this._clearError();
      this._layoutStage();
      this._renderCropCanvas();
      this._updateTransportUI();
      this._updateEditButtonsState();
    });

    s.getElementById("ive-mode-source").addEventListener("click", () => this._switchPreviewMode("source"));
    s.getElementById("ive-mode-rendered").addEventListener("click", () => this._switchPreviewMode("rendered"));

    // Resize handling
    this._resizeObserver = new ResizeObserver(() => {
      this._layoutStage();
      this._renderCropCanvas();
    });
    this._resizeObserver.observe(s.getElementById("ive-stage"));

    window.addEventListener("keydown", this._keyHandler, true);
  }

  _onKeyDown(e) {
    if (!this.isOpen) return;
    const targetTag = (e.composedPath?.()[0] || e.target)?.tagName;
    const isInput = targetTag === "INPUT" || targetTag === "SELECT" || targetTag === "TEXTAREA";

    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      if (this.shadow?.getElementById("ive-confirm-overlay")?.style.display === "flex") {
        this._closeConfirmDialog();
      } else {
        this.close();
      }
      return;
    }

    // Prevent Immich Web UI global hotkeys (←/→/f/a/Delete/etc.) from firing underneath the modal
    if (!isInput) {
      e.stopPropagation();
    } else {
      return;
    }

    if (e.key === " ") {
      e.preventDefault();
      this.shadow?.getElementById("ive-play-btn")?.click();
    } else if (e.key === "[") {
      e.preventDefault();
      this.shadow?.getElementById("ive-set-start")?.click();
    } else if (e.key === "]") {
      e.preventDefault();
      this.shadow?.getElementById("ive-set-end")?.click();
    } else if (e.key === ",") {
      e.preventDefault();
      this.shadow?.getElementById("ive-step-back")?.click();
    } else if (e.key === ".") {
      e.preventDefault();
      this.shadow?.getElementById("ive-step-fwd")?.click();
    } else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      e.preventDefault();
      const video = this.shadow?.getElementById("ive-video");
      if (video) {
        const delta = e.key === "ArrowLeft" ? -1.0 : 1.0;
        video.currentTime = Math.max(0, Math.min(video.duration || 99999, (video.currentTime || 0) + delta));
      }
    }
  }

  _rotateBy(delta) {
    this.rotation = (this.rotation + delta) % 360;
    this.crop = null; // Clear crop when geometry changes to avoid out-of-bounds confusion
    this._invalidateProcessedJob();
    this._layoutStage();
    this._renderCropCanvas();
    this._updateEditButtonsState();
  }

  _getPostRotationSize() {
    const srcW = Number(this.probeInfo?.width || this.shadow?.getElementById("ive-video")?.videoWidth || 1920);
    const srcH = Number(this.probeInfo?.height || this.shadow?.getElementById("ive-video")?.videoHeight || 1080);
    if (this.rotation === 90 || this.rotation === 270) {
      return { postW: srcH, postH: srcW };
    }
    return { postW: srcW, postH: srcH };
  }

  _layoutStage() {
    if (!this.shadow) return;
    const stage = this.shadow.getElementById("ive-stage");
    const viewport = this.shadow.getElementById("ive-viewport");
    const video = this.shadow.getElementById("ive-video");
    const canvas = this.shadow.getElementById("ive-crop-canvas");
    if (!stage || !viewport || !video || !canvas) return;

    const maxW = Math.max(200, stage.clientWidth - 36);
    const maxH = Math.max(160, stage.clientHeight - 36);

    const isRenderedPreview = this.previewMode === "rendered";
    const effRot = isRenderedPreview ? 0 : this.rotation;
    const postW = isRenderedPreview
      ? Number(this.currentJob?.result?.width || video.videoWidth || 1920)
      : this._getPostRotationSize().postW;
    const postH = isRenderedPreview
      ? Number(this.currentJob?.result?.height || video.videoHeight || 1080)
      : this._getPostRotationSize().postH;

    const scale = Math.min(maxW / postW, maxH / postH);
    const dispW = Math.max(1, Math.floor(postW * scale));
    const dispH = Math.max(1, Math.floor(postH * scale));

    this.viewportSize = { dispW, dispH, postW, postH };
    viewport.style.width = `${dispW}px`;
    viewport.style.height = `${dispH}px`;

    if (effRot === 90 || effRot === 270) {
      video.style.width = `${dispH}px`;
      video.style.height = `${dispW}px`;
    } else {
      video.style.width = `${dispW}px`;
      video.style.height = `${dispH}px`;
    }
    video.style.transform = `translate(-50%, -50%) rotate(${effRot}deg)`;

    canvas.width = dispW;
    canvas.height = dispH;
    canvas.style.display = isRenderedPreview ? "none" : "block";
  }

  _bindTimelineEvents() {
    const track = this.shadow.getElementById("ive-range-track");
    const video = this.shadow.getElementById("ive-video");
    let activeDrag = null; // "start" | "end" | "seek"

    const timeAtClientX = (clientX) => {
      const rect = track.getBoundingClientRect();
      const totalDur = Number(this.probeInfo?.duration || video.duration || 0);
      if (!totalDur || rect.width <= 0) return 0;
      const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
      return ratio * totalDur;
    };

    track.addEventListener("pointerdown", (e) => {
      if (this.previewMode !== "source") return;
      const handle = e.target.closest(".ive-handle")?.dataset?.handle;
      activeDrag = handle || "seek";
      track.setPointerCapture(e.pointerId);
      const t = timeAtClientX(e.clientX);
      if (activeDrag === "start") {
        this.trimStart = Math.min(t, Math.max(0, this.trimEnd - 0.1));
        video.currentTime = this.trimStart;
      } else if (activeDrag === "end") {
        this.trimEnd = Math.max(t, this.trimStart + 0.1);
        video.currentTime = this.trimEnd;
      } else {
        video.currentTime = t;
      }
      this._updateTransportUI();
    });

    track.addEventListener("pointermove", (e) => {
      if (!activeDrag) return;
      const t = timeAtClientX(e.clientX);
      if (activeDrag === "start") {
        this.trimStart = Math.min(t, Math.max(0, this.trimEnd - 0.1));
        video.currentTime = this.trimStart;
      } else if (activeDrag === "end") {
        this.trimEnd = Math.max(t, this.trimStart + 0.1);
        video.currentTime = this.trimEnd;
      } else {
        video.currentTime = t;
      }
      this._updateTransportUI();
    });

    track.addEventListener("pointerup", () => {
      if (activeDrag === "start" || activeDrag === "end") {
        this._invalidateProcessedJob();
        this._updateEditButtonsState();
      }
      activeDrag = null;
    });
  }

  _updateTransportUI() {
    if (!this.shadow) return;
    const video = this.shadow.getElementById("ive-video");
    const totalDur = this.previewMode === "rendered"
      ? Number(video.duration || this.currentJob?.result?.duration || 0)
      : Number(this.probeInfo?.duration || video.duration || 0);
    const cur = video.currentTime || 0;

    this.shadow.getElementById("ive-time-readout").textContent =
      `${this._fmtTime(cur)} / ${this._fmtTime(totalDur)}`;
    this.shadow.getElementById("ive-start-label").textContent = `${this.trimStart.toFixed(2)}s`;
    this.shadow.getElementById("ive-end-label").textContent = `${this.trimEnd.toFixed(2)}s`;
    this.shadow.getElementById("ive-sel-dur-label").textContent =
      `${Math.max(0, this.trimEnd - this.trimStart).toFixed(2)}s`;

    const safeDur = totalDur > 0 ? totalDur : 1;
    const startPct = Math.max(0, Math.min(100, (this.trimStart / safeDur) * 100));
    const endPct = Math.max(startPct, Math.min(100, (this.trimEnd / safeDur) * 100));
    const curPct = Math.max(0, Math.min(100, (cur / safeDur) * 100));

    const sel = this.shadow.getElementById("ive-range-selected");
    const hStart = this.shadow.getElementById("ive-handle-start");
    const hEnd = this.shadow.getElementById("ive-handle-end");
    const head = this.shadow.getElementById("ive-playhead");

    if (this.previewMode === "rendered") {
      sel.style.left = "0%";
      sel.style.width = "100%";
      hStart.style.display = "none";
      hEnd.style.display = "none";
    } else {
      sel.style.left = `${startPct}%`;
      sel.style.width = `${endPct - startPct}%`;
      hStart.style.display = "block";
      hEnd.style.display = "block";
      hStart.style.left = `${startPct}%`;
      hEnd.style.left = `${endPct}%`;
    }
    head.style.left = `${curPct}%`;
  }

  _getDisplayCropRect() {
    const { dispW, dispH, postW, postH } = this.viewportSize;
    if (!this.crop || !dispW || !dispH || !postW || !postH) return null;
    const sx = dispW / postW;
    const sy = dispH / postH;
    return {
      x: this.crop.x * sx,
      y: this.crop.y * sy,
      w: this.crop.width * sx,
      h: this.crop.height * sy,
    };
  }

  _setCropFromDisplayRect(rect) {
    const { dispW, dispH, postW, postH } = this.viewportSize;
    if (!dispW || !dispH || !postW || !postH) return;
    const sx = postW / dispW;
    const sy = postH / dispH;

    let x = Math.max(0, Math.round(rect.x * sx));
    let y = Math.max(0, Math.round(rect.y * sy));
    let w = Math.max(2, Math.round(rect.w * sx));
    let h = Math.max(2, Math.round(rect.h * sy));
    w = Math.min(w, postW - x);
    h = Math.min(h, postH - y);
    w -= w % 2;
    h -= h % 2;
    this.crop = { x, y, width: Math.max(2, w), height: Math.max(2, h) };
  }

  _getAspectRatioNumeric() {
    if (this.aspectPreset === "free") return null;
    if (this.aspectPreset === "original") {
      const { postW, postH } = this._getPostRotationSize();
      return postH > 0 ? postW / postH : null;
    }
    const [a, b] = this.aspectPreset.split(":").map(Number);
    return a && b ? a / b : null;
  }

  _applyAspectPresetToCrop() {
    const ratio = this._getAspectRatioNumeric();
    if (!ratio || !this.crop) return;
    const { postW, postH } = this._getPostRotationSize();
    let w = this.crop.width;
    let h = Math.round(w / ratio);
    if (this.crop.y + h > postH) {
      h = postH - this.crop.y;
      w = Math.round(h * ratio);
    }
    w = Math.max(2, w - (w % 2));
    h = Math.max(2, h - (h % 2));
    this.crop = {
      x: Math.min(this.crop.x, postW - w),
      y: Math.min(this.crop.y, postH - h),
      width: w,
      height: h,
    };
  }

  _bindCropCanvasEvents() {
    const canvas = this.shadow.getElementById("ive-crop-canvas");
    const HANDLE_R = 10;

    const getLocalPt = (e) => {
      const rect = canvas.getBoundingClientRect();
      return {
        x: Math.max(0, Math.min(canvas.width, e.clientX - rect.left)),
        y: Math.max(0, Math.min(canvas.height, e.clientY - rect.top)),
      };
    };

    const hitTest = (pt) => {
      const dr = this._getDisplayCropRect();
      if (!dr) return "new";
      const corners = [
        ["nw", dr.x, dr.y],
        ["ne", dr.x + dr.w, dr.y],
        ["sw", dr.x, dr.y + dr.h],
        ["se", dr.x + dr.w, dr.y + dr.h],
      ];
      for (const [name, cx, cy] of corners) {
        if (Math.hypot(pt.x - cx, pt.y - cy) <= HANDLE_R) return name;
      }
      if (pt.x >= dr.x && pt.x <= dr.x + dr.w && pt.y >= dr.y && pt.y <= dr.y + dr.h) {
        return "move";
      }
      return "new";
    };

    canvas.addEventListener("pointerdown", (e) => {
      if (this.previewMode !== "source") return;
      const pt = getLocalPt(e);
      const mode = hitTest(pt);
      const dr = this._getDisplayCropRect();
      canvas.setPointerCapture(e.pointerId);
      this.dragState = {
        mode,
        startPt: pt,
        origRect: dr ? { ...dr } : { x: pt.x, y: pt.y, w: 0, h: 0 },
      };
    });

    canvas.addEventListener("pointermove", (e) => {
      const pt = getLocalPt(e);
      if (!this.dragState) {
        const mode = hitTest(pt);
        canvas.style.cursor = mode === "move" ? "move" : (mode === "new" ? "crosshair" : "nwse-resize");
        return;
      }
      const { mode, startPt, origRect } = this.dragState;
      const ratio = this._getAspectRatioNumeric();
      let nx = origRect.x;
      let ny = origRect.y;
      let nw = origRect.w;
      let nh = origRect.h;

      if (mode === "new") {
        const dx = pt.x - startPt.x;
        const dy = pt.y - startPt.y;
        const maxW = dx >= 0 ? (canvas.width - startPt.x) : startPt.x;
        const maxH = dy >= 0 ? (canvas.height - startPt.y) : startPt.y;
        nw = Math.min(Math.abs(dx), maxW);
        if (ratio) {
          nh = nw / ratio;
          if (nh > maxH) {
            nh = maxH;
            nw = nh * ratio;
          }
        } else {
          nh = Math.min(Math.abs(dy), maxH);
        }
        nx = dx >= 0 ? startPt.x : startPt.x - nw;
        ny = dy >= 0 ? startPt.y : startPt.y - nh;
      } else if (mode === "move") {
        const dx = pt.x - startPt.x;
        const dy = pt.y - startPt.y;
        nx = Math.max(0, Math.min(canvas.width - origRect.w, origRect.x + dx));
        ny = Math.max(0, Math.min(canvas.height - origRect.h, origRect.y + dy));
      } else {
        const right = origRect.x + origRect.w;
        const bottom = origRect.y + origRect.h;
        if (ratio) {
          const anchorRight = mode.includes("w");
          const anchorBottom = mode.includes("n");
          const maxW = anchorRight ? right : (canvas.width - origRect.x);
          const maxH = anchorBottom ? bottom : (canvas.height - origRect.y);
          const rawW = anchorRight ? (right - pt.x) : (pt.x - origRect.x);
          nw = Math.max(20, Math.min(maxW, rawW));
          nh = nw / ratio;
          if (nh > maxH) {
            nh = maxH;
            nw = nh * ratio;
          }
          nx = anchorRight ? (right - nw) : origRect.x;
          ny = anchorBottom ? (bottom - nh) : origRect.y;
        } else {
          if (mode.includes("e")) nw = Math.max(20, Math.min(canvas.width - origRect.x, pt.x - origRect.x));
          if (mode.includes("s")) nh = Math.max(20, Math.min(canvas.height - origRect.y, pt.y - origRect.y));
          if (mode.includes("w")) {
            nx = Math.max(0, Math.min(right - 20, pt.x));
            nw = right - nx;
          }
          if (mode.includes("n")) {
            ny = Math.max(0, Math.min(bottom - 20, pt.y));
            nh = bottom - ny;
          }
        }
      }

      if (nw >= 12 && nh >= 12) {
        this._setCropFromDisplayRect({ x: nx, y: ny, w: nw, h: nh });
        this._renderCropCanvas();
      }
    });

    canvas.addEventListener("pointerup", () => {
      if (this.dragState) {
        this.dragState = null;
        this._invalidateProcessedJob();
        this._updateEditButtonsState();
      }
    });
  }

  _renderCropCanvas() {
    if (!this.shadow) return;
    const canvas = this.shadow.getElementById("ive-crop-canvas");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, canvas.width, canvas.height);

    const dr = this._getDisplayCropRect();
    if (!dr) return;

    // Darken outside crop region
    ctx.fillStyle = "rgba(0, 0, 0, 0.55)";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.clearRect(dr.x, dr.y, dr.w, dr.h);

    // Crop border
    ctx.strokeStyle = "#818cf8";
    ctx.lineWidth = 2;
    ctx.strokeRect(dr.x, dr.y, dr.w, dr.h);

    // Rule-of-thirds grid
    ctx.strokeStyle = "rgba(255, 255, 255, 0.25)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(dr.x + dr.w / 3, dr.y);
    ctx.lineTo(dr.x + dr.w / 3, dr.y + dr.h);
    ctx.moveTo(dr.x + (2 * dr.w) / 3, dr.y);
    ctx.lineTo(dr.x + (2 * dr.w) / 3, dr.y + dr.h);
    ctx.moveTo(dr.x, dr.y + dr.h / 3);
    ctx.lineTo(dr.x + dr.w, dr.y + dr.h / 3);
    ctx.moveTo(dr.x, dr.y + (2 * dr.h) / 3);
    ctx.lineTo(dr.x + dr.w, dr.y + (2 * dr.h) / 3);
    ctx.stroke();

    // Corner handles
    ctx.fillStyle = "#ffffff";
    const corners = [
      [dr.x, dr.y],
      [dr.x + dr.w, dr.y],
      [dr.x, dr.y + dr.h],
      [dr.x + dr.w, dr.y + dr.h],
    ];
    for (const [cx, cy] of corners) {
      ctx.fillRect(cx - 5, cy - 5, 10, 10);
    }
  }

  _renderMetadataSummary() {
    if (!this.shadow || !this.probeInfo) return;
    const p = this.probeInfo;
    this.shadow.getElementById("ive-filename").textContent = `${p.filename} (${p.width}×${p.height})`;
    this.shadow.getElementById("ive-source-badge").textContent =
      p.sourceMode === "local_mount" ? "Zero-Download Mount" : "API Download";

    const warnBadge = this.shadow.getElementById("ive-warn-badge");
    if (p.livePhotoVideoId || p.stackId) {
      warnBadge.style.display = "inline-flex";
      warnBadge.textContent = p.livePhotoVideoId ? "Motion Photo Video" : "Stacked Asset";
    } else {
      warnBadge.style.display = "none";
    }

    const audioHint = this.shadow.getElementById("ive-audio-hint");
    const removeAudioEl = this.shadow.getElementById("ive-remove-audio");
    if (audioHint && removeAudioEl) {
      if (p.hasAudio === false) {
        removeAudioEl.disabled = true;
        audioHint.textContent = "Source video has no audio track";
      } else {
        removeAudioEl.disabled = false;
        audioHint.textContent = "";
      }
    }
    const albumsCount = (p.albums || []).length;
    const tagsCount = (p.tags || []).length;
    const dateStr = p.dateTimeOriginal || p.fileCreatedAt || "Original mtime";

    const metaBox = this.shadow.getElementById("ive-meta-box");
    metaBox.innerHTML = `
      <div>📁 Albums preserved: <strong>${albumsCount}</strong></div>
      <div>🏷️ Tags preserved: <strong>${tagsCount}</strong></div>
      <div>🕒 Timestamp: <strong>${this._escapeHtml(String(dateStr).slice(0, 19))}</strong></div>
      <div>⭐ Favorite: <strong>${p.isFavorite ? "Yes" : "No"}</strong> &bull; FPS: <strong>${p.fps}</strong></div>
    `;
  }

  _hasPendingEdits() {
    if (!this.probeInfo) return false;
    const total = Number(this.probeInfo.duration || 0);
    const trimmed = this.trimStart > 0.05 || (total > 0 && this.trimEnd < total - 0.05);
    return this.rotation !== 0 || this.crop !== null || trimmed || this.removeAudio;
  }

  _updateEditButtonsState() {
    if (!this.shadow) return;
    this.shadow.getElementById("ive-rot-label").textContent = `${this.rotation}°`;
    this.shadow.getElementById("ive-crop-label").textContent = this.crop
      ? `${this.crop.width}×${this.crop.height} at (${this.crop.x}, ${this.crop.y})`
      : "Full frame (drag on video to crop)";

    const canLossless = this.probeInfo?.canLossless !== false;
    const totalDur = Number(this.probeInfo?.duration || 0);
    const hasTrim = this.trimStart > 0.05 || (totalDur > 0 && this.trimEnd < totalDur - 0.05);
    const willLossless = this.crop === null && this.losslessMode && canLossless;
    const modeHint = this.shadow.getElementById("ive-mode-hint");
    const qualitySelect = this.shadow.getElementById("ive-quality-select");
    const losslessToggle = this.shadow.getElementById("ive-lossless-toggle");
    if (modeHint && qualitySelect && losslessToggle) {
      losslessToggle.disabled = (this.crop !== null || !canLossless);
      qualitySelect.disabled = willLossless;
      if (this.crop !== null) {
        modeHint.textContent = "🎞️ Re-encode required (crop selected)";
        modeHint.style.color = "#fbbf24";
      } else if (!canLossless) {
        modeHint.textContent = "🎞️ Re-encode required (source container/codec)";
        modeHint.style.color = "#fbbf24";
      } else if (willLossless) {
        modeHint.textContent = hasTrim
          ? "⚡ Lossless copy (trim snaps to nearest keyframe)"
          : "⚡ Lossless stream copy (zero quality loss)";
        modeHint.style.color = "#34d399";
      } else {
        modeHint.textContent = "🎞️ Re-encode mode (frame-accurate trim)";
        modeHint.style.color = "#93c5fd";
      }
    }

    const isProcessing = this.currentJob && ["queued", "snapshotting", "resolving", "downloading", "processing", "tagging_file", "validating"].includes(this.currentJob.status);
    const isCommitting = this.currentJob?.status === "committing";
    const isRecovery = this.currentJob?.status === "recovery_required";
    const isReady = this.currentJob && ["ready_to_commit", "recovery_required"].includes(this.currentJob.status);

    this.shadow.getElementById("ive-process-btn").disabled = isProcessing || isCommitting || !this._hasPendingEdits();
    this.shadow.getElementById("ive-cancel-btn").style.display = isProcessing ? "inline-flex" : "none";
    const commitBtn = this.shadow.getElementById("ive-commit-btn");
    commitBtn.style.display = (isReady || isCommitting) ? "inline-flex" : "none";
    commitBtn.disabled = isCommitting;
    if (isCommitting) {
      commitBtn.textContent = "Uploading & Restoring Metadata...";
    } else if (isRecovery) {
      commitBtn.textContent = "Resume Interrupted Replacement";
    } else {
      commitBtn.textContent = "Save & Replace in Immich";
    }
    this.shadow.getElementById("ive-preview-toggle-row").style.display = (isReady && this.previewUrl) ? "flex" : "none";
  }

  _invalidateProcessedJob() {
    if (this.currentJob && ["ready_to_commit", "failed", "cancelled"].includes(this.currentJob.status)) {
      if (this.currentJob.status === "ready_to_commit") {
        this.app.editorApi.deleteJob(this.currentJob.job_id).catch(() => {});
      }
      this.currentJob = null;
      this.previewUrl = null;
      this.shadow.getElementById("ive-progress-wrap").style.display = "none";
      this._clearError();
      if (this.previewMode === "rendered") {
        this._switchPreviewMode("source");
      }
    }
  }

  async _startProcessing() {
    this._clearError();
    if (!this._hasPendingEdits()) {
      this._showError("Select at least one edit (rotate, crop, or trim) first.");
      return;
    }

    const total = Number(this.probeInfo?.duration || 0);
    const trimmed = this.trimStart > 0.05 || (total > 0 && this.trimEnd < total - 0.05);

    const operations = {
      rotation: this.rotation,
      trim: trimmed ? { start: Number(this.trimStart.toFixed(3)), end: Number(this.trimEnd.toFixed(3)) } : null,
      crop: this.crop,
      removeAudio: this.removeAudio,
    };

    try {
      const resp = await this.app.editorApi.createJob({
        assetId: this.assetId,
        operations,
        output: { format: "mp4", quality: this.quality, lossless: this.losslessMode },
      });
      this.currentJob = resp.job;
      this._showProgress(this.currentJob);
      this._updateEditButtonsState();
      this._startPolling();
    } catch (err) {
      this._showError(`Could not start job: ${err.message}`);
    }
  }

  _startPolling(mode = "process") {
    this._stopPolling();
    this.pollTimer = setInterval(async () => {
      if (!this.currentJob?.job_id) return;
      try {
        const job = await this.app.editorApi.getJob(this.currentJob.job_id);
        this.currentJob = job;
        this._showProgress(job);
        this._updateEditButtonsState();

        if (mode === "process") {
          if (job.status === "ready_to_commit") {
            this._stopPolling();
            this.previewUrl = this.app.editorApi.getPreviewUrl(job.job_id, job.previewToken || null);
            this._switchPreviewMode("rendered");
          } else if (["failed", "cancelled", "completed"].includes(job.status)) {
            this._stopPolling();
            if (job.status === "failed") {
              this._showError(job.error || "Video processing failed.");
            }
          }
        } else if (mode === "commit") {
          if (job.status === "completed") {
            this._stopPolling();
            window.toast?.show({
              message: `Replaced video cleanly! Albums: ${job.reconcile?.albumsRestored ?? 0}, Tags: ${job.reconcile?.tagsRestored ?? 0}`,
              type: "success",
              duration: 5500,
            });
            const newId = job.new_asset_id;
            this.close();
            if (newId && location.pathname.includes("/photos/")) {
              location.href = `/photos/${encodeURIComponent(newId)}`;
            }
          } else if (["ready_to_commit", "recovery_required", "failed", "cancelled"].includes(job.status)) {
            this._stopPolling();
            this._showError(`Save & Replace failed: ${job.error || job.message || "Unknown error"}`);
          }
        }
      } catch (err) {
        this._stopPolling();
        this._showError(`Lost connection while polling job: ${err.message}`);
      }
    }, 500);
  }

  _stopPolling() {
    if (this.pollTimer) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
  }

  async _cancelProcessing() {
    if (!this.currentJob?.job_id) return;
    try {
      const job = await this.app.editorApi.cancelJob(this.currentJob.job_id);
      this.currentJob = job;
      this._stopPolling();
      this._showProgress(job);
      this._updateEditButtonsState();
    } catch (err) {
      this._showError(`Cancel failed: ${err.message}`);
    }
  }

  _openConfirmDialog() {
    if (!this.shadow || !this.currentJob?.job_id) return;
    const p = this.probeInfo || {};
    const res = this.currentJob.result || {};
    const albumsCount = (p.albums || []).length;
    const tagsCount = (p.tags || []).length;
    const origAction = this.trashOriginal
      ? "Moved to Immich Trash (recoverable)"
      : "Kept in Immich library (no deletion)";

    const modeText = res.lossless ? "Lossless copy" : this._escapeHtml(this.quality);
    const audioText = res.audioRemoved ? " • Audio removed" : "";
    const summaryEl = this.shadow.getElementById("ive-confirm-summary");
    summaryEl.innerHTML = `
      <div><strong>New Video:</strong> ${res.width || "?"}×${res.height || "?"} &bull; ${Number(res.duration || 0).toFixed(2)}s (${modeText}${audioText})</div>
      <div><strong>Albums preserved:</strong> ${albumsCount}</div>
      <div><strong>Tags preserved:</strong> ${tagsCount}</div>
      <div><strong>Metadata preserved:</strong> Original capture date, GPS, description, favorite</div>
      <div><strong>Original asset:</strong> ${origAction}</div>
    `;

    const warnEl = this.shadow.getElementById("ive-confirm-warn");
    const warnings = [];
    if (this.currentJob.status === "recovery_required" && this.currentJob.new_asset_id) {
      warnings.push("Resuming interrupted replacement: the new video is already uploaded. Only metadata/album sync and original trashing will run.");
    }
    if (p.livePhotoVideoId) {
      warnings.push("This video is part of a Motion/Live Photo. Replacing it creates a standalone video asset and breaks its link to the parent photo.");
    }
    if (p.stackId) {
      warnings.push("This asset belongs to an Immich Stack. Replacing it creates a new asset outside the original stack linkage.");
    }
    if (this.trashOriginal) {
      warnings.push("Replacing creates a new asset ID: existing shared links are not transferred, and Immich will re-run face recognition in the background.");
    }
    if (warnings.length > 0) {
      warnEl.style.display = "block";
      warnEl.textContent = warnings.join(" ");
    } else {
      warnEl.style.display = "none";
      warnEl.textContent = "";
    }

    this.shadow.getElementById("ive-confirm-overlay").style.display = "flex";
  }

  _closeConfirmDialog() {
    if (!this.shadow) return;
    this.shadow.getElementById("ive-confirm-overlay").style.display = "none";
  }

  async _commitReplacement() {
    if (!this.currentJob?.job_id) return;
    this._clearError();

    try {
      const resp = await this.app.editorApi.commitJob(this.currentJob.job_id, this.trashOriginal, true);
      if (resp.status === "completed") {
        window.toast?.show({
          message: `Replaced video cleanly! Albums: ${resp.reconcile?.albumsRestored ?? 0}, Tags: ${resp.reconcile?.tagsRestored ?? 0}`,
          type: "success",
          duration: 5500,
        });
        const newId = resp.newAssetId;
        this.close();
        if (newId && location.pathname.includes("/photos/")) {
          location.href = `/photos/${encodeURIComponent(newId)}`;
        }
        return;
      }

      if (resp.job) {
        this.currentJob = resp.job;
        this._showProgress(resp.job);
      }
      this._updateEditButtonsState();
      this._startPolling("commit");
    } catch (err) {
      this._showError(`Save & Replace failed: ${err.message}`);
      this._updateEditButtonsState();
    }
  }

  _switchPreviewMode(mode) {
    if (!this.shadow) return;
    const video = this.shadow.getElementById("ive-video");
    const btnSrc = this.shadow.getElementById("ive-mode-source");
    const btnRen = this.shadow.getElementById("ive-mode-rendered");

    if (mode === "rendered" && this.previewUrl) {
      this.previewMode = "rendered";
      btnSrc.classList.remove("ive-active");
      btnRen.classList.add("ive-active");
      video.onerror = () => {
        if (location.protocol === "https:" && this.previewUrl?.startsWith("http://")) {
          this._showError(
            "Browser blocked HTTP video preview on an HTTPS Immich page (Mixed Content). " +
            "Use http://localhost:9002 or put the editor server behind HTTPS; you can still click Save & Replace."
          );
        }
      };
      video.src = this.previewUrl;
      video.addEventListener("loadedmetadata", () => {
        this._layoutStage();
        this._updateTransportUI();
      }, { once: true });
    } else {
      this.previewMode = "source";
      video.onerror = null;
      btnRen.classList.remove("ive-active");
      btnSrc.classList.add("ive-active");
      if (this.originalSrc && video.src !== this.originalSrc) {
        video.src = this.originalSrc;
        video.addEventListener("loadedmetadata", () => {
          this._layoutStage();
          this._renderCropCanvas();
          this._updateTransportUI();
        }, { once: true });
      }
    }
    this._layoutStage();
    this._renderCropCanvas();
  }

  _showProgress(job) {
    if (!this.shadow || !job) return;
    const wrap = this.shadow.getElementById("ive-progress-wrap");
    wrap.style.display = "flex";
    const pct = Math.max(0, Math.min(100, Number(job.progress || 0)));
    this.shadow.getElementById("ive-job-stage").textContent = job.stage || job.status;
    this.shadow.getElementById("ive-job-pct").textContent = `${pct.toFixed(0)}%`;
    this.shadow.getElementById("ive-progress-fill").style.width = `${pct}%`;
    this.shadow.getElementById("ive-job-msg").textContent = job.message || "";
  }

  _setLoading(visible, text = "Loading...") {
    if (!this.shadow) return;
    const el = this.shadow.getElementById("ive-loading");
    el.style.display = visible ? "flex" : "none";
    this.shadow.getElementById("ive-loading-text").textContent = text;
  }

  _showError(msg) {
    if (!this.shadow) return;
    const el = this.shadow.getElementById("ive-error-box");
    el.textContent = msg;
    el.style.display = "block";
  }

  _clearError() {
    if (!this.shadow) return;
    const el = this.shadow.getElementById("ive-error-box");
    el.textContent = "";
    el.style.display = "none";
  }

  _fmtTime(sec) {
    const s = Math.max(0, Number(sec || 0));
    const m = Math.floor(s / 60);
    const rem = (s % 60).toFixed(2).padStart(5, "0");
    return `${String(m).padStart(2, "0")}:${rem}`;
  }

  _escapeHtml(str) {
    return str.replace(/[&<>"']/g, (m) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[m]));
  }
}

if (typeof window !== "undefined") {
  window.VideoEditorModal = VideoEditorModal;
}
