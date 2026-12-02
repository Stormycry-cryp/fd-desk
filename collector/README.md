# FD 数据更新

采集使用仓库内的 [fddata 技能](../skills/fddata/SKILL.md)，筛选配置为 `collector/scope.json`，时区为 `Asia/Shanghai`。客户选择在约、体验；场景包含灵感成款快速和 Agent、自由改款及全部视频子场景。导出字段没有客户状态，页面筛选证据随每次采集保存，企业档案的在约状态保持真实已知值。

初始数据覆盖 `2026-09-10 00:00:00` 至 `2026-11-09 23:59:59`，共有 302,537 条生成记录。项目通过 `data/inbox/` 中的符号链接引用已经核验的合并文件及其 `.csv.validation.json`，原始资料保存在原有导出目录。用于原有指标自检的两份 Excel 继续保留。

每日按以下顺序更新：

1. 每天北京时间 01:00 查询昨天。登录后自动检查，每隔 15 分钟再次检查缺失日期和账户快照，失败后继续使用原有提交记录及文件。自动采集从当天 01:00 开始；历史日期只补齐覆盖缺口，按时间从近到远处理。
2. 固定程序使用 fddata 的筛选配置和校验工具，按完整自然日串行查询和导出。单日超过导出容量时拆分批次，再核对独立查询的整天总数。
3. 每次采集的原始文件、运行记录、页面筛选证据、清单和校验报告放在 `data/collector/<数据日期>/<执行日期>/`。按技能程序核验实际文件及独立页面总数，合并输出 `FD_在约体验_YYYYMMDD-YYYYMMDD.csv.gz`。相同日期的起止值用于单日文件。
4. 将已核验的合并文件和对应的 `.csv.validation.json` 引用到 `data/inbox/`，然后执行下面的覆盖导入命令。一次文件对应一次事务，文件校验值、行数、每天数量、场景和日期范围通过后才提交。覆盖只作用于校验报告声明的完整日期和场景，保留企业手工资料、备注和设置。
5. 检查 `GET /api/meta` 的覆盖和刷新时间、导入记录、实际行数及周指标。重复导入应当没有新增记录。失败时保留该次证据并停止受影响日期的导入。

```bash
~/.local/bin/uv run --directory server fd-desk import ../data/inbox/FD_在约体验_YYYYMMDD-YYYYMMDD.csv.gz --replace-range --scope ../collector/scope.json
```

普通追加和更新导入可以通过 `POST /api/imports`、`POST /api/imports/scan` 或 `fd-desk scan` 完成，支持 `.xlsx` 和 UTF-8 BOM `.csv.gz`。完整日期覆盖使用上述命令和 fddata 校验报告。

每个日期的来源引用、运行状态和校验值保存在 `data/collector/state.json`，已成功核验的文件在中断后复用。初始数据、唯一原始资料、运行数据库与手工资料独立保留。

```bash
~/.local/bin/uv run --directory server python ../collector/daily.py --plan
~/.local/bin/uv run --directory server python ../collector/daily.py
~/.local/bin/uv run --directory server python ../collector/install.py
```

固定程序通过 AppleScript 操作专用 Chrome 标签页。Chrome 需要保持登录并允许 Apple Events JavaScript。完成文件和独立总数验证后，使用 `data/runtime.json` 中的文字模型及推理强度复核日期、范围和条数等摘要，复核结果随采集证据保存。导出兼容原有 15 列和新增用户区域的 16 列；合并时完整保存字段，旧文件缺少的用户区域留空。

安装程序更新并加载 `~/Library/LaunchAgents/cn.zhiyitech.fd-desk.daily.plist`，包含每日触发、加载后检查和 15 分钟周期检查。进程锁阻止并行操作页面，已完成的日期及当天账户快照自动跳过，已完成的复核按证据复用。电脑中断期间的缺失日期由恢复后的调度补齐。

恢复时从已有的下载提交记录和已核验文件继续。页面明确报告导出失败时，下次运行会继续采集。下载结果无法确认时，保留提交记录。

已登记的标签页被用于其他 FD 功能时，采集程序另外打开专用页面，保留正在使用的页面。页面进入登录流程时停止受影响的采集，保留已有文件供登录后继续处理。

调度日志单份约 1 MB，超出后保留最近部分。页面确认无记录时，程序保留查询时间并生成零条记录的完整日期报告。

生成记录处理后，固定程序继续采集生成分析页面下方的客户点数记录，并按独立总数核对所有页面。单个日期的采集失败会记录错误和恢复目录。遇到尚未确认归属的下载时，先处理该下载，再提交其他日期的导出，账户采集独立执行。完整快照和复核回执保存在 `data/collector/accounts/<采集日期>/program-<编号>/`。生成记录的导入结果在账户采集失败时仍有效。

手动执行账户采集：

```bash
~/.local/bin/uv run --frozen --directory server python ../collector/accounts.py --force
```

也可以调用 `POST /api/accounts/collect`，通过 `GET /api/pipeline` 的 `accounts` 字段查看运行状态、总行数、匹配数和失败原因。`GET /api/accounts/unmatched` 返回最近一次成功采集的未匹配账号。数据不完整时整次快照拒绝入库，最近成功时间保持原值。

账户快照完整保留，查询时从最近 30 个自然日中取每天最后一次余额。客户名单返回最近 8 个点，企业详情返回最近 30 个点。手工修改负责人的企业保留手工值；采集仍保存后台原始销售和售后，供核对来源。点数分析共享整个 FD+ 账户，按照快照时间解释余额与消耗。
