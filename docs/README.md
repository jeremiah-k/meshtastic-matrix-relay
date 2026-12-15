# MMRelay Documentation

The repository documentation is for **versioned setup, deployment, upgrade, and
operator guidance**. Broader conceptual and community documentation lives in the
[MMRelay wiki](https://github.com/jeremiah-k/meshtastic-matrix-relay/wiki).

## Understand MMRelay

- **[How MMRelay Works](https://github.com/jeremiah-k/meshtastic-matrix-relay/wiki/How-MMRelay-Works)** — meshnet, relay node, channel/room mapping, message flow, and identity boundary
- **[Getting Started with Matrix](https://github.com/jeremiah-k/meshtastic-matrix-relay/wiki/Getting-Started-With-Matrix-&-MM-Relay)** — Matrix basics for new MMRelay operators
- **[MEDRE](https://github.com/jeremiah-k/medre)** — a separate, more flexible bridge that connects Matrix, Meshtastic, MeshCore, LXMF (Reticulum), XMPP, Chatmail, and SimpleX Chat; setup is more involved, and it can exchange messages with MMRelay through a shared Matrix room. **If you only use Meshtastic and Matrix, stick with MMRelay**; no MEDRE install is needed

## Install and deploy

- **[Installation Guide](INSTRUCTIONS.md)** — Docker or native (pipx) setup and primary configuration workflow
- **[Docker Guide](DOCKER.md)** — Docker deployment
- **[Windows Guide](WINDOWS.md)** — native installation and optional installer
- **[Helm Guide](HELM.md)** — Kubernetes deployment with Helm
- **[Kubernetes Guide](KUBERNETES.md)** — static-manifest deployment

## Configure and operate

- **[E2EE Guide](E2EE.md)** — encrypted rooms, device identity, and cross-signing recovery
- **[Sharing Rooms with Other Relays](SHARED_ROOMS.md)** — trust configuration for rooms shared with other MMRelay instances or MEDRE, loop guidance, and privacy notes
- **[Native Matrix OAuth (experimental)](MATRIX_OAUTH.md)** — dedicated device sessions, browser approval, token renewal, and draft limitations
- **[Advanced Configuration](ADVANCED_CONFIGURATION.md)** — message formatting, packet routing, health checks, debug logging, and environment overrides
- **[Mesh Beacons](MESH_BEACON.md)** — capture invitations, recall join URLs, and render QR codes
- **[Remote Admin](MESHTASTIC_CLI.md)** — run mtjk admin commands against remote nodes from a designated admin room

## Upgrade and release notes

- **[What's New in 1.5.0](WHATS_NEW_1.5.md)** — interoperability, reliability, and compatibility changes
- **[Upgrading from 1.4.1 to 1.5.0](UPGRADING_1.5.md)** — backups, supported platforms, installation methods, validation and rollback
- **[What's New in 1.4.0](WHATS_NEW_1.4.md)** — 1.4 release summary and upgrade guidance
- **[What's New in 1.3.0](WHATS_NEW_1.3.md)** — historical 1.3 release summary
- **[What's New in 1.2](WHATS_NEW_1.2.md)** — historical 1.2 release notes

## Runtime file locations

Linux/macOS defaults for native installations:

| File          | Purpose               | Default location                     |
| ------------- | --------------------- | ------------------------------------ |
| Configuration | Main settings         | `~/.mmrelay/config.yaml`             |
| Credentials   | Matrix authentication | `~/.mmrelay/matrix/credentials.json` |
| E2EE Store    | Encryption keys       | `~/.mmrelay/matrix/store/`           |
| Logs          | Application logs      | `~/.mmrelay/logs/`                   |

Actual paths can vary when `MMRELAY_HOME`, installer-specific locations, or
container mounts are used. The deployment guides document those cases.

## Developer documentation

- **[Constants Reference](dev/CONSTANTS.md)** — internal configuration constants
- **[Testing Guide](dev/TESTING_GUIDE.md)** — project testing patterns, ownership, and MEDRE Hardware Lab validation for large changes
- **[Windows Installer Build Guide](dev/INNO_SETUP_GUIDE.md)** — installer maintenance
- **[BLE Compatibility Notes](dev/BLE_DUAL_LIBRARY_COMPATIBILITY.md)** — BLE library compatibility design
- **[Historical Matrix Compatibility Plan](dev/MATRIX_DUAL_LIBRARY_COMPATIBILITY_PLAN.md)** — prior dual-provider design (not a 1.5 installation procedure)
- **[MEDRE Matrix event contract](dev/MEDRE_MATRIX_1_5_INTEGRATION.md)** — 1.5 canonical Matrix event boundary and published package pins
- **[mindroom-nio compatibility](dev/MINDROOM_NIO_UPGRADE.md)** — supported SDK pin, ordinary-client contracts, and live-validation requirements
- **[Historical v1.3 migration guide](MIGRATION_1.3.md)** — reference for older data layouts, not required for new installs
- **[Archived implementation notes](dev/archive/)** — historical design and migration material

## Getting help

1. Start with the guide for your deployment or problem area.
2. Run `mmrelay config check` for configuration validation.
3. Run `mmrelay doctor` for general diagnostics.
4. Enable targeted debug logging when troubleshooting a connection or provider.
5. Ask in [#mmrelay:matrix.org](https://matrix.to/#/#mmrelay:matrix.org) with relevant configuration excerpts and logs, with secrets removed.
