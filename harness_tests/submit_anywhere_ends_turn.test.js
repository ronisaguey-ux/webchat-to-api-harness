'use strict';
//
// A submit_answer ANYWHERE in a reply must end the turn.
//
// Measured bug: the loop only looked at parsed.toolCalls[0], so a reply that carried a
// work tool call alongside the final submit was read as "keep working". The harness then
// re-sent the tool prompt and the model replied with the same batch again — the endless
// system-prompt tool-call loop the caller was stuck in, ending only at the round budget.
//
const test = require('node:test');
const assert = require('node:assert');
const G = require('./_gateway');

test.after(() => G.stop());

const body = { model: 'deepseek webchat', messages: [{ role: 'user', content: 'fix foo.py' }] };

// Round 1 does real work (so the submit is credible). Round 2 is the bug: a work call
// AND a submit_answer in the SAME reply, with the work call first.
const WORK = () => [G.call('list_dir', { path: G.WORK })];
const WORK_THEN_SUBMIT = () => [
    G.call('list_dir', { path: G.WORK })
        + '\n```json\n' + JSON.stringify({ tool: 'submit_answer', params: { text: 'ALL DONE' } }) + '\n```',
];

test('a submit_answer after a work call in the same reply ends the turn', async () => {
    const r = await G.post('/v1/messages', body, [
        ...WORK(),
        ...WORK_THEN_SUBMIT(),
    ]);
    assert.strictEqual(r.status, 200, r.text.slice(0, 300));
    assert.match(r.text, /ALL DONE/, r.text.slice(0, 300));
    assert.ok(r.headers.get('x-harness-outcome') === null || r.headers.get('x-harness-outcome') === 'ok',
        'the turn must not be reported as an incomplete outcome: ' + r.headers.get('x-harness-outcome'));
});

test('the openai route also stops rather than looping to the round budget', async () => {
    // On this route the submit is seen and the turn ends; the separate "was real work done"
    // guard may then reject the claim (a different, correct rule). What must NOT happen is
    // the round_budget loop the caller was stuck in.
    const r = await G.post('/v1/chat/completions', { model: 'deepseek webchat', messages: body.messages }, [
        ...WORK(),
        ...WORK_THEN_SUBMIT(),
    ]);
    const outcome = r.headers.get('x-harness-outcome');
    assert.notStrictEqual(outcome, 'round_budget', 'the submit must be seen, not looped past: ' + r.text.slice(0, 200));
    assert.match(r.text, /ALL DONE/, r.text.slice(0, 300));
});
