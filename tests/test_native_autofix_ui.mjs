// Run unchanged Sentry section logic against actual backend projections.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {readFile} from 'node:fs/promises';
import {join} from 'node:path';
import test from 'node:test';
import {pathToFileURL} from 'node:url';

const source = process.env.STOOPWATCH_SENTRY_SOURCE;
const compiler = process.env.STOOPWATCH_TYPESCRIPT_MODULE;

test('stock Autofix distinguishes active stages, actual reports and real failures', {skip: !source || !compiler}, async () => {
  const ts = (await import(pathToFileURL(compiler).href)).default;
  const functions = async (relative, names) => {
    const filename = join(source, relative);
    const file = ts.createSourceFile(filename, await readFile(filename, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    return names.map(name => {
      const node = file.statements.find(item => ts.isFunctionDeclaration(item) && item.name?.text === name);
      assert.ok(node, `Pinned native function ${name} must exist`);
      return node.getText(file);
    }).join('\n');
  };
  const code = await functions('static/app/components/events/autofix/useExplorerAutofix.tsx',
    ['sectionStepFor', 'mergeFilePatches', 'buildSection', 'getStepSections', 'isCodeChangesSection', 'isLastBlockOfSection'])
    + '\n' + await functions('static/app/views/seerExplorer/utils.tsx', ['collectArtifacts'])
    + '\n' + await functions('static/app/utils/defined.tsx', ['defined'])
    + '\nexport {getStepSections};';
  const script = ts.transpileModule(code, {compilerOptions: {target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022}}).outputText;
  const {getStepSections} = await import(`data:text/javascript;base64,${Buffer.from(script).toString('base64')}`);
  const cases = JSON.parse(execFileSync(process.env.STOOPWATCH_TEST_PYTHON || 'python3', ['tests/native_browser_payloads.py'],
    {cwd: new URL('..', import.meta.url), env: {...process.env, PYTHONPATH: 'src:shim/src'}, encoding: 'utf8'}));
  for (const [name, state] of Object.entries(cases)) {
    const sections = getStepSections(state.blocks, state);
    const stage = state.metadata.stopping_point;
    const current = sections.find(section => section.step === stage);
    assert.ok(current, `${name}: native stage exists`);
    const status = name.endsWith('running') || name.endsWith('queued') ? 'processing' : name.endsWith('failed') ? 'error' : 'completed';
    assert.equal(current.status, status, `${name}: native status agrees with backend work`);
    assert.ok(state.metadata.hunch, `${name}: owned UI state remains available outside native artifacts`);
    assert.equal(sections.flatMap(section => section.artifacts).some(artifact => artifact.key === 'hunch'), false);
    if (status === 'processing') assert.equal(current.artifacts.length, 0, `${name}: previous findings cannot prematurely finish active work`);
    if (status === 'completed' && stage !== 'code_changes') assert.ok(current.artifacts.some(artifact => artifact.key === stage));
  }
});
