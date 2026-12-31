# EScreen 1.91 · 机内备份接口 v1

由 [板级 overlay](pgs-overlay/usr/libexec/pgs/history/) 提供，要求用户分区由 [S06](pgs-overlay/etc/init.d/S06escreen-data) 验证为真实可写挂载。不是 OTA、签名密钥备份、整盘还原或应用程序安装器。旧版 BoardDuet 单次迁移文件不属于历史目录，不能覆盖或轮换。

## 通信边界

本机管理工具或受信设备界面以固定命令 `/usr/bin/pgs-backup request` 启动，stdin 仅一行 JSON（含换行最多 4096 字节），stdout 单个 `{"ok":true,"result":...}`，失败为 `{"ok":false,"error":"..."}` 且退出非零。调用方必须核实退出状态和结构。无通用路径、Shell、远程导出、立即重启或强制写入选项。首版只在原设备生效。CLI 不接收测试根路径。

| op | 额外字段 | 语义 |
| --- | --- | --- |
| list | before，首页传空字符串 | format=1、可选 groups、不可用 invalid、可用字节 free、任务 restore、计划 schedule、每页最多 20 行 rows；more 时传最后一条 id |
| create | name（0–48 个可打印字符）、groups（选自 list） | 手动创建；回读后才返回摘要。手动及恢复前副本不参与自动轮换 |
| verify | id | 校验清单和所有内容，按顺序返回 items（key、原始字节 size），不传配置正文 |
| protect | id、value 布尔值 | 开关始终保留 |
| delete | id、confirm 等于 id | 用户确认删除；锁定或恢复中的副本不能删除 |
| preview | id、index（verify 返回数组的零基序号） | 返回 key、same、replace、涉及信任时的公开指纹和授权、绑定当前状态的 token |
| queue | id、index、token、confirm 等于预览 key | 只登记下次开机恢复，状态 queued 不是成功写入；一次恢复一项 |
| cancel | id | 仅取消 queued；不回退已写入状态 |
| configure | enabled、days（周一 0 至周日 6，不重复）、minute（0–1439）、keep（1–30）、token（list.schedule.token） | 保存设备计划。过时的编辑会被拒绝，调整份数不会立即清理 |

[登记表](pgs-overlay/usr/libexec/pgs/history/catalog.py)只识别系统偏好、时区、代理、Wi-Fi、软件源、固定应用偏好文件和 NES 三类存档目录中的 .srm。应用版本不符或原应用不在时不恢复。程序、主题素材、ROM、账号登录文件和电脑签名私钥不在范围内。每项至多 2 MiB，单次至多 128 项、原始合计 16 MiB。敏感项目不主动上传，压缩不是加密。

## 一致性与恢复

- [存储层](pgs-overlay/usr/libexec/pgs/history/storage.py)独占备份目录，按登记项分开压缩，校验长度、内容摘要、同设备认证清单与权限，临时目录同步并回读后才发布。机内密钥仅防止离线副本被误用，不能抵御控制整台设备的管理员。不要将目录开放给共享用户。
- [恢复事务](pgs-overlay/usr/libexec/pgs/history/service.py)在预览、确认和 [S07 启动](pgs-overlay/etc/init.d/S07pgs-restore)时复核目标内容、版本与固件标识。覆盖前创建 undo 副本。成功后保留原历史，失败向 list.restore 报告；不在启动时无限重放失败命令。软件源使用目标固件的 PGS 解析器和安装锁，要求官方公钥一致，不覆盖已有不同信任。
- [计划执行器](pgs-overlay/etc/init.d/S98pgs-backup)每 5 分钟检查一次。默认不启用计划，启用后按本地时间、当前启动期间的 NTP 校时、开机至少 180 秒、桌面就绪、外接供电迹象和息屏条件执行。首版依赖 UDC configured 或电源 online 及背光 brightness=0，不把这些信号当作无人值守刷机许可。错过多次只补最近一次，内容无变化不计新备份；新副本回读成功后才清理旧的未锁定自动备份。自动计划不保存 Wi-Fi 和软件源信任。
- CHANGED、INCOMPATIBLE、TRUST_EXISTS 应提示重新核对；BUSY、NO_SPACE、NOT_MOUNTED 不得降级为无保护写入。UNKNOWN、通信中断先查历史，不自动重复创建、删除或安排恢复。原机密钥或身份不符时 MISMATCH，保留原文件。损坏记录不自动删除。

## 隔离验证

```bash
# 在 Buildroot 仓库中；PGS_TEST_TOOLS 可指向同级 EScreen 的 tools 目录
python3 -IB board/rockchip/rk3506/test-pgs-backup.py
python3 -IB board/rockchip/rk3506/test-pgs-init.py
out=$PWD/output/rockchip_rk3506_pgs
PYTHONHOME="$out/target/usr" qemu-arm-static -L "$out/target" "$out/target/usr/bin/python3.11" -BS board/rockchip/rk3506/test-pgs-backup.py
PATH="$out/host/sbin:$PATH" board/rockchip/rk3506/check-pgs-backup.py "$out/images/rootfs.ext4"
```

最后一项也由正式 defconfig 在 post-image 自动运行。QEMU 仅运行测试根，不执行真实开机钩子。勿用真实设备或生产数据充当夹具。
