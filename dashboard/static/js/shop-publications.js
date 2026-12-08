/* Minimal saved-Design Publication controls; the API owns all publication data. */
(function () {
    'use strict';
    function init(root) {
        var select = root.querySelector('#sd-design-select');
        var channel = root.querySelector('#sd-publication-channel');
        var button = root.querySelector('#sd-publication-publish');
        var list = root.querySelector('#sd-publication-list');
        var status = root.querySelector('#sd-publication-status');
        var recheck = root.querySelector('#sd-publication-recheck');
        // Phase A (Message First): readiness checklist + channel picker. The
        // numeric Channel ID input and the Publish gate logic are unchanged;
        // the picker only fills the input, and the checklist only explains.
        var readinessList = root.querySelector('#sd-readiness');
        var publishReason = root.querySelector('#sd-publish-reason');
        // Server-verified readiness for the design currently selected. It is
        // re-read after every save (including repeated saves of the same
        // design) and whenever the selection changes, so this panel can never
        // describe a design the server has already moved past.
        var readinessFor = null;
        var readinessState = 'idle';
        var readinessGeneration = 0;
        var channelPicker = root.querySelector('#sd-publish-channel-picker');
        var channelsRequested = false;
        if (!select || !button || button.dataset.publicationBound) return;
        button.dataset.publicationBound = '1';
        var csrf = window.__CSRF_TOKEN__ || '';
        var listGeneration = 0;
        var publishInFlight = false;
        var recheckInFlight = false;
        // Keep uncertainty attached to the exact Design/channel request, not
        // as a page-wide flag that could warn for another Design.
        var uncertainPublishContexts = Object.create(null);
        var pendingChannels = Object.create(null);
        // M3: loaded publication rows of the current design's list, kept for the
        // duplicate-published-channel confirmation evaluated at publish time.
        var loadedPublications = [];
        var publicationListDesign = null;
        var publicationListState = 'idle';
        button.disabled = true;
        function channelValue() {
            return String((channel && channel.value || '')).trim();
        }
        function channelIsValid() {
            return /^\d{17,20}$/.test(channelValue());
        }
        function selectedOption() {
            // Property-based match over the option list: deterministic in
            // every DOM (selectedOptions and compound selectors are not
            // modeled everywhere).
            if (!select || !select.querySelectorAll || !select.value) return null;
            var options = select.querySelectorAll('option');
            for (var i = 0; i < options.length; i += 1) {
                if (String(options[i].value) === String(select.value)) return options[i];
            }
            return null;
        }
        function selectedDraftProblems() {
            // Derived by the server at load/save time and carried on the option
            // (DRAFT SAVE contract). Never a protection — Preview/Publish
            // re-validate strictly server-side regardless of this value.
            var opt = selectedOption();
            var raw = opt && (opt.draftProblems || (opt.dataset && opt.dataset.draftProblems));
            if (!raw) return null;
            try { return JSON.parse(raw) || []; } catch (_e) { return null; }
        }
        function refreshReadiness() {
            var designId = select.value;
            var generation = ++readinessGeneration;
            if (!designId) {
                readinessFor = null;
                readinessState = 'idle';
                renderReadiness();
                return;
            }
            readinessState = 'loading';
            readinessFor = null;
            renderReadiness();
            fetch('/api/shop-publisher/designs/' + encodeURIComponent(designId) + '/readiness',
                  { credentials: 'same-origin' }).then(function (r) {
                return r.json().then(function (data) { return { ok: r.ok, data: data }; });
            }).then(function (result) {
                if (generation !== readinessGeneration || select.value !== designId) return;
                var data = result.data || {};
                if (!result.ok || data.success !== true) {
                    readinessState = 'failed';
                    readinessFor = null;
                    renderReadiness();
                    return;
                }
                readinessState = 'loaded';
                readinessFor = {
                    designId: String(designId),
                    ready: data.ready === true,
                    blocking: Array.isArray(data.blocking_errors) ? data.blocking_errors : [],
                };
                renderReadiness();
            }).catch(function () {
                if (generation !== readinessGeneration || select.value !== designId) return;
                readinessState = 'failed';
                readinessFor = null;
                renderReadiness();
            });
        }
        function serverReadinessProblems() {
            if (readinessFor && readinessFor.designId === select.value) return readinessFor.blocking;
            return null;
        }
        function readinessItems() {
            var items = [];
            items.push({
                ok: !!select.value,
                text: select.value
                    ? 'A saved design is selected (#' + select.value + ').'
                    : 'Select a saved design first — publishing always sends the saved snapshot.',
            });
            if (select.value) {
                var serverProblems = serverReadinessProblems();
                if (serverProblems !== null) {
                    if (serverProblems.length) {
                        var serverFirst = serverProblems[0];
                        items.push({
                            ok: false,
                            text: 'Not publish-ready — the server refuses this design: ' +
                                (serverFirst && serverFirst.message ? serverFirst.message : 'it still has blocking problems.') +
                                (serverProblems.length > 1 ? ' (+' + (serverProblems.length - 1) + ' more)' : ''),
                        });
                    } else {
                        items.push({
                            ok: true,
                            text: 'The server confirms this saved design is publish-ready.',
                        });
                    }
                } else if (readinessState === 'failed') {
                    items.push({
                        state: 'warn', ok: true,
                        text: 'Readiness could not be re-checked right now; it is re-verified on the server before anything is published.',
                    });
                } else if (readinessState === 'loading') {
                    items.push({ state: 'warn', ok: true, text: 'Re-checking publish readiness…' });
                } else {
                    // Fallback only (the readiness read has not answered yet):
                    // the problems derived at save/load time, which now include
                    // the publish-level blockers as well.
                    var draftProblems = selectedDraftProblems();
                    if (draftProblems === null) {
                        items.push({
                            state: 'warn', ok: true,
                            text: 'Design completeness will be re-checked on the server before anything is published.',
                        });
                    } else if (draftProblems.length) {
                        var first = draftProblems[0];
                        items.push({
                            ok: false,
                            text: 'This saved design is not publish-ready yet: ' +
                                (first && first.message ? first.message : 'it still has blocking problems.') +
                                (draftProblems.length > 1 ? ' (+' + (draftProblems.length - 1) + ' more)' : ''),
                        });
                    } else {
                        items.push({
                            ok: true,
                            text: 'The saved design passes the publish-readiness checks.',
                        });
                    }
                }
            }
            var listOk = publicationListState === 'loaded' && publicationListDesign === select.value;
            items.push({
                ok: listOk,
                text: listOk
                    ? 'The publication list for this design is loaded.'
                    : (publicationListState === 'failed'
                        ? 'The publication list could not load — reselect the design to retry.'
                        : 'Waiting for this design’s publication list to load.'),
            });
            items.push({
                ok: channelIsValid(),
                text: channelIsValid()
                    ? 'Channel ' + channelValue() + ' is a valid channel ID.'
                    : 'Pick a channel from the list (or type its 17–20 digit ID).',
            });
            var uncertain = !!uncertainPublishContexts[publishContextKey(select.value, channelValue())] ||
                pendingChannelLocked(channelValue());
            items.push({
                state: uncertain ? 'warn' : 'ok',
                ok: !uncertain,
                text: uncertain
                    ? 'A pending or uncertain publication exists for this design and channel — sending again can duplicate the message.'
                    : 'No pending or uncertain publication blocks this design and channel.',
            });
            return items;
        }
        function renderReadiness() {
            if (!readinessList) return;
            readinessList.textContent = '';
            var items = readinessItems();
            var firstBlocked = '';
            items.forEach(function (item) {
                var li = document.createElement('li');
                var kind = item.state === 'warn' ? 'warn' : (item.ok ? 'ok' : 'blocked');
                li.className = 'sd-ready-' + kind;
                li.textContent = item.text;
                readinessList.appendChild(li);
                if (!item.ok && kind === 'blocked' && !firstBlocked) firstBlocked = item.text;
            });
            if (publishReason) {
                var serverProblems = select.value ? serverReadinessProblems() : null;
                var draftProblems = select.value ? selectedDraftProblems() : null;
                var notReady = serverProblems !== null ? serverProblems.length > 0
                    : (draftProblems !== null && draftProblems.length > 0);
                publishReason.textContent = button.disabled
                    ? (firstBlocked || 'Publishing is not available yet.')
                    : (channelIsValid()
                        ? (notReady
                            ? 'Not publish-ready — the saved design still has blocking problems; publishing will be refused.'
                            : 'Ready to publish this saved design.')
                        : '');
            }
            if (button.disabled && firstBlocked) button.title = firstBlocked;
            else if (!button.disabled) button.title = channelIsValid() ? '' : 'The channel ID is still missing or invalid.';
        }
        function syncPublishButton() {
            if (recheck) {
                recheck.disabled = recheckInFlight || !select.value || publicationListState !== 'loaded' ||
                    publicationListDesign !== select.value;
            }
            button.disabled = publishInFlight || !select.value || publicationListState !== 'loaded' ||
                publicationListDesign !== select.value;
            renderReadiness();
        }
        function fireInput(el) {
            if (!el) return;
            try {
                if (typeof Event === 'function' && el.dispatchEvent) {
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    return;
                }
            } catch (_e) { /* fall through */ }
            if (typeof el.dispatch === 'function') el.dispatch('input');
        }
        function loadChannelsOnce() {
            if (channelsRequested || !channelPicker) return;
            channelsRequested = true;
            fetch('/api/guild/channels', { credentials: 'same-origin' }).then(function (r) {
                return r.json();
            }).then(function (data) {
                if (!channelPicker) return;
                var results = (data && data.results) || [];
                channelPicker.textContent = '';
                var placeholder = document.createElement('option');
                placeholder.value = '';
                placeholder.textContent = results.length ? 'Select a channel…' : 'No text channels found';
                channelPicker.appendChild(placeholder);
                results.forEach(function (c) {
                    if (!c || c.id === undefined || c.id === null) return;
                    var option = document.createElement('option');
                    option.value = String(c.id);
                    option.textContent = '#' + (c.text || c.name || String(c.id));
                    channelPicker.appendChild(option);
                });
                if (channelIsValid()) channelPicker.value = channelValue();
            }).catch(function () {
                if (!channelPicker) return;
                channelPicker.textContent = '';
                var option = document.createElement('option');
                option.value = '';
                option.textContent = 'Channel list unavailable — type the ID';
                channelPicker.appendChild(option);
            });
        }
        if (channelPicker) {
            channelPicker.addEventListener('focus', loadChannelsOnce);
            channelPicker.addEventListener('mousedown', loadChannelsOnce);
            channelPicker.addEventListener('change', function () {
                var picked = String(channelPicker.value || '');
                if (!picked) return;
                if (channel) channel.value = picked;
                fireInput(channel);
                syncPublishButton();
            });
        }
        if (channel) channel.addEventListener('input', syncPublishButton);
        function publishContextKey(designId, channelId) {
            return String(designId) + ':' + String(channelId);
        }
        // M3: exact channel identity. Discord Snowflakes exceed 2^53, so a JSON
        // number arrives already rounded in the browser; only channel_id_text
        // (an exact decimal string produced in Python before serialization) may
        // be used for channel matching. Channel IDs are NEVER compared as
        // JavaScript Numbers anywhere in this module.
        function publicationChannelKey(pubRow) {
            if (!pubRow) return '';
            if (pubRow.channel_id_text !== undefined && pubRow.channel_id_text !== null) {
                return String(pubRow.channel_id_text);
            }
            return String(Number(pubRow.channel_id)); // legacy row: rounded numeric key (previous behavior)
        }
        // The duplicate-published confirmation may only trigger on an EXACT
        // channel match (channel_id_text). A legacy row without the exact text
        // can never prove exactness in the browser, so it never triggers the
        // extra confirmation (the pending/uncertain safety guards still run).
        function publicationChannelExactMatch(pubRow, channelRaw) {
            if (!pubRow || !channelRaw) return false;
            var text = pubRow.channel_id_text;
            return text !== undefined && text !== null && String(text).trim() !== '' &&
                String(text).trim() === String(channelRaw);
        }
        // Pending/uncertain SAFETY lock: exact key first; legacy rows are keyed
        // by the rounded numeric form, so also probe that form of the input —
        // identical to the pre-M3 behavior, never weaker.
        function pendingChannelLocked(channelRaw) {
            if (!channelRaw) return false;
            return !!pendingChannels[channelRaw] || !!pendingChannels[String(Number(channelRaw))];
        }
        function isCurrentContext(designId, generation) {
            return select.value === designId && publicationListDesign === designId &&
                generation === listGeneration;
        }
        function request(url, method, body) {
            return fetch(url, {method: method, credentials: 'same-origin', headers: {
                'Content-Type': 'application/json', 'X-CSRF-Token': csrf
            }, body: body ? JSON.stringify(body) : undefined}).then(function (r) {
                return r.json().then(function (data) {
                    // A warning acknowledgement is NOT an error and NOT a retry:
                    // the server (dashboard/api/shop_publications.py) answers
                    // HTTP 200 with requires_warning_ack:true plus a
                    // single-use token bound to the design's exact fingerprint.
                    // It is surfaced as a tagged Error so every caller — Publish
                    // and the per-row Update — must go through confirmWarningAck()
                    // explicitly. It can never resolve as a success, and it can
                    // never be swallowed into a silent no-op again.
                    if (r.ok && data && data.requires_warning_ack === true) {
                        var ack = new Error(data.message || 'Review these warnings and confirm.');
                        ack.status = r.status;
                        ack.warningAck = data;
                        throw ack;
                    }
                    if (!r.ok && r.status !== 202) {
                        var text = data.error || 'Request failed';
                        // A blocked Update lists every validation problem; show them all, not just the first.
                        if (Array.isArray(data.problems) && data.problems.length > 1) {
                            text += ' (+' + (data.problems.length - 1) + ' more: ' + data.problems.slice(1, 4).map(function (item) {
                                return item && item.message ? item.message : String(item && item.code || 'problem');
                            }).join('; ') + (data.problems.length > 4 ? '; …' : '') + ')';
                        }
                        var error = new Error(text); error.status = r.status; throw error;
                    }
                    return data;
                });
            });
        }
        // Explicit, user-consented acknowledgement of the server's CURRENT
        // warnings. Nothing is auto-accepted: a declined confirmation leaves
        // the design and any Discord message untouched, and the token is
        // single-use (the server revalidates design + fingerprint on the
        // resubmission and refuses a stale or tampered one).
        function confirmWarningAck(error, verb) {
            var ack = error && error.warningAck;
            if (!ack) return false;
            var lines = (ack.warnings || []).map(function (warning) {
                return '• ' + (warning.message || warning.code || 'warning');
            });
            var text = 'This design has warnings you must accept before ' + verb + ':\n\n' +
                (lines.length ? lines.join('\n') : '• (no detail provided)') +
                '\n\nNothing has been sent yet. Continue with ' + verb + ' anyway?';
            return ack.warning_token && window.confirm(text) ? ack.warning_token : false;
        }
        function render() {
            var designId = select.value;
            var generation = ++listGeneration;
            list.textContent = '';
            pendingChannels = Object.create(null);
            loadedPublications = [];
            publicationListDesign = designId || null;
            publicationListState = designId ? 'loading' : 'idle';
            syncPublishButton();
            if (!designId) return;
            request('/api/shop-publisher/designs/' + encodeURIComponent(designId) + '/publications', 'GET').then(function (data) {
                if (generation !== listGeneration || select.value !== designId) return;
                if (!data || data.success !== true || !Array.isArray(data.publications)) {
                    throw new Error((data && data.error) || 'Publication list could not be verified.');
                }
                publicationListState = 'loaded';
                syncPublishButton();
                list.textContent = '';
                loadedPublications = (data.publications || []).slice();
                (data.publications || []).forEach(function (p) {
                    if (p.status === 'pending') pendingChannels[publicationChannelKey(p)] = true;
                    var li = document.createElement('li');
                    li.textContent = 'Channel ' + publicationChannelKey(p) + ' · ' + p.status + (p.message_id ? ' · message ' + p.message_id : '');
                    var hasMessageId = p.message_id !== null && p.message_id !== undefined && String(p.message_id).trim() !== '';
                    // A definitively failed send never created a Discord message, so only
                    // this exact state may be cleared; `pending` (uncertain) stays locked.
                    var failedOrphan = p.status === 'failed' && !hasMessageId;
                    function showLocked(message) {
                        var locked = document.createElement('span');
                        locked.textContent = ' Not actionable: ' + message;
                        li.appendChild(locked);
                    }
                    if (p.status === 'replacement_sending') {
                        showLocked('replacement send is in progress; this state remains locked until its outcome is known.');
                    } else if (p.status === 'replacement_send_uncertain') {
                        if (!hasMessageId) {
                            showLocked('there is no confirmed message ID for explicit replacement authorization.');
                        } else {
                            var recover = document.createElement('button'); recover.type = 'button';
                            recover.textContent = 'Authorize replacement retry';
                            recover.addEventListener('click', function () {
                                if (select.value !== designId || generation !== listGeneration) return;
                                if (!window.confirm('The previous replacement may already exist. Authorize one deliberate replacement attempt?')) return;
                                recover.disabled = true;
                                request('/api/shop-publisher/publications/' + p.id + '/authorize-replacement', 'POST', {}).then(function (result) {
                                    if (!isCurrentContext(designId, generation)) return;
                                    status.textContent = result.message || 'Replacement retry authorized; choose Update deliberately.'; render();
                                }).catch(function (e) {
                                    if (!isCurrentContext(designId, generation)) return;
                                    status.textContent = e.message;
                                    recover.disabled = false;
                                });
                            }); li.appendChild(recover);
                        }
                    } else if (p.status === 'pending' || p.status === 'updating' || p.status === 'unpublishing') {
                        showLocked(p.status === 'pending'
                            ? 'publish is pending or uncertain; no retry, Update, or Unpublish is available.'
                            : 'a lifecycle operation is in progress or locked; Update and Unpublish are unavailable.');
                    } else if (!hasMessageId && !failedOrphan) {
                        showLocked('no confirmed message ID is recorded; Update and Unpublish are unavailable.');
                    } else if (p.status !== 'published' && p.status !== 'attention' &&
                            p.status !== 'replacement_retry_authorized' && !failedOrphan) {
                        showLocked('this lifecycle state does not permit Update or Unpublish.');
                    } else {
                        var rowActionInFlight = false;
                        (p.status === 'replacement_retry_authorized' ? ['Update'] : failedOrphan ? ['Unpublish'] : ['Update', 'Unpublish']).forEach(function (label) {
                            var action = document.createElement('button'); action.type = 'button'; action.textContent = label;
                            action.addEventListener('click', function () {
                                if (!isCurrentContext(designId, generation) || rowActionInFlight) return;
                                if (label === 'Unpublish' && !window.confirm(failedOrphan
                                    ? 'The send failed and no Discord message exists. Remove this failed Publication record?'
                                    : 'Delete this Discord message and remove its Publication?')) return;
                                rowActionInFlight = true;
                                var rowButtons = li.querySelectorAll('button');
                                for (var buttonIndex = 0; buttonIndex < rowButtons.length; buttonIndex += 1) {
                                    rowButtons[buttonIndex].disabled = true;
                                }
                                var url = '/api/shop-publisher/publications/' + p.id + (label === 'Update' ? '/update' : '');
                                function releaseRowActions() {
                                    rowActionInFlight = false;
                                    for (var i = 0; i < rowButtons.length; i += 1) rowButtons[i].disabled = false;
                                }
                                function run(token) {
                                    if (!isCurrentContext(designId, generation)) return Promise.resolve();
                                    return request(url, label === 'Update' ? 'POST' : 'DELETE', token ? {warning_token: token} : {}).then(function (result) {
                                        // A completion that lands after the user
                                        // selected another Design must not
                                        // overwrite that Design's status.
                                        if (!isCurrentContext(designId, generation)) return;
                                        status.textContent = result.error || (label === 'Unpublish' && result.channel_deleted
                                            ? 'The channel no longer exists; the Publication record was cleared.'
                                            : label === 'Unpublish' && result.already_missing
                                                ? 'The message was already gone; the Publication record was cleared.'
                                                : label + ' completed.');
                                        render();
                                    });
                                }
                                run(null).catch(function (e) {
                                    if (!isCurrentContext(designId, generation)) return;
                                    var token = confirmWarningAck(e, label === 'Update' ? 'updating the message' : 'removing the publication');
                                    if (token) {
                                        status.textContent = 'Warnings acknowledged; ' + label.toLowerCase() + ' in progress…';
                                        return run(token).catch(function (again) {
                                            if (!isCurrentContext(designId, generation)) return;
                                            status.textContent = again.message;
                                            releaseRowActions();
                                        });
                                    }
                                    if (e.warningAck) {
                                        status.textContent = label + ' cancelled; no change was sent.';
                                        releaseRowActions();
                                        return;
                                    }
                                    status.textContent = e.message;
                                    render();
                                });
                            }); li.appendChild(action);
                        });
                    }
                    if (p.status === 'pending' || p.status === 'attention' || p.status === 'replacement_send_uncertain') {
                        // Last resort when Unpublish cannot resolve the record (for example the bot lost the
                        // server). Database-only: Discord is never contacted and a message may still exist.
                        var forget = document.createElement('button'); forget.type = 'button';
                        forget.textContent = 'Remove record only';
                        forget.addEventListener('click', function () {
                            if (!isCurrentContext(designId, generation)) return;
                            if (!window.confirm('Remove this Publication record from the database only?\n\n' +
                                'Discord is NOT contacted. If a message still exists in the channel, delete it manually. ' +
                                'Use this only when Unpublish cannot resolve the record.')) return;
                            forget.disabled = true;
                            request('/api/shop-publisher/publications/' + p.id + '/forget', 'POST', {confirm: true}).then(function () {
                                if (!isCurrentContext(designId, generation)) return;
                                status.textContent = 'Record removed. Discord was not contacted; delete any remaining message manually.';
                                render();
                            }).catch(function (e) {
                                if (!isCurrentContext(designId, generation)) return;
                                status.textContent = e.message;
                                forget.disabled = false;
                            });
                        });
                        li.appendChild(forget);
                    }
                    list.appendChild(li);
                });
            }).catch(function (e) {
                if (generation === listGeneration && select.value === designId) {
                    publicationListState = 'failed';
                    syncPublishButton();
                    status.textContent = e.message;
                }
            });
        }
        if (recheck) recheck.addEventListener('click', function () {
            var designId = select.value, generation = listGeneration;
            if (!designId || recheckInFlight || publicationListState !== 'loaded' || publicationListDesign !== designId) return;
            recheckInFlight = true; syncPublishButton();
            status.textContent = 'Checking Discord…';
            request('/api/shop-publisher/designs/' + designId + '/publications/recheck', 'POST', {}).then(function (r) {
                if (!isCurrentContext(designId, generation)) return;
                var parts = [(r.removed || 0) + ' stale record(s) cleared'];
                if (r.still_present) parts.push(r.still_present + ' still on Discord');
                if (r.unverified) parts.push(r.unverified + ' could not be verified and were left untouched');
                status.textContent = 'Re-check complete: ' + parts.join('; ') + '.';
                render();
            }).catch(function (e) {
                if (!isCurrentContext(designId, generation)) return;
                status.textContent = e.message;
            }).then(function () { recheckInFlight = false; syncPublishButton(); });
        });
        select.addEventListener('change', function () {
            // Status belongs to the Design that initiated it. Clear it before
            // loading another Design; in-flight callbacks use their captured
            // list generation and cannot write into this new context.
            status.textContent = '';
            render();
            refreshReadiness();
        });
        // The Designer saves (auto-save AND the Save button) and asks for one
        // refresh of this panel afterwards, because the SAME design id can be
        // saved repeatedly — a selection-change listener alone would miss it.
        root.addEventListener('sd:design-saved', function (event) {
            var savedId = event && event.detail && event.detail.id;
            if (savedId === undefined || savedId === null) return;
            if (String(savedId) !== String(select.value)) return;
            // Only readiness is re-read here: the publication list and the
            // selection are untouched by a save, and reloading them would
            // double every request.
            refreshReadiness();
        });
        button.addEventListener('click', function () {
            if (publishInFlight) return;
            // Snowflake safety: Discord channel IDs exceed JS's safe-integer
            // range, so the exact digit string is validated and sent as-is.
            var designId = select.value, channelRaw = (channel.value || '').trim();
            if (publicationListState !== 'loaded' || publicationListDesign !== designId) {
                syncPublishButton();
                status.textContent = 'Wait for this Design’s Publication list to load successfully before publishing.';
                return;
            }
            if (!designId || !/^\d{17,20}$/.test(channelRaw)) { status.textContent = 'Select a saved Design and enter a valid channel ID.'; return; }
            var requestGeneration = listGeneration;
            var contextKey = publishContextKey(designId, channelRaw);
            // M3: duplicate-published confirmation — fires ONLY when this exact
            // saved design already has a SUCCESSFUL publication in this exact
            // channel (string-exact Snowflake match via channel_id_text). It is
            // purely publication-row based: multiple embeds inside one
            // publication never trigger it.
            var duplicatePublished = null;
            for (var pubIndex = 0; pubIndex < loadedPublications.length; pubIndex += 1) {
                var pubRow = loadedPublications[pubIndex];
                if (pubRow && pubRow.status === 'published' &&
                        String(pubRow.design_id) === String(designId) &&
                        publicationChannelExactMatch(pubRow, channelRaw)) {
                    duplicatePublished = pubRow;
                    break;
                }
            }
            if (duplicatePublished && !window.confirm(
                'This design already has a PUBLISHED message in this exact channel' +
                (duplicatePublished.message_id ? ' (message ' + duplicatePublished.message_id + ')' : '') + '.\n\n' +
                'Publishing again creates ANOTHER SEPARATE Discord message in that channel. ' +
                'It does NOT edit, replace, or merge with the existing message — multiple embeds stay inside ONE message; only publishing again creates a new one.\n\n' +
                'Create another separate Discord message anyway?')) return;
            // Snowflake safety: channel IDs exceed 2^53, so ALL matching uses
            // exact decimal strings (channel_id_text) — never JavaScript Number.
            if ((uncertainPublishContexts[contextKey] || pendingChannelLocked(channelRaw)) &&
                    !window.confirm('A Publication for this Design and channel is pending or has an uncertain outcome. Sending again can create another message. Deliberately create a separate Publication anyway?')) return;
            publishInFlight = true;
            syncPublishButton();
            status.textContent = 'Preparing publication…';
            function publish(token) {
                if (!isCurrentContext(designId, requestGeneration)) return Promise.resolve();
                return request('/api/shop-publisher/publications/publish', 'POST', {
                    design_id: Number(designId), channel_id: channelRaw, warning_token: token
                }).then(function (result) {
                    if (result.uncertain) uncertainPublishContexts[contextKey] = true;
                    if (result.publication && result.publication.status === 'published') {
                        delete uncertainPublishContexts[contextKey];
                    }
                    if (!isCurrentContext(designId, requestGeneration)) return;
                    if (result.uncertain) {
                        status.textContent = 'UNCERTAIN — Publication remains pending. Do not retry unless you deliberately accept possible duplication.';
                    } else if (result.publication && result.publication.status === 'published') {
                        status.textContent = 'Publication confirmed.';
                    } else {
                        status.textContent = result.error || 'Publish did not confirm success.';
                    }
                    render();
                });
            }
            // The whole publish runs as ONE promise chain whose final handler
            // always releases `publishInFlight`, whatever happened above it.
            //
            // The warning retry deliberately lives INSIDE this chain instead of
            // being returned from a catch handler: `return publish(token)` from
            // catch only re-enters the chain when the caller keeps chaining, so
            // a REJECTED retry used to escape the trailing `.then()` and leave
            // the Publish button disabled forever. requestPublish() always
            // resolves — it reports its own outcome — and the call is wrapped in
            // try/catch so a synchronous throw cannot skip the release either.
            function requestPublish(token) {
                try {
                    return publish(token).then(function () {
                        return false;  // publish() already rendered the outcome
                    }, function (e) {
                        // Warnings first: nothing has been sent, so this is not
                        // an uncertain outcome — it becomes a publish only if the
                        // user explicitly accepts the exact warnings the server
                        // just listed.
                        if (e && e.warningAck) {
                            if (!isCurrentContext(designId, requestGeneration)) return false;
                            var ackToken = confirmWarningAck(e, 'publishing');
                            if (!ackToken) {
                                status.textContent = 'Publish cancelled; no message was sent.';
                                return false;
                            }
                            status.textContent = 'Warnings acknowledged; publishing…';
                            return requestPublish(ackToken);
                        }
                        // A browser-level failure may occur after the server
                        // sent; keep that uncertainty with the initiating
                        // Design/channel only.
                        var networkFailure = !e || !e.status;
                        if (networkFailure) uncertainPublishContexts[contextKey] = true;
                        if (!isCurrentContext(designId, requestGeneration)) return false;
                        status.textContent = networkFailure
                            ? 'UNCERTAIN — the request outcome is unknown. Do not retry unless you deliberately accept possible duplication.'
                            : ((e && e.message) || 'Publish failed.');
                        return false;
                    });
                } catch (error) {
                    // A synchronous throw (for example a mock or a browser that
                    // throws before returning a promise) must not skip the
                    // release below.
                    var syncNetworkFailure = !error || !error.status;
                    if (syncNetworkFailure) uncertainPublishContexts[contextKey] = true;
                    if (isCurrentContext(designId, requestGeneration)) {
                        status.textContent = syncNetworkFailure
                            ? 'UNCERTAIN — the request outcome is unknown. Do not retry unless you deliberately accept possible duplication.'
                            : ((error && error.message) || 'Publish failed.');
                    }
                    return Promise.resolve(false);
                }
            }
            function releasePublish() {
                publishInFlight = false;
                syncPublishButton();
            }
            requestPublish(null).then(releasePublish, releasePublish);
        });
        render();
        // The Designer may already have a design selected on boot (a save can
        // land before this module binds), so read readiness once here too.
        refreshReadiness();
    }
    function boot() { document.querySelectorAll('[data-page-module="shop-designer"]').forEach(init); }
    document.addEventListener('DOMContentLoaded', boot);
    document.addEventListener('htmx:afterSwap', boot);
    boot();
}());
