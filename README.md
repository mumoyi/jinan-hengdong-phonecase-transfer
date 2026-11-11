# 晋安恒东手机壳搬货

独立桌面项目，HTTP 8788，当前仅支持抖音采集。项目不会迁移朝杨服务的账号、数据库、触发器或任务。

当前版本：1.0.8。支持批量链接、统一调价、自动或确认后上架、同价 SKU 分组填写、逐商品采集进度，以及任务重置（重新采集或重新上架）。

- `desktop/`：本地服务、WebView2 窗口、批量搬货界面。
- `cloud/`：以原 dy-sku 为基线的云端源码副本。
- `tests/`：临时数据库测试，不访问真实店铺。
- `docs/`：客户操作、影刀接入和云端部署说明。
- `release/`：Windows x64 程序、交付 ZIP、云端补丁。
- `evidence/`：基线、测试输出、差异、回滚验证。

生产云端源码以 [dy-sku 仓库](https://git.weeksir.xin/yanhan/dy-sku) 为准；桌面登录和采集幂等兼容修复已提交为 `bbf5397`。本仓库的 `cloud/`、`cloud_patch/` 和 `deployment/` 保留早期联调基线及部署记录，不应直接覆盖新版云端。构建目录、运行数据、账号凭据和本地验证备份不纳入 Git。

开发和构建（PowerShell，在项目根目录）：

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r desktop\requirements-build.txt -r cloud\requirements-cloud.txt httpx
.venv\Scripts\python.exe -m unittest discover -s tests -v
.venv\Scripts\python.exe desktop\desktop_launcher.py
.venv\Scripts\python.exe desktop\build_release.py
```

日常数据目录：`%LOCALAPPDATA%\JinanHengdongPhonecaseTransfer`。停止命令：`晋安恒东手机壳搬货.exe --stop`，只操作同一数据目录下的新服务实例。

开发用 `--data-dir`、`--port` 允许隔离测试。交付包始终使用 8788 和新数据目录。首次运行需 WebView2 Runtime。
