// Local process adapter over the pinned Proton Drive JavaScript SDK.
import { createInterface } from 'node:readline';
import { spawn } from 'node:child_process';
import { homedir } from 'node:os';
import { join, basename } from 'node:path';
import { open, unlink } from 'node:fs/promises';
import { CryptoProxy } from '@protontech/crypto';
import { Api as CryptoApi } from '@protontech/crypto/proxy/endpoint/api.ts';
import {
    DriveEventType, OpenPGPCryptoWithCryptoProxy, ProtonDriveClient, ValidationError,
    type NodeEntity,
} from '@protontech/drive-sdk';
import { LogLevel } from '@protontech/drive-sdk/telemetry';
import { BoundedCryptoCache, BoundedEntitiesCache } from './sdk-cache';
import { initApi } from '../vendor/proton-drive-sdk/cli/src/api';
import { Credentials } from '../vendor/proton-drive-sdk/cli/src/credentials/credentials';
import { parseStoredSnapshot } from '../vendor/proton-drive-sdk/cli/src/credentials/parseCredentials';
import { CredentialsStoreType, type Config } from '../vendor/proton-drive-sdk/cli/src/config';
import { getOrGenerateClientUid } from '../vendor/proton-drive-sdk/cli/src/clientUid';

const secret = { service: 'ProtonDriveSync', name: 'proton-session-v1' };
const quiet = () => {};
const logger = { debug: quiet, info: quiet, warn: quiet, error: quiet };
const appDir = join(process.env.XDG_STATE_HOME || join(homedir(), '.local/state'), 'protondrivesync-sdk');
const config: Config = {
    clientUidPrefix: 'sdk-js-protondrivesync', appVersion: 'external-drive-protondrivesync@0.4.3', sdkVersion: '0.22.2',
    authClientId: 'external-drive', baseUrl: 'drive-api.proton.me', accountUrl: 'account.proton.me',
    appDir, cacheDir: appDir, logDir: appDir, enablePersistedEvents: false, enableConsoleLog: false,
    enableMetrics: false, logLevel: LogLevel.ERROR, credentialsStore: CredentialsStoreType.Keychain, unsafeCache: false,
};
class SafeError extends Error {}

async function openBrowser(url: string) {
    const parsed = new URL(url);
    if (parsed.origin !== 'https://account.proton.me') throw new SafeError('Unexpected Proton sign-in address');
    await new Promise<void>((resolve, reject) => {
        const child = spawn('xdg-open', [url], { detached: true, stdio: 'ignore' });
        let settled = false;
        const finish = (err?: Error) => {
            if (settled) return;
            settled = true;
            clearTimeout(timer);
            child.unref();
            if (err) reject(err);
            else resolve();
        };
        const timer = setTimeout(() => finish(), 1500);
        child.once('error', () => finish(new SafeError('Could not open the default browser')));
        child.once('exit', (code) => finish(code === 0 ? undefined : new SafeError('Could not open the default browser')));
    });
}

const nodeId = /^(?:[a-zA-Z0-9=_-]{88,108}|[a-zA-Z0-9_-]{22})~(?:[a-zA-Z0-9=_-]{88,108}|[a-zA-Z0-9_-]{22})$/;
const oneTransfer = { failedItems: 0, transferredItems: 1 };
const cursorId = /^[a-zA-Z0-9=_-]{1,256}$/;

const arities: Record<string, number> = {
    login: 0, serve: 0, info: 1, list: 1, 'list-children': 1, 'is-trashed': 2, events: 2,
    'create-folder': 2, upload: 5, download: 3, trash: 3, 'trash-folder': 2, move: 5,
};

function safeErrorMessage(error: unknown): string {
    // SDK/account errors can embed request URLs or other private details. Never log them verbatim.
    const category = error instanceof Error && /^[A-Za-z0-9]{1,60}$/.test(error.name) ? ` (${error.name})` : '';
    return error instanceof SafeError ? error.message : `Proton SDK operation failed${category}`;
}

async function main([command, ...args]: string[]) {
    if (command === 'version' && args.length === 0) return { adapter: 1, sdk: config.sdkVersion };
    if (arities[command] !== args.length) {
        throw new SafeError('Invalid SDK operation or arguments');
    }
    const credentials = new Credentials({
        load: async () => {
            try { return parseStoredSnapshot(await Bun.secrets.get(secret)); }
            catch { throw new SafeError('Could not read the desktop keyring'); }
        },
        save: async (snapshot) => {
            try { await Bun.secrets.set({ ...secret, value: JSON.stringify(snapshot) }); }
            catch { throw new SafeError('Could not write to the desktop keyring'); }
        },
        remove: async () => { await Bun.secrets.delete(secret); },
    }, logger);
    CryptoApi.init({});
    CryptoProxy.setEndpoint(new CryptoApi(), (endpoint) => endpoint.clearKeyStore());
    const { auth, addresses, srp, httpClient } = await initApi(config, credentials, logger, CryptoProxy);
    if (command === 'login') {
        await auth.authViaWeb(openBrowser, AbortSignal.timeout(600_000));
        return { signedIn: credentials.isLoggedIn() };
    }
    if (!credentials.isLoggedIn()) throw new SafeError('Sign in from ProtonDriveSync Config first');
    const entitiesCache = new BoundedEntitiesCache();
    const cryptoCache = new BoundedCryptoCache((key) => CryptoProxy.clearKey({ key }));
    const sdk = new ProtonDriveClient({
        config: { baseUrl: config.baseUrl, clientUid: await getOrGenerateClientUid(config, logger) },
        httpClient, account: addresses, srpModule: srp,
        entitiesCache, cryptoCache,
        openPGPCryptoModule: new OpenPGPCryptoWithCryptoProxy(CryptoProxy),
        telemetry: { getLogger: () => logger, recordMetric: quiet },
    });
    async function resolve(path: string, fresh = false): Promise<NodeEntity> {
        const parts = path.split('/');
        if (parts.shift() !== '' || parts.shift() !== 'my-files' || parts.some(p => !p || p === '.' || p === '..')) {
            throw new SafeError('Invalid Drive path');
        }
        if (fresh) {
            await entitiesCache.clear();
        }
        let parent = await sdk.getMyFilesRootFolder();
        cryptoCache.pinNode(parent.uid);
        for (const name of parts) {
            if (parent.type !== 'folder') throw new SafeError('Drive path contains a non-folder');
            let match: NodeEntity | undefined;
            for await (const child of sdk.iterateFolderChildren(parent.uid)) {
                // An unreadable name cannot prove the requested file is absent.
                if (!child.name.ok) throw new SafeError('Drive folder contains an unreadable name');
                if (child.name.value !== name) continue;
                if (match) throw new SafeError('Drive folder contains duplicate names');
                match = child;
            }
            if (!match) throw new SafeError(`Node not found: ${name}`);
            parent = match;
        }
        return parent;
    }
    const shape = (node: NodeEntity) => ({
        uid: node.uid, type: node.type, name: node.name.ok ? node.name : { ok: false },
        mediaType: node.mediaType, activeRevision: node.activeRevision && {
            uid: node.activeRevision.uid, claimedDigests: node.activeRevision.claimedDigests,
        },
    });
    let clearedSinceGc = 0;
    async function drainKeys(includeAll: boolean) {
        clearedSinceGc += await cryptoCache.drainPendingKeys(includeAll);
        if (clearedSinceGc >= 512) {
            clearedSinceGc = 0;
            if (typeof Bun !== 'undefined' && typeof Bun.gc === 'function') {
                Bun.gc(includeAll);
            }
        }
    }
    async function collectNodes(nodes: AsyncIterable<NodeEntity>, allowFileKeyDrain: boolean) {
        const shaped = [];
        for await (const node of nodes) {
            shaped.push(shape(node));
            if (allowFileKeyDrain && cryptoCache.pendingFileKeyCount >= 64) {
                await drainKeys(false);
            }
        }
        return shaped;
    }
    async function dispatch(cmd: string, cmdArgs: string[], allowFileKeyDrain = false): Promise<unknown> {
        if (arities[cmd] !== cmdArgs.length || cmd === 'login' || cmd === 'serve') {
            throw new SafeError('Invalid SDK operation or arguments');
        }
        const [target, a, b, c, d] = cmdArgs;
        switch (cmd) {
            case 'events': {
                if ((target || a) && (!cursorId.test(target) || !cursorId.test(a))) throw new SafeError('Invalid Drive event checkpoint');
                const root = await sdk.getMyFilesRootFolder();
                cryptoCache.pinNode(root.uid);
                const scope = root.treeEventScopeId;
                if (!cursorId.test(scope)) throw new SafeError('Drive did not provide an event scope');
                let cursor = scope === target ? a : '';
                let changed = false;
                // Bound catch-up; the next poll can replay the rest. Never return
                // a partial checkpoint if the SDK throws while reading a page.
                let count = 0;
                for await (const event of sdk.iterateEvents(scope, cursor || undefined, AbortSignal.timeout(12_000))) {
                    if (event.type === DriveEventType.TreeRemove || event.treeEventScopeId !== scope || !cursorId.test(event.eventId)) {
                        throw new SafeError('Drive events are unavailable for this folder');
                    }
                    cursor = event.eventId;
                    changed = true;
                    if (++count === 256) break;
                }
                if (!cursor) throw new SafeError('Drive did not provide an event checkpoint');
                return { scope, cursor, changed };
            }
            case 'info': return shape(await resolve(target, true));
            case 'list': {
                if (target === '/trash') return await collectNodes(sdk.iterateTrashedNodes(), allowFileKeyDrain);
                const folder = await resolve(target);
                if (folder.type !== 'folder') throw new SafeError('Not a Drive folder');
                return await collectNodes(sdk.iterateFolderChildren(folder.uid), allowFileKeyDrain);
            }
            case 'list-children': {
                if (!nodeId.test(target)) throw new SafeError('Invalid Drive folder ID');
                return await collectNodes(sdk.iterateFolderChildren(target), allowFileKeyDrain);
            }
            case 'is-trashed': {
                if (!nodeId.test(target) || (a !== 'file' && a !== 'folder')) {
                    throw new SafeError('Invalid Drive node ID');
                }
                await entitiesCache.clear();
                let hierarchy: NodeEntity[];
                try {
                    hierarchy = await sdk.getNodeHierarchy(target);
                } catch (error) {
                    if (error instanceof ValidationError) return { trashed: false };
                    throw error;
                }
                const leaf = hierarchy[hierarchy.length - 1];
                if (!leaf || leaf.uid !== target || leaf.type !== a) {
                    return { trashed: false };
                }
                const topTrashed = new Set(await Array.fromAsync(sdk.iterateTrashedNodeUids()));
                return { trashed: hierarchy.some((item) => Boolean(item.trashTime) && topTrashed.has(item.uid)) };
            }
            case 'create-folder': {
                const parentUid = nodeId.test(target) ? target : (await resolve(target)).uid;
                return shape(await sdk.createFolder(parentUid, a));
            }
            case 'trash': {
                const node = await resolve(target, true);
                if (node.type !== 'file' || node.uid !== a || !nodeId.test(a) || node.activeRevision?.uid !== b) throw new SafeError('Drive file changed before trash');
                return (await Array.fromAsync(sdk.trashNodes([node.uid]))).map(({ uid, ok }) => ({ uid, ok }));
            }
            case 'trash-folder': {
                const node = await resolve(target, true);
                if (node.type !== 'folder' || node.uid !== a || !nodeId.test(a)) throw new SafeError('Drive folder changed before trash');
                for await (const _child of sdk.iterateFolderChildren(node.uid)) {
                    throw new SafeError('Drive folder is not empty');
                }
                return (await Array.fromAsync(sdk.trashNodes([node.uid]))).map(({ uid, ok }) => ({ uid, ok }));
            }
            case 'move': {
                // move <oldPath> <newParentPath> <newName> <expectedUid> <expectedRevision>
                const node = await resolve(target, true);
                if (node.type !== 'file' || node.uid !== c || !nodeId.test(c) || node.activeRevision?.uid !== d) {
                    throw new SafeError('Drive file changed before move');
                }
                const oldParentPath = target.slice(0, target.lastIndexOf('/'));
                const oldName = target.slice(target.lastIndexOf('/') + 1);
                const newParent = await resolve(a);
                if (newParent.type !== 'folder') throw new SafeError('Destination Drive parent is not a folder');
                const moveOne = async (destParentUid: string) => {
                    const results = await Array.fromAsync(sdk.moveNodes([node.uid], destParentUid));
                    if (results.length !== 1 || !results[0].ok || results[0].uid !== node.uid) {
                        throw new SafeError('Drive did not confirm moving this file');
                    }
                };
                if (oldParentPath === a) {
                    if (oldName !== b) return shape(await sdk.renameNode(node.uid, b));
                    return shape(node);
                }
                if (oldName === b) {
                    await moveOne(newParent.uid);
                    return shape(await sdk.getNode(node.uid));
                }
                let newParentHasOldName = false;
                for await (const child of sdk.iterateFolderChildren(newParent.uid)) {
                    if (!child.name.ok) throw new SafeError('Drive folder contains an unreadable name');
                    if (child.name.value === b) throw new SafeError('Destination Drive path already exists');
                    if (child.name.value === oldName) newParentHasOldName = true;
                }
                const oldParentUid = node.parentUid;
                if (!newParentHasOldName) {
                    await moveOne(newParent.uid);
                    try {
                        return shape(await sdk.renameNode(node.uid, b));
                    } catch (error) {
                        if (oldParentUid) {
                            await Array.fromAsync(sdk.moveNodes([node.uid], oldParentUid)).catch(() => {});
                        }
                        throw error;
                    }
                }
                let oldParentHasNewName = false;
                if (oldParentUid) {
                    for await (const child of sdk.iterateFolderChildren(oldParentUid)) {
                        if (!child.name.ok) throw new SafeError('Drive folder contains an unreadable name');
                        if (child.name.value === b) {
                            oldParentHasNewName = true;
                            break;
                        }
                    }
                }
                const stageName = oldParentHasNewName ? `.proton-sync-move-${crypto.randomUUID().slice(0, 12)}` : b;
                await sdk.renameNode(node.uid, stageName);
                try {
                    await moveOne(newParent.uid);
                } catch (error) {
                    await sdk.renameNode(node.uid, oldName).catch(() => {});
                    throw error;
                }
                if (stageName !== b) {
                    try {
                        return shape(await sdk.renameNode(node.uid, b));
                    } catch (error) {
                        if (oldParentUid) {
                            await Array.fromAsync(sdk.moveNodes([node.uid], oldParentUid)).catch(() => {});
                            await sdk.renameNode(node.uid, oldName).catch(() => {});
                        }
                        throw error;
                    }
                }
                return shape(await sdk.getNode(node.uid));
            }
            case 'upload': {
                const file = Bun.file(a);
                const mediaType = (file.type || 'application/octet-stream').split(';', 1)[0].trim() || 'application/octet-stream';
                const metadata = { mediaType, expectedSize: file.size, expectedSha1: b };
                let uploader;
                if (c) {
                    if (nodeId.test(c) && target === c) {
                        uploader = await sdk.getFileRevisionUploader(c, metadata);
                    } else {
                        const node = await resolve(`${target}/${basename(a)}`, true);
                        if (node.type !== 'file' || node.uid !== c || node.activeRevision?.uid !== d) {
                            throw new SafeError('Drive revision changed before upload');
                        }
                        uploader = await sdk.getFileRevisionUploader(node.uid, metadata);
                    }
                } else {
                    const parentUid = nodeId.test(target) ? target : (await resolve(target)).uid;
                    uploader = await sdk.getFileUploader(parentUid, basename(a), metadata);
                }
                const done = await (await uploader.uploadFromStream(file.stream(), [])).completion();
                return { ...oneTransfer, uid: done.nodeUid, revision: done.nodeRevisionUid };
            }
            case 'download': {
                if (!nodeId.test(target)) {
                    const node = await resolve(target, true);
                    if (node.type !== 'file' || !node.activeRevision || node.activeRevision.uid !== b ||
                        node.mediaType?.startsWith('application/vnd.proton.')) throw new SafeError('Drive revision is not downloadable');
                }
                const handle = await open(a, 'wx', 0o600);
                let complete = false;
                try {
                    const download = await sdk.getFileRevisionDownloader(b);
                    const stream = new WritableStream<Uint8Array>({
                        write: async (chunk) => {
                            let offset = 0;
                            while (offset < chunk.byteLength) {
                                const { bytesWritten } = await handle.write(chunk, offset, chunk.byteLength - offset);
                                if (bytesWritten === 0) throw new SafeError('Could not write downloaded file');
                                offset += bytesWritten;
                            }
                        },
                    });
                    await download.downloadToStream(stream).completion();
                    complete = true;
                } finally {
                    try { await handle.close(); }
                    finally { if (!complete) await unlink(a).catch(() => {}); }
                }
                return oneTransfer;
            }
        }
    }

    if (command === 'serve') {
        const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
        for await (const line of rl) {
            if (!line.trim()) continue;
            try {
                const req = JSON.parse(line);
                if (req && req.command === 'batch' && Array.isArray(req.items)) {
                    const limit = Math.max(1, Math.min(16, Number(req.concurrency) || 6));
                    const readOnlyScan = req.items.every(
                        (item: unknown) => !!item && typeof item === 'object'
                            && ((item as { command?: unknown }).command === 'list-children'
                                || (item as { command?: unknown }).command === 'list'),
                    );
                    const results: unknown[] = new Array(req.items.length);
                    let next = 0;
                    const worker = async () => {
                        while (true) {
                            const idx = next++;
                            if (idx >= req.items.length) return;
                            const item = req.items[idx];
                            try {
                                if (!item || typeof item.command !== 'string' || !Array.isArray(item.args) || !item.args.every((x: unknown) => typeof x === 'string')) {
                                    throw new SafeError('Invalid SDK request');
                                }
                                results[idx] = { ok: true, result: await dispatch(item.command, item.args, readOnlyScan) };
                            } catch (error) {
                                results[idx] = { ok: false, error: safeErrorMessage(error) };
                            }
                        }
                    };
                    await Promise.all(Array.from({ length: Math.min(limit, req.items.length) }, worker));
                    console.log(JSON.stringify({ ok: true, result: results }));
                    continue;
                }
                if (!req || typeof req.command !== 'string' || !Array.isArray(req.args) || !req.args.every((x: unknown) => typeof x === 'string')) {
                    throw new SafeError('Invalid SDK request');
                }
                const readOnlyScan = req.command === 'list-children' || req.command === 'list';
                const result = await dispatch(req.command, req.args, readOnlyScan);
                console.log(JSON.stringify({ ok: true, result }));
            } catch (error) {
                console.log(JSON.stringify({ ok: false, error: safeErrorMessage(error) }));
            } finally {
                await drainKeys(true);
            }
        }
        return undefined;
    }

    return await dispatch(command, args, command === 'list' || command === 'list-children');
}

process.umask(0o077);
try {
    const result = await main(process.argv.slice(2));
    if (result !== undefined) console.log(JSON.stringify(result));
} catch (error) {
    console.error(safeErrorMessage(error));
    process.exitCode = 1;
}
