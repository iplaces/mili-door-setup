# Mili Door Setup

用于在 Debian、Ubuntu、Armbian 等 Debian 系 Linux 设备上配置单元门、B1、B2，并通过 MQTT 接入 Home Assistant 或其他自动化系统。

## 包含内容

| 路径 | 用途 |
|---|---|
| `setup/install.sh` | 安装依赖、独立系统用户、服务和权限规则 |
| `setup/app.py` | 初始化网页和二层扫描器 |
| `setup/admin_helper.py` | 系统网络和服务配置助手 |
| `setup/web/index.html` | 一条龙初始化网页 |
| `gateway.py` 等 | MQTT、门禁 UDP、RTP/RTSP 网关 |
| `home-assistant/blueprints/` | MQTT 与小米中枢虚拟事件 Blueprint |

## 系统准备

1. 单板机有一个可访问的管理网络连接。
2. 另一个有线接口连接门禁网络。
3. 记下原室内机使用的 IPv4 地址和前缀。
4. 原室内机不要与单板机同时占用同一 IPv4。
5. 准备 MQTT Broker 连接信息。

## 安装

先执行 `ip -br link`，确认连接门禁网络的独立有线接口。安装时必须明确指定该接口，例如 `end0`：

```bash
sudo ./setup/install.sh --door-interface end0
```

安装器会拒绝默认路由所在接口和当前 SSH 连接使用的接口。需要复用已有系统用户时，可额外传入 `--user <用户名>`。

只查看安装计划：

```bash
./setup/install.sh --dry-run --skip-deps --door-interface end0
```

安装完成会输出初始化地址：

```text
Open: http://DEVICE_IP:8090/
```

## 网页初始化

1. 填写原室内机 IPv4 和前缀，检查后应用到门禁接口。
2. 地址改变后网页立即确认；90 秒内没有确认则自动恢复原网络配置。
3. 开始扫描。扫描范围由门禁接口的 IPv4 地址和前缀确定。
4. 分别在单元门、B1、B2 呼叫当前房号。
5. 三台设备出现后，分别设置为单元门、B1、B2。
6. 填写 MQTT 信息。
7. 生成配置并激活网关。

## Home Assistant

Home Assistant 的 MQTT Broker、实体、来电通知和视频接入配置见 [Home Assistant MQTT 接入](docs/HA_MQTT.md)。

使用小米中枢网关时，可以通过虚拟事件连接米家自动化，配置方法见 [小米中枢网关虚拟事件接入](docs/HA_XIAOMI_VIRTUAL_EVENTS.md)。

开锁控制会通过事件区分“网关已发送开锁帧”和“发送失败”。门禁协议不提供物理锁状态确认，最终开门结果需要在对应入口现场验收。

## AI 辅助配置

仓库内提供 [配置米粒门禁与 Home Assistant](skills/configure-mili-door-ha/SKILL.md) Skill。可以让 AI 直接读取该文件并按流程完成安装、设备确认、MQTT 接入和验收。

安装到 Codex：

```bash
cp -R skills/configure-mili-door-ha ~/.codex/skills/
```

然后在新任务中输入：

```text
使用 $configure-mili-door-ha 在目标设备上安装米粒门禁网关，并完成单元门、B1、B2 与 Home Assistant 的配置和验收。
```

## 网络与权限

- 初始化网页应仅在可信管理网络中访问。
- 安装器创建 `mili-door` 系统用户，并通过受限权限助手配置网络和服务。
- 权限助手仅修改安装时选定的门禁接口。
- 门禁接口使用私有 IPv4，不配置默认网关和 DNS。
- 激活成功后，初始化网页自动停止；需要重新配置时可手动启动。

需要重新配置时，在设备本机或 SSH 中执行：

```bash
sudo systemctl start mili-door-setup.service
```

## 服务与恢复

```bash
systemctl status mili-door-setup.service --no-pager
systemctl status mili-door-gateway.service --no-pager
journalctl -u mili-door-setup.service -f
journalctl -u mili-door-gateway.service -f
```

手动恢复尚未确认的门禁接口配置：

```bash
sudo /usr/local/libexec/mili-door-admin network-rollback
```

网关新配置启动失败时，系统会恢复上一份有效配置。
