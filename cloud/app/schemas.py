from datetime import datetime

from pydantic import BaseModel, Field


class TaskCreate(BaseModel):
    url: str = Field(min_length=8, max_length=1024)
    account_id: int | None = None


class SkuOut(BaseModel):
    id: int
    name: str
    image_url: str
    sort_order: int


class PageImageOut(BaseModel):
    id: int
    kind: str
    image_url: str
    sort_order: int


class ParamOut(BaseModel):
    name: str
    value: str


class PriceRowOut(BaseModel):
    specs: list[str]
    price: str
    stock: str = ""


class PriceTableOut(BaseModel):
    dims: list[str]
    rows: list[PriceRowOut]


class TaskOut(BaseModel):
    id: int
    source_url: str
    status: str
    error_message: str | None
    title: str | None = None
    params: list[ParamOut] = []
    prices: PriceTableOut | None = None
    sku_count: int
    log_text: str | None
    debug_image_url: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    skus: list[SkuOut] = []
    page_images: list[PageImageOut] = []
    queue_position: int | None = None
    owner: str | None = None
    account_id: int | None = None
    account_name: str | None = None
    worker_name: str | None = None
    borrowed: bool = False
    attempts: int = 0
    max_attempts: int = 3


class TaskPage(BaseModel):
    items: list[TaskOut]
    total: int
    page: int
    size: int


class DeviceOut(BaseModel):
    online: bool
    serial: str | None = None
    model: str | None = None
    scrcpy_running: bool = False
    scrcpy_available: bool = False
    adb_available: bool = False
    douyin_installed: bool | None = None
    message: str = ""
    in_docker: bool = False
    adb_host: str = "127.0.0.1"
