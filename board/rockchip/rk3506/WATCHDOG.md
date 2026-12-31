# EScreen 1.91 硬件看门狗

在 1.91 eMMC 板级设备树单独启用 DesignWare WDT0（ff260000），不启用 WDT1。内核已有 CONFIG_DW_WATCHDOG 和对应时钟。配套 [S05pgs-watchdog](pgs-overlay/etc/init.d/S05pgs-watchdog) 识别机型、字符设备、平台实例与驱动后启动一个 BusyBox watchdog 进程。其他板型或没有相应设备的固件不启动。

启动请求 30 秒，每 5 秒喂狗一次；实际周期由硬件 TOP 和时钟决定。测试板 tclk 为 24 MHz，TOP 为 14，复位周期约为 2^(16+14)/24000000 = 44.74 秒。最后一次喂狗与故障之间存在 0–5 秒差值。BusyBox 的进程在运行不等于硬件一定计数：在开启 debugfs 的开发机型上同时检查控制位和计数器是否周期性回升。

只读核对：

```sh
/etc/init.d/S05pgs-watchdog status
cat /sys/kernel/debug/ff260000.watchdog/registers
```

不要为了查询而再打开设备节点。不要在生产设备上暂停或杀死进程。停喂可能直接触发硬复位，丢失未落盘内容。正常停止时请求 BusyBox 执行 magic close；没有硬件停止能力的驱动可能交还内核维持计数，服务停止不等于硬件彻底关闭。

服务覆盖 Linux 启动到 S05 之后的系统调度失效和喂狗进程卡死，不检测单个应用卡住，也不代表 U-Boot、Recovery 或内核早期已有喂狗接管与试启动计数。OTA 写入前必须独立验证这些阶段。升级或回退要同时核对内核设备树和根文件系统启动服务。

主机回归：`python3 -IB board/rockchip/rk3506/test-pgs-watchdog.py`，只使用临时目录、模拟进程和空设备。
