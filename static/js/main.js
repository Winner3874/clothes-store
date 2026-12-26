(() => {
    const formatPrice = (amount) => new Intl.NumberFormat("zh-TW").format(amount);

    const initializeInteractions = () => {
        document.querySelectorAll("[data-notification-preferences]").forEach((form) => {
            const checkbox = form.querySelector('input[name="email_notifications"]');
            if (!checkbox || checkbox.disabled || form.dataset.bound) return;
            form.dataset.bound = "true";
            checkbox.addEventListener("change", () => {
                const action = form.querySelector('input[name="action"]');
                if (action) action.value = "notification_preferences";
                form.requestSubmit();
            });
        });

        document.querySelectorAll(".notification-menu[data-read-all-url]").forEach((menu) => {
            if (menu.dataset.readAllBound) return;
            menu.dataset.readAllBound = "true";
            menu.addEventListener("toggle", () => {
                if (!menu.open || menu.dataset.readAllDone) return;
                menu.dataset.readAllDone = "true";
                const badge = menu.querySelector(".notification-count");
                const unreadCount = badge?.textContent;
                badge?.remove();
                fetch(menu.dataset.readAllUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: { "X-Requested-With": "XMLHttpRequest" },
                }).then((response) => {
                    if (!response.ok) throw new Error("Could not mark notifications as read");
                    menu.querySelectorAll(".notification-preview.unread,.notification-preview-card.unread").forEach((item) => item.classList.remove("unread"));
                    document.querySelectorAll(".notification-card.unread").forEach((item) => item.classList.remove("unread"));
                    document.querySelectorAll(".notification-unread-label,.notification-read-button,.notification-mark-all").forEach((item) => item.remove());
                }).catch(() => {
                    menu.dataset.readAllDone = "";
                    if (badge && unreadCount) {
                        badge.textContent = unreadCount;
                        menu.querySelector("summary")?.append(badge);
                    }
                });
            });
        });

        document.querySelectorAll("[data-avatar-picker]").forEach((picker) => {
            const form = picker.closest(".avatar-upload");
            const input = form?.querySelector("input[type='file']");
            const options = form?.querySelector("[data-avatar-upload-options]");
            const fileName = form?.querySelector("[data-avatar-filename]");
            if (!input || picker.dataset.bound) return;
            picker.dataset.bound = "true";
            picker.addEventListener("click", () => {
                if (window.confirm("是否更改頭像？")) input.click();
            });
            input.addEventListener("change", () => {
                const file = input.files?.[0];
                if (!file) return;
                let preview = picker.querySelector("img");
                if (!preview) {
                    preview = document.createElement("img");
                    preview.alt = "";
                    picker.append(preview);
                }
                preview.src = URL.createObjectURL(file);
                if (options) options.hidden = false;
                if (fileName) fileName.textContent = `${file.name} · JPG / PNG / WebP / GIF; max 5 MB`;
            });
        });
        document.querySelectorAll("[data-review-filter]").forEach((select) => {
            if (select.dataset.bound) return;
            select.dataset.bound = "true";
            select.addEventListener("change", () => select.form?.requestSubmit());
        });
        document.querySelectorAll("[data-toggle-review-form]").forEach((button) => {
            if (button.dataset.bound) return;
            button.dataset.bound = "true";
            const initialTarget = document.getElementById(button.dataset.toggleReviewForm);
            button.setAttribute("aria-expanded", String(Boolean(initialTarget && !initialTarget.hidden)));
            button.addEventListener("click", () => {
                button.closest(".review-overflow-menu")?.removeAttribute("open");
                const form = document.getElementById(button.dataset.toggleReviewForm);
                if (!form) return;
                form.hidden = !form.hidden;
                if (form.matches(".review-edit-form")) {
                    const oldBody = form.closest(".review-card")?.querySelector(".review-body");
                    if (oldBody) oldBody.hidden = !form.hidden;
                }
                button.setAttribute("aria-expanded", String(!form.hidden));
                if (!form.hidden) form.querySelector("textarea")?.focus({preventScroll:true});
            });
        });
        document.querySelectorAll(".review-overflow-menu").forEach((menu) => {
            if (menu.dataset.closeOnActionBound) return;
            menu.dataset.closeOnActionBound = "true";
            menu.addEventListener("click", (event) => {
                if (event.target.closest("button, a, form")) menu.removeAttribute("open");
            });
        });
        document.querySelectorAll("[data-star-rating]").forEach((rating) => {
            if (rating.dataset.bound) return;
            rating.dataset.bound = "true";
            const setPreview = (value) => { rating.dataset.preview = String(value); };
            rating.querySelectorAll("label[data-star-value]").forEach((star) => {
                star.addEventListener("pointerenter", () => setPreview(star.dataset.starValue));
                star.addEventListener("click", () => {
                    const input = rating.querySelector(`input[value="${star.dataset.starValue}"]`);
                    if (input) {
                        input.checked = true;
                        rating.dataset.selected = star.dataset.starValue;
                    }
                });
            });
            rating.addEventListener("pointerleave", () => { delete rating.dataset.preview; });
            rating.querySelectorAll("input[type='radio']").forEach((input) => input.addEventListener("change", () => {
                rating.dataset.selected = input.value;
            }));
        });
        document.querySelectorAll("[data-card-link]").forEach((card) => {
            if (card.dataset.bound) return;
            card.dataset.bound = "true";
            const openCard = (event) => {
                if (event.target.closest("a,button,form,details,select,input,textarea")) return;
                window.location.href = card.dataset.cardLink;
            };
            card.addEventListener("click", openCard);
            card.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); openCard(event); } });
        });
        document.querySelectorAll("[data-status-filter]").forEach((select) => {
            if (select.dataset.bound) return;
            select.dataset.bound = "true";
            select.addEventListener("change", () => select.form?.requestSubmit());
        });

        document.querySelectorAll("[data-order-status-form]").forEach((form) => {
            const select = form.querySelector("[data-order-status-input]");
            const notice = form.querySelector("[data-unsaved-status]");
            const saveButton = form.querySelector("[data-save-order-status]");
            if (!select || !notice || !saveButton || form.dataset.bound) return;
            form.dataset.bound = "true";
            const updateDirtyState = () => {
                const changed = select.value !== form.dataset.originalStatus;
                notice.hidden = !changed;
                saveButton.disabled = !changed;
            };
            select.addEventListener("change", updateDirtyState);
            updateDirtyState();
        });

        document.querySelectorAll("[data-cart-row]").forEach((row) => {
            const quantityInput = row.querySelector("[data-cart-quantity]");
            if (!quantityInput || quantityInput.dataset.bound) return;
            quantityInput.dataset.bound = "true";
            const maxQuantity = Math.max(1, Number.parseInt(quantityInput.max, 10) || 99);

            const updateCartTotals = () => {
                let cartTotal = 0;
                document.querySelectorAll("[data-cart-row]").forEach((cartRow) => {
                    const input = cartRow.querySelector("[data-cart-quantity]");
                    const quantity = Number.parseInt(input?.value, 10);
                    if (!Number.isInteger(quantity) || quantity < 1) return;
                    const lineTotal = Number.parseInt(cartRow.dataset.unitPrice, 10) * quantity;
                    cartRow.querySelector("[data-line-total]").textContent = formatPrice(lineTotal);
                    cartTotal += lineTotal;
                });
                const totalElement = document.querySelector("[data-cart-total]");
                if (totalElement) totalElement.textContent = formatPrice(cartTotal);
            };

            quantityInput.addEventListener("input", updateCartTotals);
            let saveTimer;
            const saveQuantity = () => {
                const quantity = Number.parseInt(quantityInput.value, 10) || 1;
                quantityInput.value = Math.min(maxQuantity, Math.max(1, quantity));
                updateCartTotals();
                clearTimeout(saveTimer);
                saveTimer = setTimeout(() => quantityInput.form.requestSubmit(), 250);
            };
            quantityInput.addEventListener("change", saveQuantity);
            row.querySelectorAll("[data-quantity-step]").forEach((button) => {
                button.addEventListener("click", () => {
                    const step = Number.parseInt(button.dataset.quantityStep, 10);
                    const quantity = Number.parseInt(quantityInput.value, 10) || 1;
                    quantityInput.value = Math.min(maxQuantity, Math.max(1, quantity + step));
                    saveQuantity();
                });
            });
        });
        document.querySelectorAll("[data-gallery]").forEach((gallery) => {
            if (gallery.dataset.bound) return;
            gallery.dataset.bound = "true";
            const thumbs = [...document.querySelectorAll("[data-gallery-image]")];
            if (thumbs.length < 2) gallery.querySelectorAll("[data-gallery-step]").forEach((button) => button.hidden = true);
            const show = (index) => {
                if (!thumbs.length) return;
                const selected = (index + thumbs.length) % thumbs.length;
                gallery.dataset.galleryIndex = String(selected);
                const image = gallery.querySelector("[data-gallery-main]");
                if (image) image.src = thumbs[selected].dataset.galleryImage;
                thumbs.forEach((thumb, i) => {
                    thumb.classList.toggle("active", i === selected);
                    if (i === selected) thumb.scrollIntoView({block:"nearest", inline:"nearest", behavior:"smooth"});
                });
            };
            gallery.querySelectorAll("[data-gallery-step]").forEach((button) => button.addEventListener("click", () => show(Number(gallery.dataset.galleryIndex || 0) + Number(button.dataset.galleryStep))));
            thumbs.forEach((button, i) => button.addEventListener("click", () => show(i)));
        });
        document.querySelectorAll("[data-card-gallery]").forEach((gallery) => {
            const photos = gallery.dataset.images.split("|").filter(Boolean);
            let index = 0;
            gallery.querySelectorAll("[data-card-step]").forEach((button) => button.addEventListener("click", (event) => {
                event.preventDefault(); event.stopPropagation();
                index = (index + Number(button.dataset.cardStep) + photos.length) % photos.length;
                gallery.querySelector("[data-card-photo]").src = photos[index];
                gallery.querySelector("[data-card-count]").textContent = `${index + 1} / ${photos.length}`;
            }));
        });

        document.querySelectorAll("[data-open-product-modal]").forEach((button) => {
            if (button.dataset.bound) return;
            button.dataset.bound = "true";
            button.addEventListener("click", () => {
                const dialog = document.querySelector("[data-product-order-dialog]");
                if (!dialog) return;
                const form = dialog.querySelector("[data-product-order-form]");
                const colorSelect = dialog.querySelector("[data-dialog-colors]");
                const sizeSelect = dialog.querySelector("[data-dialog-sizes]");
                const quantity = dialog.querySelector("[data-dialog-quantity]");
                const stock = Math.max(0, Number.parseInt(button.dataset.productStock, 10) || 0);
                const fill = (select, source) => {
                    select.replaceChildren(...source.split(",").map((value) => value.trim()).filter(Boolean).map((value) => {
                        const option = document.createElement("option");
                        option.value = value;
                        option.textContent = value;
                        return option;
                    }));
                };
                dialog.querySelector("[data-dialog-product-name]").textContent = button.dataset.productName;
                dialog.querySelector("[data-dialog-stock]").textContent = `\u5269\u9918\u6578\u91CF\uFF1A${stock}`;
                form.action = button.dataset.addUrl;
                fill(colorSelect, button.dataset.colorOptions || "Default");
                fill(sizeSelect, button.dataset.sizeOptions || "One size");
                quantity.max = String(Math.max(1, Math.min(stock, 99)));
                quantity.value = "1";
                dialog.showModal();
            });
        });
    };

    // Keep normal browser form navigation for search, cart, favorites, and checkout.
    // Intercepting every form with fetch made these core actions silently fail when
    // a request was redirected or the response could not be swapped into the page.
    document.addEventListener("submit", (event) => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement) || form.target === "_blank" || form.method === "dialog") return;
        if (form.matches("[data-confirm-delete]") && !window.confirm(form.dataset.confirmDelete || "確定要刪除嗎？")) {
            event.preventDefault();
            return;
        }
        if (form.matches(".favorite-form, .favorite-toggle")) {
            event.preventDefault();
            const button = form.querySelector("button[type='submit']");
            if (!button || form.dataset.saving === "true") return;
            form.dataset.saving = "true";
            button.disabled = true;
            fetch(form.action, {
                method: "POST",
                body: new FormData(form),
                headers: { "X-Requested-With": "XMLHttpRequest" },
                credentials: "same-origin"
            }).then((response) => {
                if (!response.ok) throw new Error("Favorite update failed");
                return response.json();
            }).then(({ added }) => {
                if (form.matches(".favorite-form")) {
                    const label = added ? "取消收藏" : "收藏";
                    button.textContent = added ? "♥" : "♡";
                    button.setAttribute("aria-label", label);
                    button.title = label;
                } else {
                    button.textContent = added ? "♥ 取消收藏" : "♡ 加入收藏";
                }
            }).catch(() => window.location.reload()).finally(() => {
                form.dataset.saving = "false";
                button.disabled = false;
            });
            return;
        }
        if (form.matches("[data-review-ajax-like]")) {
            event.preventDefault();
            const button = form.querySelector("button");
            if (!button || form.dataset.saving === "true") return;
            form.dataset.saving = "true";
            fetch(form.action, {method:"POST", body:new FormData(form), headers:{"X-Requested-With":"XMLHttpRequest"}, credentials:"same-origin"})
                .then((response) => { if (!response.ok) throw new Error("Like update failed"); return response.json(); })
                .then((data) => {
                    button.dataset.liked = data.added ? "true" : "false";
                    button.setAttribute("aria-pressed", button.dataset.liked);
                    button.classList.toggle("is-liked", data.added);
                    const label = button.querySelector("span");
                    if (label) label.textContent = `\u8b9a ${data.like_count}`;
                })
                .catch(() => {})
                .finally(() => { form.dataset.saving = "false"; });
            return;
        }
        if (form.matches("[data-review-ajax-reply]")) {
            event.preventDefault();
            const button = form.querySelector("button[type='submit']");
            const textarea = form.querySelector("textarea[name='comment']");
            if (!button || !textarea || form.dataset.saving === "true") return;
            form.dataset.saving = "true";
            button.disabled = true;
            fetch(form.action, {method:"POST", body:new FormData(form), headers:{"X-Requested-With":"XMLHttpRequest"}, credentials:"same-origin"})
                .then((response) => { if (!response.ok) throw new Error("Reply failed"); return response.json(); })
                .then((data) => {
                    const card = form.closest(".review-card");
                    const replies = card?.querySelector(".review-replies");
                    const empty = replies?.querySelector(".review-note");
                    if (empty) empty.remove();
                    const reply = document.createElement("article");
                    reply.className = "review-reply";
                    const header = document.createElement("header");
                    const name = document.createElement("strong"); name.textContent = data.name;
                    const time = document.createElement("time"); time.textContent = data.created_at;
                    const body = document.createElement("p"); body.textContent = data.comment;
                    header.append(name, time); reply.append(header, body); replies?.append(reply);
                    textarea.value = "";
                    const toggle = card?.querySelector(".review-reply-toggle");
                    if (toggle) {
                        const count = Number.parseInt(toggle.dataset.replyCount || "0", 10) + 1;
                        toggle.dataset.replyCount = String(count);
                        toggle.textContent = `-${count} \u5247\u56de\u8986-`;
                    }
                })
                .catch(() => window.alert("\u56de\u8986\u9001\u51fa\u5931\u6557\uff0c\u8acb\u518d\u8a66\u4e00\u6b21\u3002"))
                .finally(() => { form.dataset.saving = "false"; button.disabled = false; });
            return;
        }
        if (form.matches("[data-product-order-form]")) {
            const scrollField = form.querySelector("[data-scroll-position]");
            if (scrollField) scrollField.value = String(Math.round(window.scrollY));
        }
        if (form.matches(".favorite-form")) {
            const scrollField = form.querySelector("[data-favorite-scroll]");
            if (scrollField) scrollField.value = String(Math.round(window.scrollY));
        }
        if (form.matches("[data-confirm-checkout]") && !window.confirm("\u78ba\u5b9a\u8981\u9001\u51fa\u8a02\u55ae\u55ce\uff1f")) {
            event.preventDefault();
            return;
        }
        if (form.matches("[data-confirm-clear]") && !window.confirm("\u78ba\u5b9a\u8981\u6e05\u7a7a\u8cfc\u7269\u8eca\u55ce\uff1f")) {
            event.preventDefault();
            return;
        }
    });

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initializeInteractions, { once: true });
    } else {
        initializeInteractions();
    }

    const restoreProductListScroll = () => {
        const match = window.location.hash.match(/^#scroll-y-(\d+)$/);
        if (match) {
            window.scrollTo(0, Number.parseInt(match[1], 10));
            history.replaceState(history.state, "", window.location.pathname + window.location.search);
        }
        document.documentElement.classList.remove("scroll-restoring");
        document.querySelector("#scroll-restore-style")?.remove();
    };
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", restoreProductListScroll, { once: true });
    } else {
        restoreProductListScroll();
    }
})();
