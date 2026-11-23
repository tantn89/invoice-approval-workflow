// Validate the email webhook payload (same shape as the code-first POST /webhooks/email) and
// turn each PDF attachment into one item: the PDF as binary `data`, plus the idempotency key
// sha256(message_id + "\n" + sha256(pdf)) that makes a re-delivery a no-op.
const crypto = require('crypto');

const MAX_BYTES = 10000000;
const body = $input.first().json.body || {};
const fail = (status, error) => [{ json: { ok: false, status, error } }];
const sha256 = (data) => crypto.createHash('sha256').update(data).digest('hex');

const messageId = body.message_id;
if (typeof messageId !== 'string' || messageId.length < 1 || messageId.length > 998) {
  return fail(422, 'message_id must be a string of 1-998 characters');
}
const attachments = Array.isArray(body.attachments) ? body.attachments : [];
if (attachments.length > 20) return fail(422, 'at most 20 attachments');

const isPdf = (a) =>
  String(a.content_type || 'application/pdf').toLowerCase() === 'application/pdf' ||
  String(a.filename || '').toLowerCase().endsWith('.pdf');
const pdfs = attachments.filter((a) => a && typeof a === 'object' && isPdf(a));
if (pdfs.length === 0) return fail(422, 'no PDF attachment');

// Decode everything first so one bad attachment rejects the delivery as a whole.
const items = [];
for (const a of pdfs) {
  const filename = String(a.filename || '').slice(0, 255);
  const b64 = String(a.content_base64 || '');
  if (!filename || !b64) return fail(422, 'attachment needs filename and content_base64');
  if (b64.length > Math.floor((MAX_BYTES * 4) / 3) + 8) return fail(413, 'attachment too large');
  if (b64.length % 4 !== 0 || !/^[A-Za-z0-9+/]*={0,2}$/.test(b64)) {
    return fail(422, 'attachment is not valid base64');
  }
  const pdf = Buffer.from(b64, 'base64');
  if (!pdf.subarray(0, 1024).toString('latin1').trimStart().startsWith('%PDF-')) {
    return fail(422, 'attachment is not a PDF');
  }
  const attachmentSha = sha256(pdf);
  const key = sha256(`${messageId}\n${attachmentSha}`);
  items.push({
    json: {
      ok: true,
      message_id: messageId,
      sender: String(body.from || '').slice(0, 320),
      filename,
      attachment_sha256: attachmentSha,
      idempotency_key: key,
      approval_id: key.slice(0, 16),
      received_at: new Date().toISOString().replace(/\.\d{3}Z$/, '+00:00'),
    },
    binary: { data: { data: b64, mimeType: 'application/pdf', fileName: filename } },
  });
}
return items;
