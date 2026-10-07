'use strict';
//
// The OpenAI route must emit progress DURING the turn, not only at the end.
//
// opencode uses POST /v1/chat/completions. Before this fix that route passed no
// onProgress and only opened the stream after handleRequest returned, so the caller saw
// no tool calls and no narration for the whole turn — a working turn looked frozen.
//
const test = require('node:test');
const assert = require('node:assert');
const G = require('./_gateway');

test.after(() => G.stop());

const FINAL = 'FINAL-ANSWER-XYZ';

test('a progress frame is emitted before the final answer frame', async () => {
    const replies = [
        G.call('list_dir', { path: G.WORK }),                       // round 1: real work
        G.fence({ tool: 'submit_answer', params: { text: FINAL } }), // round 2: the answer
    ];
    const r = await G.post('/v1/chat/completions',
        { model: 'deepseek webchat', messages: [{ role: 'user', content: 'do it' }], stream: true },
        replies);
    assert.strictEqual(r.status, 200, r.text.slice(0, 200));
    assert.match(String(r.headers.get('content-type') || ''), /text\/event-stream/);

    const toolIdx = r.text.indexOf('list_dir');
    const finalIdx = r.text.indexOf(FINAL);
    assert.ok(toolIdx !== -1, 'the tool call must appear in the stream at all — got: ' + r.text.slice(0, 400));
    assert.ok(finalIdx !== -1, 'the final answer must appear in the stream');
    assert.ok(toolIdx < finalIdx,
        `the tool-call progress frame must arrive BEFORE the final answer (tool@${toolIdx}, final@${finalIdx})`);
    assert.match(r.text, /data: \[DONE\]/, 'the stream must be terminated');
});
