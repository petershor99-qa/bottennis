  var LOOK_COPY = {
    title: "Оформление профиля", frame: "Рамка", backdrop: "Фон", default: "По умолчанию",
    bronze: "Бронза", gold: "Золото", gym: "Спортзал", wood: "Паркет",
    bronzeGoal: "1 победа", goldGoal: "10 побед", gymGoal: "5 матчей", woodGoal: "20 матчей",
    shelf: "Витрина трофеев", hint: "Выбери до трёх достижений", pinned: "На витрине",
    save: "Сохранить", cancel: "Отмена", error: "Не удалось сохранить. Попробуй ещё раз."
  };

  function clubSheet(title) {
    var opener = document.activeElement;
    var wrap = el("div", "sheet-wrap club-overlay");
    var box = el("div", "sheet club-sheet");
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-label", title);
    var exit = el("button", "day-arrow", "×");
    exit.type = "button";
    exit.setAttribute("aria-label", "Закрыть");
    function close() {
      if (box.inert) return;
      wrap.remove();
      if (opener && opener.isConnected) opener.focus({ preventScroll: true });
      if (tg && tg.BackButton && currentRoute() === "player/" + viewerId) tg.BackButton.hide();
    }
    exit.addEventListener("click", close);
    wrap.addEventListener("click", function (e) { if (e.target === wrap) close(); });
    wrap.addEventListener("keydown", function (e) { if (e.key === "Escape") close(); });
    var head = el("div", "pair-top");
    head.appendChild(el("div", "sheet-title", title));
    head.appendChild(exit);
    box.appendChild(head);
    wrap.appendChild(box);
    document.body.appendChild(wrap);
    if (tg && tg.BackButton) tg.BackButton.show();
    exit.focus();
    return box;
  }

  function trophyButton(a, cls) {
    var b = el("button", cls);
    b.type = "button";
    var medal = el("div", "badge badge-sm " + badgeClass(a));
    medal.appendChild(useIcon(a.icon));
    b.appendChild(medal);
    b.appendChild(el("span", "", a.name));
    return b;
  }

  function showLook(hero, d, copy) {
    var look = d.look;
    if (!look) return;
    hero.classList.add("look-" + look.backdrop);
    hero.querySelector(".hero-top .avatar").classList.add("look-" + look.frame);
    if (look.trophies.length) {
      var shelf = el("div", "trophy-case");
      shelf.appendChild(el("div", "eyebrow", copy.shelf));
      var grid = el("div", "look-grid");
      look.trophies.forEach(function (a) {
        var b = trophyButton(a, "look-trophy");
        b.addEventListener("click", function () { achievementSheet(a); });
        grid.appendChild(b);
      });
      shelf.appendChild(grid);
      hero.appendChild(shelf);
    }
    if (!look.options) return;
    var edit = el("button", "button button-quiet look-edit", copy.title);
    edit.type = "button";
    edit.addEventListener("click", function () { editLook(d, copy); });
    hero.appendChild(edit);
  }

  function editLook(d, copy) {
    var look = d.look, opt = look.options;
    var draft = { frame: look.frame, backdrop: look.backdrop, trophies: look.trophies.map(function (a) { return a.id; }) };
    var box = clubSheet(copy.title);
    var preview = el("div");
    box.appendChild(preview);
    function paint() {
      preview.className = "look-preview look-" + draft.backdrop;
      preview.textContent = "";
      var face = avatar({ id: viewerId, initial: d.head.initial }, "lg");
      face.classList.add("look-" + draft.frame);
      preview.appendChild(face);
    }
    paint();
    function pick(field, keys, available) {
      box.appendChild(el("div", "name", copy[field]));
      var grid = el("div", "look-grid look-" + field);
      keys.forEach(function (key) {
        var b = el("button", "look-choice", copy[key]);
        b.type = "button";
        b.disabled = available.indexOf(key) < 0;
        if (b.disabled) b.appendChild(el("span", "sub", copy[key + "Goal"]));
        b.setAttribute("aria-pressed", draft[field] === key);
        b.addEventListener("click", function () {
          draft[field] = key;
          [].forEach.call(grid.children, function (x) { x.setAttribute("aria-pressed", x === b); });
          paint();
          haptic("select");
        });
        grid.appendChild(b);
      });
      box.appendChild(grid);
    }
    pick("frame", ["default", "bronze", "gold"], opt.frames);
    pick("backdrop", ["default", "gym", "wood"], opt.backdrops);
    var ids = draft.trophies;
    if (opt.badges.length) {
      box.appendChild(el("div", "name", copy.shelf));
      box.appendChild(el("p", "sub", copy.hint));
      var list = el("div", "look-grid look-badges");
      var update = function () {
        [].forEach.call(list.children, function (btn, index) {
          var chosen = ids.indexOf(opt.badges[index].id) >= 0;
          btn.setAttribute("aria-pressed", chosen);
          btn.disabled = !chosen && ids.length >= 3;
          btn.setAttribute("aria-label", opt.badges[index].name + (chosen ? " · " + copy.pinned : ""));
        });
      };
      opt.badges.forEach(function (a) {
        var b = trophyButton(a, "look-choice");
        b.addEventListener("click", function () {
          var i = ids.indexOf(a.id);
          if (i >= 0) ids.splice(i, 1); else if (ids.length < 3) ids.push(a.id);
          update();
          haptic("select");
        });
        list.appendChild(b);
      });
      update();
      box.appendChild(list);
    }
    var warn = el("div", "tone-loss");
    warn.setAttribute("role", "alert");
    var actions = el("div", "look-actions");
    var cancel = el("button", "button button-quiet", copy.cancel);
    var save = el("button", "button look-save", copy.save);
    cancel.type = save.type = "button";
    var close = box.querySelector(".day-arrow");
    cancel.addEventListener("click", function () { close.click(); });
    save.addEventListener("click", function () {
      box.inert = true;
      warn.textContent = "";
      post("profile/look", draft).then(function (saved) {
        box.inert = false;
        d.look = saved;
        delete apiCache["player/" + viewerId];
        if (box.isConnected) close.click();
        if (shell && shell.data === d && shell.hero.isConnected) {
          var holder = el("div");
          profileHero(holder, d, viewerId);
          var fresh = holder.firstChild;
          if (shell.hero.classList.contains("compact")) fresh.classList.add("compact");
          shell.hero.replaceWith(fresh);
          shell.hero = fresh;
        }
      }, function () {
        box.inert = false;
        save.focus({ preventScroll: true });
        warn.textContent = copy.error;
        warn.scrollIntoView({ block: "nearest" });
      });
    });
    actions.appendChild(cancel);
    actions.appendChild(save);
    box.appendChild(warn);
    box.appendChild(actions);
  }
