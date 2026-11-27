/* A select-only combobox: compact names in cells, full availability in the menu. */
(() => {
  'use strict';
  class SurgeonPicker {
    constructor(root, phoneLayout) {
      this.phoneLayout = phoneLayout;
      this.current = null;
      this.menu = document.createElement('div');
      this.menu.id = 'surgeonPickerOptions';
      this.menu.className = 'sw-picker-menu';
      this.menu.setAttribute('role', 'listbox');
      this.menu.hidden = true;
      document.body.append(this.menu);
      this.sheet = document.createElement('dialog');
      this.sheet.id = 'surgeonPickerSheet';
      this.sheet.className = 'sw-picker-sheet';
      this.sheet.setAttribute('aria-labelledby', 'surgeonPickerTitle');
      this.sheet.innerHTML = '<header><div><h2 id="surgeonPickerTitle"></h2><p class="sw-picker-date"></p></div><button type="button" class="btn btn-ghost">Close</button></header>';
      this.sheet.querySelector('button').addEventListener('click', () => this.close({restoreFocus:true}));
      this.sheet.addEventListener('cancel', event => {
        event.preventDefault();
        this.close({restoreFocus:true});
      });
      this.sheet.addEventListener('click', event => {
        if (event.target !== this.sheet) return;
        const {top, left, right, bottom} = this.sheet.getBoundingClientRect();
        if (event.clientY < top || event.clientY > bottom || event.clientX < left || event.clientX > right) {
          this.close({restoreFocus:true});
        }
      });
      document.body.append(this.sheet);
      root.addEventListener('click', event => {
        const button = event.target.closest('[data-surgeon-picker]');
        if (!button || button.disabled) return;
        if (this.current?.button === button) this.close();
        else this.open(button);
      });
      root.addEventListener('keydown', event => this.keydown(event));
      this.menu.addEventListener('keydown', event => this.keydown(event));
      root.addEventListener('change', event => {
        if (event.target.matches('select[data-surgeon-select]') && event.target.isConnected) this.sync(event.target);
      });
      this.menu.addEventListener('mousedown', event => event.preventDefault());
      this.menu.addEventListener('click', event => {
        const option = event.target.closest('[data-picker-index]');
        if (option) this.choose(Number(option.dataset.pickerIndex));
      });
      this.menu.addEventListener('pointermove', event => {
        const option = event.target.closest('[data-picker-index]');
        if (option && event.pointerType !== 'touch') this.activate(Number(option.dataset.pickerIndex), false);
      });
      document.addEventListener('pointerdown', event => {
        if (this.current && !this.sheet.open && !this.current.button.contains(event.target) && !this.menu.contains(event.target)) this.close();
      });
      document.addEventListener('focusin', event => {
        if (this.current && !this.sheet.open && event.target !== this.current.button && !this.menu.contains(event.target)) this.close();
      });
      // Keep the popup outside the table's overflow area; dismiss if its anchor moves.
      document.addEventListener('scroll', event => {
        if (!this.current?.anchor || this.sheet.open || this.menu.contains(event.target)) return;
        const anchor = this.current.button.getBoundingClientRect();
        // A queued scroll from bringing the button into view may arrive after opening.
        if (Math.abs(anchor.top - this.current.anchor.top) > 1 || Math.abs(anchor.left - this.current.anchor.left) > 1) this.close();
      }, true);
      window.addEventListener('resize', () => { if (!this.sheet.open) this.close(); });
    }

    enhance(container) {
      for (const select of container.querySelectorAll('select[data-surgeon-select]')) {
        if (!select.closest('.sw-surgeon-picker')) {
          const wrapper = document.createElement('span');
          wrapper.className = 'sw-surgeon-picker';
          const button = document.createElement('button');
          button.type = 'button';
          button.id = `${select.id}-picker`;
          button.className = 'sw-picker-trigger';
          button.dataset.surgeonPicker = select.id;
          button.setAttribute('role', 'combobox');
          button.setAttribute('aria-expanded', 'false');
          button.innerHTML = '<span class="sw-picker-name"></span><svg aria-hidden="true" viewBox="0 0 12 12"><path d="m3 4.5 3 3 3-3"/></svg>';
          select.replaceWith(wrapper);
          wrapper.append(select, button);
          select.hidden = true;
          select.tabIndex = -1;
          select.setAttribute('aria-hidden', 'true');
        }
        this.sync(select);
      }
    }

    sync(select) {
      const button = document.getElementById(`${select.id}-picker`);
      if (!button) return;
      const name = select.selectedOptions[0]?.textContent || '— Unfilled —';
      button.querySelector('.sw-picker-name').textContent = name;
      button.setAttribute('aria-label', `${select.getAttribute('aria-label')}: ${name}`);
      button.setAttribute('aria-haspopup', this.phoneLayout.matches ? 'dialog' : 'listbox');
      button.setAttribute('aria-controls', this.phoneLayout.matches ? this.sheet.id : this.menu.id);
      button.title = name;
      button.disabled = select.disabled;
    }

    open(button) {
      const select = document.getElementById(button.dataset.surgeonPicker);
      if (!select || select.disabled) return;
      this.close();
      const options = [...select.options];
      this.current = {button, select, options, index: Math.max(0, select.selectedIndex), search: '', typedAt: 0};
      this.menu.setAttribute('aria-label', select.getAttribute('aria-label') || 'Surgeons');
      options.forEach((option, index) => {
        const row = document.createElement('div');
        row.id = `${this.menu.id}-${index}`;
        row.className = 'sw-picker-option';
        row.dataset.pickerIndex = index;
        row.dataset.availability = option.dataset.availability || '';
        row.dataset.surgeonId = option.value;
        row.setAttribute('role', 'option');
        row.setAttribute('aria-selected', String(option.selected));
        const name = document.createElement('span');
        name.className = 'sw-picker-option-name';
        name.textContent = option.textContent;
        row.append(name);
        if (option.dataset.statusLabel) {
          const status = document.createElement('span');
          status.className = 'sw-picker-status';
          status.textContent = option.dataset.statusLabel;
          row.append(status);
        }
        const details = [option.dataset.manualOverride === 'true' ? 'Manual override · not eligible for this duty' : '', option.dataset.reasons].filter(Boolean);
        if (details.length) {
          const detail = document.createElement('span');
          detail.className = 'sw-picker-detail';
          detail.textContent = details.join(' · ');
          row.append(detail);
        }
        this.menu.append(row);
      });
      button.setAttribute('aria-expanded', 'true');
      this.menu.hidden = false;
      if (this.phoneLayout.matches) {
        this.openSheet(select);
      } else {
        this.menu.removeAttribute('tabindex');
        document.body.append(this.menu);
        this.position();
        button.focus({preventScroll: true});
        this.activate(this.current.index);
      }
    }

    openSheet(select) {
      const duty = select.dataset.level || select.dataset.priorLevel;
      this.sheet.querySelector('h2').textContent = duty ? `Choose a ${duty} surgeon` : 'Choose a surgeon';
      const day = select.dataset.pickerDay;
      this.sheet.querySelector('.sw-picker-date').textContent = day ? new Intl.DateTimeFormat('en-GB', {
        weekday:'short', day:'numeric', month:'long', timeZone:'UTC'
      }).format(new Date(`${day}T12:00:00Z`)) : '';
      this.menu.style.cssText = '';
      this.menu.tabIndex = 0;
      this.sheet.append(this.menu);
      this.sheet.showModal();
      this.menu.focus({preventScroll:true});
      // Open at the top to surface the available options before any overrides.
      this.menu.scrollTop = 0;
      this.activate(0, false);
    }

    position() {
      const anchor = this.current.button.getBoundingClientRect();
      this.current.anchor = anchor;
      const width = Math.min(360, window.innerWidth - 16);
      const below = Math.max(0, window.innerHeight - anchor.bottom - 12);
      const above = Math.max(0, anchor.top - 12);
      this.menu.style.width = `${width}px`;
      const desired = Math.min(380, this.menu.scrollHeight);
      const useBelow = below >= desired || below >= above;
      this.menu.style.maxHeight = `${Math.min(380, useBelow ? below : above)}px`;
      this.menu.style.left = `${Math.max(8, Math.min(anchor.left, window.innerWidth - width - 8))}px`;
      this.menu.style.top = `${useBelow ? anchor.bottom + 4 : Math.max(8, anchor.top - this.menu.getBoundingClientRect().height - 4)}px`;
    }

    activate(index, scroll = true) {
      if (!this.current) return;
      this.current.index = Math.max(0, Math.min(index, this.current.options.length - 1));
      for (const row of this.menu.children) row.classList.toggle('is-active', Number(row.dataset.pickerIndex) === this.current.index);
      const active = this.menu.children[this.current.index];
      const focusTarget = this.sheet.open ? this.menu : this.current.button;
      focusTarget.setAttribute('aria-activedescendant', active.id);
      if (scroll) {
        const item = active.getBoundingClientRect(), viewport = this.menu.getBoundingClientRect();
        if (item.top < viewport.top + 6) this.menu.scrollTop -= viewport.top + 6 - item.top;
        else if (item.bottom > viewport.bottom - 6) this.menu.scrollTop += item.bottom - viewport.bottom + 6;
      }
    }

    choose(index) {
      if (!this.current) return;
      const {select, button, options} = this.current;
      if (select.disabled || !options[index]) return;
      const changed = select.value !== options[index].value;
      select.value = options[index].value;
      const focusId = button.id;
      this.sync(select);
      this.close();
      // Reuse the editor's change event so balance, locks and warnings stay in sync.
      if (changed) select.dispatchEvent(new Event('change', {bubbles: true}));
      document.getElementById(focusId)?.focus({preventScroll: true});
    }

    close({restoreFocus = false} = {}) {
      const button = this.current?.button;
      if (button) {
        button.setAttribute('aria-expanded', 'false');
        button.removeAttribute('aria-activedescendant');
      }
      this.current = null;
      if (this.sheet.open) this.sheet.close();
      this.menu.removeAttribute('aria-activedescendant');
      this.menu.hidden = true;
      this.menu.replaceChildren();
      if (restoreFocus && button?.isConnected) button.focus({preventScroll:true});
    }

    keydown(event) {
      const inSheet = this.sheet.open && event.target === this.menu;
      const button = inSheet ? this.current?.button : event.target.closest('[data-surgeon-picker]');
      if (!button || button.disabled || event.ctrlKey || event.metaKey) return;
      if (event.key === 'Tab') { if (!inSheet) this.close(); return; }
      if (event.key === 'Escape' || event.altKey && event.key === 'ArrowUp') {
        if (this.current) { event.preventDefault(); event.stopPropagation(); this.close({restoreFocus:inSheet}); }
        return;
      }
      if (event.altKey && event.key !== 'ArrowDown') return;
      const navigation = ['ArrowDown', 'ArrowUp', 'Home', 'End', 'Enter', ' '].includes(event.key);
      const typing = event.key.length === 1 && event.key !== ' ';
      if (!navigation && !typing) return;
      event.preventDefault();
      const wasOpen = this.current?.button === button;
      if (!wasOpen) this.open(button);
      if (!this.current) return;
      if (['Enter', ' '].includes(event.key)) { if (wasOpen) this.choose(this.current.index); return; }
      if (event.key === 'Home') return this.activate(0);
      if (event.key === 'End') return this.activate(this.current.options.length - 1);
      if (event.key === 'ArrowDown') return this.activate(this.current.index + (wasOpen ? 1 : 0));
      if (event.key === 'ArrowUp') return this.activate(this.current.index - (wasOpen ? 1 : 0));
      const now = Date.now(), key = event.key.toLocaleLowerCase();
      this.current.search = now - this.current.typedAt > 700 ? key : this.current.search + key;
      this.current.typedAt = now;
      const query = [...this.current.search].every(char => char === key) ? key : this.current.search;
      const {options, index} = this.current;
      for (let offset = query.length === 1 ? 1 : 0; offset <= options.length; offset++) {
        const next = (index + offset) % options.length;
        if (options[next].textContent.toLocaleLowerCase().startsWith(query)) { this.activate(next); break; }
      }
    }
  }
  window.SurgeonPicker = SurgeonPicker;
})();
