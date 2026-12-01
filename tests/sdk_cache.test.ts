import { describe, expect, test } from 'bun:test';
import type { PrivateKeyReference } from '@protontech/crypto';
import type { CachedCryptoMaterial } from '@protontech/drive-sdk';
import { BoundedCryptoCache, BoundedEntitiesCache } from '../src/sdk-cache';

function fakeKey(idx: number): PrivateKeyReference {
    return { _idx: idx } as unknown as PrivateKeyReference;
}

function fakeFileMaterial(idx: number): CachedCryptoMaterial {
    return {
        nodeKeys: {
            passphrase: `p${idx}`,
            key: fakeKey(idx),
            passphraseSessionKey: { data: new Uint8Array([idx & 0xff]), algorithm: 9 } as never,
            contentKeyPacket: new Uint8Array([1, 2, 3]),
        },
    };
}

function fakeFolderMaterial(idx: number): CachedCryptoMaterial {
    return {
        nodeKeys: {
            passphrase: `p${idx}`,
            key: fakeKey(idx),
            passphraseSessionKey: { data: new Uint8Array([idx & 0xff]), algorithm: 9 } as never,
            hashKey: new Uint8Array([4, 5, 6]),
        },
    };
}

describe('BoundedEntitiesCache', () => {
    test('separates folder and file LRU budgets and pins volume metadata until clear', async () => {
        const cache = new BoundedEntitiesCache(2, 2);
        await cache.setEntity('volume-v1', '{"volumeId":"v1"}');
        await cache.setEntity('node-f1', '{"uid":"f1","type":"folder"}', ['volume:v1', 'nodeParentUid:root']);
        await cache.setEntity('node-f2', '{"uid":"f2","type":"folder"}', ['volume:v1', 'nodeParentUid:root']);

        // Touch f1 so f2 becomes least recently used.
        expect(await cache.getEntity('node-f1')).toContain('"f1"');
        await cache.setEntity('node-f3', '{"uid":"f3","type":"folder"}', ['volume:v1', 'nodeParentUid:root']);

        await expect(cache.getEntity('node-f2')).rejects.toThrow('Entity not found');
        expect(await cache.getEntity('node-f1')).toContain('"f1"');
        expect(await cache.getEntity('node-f3')).toContain('"f3"');

        // Flood with files; folder entries and volume entry must stay intact.
        for (let i = 0; i < 10; i++) {
            await cache.setEntity(`node-file-${i}`, `{"uid":"file-${i}","type":"file"}`, ['volume:v1', 'nodeParentUid:f1']);
        }
        expect(await cache.getEntity('volume-v1')).toContain('"v1"');
        expect(await cache.getEntity('node-f1')).toContain('"f1"');
        expect(await cache.getEntity('node-f3')).toContain('"f3"');
        expect(cache.size).toBe(5); // 1 pinned + 2 folders + 2 files

        // Tag index stays consistent after evictions.
        const tagged = await Array.fromAsync(cache.iterateEntitiesByTag('nodeParentUid:f1'));
        expect(tagged.map((r) => r.key).sort()).toEqual(['node-file-8', 'node-file-9']);

        // clear() resets everything including pinned volume metadata.
        await cache.clear();
        expect(cache.size).toBe(0);
        await expect(cache.getEntity('volume-v1')).rejects.toThrow('Entity not found');
    });

    test('handles 20,000 tagged inserts in bounded memory without quadratic slowdown', async () => {
        const cache = new BoundedEntitiesCache(512, 128);
        const start = performance.now();
        for (let i = 0; i < 7000; i++) {
            await cache.setEntity(`node-d${i}`, `{"uid":"d${i}","type":"folder"}`, ['volume:v1', `nodeParentUid:d${Math.floor(i / 2)}`]);
        }
        for (let i = 0; i < 13000; i++) {
            await cache.setEntity(`node-f${i}`, `{"uid":"f${i}","type":"file"}`, ['volume:v1', `nodeParentUid:d${i % 7000}`]);
        }
        const elapsedMs = performance.now() - start;
        expect(cache.size).toBe(640);
        expect(elapsedMs).toBeLessThan(2000);
    });
});

describe('BoundedCryptoCache', () => {
    test('pins share and root keys, bounds folder/file keys, and clears evicted keys on drain', async () => {
        const cleared: number[] = [];
        const cache = new BoundedCryptoCache(async (key) => {
            cleared.push(key._idx);
        }, 2, 2);

        await cache.setEntity('shareKey-s1', {
            shareKey: { key: fakeKey(1), passphraseSessionKey: { data: new Uint8Array([1]), algorithm: 9 } as never },
        });
        cache.pinNode('root');
        await cache.setEntity('nodeKeys-root', fakeFolderMaterial(2));

        // Insert 3 folders (capacity 2) -> folder 10 evicted, queued as non-file key.
        await cache.setEntity('nodeKeys-d1', fakeFolderMaterial(10));
        await cache.setEntity('nodeKeys-d2', fakeFolderMaterial(11));
        await cache.setEntity('nodeKeys-d3', fakeFolderMaterial(12));

        // Insert 4 files (capacity 2) -> files 100 and 101 evicted as file keys.
        await cache.setEntity('nodeKeys-f1', fakeFileMaterial(100));
        await cache.setEntity('nodeKeys-f2', fakeFileMaterial(101));
        await cache.setEntity('nodeKeys-f3', fakeFileMaterial(102));
        await cache.setEntity('nodeKeys-f4', fakeFileMaterial(103));

        // Nothing cleared synchronously before drain!
        expect(cleared).toEqual([]);
        expect(cache.pendingFileKeyCount).toBe(2);

        // Mid-scan drain (includeAll=false) clears ONLY evicted file keys, preserving folder key 10 until request end.
        expect(await cache.drainPendingKeys(false)).toBe(2);
        expect(cleared).toEqual([100, 101]);
        expect(cache.pendingFileKeyCount).toBe(0);

        // Between-request drain (includeAll=true) clears evicted folder key 10.
        expect(await cache.drainPendingKeys(true)).toBe(1);
        expect(cleared).toEqual([100, 101, 10]);

        // Pinned share key and root folder key remain cached and never cleared.
        expect((await cache.getEntity('shareKey-s1')).shareKey?.key._idx).toBe(1);
        expect((await cache.getEntity('nodeKeys-root')).nodeKeys?.key._idx).toBe(2);
        expect(cache.size).toBe(6); // 2 pinned + 2 folders + 2 files

        // Overwriting a key with a new _idx queues the old key; re-inserting same _idx does not clear it.
        await cache.setEntity('nodeKeys-d2', fakeFolderMaterial(11));
        expect(await cache.drainPendingKeys(true)).toBe(0);
        await cache.setEntity('nodeKeys-d2', fakeFolderMaterial(15));
        expect(await cache.drainPendingKeys(true)).toBe(1);
        expect(cleared).toEqual([100, 101, 10, 11]);
    });
});
