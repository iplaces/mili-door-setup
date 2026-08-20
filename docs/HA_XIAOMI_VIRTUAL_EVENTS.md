# 小米中枢网关虚拟事件接入

本接入用于在米家和门禁网关之间传递来电与控制事件。视频、音频和门禁状态仍由 Home Assistant 展示。

## 前提

1. Home Assistant 已连接门禁网关使用的 MQTT Broker。
2. Home Assistant 已安装并登录小米官方 `Xiaomi Home` 集成。
3. 小米中枢网关在 Home Assistant 中提供以下两个实体：
   - `生成虚拟事件`，实体域为 `notify`
   - `虚拟事件发生`，实体域为 `event`

如果没有这两个实体，先在 Xiaomi Home 集成中更新实体转换规则并检查中枢网关型号和固件能力。

## 安装蓝图

把仓库中的两个文件复制到 Home Assistant：

```text
/config/blueprints/automation/mili_door/mqtt_calls_to_xiaomi_virtual_event.yaml
/config/blueprints/automation/mili_door/xiaomi_virtual_event_to_mqtt.yaml
```

然后打开“设置 -> 自动化与场景 -> 蓝图”，重新加载自动化蓝图。

也可以在蓝图页面分别导入以下地址：

```text
https://github.com/iplaces/mili-door-setup/blob/main/home-assistant/blueprints/automation/mili_door/mqtt_calls_to_xiaomi_virtual_event.yaml
https://github.com/iplaces/mili-door-setup/blob/main/home-assistant/blueprints/automation/mili_door/xiaomi_virtual_event_to_mqtt.yaml
```

## 门禁来电发送到米家

从“米粒门禁：来电转为米家虚拟事件”蓝图创建自动化：

1. 选择中枢网关的“生成虚拟事件”实体。
2. MQTT 使用默认前缀时保留 `mili/door/+/event`。
3. 保存并启用自动化。

蓝图会生成以下虚拟事件：

| 门禁 | 虚拟事件 |
|---|---|
| 单元门 | `mili_unit_call` |
| B1 | `mili_b1_call` |
| B2 | `mili_b2_call` |

在米家极客版自动化中使用相应虚拟事件作为“如果”，即可配置通知、小爱播报或灯光联动。

## 米家控制门禁

从“米粒门禁：米家虚拟事件控制门禁”蓝图创建自动化：

1. 选择中枢网关的“虚拟事件发生”实体。
2. MQTT 使用默认前缀时保留 `mili/door`。
3. 按需启用开锁或通话控制。
4. 保存并启用自动化。

在米家自动化中生成以下虚拟事件：

| 虚拟事件 | 动作 |
|---|---|
| `mili_unit_unlock` | 发送单元门开锁命令 |
| `mili_b1_unlock` | 发送 B1 开锁命令 |
| `mili_b2_unlock` | 发送 B2 开锁命令 |
| `mili_answer` | 接听当前来电 |
| `mili_hangup` | 挂断当前来电 |

蓝图只处理表中的固定事件名称。开锁默认关闭；启用后，收到对应事件会立即向 MQTT 发布开锁命令，不要求近期存在门禁来电，也不执行二次确认。因此不要把开锁事件配置为容易误触发的语音或传感器自动化。

## 测试

先测试不涉及开锁的方向：

1. 在 Home Assistant 开发者工具中执行 `notify.send_message`。
2. 目标选择中枢网关的“生成虚拟事件”实体。
3. 消息填写 `mili_unit_call`。
4. 确认米家中以该虚拟事件为条件的自动化被触发。
5. 从单元门实际呼叫一次，确认米家自动化只执行一次。

开锁测试必须站在对应入口现场逐门进行。每次只启用并测试一个入口，并同时监听对应的 `mili/door/<编号>/event` 主题：

1. 确认小米虚拟事件实体出现新的时间戳。
2. 确认 Home Assistant 自动化轨迹执行了 `MQTT: 发布`。
3. 确认网关返回 `unlock_dispatched`，而不是 `unlock_failed`。
4. 在现场确认物理门锁动作后，再测试下一个入口。

`unlock_dispatched` 只表示网关已经发送 UDP 开锁帧。米家、Home Assistant 和 MQTT 均不能单独证明物理门已经打开。

## 限制

- 虚拟事件不会在米家中生成门锁、门铃或摄像头设备卡片。
- 虚拟事件不传输 RTSP 视频、音频或通话状态。
- 本地执行能力取决于中枢网关型号、固件和 Xiaomi Home 集成的连接状态。
- 门禁协议没有向本程序提供可靠的物理开锁回执，现场验证仍是最终验收依据。
