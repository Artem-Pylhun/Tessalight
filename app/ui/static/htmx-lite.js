/* Local-first progressive HTMX handler & workspace sync (zero external CDN dependencies). */

const PANEL_ROUTES = {
  runs: { url: "/runs", selector: "#runs-panel" },
  approvals: { url: "/approvals", selector: "#approvals-panel" },
  tasks: { url: "/tasks", selector: "#tasks-panel" },
  "work-items": { url: "/work-items", selector: "#work-items-panel" },
  briefing: { url: "/briefing", selector: "#briefing-panel" },
  projects: { url: "/projects", selector: "#projects-panel" },
};

// --- User-interaction guard -------------------------------------------------------------------
// While a pointer button is held (e.g. dragging a scrollbar of the live output box) no background
// poll may swap panels and no stream chunk may rebuild the output: that is what made the drag break
// every ~1s. Native scrollbars do not reliably deliver pointerup, so mouseup / buttons===0 also clear it.
let _pointerHeld = false;
let _pointerHeldTimer = null;
function _endPointerHold() {
  if (!_pointerHeld) return;
  _pointerHeld = false;
  clearTimeout(_pointerHeldTimer);
  document.dispatchEvent(new CustomEvent("tessella:interaction-end"));
}
document.addEventListener("pointerdown", () => {
  _pointerHeld = true;
  clearTimeout(_pointerHeldTimer);
  _pointerHeldTimer = setTimeout(_endPointerHold, 20000); // safety net if the release is never delivered
}, true);
document.addEventListener("mousedown", () => {
  _pointerHeld = true;
}, true);
["pointerup", "pointercancel", "mouseup", "dragend", "blur"].forEach((t) => {
  (t === "blur" ? window : document).addEventListener(t, _endPointerHold, true);
});
document.addEventListener("mousemove", (e) => {
  if (_pointerHeld && e.buttons === 0) _endPointerHold();
}, true);
window.tessellaUserInteracting = () => _pointerHeld;

function showToast(message, kind = "info") {
  const stack = document.querySelector("#toast-stack");
  if (!stack) return;
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => {
    el.remove();
  }, 4200);
}

function formatTracePayloads(root = document) {
  const nodes = root.querySelectorAll(".trace-payload code");
  for (const codeEl of nodes) {
    if (codeEl.dataset.formatted === "1") continue;
    codeEl.dataset.formatted = "1";
    const raw = (codeEl.textContent || "").trim();
    if (raw.startsWith("{") || raw.startsWith("[")) {
      try {
        codeEl.textContent = JSON.stringify(JSON.parse(raw), null, 2);
      } catch (_err) {
        /* Keep raw text when not strict JSON */
      }
    }
  }
}

/**
 * Swap innerHTML into targetEl while strictly preserving:
 * - window.scrollX and window.scrollY
 * - targetEl.scrollTop and targetEl.scrollLeft
 * - scrollable child positions (.traces-list, .live-stream-box, etc.)
 * - pinned-to-bottom state if element was at or near the bottom
 * - <details> open/closed states
 * - live stream output buffer if an active stream was rendering
 */
function safeSwap(targetEl, newHtml, isUserAction = false) {
  if (!targetEl) return;

  // Guard: if #runs-panel is currently showing .run-inspector, never let background pollers or auto-refreshes wipe it!
  if (targetEl.id === "runs-panel" && targetEl.querySelector('.run-inspector')) {
    if (!newHtml.includes('run-inspector') && !isUserAction) {
      return; // Protect active inspector view from being kicked out
    }
  }

  // Never swap a panel out from under a held pointer (scrollbar drag / text selection) - the poller retries later.
  if (!isUserAction && _pointerHeld) return;

  // 1. Save window scroll
  const winX = window.scrollX !== undefined ? window.scrollX : (window.pageXOffset || 0);
  const winY = window.scrollY !== undefined ? window.scrollY : (window.pageYOffset || 0);

  // 2. Save target element scroll
  const targetScrollTop = targetEl.scrollTop;
  const targetScrollLeft = targetEl.scrollLeft;

  // 3. Save internal scrollable elements
  const scrollStates = [];
  const scrollableCandidates = targetEl.querySelectorAll(
    '.traces-list, .live-stream-box, [id^="test-stream-output"], [id], pre, code'
  );
  scrollableCandidates.forEach((el) => {
    if (el.scrollHeight > el.clientHeight || el.scrollTop > 0) {
      const isNearBottom = (el.scrollHeight - el.clientHeight - el.scrollTop) <= 60;
      scrollStates.push({
        id: el.id || null,
        className: el.className || null,
        scrollTop: el.scrollTop,
        scrollLeft: el.scrollLeft,
        isNearBottom: isNearBottom,
      });
    }
  });

  // 4. Save open state of <details> elements
  const openDetails = [];
  targetEl.querySelectorAll('details').forEach((d, idx) => {
    if (d.open) {
      const summary = d.querySelector('summary');
      openDetails.push({
        id: d.id || null,
        className: d.className || null,
        summaryText: summary ? summary.textContent.trim() : null,
        idx: idx,
      });
    }
  });

  // 5. Save active live-stream text buffer if present
  const liveStreamBox = targetEl.querySelector('.live-stream-box');
  let preservedStreamText = null;
  let streamRunId = null;
  if (liveStreamBox) {
    streamRunId = liveStreamBox.getAttribute('data-run-id') || (liveStreamBox.id ? liveStreamBox.id.replace('live-stream-', '') : null);
    const textEl = liveStreamBox.querySelector('.stream-text');
    if (textEl && textEl.textContent) {
      preservedStreamText = textEl.textContent;
    }
  }

  // 6. Perform the innerHTML replacement
  targetEl.innerHTML = newHtml;

  // 7. Format JSON payloads
  formatTracePayloads(targetEl);

  // 8. Restore open state of <details>
  if (openDetails.length > 0) {
    const newDetailsList = targetEl.querySelectorAll('details');
    openDetails.forEach((saved) => {
      let matched = null;
      if (saved.id) {
        try {
          matched = targetEl.querySelector('#' + CSS.escape(saved.id));
        } catch (_e) {}
      }
      if (!matched && saved.className) {
        try {
          const selector = 'details.' + saved.className.trim().split(/\s+/).join('.');
          const candidates = targetEl.querySelectorAll(selector);
          if (candidates.length === 1) {
            matched = candidates[0];
          } else if (candidates.length > 1 && saved.summaryText) {
            candidates.forEach((c) => {
              const sum = c.querySelector('summary');
              if (sum && sum.textContent.trim() === saved.summaryText) matched = c;
            });
          }
        } catch (_e) {}
      }
      if (!matched && newDetailsList[saved.idx]) {
        matched = newDetailsList[saved.idx];
      }
      if (matched) {
        matched.open = true;
      }
    });
  }

  // 9. Restore live-stream-box content if we had an active stream
  if (streamRunId && preservedStreamText) {
    const newStreamBox = targetEl.querySelector('#live-stream-' + streamRunId) ||
      targetEl.querySelector('.live-stream-box[data-run-id="' + streamRunId + '"]');
    if (newStreamBox) {
      const newTextEl = newStreamBox.querySelector('.stream-text');
      if (newTextEl && newTextEl.textContent.length < preservedStreamText.length) {
        newTextEl.textContent = preservedStreamText;
      }
    }
  }

  // 10. Restore scroll states for internal elements
  scrollStates.forEach((saved) => {
    let matchedEl = null;
    if (saved.id) {
      try {
        matchedEl = targetEl.querySelector('#' + CSS.escape(saved.id));
      } catch (_e) {}
    }
    if (!matchedEl && saved.className) {
      try {
        const selector = '.' + saved.className.trim().split(/\s+/).join('.');
        matchedEl = targetEl.querySelector(selector);
      } catch (_e) {}
    }
    if (matchedEl) {
      if (saved.isNearBottom) {
        matchedEl.scrollTop = matchedEl.scrollHeight;
      } else {
        matchedEl.scrollTop = saved.scrollTop;
      }
      matchedEl.scrollLeft = saved.scrollLeft;
    }
  });

  // Handle .traces-list specifically (e.g. Run Inspector)
  const newTracesList = targetEl.querySelector('.traces-list');
  if (newTracesList) {
    const wasSaved = scrollStates.some((s) => s.className && s.className.indexOf('traces-list') !== -1);
    const livePoll = targetEl.querySelector('.live-poll-banner');
    if (livePoll && !wasSaved) {
      // Live run inspector initial open: scroll to bottom to show latest traces!
      newTracesList.scrollTop = newTracesList.scrollHeight;
    }
  }

  // 11. Restore target element scroll
  targetEl.scrollTop = targetScrollTop;
  targetEl.scrollLeft = targetScrollLeft;

  // 12. Restore window scroll (both immediate and on next animation frame)
  window.scrollTo(winX, winY);
  requestAnimationFrame(() => {
    window.scrollTo(winX, winY);
  });

  // 13. Dispatch afterSwap events
  document.dispatchEvent(new CustomEvent('htmxLite:afterSwap', { detail: { target: targetEl } }));
  document.dispatchEvent(new CustomEvent('htmx:afterSwap', { detail: { target: targetEl } }));
}

async function refreshPanelsList(panelAttr) {
  if (!panelAttr) return;
  const keys = panelAttr.split(",").map((s) => s.trim()).filter(Boolean);
  await Promise.all(
    keys.map(async (key) => {
      const cfg = PANEL_ROUTES[key];
      if (!cfg) return;
      const targetEl = document.querySelector(cfg.selector);
      if (!targetEl) return;

      // If #runs-panel is currently displaying .run-inspector, refresh the active inspector instead of kicking the user out!
      if (key === "runs" && targetEl.querySelector('.run-inspector')) {
        const inspector = targetEl.querySelector('.run-inspector');
        const inspectRunId = inspector.getAttribute('data-run-id');
        if (inspectRunId) {
          try {
            const resp = await fetch(`/runs/${encodeURIComponent(inspectRunId)}/inspect`, {
              method: "GET",
              credentials: "same-origin",
              headers: { "HX-Request": "true" },
            });
            if (resp.ok) {
              const html = await resp.text();
              safeSwap(targetEl, html);
            }
          } catch (_err) {}
        }
        return;
      }

      try {
        const resp = await fetch(cfg.url, {
          method: "GET",
          credentials: "same-origin",
          headers: { "HX-Request": "true" },
        });
        if (resp.ok) {
          const html = await resp.text();
          safeSwap(targetEl, html);
        }
      } catch (_err) {
        /* Ignore transient refresh failures */
      }
    })
  );
}

async function submitHxForm(form) {
  const hxPost = form.getAttribute("hx-post");
  const hxTarget = form.getAttribute("hx-target");
  if (!hxPost || !hxTarget) return false;

  const targetEl = document.querySelector(hxTarget);
  if (!targetEl) {
    form.submit();
    return true;
  }

  const submitBtn = form.querySelector('button[type="submit"]');
  if (submitBtn) submitBtn.classList.add("is-loading");

  try {
    const headers = { "HX-Request": "true" };
    if (hxTarget) headers["HX-Target"] = hxTarget;
    const response = await fetch(hxPost, {
      method: "POST",
      body: new FormData(form),
      credentials: "same-origin",
      headers: headers,
    });

    if (response.ok) {
      const redirectUrl = response.headers.get("HX-Redirect");
      if (redirectUrl) {
        window.location.href = redirectUrl;
        return true;
      }
      if (response.headers.get("HX-Refresh") === "true") {
        window.location.reload();
        return true;
      }
      const trigger = response.headers.get("HX-Trigger");
      if (trigger) {
        try {
          const parsed = JSON.parse(trigger);
          if (parsed.showToast) {
            const msg = typeof parsed.showToast === "object" ? parsed.showToast.message : parsed.showToast;
            const kind = typeof parsed.showToast === "object" ? (parsed.showToast.kind || "info") : "info";
            showToast(msg, kind);
          }
        } catch (_e) {
          showToast(trigger, "info");
        }
      }
      const html = await response.text();
      safeSwap(targetEl, html, true);
      const extraPanels = form.getAttribute("data-refresh-panels");
      if (extraPanels) {
        await refreshPanelsList(extraPanels);
      }
    } else {
      let detail = `Request failed (${response.status})`;
      try {
        const errJson = await response.json();
        if (errJson && errJson.detail) detail = errJson.detail;
      } catch (_e) {
        /* Fallback to status code */
      }
      showToast(detail, "error");
    }
  } catch (_netErr) {
    showToast("Local server connection error.", "error");
  } finally {
    if (submitBtn) submitBtn.classList.remove("is-loading");
  }
  return true;
}

document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  if (!form.getAttribute("hx-post") || !form.getAttribute("hx-target")) return;
  event.preventDefault();
  await submitHxForm(form);
});

document.addEventListener("change", async (event) => {
  const el = event.target;
  if (!(el instanceof HTMLSelectElement)) return;
  if (el.getAttribute("data-autosubmit") !== "true") return;
  const form = el.closest("form");
  if (form && form.getAttribute("hx-post")) {
    await submitHxForm(form);
    showToast(`Default agent set to ${el.value}`, "ok");
  }
});

document.addEventListener("click", async (event) => {
  const originEl = event.target instanceof Element ? event.target.closest("[hx-get]") : null;
  if (!originEl) return;
  const trigger = originEl.getAttribute("hx-trigger") || "";
  if (trigger.startsWith("every")) return;
  if (originEl.dataset.loaded === "1" && trigger.includes("once")) return;

  const hxGet = originEl.getAttribute("hx-get");
  const hxTarget = originEl.getAttribute("hx-target");
  if (!hxGet || !hxTarget) return;

  const targetEl = document.querySelector(hxTarget);
  if (!targetEl) return;

  originEl.dataset.loaded = "1";
  try {
    const headers = { "HX-Request": "true" };
    if (hxTarget) headers["HX-Target"] = hxTarget;
    const response = await fetch(hxGet, {
      method: "GET",
      credentials: "same-origin",
      headers: headers,
    });

    if (response.ok) {
      const html = await response.text();
      safeSwap(targetEl, html, true);
    } else {
      safeSwap(targetEl, `<div class="toast toast-error">Failed to load content (${response.status})</div>`, true);
    }
  } catch (_err) {
    safeSwap(targetEl, `<div class="toast toast-error">Connection error loading content.</div>`, true);
  }
});

// Live input triggers: hx-get on <input> with hx-trigger="keyup changed delay:250ms" sends the value as `q`.
const _inputDebounce = new WeakMap();
const _inputLast = new WeakMap();
document.addEventListener("keyup", (event) => {
  const el = event.target;
  if (!(el instanceof HTMLInputElement)) return;
  const hxGet = el.getAttribute("hx-get");
  const hxTarget = el.getAttribute("hx-trigger") ? el.getAttribute("hx-target") : null;
  const trigger = el.getAttribute("hx-trigger") || "";
  if (!hxGet || !hxTarget || !trigger.startsWith("keyup")) return;
  if (trigger.includes("changed") && _inputLast.get(el) === el.value) return;
  const dm = trigger.match(/delay:(\d+)(ms|s)?/);
  const delay = dm ? (dm[2] === "s" ? parseInt(dm[1], 10) * 1000 : parseInt(dm[1], 10)) : 0;
  clearTimeout(_inputDebounce.get(el));
  _inputDebounce.set(el, setTimeout(async () => {
    _inputLast.set(el, el.value);
    const targetEl = document.querySelector(hxTarget);
    if (!targetEl) return;
    const sep = hxGet.includes("?") ? "&" : "?";
    const url = hxGet + sep + encodeURIComponent(el.name || "q") + "=" + encodeURIComponent(el.value);
    try {
      const response = await fetch(url, {
        method: "GET",
        credentials: "same-origin",
        headers: { "HX-Request": "true", "HX-Target": hxTarget },
      });
      if (response.ok) safeSwap(targetEl, await response.text(), true);
    } catch (_err) {
      /* Ignore transient search failures */
    }
  }, delay));
});

window.browseDirectory = function (targetInputId, title) {
  const url = '/api/browse-folder' + (title ? '?title=' + encodeURIComponent(title) : '');
  fetch(url, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Accept': 'application/json' },
  })
    .then((res) => res.json())
    .then((data) => {
      if (data && data.path) {
        const el = document.getElementById(targetInputId);
        if (el) {
          el.value = data.path;
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
        }
      }
    })
    .catch((err) => {
      console.error('Directory browse failed:', err);
    });
};

formatTracePayloads(document);

// Expose htmxLite helper globally for programmatic panel sync
window.htmxLite = {
  refresh: () => refreshPanelsList("runs,approvals,tasks,work-items,briefing,projects"),
  refreshPanels: refreshPanelsList,
  safeSwap: safeSwap,
};

document.addEventListener("tessella:refresh", (e) => {
  const panels = (e.detail && e.detail.panels) || "runs,approvals,work-items";
  refreshPanelsList(panels);
});

// Periodic poller respecting per-element intervals and in-flight guard
setInterval(async () => {
  const pollers = document.querySelectorAll('[hx-get][hx-trigger^="every "]');
  const now = Date.now();
  for (const el of pollers) {
    if (el.dataset.polling === "1") continue;

    const trigger = el.getAttribute("hx-trigger") || "";
    const match = trigger.match(/every\s+(\d+(?:\.\d+)?)(s|ms)?/);
    let intervalMs = 2000;
    if (match) {
      const val = parseFloat(match[1]);
      const unit = match[2] || "s";
      intervalMs = unit === "ms" ? val : val * 1000;
    }

    const lastPoll = parseInt(el.dataset.lastPoll || "0", 10);
    if (now - lastPoll < intervalMs) continue;
    if (_pointerHeld) continue; // user is dragging / selecting: retry on the next tick

    const hxGet = el.getAttribute("hx-get");
    const hxTarget = el.getAttribute("hx-target");
    if (!hxGet || !hxTarget) continue;
    const targetEl = document.querySelector(hxTarget);
    if (!targetEl) continue;

    // Guard: never let background generic /runs poll overwrite the active .run-inspector!
    if (targetEl.id === "runs-panel" && targetEl.querySelector('.run-inspector')) {
      if (!hxGet.includes('/inspect')) {
        continue;
      }
    }

    const extraPanels = el.getAttribute("data-refresh-panels");

    el.dataset.polling = "1";
    el.dataset.lastPoll = String(now);

    try {
      const headers = { "HX-Request": "true" };
      if (hxTarget) headers["HX-Target"] = hxTarget;
      const response = await fetch(hxGet, {
        method: "GET",
        credentials: "same-origin",
        headers: headers,
      });
      if (response.ok) {
        const html = await response.text();
        safeSwap(targetEl, html);
        if (extraPanels) {
          await refreshPanelsList(extraPanels);
        }
      }
    } catch (_err) {
      /* Ignore transient local polling errors */
    } finally {
      el.dataset.polling = "0";
    }
  }
}, 500);
