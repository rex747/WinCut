(() => {
  const form = document.getElementById('uploadForm');
  if (!form) return;
  const csrf = form.dataset.csrf;
  const btn = document.getElementById('upBtn');
  const progress = document.getElementById('upProgress');
  const statusEl = document.getElementById('upStatus');
  const setStatus = t => { statusEl.style.display = 'block'; statusEl.textContent = t; };

  async function putChunk(id, blob, offset) {
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const r = await fetch(`/staff/uploads/${id}/chunk?offset=${offset}`,
                              { method: 'PUT', headers: { 'X-CSRF-Token': csrf }, body: blob });
        if (r.status === 409) {
          const s = await (await fetch(`/staff/uploads/${id}/status`)).json();
          return s.received;                      // рассинхрон — продолжаем с серверного offset
        }
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return (await r.json()).received;
      } catch (e) {
        if (attempt === 2) throw e;
        await new Promise(res => setTimeout(res, 1500 * (attempt + 1)));
      }
    }
  }

  form.addEventListener('submit', async e => {
    e.preventDefault();
    const file = document.getElementById('upFile').files[0];
    if (!file) return;
    btn.disabled = true; progress.style.display = 'block';
    try {
      const fd = new FormData();
      fd.set('filename', file.name); fd.set('size', file.size);
      fd.set('version_id', document.getElementById('upVersion').value); fd.set('csrf', csrf);
      const init = await fetch('/staff/uploads/init', { method: 'POST', body: fd });
      if (!init.ok) throw new Error(await init.text());
      const { upload_id, chunk_size } = await init.json();
      let offset = (await (await fetch(`/staff/uploads/${upload_id}/status`)).json()).received;
      while (offset < file.size) {
        offset = await putChunk(upload_id, file.slice(offset, offset + chunk_size), offset);
        progress.value = offset / file.size * 100;
        setStatus(`Загружено ${(offset / 1048576).toFixed(1)} МБ из ${(file.size / 1048576).toFixed(1)} МБ`);
      }
      const done = new FormData();
      done.set('csrf', csrf); done.set('notes', document.getElementById('upNotes').value);
      const fin = await fetch(`/staff/uploads/${upload_id}/complete`, { method: 'POST', body: done });
      if (!fin.ok) throw new Error(await fin.text());
      setStatus('Готово. SHA-256: ' + (await fin.json()).sha256);
      location.reload();
    } catch (err) { setStatus('Ошибка: ' + err.message); }
    btn.disabled = false;
  });
})();
