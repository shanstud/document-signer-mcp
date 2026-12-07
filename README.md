# Document Signer MCP — the local-first PDF toolkit for Claude

<!-- mcp-name: io.github.shanstud/document-signer -->

**Sign, fill, merge and split PDFs by just asking your AI assistant — no Docusign account, no envelopes, no subscription.** Document Signer is an MCP server (connector) for Claude and other MCP-compatible assistants. It is the connector version of [Document Signer](https://shanstud.github.io/document-signer/), the free in-browser PDF signer, and the companion to the [Document Signer skill](https://github.com/shanstud/document-signer-skill).

Free and open source (MIT).

![Claude using the Document Signer connector](docs/demo.gif)

## Install first: one click (Claude Desktop)

Download **document-signer.mcpb** from the [latest release](https://github.com/shanstud/document-signer-mcp/releases) and open it — Claude Desktop installs Document Signer as an extension. No Python setup: the bundle uses the `uv` runtime, and dependencies are installed automatically on first run.

Then just ask: *"Sign contract.pdf where it says 'Signature:', with my name, and add today's date."*

## Local vs Hosted — the honest difference

There are two ways to run this server, and they are **not** the same on privacy. Pick knowingly:

|  | **Local** (Claude Desktop .mcpb, stdio, Docker) | **Hosted connector** (cloud, e.g. Claude.ai custom connector) — **experimental, single-owner demo** |
| --- | --- | --- |
| Where files are processed | On your own computer | On the server hosting the connector |
| Do files leave your device? | **No — 100% private** | Yes — they are processed on that server |
| Install | One-click .mcpb | Zero install — just connect |
| Getting results back | Files written next to your originals | Tool results include a download link for the finished file |
| File retention | Your files, your disk | Uploads and results auto-delete within 1 hour |
| Best for | The original Document Signer promise: *your document never leaves your device* | The owner's own testing of the hosted workflow |

**About the hosted connector, plainly:** it is an **experimental, single-owner demo**, not a public multi-user service. The files and download links on it are for the owner's own testing, there is no per-user isolation yet, and its access key is private — it must not be shared. A background sweep deletes uploads, download copies and generated outputs after 1 hour, whether or not anyone is using it.

One honest qualification for the local mode: PDF processing happens on your machine. What you type to your AI assistant is handled by your AI provider as usual.

## Tools

| Tool | What it does |
| --- | --- |
| `sign_pdf` | Places a signature (typed name or signature image) on a PDF page, with optional date stamp. Never overwrites the original. Supports **anchor placement**: give the label printed on the page (e.g. `anchor="Signature:"`) and the signature is placed right beside it, on the line — no coordinates to guess. If the anchor text isn't on the page, the tool errors instead of misplacing the signature. If the anchor appears **more than once**, the tool refuses to guess and lists every match — pick one with `anchor_index` (1-based), nudge it with `offset_x` / `offset_y`, preview everything with `dry_run=true` (writes nothing), or sign several places in one call with `placements` (a JSON list of page/anchor/anchor_index/offsets). |
| `list_form_fields` | Lists a PDF's fillable form fields (standard AcroForm): name, type (text / checkbox / radio / choice) and current value. Flat or scanned PDFs are honestly reported as having no fillable fields. |
| `fill_form` | Fills form fields from a JSON object (`{"Full name": "Alex Example", "Agree": true}`) and writes the filled copy (default output: `<name>-filled.pdf`). An unknown field name is an error that lists the real fields — nothing is written. In hosted mode the result carries a download link, like the other tools. |
| `merge_pdfs` | Combines several PDFs into one, in order. |
| `split_pdf` | Extracts a page range (`"1-3,5"`) or splits every page into its own file. |
| `pdf_info` | Reports page count, encryption status and page sizes. |

**Safety built in:** the `sign_pdf` tool instructs the assistant to confirm the document, the signer and the placement with you before signing, and refuses to overwrite the original file. Encrypted PDFs are not supported.

**File-safety rules (all modes):** outputs are always new files — the tools refuse to overwrite the input (by path or hard link) and refuse to overwrite any existing output file; pick a fresh output name instead.

**Honest limits:** signing a PDF that already carries a certified digital signature will invalidate that signature. This tool places a *visual* signature, like signing a printed page. It is not a certified digital signature and provides no identity verification or audit trail. If your situation legally requires those, use a full e-signature service.

## Quick start (local — Claude Desktop, Claude Code, Cursor, VS Code…)

```bash
git clone https://github.com/shanstud/document-signer-mcp
cd document-signer-mcp
pip install -r requirements.txt
```

**Claude Desktop** — add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "document-signer": {
      "command": "python3",
      "args": ["/path/to/document-signer-mcp/server.py"]
    }
  }
}
```

**Claude Code:**

```bash
claude mcp add document-signer -- python3 /path/to/document-signer-mcp/server.py
```

**Cursor** — add to `.cursor/mcp.json` (project) or `~/.cursor/mcp.json` (global):

```json
{
  "mcpServers": {
    "document-signer": {
      "command": "python3",
      "args": ["/path/to/document-signer-mcp/server.py"]
    }
  }
}
```

**VS Code** — the same `command` / `args` pair in its MCP server settings (`mcp.json`, under a `"servers"` key).

**Docker (no Python install)** — the published image runs over stdio; mount the folder holding your PDFs so the tools can reach them:

```json
{
  "mcpServers": {
    "document-signer": {
      "command": "docker",
      "args": ["run", "-i", "--rm", "-v", "/path/to/your/pdfs:/docs", "-e", "MCP_WORKDIR=/docs",
               "ghcr.io/shanstud/document-signer-mcp:1.1.0"]
    }
  }
}
```

Paths inside the conversation are then the `/docs/...` paths, and `MCP_WORKDIR` confines the tools to that mounted folder.

## Sample workflow — inspect → anchor-sign → retrieve

The end-to-end flow, as you would ask for it in the chat:

1. **Inspect** — *"Use Document Signer: check contract.pdf with pdf_info — how many pages, and is it encrypted?"*
   The assistant reads the real document first: page count, encryption status, page sizes.

2. **Anchor-sign** — *"Sign contract.pdf where it says 'Signature:' with my name, add today's date, and save it as contract-signed.pdf."*
   The assistant confirms the document, the signer and the placement with you, then the connector finds the `Signature:` label and places the signature beside it on the line. (If the label appears twice, it lists both and asks which — or you say “the second one”. Not sure where it would land? Ask for a `dry_run` first: you get the exact coordinates and nothing is written.)

3. **Retrieve** — locally, the signed copy is written next to your original (the original is never overwritten). On the hosted connector, the tool result includes a download link for the finished file.

Form filling follows the same shape: *"List the form fields in intake.pdf"* → *"Fill Full name with Alex Example, Start date with 2027-01-15, and tick Agree — give me the filled file back."*

## Remote use (ChatGPT and other hosted connectors)

ChatGPT connectors need a **public HTTPS** MCP endpoint. This server speaks streamable HTTP — run it anywhere that hosts a small Python app or a Docker container:

```bash
MCP_HTTP_TOKEN=<a-long-random-secret> python3 server.py --http   # endpoint path /mcp on $PORT (default 8000)
# or
docker build -t document-signer-mcp . && docker run -e MCP_HTTP_TOKEN=<a-long-random-secret> -p 8000:8000 document-signer-mcp --http
```

Deploy the Docker image to your host of choice (Fly.io, Render, Railway, a VPS…), then in ChatGPT: **Settings → Connectors → Create** and paste your endpoint, e.g. `https://your-host.example/mcp`. The same URL works for any client that supports remote MCP servers.

Set `MCP_PUBLIC_BASE_URL` to the server's public base URL and sign/merge/split/fill results will also carry a download URL (`{base}/d/<uuid>/<filename>`) for the finished file, so chat users can get their PDF back instead of it stranding on the server. (`hosted_server.py` — the packaged public-host entrypoint with the file portal — wires this up itself; a background sweep every 5 minutes deletes uploads, download copies and generated outputs once they are an hour old, and an expired download link returns a friendly 410 page.)

> ⚠️ **Security — read before exposing the HTTP mode:** the tools read and write files **by path on the machine running the server**. HTTP mode is **fail-closed**: without `MCP_HTTP_TOKEN` it binds to localhost only and refuses any wider bind; with `MCP_HTTP_TOKEN` set to a long random secret, every request must send `Authorization: Bearer <token>`. Set `MCP_WORKDIR` to confine all file operations to one directory. Even with a token, prefer running it locally (stdio) or on a machine you control, behind your own network controls.
>
> ⚠️ A remotely hosted instance processes files on that host. For the original Document Signer privacy promise — *your document never leaves your device* — run the server locally (stdio) or on a machine you control.

## Tests

```bash
pip install -r requirements.txt
python3 tests/test_mcp.py            # drives the server over stdio like a real MCP client
python3 tests/test_round2.py         # anchor ambiguity/index/offsets/dry_run/placements + form tools
python3 tests/test_hosted_round2.py  # hosted mode: background retention sweep, 410 expiry page, tools over HTTP
```

## Licence

MIT © 2026 Zee Lalani. Docusign is a trademark of Docusign, Inc.; this project is independent and not affiliated with or endorsed by Docusign, Inc.
