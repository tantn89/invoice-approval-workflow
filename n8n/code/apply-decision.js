// Turn each button press into an action. Only a delivery still awaiting approval is decided;
// a second press (or a late press) is answered as already decided, and a press from a user
// outside APPROVER_USER_IDS is refused. The ledger is the authority: when a crash left a row
// for this key in the ledger already, only that row's status is recorded for the delivery,
// even if it contradicts the press (a rejected row stays rejected). Every write and record
// action carries a claim key; Confirm decision lets one execution act on it.
const firstByApproval = new Map();
for (const { json: r } of $('Read deliveries').all()) {
  if (r.approval_id && !firstByApproval.has(String(r.approval_id))) firstByApproval.set(String(r.approval_id), r);
}
const ledgerByKey = new Map();
for (const { json: r } of $('Read ledger').all()) {
  if (r.idempotency_key && !ledgerByKey.has(r.idempotency_key)) ledgerByKey.set(r.idempotency_key, r);
}
const nowIso = new Date().toISOString().replace(/\.\d{3}Z$/, '+00:00');
const decidedNow = new Set();

return $('Pick n8n decisions').all().map(({ json: d }) => {
  const base = { ...d, action: 'reply', claim_key: `reply:${d.update_id}` };
  if (d.not_approver) return { json: { ...base, outcome: 'Not an approver for this workflow.' } };
  const row = firstByApproval.get(d.approval_id);
  if (!row) return { json: { ...base, outcome: 'Unknown invoice.' } };
  if (row.status !== 'awaiting_approval' || decidedNow.has(d.approval_id)) {
    return { json: { ...base, outcome: `Already decided (${decidedNow.has(d.approval_id) ? 'just now' : row.status}).` } };
  }
  decidedNow.add(d.approval_id);
  const claim = { idempotency_key: row.idempotency_key, claim_key: `decision:${row.idempotency_key}`, decided_at: nowIso };
  const existing = ledgerByKey.get(row.idempotency_key);
  if (existing) {
    const status = String(existing.status || 'posted');
    const wanted = d.approve ? 'posted' : 'rejected';
    return {
      json: {
        ...base, ...claim, action: 'record', status,
        decided_by: String(existing.decided_by || d.actor),
        outcome: status === wanted
          ? `${d.approve ? 'Approved' : 'Rejected'} by ${existing.decided_by || d.actor}: already in the ledger.`
          : `Already ${status} in the ledger; this press was not applied.`,
      },
    };
  }
  const status = d.approve ? 'posted' : 'rejected';
  return {
    json: {
      ...base, ...claim, action: 'write', status, decided_by: d.actor,
      ledger_row: { ...JSON.parse(row.ledger_row_json), posted_at: nowIso, decided_by: d.actor, status, source: 'n8n' },
      outcome: `${d.approve ? 'Approved' : 'Rejected'} by ${d.actor}: ${d.approve ? 'posted to the ledger' : 'recorded as rejected'}.`,
    },
  };
});
