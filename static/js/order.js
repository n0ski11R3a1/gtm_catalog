// =====================================================
// GTM CATALOG - Sales Rep Order List ("Cart")
// =====================================================
// Cart lives in localStorage so it survives page reloads/tab switches
// in the field. Only the internal product id (pk) + quantity are stored -
// prices are always re-checked server-side at submit time, never trusted
// from here.

const CART_KEY = 'gtm_order_cart_v1';
const INVOICE_DISCOUNT_KEY = 'gtm_order_invoice_discount_v1';

function formatKs(value) {
    return (Number(value) || 0).toLocaleString() + ' Ks';
}

function loadInvoiceDiscount() {
    try {
        const raw = Number(localStorage.getItem(INVOICE_DISCOUNT_KEY));
        return Number.isFinite(raw) && raw > 0 ? raw : 0;
    } catch (e) {
        return 0;
    }
}

function saveInvoiceDiscount(value) {
    const parsed = Number(value);
    try {
        localStorage.setItem(
            INVOICE_DISCOUNT_KEY,
            Number.isFinite(parsed) && parsed > 0 ? String(parsed) : '0'
        );
    } catch (e) {
        // The invoice remains usable for this page load if storage is unavailable.
    }
}

// Duplicate-submission guard: one token per order-in-progress. Reused
// across retries of the SAME submission (so the server can recognize a
// repeat and avoid creating a second order), but replaced once the order
// actually finishes (success or manual clear) so the next order gets a
// fresh token.
const IDEMPOTENCY_KEY_STORAGE = 'gtm_order_idempotency_key_v1';

function getOrCreateIdempotencyKey() {
    let key = localStorage.getItem(IDEMPOTENCY_KEY_STORAGE);
    if (!key) {
        key = 'idem-' + Date.now() + '-' + Math.random().toString(36).slice(2, 10);
        try {
            localStorage.setItem(IDEMPOTENCY_KEY_STORAGE, key);
        } catch (e) {
            // Storage unavailable - key just won't persist across a page
            // reload, but still works for retries within this page load.
        }
    }
    return key;
}

function clearIdempotencyKey() {
    try {
        localStorage.removeItem(IDEMPOTENCY_KEY_STORAGE);
    } catch (e) {
        // ignore
    }
}

function loadCart() {
    try {
        const raw = localStorage.getItem(CART_KEY);
        return raw ? JSON.parse(raw) : [];
    } catch (e) {
        return [];
    }
}

function saveCart(cart) {
    try {
        const serialized = JSON.stringify(cart);
        const previous = localStorage.getItem(CART_KEY);
        if (previous !== serialized) {
            localStorage.removeItem(IDEMPOTENCY_KEY_STORAGE);
        }
        localStorage.setItem(CART_KEY, serialized);
    } catch (e) {
        // Storage unavailable (private browsing, etc.) - cart just won't persist.
    }
}

function updateCartBadge() {
    const badge = document.getElementById('cartBadge');
    if (!badge) return;

    const cart = loadCart();
    const totalQty = cart.reduce((sum, item) => sum + item.quantity, 0);

    if (totalQty > 0) {
        badge.textContent = totalQty;
        badge.style.display = '';
    } else {
        badge.style.display = 'none';
    }

    const mobileCount = document.getElementById('mobileCartCount');
    const mobileTotal = document.getElementById('mobileCartTotal');
    if (mobileCount && mobileTotal) {
        const totalRetail = cart.reduce((sum, item) => {
            const price = item.selected_tier === 'wholesale'
                ? (Number(item.unit_wholesale) || 0)
                : (Number(item.unit_retail) || 0);
            return sum + Math.max(price * item.quantity - (Number(item.line_discount) || 0), 0);
        }, 0);
        mobileCount.textContent = totalQty + (totalQty === 1 ? ' item' : ' items');
        mobileTotal.textContent = formatKs(totalRetail);
    }
}

function renderDesktopOrderSummary() {
    const cart = loadCart();
    const panel = document.getElementById('desktopOrderItems');
    const countEl = document.getElementById('desktopOrderCount');
    const totalEl = document.getElementById('desktopOrderTotal');

    if (!panel || !countEl || !totalEl) return;

    let totalRetail = 0;
    let totalQty = 0;
    panel.innerHTML = '';

    if (cart.length === 0) {
        countEl.textContent = '0';
        totalEl.textContent = '0 Ks';
        panel.innerHTML = '<div class="desktop-order-empty">No items yet.</div>';
        return;
    }

    cart.forEach(item => {
        const price = item.selected_tier === 'wholesale'
            ? (item.unit_wholesale || 0)
            : (item.unit_retail || 0);
        totalRetail += Math.max(price * item.quantity - (Number(item.line_discount) || 0), 0);
        totalQty += item.quantity;

        const row = document.createElement('div');
        row.className = 'desktop-order-item';
        row.innerHTML = `
            <div class="desktop-order-name-wrap">
                <span class="desktop-order-name">${item.product_name}</span>
                <span class="desktop-order-meta">Qty ${item.quantity}</span>
            </div>
            <span class="desktop-order-line-total">${formatKs(Math.max(price * item.quantity - (Number(item.line_discount) || 0), 0))}</span>
        `;
        panel.appendChild(row);
    });

    countEl.textContent = totalQty.toString();
    totalEl.textContent = formatKs(Math.max(totalRetail - loadInvoiceDiscount(), 0));
}

// --------------------------------------
// Per-card quantity stepper (before adding to order)
// --------------------------------------

function adjustQtyInput(btn, delta) {
    const stepper = btn.closest('.qty-stepper');
    if (!stepper) return;

    const input = stepper.querySelector('.qty-input');
    let value = parseInt(input.value, 10);

    if (isNaN(value) || value < 1) value = 1;

    value += delta;
    if (value < 1) value = 1;

    input.value = value;
}

// --------------------------------------
// Add to order
// --------------------------------------

function addToOrder(btn) {
    const card = btn.closest('.product-card');
    if (!card) return;

    const pk = parseInt(card.getAttribute('data-pk'), 10);
    const name = card.getAttribute('data-fullname');
    const retail = parseFloat(card.getAttribute('data-retail')) || 0;
    const wholesale = parseFloat(card.getAttribute('data-wholesale')) || 0;

    const qtyInput = card.querySelector('.qty-input');
    let qty = parseInt(qtyInput.value, 10);
    if (isNaN(qty) || qty < 1) qty = 1;

    const cart = loadCart();
    const existing = cart.find(item => item.product_pk === pk);

    if (existing) {
        existing.quantity += qty;
    } else {
        cart.push({
            product_pk: pk,
            product_name: name,
            unit_retail: retail,
            unit_wholesale: wholesale,
            selected_tier: 'retail',
            line_discount: 0,
            quantity: qty,
        });
    }

    saveCart(cart);
    updateCartBadge();

    // Small visual confirmation on the button itself
    const originalText = btn.innerHTML;
    btn.innerHTML = '<i class="bi bi-check-lg"></i> Added';
    btn.classList.add('added');
    setTimeout(() => {
        btn.innerHTML = originalText;
        btn.classList.remove('added');
    }, 1200);

    // Reset the card's qty stepper back to 1
    qtyInput.value = 1;
}

// --------------------------------------
// Order panel (modal)
// --------------------------------------

function renderOrderPanel() {
    const cart = loadCart();
    const container = document.getElementById('orderItemsContainer');
    const emptyMsg = document.getElementById('orderEmptyMsg');
    const totalRetailEl = document.getElementById('orderTotalRetail');
    const totalWholesaleEl = document.getElementById('orderTotalWholesale');
    const totalDueEl = document.getElementById('orderTotalDue');
    const invoiceDiscountInput = document.getElementById('invoiceDiscountInput');
    const submitBtn = document.getElementById('submitOrderBtn');

    renderDesktopOrderSummary();

    if (!container) return;

    container.innerHTML = '';

    if (cart.length === 0) {
        emptyMsg.style.display = '';
        totalRetailEl.textContent = '0 Ks';
        totalWholesaleEl.textContent = '0 Ks';
        if (totalDueEl) totalDueEl.textContent = '0 Ks';
        if (invoiceDiscountInput) {
            invoiceDiscountInput.value = String(loadInvoiceDiscount());
        }
        if (submitBtn) submitBtn.disabled = true;
        return;
    }

    emptyMsg.style.display = 'none';
    if (submitBtn) submitBtn.disabled = false;

    let totalRetail = 0;
    let totalWholesale = 0;
    let selectedSubtotal = 0;
    let lineDiscountTotal = 0;

    cart.forEach((item, index) => {
        item.selected_tier = item.selected_tier === 'wholesale' ? 'wholesale' : 'retail';
        item.line_discount = Number(item.line_discount) || 0;
        const lineRetail = item.unit_retail * item.quantity;
        const lineWholesale = item.unit_wholesale * item.quantity;
        const unitPrice = item.selected_tier === 'wholesale'
            ? item.unit_wholesale : item.unit_retail;
        const lineSubtotal = unitPrice * item.quantity;
        totalRetail += lineRetail;
        totalWholesale += lineWholesale;
        selectedSubtotal += lineSubtotal;
        lineDiscountTotal += item.line_discount;

        const row = document.createElement('div');
        row.className = 'order-item-row';
        row.innerHTML = `
            <div class="order-item-info">
                <div class="order-item-name">${item.product_name}</div>
                <label class="form-label small mb-1">Price tier
                    <select class="form-select form-select-sm" data-action="tier" data-index="${index}">
                        <option value="retail" ${item.selected_tier === 'retail' ? 'selected' : ''}>Retail · ${Number(item.unit_retail).toLocaleString()} Ks</option>
                        <option value="wholesale" ${item.selected_tier === 'wholesale' ? 'selected' : ''}>Wholesale · ${Number(item.unit_wholesale).toLocaleString()} Ks</option>
                    </select>
                </label>
            </div>
            <div class="order-item-controls">
                <button type="button" class="qty-btn" data-action="dec" data-index="${index}">-</button>
                <span class="order-item-qty">${item.quantity}</span>
                <button type="button" class="qty-btn" data-action="inc" data-index="${index}">+</button>
                <button type="button" class="order-item-remove" data-action="remove" data-index="${index}" aria-label="Remove">
                    <i class="bi bi-trash"></i>
                </button>
            </div>
            <label class="small">Line discount
                <input class="form-control form-control-sm" type="number" min="0" max="${lineSubtotal}" step="0.01" value="${item.line_discount}" data-action="discount" data-index="${index}">
            </label>
            <div class="order-item-line-total">${formatKs(Math.max(lineSubtotal - item.line_discount, 0))}</div>
        `;
        container.appendChild(row);
    });

    totalRetailEl.textContent = totalRetail.toLocaleString() + ' Ks';
    totalWholesaleEl.textContent = totalWholesale.toLocaleString() + ' Ks';
    const invoiceDiscount = loadInvoiceDiscount();
    if (invoiceDiscountInput) invoiceDiscountInput.value = String(invoiceDiscount);
    if (totalDueEl) {
        totalDueEl.textContent = formatKs(Math.max(
            selectedSubtotal - lineDiscountTotal - invoiceDiscount, 0
        ));
    }

    container.querySelectorAll('[data-action="inc"], [data-action="dec"], [data-action="remove"]').forEach(el => {
        el.addEventListener('click', function () {
            const action = this.getAttribute('data-action');
            const index = parseInt(this.getAttribute('data-index'), 10);
            handleOrderItemAction(action, index);
        });
    });
    container.querySelectorAll('[data-action="tier"], [data-action="discount"]').forEach(el => {
        el.addEventListener('change', function () {
            const cart = loadCart();
            const index = parseInt(this.getAttribute('data-index'), 10);
            if (!cart[index]) return;
            if (this.getAttribute('data-action') === 'tier') {
                cart[index].selected_tier = this.value;
            } else {
                cart[index].line_discount = Number(this.value) || 0;
            }
            saveCart(cart);
            updateCartBadge();
            renderOrderPanel();
        });
    });
    if (invoiceDiscountInput) {
        invoiceDiscountInput.oninput = function () {
            saveInvoiceDiscount(this.value);
            const currentCart = loadCart();
            const base = currentCart.reduce((sum, item) => {
                const price = item.selected_tier === 'wholesale'
                    ? (Number(item.unit_wholesale) || 0)
                    : (Number(item.unit_retail) || 0);
                return sum + price * item.quantity - (Number(item.line_discount) || 0);
            }, 0);
            if (totalDueEl) {
                totalDueEl.textContent = formatKs(Math.max(base - (Number(this.value) || 0), 0));
            }
        };
    }
}

function handleOrderItemAction(action, index) {
    const cart = loadCart();
    if (index < 0 || index >= cart.length) return;

    if (action === 'inc') {
        cart[index].quantity += 1;
    } else if (action === 'dec') {
        cart[index].quantity -= 1;
        if (cart[index].quantity <= 0) {
            cart.splice(index, 1);
        }
    } else if (action === 'remove') {
        cart.splice(index, 1);
    }

    saveCart(cart);
    updateCartBadge();
    renderOrderPanel();
}

function openOrderPanel() {
    renderOrderPanel();

    const errorEl = document.getElementById('orderError');
    const successEl = document.getElementById('orderSuccess');
    if (errorEl) errorEl.style.display = 'none';
    if (successEl) successEl.style.display = 'none';

    const modalEl = document.getElementById('orderModal');
    if (!modalEl || typeof bootstrap === 'undefined') return;

    const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
    modal.show();
}

function bindOrderModalInteractions() {
    const openButtons = document.querySelectorAll('[data-order-open="true"], #desktopOrderOpenBtn, #desktopOrderReviewBtn');
    openButtons.forEach((button) => {
        button.addEventListener('click', openOrderPanel);
    });

    const clearBtn = document.getElementById('clearOrderBtn');
    if (clearBtn) {
        clearBtn.addEventListener('click', clearOrder);
    }

    const submitBtn = document.getElementById('submitOrderBtn');
    if (submitBtn) {
        submitBtn.addEventListener('click', submitOrder);
    }
}

function clearOrder() {
    if (loadCart().length === 0) return;

    if (!confirm('Clear the entire order list? This cannot be undone.')) {
        return;
    }

    saveCart([]);
    saveInvoiceDiscount(0);
    clearIdempotencyKey();
    updateCartBadge();
    renderOrderPanel();
}

// --------------------------------------
// Submit order
// --------------------------------------

async function submitOrder() {
    const cart = loadCart();
    const repNameSelect = document.getElementById('repNameSelect');
    const outletNameInput = document.getElementById('outletNameInput');
    const errorEl = document.getElementById('orderError');
    const successEl = document.getElementById('orderSuccess');
    const submitBtn = document.getElementById('submitOrderBtn');

    if (errorEl) errorEl.style.display = 'none';
    if (successEl) successEl.style.display = 'none';

    const repName = repNameSelect ? repNameSelect.value : '';
    const outletName = outletNameInput ? outletNameInput.value.trim() : '';

    if (!repName) {
        if (errorEl) {
            errorEl.textContent = 'Please select your name.';
            errorEl.style.display = '';
        }
        if (repNameSelect) repNameSelect.focus();
        return;
    }

    if (!outletName) {
        if (errorEl) {
            errorEl.textContent = 'Please enter the outlet name.';
            errorEl.style.display = '';
        }
        if (outletNameInput) outletNameInput.focus();
        return;
    }

    if (cart.length === 0) {
        if (errorEl) {
            errorEl.textContent = 'Your order list is empty.';
            errorEl.style.display = '';
        }
        return;
    }

    if (typeof submitOfflineCapableOrder === 'function' && await submitOfflineCapableOrder({
        cart,
        outletName,
        repName,
        submitBtn,
        errorEl,
        successEl,
        repNameSelect,
        outletNameInput,
    })) {
        return;
    }

    const payload = {
        rep_name: repName,
        outlet_name: outletName,
        idempotency_key: getOrCreateIdempotencyKey(),
        items: cart.map(item => ({
            product_pk: item.product_pk,
            quantity: item.quantity,
            tier: item.selected_tier || 'retail',
            discount: Number(item.line_discount) || 0,
        })),
        invoice_discount: loadInvoiceDiscount(),
    };

    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Submitting...';
    }

    fetch('/order/submit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    })
        .then(response => response.json().then(data => ({ ok: response.ok, data })))
        .then(({ ok, data }) => {
            if (!ok) {
                throw new Error(data.error || 'Something went wrong.');
            }

            if (successEl) {
                successEl.textContent = `Order #${data.order_id} submitted - ${formatKs(data.total_due)} due.`;
                successEl.style.display = '';
            }

            saveCart([]);
            saveInvoiceDiscount(0);
            clearIdempotencyKey(); // this order is done - next one starts fresh
            updateCartBadge();
            renderOrderPanel();

            if (repNameSelect) repNameSelect.value = repName; // keep rep selected for the next order
            if (outletNameInput) outletNameInput.value = ''; // outlet changes more often, so clear it

            setTimeout(() => {
                const modalEl = document.getElementById('orderModal');
                if (modalEl && typeof bootstrap !== 'undefined') {
                    const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
                    modal.hide();
                }
            }, 1500);
        })
        .catch(err => {
            if (errorEl) {
                errorEl.textContent = err.message || 'Could not submit order. Check your connection and try again.';
                errorEl.style.display = '';
            }
        })
        .finally(() => {
            if (submitBtn) {
                submitBtn.disabled = false;
                submitBtn.innerHTML = 'Submit Order';
            }
        });
}

// --------------------------------------
// Init
// --------------------------------------

updateCartBadge();
renderDesktopOrderSummary();

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bindOrderModalInteractions);
} else {
    bindOrderModalInteractions();
}
