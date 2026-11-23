// Idempotency: a delivery whose key is already in the n8n_processed tab is a no-op. Only a
// dead-lettered delivery may run again, so re-sending a failed message is the manual retry.
const RETRYABLE = new Set(['dead_letter']);
const seen = new Map();
for (const row of $('Read deliveries').all()) {
  if (row.json.idempotency_key) seen.set(String(row.json.idempotency_key), String(row.json.status || ''));
}
return $('Decode email payload').all().map((item) => {
  const previous = seen.get(item.json.idempotency_key);
  const duplicate = previous !== undefined && !RETRYABLE.has(previous);
  return {
    json: { ...item.json, duplicate, previous_status: previous || null },
    binary: item.binary,
  };
});
