/**
 * Local Voice Dictation and Hands-Free Commands for Tessella Project Companion.
 * Uses standard browser-native Web Speech API (zero external cloud dependencies, zero cost).
 */
(function() {
  'use strict';

  var SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  var recognition = null;
  var activeBtn = null;
  var activeTarget = null;
  var isListening = false;

  function showToast(message, type) {
    var stack = document.getElementById('toast-stack');
    if (!stack) return;
    var toast = document.createElement('div');
    toast.className = 'toast toast-' + (type || 'info');
    toast.textContent = message;
    stack.appendChild(toast);
    setTimeout(function() {
      if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, 4000);
  }

  function playAudioChime() {
    try {
      var AudioContext = window.AudioContext || window.webkitAudioContext;
      if (!AudioContext) return;
      var ctx = new AudioContext();
      var osc = ctx.createOscillator();
      var gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(587.33, ctx.currentTime); // D5
      osc.frequency.exponentialRampToValueAtTime(880, ctx.currentTime + 0.12); // A5
      gain.gain.setValueAtTime(0.15, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.25);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.25);
    } catch (e) {}
  }

  function handleVoiceCommand(transcript) {
    var text = (transcript || '').toLowerCase().trim();
    if (!text) return false;

    // 1. "run tests" or "test worktree"
    if (text === 'run tests' || text === 'run test' || text === 'test worktree') {
      var testBtn = document.querySelector('form[action*="/run-tests"] button[type="submit"], button[hx-post*="/run-tests"]');
      if (testBtn) {
        playAudioChime();
        showToast('Voice Command: Executing automated worktree tests...', 'info');
        testBtn.click();
        return true;
      }
      showToast('No active worktree test suite found to execute.', 'warn');
      return true;
    }

    // 2. "sync main" or "pull main"
    if (text === 'sync main' || text === 'pull main' || text === 'sync with main') {
      var syncBtn = document.querySelector('form[action*="/sync-main"] button[type="submit"], button[hx-post*="/sync-main"]');
      if (syncBtn) {
        playAudioChime();
        showToast('Voice Command: Syncing worktree with default branch...', 'info');
        syncBtn.click();
        return true;
      }
      showToast('No active worktree sync button found.', 'warn');
      return true;
    }

    // 3. "focus <workspace-name>"
    if (text.indexOf('focus ') === 0) {
      var targetName = text.slice(6).trim();
      var tabs = document.querySelectorAll('.workspace-tab, .project-tab, [data-project-slug], .tab-item');
      var matchedTab = null;
      for (var j = 0; j < tabs.length; j++) {
        var tabText = (tabs[j].textContent || '').toLowerCase().trim();
        var tabSlug = (tabs[j].getAttribute('data-project-slug') || '').toLowerCase().trim();
        if (tabText.indexOf(targetName) !== -1 || tabSlug.indexOf(targetName) !== -1) {
          matchedTab = tabs[j];
          break;
        }
      }
      if (matchedTab) {
        playAudioChime();
        showToast('Voice Command: Focusing workspace "' + targetName + '"', 'info');
        matchedTab.click();
        return true;
      }
      showToast('Workspace "' + targetName + '" not found in tabs.', 'warn');
      return true;
    }

    // 4. "review pr" or "open pr" or "pr review"
    if (text === 'review pr' || text === 'open pr' || text === 'pr review' || text === 'toggle pr') {
      var prDrawer = document.querySelector('.pr-review-drawer, details.pr-drawer, .diff-drawer, details.diff-container');
      if (prDrawer) {
        playAudioChime();
        showToast('Voice Command: Toggling PR review drawer', 'info');
        if (prDrawer.tagName === 'DETAILS') {
          prDrawer.open = !prDrawer.open;
        } else {
          var sum = prDrawer.querySelector('summary') || prDrawer;
          sum.click();
        }
        return true;
      }
      var prBtn = document.querySelector('button[title*="Review"], .btn-pr-review');
      if (prBtn) {
        playAudioChime();
        showToast('Voice Command: Opening PR review', 'info');
        prBtn.click();
        return true;
      }
      showToast('No PR review drawer found to toggle.', 'warn');
      return true;
    }

    return false;
  }

  function stopListening() {
    if (recognition && isListening) {
      try {
        recognition.stop();
      } catch (e) {}
    }
    isListening = false;
    if (activeBtn) {
      activeBtn.classList.remove('voice-listening');
      activeBtn.title = 'Click to dictate with voice';
      var label = activeBtn.querySelector('.voice-label');
      if (label) label.textContent = 'Voice';
      activeBtn = null;
      activeTarget = null;
    }
  }

  function startListening(btn, targetEl) {
    if (!SpeechRecognition) {
      showToast('Voice recognition is not supported in this browser. Use Microsoft Edge or Google Chrome.', 'error');
      return;
    }

    stopListening();

    try {
      recognition = new SpeechRecognition();
      recognition.continuous = false;
      recognition.interimResults = false;
      recognition.lang = 'en-US';

      recognition.onstart = function() {
        isListening = true;
        activeBtn = btn;
        activeTarget = targetEl;
        btn.classList.add('voice-listening');
        btn.title = 'Listening... Click to stop voice listening';
        var label = btn.querySelector('.voice-label');
        if (label) label.textContent = 'Listening...';
      };

      recognition.onresult = function(event) {
        var finalTranscript = '';
        for (var i = event.resultIndex; i < event.results.length; ++i) {
          if (event.results[i].isFinal) {
            finalTranscript += event.results[i][0].transcript;
          }
        }
        var cleanFinal = finalTranscript.trim();
        if (cleanFinal) {
          // Check for hands-free voice shortcuts first
          var handled = handleVoiceCommand(cleanFinal);
          if (handled) {
            return;
          }

          // Fall back gracefully to standard dictation target
          if (activeTarget) {
            var current = activeTarget.value || '';
            var separator = (current && !current.endsWith(' ') && !current.endsWith('\n')) ? ' ' : '';
            activeTarget.value = current + separator + cleanFinal;
            activeTarget.dispatchEvent(new Event('input', { bubbles: true }));
            activeTarget.dispatchEvent(new Event('change', { bubbles: true }));
          }
        }
      };

      recognition.onerror = function(event) {
        if (event.error === 'network') {
          showToast('Voice network issue in browser: press Win + H for instant Windows dictation', 'warning');
        } else if (event.error !== 'no-speech') {
          showToast('Voice error: ' + event.error, 'error');
        }
        stopListening();
      };

      recognition.onend = function() {
        stopListening();
      };

      recognition.start();
    } catch (err) {
      showToast('Failed to start microphone: ' + (err.message || err), 'error');
      stopListening();
    }
  }

  document.addEventListener('click', function(e) {
    var btn = e.target.closest('.btn-voice-dictation');
    if (!btn) return;
    e.preventDefault();

    if (activeBtn === btn && isListening) {
      stopListening();
      return;
    }

    var targetSelector = btn.getAttribute('data-voice-target');
    var targetEl = targetSelector ? document.querySelector(targetSelector) : null;
    if (!targetEl) {
      var form = btn.closest('form');
      if (form) {
        targetEl = form.querySelector('input[type="text"], textarea');
      }
    }

    // Allow voice shortcuts even if no input target is found!
    if (targetEl) {
      targetEl.focus();
    }
    startListening(btn, targetEl);
  });

  window.TessellaVoice = {
    handleVoiceCommand: handleVoiceCommand,
    playAudioChime: playAudioChime,
    showToast: showToast,
    startListening: startListening,
    stopListening: stopListening,
  };
})();
