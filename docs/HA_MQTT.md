# Home Assistant MQTT 接入

以下示例使用初始化网页的默认主题前缀 `mili/door`：

| 编号 | 门禁 |
|---|---|
| `1` | 单元门 |
| `2` | B1 |
| `3` | B2 |

如果初始化时修改了主题前缀，请同步替换本文示例中的 `mili/door`。

## 1. 连接 MQTT Broker

门禁网关和 Home Assistant 必须连接同一个 MQTT Broker。

1. 在 Home Assistant 中打开“设置 → 设备与服务”。
2. 添加 `MQTT` 集成，并按页面提示连接 Broker。
3. 在门禁初始化网页中填写同一个 Broker 的地址、端口、用户名和密码。
4. Broker 地址应使用门禁设备能够访问的局域网 IP 或主机名。Broker 位于 Home Assistant 主机时，填写 Home Assistant 主机的局域网地址。

使用 Home Assistant 的 Mosquitto Broker 应用时，可在应用配置中为门禁网关添加独立账号：

```yaml
logins:
  - username: mili_door
    password: "请替换为随机密码"
```

保存并重启 Mosquitto Broker，然后在门禁初始化网页中填写该账号。

Home Assistant 官方说明：[MQTT 集成](https://www.home-assistant.io/integrations/mqtt/)

## 2. 检查消息

在 Home Assistant 的 MQTT 集成页面打开“监听主题”，输入：

```text
mili/door/#
```

开始监听后，在任意一台门口机呼叫当前房号。单元门来电示例：

```text
主题：mili/door/1/event
消息：{"type":"incoming_call","ts":"2026-01-01 12:00:00","door_ip":"DOOR_IP","session_id":"SESSION_ID","video_rtsp":"rtsp://DEVICE_IP:8554/video"}
```

常见事件类型：

| `type` | 含义 |
|---|---|
| `incoming_call` | 收到来电 |
| `answered` | 已接听 |
| `ended` | 通话结束 |
| `auto_unlock` | 本地按钮已发送开锁帧 |
| `unlock_dispatched` | 网关已发送 MQTT 请求对应的 UDP 开锁帧 |
| `unlock_failed` | 网关无法构造或发送 UDP 开锁帧 |
| `incoming_call_ignored` | 另一通来电占用中 |

`unlock_dispatched` 只确认 UDP 数据已经从网关发出，不代表物理门锁已经动作。门禁协议没有提供可供本程序使用的可靠开锁回执。

媒体状态发布到 `mili/door/media/state`，状态包括 `off`、`call`、`video` 和 `audio`。

## 3. 添加控制实体

将以下内容加入 Home Assistant 的 `configuration.yaml`。已有 `mqtt:` 配置时，把各项目合并到现有列表中，不要重复创建顶层 `mqtt:`。

```yaml
mqtt:
  - button:
      name: "单元门开锁"
      unique_id: "mili_door_unit_unlock"
      command_topic: "mili/door/1"
      payload_press: "unlock"
      retain: false

  - button:
      name: "B1 开锁"
      unique_id: "mili_door_b1_unlock"
      command_topic: "mili/door/2"
      payload_press: "unlock"
      retain: false

  - button:
      name: "B2 开锁"
      unique_id: "mili_door_b2_unlock"
      command_topic: "mili/door/3"
      payload_press: "unlock"
      retain: false

  - button:
      name: "接听当前门禁"
      unique_id: "mili_door_answer"
      command_topic: "mili/door/current"
      payload_press: "answer"
      retain: false

  - button:
      name: "挂断当前门禁"
      unique_id: "mili_door_hangup"
      command_topic: "mili/door/current"
      payload_press: "hangup"
      retain: false

  - sensor:
      name: "门禁媒体状态"
      unique_id: "mili_door_media_state"
      state_topic: "mili/door/media/state"
      value_template: "{{ value_json.state }}"
      json_attributes_topic: "mili/door/media/state"
```

检查配置并重启 Home Assistant。按钮实体出现后，可加入仪表盘。开锁按钮会立即发送门禁命令，应放在需要确认操作的位置。按钮动作完成只表示命令已提交给 MQTT，不能据此显示“门已打开”。

Home Assistant 官方说明：[MQTT Button](https://www.home-assistant.io/integrations/button.mqtt/)、[MQTT Sensor](https://www.home-assistant.io/integrations/sensor.mqtt/)

## 4. 添加来电通知

将 `notify.mobile_app_YOUR_PHONE` 替换为手机在 Home Assistant 中的通知动作：

```yaml
automation:
  - id: "mili_door_incoming_call"
    alias: "门禁来电通知"
    triggers:
      - trigger: mqtt
        topic: "mili/door/+/event"
    conditions:
      - condition: template
        value_template: "{{ trigger.payload_json.type == 'incoming_call' }}"
    actions:
      - variables:
          door_id: "{{ trigger.topic.split('/')[-2] }}"
          door_name: >-
            {{ {'1': '单元门', '2': 'B1', '3': 'B2'}.get(door_id, '门禁') }}
      - action: notify.mobile_app_YOUR_PHONE
        data:
          title: "门禁来电"
          message: "{{ door_name }}正在呼叫"
    mode: queued
```

保存后重新加载自动化，再从三台门口机分别呼叫一次，确认通知中的位置名称正确。

## 5. 其他控制命令

控制主题格式为 `mili/door/<编号>`：

| 消息 | 功能 |
|---|---|
| `unlock` | 请求网关发送开锁帧 |
| `video` | 打开视频 |
| `audio` | 打开音视频和音频上行 |
| `exit` | 关闭空闲音视频 |
| `answer` | 接听当前来电 |
| `hangup` | 挂断当前来电 |

可以在 Home Assistant 自动化中调用 `mqtt.publish`：

```yaml
actions:
  - action: mqtt.publish
    data:
      topic: "mili/door/1"
      payload: "video"
```

发送 `unlock` 后，在对应的 `mili/door/<编号>/event` 主题检查结果：

- 收到 `unlock_dispatched`：网关已经把 UDP 开锁帧发给门口机。
- 收到 `unlock_failed`：检查设备标识配置和网关日志中的失败原因。
- 没有收到结果事件：检查 MQTT Broker、网关订阅状态和主题前缀。

物理门是否打开必须在对应入口现场验证，不要把 `unlock_dispatched` 命名或展示为“已开门”。

## 6. 添加视频

1. 先呼叫一次门禁，或向对应门禁发送 `video` 命令。
2. 在 Home Assistant 中添加 `Generic Camera` 集成。
3. `Stream Source URL` 填写 `rtsp://DEVICE_IP:8554/video`。
4. 将 `DEVICE_IP` 替换为门禁设备在管理网络中的地址。
5. RTSP transport protocol 选择 `tcp`。

视频流在来电或发送 `video` 命令后启动。音频流地址为：

```text
rtsp://DEVICE_IP:8555/audio
```

Home Assistant 官方说明：[Generic Camera](https://www.home-assistant.io/integrations/generic/)

## 7. 排查连接

在门禁设备上检查网关服务：

```bash
systemctl status mili-door-gateway.service --no-pager
journalctl -u mili-door-gateway.service -f
```

日志出现 `[MQTT] connected` 表示 Broker 连接成功。连接失败时依次检查 Broker 地址、端口、账号、密码和局域网防火墙。

排查开锁链路时按顺序确认：Home Assistant 自动化触发、MQTT 发布动作完成、网关返回 `unlock_dispatched`、现场门锁动作。前一项成功不能代替后一项。
