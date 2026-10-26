/* Local-first progressive HTMX handler & workspace sync (zero external CDN dependencies). */

const PANEL_ROUTES = {
  runs: { url: "/runs", selector: "#runs-panel" },
  approvals: { url: "/approvals", selector: "#approvals-panel" },
  tasks: { url: "/tasks", selector: "#tasks-panel" },
  "work-items": { url: "/work-items", selector: "#work-items-panel" },
  briefing: { url: "/briefing", selector: "#briefing-panel" },
  projects: { url: "/projects", selector: "#projects-panel" },
};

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

async function refreshPanelsList(panelAttr) {
  if (!panelAttr) return;
  const keys = panelAttr.split(",").map((s) => s.trim()).filter(Boolean);
  await Promise.all(
    keys.map(async (key) => {
      const cfg = PANEL_ROUTES[key];
      if (!cfg) return;
      const targetEl = document.querySelector(cfg.selector);
      if (!targetEl) return;
      try {
        const resp = await fetch(cfg.url, {
          method: "GET",
          credentials: "same-origin",
          headers: { "HX-Request": "true" },
        });
        if (resp.ok) {
          targetEl.innerHTML = await resp.text();
          formatTracePayloads(targetEl);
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
    const response = await fetch(hxPost, {
      method: "POST",
      body: new FormData(form),
      credentials: "same-origin",
      headers: { "HX-Request": "true" },
    });

    if (response.ok) {
      targetEl.innerHTML = await response.text();
      formatTracePayloads(targetEl);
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
    const response = await fetch(hxGet, {
      method: "GET",
      credentials: "same-origin",
      headers: { "HX-Request": "true" },
    });

    if (response.ok) {
      targetEl.innerHTML = await response.text();
      formatTracePayloads(targetEl);
    } else {
      targetEl.innerHTML = `<div class="toast toast-error">Failed to load diff (${response.status})</div>`;
    }
  } catch (_err) {
    targetEl.innerHTML = `<div class="toast toast-error">Connection error loading diff.</div>`;
  }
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

setInterval(async () => {
  const pollers = document.querySelectorAll('[hx-get][hx-trigger^="every "]');
  for (const el of pollers) {
    const hxGet = el.getAttribute("hx-get");
    const hxTarget = el.getAttribute("hx-target");
    if (!hxGet || !hxTarget) continue;
    const targetEl = document.querySelector(hxTarget);
    if (!targetEl) continue;
    const extraPanels = el.getAttribute("data-refresh-panels");
    try {
      const response = await fetch(hxGet, {
        method: "GET",
        credentials: "same-origin",
        headers: { "HX-Request": "true" },
      });
      if (response.ok) {
        targetEl.innerHTML = await response.text();
        formatTracePayloads(targetEl);
        if (extraPanels) {
          await refreshPanelsList(extraPanels);
        }
      }
    } catch (_err) {
      /* Ignore transient local polling errors */
    }
  }
}, 1200);
