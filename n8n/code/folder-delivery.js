// Folder intake adapter: a PDF dropped into the inbox becomes the same email-shaped payload
// the webhook takes, with message id `folder:<file name>` (as in the code-first folder
// watcher). Re-dropping the same bytes under the same name is a no-op by idempotency key.
const path = String($('New PDF in inbox').first().json.path || '');
const filename = path.split('/').pop();
const pdf = await this.helpers.getBinaryDataBuffer(0, 'data');
return [{
  json: {
    payload: {
      message_id: `folder:${filename}`,
      from: 'folder-watch',
      subject: filename,
      attachments: [{ filename, content_type: 'application/pdf', content_base64: pdf.toString('base64') }],
    },
  },
}];
