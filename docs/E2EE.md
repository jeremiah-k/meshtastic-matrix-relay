# Matrix End-to-End Encryption (E2EE) Guide

MMRelay can participate in **encrypted Matrix rooms** using Matrix End-to-End
Encryption (E2EE).

> **Important**: MMRelay bridges Meshtastic and Matrix. Messages are
> **decrypted/re-encrypted at the relay** when crossing between platforms.
> "E2EE support" here means **MMRelay can join and operate in encrypted Matrix
> rooms** (like any other Matrix client), not that messages stay end-to-end
> encrypted across the entire Meshtastic <-> Matrix path.

## E2EE provider

MMRelay uses [**mindroom-nio**](https://github.com/mindroom-ai/mindroom-nio) as
its Matrix SDK with **vodozemac** (a Rust cryptographic library) for E2EE.
Vodozemac succeeds the deprecated libolm and provides precompiled wheels for
many Linux/macOS Python versions. Wheel availability depends on the interpreter
and architecture; a source build requires a Rust toolchain. See
[Requirements and platform support](#requirements-and-platform-support) for
known gaps.

MMRelay declares `mindroom-nio` as a runtime dependency, and the MEDRE
Matrix adapter uses the same provider. Do not replace it with `matrix-nio`.
The shared SDK and store layout also let a bot account move between an
MMRelay and a MEDRE installation; see
[Sharing Rooms with Other Relays](SHARED_ROOMS.md#moving-an-account-between-mmrelay-and-medre).

For encrypted sessions, MMRelay also enables mindroom-nio's rotated-device-key
recovery policy. MMRelay uses trust on first use and never grants interactive
verification trust to peer devices, so a valid peer identity rotation can
replace stale Olm keys without preserving trust that the old keys earned.

### Supported provider

Use the declared `mindroom-nio` dependency. The optional `mmrelay[e2e]`
extra installs its E2EE dependencies on supported platforms. **Do not
install both `mindroom-nio` and `matrix-nio`** in the same environment:
they provide the `nio` import namespace and will conflict. Existing
installations with both should be repaired using a clean environment and a
backup of the Matrix store, not by changing the provider under a running
relay.

## Index

- [E2EE provider](#e2ee-provider)
- [What E2EE means in MMRelay](#what-e2ee-means-in-mmrelay)
- [How MMRelay handles encrypted rooms](#how-mmrelay-handles-encrypted-rooms)
- [Security considerations](#security-considerations)
- [Requirements and platform support](#requirements-and-platform-support)
- [Quick start](#quick-start)
- [The `auth login` command](#the-auth-login-command)
- [File locations](#file-locations)
- [Device verification status](#device-verification-status)
- [Troubleshooting](#troubleshooting)
- [Upgrading existing E2EE stores](#upgrading-existing-e2ee-stores)
- [Technical details](#technical-details)

## What E2EE means in MMRelay

When E2EE is enabled:

- Messages from Meshtastic are encrypted before being sent to encrypted Matrix
  rooms
- Encrypted messages from Matrix are decrypted before being relayed to
  Meshtastic
- MMRelay maintains its own device identity and encryption keys
- Encrypted and unencrypted rooms can run side by side in the same relay

### What this means

- On the **Matrix side**, messages are encrypted using the Matrix Olm/Megolm
  protocol between MMRelay and other Matrix clients in the room.
- MMRelay behaves like a normal Matrix client in encrypted rooms: it stores
  keys, requests keys when needed, and decrypts/encrypts messages as needed.

### What this does not mean

- It does **not** provide end-to-end encryption from a Meshtastic device all
  the way to a Matrix user.

### Security implications

- MMRelay decrypts and re-encrypts at the bridge boundary, so the relay host
  and OS account running MMRelay are part of your trusted computing base.
- Combining Meshtastic and Matrix can expand your attack surface; apply each
  platform's security practices.

See [Security considerations](#security-considerations) for details.

## How MMRelay handles encrypted rooms

### Room encryption detection

MMRelay automatically detects room encryption status:

- **Encrypted rooms**: outgoing messages are encrypted before send
- **Unencrypted rooms**: messages are sent as plaintext
- **Mixed environments**: each room is handled based on its own state

### Device and key lifecycle

MMRelay manages encryption devices automatically:

- Keeps a consistent device ID across restarts
- Stores encryption keys in `~/.mmrelay/matrix/store/`
- Uploads encryption keys when needed
- Attempts to create or reuse a bot-scoped cross-signing identity and sign
  MMRelay's own device when the active provider supports it
- Reuses the persisted cross-signing identity across restarts after a successful
  bootstrap; unsupported providers and bootstrap failures are logged and remain
  non-fatal
- Uses `ignore_unverified_devices=True` for reliable room operation
- Requests missing room keys when an event cannot be decrypted, through a
  bounded per-client scheduler (see
  [Missing-key recovery](#missing-key-recovery))

### Missing-key recovery

When an encrypted event cannot be decrypted, MMRelay schedules a room-key
request through a bounded, per-client scheduler instead of blocking the event
stream on key-request HTTP:

- At most four key requests run concurrently; at most 32 sessions wait in the
  queue, and overflow is dropped with a rate-limited warning.
- At most 32 outstanding key requests are admitted across the SDK's persistent
  registry; while the registry is at that cap, new and queued recoveries are
  dropped with a rate-limited warning instead of growing it further.
- Each recovery run gets at most three attempts, about ten seconds each, with
  transient transport failures retried inside that budget under one
  transaction id per run; a later decryption failure starts a fresh run with
  a fresh transaction id.
- Requests are deduplicated per room and session against the SDK's own
  outstanding-request registry. A request already pending — including one
  left over from a previous process — is a no-op: MMRelay does not wait on
  it, resend it, expire it, or mutate SDK queues. A session that stays
  pending is reported through a rate-limited diagnostic for operator
  investigation instead of an automatic replay.
- Recovery work is drained when the Matrix client closes, before the crypto
  store is released, so shutdown still releases the store.

A successful key request does not decrypt or re-deliver events that already
failed; MMRelay does not replay them. Only an event that arrives after the key
is stored can decrypt. Logs carry room and event identifiers only — never
session ids, keys, or message content.

### Message flow

1. **Outgoing (Meshtastic -> Matrix)**
   - MMRelay receives a message from Meshtastic
   - Checks whether the target Matrix room is encrypted
   - Encrypts if needed, then sends to Matrix
2. **Incoming (Matrix -> Meshtastic)**
   - MMRelay receives a Matrix message (encrypted or plaintext)
   - If encrypted and key is missing, MMRelay requests the key; the failed
     event itself is not replayed
   - Once the key is stored, a later event decrypts on the next sync pass and
     is forwarded to Meshtastic

## Security considerations

### Trust model

MMRelay bridges Meshtastic and Matrix:

- Meshtastic -> Matrix: MMRelay reads the Meshtastic payload (as provided by
  the connected node) and then sends an encrypted Matrix event (for encrypted
  rooms)
- Matrix -> Meshtastic: MMRelay decrypts Matrix events (for encrypted rooms)
  and then emits a Meshtastic message via the connected node

### Meshtastic encryption is separate

Meshtastic link/channel encryption (and its limitations) are independent of
Matrix E2EE.

- MMRelay does not change Meshtastic encryption behavior; it connects to a node
  and uses whatever channels/keys that node is configured with.
- If your threat model includes channel key leakage, a compromised node/app, or
  insecure distribution of channel keys, MMRelay cannot fix that (and may
  expand your attack surface by adding another host that must be protected).

### Credentials and key storage

The Matrix credentials and encryption keys are equivalent to any other Matrix
client session:

- `~/.mmrelay/matrix/credentials.json` - Matrix login credentials (access
  token, device ID)
- `~/.mmrelay/matrix/store/` - Matrix encryption keys for this session
- `~/.mmrelay/matrix/store/<user_id>_cross_signing.json` - mindroom-nio's
  cross-signing sidecar (the Matrix user ID is sanitized into one filename)

Back up the credentials, E2EE store, and cross-signing sidecar together. If the
sidecar is lost while Matrix still has the account's public cross-signing
identity, MMRelay refuses to generate a replacement during unattended startup.
Restore the complete backup when possible. If it cannot be restored, an explicit
password-authenticated `mmrelay auth login --reset-cross-signing` can replace the
identity without first logging out or deleting the working device session.

### Recommendations

- Limit access to `~/.mmrelay/` to the OS user running MMRelay
- If credentials/store are compromised, log out the device on your Matrix
  server and run `mmrelay auth login` again
- Treat this relay host as a high-trust system in your deployment model

## Requirements and platform support

- **Python 3.12 or higher**
- **Linux or macOS** (E2EE is not supported on Windows due to library
  limitations)
- **MMRelay v1.2+** with E2EE support:

```bash
pipx install 'mmrelay[e2e]'
```

The `mmrelay[e2e]` extra installs **mindroom-nio[e2e]** which includes the
**vodozemac** crypto backend. Precompiled wheels are available for many
Linux/macOS Python versions, but not every version/architecture: for example,
the locked vodozemac 0.10.0 has **no macOS Python 3.15 wheel**. A source build
requires a working Rust toolchain. Use Python 3.12–3.14 with a compatible
wheel if you need a no-build macOS E2EE installation.

### Windows limitation

**E2EE is not available on Windows** due to technical limitations with required
cryptographic libraries. Vodozemac and the legacy python-olm backend both
depend on native libraries that are not straightforward to install on Windows.

Windows users can still use MMRelay for regular (unencrypted) Matrix
communication.

## Quick start

### 1. Install E2EE support

```bash
pipx install 'mmrelay[e2e]'

# Or using pip
pip install 'mmrelay[e2e]'
```

This installs **mindroom-nio** with the **vodozemac** crypto backend as the
default E2EE provider.

### 2. Enable E2EE in config

Add E2EE settings to `~/.mmrelay/config.yaml`:

```yaml
matrix:
  homeserver: https://your-matrix-server.org

  e2ee:
    enabled: true
    # Optional: defaults to ~/.mmrelay/matrix/store
    # store_path: ~/.mmrelay/matrix/store
```

### 3. Authenticate

```bash
mmrelay auth login
```

This interactive command accepts a bare homeserver name or URL and a username
localpart or full Matrix ID, prompts for a password, then
creates persistent credentials and initializes the E2EE key store.

### 4. Start MMRelay

```bash
mmrelay
```

MMRelay will encrypt for encrypted rooms and decrypt incoming encrypted events.
The first encrypted message from a newly seen device may briefly fail to decrypt
until key exchange completes on a subsequent sync.

## The `auth login` command

`mmrelay auth login` is the recommended Matrix authentication flow and supports
E2EE setup end to end.

### What it does

1. Prompts for Matrix homeserver, username, and password
2. Creates a Matrix session with encryption enabled
3. Generates/uses a persistent device ID for MMRelay
4. Stores credentials at `~/.mmrelay/matrix/credentials.json`
5. Initializes key storage at `~/.mmrelay/matrix/store/`
6. Attempts to create or reuse a cross-signing identity and self-sign the
   MMRelay device when supported

When existing credentials belong to the same account, login reuses their device
ID. This allows `mmrelay auth login --reset-cross-signing` to repair a lost
cross-signing sidecar without running `auth logout` or deleting the E2EE store.
The reset replaces the account's server-side master and self-signing keys, so
other Matrix clients may require identity verification again. Prefer restoring a
complete backup when one is available.

Cross-signing is best-effort: login still succeeds if the provider does not
support it or the homeserver rejects bootstrap, but clients enforcing
cross-signing may withhold encrypted room keys until the issue is resolved.

The password is used only during login and, when required by the homeserver,
for the one-time cross-signing upload. It is not written to `credentials.json`.

For a native OAuth session, `mmrelay auth login --oauth` initializes the configured
E2EE store and attempts the same own-device signing without a password. A saved
OAuth session can be reused to retry signing; it is not replaced by another login.

If the signing sidecar is missing but the server already has an identity, restore
a backup or explicitly request `mmrelay auth login --oauth --reset-cross-signing`.

The reset can require browser approval and retains the current OAuth device and
encryption store. It replaces the account signing identity, so other clients may
need to trust the account again. See [native OAuth setup](MATRIX_OAUTH.md).

### Example session

```bash
$ mmrelay auth login
Matrix Bot Login for E2EE
=========================
Matrix homeserver (e.g., https://matrix.org): https://matrix.example.org
Matrix username (localpart or full user ID, e.g., bot or @bot:example.com): @mmrelay-bot:matrix.example.org
Matrix password: [password hidden]

Login successful!
Device ID: MMRELAY_ABC123DEF
Credentials saved to ~/.mmrelay/matrix/credentials.json
E2EE store initialized at ~/.mmrelay/matrix/store/

You can now start MMRelay with: mmrelay
```

### Logging out

To revoke the saved Matrix session while retaining encryption keys:

```bash
mmrelay auth logout
```

Stop the relay first. Logout uses the saved session without requesting a password,
revokes that session, and removes credentials after server confirmation. OAuth
revokes its refresh credentials; password sessions use the saved access token.
Encryption stores and the account signing sidecar are retained for both methods,
so switching authentication methods does not require replacing the account's
cross-signing identity. Server failures retain credentials for retry. Other account
sessions are unaffected.

For password sessions, `mmrelay auth logout --password` explicitly requests optional
password verification. The flag prompts securely. Ordinary logout needs only the
existing session and confirmation (or `--yes` for automation).

## File locations

### Configuration and state

- **Main config**: `~/.mmrelay/config.yaml`
- **Matrix credentials**: `~/.mmrelay/matrix/credentials.json`
- **Encryption store**: `~/.mmrelay/matrix/store/`

### `credentials.json` format

```json
{
  "homeserver": "https://your-matrix-server.org",
  "user_id": "@your-bot:your-matrix-server.org",
  "access_token": "your_access_token_here",
  "device_id": "MMRELAY_DEVICE_ID"
}
```

Keep this file secure; it contains Matrix session credentials.

## Device verification status

With MMRelay's supported mindroom-nio provider and E2EE enabled, MMRelay
makes a best-effort attempt to create or reuse a minimal cross-signing identity
for the bot account and sign its own device. A successful bootstrap establishes
the Matrix signing relationship expected by signed-device clients: the master
key signs the self-signing key, and the self-signing key signs the device.

MMRelay then queries the homeserver and verifies that exact chain against the
persisted local identity instead of trusting only the provider's sidecar state.

If an existing device has lost only its self-signing signature, MMRelay can
re-publish that signature without rotating the master or self-signing keys.

For an already-signed device, MMRelay also re-publishes the same device signature
at startup. This is idempotent and gives the homeserver another device-list
notification so remote homeservers and Matrix clients can refresh stale
cross-signing caches. Other clients may still show identity-trust warnings until
they verify or trust the bot account's master key.

When the provider does not expose bot cross-signing, or when bootstrap fails,
MMRelay logs a warning and continues running. Clients that enforce cross-signing
may withhold encrypted room keys until the identity is successfully established.

The implementation is deliberately limited to the Matrix client identity used by MMRelay:

- the configured Matrix bot account gets a Matrix master key and self-signing key;
- MMRelay signs only that account's current Matrix client device;
- MMRelay does **not** verify other Matrix users or their devices;
- it does not sign Meshtastic nodes or link Matrix and Meshtastic identities;
- no cross-platform identity or verification protocol is added;
- no emoji/QR verification flow is added;
- no server-side key backup or secret-storage recovery is added.

If a homeserver requires password-based user-interactive authentication for the
first cross-signing upload, run `mmrelay auth login` once. OAuth sessions use the
server's supported browser approval instead, through an explicit interactive
reset. Normal service startup cannot complete an interactive challenge.

If you see **"Not encrypted"** for MMRelay messages in an encrypted room, treat
that as a real issue (usually configuration/version related) and troubleshoot.

## Troubleshooting

### "E2EE features not available on Windows"

**Problem**: E2EE features do not work on Windows.

**Explanation**: E2EE requires native cryptographic libraries (vodozemac for
mindroom-nio). Both vodozemac and the legacy python-olm have native
dependencies that are difficult to install on Windows.

**What to do**:

- Use Linux or macOS for E2EE
- On Windows, use MMRelay for regular Matrix communication

### "No E2EE dependencies found"

Install E2EE dependencies (Linux/macOS):

```bash
pipx install 'mmrelay[e2e]'

# Or using pip
pip install 'mmrelay[e2e]'
```

This installs mindroom-nio with the vodozemac crypto backend. A compatible
precompiled wheel avoids native build tooling; otherwise, installing
vodozemac from source requires Rust. See
[Requirements and platform support](#requirements-and-platform-support).

If running from a local checkout:

```bash
pip install -e '.[e2e]'
```

> **Warning**: Do not install both mindroom-nio and matrix-nio in the same
> environment. They both provide the `nio` namespace and will conflict.

### "Failed to decrypt event" in logs

**Problem**: You see `ERROR Matrix: Failed to decrypt event...`.

**Explanation**: MMRelay could not decrypt the event with the keys currently available.
This can happen when required room keys are unavailable, session data is stale, or
key sharing has not completed.

**What to do**:

- Check subsequent logs for key-request activity; MMRelay requests missing keys
  automatically through the bounded scheduler (see
  [Missing-key recovery](#missing-key-recovery))
- Let sync complete, then verify whether a newly arriving event decrypts; the
  failed event itself is not replayed
- If the session is invalid, authenticate again; this retains local encryption keys:

```bash
mmrelay auth logout
mmrelay auth login
```

### "Refusing to send message to room" in logs

**Problem**: You see `Refusing to send message to room <room ID>: <reason>` and
the message is not delivered. The same line is logged for plugin sends (for
example a command reply or a map or telemetry fallback notice, which is then
suppressed).

**Explanation**: Before every ordinary Matrix send, MMRelay proves the room's
encryption state. When that proof fails, nothing is sent — no plaintext can
leak into an unconfirmed room — and the relay logs one line with a stable,
content-free `reason`. This is runtime evidence about the room state or the
E2EE environment, not a configuration error. A room the client does not hold
yet (for example one joined before the first sync response) is proven by the
same typed state read: a same-room `404` with `M_NOT_FOUND` proves plaintext,
and a typed 2xx `m.room.encryption` response proves encryption (still
requiring working E2EE).

**What to do** (by `reason`):

- `e2ee_unavailable` — the room is encrypted but Matrix E2EE is not working in
  this environment. Install the `mmrelay[e2e]` extra (see
  [Requirements and platform support](#requirements-and-platform-support)),
  confirm no conflicting `matrix-nio` installation
  ([Supported provider](#supported-provider)), and verify the configured
  provider starts. On Windows, send to unencrypted rooms instead.
- `unknown_state` — the client holds a room object whose cached encryption
  flag is not a boolean. Let a sync cycle finish and send again.
- `unconfirmable_state` — the homeserver state read timed out, failed at
  transport, or answered with a transient 429/5xx. The send loop retries that
  proof within its bounded retry budget (honoring a server cooldown that fits
  the cap and stopping when it does not). Check homeserver reachability and
  retry when it answers normally.
- `plaintext_unproven` — the server answered the state read, but the response
  could not prove the room's encryption state (neither a typed plaintext 404
  nor a typed encrypted proof). Check that the relay account can still read
  the room's state (membership and permissions) and that no proxy or gateway
  is rewriting responses.
- `inactive_client` — the send used a client instance that is no longer the
  active one, typically during a restart or relogin. Retry once the relay has
  settled.

Refused sends are not queued for later delivery. A refusal after an earlier
attempt of the same send (for example a send that timed out and then failed the
state proof on retry) does not prove the earlier attempt was not delivered:
check whether the message reached the room before resending. Mesh Beacon
announcements are the exception to the queueing rule — a refused announcement
stays pending and is attempted again when a matching beacon arrives, reusing
its saved transaction id so a request that already landed is deduplicated.

### "Matrix sync poll failed" in logs

**Problem**: You see `Matrix sync poll failed (status=..., errcode=...);
retrying in N seconds` and Matrix syncing pauses.

**Explanation**: The homeserver answered a sync poll with an error, often a
rate limit (`M_LIMIT_EXCEEDED` with a server delay). MMRelay surfaces that
returned error to its supervisor, keeps the saved credentials — a failed poll
is not lost authentication, and no re-authentication is attempted — and waits
out the server's cooldown (never shorter than five seconds) before resuming
polling. The wait is interruptible: shutdown remains responsive throughout. A
very large but valid cooldown is honored as written, so a broken or hostile
homeserver can keep Matrix syncing paused until a poll succeeds or the relay
is stopped; the log names the honored delay.

**What to do**:

- For `status=429`, wait for the named cooldown; the relay resumes by itself.
- For `status=503` or repeated failures, check homeserver health. The relay
  keeps retrying on the server's stated cadence and does not remove
  credentials.
- Readiness note: MMRelay's ready file reports startup and queue health, not
  live Matrix reachability. Transient sync-poll failures — including a 429
  cooldown — do not delay readiness once startup and queue prerequisites
  complete: the ready file is published before the first cooldown wait, and
  once published, later poll failures do not revoke it. Shutdown and
  non-transient startup failures still gate publication. Monitor Matrix
  polling separately if your supervision depends on the ready file.

### "Encrypted by a device not verified by its owner" in Element

This Element warning means the sending device is not currently linked to the
sender's Matrix cross-signing identity through a valid self-signing signature.
It is different from a warning that the sender's overall identity is merely
untrusted.

With the supported mindroom-nio provider, MMRelay now checks the server-visible
master -> self-signing -> current-device chain after bootstrap. If the provider's
local sidecar says the device is already signed but the homeserver is missing the
device signature, MMRelay re-publishes the signature and verifies it again. It
never repairs this condition by replacing a mismatched master or self-signing
key.

After upgrading, restart MMRelay and look for a server-visible confirmation such
as:

```text
INFO Matrix: Confirmed server-visible Matrix self-signing for device YOUR_DEVICE_ID
```

If MMRelay had to restore a missing device signature, it also logs:

```text
INFO Matrix: Repaired server-visible Matrix self-signing for device YOUR_DEVICE_ID
```

If the warning remains in another Matrix client after MMRelay has confirmed the
server-visible chain, allow that client's homeserver/device-list cache to refresh
and send a new message. A persistent warning at that point is likely outside the
local MMRelay identity state and should be investigated as a homeserver/federation
device-list propagation issue rather than by deleting the MMRelay cross-signing
sidecar.

### "Could not self-verify Matrix device" in logs

Use the warning details to choose the recovery path:

- If the homeserver requests password-based user-interactive authentication,
  run `mmrelay auth login` again so MMRelay can retry the upload with the bot
  password.
- If the active Matrix provider does not support automatic cross-signing, use
  the supported `mindroom-nio[e2e]` provider and remove conflicting `matrix-nio`
  installations before retrying.
- If the homeserver rejects the cross-signing upload for another reason, review
  the accompanying server error or policy; repeatedly running `auth login` does
  not bypass a server-side rejection.
- If Matrix already has a master key but the local sidecar is missing, restore
  the complete E2EE store/sidecar backup when possible. If recovery is impossible,
  stop MMRelay and run `mmrelay auth login --reset-cross-signing`. This reuses the
  saved device ID when the account matches and does not require `auth logout`, but
  it replaces the server identity and other clients may require verification
  again. Enable `matrix.e2ee.enabled` before using the reset flag; login rejects
  cross-signing reset when E2EE is disabled. MMRelay still refuses to replace the
  identity during ordinary startup.

Do not delete only the cross-signing sidecar: it contains the private master and
self-signing seeds, and rotating them independently can invalidate the account's
existing signatures.

### Verify startup state

Look for logs like:

```bash
INFO Matrix: Found credentials at ~/.mmrelay/matrix/credentials.json
INFO Matrix: Using device ID: YOUR_DEVICE_ID
INFO Matrix: Setting up End-to-End Encryption...
INFO Matrix: Encryption keys uploaded successfully
# First successful bootstrap:
INFO Matrix: Created Matrix cross-signing identity and self-verified device YOUR_DEVICE_ID
# Or when reusing an existing identity for this device:
INFO Matrix: Self-verified Matrix device YOUR_DEVICE_ID with the existing cross-signing identity
# Subsequent starts may log at DEBUG that the device is already self-verified.
INFO Matrix: Performing initial sync to initialize rooms...
INFO Matrix: Initial sync completed. Found X rooms.
```

## Upgrading existing E2EE stores

Preserve the Matrix credentials and **entire** E2EE store when upgrading from
1.4.1. Stop the old process before copying or restoring that data, and do not
reset the Matrix device just to resolve an SDK upgrade failure. Mixed encrypted
and unencrypted rooms remain supported. The current switch is
`matrix.e2ee.enabled`; configurations from older releases may still carry the
legacy `matrix.encryption.enabled` key, and either key set to `true` enables
E2EE. To disable encrypted-room support, set `matrix.e2ee.enabled: false` and
remove any legacy `matrix.encryption.enabled` block rather than leaving it
`true`.

Follow the [1.5 upgrade checklist](UPGRADING_1.5.md) for backup and rollback
instructions. Store migration is not a guarantee that a downgraded SDK can
read a store touched by a newer version.

## Technical details

### Implementation

- Uses **mindroom-nio** with the **vodozemac** crypto backend.
- Preserves the Matrix **Olm/Megolm** protocols; cryptographic provider
  selection and device/store recovery remain SDK-dependent.
- Loads E2EE store before sync operations
- Uses automatic key management with `ignore_unverified_devices=True`
- Uses mindroom-nio's bot-scoped `ensure_cross_signing()` producer flow
- Provider detection and capability reporting via `mmrelay.matrix.compat`

### Performance impact

E2EE overhead is generally small:

- Slightly longer startup due to key sync
- Negligible per-message encryption/decryption latency
- Small memory increase for key material
- Additional sync traffic for key management
