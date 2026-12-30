"""Exercise the actual inline dialog with a local DOM/API double, without DAV."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which('node'), 'UI tests require Node.js')
class FixUiTest(unittest.TestCase):
    def run_dialog(self, scenario):
        template = Path(__file__).resolve().parents[1] / 'app/templates/config.html'
        text = template.read_text()
        dialog = text[text.index('function fixDialog('):text.index('async function delPair(')]
        script = r"""
const assert = require('node:assert/strict');
const CFG={pairs:{'a/b':{service:'calendar',a:'src',b:'dst'}}};
const esc=String, accName=String, confirm=()=>true;
const fields={}, posts=[], gets=[], results=[], history=[];
const dlg={set innerHTML(html){
  for(const [,id] of html.matchAll(/id="(fix-[^"]+)"/g)) fields['#'+id]={};
  fields['#fix-side'].value='b'; fields['#fix-coll'].value='work'; fields['#fix-th'].value='60';
  fields['#fix-confirm'].disabled=true;
}, querySelector:id=>fields[id], addEventListener(){}, remove(){this.removed=true;}};
const document={createElement:()=>dlg,body:{appendChild(){}}};
async function api(url, opts){
  if(!opts){gets.push(url);return history;}
  posts.push([url,JSON.parse(opts.body)]);
  const result=results.shift(); if(result instanceof Error) throw result;
  return {processed:15,count:1,fixed:0,pending:0,conflicts:0,complete:true,
          errors:[],continuation:null,...result};
}
const params={pair:'a/b',side:'b',collection:'work',threshold:60};
""" + dialog + "\n(async()=>{\n" + scenario + "\n})().catch(e=>{console.error(e);process.exitCode=1;});"
        result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_history_and_restart(self):
        self.run_dialog("""
history.push({collection:'<work>',status:'pending',updated_at:'2026-12-28'});
fixDialog('a/b'); await Promise.resolve();
assert.deepEqual(gets,['/api/repair-history/a%2Fb']); assert.equal(posts.length,0);
assert.match(fields['#fix-history'].textContent,/<work>.*pending.*2026-12-28/);
results.push({count:0,pending:1}, {complete:false,conflicts:1,errors:['failed'],notes:['check copy']});
await fields['#fix-preview'].onclick(); assert.equal(fields['#fix-confirm'].disabled,false);
await fields['#fix-confirm'].onclick();
assert.deepEqual(posts[1],['/api/repair',params]); assert.equal(gets.length,2);
assert.match(fields['#fix-msg'].textContent,/Checked: 15.*Long UIDs: 1.*Repaired: 0.*Pending: 0.*Conflicts: 1.*Errors: 1.*failed.*check copy/);
""")

    def test_fresh_preview_discards_old_matches(self):
        self.run_dialog("""
fixDialog('a/b');
results.push({},{fixed:1},{count:0},{complete:false,continuation:'old'},{count:0});
const preview=fields['#fix-preview'], write=fields['#fix-confirm'];
await preview.onclick(); await write.onclick(); await preview.onclick();
assert.equal(write.disabled,true);
await preview.onclick(); fields['#fix-th'].value='70'; fields['#fix-th'].oninput();
await preview.onclick(); assert.equal(write.disabled,true);
assert.deepEqual(posts[4][1],{...params,threshold:70});
""")

    def test_manual_blocks(self):
        self.run_dialog("""
fixDialog('a/b');
const preview=fields['#fix-preview'], write=fields['#fix-confirm'], msg=fields['#fix-msg'];
results.push({complete:false,continuation:'p'}, {count:0},
             {complete:false,continuation:'w',pending:1}, {fixed:1});
await preview.onclick();
assert.match(msg.textContent,/Preview incomplete/);
assert.equal(write.disabled,true); assert.equal(posts.length,1);
await preview.onclick();
assert.deepEqual(posts[1],['/api/repair/preview',{...params,continuation:'p'}]);
assert.equal(write.disabled,false);
const running=write.onclick(); assert.equal(write.disabled,true); await running;
assert.equal(posts.length,3); assert.deepEqual(posts[2],['/api/repair',params]);
assert.match(msg.textContent,/Repair incomplete/); assert.match(write.textContent,/Continue/);
await write.onclick();
assert.deepEqual(posts[3],['/api/repair',{...params,continuation:'w'}]);
assert.match(msg.textContent,/Repair complete/); assert.equal(write.disabled,true);
assert.ok(!dlg.removed);
""")
