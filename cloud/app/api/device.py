from fastapi import APIRouter

from app.config import ADB_HOST, IN_DOCKER
from app.phone import scrcpy
from app.phone.adb import adb_available, probe_device
from app.schemas import DeviceOut

router = APIRouter(prefix="/api/device", tags=["device"])


@router.get("", response_model=DeviceOut)
def get_device() -> DeviceOut:
    info = probe_device()
    return DeviceOut(
        online=info.online,
        serial=info.serial,
        model=info.model,
        scrcpy_running=scrcpy.is_running(),
        scrcpy_available=scrcpy.scrcpy_path() is not None,
        adb_available=adb_available(),
        douyin_installed=info.douyin_installed,
        message=info.message,
        in_docker=IN_DOCKER,
        adb_host=ADB_HOST,
    )


@router.post("/scrcpy")
def start_scrcpy() -> dict:
    info = probe_device()
    ok, msg = scrcpy.start(info.serial if info.online else None)
    return {"ok": ok, "message": msg, "running": scrcpy.is_running()}
