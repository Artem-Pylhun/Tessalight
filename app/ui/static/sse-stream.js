/**
 * Real-Time SSE Agent Output Streaming for Tessella Project Companion.
 * Connects to /runs/{run_id}/stream to stream trace and thought logs in real time.
 */
(function() {
  'use strict';

  var activeStreams = {};
  var streamBuffers = {};

  function escapeHtml(str) {
    return String(str || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function interacting() {
    return !!(window.tessellaUserInteracting && window.tessellaUserInteracting());
  }

  function nearBottom(box) {
    return (box.scrollHeight - box.clientHeight - box.scrollTop) <= 60;
  }

  // Full rebuild of the output box. Used only for the first render, re-syncs after a panel swap and
  // the final flush: it keeps the user's scroll position unless they were already near the bottom.
  function renderFormattedStream(textEl, rawText) {
    if (!textEl) return;
    var box = textEl.closest ? textEl.closest('.live-stream-box') : null;
    var wasNear = box ? nearBottom(box) : true;
    var prevTop = box ? box.scrollTop : 0;
    var cleaned = String(rawText || '').replace(/^\n+/, '');
    textEl.setAttribute('data-raw-length', String(rawText ? rawText.length : 0));
    textEl.innerHTML = formatStreamHtml(cleaned);
    if (box) box.scrollTop = wasNear ? box.scrollHeight : prevTop;
  }

  // Cheap live path: append only the new chunk (no rebuild, so selection and scrollbar drags survive).
  function appendFormattedChunk(textEl, fullBuffer, addedText) {
    var prevLen = parseInt(textEl.getAttribute('data-raw-length') || '0', 10);
    if (!prevLen || prevLen !== fullBuffer.length - addedText.length) {
      renderFormattedStream(textEl, fullBuffer);
      return;
    }
    var box = textEl.closest ? textEl.closest('.live-stream-box') : null;
    var wasNear = box ? nearBottom(box) : true;
    textEl.insertAdjacentHTML('beforeend', formatStreamHtml(addedText));
    textEl.setAttribute('data-raw-length', String(fullBuffer.length));
    if (box && wasNear) box.scrollTop = box.scrollHeight;
  }

  function formatStreamHtml(cleaned) {
    var html = escapeHtml(cleaned);
    // Highlight tool call / proposal status markers
    html = html.replace(
      /(\[(?:📋 PLAN PROPOSAL|❓ QUESTION|❌ ERROR|🔧 Tool Call:[^\]]+|TOOL_RESULT)\])/g,
      '<span class="stream-badge">$1</span>'
    );
    html = html.replace(
      /(🔧 \[Tool Call: [^\]]+\])/g,
      '<span class="stream-badge">$1</span>'
    );
    // Highlight JSON tool names & step titles when model streams raw JSON tool calls
    html = html.replace(
      /&quot;(name|tool|title|step|path|file_path)&quot;\s*:\s*&quot;([^&]+)&quot;/g,
      '<span class="stream-json-key">&quot;$1&quot;</span>: <span class="stream-json-val">&quot;$2&quot;</span>'
    );
    // Highlight Markdown bold **text** and `inline code`
    html = html.replace(/\*\*([^*]+)\*\*/g, '<strong class="stream-bold">$1</strong>');
    html = html.replace(/`([^`\n]+)`/g, '<code class="stream-code">$1</code>');
    return html;
  }

  var pendingFlush = {};

  function flushPending() {
    Object.keys(pendingFlush).forEach(function(runId) {
      delete pendingFlush[runId];
      var box = document.getElementById('live-stream-' + runId) ||
        document.querySelector('[data-stream-run-id="' + runId + '"] .live-stream-box');
      var t = box ? box.querySelector('.stream-text') : null;
      if (t && streamBuffers[runId]) renderFormattedStream(t, streamBuffers[runId]);
    });
  }
  document.addEventListener('tessella:interaction-end', flushPending);

  function initStreams() {
    var streamElements = document.querySelectorAll('[data-stream-run-id]');
    streamElements.forEach(function(el) {
      var runId = el.getAttribute('data-stream-run-id');
      if (!runId) return;

      var streamBox = el.querySelector('.live-stream-box') || document.getElementById('live-stream-' + runId);
      var textEl = streamBox ? streamBox.querySelector('.stream-text') : null;

      // If stream buffer already exists in memory and DOM element was swapped by HTMX, re-sync text!
      var currentRawLen = textEl ? parseInt(textEl.getAttribute('data-raw-length') || '0', 10) : 0;
      if (textEl && streamBuffers[runId] && currentRawLen < streamBuffers[runId].length) {
        if (interacting()) {
          pendingFlush[runId] = true;
        } else {
          renderFormattedStream(textEl, streamBuffers[runId]);
        }
      }

      if (activeStreams[runId]) return;

      try {
        var source = new EventSource('/runs/' + runId + '/stream');
        activeStreams[runId] = source;
        if (!streamBuffers[runId] && textEl && textEl.textContent) {
          streamBuffers[runId] = textEl.textContent;
          renderFormattedStream(textEl, streamBuffers[runId]);
        }

        source.addEventListener('trace', function(e) {
          try {
            var data = JSON.parse(e.data);
            var ev = data.event || {};
            var evType = ev.event_type || 'TRACE';
            var chunk = '';
            var isDelta = false;

            var pData = {};
            if (ev.payload_json) {
              try {
                pData = typeof ev.payload_json === 'string' ? JSON.parse(ev.payload_json) : ev.payload_json;
              } catch (pe) {}
            }

            if (pData.text !== undefined && pData.text !== null && pData.text !== '') {
              chunk = String(pData.text);
              isDelta = Boolean(pData.stream_delta);
            } else if (pData.question) {
              chunk = '\n[❓ QUESTION] ' + pData.question + '\n';
            } else if (pData.error) {
              chunk = '\n[❌ ERROR] ' + pData.error + '\n';
            } else if (pData.title && evType === 'PROPOSAL') {
              chunk = '\n[📋 PLAN PROPOSAL] ' + pData.title + '\n';
            } else if (pData.applied_writes && Array.isArray(pData.applied_writes)) {
              chunk = '\n[TOOL_RESULT] Wrote files: ' + pData.applied_writes.join(', ') + '\n';
            } else if (ev.tool_name) {
              chunk = '\n[' + evType + '] 🔧 ' + ev.tool_name + '\n';
            } else if (ev.message) {
              chunk = '\n[' + evType + '] ' + ev.message + '\n';
            } else if (ev.payload_snippet) {
              chunk = '\n' + ev.payload_snippet + '\n';
            }

            if (chunk) {
              var prev = streamBuffers[runId] || '';
              if (isDelta) {
                streamBuffers[runId] = prev + chunk;
              } else {
                var needsNewline = prev.length > 0 && !prev.endsWith('\n') && !chunk.startsWith('\n');
                streamBuffers[runId] = prev + (needsNewline ? '\n' : '') + chunk;
              }
              var addedText = streamBuffers[runId].slice(prev.length);

              // Dynamically find streamBox in the current DOM in case HTMX swapped it
              var currentBox = document.getElementById('live-stream-' + runId) ||
                (document.querySelector('[data-stream-run-id="' + runId + '"] .live-stream-box'));
              if (currentBox) {
                var currentText = currentBox.querySelector('.stream-text');
                if (currentText) {
                  if (interacting()) {
                    pendingFlush[runId] = true; // user is dragging the scrollbar / selecting: render on release
                  } else {
                    appendFormattedChunk(currentText, streamBuffers[runId], addedText);
                  }
                }
              }
            }
          } catch (err) {}
        });

        source.addEventListener('status', function(e) {
          try {
            var data = JSON.parse(e.data);
            var status = data.status;
            if (['COMPLETED', 'FAILED', 'CANCELLED', 'PAUSED_ON_USER'].indexOf(status) !== -1) {
              cleanupStream(runId);
              refreshPanels(runId, status, data.work_item_id);
            }
          } catch (err) {}
        });

        source.addEventListener('done', function(e) {
          var wasActive = !!activeStreams[runId];
          cleanupStream(runId);
          if (!wasActive) return;
          var d = {};
          try { d = JSON.parse(e.data); } catch (err) {}
          refreshPanels(runId, d.status || 'finished', d.work_item_id);
        });

        source.onerror = function() {
          cleanupStream(runId);
        };
      } catch (err) {}
    });
  }

  function cleanupStream(runId) {
    if (activeStreams[runId]) {
      try {
        activeStreams[runId].close();
      } catch (e) {}
      delete activeStreams[runId];
    }
  }

  var cockpitReloadPending = false;

  function userIsTyping() {
    var el = document.activeElement;
    if (!el) return false;
    var tag = (el.tagName || '').toLowerCase();
    return (tag === 'textarea' || (tag === 'input' && el.type !== 'hidden' && el.type !== 'submit')) && !!el.value;
  }

  // The cockpit has no swappable legacy panels: reload it in place (same view, same card)
  // so the card status, stepper and inline approvals reflect the finished run.
  function reloadCockpit(runId, status, workItemId) {
    if (cockpitReloadPending) return;
    var label = 'Run #' + runId + ' ' + String(status || 'finished').toLowerCase().replace(/_/g, ' ');
    if (userIsTyping()) {
      if (window.showToast) showToast(label + ' — click Sync to refresh.', 'info');
      return;
    }
    cockpitReloadPending = true;
    var view = 'workstation';
    try { view = sessionStorage.getItem('tessella-cockpit-view') || 'workstation'; } catch (e) {}
    var wi = workItemId;
    if (!wi) {
      var openCard = document.querySelector('.wf-card.open[data-wi]');
      if (openCard) wi = openCard.getAttribute('data-wi');
    }
    var url = '/?view=' + encodeURIComponent(view) + '&toast=' + encodeURIComponent(label);
    if (wi && view === 'workstation' && /^\d+$/.test(String(wi))) url += '&wi=' + encodeURIComponent(wi);
    location.replace(url);
  }

  function refreshPanels(runId, status, workItemId) {
    setTimeout(function() {
      if (document.getElementById('cockpit-center-stage') && !document.getElementById('work-items-panel')) {
        reloadCockpit(runId, status, workItemId);
        return;
      }
      if (window.htmxLite && window.htmxLite.refreshPanels) {
        window.htmxLite.refreshPanels('approvals,runs,work-items,tasks');
      } else {
        var event = new CustomEvent('tessella:refresh', {
          bubbles: true,
          detail: { panels: 'approvals,runs,work-items,tasks' }
        });
        document.dispatchEvent(event);
      }
    }, 400);
  }

  window.startWorktreeTestStream = function(wiId) {
    var term = document.getElementById('test-stream-terminal-' + wiId);
    var output = document.getElementById('test-stream-output-' + wiId);
    var status = document.getElementById('test-stream-status-' + wiId);

    if (term) term.style.display = 'block';
    if (output) output.textContent = '⏳ Initializing test runner...\n';
    if (status) {
      status.textContent = 'Running...';
      status.style.color = '#38bdf8';
    }

    try {
      var source = new EventSource('/work-items/' + wiId + '/test-stream');

      source.addEventListener('start', function(e) {
        try {
          var d = JSON.parse(e.data);
          var curOutput = document.getElementById('test-stream-output-' + wiId) || output;
          if (curOutput) curOutput.textContent = '▶ Executing: ' + d.command + '\n\n';
        } catch(err) {}
      });

      source.addEventListener('log', function(e) {
        try {
          var d = JSON.parse(e.data);
          var curOutput = document.getElementById('test-stream-output-' + wiId) || output;
          if (curOutput) {
            var isNearBottom = (curOutput.scrollHeight - curOutput.clientHeight - curOutput.scrollTop) <= 60;
            curOutput.textContent += d.line + '\n';
            if (isNearBottom) {
              curOutput.scrollTop = curOutput.scrollHeight;
            }
          }
        } catch(err) {}
      });

      source.addEventListener('result', function(e) {
        try {
          var d = JSON.parse(e.data);
          var curStatus = document.getElementById('test-stream-status-' + wiId) || status;
          if (curStatus) {
            if (d.passed) {
              curStatus.textContent = '✔ Passed (' + (d.duration_ms / 1000).toFixed(2) + 's)';
              curStatus.style.color = '#34d399';
            } else if (d.status === 'setup_error') {
              curStatus.textContent = '⚠ Test command could not run (' + (d.reason || 'setup error') + ')';
              curStatus.style.color = '#fbbf24';
            } else {
              curStatus.textContent = '✖ Failed (Exit ' + d.exit_code + ')';
              curStatus.style.color = '#f87171';
            }
          }
        } catch(err) {}
      });

      source.addEventListener('done', function(e) {
        source.close();
        refreshPanels();
      });

      source.addEventListener('error', function(e) {
        source.close();
        var curStatus = document.getElementById('test-stream-status-' + wiId) || status;
        if (curStatus) {
          curStatus.textContent = 'Execution finished or disconnected';
        }
      });
    } catch(err) {
      if (output) output.textContent += '\nStream error: ' + err.message;
    }
  };

  document.addEventListener('DOMContentLoaded', initStreams);
  document.addEventListener('htmx:afterSwap', initStreams);
  document.addEventListener('htmxLite:afterSwap', initStreams);
  // Also poll DOM occasionally in case dynamic content was injected
  setInterval(initStreams, 1500);
})();
