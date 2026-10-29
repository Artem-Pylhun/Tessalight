/**
 * Real-Time SSE Agent Output Streaming for Tessella Project Companion.
 * Connects to /runs/{run_id}/stream to stream trace and thought logs in real time.
 */
(function() {
  'use strict';

  var activeStreams = {};

  function initStreams() {
    var streamElements = document.querySelectorAll('[data-stream-run-id]');
    streamElements.forEach(function(el) {
      var runId = el.getAttribute('data-stream-run-id');
      if (!runId || activeStreams[runId]) return;

      var streamBox = el.querySelector('.live-stream-box') || document.getElementById('live-stream-' + runId);
      var textEl = streamBox ? streamBox.querySelector('.stream-text') : null;

      try {
        var source = new EventSource('/runs/' + runId + '/stream');
        activeStreams[runId] = source;

        source.addEventListener('trace', function(e) {
          try {
            var data = JSON.parse(e.data);
            var ev = data.event || {};
            var evType = ev.event_type || 'TRACE';
            var line = '';

            if (ev.tool_name) {
              line = '\n[' + evType + '] 🔧 ' + ev.tool_name;
            } else if (ev.message) {
              line = '\n[' + evType + '] ' + ev.message;
            } else if (ev.payload_snippet) {
              line = '\n' + ev.payload_snippet;
            }

            if (textEl && line) {
              textEl.textContent += line;
              if (streamBox) {
                streamBox.scrollTop = streamBox.scrollHeight;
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
              refreshPanels();
            }
          } catch (err) {}
        });

        source.addEventListener('done', function() {
          cleanupStream(runId);
          refreshPanels();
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

  function refreshPanels() {
    // Trigger auto-refresh for work-items and runs panels
    setTimeout(function() {
      var wiPanel = document.getElementById('work-items-panel');
      if (wiPanel) {
        var refreshBtn = wiPanel.querySelector('[data-auto-refresh]');
        if (refreshBtn) {
          refreshBtn.click();
        } else {
          // Trigger HTMX refresh if htmxLite is present
          if (window.htmxLite && window.htmxLite.refresh) {
            window.htmxLite.refresh();
          } else {
            var event = new CustomEvent('tessella:refresh', { bubbles: true });
            document.dispatchEvent(event);
          }
        }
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
          if (output) output.textContent = '▶ Executing: ' + d.command + '\n\n';
        } catch(err) {}
      });

      source.addEventListener('log', function(e) {
        try {
          var d = JSON.parse(e.data);
          if (output) {
            output.textContent += d.line + '\n';
            output.scrollTop = output.scrollHeight;
          }
        } catch(err) {}
      });

      source.addEventListener('result', function(e) {
        try {
          var d = JSON.parse(e.data);
          if (status) {
            if (d.passed) {
              status.textContent = '✔ Passed (' + (d.duration_ms / 1000).toFixed(2) + 's)';
              status.style.color = '#34d399';
            } else {
              status.textContent = '✖ Failed (Exit ' + d.exit_code + ')';
              status.style.color = '#f87171';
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
        if (status) {
          status.textContent = 'Execution finished or disconnected';
        }
      });
    } catch(err) {
      if (output) output.textContent += '\nStream error: ' + err.message;
    }
  };

  document.addEventListener('DOMContentLoaded', initStreams);
  document.addEventListener('htmx:afterSwap', initStreams);
  document.addEventListener('htmxLite:afterSwap', initStreams);
  // Also poll DOM occasionally in case HTMX replaced content
  setInterval(initStreams, 1500);
})();
