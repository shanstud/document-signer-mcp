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

|  | **Local** (Claude Desktop .mcpb, stdio, Docker) | **Hosted connector** (cloud, e.g. Claude.ai custom connector) |
| --- | --- | --- |
| Where files are processed | On your own computer | On the server hosting the connector |
| Do files leave your device? | **No — 100% private** | Yes — they are processed on that server |
| Install | One-click .mcpb | Zero install — just connect |
| Getting results back | Files written next to your originals | Tool results include a download link for the finished file |
| File retention | Your files, your disk | Uploads and results auto-delete within 1 hour |
| Best for | The original Document Signer promise: *your document never leaves your device* | Using the connector in the cloud with nothing to install — bring your own free key |
| Access | Runs on your machine | A free personal key from the [key page](https://mcp.documentsigner.online/get-key) — your files are private to your key |

**About the hosted connector, plainly:** it is a real, free, multi-user service. Get a personal key at the [key page](https://mcp.documentsigner.online/get-key), add the connector in Claude (Settings → Connectors → Add custom connector; URL `https://mcp.documentsigner.online/mcp`; API key = your key), then upload PDFs at the [files page](https://mcp.documentsigner.online/files) — sign in there with your email and the same key. Every key gets its own isolated workspace: nobody else can list or open your files through the service. One honest exception, stated plainly: when a job finishes, the result includes a download link, and anyone who has that link can open it until it expires (one hour after creation) — a link presented with a *different* user's key is refused, but a link on its own is a bearer link, so share it the way you would share the file itself. Only the SHA-256 hash of your key is stored. Full details: [Privacy & terms](https://shanstud.github.io/document-signer/privacy/). Limits per user: 20 MB per file, 50 MB of workspace, 200 pages per operation, 60 tool calls per minute. A background sweep deletes uploads, download copies and generated outputs after 1 hour, whether or not anyone is using it. Two things are kept longer, and only when you ask for them: a signature you save with `save_my_signature` (until you delete it with `forget=true`), and a signature request made with `request_signature` (its document, for 72 hours, so the other person has time to sign — then it is deleted, signed or not).

One honest qualification for the local mode: PDF processing happens on your machine. What you type to your AI assistant is handled by your AI provider as usual.

## Tools

| Tool | What it does |
| --- | --- |
| `sign_pdf` | Places a signature (typed name or signature image) on a PDF page, with optional date stamp. Never overwrites the original. Typed names are rendered in the **Great Vibes** handwriting font — the same font the web app uses for typed signatures. Supports **anchor placement**: give the label printed on the page (e.g. `anchor="Signature:"`) and the signature is placed right beside it, on the line — no coordinates to guess. Anchor matching is case-insensitive and whitespace-tolerant (`"signature :"` finds `Signature:`). A typed name is **shrunk to fit the space beside its label** — it stops before the next label or text on the line (a `Date:` field, say), before the page edge, and never exceeds the 180 pt anchor cap; if it cannot fit at a legible size the tool errors rather than overprinting anything (long names in corner/x-y mode shrink against the page edge the same way). If the anchor text isn't on the page, the tool errors instead of misplacing the signature. If the anchor appears **more than once**, the tool refuses to guess and lists every match — pick one with `anchor_index` (1-based), nudge it with `offset_x` / `offset_y`, preview everything with `dry_run=true` (writes nothing), or sign several places in one call with `placements` (a JSON list of page/anchor/anchor_index/offsets). The date can go under the signature (`add_date`) or beside its own label (`date_anchor="Date:"`, with `date_anchor_index` for repeats), computed in the timezone you name (`tz="America/New_York"`, default UTC) — the result states the date and timezone used. `initials="ZL"` stamps initials at the bottom-right of every page except the last (set `initials_all_pages=false` for the first page only), and `add_summary_page=true` appends a signing-summary page with the signer, timestamp and SHA-256 hashes of the original and signed files. The result also carries a **PNG preview image of the first signed page** so the placement can be eyeballed. If the PDF's form fields are already filled in, they are **flattened into the page before signing** so the values can't be edited under the signature — the result text says when this happens. |
| `find_signature_spots` | Scans a PDF for candidate signing spots — occurrences of `Signature`, `Sign here`, `Sign:`, `Initials`, `Date:`, `Name:` — and lists them grouped by page with bounding boxes, ready to use as `sign_pdf` anchors. Read-only. |
| `list_form_fields` | Lists a PDF's fillable form fields (standard AcroForm): name, type (text / checkbox / radio / choice), whether the field is required, and current value. Flat or scanned PDFs are honestly reported as having no fillable fields. |
| `fill_form` | Fills form fields from a JSON object (`{"Full name": "Alex Example", "Agree": true}`) and writes the filled copy (default output: `<name>-filled.pdf`). An unknown field name is an error that lists the real fields — nothing is written. Pass `flatten=true` to bake the values into the page and remove the fields, so the finished document can't be edited as a form. In hosted mode the result carries a download link, like the other tools. |
| `merge_pdfs` | Combines several PDFs into one, in order. |
| `split_pdf` | Extracts a page range (`"1-3,5"`) or splits every page into its own file. |
| `pdf_info` | Reports page count, encryption status and page sizes. |
| `create_pdf` | Turns the text of a document drafted in the chat (a consent, letter, short agreement) into a clean PDF, ready for `sign_pdf` — no upload needed. Light markdown: `#` headings, numbered and bulleted lists, `**bold**`; signature lines like `Signature: ____` stay on their own line so they work as anchors. A bare output name lands in your `outputs/`. |
| `save_my_signature` | Saves how you sign — typed name, initials, timezone, or a handwritten signature image — so later you can just say “sign this”: `sign_pdf` uses it whenever no name or image is given. Call with no arguments to see what's saved; `forget=true` deletes it. |
| `request_signature` | Hosted connector: makes a private link for someone else to sign a PDF in their browser — no account or key. They see who asked and the document, then type their name (previewed in the signature font) or draw their signature with a finger or mouse, tick to agree and sign. The placement is checked before the link is made. The link lasts 72 hours, then the request and its files are deleted, signed or not. |
| `signature_requests` | Your open requests: who was asked, whether they've signed, and a download link for each signed copy (with its signing-summary page). |
| `undo_signature` | Takes off a signature placed by mistake: goes back to the copy from just before that signing and deletes the mistaken copy. The original is never touched. A signature someone gave through a signing link is never removed. |
| `cancel_signature_request` | Cancels a signing link sent by mistake: the link stops working at once and the request is deleted (a signed request can't be cancelled). |
| `upload_file` | Puts a PDF, PNG or JPG into your `uploads/` folder straight from the chat, as base64 — one call for a small file, or `part=1, 2, …` with `last=true` for a large one. Pass the file's `sha256` and a damaged upload is discarded rather than kept. Same limits as the portal (20 MB per file, deleted after 1 hour); never overwrites an existing file. |
| `list_files` | Lists the files in the user's hosted workspace. |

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
               "ghcr.io/shanstud/document-signer-mcp:1.3.0"]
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

Form filling works on PDFs with real fillable form fields. Scanned or flattened forms have no fields to fill — for those, sign and annotate as usual.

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
python3 tests/test_round3_expiry.py  # download access expires at exactly 60 minutes, sweep-independent
python3 tests/test_multiuser.py      # hosted multi-user: /get-key, per-user isolation, quotas, flattening
python3 tests/test_round5.py         # anchor fit (long names), date_anchor + tz, preview image, find_signature_spots, initials, summary page
python3 tests/test_round5b.py        # automatic "Date:" placement with fallbacks, DS_DEFAULT_TZ chain
python3 tests/test_round6.py         # tool titles + behaviour annotations on every tool, bundle icon + privacy_policies
```

## Privacy & terms

What the local and hosted versions collect, what happens to uploaded files, and how download links behave — in plain words: [Privacy & terms](https://shanstud.github.io/document-signer/privacy/).

## Feedback

Found a bug, or is something missing? [Open an issue](https://github.com/shanstud/document-signer-mcp/issues) and tell us what broke or what you needed and couldn't do — real reports from real use are what this project improves on.

## Licence

MIT © 2026 Document Signer. Docusign is a trademark of Docusign, Inc.; this project is independent and not affiliated with or endorsed by Docusign, Inc.

Typed signatures are rendered in **Great Vibes** (© 2015 The Great Vibes Pro Project Authors), licensed under the SIL Open Font License, Version 1.1 — the font file and its licence text live in `assets/` (`GreatVibes-Regular.ttf`, `OFL.txt`).
