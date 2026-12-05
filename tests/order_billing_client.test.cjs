'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../ngs_hub/ngs_hub/doctype/ngs_order/ngs_order.js'), 'utf8');

function setup(roles = ['NGS Internal Staff'], state = {}) {
  const buttons = [], calls = [], routes = [], messages = [], dialogs = [], handlers = {};
  let resolve, reject;
  const frappe = {user_roles: roles, ngs_item_details: {render() {}},
    ui: {form: {on: (name, value) => { handlers[name] = value; }}, Dialog: function(options) {
      Object.assign(this, options); this.show = () => {}; this.hide = () => { this.hidden = true; };
      this.get_primary_btn = () => ({prop: (_key, value) => { this.disabled = value; }});
      this.get_secondary_btn = () => ({prop() {}});
      this.$wrapper = {one() {}};
      dialogs.push(this);
    }},
    msgprint: value => messages.push(value), show_alert: value => messages.push(value), set_route: (...args) => routes.push(args),
    call: options => { calls.push(options); return new Promise((yes, no) => { resolve = yes; reject = no; }); },
  };
  const sandbox = {frappe, __: text => text, console, Promise, setTimeout, clearTimeout};
  vm.runInNewContext(source, sandbox);
  const frm = {doc: {name: 'ORDER-TEST', docstatus: 0, status: 'Draft', customer: 'CUST', items: [
    {name: 'ROW1', description: 'Sequencing', quantity: 2, unit_price: 208},
    {name: 'ROW2', project_type: 'WGS', quantity: 1, unit_price: 399},
  ]}, is_new: () => false, is_dirty: () => false,
  reload_doc: async () => { frm.reloaded = true; }, add_custom_button: (label, click, group) => buttons.push({label, click, group})};
  Object.assign(frm.doc, state);
  handlers['NGS Order'].refresh(frm);
  return {frappe, frm, buttons, calls, routes, messages, dialogs,
    shipment_terms: row => sandbox.show_mock_shipment_terms(frm, frm.doc.name, row),
    button: label => buttons.find(item => item.label === label),
    succeed: value => resolve({message: value}), fail: error => reject(error)};
}

test('FedEx fallback is opt-in and submitted for the selected shipment only', async () => {
  const env = setup();
  env.shipment_terms({name: 'SHP-TEST', direction: 'Inbound', status: 'Pending Terms'});
  const dialog = env.dialogs[0];
  assert.equal(dialog.fields.find(field => field.fieldname === 'allow_carrier_fallback').default, 0);
  const pending = dialog.primary_action({payer: 'Company', allow_freight: 1,
    allow_carrier_fallback: 1, estimated_cost: 40, reason: 'Authorized for this synthetic shipment'});
  assert.equal(env.calls[0].method, 'ngs_hub.api.shipments.confirm_terms');
  assert.equal(env.calls[0].type, 'POST');
  assert.equal(env.calls[0].args.shipment, 'SHP-TEST');
  assert.equal(env.calls[0].args.allow_carrier_fallback, 1);
  env.succeed({}); await pending;
});

test('billing controls are internal-only and cancelled orders cannot generate invoices', () => {
  const external = setup(['NGS External Customer']);
  assert(!external.button('Complete Order') && !external.button('Adjust Order') && !external.button('View Invoices'));
  const internal = setup();
  assert(!internal.button('Generate Invoice') && !internal.button('Complete Order'));
  assert.equal(internal.button('View Invoices').group, 'Invoices');
  assert.equal(internal.button('Adjust Order').group, 'Actions');
  const cancelled = setup(['NGS Internal Staff'], {status: 'Cancelled', purchase_authorization: 'PO-TEST'});
  assert(!cancelled.button('Complete Order') && !cancelled.button('Finalize Invoice') && !cancelled.button('Adjust Order'));
  const submitted = setup(['NGS Internal Staff'], {docstatus: 1, status: 'Submitted', purchase_authorization: 'PO-TEST'});
  assert(!submitted.button('Complete Order') && !submitted.button('Adjust Order'));
  const archived = setup(['NGS Internal Staff'], {docstatus: 1, status: 'Completed', purchase_authorization: 'PO-TEST'});
  assert(archived.button('Finalize Invoice') && archived.button('View Invoices'));
});

test('dirty order cannot generate or adjust from unsaved data', async () => {
  const env = setup(['NGS Internal Staff'], {status: 'In Progress', purchase_authorization: 'PO-TEST'});
  env.frm.is_dirty = () => true;
  await env.button('Complete Order').click(); env.button('Adjust Order').click();
  assert.equal(env.calls.length, 0); assert.equal(env.dialogs.length, 0); assert.equal(env.messages.length, 2);
});

test('invoice generation is POST, coalesces clicks and opens the archived record', async () => {
  const env = setup(['NGS Internal Staff'], {status: 'In Progress', purchase_authorization: 'PO-TEST'});
  const pending = env.button('Complete Order').click();
  await env.button('Complete Order').click();
  assert.equal(env.calls.length, 1); assert.equal(env.calls[0].type, 'POST');
  assert.equal(env.calls[0].args.order_name, 'ORDER-TEST');
  env.succeed({name: 'INV-2026-00001'}); await pending;
  assert.equal(JSON.stringify(env.routes[0]), JSON.stringify(['Form', 'NGS Invoice', 'INV-2026-00001']));
  assert.equal(env.frm.__ngs_invoice_busy, false);
});

test('failed invoice generation releases the client guard for a deliberate retry', async () => {
  const env = setup(['NGS Internal Staff'], {status: 'In Progress', purchase_authorization: 'PO-TEST'});
  const pending = env.button('Complete Order').click();
  env.fail(new Error('Missing invoice email')); await assert.rejects(pending, /Missing invoice email/);
  assert.equal(env.frm.__ngs_invoice_busy, false); assert.equal(env.routes.length, 0);
});

test('PO-backed completion reloads a pending freight order without opening an invoice', async () => {
  const env = setup(['NGS Internal Staff'], {status: 'In Progress', purchase_authorization: 'PO-TEST'});
  assert(!env.button('Generate Invoice'));
  const pending = env.button('Complete Order').click();
  assert.equal(env.calls[0].method, 'ngs_hub.api.invoicing.complete_order');
  env.succeed({completion_status: 'Pending Freight', pending_shipments: ['SHP-TEST']});
  await pending;
  assert.equal(env.routes.length, 0);
  assert.equal(env.frm.reloaded, true);
  const completed = setup(['NGS Internal Staff'], {status: 'Completed', purchase_authorization: 'PO-TEST'});
  assert(completed.button('Finalize Invoice'));
});

test('adjustment dialog preserves source identities and submits explicit zero/manual/remove choices', async () => {
  const env = setup(); env.button('Adjust Order').click(); const dialog = env.dialogs[0];
  const table = dialog.fields.find(field => field.fieldname === 'items');
  assert.equal(table.data[0].override_unit_price, 208);
  const pending = dialog.primary_action({items: [
    {row_name: 'ROW1', quantity: 2, remove: 1, use_price_override: 0},
    {row_name: 'ROW2', quantity: 1, use_price_override: 1, override_unit_price: 0},
  ], processing_fee: 25, processing_description: 'Handling', set_final_total: 1, final_total: 25, reason: 'Failed sample'});
  await dialog.primary_action({});
  assert.equal(env.calls.length, 1);
  const args = env.calls[0].args;
  assert.equal(args.final_total, 25); assert.equal(args.reason, 'Failed sample');
  assert.deepEqual(JSON.parse(args.items), [
    {name: 'ROW1', quantity: 0, use_price_override: 0, override_unit_price: 0},
    {name: 'ROW2', quantity: 1, use_price_override: 1, override_unit_price: 0},
  ]);
  env.succeed({}); await pending;
  assert(dialog.hidden && env.frm.reloaded); assert.equal(dialog.disabled, false);
});

test('final total is absent unless explicitly selected; failed adjustment keeps dialog and reenables button', async () => {
  const env = setup(); env.button('Adjust Order').click(); const dialog = env.dialogs[0];
  const pending = dialog.primary_action({items: [], reason: 'Correction'});
  assert(!Object.hasOwn(env.calls[0].args, 'final_total'));
  assert(!Object.hasOwn(env.calls[0].args, 'catalog_item'));
  env.fail(new Error('Void invoice first')); await assert.rejects(pending, /Void invoice first/);
  assert.equal(dialog.disabled, false); assert(!dialog.hidden && !env.frm.reloaded);
});

test('adjustment selects active administrative catalog services and submits only service and quantity', async () => {
  const env = setup(); env.button('Adjust Order').click(); const dialog = env.dialogs[0];
  const service = dialog.fields.find(field => field.fieldname === 'catalog_service');
  const quantity = dialog.fields.find(field => field.fieldname === 'catalog_quantity');
  assert.equal(service.options, 'NGS Service Catalog');
  assert.equal(service.get_query().filters.enabled, 1);
  assert.equal(service.get_query().filters.project_type, 'Custom Project');
  assert.equal(quantity.default, 1);
  assert.equal(quantity.mandatory_depends_on, 'eval:doc.catalog_service');

  const pending = dialog.primary_action({reason: 'Add administrative service', catalog_service: 'ADMIN-TEST',
    catalog_quantity: 2.5, items: [{row_name: 'ROW1', quantity: 2}]});
  const {method, type, args} = env.calls[0];
  assert.equal(method, 'ngs_hub.api.order_adjustments.adjust_order');
  assert.equal(type, 'POST');
  assert.deepEqual(JSON.parse(args.catalog_item), {service: 'ADMIN-TEST', quantity: 2.5});
  assert.deepEqual(JSON.parse(args.items), [
    {name: 'ROW1', quantity: 2, use_price_override: 0, override_unit_price: 0},
  ]);
  env.succeed({}); await pending;
  assert(dialog.hidden && env.frm.reloaded);
});

test('the staff adjustment sends a fixed discount separately from the after-discount target', async () => {
  const env = setup(['NGS Internal Staff'], {customer_discount_amount: 50});
  env.button('Adjust Order').click();
  const dialog = env.dialogs[0];
  assert.equal(dialog.fields.find(field => field.fieldname === 'customer_discount_amount').default, 50);
  assert.match(dialog.fields.find(field => field.fieldname === 'final_total').label, /After Discount/);

  const keep = dialog.primary_action({reason: 'Keep', customer_discount_amount: 50});
  assert(!Object.hasOwn(env.calls[0].args, 'customer_discount_amount'));
  env.succeed({}); await keep;

  const cancelDiscount = dialog.primary_action({reason: 'Remove', customer_discount_amount: 0});
  assert.equal(env.calls[1].args.customer_discount_amount, 0);
  env.succeed({}); await cancelDiscount;

  const replace = dialog.primary_action({
    reason: 'Adjust', customer_discount_amount: 25, set_final_total: 1, final_total: 491,
  });
  assert.equal(env.calls[2].args.customer_discount_amount, 25);
  assert.equal(env.calls[2].args.final_total, 491);
  env.succeed({}); await replace;
});
