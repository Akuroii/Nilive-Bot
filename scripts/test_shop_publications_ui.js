#!/usr/bin/env node
'use strict';
// Regression tests for Publication UI list gating, races, and in-flight locking.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { createDom, createWindow, withReadinessStub } = require('./support/dom_stub.js');
const dom = createDom(), win = createWindow(), doc = dom.document;
const root = doc.createElement('div');
root.setAttribute('data-page-module', 'shop-designer');
const ids = {};
['sd-design-select', 'sd-publication-channel', 'sd-publication-publish',
 'sd-publication-list', 'sd-publication-status'].forEach(id => {
    const node = doc.createElement(id === 'sd-design-select' ? 'select' : 'div');
    node.id = id; ids[id] = node; root.appendChild(node);
});
ids['sd-design-select'].value = 'A';
// A realistic 19-digit Discord snowflake: outside JS's 2^53 safe-integer range,
// so any Number() coercion of it corrupts the trailing digits.
const SNOWFLAKE = '1088248319982006322';
ids['sd-publication-channel'].value = SNOWFLAKE;
doc.body.appendChild(root);
win.__CSRF_TOKEN__ = 'csrf';
const confirmations = [];
let confirmAccept = true;
win.confirm = message => { confirmations.push(message); return confirmAccept; };
const calls = [], deferred = [];
// The Publish panel now re-reads server readiness on its own; answer that read
// inline so the deferred queue still lines up with the list/action requests.
win.fetch = withReadinessStub((url, init) => {
    calls.push({url, init});
    // `resolve(body, ok, status)` answers a request; `fail(error)` models a
    // transport-level failure (no HTTP status at all), which is exactly the case
    // that must stay UNCERTAIN.
    return new Promise((resolve, reject) => deferred.push({url, reject,
        resolve: (body, ok = true, status = 200) =>
            resolve({ok, status, json: () => Promise.resolve(body)}),
        fail: (error) => reject(error || new Error('network failure'))}));
});
const sandbox = {window: win, document: doc, fetch: win.fetch, Promise, Number, String, Object, Array, Error, console};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, '../dashboard/static/js/shop-publications.js'), 'utf8'), sandbox);
function tick() { return new Promise(resolve => setTimeout(resolve, 0)); }
function assert(ok, label) { if (!ok) throw new Error('FAIL: ' + label); console.log('PASS', label); }
(async function () {
    // Initial selected Design starts with a pending list request and locked Publish.
    const reqA = deferred.shift();
    assert(ids['sd-publication-publish'].disabled, 'Publish disabled while initial Publication list loads');
    ids['sd-design-select'].value = 'B';
    ids['sd-design-select'].dispatch('change');
    const reqB = deferred.shift();
    assert(ids['sd-publication-publish'].disabled, 'Publish remains disabled while newly selected Design loads');
    reqB.resolve({success: true, publications: [{id: 22, channel_id: 222, status: 'published', message_id: 333}]});
    await tick();
    assert(!ids['sd-publication-publish'].disabled, 'Publish becomes available after successful list load');
    reqA.resolve({success: true, publications: [{id: 11, channel_id: 111, status: 'published', message_id: 222}]});
    await tick();
    const renderedRow = ids['sd-publication-list'].children[0];
    assert(renderedRow && renderedRow._text.indexOf('222') >= 0 && renderedRow._text.indexOf('111') < 0,
        'stale Design A response ignored after switching to B');

    ids['sd-design-select'].value = 'C';
    ids['sd-design-select'].dispatch('change');
    const reqC = deferred.shift();
    assert(ids['sd-publication-publish'].disabled, 'Publish disabled during subsequent Design list load');
    reqC.resolve({success: false, error: 'list unavailable'});
    await tick();
    assert(ids['sd-publication-publish'].disabled, 'Publish remains disabled after Publication-list failure');

    ids['sd-design-select'].value = 'D';
    ids['sd-design-select'].dispatch('change');
    const reqD = deferred.shift();
    reqD.resolve({success: true, publications: []});
    await tick();
    assert(!ids['sd-publication-publish'].disabled, 'successful list load restores Publish');

    // Only confirmed, lifecycle-actionable states receive Update/Unpublish.
    ids['sd-design-select'].value = 'E';
    ids['sd-design-select'].dispatch('change');
    const reqE = deferred.shift();
    reqE.resolve({success: true, publications: [
        {id: 31, channel_id: 501, status: 'pending', message_id: null},
        {id: 32, channel_id: 502, status: 'failed', message_id: null},
        {id: 33, channel_id: 503, status: 'updating', message_id: 603},
        {id: 34, channel_id: 504, status: 'replacement_sending', message_id: 604},
        {id: 35, channel_id: 505, status: 'unpublishing', message_id: 605},
        {id: 36, channel_id: 506, status: 'attention', message_id: null},
        {id: 37, channel_id: 507, status: 'published', message_id: 607},
        {id: 38, channel_id: 508, status: 'attention', message_id: 608},
        {id: 39, channel_id: 509, status: 'replacement_retry_authorized', message_id: 609},
        {id: 40, channel_id: 510, status: 'replacement_send_uncertain', message_id: 610},
    ]});
    await tick();
    const stateRows = ids['sd-publication-list'].children;
    assert(stateRows.length === 10, 'Publication statuses are rendered as separate rows');
    // Row 1 (failed, no message ID) is intentionally actionable now: it offers
    // only Unpublish, covered in test_shop_failed_publication_ui.js.
    [2, 3, 4].forEach(index => {
        assert(stateRows[index].querySelectorAll('button').length === 0 &&
            stateRows[index].textContent.indexOf('Not actionable:') !== -1,
            'in-flight state ' + index + ' has a clear non-actionable explanation and no actions');
    });
    // pending / message-less attention are not actionable for Update or Unpublish, but may be
    // resolved by the explicit, confirmed record-only removal (covered in the recovery UI test).
    [0, 5].forEach(index => {
        const labels = stateRows[index].querySelectorAll('button').map(b => b.textContent);
        assert(labels.join() === 'Remove record only' &&
            stateRows[index].textContent.indexOf('Not actionable:') !== -1,
            'message-less state ' + index + ' keeps its explanation and offers only Remove record only');
    });
    assert(stateRows[1].querySelectorAll('button').length === 1 &&
        stateRows[1].querySelectorAll('button')[0].textContent === 'Unpublish',
        'a failed, message-less row offers only Unpublish (no Update)');
    assert(stateRows[6].querySelectorAll('button').length === 2 &&
        stateRows[7].querySelectorAll('button').map(b => b.textContent).join() === 'Update,Unpublish,Remove record only',
        'published offers Update and Unpublish; attention adds the explicit record-only removal');
    assert(stateRows[8].querySelectorAll('button').length === 1 &&
        stateRows[8].querySelectorAll('button')[0].textContent === 'Update',
        'replacement retry authorization permits only its deliberate Update');
    assert(stateRows[9].querySelectorAll('button').map(b => b.textContent).join() ===
        'Authorize replacement retry,Remove record only',
        'uncertain replacement keeps explicit authorization and adds the record-only removal');

    // One row operation disables its sibling, and a response for a previous
    // Design cannot overwrite the newly selected Design's status/list.
    const rowActions = stateRows[6].querySelectorAll('button');
    rowActions[0].click();
    const updateRequest = deferred.shift();
    assert(rowActions[0].disabled && rowActions[1].disabled,
        'starting Update disables both Update and Unpublish for that Publication');
    rowActions[1].click();
    assert(calls.filter(c => c.url.endsWith('/update') || c.url.endsWith('/publications/37')).length === 1,
        'the disabled sibling cannot send a conflicting Unpublish request');
    ids['sd-design-select'].value = 'F';
    ids['sd-design-select'].dispatch('change');
    const reqF = deferred.shift();
    reqF.resolve({success: true, publications: [{id: 51, channel_id: 511, status: 'published', message_id: 611}]});
    await tick();
    ids['sd-publication-status'].textContent = 'Current Design F status';
    updateRequest.resolve({success: true, publication: {id: 37, channel_id: 507, status: 'published', message_id: 607}});
    await tick();
    assert(ids['sd-publication-status'].textContent === 'Current Design F status',
        'a stale Update completion cannot overwrite the newly selected Design status');
    assert(ids['sd-publication-list'].children[0]._text.indexOf('511') !== -1,
        'a stale Update completion cannot replace the newly selected Design list');

    // Unpublish completions use the same Design/list-generation guard.
    const unpublishRowActions = ids['sd-publication-list'].children[0].querySelectorAll('button');
    const requestsBeforeUnpublish = calls.length;
    unpublishRowActions[1].click();
    const unpublishRequest = deferred.shift();
    assert(unpublishRowActions[0].disabled && unpublishRowActions[1].disabled,
        'starting Unpublish disables both Unpublish and Update for that Publication');
    unpublishRowActions[0].click();
    assert(calls.length === requestsBeforeUnpublish + 1,
        'the disabled sibling cannot send a conflicting Update request');
    ids['sd-design-select'].value = 'G';
    ids['sd-design-select'].dispatch('change');
    const reqG = deferred.shift();
    reqG.resolve({success: true, publications: [{id: 52, channel_id: 512, status: 'published', message_id: 612}]});
    await tick();
    ids['sd-publication-status'].textContent = 'Current Design G status';
    unpublishRequest.resolve({success: true, removed: true});
    await tick();
    assert(ids['sd-publication-status'].textContent === 'Current Design G status',
        'a stale Unpublish completion cannot overwrite the newly selected Design status');
    assert(ids['sd-publication-list'].children[0]._text.indexOf('512') !== -1,
        'a stale Unpublish completion cannot replace the newly selected Design list');

    // Return to a clean list before exercising Publish's in-flight lock.
    ids['sd-design-select'].value = 'D';
    ids['sd-design-select'].dispatch('change');
    const reqD2 = deferred.shift();
    reqD2.resolve({success: true, publications: []});
    await tick();

    // Keep the POST unresolved while a second click is attempted.
    ids['sd-publication-publish'].click();
    ids['sd-publication-publish'].click();
    const posts = calls.filter(c => c.url === '/api/shop-publisher/publications/publish');
    assert(posts.length === 1 && ids['sd-publication-publish'].disabled,
        'concurrent Publish click is locked while request is in flight');
    const post = deferred.shift();
    post.resolve({success: true, publication: {id: 23, status: 'published', message_id: 444}});
    await tick();
    const refreshedList = deferred.shift();
    refreshedList.resolve({success: true, publications: [{id: 23, channel_id: 500, status: 'published', message_id: 444}]});
    await tick(); await tick();
    assert(!ids['sd-publication-publish'].disabled,
        'Publish is restored after confirmed response and successful list refresh');

    // An uncertain result stays attached to its initiating Design/channel; it
    // must not annotate or prompt for a different selected Design.
    ids['sd-design-select'].value = 'U';
    ids['sd-design-select'].dispatch('change');
    const reqU = deferred.shift();
    reqU.resolve({success: true, publications: []});
    await tick();
    ids['sd-publication-publish'].click();
    const uncertainPost = deferred.shift();
    ids['sd-design-select'].value = 'V';
    ids['sd-design-select'].dispatch('change');
    const reqV = deferred.shift();
    reqV.resolve({success: true, publications: []});
    await tick();
    uncertainPost.resolve({success: false, uncertain: true,
        publication: {id: 60, channel_id: 500, status: 'pending'}}, true, 202);
    await tick(); await tick();
    assert(ids['sd-publication-status'].textContent === '',
        'uncertain Publish completion for U does not write status into selected Design V');
    const confirmCountBeforeV = confirmations.length;
    ids['sd-publication-publish'].click();
    assert(confirmations.length === confirmCountBeforeV,
        'U uncertainty does not trigger a duplicate warning for Design V');
    const postV = deferred.shift();
    postV.resolve({success: true, publication: {id: 61, channel_id: 500,
        status: 'published', message_id: 661}});
    await tick();
    const listV = deferred.shift();
    listV.resolve({success: true, publications: [{id: 61, channel_id: 500,
        status: 'published', message_id: 661}]});
    await tick(); await tick();

    // Returning to U keeps its warning scoped to the same channel only.
    ids['sd-design-select'].value = 'U';
    ids['sd-design-select'].dispatch('change');
    const reqU2 = deferred.shift();
    reqU2.resolve({success: true, publications: []});
    await tick();
    confirmAccept = false;
    const confirmCountBeforeU = confirmations.length;
    const publishCountBeforeU = calls.filter(c => c.url === '/api/shop-publisher/publications/publish').length;
    ids['sd-publication-publish'].click();
    assert(confirmations.length === confirmCountBeforeU + 1 &&
        calls.filter(c => c.url === '/api/shop-publisher/publications/publish').length === publishCountBeforeU,
        'the uncertain Publish warning remains scoped to Design U and its channel');

    // Snowflake safety: a real Discord channel ID must reach the publish POST
    // as the exact digit string. This is the regression for the guard that
    // coerced the input with Number() and rejected every real snowflake.
    confirmAccept = true;
    ids['sd-design-select'].value = 'S';
    ids['sd-design-select'].dispatch('change');
    const reqS = deferred.shift();
    reqS.resolve({success: true, publications: []});
    await tick();
    assert(String(Number(SNOWFLAKE)) !== SNOWFLAKE,
        'fixture is a realistic snowflake beyond JS Number precision');
    ids['sd-publication-channel'].value = '  ' + SNOWFLAKE + ' '; // trim() case
    const publishCallsBeforeSnowflake = calls.filter(c => c.url === '/api/shop-publisher/publications/publish').length;
    ids['sd-publication-publish'].click();
    const publishCallsAfterSnowflake = calls.filter(c => c.url === '/api/shop-publisher/publications/publish');
    assert(publishCallsAfterSnowflake.length === publishCallsBeforeSnowflake + 1,
        'a 19-digit snowflake channel ID reaches the publish request');
    const snowflakeCall = publishCallsAfterSnowflake[publishCallsAfterSnowflake.length - 1];
    const snowflakePost = deferred.shift();
    assert(snowflakePost && snowflakePost.url === '/api/shop-publisher/publications/publish',
        'the snowflake publish request is the one now in flight');
    const snowflakeBody = JSON.parse(snowflakeCall.init.body);
    assert(snowflakeBody.channel_id === SNOWFLAKE,
        'the exact snowflake string is sent as channel_id, unchanged');
    assert(typeof snowflakeBody.channel_id === 'string' && /^\d{17,20}$/.test(snowflakeBody.channel_id),
        'channel_id travels as a digit string, never a Number/BigInt coercion');
    assert(snowflakeCall.init.body.indexOf(SNOWFLAKE) !== -1,
        'the literal snowflake digits appear in the raw request body');
    // The API echoes channel_id as a JSON number, so the client-side value is
    // this same already-rounded form — the one the exact-string flow must
    // still recognize (see the pending-duplication guard below).
    snowflakePost.resolve({success: true, publication: {id: 70, channel_id: Number(SNOWFLAKE),
        status: 'published', message_id: 770}});
    await tick();
    const snowflakeList = deferred.shift();
    snowflakeList.resolve({success: true, publications: [{id: 70, channel_id: Number(SNOWFLAKE),
        status: 'published', message_id: 770}]});
    await tick(); await tick();

    // Invalid input protection is unchanged: empty, short, mention-wrapped,
    // suffixed and over-long values must never reach the publish request.
    ['', '500', '<#' + SNOWFLAKE + '>', SNOWFLAKE + 'x', '108824831998200632201'].forEach(value => {
        const publishCallsBeforeInvalid = calls.filter(c => c.url === '/api/shop-publisher/publications/publish').length;
        ids['sd-publication-channel'].value = value;
        ids['sd-publication-status'].textContent = '';
        ids['sd-publication-publish'].click();
        assert(calls.filter(c => c.url === '/api/shop-publisher/publications/publish').length === publishCallsBeforeInvalid,
            'invalid channel input ' + JSON.stringify(value) + ' never reaches the publish request');
        assert(ids['sd-publication-status'].textContent === 'Select a saved Design and enter a valid channel ID.',
            'invalid channel input ' + JSON.stringify(value) + ' keeps the existing validation message');
    });
    // The pending-duplication guard must survive the exact-string change: the
    // list API serializes channel_id as a JSON number, so the client sees it
    // already rounded past 2^53 (Number(SNOWFLAKE) here is that same value).
    ids['sd-design-select'].value = 'P';
    ids['sd-design-select'].dispatch('change');
    const reqP = deferred.shift();
    reqP.resolve({success: true, publications: [{id: 80, channel_id: Number(SNOWFLAKE),
        status: 'pending', message_id: null}]});
    await tick();
    ids['sd-publication-channel'].value = SNOWFLAKE;
    confirmAccept = false;
    const confirmCountBeforePending = confirmations.length;
    const publishCountBeforePending = calls.filter(c => c.url === '/api/shop-publisher/publications/publish').length;
    ids['sd-publication-publish'].click();
    assert(confirmations.length === confirmCountBeforePending + 1 &&
        calls.filter(c => c.url === '/api/shop-publisher/publications/publish').length === publishCountBeforePending,
        'the pending-duplication warning still fires for a snowflake channel');
    confirmAccept = true;

    // ── Warning acknowledgement (M-4) ──────────────────────────────────
    // The server answers warnings with HTTP 200 + requires_warning_ack, which
    // this UI used to treat as success and silently drop. It must now be an
    // explicit confirmation, and declining must send nothing at all.
    ids['sd-design-select'].value = 'W';
    ids['sd-design-select'].dispatch('change');
    const reqW = deferred.shift();
    reqW.resolve({success: true, publications: []});
    await tick();
    ids['sd-publication-channel'].value = SNOWFLAKE;
    const publishUrl = '/api/shop-publisher/publications/publish';
    const publishesBefore = calls.filter(c => c.url === publishUrl).length;
    confirmAccept = false;
    ids['sd-publication-publish'].click();
    const ackReq = deferred.filter(d => d.url === publishUrl).slice(-1)[0];
    ackReq.resolve({success: false, requires_warning_ack: true, code: 'publication_warnings',
        warning_token: 'token-1',
        warnings: [{code: 'product_disabled', message: 'Product VIP is disabled.'}]});
    await tick();
    const confirmMessages = confirmations.slice(-1);
    assert(confirmMessages.length === 1 && confirmMessages[0].indexOf('Product VIP is disabled.') !== -1,
        'warnings are shown to the user verbatim before anything is sent');
    assert(calls.filter(c => c.url === publishUrl).length === publishesBefore + 1,
        'declining the acknowledgement sends no second request');
    assert(ids['sd-publication-status'].textContent.indexOf('cancelled') >= 0,
        'declining reports that nothing was sent (got: ' + ids['sd-publication-status'].textContent + ')');

    confirmAccept = true;
    const publishesBeforeAck = calls.filter(c => c.url === publishUrl).length;
    ids['sd-publication-publish'].click();
    const ackReq2 = deferred.filter(d => d.url === publishUrl).slice(-1)[0];
    ackReq2.resolve({success: false, requires_warning_ack: true, code: 'publication_warnings',
        warning_token: 'token-2',
        warnings: [{code: 'product_disabled', message: 'Product VIP is disabled.'}]});
    await tick();
    const retried = calls.filter(c => c.url === publishUrl).slice(-1)[0];
    const retriedBody = retried && retried.init && JSON.parse(retried.init.body || '{}');
    assert(retriedBody && retriedBody.warning_token === 'token-2',
        'accepting resubmits with the exact token the server issued');
    assert(calls.filter(c => c.url === publishUrl).length === publishesBeforeAck + 2,
        'exactly one resubmission follows an accepted acknowledgement');
    const finalReq = deferred.filter(d => d.url === publishUrl).slice(-1)[0];
    finalReq.resolve({success: true, publication: {id: 90, channel_id: Number(SNOWFLAKE),
        status: 'published', message_id: 900}}, true, 201);
    await tick();
    assert(ids['sd-publication-status'].textContent === 'Publication confirmed.',
        'a confirmed publish still reports success');

    // ── Acknowledged-retry lifecycle ───────────────────────────────────
    // The retry used to run OUTSIDE the promise chain that releases
    // publishInFlight, so a failed retry left the Publish button disabled for
    // the rest of the page's life. Each case below drives the retry to a
    // different ending and asserts the button is usable again afterwards.
    const publishCount = () => calls.filter(c => c.url === publishUrl).length;
    const lastPublishCall = () => calls.filter(c => c.url === publishUrl).slice(-1)[0];
    const lastPublishBody = () => {
        const call = lastPublishCall();
        return call && call.init && JSON.parse(call.init.body || '{}');
    };
    // A fresh design + a channel with no duplicate/pending warnings, so the
    // only confirmation in play is the warning acknowledgement.
    async function armDesign(designId, channel) {
        ids['sd-design-select'].value = designId;
        ids['sd-design-select'].dispatch('change');
        await tick();
        // The list read is the request that releases Publish. Anything else
        // still queued belongs to an earlier case, so it is dropped rather
        // than answered out of order.
        const wanted = '/designs/' + designId + '/publications';
        const index = deferred.findIndex(d => String(d.url).indexOf(wanted) >= 0);
        const listReq = index < 0 ? deferred.shift() : deferred.splice(index, 1)[0];
        listReq.resolve({success: true, publications: []});
        await tick(); await tick();
        // Publish must be enabled before these cases mean anything.
        if (ids['sd-publication-publish'].disabled) {
            throw new Error('Publish did not unlock for ' + designId +
                ' (status: ' + ids['sd-publication-status'].textContent + ')');
        }
        return {before: publishCount()};
    }
    // render() re-reads the list after every outcome, and Publish is (correctly)
    // disabled while that refresh is in flight. Answering it isolates the thing
    // under test: publishInFlight must have been released.
    async function settleList(designId) {
        for (let attempt = 0; attempt < 4; attempt += 1) {
            await tick();
            const index = deferred.findIndex(d =>
                String(d.url).indexOf('/designs/' + designId + '/publications') >= 0);
            if (index < 0) return;
            deferred.splice(index, 1)[0].resolve({success: true, publications: []});
        }
    }
    function warnAck(token) {
        return {success: false, requires_warning_ack: true, code: 'publication_warnings',
            warning_token: token,
            warnings: [{code: 'product_disabled', message: 'Product VIP is disabled.'}]};
    }

    // (a) Warning accepted, retry SUCCEEDS -> confirmed + button released.
    const a = await armDesign('R1', '200000000000000001');
    confirmAccept = true;
    ids['sd-publication-publish'].click();
    deferred.filter(d => d.url === publishUrl).slice(-1)[0].resolve(warnAck('tok-a'));
    await tick();
    assert(lastPublishBody().warning_token === 'tok-a', 'a) retry carries the acknowledged token');
    deferred.filter(d => d.url === publishUrl).slice(-1)[0].resolve(
        {success: true, publication: {id: 101, channel_id: 200000000000000001,
            status: 'published', message_id: 111}}, true, 201);
    await settleList('R1');
    assert(ids['sd-publication-status'].textContent === 'Publication confirmed.',
        'a) a successful retry still reports the confirmed publication');
    assert(ids['sd-publication-publish'].disabled === false,
        'a) Publish is released after a successful retry');
    assert(publishCount() === a.before + 2, 'a) exactly two publish requests were sent');

    // (b) Warning accepted, retry returns an HTTP error -> message + released.
    const b = await armDesign('R2', '200000000000000002');
    confirmAccept = true;
    ids['sd-publication-publish'].click();
    deferred.filter(d => d.url === publishUrl).slice(-1)[0].resolve(warnAck('tok-b'));
    await tick();
    deferred.filter(d => d.url === publishUrl).slice(-1)[0].resolve(
        {success: false, error: 'Discord rejected the message payload.'}, false, 400);
    await settleList('R2');
    assert(ids['sd-publication-status'].textContent.indexOf('Discord rejected') >= 0,
        'b) an HTTP failure on the retry shows the server message (got: ' +
        ids['sd-publication-status'].textContent + ')');
    assert(ids['sd-publication-publish'].disabled === false,
        'b) Publish is released after a failed retry');

    // (c) Warning accepted, retry hits a NETWORK failure -> uncertain + released.
    const c = await armDesign('R3', '200000000000000003');
    confirmAccept = true;
    ids['sd-publication-publish'].click();
    deferred.filter(d => d.url === publishUrl).slice(-1)[0].resolve(warnAck('tok-c'));
    await tick();
    // A rejected fetch with no HTTP status = the request may have reached the
    // server. This must stay protected as UNCERTAIN, never silently retried.
    deferred.filter(d => d.url === publishUrl).slice(-1)[0].fail(new Error('socket hang up'));
    await settleList('R3');
    assert(ids['sd-publication-status'].textContent.indexOf('UNCERTAIN') === 0,
        'c) a network failure on the retry stays UNCERTAIN (got: ' +
        ids['sd-publication-status'].textContent + ')');
    assert(ids['sd-publication-publish'].disabled === false,
        'c) Publish is released after a network failure');
    const beforeUncertainRetry = publishCount();
    confirmAccept = false;
    ids['sd-publication-publish'].click();
    assert(publishCount() === beforeUncertainRetry,
        'c) the uncertain outcome still guards the next attempt behind its confirmation');

    // (d) Warning DECLINED -> nothing sent, released.
    const d = await armDesign('R4', '200000000000000004');
    confirmAccept = false;
    ids['sd-publication-publish'].click();
    deferred.filter(x => x.url === publishUrl).slice(-1)[0].resolve(warnAck('tok-d'));
    await settleList('R4');
    assert(ids['sd-publication-status'].textContent.indexOf('cancelled') >= 0,
        'd) declining reports that nothing was sent');
    assert(publishCount() === d.before + 1,
        'd) declining sends no retry at all');
    assert(ids['sd-publication-publish'].disabled === false,
        'd) Publish is released after declining');

    // (e) Design switched while the retry is pending -> the stale response
    // must not touch the newly selected design's status, and Publish must
    // still be usable for the new context.
    const e = await armDesign('R5', '200000000000000005');
    confirmAccept = true;
    ids['sd-publication-publish'].click();
    deferred.filter(x => x.url === publishUrl).slice(-1)[0].resolve(warnAck('tok-e'));
    await tick();
    const retryReq = deferred.filter(x => x.url === publishUrl).slice(-1)[0];
    ids['sd-design-select'].value = 'R6';
    ids['sd-design-select'].dispatch('change');
    deferred.shift().resolve({success: true, publications: []});
    await tick();
    ids['sd-publication-status'].textContent = 'Current Design R6 status';
    retryReq.resolve({success: true, publication: {id: 106,
        channel_id: 200000000000000005, status: 'published', message_id: 116}}, true, 201);
    await settleList('R6');
    assert(ids['sd-publication-status'].textContent === 'Current Design R6 status',
        'e) a retry completing after a design switch cannot overwrite the new status');
    assert(ids['sd-publication-publish'].disabled === false,
        'e) Publish is released after a design switch during the retry');

    console.log('All Publication UI regression checks passed.');
}()).catch(error => { console.error(error); process.exitCode = 1; });
