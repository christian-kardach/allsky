# Connect OpenCode to the Allsky MCP server

Instructions for an OpenCode agent running on **another computer**, not on the Raspberry Pi.
The goal is to add an MCP server named `allsky` to the user's global OpenCode configuration.

The MCP server is already installed on the Pi. OpenCode starts it through SSH and talks to it over stdin/stdout,
so there is no URL, no open port, and nothing to install on this computer apart from an SSH client.

| | |
|---|---|
| SSH login | `chris@allsky.local` (if that name isn't found, use `chris@192.168.1.142`) |
| Pi's SSH fingerprint (ED25519) | `SHA256:viyo+SxPgajcSWwfpYXojDie6tKixxocAyptIhvZqn4` |
| Python on the Pi | `/home/chris/allsky/mcp_server/venv/bin/python` |
| Server on the Pi | `/home/chris/allsky/mcp_server/server.py` |

## Rules

- Change only this computer's OpenCode configuration. Don't change anything on the Pi.
- Keep everything already in the configuration, including comments.
- Always include the `permissions` rules below. OpenCode allows all tools by default, and these tools control real hardware.
- Never ask the user for a password. Have them run any command that needs one in their own terminal.

## 1. Check SSH

```bash
ssh -T -o BatchMode=yes -o ConnectTimeout=10 chris@allsky.local hostname
```

If it prints `allsky`, go to step 2. Otherwise:

- **Name not found:** try `192.168.1.142`. If that works, use it everywhere below.
- **Host key verification failed:** ask the user to run `ssh chris@allsky.local` in their own terminal, and to accept
  only if the fingerprint matches the one above. Don't turn off host key checking.
- **Permission denied:** this computer needs an SSH key that the Pi accepts. Ask the user to run these in their own terminal:

  ```bash
  ssh-keygen -t ed25519            # only if they don't have a key
  ssh-copy-id chris@allsky.local   # asks for the Pi's password
  ```

  Windows doesn't have `ssh-copy-id`; the user must add their public key to `~/.ssh/authorized_keys` on the Pi.
  If the key has a passphrase, it must be loaded in `ssh-agent`.

Repeat the check until it works. Don't continue before then.

## 2. Edit the configuration

Run `opencode --version`, then edit the global configuration, which is `~/.config/opencode/opencode.jsonc`
or `opencode.json` in the same folder. Use the one that exists, or create `opencode.jsonc`. Show the user the change first.

The last matching permission rule wins, so keep these in order and put them **after** any existing rules.

### Version 2

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "allsky": {
        "type": "local",
        "command": [
          "ssh", "-T", "-o", "BatchMode=yes", "chris@allsky.local",
          "/home/chris/allsky/mcp_server/venv/bin/python",
          "/home/chris/allsky/mcp_server/server.py"
        ]
      }
    }
  },
  "permissions": [
    { "action": "allsky_*", "resource": "*", "effect": "ask" },
    { "action": "allsky_get_*", "resource": "*", "effect": "allow" },
    { "action": "allsky_list_*", "resource": "*", "effect": "allow" },
    { "action": "allsky_read_*", "resource": "*", "effect": "allow" },
    { "action": "allsky_describe_*", "resource": "*", "effect": "allow" }
  ]
}
```

### Version 1

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "allsky": {
      "type": "local",
      "enabled": true,
      "command": [
        "ssh", "-T", "-o", "BatchMode=yes", "chris@allsky.local",
        "/home/chris/allsky/mcp_server/venv/bin/python",
        "/home/chris/allsky/mcp_server/server.py"
      ]
    }
  },
  "permission": {
    "allsky_*": "ask",
    "allsky_get_*": "allow",
    "allsky_list_*": "allow",
    "allsky_read_*": "allow",
    "allsky_describe_*": "allow"
  }
}
```

`"type": "local"` is correct: OpenCode runs a local `ssh` command.

## 3. Verify

```bash
opencode mcp list
```

`allsky` should be connected. Ask the user to restart OpenCode so the tools load, then call `allsky_get_status`.
It only reads, and should report the Allsky version and that its services are active.

If it isn't connected, run this to see the error. It should wait silently for input; press Ctrl+C to stop it.

```bash
ssh -T -o BatchMode=yes chris@allsky.local /home/chris/allsky/mcp_server/venv/bin/python /home/chris/allsky/mcp_server/server.py
```

## Using the tools

- Tools that change something only preview it unless `dry_run` is `false`. Always preview first, show the user the changes
  and every warning, and apply only after they agree.
- **Stopping Allsky or disabling the `tcndewheater` module doesn't turn the dome heater off.** It stays at its last level
  without its temperature cutoff. Tell the user this before doing either.
- Use `allsky_list_backups` and `allsky_restore_backup` to undo a change to settings or modules.
