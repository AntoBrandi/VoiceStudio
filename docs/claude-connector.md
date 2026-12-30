# Claude connector — use VoiceStudio from Claude on the web

The Claude connector lets Claude on [claude.ai](https://claude.ai) use
VoiceStudio's [MCP tools](mcp.md) on your computer: list your voices, render
lines in a chosen voice and save the audio straight into a Drive folder. It is
off by default and only works while VoiceStudio is running.

claude.ai calls connectors from Anthropic's servers, not from your browser,
so VoiceStudio needs a public HTTPS address. The connector gets one from
[Tailscale Funnel](https://tailscale.com/kb/1223/funnel) and protects it with a
secret link.

## What gets published

- A **separate listener on `127.0.0.1`** (port 3960 by default) that serves
  only the MCP endpoint at `/c/<secret>/mcp`. Every other path, and a wrong
  secret, returns 404. The main backend port is never published.
- Requests are stripped of cookies, `Authorization`, the share PIN and
  `api_key`, so the connector is always a plain consumer. It can generate,
  clone, design and transcribe, like any MCP client on this machine, but
  can never reach administrator routes such as settings, deletion or
  `/system/*`.
- Every connector call counts as the MCP client id `claude-ai`. Bind that id to
  a voice under **Settings → Sharing → MCP voice bindings** to give Claude a default
  voice.
- Funnel uses port 443, 8443 or 10000, whichever has no other app on it, so a
  tailnet-only share from another app never becomes public.

Anyone who has the link can use your voices and your GPU. Treat it like a
password: **New secret link** in Settings replaces it at once, and you then
paste the new one into claude.ai.

## Setup

1. **Tailscale.** Install Tailscale and sign in (`tailscale up`). On Linux, let
   your user manage serve/funnel once: `sudo tailscale set --operator=$USER`.
   Funnel needs MagicDNS and HTTPS certificates. If they are not yet enabled
   for your tailnet, VoiceStudio shows an **Open Tailscale approval** button with
   the link Tailscale prints.
2. **Drive.** Add your Drive to rclone once with `rclone config` (for example
   as a remote named `GDrive`). In **Settings → Sharing → Claude connector**,
   enter the destination as `remote:folder`, for example
   `GDrive:LearnByDoing/Audio`, click **Save**, then **Test**. Test creates the
   folder if it is missing.
3. **Turn on** the connector and copy the link
   (`https://<machine>.<tailnet>.ts.net/c/<secret>/mcp`).
4. In claude.ai, open **Settings → Connectors → Add custom connector**, paste the
   link and leave OAuth empty.

The connector comes back on with the same link after VoiceStudio restarts.

## Tools for producing audio

| Tool | What it does |
|---|---|
| `list_voices` | Saved voice profiles with their `id`, used as `profile_id`. |
| `generate_speech_to_drive` | Renders `text` with `profile_id` (or the `claude-ai` voice binding) and uploads it to `<Drive root>/<episode>/<filename>`. It returns the Drive path, size and duration, not the audio itself. The default is 32 steps (quality). Formats: `wav` (default), `ogg` or `opus`. An existing file is an error unless you pass `overwrite: true`. |
| `list_drive_audio` | Lists the episode folders, or the files in one episode, so Claude can check what is already rendered. |

`episode` and `filename` are single names (letters, digits, spaces,
`_ - . ( ) +`, no `/` or `..`). Claude can never write outside the Drive root
you set in Settings. Each render also stays in VoiceStudio's history; if the
upload fails, the error names its `audio_id`.

### Directing a line

Both `generate_speech_to_drive` and `generate_speech` take:

| Argument | Effect |
|---|---|
| `emotion` | How to say this line, in up to 200 characters, such as `terrified, trembling voice`. The voice stays the same. VoxCPM2, CosyVoice 3 and IndexTTS2 follow it; other engines ignore it. |
| `engine` | Engine id for this call, such as `voxcpm2`. Omitted, the engine active in VoiceStudio is used. Install the engine and render once in the app first: its first use downloads the model. |
| `seed` | Another take of the same voice. Change it to vary the delivery, repeat it to reproduce a take. `generate_speech_to_drive` returns the seed it used. |

Use `emotion`, not `instruct`, on a voice made in Voice Design: there a new
`instruct` asks for a different voice.

Prefer `generate_speech_to_drive` from claude.ai: `generate_speech` returns the
whole WAV as base64, which is large for a chat.

## Settings and environment

| Variable | Effect |
|---|---|
| `OMNIVOICE_CONNECTOR_PORT` | First loopback port the connector tries (default 3960). |
| `OMNIVOICE_DRIVE_ROOT` | Drive destination (`remote:path`); overrides and locks the Settings value. |
| `OMNIVOICE_RCLONE` | Path to the rclone binary when it is not on `PATH`. |

Settings are stored in `prefs.json` (`claude_connector`) in the data directory,
including the secret, with file mode 0600. The routes behind the Settings card
are under `/api/connector/*` and need loopback or administrator access.

## Network use

Turning the connector on publishes the listener through your own Tailscale
Funnel. Uploads go only to the rclone remote you configured, using rclone's own
credentials. With no Drive destination set, nothing is uploaded, and with the
connector off nothing is published.
