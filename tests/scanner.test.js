const assert = require('node:assert/strict');
const test = require('node:test');
global.window = {};
require('../static/scanner.js');
const parse = window.EFOOTBALL_SCAN.parseRecognition;

test('score, clock, numeric club names and three-digit passing stats', () => {
  const data = parse({ text: '90:00\nClub 04 2 – 1 Town 1907\n123 Passes 108' });
  assert.deepEqual(data.score, [2, 1]);
  assert.deepEqual(data.stats.passes, [123, 108]);
});

test('accepts score plates and the OCR artifact from the VS icon', () => {
  assert.deepEqual(parse({ text: 'Full Time\n0 - 0' }).score, [0, 0]);
  assert.deepEqual(parse({ text: 'North 6 a1 South' }).score, [6, 1]);
});

test('ignores incomplete stat rows and competing scores', () => {
  assert.equal(parse({ text: 'Possession\n62 38' }).score, null);
  assert.equal(parse({ text: '2 - 1\n3 - 2' }).score, null);
  assert.equal(parse({ text: 'eFootball 2026\n18:45' }).score, null);
});

test('reassembles fragmented word boxes in spatial order', () => {
  const word = (text, x, y) => ({ text, bbox: { x0: x, x1: x + 10, y0: y, y1: y + 15 } });
  const words = [word('1', 100, 20), word('2', 5, 21), word('Possession', 50, 60),
    word('60', 100, 61), word('40', 5, 60)];
  const data = parse({ text: '2\n1\nPossession', words });
  assert.deepEqual(data, { score: [2, 1], stats: { possession: [40, 60] } });
});
