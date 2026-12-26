const $ = id => document.getElementById(id);
let files = [], busy = false;
const clean = u => u.trim().replace(/\/+$/, '');

// Nhớ địa chỉ backend; có thể gửi bạn bè link dạng ...vercel.app/?api=https://...
try {
  const shared = new URLSearchParams(location.search).get('api');
  const saved = localStorage.getItem('backend') || '';
  const ok = shared && /^https:\/\/[\w-]+\.app\.github\.dev\/?$/.test(shared)
    && (shared === saved || confirm('Dùng backend này? Chỉ đồng ý nếu bạn tin người gửi:\n' + shared));
  $('url').value = ok ? shared : saved;
  if (ok) localStorage.setItem('backend', clean(shared));
} catch {}
function base() {
  const u = clean($('url').value);
  if (!u) throw new Error('Hãy nhập địa chỉ backend.');
  try { localStorage.setItem('backend', u); } catch {}
  return u;
}
$('url').onchange = () => { try { base(); } catch {} };
const say = t => $('status').textContent = t;

async function api(path, options) {
  let res;
  try { res = await fetch(base() + path, options); }
  catch { throw new Error('Không kết nối được. Kiểm tra Codespace đang chạy và cổng 7860 là Public.'); }
  const data = await res.json().catch(() => null);
  if (!res.ok || !data) throw new Error(data?.detail || `Backend báo lỗi (${res.status}).`);
  return data;
}

function refresh() {
  $('chosen').textContent = files.length ? files.map((f, i) => `${i + 1}. ${f.name}`).join(', ') : 'Chưa chọn file.';
  $('go').disabled = busy || !files.length;
}
function add(e) {
  const picked = [...e.target.files];
  const isPdf = f => /\.pdf$/i.test(f.name);
  files = picked.some(isPdf) ? [picked.find(isPdf)] : files.filter(f => !isPdf(f)).concat(picked);
  e.target.value = '';
  refresh();
}
$('camera').onchange = add;
$('file').onchange = add;
$('clear').onclick = () => { files = []; refresh(); };
$('test').onclick = async () => {
  try { say('Đang kiểm tra…'); await api('/health'); say('Kết nối tốt.'); }
  catch (e) { say(e.message); }
};

function show(job, id) {
  job.parts.forEach((p, i) => {
    const li = document.createElement('li');
    const name = document.createElement('strong');
    name.textContent = p.name;
    const note = document.createElement('small');
    note.textContent = (p.ok ? '' : 'Xuất MSCZ lỗi, có MusicXML thay thế. ')
      + (p.fixed ? `Tự sửa ${p.fixed} ô (nốt cam). ` : '')
      + (p.bad.length ? `Cần dò lại ô (nốt đỏ): ${p.bad.join(', ')}.` : 'Không phát hiện ô lệch nhịp.');
    li.append(name, note);
    if (p.pdf) {
      const a = document.createElement('a');
      a.href = `${base()}/pdf/${id}/${i}`;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = 'Xem trước PDF';
      li.append(a);
    }
    $('parts').append(li);
  });
  $('download').href = `${base()}/download/${id}`;
  $('download').hidden = false;
}

$('go').onclick = async () => {
  busy = true; refresh();
  $('download').hidden = true;
  $('parts').replaceChildren();
  $('bar').hidden = false;
  $('bar').value = 0;
  try {
    const form = new FormData();
    files.forEach((f, i) => form.append('files', f, `${i}_${f.name}`));
    form.append('strong', $('strong').checked);
    say('Đang tải file lên…');
    const { id } = await api('/jobs', { method: 'POST', body: form });
    let job, errors = 0, pct = 0;
    do {
      await new Promise(r => setTimeout(r, 2000));
      try { job = await api('/status/' + id); errors = 0; }
      catch (e) { if (++errors > 5) throw e; continue; }
      if (job.status === 'error') throw new Error(job.error);
      pct = Math.max(job.progress, Math.min(job.ceil, pct + 0.5));
      $('bar').value = pct;
      say(`${Math.floor(pct)}% · ${job.step}`);
    } while (!job || job.status === 'working');
    show(job, id);
    say(`Xong ${job.parts.length} phân phổ.` + (job.dropped.length ? ` Đã bỏ bè rỗng: ${job.dropped.join(', ')}.` : ''));
  } catch (e) {
    say(e.message);
    $('bar').hidden = true;
  } finally {
    busy = false; refresh();
  }
};
