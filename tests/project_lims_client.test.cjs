'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '../ngs_hub/www/ngs_account.html'), 'utf8');
const escapeSource = template.slice(template.indexOf('function escape(value)'), template.indexOf('function fillOptions'));
const projectSource = template.slice(template.indexOf('function returnOptions(choice)'), template.indexOf('function render(data)'));
const renderer = vm.runInNewContext(`${escapeSource}\n${projectSource}\nprojectCard`, {
  document: {createElement: () => ({
    set textContent(value) { this.value = String(value); },
    get innerHTML() { return this.value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'); },
  })},
});

function project(sample) {
  return {name: 'PRJ-LOCAL', received: 1, with_results: 1, batches: [{reference: 'BATCH', samples: [sample]}]};
}

test('published delivery is separate from QC and return shipment status', () => {
  const markup = renderer(project({name: 'SPL-LOCAL', label: 'Synthetic', results: [{name: 'QC-LOCAL', status: 'PASS',
    report: '/api/method/qc'}], deliverables: [{reference: '<Synthetic delivery>',
    download: '/api/method/ngs_hub.api.lims_handoff.download_deliverable?release=DRV-MOCK'}],
  return_shipment: {status: 'Dispatched', reference: 'RETURN-LOCAL'}}));
  assert.match(markup, />QC report<\/a>/);
  assert.match(markup, /href="\/api\/method\/ngs_hub.api.lims_handoff.download_deliverable\?release=DRV-MOCK"/);
  assert.match(markup, /Download deliverable: &lt;Synthetic delivery&gt;/);
  assert.match(markup, /Return: Dispatched \u00b7 RETURN-LOCAL/);
  assert.doesNotMatch(markup, /\/private\/files\//);
});

test('a legacy sample without a deliverable does not show an empty download control', () => {
  const markup = renderer(project({name: 'SPL-LEGACY', label: 'Legacy', results: []}));
  assert.match(markup, /QC pending/);
  assert.doesNotMatch(markup, /Download deliverable|Return:/);
});
