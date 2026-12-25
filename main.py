import asyncio
import shutil
import tempfile
import zipfile
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from opentele.api import UseCurrentSession
from opentele.td import TDesktop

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


def find_tdata_dir(base: Path) -> Path:
    if (base / "key_datas").is_file():
        return base

    candidates = [p.parent for p in base.rglob("key_datas") if p.is_file()]
    if not candidates:
        raise ValueError(
            "key_datas bulunamadı. Zip içinde bozuk/farklı dosya adları "
            "(ör. settingss veya ...s) olabilir."
        )

    candidates.sort(key=lambda p: len(p.parts), reverse=True)
    return candidates[0]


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

        src_tdata = find_tdata_dir(extract_dir)
        staged_tdata = tmp_root / "tdata"
        shutil.copytree(src_tdata, staged_tdata)

        tdesk = TDesktop(str(staged_tdata))
        if not tdesk.isLoaded():
            raise ValueError(
                "TDesktop oturumu yüklenemedi (isLoaded() == False). "
                "Klasör eksik, bozuk veya 2FA/format uyumsuz olabilir."
            )

        out_base = tmp_root / "hesap"
        client = await tdesk.ToTelethon(session=str(out_base), flag=UseCurrentSession)
        try:
            await client.connect()
            me = await client.get_me()
            if me is None:
                raise ValueError("Oturum doğrulaması başarısız (get_me() None döndü).")
        finally:
            await client.disconnect()

        session_file = Path(f"{out_base}.session")
        if not session_file.exists():
            raise ValueError(".session dosyası üretilemedi.")

        # İstek tamamlandıktan sonra geçici klasörü temizle
        cleanup = BackgroundTask(shutil.rmtree, tmp_root, ignore_errors=True)
        return FileResponse(
            path=str(session_file),
            filename="hesap.session",
            media_type="application/octet-stream",
            background=cleanup,
        )
    except HTTPException:
        shutil.rmtree(tmp_root, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp_root, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(e))
