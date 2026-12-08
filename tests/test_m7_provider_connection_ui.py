"""Browser provider saves reuse selected private slots without sending saved keys."""
from pathlib import Path
import subprocess
import unittest

class ProviderConnectionUITests(unittest.TestCase):
    def test_blank_imported_key_switch_and_new_key_save_payloads(self):
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const start=src.indexOf('async function saveProvider('),end=src.indexOf('\n',start);
let values={},calls=[],loads=0,settingsLoads=0;
const context={state:{settings:{configuration:null}},FormData:class{get(name){return values[name];}},post:async(path,body)=>{calls.push({path,body});return {value:{reference:'secret:must-not-use-browser-reference'}};},loadSettings:async()=>{settingsLoads++;},load:async()=>{loads++;},toast:message=>assert.match(message,/No request was sent/)};
vm.createContext(context);vm.runInContext(src.slice(start,end),context);
(async()=>{
for(const entry of [{provider:'openai',key:'',saved:null},{provider:'gemini',key:'',saved:{revision:4,payload:{provider:{secret_ref:'secret:old-openai-slot',configuration:{provider:'openai',model:'old-model'}}}}},{provider:'openai',key:'synthetic-new-key',saved:null}]){
  values={provider:entry.provider,provider_key:entry.key,model:'synthetic-selected-model',base_url:entry.provider==='openai'?'https://api.openai.com/v1':'https://generativelanguage.googleapis.com/v1beta',context_window_tokens:'1050000',protocol_version:'',mode:'advanced'};
  context.state.settings.configuration=entry.saved;calls=[];
  const form={elements:{provider_key:{value:entry.key}}};
  await context.saveProvider(form);
  assert.equal(calls.length,entry.key?2:1);
  if(entry.key){assert.equal(calls[0].path,'api/settings/credential');assert.equal(calls[0].body.slot,'provider.'+entry.provider);assert.equal(form.elements.provider_key.value,'');}
  const saved=calls.at(-1);assert.equal(saved.path,'api/provider/connect');
  assert.deepEqual(Object.keys(saved.body).sort(),['configuration','expected_revision','mode']);
  assert.equal(saved.body.configuration.provider,entry.provider);assert.equal(saved.body.configuration.model,'synthetic-selected-model');
  assert.equal(saved.body.configuration.context_window_tokens,1050000);assert.equal(saved.body.expected_revision,entry.saved?.revision||0);
  assert.equal(JSON.stringify(saved.body).includes('secret:'),false);assert.equal(JSON.stringify(saved.body).includes('synthetic-new-key'),false);
}
assert.equal(loads,3);assert.equal(settingsLoads,3);console.log('ok');
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
        self.run_script(script)

    def test_selected_provider_hint_updates_without_key_or_reference_values(self):
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8'),start=src.indexOf('function providerCredentialHint('),end=src.indexOf('\n',start);
let listener;const status={textContent:''};
const context={state:{credentials:{'provider.openai':{configured:true,reference:'secret:private-reference'},'provider.gemini':{configured:false}}},$:()=>status,document:{addEventListener:(event,handler)=>{listener=handler;}},failure(){}};
vm.createContext(context);vm.runInContext(src.slice(start,end),context);
assert.match(context.providerCredentialHint('openai'),/saved key is available for OpenAI/);
assert.match(context.providerCredentialHint('gemini'),/No saved key is available for Gemini/);
assert.equal(context.providerCredentialHint('openai').includes('secret:'),false);
const changeStart=src.indexOf("document.addEventListener('change',"),changeEnd=src.indexOf('\n',changeStart);
vm.runInContext(src.slice(changeStart,changeEnd),context);
listener({target:{id:'',name:'provider',value:'gemini',form:{elements:{base_url:{},protocol_version:{}}}}});
assert.match(status.textContent,/No saved key is available for Gemini/);
assert.match(src,/id="provider-credential-status"[^>]*aria-live="polite"/);console.log('ok');
"""
        self.run_script(script)

    def run_script(self, script):
        source = Path(__file__).resolve().parents[1] / 'multisport_coach/web_assets/app.js'
        result = subprocess.run(['node', '-e', script, str(source)], capture_output=True, text=True, check=True)
        self.assertIn('ok', result.stdout)
