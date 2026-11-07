/**
 * Real-Time SSE Agent Output Streaming for Tessella Project Companion.
 * Connects to /runs/{run_id}/stream to stream trace and thought logs in real time.
 */
(function() {
  'use strict';

  var activeStreams = {};
  var streamBuffers = {};

  function initStreams() {
    var streamElements = document.querySelectorAll('[data-stream-run-id]');
    streamElements.forEach(function(el) {
      var runId = el.getAttribute('data-stream-run-id');
      if (!runId) return;

      var streamBox = el.querySelector('.live-stream-box') || document.getElementById('live-stream-' + runId);
      var textEl = streamBox ? streamBox.querySelector('.stream-text') : null;

      // If stream buffer already exists in memory and DOM element is empty/shorter, re-sync text!
      if (textEl && streamBuffers[runId] && textEl.textContent.length < streamBuffers[runId].length) {
        textEl.textContent = streamBuffers[runId];
        if (streamBox) {
          streamBox.scrollTop = streamBox.scrollHeight;
        }
      }

      if (activeStreams[runId]) return;

      try {
        var source = new EventSource('/runs/' + runId + '/stream');
        activeStreams[runId] = source;
        if (!streamBuffers[runId] && textEl && textEl.textContent) {
          streamBuffers[runId] = textEl.textContent;
        }

        source.addEventListener('trace', function(e) {
          try {
            var data = JSON.parse(e.data);
            var ev = data.event || {};
            var evType = ev.event_type || 'TRACE';
            var line = '';

            var pData = {};
            if (ev.payload_json) {
              try {
                pData = typeof ev.payload_json === 'string' ? JSON.parse(ev.payload_json) : ev.payload_json;
              } catch (pe) {}
            }

            if (pData.text) {
              line = '\n' + pData.text;
            } else if (pData.question) {
              line = '\n[❓ QUESTION] ' + pData.question;
            } else if (pData.error) {
              line = '\n[❌ ERROR] ' + pData.error;
            } else if (pData.title && evType === 'PROPOSAL') {
              line = '\n[📋 PLAN PROPOSAL] ' + pData.title;
            } else if (ev.tool_name) {
              line = '\n[' + evType + '] 🔧 ' + ev.tool_name;
            } else if (ev.message) {
              line = '\n[' + evType + '] ' + ev.message;
            } else if (ev.payload_snippet) {
              line = '\n' + ev.payload_snippet;
            }

            if (line) {
              streamBuffers[runId] = (streamBuffers[runId] || '') + line;

              // Dynamically find streamBox in the current DOM in case HTMX swapped it
              var currentBox = document.getElementById('live-stream-' + runId) ||
                (document.querySelector('[data-stream-run-id="' + runId + '"] .live-stream-box'));
              if (currentBox) {
                var currentText = currentBox.querySelector('.stream-text');
                if (currentText) {
                  var isNearBottom = (currentBox.scrollHeight - currentBox.clientHeight - currentBox.scrollTop) <= 60;
                  currentText.textContent = streamBuffers[runId];
                  if (isNearBottom) {
                    currentBox.scrollTop = currentBox.scrollHeight;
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
    setTimeout(function() {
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
