const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const studioSource = fs.readFileSync('nexus/studio_static/studio.js', 'utf8');

test('renderProviders displays Configuration and ready badge when OpenCode is logged in', () => {
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const badge = (text, kind='') => `<span class="badge ${escapeHtml(kind)}">${escapeHtml(text)}</span>`;

  let providersHtml = '';
  const dom = {
    'providers-content': {
      set innerHTML(val) { providersHtml = val; },
      get innerHTML() { return providersHtml; }
    }
  };

  const state = {
    mode: 'local',
    providers: [
      {
        id: 'opencode',
        name: 'OpenCode',
        kind: 'cli',
        configured: true,
        status: 'Logged in',
        setup: 'Logged in (~/.local/share/opencode/auth.json)\nCLI: npm install -g opencode-ai',
        models: [{ id: 'opencode/gpt-6.1-sol', name: 'GPT-6.1-Sol' }]
      },
      {
        id: 'copilot',
        name: 'GitHub Copilot',
        kind: 'cli',
        configured: false,
        status: 'Setup needed',
        setup: 'copilot login',
        models: [{ id: 'auto', name: 'Auto' }]
      }
    ]
  };

  const renderProvidersSlice = studioSource.slice(
    studioSource.indexOf('function desktopProviderSignin('),
    studioSource.indexOf('function renderTools()')
  );

  const context = vm.createContext({
    $: id => dom[id],
    escapeHtml,
    badge,
    state,
    renderModelLists: () => {}
  });

  vm.runInContext(renderProvidersSlice, context);
  context.renderProviders();

  // OpenCode: configured=true -> button text is "Configuration", badge is "ready" with text "Logged in"
  assert.match(providersHtml, /data-provider="opencode">Configuration<\/button>/);
  assert.match(providersHtml, /<span class="badge ready">Logged in<\/span>/);

  // Copilot: configured=false -> button text is "Setup instructions", badge is "" with text "Setup needed"
  assert.match(providersHtml, /data-provider="copilot">Setup instructions<\/button>/);
  assert.match(providersHtml, /<span class="badge ">Setup needed<\/span>/);
});

test('desktop subscription links require native capability and stay separate from team login', () => {
  const start = studioSource.indexOf('function desktopProviderSignin(');
  const source = studioSource.slice(start, studioSource.indexOf('function renderProviders()', start));
  const context = vm.createContext({
    window: { __NEXUS_DESKTOP_PROVIDER_LOGIN__: true },
    state: { mode: 'local' },
    escapeHtml: value => String(value).replaceAll('"', '&quot;')
  });
  vm.runInContext(source, context);
  for (const [id, native] of [['codex','codex'], ['claude-code','claude'], ['agy','agy']]) {
    const html = context.desktopProviderSignin({ id, name: id, kind: 'cli' });
    assert.match(html, new RegExp(`href="/__nexus_desktop__/provider-login/${native}"`));
    assert.match(html, />Sign in<\/a>/);
  }
  for (const id of ['openai', 'opencode', 'constructor', '__proto__', 'sh']) {
    assert.equal(context.desktopProviderSignin({ id, kind: 'cli' }), '');
  }
  assert.equal(context.desktopProviderSignin({ id: 'claude-code', kind: 'api' }), '');
  context.state.mode = 'team';
  assert.equal(context.desktopProviderSignin({ id: 'claude-code', kind: 'cli' }), '');
  context.state.mode = 'local';
  context.window.__NEXUS_DESKTOP_PROVIDER_LOGIN__ = false;
  assert.equal(context.desktopProviderSignin({ id: 'claude-code', kind: 'cli' }), '');
});

test('team mode renders provider reconnect and setup links without desktop links', () => {
  let providersHtml = '';
  const dom = {
    'providers-content': {
      set innerHTML(val) { providersHtml = val; },
      get innerHTML() { return providersHtml; }
    }
  };
  const state = {
    mode: 'team',
    providers: [
      { id: 'claude-code', name: 'Claude Code', kind: 'cli', configured: true, status: 'Nexus user configuration', setup: 'x', models: [] },
      { id: 'codex', name: 'Codex', kind: 'cli', configured: false, status: 'Complete Nexus user/worker setup', setup: 'x', models: [] },
      { id: 'agy', name: 'Google Antigravity', kind: 'cli', configured: true, status: 'Nexus user configuration', setup: 'x', models: [] },
      { id: 'copilot', name: 'GitHub Copilot', kind: 'cli', configured: true, status: 'Nexus user configuration', setup: 'x', models: [] },
      { id: 'opencode', name: 'OpenCode', kind: 'cli', configured: false, status: 'Complete Nexus user/worker setup', setup: 'x', models: [] },
      { id: 'openai', name: 'OpenAI API', kind: 'api', configured: true, status: 'Nexus user configuration', setup: 'x', models: [] },
      { id: 'claude', name: 'Anthropic API', kind: 'api', configured: false, status: 'Complete Nexus user/worker setup', setup: 'x', models: [] }
    ]
  };
  const slice = studioSource.slice(
    studioSource.indexOf('function desktopProviderSignin('),
    studioSource.indexOf('function renderTools()')
  );
  const context = vm.createContext({
    $: id => dom[id],
    window: { __NEXUS_DESKTOP_PROVIDER_LOGIN__: true },
    state,
    escapeHtml: value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
    badge: (text, kind = '') => `<span class="badge ${kind}">${text}</span>`,
    renderModelLists: () => {}
  });
  vm.runInContext(slice, context);
  context.renderProviders();

  assert.match(providersHtml, /href="\/auth\/subscription\?provider=claude&next=%2F%23providers"[^>]*>Reconnect<\/a>/);
  assert.match(providersHtml, /href="\/auth\/subscription\?provider=codex&next=%2F%23providers"[^>]*>Sign in<\/a>/);
  assert.match(providersHtml, /href="\/auth\/subscription\?provider=agy&next=%2F%23providers"[^>]*>Reconnect<\/a>/);
  assert.match(providersHtml, /href="\/auth\/setup\?connection=copilot&next=%2F%23providers#copilot-h"[^>]*>Reconnect<\/a>/);
  assert.match(providersHtml, /href="\/auth\/setup\?connection=opencode&next=%2F%23providers#opencode-h"[^>]*>Set up key<\/a>/);
  assert.match(providersHtml, /href="\/auth\/setup#keys-h"[^>]*>Update key<\/a>/);
  assert.match(providersHtml, /href="\/auth\/setup#keys-h"[^>]*>Set up key<\/a>/);
  assert.doesNotMatch(providersHtml, /__nexus_desktop__/);

  for (const id of ['constructor', '__proto__', 'unknown']) {
    assert.equal(context.teamProviderSignin({ id, kind: 'cli' }), '');
  }
});
