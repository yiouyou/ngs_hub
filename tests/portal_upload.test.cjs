'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const page = fs.readFileSync(path.join(__dirname, '../ngs_hub/www/ngs_account.html'), 'utf8');
const helpers = page.slice(page.indexOf('  function uploadReason('), page.indexOf('  function refreshPurchaseChoices('));

function portal(fetch) {
  const sandbox = { fetch, FormData, frappe: { csrf_token: 'local' } };
  vm.runInNewContext(helpers, sandbox);
  return sandbox;
}

test('Frappe validation is readable and never displays tracebacks or HTML', () => {
  const { uploadReason } = portal();
  const failure = message => uploadReason(417, {
    exc: 'private traceback', _server_messages: JSON.stringify([JSON.stringify({ message })]),
  });
  assert.match(failure('This PDF cannot be uploaded as it contains unsafe content.'), /non-interactive PDF/);
  assert.equal(failure('Upload a cXML purchase order.'), 'Upload a cXML purchase order.');
  for (const message of ['<script>private</script>', 'Traceback: private', 'private'.repeat(80)]) {
    assert.doesNotMatch(failure(message), /private/);
  }
  assert.match(uploadReason(413, null), /too large/);
  assert.match(uploadReason(417, { exc_type: 'MaxFileSizeReachedError' }), /too large/);
  assert.match(uploadReason(403, null), /sign-in/);
  assert.match(uploadReason(429, {}), /attempts/);
  assert.match(uploadReason(502, null), /server/);
});

test('registration sends only the applicable PO reference even when FormData omits the selector', async () => {
  const requests = [];
  const { uploadFile, registrationUploadFields } = portal(async (url, { body }) => {
    requests.push([body.get('quote'), body.get('purpose'), body.get('po_file_id'), body.get('authorization')]);
    return Response.json({ message: { file_url: '/private/files/reg.xlsx', file_id: 'reg' } });
  });
  const file = new File(['sheet'], 'reg.xlsx');
  const submit = (data, po) => uploadFile(file, 'Registration', registrationUploadFields(data, po));
  await submit({ quote: 'Q1' }, { file_id: 'P1' });
  await submit({ quote: 'Q1', purchase_authorization: '' }, { file_id: 'P1' });
  await submit({ quote: 'Q1', purchase_authorization: 'NPA-1' }, null);
  assert.deepEqual(requests, [
    ['Q1', 'registration', 'P1', null],
    ['Q1', 'registration', null, 'NPA-1'],
  ]);
});

test('failed uploads can be retried; successful uploads are reused only for the same file', async () => {
  let calls = 0;
  const { uploadFile } = portal(async (url, request) => {
    calls++;
    assert.equal(request.body.get('is_private'), '1');
    if (calls === 1) throw new Error('offline');
    if (calls === 2) return new Response('<html>upstream unavailable</html>', { status: 502 });
    return Response.json({ message: { file_url: '/private/files/' + calls, file_id: 'id' + calls } });
  });
  assert.equal(await uploadFile(null, 'PO'), null);
  await assert.rejects(uploadFile(new File([], 'empty.pdf'), 'PO'), /PO: The file is empty/);
  const file = new File(['test'], 'test.pdf');
  const scope = { quote: 'Q1', purpose: 'po', kind: 'Standard' };
  await assert.rejects(uploadFile(file, 'PO', scope), /PO: Upload interrupted/);
  await assert.rejects(uploadFile(file, 'PO', scope), /PO \(HTTP 502\)/);
  assert.equal((await uploadFile(file, 'PO', scope)).file_id, 'id3');
  assert.equal((await uploadFile(file, 'PO', scope)).file_url, '/private/files/3');
  assert.equal((await uploadFile(new File(['new'], 'test.pdf'), 'PO', scope)).file_id, 'id4');
  assert.equal((await uploadFile(file, 'PO', { ...scope, quote: 'Q2' })).file_id, 'id5');
  assert.equal((await uploadFile(file, 'PO', { ...scope, kind: 'Blanket' })).file_id, 'id6');
});
