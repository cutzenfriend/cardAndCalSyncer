"""Run the configuration page scripts locally with Node and no network."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which('node'), 'UI tests require Node.js')
class ClearUiTest(unittest.TestCase):
    template = (Path(__file__).resolve().parents[1] / 'app/templates/config.html').read_text()

    def run_js(self, scenario):
        script = "const assert = require('node:assert/strict');\n(async()=>{\n"
        script += self.template[self.template.index('function esc('):self.template.index('function hkSize(')]
        script += self.template[self.template.index('function clearDialog('):self.template.index('function fixDialog(')]
        script += scenario + "\n})().catch(e=>{console.error(e);process.exitCode=1;});"
        result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_timezone(self):
        self.assertIn('id="display_timezone"', self.template)
        self.run_js(r"""
const CFG={alerts:{}}, fields={}, showUsage=()=>{};
const $=id=>fields[id]??={addEventListener(ev,fn){this[ev]=fn},reportValidity:()=>true,
                            classList:{add(){},remove(){}}};
let saved;
async function api(url, opts){
  if(opts){assert.equal(url,'/api/config'); saved=JSON.parse(opts.body); return;}
  assert.equal(url,'/api/timezones'); return ['Asia/Tokyo','Europe/Berlin'];
}
fillGeneral(); await Promise.resolve();
const zone=$('display_timezone');
assert.equal(zone.value,'Europe/Berlin'); assert.match($('timezones').innerHTML,/Asia\/Tokyo/);
zone.value='Asia/Tokyo'; zone.input(); assert.match($('genmsg').textContent,/Unsaved/);
await saveGeneral(); assert.equal(saved.display_timezone,'Asia/Tokyo');
fillGeneral(); assert.equal(zone.value,'Asia/Tokyo');
""")

    def dialog(self, scenario):
        self.run_js(r"""
const pair={service:'calendar',a:'src',b:'dst',collections:[['work'],['home']]};
const CFG={pairs:{'a/b':pair},accounts:{dst:{name:'Target'}}};
const fields={}, posts=[], gets=[], results=[], active=[], prompts=[];
let accept=true;
const confirm=text=>{prompts.push(text); return accept;};
const field=id=>fields['clr-'+id];
function parse(html){
  for(const [,id] of html.matchAll(/id="(clr-[^"]+)"/g)) fields[id]={value:'',reportValidity:()=>true,set innerHTML(v){parse(v);}};
}
const dlg={set innerHTML(html){parse(html);field('coll').value='work';if(field('months')) field('months').value='2';},
           querySelector:id=>fields[id.slice(1)], addEventListener(){},remove(){this.removed=true;}};
const document={createElement:()=>dlg,body:{appendChild(){}}};
const params={pair:'a/b',side:'b',collection:'work',months:2};
const row={collection:'work',label:'Work',selected:2,deleted:0,outside:2,protected:1,invalid:0,
           unreadable:1,changed:0,failed:0,pending:2,blocked:false,reset:false};
const job={...params,account:'Target',timezone:'Europe/Berlin',cutoff:'2026-10-29',token:'abc',
           stage:'ready',count:2,deleted:0,deleted_now:0,processed:6,total:6,rows:[row],errors:[]};
async function api(url, opts){
  if(!opts){gets.push(url);return active;}
  posts.push([url,JSON.parse(opts.body)]);
  const result=results.shift(); if(result instanceof Error) throw result; return {...job,...result};
}
async function open(){ clearDialog('a/b','b'); await Promise.resolve(); }
const preview=()=>field('preview').onclick(), write=()=>field('confirm').onclick();
""" + scenario)

    def test_manual_blocks_and_confirmation(self):
        self.dialog(r"""
await open(); assert.equal(posts.length,0);
results.push({stage:'preview',processed:3}, {},
             {stage:'deleting',deleted:1,deleted_now:1,errors:['reset failed'],rows:[{...row,blocked:true}]},
             {stage:'done',deleted:2,rows:[{...row,reset:true}]});
await preview(); assert.equal(field('confirm').disabled,true);
assert.match(field('msg').textContent,/3\/6/); assert.equal(posts.length,1);
await preview(); assert.deepEqual(posts[1],['/api/clear/preview',{...params,token:'abc'}]);
assert.match(field('msg').textContent,/2026-10-29.*inclusive.*Europe\/Berlin/);
accept=false; await write(); assert.equal(posts.length,2);
accept=true; const running=write();
for(const key of ['months','coll','confirm','preview','cancel']) assert.equal(field(key).disabled,true);
await running; assert.equal(posts.length,3);
assert.deepEqual(posts[2],['/api/clear',{...params,token:'abc',confirmed:true,names:{}}]);
assert.match(field('msg').textContent,/Sync blocked/); assert.match(field('msg').textContent,/reset failed/);
await write(); assert.deepEqual(posts[3],posts[2]); assert.equal(prompts.length,3);
assert.match(field('msg').textContent,/Reset: yes/); assert.equal(field('confirm').disabled,true);
assert.ok(!dlg.removed);
""")

    def test_all_contacts_require_each_exact_name(self):
        self.dialog(r"""
pair.service='contacts'; await open(); assert.ok(!field('months'));
field('coll').value=''; field('coll').onchange();
const all={collection:null,months:0,cutoff:null,rows:[row,{...row,collection:'home',label:'<Home>'}]};
results.push(all,{...all,stage:'done'}); await preview();
assert.match(field('msg').textContent,/All contacts/);
assert.doesNotMatch(field('msg').textContent,/month|Outside range|Invalid date/);
const first=field('name-0'), second=field('name-1');
first.value='Work'; first.oninput(); second.value='<Home> '; second.oninput();
await write(); assert.equal(posts.length,1); assert.equal(field('confirm').disabled,true);
second.value='<Home>'; second.oninput(); assert.equal(field('confirm').disabled,false);
const running=write(); assert.equal(first.disabled,true); await running;
assert.deepEqual(posts[1],['/api/clear',{...params,collection:null,months:0,token:'abc',confirmed:true,
                                     names:{work:'Work',home:'<Home>'}}]);
""")

    def test_resume_after_lost_reply_and_reset_failure(self):
        self.dialog(r"""
active.push({...job,side:'a'}, {...job,stage:'deleting',deleted:2,months:0,cutoff:null,
             rows:[{...row,deleted:2,pending:0,blocked:true}],errors:['reset failed']});
await open(); assert.deepEqual(gets,['/api/clear/active/a%2Fb']);
const saved=field('saved'); saved.value='0'; saved.onchange();
assert.equal(posts.length,0); assert.match(field('msg').textContent,/reset failed/);
assert.equal(field('months').value,'0'); assert.equal(field('confirm').disabled,true);
field('name-0').value='Work'; field('name-0').oninput();
results.push(new Error('Lost reply')); await write();
assert.equal(posts.length,1); assert.equal(posts[0][1].token,'abc');
assert.match(field('msg').textContent,/Lost reply/); assert.equal(field('confirm').disabled,true);
await write(); assert.equal(posts.length,1);
""")

    def test_changed_selection_invalidates_saved_preview(self):
        self.dialog(r"""
active.push({...job,stage:'preview'}); await open();
field('saved').value='0'; field('saved').onchange();
await preview(); assert.equal(posts[0][1].token,'abc');
field('months').value='3'; field('months').oninput(); await write();
assert.equal(posts.length,1); assert.equal(field('confirm').disabled,true);
await preview(); assert.deepEqual(posts[1][1],{...params,months:3});
assert.match(field('msg').textContent,/mismatch/); assert.equal(field('confirm').disabled,true);
field('months').value='2'; field('months').oninput(); results.push({count:0});
await preview(); assert.equal(field('confirm').disabled,true);
""")

    def test_collection_change_and_wrong_continuation(self):
        self.dialog(r"""
await open(); await preview(); field('coll').value='home'; field('coll').onchange();
await write(); assert.equal(posts.length,1);
results.push({collection:'home',stage:'preview'}, {collection:'home',token:'unrelated'});
await preview(); await preview();
assert.equal(field('confirm').disabled,true); assert.match(field('msg').textContent,/mismatch/);
""")
