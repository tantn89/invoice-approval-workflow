// Port of invoice_schemas.InvoiceExtraction (schema, extra keys forbidden, 2-decimal money,
// 4-decimal quantity) and evidence_grounding.ground_extraction (every value must appear in
// the PDF text in a usual print format). A schema failure throws, so the error workflow
// dead-letters the delivery; grounding misses are reported and routed to a human later.
const reply = $json;
const delivery = $('Check delivery').item.json;
const pdfText = String($('Extract PDF text').item.json.text || '');

// ---- parse the model reply ---------------------------------------------------------------
let content = String(reply.choices?.[0]?.message?.content ?? '').trim();
if (content.startsWith('```')) content = content.replace(/^`+|`+$/g, '').replace(/^json/, '').trim();
let raw;
try {
  raw = JSON.parse(content);
} catch (e) {
  throw new Error('llm output is not JSON');
}

// ---- schema ------------------------------------------------------------------------------
const errors = [];
const TOP = ['vendor_name', 'vendor_tax_id', 'invoice_number', 'invoice_date', 'due_date',
  'currency', 'line_items', 'subtotal', 'tax', 'total'];
const LINE = ['description', 'quantity', 'unit_price', 'amount'];

// Decimal as a string without exponent; checks digits and decimal places like pydantic.
function dec(value, path, places, maxDigits, positive) {
  let s = typeof value === 'number' && Number.isFinite(value) ? String(value)
    : typeof value === 'string' ? value.trim() : null;
  if (s === null || !/^-?\d+(\.\d+)?$/.test(s)) { errors.push(path); return null; }
  const neg = s.startsWith('-');
  let [int, frac = ''] = (neg ? s.slice(1) : s).split('.');
  int = int.replace(/^0+(?=\d)/, '');
  frac = frac.replace(/0+$/, '');
  const digits = (int === '0' ? '' : int).length + frac.length;
  if (frac.length > places || digits > maxDigits) { errors.push(path); return null; }
  const out = (neg ? '-' : '') + int + (frac ? '.' + frac : '');
  if (positive && (neg || /^0(\.0*)?$/.test(int + '.' + frac))) { errors.push(path); return null; }
  return out;
}
function str(value, path, min, max, nullable) {
  if (nullable && (value === null || value === undefined)) return null;
  if (typeof value !== 'string' || value.length < min || value.length > max) {
    errors.push(path);
    return null;
  }
  return value;
}
function isoDate(value, path, nullable) {
  if (nullable && (value === null || value === undefined)) return null;
  const m = typeof value === 'string' && /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  const d = m && new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
  if (!m || d.getUTCFullYear() !== +m[1] || d.getUTCMonth() !== +m[2] - 1 || d.getUTCDate() !== +m[3]) {
    errors.push(path);
    return null;
  }
  return value;
}

if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error('llm output is not an object');
for (const k of Object.keys(raw)) if (!TOP.includes(k)) errors.push(k);
const taxId = typeof raw.vendor_tax_id === 'string' && !raw.vendor_tax_id.trim() ? null : raw.vendor_tax_id;
const ex = {
  vendor_name: str(raw.vendor_name, 'vendor_name', 1, 200),
  vendor_tax_id: str(taxId, 'vendor_tax_id', 0, 50, true),
  invoice_number: str(raw.invoice_number, 'invoice_number', 1, 100),
  invoice_date: isoDate(raw.invoice_date, 'invoice_date'),
  due_date: isoDate(raw.due_date, 'due_date', true),
  currency: typeof raw.currency === 'string' ? raw.currency.trim().toUpperCase() : null,
  line_items: [],
  subtotal: dec(raw.subtotal, 'subtotal', 2, 14),
  tax: dec(raw.tax, 'tax', 2, 14),
  total: dec(raw.total, 'total', 2, 14),
};
if (!ex.currency || !/^[A-Z]{3}$/.test(ex.currency)) errors.push('currency');
if (!Array.isArray(raw.line_items) || raw.line_items.length < 1 || raw.line_items.length > 200) {
  errors.push('line_items');
} else {
  raw.line_items.forEach((li, i) => {
    const p = `line_items.${i}`;
    if (!li || typeof li !== 'object' || Array.isArray(li)) { errors.push(p); return; }
    for (const k of Object.keys(li)) if (!LINE.includes(k)) errors.push(`${p}.${k}`);
    ex.line_items.push({
      description: str(li.description, `${p}.description`, 1, 500),
      quantity: dec(li.quantity, `${p}.quantity`, 4, 12, true),
      unit_price: dec(li.unit_price, `${p}.unit_price`, 2, 14),
      amount: dec(li.amount, `${p}.amount`, 2, 14),
    });
  });
}
if (errors.length) {
  throw new Error(`llm output failed schema: ${[...new Set(errors)].sort().join(', ').slice(0, 300)}`);
}

// ---- grounding ---------------------------------------------------------------------------
const SYMBOLS = { USD: '$', EUR: '€', GBP: '£', THB: '฿', JPY: '¥', VND: '₫', INR: '₹', AUD: '$',
  CAD: '$', SGD: '$' };
const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
  'September', 'October', 'November', 'December'];
const norm = (t) => t.replace(/ /g, ' ').replace(/\s+/g, ' ').trim().toLowerCase();
const text = norm(pdfText);
const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

function group(intPart, sep) {
  const out = [];
  while (intPart.length > 3) { out.unshift(intPart.slice(-3)); intPart = intPart.slice(0, -3); }
  out.unshift(intPart);
  return out.join(sep);
}
// Fixed-point string with `places` decimals, rounding half to even like Python's Decimal.
function fixed(s, places) {
  let [int, frac = ''] = s.replace('-', '').split('.');
  if (frac.length <= places) return places ? `${int}.${frac.padEnd(places, '0')}` : int;
  const keep = BigInt(int + frac.slice(0, places));
  const rest = frac.slice(places);
  const half = '5'.padEnd(rest.length, '0');
  let n = keep;
  if (rest > half || (rest === half && keep % 2n === 1n)) n += 1n;
  const digits = n.toString().padStart(places + 1, '0');
  return places ? `${digits.slice(0, -places)}.${digits.slice(-places)}` : digits;
}
function numberVariants(s, places) {
  const f = fixed(s, places);
  const [intPart, frac = ''] = f.split('.');
  const v = new Set([f, frac ? `${group(intPart, ',')}.${frac}` : group(intPart, ',')]);
  if (frac) {
    v.add(`${intPart},${frac}`);
    v.add(`${group(intPart, '.')},${frac}`);
    v.add(`${group(intPart, ' ')},${frac}`);
  }
  const plain = s.replace('-', '');
  v.add(plain);
  if (!plain.includes('.')) {
    v.add(plain);
    v.add(group(plain, ','));
    v.add(group(plain, '.'));
  }
  return v;
}
function numberInText(s, places = 2) {
  for (const v of numberVariants(s, places)) {
    if (new RegExp(`(?<![\\d.,])${escapeRe(v)}(?!\\d|[.,]\\d)`).test(text)) return true;
  }
  return false;
}
function dateVariants(iso) {
  const [y, mo, d] = iso.split('-').map(Number);
  const m = MONTHS[mo - 1];
  const mon = m.slice(0, 3);
  const dd = String(d).padStart(2, '0');
  const mm = String(mo).padStart(2, '0');
  const forms = new Set([`${y}-${mm}-${dd}`, `${dd}/${mm}/${y}`, `${mm}/${dd}/${y}`, `${dd}.${mm}.${y}`,
    `${dd}-${mm}-${y}`, `${d}/${mo}/${y}`, `${mo}/${d}/${y}`, `${y}/${mm}/${dd}`]);
  for (const day of new Set([dd, String(d)])) {
    for (const f of [`${day} ${m} ${y}`, `${day} ${mon} ${y}`, `${m} ${day}, ${y}`, `${mon} ${day}, ${y}`,
      `${day}-${mon}-${y}`, `${mon} ${day} ${y}`, `${day} ${mon}. ${y}`]) forms.add(f);
  }
  return [...forms].map((f) => f.toLowerCase());
}
const dateInText = (iso) => dateVariants(iso).some((v) => text.includes(v));
const stringInText = (s) => text.includes(norm(s));
const compact = (s) => s.toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
const identifierInText = (s) => stringInText(s) || (compact(s).length >= 4 && compact(text).includes(compact(s)));
const currencyInText = (code) =>
  new RegExp(`\\b${code.toLowerCase()}\\b`).test(text) || (SYMBOLS[code] !== undefined && text.includes(SYMBOLS[code]));

const grounding = {
  vendor_name: stringInText(ex.vendor_name),
  invoice_number: identifierInText(ex.invoice_number),
  invoice_date: dateInText(ex.invoice_date),
  currency: currencyInText(ex.currency),
  subtotal: numberInText(ex.subtotal),
  tax: numberInText(ex.tax),
  total: numberInText(ex.total),
};
if (ex.vendor_tax_id !== null) grounding.vendor_tax_id = identifierInText(ex.vendor_tax_id);
if (ex.due_date !== null) grounding.due_date = dateInText(ex.due_date);
ex.line_items.forEach((li, i) => {
  grounding[`line_items[${i}].description`] = stringInText(li.description);
  grounding[`line_items[${i}].quantity`] = numberInText(li.quantity, 0) || numberInText(li.quantity);
  grounding[`line_items[${i}].unit_price`] = numberInText(li.unit_price);
  grounding[`line_items[${i}].amount`] = numberInText(li.amount);
});

return {
  json: {
    idempotency_key: delivery.idempotency_key,
    approval_id: delivery.approval_id,
    extraction: ex,
    grounding,
    usage: reply.usage || {},
    model: reply.model || '',
  },
};
