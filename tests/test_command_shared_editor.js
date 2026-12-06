/* Input: JSON {html,payload}; real rendered page + runtime scripts, no network. */
const fs=require('node:fs'), assert=require('node:assert/strict'), {JSDOM}=require('jsdom');
const fixture=JSON.parse(fs.readFileSync(0,'utf8'));
const dom=new JSDOM(fixture.html,{url:'https://dashboard.example/commands',runScripts:'outside-only',pretendToBeVisual:true});
const w=dom.window, calls={};
w.__GUILD_ID__=fixture.payload.guild_id;
w.fetch=async (url,init) => {
    calls[url]=(calls[url]||0)+1;
    let data;
    if (url.startsWith('/api/commands/groups')) data=fixture.payload;
    else if (url==='/api/guild/roles') data={results:[{id:'200',text:'Moderator'}],bot_status:'present'};
    else if (url==='/api/guild/channels') data={results:[]};
    else if (url.startsWith('/api/commands/settings/')) data={aliases:[url.endsWith('kick')?'boot':'gift'],cooldown:7};
    else if (url==='/api/commands/alias-registry') data={aliases:{},last_sync:{}};
    else throw Error('Unexpected request '+url);
    return {ok:true,status:200,json:async()=>data};
};
w.ajaxSave=async()=>({success:true}); w.showToast=()=>{};
for (const script of w.document.querySelectorAll('script:not([src])')) {
    if (script.textContent.includes('window.__ACCESS_ERROR_MESSAGES__') && !script.textContent.includes('const CATEGORY_COMMANDS')) w.eval(script.textContent);
}
for (const path of ['nero-alias-input.js','nero-select.js','command-groups.js']) w.eval(fs.readFileSync('dashboard/static/js/'+path,'utf8'));
const page=[...w.document.querySelectorAll('script:not([src])')].find(s=>s.textContent.includes('const CATEGORY_COMMANDS'));
w.eval(page.textContent);
const tick=()=>new Promise(r=>setTimeout(r,30));
(async()=>{
    await tick();
    assert.equal(w.document.querySelectorAll('.cmd-edit-panel').length,0);
    w.toggleEditPanel('kick'); await tick();
    assert.equal(w.document.querySelectorAll('.cmd-edit-panel').length,1);
    assert(w.document.querySelector('#edit-aliases-host-kick').dataset.naInit,'lazy alias input initialized');
    assert.equal(w.document.querySelector('#edit-aliases-kick').value,'boot');
    w.toggleEditPanel('give'); await tick();
    assert.equal(w.document.querySelectorAll('.cmd-edit-panel').length,1);
    assert.equal(w.document.querySelector('#edit-aliases-kick'),null);
    w.toggleEditPanel('kick'); await tick();
    assert.equal(w.document.querySelector('#edit-aliases-kick').value,'boot');
    assert.equal(calls['/api/commands/settings/kick'],1,'reopening reuses fresh guild-scoped settings');
    assert.equal(calls['/api/guild/roles'],1,'visibility and shared pickers reuse roles');
    assert.equal(calls['/api/commands/groups'],1,'opening multiple editors does not reload all policies');
    const previous=w.document.getElementById('command-manager-page');
    const parsed=new w.DOMParser().parseFromString(fixture.html,'text/html');
    previous.replaceWith(w.document.importNode(parsed.getElementById('command-manager-page'),true));
    w.eval(page.textContent); // HTMX evaluates the fragment after DOMContentLoaded.
    await tick();
    assert(w.NeroCommandGroups.isActive(),'group controller remounted after HTMX navigation');
    assert.equal(calls['/api/commands/groups'],2,'one policy load per mounted fragment, including HTMX');
    assert(w.document.querySelectorAll('[data-group-command]').length>0,'HTMX groups loaded without waiting for a second DOMContentLoaded');
    w.toggleEditPanel('kick'); await tick();
    assert.equal(w.document.querySelectorAll('.cmd-edit-panel').length,1);
    assert.equal(w.document.querySelector('#edit-aliases-kick').value,'boot');
    dom.window.close();
    console.log('PASS: real rendered shared editor, aliases, request reuse and HTMX remount');
})().catch(e=>{console.error(e);dom.window.close();process.exit(1);});
