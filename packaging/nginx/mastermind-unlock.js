const form = document.querySelector('form');
const secret = document.querySelector('#access-key');
const button = form.querySelector('button');
const status = document.querySelector('#status');

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (button.disabled || !secret.value) return;
  button.disabled = true;
  const body = JSON.stringify({access_key: secret.value});
  secret.value = '';
  status.textContent = 'Opening Vault…';
  try {
    const response = await fetch('/api/auth/login', {
      method: 'POST', credentials: 'same-origin', cache: 'no-store',
      headers: {'Content-Type': 'application/json'}, body,
    });
    const result = await response.json();
    if (!response.ok || !result.authenticated) throw Error(result.error?.message || 'Vault could not be opened.');
    window.location.reload();
  } catch (error) {
    status.textContent = error.message;
    button.disabled = false;
    secret.focus();
  }
});
