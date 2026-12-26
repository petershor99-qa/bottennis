  // ── Профиль ────────────────────────────────────────────────────────────────
  var PROFILE_TABS = [["", "Обзор"], ["matches", "Матчи"], ["achievements", "Ачивки"], ["style", "Стиль"]];

  function segmented(playerId, active, counts) {
    var seg = el("div", "segmented profile-tabs");
    PROFILE_TABS.forEach(function (t) {
      var b = el("button", "seg" + (t[0] === active ? " is-active" : ""), t[1]);
      b.type = "button";
      if (t[0] === "style" && counts && !counts.style) b.classList.add("is-dim");
      b.addEventListener("click", function () {
        // Каркас живёт между разделами, поэтому «текущий» берём из адреса,
        // а не из значения при создании переключателя.
        var target = "#/player/" + playerId + (t[0] ? "/" + t[0] : "");
        if (location.hash === target) return;
        haptic("select");
        location.replace(target);
      });
      seg.appendChild(b);
    });
    return seg;
  }

  function profileHero(c, d, playerId) {
    var h = d.head;
    // Карточка игрока (v2.177.0): полоса «стола» сверху, характеристики из радара
    var hero = el("div", "card hero player-card" + (h.rank && h.rank <= 3 ? " frame frame-" + h.rank : ""));

    var top = el("div", "hero-top");
    var face = avatar({ id: +playerId, initial: h.initial }, "xl");
    if (d.hot) {
      face.classList.add("is-hot");
      face.appendChild(icon("flame", "look-fire"));
    }
    top.appendChild(face);
    var who = el("div", "body");
    who.appendChild(el("div", "hero-name", h.name));
    who.appendChild(el("div", "sub", h.subtitle));
    if (h.photo_link) who.appendChild(photoLink(h.photo_link, playerId));
    top.appendChild(who);
    hero.appendChild(top);
    var line = el("div", "hero-rating");
    line.appendChild(ratingNumber("hero-value", h.rating, playerId));   // табло (v2.183.0)
    if (h.week) line.appendChild(el("span", "hero-week " + (h.week_up ? "tone-win" : "tone-loss"), h.week));
    hero.appendChild(line);
    if (h.days_streak) {
      // v2.192.0: игровых дней подряд (выходные серию не рвут)
      var streak = el("div", "hero-streak");
      streak.appendChild(icon("flame", "ico-inline"));
      streak.appendChild(document.createTextNode(h.days_streak));
      hero.appendChild(streak);
    }
    if (d.card) hero.appendChild(cardStats(d.card, playerId));

    showLook(hero, d, LOOK_COPY);
    if (h.photo_link && !d.empty) hero.appendChild(shareButton("profile", function () { return profileCardBlocks(d); }));
    c.appendChild(hero);
    if (String(playerId) === String(viewerId)) celebrateTitle(h);
  }

  function cardStats(card, playerId) {
    var wrap = clickable(el("div", "card-stats"), "player/" + playerId + "/style");
    card.stats.forEach(function (s, i) {
      var cell = el("div", "card-stat stagger");
      cell.style.animationDelay = (i * 50) + "ms";
      cell.title = s.name + (s.tier_hint ? ": " + s.tier_hint : "");
      // Цвет — относительно клуба (v2.180.0): серый — мало данных, золото — лучший
      cell.appendChild(el("span", "card-stat-value scoreboard" + (s.tier ? " tier tier-" + s.tier : ""), String(s.value)));
      cell.appendChild(el("span", "card-stat-name", s.short));
      wrap.appendChild(cell);
    });
    if (card.archetype) wrap.appendChild(el("div", "card-archetype", card.archetype));
    return wrap;
  }

  // Своё фото ставится в боте (v2.174.0). «Сменить», если фото уже есть
  // (своё или из Telegram), иначе «Поставить». v2.185.0: ссылка на чат с ботом
  // открывала чат под приложением — казалось, что кнопка не работает; теперь
  // бот сам присылает просьбу о фото, а приложение закрывается (как вызов).
  function photoLink(url, playerId) {
    var b = el("button", "hero-photo-link", "Поставить фото");
    b.type = "button";
    loadPhoto(+playerId, document.createElement("div")).then(function (u) { if (u) b.textContent = "Сменить фото"; });
    b.addEventListener("click", function () {
      if (b.disabled) return;
      haptic("impact");
      b.disabled = true;
      post("photo/open", {}).then(function () {
        if (!closeApp()) sheetOpen(null, "Фото — в чате с ботом", "Открой чат с ботом и пришли туда фото.", "");
      }, function (err) {
        sheetOpen(null, "Не получилось", err.message, "");
      }).then(function () { b.disabled = false; });
    });
    return b;
  }

  // Каркас профиля (шапка с графиком, переключатель разделов) строится один раз
  // на игрока; при смене раздела меняется только содержимое под переключателем.
  var shell = null;

  function buildShell(c, d, playerId) {
    var cols = twoCols(c, true);
    profileHero(cols.main, d, playerId);
    // Чужой профиль: «Вызвать на матч» сразу под карточкой, на любом разделе (v2.179.0)
    if (String(playerId) !== String(viewerId)) {
      if (d.versus) {
        var duel = el("button", "button duel-link", "Личные встречи");
        duel.type = "button";
        duel.addEventListener("click", function () { go("h2h/" + playerId); });
        cols.main.appendChild(duel);
      }
      cols.main.appendChild(challengeButton(playerId));
    }
    var seg = null;
    if (!d.empty) { seg = segmented(playerId, "", d.counts); cols.side.appendChild(seg); }
    var body = el("div", "tab-body");
    cols.side.appendChild(body);
    shell = { hero: cols.main.querySelector(".hero"), playerId: playerId, data: d, body: body, seg: seg };
  }

  function setSegment(tab) {
    if (!shell || !shell.seg) return;
    shell.hero.classList.toggle("compact", !!tab);
    var tabs = shell.seg.children;
    PROFILE_TABS.forEach(function (t, i) {
      tabs[i].classList.toggle("is-active", t[0] === tab);
      tabs[i].setAttribute("aria-pressed", String(t[0] === tab));
      if (t[0] === tab) shell.seg.style.setProperty("--tab-shift", (i * 125) + "%");
    });
  }

  function loadTab(tab, token) {
    var d = shell.data, id = shell.playerId, body = shell.body;
    body.textContent = "";
    if (d.empty) { emptyState(body, d.empty); return; }
    if (tab === "") { renderOverview(body, d, id); return; }
    body.appendChild(skeleton("body"));
    var jobs = tab === "matches" ? [api("player/" + id + "/history")] :
      tab === "achievements" ? [api("player/" + id + "/achievements")] :
        [api("player/" + id + "/radar"), api("player/" + id + "/activity")];
    Promise.all(jobs).then(function (r) {
      if (token !== renderToken) return;
      body.textContent = "";
      if (tab === "matches") renderMatchesTab(body, r[0]);
      else if (tab === "achievements") renderAchievementsTab(body, r[0], id === String(viewerId));
      else renderStyleTab(body, r[0], r[1]);
      restoreAfterLoad(currentNav.id);
    }, function (err) {
      if (token !== renderToken) return;
      body.textContent = "";
      emptyState(body, err.message, true, err);
    });
  }

  // «Сравнить с …» (v2.193.0): выбрать второго игрока — экран пары «A против B»;
  // выбрал себя — обычное «Ты против …». Список — из таблицы рейтинга (обычно в кэше).
  function comparePicker(playerId, name) {
    var old = document.querySelector(".sheet-wrap");
    if (old) old.remove();
    var wrap = el("div", "sheet-wrap");
    var sheet = el("div", "sheet quick-sheet");
    sheet.appendChild(el("div", "sheet-title", "С кем сравнить?"));
    sheet.appendChild(el("div", "quick-sub", name + " против…"));
    var list = el("ul", "list list-plain compare-list");
    sheet.appendChild(list);
    sheet.addEventListener("click", function (e) { e.stopPropagation(); });
    wrap.addEventListener("click", function () { wrap.remove(); });
    wrap.appendChild(sheet);
    document.body.appendChild(wrap);
    api("leaderboard").then(function (lb) {
      (lb.rows || []).forEach(function (r) {
        if (String(r.player_id) === String(playerId)) return;
        var own = String(r.player_id) === String(viewerId);
        var li = el("li", "row tap");
        li.setAttribute("role", "button");
        li.appendChild(avatar({ id: r.player_id, initial: r.name.charAt(0).toUpperCase() }, "md"));
        var b = el("div", "body");
        b.appendChild(el("div", "name", own ? "Ты" : r.name));
        b.appendChild(el("div", "sub", "#" + r.rank + " · " + r.rating));
        li.appendChild(b);
        li.addEventListener("click", function () {
          wrap.remove();
          go(own ? "h2h/" + playerId : "pair/" + playerId + "/" + r.player_id);
        });
        list.appendChild(li);
      });
    }, function (err) { list.appendChild(el("li", "row sub", err.message)); });
  }

  function renderOverview(c, d, playerId) {
    if (d.empty) { emptyState(c, d.empty); return; }
    var tiles = el("div", "tiles");
    d.tiles.forEach(function (t) {
      var tile = el("div", "tile" + (t.tone ? " tile-" + t.tone : ""));
      tile.appendChild(el("div", "tile-label", t.label));
      tile.appendChild(num("tile-value", t.value));
      if (t.sub) tile.appendChild(el("div", "tile-sub", t.sub));
      if (t.hint) {
        tile.classList.add("tap", "tile-hinted");
        tile.addEventListener("click", function () { sheetOpen(null, t.label, t.hint, ""); });
      }
      tiles.appendChild(tile);
    });
    c.appendChild(tiles);

    if (d.last10.length) {
      var f = clickable(el("div", "card last10"), "player/" + playerId + "/matches");
      var head = el("div", "pair-top");
      head.appendChild(el("span", "eyebrow", "Последние матчи"));
      var wins = d.last10.filter(function (x) { return x === "w"; }).length;
      head.appendChild(el("span", "eyebrow-meta", wins + " из " + d.last10.length + " — победы"));
      f.appendChild(head);
      f.appendChild(formStrip(d.last10, "strip-wide"));
      c.appendChild(f);
    }

    if (d.session) {
      var session = d.session;
      var recap = el("section", "card play-session");
      recap.appendChild(el("h2", "name", session.title));
      recap.appendChild(el("div", "sub", session.time));
      recap.appendChild(el("strong", "session-summary", session.summary));
      session.lines.forEach(function (line) { recap.appendChild(el("div", "session-line", line)); });
      var details = el("details", "session-details");
      details.appendChild(el("summary", "button button-quiet", session.button));
      var games = el("ul", "list");
      session.matches.forEach(function (m) { games.appendChild(matchRow(m, false)); });
      details.appendChild(games);
      recap.appendChild(details);
      c.appendChild(recap);
    }
    c.appendChild(trendCard(playerId, d.chart));

    // Прогноз на чужом профиле (v2.177.0): шанс сразу, без перехода в «Ты против …»
    if (d.forecast) {
      var fc = clickable(el("div", "card forecast"), "h2h/" + playerId);
      var ft = el("div", "pair-top");
      ft.appendChild(el("span", "eyebrow", "Твой шанс против него"));
      ft.appendChild(num("forecast-num", d.forecast.chance + "%"));
      fc.appendChild(ft);
      fc.appendChild(progressBar(d.forecast.chance / 100));
      var wl = el("div", "forecast-split");
      wl.appendChild(el("span", "tone-win", "Победа " + d.forecast.win));
      wl.appendChild(el("span", "tone-loss", "Поражение " + d.forecast.lose));
      fc.appendChild(wl);
      c.appendChild(fc);
    }

    if (d.versus) {
      var cmp = el("button", "button button-quiet");
      cmp.type = "button";
      cmp.appendChild(icon("users", "ico-btn"));
      cmp.appendChild(document.createTextNode("Сравнить с другим игроком"));
      cmp.addEventListener("click", function () { haptic("select"); comparePicker(playerId, d.head.name); });
      c.appendChild(cmp);
    }

    if (String(playerId) === String(viewerId)) {
      var mb = el("button", "button button-quiet month-btn");
      mb.type = "button";
      mb.appendChild(icon("sparkles", "ico-btn"));
      mb.appendChild(document.createTextNode("Твой месяц"));
      mb.addEventListener("click", function () { go("month"); });
      c.appendChild(mb);
    }
    if (d.personal) personalBlocks(c, d.personal, playerId);
    if (String(playerId) === String(viewerId)) markRecordsSeen();

    if (d.goals.length) {
      var g = section("Цели");
      d.goals.forEach(function (it) { g.list.appendChild(itemRow(it)); });
      c.appendChild(g);
    }
    d.blocks.forEach(function (b) {
      var s = section(b.title);
      b.items.forEach(function (it) { s.list.appendChild(itemRow(it)); });
      // «Положение» — две-три короткие строки, остальное (с кем играю, рейтинг в цифрах,
      // привычки) — длинные списки: свёрнуты, раскрываются по заголовку (v2.212.0)
      if (b.title !== "Положение") foldSection(s, b.title);
      c.appendChild(s);
    });
    // Своя настройка автосводок — ссылка внизу своего профиля (v2.212.0)
    if (String(playerId) === String(viewerId)) {
      var ns = section();
      var nrow = clickable(el("li", "row"), "notifications");
      var nbody = el("div", "body");
      nbody.appendChild(el("div", "name", "Рассылки"));
      nbody.appendChild(el("div", "sub", "Какие автосводки присылать"));
      nrow.appendChild(nbody);
      nrow.appendChild(icon("chevron", "ico-lead"));
      ns.list.appendChild(nrow);
      c.appendChild(ns);
    }
  }

  // Название из одного длинного слова («Прошаренный», «Дьюсмейкер») в клетке на 4 значка не
  // помещалось и переносилось по одной букве — шрифт чуть меньше по длине самого длинного слова (v2.212.0)
  function badgeNameSize(name) {
    var longest = String(name).split(/\s+/).reduce(function (m, w) { return Math.max(m, w.length); }, 0);
    return longest >= 11 ? " is-xlong" : (longest >= 9 ? " is-long" : "");
  }

  // Заголовок блока превращается в кнопку «раскрыть / свернуть»
  var unfolded = {};
  function foldSection(s, title) {
    var head = s.querySelector(".group-title");
    if (!head) return;
    s.classList.add("is-fold");
    if (!unfolded[title]) s.classList.add("is-folded");
    head.setAttribute("role", "button");
    head.setAttribute("tabindex", "0");
    head.setAttribute("aria-expanded", unfolded[title] ? "true" : "false");
    head.appendChild(icon("chevron", "ico-fold"));
    function toggle() {
      var folded = s.classList.toggle("is-folded");
      unfolded[title] = !folded;
      head.setAttribute("aria-expanded", folded ? "false" : "true");
      haptic("select");
    }
    head.addEventListener("click", toggle);
    head.addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
    });
  }

  // Личные рекорды, коронный счёт, главный соперник (v2.177.0)
  function personalBlocks(c, p, playerId) {
    var own = String(playerId) === String(viewerId);
    function rivalCard(r, title) {
      var card = clickable(el("div", "card rival"), own ? "h2h/" + r.id : "player/" + r.id);
      card.appendChild(avatar(r, "md"));
      var b = el("div", "body");
      b.appendChild(el("div", "eyebrow", title));
      b.appendChild(el("div", "name", r.name));
      b.appendChild(el("div", "sub", r.meetings + " · последняя " + r.last));
      card.appendChild(b);
      card.appendChild(num("rival-score" + (r.tone ? " tone-" + r.tone : ""), r.score));
      c.appendChild(card);
    }
    var same = p.difficult && p.rival && p.rival.id === p.difficult.id;
    if (p.rival) rivalCard(p.rival, same ? "Главный соперник · Неудобный соперник" : "Главный соперник");
    if (own && p.difficult && !same) rivalCard(p.difficult, "Неудобный соперник");
    if (p.bests.length) {
      var s = section("Личные рекорды");
      p.bests.forEach(function (it) {
        var li = el("li", "row row-pair");
        var lb = el("div", "label", it.label);
        li.appendChild(lb);
        li.appendChild(el("div", "value", it.value));
        if (it.date) li.appendChild(el("div", "sub sub-wide", "с " + it.date));
        s.list.appendChild(li);
      });
      c.appendChild(s);
    }
    if (p.best_day) {
      // v2.201.0: «Лучший день» — по нажатию итоги того дня
      var bd = p.best_day;
      var day = clickable(el("div", "card best-day"), "summary/day/" + bd.ymd);
      var bb = el("div", "body");
      bb.appendChild(el("div", "eyebrow", "Лучший день"));
      bb.appendChild(el("div", "name", bd.date));
      bb.appendChild(el("div", "sub", bd.note));
      day.appendChild(bb);
      day.appendChild(num("best-day-delta tone-win", bd.delta));
      c.appendChild(day);
    }
    if (p.signature) {
      var sg = p.signature;
      var tiles = el("div", "tiles signature");
      if (sg.score) {
        var t1 = el("div", "tile");
        t1.appendChild(el("div", "tile-label", "Коронный счёт"));
        t1.appendChild(el("div", "tile-value scoreboard", sg.score));
        t1.appendChild(el("div", "tile-sub", sg.times));
        tiles.appendChild(t1);
      }
      var t2 = el("div", "tile");
      t2.appendChild(el("div", "tile-label", "Партии на дьюсе"));
      t2.appendChild(num("tile-value", sg.deuce));
      t2.appendChild(el("div", "tile-sub", "из " + sg.sets));
      tiles.appendChild(t2);
      c.appendChild(tiles);
    }
  }

  // График рейтинга с периодами и сравнением (v2.168.0): ось — даты, поэтому
  // ряды двух игроков сравнимы. Данные — полный ряд /api/player/{id}/chart.
  var TREND_PERIODS = [[30, "30 дней"], [90, "90 дней"], [0, "Всё"]];

  function trendCutoff(days) {
    return days ? new Date(Date.now() + 10800000 - (days - 1) * 864e5).toISOString().slice(0, 10) : "";
  }

  function trendSvg(series, days) {
    var W = 320, H = 150, L = 4, R = 4, T = 10, B = 18;
    var cutoff = trendCutoff(days);
    var lines = series.map(function (s) {
      return s.points.filter(function (p) { return p.d >= cutoff; });
    });
    var all = [].concat.apply([], lines);
    if (all.length < 2) return el("p", "state", "За этот период мало матчей для графика.");
    var t0 = Math.min.apply(null, all.map(function (p) { return Date.parse(p.d); }));
    var t1 = Math.max.apply(null, all.map(function (p) { return Date.parse(p.d); })) || t0 + 1;
    var lo = Math.min.apply(null, all.map(function (p) { return p.v; })) - 8;
    var hi = Math.max.apply(null, all.map(function (p) { return p.v; })) + 8;
    function x(p) { return L + (W - L - R) * (t1 === t0 ? 0.5 : (Date.parse(p.d) - t0) / (t1 - t0)); }
    function y(v) { return T + (H - T - B) * (1 - (v - lo) / (hi - lo)); }
    var s = svg("svg", { "class": "chart", viewBox: "0 0 " + W + " " + H, role: "img" });
    lines.forEach(function (pts, i) {
      if (pts.length < 1) return;
      var line = svg("polyline", { "class": "chart-line" + (i ? " chart-line-them" : ""), pathLength: "1",
        points: pts.map(function (p) { return x(p).toFixed(1) + "," + y(p.v).toFixed(1); }).join(" ") });
      s.appendChild(line);
      var last = pts[pts.length - 1];
      s.appendChild(svg("circle", { "class": "chart-dot" + (i ? " chart-dot-them" : ""), cx: x(last), cy: y(last.v), r: 3.5 }));
    });
    var a = svg("text", { "class": "chart-label", x: L, y: H - 3 });
    a.textContent = new Date(t0).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
    var b = svg("text", { "class": "chart-label", x: W - R, y: H - 3, "text-anchor": "end" });
    b.textContent = new Date(t1).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
    s.appendChild(a);
    s.appendChild(b);
    return s;
  }

  function trendCard(playerId, overview) {
    var card = el("div", "card trend");
    var head = el("div", "pair-top");
    head.appendChild(el("span", "eyebrow", "Динамика рейтинга"));
    card.appendChild(head);
    var chips = el("div", "chips chips-pick");
    var area = el("div", "trend-area");
    var keyRow = el("div", "legend trend-key");
    var cmpRow = el("div", "chips chips-pick trend-compare");
    card.appendChild(chips);
    card.appendChild(area);
    card.appendChild(keyRow);
    card.appendChild(cmpRow);
    var saved = viewState();
    var state = { days: saved.trendDays === undefined ? 90 : saved.trendDays, other: null, mine: null, theirs: null };

    function draw() {
      area.textContent = "";
      if (!state.mine) { area.appendChild(skeleton("body")); return; }
      var series = [state.mine].concat(state.theirs ? [state.theirs] : []);
      var points = state.mine.points;
      var cutoff = trendCutoff(state.days);
      var visible = points.filter(function (p) { return p.d >= cutoff; });
      if (series.length === 1 && visible.length > 1) {
        var start = points.length - visible.length;
        var offset = overview ? points.length - overview.values.length : 0;
        var marks = ((overview && overview.marks) || []).map(function (m) {
          return { i: m.i + offset - start, kind: m.kind, texts: m.texts };
        });
        var values = visible.map(function (p) { return p.v; });
        area.appendChild(ratingChart({
          values: values, labels: visible.map(function (p) { return p.d.split("-").reverse().join("."); }),
          reference: 1000, min: Math.min.apply(null, values), max: Math.max.apply(null, values), marks: marks
        }));
      } else area.appendChild(trendSvg(series, state.days));
      var changes = {};
      visible.forEach(function (p) { changes[p.d] = (changes[p.d] || 0) + (p.delta || 0); });
      var days = Object.keys(changes).sort(function (a, b) { return changes[a] - changes[b]; });
      if (days.length > 1 && Math.round(changes[days[0]] * 10) !== Math.round(changes[days[days.length - 1]] * 10)) {
        [days[days.length - 1], days[0]].forEach(function (date, index) {
          var delta = changes[date];
          var link = clickable(el("div", "pair-top trend-day"), "summary/day/" + date.replace(/-/g, ""));
          link.appendChild(el("span", "sub", (index ? "Худший день" : "Лучший день") + " · " + date.slice(5).split("-").reverse().join(".")));
          link.appendChild(el("span", "value", (delta > 0 ? "+" : "") + delta.toFixed(1)));
          area.appendChild(link);
        });
      }
      keyRow.textContent = "";
      series.forEach(function (sr, i) {
        var k = el("span", "legend-item");
        k.appendChild(el("i", "swatch " + (i ? "swatch-them" : "swatch-me")));
        k.appendChild(document.createTextNode(sr.name));
        keyRow.appendChild(k);
      });
    }

    TREND_PERIODS.forEach(function (p) {
      var b = el("button", "chip chip-btn" + (p[0] === state.days ? " is-active" : ""), p[1]);
      b.type = "button";
      b.addEventListener("click", function () {
        saved.trendDays = state.days = p[0];
        [].forEach.call(chips.children, function (x) { x.classList.remove("is-active"); });
        b.classList.add("is-active");
        haptic("select");
        draw();
      });
      chips.appendChild(b);
    });

    api("player/" + playerId + "/chart").then(function (d) { state.mine = d; draw(); },
      function () { area.textContent = ""; if (overview) area.appendChild(ratingChart(overview)); });
    api("leaderboard").then(function (lb) {
      cmpRow.appendChild(el("span", "trend-compare-label", "Сравнить:"));
      lb.rows.forEach(function (row) {
        if (String(row.player_id) === String(playerId)) return;
        var b = el("button", "chip chip-btn", row.name);
        b.type = "button";
        b.addEventListener("click", function () {
          var on = state.other !== row.player_id;
          [].forEach.call(cmpRow.querySelectorAll(".chip-btn"), function (x) { x.classList.remove("is-active"); });
          haptic("select");
          if (!on) { state.other = null; state.theirs = null; draw(); return; }
          b.classList.add("is-active");
          state.other = row.player_id;
          api("player/" + row.player_id + "/chart").then(function (d) {
            if (state.other === row.player_id) { state.theirs = d; draw(); }
          });
        });
        cmpRow.appendChild(b);
      });
    }, function () {});
    draw();
    return card;
  }

  // Вкладка «Матчи» (v2.176.0): «Против каждого» и история с фильтром по
  // сопернику и периоду. Тап по строке таблицы — фильтр по этому сопернику.
  var PERIOD_FILTERS = [[0, "Всё время"], [30, "30 дней"], [7, "7 дней"]];

  function filterMatches(matches, opponentId, days, todayIso) {
    var since = "";
    if (days) {
      var t = new Date(todayIso + "T00:00:00Z");
      t.setUTCDate(t.getUTCDate() - (days - 1));
      since = t.toISOString().slice(0, 10);
    }
    return matches.filter(function (m) {
      return (!opponentId || m.opponent_id === opponentId) && (!since || (m.iso || "") >= since);
    });
  }

  function recordLine(list) {
    var w = 0, l = 0, dr = 0;
    list.forEach(function (m) { if (m.result === "w") w++; else if (m.result === "l") l++; else dr++; });
    return list.length + " " + pluralWord(list.length, "матч", "матча", "матчей") + " · " + w + "–" + l + (dr ? "–" + dr : "");
  }

  function pluralWord(n, one, few, many) {
    var m10 = n % 10, m100 = n % 100;
    if (m100 >= 11 && m100 <= 14) return many;
    return m10 === 1 ? one : m10 >= 2 && m10 <= 4 ? few : many;
  }

  function mskTodayIso() {
    return new Date(Date.now() + 3 * 3600 * 1000).toISOString().slice(0, 10);
  }

  function renderMatchesTab(body, d) {
    if (d.empty) { emptyState(body, d.empty); return; }
    var saved = viewState();
    var state = saved.historyFilter || (saved.historyFilter = { opponent: 0, days: 0 });
    var listWrap = el("div");

    if (d.versus && d.versus.length) {
      var vs = section("Против каждого");
      d.versus.forEach(function (r) {
        var li = el("li", "row tap versus-row-item");
        li.setAttribute("role", "button");
        li.tabIndex = 0;
        li.appendChild(avatar(r, "sm"));
        var b = el("div", "body");
        b.appendChild(el("div", "name", r.name));
        b.appendChild(el("div", "sub", r.score + " · последняя " + r.last));
        li.appendChild(b);
        li.appendChild(el("span", "value" + (r.tone ? " tone-" + r.tone : ""), r.rate));
        li.addEventListener("click", function () {
          haptic("select");
          state.opponent = state.opponent === r.id ? 0 : r.id;
          draw();
          listWrap.scrollIntoView({ behavior: "smooth", block: "start" });
        });
        vs.list.appendChild(li);
      });
      body.appendChild(vs);
    }

    var filters = el("div", "filters");
    var opp = el("div", "chips");
    var per = el("div", "chips");
    filters.appendChild(opp);
    filters.appendChild(per);
    body.appendChild(filters);
    body.appendChild(listWrap);

    function chip(text, active, onPick) {
      var b = el("button", "chip chip-btn" + (active ? " is-active" : ""), text);
      b.type = "button";
      b.addEventListener("click", function () { haptic("select"); onPick(); draw(); });
      return b;
    }

    function draw() {
      opp.textContent = "";
      opp.appendChild(chip("Все", !state.opponent, function () { state.opponent = 0; }));
      (d.versus || []).forEach(function (r) {
        opp.appendChild(chip(r.name, state.opponent === r.id, function () { state.opponent = r.id; }));
      });
      per.textContent = "";
      PERIOD_FILTERS.forEach(function (p) {
        per.appendChild(chip(p[1], state.days === p[0], function () { state.days = p[0]; }));
      });
      var shown = filterMatches(d.matches, state.opponent, state.days, mskTodayIso());
      listWrap.textContent = "";
      var s = section();
      var head = el("div", "group-head");
      head.appendChild(el("h2", "group-title", "История"));
      head.appendChild(el("span", "group-count", shown.length ? recordLine(shown) : ""));
      s.insertBefore(head, s.list);
      if (!shown.length) s.list.appendChild(el("li", "row sub", "Матчей с таким фильтром нет."));
      var key = state.opponent + "/" + state.days;
      var chunks = state.chunks || (state.chunks = {});
      appendInChunks(s.list, shown, function (m) { return matchRow(m, !!state.opponent); }, LIST_STEP, chunks, key);
      listWrap.appendChild(s);
    }
    draw();
  }

  function badgeClass(a) {
    if (!a.earned) return a.hidden ? "badge-hidden" : "badge-locked";
    return a.tier ? "badge-" + a.tier : "badge-earned";
  }

  function sheetOpen(badgeNode, title, text, meta) {
    var old = document.querySelector(".sheet-wrap");
    if (old) old.remove();
    var wrap = el("div", "sheet-wrap");
    var sheet = el("div", "sheet");
    if (badgeNode) sheet.appendChild(badgeNode);
    sheet.appendChild(el("div", "sheet-title", title));
    sheet.appendChild(el("div", "sheet-text", text));
    if (meta) sheet.appendChild(el("div", "sheet-meta", meta));
    wrap.appendChild(sheet);
    wrap.addEventListener("click", function () { wrap.remove(); });
    document.body.appendChild(wrap);
    haptic("impact");
  }

  function achievementSheet(a) {
    var badge = el("div", "badge badge-lg " + badgeClass(a));
    if (a.hidden) badge.appendChild(el("span", "badge-q", "?"));
    else badge.appendChild(useIcon(a.icon || "trophy"));
    var tierWord = { bronze: "бронза", silver: "серебро", gold: "золото" }[a.tier];
    var meta = [a.earned ? "Получено" + (a.date ? " " + a.date : "") : "Ещё не получено", tierWord, a.rarity]
      .filter(Boolean).join(" · ");
    sheetOpen(badge, a.name, a.desc, meta);
  }

  // Новые ачивки светятся один раз (v2.169.0): какие уже видел — помнит память
  // устройства. Первый визит ничего не подсвечивает — иначе засветилось бы всё.
  var SEEN_KEY = "seen_achievements_v1";

  function glowNew(body, earnedIds) {
    storageGet(SEEN_KEY, function (raw) {
      if (raw === undefined) return;
      var seen = null;
      try { seen = JSON.parse(raw || "null"); } catch (e) { seen = null; }
      if (Array.isArray(seen)) {
        var fresh = [];
        [].forEach.call(body.querySelectorAll(".badge-cell[data-id]"), function (cell) {
          if (seen.indexOf(cell.getAttribute("data-id")) < 0) { cell.classList.add("is-new"); fresh.push(cell); }
        });
        // v2.182.0: новая ачивка «вылетает», над первой — конфетти
        if (fresh.length) {
          fresh[0].scrollIntoView({ block: "center", behavior: reduceMotion ? "auto" : "smooth" });
          setTimeout(function () { confetti(fresh[0].querySelector(".badge") || fresh[0]); }, 450);
          try { if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success"); } catch (e) { /* нет вибрации */ }
        }
      }
      storageSet(SEEN_KEY, JSON.stringify(earnedIds.slice().sort()));
      setTimeout(function () { checkMeDot(null); }, 50);
    });
  }

  function renderAchievementsTab(body, d, own) {
    body.appendChild(el("p", "footnote footnote-top", "Получено " + d.count + ". Нажмите на значок, чтобы прочитать условие."));
    var saved = viewState();
    var filter = saved.badges || (saved.badges = { query: "", kind: 0, expanded: {} });
    var search = el("input", "badge-search");
    search.type = "search";
    search.placeholder = "Найти достижение";
    search.setAttribute("aria-label", search.placeholder);
    search.value = filter.query;
    var picks = el("div", "badge-picks");
    ["Все", "Получено", "В процессе", "Редкие"].forEach(function (name, index) {
      var pick = el("button", "chip chip-btn", name);
      pick.type = "button";
      pick.addEventListener("click", function () { filter.kind = index; update(); });
      picks.appendChild(pick);
    });
    search.addEventListener("input", function () { filter.query = search.value; update(); });
    body.appendChild(search);
    body.appendChild(picks);
    var results = el("div");
    body.appendChild(results);
    function update() {
      [].forEach.call(picks.children, function (pick, i) {
        pick.classList.toggle("is-active", filter.kind === i);
        pick.setAttribute("aria-pressed", String(filter.kind === i));
      });
      paintBadges(results, d, filter);
    }
    update();
    if (own) {
      var ids = [];
      d.categories.forEach(function (cat) {
        cat.items.forEach(function (a) { if (a.earned && a.id) ids.push(a.id); });
      });
      glowNew(body, ids);
    }
  }

  function paintBadges(body, d, filter) {
    body.textContent = "";
    var query = filter.query.trim().toLowerCase();
    var filtered = !!(query || filter.kind);
    if (!filtered && d.nearest && d.nearest.length) {
      var near = section("Ближе всего");
      d.nearest.forEach(function (n) {
        var li = el("li", "row");
        var badge = el("div", "badge badge-sm " + (n.tier ? "badge-" + n.tier : "badge-earned"));
        badge.appendChild(useIcon(n.icon));
        li.appendChild(badge);
        var b = el("div", "body");
        var top = el("div", "pair-top");
        top.appendChild(el("span", "name", n.name));
        top.appendChild(el("span", "value", n.value));
        b.appendChild(top);
        b.appendChild(el("div", "sub", n.desc));
        b.appendChild(progressBar(n.progress));
        li.appendChild(b);
        near.list.appendChild(li);
      });
      body.appendChild(near);
    }
    d.categories.forEach(function (cat, ci) {
      var wrap = el("section", "group");
      var t = el("div", "group-head");
      t.appendChild(el("h2", "group-title", cat.title));
      t.appendChild(el("span", "group-count", cat.value));
      wrap.appendChild(t);
      if (cat.complete) wrap.appendChild(el("div", "look-complete", "Категория собрана"));
      var grid = el("div", "badges");
      function badgeCell(a) {
        var cell = el("button", "badge-cell");
        cell.type = "button";
        if (a.earned && a.id) cell.setAttribute("data-id", a.id);
        var badge = el("div", "badge " + badgeClass(a));
        if (a.hidden) badge.appendChild(el("span", "badge-q", "?"));
        else badge.appendChild(useIcon(a.icon || "trophy"));
        cell.appendChild(badge);
        cell.appendChild(el("span", "badge-name" + badgeNameSize(a.name), a.name));
        cell.addEventListener("click", function () { achievementSheet(a); });
        return cell;
      }
      // Полученные — все, закрытых показываем ближайшие три, остальное и скрытые
      // сворачиваем: стена из замков ничего не говорит.
      var items = cat.items.filter(function (a) {
        if (a.hidden) return !filtered;
        if (query && a.name.toLowerCase().indexOf(query) === -1) return false;
        return [true, a.earned, !a.earned, a.rare][filter.kind];
      });
      if (!items.length) return;
      var earned = items.filter(function (a) { return a.earned; });
      var open = items.filter(function (a) { return !a.earned && !a.hidden; });
      var hidden = items.filter(function (a) { return a.hidden; });
      var full = filtered || filter.expanded[ci];
      var shown = full ? items : earned.concat(open.slice(0, 3));
      var folded = full ? [] : open.slice(3).concat(hidden);
      if (filtered) t.lastChild.textContent = String(items.length);
      shown.forEach(function (a) { grid.appendChild(badgeCell(a)); });
      wrap.appendChild(grid);
      if (folded.length) {
        var more = el("button", "more", "Показать остальные (" + folded.length + ")");
        more.type = "button";
        more.addEventListener("click", function () {
          filter.expanded[ci] = true;
          folded.forEach(function (a) { grid.appendChild(badgeCell(a)); });
          more.remove();
        });
        wrap.appendChild(more);
      }
      body.appendChild(wrap);
    });
    if (!body.firstChild) {
      body.appendChild(el("p", "state", "Ничего не найдено"));
      var reset = el("button", "button button-quiet", "Сбросить фильтры");
      reset.type = "button";
      reset.addEventListener("click", function () {
        var input = body.parentNode.querySelector(".badge-search");
        filter.kind = 0;
        input.value = "";
        input.dispatchEvent(new Event("input"));
        input.focus();
      });
      body.appendChild(reset);
    }
  }

  function legend(activity) {
    var lg = el("div", "legend");
    activity.legend.forEach(function (label, i) {
      var item = el("span", "legend-item");
      item.appendChild(el("i", "swatch heat-" + i));
      item.appendChild(document.createTextNode(label));
      lg.appendChild(item);
    });
    lg.appendChild(el("span", "legend-total", activity.total));
    return lg;
  }

  function renderStyleTab(body, radar, activity) {
    if (radar.empty) {
      emptyState(body, radar.empty);
    } else {
      var card = el("div", "card");
      card.appendChild(radarChart(radar.axes));
      if (radar.archetype) {
        card.appendChild(el("div", "eyebrow", "Архетип"));
        card.appendChild(el("div", "hero-name", radar.archetype));
        if (radar.description) card.appendChild(el("p", "feature-reason", radar.description));
        if (radar.hint) card.appendChild(el("p", "feature-reason", radar.hint));
      }
      body.appendChild(card);
      var axes = section("Оси стиля");
      radar.axes.forEach(function (ax) {
        var row = itemRow({ label: ax.name, value: ax.value + "%", note: ax.hint, progress: ax.value / 100 });
        // v2.180.0: цвет и пояснение «на фоне клуба»
        if (ax.tier) {
          var v = row.querySelector(".value");
          if (v) v.className += " tier tier-" + ax.tier;
          var body = row.querySelector(".body");
          if (body && ax.tier_hint) body.insertBefore(el("div", "tier-note tier-" + ax.tier, ax.tier_hint), body.children[1] || null);
        }
        axes.list.appendChild(row);
      });
      body.appendChild(axes);
      if (radar.narrative) body.appendChild(el("p", "footnote", radar.narrative));
    }
    var act = section("Активность · " + activity.period);
    var li = el("li", "row row-chart");
    li.appendChild(heatmap(activity.days));
    act.list.appendChild(li);
    body.appendChild(act);
    body.appendChild(legend(activity));
  }
