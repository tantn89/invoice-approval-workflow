// Turn each button press into an action. Only a delivery still awaiting approval is decided;
// a second press (or a late press) is answered as already decided. The ledger row is written
// exactly once: when a crash left it written already, only the delivery status is recorded.
const deliveries = $('Read deliveries').all().map((i) => i.json).filter((r) => r.approval_id);
const ledgerKeys = new Set($('Read ledger').all().map((i) => i.json.idempotency_key).filter(Boolean));
const nowIso = new Date().toISOString().replace(/\.\d{3}Z$/, '+00:00');
const decidedNow = new Set();

return $('Pick n8n decisions').all().map(({ json: d }) => {
  const row = deliveries.find((r) => String(r.approval_id) === d.approval_id);
  const base = { ...d, action: 'reply' };
  if (!row) return { json: { ...base, outcome: 'Unknown invoice.' } };
  if (row.status !== 'awaiting_approval' || decidedNow.has(d.approval_id)) {
    return { json: { ...base, outcome: `Already decided (${decidedNow.has(d.approval_id) ? 'just now' : row.status}).` } };
  }
  decidedNow.add(d.approval_id);
  const status = d.approve ? 'posted' : 'rejected';
  const ledgerRow = { ...JSON.parse(row.ledger_row_json), posted_at: nowIso, decided_by: d.actor, status, source: 'n8n' };
  const verb = d.approve ? 'Approved' : 'Rejected';
  return {
    json: {
      ...base,
      action: ledgerKeys.has(row.idempotency_key) ? 'record' : 'write',
      idempotency_key: row.idempotency_key,
      status,
      decided_at: nowIso,
      ledger_row: ledgerRow,
      outcome: `${verb} by ${d.actor}: ${d.approve ? 'posted to the ledger' : 'recorded as rejected'}.`,
    },
  };
});
