/* Run: NODE_PATH=/tmp/nero-command-js/node_modules node tests/test_command_groups_ui.js */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {JSDOM} = require('jsdom');
const template = fs.readFileSync('dashboard/templates/manage/commands.html', 'utf8');
const fragment = template.slice(template.indexOf('<section class="card" id="command-groups"'), template.indexOf('<!-- Command groups end -->'));
const source = fs.readFileSync('dashboard/static/js/command-groups.js', 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
function setup(fetch) {
    const dom = new JSDOM(fragment, {runScripts:'outside-only', url:'https://dashboard.example/commands'});
    dom.window.__GUILD_ID__ = '100'; dom.window.fetch = fetch;
    dom.window.eval(source);
    return dom;
}
function payload(guild='100', revision=0) {
    return {guild_id:guild, runtime_available:true, group_state:{revision, groups:{}, inherited:{}, operation:null},
        commands:['give','wallet'].map(command_name => ({command_name, group:'Economy', configurable:true,
            runtime_verified:true, source:'default', sync_status:'unconfigured', caveats:[]}))};
}
function click(window, label) {
    const node = [...window.document.querySelectorAll('button')].find(n => n.textContent === label);
    assert(node, 'button exists: '+label); node.click();
}
(async () => {
    let roleCalls=0, previewBody;
    const dom = setup(async (url, init) => {
        if (url === '/api/guild/roles') { roleCalls++; return {ok:true,json:async()=>({results:[{id:'200',text:'Moderator'}]})}; }
        if (url.endsWith('/preview')) {
            previewBody=JSON.parse(init.body);
            assert.equal(init.headers['X-Guild-ID'], '100');
            return {ok:true,json:async()=>({guild_id:'100',revision:1,operation:{id:'op',status:'preview',action:'exception',group:'Economy',counts:{affected:2,matching:0,exceptions:0,locked:0},items:[]}})};
        }
        throw Error('Unexpected fetch '+url);
    });
    const w=dom.window, api=w.NeroCommandGroups;
    api.receive(payload());
    assert.equal(w.document.querySelectorAll('#group-policy-editor').length,1);
    assert.equal(w.document.querySelectorAll('[data-group-command]').length,2);
    assert.equal(w.document.querySelector('#cv-bulk-bar').hidden,true,'bulk bar hidden until something is checked');
    for (const box of w.document.querySelectorAll('input[data-command-select]')) {
        box.checked=true; box.dispatchEvent(new w.Event('change'));
    }
    assert.equal(w.document.querySelector('#cv-bulk-bar').hidden,false,'bulk bar appears once commands are checked');
    click(w,'Set audience for selected…'); await tick();
    w.document.querySelector('#group-roles').options[0].selected=true;
    w.document.querySelector('#group-mode').value='roles';
    click(w,'Preview changes'); await tick();
    assert.deepEqual(previewBody.names,['give','wallet'], 'checking both commands selects both by name');
    await Promise.all([api.roles(),api.roles()]);
    assert.equal(roleCalls,1,'navigation/editor reuse one guild role request');
    api.receive(payload('100',5)); api.receive(payload('100',2));
    assert.equal(api.cached().group_state.revision,5,'older payload cannot replace newer operation state');
    dom.window.close();

    let resolveRoles, calls=0;
    const second=setup(async () => { calls++; return new Promise(resolve => {resolveRoles=resolve;}); });
    const stale=second.window.NeroCommandGroups.roles();
    second.window.__GUILD_ID__='101';
    resolveRoles({ok:true,json:async()=>({results:[{id:'old',text:'Old guild role'}]})});
    await assert.rejects(stale,/Guild context changed/);
    second.window.NeroCommandGroups.receive(payload('101'));
    second.window.NeroCommandGroups.receive(payload('100',99));
    assert.equal(second.window.NeroCommandGroups.cached().guild_id,'101','late previous guild payload rejected');
    second.window.close();

    const third=setup(async (url,init) => {
        assert(url.endsWith('/step'));
        return {ok:true,json:async()=>({guild_id:'100',revision:2,groups:{Economy:{mode:'roles',role_ids:['200']}},success:false,
            operation:{id:'op',action:'group',group:'Economy',policy:{mode:'roles',role_ids:['200']},status:'partial_failure',next_at:0,
                counts:{affected:2,matching:0,exceptions:0,locked:0},items:[{name:'give',status:'synced',target:{mode:'roles',role_ids:['200']}},{name:'wallet',status:'failed',error:'Forbidden'}]}})};
    });
    const p=payload(); p.group_state.operation={id:'op',action:'group',group:'Economy',policy:{mode:'roles',role_ids:['200']},status:'preview',next_at:0,counts:{affected:2,matching:0,exceptions:0,locked:0},items:[{name:'give',status:'pending'},{name:'wallet',status:'pending'}]};
    third.window.NeroCommandGroups.receive(p);
    click(third.window,'Apply / Continue'); await tick();
    const summary=third.window.document.querySelector('#group-operation-summary').textContent;
    assert(summary.includes('Needs attention') && summary.includes('1 of 2'), 'partial result must surface as needing attention, not look finished');
    const walletItem=[...third.window.document.querySelectorAll('#group-operation-items div')].find(n => n.textContent.startsWith('/wallet'));
    assert(walletItem && walletItem.textContent.includes('Save failed'), 'failed item is named plainly in the progress panel');
    assert(third.window.document.querySelector('[data-group-command="wallet"]').textContent.includes('Save failed'), 'the command row itself also reflects the failure, not just the progress panel');
    third.window.close();
    console.log('PASS: multi-selection, shared editor, role request reuse, revision ordering, guild race, partial-failure UI');
})().catch(error => {console.error(error);process.exit(1);});
