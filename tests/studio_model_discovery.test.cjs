const {test}=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const code=fs.readFileSync("nexus/studio_static/studio.js","utf8");
const functions=code.slice(code.indexOf("let modelRefresh="),code.indexOf("function routerViewText("));

test("refresh updates model suggestions and shows version and failure status",async()=>{
  const button={},notices=[];
  const state={providers:[{id:"codex",authentication:{state:"signed-in"}}]};
  const item={id:"codex",name:"Codex",models:[{id:"gpt-test"}],catalog:{failed:true,version:"1.0.0",outdated:true,latest:"2.0.0"}};
  const context=vm.createContext({
    state,$:()=>button,notify:text=>notices.push(text),escapeHtml:String,renderProviders:()=>{},
    api:async(path,body)=>{
      assert.equal(path,"/api/providers/models");
      assert.equal(body.force,true);
      return {items:[item]};
    }
  });
  vm.runInContext(functions,context);
  await context.refreshProviderModels(true);
  assert.equal(state.providers[0].authentication.state,"signed-in");
  assert.equal(state.providers[0].models[0].id,"gpt-test");
  assert.match(context.providerCatalogText(item),/Refresh failed.*Update available 2.0.0/);
  assert.match(notices[0],/Couldn’t refresh Codex/);
  assert.equal(button.disabled,false);
});
