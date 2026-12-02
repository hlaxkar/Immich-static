/**
 * Immich Static Companion — Popup Logic
 */

document.addEventListener("DOMContentLoaded", async () => {
  setupButtons();
  await refreshHealth();
});

function setupButtons() {
  document.getElementById("optionsBtn").addEventListener("click", () => {
    chrome.runtime.openOptionsPage();
  });

  const pullBtn = document.getElementById("pullBtn");
  pullBtn.addEventListener("click", async () => {
    pullBtn.disabled = true;
    pullBtn.textContent = "Pulling...";

    try {
      const backend = new BackendApi();
      await backend.triggerPull();
      pullBtn.textContent = "✅ Synced!";
      setTimeout(() => {
        pullBtn.disabled = false;
        pullBtn.textContent = "🔄 Sync / Pull Albums";
      }, 2000);
    } catch (err) {
      alert(`Pull failed: ${err.message}`);
      pullBtn.disabled = false;
      pullBtn.textContent = "🔄 Sync / Pull Albums";
    }
  });
}

async function refreshHealth() {
  const immichInd = document.getElementById("immichIndicator");
  const immichDet = document.getElementById("immichDetails");
  const backendInd = document.getElementById("backendIndicator");
  const backendDet = document.getElementById("backendDetails");
  const editorInd = document.getElementById("editorIndicator");
  const editorDet = document.getElementById("editorDetails");

  chrome.runtime.sendMessage({ type: "CHECK_HEALTH" }, (response) => {
    if (chrome.runtime.lastError || !response?.success) {
      immichInd.className = "pop-indicator pop-ind-err";
      immichDet.textContent = "Health check failed";
      backendInd.className = "pop-indicator pop-ind-err";
      backendDet.textContent = "Health check failed";
      editorInd.className = "pop-indicator pop-ind-err";
      editorDet.textContent = "Health check failed";
      return;
    }

    const { immich, backend, editor } = response.health;

    // Immich Server
    if (immich.online) {
      immichInd.className = "pop-indicator pop-ind-ok";
      const ver = immich.version && immich.version.major !== undefined
        ? `v${immich.version.major}.${immich.version.minor}.${immich.version.patch}`
        : "Connected";
      immichDet.textContent = `Online (${ver})`;
    } else {
      immichInd.className = "pop-indicator pop-ind-err";
      immichDet.textContent = immich.error || "Not connected";
    }

    // Backend Daemon
    if (backend.online) {
      backendInd.className = "pop-indicator pop-ind-ok";
      const mount = backend.libraryMount ? "Mounted" : "Direct";
      backendDet.textContent = `Online (${backend.uptime}s uptime, ${mount})`;
    } else {
      backendInd.className = "pop-indicator pop-ind-off";
      backendDet.textContent = "Offline (run `immich-static serve`)";
    }

    // Video Editor Server
    if (editor?.online) {
      editorInd.className = "pop-indicator pop-ind-ok";
      const mount = editor.libraryMount ? "Mounted" : "API";
      editorDet.textContent = `Online (${editor.uptime}s uptime, ${mount})`;
    } else {
      editorInd.className = "pop-indicator pop-ind-off";
      editorDet.textContent = "Offline (run `immich-static editor-serve`)";
    }
  });
}
