const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');

// Execute the actual github-script body with runner/API boundaries replaced.
// This catches activation failures without exposing a token or updating a board.
const workflow = readFileSync(join(__dirname, '../workflows/project-board.yml'), 'utf8');
const marker = '          script: |\n';
assert.ok(workflow.includes(marker));
const script = workflow.slice(workflow.indexOf(marker) + marker.length).replace(/^ {12}/gm, '');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const run = new AsyncFunction('require', 'process', 'context', 'core', 'github', 'getOctokit', script);

function runner({ event = 'pull_request_review', installed = false, workflowPresent = false,
  token = '', dryRun = 'false' } = {}) {
  const calls = [];
  const notices = [];
  const summaries = [];
  const github = {};
  const projectGraphql = async () => {};
  const getOctokit = (credential) => {
    assert.equal(credential, 'offline-fake');
    return { graphql: projectGraphql };
  };
  const core = {
    notice: (message) => notices.push(message),
    info: () => {},
    summary: {
      addHeading(value) { summaries.push(value); return this; },
      addRaw(value) { summaries.push(value); return this; },
      async write() {},
    },
  };
  const load = (name) => {
    if (name === 'node:fs') return { existsSync(path) {
      if (path === './.github/scripts/project-board.cjs') return installed;
      if (path === './.github/workflows/project-board.yml') return workflowPresent;
      throw new Error(`Unexpected installation path: ${path}`);
    } };
    assert.equal(name, './.github/scripts/project-board.cjs');
    if (!installed) throw new Error('MODULE_NOT_FOUND: project-board.cjs');
    return { reconcile: async (args) => {
      calls.push(args);
      return { dryRun: args.dryRun, issues: 0, pullRequests: 0, changes: [] };
    } };
  };
  return {
    calls, notices, summaries, github, projectGraphql,
    run: () => run(load, { env: { PROJECTS_TOKEN: token, DRY_RUN: dryRun } },
      { eventName: event, repo: { owner: 'UTMIST', repo: 'Misty' } }, core, github, getOctokit),
  };
}

for (const token of ['', 'offline-fake']) {
  test(`a review before installation skips reconciliation with token configured: ${Boolean(token)}`, async () => {
    const f = runner({ token });
    await f.run();
    assert.equal(f.calls.length, 0);
    assert.match(f.notices.join('\n'), /not installed/);
    assert.match(f.summaries.join('\n'), /Skipping this review event/);
  });
}

test('PR events, reviews and manual runs reconcile with the intended credentials and write mode', async () => {
  for (const [event, dryRun] of [['workflow_run', 'false'], ['pull_request_review', 'false'], ['workflow_dispatch', 'true']]) {
    const f = runner({ event, dryRun, installed: true, workflowPresent: true, token: 'offline-fake' });
    await f.run();
    assert.equal(f.calls.length, 1);
    assert.equal(f.calls[0].dryRun, dryRun === 'true');
    assert.equal(f.calls[0].github, f.github);
    assert.equal(f.calls[0].graphql, f.projectGraphql);
    assert.deepEqual(f.notices, []);
  }
});

test('a missing installed script and non-review activation failures remain visible', async () => {
  for (const config of [
    { workflowPresent: true },
    { event: 'schedule' },
    { event: 'workflow_dispatch' },
    { event: 'workflow_run' },
    { event: 'issues' },
  ]) {
    const f = runner({ ...config, token: 'offline-fake' });
    await assert.rejects(f.run(), /MODULE_NOT_FOUND/);
    assert.equal(f.calls.length, 0);
    assert.deepEqual(f.notices, []);
  }
});

test('installed automation still fails on missing project credentials', async () => {
  const f = runner({ installed: true, workflowPresent: true });
  await assert.rejects(f.run(), /PROJECTS_TOKEN is required/);
  assert.equal(f.calls.length, 0);
});

const labelWorkflow = readFileSync(join(__dirname, '../workflows/zone-label.yml'), 'utf8');
const [resolveBody, sizeBody] = labelWorkflow.split(marker).slice(1).map(block =>
  block.split(/\n(?= {0,11}\S)/)[0].replace(/^ {12}/gm, ''));
const resolvePRs = new AsyncFunction('github', 'context', resolveBody);
const labelSize = new AsyncFunction('github', 'context', 'process', 'core', sizeBody);

test('a fork signal with no attached PR numbers resolves only open PRs on that repository and branch', async () => {
  const repo = { owner: 'org', repo: 'repo' };
  const run = { head_repository: { id: 17, owner: { login: 'fork' } }, head_branch: 'topic', pull_requests: [] };
  const context = { repo, payload: { workflow_run: run } };
  const list = () => {};
  const github = { rest: { pulls: { list } }, paginate: async (method, options) => {
    assert.equal(method, list);
    assert.deepEqual(options, { ...repo, state: 'open', per_page: 100, head: 'fork:topic' });
    return [
      { number: 4, head: { repo: { id: 17 }, ref: 'topic' } },
      { number: 5, head: { repo: { id: 18 }, ref: 'topic' } },
      { number: 6, head: { repo: { id: 17 }, ref: 'other' } },
      { number: 7, head: { repo: null, ref: 'topic' } },
    ];
  } };
  assert.deepEqual(await resolvePRs(github, context), [4]);
  run.head_repository = null;
  assert.deepEqual(await resolvePRs(github, context), []);
});

test('size uses the current PR and preserves unrelated labels', async () => {
  const repo = { owner: 'org', repo: 'repo' };
  const calls = [];
  const pr = { state: 'open', additions: 7, deletions: 4, labels: [{ name: 'size/l' }, { name: 'on hold' }] };
  const github = { rest: {
    pulls: { get: async args => {
      assert.deepEqual(args, { ...repo, pull_number: 4 });
      return { data: pr };
    } },
    issues: {
      removeLabel: async args => calls.push(['remove', args]),
      addLabels: async args => calls.push(['add', args]),
    },
  } };
  const run = () => labelSize(github, { repo }, { env: { PR_NUMBER: '4' } },
    { setOutput: (name, value) => calls.push([name, value]) });
  await run();
  assert.deepEqual(calls, [
    ['open', true],
    ['remove', { ...repo, issue_number: 4, name: 'size/l' }],
    ['add', { ...repo, issue_number: 4, labels: ['size/s'] }],
  ]);
  calls.length = 0;
  pr.state = 'closed';
  await run();
  assert.deepEqual(calls, [['open', false]]);
});
