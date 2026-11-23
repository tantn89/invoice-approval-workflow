// Idempotency: a delivery whose key is already in the n8n_processed tab is a no-op, and so is
// a second copy of the same attachment in one request. Only a dead-lettered delivery, or one
// left `received` by an execution that died more than STALE_RECEIVED_S ago, may run again, so
// re-sending the message is the manual retry. Each new delivery gets a claim key naming the
// state it was read in; the claim step lets exactly one execution proceed per claim key.
const STALE_RECEIVED_S = 900;
const RETRYABLE = new Set(['dead_letter']);
const now = Date.now();
const seen = new Map();
for (const row of $('Read deliveries').all()) {
  const key = row.json.idempotency_key ? String(row.json.idempotency_key) : '';
  if (key && !seen.has(key)) seen.set(key, row.json);
}
const stale = (row) => row.status === 'received' &&
  now - Date.parse(String(row.received_at || '')) > STALE_RECEIVED_S * 1000;

const inRequest = new Set();
const items = $('Decode email payload').all().map((item) => {
  const key = item.json.idempotency_key;
  const previous = seen.get(key);
  const copy = inRequest.has(key);
  inRequest.add(key);
  const retry = previous !== undefined && (RETRYABLE.has(String(previous.status)) || stale(previous));
  const duplicate = copy || (previous !== undefined && !retry);
  const version = previous === undefined ? 'new' : String(previous.execution_id || 'unknown');
  return {
    json: {
      ...item.json,
      duplicate,
      previous_status: previous ? String(previous.status || '') : null,
      claim_key: duplicate ? null : `intake:${key}:${version}`,
    },
    binary: item.binary,
  };
});
const ack = { deliveries: items.map((i) => ({ filename: i.json.filename, idempotency_key: i.json.idempotency_key, duplicate: i.json.duplicate })) };
const fresh = items.filter((i) => !i.json.duplicate).map((i) => ({ ...i, json: { ...i.json, ack } }));
// Nothing new: one marker item carries the acknowledgement past the claim steps.
return fresh.length ? fresh : [{ json: { claimed: false, ack } }];
