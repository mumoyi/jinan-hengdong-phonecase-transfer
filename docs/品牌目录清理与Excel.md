# 1.0.11：品牌、目录、图片清理和 Excel

上架设置增加 `listingBrand`，随调价、库存及确认模式保存到当前账号。常用品牌同样按账号隔离。空值沿用采集品牌；非空值在属性映射后覆盖 `categoryAttributes["品牌"]`。提交和重新采集冻结当前设置，重新上架不重新计算价格或品牌。

本机目录设置保存在原数据库内，账号切换不改变目录。用户选定图片根目录下使用 `link-cache/` 和 `batches/` 两个区域，监听目录直接生成 `.signal`。数据库、凭据、日志保持原位置。现有 8788 和影刀接口不变。

目录迁移任务先持久化文件清单，再复制、哈希校验，事务切换配置与商品/批次路径、资料版本；最后删除核对一致的旧文件。已完成运行的回报与重置历史不改写。迁移中断后启动继续；切换前失败保留旧目录，可重新保存目录再试。切换后旧文件删除失败显示待清理，之后“清理图片”重试当前账号的旧副本。未登记的用户文件、目录链接、已变化文件均保留。有活动运行或待核实商品时禁止换目录。

图片清理仅限当前账号，保留采集中、待确认、排队、运行及待核实商品图片。下载副本在上架图片齐备后可清理。旧记录缺少原图片来源时保留。清理失败显示跳过数量，任务记录保留错误原因。恢复使用原图片接口，不创建新采集任务；恢复失败保留记录并提供重新采集。恢复成功冻结新的图片路径/哈希，沿用原售价、库存、品牌，串行入队一次。

Excel 支持 xlsx/xls，20 MB、20万个有内容单元格限制。默认读取可见表，也可选择隐藏表；隐藏行列参与读取。按工作表、行、列顺序读取文本、超链接、字面量 HYPERLINK 和已有公式缓存，不计算公式。复用链接解析规则，保留查询参数。预览含工作表/单元格位置，加入链接只合并输入框，不创建搬货任务。预览结果按账号隔离，30分钟过期，最多保留8次预览。

## 接口

所有路径以 `/api/v1/transfer` 开头，沿用本机来源检查及账号规则。

| 方法/路径 | 内容 |
| --- | --- |
| POST `/settings` | 现有设置增加 `listingBrand` |
| GET/POST `/brands` | 读取常用品牌；`name` 添加，`remove:true` 删除 |
| GET `/directories` | 本机路径、维护任务状态 |
| POST `/directories` | `mediaDirectory`、`signalDirectory`、`requestId` |
| POST `/directories/open` | `field:mediaDirectory` 或 `signalDirectory` |
| GET `/media/preview` | 可释放字节、文件/商品数、跳过说明 |
| POST `/media/cleanup` | `requestId`，后台清理 |
| POST `/excel` | `filename`、base64 `data`、可选工作表名数组 `sheets`；`inspect:true` 只返回表名供选择 |
| GET `/excel/{jobId}` | 读取状态、表名、链接、位置、不支持平台、重复数 |

目录/清理操作使用账号和 requestId 幂等记录。维护工作在独立线程执行，不持有心跳调度锁进行复制、下载或扫描；迁移/清理期间阻止新发布和修改任务。迁移对全部账号受管文件执行，清理仅对当前账号执行。无需新增云端接口。

## 开发验收

```powershell
.venv\Scripts\python.exe -m pip install -r tests\requirements.txt
.venv\Scripts\python.exe -m unittest discover -s tests -v
.venv\Scripts\python.exe desktop\build_release.py
```

打包仅含 exe、依赖（含 xlrd 许可证）、客户说明和停止脚本。固定覆盖 `release/手机壳搬货-windows-x64.zip`，使用原用户数据目录自动增量升级。升级前退出软件，不删除客户数据库或图片。
