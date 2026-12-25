import shutil
import tempfile
import zipfile
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from opentele.api import UseCurrentSession
from opentele.td import TDesktop
from starlette.background import BackgroundTask

app = FastAPI(title="tdata to session converter")

MAX_ZIP_BYTES = 100 * 1024 * 1024  # 100 MB


@app.get("/health")
async def health():
    return {"status": "ok"}


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            target = (dest_dir / member.filename).resolve()
            if not str(target).startswith(str(dest_resolved)):
                raise ValueError("Geçersiz zip yolu (Zip Slip engellendi).")
        zf.extractall(dest_dir)


def find_candidate_tdata_dirs(base: Path) -> list[Path]:
    candidates: list[Path] = []
    if (base / "key_datas").is_file():
        candidates.append(base)
    for p in base.rglob("key_datas"):
        if p.is_file() and p.parent not in candidates:
            candidates.append(p.parent)
    candidates.sort(key=lambda p: (len(p.parts), str(p)), reverse=True)
    return candidates


def has_account_dirs(tdata_dir: Path) -> bool:
    for entry in tdata_dir.iterdir():
        if entry.is_dir() and len(entry.name) == 16:
            return True
    return False


@app.post("/convert")
async def convert_tdata(file: UploadFile = File(...)):
    tmp_root = Path(tempfile.mkdtemp(prefix="rw_tdata_"))
    zip_path = tmp_root / "upload.zip"

    total_bytes = 0
    try:
        with zip_path.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_ZIP_BYTES:
                    raise HTTPException(status_code=413, detail="Zip dosyası çok büyük.")
                out.write(chunk)

        if not zipfile.is_zipfile(zip_path):
            raise HTTPException(status_code=400, detail="Geçerli bir .zip dosyası yükleyin.")

        extract_dir = tmp_root / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        safe_extract_zip(zip_path, extract_dir)

        candidates = find_candidate_tdata_dirs(extract_dir)
        if not candidates:
            raise ValueError("Zip içinde key_datas bulunamadı.")

        tdesk = None
        errors: list[str] = []

        for idx, cand in enumerate(candidates):
            staged_tdata = tmp_root / f"tdata_{idx}"
            shutil.copytree(cand, staged_tdata)
            try:
                candidate_tdesk = TDesktop(str(staged_tdata))
                loaded = candidate_tdesk.isLoaded()
                accounts = getattr(candidate_tdesk, "accounts", None)
                if loaded or accounts or has_account_dirs(staged_tdata):
                    tdesk = candidate_tdesk
                    break
                errors.append(f"{cand.name}: hesap yüklenmedi (isLoaded=False)")
            except Exception as exc:
                errors.append(f"{cand.name}: {exc}")

        if tdesk is None:
            raise ValueError("Hiçbir tdata klasöründen hesap yüklenemedi. " + " | ".join(errors))

        out_base = tmp_root / "hesap"
        try:
            client = await tdesk.ToTelethon(session=str(out_base), flag=UseCurrentSession)
        except Exception as exc:
            raise ValueError(f"ToTelethon dönüşümü başarısız: {exc}")

        authorized = False
        me = None
        try:
            await client.connect()
            authorized = await client.is_user_authorized()
            me = await client.get_me()
        finally:
            await client.disconnect()

        session_file = Path(f"{out_base}.session")
        if not session_file.exists():
            raise ValueError(".session dosyası üretilemedi.")

        status_header = "valid" if (authorized and me is not None) else "unauthorized"
        cleanup = BackgroundTask(shutil.rmtree, tmp_root, ignore_errors=True)
        return FileResponse(
            path=str(session_file),
            filename="hesap.session",
            media_type="application/octet-stream",
            headers={
                "X-Session-Status": status_header,
                "X-Authorized": str(authorized).lower(),
            },
            background=cleanup,
        )
    except HTTPException:
        shutil.rmtree(tmp_root, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp_root, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(e))
