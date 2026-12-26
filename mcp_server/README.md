# Allsky MCP server

Lets an AI assistant view and change an Allsky installation using the [Model Context Protocol](https://modelcontextprotocol.io).
It runs as the Allsky owner, is started by the MCP client, and talks over stdio, so it doesn't open a network port.

## Install

It has its own Python environment so it can't affect the one Allsky uses:

```bash
cd ~/allsky/mcp_server
python3 -m venv venv
venv/bin/pip install -r requirements.txt
```

## Connect

**VS Code on the Pi** (including Remote - SSH): open the `allsky` folder, open `.vscode/mcp.json`, and click **Start**.

**From another computer**, using SSH keys (the client can't enter a password):

```json
{
	"servers": {
		"allsky": {
			"type": "stdio",
			"command": "ssh",
			"args": ["-T", "USER@PI", "~/allsky/mcp_server/venv/bin/python", "~/allsky/mcp_server/server.py"]
		}
	}
}
```

## Tools

| Purpose | Tools |
|---|---|
| View | `get_status`, `read_log`, `get_sensor_data`, `list_settings`, `list_modules`, `describe_module`, `list_backups` |
| Change | `update_settings`, `update_module`, `add_module`, `remove_module`, `reorder_modules`, `restore_backup`, `control_allsky` |

## Safety

- Tools that change something only show a preview unless they're called with `dry_run` set to `false`.
  This isn't a lock: the assistant can choose to apply a change, so review calls before approving them in your MCP client.
- Files are backed up to `config/mcp_backups` before each change. The newest 50 are kept.
- Settings are checked against `options.json` and then by `makeChanges.sh`, like in the WebUI.
- These can only be changed in the WebUI: passwords and other credentials, the camera type and model, the WebUI login,
  the developer module repository, and settings that are passed to a command line.
- There are no tools to run commands, write arbitrary files, or edit module code.
- GPIO pin arguments can't be changed, and modules that use them can't be added, unless the
  `ALLSKY_MCP_ALLOW_HARDWARE` environment variable is `1`. Wrong pins can damage hardware.
- Stopping Allsky, or disabling a module that uses GPIO pins, does **not** turn its outputs off.
  For example, a heater can stay on without its temperature cutoff. The preview warns about this.

## Test

```bash
python3 -m unittest discover -s mcp_server
```
