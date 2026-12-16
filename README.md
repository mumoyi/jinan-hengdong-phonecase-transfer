# 手机壳搬货

独立桌面项目，HTTP 8788，当前仅支持抖音采集。项目不会迁移朝杨服务的账号、数据库、触发器或任务。

当前版本：1.0.24。支持批量链接、统一调价、自动或确认后上架、同价 SKU 分组填写、逐商品采集进度，以及任务重置（重新采集或重新上架）。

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
.venv\Scripts\python.exe -m pip install -r tests\requirements.txt -r cloud\requirements-cloud.txt httpx
.venv\Scripts\python.exe -m unittest discover -s tests -v
.venv\Scripts\python.exe desktop\desktop_launcher.py
.venv\Scripts\python.exe desktop\build_release.py
```

日常数据目录：`%LOCALAPPDATA%\JinanHengdongPhonecaseTransfer`。停止命令：`手机壳搬货.exe --stop`，只操作同一数据目录下的新服务实例。

开发用 `--data-dir`、`--port` 允许隔离测试。交付包始终使用 8788 和新数据目录。首次运行需 WebView2 Runtime。

客户交付只发送 `release/手机壳搬货-windows-x64.zip`。软件内置生产云端地址，登录、采集、下载与本地影刀联动均保留。包内仅有 exe、`_internal`、`使用说明.txt` 和 `停止搬货.cmd`；维护文档和源码不随包交付。

构建在 `.packaging-build` 临时目录完成，检查 ZIP 后覆盖固定 ZIP、解压目录、校验文件及 `build-info.json`。失败保留上次交付，占用时提示后退出；构建不停止运行服务、不更改运行数据。不要再向新的 `release-*` 目录发布。版本号在 `desktop/service_version.py` 中随发布更新，交付文件名保持不变。

1.0.11 新增：账号品牌设置及常用品牌、本机图片与监听目录、受管图片清理及原资料恢复、Excel 多表链接导入。详见 `docs/品牌目录清理与Excel.md`。

1.0.12 新增：生产厂家与常用厂家、同颜色最高价、可选机型数字倒序。新任务冻结设置，旧商品保持原定价。详见 `docs/生产厂家最高价与排序.md`。

1.0.13 新增：按款式设置最终售价、批量款式/链接设价、已有价格覆盖预览与定位、恢复自动价格。缺价仍只提醒，保存价格不触发上架。详见 `docs/按款式设置价格.md`。

1.0.14 新增：本次完成后关机，全部任务结束后倒计时60秒，可取消；退出、切换账号或重启后默认关闭。详见 `docs/本次完成后关机.md`。

1.0.21 新增：批次持续触发、120 秒未领取释放、10 分钟心跳超时释放、整批第一轮结束后补试一轮及手动重试触发。详见 `docs/1.0.21批次持续触发与补试.md`。

1.0.22 新增：下载云端主图视频，统一保存 MP4，支持视频随资料清理、迁移及恢复。详见 `docs/1.0.22本地主图视频.md`。

1.0.23 新增：采集完成后调用云端标题处理接口，按平台计数限制为 60 字符，保留原标题并复用本轮处理结果。详见 `docs/1.0.23标题处理.md`。

1.0.24 新增：已上架成功商品支持单选、多选、全选后重新上架，保留原批次结果。详见 `docs/成功商品重新上架.md`。
