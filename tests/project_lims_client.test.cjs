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

test('partially published sample shows both pending QC and its released result', () => {
  const sample = {name: 'SPL-LOCAL', label: 'Synthetic', qc_status: 'Pending',
    results: [{name: 'QC-LOCAL', status: 'PASS'}]};
  const markup = renderer(project(sample));
  assert.match(markup, /QC pending/);
  assert.match(markup, /QC-LOCAL.*<strong>PASS<\/strong>/);
  assert.doesNotMatch(renderer(project({...sample, qc_status: 'PASS'})), /QC pending/);
});

test('project summary separates sample outcomes, samples with results, and published libraries', () => {
  const markup = renderer({name: 'PRJ-LOCAL', received: 8, with_results: 5, pending: 3, published_libraries: 7,
    sample_qc: {PASS: 0, FAIL: 2, Pending: 6}, expected: 10, not_received: 2});
  assert.match(markup, /Samples: QC PASS<\/span>0/);
  assert.match(markup, /Samples: QC FAIL<\/span>2/);
  assert.match(markup, /Samples: QC Pending<\/span>6/);
  assert.match(markup, /Samples with QC results<\/span>5/);
  assert.match(markup, /Published library results<\/span>7/);
  assert.match(markup, /2 not yet received/);
  assert.doesNotMatch(markup, /Samples without QC results/);
});

test('legacy project summary does not present missing results as a sample outcome', () => {
  const markup = renderer({name: 'PRJ-LEGACY', received: 2, with_results: 1, pending: 1, published_libraries: 2});
  assert.match(markup, /Samples without QC results<\/span>1/);
  assert.match(markup, /Samples with QC results<\/span>1/);
  assert.match(markup, /Published library results<\/span>2/);
  assert.doesNotMatch(markup, /Samples: QC/);
});
