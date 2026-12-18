# MMRelay Instructions

MMRelay runs on Linux, macOS, and Windows. Native installs require Python
3.12+; Docker installs run MMRelay and the one-time Matrix login in containers.

Before upgrading an existing 1.4.1 installation, follow the
[1.5 upgrade checklist](UPGRADING_1.5.md). A 1.5 native install requires
Python 3.12 or newer; Windows still supports only unencrypted Matrix rooms.

## Choose an installation method

Choose Docker for an always-on relay, or install the native application with
[pipx](https://pipx.pypa.io/stable/) or [uv](https://docs.astral.sh/uv/).
All methods use the same configuration format and `mmrelay auth login` command.
Linux/macOS native installs default to `~/.mmrelay/`; native Windows installs
default to `%LOCALAPPDATA%\mmrelay`. Docker uses `/data` inside the container.
See the [Docker Guide](DOCKER.md#data-persistence) for mounts and persistence.

|                   | Docker                                         | pipx / uv (native)                                 |
| ----------------- | ---------------------------------------------- | -------------------------------------------------- |
| Best for          | Always-on servers, NAS boxes, VPS hosts        | Desktops, laptops, Raspberry Pi boards             |
| Host needs        | Docker                                         | Python 3.12+ and pipx or uv                        |
| BLE / serial node | BLE on Linux hosts only; extra compose options | Direct device access; simplest setup               |
| Upgrades          | `docker compose pull && docker compose up -d`  | `pipx upgrade mmrelay` / `uv tool upgrade mmrelay` |

**Rule of thumb:** headless server with a TCP-connected node → Docker.
Node attached over USB/serial or Bluetooth → native. For Kubernetes, see the
[Helm Guide](HELM.md) or [Kubernetes Guide](KUBERNETES.md).

### Docker install (recommended for servers)

```bash
# These commands use a Unix shell and require Git and Make.
# Clone the repository
git clone https://github.com/jeremiah-k/meshtastic-matrix-relay.git
cd meshtastic-matrix-relay

# Copy the sample config, create .env and docker-compose.yaml,
# then open the config in your editor
make setup-prebuilt

# Download the image and authenticate with the relay bot account
docker compose pull mmrelay
docker compose run --rm --no-deps mmrelay mmrelay auth login

# Start the official prebuilt image
make run
make logs
```

Prefer not to clone the repository? The [Docker Guide](DOCKER.md) has a
curl-only Quick Start, Portainer instructions, compose snippets for each
connection type, and full troubleshooting. To build the image from source
instead of pulling it, run `make setup` and choose "Build from source".

### Native install (pipx or uv)

Use either isolated tool installer (choose one):

```bash
pipx install mmrelay
# Or:
uv tool install mmrelay
```

Update with `pipx upgrade mmrelay` or `uv tool upgrade mmrelay`, matching your
installer.

For encrypted Matrix rooms on supported native platforms, install
`pipx install 'mmrelay[e2e]'` or `uv tool install 'mmrelay[e2e]'` instead. The
sample configuration enables E2EE by default; consult the [E2EE Guide](E2EE.md)
for supported systems. Docker already includes E2EE requirements.

See the [Windows Guide](WINDOWS.md) for the optional Windows installer,
platform limitations, and default data location.

### Optional: Cairo map rendering

The `!map` plugin renders maps with Cairo when the optional `pycairo` package
is available, and falls back to Pillow automatically otherwise. Installing
Cairo is not required; without it, maps render normally.

To enable it for a native install, add the system Cairo headers and the
`pycairo` Python package, then restart MMRelay:

```bash
sudo apt install build-essential libcairo2-dev pkg-config python3-dev
```

Install development headers matching the Python interpreter used by MMRelay
if it differs from the system Python.

For a virtual environment, activate it and run `pip install pycairo` (or
`uv pip install pycairo`). For pipx, use `pipx inject mmrelay pycairo`. For
`uv tool install`, reinstall while retaining the original package source,
version constraints, extras and any other `--with` requirements. For example:

```bash
# Plaintext-only installation
uv tool install --with pycairo mmrelay
# Installation with encryption support
uv tool install --with pycairo 'mmrelay[e2e]'
```

Do not replace an encrypted installation with the plaintext-only request.
The Docker image already includes Cairo and its runtime library, so no extra
steps are needed there.

### Development environment (uv)

For source changes and tests, use the committed lockfile rather than a tool
installation:

```bash
git clone https://github.com/jeremiah-k/meshtastic-matrix-relay.git
cd meshtastic-matrix-relay
uv sync --locked --extra dev --extra test --extra e2e
uv run --no-sync python -m pytest -q
```

See the [Testing Guide](dev/TESTING_GUIDE.md) for supported environments and
alternative development setups. The `e2e` extra requires a supported platform.

## Configuration

### Configuration File Locations

MMRelay uses the selected data home for configuration. By default that is
`~/.mmrelay/config.yaml` on Linux/macOS, `%LOCALAPPDATA%\mmrelay\config.yaml`
on Windows, and `/data/config.yaml` in Docker. Explicit `--config` and
`--home` / `MMRELAY_HOME` overrides change the path selection. Run `mmrelay paths`
to inspect the effective paths rather than guessing based on the working directory.

### Setting Up Your Configuration

> **Docker installs:** `make setup-prebuilt` already copied the sample config
> to `~/.mmrelay/config.yaml`. Skip `config generate` and edit that file.

MMRelay includes a built-in command to generate a sample configuration file in the recommended location:

```bash
# Generate a sample configuration file
mmrelay config generate

# Edit the generated configuration file with your preferred editor
nano ~/.mmrelay/config.yaml
```

The command checks for existing configuration before creating a sample under
the active data home. On Windows, use `mmrelay config edit` to open the active
configuration in Notepad.

### Matrix Authentication Setup

**Standard Method (v1.2+)**: Use the built-in authentication command:

```bash
# Native installation
mmrelay auth login

# Docker installation (before starting the relay)
docker compose run --rm --no-deps mmrelay mmrelay auth login
```

This interactive command will:

- Prompt for your Matrix homeserver, username, and password
- Create secure credentials and save to `~/.mmrelay/matrix/credentials.json`
- Set up encryption keys for secure communication (Linux/macOS)
- Works for regular Matrix communication on all platforms
- **Required for E2EE**: Essential for encrypted room support.
- **Secure**: Stores credentials in a dedicated credentials file instead of embedding tokens in config.yaml.

**Platform Notes**:

- **Linux/macOS**: Full E2EE support with automatic encryption
- **Windows**: Regular Matrix communication (E2EE not available due to library limitations)

For native Windows installation, including the optional packaged installer,
configuration editing, platform limitations, and plugin dependencies, see the
[Windows Guide](WINDOWS.md).

### Configuration Tips

- Review the comments in the sample configuration file for detailed explanations
- **Use `mmrelay auth login` for Matrix authentication** (required for E2EE)
- Configure your Meshtastic connection details in the config file
- For advanced setups, check the plugin configuration options
- For advanced features like message prefix customization, debug logging, and environment variable overrides, see the [Advanced Configuration Guide](ADVANCED_CONFIGURATION.md)
- For E2EE setup and troubleshooting, see the [E2EE Guide](E2EE.md)

## Running MMRelay

### Basic Usage

Start the relay with a single command:

```bash
mmrelay
```

By default, MMRelay uses `~/.mmrelay` as the home directory for all runtime data on Linux/macOS. On Windows, it uses the platform-specific application data directory (e.g., `%LOCALAPPDATA%/mmrelay`).

### Command-Line Options

Customize your setup with command-line options:

```bash
mmrelay --config /path/to/config.yaml --home /path/to/mmrelay-home
```

**Common flags:**

- `--config PATH` - Specify a custom configuration file location
- `--home PATH` - Set the home directory for all runtime data (credentials, logs, database, plugins)
- `--log-level {error,warning,info,debug}` - Set the logging verbosity
- `--version` - Show version information and exit
- `--help` - Display help message

### Data Locations

MMRelay stores all runtime data in the home directory (`~/.mmrelay` by default, or as specified with `--home` or the `MMRELAY_HOME` environment variable). This directory contains:

- `config.yaml` - Your configuration file
- `matrix/credentials.json` - Matrix authentication credentials (created by `mmrelay auth login`)
- `database/meshtastic.sqlite` - SQLite database for node information
- `logs/` - Application logs
- `matrix/store/` - E2EE encryption keys (Linux/macOS)
- `plugins/custom/` - Custom plugins
- `plugins/community/` - Community plugins

### Useful Commands

```bash
# Generate a sample configuration file
mmrelay config generate

# Validate your configuration
mmrelay config check

# Install as a systemd user service (Linux only)
mmrelay service install

# Set up Matrix E2EE authentication (for encrypted rooms)
mmrelay auth login

# Check Matrix authentication status
mmrelay auth status

# Log out and clear Matrix session data
mmrelay auth logout

# Show path configuration and diagnostics
mmrelay paths

# Diagnose path configuration and migration status
mmrelay doctor
```

## Running as a Service

### Systemd Service (Linux)

For automatic startup and management on Linux systems (native installs),
MMRelay includes a built-in command to set up a systemd user service:

Docker deployments don't need this — the container restarts automatically
through the compose `restart: unless-stopped` policy.

```bash
mmrelay service install
```

This command will:

1. Create the necessary directories (service file location and log directory)
2. Install or update the systemd user service file
3. Reload the systemd daemon
4. Check if your configuration is valid
5. Ask if you want to enable the service to start at boot
6. Ask if you want to start the service immediately
7. Show the service status if started
8. Display commands for controlling the service

### Managing the Service

After installation, you can control the service with these commands:

```bash
# Start the service
systemctl --user start mmrelay.service

# Stop the service
systemctl --user stop mmrelay.service

# Restart the service
systemctl --user restart mmrelay.service

# Check service status
systemctl --user status mmrelay.service

# View service logs
journalctl --user -u mmrelay.service

# Or watch the application log file in real-time
tail -f ~/.mmrelay/logs/mmrelay.log
```

## Kubernetes

MMRelay ships static Kubernetes manifests in `deploy/k8s/`. Copy them into your deployment repo, create a Secret that contains your `config.yaml`, then apply with `kubectl`.

Optional: use the digest overlay in `deploy/k8s/overlays/digest/` to pin a container image by SHA.

For detailed Kubernetes deployment instructions, see the [Kubernetes Guide](KUBERNETES.md).

## Development

### Contributing

Contributions are welcome! We use **Trunk** for automated code quality checks and formatting. The `trunk` launcher is committed directly to the repo, please run checks before submitting pull requests.

```bash
.trunk/trunk check --all --fix
```
