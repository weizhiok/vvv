# 客户端兼容性核对表

本表对应客户端适配器 v12。核对日期为 2026-12-29。版本号表示核对范围。测试在隔离环境使用模拟节点，尚未逐款在手机、电脑上运行本版配置。

## 使用统一订阅

Windows 的 [v2rayN 8.0.6](https://github.com/2dust/v2rayN/releases/tag/8.0.6) 和 Android 的 [v2rayNG 2.4.9](https://github.com/2dust/v2rayNG/releases/tag/2.4.9) 都在订阅分组中新建或编辑远程订阅，粘贴原来的完整 HTTPS 地址，保留默认 User-Agent，保存并更新分组。若以前自定义为 Clash 或 Shadowrocket，请先清空该设置。两端默认分别发送 `v2rayN/8.0.6` 和 `v2rayNG/2.4.9`。不需要另加 URL 参数。未知客户端仍收到 HTTP 415。

订阅体为 UTF-8 链接列表的标准 Base64。屏幕上的【v2rayN】和 `v2rayN.txt` 提供解码后的原始链接，可复制导入。单机输出只展示本机有关的节点。订阅中心会按中心的命名和排序汇总已上报的节点，纯落地端不重复计数。

## 参数和边界

| 客户端 | 订阅和本机输出 | 核对结果 |
| --- | --- | --- |
| v2rayN / v2rayNG | Base64 / 每行一个 URI | VLESS 使用 TCP、REALITY、Vision、SNI、Chrome 指纹、公钥和短 ID。HY2 使用单个主端口，跳端口放进 mport。携带安全模式、ALPN h3、SNI、有效的证书 SHA-256 和混淆密码。仅 Gecko 带两端默认的 minPacketSize 512 与 maxPacketSize 1200。跳跃间隔由客户端控制。 |
| [Loon 3.5.5](https://apps.apple.com/us/app/loon/id1373567447) | 原生文本 / Loon.conf | 保留两种协议、VLESS Vision、端口列表、间隔及下载带宽。按节点输出一种混淆密码。有有效证书指纹时增加 tls-cert-sha256 并启用证书检查。 |
| [Clash Verge Rev 2.6.0](https://github.com/clash-verge-rev/clash-verge-rev/releases/tag/v2.6.0) / [Mihomo](https://github.com/MetaCubeX/Meta-Docs/blob/main/docs/config/proxies/hysteria2.md) 1.19.35、1.19.36 | 节点 YAML / Clash-Verge-Rev.yaml | 保留 REALITY 参数、obfs 类型及密码、端口列表、20–30 秒跳跃范围、30/50 Mbps 客户端声明和 h3。HY2 有有效证书指纹时使用 fingerprint，与 VLESS 的 client-fingerprint 区分。该文件不覆盖现有策略组和路由规则。 |
| [Quantumult X 1.9.1](https://github.com/crossutility/Quantumult-X/blob/master/sample.conf) | 原生文本 / Quantumult-X.conf | 保留 VLESS，加上 1.9 起的 HY2，按节点选择 gecko-password 或 salamander-password。使用 tls-host、证书指纹、端口跳跃范围及间隔、下载带宽和 UDP。老版本请先升级。 |
| [Shadowrocket 2.2.94](https://apps.apple.com/jp/app/shadowrocket/id932747118) | Base64 / Shadowrocket.txt | 仅保留 VLESS，顺序与中心一致。因实测 Gecko 连接失败，暂时过滤所有 HY2（含 Salamander）。纯 HY2 时返回空内容、清空本地文件并隐藏该区块。恢复前需验证订阅导入和实际连接。 |
| [NekoBox for Android 1.4.2](https://github.com/MatsuriDayo/NekoBoxForAndroid/releases/tag/1.4.2) | Clash Meta YAML / SN、YAML、单节点地址和基础分享链接 | [客户端生成器](https://github.com/MatsuriDayo/NekoBoxForAndroid/blob/1.4.2/app/src/main/java/io/nekohasekai/sagernet/fmt/hysteria/HysteriaFmt.kt) 固定生成 Salamander。各专属格式统一跳过 Gecko，保留 VLESS 及旧 Salamander。只有 Gecko 时不生成可导入的 NekoBox 节点。 |

两端的 HY2 解析逻辑见 [Windows Hysteria2Fmt.cs](https://github.com/2dust/v2rayN/blob/8.0.6/v2rayN/ServiceLib/Handler/Fmt/Hysteria2Fmt.cs) 和 [Android Hysteria2Fmt.kt](https://github.com/2dust/v2rayNG/blob/2.4.9/V2rayNG/app/src/main/java/com/v2ray/ang/fmt/Hysteria2Fmt.kt)。客户端可自行选择内核，导入参数不代表所有内核使用相同证书校验策略。节点使用自身的 HY2 证书指纹，与主副机管理链路的证书分开。旧数据缺少可用指纹时，个别格式仍沿用原有的跳过验证选项，请核对实际证书并更新状态。

## 复核方法

运行 `python3 tests/test_client_matrix.py`、`python3 tests/test_created_node_client_output.py` 和 `python3 tests/client_upgrade_isolation_validation.py`。测试包括 HTTP 返回内容及顺序、双协议和单协议、纯落地、直连、中转、临时线路、文件权限、旧模块升级和重复执行。更改客户端格式后须同时更新 main 的内置模块和 client-support 的独立模块，重新生成 HY2 迁移补丁，并在主机上验证真实客户端。
