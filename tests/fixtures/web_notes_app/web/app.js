async function refresh() {
  const res = await fetch('/api/notes');
  const data = await res.json();
  const list = document.getElementById('note-list');
  list.innerHTML = '';
  for (const item of data.items || []) {
    const li = document.createElement('li');
    li.textContent = item.content;
    list.appendChild(li);
  }
}
document.getElementById('note-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const input = document.getElementById('note-input');
  const error = document.getElementById('error');
  error.textContent = '';
  const res = await fetch('/api/notes', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({content: input.value}),
  });
  if (!res.ok) {
    const payload = await res.json().catch(() => ({}));
    error.textContent = payload.error || '提交失败';
    return;
  }
  input.value = '';
  await refresh();
});
refresh();
