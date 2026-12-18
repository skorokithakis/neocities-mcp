# neocities-mcp

Single-file stdio MCP server for the [Neocities API](https://neocities.org/api). It exposes the API as MCP tools and adds a `publish_site` workflow for deploying an agent-built static site to a named directory, optionally with an auto-generated listing page.

## Setup

Run the script directly with [uv](https://docs.astral.sh/uv/); its PEP 723 metadata installs `mcp` and `httpx` automatically.

```sh
uv run https://raw.githubusercontent.com/skorokithakis/neocities-mcp/main/neocities_mcp.py
```

You need a Neocities API key from your site's settings. Set it as `NEOCITIES_API_KEY` in your MCP client configuration; the server exits with an error if it is missing.

Optional: set `NEOCITIES_INDEX_PATH` (for example `index.html`) to have the server generate and upload a listing page of the site's top-level directories after publishing, renaming, deleting, or creating a directory.

## MCP client config

OpenCode V2 example:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "neocities": {
        "type": "local",
        "command": ["uv", "run", "https://raw.githubusercontent.com/skorokithakis/neocities-mcp/main/neocities_mcp.py"],
        "environment": {
          "NEOCITIES_API_KEY": "{env:NEOCITIES_API_KEY}",
          "NEOCITIES_INDEX_PATH": "index.html"
        }
      }
    }
  }
}
```

For other MCP clients, use the same command with `NEOCITIES_API_KEY` set to your key (and `NEOCITIES_INDEX_PATH` if wanted, or omit it to disable the listing page).

The `main` URL runs the latest code every time the server starts. Replace `main` with a commit hash to pin a version.

Relative local paths in tool calls resolve from the server's working directory (the project directory in OpenCode), so absolute paths are safest.

## Listing page

When `NEOCITIES_INDEX_PATH` is set, the listing file is owned by the server. Manual edits to it are overwritten the next time it is rebuilt.

## Tools

- `publish_site(local_directory, name, overwrite=False)`
- `upload_files(files)`
- `create_directory(path)`
- `rename(path, new_path)`
- `delete(paths)`
- `list(path=None)`
- `download(remote_path, local_path)`
- `info(sitename=None)`

## License

MIT
