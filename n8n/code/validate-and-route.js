// Port of validation_rules.validate_invoice + approval_routing.route_invoice: grounding, line
// sums, subtotal + tax = total, dates, duplicates (shared ledger + pending n8n deliveries),
// known vendors and the per-currency auto-approve threshold. Amounts use exact fixed-point
// BigInt arithmetic (6 decimals), never floats. Builds the ledger row and the approval card.
const KNOWN_VENDORS = [
  'Northwind Office Supplies', 'Blue Harbor Logistics Ltd', 'Siam Cloud Hosting Co., Ltd.',
  'Acme Paper Goods Inc', 'Quellbrunn Werkzeug GmbH', 'Corvanne Bureautique SARL',
  'Mekong Bluefin Packaging JSC', 'Pennwick Stationers Ltd',
];
const DEFAULT_THRESHOLD = '1000';
const CURRENCY_THRESHOLDS = { VND: '25000000' };
const TOLERANCE = '0.02';
const MAX_AGE_DAYS = 365;
const TIMEZONE = 'Asia/Bangkok';

const SCALE = 1000000n;
function big(s) {
  const neg = s.startsWith('-');
  const [int, frac = ''] = (neg ? s.slice(1) : s).split('.');
  const v = BigInt(int) * SCALE + BigInt((frac + '000000').slice(0, 6));
  return neg ? -v : v;
}
function show(v, places = 2) {
  const neg = v < 0n;
  const a = neg ? -v : v;
  const unit = 10n ** BigInt(6 - places);
  const r = (a + unit / 2n) / unit;
  const s = r.toString().padStart(places + 1, '0');
  return (neg ? '-' : '') + (places ? `${s.slice(0, -places)}.${s.slice(-places)}` : s);
}
const abs = (v) => (v < 0n ? -v : v);
const keyPart = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
function vendorKey(name) {
  let n = keyPart(name).replace(/[^\p{L}\p{N}_\s,.&-]/gu, '');
  let previous = null;
  while (previous !== n) {
    previous = n;
    n = n.replace(/[\s,]+(inc|llc|ltd|limited|co|corp|gmbh|plc|pte|sa)\.?$/, '').replace(/^[ ,.]+|[ ,.]+$/g, '');
  }
  return n;
}
const days = (iso) => Math.round(Date.parse(`${iso}T00:00:00Z`) / 86400000);
const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#x27;');

const known = new Set(KNOWN_VENDORS.map(vendorKey));
const tol = big(TOLERANCE);
const today = $now.setZone(TIMEZONE).toISODate();
const ledger = $('Read ledger').all().map((i) => i.json).filter((r) => r.idempotency_key);
const deliveries = $('Read deliveries').all().map((i) => i.json).filter((r) => r.idempotency_key);
const nowIso = new Date().toISOString().replace(/\.\d{3}Z$/, '+00:00');

return $input.all().map((item) => {
  const { extraction: ex, grounding, idempotency_key: key, approval_id: approvalId } = item.json;
  const issues = [];
  const add = (code, message) => issues.push({ code, message });

  const missing = Object.keys(grounding).filter((k) => !grounding[k]).sort();
  if (missing.length) add('value_not_in_pdf', `extracted values not found in the PDF text: ${missing.join(', ')}`);

  let lineSum = 0n;
  ex.line_items.forEach((li, i) => {
    const expected = (big(li.quantity) * big(li.unit_price)) / SCALE;
    if (abs(expected - big(li.amount)) > tol) {
      add('line_amount_mismatch', `line ${i + 1}: ${li.quantity} x ${li.unit_price} = ${show(expected)}, invoice says ${li.amount}`);
    }
    lineSum += big(li.amount);
  });
  const subtotal = big(ex.subtotal);
  const tax = big(ex.tax);
  const total = big(ex.total);
  if (abs(lineSum - subtotal) > tol) add('line_sum_mismatch', `line items sum to ${show(lineSum)}, subtotal is ${ex.subtotal}`);
  if (tax < 0n || subtotal < 0n || total <= 0n) add('non_positive_amount', 'subtotal/tax negative or total not positive');
  if (abs(subtotal + tax - total) > tol) add('total_mismatch', `subtotal ${ex.subtotal} + tax ${ex.tax} != total ${ex.total}`);

  const inv = days(ex.invoice_date);
  if (inv > days(today) + 1) add('future_invoice_date', `invoice date ${ex.invoice_date} is ahead`);
  if (inv < days(today) - MAX_AGE_DAYS) add('stale_invoice_date', `invoice date ${ex.invoice_date} is older than ${MAX_AGE_DAYS} days`);
  if (ex.due_date) {
    if (days(ex.due_date) < inv) add('due_before_invoice', `due date ${ex.due_date} is before ${ex.invoice_date}`);
    else if (days(ex.due_date) > inv + 366) add('due_date_far', `due date ${ex.due_date} is over a year out`);
  }

  // Duplicates: same normalized vendor + number in a non-rejected ledger row (either build)
  // or in another n8n delivery that is still open or posted.
  const vk = vendorKey(ex.vendor_name);
  const nk = keyPart(ex.invoice_number);
  const sources = [];
  for (const d of deliveries) {
    if (d.idempotency_key === key || ['rejected', 'dead_letter', 'received', 'already_in_ledger'].includes(d.status)) continue;
    if (vendorKey(d.vendor_name) === vk && keyPart(d.invoice_number) === nk) sources.push(`n8n delivery ${d.approval_id}`);
  }
  if (ledger.some((r) => r.status !== 'rejected' && r.idempotency_key !== key &&
      vendorKey(r.vendor_name) === vk && keyPart(r.invoice_number) === nk)) sources.push('ledger');
  if (sources.length) add('possible_duplicate', `same vendor and invoice number already in: ${sources.join(', ')}`);
  if (!known.has(vk)) add('unknown_vendor', `vendor '${ex.vendor_name}' is not on the known list`);

  const limit = CURRENCY_THRESHOLDS[ex.currency] || DEFAULT_THRESHOLD;
  const reasons = issues.map((i) => `${i.code}: ${i.message}`);
  if (total >= big(limit)) reasons.push(`amount_over_threshold: total ${ex.total} >= auto-approve limit ${limit}`);
  const alreadyInLedger = ledger.some((r) => r.idempotency_key === key);
  const route = alreadyInLedger ? 'already_in_ledger' : reasons.length ? 'needs_approval' : 'auto_approve';

  const ledgerRow = {
    posted_at: nowIso,
    idempotency_key: key,
    invoice_id: `n8n-${approvalId}`,
    vendor_name: ex.vendor_name,
    vendor_tax_id: ex.vendor_tax_id || '',
    invoice_number: ex.invoice_number,
    invoice_date: ex.invoice_date,
    due_date: ex.due_date || '',
    currency: ex.currency,
    subtotal: show(subtotal),
    tax: show(tax),
    total: show(total),
    decided_by: route === 'auto_approve' ? 'auto' : '',
    line_count: ex.line_items.length,
    status: 'posted',
    source: 'n8n',
  };
  const bullets = reasons.map((r) => `• ${esc(r)}`).join('\n') || '• (none)';
  const card = `<b>Invoice n8n-${approvalId} needs approval</b>\nVendor: ${esc(ex.vendor_name)}\n` +
    `Number: ${esc(ex.invoice_number)}\nTotal: ${esc(ex.currency)} ${show(total)}\n` +
    `Due: ${esc(ex.due_date || '-')}\n\nWhy:\n${bullets}`;
  return {
    json: {
      idempotency_key: key,
      approval_id: approvalId,
      route,
      reason_codes: [...issues.map((i) => i.code), ...(total >= big(limit) ? ['amount_over_threshold'] : [])],
      reasons,
      ledger_row: ledgerRow,
      card_text: card,
      extraction: ex,
    },
  };
});
