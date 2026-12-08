import os, hashlib, uuid
from pathlib import Path
from fastapi import UploadFile, HTTPException

ROOT = Path(os.getenv("DISTRIBUTION_STORAGE", "./private_distributions")).resolve()
QUARANTINE = ROOT / "quarantine"
CLEAN = ROOT / "clean"
REJECTED = ROOT / "rejected"
MAX_SIZE = int(os.getenv("DISTRIBUTION_MAX_SIZE", str(2 * 1024**3)))
CHUNK_SIZE = int(os.getenv("DISTRIBUTION_CHUNK_SIZE", str(8 * 1024**2)))

def ensure_dirs():
    for p in (QUARANTINE, CLEAN, REJECTED):
        p.mkdir(parents=True, exist_ok=True)

async def save_upload(upload: UploadFile):
    ensure_dirs()
    stored = uuid.uuid4().hex
    path = QUARANTINE / stored
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("xb") as out:
            while True:
                chunk = await upload.read(CHUNK_SIZE)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_SIZE:
                    raise HTTPException(413, "Размер файла превышает 2 ГиБ.")
                digest.update(chunk)
                out.write(chunk)
        if size == 0:
            raise HTTPException(400, "Загружен пустой файл.")
        return stored, path, size, digest.hexdigest()
    except Exception:
        path.unlink(missing_ok=True)
        raise
    finally:
        await upload.close()

def promote_clean(stored: str) -> Path:
    ensure_dirs()
    src = QUARANTINE / stored
    dst = CLEAN / stored
    os.replace(src, dst)
    return dst

def reject_file(stored: str) -> Path:
    ensure_dirs()
    src = QUARANTINE / stored
    dst = REJECTED / stored
    if src.exists():
        os.replace(src, dst)
    return dst

def private_file_path(stored: str, status: str) -> Path:
    if status != "clean":
        raise PermissionError("File is not approved")
    path = (CLEAN / stored).resolve()
    if path.parent != CLEAN.resolve() or not path.is_file():
        raise FileNotFoundError
    return path
