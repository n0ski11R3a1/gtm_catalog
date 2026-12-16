const SHOP_OFFLINE_DB = 'gtm-shop-offline';
const SHOP_OFFLINE_DB_VERSION = 1;
const SHOP_OFFLINE_KEY_ID = 'device-key';
const SHOP_ACTIVE_ACCOUNT_KEY = 'gtm-shop-active-account-id';
let shopOfflineAccountId = null;
let shopOfflineSnapshot = null;
let shopOfflineQueue = [];
let shopOfflineBusy = false;

function openShopOfflineDatabase() {
    return new Promise((resolve, reject) => {
        if (!('indexedDB' in window)) {
            reject(new Error('This browser does not support offline storage.'));
            return;
        }
        const request = indexedDB.open(SHOP_OFFLINE_DB, SHOP_OFFLINE_DB_VERSION);
        request.onupgradeneeded = () => {
            const database = request.result;
            if (!database.objectStoreNames.contains('keys')) {
                database.createObjectStore('keys');
            }
            if (!database.objectStoreNames.contains('vault')) {
                database.createObjectStore('vault');
            }
        };
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error || new Error('Could not open offline storage.'));
        request.onblocked = () => reject(new Error('Offline storage is blocked by another open tab.'));
    });
}

function shopOfflineStoreRequest(storeName, mode, action) {
    return openShopOfflineDatabase().then(database => new Promise((resolve, reject) => {
        const transaction = database.transaction(storeName, mode);
        const request = action(transaction.objectStore(storeName));
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error || new Error('Could not access offline storage.'));
        transaction.oncomplete = () => database.close();
        transaction.onerror = () => {
            database.close();
            reject(transaction.error || new Error('Offline storage failed.'));
        };
        transaction.onabort = () => {
            database.close();
            reject(transaction.error || new Error('Offline storage was aborted.'));
        };
    }));
}

async function getShopOfflineKey() {
    if (!window.isSecureContext || !window.crypto || !window.crypto.subtle) {
        throw new Error('Encrypted offline orders require a secure HTTPS connection.');
    }
    let key = await shopOfflineStoreRequest(
        'keys',
        'readonly',
        store => store.get(SHOP_OFFLINE_KEY_ID)
    );
    if (key) return key;
    key = await crypto.subtle.generateKey(
        {name: 'AES-GCM', length: 256},
        false,
        ['encrypt', 'decrypt']
    );
    await shopOfflineStoreRequest(
        'keys',
        'readwrite',
        store => store.put(key, SHOP_OFFLINE_KEY_ID)
    );
    return key;
}

async function readShopOfflineValue(id) {
    const record = await shopOfflineStoreRequest('vault', 'readonly', store => store.get(id));
    if (!record) return null;
    const key = await getShopOfflineKey();
    const cleartext = await crypto.subtle.decrypt(
        {name: 'AES-GCM', iv: record.iv},
        key,
        record.ciphertext
    );
    return JSON.parse(new TextDecoder().decode(cleartext));
}

async function writeShopOfflineValue(id, value) {
    const key = await getShopOfflineKey();
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const cleartext = new TextEncoder().encode(JSON.stringify(value));
    const ciphertext = await crypto.subtle.encrypt({name: 'AES-GCM', iv}, key, cleartext);
    await shopOfflineStoreRequest('vault', 'readwrite', store =>
        store.put({iv, ciphertext}, id)
    );
}

function shopOfflineValueKey(kind) {
    return `${kind}:${shopOfflineAccountId}`;
}

function newShopOrderKey() {
    if (crypto.randomUUID) return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function shopOfflineMessage(text, isError = false) {
    const element = document.getElementById('shopOfflineMessage');
    if (!element) return;
    element.textContent = text;
    element.classList.toggle('text-danger', isError);
    element.classList.toggle('text-success', !isError);
}

function renderShopOfflineProducts(snapshot) {
    const container = document.getElementById('shopOfflineProducts');
    const form = document.getElementById('shopOfflineOrderForm');
    if (!container || !form || !snapshot || !Array.isArray(snapshot.products)) return;
    container.replaceChildren();
    snapshot.products.forEach(product => {
        const column = document.createElement('div');
        column.className = 'col-12 col-sm-6 col-xl-4';
        const card = document.createElement('article');
        card.className = 'dashboard-card h-100';
        const row = document.createElement('div');
        row.className = 'd-flex justify-content-between gap-3';
        const details = document.createElement('div');
        details.className = 'min-w-0';
        const productId = document.createElement('p');
        productId.className = 'small text-muted mb-1';
        productId.textContent = product.product_id || '';
        const name = document.createElement('h2');
        name.className = 'h6 fw-bold mb-1';
        name.textContent = product.product_name || 'Product';
        const category = document.createElement('p');
        category.className = 'small text-muted mb-2';
        category.textContent = [product.category || 'General', product.unit].filter(Boolean).join(' · ');
        const price = document.createElement('strong');
        price.textContent = `${Number(product.price || 0).toLocaleString()} Ks`;
        details.append(productId, name, category, price);
        const quantityBox = document.createElement('div');
        quantityBox.className = 'text-end';
        const label = document.createElement('label');
        label.className = 'form-label small';
        label.textContent = 'Qty';
        label.htmlFor = `shopOfflineQty${product.id}`;
        const input = document.createElement('input');
        input.id = label.htmlFor;
        input.name = `qty_${product.id}`;
        input.className = 'form-control';
        input.type = 'number';
        input.min = '0';
        input.max = '999';
        input.step = '1';
        input.inputMode = 'numeric';
        input.value = '0';
        input.style.width = '90px';
        quantityBox.append(label, input);
        row.append(details, quantityBox);
        card.append(row);
        column.append(card);
        container.append(column);
    });
    form.elements.client_order_key.value = newShopOrderKey();
    form.hidden = snapshot.products.length === 0;
}

function getShopOrderItems(form) {
    const items = [];
    for (const element of form.elements) {
        if (!element.name || !element.name.startsWith('qty_')) continue;
        const rawQuantity = element.value.trim();
        if (!rawQuantity || rawQuantity === '0') continue;
        const quantity = Number(rawQuantity);
        const productPk = Number(element.name.slice(4));
        if (!Number.isInteger(productPk) || productPk < 1
            || !Number.isInteger(quantity) || quantity < 1 || quantity > 999) {
            throw new Error('Enter whole-number quantities from 1 to 999.');
        }
        items.push({product_pk: productPk, quantity});
    }
    if (!items.length) throw new Error('Add at least one product to the order.');
    return items;
}

async function saveShopOfflineOrder(form, items, key) {
    if (!shopOfflineAccountId || !shopOfflineSnapshot) {
        throw new Error('Open the shop catalog online once before creating offline orders.');
    }
    if (!shopOfflineQueue.some(order => order.client_order_key === key)) {
        shopOfflineQueue.push({
            client_order_key: key,
            created_at: new Date().toISOString(),
            items
        });
        await writeShopOfflineValue(shopOfflineValueKey('queue'), shopOfflineQueue);
    }
    form.reset();
    form.elements.client_order_key.value = newShopOrderKey();
    form.querySelectorAll('input[name^="qty_"]').forEach(input => { input.value = '0'; });
    await renderShopOfflineQueue();
    shopOfflineMessage('Order saved securely on this device. Sync it when you reconnect.');
}

async function renderShopOfflineQueue() {
    const container = document.getElementById('shopOfflineQueue');
    const syncButton = document.getElementById('shopOfflineSync');
    if (syncButton) syncButton.disabled = !shopOfflineQueue.length || shopOfflineBusy;
    if (!container) return;
    container.replaceChildren();
    if (!shopOfflineQueue.length) {
        container.textContent = 'No pending offline orders.';
        return;
    }
    const list = document.createElement('div');
    list.className = 'd-grid gap-2';
    shopOfflineQueue.forEach(order => {
        const card = document.createElement('article');
        card.className = 'border rounded p-3';
        const heading = document.createElement('strong');
        heading.textContent = `Saved order · ${new Date(order.created_at).toLocaleString()}`;
        const details = document.createElement('p');
        details.className = 'mb-1';
        const estimate = order.items.reduce((total, item) => {
            const product = shopOfflineSnapshot?.products.find(
                saved => Number(saved.id) === Number(item.product_pk)
            );
            return total + Number(product?.price || 0) * item.quantity;
        }, 0);
        details.textContent = `${order.items.length} product line(s) · saved estimate ${estimate.toLocaleString()} Ks`;
        card.append(heading, details);
        if (order.last_error) {
            const error = document.createElement('p');
            error.className = 'text-danger mb-0';
            error.textContent = order.last_error;
            card.append(error);
        }
        const remove = document.createElement('button');
        remove.className = 'btn btn-sm btn-outline-danger mt-2 align-self-start';
        remove.type = 'button';
        remove.textContent = 'Remove from this device';
        remove.disabled = shopOfflineBusy;
        remove.addEventListener('click', async () => {
            shopOfflineQueue = shopOfflineQueue.filter(
                saved => saved.client_order_key !== order.client_order_key
            );
            await writeShopOfflineValue(shopOfflineValueKey('queue'), shopOfflineQueue);
            await renderShopOfflineQueue();
            shopOfflineMessage('Pending order removed from this device.');
        });
        card.append(remove);
        list.append(card);
    });
    container.append(list);
}

async function syncShopOfflineOrders() {
    if (shopOfflineBusy || !shopOfflineQueue.length) return;
    if (!navigator.onLine) {
        shopOfflineMessage('Connect to the internet before syncing.', true);
        return;
    }
    if (!shopOfflineAccountId) {
        shopOfflineMessage('Sign in to the shop account that created these orders.', true);
        return;
    }
    shopOfflineBusy = true;
    await renderShopOfflineQueue();
    shopOfflineMessage('Syncing pending orders…');
    try {
        const batch = shopOfflineQueue.slice(0, 50);
        const response = await fetch('/shop/offline-orders/sync', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
            body: JSON.stringify({
                shop_account_id: Number(shopOfflineAccountId),
                orders: batch
            })
        });
        if (response.redirected || !response.headers.get('Content-Type')?.includes('application/json')) {
            throw new Error('Sign in to this shop account online, then retry the sync.');
        }
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Could not sync offline orders.');
        const resultsByKey = new Map(
            (result.results || []).map(item => [item.client_order_key, item])
        );
        let synced = 0;
        const syncedSummaries = [];
        shopOfflineQueue = shopOfflineQueue.flatMap(order => {
            const item = resultsByKey.get(order.client_order_key);
            if (!item) return [order];
            if (item.ok) {
                synced += 1;
                syncedSummaries.push(
                    `#${item.order_id} (${Number(item.total_due || 0).toLocaleString()} Ks)`
                );
                return [];
            }
            return [{...order, last_error: item.error || 'Order was not accepted.'}];
        });
        await writeShopOfflineValue(shopOfflineValueKey('queue'), shopOfflineQueue);
        await renderShopOfflineQueue();
        const remaining = shopOfflineQueue.length;
        const syncedText = syncedSummaries.length ? ` Synced: ${syncedSummaries.join(', ')}.` : '';
        shopOfflineMessage(
            `${synced} order(s) synced.${syncedText}${remaining ? ` ${remaining} remain pending.` : ''}`,
            remaining > 0
        );
    } catch (error) {
        shopOfflineMessage(error.message || 'Could not sync offline orders.', true);
    } finally {
        shopOfflineBusy = false;
        await renderShopOfflineQueue();
    }
}

function attachShopOrderForm(form) {
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (shopOfflineBusy) return;
        let items;
        try {
            items = getShopOrderItems(form);
        } catch (error) {
            shopOfflineMessage(error.message, true);
            return;
        }
        const keyInput = form.elements.client_order_key;
        const key = keyInput.value || newShopOrderKey();
        const buttons = form.querySelectorAll('button[type="submit"]');
        buttons.forEach(button => { button.disabled = true; });
        shopOfflineBusy = true;
        try {
            if (!navigator.onLine) {
                await saveShopOfflineOrder(form, items, key);
                return;
            }
            let response;
            try {
                response = await fetch(form.action, {
                    method: 'POST',
                    body: new URLSearchParams(new FormData(form)),
                    redirect: 'follow'
                });
            } catch {
                await saveShopOfflineOrder(form, items, key);
                return;
            }
            if (response.redirected) {
                const destination = new URL(response.url);
                if (destination.pathname === '/shop/login') {
                    await saveShopOfflineOrder(form, items, key);
                }
                window.location.assign(response.url);
                return;
            }
            shopOfflineMessage('The server did not confirm the order. Please retry.', true);
        } catch (error) {
            shopOfflineMessage(error.message || 'Could not save this order.', true);
        } finally {
            shopOfflineBusy = false;
            buttons.forEach(button => { button.disabled = false; });
            await renderShopOfflineQueue();
        }
    });
}

async function initializeShopOffline() {
    document.querySelectorAll('form[data-shop-logout]').forEach(form => {
        form.addEventListener('submit', () => {
            localStorage.removeItem(SHOP_ACTIVE_ACCOUNT_KEY);
        });
    });

    const context = document.getElementById('shopOfflinePanel');
    const shell = document.getElementById('shopOfflineShell');
    const accountLabel = document.getElementById('shopOfflineAccount');
    const snapshotElement = document.getElementById('shopOfflineSnapshot');
    if (context) {
        shopOfflineAccountId = String(context.dataset.shopAccountId || '');
        localStorage.setItem(SHOP_ACTIVE_ACCOUNT_KEY, shopOfflineAccountId);
        if (snapshotElement) {
            shopOfflineSnapshot = JSON.parse(snapshotElement.textContent);
            await writeShopOfflineValue(
                shopOfflineValueKey('snapshot'),
                shopOfflineSnapshot
            );
        } else {
            shopOfflineSnapshot = await readShopOfflineValue(shopOfflineValueKey('snapshot'));
        }
    } else if (shell) {
        shopOfflineAccountId = localStorage.getItem(SHOP_ACTIVE_ACCOUNT_KEY);
        if (shopOfflineAccountId) {
            shopOfflineSnapshot = await readShopOfflineValue(shopOfflineValueKey('snapshot'));
        }
    } else {
        return;
    }

    if (shopOfflineSnapshot
        && String(shopOfflineSnapshot.shop_account_id) !== shopOfflineAccountId) {
        throw new Error('The saved catalog belongs to a different shop account.');
    }
    if (accountLabel) {
        accountLabel.textContent = shopOfflineSnapshot
            ? `${shopOfflineSnapshot.outlet_name} · ${shopOfflineSnapshot.tier} price list`
            : 'No saved catalog for this shop account. Sign in and open the catalog while online.';
    }
    if (shopOfflineSnapshot) renderShopOfflineProducts(shopOfflineSnapshot);
    if (shopOfflineAccountId) {
        shopOfflineQueue = await readShopOfflineValue(shopOfflineValueKey('queue')) || [];
    }
    const form = document.getElementById('shopOrderForm')
        || document.getElementById('shopOfflineOrderForm');
    if (form && shopOfflineSnapshot) attachShopOrderForm(form);
    const syncButton = document.getElementById('shopOfflineSync');
    if (syncButton) {
        syncButton.addEventListener('click', syncShopOfflineOrders);
        window.addEventListener('online', syncShopOfflineOrders);
    }
    await renderShopOfflineQueue();
    if (syncButton && navigator.onLine && shopOfflineQueue.length) {
        await syncShopOfflineOrders();
    }
}

document.addEventListener('DOMContentLoaded', () => {
    initializeShopOffline().catch(error => {
        shopOfflineMessage(error.message || 'Could not open saved offline shop data.', true);
    });
});
