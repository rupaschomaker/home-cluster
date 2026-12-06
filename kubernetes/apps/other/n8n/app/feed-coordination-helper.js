'use strict';

// Draft only; not yet wired into n8n.
const http = require('node:http');
const net = require('node:net');
const fs = require('node:fs');
const path = require('node:path');

const script = fs.readFileSync(path.join(__dirname, 'feed-coordination.lua'), 'utf8');
const password = process.env.VALKEY_PASSWORD || '';
const host = process.env.VALKEY_HOST || '';
const port = Number(process.env.VALKEY_PORT || 6379);
const listenPort = Number(process.env.FEED_COORDINATION_PORT || 8091);
if (!password || !host || !Number.isInteger(port) || port < 1 || port > 65535 ||
    !Number.isInteger(listenPort) || listenPort < 1 || listenPort > 65535) {
  throw new Error('Invalid helper configuration');
}

function command(parts) {
  const buffers = parts.map(value => Buffer.from(String(value)));
  return Buffer.concat([Buffer.from(`*${buffers.length}\r\n`), ...buffers.flatMap(value =>
    [Buffer.from(`$${value.length}\r\n`), value, Buffer.from('\r\n')])]);
}

function callValkey(keys, args) {
  return new Promise((resolve, reject) => {
    const socket = net.createConnection({ host, port });
    let data = Buffer.alloc(0);
    let phase = 'auth';
    let finished = false;
    const fail = error => { socket.destroy(); reject(error); };
    socket.setTimeout(2000, () => fail(new Error('Valkey timeout')));
    socket.on('error', fail);
    socket.on('close', () => { if (!finished) fail(new Error('Valkey connection closed')); });
    socket.on('connect', () => socket.write(command(['AUTH', password])));
    socket.on('data', chunk => {
      data = Buffer.concat([data, chunk]);
      if (data.length > 131072) return fail(new Error('Valkey response too large'));
      const end = data.indexOf('\r\n');
      if (end < 0) return;
      const type = String.fromCharCode(data[0]);
      const header = data.subarray(1, end).toString();
      if (type === '-') return fail(new Error('Valkey command failed'));
      let value;
      let length = end + 2;
      if (type === '+') value = header;
      else if (type === '$') {
        const size = Number(header);
        if (!Number.isInteger(size) || size < 0 || size > 65536) return fail(new Error('Invalid Valkey response'));
        if (data.length < length + size + 2) return;
        value = data.subarray(length, length + size).toString();
        length += size + 2;
      } else return fail(new Error('Unexpected Valkey response'));
      data = data.subarray(length);
      if (phase === 'auth') {
        if (value !== 'OK') return fail(new Error('Valkey authentication failed'));
        phase = 'eval';
        socket.write(command(['EVAL', script, keys.length, ...keys, ...args]));
      } else {
        finished = true;
        socket.end();
        try { resolve(JSON.parse(value)); } catch { reject(new Error('Invalid script response')); }
      }
    });
  });
}

function validated(input) {
  const id = value => typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value);
  const milliseconds = (value, max) => Number.isSafeInteger(value) && value >= 1 && value <= max;
  const operation = input.operation;
  if (!id(input.workflowKey) || !id(input.runId) || !id(input.owner) || input.owner.length < 16) throw new Error('Invalid identity');
  const prefix = `feed-progress:${input.workflowKey}:${input.runId}`;
  const keys = [`feed-refresh-lock:${input.workflowKey}`, `feed-render-generation:${input.workflowKey}`,
    `feed-render-pointer:${input.workflowKey}`, `${prefix}:data`, `${prefix}:lease`, `${prefix}:items`];
  const args = [operation, input.owner];
  if (['acquire', 'renew'].includes(operation)) {
    if (!milliseconds(input.ttlMs, 900000)) throw new Error('Invalid lease TTL');
    args.push(input.ttlMs);
  } else if (operation === 'publish') {
    if (!/^\d{1,15}$/.test(String(input.generation)) || !id(input.candidateId) || !milliseconds(input.ttlMs, 604800000)) throw new Error('Invalid candidate');
    if (!Number.isSafeInteger(input.total) || input.total < 1 || input.total > 10000 ||
        input.completed !== input.total || input.failed !== 0) throw new Error('Invalid candidate counts');
    args.push(String(input.generation), input.candidateId, input.ttlMs, input.total, input.completed, input.failed);
  } else if (operation === 'progress_init') {
    if (!Number.isSafeInteger(input.total) || input.total < 0 || input.total > 10000) throw new Error('Invalid total');
    args.push(input.workflowKey, input.runId, input.total);
  } else if (operation === 'progress_item') {
    if (!id(input.itemId) || !['success', 'failed'].includes(input.result)) throw new Error('Invalid item');
    args.push(input.itemId, input.result);
  } else if (operation === 'progress_finish') {
    if (input.status !== 'failed' || !Number.isSafeInteger(input.total) || input.total < 1 ||
        input.total > 10000 || !Number.isSafeInteger(input.completed) || input.completed < 0 ||
        input.completed > input.total || !Number.isSafeInteger(input.failed) || input.failed < 0 ||
        input.failed > input.completed) throw new Error('Invalid progress counts');
    args.push(input.status, input.total, input.completed, input.failed);
  } else if (operation === 'progress_abort') {
    if (!['lease_lost', 'lease_renewal_failed', 'configuration_changed', 'generation_unavailable',
      'render_incomplete', 'dependency_failed', 'storage_failed', 'publication_failed',
      'article_failed'].includes(input.reason)) {
      throw new Error('Invalid abort reason');
    }
    const hasCounts = input.total !== undefined || input.completed !== undefined || input.failed !== undefined;
    if (hasCounts && (!Number.isSafeInteger(input.total) || input.total < 1 || input.total > 10000 ||
        !Number.isSafeInteger(input.completed) || input.completed < 0 || input.completed > input.total ||
        !Number.isSafeInteger(input.failed) || input.failed < 0 || input.failed > input.completed)) {
      throw new Error('Invalid abort counts');
    }
    args.push(input.reason, hasCounts ? input.total : '', hasCounts ? input.completed : '',
      hasCounts ? input.failed : '');
  } else if (!['release', 'read'].includes(operation)) throw new Error('Invalid operation');
  if (['progress_init', 'progress_item', 'progress_finish', 'progress_abort', 'publish'].includes(operation)) {
    args.push(new Date().toISOString());
  }
  return { keys, args };
}

const server = http.createServer((request, response) => {
  if (request.method !== 'POST' || request.url !== '/v1/coordinate') {
    response.writeHead(404).end();
    return;
  }
  let body = '';
  request.setEncoding('utf8');
  request.on('data', chunk => {
    body += chunk;
    if (Buffer.byteLength(body) > 16384) request.destroy();
  });
  request.on('end', async () => {
    try {
      const { keys, args } = validated(JSON.parse(body));
      const result = await callValkey(keys, args);
      response.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(result));
    } catch (error) {
      response.writeHead(error instanceof SyntaxError || /^Invalid /.test(error.message) ? 400 : 503)
        .end(JSON.stringify({ error: 'coordination request failed' }));
    }
  });
});
server.listen(listenPort, '127.0.0.1');
