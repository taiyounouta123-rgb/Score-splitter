const $ = id => document.getElementById(id);
let files = [], busy = false;

try { $('url').value = localStorage.getItem('backend') || ''; } catch {}

function base() {
  const u = $('url').value.trim().replace(/\/+$/, '');
  if (!u) throw new Error('Hãy nhập địa chỉ backend.');
  try { localStorage.setItem('backend', u); } catch {}
  return u;
}
const say = text => $('status').textContent = text;

async function api(path, options) {
  let res;
  try { res = await fetch(base() + path, options); }
  catch (e) { throw new Error('Không kết nối được. Kiểm tra địa chỉ, Codespace đang chạy và cổng 7860 để Public.'); }
  const data = await res.json().catch(() => null);
  if (!res.ok || !data) throw new Error(data?.detail || `Backend báo lỗi (${res.status}).`);
  return data;
}

function refresh() {
  $('chosen').textContent = files.length ? files.map((f, i) => `${i + 1}. ${f.name}`).join(', ') : 'Chưa chọn file.';
  $('go').disabled = busy || !files.length;
}
function add(event) {
  const picked = [...event.target.files];
  const isPdf = f => /\.pdf$/i.test(f.name);
  if (picked.some(isPdf)) files = [picked.find(isPdf)];
  else files = files.filter(f => !isPdf(f)).concat(picked);
  event.target.value = '';
  refresh();
}
$('camera').onchange = add;
$('file').onchange = add;
$('clear').onclick = () => { files = []; refresh(); };

$('test').onclick = async () => {
  try { say('Đang kiểm tra…'); await api('/health'); say('Kết nối tốt.'); }
  catch (e) { say(e.message); }
};

$('go').onclick = async () => {
  busy = true; refresh();
  $('staff').classList.add('busy');
  $('download').hidden = true;
  $('parts').replaceChildren();
  const start = Date.now();
  try {
    const form = new FormData();
    files.forEach((f, i) => form.append('files', f, `${i}_${f.name}`));
    say('Đang tải file lên…');
    const { id } = await api('/jobs', { method: 'POST', body: form });
    let job, errors = 0;
    do {
      await new Promise(r => setTimeout(r, 3000));
      try { job = await api('/jobs/' + id); errors = 0; }
      catch (e) { if (++errors > 4) throw e; job = { status: 'working', step: 'Đang kết nối lại' }; }
      say(`${job.step}… ${Math.round((Date.now() - start) / 1000)} giây`);
    } while (job.status === 'working');
    if (job.status === 'error') throw new Error(job.error);
    for (const name of job.parts) {
      const li = document.createElement('li');
      li.textContent = name;
      $('parts').append(li);
    }
    $('download').href = `${base()}/jobs/${id}/download`;
    $('download').hidden = false;
    say(`Xong: ${job.parts.length} phân phổ.` + (job.failed.length ? ` Chưa chuyển được: ${job.failed.join(', ')} (có file MusicXML thay thế).` : ''));
  } catch (e) {
    say(e.message);
  } finally {
    busy = false; refresh();
    $('staff').classList.remove('busy');
  }
};
