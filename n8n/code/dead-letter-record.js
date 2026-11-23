// Error workflow: one n8n_dead_letter row per failed execution, and the claimed delivery (found
// by the execution id written at claim time) moves to status dead_letter. Re-sending the same
// message retries it. Bot tokens are scrubbed from error text before it reaches the Sheet.
const e = $('On workflow error').first().json;
const executionId = String(e.execution?.id ?? '');
const message = String(e.execution?.error?.message || e.trigger?.error?.message || 'unknown error')
  .replace(/bot\d+:[A-Za-z0-9_-]+/g, 'bot<redacted>')
  .replace(/Bearer\s+\S+/gi, 'Bearer <redacted>')
  .slice(0, 500);
const delivery = $('Read deliveries').all().map((i) => i.json)
  .find((r) => r.execution_id !== undefined && String(r.execution_id) === executionId);
const failedAt = new Date().toISOString().replace(/\.\d{3}Z$/, '+00:00');
return [{
  json: {
    dead_letter: {
      failed_at: failedAt,
      workflow: String(e.workflow?.name || ''),
      execution_id: executionId,
      node: String(e.execution?.lastNodeExecuted || ''),
      error: message,
      idempotency_key: delivery ? delivery.idempotency_key : '',
    },
    delivery_update: delivery ? { idempotency_key: delivery.idempotency_key, status: 'dead_letter', error: message } : null,
  },
}];
