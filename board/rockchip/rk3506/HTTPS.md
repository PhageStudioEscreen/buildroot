# PGS 系统 HTTPS 与校时

## 应用接入

使用系统 OpenSSL 信任路径。Python 使用 `ssl.create_default_context()`，TLS 套接字传入真实域名
`server_hostname`；urllib 使用默认校验。curl 和 libcurl 保持 CA、有效期和主机名校验默认开启。
不要固定某个服务的签发根，不要把账号、令牌、Cookie、私钥或私有 CA 写入固件。
自带独立信任库的第三方客户端需确认其实际默认路径，并非所有库都调用系统 TLS。

此配置的 OpenSSL 默认目录为 `/etc/ssl/certs`，libcurl 也使用这个哈希目录。
`/etc/ssl/certs/ca-certificates.crt` 是同一套公共根的 PEM 合集。OpenSSL 可能按需读取目录，
所以 Python 的 `cafile=None` 或初始计数为 0 不等于信任库为空。要检查哈希链接及实际握手。

## 构建和发布

- [PGS 配置](../../../configs/rockchip_rk3506_pgs_defconfig)启用桌面、libcurl 和 curl。
  [桌面包](../../../package/pgs-escreen/Config.in)选择 CA、Python SSL 和 OpenSSL 命令，
  Python SSL 选择 OpenSSL 后端。无需在 defconfig 重复写入间接依赖。
- 更新 [ca-certificates](../../../package/ca-certificates/ca-certificates.mk) 时核对
  [上游版本与哈希](https://github.com/buildroot/buildroot/commit/0e952a497fad3c26f640738cdecaf7650c3affcd)，
  同步更新源归档与许可证校验值。增量安装先移除该包旧的 Mozilla 根，避免撤信根残留；
  不手工更改生成目录。证书库与 PGS 应用签名公钥是两套不同的信任机制。
- 对已完成选板和构建的 SDK，在根目录执行 `./build.sh rootfs`。如需整包，再执行
  `./build.sh updateimg`。已有整包不会因单独重建根文件系统而自动更新。
- [镜像检查](check-pgs-https.py)在 Buildroot post-image 阶段从 ext4 只读提取证书，
  对比打包前的集合、解析根证书并逐条验证哈希链接。裁剪或二次打包之后需重跑，
  对整包要先解包并核对内嵌 rootfs。检查不联网、不挂载、不修改镜像。

从 SDK 根目录验证已有产物：

```sh
check=buildroot/board/rockchip/rk3506/check-pgs-https.py
"$check" rockdev/rootfs.img
tmp=$(mktemp -d)
mkdir "$tmp/outer" "$tmp/inner"
tools=tools/linux/Linux_Pack_Firmware/rockdev
"$tools/rkImageMaker" -unpack "$PWD/rockdev/update.img" "$tmp/outer"
"$tools/afptool" -unpack "$tmp/outer/firmware.img" "$tmp/inner"
"$check" "$tmp/inner/rootfs.img"
cmp rockdev/rootfs.img "$tmp/inner/rootfs.img"
```

这些命令只检查文件。仅在相同发行批次中要求 `cmp` 一致。重新发布独立 rootfs、精简版
或其他机型前，分别检查实际交付文件。若旧机有可信的系统级更新通道，可签发包含
公共根文件、哈希链接和合集的原子更新，校验来源和机型、保留回滚并在切换后复验；
不能借普通应用安装权限改写系统信任库。整包可能含 userdata，不用于直接替换几个证书文件。

## 实机只读核对

```sh
date -u
pidof ntpd
ntpq -pn
ls -l /etc/ssl/certs/ca-certificates.crt
python3 -IB - <<'PY'
import socket, ssl
for host in ('auth.openai.com', 'chatgpt.com', 'www.python.org'):
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=10) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                print(host, tls.version(), ctx.cert_store_stats())
    except OSError as error:
        print(host, type(error).__name__, str(error))
PY
curl -sSI --connect-timeout 10 --max-time 15 -o /dev/null -w '%{http_code}\n' https://auth.openai.com/
```

旧机可能没有 ntpq 或 curl。先比较 UTC 和已校时的电脑，再分别判断 DNS、路由、
TCP、TLS 和 HTTP。HTTP 403 表示这次已收到业务响应，不表示可以登录。TCP 超时尚未开始
证书验证。DNS 有返回也不保证地址正确可达。

[板级后处理](post-build-pgs.sh)保留单个后台 ntpd，移除同步阻塞式的 S48sntp，
在无线初始化后启动 S99zntp。ntpd 使用 `-g` 和 `iburst`，监听网络变化并重试临时解析错误。
若先离线启动，地址和 DNS 就绪后会异步调用 [ntp-online](pgs-overlay/usr/libexec/pgs/ntp-online)。
它只在原服务仍由同一进程管理、且本机报告 `leap=11, stratum=16` 时，才让原服务重新解析时间源。
并发通知合并，五分钟内不反复重启；已选中时间源时等待其收敛。联网事件本身不表示校时成功。
没有可用电池 RTC 时，离线断电后无法保证绝对时间；联网后等待校时，不修改系统时钟补偿时区，
不再额外启动校时服务。断电冷启、先离线再连 WLAN 均需在目标硬件上验收。
