// The n8n_processed update for a decided delivery (after the ledger append, or directly when
// the ledger row already existed).
const d = $('Apply decision').item.json;
return {
  json: {
    idempotency_key: d.idempotency_key,
    status: d.status,
    decided_by: d.ledger_row.decided_by,
    decided_at: d.decided_at,
  },
};
