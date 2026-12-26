import os, re, shutil, subprocess, tempfile, time, uuid, zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np
import pypdfium2 as pdfium
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from music21 import (articulations, converter, defaults, duration, expressions, layout,
                     note, spanner, stream)
from PIL import Image, ImageOps

app = FastAPI(title="Score Splitter")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

defaults.author = ""  # bỏ chữ "Music21" ở góc bản nhạc
AUDIVERIS = "/opt/audiveris/bin/Audiveris"
MSCORE = shutil.which("mscore3") or shutil.which("musescore3") or "musescore3"
HOME = "/tmp/home"
os.makedirs(HOME, exist_ok=True)
MAX_BYTES, MAX_PAGES = 25 * 1024 * 1024, 20
STYLE = ('<museScore version="3.02"><Style><createMultiMeasureRests>1</createMultiMeasureRests>'
         '<minEmptyMeasures>2</minEmptyMeasures></Style></museScore>')
JOBS = {}
POOL = ThreadPoolExecutor(max_workers=1)


class UserError(Exception):
    pass


def run(cmd, timeout):
    return subprocess.run(["xvfb-run", "-a", *cmd], env={**os.environ, "HOME": HOME},
                          capture_output=True, text=True, errors="replace", timeout=timeout)


# ---------- 1. Lọc ảnh ----------
def deskew(gray):
    small = cv2.resize(gray, None, fx=800 / gray.shape[1], fy=800 / gray.shape[1])
    ink = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    h, w = ink.shape

    def sharpness(angle):
        m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1)
        return np.var(cv2.warpAffine(ink, m, (w, h)).sum(axis=1, dtype=np.float64))

    best = max(np.arange(-4, 4.01, 0.2), key=sharpness)
    if abs(best) < 0.15:
        return gray
    h, w = gray.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), float(best), 1)
    return cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_CUBIC, borderValue=255)


def clean_page(bgr, strong):
    # Kênh sáng nhất làm nhạt mực màu (dấu mộc, watermark màu), mực đen vẫn đen
    gray = bgr.max(axis=2)
    h, w = gray.shape
    scale = min(max(1.0, 2480 / w), (18_000_000 / (w * h)) ** 0.5)
    gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    gray = deskew(gray)
    if not strong:
        return gray
    # Ước lượng nền giấy rồi chia ra để khử bóng và giấy ố
    small = cv2.resize(gray, None, fx=0.25, fy=0.25)
    bg = cv2.medianBlur(cv2.dilate(small, np.ones((7, 7), np.uint8)), 21)
    bg = cv2.resize(bg, (gray.shape[1], gray.shape[0]))
    flat = cv2.divide(gray, bg, scale=255)
    cut = cv2.threshold(flat, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[0]
    cut = float(np.clip(cut, 140, 195))  # sáng hơn mức này = watermark / nền
    local = cv2.adaptiveThreshold(flat, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                  cv2.THRESH_BINARY_INV, 51, 15)
    ink = cv2.bitwise_and(local, ((flat < cut) * 255).astype(np.uint8))
    ink[flat < 100] = 255  # giữ ruột các mảng đen đậm
    _, labels, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    tiny = stats[:, cv2.CC_STAT_AREA] < 4  # chấm dôi, staccato lớn hơn nhiều
    tiny[0] = False
    ink[tiny[labels]] = 0
    return 255 - ink


def load_pages(paths):
    for p in paths:
        if p.suffix.lower() == ".pdf":
            doc = pdfium.PdfDocument(str(p))
            if len(doc) > MAX_PAGES:
                raise UserError(f"PDF dài quá {MAX_PAGES} trang, hãy chia nhỏ.")
            for page in doc:
                w, h = page.get_size()
                scale = min(300 / 72, (18_000_000 / (w * h)) ** 0.5)
                yield np.array(page.render(scale=scale).to_pil().convert("RGB"))
        else:
            try:
                img = ImageOps.exif_transpose(Image.open(p)).convert("RGB")
            except Exception:
                raise UserError("Chỉ nhận PDF hoặc ảnh JPG/PNG.")
            if min(img.size) < 900:
                raise UserError("Ảnh quá nhỏ. Hãy chụp rõ hơn hoặc dùng bản quét 300 dpi.")
            yield np.array(img)


def prepare_input(paths, work, strong):
    pages = []
    for rgb in load_pages(paths):
        pages.append(Image.fromarray(clean_page(rgb[:, :, ::-1], strong)))
        if len(pages) > MAX_PAGES:
            raise UserError(f"Quá {MAX_PAGES} trang.")
    out = work / "input.pdf"
    pages[0].save(out, save_all=True, append_images=pages[1:], resolution=300)
    return out


# ---------- 2. Kiểm toán tiết tấu ----------
def mark(elements, color):
    for e in elements:
        e.style.color = color


def shift(box, after, delta):
    for e in after:
        box.setElementOffset(e, e.offset + delta)


def fix_dot(box, els, missing):
    found = [i for i in range(len(els) - 1)
             if not els[i].duration.dots and not els[i].duration.tuplets
             and els[i].quarterLength == 2 * missing
             and 0 < els[i + 1].quarterLength <= missing]
    if len(found) != 1:  # nhiều khả năng thì không đoán
        return False
    i = found[0]
    els[i].duration.dots = 1
    shift(box, els[i + 1:], missing)
    mark([els[i]], "orange")
    return True


def tuplet_runs(els, extra):
    """Nhóm 3/5/6 nốt bằng nhau; ưu tiên đúng một cụm nối đuôi (beam)."""
    def usable(run):
        return (len({e.quarterLength for e in run}) == 1 and run[0].quarterLength > 0
                and not any(e.duration.tuplets or e.duration.dots for e in run)
                and any(not e.isRest for e in run))

    beamed, run = [], []
    for e in els:
        types = [b.type for b in getattr(e, "beams", [])][:1]
        if types == ["start"]:
            run = [e]
        elif run:
            run.append(e)
        if types == ["stop"]:
            if len(run) in (3, 5, 6) and usable(run):
                beamed.append(run)
            run = []

    def saving(r):
        return (len(r) - (2 if len(r) == 3 else 4)) * r[0].quarterLength

    if beamed and sum(saving(r) for r in beamed) == extra:
        return beamed
    return []


def fix_tuplets(box, els, extra):
    runs = tuplet_runs(els, extra)
    for r in runs:
        n, normal, old = len(r), 2 if len(r) == 3 else 4, r[0].quarterLength
        for k, e in enumerate(r):
            t = duration.Tuplet(n, normal)
            if k in (0, n - 1):
                t.type = "start" if k == 0 else "stop"
            later = [x for x in box.notesAndRests if x.offset > e.offset]
            e.duration.appendTuplet(t)
            shift(box, later, e.quarterLength - old)
        mark(r, "orange")
    return bool(runs)


def audit(part):
    """Trả về (số ô đã tự sửa, danh sách ô còn nghi ngờ)."""
    fixed, bad, sig, pickup = 0, [], None, False
    measures = list(part.getElementsByClass(stream.Measure))
    for idx, m in enumerate(measures):
        sig = m.timeSignature or sig
        if not sig:
            continue
        bar = sig.barDuration.quarterLength
        boxes = list(m.voices) or [m]
        for v, box in enumerate(boxes):
            els = list(box.notesAndRests)
            if not els:
                continue
            if len(els) == 1 and els[0].isRest:
                els[0].duration = duration.Duration(bar)
                continue
            diff = bar - box.highestTime
            if diff == 0 or (v > 0 and diff > 0):
                continue
            if diff > 0 and idx == 0:  # ô lấy đà
                pickup = True
                m.paddingLeft = diff
                continue
            if diff > 0 and pickup and idx == len(measures) - 1:
                continue
            ok = fix_dot(box, els, diff) if diff > 0 else fix_tuplets(box, els, -diff)
            if ok and box.highestTime == bar:
                fixed += 1
                continue
            mark(box.notesAndRests, "red")
            bad.append(m.number)
            gap = bar - box.highestTime
            if gap > 0 and (gap * 16) % 1 == 0:
                rest = note.Rest(quarterLength=gap)
                rest.style.color = "red"
                box.insert(box.highestTime, rest)
    return fixed, sorted(set(bad))


# ---------- 3. Tách bè và xuất ----------
def safe(name):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" ._")[:50] or "Part"


def groups_of(score):
    groups = {}
    for i, p in enumerate(score.parts):
        key = str(p.id).split("-Staff")[0] if isinstance(p, stream.PartStaff) else f"#{i}"
        groups.setdefault(key, []).append(p)
    return list(groups.values())


def merge_split_parts(groups):
    """Ghép các bè bị tách do tên đổi giữa các dòng (Flute 1 -> Flt. 1)."""
    if any(len(g) != 1 for g in groups):
        return groups
    info = []
    for i, g in enumerate(groups):
        ms = list(g[0].getElementsByClass(stream.Measure))
        on = [k for k, m in enumerate(ms) if list(m.recurse().notes)]
        if not on:
            return groups
        clef = [c.sign for c in g[0].recurse().getElementsByClass("Clef")][:1]
        info.append((on[0], on[-1], i, clef, ms))
    blocks, end = [], -1
    for item in sorted(info, key=lambda x: x[0]):
        if item[0] > end:
            blocks.append([])
        blocks[-1].append(item)
        end = max(end, item[1])
    k = len(blocks[0])
    if len(blocks) < 2 or k < 2 or any(len(b) != k for b in blocks):
        return groups
    for b in blocks:
        b.sort(key=lambda x: x[2])
    if any([x[3] for x in b] != [x[3] for x in blocks[0]] for b in blocks):
        return groups
    for pos in range(k):
        first = blocks[0][pos]
        base = groups[first[2]][0]
        for block in blocks[1:]:
            start, stop, i, _, ms = block[pos]
            other = groups[i][0]
            for n in range(start, min(stop + 1, len(first[4]))):
                base.replace(first[4][n], ms[n])
            for sp in list(other.getElementsByClass(spanner.Spanner)):
                base.insert(0, sp)
    return [groups[x[2]] for x in blocks[0]]


def fix_bows(part):
    """OCR hay đọc ký hiệu cung thành chữ H, V: đổi lại thành ký hiệu thật."""
    bows = {"H": articulations.DownBow, "V": articulations.UpBow, "∨": articulations.UpBow}
    for n in part.recurse().notes:
        keep = []
        for ly in n.lyrics:
            text = (ly.text or "").strip()
            if text in bows:
                n.articulations.append(bows[text]())
            elif text not in ("", "-"):
                keep.append(ly)
        n.lyrics = keep
    for t in list(part.recurse().getElementsByClass(expressions.TextExpression)):
        if t.content.strip() in bows:
            after = t.activeSite.notes.stream()
            near = [n for n in after if n.offset >= t.offset]
            if near:
                near[0].articulations.append(bows[t.content.strip()]())
                t.activeSite.remove(t)


def load_movements(mxls):
    """Nối các đoạn theo VỊ TRÍ khuông khi số bè bằng nhau."""
    scores = [converter.parse(m) for m in mxls]
    all_groups = [groups_of(s) for s in scores]
    shape = [len(g) for g in all_groups[0]]
    if any([len(g) for g in gs] != shape for gs in all_groups):
        return [(f"doan{i}_", s, gs) for i, (s, gs) in enumerate(zip(scores, all_groups), 1)]
    base = all_groups[0]
    for later in all_groups[1:]:
        for g1, g2 in zip(base, later):
            for p1, p2 in zip(g1, g2):
                number = max((m.number for m in p1.getElementsByClass(stream.Measure)), default=0)
                for m in list(p2.getElementsByClass(stream.Measure)):
                    number += 1
                    m.number = number
                    p1.append(m)
                for sp in list(p2.getElementsByClass(spanner.Spanner)):
                    p1.insert(0, sp)
    return [("", scores[0], base)]


def strip_layout(part):
    for el in list(part.recurse()):
        if isinstance(el, (layout.PageLayout, layout.SystemLayout, layout.StaffLayout)):
            el.activeSite.remove(el)


def export_part(score, parts, name, out, style):
    single = stream.Score()
    if score.metadata:
        single.insert(0, score.metadata)
    for p in parts:
        single.insert(0, p)
    if len(parts) > 1:
        single.insert(0, layout.StaffGroup(parts, symbol="brace", barTogether=True))
    xml = out.parent / f"{name}.musicxml"
    mscz = out / f"{name}.mscz"
    try:
        single.write("musicxml", fp=xml)
        run([MSCORE, "-S", str(style), "-o", str(mscz), str(xml)], 180)
        if not mscz.exists():
            raise RuntimeError("không tạo được mscz")
        for ext in ("pdf", "mxl"):
            run([MSCORE, "-o", str(out / f"{name}.{ext}"), str(mscz)], 180)
    except Exception as e:
        print("Lỗi bè", name, repr(e), flush=True)
        if xml.exists():
            shutil.copy(xml, out / xml.name)
    return mscz.exists()


def process(job, paths, work, strong):
    try:
        job.update(step="1/4 Xóa watermark và lọc ảnh", progress=5, ceil=20)
        source = prepare_input(paths, work, strong)
        omr, out = work / "omr", work / "parts"
        omr.mkdir()
        out.mkdir()
        job.update(step="2/4 Quét nốt nhạc", progress=20, ceil=65)
        res = run([AUDIVERIS, "-batch", "-transcribe", "-export", "-output", str(omr),
                   "--", str(source)], 1500)
        mxls = sorted(omr.rglob("*.mxl"),
                      key=lambda p: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", p.name)])
        if not mxls:
            print(res.stdout[-4000:], res.stderr[-2000:], flush=True)
            raise UserError("Không nhận diện được. Hãy chụp thẳng, đủ sáng, hoặc dùng bản quét "
                            "300 dpi; cũng thử tắt/bật ô lọc mạnh.")
        job.update(step="3/4 Kiểm toán tiết tấu và tách bè", progress=65, ceil=72)
        todo, dropped = [], []
        for prefix, score, groups in load_movements(mxls):
            for n, parts in enumerate(merge_split_parts(groups), 1):
                name = f"{prefix}{n:02d}_{safe(parts[0].partName or 'Part')}"
                if not any(list(p.recurse().notes) for p in parts):
                    dropped.append(name)
                    continue
                fixed, bad = 0, set()
                for p in parts:
                    strip_layout(p)
                    fix_bows(p)
                    try:
                        f, b = audit(p)
                        fixed += f
                        bad.update(b)
                    except Exception as e:
                        print("Lỗi kiểm toán", name, repr(e), flush=True)
                        bad.add("không kiểm được")
                todo.append((score, parts, name, fixed, [str(x) for x in sorted(bad, key=str)]))
        style = work / "parts.mss"
        style.write_text(STYLE)
        result = []
        for i, (score, parts, name, fixed, bad) in enumerate(todo):
            job.update(step=f"4/4 Xuất {name} ({i + 1}/{len(todo)})",
                       progress=72 + 26 * i // len(todo), ceil=72 + 26 * (i + 1) // len(todo))
            ok = export_part(score, parts, name, out, style)
            result.append({"name": name, "fixed": fixed, "bad": bad, "ok": ok,
                           "pdf": (out / f"{name}.pdf").exists()})
        if not any(r["ok"] for r in result):
            raise UserError("Không tạo được phân phổ nào. Xem /tmp/api.log.")
        for i, m in enumerate(mxls, 1):
            shutil.copy(m, out / f"tong_pho_goc_{i}.mxl")
        shutil.copy(source, out / "anh_da_loc.pdf")
        with zipfile.ZipFile(work / "parts.zip", "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(out.iterdir()):
                z.write(f, f.name)
        job.update(status="done", step="Xong", progress=100, ceil=100, parts=result, dropped=dropped)
    except UserError as e:
        job.update(status="error", error=str(e))
    except subprocess.TimeoutExpired:
        job.update(status="error", error="Xử lý quá lâu. Hãy thử ít trang hơn.")
    except Exception as e:
        print("Lỗi:", repr(e), flush=True)
        job.update(status="error", error="Lỗi xử lý. Xem /tmp/api.log trong Codespace.")


@app.get("/")
@app.get("/health")
def health():
    return {"ok": True}


@app.post("/jobs")
def create_job(files: list[UploadFile] = File(...), strong: bool = Form(True)):
    for jid, j in list(JOBS.items()):
        if j["status"] != "working" and time.time() - j["time"] > 3600:
            shutil.rmtree(j["work"], ignore_errors=True)
            del JOBS[jid]
    work = Path(tempfile.mkdtemp(prefix="score_"))
    paths, total = [], 0
    for i, f in enumerate(files[:MAX_PAGES]):
        data = f.file.read(MAX_BYTES + 1)
        total += len(data)
        if total > MAX_BYTES:
            shutil.rmtree(work, ignore_errors=True)
            raise HTTPException(413, "File quá lớn (tối đa 25 MB).")
        p = work / f"in{i:02d}{Path(f.filename or '').suffix.lower() or '.jpg'}"
        p.write_bytes(data)
        paths.append(p)
    jid = uuid.uuid4().hex
    JOBS[jid] = {"status": "working", "step": "Đang chờ đến lượt", "progress": 2, "ceil": 4,
                 "time": time.time(), "work": str(work)}
    POOL.submit(process, JOBS[jid], paths, work, strong)
    return {"id": jid}


def get_job(jid):
    if jid not in JOBS:
        raise HTTPException(404, "Không còn tác vụ này (backend có thể vừa khởi động lại).")
    return JOBS[jid]


@app.get("/status/{jid}")
def status(jid: str):
    return {k: v for k, v in get_job(jid).items() if k not in ("work", "time")}


@app.get("/pdf/{jid}/{index}")
def preview(jid: str, index: int):
    j = get_job(jid)
    if j["status"] != "done" or not 0 <= index < len(j["parts"]) or not j["parts"][index]["pdf"]:
        raise HTTPException(404, "Không có PDF.")
    name = j["parts"][index]["name"]
    return FileResponse(Path(j["work"]) / "parts" / f"{name}.pdf", media_type="application/pdf",
                        filename=f"{name}.pdf", content_disposition_type="inline")


@app.get("/download/{jid}")
def download(jid: str):
    j = get_job(jid)
    if j["status"] != "done":
        raise HTTPException(404, "File chưa sẵn sàng.")
    return FileResponse(Path(j["work"]) / "parts.zip", filename="phan_pho.zip")
