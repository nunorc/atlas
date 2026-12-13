// Sim-Ops-Ng extension: telemetry re-auth dialog, shown when /health reports `auth_rejected`.
(function () {
  const overlay = document.createElement('div');
  overlay.id = 'repw-overlay';
  overlay.className = 'overlay hidden';
  overlay.innerHTML = `
    <div class="auth-card">
      <h2>Telemetry Auth Failed</h2>
      <p>The simulator rejected the telemetry password. Enter the current user
         password to reconnect.</p>
      <div>
        <label for="repw-input">User password</label>
        <input type="password" id="repw-input" placeholder="user password"
               autocomplete="off" />
      </div>
      <button id="repw-btn" type="button">Reconnect</button>
      <span id="repw-error" class="error">Could not update password.</span>
    </div>`;
  document.body.appendChild(overlay);

  const repwInput = overlay.querySelector('#repw-input');
  const repwBtn = overlay.querySelector('#repw-btn');
  const repwError = overlay.querySelector('#repw-error');

  function showRepwDialog() {
    if (!overlay.classList.contains('hidden')) return;  // already open
    overlay.classList.remove('hidden');
    repwInput.focus();
  }
  function hideRepwDialog() {
    overlay.classList.add('hidden');
    repwError.classList.remove('visible');
  }

  async function submitRepw() {
    const pw = repwInput.value;
    if (!pw) {
      repwError.textContent = 'Please enter a password.';
      repwError.classList.add('visible');
      return;
    }
    repwBtn.disabled = true;
    repwError.classList.remove('visible');
    try {
      const r = await fetch('telemetry-password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'x-atlas-password': ATLAS.password() },
        body: JSON.stringify({ password: pw }),
      });
      if (!r.ok) {
        repwError.textContent = r.status === 401
          ? 'Session expired. Refresh the page.'
          : 'Could not update password.';
        repwError.classList.add('visible');
        return;
      }
      repwInput.value = '';
      hideRepwDialog();
      ATLAS.setStatus('reconnecting…');
      setTimeout(ATLAS.refreshHealth, 2500);  // give the client time to reconnect
    } catch (e) {
      repwError.textContent = 'Server offline. Try again.';
      repwError.classList.add('visible');
    } finally {
      repwBtn.disabled = false;
    }
  }
  repwBtn.addEventListener('click', submitRepw);
  repwInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') submitRepw(); });

  // Prompt for a new password only when the sim API actively rejected ours.
  ATLAS.onHealth((d) => {
    if (d.telemetry_connected) {
      hideRepwDialog();
    } else if (d.auth_rejected) {
      showRepwDialog();
    }
  });
})();
