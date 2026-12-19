import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";

const modelSource = readFileSync(new URL("../shim/src/stoopwatch_sentry/settings-model.js", import.meta.url), "utf8");
const modelUrl = `data:text/javascript;base64,${Buffer.from(modelSource + "\n//# sourceURL=settings-model.js").toString("base64")}`;
const {ProfileDraft, ProjectDraft, SettingsApi, FormError, jsonObject, matching, probePayload} = await import(modelUrl);
const controllerSource = readFileSync(new URL("../shim/src/stoopwatch_sentry/settings.js", import.meta.url), "utf8").replace('"./settings-model.js"', JSON.stringify(modelUrl));
const {SettingsPage} = await import(`data:text/javascript;base64,${Buffer.from(controllerSource + "\n//# sourceURL=settings.js").toString("base64")}`);
const providers = [
  {id:"openai",label:"OpenAI",available:true,base_url_supported:true,default_base_url:"https://api.openai.com/v1",api_modes:[{value:"chat",label:"Chat"},{value:"responses",label:"Responses"}],auth_modes:[{id:"api_key",fields:[{name:"api_key",label:"API key",type:"password",required:true}]}],option_fields:[],setting_fields:[{name:"temperature",label:"Temperature",type:"number",min:0,max:2}]},
  {id:"local",label:"Custom endpoint",available:true,base_url_required:true,api_modes:[{value:"chat",label:"Chat"}],auth_modes:[{id:"none",fields:[]},{id:"api_key",fields:[{name:"api_key",label:"API key",type:"password",required:true}]}],option_fields:[],setting_fields:[]},
  {id:"azure",label:"Azure OpenAI",available:true,catalog_selection_sets_model:false,model_label:"Deployment name",base_url_required:true,api_modes:[{value:"chat",label:"Chat"}],auth_modes:[{id:"api_key",fields:[{name:"api_key",label:"API key",type:"password",required:true}]}],option_fields:[{name:"api_version",label:"API version",type:"text",required:true}],setting_fields:[]},
  {id:"bedrock",label:"Amazon Bedrock",available:true,api_modes:[{value:"chat",label:"Native"}],auth_modes:[{id:"aws_keys",fields:[{name:"aws_access_key_id",label:"Access key",type:"password",required:true},{name:"aws_secret_access_key",label:"Secret key",type:"password",required:true}]}],option_fields:[],setting_fields:[]},
  {id:"subscription",label:"Subscription",available:false,unavailable_reason:"Interactive OAuth is not supported.",api_modes:[],auth_modes:[],option_fields:[],setting_fields:[]}
];
const row = (name = "team", source = "database") => ({name,source,revision:3,credential_fields:["api_key"],profile:{provider:"openai",model:"model-1",base_url:"https://api.openai.com/v1",api_mode:"chat",auth_mode:"api_key",provider_options:{},settings:{},sdk_profile:{},output_validation_retries:2,context_window:null,output_limit:null}});
const projectConfig = () => ({revision:7,source:"database",can_manage_profiles:true,can_edit_project:true,profiles:[row()],settings:{enabled:true,profile:"team",stage_profiles:{},instructions:"Original",mcp_servers:[],repositories:[],use_linked_repositories:true}});
const model = {id:"actual-model",name:"Catalog Model",catalog_provider:"openai",catalog_model:"underlying-model",tool_call:true,context_window:128000,output_limit:32000};

test("provider search is case insensitive and custom provider has no invented model capacities", () => {
  assert.deepEqual(matching(providers,"OPENAI").map(p => p.id),["openai","azure"]);
  const draft = new ProfileDraft(providers); draft.changeProvider("local");
  assert.equal(draft.profile.auth_mode,"none"); assert.equal(draft.profile.context_window,undefined);
  draft.name="local-model"; draft.profile.model="my-arbitrary-tool-model"; draft.profile.base_url="http://localhost:8000/v1";
  assert.equal(draft.payload().profile.model,"my-arbitrary-tool-model");
});

test("catalog selection maps metadata while preserving Azure deployment names", () => {
  const draft = new ProfileDraft(providers,row()); draft.selectModel(model);
  assert.equal(draft.profile.model,"actual-model"); assert.equal(draft.profile.catalog_model,"underlying-model");
  assert.equal(draft.profile.context_window,undefined);
  draft.changeProvider("azure"); draft.profile.model="production-deployment"; draft.selectModel(model);
  assert.equal(draft.profile.model,"production-deployment"); assert.equal(draft.profile.catalog_provider,"openai");
});

test("secret retention, replacement and explicit clearing never expose stored values", () => {
  const draft = new ProfileDraft(providers,row());
  assert.equal(draft.dirty,false); assert.deepEqual(draft.payload().credentials,{}); assert.equal(draft.retained("api_key"),true);
  draft.setCredential("api_key","new-secret"); assert.equal(draft.dirty,true); assert.deepEqual(draft.payload().credentials,{api_key:"new-secret"});
  draft.clearCredential("api_key",true); assert.deepEqual(draft.credentials,{});
  assert.throws(() => draft.payload(), error => !!error.fields["credentials.api_key"]);
  draft.clearCredential("api_key",false); assert.equal(draft.dirty,false);
});

test("provider and auth changes cannot carry credentials into another endpoint", () => {
  const draft = new ProfileDraft(providers,{...row(),credential_fields:["aws_access_key_id","aws_secret_access_key"],profile:{...row().profile,provider:"bedrock",auth_mode:"aws_keys"}});
  draft.setCredential("aws_secret_access_key","unsaved"); draft.changeProvider("openai");
  draft.profile.model="model"; draft.setCredential("api_key","new");
  assert.deepEqual(draft.payload().clear_credentials,[]); assert.deepEqual(draft.payload().credentials,{api_key:"new"});
  draft.changeProvider("bedrock"); draft.profile.model="model";
  assert.equal(draft.retained("aws_access_key_id"),false);
  assert.throws(() => draft.payload(), error => !!error.fields["credentials.aws_access_key_id"]);
  const local = new ProfileDraft(providers,{...row(),profile:{...row().profile,provider:"local"}});
  local.changeAuth("none"); assert.deepEqual(local.payload().clear_credentials,[]);
  local.changeAuth("api_key"); assert.equal(local.retained("api_key"),false);
});

test("typed settings validate provider fields, endpoints, capacity and budgets inline", () => {
  const draft = new ProfileDraft(providers,row());
  draft.profile.base_url="https://user:secret@example.com/v1"; draft.profile.max_iterations=1.5; draft.profile.settings.temperature=3;
  assert.throws(() => draft.payload(),error => error instanceof FormError && Object.keys(error.fields).includes("profile.base_url") && !!error.fields["profile.max_iterations"] && !!error.fields["profile.settings.temperature"]);
  draft.profile.base_url="https://api.test/v1"; draft.profile.max_iterations=4; draft.profile.settings.temperature=0.2;
  draft.profile.output_limit=1000; draft.profile.max_output_tokens=1001;
  assert.throws(() => draft.payload(),error => !!error.fields["profile.max_output_tokens"]);
  draft.profile.max_output_tokens=999; assert.equal(draft.payload().profile.settings.temperature,0.2);
  assert.throws(() => jsonObject("[]","profile.settings"),error => !!error.fields["profile.settings"]);
  assert.throws(() => jsonObject("{}","project.repositories",true),error => !!error.fields["project.repositories"]);
});

test("project and model drafts are independent and project save requires a default when enabled", () => {
  const project = new ProjectDraft(projectConfig()), draft = new ProfileDraft(providers,row());
  project.settings.instructions="Keep project edits"; draft.profile.model="unsaved-model";
  const savedProject = new ProjectDraft({...projectConfig(),settings:project.payload().settings});
  assert.equal(savedProject.dirty,false); assert.equal(draft.profile.model,"unsaved-model"); assert.equal(draft.dirty,true);
  project.settings.profile=null;
  assert.throws(() => project.payload(),error => !!error.fields["project.profile"]);
  project.settings.enabled=false; assert.equal(project.payload().settings.profile,null);
});

test("switch and reload guard prevents loss of profile edits and retains project edits", () => {
  const page = Object.create(SettingsPage.prototype); const select={value:"other"};
  Object.assign(page,{busy:false,setup:{providers},draft:new ProfileDraft(providers,row()),project:new ProjectDraft(projectConfig()),invalidModelJSON:false,win:{confirm:()=>false},el:()=>select});
  page.draft.profile.model="unsaved"; page.project.settings.instructions="project draft";
  let opened; page.openProfile=name=>{opened=name;}; page.switchProfile("other");
  assert.equal(opened,undefined); assert.equal(select.value,"team"); assert.equal(page.project.settings.instructions,"project draft");
  page.win.confirm=()=>true; page.switchProfile("other"); assert.equal(opened,"other");
});

test("transport binds native fetch, preserves inline errors/conflicts, and sends native CSRF without scope claims", async () => {
  const calls=[]; const api=new SettingsApi("csrf",function(url,options){assert.equal(this,globalThis);calls.push({url,options});return Promise.resolve({ok:false,status:409,json:async()=>({error:"conflict"})});});
  const draft=new ProfileDraft(providers,row()); draft.profile.model="unsaved";
  await assert.rejects(api.request("/profiles/","POST",draft.payload()),error=>error.status===409 && /edits have been kept/.test(error.message));
  assert.equal(draft.profile.model,"unsaved"); assert.equal(calls[0].options.headers["X-CSRFToken"],"csrf"); assert.equal(calls[0].options.credentials,"same-origin");
  assert.equal("organization_id" in JSON.parse(calls[0].options.body),false);
  const invalid=new SettingsApi("",async()=>({ok:false,status:400,json:async()=>({message:"Check endpoint",field_errors:{"profile.base_url":"Invalid"}})}));
  await assert.rejects(invalid.request("/"),error=>error.fields["profile.base_url"]==="Invalid");
});

test("probe is explicit with billing consent and limits; deployment probes send no editable configuration", () => {
  const draft=new ProfileDraft(providers,row());
  assert.equal("confirm_billable" in probePayload(draft,60,3,false),false);
  const test=probePayload(draft,45,2,true); assert.equal(test.confirm_billable,true); assert.equal(test.timeout_seconds,45); assert.equal(test.max_iterations,2);
  assert.throws(()=>probePayload(draft,0,1,true),error=>!!error.fields["test.timeout"] && !!error.fields["test.iterations"]);
  const deployment=new ProfileDraft(providers,{...row("prod","deployment"),revision:0});
  assert.deepEqual(probePayload(deployment,60,3,true),{name:"prod",expected_revision:0,confirm_billable:true,timeout_seconds:60,max_iterations:3});
});

test("permissions prevent save/test actions before transport or credential collection", async () => {
  const page=Object.create(SettingsPage.prototype);Object.assign(page,{configuration:{can_manage_profiles:false,can_edit_project:false},draft:new ProfileDraft(providers,row()),project:new ProjectDraft(projectConfig()),busy:false});
  page.work=()=>assert.fail("Read-only action must not run");page.collectModel=()=>assert.fail("Read-only action must not collect secrets");
  await page.saveProfile();await page.saveProject();await page.probe(true);await page.deleteProfile();
});

test("explicit probe refusal makes no network call; validation errors precede billing prompt", async () => {
  const page=Object.create(SettingsPage.prototype);const values={"test-timeout":{value:"60"},"test-iterations":{value:"3"}};
  Object.assign(page,{configuration:{can_manage_profiles:true},draft:new ProfileDraft(providers,row()),busy:false,el:id=>values[id],clearErrors(){},collectModel(){},win:{confirm:()=>false}});
  page.work=()=>assert.fail("Declined test must not run");await page.probe(true);
  page.draft.profile.model="";let shown;page.showError=error=>{shown=error;};page.win.confirm=()=>assert.fail("Invalid profile must not prompt for charges");
  await page.probe(true);assert.ok(shown.fields["profile.model"]);
});

test("rendering uses text nodes and the UI ships associated errors and responsive styles", () => {
  assert.equal(/innerHTML|insertAdjacentHTML/.test(controllerSource),false);
  const html=readFileSync(new URL("../shim/src/stoopwatch_sentry/settings.html",import.meta.url),"utf8");
  assert.match(html,/role="tablist"/);assert.match(html,/aria-describedby="model-name-help error-name"/);assert.match(html,/type="module"/);assert.match(html,/billable/);
});

test("native auth select input-before-change does not skip credential reset", () => {
  const handlers = new Map(), elements = new Map();
  const element = id => { if (!elements.has(id)) elements.set(id,{id,value:"",addEventListener(type,fn){handlers.set(`${id}:${type}`,fn);}}); return elements.get(id); };
  const page = Object.create(SettingsPage.prototype);
  Object.assign(page,{on:(id,type,fn)=>handlers.set(`${id}:${type}`,fn),el:element,win:{addEventListener(){},confirm:()=>true},draft:new ProfileDraft(providers,{...row(),profile:{...row().profile,provider:"local"}})});
  page.collectModel=()=>{page.draft.profile.auth_mode=element("auth-mode").value;}; page.renderCredentials=()=>{};page.changed=()=>{};
  page.bind(); element("auth-mode").value="none";
  handlers.get("model-form:input")({target:element("auth-mode")});
  assert.equal(page.draft.profile.auth_mode,"api_key");
  handlers.get("auth-mode:change")({target:element("auth-mode")});
  assert.equal(page.draft.profile.auth_mode,"none"); assert.equal(page.draft.clearCredentials.has("api_key"),true);
});

test("successful profile save adopts returned revision without a fragile follow-up fetch", async () => {
  const draft=new ProfileDraft(providers,row());draft.profile.model="new-model";
  const page=Object.create(SettingsPage.prototype),requests=[];const saved={...row(),revision:4,profile:{...draft.profile}};
  Object.assign(page,{app:{dataset:{profiles:"/profiles/"}},configuration:projectConfig(),profiles:[row()],draft,setup:{providers},project:new ProjectDraft(projectConfig()),collectModel(){},renderProjectProfiles(){},status(){},work:async fn=>fn(),api:{request:async (...args)=>{requests.push(args);return {profile:saved};}},openProfile(name){this.draft=new ProfileDraft(providers,this.profiles.find(row=>row.name===name));}});
  page.project.settings.instructions="Keep my independent draft";
  await page.saveProfile();assert.equal(requests.length,1);assert.equal(page.draft.row.revision,4);assert.equal(page.draft.dirty,false);assert.deepEqual(page.draft.credentials,{});
  assert.equal(page.project.settings.instructions,"Keep my independent draft");
});

test("catalog source selection and forced refresh are sent to metadata API", async () => {
  const elements=new Map();const el=id=>{if(!elements.has(id))elements.set(id,{value:"",replaceChildren(){}});return elements.get(id);};
  const page=Object.create(SettingsPage.prototype),requests=[];
  Object.assign(page,{draft:new ProfileDraft(providers,row()),catalogSequence:0,app:{dataset:{catalog:"/api/catalog/"}},win:{location:{href:"http://localhost/"}},el,renderCatalog(){},renderCapabilities(){},option(){},api:{request:async url=>{requests.push(new URL(url));return{models:[],catalog_providers:[{id:"anthropic",name:"Anthropic"}],available:true};}}});
  await page.fetchCatalog({source:"anthropic",refresh:true});
  assert.equal(requests[0].searchParams.get("catalog_provider"),"anthropic");assert.equal(requests[0].searchParams.get("refresh"),"true");
  assert.equal(el("catalog-provider").value,"anthropic");
});

test("catalog controls recover if catalog finishes while another operation is busy", async () => {
  const picker={},refresh={};const page=Object.create(SettingsPage.prototype);
  Object.assign(page,{busy:false,catalogBusy:true,configuration:{can_manage_profiles:true},draft:new ProfileDraft(providers,row()),el:id=>id==="model-picker"?picker:refresh,clearErrors(){},status(){},showError(error){throw error;},permissions(){this.catalogPermissions();}});
  await page.work(async()=>{page.catalogBusy=false;page.catalogPermissions();assert.equal(picker.disabled,true);assert.equal(refresh.disabled,true);},"Checking");
  assert.equal(picker.disabled,false);assert.equal(refresh.disabled,false);
});

test("network failure is actionable and abort stays distinct", async () => {
  const offline=new SettingsApi("",async()=>{throw new TypeError("Failed to fetch");});
  await assert.rejects(offline.request("/"),error=>/Check your connection/.test(error.message));
  const aborted=new SettingsApi("",async()=>{const error=new Error("Aborted");error.name="AbortError";throw error;});
  await assert.rejects(aborted.request("/"),error=>error.name==="AbortError");
});

test("save validation focuses the first invalid field after the fieldset is enabled", async () => {
  let focused = false, disabled = false;
  const field = {matches: selector => {assert.equal(selector, ":disabled"); return disabled;}, focus() {assert.equal(disabled, false); focused = true;}};
  const page = Object.create(SettingsPage.prototype);
  Object.assign(page, {busy: false, clearErrors() {this.pendingErrorFocus = null;}, status() {},
    permissions() {disabled = this.busy;}, showError() {this.pendingErrorFocus = field; this.focusError(); assert.equal(focused, false);}});
  await page.work(async () => {throw new FormError("Invalid name", {name: "Start with a letter"});}, "Saving");
  assert.equal(focused, true); assert.equal(page.pendingErrorFocus, null);
});

test("validation outside a save focuses immediately without a deferred operation", () => {
  let focused = false;
  const page = Object.create(SettingsPage.prototype);
  Object.assign(page, {busy: false, pendingErrorFocus: {matches: () => false, focus() {focused = true;}}});
  page.focusError(); assert.equal(focused, true); assert.equal(page.pendingErrorFocus, null);
});
