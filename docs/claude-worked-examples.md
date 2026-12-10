# Document Signer for Claude: three worked examples

These examples use the [hosted Document Signer connector](https://documentsigner.online/mcp/), not the browser-only signer or the local Desktop extension. Try them with dummy documents first. Hosted documents are processed on the server. Ordinary hosted uploads and outputs are retained for one hour; signature requests and their copies are a separate 72-hour flow. Save anything you need to keep. [Privacy policy](https://documentsigner.online/privacy/).

## 1. Sign a document drafted in Claude

Start with this prompt:

> Create `sample-consent.pdf` with the exact text below. Show me the unsigned PDF first. Do not sign it yet.
>
> Sample consent
>
> This is a demonstration only. It authorizes no real work.
>
> Signature: ______________________________
>
> Date: ______________________________

Once you've checked the draft, send a separate confirmation:

> I confirm the exact file is sample-consent.pdf. Sign as Alex Example, a fictional signer for this test, beside “Signature:” on page 1 and put the date beside “Date:”. Save a new copy named sample-consent-signed.pdf. Leave the original alone.

Claude can use `create_pdf` to turn the text into a PDF, `find_signature_spots` or a `sign_pdf` dry run to check placement, and `sign_pdf` to write the approved copy. Open the signed PDF from its download link and verify the signature and date are on the intended lines. Use a new output filename if you repeat the exercise.

## 2. Fill a PDF form without signing it

Use the [sample intake PDF](sample-intake.pdf), which has standard fillable fields named `Full name` (text) and `Agree` (checkbox). Upload it through [Your files](https://mcp.documentsigner.online/files) and note the filename, e.g. `sample-intake.pdf`. Then ask:

> List the fillable fields in sample-intake.pdf. If there is a text field named “Full name” and a checkbox named “Agree”, set them to “Alex Example” and checked. Leave every other field alone, keep it editable, and save a new copy named sample-intake-filled.pdf. Do not sign or submit it.

Claude uses `list_form_fields` to verify the names and types, then `fill_form` with the field mapping `{"Full name":"Alex Example","Agree":true}` and `flatten=false`. A scan or a PDF with no standard fillable fields cannot be filled this way. Open the new file to check the two values and confirm the form fields can still be edited. The source file is unchanged.

## 3. Send a document to another person to sign

Ask Claude to use the unsigned draft text from example 1 to create a separate `sample-recipient.pdf`. It has one recipient signature line, `Signature:`, on page 1. If it also needs your signature, sign **your own** line first, then work from that signed copy. Confirm the exact document, signer and placement before making a request:

> I confirm this is sample-recipient.pdf and the recipient is Sam Example, a fictional signer for this test. Create a signing link for Sam beside “Signature:” on page 1. Put “Test document only” on the signing page. Show me the link, but do not email or post it anywhere.

Claude uses `request_signature` to check placement and make a link; it does **not** send the link. For a test, open it yourself in a separate private browser window. For a real request, send it directly to the intended signer after checking the file and placement. Treat it as private: anyone with the link can sign. The signer reviews the PDF, types or draws their own signature, and explicitly agrees before submitting, without creating an account.

Ask Claude: “Check my signature requests and give me the signed copy of sample-recipient.pdf if it is ready.” Claude uses `signature_requests` to show status and retrieve the signed PDF. Open and save that PDF, and check the signature and signing summary. A request link allows one signing and expires 72 hours after it is created; a generated requester download link lasts up to one hour. Do not post either link publicly.

## Help

[Report a connector issue](https://github.com/shanstud/document-signer-mcp/issues). Include the device, browser or Claude app version, and the step that failed. Never post private PDFs, signatures, access keys or signing links in a public issue.
