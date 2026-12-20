// Execute the unchanged native summary text consumer against actual shim responses.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {readFile} from 'node:fs/promises';
import {join} from 'node:path';
import test from 'node:test';
import {pathToFileURL} from 'node:url';

const source = process.env.STOOPWATCH_SENTRY_SOURCE;
const compiler = process.env.STOOPWATCH_TYPESCRIPT_MODULE;
const enabled = Boolean(source && compiler);

test('stock summary consumer renders saved Hunch attribution and hides an empty report', {skip: !enabled}, async () => {
  const ts = (await import(pathToFileURL(compiler).href)).default;
  const path = join(source, 'static/app/views/issueList/pages/inbox/issuePreview/issuePreviewSummary.tsx');
  const file = ts.createSourceFile(path, await readFile(path, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const node = file.statements.find(item => ts.isFunctionDeclaration(item) && item.name?.text === 'getIssueSummaryText');
  assert.ok(node, 'Pinned native summary consumer must exist');
  const script = ts.transpileModule(node.getText(file), {compilerOptions: {target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022}}).outputText;
  const {getIssueSummaryText} = await import(`data:text/javascript;base64,${Buffer.from(script).toString('base64')}`);
  const payloads = JSON.parse(execFileSync(process.env.STOOPWATCH_TEST_PYTHON || 'python3', ['-c', `
import json
import test_shim
from test_native_summary import saved_state
from stoopwatch_sentry.native_summary import issue_summary
print(json.dumps([issue_summary(test_shim.host.group, saved_state()), issue_summary(test_shim.host.group, {"autofix": None})]))
`], {cwd: new URL('..', import.meta.url), env: {...process.env, PYTHONPATH: 'tests:src:shim/src'}, encoding: 'utf8'}));
  const ready = getIssueSummaryText(payloads[0]);
  assert.match(ready.description, /^\*\*Hunch investigation\.\*\*/);
  assert.match(ready.description, /client retried a declined payment/);
  assert.match(ready.description, /Diagnosis \(likely\)/);
  assert.equal(ready.trace, '');
  assert.deepEqual(getIssueSummaryText(payloads[1]), {description: '', trace: ''});
});

test('stock inbox summary query does not retry or poll the not-ready response', {skip: !enabled}, async () => {
  const ts = (await import(pathToFileURL(compiler).href)).default;
  const path = join(source, 'static/app/views/issueList/pages/inbox/issuePreview/issuePreview.tsx');
  const file = ts.createSourceFile(path, await readFile(path, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  let summaryQuery;
  const visit = node => {
    if (ts.isVariableDeclaration(node) && node.name.getText(file).includes('data: summary') && node.initializer) {
      summaryQuery = node.initializer.getText(file);
    }
    ts.forEachChild(node, visit);
  };
  visit(file);
  assert.ok(summaryQuery?.includes('/issues/$issueId/summarize/'));
  assert.match(summaryQuery, /retry:\s*false/);
  assert.match(summaryQuery, /staleTime:\s*30_000/);
  assert.doesNotMatch(summaryQuery, /refetchInterval/);
});
