# 1.91 eMMC · 在线固件与受控安装（O1 / O2）

[入口](pgs-overlay/usr/bin/pgs-ota)仅接受一行 JSON（含换行 ≤512 字节）。由 Setting「更多设置 → 系统更新」调用，键盘可独立联网。查询、下载和验签不会重启。只有支持安装的版本才显示二次确认；真正写系统必须重启到独立 Recovery。 原来的电脑刷机仍走 USB Loader。

## 接口与信任

- `printf '%s\n' '{"op":"status"}' | pgs-ota request`：当前启动内的任务状态，不访问网络，不返回凭据和路径。
- `printf '%s\n' '{"op":"check"}' | pgs-ota request`：查专用 GitHub 发布附件，失败不使用缓存冒充最新。缺版本戳返回空 current，不推断应用或工具版本。
- 用户选择下载后传 `{"op":"download","token":"<available 的 token>"}`，不接受地址、命令、密钥或任意路径。检查锁内的选择后立即返回 checking；任务进程独占目录锁，退出页面不中断。两秒轮询 status。重启后重新检查、确认下载，可复用一致数据。
- 下载遇到短暂 DNS、断线、超时或传输不完整时，原任务依次等待 2、5、10、20、30、45 秒重试；等待期间为 `checking`，附 `retry_after`（秒）和原因码。每次重查签名目录并匹配原 token，撤回、换包、证书或校验错误立即停止。不会自动重提安装、重启或离线介质写入。
- `ok:true,result` 表示请求已处理，**不是已完成更新**。phase：idle / checking / available / current / withdrawn / downloading / verifying / verified / error。available 提供 version、notes、total、token；进度提供 part、done、total、speed（字节、字节/秒）。verified 表示完整缓存已校验，不是安装回执。error.code 包括 NO_CHANNEL（404）、NO_KEY、CLOCK、CHANGED、REPLAY、EXPIRED、BAD_SIGNATURE、CORRUPT、BAD_RANGE、NO_SPACE、INTERRUPTED 等。协议、存储或并发拒绝可返回 `ok:false,error` 和非零退出码。中断先查状态，不自动重放。
- [清单](pgs-overlay/usr/libexec/pgs/ota/manifest.py)仅接收固定稳定渠道、六分区 1376 MiB 布局、签发至到期最多 31 天的独立 Ed25519 签名。受信公钥须在制备受信固件时放到 /etc/escreen-ota.pub（标准 PEM，root 所有，0644）；无公钥则不接收候选。不能用应用发布公钥、开发者身份或下载文件携带的公钥替代。设备没有私钥。构建需保留 curl、系统 CA、OpenSSL 命令、Python gzip/JSON 和机内备份的 storage 与 schedule 模块。
- [任务](pgs-overlay/usr/libexec/pgs/ota/updater.py)在任何请求前核对机型、实际挂载和 GPT 分区名称、顺序、起止与大小；四分区、其他型号和未挂载用户区不执行。校时依据与自动备份相同，手动查询在时间合理时可先联网，正式下载须本次启动已校时。
- [传输](pgs-overlay/usr/libexec/pgs/ota/transfer.py)显式读取已有 HTTP/Mixed、SOCKS5 代理。仅 HTTPS，按跳验证允许的 GitHub 主机，限时限长，不记录临时签名 URL。下载前、下载中检查可用空间并额外预留 128 MiB，这不是安装空间承诺。断点要求相同摘要、强 ETag、精确 Content-Range 和长度；200 从零重写，异常 206 不追加。压缩包校验通过后限量流式解压做二次校验，不落展开文件。
- 私有缓存 /userdata/pgs/ota-v1 只保存一套候选及已见序号。完成前再次查询并验签，撤回、过期、换包均不签发 verified.json。此文件不是刷机授权；O2 必须重新核对签名、授权发布状态、镜像字节、备份、设备和供电。尚无自动安装。

## 连续升级与上版副本

- [空间检查](pgs-overlay/usr/libexec/pgs/ota/upkeep.py)：available 和 verified 返回 free_mib、required_mib、missing_mib。安装至少需要 1664 MiB：回退分区 1408 MiB、迁移工作区至少 128 MiB、另留 128 MiB。工作区按需要迁移的文件大小、目录及块开销另加 24 MiB 估算，超过下限就扩大。联网下载再计入尚未分配的压缩文件空间，离线导入按整包与旧缓存并存计算。空间不足不启动下载或安装；创建保护备份后、写入启动请求前再次核对。数字是预检，不是成功承诺。
- 由用户决定是否保留回退镜像。仅上次升级为 healthy、设备与版本一致、无恢复请求、两个启动标记及成功回执一致、保护备份可逐项回读时才允许清理。status 可附 previous_version、reclaim_mib 和 cleanup_token；独立预览请求 `{"op":"storage"}` 返回 source、reclaim_mib、archivable、hashes 和 token。机器端可在清理前单独导出，导出本身不会删除数据。
- 二次确认后才发送 `{"op":"release","token":"<清理令牌>"}`。此令牌与安装确认无关。更新锁和历史锁内重新核对上述条件、事务及文件清单，变化返回 CHANGED；无上版返回 NO_PREVIOUS。先将指定事务的回退目录原子改名，再清理该目录与固定的下载缓存。保留防重放记录、当前系统、应用、个人资料及所有配置历史。成功返回 cleaned=true 与实际 free_mib；中断不重放，重新预览剩余内容后另行确认，此时不能再导出不完整的副本。
- 最终通道复核在创建保护备份前完成。来源、目标、授权、迁移快照与备份项内容及版本均一致，且原记录完整、受保护、未用于上次交接或回退目录时，才可复用。交接前再次检查授权时间；失败不写启动请求。不会追溯删除历史重复记录。

## 回归

`python3 -IB board/rockchip/rk3506/test-pgs-ota.py`。另跑 `python3 -IB board/rockchip/rk3506/test-pgs-upkeep.py` 核对低空间、断电中断、确认失效与重复备份。临时目录建议至少 2 GiB 可用空间；测试只绑定环回地址，临时证书仅交给测试 curl 进程，不改系统信任。包含模拟布局、断点/回退、断开页面、过期、撤销、低空间和不可信响应。实机使用独立空白目录指定 TMPDIR，不要使用系统分区作 OTA 包输入。

## O2 手动安装与恢复

适用范围为 1.91 eMMC 的 **1376 MiB** 可写根布局。不是自动迁移四分区的工具。默认无已配对的固件公钥和 Recovery 记录时，不提供安装。PGS 应用签名和系统升级签名无互信。

1. 受信固件携带 /etc/escreen-firmware.json 和 /etc/escreen-ota.pub。预先核验的 /etc/escreen-recovery.json 记录设备上配套的独立 Recovery：`{"channel":"stable","bytes":...,"sha256":"..."}`，摘要仅覆盖确切的 FIT 字节，不含分区填充。密钥必须与这一版 Recovery 内嵌的固件公钥相符。工程验证使用独立的 engineering 记录和临时 HTTPS 入口，不加入稳定渠道。目标镜像也应带上同一受信链和 S99pgs-trial。
2. 只有 verified 携带布尔值 installable=true 才可显示安装入口。确认默认取消。用户核对版本后发送 `{"op":"install","token":"<已验证 token>","confirm":"<目标版本>"}`。响应 rebooting 只表示请求重启；写入阶段断连不能重发，须核对设备状态。无授权的 URL、路径、安装脚本和密钥一律不接受。旧设备没有版本戳时，不允许猜测版本后安装。
3. [交接程序](pgs-overlay/usr/libexec/pgs/ota/handoff.py) 核实用户区、外接连接、时间、恢复镜像摘要、现有完成标记、当前版本、升级方向、已签名材料、备份与空间。要求无待恢复任务，按可用清单创建一份锁定的手动备份（包含可用的 Wi-Fi 和软件源），逐项回读；固件只能在同一把键盘使用这些资料。复核在线授权与当前应用/配置快照后才登记并发出恢复请求。
4. [事务记录](pgs-overlay/usr/libexec/pgs/ota/transaction.py) 在 misc 的 3、4 MiB 各占 4 KiB，记录修订号、设备绑定、确认时间、目标摘要、迁移摘要和备份标识。摘要检测损坏，不能替代签名。恢复时选择最新完整副本，矛盾或两份均损坏则停止。不要覆盖 SPL 自有的 2 KiB 元数据。16 KiB 处 BCB 只改变命令域；两份引导完成记录在 1、2 MiB。
5. 独立恢复环境离线验签，核实两份镜像、备份和旧系统资料，再备份 32 MiB 的 boot、1376 MiB 的 rootfs 至本机私有用户区并独立回读。**配置备份与原始分区救援副本均可能包含个人信息，不加密，不得上传或公开**。预留空间以实机为准，不能把当前已用量当作原始分区大小。若备份失败，不写新系统。先落盘 writing、逐个作废完成记录再写，两个分区均要校验展开长度和摘要、同步、清缓存并回读；写入阶段断电后从头校验并重新写，不从猜测的进度继续。遇到可处理的写入/迁移错误，使用此次受保护分区副本回写；无法验证则保留恢复请求，走 USB 救援。
6. [迁移清单](pgs-overlay/usr/libexec/pgs/ota/preserve.py) 仅用于相同设备与兼容数据格式：Wi-Fi、已有来源与开发者授权、USB 标识、SSH 主机身份、非桌面应用/正式版/回滚槽、运行库。恢复前后逐项比对，桌面和官方公钥由候选提供，禁止替换官方公钥。仅迁移**原设备已有内容**，不从网络导入这些资料。配置、主题、存档等已有用户区内容原地保留。本阶段要求迁移前后应用集合与运行库兼容；不兼容应拒绝或回退，而非静默丢弃用户应用。未列入的手改系统文件不会自动恢复。
7. 回写两份完成标记，再记 trial，最后清空 BCB 请求。S99pgs-trial 核对正常服务、前台就绪、显示、系统可写状态以及版本，健康结果落在私有用户区 ota-v1/result.json。达到该钩子但两次未通过检查才请求回滚；这不覆盖内核早期、未进 S99、无法挂载等故障。不能视为完整 A/B 或无人值守更新。
8. 不自动删除上版系统或受保护的配置备份。升级健康确认后按上文的连续升级流程核对空间。网络断开时不应单独判定新系统异常。公开发布前还需逐个断电点、真实回滚、空间耗尽、USB 共享网络和多代应用覆盖测试。

### 交接中断

- 交接已记录为 armed 但还未写入启动请求就断电：不自动重放。须再次确认；只有同设备、当前仍是原版本、双启动标记有效、请求为空且本事务没有开始制作分区备份，才能重新核验并交接。
- 试启动先持久化成功回执，再提交 healthy。单独存在的回执不授权清理。两次试启动失败已记录 rollback 后若在请求重启前掉电，仅为同设备、同目标及双标记匹配的事务继续恢复请求，不覆盖其他启动命令。
- 配套新版 Recovery 在写入日志开始前遭遇备份失败时，只移除本次新建且不完整的暂存副本。第一份 writing 日志一旦可能落盘就必须保留双分区备份。诊断文件不可写不应阻塞取消或回退。若已记录 cancelled 但没有清空请求，先复核两个原启动标记，再退出恢复环境。系统 OTA 不升级 Recovery 分区，旧设备的恢复程序需按其真实版本判断。

测试使用普通文件：`python3 -IB board/rockchip/rk3506/test-pgs-handoff.py`，并设置 ESCREEN_RECOVERY 指向 SDK 发行仓库的 scripts/firmware/recovery 后运行同目录 test-pgs-installer.py。测试不会操作实际块设备。

### 系统升级后的应用集合

普通系统更新保留升级前实际安装的应用、开发版、正式版备份、回滚槽和原运行库。预装清单只决定新设备的初始集合；已经卸载的预装应用不能因升级重新出现。桌面和新增运行库来自签名目标系统。恢复只在 Recovery 已完成整分区写入与摘要回读后进行；只处理新系统中不在备份内、没有来源记录、服务链接精确匹配的普通出厂应用，不删除旧系统目录或用户分区的应用数据。遇到无法识别的槽、异常服务入口或恢复后文件与预期集合不符，拒绝提交，交由原事务回退。

在隔离目录执行 `python3 -IB board/rockchip/rk3506/test-pgs-handoff.py`，覆盖无可选应用、保留新旧运行库、异常服务链接和恢复回读不一致。
