# err-forward
ErrBot plugin for forwarding messages

At this moment, it publish the command in a Slack channel where other bots can read and execute it. There is no prevention for several bots trying to execute the same command (no blocking).

Installation:

Go to the plugins dir of your errbot installation and clone this repo:

`git clone https://github.com/fernand0/err-forward`

You'll need the Slack credentials.
Credentials for Slack are stored in the file ~/.rssSlack and there is only a field with the `api-key`:

    [Slack]
    api-key:your-api-key

The channel used for communication is a bot config, for example:

    {'channel': 'general'}

All the bots must write and read on the same channel.

### Key requests

If a peer's `Hello!` / `KeyAnnounce` message is missing or its key changes, `ErrForward` automatically posts a `KeyRequest` message (rate-limited per target by `key_request_cooldown_sec`, default `300` seconds) to the common channel. Administrators can also trigger a targeted or broadcast request manually:

    !request_key [bot_id]

Bots respond with a signed `KeyAnnounce` (including `prev_sig` when `previous_priv_key_path` is configured), subject to the same `key_request_cooldown_sec` throttle. Received announcements still strictly follow `security_level` (`strict`, `enrollment`, or `permissive`).

If you want a more detailed description of the main ideas you can read [A (non intelligent) chatbot multi-interface and distributed as a personal information manager.](https://dev.to/fernand0/a-non-intelligent-chatbot-multi-interface-and-distributed-as-a-personal-information-manager-5b2h) and of, course, do not hesitate to ask.

**TODO:** Double forward does not work: `,fw !fw *status `
