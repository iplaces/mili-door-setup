---
name: configure-mili-door-ha
description: Install, initialize, troubleshoot, or validate Mili Door Setup on a Debian-family single-board computer and connect its unit-door, B1, and B2 events, controls, and RTSP streams to MQTT and Home Assistant. Use when Codex needs to configure the dedicated door-network interface, discover the three authorized door stations through real incoming calls, activate the gateway service, add Home Assistant MQTT entities or notifications, or perform an end-to-end acceptance test.
---

# Configure Mili Door and Home Assistant

Complete the installation and validation instead of stopping at instructions. Keep the user informed before network changes, service changes, credential entry, and physical door tests.

## Source of Truth

Use the public repository and read its current documentation before acting:

- Repository: `https://github.com/iplaces/mili-door-setup`
- Installation: `README.md`
- Home Assistant: `docs/HA_MQTT.md`
- Xiaomi central hub virtual events: `docs/HA_XIAOMI_VIRTUAL_EVENTS.md`

Prefer the latest published release. For `v0.4.0`, the release asset is `mili-door-setup-0.4.0.zip` and its SHA-256 is `1185a34e02a92bf946b39fe7a33eade30145fe081b44a9f9a9cc5885fe1f0f65`. For any newer release, obtain the digest from that release and do not reuse this value.

## Safety Boundaries

- Proceed only for a door system the user is authorized to configure.
- Limit discovery and traffic to the selected door-network interface and its configured private subnet. Do not probe management networks or unrelated buildings and units.
- Preserve the management interface, default route, DNS, SSH access, and existing services. Never assign the indoor-terminal address to the management interface.
- Require an explicit door-interface selection. Refuse the default-route interface and the interface carrying the current SSH connection.
- Require the original indoor terminal to be disconnected before reusing its IPv4 address.
- Never classify a station as unit door, B1, or B2 from IP adjacency, MAC similarity, or video availability alone. Accept only a real incoming call initiated by the user at that physical entrance.
- Do not print, store in notes, or commit MQTT passwords, Home Assistant tokens, SSH keys, resident identifiers, or private network details.
- Obtain explicit real-time confirmation immediately before every physical unlock test. Do not send unlock commands speculatively or in batches.
- Do not declare success for any behavior that was not observed.

## 1. Establish the Target

Determine whether commands run locally or over SSH. If the target host is ambiguous, ask the user to identify it before changing anything.

Inspect without modifying:

```bash
cat /etc/os-release
uname -m
ip -br link
ip -br addr
ip route
systemctl --version
```

Identify:

- the management interface carrying the current default route or SSH session;
- the dedicated wired interface connected to the door network;
- the original indoor terminal IPv4 address and prefix supplied by the user;
- the Home Assistant and MQTT deployment already present, if any.

Stop and ask when the door interface cannot be distinguished safely. Do not infer it solely from interface naming such as `eth0`, `end0`, or `enp*`.

## 2. Obtain and Inspect the Release

Download a published release into a temporary directory, verify its SHA-256, and extract it. Alternatively clone the repository when the user explicitly wants the current development branch.

Read `README.md`, `docs/HA_MQTT.md`, and `setup/install.sh` from the exact version being installed. Run the dry-run first, substituting the confirmed interface:

```bash
./setup/install.sh --dry-run --skip-deps --door-interface "$DOOR_INTERFACE"
```

Review the plan for changes outside the selected interface or the documented Mili Door service paths. Stop if unexpected changes appear.

## 3. Install the Gateway

Install only after the preflight is consistent:

```bash
sudo ./setup/install.sh --door-interface "$DOOR_INTERFACE"
```

Record the initialization URL printed by the installer, normally `http://<management-ip>:8090/`. Verify that SSH or local management connectivity still works and that the default route is unchanged.

## 4. Complete Web Initialization

Open the initialization page and complete its workflow with the user:

1. Enter the original indoor terminal IPv4 address and prefix.
2. Apply the address to the confirmed door interface.
3. Confirm the new address within the page's rollback window.
4. Start discovery on that configured door subnet.
5. Ask the user to place one real call from the unit door to the current residence; select only the candidate tied to that incoming call and assign `单元门`.
6. Repeat independently at B1 and assign `B1`.
7. Repeat independently at B2 and assign `B2`.
8. Enter the MQTT broker host, port, dedicated username, password, and topic prefix.
9. Generate the configuration and activate the gateway.

Do not pre-group candidates, require consecutive addresses, or fill a label before its physical call is observed. If multiple candidates appear for one call, repeat that same physical call and use timestamps or session correlation; do not guess.

## 5. Prepare MQTT and Home Assistant

Use one MQTT broker reachable from both the gateway and Home Assistant. Prefer a dedicated broker account for the gateway.

If Home Assistant already exists:

1. Confirm or add the MQTT integration.
2. Configure the gateway with the same broker.
3. Listen to `<topic-prefix>/#` before testing calls.
4. Merge the button, sensor, notification automation, and Generic Camera configuration from `docs/HA_MQTT.md` into the user's existing configuration. Do not create a second top-level `mqtt:` block.
5. Replace notification targets and device IP placeholders with values discovered on the user's system.
6. Validate Home Assistant configuration before restarting or reloading it.

If Home Assistant is absent, ask whether it should run on the same host or another device. On a host already running the gateway, preserve the operating system and use a currently supported Home Assistant Container deployment only after checking architecture, memory, storage, ports, and official Home Assistant installation documentation. Provide MQTT separately because Container installations do not provide Home Assistant add-ons. Never install Home Assistant OS over an existing system without explicit confirmation that erasing the target disk is intended.

The default topic mapping is:

| Door | Command topic | Event topic |
|---|---|---|
| Unit door | `mili/door/1` | `mili/door/1/event` |
| B1 | `mili/door/2` | `mili/door/2/event` |
| B2 | `mili/door/3` | `mili/door/3/event` |

Use the configured prefix instead of `mili/door` when the user changed it.

For unlock commands, `unlock_dispatched` means only that the gateway sent the UDP frame. `unlock_failed` means the gateway could not build or send it. Neither event proves that the physical lock opened.

## 6. Acceptance Test

Verify each item and report evidence:

1. `mili-door-gateway.service` is active after initialization.
2. The management interface, default route, SSH access, and unrelated running services remain available.
3. Gateway logs show MQTT connected without exposing credentials.
4. A fresh physical call from each of 单元门, B1, and B2 produces `incoming_call` on the expected numbered event topic and the Home Assistant notification names the correct entrance.
5. After separate explicit confirmation from the user for each entrance, its Home Assistant unlock button produces `unlock_dispatched` only on that entrance's event topic, and the user observes the physical lock opening at that entrance.
6. During a call or after a `video` command, `rtsp://<gateway-management-ip>:8554/video` is viewable in Home Assistant. Validate audio at port `8555` only when required.
7. Home Assistant entities remain available after its configuration reload or restart.
8. When operationally acceptable, restart only the Mili Door services and verify recovery. Do not reboot a shared host without permission.

## 7. Optional Xiaomi Central Hub Integration

Use this only when the user's Xiaomi central hub exposes both the `Generate Virtual Event` notify entity and the `Virtual Event Occurred` event entity through the official Xiaomi Home integration.

1. Install both blueprints from `home-assistant/blueprints/automation/mili_door/`.
2. Create the MQTT-to-Xiaomi automation and select the gateway's virtual-event notify entity.
3. Test `mili_unit_call` with `notify.send_message`, then verify one real call from each entrance produces the matching virtual event.
4. Create the Xiaomi-to-MQTT automation only when reverse control is required.
5. Keep unlock disabled until the user is physically present at the selected entrance and explicitly approves that test. During the test, distinguish the Xiaomi event timestamp, Home Assistant automation trace, `unlock_dispatched`, and the observed physical result.
6. Accept only the fixed event-name allowlist documented in `docs/HA_XIAOMI_VIRTUAL_EVENTS.md`; never forward arbitrary event names or payloads to MQTT.

Do not report the bridge as fully local unless it has been tested while WAN access is unavailable. Virtual events do not provide Mi Home lock, doorbell, camera, video, or audio entities.

For failures, inspect:

```bash
systemctl status mili-door-setup.service --no-pager
systemctl status mili-door-gateway.service --no-pager
journalctl -u mili-door-gateway.service -n 200 --no-pager
```

Redact credentials and private identifiers from any shared output. End with a compact table of checks marked verified, failed, or not tested, plus the exact remaining action for every incomplete check.
