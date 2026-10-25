/* Local-first progressive HTMX handler (zero external CDN dependencies). */
document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  const hxPost = form.getAttribute("hx-post");
  const hxTarget = form.getAttribute("hx-target");
  if (!hxPost || !hxTarget) return;

  event.preventDefault();
  const targetEl = document.querySelector(hxTarget);
  if (!targetEl) {
    form.submit();
    return;
  }

  const response = await fetch(hxPost, {
    method: "POST",
    body: new FormData(form),
    credentials: "same-origin",
    headers: { "HX-Request": "true" },
  });

  if (response.ok) {
    targetEl.innerHTML = await response.text();
  }
});

document.addEventListener("click", async (event) => {
  const originEl = event.target instanceof Element ? event.target.closest("[hx-get]") : null;
  if (!originEl) return;
  const hxGet = originEl.getAttribute("hx-get");
  const hxTarget = originEl.getAttribute("hx-target");
  if (!hxGet || !hxTarget) return;

  event.preventDefault();
  const targetEl = document.querySelector(hxTarget);
  if (!targetEl) return;

  const response = await fetch(hxGet, {
    method: "GET",
    credentials: "same-origin",
    headers: { "HX-Request": "true" },
  });

  if (response.ok) {
    targetEl.innerHTML = await response.text();
  }
});

setInterval(async () => {
  const pollers = document.querySelectorAll('[hx-get][hx-trigger^="every "]');
  for (const el of pollers) {
    const hxGet = el.getAttribute("hx-get");
    const hxTarget = el.getAttribute("hx-target");
    if (!hxGet || !hxTarget) continue;
    const targetEl = document.querySelector(hxTarget);
    if (!targetEl) continue;
    try {
      const response = await fetch(hxGet, {
        method: "GET",
        credentials: "same-origin",
        headers: { "HX-Request": "true" },
      });
      if (response.ok) {
        targetEl.innerHTML = await response.text();
      }
    } catch (_err) {
      /* Ignore transient local polling errors */
    }
  }
}, 1000);
