/**
 * Local Voice Dictation for Tessella Project Companion.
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
      showToast('Voice dictation is not supported in this browser. Use Microsoft Edge or Google Chrome.', 'error');
      return;
    }

    stopListening();

    try {
      recognition = new SpeechRecognition();
      recognition.continuous = true;
      recognition.interimResults = true;
      recognition.lang = navigator.language || 'en-US';

      recognition.onstart = function() {
        isListening = true;
        activeBtn = btn;
        activeTarget = targetEl;
        btn.classList.add('voice-listening');
        btn.title = 'Listening... Click to stop dictation';
        var label = btn.querySelector('.voice-label');
        if (label) label.textContent = 'Listening...';
      };

      recognition.onresult = function(event) {
        if (!activeTarget) return;
        var finalTranscript = '';
        for (var i = event.resultIndex; i < event.results.length; ++i) {
          if (event.results[i].isFinal) {
            finalTranscript += event.results[i][0].transcript;
          }
        }
        if (finalTranscript.trim()) {
          var current = activeTarget.value || '';
          var separator = (current && !current.endsWith(' ') && !current.endsWith('\n')) ? ' ' : '';
          activeTarget.value = current + separator + finalTranscript.trim();
          activeTarget.dispatchEvent(new Event('input', { bubbles: true }));
          activeTarget.dispatchEvent(new Event('change', { bubbles: true }));
        }
      };

      recognition.onerror = function(event) {
        if (event.error !== 'no-speech') {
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

    if (!targetEl) {
      showToast('No target text input found for voice dictation.', 'warn');
      return;
    }

    startListening(btn, targetEl);
  });
})();
