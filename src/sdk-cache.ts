import type { PrivateKeyReference } from '@protontech/crypto';
import type { CachedCryptoMaterial, EntityResult, ProtonDriveCache } from '@protontech/drive-sdk';

interface TaggedEntry<T> {
    value: T;
    tags: string[];
}

function attachTags(byTag: Map<string, Set<string>>, key: string, tags: string[]): void {
    for (const tag of tags) {
        let bucket = byTag.get(tag);
        if (!bucket) {
            bucket = new Set<string>();
            byTag.set(tag, bucket);
        }
        bucket.add(key);
    }
}

function detachTags(byTag: Map<string, Set<string>>, key: string, tags: string[]): void {
    for (const tag of tags) {
        const bucket = byTag.get(tag);
        if (!bucket) continue;
        bucket.delete(key);
        if (bucket.size === 0) byTag.delete(tag);
    }
}

/**
 * O(1) bounded LRU cache for serialized SDK node/volume entities.
 * Replaces the SDK's unbounded dev-only MemoryCache (whose tag updates are O(tags)).
 */
export class BoundedEntitiesCache implements ProtonDriveCache<string> {
    private pinned = new Map<string, TaggedEntry<string>>();
    private folders = new Map<string, TaggedEntry<string>>();
    private files = new Map<string, TaggedEntry<string>>();
    private byTag = new Map<string, Set<string>>();

    constructor(
        private readonly maxFolders = 1024,
        private readonly maxFiles = 128,
    ) {}

    async clear(): Promise<void> {
        this.pinned.clear();
        this.folders.clear();
        this.files.clear();
        this.byTag.clear();
    }

    private deleteKey(key: string): void {
        const entry = this.pinned.get(key) ?? this.folders.get(key) ?? this.files.get(key);
        if (!entry) return;
        this.pinned.delete(key);
        this.folders.delete(key);
        this.files.delete(key);
        if (entry.tags.length > 0) detachTags(this.byTag, key, entry.tags);
    }

    private evictOverflow(bucket: Map<string, TaggedEntry<string>>, limit: number): void {
        while (bucket.size > limit) {
            const oldest = bucket.keys().next().value;
            if (oldest === undefined) break;
            this.deleteKey(oldest);
        }
    }

    async setEntity(key: string, value: string, tags?: string[]): Promise<void> {
        this.deleteKey(key);
        const storedTags = tags && tags.length > 0 ? [...tags] : [];
        const entry: TaggedEntry<string> = { value, tags: storedTags };
        if (key.startsWith('volume-')) {
            this.pinned.set(key, entry);
        } else if (value.includes('"type":"folder"')) {
            this.folders.set(key, entry);
            this.evictOverflow(this.folders, this.maxFolders);
        } else {
            this.files.set(key, entry);
            this.evictOverflow(this.files, this.maxFiles);
        }
        if (storedTags.length > 0) attachTags(this.byTag, key, storedTags);
    }

    async getEntity(key: string): Promise<string> {
        const pinned = this.pinned.get(key);
        if (pinned) return pinned.value;
        const folder = this.folders.get(key);
        if (folder) {
            this.folders.delete(key);
            this.folders.set(key, folder);
            return folder.value;
        }
        const file = this.files.get(key);
        if (file) {
            this.files.delete(key);
            this.files.set(key, file);
            return file.value;
        }
        throw new Error('Entity not found');
    }

    async *iterateEntities(keys: string[]): AsyncGenerator<EntityResult<string>> {
        for (const key of keys) {
            try {
                const value = await this.getEntity(key);
                yield { key, ok: true, value };
            } catch (error) {
                yield { key, ok: false, error: `${error}` };
            }
        }
    }

    async *iterateEntitiesByTag(tag: string): AsyncGenerator<EntityResult<string>> {
        const bucket = this.byTag.get(tag);
        if (!bucket || bucket.size === 0) return;
        yield* this.iterateEntities([...bucket]);
    }

    async removeEntities(keys: string[]): Promise<void> {
        for (const key of keys) this.deleteKey(key);
    }

    get size(): number {
        return this.pinned.size + this.folders.size + this.files.size;
    }
}

function extractPrivateKey(value: CachedCryptoMaterial): PrivateKeyReference | undefined {
    return value.nodeKeys?.key ?? value.shareKey?.key ?? value.publicShareKey?.key;
}

/**
 * Bounded LRU crypto cache that pairs evictions with deferred CryptoProxy.clearKey()
 * so OpenPGP private keys never accumulate unboundedly in CryptoApi.keyStore.
 */
export class BoundedCryptoCache implements ProtonDriveCache<CachedCryptoMaterial> {
    private pinned = new Map<string, TaggedEntry<CachedCryptoMaterial>>();
    private folders = new Map<string, TaggedEntry<CachedCryptoMaterial>>();
    private files = new Map<string, TaggedEntry<CachedCryptoMaterial>>();
    private byTag = new Map<string, Set<string>>();
    private pinnedNodeKeys = new Set<string>();
    private pendingFileKeys = new Map<number, PrivateKeyReference>();
    private pendingOtherKeys = new Map<number, PrivateKeyReference>();

    constructor(
        private readonly clearKey: (key: PrivateKeyReference) => Promise<void>,
        private readonly maxFolders = 512,
        private readonly maxFiles = 64,
    ) {}

    pinNode(nodeUid: string): void {
        const cacheKey = `nodeKeys-${nodeUid}`;
        this.pinnedNodeKeys.add(cacheKey);
        const existing = this.folders.get(cacheKey) ?? this.files.get(cacheKey);
        if (existing) {
            this.folders.delete(cacheKey);
            this.files.delete(cacheKey);
            this.pinned.set(cacheKey, existing);
        }
    }

    get pendingFileKeyCount(): number {
        return this.pendingFileKeys.size;
    }

    get size(): number {
        return this.pinned.size + this.folders.size + this.files.size;
    }

    private isPinnedKey(key: string): boolean {
        return !key.startsWith('nodeKeys-') || this.pinnedNodeKeys.has(key);
    }

    private queueKey(keyRef: PrivateKeyReference | undefined, isFileEviction: boolean): void {
        if (!keyRef || typeof keyRef._idx !== 'number') return;
        if (isFileEviction) {
            if (!this.pendingOtherKeys.has(keyRef._idx)) {
                this.pendingFileKeys.set(keyRef._idx, keyRef);
            }
        } else {
            this.pendingFileKeys.delete(keyRef._idx);
            this.pendingOtherKeys.set(keyRef._idx, keyRef);
        }
    }

    private deleteKey(key: string, queueForClear: boolean, isFileEviction: boolean, keepIdx?: number): void {
        const entry = this.pinned.get(key) ?? this.folders.get(key) ?? this.files.get(key);
        if (!entry) return;
        this.pinned.delete(key);
        this.folders.delete(key);
        this.files.delete(key);
        if (entry.tags.length > 0) detachTags(this.byTag, key, entry.tags);
        if (queueForClear) {
            const keyRef = extractPrivateKey(entry.value);
            if (keyRef && keyRef._idx !== keepIdx) {
                this.queueKey(keyRef, isFileEviction);
            }
        }
    }

    private evictOverflow(bucket: Map<string, TaggedEntry<CachedCryptoMaterial>>, limit: number, isFileBucket: boolean): void {
        while (bucket.size > limit) {
            const oldest = bucket.keys().next().value;
            if (oldest === undefined) break;
            this.deleteKey(oldest, true, isFileBucket);
        }
    }

    async clear(): Promise<void> {
        for (const map of [this.pinned, this.folders, this.files]) {
            for (const entry of map.values()) {
                this.queueKey(extractPrivateKey(entry.value), false);
            }
            map.clear();
        }
        this.byTag.clear();
    }

    async setEntity(key: string, value: CachedCryptoMaterial, tags?: string[]): Promise<void> {
        const incomingKey = extractPrivateKey(value);
        if (incomingKey && typeof incomingKey._idx === 'number') {
            this.pendingFileKeys.delete(incomingKey._idx);
            this.pendingOtherKeys.delete(incomingKey._idx);
        }
        this.deleteKey(key, true, false, incomingKey?._idx);
        const storedTags = tags && tags.length > 0 ? [...tags] : [];
        const entry: TaggedEntry<CachedCryptoMaterial> = { value, tags: storedTags };
        if (this.isPinnedKey(key)) {
            this.pinned.set(key, entry);
        } else if (value.nodeKeys?.hashKey !== undefined) {
            this.folders.set(key, entry);
            this.evictOverflow(this.folders, this.maxFolders, false);
        } else {
            this.files.set(key, entry);
            this.evictOverflow(this.files, this.maxFiles, true);
        }
        if (storedTags.length > 0) attachTags(this.byTag, key, storedTags);
    }

    async getEntity(key: string): Promise<CachedCryptoMaterial> {
        const pinned = this.pinned.get(key);
        if (pinned) return pinned.value;
        const folder = this.folders.get(key);
        if (folder) {
            this.folders.delete(key);
            this.folders.set(key, folder);
            return folder.value;
        }
        const file = this.files.get(key);
        if (file) {
            this.files.delete(key);
            this.files.set(key, file);
            return file.value;
        }
        throw new Error('Entity not found');
    }

    async *iterateEntities(keys: string[]): AsyncGenerator<EntityResult<CachedCryptoMaterial>> {
        for (const key of keys) {
            try {
                const value = await this.getEntity(key);
                yield { key, ok: true, value };
            } catch (error) {
                yield { key, ok: false, error: `${error}` };
            }
        }
    }

    async *iterateEntitiesByTag(tag: string): AsyncGenerator<EntityResult<CachedCryptoMaterial>> {
        const bucket = this.byTag.get(tag);
        if (!bucket || bucket.size === 0) return;
        yield* this.iterateEntities([...bucket]);
    }

    async removeEntities(keys: string[]): Promise<void> {
        for (const key of keys) this.deleteKey(key, true, false);
    }

    /**
     * Release evicted OpenPGP private keys from CryptoProxy.
     * Pass includeAll=false during read-only folder scans to clear only evicted file keys;
     * pass includeAll=true between top-level serve requests when no SDK call is in flight.
     */
    async drainPendingKeys(includeAll: boolean): Promise<number> {
        const toClear: PrivateKeyReference[] = [];
        for (const key of this.pendingFileKeys.values()) toClear.push(key);
        this.pendingFileKeys.clear();
        if (includeAll) {
            for (const key of this.pendingOtherKeys.values()) toClear.push(key);
            this.pendingOtherKeys.clear();
        }
        for (const key of toClear) {
            await this.clearKey(key).catch(() => {});
        }
        return toClear.length;
    }
}
