import os, re, shutil, subprocess, tempfile, time, uuid, zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from music21 import converter, layout, stream
from PIL import Image, ImageOps

app = FastAPI(title="Score Splitter")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

AUDIVERIS = "/opt/audiveris/bin/Audiveris"
MSCORE = shutil.which("mscore3") or shutil.which("musescore3") or "musescore3"
HOME = "/tmp/home"
os.makedirs(HOME, exist_ok=True)
MAX_BYTES = 25 * 1024 * 1024
JOBS = {}
POOL = ThreadPoolExecutor(max_workers=1)  # máy miễn phí: xử lý lần lượt


class UserError(Exception):
    pass


def run(cmd, timeout):
    env = {**os.environ, "HOME": HOME}
    return subprocess.run(["xvfb-run", "-a", *cmd], env=env, capture_output=True,
                          text=True, errors="replace", timeout=timeout)


def prepare_input(paths, work):
    """PDF giữ nguyên; ảnh được xoay đúng chiều, chuyển xám, gộp nhiều trang thành 1 PDF."""
    if len(paths) == 1 and paths[0].suffix.lower() == ".pdf":
        return paths[0]
    pages = []
    for p in paths:
        try:
            img = ImageOps.exif_transpose(Image.open(p)).convert("L")
        except Exception:
            raise UserError("Chỉ nhận 1 file PDF, hoặc một hay nhiều ảnh JPG/PNG.")
        if min(img.size) < 900:
            raise UserError("Ảnh quá nhỏ. Hãy chụp gần, rõ hơn hoặc dùng bản quét 300 dpi.")
        scale = 1.0
        if img.width < 2000:
            scale = 2000 / img.width
        scale = min(scale, (18_000_000 / (img.width * img.height)) ** 0.5)
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
        pages.append(ImageOps.autocontrast(img, cutoff=1))
    out = work / "input.pdf"
    pages[0].save(out, save_all=True, append_images=pages[1:], resolution=300)
    return out


def safe(name):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" ._")[:60] or "Part"


def instrument_groups(score):
    """Gộp 2 khuông của piano/harp thành một phân phổ."""
    groups = {}
    for i, part in enumerate(score.parts):
        key = str(part.id).split("-Staff")[0] if isinstance(part, stream.PartStaff) else f"#{i}"
        groups.setdefault(key, []).append(part)
    return list(groups.values())


def split_and_convert(mxl, outdir, prefix):
    score = converter.parse(mxl)
    made, failed = [], []
    for n, parts in enumerate(instrument_groups(score), 1):
        name = f"{prefix}{n:02d}_{safe(parts[0].partName or 'Part')}"
        single = stream.Score()
        if score.metadata:
            single.insert(0, score.metadata)
        for p in parts:
            single.insert(0, p)
        if len(parts) > 1:
            single.insert(0, layout.StaffGroup(parts, symbol="brace", barTogether=True))
        xml = outdir.parent / f"{name}.musicxml"
        mscz = outdir / f"{name}.mscz"
        try:
            single.write("musicxml", fp=xml)
            run([MSCORE, "-o", str(mscz), str(xml)], 180)
        except Exception as e:
            print("Lỗi bè", name, e, flush=True)
        if mscz.exists():
            made.append(mscz.name)
        else:
            failed.append(name)
            if xml.exists():  # giữ lại MusicXML để mở thủ công
                shutil.copy(xml, outdir / xml.name)
    return made, failed


def process(job_id, paths, work):
    job = JOBS[job_id]
    try:
        job.update(step="Đang đọc nốt nhạc")
        source = prepare_input(paths, work)
        omr = work / "omr"
        out = work / "parts"
        omr.mkdir()
        out.mkdir()
        result = run([AUDIVERIS, "-batch", "-transcribe", "-export",
                      "-output", str(omr), "--", str(source)], 900)
        mxls = sorted(omr.rglob("*.mxl"))
        if not mxls:
            print(result.stdout[-4000:], result.stderr[-2000:], flush=True)
            raise UserError("Không nhận diện được bản nhạc. Ảnh có thể quá mờ, nghiêng, "
                            "thiếu sáng hoặc độ phân giải thấp. Hãy dùng bản quét 300 dpi.")
        job.update(step="Đang tách bè và tạo file MuseScore")
        made, failed = [], []
        for i, mxl in enumerate(mxls, 1):
            m, f = split_and_convert(mxl, out, f"chuong{i}_" if len(mxls) > 1 else "")
            made += m
            failed += f
            shutil.copy(mxl, out / f"tong_pho_{i}.mxl")
        if not made:
            raise UserError("Đã đọc được nhạc nhưng không tạo được file .mscz. Xem log backend.")
        zpath = work / "parts.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(out.iterdir()):
                z.write(f, f.name)
        job.update(status="done", zip=str(zpath), parts=made, failed=failed)
    except UserError as e:
        job.update(status="error", error=str(e))
    except subprocess.TimeoutExpired:
        job.update(status="error", error="Xử lý quá lâu. Hãy thử ít trang hơn (1–3 trang).")
    except Exception as e:
        print("Lỗi:", repr(e), flush=True)
        job.update(status="error", error="Lỗi khi xử lý bản nhạc. Xem log backend để biết chi tiết.")


@app.get("/")
@app.get("/health")
def health():
    return {"ok": True}


@app.post("/jobs")
def create_job(files: list[UploadFile] = File(...)):
    for jid, j in list(JOBS.items()):  # dọn file cũ hơn 1 giờ
        if j["status"] != "working" and time.time() - j["time"] > 3600:
            shutil.rmtree(j["work"], ignore_errors=True)
            del JOBS[jid]
    work = Path(tempfile.mkdtemp(prefix="score_"))
    paths, total = [], 0
    for i, f in enumerate(files[:20]):
        data = f.file.read(MAX_BYTES + 1)
        total += len(data)
        if total > MAX_BYTES:
            shutil.rmtree(work, ignore_errors=True)
            raise HTTPException(413, "File quá lớn (tối đa 25 MB).")
        p = work / f"in{i:02d}{Path(f.filename or '').suffix.lower() or '.jpg'}"
        p.write_bytes(data)
        paths.append(p)
    job_id = uuid.uuid4().hex
    JOBS[job_id] = {"status": "working", "step": "Đang chờ đến lượt",
                    "time": time.time(), "work": str(work)}
    POOL.submit(process, job_id, paths, work)
    return {"id": job_id}


@app.get("/jobs/{job_id}")
def job_status(job_id: str):
    j = JOBS.get(job_id)
    if not j:
        raise HTTPException(404, "Không còn tác vụ này. Backend có thể vừa khởi động lại.")
    return {k: v for k, v in j.items() if k not in ("zip", "work", "time")}


@app.get("/jobs/{job_id}/download")
def download(job_id: str):
    j = JOBS.get(job_id)
    if not j or j["status"] != "done":
        raise HTTPException(404, "File chưa sẵn sàng.")
    return FileResponse(j["zip"], filename="phan_pho.zip", media_type="application/zip")
