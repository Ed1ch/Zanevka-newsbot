  (() => {
    'use strict';
    const $ = (id) => document.getElementById(id);
    const app = $('app'), form = $('settings-form'), output = $('log-records'), drawer = $('settings-drawer');
    const settings = $('settings'), logBottom = document.querySelector('.log-bottom');
    const panelToggle = $('toggle-panel'), followButton = $('follow-log');
    const tabs = [...document.querySelectorAll('[role="tab"]')];
    const workInputs = [...form.querySelectorAll('input[name]:not([type="radio"]), select[name]')];
    let loadedValues = {}, revision = null, csrfToken = '';
    let records = [];
    let removedRecords = null, activeTab = 'mail', collapsed = true;
    const settingsWindow = { x: 0, y: 0, width: 0, height: 0 };
    let windowGesture = null, ignoreTabClick = false, logScale = 100;
    let serverStatus = null, connected = false, requestPending = false, source = null;
    let syncing = false, cursor = null, lastDiagnostic = '';
    let historyReady = false, greetingPending = true, greetingTimer;
    const delivered = new Map();
    const apiBase = new URL('api/', document.baseURI);
    workInputs.forEach(input => { input.disabled = true; input.value = ''; });
    $('save-settings').disabled = true;
    $('reset-settings').disabled = true;
    $('run-now').disabled = true;
    $('schedule-toggle').disabled = true;
    try { localStorage.removeItem('zanevka-console-prototype-v1'); } catch { /* Optional cleanup. */ }
    const levelLabels = { info: 'INFO', success: 'OK', warning: 'WARNING', error: 'ERROR', muted: 'INFO' };
    const logTail = document.createElement('div');
    logTail.className = 'log-scroll-tail';
    logTail.setAttribute('aria-hidden', 'true');
    let followLog = true;

    // The invisible tail allows the last message to reach the top of the viewport.
    function resizeLogTail() {
      const last = logTail.previousElementSibling;
      if (!last || !last.classList.contains('log-row')) return;
      const style = getComputedStyle(output);
      const availableHeight = output.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
      logTail.style.height = Math.max(0, availableHeight - last.offsetHeight) + 'px';
    }

    // Follow the last message, not the end of the invisible scroll tail.
    function scrollToLastRecord() {
      const last = logTail.previousElementSibling;
      if (!last || !last.classList.contains('log-row')) return;
      const bottomPadding = parseFloat(getComputedStyle(output).paddingBottom);
      output.scrollTop += (last.getBoundingClientRect().bottom - output.getBoundingClientRect().bottom) / getPageScale() + bottomPadding;
    }

    function setLogFollowing(value, align = value) {
      followLog = value;
      followButton.hidden = value;
      if (align) {
        resizeLogTail();
        scrollToLastRecord();
      }
    }

    function renderLog() {
      const filter = $('log-filter').value;
      // Keep physical lines (and the delivery ledger) independent of presentation.
      // A UI event can arrive between a header and its later SSE details.
      const blocks = [], byBlock = new Map();
      for (const record of records) {
        if (!record.identity) { blocks.push(record); continue; }
        const key = JSON.stringify([record.session, record.generation, record.block]);
        let block = byBlock.get(key);
        if (!block) {
          block = { ...record, lines: [] };
          byBlock.set(key, block); blocks.push(block);
        }
        block.lines.push(record.message);
      }
      const visible = blocks.filter(record => {
        if (record.lines) {
          // Blank separators stay in rawText/export, without doubling CSS gaps.
          record.lines = visibleJournalLines(record.type, record.rawLevel, record.lines);
          let start = 0, end = record.lines.length;
          while (start < end && record.lines[start] === '') start++;
          while (end > start && record.lines[end - 1] === '') end--;
          if (start === end) return false;
          record.message = record.lines.slice(start, end).join('\n');
        }
        return filter === 'all' || record.level === filter;
      });
      output.replaceChildren();
      if (!visible.length) {
        const empty = document.createElement('div');
        empty.className = 'log-empty';
        empty.innerHTML = '<svg aria-hidden="true"><use href="#i-log"/></svg><strong></strong><span></span>';
        empty.querySelector('strong').textContent = records.length ? 'Сообщений этого уровня нет' : 'Лог очищен';
        empty.querySelector('span').textContent = records.length ? 'Выбери «Все сообщения», чтобы увидеть весь журнал.' : 'Новые сообщения появятся здесь при следующем запуске.';
        if (!records.length && removedRecords) {
          const undo = document.createElement('button');
          undo.type = 'button'; undo.className = 'inline-undo'; undo.textContent = 'Вернуть записи'; undo.addEventListener('click', restoreLog); empty.append(undo);
        }
        output.append(empty); return;
      }
      let currentSession = '';
      visible.forEach(record => {
        const session = record.session || currentSession || 'WebUI';
        if (session !== currentSession) {
          const heading = document.createElement('div'); heading.className = 'log-session';
          const label = document.createElement('span'); label.className = 'file-name'; label.textContent = session === 'WebUI' ? 'Newsbot speaking' : session;
          const rule = document.createElement('span'); rule.className = 'session-line';
          heading.append(label, rule); output.append(heading); currentSession = session;
        }
        const row = document.createElement('div'); row.className = 'log-row ' + record.level + (record.emphasis ? ' emphasis' : '');
        if (record.greeting) row.classList.add('greeting');
        const stamp = record.time.match(/^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)$/);
        const time = stamp ? stamp[2] + '\n' + stamp[1] : record.time + '\n' + (record.date || '');
        for (const [className, text] of [['time', time], ['level', record.rawLevel || levelLabels[record.level]], ['message', record.message]]) {
          const span = document.createElement('span');
          span.className = className;
          span.textContent = text;

          row.append(span);
        }
        if (record.undo && removedRecords) {
          const undo = document.createElement('button');
          undo.type = 'button'; undo.className = 'inline-undo'; undo.textContent = 'Вернуть записи';
          undo.addEventListener('click', restoreLog); row.lastChild.append(undo);
        }
        output.append(row);
      });
      output.append(logTail);
      resizeLogTail();
    }

    function currentStamp() {
      // Only local UI actions use browser time; bot lines always carry server time.
      const now = new Date(), pad = value => String(value).padStart(2, '0');
      return { session: 'WebUI', time: [now.getHours(), now.getMinutes(), now.getSeconds()].map(pad).join(':'),
        date: now.getFullYear() + '-' + pad(now.getMonth() + 1) + '-' + pad(now.getDate()) };
    }

    let renderQueued = false;
    function paintRecords() {
      const scrollTop = output.scrollTop;
      renderLog();
      if (followLog) scrollToLastRecord();
      else output.scrollTop = scrollTop;
    }

    function appendRecord(record, defer = false) {
      records.push(record);
      if (records.length > 10000) records.splice(0, records.length - 10000);
      if (!defer) { paintRecords(); return; }
      // History and bursts of SSE lines share one paint.
      if (!renderQueued) {
        renderQueued = true;
        requestAnimationFrame(() => { renderQueued = false; paintRecords(); });
      }
    }

    function uiLog(message, level = 'info', undo = false) {
      appendRecord({ ...currentStamp(), level, message: '[UI] ' + message, undo });
    }

    function stopGreeting() {
      greetingPending = false;
      clearTimeout(greetingTimer);
    }

    function startGreeting() {
      if (!greetingPending || !historyReady || !connected || serverStatus?.process_state !== 'idle') return;
      greetingPending = false;
      const lines = $('log-greeting').content.textContent.trim().split('\n');
      function nextLine() {
        appendRecord({ ...currentStamp(), level: 'info', message: lines.shift(), greeting: true });
        if (lines.length) greetingTimer = setTimeout(nextLine, 1000);
      }
      greetingTimer = setTimeout(nextLine, 2000);
    }

    followButton.addEventListener('click', () => setLogFollowing(true));

    function atScrollEnd() {
      return output.scrollHeight - output.clientHeight - output.scrollTop <= 2;
    }
    output.addEventListener('scroll', () => {
      if (atScrollEnd()) setLogFollowing(true, false);
    });
    output.addEventListener('wheel', event => {
      if (!event.ctrlKey && event.deltaY) setLogFollowing(event.deltaY > 0 && atScrollEnd(), false);
    }, { passive: true });
    output.addEventListener('touchstart', () => setLogFollowing(false), { passive: true });
    output.addEventListener('pointerdown', event => {
      if (event.clientX >= output.getBoundingClientRect().right - 18) setLogFollowing(false);
    });
    output.addEventListener('keydown', event => {
      if (event.target === output && !event.ctrlKey && !event.altKey && !event.metaKey &&
          ['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(event.key)) {
        setLogFollowing(false);
      }
    });
    new ResizeObserver(() => {
      if (!logTail.isConnected) return;
      resizeLogTail();
      if (followLog) scrollToLastRecord();
    }).observe(output);

    function restoreLog() {
      if (!removedRecords) return;
      records = [...removedRecords, ...records.filter(record => !record.undo)];
      removedRecords = null; renderLog(); uiLog('Записи лога восстановлены.');
    }

    function switchTab(name, focus = false) {
      const changed = activeTab !== name;
      activeTab = name;
      tabs.forEach(tab => {
        const selected = tab.dataset.tab === name;
        tab.setAttribute('aria-selected', String(selected)); tab.tabIndex = selected ? 0 : -1;
        $('panel-' + tab.dataset.tab).hidden = !selected;
        if (selected && focus) tab.focus();
      });
      const panel = $('panel-' + name);
      $('settings-heading').textContent = panel.dataset.heading;
      $('settings-description').textContent = panel.dataset.description;
      if (changed) $('settings-scroll').scrollTop = 0;
      updateSchedule();
      if (collapsed) togglePanel();
    }

    function togglePanel() {
      const returnFocus = drawer.contains(document.activeElement);
      finishWindowGesture();
      collapsed = !collapsed;
      app.classList.toggle('panel-collapsed', collapsed);
      settings.classList.toggle('is-open', !collapsed);
      tabs.forEach(tab => tab.setAttribute('aria-selected', String(!collapsed && tab.dataset.tab === activeTab)));
      $('toggle-panel').setAttribute('aria-expanded', String(!collapsed));
      $('toggle-panel').setAttribute('aria-label', collapsed ? 'Показать настройки' : 'Скрыть настройки');
      $('toggle-panel').title = collapsed ? 'Показать настройки' : 'Скрыть настройки';
      $('panel-icon').src = 'index_files/' + (collapsed ? 'minimize-2' : 'maximize-2') + '.svg';
      drawer.inert = collapsed;
      drawer.setAttribute('aria-hidden', String(collapsed));
      if (!collapsed) {
        positionSettingsWindow();
        settings.setAttribute('role', 'dialog');
        settings.setAttribute('aria-modal', 'false');
        settings.setAttribute('aria-labelledby', 'settings-heading');
      } else {
        settings.removeAttribute('role');
        settings.removeAttribute('aria-modal');
        settings.removeAttribute('aria-labelledby');
        if (returnFocus) tabs.find(tab => tab.dataset.tab === activeTab).focus();
      }
    }

    function getPageScale() {
      const zoom = getComputedStyle(document.body).zoom || '1';
      return (parseFloat(zoom) || 1) / (zoom.endsWith('%') ? 100 : 1);
    }

    function positionPanelToggle() {
      const bounds = $('log-output').getBoundingClientRect();
      const scale = getPageScale();
      document.body.style.setProperty('--settings-log-top', bounds.top / scale + 'px');
    }
    document.body.append(panelToggle);
    positionPanelToggle();
    window.addEventListener('resize', positionPanelToggle);

    function windowOption(name) {
      return parseFloat(getComputedStyle(settings).getPropertyValue('--settings-window-' + name));
    }

    // Geometry uses viewport pixels; only CSS placement is converted for body zoom.
    function paintSettingsWindow() {
      const scale = getPageScale();
      settings.style.setProperty('--settings-page-scale', scale);
      for (const [name, value] of Object.entries(settingsWindow)) {
        const property = { x: 'left', y: 'top', width: 'width', height: 'height' }[name];
        settings.style.setProperty('--settings-' + property, value / scale + 'px');
      }
    }

    function positionSettingsWindow(anchor = true) {
      const margin = windowOption('margin');
      const width = document.documentElement.clientWidth, height = window.innerHeight;
      const bottomEdge = Math.min(height, logBottom.getBoundingClientRect().top);
      settingsWindow.width = Math.max(windowOption('min-width'), Math.min(settingsWindow.width || windowOption('width'), width - 2 * margin));
      settingsWindow.height = Math.max(windowOption('min-height'), Math.min(settingsWindow.height || windowOption('height'), bottomEdge - 2 * margin));
      const right = Math.max(0, width - settingsWindow.width - margin - 120);
      const bottom = Math.max(0, bottomEdge - settingsWindow.height - margin + 10);
      settingsWindow.x = anchor ? right : Math.max(0, Math.min(right, settingsWindow.x));
      settingsWindow.y = anchor ? bottom : Math.max(0, Math.min(bottom, settingsWindow.y));
      paintSettingsWindow();
    }

    function finishWindowGesture(event) {
      if (!windowGesture || (event && event.pointerId !== windowGesture.pointerId)) return;
      const gesture = windowGesture;
      windowGesture = null;
      if (gesture.started) {
        ignoreTabClick = true;
        clickStartedActive = false;
        clickStartedCollapsed = false;
      }
      settings.classList.remove('is-dragging');
      document.body.classList.remove('settings-interacting');
      document.body.style.removeProperty('--settings-cursor');
      if (gesture.handle.hasPointerCapture(gesture.pointerId)) gesture.handle.releasePointerCapture(gesture.pointerId);
    }

    document.addEventListener('pointerdown', () => { ignoreTabClick = false; }, true);
    settings.addEventListener('pointerdown', event => {
      if (collapsed || event.button !== 0 || !event.isPrimary) return;
      const resize = event.target.closest('[data-resize]');
      const tab = event.target.closest('[role="tab"]');
      const activeTabHandle = tab && tab.dataset.tab === activeTab;
      if (!resize && !activeTabHandle &&
          event.target.closest('button, input, select, textarea, label, a, [contenteditable]')) return;
      const scroll = event.target.closest('.settings-scroll');
      if (scroll && !resize) {
        const rect = scroll.getBoundingClientRect();
        if (event.clientX >= rect.left + scroll.clientWidth * getPageScale()) return;
        // Text can occupy only part of a heading or paragraph. Keep its glyphs selectable.
        const range = document.createRange();
        for (const node of event.target.childNodes) {
          if (node.nodeType !== Node.TEXT_NODE) continue;
          range.selectNodeContents(node);
          if ([...range.getClientRects()].some(box => event.clientX >= box.left && event.clientX < box.right &&
              event.clientY >= box.top && event.clientY < box.bottom)) return;
        }
      }
      const handle = resize || tab || event.target;
      windowGesture = {
        ...settingsWindow, pointerId: event.pointerId, handle,
        startX: event.clientX, startY: event.clientY,
        direction: resize ? resize.dataset.resize : '', started: Boolean(resize)
      };
      handle.setPointerCapture(event.pointerId);
      if (resize) {
        event.preventDefault();
        document.body.style.setProperty('--settings-cursor', getComputedStyle(resize).cursor);
        document.body.classList.add('settings-interacting');
      }
    });
    settings.addEventListener('pointermove', event => {
      const gesture = windowGesture;
      if (!gesture || gesture.pointerId !== event.pointerId) return;
      const dx = event.clientX - gesture.startX, dy = event.clientY - gesture.startY;
      if (!gesture.started) {
        if (Math.hypot(dx, dy) < 5) return;
        gesture.started = true;
        settings.classList.add('is-dragging');
        document.body.classList.add('settings-interacting');
      }
      if (!gesture.direction) {
        // Intentionally unrestricted: reopening returns an offscreen window.
        settingsWindow.x = gesture.x + dx;
        settingsWindow.y = gesture.y + dy;
      } else {
        const direction = gesture.direction;
        if (direction.includes('e') || direction.includes('w')) {
          settingsWindow.width = Math.max(windowOption('min-width'), gesture.width + (direction.includes('w') ? -dx : dx));
          if (direction.includes('w')) settingsWindow.x = gesture.x + gesture.width - settingsWindow.width;
        }
        if (direction.includes('n') || direction.includes('s')) {
          settingsWindow.height = Math.max(windowOption('min-height'), gesture.height + (direction.includes('n') ? -dy : dy));
          if (direction.includes('n')) settingsWindow.y = gesture.y + gesture.height - settingsWindow.height;
        }
      }
      paintSettingsWindow();
    });
    settings.addEventListener('pointerup', finishWindowGesture);
    settings.addEventListener('pointercancel', finishWindowGesture);
    settings.addEventListener('lostpointercapture', finishWindowGesture);
    window.addEventListener('blur', () => finishWindowGesture());
    window.addEventListener('resize', () => { if (!collapsed && !windowGesture) positionSettingsWindow(false); });
    $('close-settings').addEventListener('click', () => { if (!collapsed) togglePanel(); });

    document.addEventListener('click', event => {
      if (!collapsed && !settings.contains(event.target) && !panelToggle.contains(event.target)) togglePanel();
    }, true);

    function configStatus(message, state = '') {
      if (message) uiLog(message, state === 'error' ? 'error' : 'info');
    }

    const preset = $('cron-preset'), custom = $('cron-custom'), interval = $('cron-interval');
    const cronInput = $('cron-expression');
    const defaultCron = preset.querySelector('option[selected]').value;
    const syntaxMessage = 'Недопустимый синтаксис cron.\nИсправьте выражение и повторите сохранение.';
    let draftRevision = null, cronFailure = null, saving = false;

    function cronValidation(value) {
      if (!value || /[^a-zA-Z0-9*/, \t-]/.test(value)) return syntaxMessage;
      const fields = value.trim().split(/[ \t]+/);
      if (fields.length !== 5) return syntaxMessage;
      if (!/^\d+$/.test(fields[0]) || Number(fields[0]) > 59) {
        return /^[0-9*/,\-]+$/.test(fields[0])
          ? 'Минимальный интервал между запусками составляет 1 час. Укажите конкретную минуту запуска в первом поле выражения cron.'
          : syntaxMessage;
      }
      const limits = [[0,23,[]], [1,31,[]], [1,12,'jan feb mar apr may jun jul aug sep oct nov dec'.split(' ')],
                      [0,7,'sun mon tue wed thu fri sat'.split(' ')]];
      for (const [index, [low, high, names]] of limits.entries()) {
        const field = fields[index + 1];
        if (names.includes(field.toLowerCase())) continue;
        for (const item of field.split(',')) {
          const match = /^(\*|\d+(?:-\d+)?)(?:\/(\d+))?$/.exec(item);
          if (!match) return syntaxMessage;
          if (match[2] && (!/[1-9]/.test(match[2]) ||
              (match[1] !== '*' && !match[1].includes('-')))) return syntaxMessage;
          if (match[1] === '*') {
            if (field.includes(',')) return syntaxMessage;
            continue;
          }
          const ends = match[1].split('-').map(Number);
          if (ends.some(n => n < low || n > high) || ends[0] > ends[1]) return syntaxMessage;
        }
      }
      return '';
    }

    function updateSchedule() {
      const schedule = serverStatus?.schedule;
      const editable = connected && schedule?.editable && !saving;
      if (draftRevision === null) {
        const value = schedule?.expression || defaultCron;
        const matched = [...preset.options].some(option => option.value === value);
        custom.checked = !matched;
        interval.checked = matched;
        preset.value = matched ? value : defaultCron;
        cronInput.value = value;
      }
      interval.disabled = custom.disabled = !editable;
      preset.disabled = !editable || custom.checked;
      cronInput.disabled = !editable || interval.checked;
      $('reset-settings').disabled = saving || (activeTab === 'cron' ? !editable : !revision);
      $('save-settings').disabled = saving || (!revision && !(editable && (activeTab === 'cron' || draftRevision !== null)));
      if (cronFailure && (schedule?.revision !== cronFailure.revision || (cronFailure.state === 'write_failed' && schedule.task_state !== 'write_failed'))) cronFailure = null;
      const state = schedule?.task_state;
      const stopped = schedule?.service_state === 'stopped';
      let message = schedule?.detail || '';
      if (stopped && state === 'present') {
        message += '\nРасписание настроено, но автоматические запуски не выполняются. Обратитесь к администратору сервера.';
      } else if (!stopped && ['absent','missing','duplicates'].includes(state)) {
        message += '\nВыберите интервал или введите собственное выражение cron и нажмите «Сохранить настройки».';
      } else if (!stopped && state === 'syntax') {
        message = syntaxMessage;
      } else if (!stopped && state === 'present') {
        message = [...preset.options].some(option => option.value === schedule.expression)
          ? 'Расписание настроено.' : 'Используется пользовательское расписание.';
      }
      const validation = draftRevision !== null ? cronValidation(cronInput.value) : '';
      const localError = cronFailure?.message || validation;
      if (localError && schedule?.editable) message = localError;
      const error = schedule?.platform !== 'Windows/manual' &&
        (stopped || !!localError || state !== 'present');
      const description = $('cron-description');
      if (description.textContent !== message) description.textContent = message;
      const warning = ['missing', 'absent'].includes(state) && !stopped && !localError;
      description.className = 'config-status ' + (warning ? 'warning' : error ? 'error' : 'saved');
      return error;
    }

    function editCron() {
      draftRevision ??= serverStatus?.schedule.revision;
      cronFailure = null;
      if (interval.checked) cronInput.value = preset.value;
      updateStatus();
    }
    [custom, interval].forEach(radio => radio.addEventListener('click', editCron));
    preset.addEventListener('change', editCron);
    cronInput.addEventListener('input', editCron);

    async function saveCron(value, baseRevision) {
      try {
        const validation = cronValidation(value);
        if (validation) throw new Error(validation);
        const result = await api('cron', {method:'PUT', body:JSON.stringify({expression:value, revision:baseRevision})});
        serverStatus.schedule = result.schedule;
        cronFailure = null;
        if (result.changed) uiLog('Расписание cron изменено: ' + result.schedule.expression, 'success');
      } catch (error) {
        try {
          serverStatus.schedule = await api('cron');
        } catch {
          serverStatus.schedule = {task_state:'read_failed', detail:'Не удалось прочитать crontab.'};
        }
        cronFailure = {message:error.message, revision:serverStatus.schedule.revision, state:serverStatus.schedule.task_state};
      } finally {
        draftRevision = null;
        updateStatus();
      }
    }

    $('clear-log').addEventListener('click', () => {
      if (!records.length || records.every(record => record.undo)) { uiLog('Лог уже пуст.'); return; }
      removedRecords = records; records = []; uiLog('Лог очищен.', 'info', true);
    });
    $('download-log').addEventListener('click', () => {
      uiLog('Журнал подготовлен к загрузке.');
      const text = records.filter(record => !record.greeting).map(record => record.rawText !== undefined ? record.rawText : record.time + ' [' + levelLabels[record.level] + '] ' + record.message).join('\r\n') + '\r\n';
      const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }));
      const link = document.createElement('a'); link.href = url; link.download = 'newsbot-log.txt';
      document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
    $('log-filter').addEventListener('change', () => {
      paintRecords();
    });

    function initCustomLogFilter() {
      const nativeSelect = document.getElementById('log-filter');
      const button = document.getElementById('log-filter-button');
      const buttonLabel = button?.querySelector('.log-filter-button-label');
      const menu = document.getElementById('log-filter-menu');
      const options = menu ? Array.from(menu.querySelectorAll('.log-filter-option')) : [];

      if (!nativeSelect || !button || !buttonLabel || !menu || !options.length) return;

      document.body.append(menu);
      function positionMenu() {
        const rect = button.getBoundingClientRect(), scale = getPageScale();
        menu.style.left = rect.left / scale + 'px';
        menu.style.top = rect.bottom / scale + 'px';
      }
      function openMenu() {
        positionMenu();
        menu.hidden = false;
        button.setAttribute('aria-expanded', 'true');
      }

      function closeMenu() {
        menu.hidden = true;
        button.setAttribute('aria-expanded', 'false');
      }

      function setSelected(value, dispatchChange = true) {
        const matchedOption = options.find(option => option.dataset.value === value);
        if (!matchedOption) return;

        options.forEach(option => {
          const selected = option.dataset.value === value;
          option.classList.toggle('is-selected', selected);
          option.setAttribute('aria-selected', selected ? 'true' : 'false');
        });

        buttonLabel.textContent = matchedOption.textContent;
        nativeSelect.value = value;

        if (dispatchChange) {
          nativeSelect.dispatchEvent(new Event('change', { bubbles: true }));
        }
      }

      button.addEventListener('click', event => {
        event.stopPropagation();
        if (menu.hidden) {
          openMenu();
        } else {
          closeMenu();
        }
      });

      options.forEach(option => {
        option.addEventListener('click', event => {
          event.stopPropagation();
          setSelected(option.dataset.value, true);
          closeMenu();
        });
      });

      document.addEventListener('click', event => {
        if (!menu.hidden && !menu.contains(event.target) && !button.contains(event.target)) {
          closeMenu();
        }
      });

      document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && !menu.hidden) {
          closeMenu();
          button.focus();
        }
      });

      nativeSelect.addEventListener('change', () => {
        setSelected(nativeSelect.value, false);
      });
      window.addEventListener('resize', () => { if (!menu.hidden) positionMenu(); });

      setSelected(nativeSelect.value || 'all', false);
    }

    initCustomLogFilter();
    $('toggle-panel').addEventListener('click', () => {
		if (collapsed) {
			switchTab('mail');
		} else {
			togglePanel();
		}
	});
    function updateStatus() {
      const process = connected ? serverStatus?.process_state : 'unknown';
      const busy = requestPending || ['running', 'starting'].includes(process);
      const schedule = serverStatus?.schedule;
      const confirmedSchedule = schedule?.enabled === true && schedule?.task_state === 'present';
      const scheduleError = updateSchedule();
      const state = process === 'unknown' || scheduleError || !serverStatus ? 'error' : busy || confirmedSchedule ? 'running' : 'stopped';
      $('running-status').dataset.state = state;
      $('running-status').classList.toggle('is-running', busy && !scheduleError);
      $('status-text').textContent = state === 'error' ? 'Ошибка' : schedule?.platform === 'Windows/manual' && !busy ? 'Windows/manual' : {running:'Работает',stopped:'Остановлен'}[state];
      let title;
      if (!connected || !serverStatus || process === 'unknown') title = 'Ошибка связи с API';
      else if (scheduleError) title = 'Ошибка расписания, проверьте вкладку CRON';
      else if (busy) title = 'Бот сейчас работает';
      else if (schedule?.platform === 'Windows/manual') title = 'Бот установлен в среде Windows, публикация новостей вручную или по задаче в планировщике';
      else if (confirmedSchedule) title = 'Бот запущен, публикация новостей по расписанию CRON';
      else if (schedule?.task_state === 'present' && schedule.enabled === false) title = 'Бот остановлен, публикация новостей по расписанию отключена';
      else title = 'Бот остановлен, расписание запуска на вкладке CRON в настройках не задано';
      $('running-status').title = title;
      if (busy) stopGreeting();
      else startGreeting();
      $('schedule-toggle').setAttribute('aria-checked', String(schedule?.enabled === true));
      $('schedule-toggle').disabled = !connected || scheduleError || !schedule || schedule.platform === 'Windows/manual';
      $('run-now').disabled = !connected || requestPending || !serverStatus?.can_run;
      $('run-now').setAttribute('aria-busy', String(busy));
    }

    function loginRedirect() {
      source?.close();
      location.assign(new URL('login', document.baseURI));
    }

    async function api(path, options = {}) {
      const response = await fetch(new URL(path, apiBase), {
        credentials: 'same-origin', ...options,
        headers: {'Content-Type':'application/json', 'X-CSRF-Token':csrfToken, ...options.headers}
      });
      if (response.status === 401 && path !== 'logout') {
        loginRedirect(); throw Object.assign(new Error('Требуется вход.'), { uiNotice: true });
      }
      const result = await response.json();
      if (!response.ok) {
        const message = result.error?.message;
        throw Object.assign(new Error(message || 'Ошибка API.'), { uiNotice: !message });
      }
      return result;
    }

    function showError(error) {
      // Own API/browser messages stay on the exception, outside the UI journal.
      // Explicit service notices and genuinely missing messages keep their fallback.
      if (error?.uiNotice || !error?.message) uiLog(error?.message || 'Потеряна связь с API.', 'error');
    }

    $('schedule-toggle').addEventListener('click', async () => {
      $('schedule-toggle').disabled = true;
      try {
        await api('schedule', {method:'PUT', body:JSON.stringify({enabled:serverStatus.schedule.enabled !== true})});
        await refreshStatus();
      } catch (error) { showError(error); updateStatus(); }
    });

    $('logout').addEventListener('click', async () => {
      const feedback = $('logout-error');
      feedback.classList.remove('visible');
      $('logout').disabled = true;
      try {
        await api('logout', {method:'POST', body:'{}'});
        loginRedirect();
      } catch (error) {
        feedback.textContent = error.message || 'Потеряна связь с API.';
        feedback.classList.add('visible');
        $('logout').disabled = false;
      }
    });

    $('run-now').addEventListener('click', async () => {
      if ($('run-now').disabled) return;
      requestPending = true; updateStatus(); setLogFollowing(true);
      try {
        await api('run', {method:'POST', body:'{}'});
        uiLog('Бот запущен вручную');
      } catch (error) { showError(error); }
      finally { requestPending = false; await refreshStatus(); }
    });

    async function refreshStatus() {
      try {
        serverStatus = await api('status'); connected = true; updateStatus();
      } catch (error) {
        connected = false; updateStatus();
        if (lastDiagnostic !== error.message) { showError(error); lastDiagnostic = error.message; }
      }
    }

    function receiveLine(line) {
      const split = line.identity.lastIndexOf(':');
      const generation = line.identity.slice(0, split), offset = Number(line.identity.slice(split + 1));
      if (offset <= (delivered.get(generation) ?? -1)) return;
      delivered.set(generation, offset);
      if (delivered.size > 1024) delivered.delete(delivered.keys().next().value);
      const level = {INFO:'info',OK:'success',WARNING:'warning',ERROR:'error'}[line.level] || 'info';
      const header = line.type === 'header';
      const message = header ? line.text.replace(/^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[(INFO|OK|WARNING|ERROR)\] /, '') : line.text.replace(/^\t/, '');
      appendRecord({session:line.file,time:line.time || '',level,rawLevel:line.level,
        identity:line.identity,generation,block:line.block,type:line.type,rawText:line.text,message}, true);
    }

    function connectEvents() {
      source?.close();
      const stream = new URL('events', apiBase); stream.searchParams.set('cursor', cursor);
      source = new EventSource(stream);
      source.addEventListener('open', () => { refreshStatus(); lastDiagnostic = ''; });
      source.addEventListener('line', event => { cursor = event.lastEventId; receiveLine(JSON.parse(event.data)); });
      source.addEventListener('status', event => {
        cursor = event.lastEventId; serverStatus = JSON.parse(event.data); connected = true; updateStatus();
      });
      source.addEventListener('diagnostic', event => {
        cursor = event.lastEventId;
        const data = JSON.parse(event.data); uiLog(data.text, data.level === 'ERROR' ? 'error' : data.level === 'WARNING' ? 'warning' : 'info');
      });
      source.addEventListener('resync', () => {
        source.close();
        syncHistory().catch(showError);
      });
      source.onerror = async () => {
        connected = false; updateStatus();
        if (!lastDiagnostic) { uiLog('Связь с потоком потеряна; выполняется переподключение.', 'warning'); lastDiagnostic = 'stream'; }
        try { const state = await api('session'); if (!state.authenticated) loginRedirect(); } catch { /* Native EventSource reconnects. */ }
      };
    }

    async function syncHistory() {
      if (syncing) return;
      syncing = true;
      try {
        const history = await api('logs/history');
        for (const line of history.lines) receiveLine(line);
        if (history.truncated) uiLog('История превышает буфер панели; показан доступный конец журналов.', 'warning');
        cursor = history.cursor; connectEvents();
        historyReady = true; startGreeting();
      } finally { syncing = false; }
    }

    function setLogScale(value) {
      const next = Math.max(60, Math.min(200, value));
      if (next === logScale) return;
      logScale = next; output.style.setProperty('--log-scale', String(next / 100));
      $('log-scale').textContent = next + '%'; paintRecords();
    }
	$('reset-log-scale').addEventListener('click', () => {
	  setLogScale(100);
	});
    $('log-output').addEventListener('wheel', event => {
      if (!event.ctrlKey || !event.deltaY) return;
      event.preventDefault(); setLogScale(logScale + (event.deltaY < 0 ? 2 : -2));
    }, { passive: false });
    output.addEventListener('keydown', event => {
      if (!event.ctrlKey || !['+', '=', '-', '_', '0'].includes(event.key)) return;
      event.preventDefault();
      setLogScale(event.key === '0' ? 100 : logScale + (['+', '='].includes(event.key) ? 10 : -10));
    });
	let clickStartedCollapsed = false;
	let clickStartedActive = false;

	tabs.forEach((tab, index) => {

		tab.addEventListener('click', event => {
			if (ignoreTabClick && event.detail) return;
			if (event.detail === 2) return;

			if (event.detail === 1) {
				clickStartedCollapsed = collapsed;
				clickStartedActive =
					!collapsed && activeTab === tab.dataset.tab;
			}

			switchTab(tab.dataset.tab);
		});

		tab.addEventListener('dblclick', () => {
			if (!ignoreTabClick && !clickStartedCollapsed &&
				clickStartedActive &&
				!collapsed &&
				activeTab === tab.dataset.tab) {
				togglePanel();
			}
		});

		tab.addEventListener('keydown', event => {
        ignoreTabClick = false;
        let next;
        if (event.key === 'ArrowRight') next = (index + 1) % tabs.length;
        if (event.key === 'ArrowLeft') next = (index - 1 + tabs.length) % tabs.length;
        if (event.key === 'Home') next = 0;
        if (event.key === 'End') next = tabs.length - 1;
        if (next !== undefined) { event.preventDefault(); switchTab(tabs[next].dataset.tab, true); }
      });
    });
    function setSecretVisibility(button, reveal) {
      const input = button.previousElementSibling;
      const label = input.name === 'VK_ACCESS_TOKEN' ? 'токен доступа' : input.name === 'WP_APP_PASSWORD' ? 'пароль приложения' : 'пароль';
      input.type = reveal ? 'text' : 'password';
      button.setAttribute('aria-pressed', String(reveal));
      button.setAttribute('aria-label', (reveal ? 'Скрыть ' : 'Показать ') + label);
    }
    document.querySelectorAll('.secret-toggle').forEach(button => {
      button.addEventListener('click', () => {
        setSecretVisibility(button, button.previousElementSibling.type === 'password');
      });
    });
    form.addEventListener('input', event => event.target.removeAttribute('aria-invalid'));

    async function saveConfig() {
      const values = {};
      for (const input of workInputs) {
        const value = input.type === 'number' ? Number(input.value) : input.value;
        if (input.dataset.secret ? !value : value === loadedValues[input.name]) continue;
        if (!input.checkValidity()) {
          switchTab(input.closest('[role="tabpanel"]').id.replace('panel-', ''));
          input.setAttribute('aria-invalid', 'true');
          input.focus();
          return;
        }
        values[input.name] = value;
      }
      if (!Object.keys(values).length) return;
      const result = await api('settings', {method:'PUT',body:JSON.stringify({values,revision})});
      applySettings(result);
      configStatus('Настройки сохранены в config.py; применятся при следующем запуске.');
    }

    function setSaving(value) {
      saving = value;
      // Keep controls stable while a save or confirmed reset is in flight.
      $('settings-scroll').inert = value;
      updateSchedule();
    }

    form.addEventListener('submit', async event => {
      event.preventDefault();
      if ($('save-settings').disabled) return;
      setSaving(true);
      try {
        await Promise.all([
          revision && saveConfig().catch(showError),
          draftRevision !== null && saveCron(cronInput.value, draftRevision)
        ]);
      } finally {
        setSaving(false);
        form.querySelector('[role="tabpanel"]:not([hidden]) [aria-invalid="true"]')?.focus();
      }
    });

    function applySettings(result, tab = null) {
      loadedValues = {...result.values};
      revision = result.revision;
      const panel = tab ? $('panel-' + tab) : form;
      workInputs.filter(input => panel.contains(input)).forEach(input => {
        input.value = input.dataset.secret ? '' : result.values[input.name];
        input.disabled = false;
        input.removeAttribute('aria-invalid');
        if (input.dataset.secret) input.setAttribute('aria-description', result.configured_secrets[input.name] ? 'Значение настроено; пустое поле сохранит его.' : 'Значение не настроено.');
      });
      panel.querySelectorAll('.secret-toggle').forEach(button => setSecretVisibility(button, false));
      updateSchedule();
    }

    const resetDialog = $('reset-dialog');
    const resetImpact = {
      mail:'Вам потребуется заново настроить параметры подключения к почтовому ящику.',
      wordpress:'Вам потребуется заново указать данные подключения к аккаунту WordPress.',
      vk:'Вам потребуется заново указать токен доступа VK API.',
      cron:'Будет восстановлено стандартное расписание — каждые 2 часа.'
    };
    let resetRevision;
    $('reset-settings').addEventListener('click', () => {
      const name = $('tab-' + activeTab).textContent.trim();
      resetRevision = activeTab === 'cron' ? draftRevision ?? serverStatus.schedule.revision : revision;
      $('reset-description').textContent = 'Настройки вкладки «' + name + '» будут сброшены до значений по умолчанию.';
      $('reset-impact').textContent = resetImpact[activeTab];
      resetDialog.showModal();
    });
    $('reset-cancel').addEventListener('click', () => resetDialog.close());
    $('reset-confirm').addEventListener('click', async () => {
      const tab = activeTab;
      resetDialog.close();
      setSaving(true);
      try {
        if (tab === 'cron') {
          await saveCron(defaultCron, resetRevision);
        } else {
          const result = await api('settings/reset', {method:'POST', body:JSON.stringify({tab, revision:resetRevision})});
          applySettings(result, tab);
          configStatus('Настройки вкладки «' + $('tab-' + tab).textContent.trim() + '» сброшены.');
        }
      } catch (error) {
        configStatus(error.message, 'error');
      } finally { setSaving(false); }
    });

    async function initialize() {
      try {
        const state = await api('session');
        if (!state.authenticated) { loginRedirect(); return; }
        csrfToken = state.csrf_token;
        $('logout').disabled = false;
        await refreshStatus();
        try { applySettings(await api('settings')); } catch (error) { showError(error); }
        await syncHistory();
      } catch (error) {
        connected = false; updateStatus(); showError(error);
        setTimeout(initialize, 3000);
      }
    }
    renderLog(); updateStatus(); initialize();
    setInterval(refreshStatus, 2000);
    window.addEventListener('pagehide', () => { stopGreeting(); source?.close(); });
  })();
