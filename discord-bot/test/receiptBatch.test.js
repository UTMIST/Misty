import assert from 'node:assert/strict';
import { test } from 'node:test';
import { LoggerProvider } from '@opentelemetry/sdk-logs';
import { receiptBatch } from '../src/receiptBatch.js';

test('a missing callback cannot strand a full queue, and late success cannot double count', async () => {
  let late;
  let drained;
  const nextBatch = new Promise((resolve) => {
    drained = resolve;
  });
  const processor = receiptBatch(
    {
      export([record], done) {
        if (!late) late = done;
        else {
          done({ code: 0 });
          drained(record.attributes.event_id);
        }
      },
      async shutdown() {},
    },
    { capacity: 1, batchSize: 1, deadline: 5 },
  );
  const provider = new LoggerProvider({ processors: [processor] });
  const logger = provider.getLogger('misty');
  const metrics = new Map();
  const register = (name) => ({ addCallback: (observe) => metrics.set(name, observe) });
  processor.observe({ createObservableGauge: register, createObservableCounter: register });
  for (const event_id of ['blocked', 'next', 'dropped']) {
    logger.emit({ attributes: { event_id, traffic: 'member' } });
  }
  let timeout;
  try {
    const stalled = new Promise((resolve) => {
      timeout = setTimeout(() => resolve('stalled'), 1000);
    });
    assert.equal(await Promise.race([nextBatch, stalled]), 'next');
    late({ code: 0 });
    const totals = {};
    for (const [name, sample] of metrics) sample({ observe: (value) => (totals[name] = value) });
    assert.deepEqual(totals, {
      'misty.receipt.offered': 3,
      'misty.receipt.dropped': 1,
      'misty.receipt.pending': 0,
      'misty.receipt.unconfirmed': 1,
    });
  } finally {
    clearTimeout(timeout);
    await provider.shutdown();
  }
});

test('stalled log export counts queue drops by traffic and keeps ambiguous delivery separate', async () => {
  const rows = [];
  let release;
  const processor = receiptBatch(
    {
      export([record], done) {
        rows.push(record);
        const id = record.attributes.event_id;
        if (id === 'blocked') release = () => done({ code: 0 });
        else done({ code: id === 'lost-ack' ? 1 : 0 });
      },
      async shutdown() {},
    },
    { capacity: 2, batchSize: 1 },
  );
  const provider = new LoggerProvider({ processors: [processor] });
  const logger = provider.getLogger('misty');
  const emit = (event_id, traffic = 'synthetic') =>
    logger.emit({ attributes: { event_id, traffic } });
  const metrics = new Map();
  const register = (name) => ({ addCallback: (observe) => metrics.set(name, observe) });
  processor.observe({ createObservableGauge: register, createObservableCounter: register });
  function snapshot(traffic) {
    const values = {};
    for (const [name, sample] of metrics) {
      sample({
        observe(value, labels) {
          assert.deepEqual(Object.keys(labels), ['traffic']);
          if (labels.traffic === traffic) values[name] = value;
        },
      });
    }
    return values;
  }
  emit('blocked');
  emit('queued-1');
  emit('queued-2');
  for (let i = 0; i < 20; i++) emit('missing');
  emit('missing', 'member');
  assert.deepEqual(snapshot('synthetic'), {
    'misty.receipt.offered': 23,
    'misty.receipt.dropped': 20,
    'misty.receipt.pending': 3,
    'misty.receipt.unconfirmed': 0,
  });
  // Draining the queue during shutdown cannot acknowledge the batch that
  // already left it. Only its own callback can clear this pending count.
  await provider.forceFlush();
  assert.equal(snapshot('synthetic')['misty.receipt.pending'], 1);
  release();
  emit('clean', 'background');
  emit('lost-ack');
  await provider.forceFlush();
  emit('next');
  emit('other-class', 'member');
  await provider.forceFlush();
  assert.deepEqual(
    rows.map(({ attributes }) => [attributes.event_id, attributes.dropped_before]),
    [
      ['blocked', 0],
      ['queued-1', 0],
      ['queued-2', 0],
      ['clean', 0],
      ['lost-ack', 20],
      ['next', 0],
      ['other-class', 1],
    ],
  );
  assert.ok(rows.every((row) => row.droppedAttributesCount === 0));
  assert.deepEqual(snapshot('synthetic'), {
    'misty.receipt.offered': 25,
    'misty.receipt.dropped': 20,
    'misty.receipt.pending': 0,
    'misty.receipt.unconfirmed': 1,
  });
  await provider.shutdown();
});
