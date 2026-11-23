// The n8n_processed update for a decided delivery (after the ledger append, or directly when
// the ledger row already existed, with that row's status).
const d = $('Confirm decision').item.json;
return {
  json: {
    idempotency_key: d.idempotency_key,
    status: d.status,
    decided_by: d.decided_by,
    decided_at: d.decided_at,
  },
};
