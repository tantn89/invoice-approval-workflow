// The n8n_processed row that records the claimed delivery before any LLM call. The execution
// id lets the error workflow find the row and mark it dead_letter if a later node fails.
const d = $('Confirm claim').item.json;
return {
  json: {
    idempotency_key: d.idempotency_key,
    approval_id: d.approval_id,
    message_id: d.message_id,
    filename: d.filename,
    attachment_sha256: d.attachment_sha256,
    received_at: d.received_at,
    execution_id: String($execution.id),
    status: 'received',
    route: '',
    reasons: '',
    vendor_name: '',
    invoice_number: '',
    currency: '',
    total: '',
    telegram_message_id: '',
    ledger_row_json: '',
    decided_by: '',
    decided_at: '',
    error: '',
  },
};
