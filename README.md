# err-forward
ErrBot plugin for forwarding messages

At this moment, it publish the command in a Slack channel where other bots can read and execute it. There is no prevention for several bots trying to execute the same command (no blocking).

Installation:

Go to the plugins dir of your errbot installation and clone this repo:

```
git clone https://github.com/fernand0/err-forward
```

You'll need the Slack credentials.
Credentials for Slack are stored in the file ~/.rssSlack and there is only a field with the `api-key`:

```
[Slack]
api-key:your-api-key
```

The channel used for communication is a bot config, for example:

```json
{'channel': 'general'}
```

## Configuration

The plugin reads its configuration from Errbot’s plugin config (YAML/INI). You only need to specify the keys you want to set or change—omitted keys keep their current values (when already configured) or fall back to template defaults:

```text
!plugin config ErrForward {'security_level': 'enrollment'}
```

The available keys are:

| Key | Description | Example |
|-----|-------------|---------|
| `channel` | Slack (or other social) channel name used for publishing and listening. | `general` |
| `module` | Backend module that talks to the social platform. | `moduleSlack` |
| `id_post_override` | (Optional) Name of the field that stores the post identifier for deletions. Leave empty to use defaults (`ts` for Slack, `id` for Gitter, etc.). | `ts` |
| `user_name` | (Optional) Bot’s user name embedded in outgoing JSON. If empty, the OS user name is used. | `errbot-bot` |
| `user_host` | (Optional) Bot’s host label embedded in outgoing JSON. If empty, the machine hostname is used. | `my-host` |
| `bot_id` | (Optional) Stable identifier used in signed messages and key filenames. If empty, an opaque `ef-<uuid>` identifier is generated and persisted in Errbot’s data directory. | `ef-7f6e1d8b2f3c4a0f9b4a1d2c8e6f1023` |
| `priv_key_path` | (Optional) PEM file containing the bot’s Ed25519 private key. | `/home/errbot/.errbot/bot1_key.pem` |
| `previous_priv_key_path` | (Optional) PEM file containing the previous Ed25519 private key during rotation. Its signature is included in the replacement key announcement. | `/home/errbot/.errbot/bot1_previous_key.pem` |
| `forward_permissions` | Commands permitted for each trusted signed peer bot. Unknown peers and unlisted commands are denied. | `{'bot1': ['status', 'health']}` |
| `forward_proxy_identity` | (Optional) Backend-shaped identity used as `frm` for forwarded commands. If omitted, one is derived from the receiver bot's own identifier (`bot_identifier`), falling back to `errforward`. | `errforward!~errforward@*` |
| `security_level` | Security preset (defaults to `strict`): `strict` requires preloaded peer keys and command permissions; `enrollment` stores unknown keys as untrusted candidates for admin approval; `permissive` accepts key replacement and bypasses command allowlists. | `strict` |
| `announce_ip` | (Optional) Include the bot's outbound IP in the startup announcement. Disabled by default. | `false` |
| `replay_window_sec` | (Optional) Maximum age in seconds accepted for forwarded `Cmd` envelopes. Expired own `Cmd` posts are cleaned up by the sender. | `300` |
| `reply_replay_window_sec` | (Optional) Maximum age in seconds accepted for forwarded `Rep` reply envelopes. | `3600` |

All the bots must write and read on the same channel.

## Authentication keys

Forwarded commands are signed with an Ed25519 private key. If `priv_key_path`
does not exist, ErrForward generates the key automatically when the plugin is
activated and stores it with permissions restricted to the owner. The default
filename is `<bot_id>_key.pem`. When no `bot_id` is configured, ErrForward
generates and persists an opaque identifier in `errforward_bot_id`, then uses
that identifier for the key filename.
The default location is Errbot’s `BOT_DATA_DIR`, then `~/.errbot`, and finally
the plugin directory.

To generate a key explicitly, run:

```bash
python - <<'PY'
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

key = ed25519.Ed25519PrivateKey.generate()
with open("/home/errbot/.errbot/bot1_key.pem", "wb") as file:
    file.write(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ))
PY
chmod 600 /home/errbot/.errbot/bot1_key.pem
```

Keep the private key secret. The corresponding public key is announced by the
bot so that peers can verify signed commands.

With `security_level: enrollment`, administrators can review discovered keys with
the admin-only commands `!peer_candidates` and approve a candidate using
`!approve_peer <sender> <fingerprint>`. Approved keys are stored in
`peer_keys.json` (and pending candidates in `peer_key_candidates.json`) inside
the plugin directory; candidates remain untrusted until approval. A replacement
key for an existing peer must be approved with
`!rotate_peer <sender> <fingerprint>`.

### Rotating an approved peer key

The rotation workflow is deliberately two-step: the peer proves
possession of both keys, and an administrator confirms the replacement by its
fingerprint.

1. On the peer being rotated, keep its current private key available as the
   `previous_priv_key_path`, and configure a new `priv_key_path`. For example:

   ```text
   !plugin config ErrForward {
       'security_level': 'enrollment',
       'priv_key_path': '/home/errbot/.errbot/bot2_new_key.pem',
       'previous_priv_key_path': '/home/errbot/.errbot/bot2_key.pem'
   }
   ```

   The replacement `KeyAnnounce` is signed by the new key (`sig`) and the
   previously approved key (`prev_sig`). Do not delete or replace the old key
   until the announcement has been published.
2. On the receiving bot, run the admin-only command
   `!peer_candidates` and copy the replacement key's fingerprint.
3. Approve the candidate with:

   ```text
   !rotate_peer <sender> <fingerprint>
   ```

   The command checks that the fingerprint matches the candidate and that
   `prev_sig` verifies with the currently approved key before replacing the
   entry in `peer_keys.json`.
4. Remove `previous_priv_key_path` from the rotating peer's configuration and
   keep the new private key protected with owner-only permissions.

If a peer has lost its previous private key (and therefore cannot sign a
rotation announcement with `prev_sig`), `!rotate_peer` and `!approve_peer` will
both refuse to replace the existing key. To re-enroll that peer, remove its
`<sender>` entry from `peer_keys.json` (and any stale entry in
`peer_key_candidates.json`) in the plugin directory, have the peer publish a
new key announcement, and approve it with `!approve_peer <sender> <fingerprint>`
(or update its public key directly in `peer_keys.json` when running with
`security_level: strict`).

If you want a more detailed description of the main ideas you can read [A (non intelligent) chatbot multi-interface and distributed as a personal information manager.](https://dev.to/fernand0/a-non-intelligent-chatbot-multi-interface-and-distributed-as-a-personal-information-manager-5b2h) and of, course, do not hesitate to ask.

Chained/double forwarding is supported (e.g., `,fw !fw *status`).