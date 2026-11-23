// The n8n_processed update after routing. Reached from three branches: the auto-approved
// ledger append, the sent approval card (its Telegram message id is kept for the poller) and
// the crash-recovery case where the ledger already had this idempotency key.
const v = $('Validate and route').item.json;
const STATUS = { auto_approve: 'posted', needs_approval: 'awaiting_approval', already_in_ledger: 'already_in_ledger' };
const row = {
  idempotency_key: v.idempotency_key,
  status: STATUS[v.route],
  route: v.route,
  reasons: v.reasons.join('\n'),
  vendor_name: v.extraction.vendor_name,
  invoice_number: v.extraction.invoice_number,
  currency: v.extraction.currency,
  total: v.ledger_row.total,
  error: '',
};
if (v.route === 'auto_approve') {
  row.decided_by = 'auto';
  row.decided_at = v.ledger_row.posted_at;
}
if (v.route === 'needs_approval') {
  row.telegram_message_id = String($json.result?.message_id ?? '');
  // Everything the poller needs to write the decided ledger row later.
  row.ledger_row_json = JSON.stringify(v.ledger_row);
}
return { json: row };
