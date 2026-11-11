/**
 * Command Palette (Ctrl+K / Cmd+K)
 * Fast spotlight-style quick launcher for workspaces, work items, and developer actions.
 */
(function() {
  var isMac = navigator.platform.toUpperCase().indexOf('MAC') >= 0;
  var paletteBackdrop = null;
  var selectedIndex = 0;
  var currentItems = [];

  function ensurePaletteElements() {
    if (paletteBackdrop) return;

    paletteBackdrop = document.createElement('div');
    paletteBackdrop.className = 'command-palette-backdrop';
    paletteBackdrop.style.display = 'none';

    paletteBackdrop.innerHTML =
      '<div class="command-palette-modal" onclick="event.stopPropagation()">' +
        '<div class="palette-input-wrap">' +
          '<span style="font-size:var(--fs-md); color:var(--accent);">&#9889;</span>' +
          '<input type="text" class="palette-input" id="palette-search-input" placeholder="Type a command, project, or work item..." autocomplete="off">' +
          '<span class="palette-kbd">ESC</span>' +
        '</div>' +
        '<ul class="palette-list" id="palette-items-list"></ul>' +
      '</div>';

    paletteBackdrop.addEventListener('click', closePalette);
    document.body.appendChild(paletteBackdrop);

    var input = document.getElementById('palette-search-input');
    input.addEventListener('input', function(e) {
      renderPaletteItems(e.target.value);
    });

    input.addEventListener('keydown', function(e) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        moveSelection(1);
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        moveSelection(-1);
      } else if (e.key === 'Enter') {
        e.preventDefault();
        executeSelectedItem();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        closePalette();
      }
    });
  }

  function getDynamicItems() {
    var items = [
      {
        id: 'action-client-report',
        title: 'Generate Client Progress & Release Report',
        icon: '📋',
        category: 'Report',
        run: function() {
          var reportBtn = document.querySelector('[hx-get*="client-report"]');
          if (reportBtn) {
            reportBtn.click();
          } else {
            alert('Select an active workspace to generate a client progress report.');
          }
        }
      },
      {
        id: 'action-intake',
        title: 'Client Feature Intake & Pre-Plan',
        icon: '📋',
        category: 'Action',
        run: function() {
          var details = document.querySelector('.client-intake-details');
          if (details) {
            details.open = true;
            var input = document.getElementById('intake-title');
            if (input) input.focus();
            details.scrollIntoView({ behavior: 'smooth', block: 'center' });
          }
        }
      },
      {
        id: 'action-new-wi',
        title: 'Quick Add Work Item',
        icon: '➕',
        category: 'Action',
        run: function() {
          var input = document.getElementById('wi-create-title');
          if (input) {
            input.focus();
            input.scrollIntoView({ behavior: 'smooth', block: 'center' });
          }
        }
      },
      {
        id: 'action-audit',
        title: 'Audit Dependencies for Vulnerabilities',
        icon: '🛡️',
        category: 'Action',
        run: function() {
          var btn = document.querySelector('.btn-audit-deps') || document.querySelector('[hx-post*="audit-dependencies"]');
          if (btn) {
            btn.click();
          } else {
            alert('Open a PR Review Diff drawer first to run dependency audits on the worktree.');
          }
        }
      },
      {
        id: 'action-rules-sync',
        title: 'Sync Obsidian Rules to In-Repo (docs/DECISIONS.md, AGENTS.md)',
        icon: '📝',
        category: 'Action',
        run: function() {
          var syncBtn = document.querySelector('.rules-sync-card button') || document.querySelector('[hx-post*="rules-sync"]');
          if (syncBtn) {
            syncBtn.click();
          } else {
            alert('Navigate to Approvals panel or Settings to trigger Rules Sync.');
          }
        }
      },
      {
        id: 'action-review-pr',
        title: 'Toggle PR Review Diff Drawer',
        icon: '🔍',
        category: 'Action',
        run: function() {
          var prDrawer = document.querySelector('.pr-drawer');
          if (prDrawer) {
            prDrawer.open = !prDrawer.open;
            prDrawer.scrollIntoView({ behavior: 'smooth', block: 'center' });
          }
        }
      },
      {
        id: 'action-reload',
        title: 'Reload Workspace State',
        icon: '🔄',
        category: 'System',
        run: function() {
          window.location.reload();
        }
      }
    ];

    // Collect Project tabs
    var projectTabs = document.querySelectorAll('.project-tab-form');
    projectTabs.forEach(function(form) {
      var nameEl = form.querySelector('.tab-name');
      var btn = form.querySelector('button');
      if (nameEl && btn) {
        var name = nameEl.textContent.trim();
        items.push({
          id: 'proj-' + name,
          title: 'Switch Workspace: ' + name,
          icon: '📁',
          category: 'Workspace',
          run: function() {
            btn.click();
          }
        });
      }
    });

    // Collect active work items
    var wiCards = document.querySelectorAll('.workitem-card');
    wiCards.forEach(function(card) {
      var wiId = card.getAttribute('data-wi-id') || '';
      var titleEl = card.querySelector('.wi-title');
      var statusEl = card.querySelector('.status-dropdown');
      var statusText = statusEl ? statusEl.value || '' : '';
      if (titleEl) {
        var title = titleEl.textContent.trim();
        items.push({
          id: 'wi-' + wiId,
          title: '#' + wiId + ' ' + title + (statusText ? ' [' + statusText + ']' : ''),
          icon: '⚡',
          category: 'Work Item',
          run: function() {
            card.scrollIntoView({ behavior: 'smooth', block: 'center' });
            card.style.outline = '2px solid var(--accent)';
            setTimeout(function() { card.style.outline = ''; }, 1800);
          }
        });
      }
    });

    return items;
  }

  function renderPaletteItems(query) {
    var list = document.getElementById('palette-items-list');
    if (!list) return;

    var q = (query || '').toLowerCase().trim();
    var all = getDynamicItems();
    currentItems = all.filter(function(item) {
      if (!q) return true;
      return item.title.toLowerCase().indexOf(q) !== -1 ||
             item.category.toLowerCase().indexOf(q) !== -1;
    });

    if (selectedIndex >= currentItems.length) {
      selectedIndex = Math.max(0, currentItems.length - 1);
    }

    if (currentItems.length === 0) {
      list.innerHTML = '<li class="palette-item muted" style="justify-content:center; padding:1.2rem;">No matching commands or work items found.</li>';
      return;
    }

    var html = '';
    currentItems.forEach(function(item, idx) {
      var isSel = (idx === selectedIndex);
      html +=
        '<li class="palette-item ' + (isSel ? 'selected' : '') + '" data-index="' + idx + '">' +
          '<div style="display:flex; align-items:center; gap:0.6rem;">' +
            '<span>' + item.icon + '</span>' +
            '<strong>' + escapeHtml(item.title) + '</strong>' +
          '</div>' +
          '<span class="palette-kbd">' + escapeHtml(item.category) + '</span>' +
        '</li>';
    });

    list.innerHTML = html;

    list.querySelectorAll('.palette-item').forEach(function(el) {
      el.addEventListener('click', function() {
        var idx = parseInt(el.getAttribute('data-index'), 10);
        if (!isNaN(idx) && currentItems[idx]) {
          executeItem(currentItems[idx]);
        }
      });
      el.addEventListener('mouseenter', function() {
        var idx = parseInt(el.getAttribute('data-index'), 10);
        if (!isNaN(idx)) {
          selectedIndex = idx;
          updateSelectedClass();
        }
      });
    });
  }

  function updateSelectedClass() {
    var list = document.getElementById('palette-items-list');
    if (!list) return;
    var items = list.querySelectorAll('.palette-item');
    items.forEach(function(el, idx) {
      if (idx === selectedIndex) {
        el.classList.add('selected');
        el.scrollIntoView({ block: 'nearest' });
      } else {
        el.classList.remove('selected');
      }
    });
  }

  function moveSelection(delta) {
    if (currentItems.length === 0) return;
    selectedIndex = (selectedIndex + delta + currentItems.length) % currentItems.length;
    updateSelectedClass();
  }

  function executeSelectedItem() {
    if (currentItems.length > 0 && currentItems[selectedIndex]) {
      executeItem(currentItems[selectedIndex]);
    }
  }

  function executeItem(item) {
    closePalette();
    try {
      item.run();
    } catch (err) {
      console.error('[Palette] Execution failed:', err);
    }
  }

  function escapeHtml(str) {
    return (str || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function openPalette() {
    ensurePaletteElements();
    selectedIndex = 0;
    paletteBackdrop.style.display = 'flex';
    var input = document.getElementById('palette-search-input');
    if (input) {
      input.value = '';
      renderPaletteItems('');
      setTimeout(function() { input.focus(); }, 40);
    }
  }

  function closePalette() {
    if (paletteBackdrop) {
      paletteBackdrop.style.display = 'none';
    }
  }

  window.toggleCommandPalette = function() {
    if (paletteBackdrop && paletteBackdrop.style.display !== 'none') {
      closePalette();
    } else {
      openPalette();
    }
  };

  // Keyboard shortcut listener: Ctrl+K or Cmd+K
  document.addEventListener('keydown', function(e) {
    var isK = (e.key === 'k' || e.key === 'K');
    if (isK && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      window.toggleCommandPalette();
    }
  });
})();
