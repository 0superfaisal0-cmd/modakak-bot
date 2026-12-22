"""Lease-protected encrypted queue records for a dedicated Upstash Redis database."""
import asyncio
import hashlib
import json
import secrets
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken

_RENEW = "if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('PEXPIRE',KEYS[1],ARGV[2]) else return 0 end"
_RELEASE = "if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) else return 0 end"
_COMMIT = """if redis.call('GET',KEYS[1]) ~= ARGV[1] then return 0 end
local changes = tonumber(ARGV[2])
local offset = 3
for i=1,changes do
  redis.call('HSET',KEYS[2],ARGV[offset],ARGV[offset+1])
  offset = offset + 2
end
for i=offset,#ARGV do
  redis.call('HDEL',KEYS[2],ARGV[i])
end
return 1"""


class QueueStoreError(Exception):
    """A storage error safe to log without request data or secrets."""


class QueueStore:
    TTL_MS = 60_000
    RENEW_SECONDS = 15
    MAX_REQUEST_BYTES = 2_000_000   # deliberately below Upstash's documented 10 MB

    def __init__(self, endpoint, token, encryption_key, *, transport=None):
        url = urlsplit(endpoint)
        if (url.scheme != 'https' or not url.hostname or not url.hostname.endswith('.upstash.io')
                or url.username or url.password or url.port or url.path not in ('', '/')
                or url.query or url.fragment):
            raise QueueStoreError('bad queue storage endpoint')
        if not token or not encryption_key:
            raise QueueStoreError('missing queue storage credentials')
        try:
            self._cipher = Fernet(encryption_key.encode('ascii'))
        except (ValueError, TypeError, UnicodeError):
            raise QueueStoreError('bad queue encryption key') from None
        self._nonce = secrets.token_urlsafe(32)
        self._lease = '{modaqaq-queue}:lease:1'
        self._records = '{modaqaq-queue}:records:2'
        self._digests = {}
        self._client = httpx.AsyncClient(
            base_url=endpoint.rstrip('/') + '/', headers={'Authorization': 'Bearer ' + token},
            timeout=httpx.Timeout(5.0), follow_redirects=False, transport=transport,
        )

    async def _cmd(self, *command):
        try:
            data = json.dumps(command, separators=(',', ':')).encode('ascii')
            if len(data) > self.MAX_REQUEST_BYTES:
                raise QueueStoreError('queue storage request too large')
            response = await self._client.post('', content=data, headers={'Content-Type': 'application/json'})
            response.raise_for_status()
            value = response.json()
            if not isinstance(value, dict) or 'result' not in value or value.get('error'):
                raise QueueStoreError('queue storage command rejected')
            return value['result']
        except (httpx.HTTPError, ValueError):
            raise QueueStoreError('queue storage request failed') from None

    @staticmethod
    def _encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')

    async def acquire(self, max_wait=100):
        loop = asyncio.get_running_loop()
        until = loop.time() + max_wait
        while True:
            result = await self._cmd('SET', self._lease, self._nonce, 'NX', 'PX', self.TTL_MS)
            if result == 'OK':
                return
            if loop.time() >= until:
                raise QueueStoreError('another queue writer still owns the lease')
            await asyncio.sleep(min(2.0, max(0.0, until - loop.time())))

    async def renew(self):
        if not await self._cmd('EVAL', _RENEW, 1, self._lease, self._nonce, self.TTL_MS):
            raise QueueStoreError('queue lease expired')

    async def load(self):
        await self.renew()
        records = {}
        cursor = '0'
        while True:
            page = await self._cmd('HSCAN', self._records, cursor, 'COUNT', 32)
            if not isinstance(page, list) or len(page) != 2 or not isinstance(page[1], list) or len(page[1]) % 2:
                raise QueueStoreError('unexpected queue storage page')
            cursor, values = str(page[0]), page[1]
            records.update(zip(values[::2], values[1::2]))
            if cursor == '0':
                break
            await self.renew()
        if not records:
            self._digests.clear()
            return None
        try:
            plaintext = {k: self._cipher.decrypt(value.encode('ascii')) for k, value in records.items()}
            meta = json.loads(plaintext['meta'])
            order = meta.pop('order')
            if (meta.get('v') != 2 or not isinstance(order, list) or len(order) != len(set(order))
                    or set(order) != set(plaintext) - {'meta'}):
                raise ValueError
            items = [json.loads(plaintext[k]) for k in order]
            if any(row.get('_store_id') != ident for row, ident in zip(items, order)):
                raise ValueError
            meta['items'] = items
            self._digests = {k: hashlib.sha256(raw).digest() for k, raw in plaintext.items()}
            return meta
        except (ValueError, KeyError, InvalidToken, UnicodeError, AttributeError, TypeError):
            raise QueueStoreError('queue snapshot invalid or not decryptable') from None

    async def save(self, state):
        updates = []
        current = {}

        def add(key, data):
            raw = self._encode(data)
            digest = hashlib.sha256(raw).digest()
            current[key] = digest
            if self._digests.get(key) != digest:
                updates.extend([key, self._cipher.encrypt(raw).decode('ascii')])

        order = []
        for row in state['items']:
            if '_store_id' not in row:
                row['_store_id'] = secrets.token_hex(16)
            ident = row['_store_id']
            order.append(ident)
            add(ident, row)
        add('meta', {**{k: v for k, v in state.items() if k != 'items'}, 'order': order})
        removals = [k for k in self._digests if k not in current]
        if not await self._cmd('EVAL', _COMMIT, 2, self._lease, self._records,
                               self._nonce, len(updates) // 2, *updates, *removals):
            raise QueueStoreError('queue lease expired before saving')
        self._digests = current

    async def close(self):
        try:
            await self._cmd('EVAL', _RELEASE, 1, self._lease, self._nonce)
        finally:
            await self._client.aclose()
