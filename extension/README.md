# 📸 Immich Static Companion — Chrome Extension

A power-tool Chrome extension companion for [Immich](https://immich.app/) and `immich-static`. It integrates directly into the Immich Web UI to provide:

1. **Lossless Frame Extractor**:
   - Grabs the exact uncompressed frame from the **original video file on disk** (not the browser's transcoded proxy).
   - **Exact Mode**: Seek accurately to the paused video position.
   - **Smart Sharpness Mode**: Evaluates frames within $\pm 0.5\text{s}$ using Laplacian variance ($Var(\nabla^2 f)$) to automatically pick the crispest, non-blurry frame.
   - Preserves complete camera EXIF, GPS, and creation timestamps.
   - Automatically downloads to your computer and/or uploads back into Immich tagged with `video:extracted`.
2. **Pinned Album Quick-Add**:
   - Customizable quick-filing toolbar inside the media viewer.
   - 1-click addition to your favorite albums.
   - Hotkeys `1` through `9` for instant filing while navigating fullscreen with arrow keys.
3. **Sidebar Album Removal ("×" Button)**:
   - Injects a subtle `×` button into each album chip in Immich's right-hand metadata drawer.
   - Click to remove the asset from that album with instant visual feedback.
4. **Instant Toast Notification with Undo**:
   - 5-second countdown toast with a functional `[Undo]` button for any album addition or removal.
5. **Frame Stepper (Fine Scrubbing)**:
   - `,` (comma): Step backward 1 frame (~0.033s).
   - `.` (period): Step forward 1 frame (~0.033s).
   - `Shift + ,` / `Shift + .`: Step backward / forward 1.0 second.

---

## 🚀 Installation Guide

### Step 1: Start the Backend Daemon
Run the `immich-static` backend server (or run it via systemd background service):
```bash
immich-static serve
```
By default, the server listens on `http://0.0.0.0:9001`.

### Step 2: Load Extension in Google Chrome / Chromium / Brave
1. Open your browser and navigate to `chrome://extensions/`.
2. Toggle on **Developer mode** in the top right corner.
3. Click the **Load unpacked** button in the top left.
4. Select the `extension/` directory from this repository:
   ```
   /path/to/Immich-static/extension
   ```
5. The **Immich Static Companion** icon will now appear in your browser toolbar!

### Step 3: Configure Settings
1. Click the extension icon in your browser toolbar and click **Settings** (or right-click the icon &rarr; **Options**).
2. Configure your connections:
   - **Immich Web URL**: e.g., `http://localhost:2283` or `https://photos.yourdomain.com`
   - **Immich API Key**: generated in Immich Web UI &rarr; *Account Settings* &rarr; *API Keys*
   - **Backend Server URL**: `http://localhost:9001` (or your LAN/reverse-proxy URL)
   - **Backend Secret**: `my_secret` (matches `WEBHOOK_SECRET` in your `.env` or `--secret` flag)
3. Click **Test Immich Connection** to load your existing albums.
4. Select your favorite albums from the dropdown and click **+ Pin Album** (up to 9 albums, mapped to keys `1`–`9`).
5. Click **Save Settings**.

---

## 🎮 Keyboard Shortcuts Reference

| Shortcut | Context | Action |
| :--- | :--- | :--- |
| `A` | Asset viewer / slideshow | Go to previous asset (`ArrowLeft`) |
| `D` | Asset viewer / slideshow | Go to next asset (`ArrowRight`) |
| `R` | Slideshow (video) | Toggle looping for the current video |
| `,` (comma) | Video playback | Step backward 1 frame |
| `.` (period) | Video playback | Step forward 1 frame |
| `Shift + ,` | Video playback | Step backward 1 second |
| `Shift + .` | Video playback | Step forward 1 second |
| `1` – `9` | Asset viewer | Add current asset to Pinned Album 1–9 |

---

## 🛡️ Architecture & Security

* **Manifest V3**: Compliant with the latest Chrome extension security standards.
* **CORS & Mixed Content**: The extension background service worker proxies API requests, enabling seamless communication between remote HTTPS Immich domains and local/LAN HTTP backends.
* **Decoupled Operation**: Album operations speak directly to Immich's REST API and work even if the `immich-static` backend daemon is stopped.
