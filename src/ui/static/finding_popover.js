export const HOVER_OPEN_MS = 140;
export const HOVER_CLOSE_MS = 180;
export const VIEWPORT_MARGIN = 12;

export function createFindingPopover(options = {}) {
  const {
    dialog = null,
    triggerSelector = '.hl-hit',
    getFindingsMap = () => ({}),
    onSelectFinding = null,
  } = options;

  if (!dialog) {
    return {
      open() {},
      close() {},
      isOpen: () => false,
    };
  }

  const find = (role) => dialog.querySelector(`[data-role="${role}"]`);
  const badgeEl = find('badge');
  const titleEl = find('title');
  const severityEl = find('severity');
  const pinEl = find('pin');
  const tabsEl = find('tabs');
  const closeEl = find('close');
  const locationEl = find('location');
  const failedReasonEl = find('failed-reason');
  const expectedEl = find('expected');
  const foundEl = find('found');
  const actionEl = find('action');
  const quoteEl = find('quote');

  let isPinned = false;
  let hoverOpenTimer = null;
  let hoverCloseTimer = null;
  let activeBadge = '';
  let activeOverlaps = [];
  let activePage = '';
  let activeSection = '';
  let activeTrigger = null;
  let lastTrigger = null;
  let lastTriggerBadge = '';

  function getMap() {
    try {
      return getFindingsMap() || {};
    } catch (_) {
      return {};
    }
  }

  function clearHoverOpen() {
    if (hoverOpenTimer) {
      clearTimeout(hoverOpenTimer);
      hoverOpenTimer = null;
    }
  }

  function clearHoverClose() {
    if (hoverCloseTimer) {
      clearTimeout(hoverCloseTimer);
      hoverCloseTimer = null;
    }
  }

  function scheduleHoverClose() {
    if (isPinned) return;
    clearHoverClose();
    hoverCloseTimer = setTimeout(() => {
      hoverCloseTimer = null;
      if (!isPinned) close(false);
    }, HOVER_CLOSE_MS);
  }

  function resetExpanded() {
    document.querySelectorAll(triggerSelector).forEach((trigger) => {
      trigger.setAttribute('aria-expanded', 'false');
    });
  }

  function focusElement(element) {
    if (!element || typeof element.focus !== 'function') return;
    try {
      element.focus({ preventScroll: true });
    } catch (_) {
      try {
        element.focus();
      } catch (_) {
        // Ignore focus errors for detached or non-focusable elements.
      }
    }
  }

  function overlapsFor(trigger, badge) {
    const raw = trigger.getAttribute('data-overlaps') || '';
    const map = getMap();
    const overlaps = [];
    raw.split(',').forEach((part) => {
      const key = part.trim();
      if (key && map[key] && !overlaps.includes(key)) overlaps.push(key);
    });
    if (badge && !overlaps.includes(badge)) overlaps.unshift(badge);
    return overlaps;
  }

  function renderTabs() {
    if (!tabsEl) return;
    tabsEl.innerHTML = '';
    tabsEl.hidden = activeOverlaps.length <= 1;
    if (activeOverlaps.length <= 1) return;

    const map = getMap();
    activeOverlaps.forEach((badgeId) => {
      const finding = map[badgeId] || {};
      const sev = String(finding.severity || 'info').trim().toLowerCase() || 'info';
      const tab = document.createElement('button');
      tab.type = 'button';
      tab.className = `popover-tab sev-${sev}${badgeId === activeBadge ? ' is-active' : ''}`;
      tab.setAttribute('role', 'tab');
      tab.setAttribute('data-badge', badgeId);
      tab.dataset.badge = badgeId;
      tab.setAttribute('aria-selected', badgeId === activeBadge ? 'true' : 'false');
      tab.setAttribute('tabindex', badgeId === activeBadge ? '0' : '-1');
      const labelCheck = finding.check ? ` ${finding.check}` : '';
      tab.textContent = `${finding.badge_id || badgeId}${labelCheck} · ${sev.toUpperCase()}`;
      tabsEl.appendChild(tab);
    });
  }

  function populateFields(finding) {
    if (!finding) return;

    const sev = String(finding.severity || 'info').trim().toLowerCase() || 'info';

    if (badgeEl) badgeEl.textContent = finding.badge_id || activeBadge || '';
    if (titleEl) titleEl.textContent = finding.check || '';
    if (severityEl) {
      severityEl.textContent = sev.toUpperCase();
      severityEl.className = `popover-sev sev-${sev}`;
    }
    if (pinEl) {
      pinEl.hidden = !isPinned;
      pinEl.textContent = isPinned ? 'Pinned' : '';
    }

    if (locationEl) {
      const section = String(activeSection || finding.section || '').trim();
      const page = String(activePage || finding.page || '').trim();
      locationEl.textContent = page
        ? `Section: ${section} — Page ${page}`
        : `Section: ${section}`;
    }

    if (failedReasonEl) failedReasonEl.textContent = finding.failed_reason || '';
    if (expectedEl) expectedEl.textContent = finding.expected || '';
    if (foundEl) foundEl.textContent = finding.found || '';
    if (actionEl) actionEl.textContent = finding.action || '';

    if (quoteEl) {
      quoteEl.textContent = finding.quote || '';
      quoteEl.hidden = !finding.quote;
    }
  }

  function positionDialog(trigger) {
    if (dialog.classList.contains('hidden')) return;

    const margin = VIEWPORT_MARGIN;
    const viewportWidth = window.innerWidth;
    const viewportHeight = window.innerHeight;
    const width = dialog.offsetWidth;
    const height = dialog.offsetHeight;

    let left = margin;
    let top = margin;

    if (trigger && typeof trigger.getBoundingClientRect === 'function') {
      const rect = trigger.getBoundingClientRect();
      left = rect.right + 10;
      if (left + width > viewportWidth - margin) {
        left = rect.left - width - 10;
      }
      top = rect.bottom + 8;
      if (top + height > viewportHeight - margin) {
        top = rect.top - height - 8;
      }
    }

    left = Math.max(margin, Math.min(left, viewportWidth - margin - width));
    top = Math.max(margin, Math.min(top, viewportHeight - margin - height));

    dialog.style.left = `${Math.round(left)}px`;
    dialog.style.top = `${Math.round(top)}px`;
    dialog.style.right = 'auto';
    dialog.style.bottom = 'auto';
  }

  function open(trigger, pin = false, preferredBadge = '') {
    if (!trigger) return;

    clearHoverOpen();
    clearHoverClose();

    const map = getMap();
    const badge = trigger.getAttribute('data-badge') || '';
    if (!badge || !map[badge]) return;

    activeOverlaps = overlapsFor(trigger, badge);
    activeBadge = (preferredBadge && map[preferredBadge])
      ? preferredBadge
      : (activeOverlaps.length > 1 ? activeOverlaps[0] : badge);
    activePage = trigger.getAttribute('data-page') || '';
    activeSection = trigger.getAttribute('data-section') || '';
    isPinned = Boolean(pin);
    activeTrigger = trigger;
    lastTrigger = trigger;
    lastTriggerBadge = badge;

    resetExpanded();
    trigger.setAttribute('aria-expanded', 'true');
    dialog.classList.remove('hidden');
    dialog.classList.toggle('is-pinned', isPinned);

    renderTabs();
    populateFields(map[activeBadge]);
    positionDialog(trigger);

    if (isPinned) {
      if (activeOverlaps.length > 1 && tabsEl) {
        const activeTab = tabsEl.querySelector('.popover-tab.is-active')
          || tabsEl.querySelector('.popover-tab');
        focusElement(activeTab);
      } else {
        focusElement(closeEl);
      }
      if (onSelectFinding) onSelectFinding(map[activeBadge], true);
    }
  }

  function close(restoreFocus = false) {
    clearHoverOpen();
    clearHoverClose();
    isPinned = false;
    dialog.classList.add('hidden');
    dialog.classList.remove('is-pinned');
    resetExpanded();
    if (tabsEl) {
      tabsEl.innerHTML = '';
      tabsEl.hidden = true;
    }
    activeBadge = '';
    activeOverlaps = [];
    activePage = '';
    activeSection = '';
    activeTrigger = null;
    if (restoreFocus) {
      if (lastTrigger && lastTrigger.isConnected) {
        focusElement(lastTrigger);
      } else if (lastTriggerBadge) {
        const fallback = [...document.querySelectorAll(triggerSelector)]
          .find((el) => el.getAttribute('data-badge') === lastTriggerBadge);
        if (fallback) focusElement(fallback);
      }
    }
  }

  function selectBadge(badge, updateFocus = false, notify = false) {
    const map = getMap();
    const finding = map[badge];
    if (!finding) return;

    const hadTabFocus = Boolean(tabsEl && tabsEl.contains(document.activeElement));
    activeBadge = badge;
    renderTabs();
    populateFields(finding);
    positionDialog(lastTrigger || activeTrigger);

    if ((updateFocus || hadTabFocus) && tabsEl) {
      const activeTab = tabsEl.querySelector('.popover-tab.is-active')
        || tabsEl.querySelector('.popover-tab');
      focusElement(activeTab);
    }
    if (notify && onSelectFinding) {
      onSelectFinding(finding, isPinned);
    }
  }

  const hoverCapable = Boolean(
    window.matchMedia && window.matchMedia('(hover: hover)').matches,
  );

  if (hoverCapable) {
    document.addEventListener('mouseover', (event) => {
      const target = event.target;
      if (!target || typeof target.closest !== 'function') return;

      const dialogSelector = dialog.id ? `#${dialog.id}` : null;
      if (
        target.closest('#live-finding-dialog')
        || (dialogSelector && target.closest(dialogSelector))
        || dialog.contains(target)
      ) {
        clearHoverClose();
        clearHoverOpen();
        return;
      }

      const hit = target.closest(triggerSelector);
      if (!hit) return;

      clearHoverClose();
      clearHoverOpen();
      if (isPinned) return;

      hoverOpenTimer = setTimeout(() => {
        hoverOpenTimer = null;
        if (!isPinned) open(hit, false);
      }, HOVER_OPEN_MS);
    });

    document.addEventListener('mouseout', (event) => {
      const target = event.target;
      if (!target || typeof target.closest !== 'function') return;

      const related = event.relatedTarget;
      const hit = target.closest(triggerSelector);

      if (hit) {
        if (isPinned) return;
        if (related && hit.contains(related)) return;
        clearHoverOpen();
        scheduleHoverClose();
        return;
      }

      if (dialog.contains(target)) {
        if (isPinned) return;
        if (related && dialog.contains(related)) return;
        scheduleHoverClose();
      }
    });
  }

  document.addEventListener('click', (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== 'function') return;

    const hit = target.closest(triggerSelector);
    if (hit) {
      event.preventDefault();
      open(hit, true);
      return;
    }

    if (dialog.contains(target)) {
      const tab = target.closest('.popover-tab');
      if (tab && tabsEl && tabsEl.contains(tab)) {
        event.preventDefault();
        selectBadge(tab.dataset.badge, false, true);
        return;
      }
      if (closeEl && (target === closeEl || closeEl.contains(target))) {
        event.preventDefault();
        close(true);
      }
      return;
    }

    if (!dialog.classList.contains('hidden')) {
      close(true);
    }
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !dialog.classList.contains('hidden')) {
      event.preventDefault();
      close(true);
      return;
    }

    const target = event.target;
    if (!target || typeof target.closest !== 'function') return;

    if (event.key === 'Enter' || event.key === ' ') {
      const hit = target.closest(triggerSelector);
      if (hit) {
        event.preventDefault();
        open(hit, true);
        return;
      }
    }

    if (
      (event.key === 'ArrowLeft' || event.key === 'ArrowRight')
      && tabsEl
      && (target === tabsEl || tabsEl.contains(target))
    ) {
      const tabButtons = [...tabsEl.querySelectorAll('.popover-tab')];
      if (tabButtons.length > 1) {
        event.preventDefault();
        let currentIndex = tabButtons.findIndex(
          (button) => button.dataset.badge === activeBadge,
        );
        if (currentIndex < 0) currentIndex = 0;
        const step = event.key === 'ArrowRight' ? 1 : -1;
        const nextIndex = (currentIndex + step + tabButtons.length) % tabButtons.length;
        const nextBadge = tabButtons[nextIndex].dataset.badge;
        selectBadge(nextBadge, true, true);
      }
    }
  });

  document.addEventListener('keyup', (event) => {
    if (event.key !== ' ') return;
    const target = event.target;
    if (target && typeof target.closest === 'function' && target.closest(triggerSelector)) {
      event.preventDefault();
    }
  });

  window.addEventListener('resize', () => {
    if (!dialog.classList.contains('hidden')) {
      positionDialog(activeTrigger || lastTrigger);
    }
  });

  window.addEventListener('scroll', () => {
    if (!dialog.classList.contains('hidden')) {
      positionDialog(activeTrigger || lastTrigger);
    }
  }, { passive: true, capture: true });

  return {
    open,
    close,
    isOpen: () => !dialog.classList.contains('hidden'),
  };
}
