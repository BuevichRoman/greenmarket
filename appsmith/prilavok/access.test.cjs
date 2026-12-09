const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const fixture = require("../../docs/superpowers/fixtures/prilavok-v1/cases.json");
const { actors, sellers } = fixture;
const readSource = (name) => readFileSync(path.join(__dirname, name), "utf8");
const [modelBinding, authorizationBinding] = [...readSource("README.md").matchAll(
  /^\x60\x60\x60js\n\{\{ ([\s\S]+?) \}\}\n\x60\x60\x60$/gm,
)].map(([, expression]) => new vm.Script("(" + expression + ")"));
const sessionFor = (actor) => ({ id: actor, accessToken: "fixture-" + actor });
const sellerA = sellers[0].seller_id;
const sellerB = sellers[2].seller_id;
const telegramId = actors.unlinked.telegram_user_id;
const marketA = fixture.markets[0].market_id;
const makeGrant = (grant_id, target, telegram_user_id, username = null) => ({
  grant_id, telegram_user_id, username, seller_id: null, market_id: null, ...target, active: true,
});

function setup(initialActor = "admin_gm", pageSize = 100, wrapErrors = false) {
  const calls = [];
  const grants = [
    makeGrant(301, { seller_id: sellerA }, actors.seller_a1.telegram_user_id),
    makeGrant(302, { market_id: marketA }, actors.operator_a.telegram_user_id),
    makeGrant(303, { seller_id: sellerB }, actors.seller_a1_second.telegram_user_id),
  ];
  let count = 303;
  const store = { prilavokAdminSession: initialActor ? sessionFor(initialActor) : null };
  const bindings = vm.createContext({ appsmith: { store }, params: null });
  const readAuthorization = (params) => {
    bindings.params = params;
    return authorizationBinding.runInContext(bindings);
  };
  const sellerMarkets = new Map(sellers.map(({ seller_id, market_id }) => [seller_id, market_id]));
  const registrations = new Map();
  const permissions = new Map(Object.entries(actors));
  let localModel = {};
  let onReady;
  let onModelChange;
  let requestError;
  let deferred;
  let echo = true;
  let receive = () => {};
  const elements = new Map();
  const timers = new Map();
  let timerId = 0;
  let nonce = 0;
  let directId = 0;

  class Element {
    constructor() {
      this.value = "";
      this.children = [];
      this.handlers = {};
    }

    addEventListener(event, callback) { this.handlers[event] = callback; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    setAttribute() {}
    focus() {}

    reset() {
      for (const id of ["telegram-id", "username", "target-id"]) elements.get(id).value = "";
      elements.get("target").value = "seller";
    }

    fire(event) {
      if (!this.disabled) this.handlers[event]({ preventDefault() {} });
    }
  }

  const model = () => ({
    ...localModel,
    ...modelBinding.runInContext(bindings),
  });
  const flush = async () => { await new Promise(setImmediate); };
  const emit = () => onModelChange?.(model());
  const deny = (status, code, message) => ({ status, body: { error: { code, message } } });

  function simulate(name, params) {
    const actor = params.accessToken?.replace(/^fixture-/, "");
    const admin = permissions.get(actor);
    if (!admin?.admin_id) return deny(401, "UNAUTHENTICATED", "Требуется действующий токен доступа");
    const global = admin.role === "gm_admin";
    function canManage(sellerId) {
      return global || admin.market_ids.includes(sellerMarkets.get(sellerId));
    }

    if (name === "AdminMe") {
      return global ? { status: 200, body: { admin_id: admin.admin_id, user_id: 1 } }
        : deny(403, "ADMIN_ACCESS_DENIED", "Требуются полномочия администратора GreenMarket");
    }
    if (name === "ListAccess") {
      const after = +(params.suffix.match(/after_id=([0-9]+)/)?.[1] ?? 0);
      const visible = grants.filter((grant) => grant.grant_id > after && canManage(grant.seller_id));
      const items = visible.slice(0, pageSize);
      return { status: 200, body: { items, next_after: visible.length > items.length ? items.at(-1).grant_id : null } };
    }
    if (name === "ListSellers") {
      assert.ok(global);
      return { status: 200, body: { sellers } };
    }
    if (name === "ListMarkets") {
      assert.ok(global);
      return { status: 200, body: { markets: [{ id: marketA, name: "Дорогомиловский рынок",
        address: "Москва, улица Можайский Вал, 10" }] } };
    }
    if (name === "ListRegistrationMarkets") {
      const items = fixture.markets.filter((market) => global || admin.market_ids.includes(market.market_id))
        .map((market) => ({ market_id: market.market_id, market_name: market.name, market_address: "Город" }));
      return { status: 200, body: { items, next_after: null } };
    }
    if (name === "RegisterMarketSeller") {
      const { name: sellerName, market_id, request_id } = params.payload;
      if (!global && !admin.market_ids.includes(market_id)) {
        return deny(403, "ACCESS_DENIED", "Нет доступа к этой операции");
      }
      if (!registrations.has(request_id)) {
        registrations.set(request_id, { seller_id: 2 ** 52 + registrations.size, name: sellerName, market_id });
      }
      return { status: 200, body: registrations.get(request_id) };
    }
    if (name === "GrantAccess") {
      const body = params.payload;
      if (!canManage(body.seller_id)) return deny(403, "ACCESS_DENIED", "Нет доступа к этой операции");
      const existing = grants.find((grant) => grant.telegram_user_id === body.telegram_user_id &&
        grant.seller_id === (body.seller_id ?? null) && grant.market_id === (body.market_id ?? null));
      if (existing) {
        existing.active = true;
        if ("username" in body) existing.username = body.username;
        return { status: 200, body: existing };
      }
      const target = body.seller_id ? { seller_id: body.seller_id } : { market_id: body.market_id };
      const grant = makeGrant(++count, target, body.telegram_user_id, body.username);
      grants.push(grant);
      return { status: 201, body: grant };
    }
    assert.equal(name, "RevokeAccess");
    const grant = grants.find((row) => row.grant_id === params.grantId);
    if (!canManage(grant?.seller_id)) return deny(403, "ACCESS_DENIED", "Нет доступа к этой операции");
    if (!grant) return deny(404, "NOT_FOUND", "Привязка не найдена");
    grant.active = false;
    return { status: 204 };
  }

  function query(name) {
    return {
      async clear() { this.data = null; this.responseMeta = null; },
      async run(params) {
        assert.equal(params.accessToken, undefined);
        params = { ...params, accessToken: readAuthorization(params).replace(/^Bearer /, "") };
        calls.push({ name, ...structuredClone(params) });
        if (deferred?.name === name) await deferred.wait;
        const response = requestError?.name === name ? requestError.result : simulate(name, params);
        if (!response) throw new Error("Untrusted transport detail");
        const body = wrapErrors && response.status >= 400 ? { error: response.body, request: {} } : response.body;
        const result = {
          data: structuredClone(body),
          responseMeta: { statusCode: String(response.status) + " fixture", isExecutionSuccess: response.status < 400 },
        };
        if (wrapErrors) bridgeContext[name] = { ...this, ...result };
        else Object.assign(this, result);
        if (response.status >= 400) throw new Error("Simulated Appsmith rejection");
        return result.data;
      },
    };
  }

  const widget = {
    get model() { return model(); },
    updateModel(patch) {
      if (echo) queueMicrotask(() => { localModel = { ...localModel, ...structuredClone(patch) }; emit(); });
    },
    triggerEvent(event, context) {
      if (event === "onSessionChange") {
        queueMicrotask(() => bridge.changeSession(context.prilavokSessionToken).catch(receive));
      } else {
        assert.equal(event, "onAccessRequest");
        queueMicrotask(() => bridge.handleRequest().catch(receive));
      }
    },
    onReady(callback) { onReady = callback; },
    onModelChange(callback) { onModelChange = callback; },
  };
  const bridgeContext = vm.createContext({
    appsmith: { store },
    PrilavokScreen: widget,
    storeValue: async (key, value, persist) => {
      assert.equal(persist, false);
      store[key] = structuredClone(value);
      if (key !== "prilavokAdminSession") assert.doesNotMatch(JSON.stringify(value), /fixture-admin/);
      emit();
    },
    removeValue: async (key) => {
      delete store[key];
      emit();
    },
    AdminMe: query("AdminMe"),
    ListAccess: query("ListAccess"),
    ListSellers: query("ListSellers"),
    ListMarkets: query("ListMarkets"),
    ListRegistrationMarkets: query("ListRegistrationMarkets"),
    RegisterMarketSeller: query("RegisterMarketSeller"),
    GrantAccess: query("GrantAccess"),
    RevokeAccess: query("RevokeAccess"),
  });

  const binding = readSource("access-binding.js");
  const bridge = vm.runInContext(binding.replace(/^export default/m, "globalThis.bridge ="), bridgeContext);

  function mount() {
    const html = readSource("access-widget.html");
    elements.clear();
    for (const [, id] of html.matchAll(/\bid="([^"]+)"/g)) elements.set(id, new Element());
    elements.get("target").value = "seller";
    vm.runInNewContext(html.match(/<script>([\s\S]+)<\/script>/)[1], {
      document: { getElementById: (id) => elements.get(id), createElement: () => new Element() },
      appsmith: widget,
      crypto: { getRandomValues: (buffer) => buffer.fill(++nonce) },
      setTimeout: (callback) => { timers.set(++timerId, callback); return timerId; },
      clearTimeout: (id) => timers.delete(id),
    });
    onReady();
  }

  function fill(target, targetId, username = "@pilot_user") {
    elements.get("telegram-id").value = String(telegramId);
    elements.get("username").value = username;
    elements.get("target").value = target;
    elements.get("target-id").value = String(targetId);
    elements.get("target").fire("change");
  }

  const el = (id) => elements.get(id);
  const rows = () => el("grant-rows").children.map((row) => row.children.map((cell) => cell.textContent));
  const selectRevoke = (index) => el("grant-rows").children[index].children.at(-1).children[0].fire("click");
  const revoke = (index) => { selectRevoke(index); el("confirm-revoke").fire("click"); };
  const send = async (request) => {
    localModel = { accessRequest: { id: "direct-" + ++directId, sessionId: model().sessionId, ...request } };
    await bridge.handleRequest();
    return store.prilavokAccessReply;
  };

  mount();
  return {
    calls, grants, el, rows, selectRevoke, revoke, fill, flush, send, mount, emit, model, store,
    moveSeller(sellerId, marketId) { sellerMarkets.set(sellerId, marketId); },
    setAdmin(actor, permissionsForActor) { permissions.set(actor, permissionsForActor); },
    session(actor) { store.prilavokAdminSession = actor ? sessionFor(actor) : null; emit(); },
    fail(name, result) { requestError = name ? { name, result } : null; },
    pause(name) {
      let resume;
      const wait = new Promise((resolve) => { resume = resolve; });
      deferred = { name, wait };
      return () => { deferred = null; resume(); };
    },
    echo(enabled) { echo = enabled; },
    expire() { for (const callback of [...timers.values()]) callback(); },
    rethrowBridgeErrors() { receive = (error) => { throw error; }; },
  };
}

test("global admin sees target names and market locality, with IDs if a directory is unavailable", async () => {
  const view = setup();
  await view.flush();
  assert.equal(view.rows()[0][3], sellers[0].name);
  assert.equal(view.rows()[1][3], "Дорогомиловский рынок (Москва)");
  view.selectRevoke(1);
  assert.match(view.el("confirm-text").textContent, /Дорогомиловский рынок \(Москва\)/);
  view.el("cancel-revoke").fire("click");

  view.fail("ListMarkets", { status: 503, body: {} });
  view.el("reload").fire("click");
  await view.flush();
  assert.equal(view.rows()[0][3], sellers[0].name);
  assert.equal(view.rows()[1][3], "Рынок #" + marketA);
});

test("market admins can register sellers on assigned markets and retry the same request", async () => {
  const view = setup("admin_a");
  await view.flush();
  assert.equal(view.el("register-form").hidden, false);
  assert.deepEqual(view.el("register-market").children.map(({ value }) => value), ["", String(marketA)]);
  view.el("register-market").value = String(marketA);
  view.el("register-name").value = "  Торговая точка  ";
  view.fail("RegisterMarketSeller", { status: 503, body: {} });
  view.el("register-form").fire("submit");
  await view.flush();
  view.fail(null);
  view.el("register-form").fire("submit");
  await view.flush();
  const [first, retry] = view.calls.filter((call) => call.name === "RegisterMarketSeller");
  assert.deepEqual(retry.payload, first.payload);
  assert.equal(first.payload.name, "Торговая точка");
  assert.equal(first.payload.market_id, marketA);
  assert.match(first.payload.request_id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  assert.match(view.el("notice").textContent, /Торговая точка/);
  assert.equal(view.el("target-id").value, String(2 ** 52));
  assert.equal(view.el("register-name").value, "");
});

test("the password form opens distinct memory-only admin sessions and clears the password on submit", async () => {
  const view = setup(null);
  view.rethrowBridgeErrors();
  for (const [actor, role, count] of [
    ["admin_gm", "Администратор GreenMarket", 3],
    ["admin_a", "Администратор рынка", 1],
  ]) {
    assert.equal(view.el("session-form").hidden, false);
    const token = sessionFor(actor).accessToken;
    view.el("session-token").value = token;
    view.el("session-form").fire("submit");
    await view.flush();
    assert.equal(view.el("session-token").value, "");
    assert.equal(view.el("session-form").hidden, true);
    assert.equal(view.el("session-role").textContent, role);
    assert.equal(view.rows().length, count);
    assert.equal(view.calls.at(-1).accessToken, token);
    assert.doesNotMatch(JSON.stringify(view.model()), /fixture-admin/);
    view.el("session-logout").fire("click");
    await view.flush();
    assert.equal(view.store.prilavokAdminSession, undefined);
    assert.equal(view.store.prilavokAccessReply, undefined);
    assert.deepEqual(view.rows(), []);
  }
});

test("Appsmith's REST error envelope preserves the market role and the server's rejection message", async () => {
  const view = setup("admin_a", 100, true);
  await view.flush();
  assert.equal(view.el("session-role").textContent, "Администратор рынка");
  view.fill("seller", sellerB, "@keep_input");
  view.el("grant-form").fire("submit");
  await view.flush();
  assert.match(view.el("error").textContent, /Нет доступа/);
  assert.equal(view.el("username").value, "@keep_input");
});

test("global admin lists, issues and revokes both targets with the personal session", async () => {
  const view = setup();
  view.rethrowBridgeErrors();
  await view.flush();
  assert.equal(view.rows().length, 3);
  assert.equal(view.el("market-option").hidden, false);
  for (const [target, id] of [["seller", sellerA], ["market", marketA]]) {
    view.fill(target, id);
    view.el("grant-form").fire("submit");
    await view.flush();
    const grant = view.grants.at(-1);
    const recent = view.calls.slice(-6);
    assert.deepEqual(recent.map((call) => call.name), [
      "GrantAccess", "AdminMe", "ListAccess", "ListSellers", "ListMarkets", "ListRegistrationMarkets",
    ]);
    assert.deepEqual(recent[0].payload, { telegram_user_id: telegramId, [target + "_id"]: id, username: "pilot_user" });
    assert.equal(view.el("telegram-id").value, "");
    assert.ok(view.rows().some((row) => row[0] === String(grant.grant_id)));
    view.selectRevoke(view.rows().length - 1);
    assert.match(view.el("confirm-text").textContent, new RegExp(String(telegramId)));
    view.el("cancel-revoke").fire("click");
    assert.equal(view.calls.at(-1).name, "ListRegistrationMarkets");
    view.revoke(view.rows().length - 1);
    await view.flush();
    assert.equal(grant.active, false);
    assert.ok(view.rows().some((row) => row[0] === String(grant.grant_id) && row.includes("Отозвана")));
  }
  assert.ok(view.calls.every((call) => call.accessToken === sessionFor("admin_gm").accessToken));
});

test("valid repeat or reactivation uses the same grant and preserves an omitted username", async () => {
  const view = setup();
  await view.flush();
  view.fill("seller", sellerA);
  view.el("grant-form").fire("submit");
  await view.flush();
  view.revoke(view.rows().length - 1);
  await view.flush();
  const issued = view.grants.at(-1);
  view.fill("seller", sellerA, "");
  view.el("grant-form").fire("submit");
  await view.flush();
  assert.equal(view.calls.findLast((call) => call.name === "GrantAccess").payload.username, undefined);
  assert.equal(view.grants.at(-1).grant_id, issued.grant_id);
  assert.ok(issued.active);
  assert.equal(issued.username, "pilot_user");
});

test("contract role cases and current seller scope are enforced with personal credentials", async () => {
  const operatorCases = fixture.access_cases.admin_cases.filter((scenario) => scenario.action === "grant_operator" ||
    scenario.action === "grant_seller");
  for (const scenario of operatorCases) {
    const view = setup(scenario.actor);
    await view.flush();
    if (scenario.actor === "admin_a") {
      assert.deepEqual(view.rows().map((row) => row[0]), ["301"]);
      assert.equal(view.el("market-option").hidden, true);
    }
    const target = scenario.action === "grant_seller" ? "seller" : "market";
    const reply = await view.send({ kind: "grant", input: {
      telegramId: String(actors[scenario.target_telegram_actor].telegram_user_id),
      username: "", target, targetId: String(scenario.target_id),
    } });
    assert.equal(reply.status, scenario.http, JSON.stringify(scenario));
    assert.ok(view.calls.every((call) => call.accessToken === sessionFor(scenario.actor).accessToken));
  }

  const view = setup("admin_a");
  await view.flush();
  for (const id of [302, 303]) {
    const reply = await view.send({ kind: "revoke", grantId: id });
    assert.equal(reply.status, 403);
  }
  assert.equal((await view.send({ kind: "revoke", grantId: 301 })).status, 204);
});

test("GM 403 keeps every field and the last confirmed list, without a new GET", async () => {
  const view = setup("admin_a");
  await view.flush();
  const before = view.rows();
  view.fill("seller", sellerB, "@keep_this");
  view.el("grant-form").fire("submit");
  await view.flush();
  assert.equal(view.calls.at(-1).name, "GrantAccess");
  assert.deepEqual(view.rows(), before);
  assert.equal(view.el("telegram-id").value, String(telegramId));
  assert.equal(view.el("username").value, "@keep_this");
  assert.equal(view.el("target-id").value, String(sellerB));
  assert.match(view.el("error").textContent, /Нет доступа/);
  assert.equal(view.el("issue").disabled, false);
});

test("a temporarily disabled pilot does not reinterpret a market target as a seller", async () => {
  const view = setup();
  await view.flush();
  view.fail("GrantAccess", { status: 404, body: { error: { code: "PRILAVOK_DISABLED", message: "Пилот выключен" } } });
  view.fill("market", marketA);
  view.el("grant-form").fire("submit");
  await view.flush();
  assert.equal(view.el("grant-form").hidden, true);
  view.fail(null);
  view.el("reload").fire("click");
  await view.flush();
  assert.equal(view.el("target").value, "market");
  assert.equal(view.el("target-id").value, String(marketA));
  assert.equal(view.el("telegram-id").value, String(telegramId));
  assert.equal(view.el("username").value, "@pilot_user");

  view.setAdmin("admin_gm", { admin_id: actors.admin_gm.admin_id, role: "market_admin", market_ids: [10] });
  view.el("reload").fire("click");
  await view.flush();
  assert.equal(view.el("target").value, "seller");
  assert.equal(view.el("target-id").value, "");
  assert.equal(view.el("telegram-id").value, String(telegramId));
  assert.match(view.el("notice").textContent, /Укажите ID продавца/);
});

test("after a confirmed market move GM rejects a stale revoke and reload uses current scope", async () => {
  const view = setup("admin_a");
  await view.flush();
  const move = fixture.access_cases.confirmed_move;
  assert.deepEqual(view.rows().map((row) => row[0]), ["301"]);
  view.moveSeller(move.seller_id, move.market_id);
  view.revoke(0);
  await view.flush();
  assert.equal(view.calls.at(-1).name, "RevokeAccess");
  assert.ok(view.grants[0].active);
  assert.match(view.el("error").textContent, /Нет доступа/);

  view.el("reload").fire("click");
  await view.flush();
  assert.deepEqual(view.rows(), []);
  view.session("admin_b");
  await view.flush();
  assert.deepEqual(view.rows().map((row) => row[0]), ["301", "303"]);
  view.revoke(0);
  await view.flush();
  assert.equal(view.grants[0].active, false);
});

test("validation and unauthenticated requests fail closed", async () => {
  const view = setup();
  await view.flush();
  for (const patch of [{ telegramId: "4503599627370496" }, { telegramId: "1e3" },
    { targetId: "-1" }, { target: "arbitrary" }, { username: "@" }, { username: "@@pilot" }]) {
    const reply = await view.send({ kind: "grant", input: {
      telegramId: String(telegramId), target: "seller", targetId: String(sellerA), ...patch,
    } });
    assert.equal(reply.status, 422);
  }
  assert.ok(!view.calls.some((call) => call.name === "GrantAccess"));
  const absent = setup(null);
  await absent.flush();
  assert.deepEqual(absent.calls, []);
  assert.equal(absent.el("grant-form").hidden, true);
  const nonAdmin = setup("operator_a");
  await nonAdmin.flush();
  assert.equal(nonAdmin.el("grant-form").hidden, true);
  assert.match(nonAdmin.el("error").textContent, /токен доступа/i);
});

test("page navigation follows the server cursor and reload reads from the first page", async () => {
  const view = setup("admin_gm", 1);
  await view.flush();
  assert.deepEqual(view.rows().map((row) => row[0]), ["301"]);
  view.el("more").fire("click");
  await view.flush();
  assert.deepEqual(view.rows().map((row) => row[0]), ["302"]);
  assert.match(view.calls.filter((call) => call.name === "ListAccess").at(-1).suffix, /after_id=301/);
  view.el("previous").fire("click");
  await view.flush();
  assert.deepEqual(view.rows().map((row) => row[0]), ["301"]);
  view.el("more").fire("click");
  await view.flush();
  view.mount();
  await view.flush();
  assert.deepEqual(view.rows().map((row) => row[0]), ["301"]);
  assert.equal(view.calls.filter((call) => call.name === "ListAccess").at(-1).suffix, "?limit=100");
});

test("a successful next page replaces the prior rows after a delegate's scope is revoked", async () => {
  const view = setup("admin_a", 1);
  view.setAdmin("admin_a", { admin_id: actors.admin_a.admin_id, role: "market_admin", market_ids: [10, 20] });
  await view.flush();
  assert.deepEqual(view.rows().map((row) => row[0]), ["301"]);
  view.setAdmin("admin_a", { admin_id: actors.admin_a.admin_id, role: "market_admin", market_ids: [] });
  view.el("more").fire("click");
  await view.flush();
  assert.deepEqual(view.rows(), []);
});

test("a same-token downgrade during the role check does not show the old global list", async () => {
  const view = setup();
  view.grants.splice(1, 1);
  const resume = view.pause("AdminMe");
  await view.flush();
  view.setAdmin("admin_gm", { admin_id: actors.admin_gm.admin_id, role: "market_admin", market_ids: [10] });
  resume();
  await view.flush();
  assert.equal(view.el("market-option").hidden, true);
  assert.deepEqual(view.rows().map((row) => row[0]), ["301"]);
});

test("a successful write and failed refresh are reported separately and reload never repeats the write", async () => {
  const view = setup();
  await view.flush();
  view.fail("ListAccess", { status: 503, body: { error: { code: "TEMPORARY_FAILURE", message: "Сервис недоступен" } } });
  view.fill("market", marketA);
  view.el("grant-form").fire("submit");
  await view.flush();
  assert.match(view.el("notice").textContent, /304/);
  assert.match(view.el("error").textContent, /Сервис недоступен/);
  assert.equal(view.el("issue").disabled, true);
  view.fail(null);
  view.el("reload").fire("click");
  await view.flush();
  assert.equal(view.calls.filter((call) => call.name === "GrantAccess").length, 1);
  assert.ok(view.rows().some((row) => row[0] === "304"));
});

test("switching administrator discards previous records and late replies", async () => {
  const view = setup();
  await view.flush();
  view.fill("market", marketA);
  const resume = view.pause("GrantAccess");
  view.el("grant-form").fire("submit");
  await view.flush();
  view.session("admin_a");
  assert.equal(view.model().reply, null);
  await view.flush();
  resume();
  await view.flush();
  assert.equal(view.el("telegram-id").value, "");
  assert.equal(view.el("target").value, "seller");
  assert.deepEqual(view.rows().map((row) => row[0]), ["301"]);
  assert.doesNotMatch(view.el("notice").textContent, /304/);
  view.session(null);
  await view.flush();
  assert.equal(view.model().reply, null);
  assert.equal(view.model().accessRequest, null);
  assert.deepEqual(view.rows(), []);
});

test("a missing model echo times out without sending a mutation and retains input", async () => {
  const view = setup();
  await view.flush();
  view.fill("seller", sellerA);
  view.echo(false);
  view.el("grant-form").fire("submit");
  view.expire();
  await view.flush();
  assert.match(view.el("error").textContent, /ответ/i);
  assert.equal(view.el("username").value, "@pilot_user");
  assert.ok(!view.calls.some((call) => call.name === "GrantAccess"));
});

test("unknown write outcome keeps the form and does not claim that a write succeeded", async () => {
  const view = setup();
  await view.flush();
  view.fail("GrantAccess", null);
  view.fill("seller", sellerA);
  view.el("grant-form").fire("submit");
  await view.flush();
  assert.equal(view.el("issue").disabled, true);
  assert.equal(view.el("username").value, "@pilot_user");
  assert.doesNotMatch(view.el("error").textContent, /Untrusted transport detail/);
  view.fail("ListAccess", null);
  view.el("reload").fire("click");
  await view.flush();
  assert.doesNotMatch(view.el("error").textContent, /Запись подтверждена/);
  assert.equal(view.calls.filter((call) => call.name === "GrantAccess").length, 1);
});
