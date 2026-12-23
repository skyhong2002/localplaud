'use strict';
// Authentication pages end the previous workspace's client-side history.
if (document.body.classList.contains('auth-shell')) {
  try { localStorage.removeItem('htmx-history-cache'); sessionStorage.clear(); } catch (_) {}
}
const localTime = new Intl.DateTimeFormat('zh-TW', {
  dateStyle: 'medium', timeStyle: 'short',
  hourCycle: document.documentElement.dataset.hourCycle === '12' ? 'h12' : 'h23'
});
document.querySelectorAll('.session-detail time').forEach(time => {
  time.textContent = localTime.format(new Date(time.dateTime));
});

function syncSaveButton(select) {
  select.form.querySelector('button[type="submit"]').disabled = select.value === select.dataset.current;
}
document.querySelectorAll('.user-controls select').forEach(select => {
  syncSaveButton(select);
  select.addEventListener('change', () => syncSaveButton(select));
});
document.addEventListener('submit', event => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  if (!form.closest('.account-page, .auth-shell')) return;
  const status = form.querySelector('.user-controls select');
  if (status && status.value === status.dataset.current) { event.preventDefault(); return; }
  if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) { event.preventDefault(); return; }
  const password = form.elements.namedItem('password');
  const confirmation = form.elements.namedItem('password_confirm');
  if (password && confirmation && password.value !== confirmation.value) {
    event.preventDefault(); confirmation.setCustomValidity('兩次輸入的密碼不相同。'); confirmation.reportValidity();
    confirmation.addEventListener('input', () => confirmation.setCustomValidity(''), {once:true});
    return;
  }
  if (form.dataset.submitLabel) {
    const button = form.querySelector('button[type="submit"]');
    if (button) { button.dataset.originalLabel = button.textContent; button.textContent = form.dataset.submitLabel; button.disabled = true; }
    form.setAttribute('aria-busy', 'true');
  }
});
window.addEventListener('pageshow', () => {
  document.querySelectorAll('button[data-original-label]').forEach(button => { button.textContent = button.dataset.originalLabel; button.disabled = false; });
  document.querySelectorAll('.user-controls select').forEach(syncSaveButton);
  document.querySelectorAll('form[aria-busy]').forEach(form => form.removeAttribute('aria-busy'));
});
