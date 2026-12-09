export default {
  session() {
    return appsmith.store.prilavokAdminSession;
  },

  async changeSession(accessToken) {
    if (accessToken === null) {
      await removeValue("prilavokAdminSession");
      await removeValue("prilavokAccessReply");
      return;
    }

    const token = typeof accessToken === "string" ? accessToken.trim() : "";
    if (!token || this.session()?.id) return;
    await storeValue("prilavokAdminSession", {
      id: Date.now() + "-" + Math.random(),
      accessToken: token,
    }, false);
  },

  isId(value, max = Number.MAX_SAFE_INTEGER) {
    return Number.isSafeInteger(value) && value >= 1 && value <= max;
  },

  parseId(value, max, label) {
    const raw = typeof value === "string" ? value.trim() : "";
    const id = Number(raw);
    if (!/^[0-9]+$/.test(raw) || !this.isId(id, max)) {
      throw { status: 422, message: label + " должен быть положительным целым числом в допустимом диапазоне." };
    }
    return id;
  },

  grantPayload(input) {
    const { telegramId, username, target, targetId } = input ?? {};
    if (target !== "seller" && target !== "market") {
      throw { status: 422, message: "Выберите продавца или рынок." };
    }
    const label = target === "seller" ? "ID продавца" : "ID рынка";
    const payload = {
      telegram_user_id: this.parseId(telegramId, 2 ** 52 - 1, "Telegram ID"),
      [target + "_id"]: this.parseId(targetId, Number.MAX_SAFE_INTEGER, label),
    };
    const rawSignature = typeof username === "string" ? username.trim() : "";
    const signature = rawSignature.replace(/^@/, "");
    if (rawSignature && !/^[!-?A-~]{1,32}$/.test(signature)) {
      throw { status: 422, message: "В подписи допустимо до 32 ASCII-символов без пробелов и @ внутри." };
    }
    if (signature) payload.username = signature;
    return payload;
  },

  async run(getQuery, params, accepted) {
    let body;
    let rejected = false;
    try {
      await getQuery().clear();
      body = await getQuery().run(params);
    } catch {
      rejected = true;
    }

    // Appsmith can replace the query object after execution.
    const query = getQuery();
    if (rejected) body = query.data;
    const status = Number.parseInt(query.responseMeta?.statusCode, 10) || null;
    if (!rejected && accepted.includes(status)) return { body, status };

    if (typeof body === "string") {
      try { body = JSON.parse(body); } catch { body = null; }
    }
    const { code, message } = body?.error?.error ?? body?.error ?? {};
    throw {
      status,
      code: typeof code === "string" ? code : null,
      message: typeof message === "string" && message
        ? message
        : "GreenMarket не вернул ожидаемый ответ. Обновите список перед повтором.",
    };
  },

  async labelTargets(items, sessionId) {
    const [sellerResult, marketResult] = await Promise.all([
      items.some((item) => item.seller_id != null)
        ? this.run(() => ListSellers, { sessionId }, [200]).catch(() => null)
        : null,
      items.some((item) => item.market_id != null)
        ? this.run(() => ListMarkets, { sessionId }, [200]).catch(() => null)
        : null,
    ]);
    const sellerRows = sellerResult?.body?.sellers;
    const marketRows = marketResult?.body?.markets;
    const sellers = new Map(Array.isArray(sellerRows) ? sellerRows.map((row) => [row.seller_id, row]) : []);
    const markets = new Map(Array.isArray(marketRows) ? marketRows.map((row) => [row.id, row]) : []);

    return items.map((item) => {
      const market = markets.get(item.market_id);
      const target = item.seller_id == null ? market : sellers.get(item.seller_id);
      const name = typeof target?.name === "string" ? target.name.trim() : "";
      if (!name) return item;
      const locality = typeof market?.address === "string" ? market.address.split(",", 1)[0].trim() : "";
      return { ...item, target_label: locality ? name + " (" + locality + ")" : name };
    });
  },

  async listRegistrationMarkets(sessionId) {
    const markets = [];
    let afterId = null;
    do {
      const suffix = "?limit=100" + (afterId === null ? "" : "&after_id=" + afterId);
      const { body } = await this.run(() => ListRegistrationMarkets, { sessionId, suffix }, [200]);
      const items = body?.items;
      const next = body?.next_after;
      if (!Array.isArray(items) || items.some((market) => !this.isId(market?.market_id) ||
          typeof market.market_name !== "string" || typeof market.market_address !== "string") ||
          (next !== null && (!this.isId(next) || next <= (afterId ?? 0) || next !== items.at(-1)?.market_id))) {
        throw { message: "GreenMarket не вернул список рынков. Обновите список." };
      }
      markets.push(...items);
      afterId = next;
    } while (afterId !== null);
    return markets;
  },

  async load(sessionId, afterId) {
    let suffix = "?limit=100";
    if (afterId !== null) {
      if (!this.isId(afterId)) throw { status: 422, message: "Обновите список с первой страницы." };
      suffix += "&after_id=" + afterId;
    }

    let role;
    try {
      const me = await this.run(() => AdminMe, { sessionId }, [200]);
      if (!this.isId(me.body?.admin_id)) throw { message: "GreenMarket не подтвердил роль администратора." };
      role = "global";
    } catch (error) {
      // At the pilot base, only a valid market administrator gets this 403 on /admin/me.
      if (error.status !== 403 || error.code !== "ADMIN_ACCESS_DENIED") throw error;
      role = "market";
    }

    const { body, status } = await this.run(() => ListAccess, { sessionId, suffix }, [200]);
    const items = body?.items;
    const nextAfter = body?.next_after;
    if (!Array.isArray(items) || (nextAfter !== null && !this.isId(nextAfter)) ||
        (nextAfter !== null && (nextAfter <= (afterId ?? 0) || nextAfter !== items.at(-1)?.grant_id))) {
      throw { message: "GreenMarket вернул некорректный список привязок." };
    }
    // Fail closed if the list conflicts with the role from the preceding check.
    if (role === "market" && items.some((item) => item?.market_id != null)) {
      throw { status: 403, message: "Полномочия изменились. Обновите список." };
    }
    const [labeledItems, registrationMarkets] = await Promise.all([
      role === "global" ? this.labelTargets(items, sessionId) : items,
      this.listRegistrationMarkets(sessionId).catch(() => null),
    ]);
    return { status, role, items: labeledItems, nextAfter, registrationMarkets };
  },

  async execute(request, sessionId) {
    if (request.kind === "load") return this.load(sessionId, request.afterId);
    if (request.kind === "register") {
      const input = request.input;
      const name = typeof input?.name === "string" ? input.name.trim() : "";
      if (!name || [...name].length > 200) throw { status: 422, message: "Введите имя продавца до 200 символов." };
      const payload = {
        name, market_id: this.parseId(input.marketId, Number.MAX_SAFE_INTEGER, "ID рынка"),
        request_id: input.requestId,
      };
      const { body, status } = await this.run(() => RegisterMarketSeller, { sessionId, payload }, [200]);
      if (!this.isId(body?.seller_id) || body?.market_id !== payload.market_id || body?.name !== name) {
        throw { message: "GreenMarket не подтвердил регистрацию. Повторите запрос." };
      }
      return { status, seller: body };
    }
    if (request.kind === "grant") {
      const payload = this.grantPayload(request.input);
      const { body, status } = await this.run(() => GrantAccess, { sessionId, payload }, [200, 201]);
      if (!this.isId(body?.grant_id)) throw { message: "GreenMarket не вернул ID привязки. Обновите список." };
      return { status, grantId: body.grant_id };
    }
    if (request.kind === "revoke" && this.isId(request.grantId)) {
      const { status } = await this.run(() => RevokeAccess, { sessionId, grantId: request.grantId }, [204]);
      return { status, grantId: request.grantId };
    }
    throw { status: 422, message: "Запрос привязки не распознан." };
  },

  async handleRequest() {
    const request = PrilavokScreen.model?.accessRequest;
    const session = this.session();
    if (!request?.id || !session?.id || request.sessionId !== session.id) return;
    if (appsmith.store.prilavokAccessReply?.id === request.id) return;

    const reply = { id: request.id, sessionId: session.id };
    try {
      if (typeof session.accessToken !== "string" || !session.accessToken.trim()) {
        throw { status: 401, message: "Откройте персональную сессию администратора GreenMarket." };
      }
      Object.assign(reply, await this.execute(request, session.id));
      reply.ok = true;
    } catch (error) {
      reply.ok = false;
      reply.status = Number.isInteger(error?.status) ? error.status : null;
      reply.code = error?.code ?? null;
      // Only failures deliberately shaped here or by GreenMarket are safe to display.
      reply.message = error && !(error instanceof Error) && typeof error.message === "string"
        ? error.message
        : "Выполнить запрос не удалось. Обновите список перед повтором.";
    }

    const current = this.session();
    if (current?.id === session.id && current.accessToken === session.accessToken &&
        PrilavokScreen.model?.accessRequest?.id === request.id) {
      await storeValue("prilavokAccessReply", reply, false);
    }
  },
};
