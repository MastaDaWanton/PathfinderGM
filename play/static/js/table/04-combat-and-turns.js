// The play table, part 04 of 6 (combat and turns). Split out of
// play/templates/play/table.html on 2026-09-25, in the order it ran; the six
// files are classic scripts, loaded in that order, sharing one global scope.
// --- the combat turn builder ---------------------------------------------------------
// One turn, built then committed: the server runs the ops in order through the same
// engine path as a spoken turn, and the NPCs answer through the machinery that already
// existed. Buttons for the mechanical; the say box for everything else.
const COMBAT = { target: null, move: null, standard: null, swift: null, frees: [],
                 order: [],                  // the staged steps' keys, as Commit posts them
                 aim: null, picked: null,    // aim: a flask waiting for its square
                 moveact: null,              // a move action that is not a walk (Improved Feint)
                 opts: new Set(),            // the options toggled on (`attacks.options`)
                 off: "" };                  // the off hand's weapon for a full attack

// --- the Declare section (lane D, then combat bar round 2, 2026-11-22) ----------------------
// The owner, 2026-11-22: "the combat bar should have a section for feats like power attack
// or cleave that must be declared to be used." Every option comes from the server
// (`attacks.options`, play/views.py `_attack_options`), which reads the engine's own list
// (ATTACK_CHOICES through `Actor.can_choose`) and the book's actions open to anyone: no
// option, name or number is written here. Each says what it does in the engine's numbers
// ("−3 to hit, +6 damage") and, when the planned action cannot carry it, is greyed with
// the engine's own refusal (`Engine._attack_choice_refusal`), said on a press.
//   `swing`  rides every blow staged (Power Attack, Fight defensively) — a toggle;
//   `full`   changes what Full attack is made of (Rapid Shot, a flurry) — a toggle;
//   `strike` is one blow of its own (Vital Strike, Cleave) — stages the action;
//   `act`    is a whole action (Total defense, Feint, entering a style) — stages it;
//   `move`   rides the move (Tumble) — a toggle.
function attackOptions() { return ((STATE && STATE.attacks) || {}).options || []; }

function optionById(id) { return attackOptions().find(o => o.id === id); }

const DECL_GROUPS = { swing: "blow", full: "blow", strike: "act", act: "act", move: "move" };

// The planned action's shape, as the engine's refusal reads it: one blow or a full attack.
function plannedShape() {
  const k = COMBAT.standard && COMBAT.standard.kind;
  return k === "full" ? "full" : k ? "strike" : "";
}

// Why this option cannot ride `shape` (the planned action's when not named), or "". With
// nothing planned it is grey only when the engine refuses it every way.
function optionRefusal(o, shape = plannedShape()) {
  if (o.why) return o.why;
  // The surprise round (impl2/surprise, `scene.surprise_round`): one standard or move
  // action, so an option that is a full attack cannot be declared, as Full attack is not.
  if (o.shape === "full" && STATE && STATE.scene && STATE.scene.surprise_round) {
    return "Surprise round: one standard or move action. A full attack takes the whole round.";
  }
  const r = o.refuse || {};
  if (shape) return r[shape] || "";
  return r.strike && r.full ? r.strike : "";
}

function ridesBlow(o, full) {
  return COMBAT.opts.has(o.id) && (o.shape === "swing" || (full && o.shape === "full"))
    && !optionRefusal(o, full ? "full" : "strike");
}

function optionParams(full) {
  const out = {};
  for (const o of attackOptions()) if (ridesBlow(o, full)) out[o.id] = true;
  return out;
}

function optionNote(full) {
  const on = attackOptions().filter(o => ridesBlow(o, full));
  return on.length ? ` (${on.map(o => o.name).join(", ")})` : "";
}

// What the toggled options add to a roll with this weapon, as [[name, n]] — the engine's
// difference (`bonus`), so a full attack's slots and the board's readout show the number
// the dice popup will. Lane D's slots left them out (−3 for Power Attack was missing).
function declaredTerms(weapon, full = plannedShape() === "full") {
  return attackOptions().filter(o => o.shape === "swing" && ridesBlow(o, full))
    .map(o => [o.name, (o.bonus || {})[weapon] || 0]).filter(([, n]) => n);
}

function declaredBonus(weapon, full) {
  return declaredTerms(weapon, full).reduce((sum, [, n]) => sum + n, 0);
}

// A staged blow follows the toggles: its params and its label are rebuilt from them, so
// the plan never says one thing and posts another.
function restage() {
  const st = COMBAT.standard;
  if (!st || !st.kind) return;
  const full = st.kind === "full";
  for (const a of st.actions || []) {
    if (a.op !== "attack") continue;
    for (const o of attackOptions()) if (o.shape === "swing" || o.shape === "full") delete a.params[o.id];
    Object.assign(a.params, optionParams(full));
  }
  st.label = st.base + optionNote(full);
}

function renderOptions() {
  const box = $("#cb-declared");
  if (!box) return;
  const opts = attackOptions();
  for (const id of [...COMBAT.opts]) if (!opts.some(o => o.id === id)) COMBAT.opts.delete(id);
  box.hidden = !opts.length;
  renderDeclDoor(opts);
  // The rows are redrawn on every press; the pressed option keeps the focus, so a keyboard
  // player toggling inside the popover is not dropped back to the page.
  const had = box.contains(document.activeElement) && document.activeElement.dataset.cbopt;
  for (const g of box.querySelectorAll("[data-group]")) {
    const mine = opts.filter(o => DECL_GROUPS[o.shape] === g.dataset.group);
    g.hidden = !mine.length;
    g.querySelector(".cb-decl-btns").innerHTML = mine.map(o => {
      const no = optionRefusal(o);
      const toggle = o.shape !== "strike" && o.shape !== "act";
      return `<button type="button" class="v2-btn is-small" data-cbopt="${esc(o.id)}"${
        toggle ? ` aria-pressed="${COMBAT.opts.has(o.id)}"` : ""}${
        no ? ` aria-disabled="true"` : ""} title="${esc(no || o.text)}">${esc(o.name)}${
        o.says ? `<small> ${esc(o.says)}</small>` : ""}</button>`;
    }).join("");
  }
  const back = had && box.querySelector(`[data-cbopt="${CSS.escape(had)}"]`);
  if (back) back.focus({ preventScroll: true });
}

// The Declare door (2026-11-26, the owner: "put the combat declare section inside a button
// as well"). Drawn only when there is something behind it, and while it is shut it names
// what is declared: a toggle rides every blow staged (Fight defensively's −4), so it must
// show without opening anything (ChatGPT's tools menu shows the chosen tool on the bar;
// NWN lit the quickslot of an active combat mode; docs/research/2026-11-26-ui-declare-door.md).
// An option that stages its own action (Charge, Feint) shows in the plan, as every action does.
function renderDeclDoor(opts) {
  const door = $("#cb-declbtn");
  if (!door) return;
  door.hidden = !opts.length;
  const on = opts.filter(o => COMBAT.opts.has(o.id)).map(o => o.name);
  const n = $("#cb-decl-n");
  if (n) n.textContent = on.length === 1 ? `· ${on[0]}` : on.length ? `· ${on.length} on` : "";
  door.classList.toggle("on", on.length > 0);
  door.title = on.length ? `Declared: ${on.join(", ")}`
                         : "Feats and manoeuvres declared before the blow";
  if (!opts.length && typeof closePenPop === "function") closePenPop("cb-declpop");
}

function actionKind(text) {
  const m = /^\s*(?:as an?|an?)?\s*(swift|free|immediate|move|standard|full[- ]round)\b/i
    .exec(text || "");
  return m ? m[1].toLowerCase().replace("full ", "full-") : "standard";
}

// The core classes' abilities (rules/class_abilities.py) say their action outright; a
// path ability's is read off its author's sentence as it always was. A toggle is free.
function abilityKind(a) {
  return a.toggle ? "free" : (a.action || actionKind(a.text));
}

// The entry an ability name belongs to — "Wild Shape (wolf)" is Wild Shape's.
function abilityEntry(name) {
  const list = (STATE && STATE.abilities) || [];
  return list.find(a => a.name === name) ||
    list.find(a => name.startsWith(a.name + " ("));
}

// Who an ability is aimed at from the panel. Only one that reaches a foe takes the
// target chip: Lay on Hands with the thug's chip lit is a paladin healing the thug
// (2026-10-05). Aimed at yourself or an ally, it goes with no target and the engine's
// own default (yourself) holds; an ally is named in words, through Say.
function abilityTarget(name) {
  const a = abilityEntry(name);
  return a && a.aim && a.aim !== "foe" ? null : COMBAT.target;
}

// "Rage (12/13)" — what is left to spend, beside the name, so a use is never a surprise.
function abilityLabel(a) {
  const left = a.uses != null ? ` (${a.uses}/${a.max})` : "";
  const on = a.toggle ? (a.active ? " ●" : " ○") : "";
  return `${a.name}${left}${on}`;
}

function renderCombat(s) {
  const bar = $("#combatbar");
  if (!bar) return;
  // Not while the player cannot act: every button would come back 409 "… is in no
  // condition to act." (2026-10-08). Say or Continue carries them on (play/views.py).
  const on = s.scene && s.scene.in_encounter && !s.scene.pc_down;
  bar.hidden = !on;
  if (!on) { COMBAT.target = COMBAT.move = COMBAT.standard = COMBAT.swift = COMBAT.moveact = null;
             COMBAT.frees = []; COMBAT.order = []; COMBAT.aim = COMBAT.picked = null;
             // An open popover is in the top layer, so a hidden bar would not hide it.
             if (typeof closePenPop === "function") closePenPop("cb-declpop");
             return; }

  // The surprise round (rules/surprise.py): its one rule said where the round is.
  $("#cb-round").textContent = s.scene.surprise_round
    ? "Surprise round: one standard or move action" : `Round ${s.scene.round || 1}`;
  const up = s.scene.turn_ref === (s.pc && s.pc.ref || "pc");
  $("#cb-turn").textContent = up ? "your turn" :
    `waiting on ${(s.scene.initiative.find(i => i.up) || {}).name || "…"}`;

  // The helpless stay targets below 0 hp: a dying foe is exactly who a coup de grâce
  // is for, and the engine lands an ordinary blow on one too (2026-09-27).
  const foes = (s.scene.actors || []).filter(a => !a.is_pc && (a.hp > 0 || a.helpless));
  if (COMBAT.target && !foes.some(f => f.ref === COMBAT.target)) COMBAT.target = null;
  if (!COMBAT.target && foes.length === 1) COMBAT.target = foes[0].ref;
  const aimed = foes.find(f => f.ref === COMBAT.target);
  $("#cb-coup").hidden = !(aimed && aimed.helpless);
  // Fire on you, or goo holding you down: offered only while it is so (the engine's
  // `burning` / `glued`, asked of the vocabulary server-side).
  const me = (s.scene.actors || []).find(a => a.is_pc) || {};
  const ext = $("#cb-extinguish"), tear = $("#cb-breakfree");
  if (ext) ext.hidden = !me.burning;
  if (tear) tear.hidden = !me.glued;
  // Held in somebody's grapple (`grappled`, the server's `held_in_grapple`): Break free.
  const esc_ = $("#cb-escape");
  if (esc_) esc_.hidden = !me.grappled;
  // Hampered by a dirty trick (the server's `tricked`: the action it costs), Shake off.
  const shake = $("#cb-shake");
  if (shake) shake.hidden = !me.tricked;
  COMBAT.tricked = me.tricked || "";
  // A flask to throw: offered while one is carried (the server's `attacks.flasks`).
  const thr = $("#cb-throw");
  if (thr) thr.hidden = !flasksCarried().length;
  if (COMBAT.aim && !flasksCarried().some(f => f.item === COMBAT.aim.item)) COMBAT.aim = null;
  $("#cb-targets").innerHTML = foes.map(f =>
    `<span class="cb-target ${COMBAT.target === f.ref ? "on" : ""}" data-target="${
      esc(f.ref)}">${esc(f.name)}<small>${
      (f.conditions || []).map(esc).join(", ") || (f.hp < f.hp_max ? "wounded" : "unhurt")
    }</small></span>`).join("")
    || `<span class="sub">Nobody left standing against you.</span>`;

  renderPlan();
  // The fight's first cards (js/tutorials.js): the bar on the player's own turn, when it is
  // needed and the card covers nothing the turn needs; non-lethal the first time anyone
  // carries some. Each waits while the dice mat is up.
  if (window.Tutorials) {
    const fighting = () => !!(STATE && STATE.scene && STATE.scene.in_encounter && !STATE.scene.pc_down);
    if (up) Tutorials.arrive("fight.bar", { still: fighting });
    if ((s.scene.actors || []).some(a => a.nonlethal > 0)) Tutorials.arrive("fight.nonlethal", { still: fighting });
  }
}

// --- the plan, in the order the player chose ---------------------------------------------
// The owner, 2026-11-06: "when setting up a turn in combat I can only move before I attack
// I should be able to drag or move the order of things before I commit the turn so i can
// attack and then move after." Commit turn posted move, swift, frees, standard whatever
// the player meant. The Core Rulebook ("Action Types") lets a move action come before or
// after the standard action, so the plan is now an ORDER: `COMBAT.order` holds the staged
// steps' keys ("move", "swift", "free:<i>", "standard"), Commit turn posts in it, and the
// chips show it numbered. A step staged without being placed joins where it always went
// (STEP_RANK, below), so a player who never reorders posts exactly what was posted before.
//
// Reordered three ways: a drag (pointer events, so a finger on the phone at the LAN table
// drags as a mouse does; HTML5 drag-and-drop never fires on touch), and the earlier/later
// arrows on each chip, which are buttons — keyboard, screen reader, and any hand the drag
// does not suit.
const STEP_RANK = { move: 0, moveact: 0.5, swift: 1, free: 2, standard: 3 };

function stepRank(key) {
  return key.startsWith("free:") ? STEP_RANK.free + Number(key.slice(5)) / 1000
                                 : STEP_RANK[key];
}

function stagedSteps() {
  const keys = [];
  if (COMBAT.move) keys.push("move");
  if (COMBAT.moveact) keys.push("moveact");
  if (COMBAT.swift) keys.push("swift");
  COMBAT.frees.forEach((_, i) => keys.push(`free:${i}`));
  if (COMBAT.standard) keys.push("standard");
  return keys;
}

// The order, reconciled with what is staged: a key whose step is gone drops out, and a
// step nobody placed goes in front of the first step that ranks after it by default —
// a swift staged into "strike, then move" lands before the strike, where a smite belongs.
// Called on every read, so a step set straight on COMBAT (a spell picked, a square
// clicked) is in the order before anything posts it.
function planOrder() {
  const staged = stagedSteps();
  const order = [];
  for (const k of COMBAT.order || []) if (staged.includes(k) && !order.includes(k)) order.push(k);
  for (const k of staged) {
    if (order.includes(k)) continue;
    const at = order.findIndex(o => stepRank(o) > stepRank(k));
    order.splice(at < 0 ? order.length : at, 0, k);
  }
  COMBAT.order = order;
  return order;
}

// What one step is: its chip, its words for the transcript, and the ops it posts.
function stepOf(key) {
  if (key === "move") {
    // The square by the name the board prints on its edges (`sqName`), never x,y: "Move to
    // 4,5" sat on the plan under a board labelled E6 (playtest 2026-11-20 #9). The square
    // itself travels in `params.square`; the said line is only words for the page.
    const at = sqName(COMBAT.move[0], COMBAT.move[1]);
    const walk = { op: "move", params: { zone: "near", square: COMBAT.move } };
    // A Declare option that rides the move (a tumble): its check first, for this square,
    // and the move it covers after it (`skilluses.tumble`, which `acts_to_ops` pairs so).
    const how = attackOptions().find(o => o.shape === "move" && COMBAT.opts.has(o.id)
                                          && !optionRefusal(o) && o.op);
    if (how) {
      return { label: `${how.name} to ${at}`, said: `${how.name.toLowerCase()} to ${at}`,
               actions: [{ op: how.op.op, params: { ...how.op.params, square: COMBAT.move } },
                         walk] };
    }
    return { label: `Move to ${at}`, said: `move to ${at}`, actions: [walk] };
  }
  if (key === "moveact") {
    return { label: COMBAT.moveact.label, said: COMBAT.moveact.label.toLowerCase(),
             actions: COMBAT.moveact.actions };
  }
  if (key === "standard") {
    return { label: COMBAT.standard.label, said: COMBAT.standard.label.toLowerCase(),
             actions: COMBAT.standard.actions };
  }
  // A Declare option's swift action (entering a style) is staged as a whole step, its
  // own op; a swift ability from the menu is its name.
  if (key === "swift" && typeof COMBAT.swift === "object") {
    return { label: COMBAT.swift.label, said: COMBAT.swift.label.toLowerCase(),
             name: COMBAT.swift.label, actions: COMBAT.swift.actions };
  }
  const name = key === "swift" ? COMBAT.swift : COMBAT.frees[Number(key.slice(5))];
  const kind = key === "swift" ? "Swift" : "Free";
  return { label: `${kind}: ${name}`, said: `${kind.toLowerCase()}: ${name}`, name,
           actions: [{ op: "use_ability", params: { ability: name },
                       target: abilityTarget(name) }] };
}

// Move a step to position `to` of the order.
function placeStep(key, to) {
  const order = planOrder().filter(k => k !== key);
  if (order.length === COMBAT.order.length) return;  // not staged
  order.splice(Math.max(0, Math.min(order.length, to)), 0, key);
  COMBAT.order = order;
}

function nudgeStep(key, by) {
  const at = planOrder().indexOf(key);
  if (at >= 0) placeStep(key, at + by);
}

// A step taken off the plan, and out of the order with it. The frees are a list, so the
// keys of the ones after a removed free close up behind it.
function unplanStep(key) {
  if (key === "move") COMBAT.move = null;
  else if (key === "moveact") COMBAT.moveact = null;
  // The cast's "On yourself instead" line goes with the cast it was about.
  else if (key === "standard") { COMBAT.standard = null; combatMenu(""); }
  else if (key === "swift") COMBAT.swift = null;
  else if (key.startsWith("free:")) {
    const gone = Number(key.slice(5));
    COMBAT.frees.splice(gone, 1);
    COMBAT.order = (COMBAT.order || []).filter(k => k !== key).map(k => {
      const n = k.startsWith("free:") ? Number(k.slice(5)) : -1;
      return n > gone ? `free:${n - 1}` : k;
    });
    return;
  }
  COMBAT.order = (COMBAT.order || []).filter(k => k !== key);
}

function renderPlan() {
  renderOptions();   // the Declare section greys by what is planned, so it follows the plan
  const order = planOrder();
  const n = order.length;
  const bits = order.map((key, i) => {
    const s = stepOf(key);
    const label = esc(s.label);
    const arrows = n > 1 ? `<span class="cb-ord">
      <button type="button" data-steporder="${esc(key)}:-1" aria-label="Earlier: ${label}"
        title="Earlier"${i === 0 ? " disabled" : ""}>&lsaquo;</button>
      <button type="button" data-steporder="${esc(key)}:1" aria-label="Later: ${label}"
        title="Later"${i === n - 1 ? " disabled" : ""}>&rsaquo;</button></span>` : "";
    return `<span class="cb-step" data-step="${esc(key)}" role="group"
      aria-label="Step ${i + 1} of ${n}: ${label}"><b class="cb-num" aria-hidden="true">${
      i + 1}</b><button type="button" class="cb-what" data-unplan="${esc(key)}"
      title="Remove" aria-label="Remove ${label}">${label}</button>${arrows}</span>`;
  });
  const far = strikeOutOfReach();
  if (far) bits.push(`<span class="cb-warn" role="alert">${esc(far)}</span>`);
  // Quiet: said, never blocking. The player may mean it.
  for (const w of [declaredAfterTheBlow(order), wholeRoundAndMove(order)]) {
    if (w) bits.push(`<span class="cb-warn">${esc(w)}</span>`);
  }
  $("#cb-plan").innerHTML = bits.join("");
}

// Where the player's character stands now, [x, y], or null off the map.
function pcSquare() {
  const me = ((STATE && STATE.scene && STATE.scene.actors) || []).find(a => a.is_pc);
  return me && me.at ? [me.at[0], me.at[1]] : null;
}

// A move and a melee strike staged together, where the strike will not reach from the
// square the player is on WHEN it is struck: the move's end square when the move comes
// first, the square they stand on now when the strike does (the order is theirs since
// 2026-11-06). The squares are the engine's (`_reach_from`, play/views.py, measured by
// `position.out_of_reach_from`, and including the square stood on); the page only looks
// the square up. Measured on the owner's report of 2026-11-01: "move to (5,4); strike
// giant rot grub" walked and then lost the blow, the grub 25 ft from (5,4), with nothing
// said before the commit. The server refuses the same pair in either order
// (`_strike_out_of_reach`); this says it while planning.
function strikeOutOfReach() {
  if (!COMBAT.move || !COMBAT.standard) return "";
  const blow = (COMBAT.standard.actions || []).find(a => a.op === "attack" && a.target);
  if (!blow) return "";
  const reach = ((STATE && STATE.attacks) || {}).reach || {};
  const squares = reach[blow.target];
  if (!squares) return "";
  const order = planOrder();
  const moveFirst = order.indexOf("move") < order.indexOf("standard");
  const from = moveFirst ? COMBAT.move : pcSquare();
  if (!from) return "";
  const [x, y] = from;
  if (squares.some(s => s[0] === x && s[1] === y)) return "";
  const at = sqName(x, y);
  const f = (STATE.scene.actors || []).find(a => a.ref === blow.target);
  const who = f ? f.name : "them";
  return moveFirst
    ? `From ${at} the strike will not reach ${who}: pick a square beside them, or ` +
      `strike without moving.`
    : `The strike comes before the move, and from where you stand (${at}) it will ` +
      `not reach ${who}: put the move first, or strike from beside them.`;
}

// A swift or free action ordered after the blow it may have been meant for. A rage, a
// smite or a stunning fist is declared before the blow it changes (measured live
// 2026-10-05: a rage sent after the strike rolled the swing without it), and that is why
// the default order puts them first. Said, not blocked: a ki dodge after the swing is a
// fine turn. A stance already held is not warned about — using it after the blow ends it.
function declaredAfterTheBlow(order) {
  const at = order.indexOf("standard");
  if (at < 0 || !(COMBAT.standard.actions || []).some(a => a.op === "attack")) return "";
  const late = order.slice(at + 1).filter(k => k === "swift" || k.startsWith("free:"))
    .map(k => stepOf(k).name).filter(name => {
      const a = abilityEntry(name);
      return !(a && a.toggle && a.active);
    });
  if (!late.length) return "";
  const names = late.length > 1
    ? `${late.slice(0, -1).join(", ")} and ${late[late.length - 1]}` : late[0];
  return `${names} ${late.length > 1 ? "come" : "comes"} after the attack, so ${
    late.length > 1 ? "they" : "it"} will not change it. Put ${
    late.length > 1 ? "them" : "it"} first if ${late.length > 1 ? "they are" : "it is"} ` +
    `for this attack.`;
}

// What takes the whole round, read off the ops a standard step posts the way the server
// reads them (`_move_after_full_round`): a coup de grâce, putting out the flames, or a
// full attack (two blows or more, or a swing at a later iterative).
function wholeRound(step) {
  const acts = (step && step.actions) || [];
  if (acts.some(a => a.op === "attack" && a.params && a.params.coup_de_grace)) {
    return "A coup de grâce";
  }
  if (acts.some(a => a.op === "extinguish")) return "Putting out the flames";
  const blows = acts.filter(a => a.op === "attack");
  if (blows.length >= 2 || blows.some(a => Number((a.params || {}).iteration) >= 1)) {
    return "A full attack";
  }
  return "";
}

// A full-round action and a move longer than a 5-foot step, planned together. "The only
// movement you can take during a full attack is a 5-foot step" (Core Rulebook, Full
// Attack). After the full-round action the server refuses the walk; a coup de grâce after
// a move is refused by the engine (`_coup_round_spent`). A move before a full attack is
// left as the engine has always run it, so nothing is said of that order.
function wholeRoundAndMove(order) {
  const what = wholeRound(COMBAT.standard);
  if (!what || !COMBAT.move) return "";
  const here = pcSquare();
  if (here && Math.max(Math.abs(here[0] - COMBAT.move[0]),
                       Math.abs(here[1] - COMBAT.move[1])) <= 1) return "";
  if (order.indexOf("move") > order.indexOf("standard")) {
    return `${what} takes the whole round, and after it only a 5-foot step is left: ` +
      `the move will be refused. Step one square instead.`;
  }
  return what === "A coup de grâce"
    ? `A coup de grâce takes the whole round: after a move it will be refused.` : "";
}

// --- dragging a step -------------------------------------------------------------------
// Pointer events rather than HTML5 drag-and-drop, so one path serves a mouse and a finger.
// The drag starts after the pointer has travelled a few pixels (a press that does not
// move is still a click: the chip's label removes the step, its arrows nudge it), and
// `.cb-step` carries `touch-action: none` so a finger on a chip drags it instead of
// scrolling the page. Where it lands is worked out from the other chips' boxes in
// reading order, which also holds when the row wraps onto a second line on a phone.
let STEP_DRAG = null;
let STEP_DRAG_ENDED = 0;

function stepDropIndex(x, y) {
  const others = [...$("#cb-plan").querySelectorAll(".cb-step[data-step]")]
    .filter(c => c.dataset.step !== STEP_DRAG.key);
  let at = 0;
  for (const c of others) {
    const r = c.getBoundingClientRect();
    if (y > r.bottom || (y >= r.top && x > r.left + r.width / 2)) at += 1;
  }
  return { at, others };
}

function markStepDrop(at, others) {
  others.forEach(c => c.classList.remove("drop-before", "drop-after"));
  if (at < others.length) others[at].classList.add("drop-before");
  else if (others.length) others[others.length - 1].classList.add("drop-after");
}

document.addEventListener("pointerdown", e => {
  const chip = e.target.closest && e.target.closest("#cb-plan .cb-step[data-step]");
  if (!chip || e.button !== 0 || e.target.closest("[data-steporder]")) return;
  if (planOrder().length < 2) return;
  STEP_DRAG = { key: chip.dataset.step, el: chip, id: e.pointerId,
                x: e.clientX, y: e.clientY, on: false };
});

document.addEventListener("pointermove", e => {
  if (!STEP_DRAG || e.pointerId !== STEP_DRAG.id) return;
  const dx = e.clientX - STEP_DRAG.x, dy = e.clientY - STEP_DRAG.y;
  if (!STEP_DRAG.on) {
    if (Math.hypot(dx, dy) < 6) return;
    STEP_DRAG.on = true;
    try { STEP_DRAG.el.setPointerCapture(e.pointerId); } catch { /* already released */ }
    STEP_DRAG.el.classList.add("is-dragging");
  }
  e.preventDefault();
  STEP_DRAG.el.style.transform = `translate(${dx}px, ${dy}px)`;
  const { at, others } = stepDropIndex(e.clientX, e.clientY);
  markStepDrop(at, others);
});

function endStepDrag(e, drop) {
  if (!STEP_DRAG || e.pointerId !== STEP_DRAG.id) return;
  const was = STEP_DRAG;
  if (was.on) {
    if (drop) placeStep(was.key, stepDropIndex(e.clientX, e.clientY).at);
    STEP_DRAG_ENDED = Date.now();
    STEP_DRAG = null;
    renderPlan();
    return;
  }
  STEP_DRAG = null;
}
document.addEventListener("pointerup", e => endStepDrag(e, true));
document.addEventListener("pointercancel", e => endStepDrag(e, false));

function targetName() {
  const f = (STATE.scene.actors || []).find(a => a.ref === COMBAT.target);
  return f ? f.name : "the enemy";
}

// --- a spell in the turn ---------------------------------------------------------------
// The owner, 2026-10-01, in a fight: "spells are mapped to the say button instead of the
// commit turn so i cannot move and cast in the same turn." Both doors to the picker (the
// Spells button under the panel and the panel's own Cast…) attached the spell to the Say
// box, so a cast left through /api/say as a spoken turn of its own and the step staged
// on the map never travelled with it. In a fight a chosen spell is now a step of THIS
// turn, in the standard slot where a Strike goes — "a standard action and a move action"
// is the round (Core Rulebook, "Action Types") — and Commit turn posts it with the move to
// /api/combat/act, whose whitelist has carried `cast` since 2026-08-25.
//
// Aimed the way the panel aims everything, at the target chip. A spell whose range is
// "personal" goes on the caster (`aim: self`) and never at the chip: Shield laid on the
// thug is the wrong spell. Any other spell can be turned on yourself from the menu that
// opens with it (a cure is touch, and so is Shocking Grasp — the range alone cannot
// tell which way it points). Where an area goes beyond a person is still words, for Say
// (owner Q46): the panel does not grow a square picker for spells.
function castIsPersonal(spell) {
  return /^\s*personal\b/i.test(String((spell && spell.range) || ""));
}

// Cast defensively (Core Rulebook, Concentration): a spell cast within a foe's reach
// provokes an attack of opportunity, unless it is cast defensively — a concentration
// check of DC 15 + twice the spell's level, the spell lost on a failure. Offered as a
// toggle on the same menu since 2026-10-09, when casting began to provoke and the cast
// op's `defensively` began to be read (with it, Combat Casting's +4).
function castStep(spell, onSelf, defensively) {
  const params = { spell: spell.id };
  const self = onSelf || castIsPersonal(spell);
  if (self) params.aim = "self";
  if (defensively) params.defensively = true;
  // The cast-time choices (lane C): the creature or energy picked on this menu, and a
  // spontaneous caster's metamagic. The engine checks both against the spell.
  const choice = castChoiceOf(spell.id);
  if (choice && spell.pick) params[choice.param] = spell.pick;
  if (spell.meta) params.metamagic = [spell.meta];
  const act = { op: "cast", params };
  if (!self && COMBAT.target) act.target = COMBAT.target;
  const at = self ? "on yourself" : COMBAT.target ? `at ${targetName()}` : "";
  return { label: `Cast ${spell.name}${at ? " " + at : ""}${defensively ? ", defensively" : ""}`,
           actions: [act],
           cast: { id: spell.id, name: spell.name, range: spell.range || "",
                   self: !!onSelf, defensively: !!defensively,
                   pick: spell.pick || "", meta: spell.meta || "" } };
}

function castChoiceOf(id) {
  const known = (((SPELLS.sheet || {}).spells || {}).known || []).find(k => k.id === id);
  return (known && known.choice) || null;
}

// A spontaneous caster's metamagic is chosen as the spell is cast; a prepared caster's
// was fixed when it was prepared (its copy is its own row in the picker).
function castMetaFeats() {
  const sp = (SPELLS.sheet || {}).spells || {};
  return sp.kind === "prepared" ? [] : (sp.metamagic || []);
}

function castPicks(spell) {
  const choice = castChoiceOf(spell.id);
  const pick = choice ? `<label class="cb-pick">${choice.param === "creature" ? "Calls"
    : "Against"} <select data-castpick="${esc(choice.param)}"><option value="">choose…</option>${
    choice.options.map(o => `<option value="${esc(o.id)}"${o.id === spell.pick ? " selected"
      : ""}>${esc(o.name)}</option>`).join("")}</select></label>` : "";
  const feats = castMetaFeats();
  const meta = feats.length ? `<label class="cb-pick">Metamagic <select data-castmeta><option
    value="">none</option>${feats.map(f => `<option value="${esc(f.id)}"${f.id === spell.meta
      ? " selected" : ""}>${esc(f.name)} (+${esc(f.levels)})</option>`).join("")}</select></label>`
    : "";
  return pick + meta;
}

function castMenu(spell) {
  const personal = castIsPersonal(spell);
  const self = COMBAT.standard && COMBAT.standard.cast && COMBAT.standard.cast.self;
  const def = COMBAT.standard && COMBAT.standard.cast && COMBAT.standard.cast.defensively;
  const turn = personal || !COMBAT.target ? "" : self
    ? `<button type="button" data-castaim="target">At ${esc(targetName())} instead</button>`
    : `<button type="button" data-castaim="self">On yourself instead</button>`;
  const guard = `<button type="button" data-castdef="${def ? "off" : "on"}" aria-pressed="${
    def ? "true" : "false"}">${def ? "Cast normally instead" : "Cast defensively"}</button>`;
  combatMenu(`${turn}${guard}${castPicks(spell)}<span class="cb-note">${esc(spell.name)} is in this turn, with ${
    COMBAT.move ? "your move" : "any move you click on the map"}. Commit turn casts it.${
    def ? " Defensively: no attack of opportunity, but a concentration check (DC 15 + twice"
      + " the spell's level) or the spell is lost."
      : " Cast within a foe's reach, it provokes an attack of opportunity."}</span>`);
}

// The creature, energy or metamagic picked on the cast menu restages the cast with it.
document.addEventListener("change", e => {
  const sel = e.target.closest && e.target.closest("[data-castpick], [data-castmeta]");
  const cast = COMBAT.standard && COMBAT.standard.cast;
  if (!sel || !cast) return;
  const next = Object.assign({}, cast, sel.hasAttribute("data-castmeta")
    ? { meta: sel.value } : { pick: sel.value });
  COMBAT.standard = castStep(next, cast.self, cast.defensively);
  renderPlan();
});

// Called by 10-spells.js when a spell is chosen in a fight. Returns false when there is
// no fight (or no panel), and the spell goes to the Say box as it always did.
function stageCastInTurn(spell) {
  if (!spell || !spell.id || !$("#combatbar")) return false;
  if (!(STATE && STATE.scene && STATE.scene.in_encounter)) return false;
  COMBAT.standard = castStep({ id: String(spell.id), name: String(spell.name || spell.id),
                               range: spell.range || "" }, false);
  renderPlan();
  castMenu(COMBAT.standard.cast);
  return true;
}

// --- a flask thrown in the turn -----------------------------------------------------------
// The owner ruled alchemy's products work "also as thrown flasks", and the panel where
// attacks are picked offered none: only typing "I throw my alchemist's fire at the thug"
// threw one (the bench-shell lane, 2026-10-07). Throw… lists the flasks the server says
// are carried (`attacks.flasks`); a flask is thrown at the target chip, or at a square
// clicked on the map, which the Core Rulebook allows ("Throw Splash Weapon": a grid
// intersection, AC 5; the engine's `square`). Either way it is the standard action
// `use_item how=throw`, the Equipment tab's own door: consumables, then the engine's
// splash attack, which rolls the player's d20.
function flasksCarried() {
  return ((STATE && STATE.attacks) || {}).flasks || [];
}

function throwStep(flask, square) {
  const params = { item: flask.item, how: "throw" };
  let label;
  if (square) {
    params.square = square;
    label = `Throw ${flask.name} at the corner of square ${square.join(",")}`;
  } else {
    params.to = COMBAT.target;
    label = `Throw ${flask.name} at ${targetName()}`;
  }
  return { label, actions: [{ op: "use_item", params }],
           flask: { item: flask.item, name: flask.name, square: square || null } };
}

function throwMenu(flask) {
  const at = COMBAT.target
    ? `<button type="button" data-throwat="target">At ${esc(targetName())}</button>` : "";
  combatMenu(`${at}<button type="button" data-throwat="square">At a square on the map</button>
    <span class="cb-note">${esc(flask.name)}${flask.line ? `: ${esc(flask.line)}` : ""}. ${
      COMBAT.target ? "" : "Pick a target, or "}a square's north-west corner takes the
      splash on the four squares around it (AC 5, no direct hit).</span>`);
}

// The surprise round allows one standard or move action (CRB, "The Surprise Round"): a
// full attack or a coup de grâce is refused here with the reason, as the engine refuses
// it (`Engine._one_action_refusal`).
function wholeRoundInSurprise(what) {
  if (!(STATE && STATE.scene && STATE.scene.surprise_round)) return false;
  combatMenu(`<span class="cb-note">Surprise round: one standard or move action. ${
    esc(what)} takes the whole round. Strike once instead.</span>`);
  return true;
}

function combatMenu(html) {
  const m = $("#cb-menu");
  m.hidden = !html;
  m.innerHTML = html || "";
}

// The entries a reply added to the log. `log` is a sliding window of the last thirty
// (play/views.py `_state`) with no ids, so the new ones are what is left after the longest
// run of the old window that the new one starts with. If nothing lines up, nothing is new:
// a missed sound is the safe failure, a replayed one is not.
function newLogEntries(before, after) {
  const a = (before || []).map(e => JSON.stringify(e));
  const b = (after || []).map(e => JSON.stringify(e));
  for (let n = 0; n <= b.length; n++) {
    const keep = b.length - n;
    if (keep > a.length) continue;
    let same = true;
    for (let i = 0; i < keep && same; i++) same = b[i] === a[a.length - keep + i];
    if (same) return (after || []).slice(keep);
  }
  return [];
}

// The player's resolved attacks in a reply, heard (sound.js; silent without it). The log
// carries the engine's own verdict, "hit" or "miss"; a critical is the hit whose
// "Confirm critical" roll met the target, which is the engine's own test
// (`confirm.total >= swing_ac`, rules/engine.py) and the only sign of it the log has.
// A full attack's swings follow one another a beat apart rather than all at once.
// A thrown flask is the engine's splash attack (`mode: "splash"`, rules/engine.py
// `_splash_attack`): it shatters whether it hit or missed, since a miss still breaks in a
// square nearby (CRB, Throw Splash Weapon), so it is `combat.shatter` and never a blade's
// hit or miss (alchemy U5's sound; the outcome carried no mark to tell it by until
// 2026-10-07).
function attackSounds(before, after, wait) {
  if (!window.Sound) return;
  const strikes = [];
  for (const e of newLogEntries(before, after)) {
    for (const o of (e.outcomes || [])) {
      if (o.op !== "attack" || (o.verdict !== "hit" && o.verdict !== "miss")) continue;
      if (o.mode === "splash") { strikes.push("combat.shatter"); continue; }
      const ac = o.dc && o.dc.value;
      const crit = o.verdict === "hit" && ac != null && (o.rolls || []).some(r =>
        /^Confirm critical/.test(r.label || "") && r.total >= ac);
      strikes.push(crit ? "combat.crit" : o.verdict === "hit" ? "combat.hit" : "combat.miss");
    }
  }
  if (!strikes.length) return;
  Promise.resolve(wait).catch(() => {}).then(() => strikes.forEach((name, i) =>
    window.Sound && Sound.play(name, { delay: i * 0.22 })));
}

async function commitTurn(endOnly) {
  const actions = [];
  const said = [];
  // In the order the player set (`planOrder`, the owner's 2026-11-06 request: "so i can
  // attack and then move after"); the server runs the ops as posted. Left alone, the
  // order is the one this always posted — move, then the swift and free actions, then the
  // standard one. Measured live 2026-10-05: "Free: Rage" and "Strike the thug" committed
  // together sent the strike first, so the swing was rolled without the rage it was
  // declared with — and a smite (swift) landed after the blow it was meant for. A rage, a
  // smite or a stunning fist is declared before the blow it changes, so that is where
  // they go by default, and the plan says so when one is dragged after the blow
  // (`declaredAfterTheBlow`).
  for (const key of planOrder()) {
    const step = stepOf(key);
    actions.push(...step.actions);
    said.push(step.said);
  }
  // Commit turn with nothing planned is not a pass. It posted an empty list with
  // `end_turn`, the same request End turn makes, so the turn went to the other side with
  // nothing said. Measured on the owner's report of 2026-11-01 (Corvin T., the marsh): after
  // the dice of the opening strike, an empty turn post (no player line, log rows 315 and
  // 320) gave Lila Duskwatch a second turn before the player's second swing. Passing is
  // End turn's, on purpose.
  if (!endOnly && !actions.length) {
    $("#err").textContent = "Nothing is planned for this turn. Pick an action first — " +
      "or press End turn to pass it.";
    return;
  }
  // Cleared as the spoken turn clears it. A refusal ("…15 ft away… Click square 6,8…")
  // is a normal step since strikes need reach, and it stayed on the page under the
  // turn that had just followed its advice (live run, 2026-09-28).
  $("#err").textContent = "";
  $("#err").className = "";
  busy(true);
  const logBefore = (typeof STATE !== "undefined" && STATE && STATE.log) || [];
  try {
    const d = await post("/api/combat/act", {
      actions: endOnly ? [] : actions,
      end_turn: true,
      label: endOnly ? "" : said.join("; ") || "",
      // The round this page last drew, so a pass pressed for a turn that already ended
      // (the dice finished it and the other side has acted) is refused, not spent on the
      // player's new turn (`combat_act`).
      seen_round: (STATE && STATE.scene && STATE.scene.round) || null,
    });
    COMBAT.move = COMBAT.standard = COMBAT.swift = COMBAT.moveact = null; COMBAT.frees = [];
    COMBAT.order = []; COMBAT.aim = COMBAT.picked = null;
    combatMenu("");
    render(d);
    attackSounds(logBefore, d && d.log, null);
  } catch (e) { $("#err").textContent = e.message; }
  busy(false);
}

document.addEventListener("click", async e => {
  const t = e.target;
  const chip = t.closest(".cb-target");
  if (chip) {
    COMBAT.target = chip.dataset.target;
    // A staged cast follows the chip: a spell is often chosen before its target (the
    // picker is one press away from the Spells button), and "Cast Magic Missile at the
    // thug" must not stay aimed at the thug once the player has pointed at somebody else.
    const cast = COMBAT.standard && COMBAT.standard.cast;
    if (cast && !cast.self) COMBAT.standard = castStep(cast, false, cast.defensively);
    // A staged throw at a person follows the chip the same way; one at a square stays.
    const flask = COMBAT.standard && COMBAT.standard.flask;
    if (flask && !flask.square) COMBAT.standard = throwStep(flask, null);
    renderCombat(STATE);
    if (cast) castMenu(COMBAT.standard.cast);
    else if (flask && !flask.square) renderPlan();
    return;
  }
  const castAim = t.closest("[data-castaim]");
  if (t.closest("[data-castpick], [data-castmeta]")) return;
  if (castAim && COMBAT.standard && COMBAT.standard.cast) {
    COMBAT.standard = castStep(COMBAT.standard.cast, castAim.dataset.castaim === "self",
                               COMBAT.standard.cast.defensively);
    renderPlan(); castMenu(COMBAT.standard.cast); return;
  }
  const castDef = t.closest("[data-castdef]");
  if (castDef && COMBAT.standard && COMBAT.standard.cast) {
    const c = COMBAT.standard.cast;
    COMBAT.standard = castStep(c, c.self, castDef.dataset.castdef === "on");
    renderPlan(); castMenu(COMBAT.standard.cast); return;
  }
  // The click a drag of a plan chip ends on is the drop, not a press of what lay under it.
  if (Date.now() - STEP_DRAG_ENDED < 400 && t.closest("#cb-plan")) return;
  const nudge = t.closest("[data-steporder]");
  if (nudge) {
    const spec = nudge.dataset.steporder;
    const key = spec.slice(0, spec.lastIndexOf(":"));
    const by = Number(spec.slice(spec.lastIndexOf(":") + 1));
    nudgeStep(key, by);
    renderPlan();
    // The redraw replaced the button that had focus: keep a keyboard player on the step
    // they are moving, on the same arrow while it can still go that way.
    const plan = $("#cb-plan");
    const again = plan.querySelector(`[data-steporder="${key}:${by}"]:not(:disabled)`)
      || plan.querySelector(`[data-steporder="${key}:${-by}"]`);
    if (again) again.focus();
    return;
  }
  const un = t.closest("[data-unplan]");
  if (un) { unplanStep(un.dataset.unplan); renderPlan(); return; }
  const lvl = t.closest("[data-maplevel]");
  if (lvl) { MAP_LEVEL = Number(lvl.dataset.maplevel); renderMap(STATE); return; }
  const vw = t.closest("[data-mapview]");
  if (vw) { MAP_3D = vw.dataset.mapview === "3d"; renderMap(STATE); return; }
  const trn = t.closest("[data-mapturn]");
  // To the next quarter-turn that way, from wherever a free turn left the board.
  if (trn) { const by = Number(trn.dataset.mapturn);
             const to = by > 0 ? Math.floor(MAP_TURN + 1e-6) + 1 : Math.ceil(MAP_TURN - 1e-6) - 1;
             MAP_TURN = ((to % 4) + 4) % 4;
             renderMap(STATE); return; }
  // Aiming a flask at a square (the map draws every square as a target while it is): this
  // click is the aim, not the move.
  const aimsq = t.closest("[data-aimsq]");
  if (aimsq && COMBAT.aim) {
    COMBAT.standard = throwStep(COMBAT.aim, aimsq.dataset.aimsq.split(",").map(Number));
    COMBAT.aim = null;
    combatMenu(""); renderPlan(); renderMap(STATE); return;
  }
  const sq = t.closest("[data-sq]");
  if (sq && STATE.scene && STATE.scene.in_encounter) {
    COMBAT.move = sq.dataset.sq.split(",").map(Number);
    renderPlan(); return;
  }

  if (t.closest("#cb-throw")) {
    const list = flasksCarried();
    if (!list.length) { combatMenu(`<span class="cb-note">You carry nothing to throw.</span>`); return; }
    combatMenu(list.map((f, i) => `<button type="button" data-throwflask="${i}"
      title="${esc(f.line || "")}">${esc(f.name)}${f.count > 1 ? ` (${esc(f.count)})` : ""}</button>`).join("")
      + `<span class="cb-note">A standard action: a ranged touch attack, ${
        esc(String(list[0].range_ft || 10))} ft range increments.</span>`);
    return;
  }
  const tf = t.closest("[data-throwflask]");
  if (tf) {
    const f = flasksCarried()[Number(tf.dataset.throwflask)];
    if (!f) return;
    COMBAT.aim = null;
    if (COMBAT.target) { COMBAT.standard = throwStep(f, null); renderPlan(); }
    COMBAT.picked = f;
    throwMenu(f);
    return;
  }
  const ta = t.closest("[data-throwat]");
  if (ta && COMBAT.picked) {
    if (ta.dataset.throwat === "square") {
      COMBAT.aim = COMBAT.picked;
      combatMenu(`<span class="cb-note">${MAP_3D ? "On the Flat board, click" : "Click"} the
        square whose north-west corner ${esc(COMBAT.picked.name)} should break on.</span>`);
      renderMap(STATE);
      return;
    }
    if (!COMBAT.target) { $("#err").textContent = "Pick a target first."; return; }
    COMBAT.standard = throwStep(COMBAT.picked, null);
    combatMenu(""); renderPlan(); return;
  }

  if (t.closest("#cb-strike")) {
    if (!COMBAT.target) { $("#err").textContent = "Pick a target first."; return; }
    // More than one weapon only while a toggle grants one (the armed punch, while
    // the armament is formed) — then the strike has to ask which.
    const arms = (STATE.attacks || {}).weapons || [];
    if (arms.length > 1) {
      combatMenu(arms.map(w => `<button data-strikeweapon="${esc(w)}">${esc(w)}
        </button>`).join("") + `<span class="cb-note">Which weapon?</span>`);
      return;
    }
    COMBAT.standard = { kind: "strike", base: `Strike ${targetName()}`,
      actions: [{ op: "attack", target: COMBAT.target, params: {} }] };
    restage(); combatMenu(""); renderPlan(); return;
  }
  const sw = t.closest("[data-strikeweapon]");
  if (sw) {
    const w = sw.dataset.strikeweapon;
    COMBAT.standard = { kind: "strike", base: `Strike ${targetName()} (${w})`,
      actions: [{ op: "attack", target: COMBAT.target, params: { weapon: w } }] };
    restage(); combatMenu(""); renderPlan(); return;
  }
  // A Declare option pressed. Greyed, it says the engine's reason and does nothing. A
  // toggle rides the action and the staged blow follows it (`restage`); one the engine
  // will not take beside another (`excludes`, Piranha Strike and Power Attack) turns the
  // other off. A `strike` or `act` option stages its own action.
  const opt = t.closest("[data-cbopt]");
  if (opt) {
    const o = optionById(opt.dataset.cbopt);
    if (!o) return;
    const no = optionRefusal(o);
    if (no) { $("#err").textContent = no; return; }
    $("#err").textContent = "";
    // A check and a hold kept (Pin, feat loop b2) are made at the target.
    const aimed = o.op && (o.op.op === "check" || o.op.op === "attack");
    if (o.shape === "strike" || (o.shape === "act" && aimed)) {
      if (!COMBAT.target) { $("#err").textContent = "Pick a target first."; return; }
    }
    if (o.shape === "strike") {
      COMBAT.standard = { kind: o.id, base: `${o.name} at ${targetName()}`,
        actions: [{ op: "attack", target: COMBAT.target, params: { [o.id]: true } }] };
      restage(); combatMenu("");
    } else if (o.shape === "act") {
      const step = { label: aimed ? `${o.name} at ${targetName()}` : o.name,
        actions: [{ op: o.op.op, ...(aimed ? { target: COMBAT.target } : {}),
                    params: { ...(o.op.params || {}) } }] };
      // A move action (Improved Feint) sits beside the standard, a swift one (a combat
      // style) in the swift slot; anything else is it.
      if (o.action === "move") COMBAT.moveact = step;
      else if (o.action === "swift") COMBAT.swift = step;
      else { COMBAT.standard = step; combatMenu(""); }
    } else {
      if (COMBAT.opts.has(o.id)) COMBAT.opts.delete(o.id);
      else {
        COMBAT.opts.add(o.id);
        for (const x of o.excludes || []) COMBAT.opts.delete(x);
      }
      // A full attack's swings change with a `full` option: its slots are set again.
      if (o.shape === "full" && plannedShape() === "full") COMBAT.standard = null;
      restage();
      if ($("#cb-menu").querySelector("#cb-fullok") || (o.shape === "full" && !COMBAT.standard
          && COMBAT.target)) $("#cb-fullatk").click();
    }
    // A toggle keeps the Declare popover open (a second may follow it); an option that
    // stages its own action folds it, so the plan and Commit turn are in view.
    if ((o.shape === "strike" || o.shape === "act") && typeof closePenPop === "function") {
      closePenPop("cb-declpop");
    }
    renderPlan();
    return;
  }

  if (t.closest("#cb-coup")) {
    if (wholeRoundInSurprise("A coup de grâce")) return;
    if (!COMBAT.target) { $("#err").textContent = "Pick a target first."; return; }
    // Filed in the standard slot, as a full attack is: the panel budgets no full round
    // for either, and the engine enforces no action economy for any op.
    COMBAT.standard = { label: `Coup de grâce on ${targetName()}`,
      actions: [{ op: "attack", target: COMBAT.target, params: { coup_de_grace: true } }] };
    combatMenu(""); renderPlan(); return;
  }
  // Putting out clinging fire and tearing free of a tanglefoot bag's goo (alchemy lane
  // C3): each the whole turn, filed in the standard slot as the coup de grâce is.
  if (t.closest("#cb-extinguish")) {
    combatMenu(`<button data-stuck="extinguish:roll">Roll on the ground</button>
      <button data-stuck="extinguish:beat">Beat at the flames</button>
      <span class="cb-note">The whole turn. Rolling on the ground helps.</span>`);
    return;
  }
  if (t.closest("#cb-breakfree")) {
    combatMenu(`<button data-stuck="break_free:strength">Heave free</button>
      <button data-stuck="break_free:slash">Hack the goo off</button>
      <span class="cb-note">Hacking needs a slashing weapon in hand.</span>`);
    return;
  }
  // A dirty trick shaken off (APG: a move action; a worsened one, a standard).
  if (t.closest("#cb-shake")) {
    const step = { label: "Shake off the dirty trick",
                   actions: [{ op: "escape", params: { how: "trick" } }] };
    if (COMBAT.tricked === "standard") COMBAT.standard = step; else COMBAT.moveact = step;
    renderPlan(); return;
  }
  // Breaking a grapple (CRB p.200): a standard action, the combat manoeuvre or Escape
  // Artist against the holder's CMD; the engine takes the better when none is named.
  if (t.closest("#cb-escape")) {
    combatMenu(`<button data-stuck="escape:">Break free (the better roll)</button>
      <button data-stuck="escape:cmb">Force it (combat manoeuvre)</button>
      <button data-stuck="escape:escape artist">Slip out (Escape Artist)</button>
      <span class="cb-note">Against the holder's CMD. It provokes nothing.</span>`);
    return;
  }
  const stuck = t.closest("[data-stuck]");
  if (stuck && stuck.dataset.stuck.startsWith("escape:")) {
    const how = stuck.dataset.stuck.slice("escape:".length);
    COMBAT.standard = { label: how === "cmb" ? "Force free of the grapple"
                               : how ? "Slip out of the grapple" : "Break free of the grapple",
                        actions: [{ op: "escape", params: how ? { how } : {} }] };
    combatMenu(""); renderPlan(); return;
  }
  if (stuck) {
    const [op, how] = stuck.dataset.stuck.split(":");
    COMBAT.standard = op === "extinguish"
      ? { label: how === "roll" ? "Roll on the ground to put out the flames"
                                : "Beat at the flames",
          actions: [{ op, params: { roll: how === "roll" } }] }
      : { label: how === "slash" ? "Hack the goo off" : "Heave free of the goo",
          actions: [{ op, params: { how } }] };
    combatMenu(""); renderPlan(); return;
  }
  const offPick = t.closest("[data-offhand]");
  if (offPick) { COMBAT.off = offPick.dataset.offhand; $("#cb-fullatk").click(); return; }
  if (t.closest("#cb-fullatk")) {
    if (wholeRoundInSurprise("A full attack")) return;
    if (!COMBAT.target) { $("#err").textContent = "Pick a target first."; return; }
    // The swings of this full attack, from the server's plans (`attacks.plans`): with a
    // `full` option on, that option's; with an off hand chosen, the two-weapon plan.
    const at = STATE.attacks || {};
    const fullOn = attackOptions().find(o => o.shape === "full" && ridesBlow(o, true));
    if (fullOn || !(at.off_hands || []).includes(COMBAT.off)) COMBAT.off = "";
    const planKey = COMBAT.off ? `off:${COMBAT.off}` : (fullOn ? fullOn.id : "");
    const plan = (at.plans || {})[planKey] || null;
    const seq = plan ? plan.map(p => p.bonus) : (at.sequence || [0]);
    // Each slot's number with the toggled swing options in it, the weapon's own: what the
    // dice popup will add up (`declaredBonus`).
    const slotWeapon = (i) => (plan ? plan[i].weapon : at.weapon) || "";
    const shown = (i, w) => { const n = seq[i] + declaredBonus(w || slotWeapon(i), true);
                              return `${n >= 0 ? "+" : ""}${n}`; };
    // A toggle is a free action whatever its text says — the armament and Blood Rage
    // sat in this list as "attacks", and picking one wasted a swing on something the
    // chips row below gives away for nothing.
    const abil = (STATE.abilities || []).filter(a =>
      !a.toggle && !["swift", "free", "immediate"].includes(abilityKind(a)));
    const arms = (STATE.attacks || {}).weapons || [];
    const options = (i) => `<option value="">weapon (${esc(shown(i))})</option>` +
      (arms.length > 1 ? arms.slice(1).map(w =>
      `<option value="w:${esc(w)}">${esc(w)} (${esc(shown(i, w))})</option>`).join("") : "") + ((STATE.attacks || {}).replaceable ? abil.map(a =>
      `<option value="${esc(a.name)}">${esc(a.name)}</option>`).join("") : "") +
      // A manoeuvre in the swing's place (disarm, sunder, trip anywhere; a Quick
      // feat's in the first), from the engine's own list (`slot_maneuvers`).
      (((STATE.attacks || {}).slot_maneuvers || [])[i] || []).map(m =>
      `<option value="m:${esc(m)}">${esc(m)}</option>`).join("");
    // The off hand (CRB, Two-Weapon Fighting): what swings beside the weapon in hand.
    const offs = fullOn ? [] : (at.off_hands || []);
    const offRow = offs.length ? `<div class="cb-slot"><label>off hand</label>${
      ["", ...offs].map(k => `<button type="button" data-offhand="${esc(k)}"
        aria-pressed="${COMBAT.off === k}">${esc(k || "none")}</button>`).join("")}</div>` : "";
    combatMenu(offRow + seq.map((p, i) =>
      `<div class="cb-slot"><label>attack ${i + 1}${plan && plan[i].hand === "off"
        ? ` (off hand, ${esc(plan[i].weapon)})` : plan && plan[i].secondary
        ? ` (${esc(plan[i].weapon)}, secondary)` : ""}</label>
       <select data-slot="${i}">${options(i)}</select></div>`).join("") +
      `<button id="cb-fullok">Set full attack</button>
       <span class="cb-note">Blood Bond: any swing can be an ability instead —
       the weapon swings keep their own iterative penalties.</span>`);
    return;
  }
  if (t.closest("#cb-fullok")) {
    const slots = [...$("#cb-menu").querySelectorAll("select")].map(s => s.value);
    // Every weapon swing carries the toggled options and the off hand, so the engine
    // lays the same plan the slots were drawn from and rolls each swing at its place in it.
    const extra = { ...optionParams(true), ...(COMBAT.off ? { off_hand: COMBAT.off } : {}) };
    const actions = slots.map((v, i) => {
      if (!v) return { op: "attack", target: COMBAT.target, params: { iteration: i, ...extra } };
      if (v.startsWith("w:")) return { op: "attack", target: COMBAT.target,
        params: { iteration: i, weapon: v.slice(2), ...extra } };
      if (v.startsWith("m:")) return { op: "attack", target: COMBAT.target,
        params: { iteration: i, manoeuvre: v.slice(2) } };
      return { op: "use_ability", params: { ability: v }, target: COMBAT.target };
    });
    const base = "Full attack: " + slots.map(v =>
      v ? (v.startsWith("w:") || v.startsWith("m:") ? v.slice(2) : v) : "weapon").join(", ") +
      (COMBAT.off ? ` and ${COMBAT.off} in the off hand` : "") + ` on ${targetName()}`;
    COMBAT.standard = { kind: "full", base, label: base + optionNote(true), actions };
    combatMenu(""); renderPlan(); return;
  }

  const menuFor = (kinds, slot) => {
    // Toggles count as free here too, so the armament reaches the free menu and
    // stays out of the standard one.
    const list = (STATE.abilities || []).filter(a => kinds.includes(abilityKind(a)));
    if (!list.length) { combatMenu(`<span class="cb-note">Nothing ${
      esc(kinds[0])} to use.</span>`); return; }
    // An ability with a choice offers each one as its own button — "Channel Energy
    // (harm)", "Wild Shape (wolf)" — except a stance already held, whose one button ends
    // it. One spent to nothing is shown and greyed rather than hidden: "why is Smite gone"
    // is a worse question than "why is it grey".
    const button = (a, name, label) => `<button data-pick="${slot}:${esc(name)}"
      ${a.uses === 0 ? "disabled" : ""}
      title="${esc((a.text || "").slice(0, 200))}">${esc(label)}</button>`;
    // A weapon's special abilities (the blood armament's keen, corrosive, vicious) sit
    // beside its toggle, each marked held or not: naming one lays it or lifts it, and
    // never dismisses the weapon (owner ask 2026-11-26 A2).
    combatMenu(list.map(a => a.choice_kind === "property"
      ? button(a, a.name, abilityLabel(a)) + a.choices.map(c => button(a, `${a.name} (${c})`,
          `${a.name} (${c})${(a.held || []).includes(c) ? " ●" : " ○"}`)).join("")
      : (a.choices && a.choices.length && !(a.toggle && a.active))
      ? a.choices.map(c => button(a, `${a.name} (${c})`,
          `${a.name} (${c})${a.uses != null ? ` (${a.uses}/${a.max})` : ""}`)).join("")
      : button(a, a.name, abilityLabel(a))).join(""));
  };
  // Casting in a fight goes through the one spell picker the footer uses (owner Q47,
  // 10-spells.js), and since 2026-10-01 a spell chosen there in a fight is staged into
  // this turn (`stageCastInTurn`, above) rather than attached to the say box. The list
  // this menu used to build read `pc.castable`, which offers a prepared caster's whole
  // book when nothing is prepared (docs/fix-interfaces.md §1.7 F1).
  if (t.closest("#cb-cast")) { castFromCombatBar(t.closest("#cb-cast")); return; }
  if (t.closest("#cb-ability")) { menuFor(["standard", "full-round", "move"], "standard"); return; }
  if (t.closest("#cb-swift")) { menuFor(["swift", "immediate"], "swift"); return; }
  if (t.closest("#cb-free")) { menuFor(["free"], "free"); return; }

  const pick = t.closest("[data-pick]");
  if (pick) {
    const [slot, ...rest] = pick.dataset.pick.split(":");
    const name = rest.join(":");
    if (slot === "standard") COMBAT.standard = { label: `Use ${name}`,
      actions: [{ op: "use_ability", params: { ability: name },
                  target: abilityTarget(name) }] };
    else if (slot === "swift") COMBAT.swift = name;
    else COMBAT.frees.push(name);
    combatMenu(""); renderPlan(); return;
  }

  if (t.closest("#cb-clear")) {
    const aiming = !!COMBAT.aim;
    COMBAT.move = COMBAT.standard = COMBAT.swift = COMBAT.moveact = null; COMBAT.frees = [];
    COMBAT.order = []; COMBAT.aim = COMBAT.picked = null;
    combatMenu(""); renderPlan();
    if (aiming) renderMap(STATE);
    return;
  }
  if (t.closest("#cb-commit")) { commitTurn(false); return; }
  if (t.closest("#cb-end")) { commitTurn(true); return; }
});

async function sendRoll(face, shown) {
  $("#veil").classList.remove("on");

  // The number FIRST, on a request of its own.
  //
  // Reported 2026-09-16: "when dice are rolled the last die spins until a reply is sent
  // to the user. I would prefer that the dice land show the number it landed on and
  // then be able to be closed while the user waits." The whole of `/api/roll` used to
  // be awaited before the die could land, and the slow part of it is the narrator — so
  // the die span through the generation, and the LAST die of a turn span longest.
  //
  // `/api/roll/face` decides the face and mutates nothing, so an abandoned one costs
  // nothing. When the player rolled a real die themselves the face is already in hand
  // and there is nothing to ask.
  let landed = face;
  if (landed == null) {
    // A failure here is not worth showing anybody: it costs the early landing and
    // nothing else, because `/api/roll` rolls its own face when sent null — which is
    // exactly what this did before the split.
    try { landed = (await post("/api/roll/face", {})).face; } catch { landed = null; }
  }

  // Not awaited. `land` resolves when the player closes the mat, and the point of this
  // change is that they may close it whenever they like — before the reply, after it,
  // or not at all. Without the landing we keep the old order and land at the end.
  let closing = null, rest = null;
  if (landed != null) {
    closing = Dice3D.land({
      title: shown.title, why: shown.why, die: shown.die,
      sides: shown.sides, lo: shown.lo, hi: shown.hi,
      result: landed, terms: shown.terms, note: shown.note,
    });
    // When this die comes to rest, for the verdict flourish (22-roll-verdict.js),
    // which must not play over a die still in the air. Taken now, while it is the
    // mat's current throw.
    rest = typeof Dice3D.settled === "function" ? Dice3D.settled() : null;
  }

  busy(true);
  let state = null;
  const logBefore = (STATE && STATE.log) || [];
  const luck = shown.luck && shown.luck.picked;
  try { state = await post("/api/roll", luck ? { face: landed, luck } : { face: landed }); }
  catch (e) { $("#err").className = ""; $("#err").textContent = e.message; }
  finally { busy(false); }
  // The turn this die finished is over, so the "Not yet done: …" its first reply put up
  // (10-spells.js `showUnfinished`) is not news any more: the resumed turn had done the
  // snatch and the walk it listed, and the line still stood under the mat (playtest
  // 2026-11-15 #12). The words it handed back stay in the pen.
  if (state && $("#err").classList.contains("hint")) {
    $("#err").textContent = "";
    $("#err").className = "";
  }
  // An attack this die finished, heard once the die is down (never awaited).
  if (state) attackSounds(logBefore, state.log, rest);

  // Land the die on what the server rolled. Without this the main roll path asked,
  // played a decorative throw that ended on an arbitrary face, closed the mat, and
  // told the player the number in a table — reported 2026-09-09 as "the dice don't
  // land with the number facing the user", and they never did.
  if (closing == null) {
    if (state && state.rolled != null) {
      const late = Dice3D.land({
        title: shown.title, why: shown.why, die: shown.die,
        sides: shown.sides, lo: shown.lo, hi: shown.hi,
        result: state.rolled, terms: shown.terms, note: shown.note,
      });
      // The verdict is already in hand here; it still waits for this die to land.
      if (typeof showVerdict === "function") showVerdict(state.verdict,
        typeof Dice3D.settled === "function" ? Dice3D.settled() : null);
      await late;
    } else {
      Dice3D.close();
    }
  } else if (state && typeof showVerdict === "function") {
    // The engine's verdict on the face, never worked out here: not awaited, so the
    // flourish holds up nothing that follows it.
    showVerdict(state.verdict, rest);
  }
  // Drawn behind the mat rather than after it. The mat is an overlay, so a player who
  // is still reading the terms loses nothing, and one who already closed it is looking
  // at the page when the reply arrives instead of at a closed mat and a spinner.
  //
  // The exception is the next die. A turn can ask for another roll, and opening its
  // popup now would reset the mat the player is still reading — so the page is drawn
  // and that one part waits for them to close it.
  if (state && closing && state.awaiting) {
    render(state, true);
    // Said on the mat, or the turn waits on a Close nobody knows is holding it (#38).
    if (typeof Dice3D.next === "function") Dice3D.next(state.awaiting.label || "Another roll");
    await closing;
    showPopup(state.awaiting);
    diceTip();   // the mat's first-time line (02-state.js)
  } else if (state) {
    render(state);
  }
}

async function takeTurn(body, clearInput) {
  $("#err").textContent = "";
  $("#err").className = "";
  busy(true);
  try {
    const s = await post("/api/say", body);
    render(s);
    // Cleared only once the turn was taken, the words and the chip together: a refusal
    // (422), a stale screen (412) or a busy table (409) keeps both. A turn that did only
    // part of the words (`unfinished`, play/views.py `_the_way_there`) puts the rest
    // back in the box, and keeps the place chip when the move itself is still to come.
    let rest = s.unfinished || null;
    // And never a chip cleared for a move that did not happen. The server says so in
    // `unfinished` (play/views.py `_the_way_there`); this is the page's own check under
    // it. Measured live 2026-09-29: a degraded plan answered 200 with the party still at
    // the crossroads, and the chip and the words were cleared as though it had gone. A
    // way that is still a way on from here was not taken, unless a die is owed first.
    const place = (body.attachments || []).find(a => a.kind === "place");
    // `moved`: the server saw the party go somewhere. A road stopped short still offers
    // the same town's row, and that was a move that happened.
    if (place && !rest && !s.awaiting && !s.moved
        && ((s.scene && s.scene.exits) || []).some(e => e.id === place.id)) {
      rest = { text: $("#input").value, keep_chip: true,
               line: "The move did not happen; it is still attached." };
    }
    if (clearInput) {
      $("#input").value = rest ? (rest.text || "") : "";
      if (!(rest && rest.keep_chip) && typeof clearAttachments === "function") {
        clearAttachments();
      }
    }
    if (rest && typeof showUnfinished === "function") showUnfinished(rest);
    if (s.ended) showDeath(s);
    // The player set out to buy something at an open counter: the counter's screen,
    // with the thing picked (play/views.py, `_trade_offer`).
    else if (s.trade && s.trade.open) openTrade(s.trade.want);
  }
  catch (err) {
    // A refusal the player can fix says why and offers the fix (10-spells.js).
    if (err.refusal && typeof showRefusal === "function") showRefusal(err.refusal);
    else if (err.report) showStalled(err.message);
    else {
      if (!err.handled) $("#err").textContent = err.message;
      if (err.hint) $("#err").className = "hint";
    }
  }
  finally { busy(false); }
}

// The model stopped answering (owner, 2026-10-08): the sentence says to restart Ollama,
// and beside it the report the developer would need if that keeps happening. It opens the
// Settings panel on the report with the sentence carried in as the app's own note, so the
// player only has to add what they were doing.
function showStalled(message) {
  const err = $("#err");
  err.className = "";
  err.innerHTML = `<span class="errtext">${esc(message)}</span><button type="button"
    class="quiet errreport">Make a report</button>`;
}

document.addEventListener("click", e => {
  const btn = e.target.closest("#err .errreport");
  if (!btn) return;
  const sentence = (btn.parentElement.querySelector(".errtext") || {}).textContent || "";
  if (typeof showSettingsAt === "function") showSettingsAt("report", sentence);
});

// A spell chip may go alone: an empty box with a chip is "I cast Burning Hands." and the
// model reads the likely use from the scene (item 21.1). Only the kind and the id are
// sent; the server looks the spell up itself and refuses one the character lacks.
$("#sayform").onsubmit = e => {
  e.preventDefault();
  const text = $("#input").value.trim();
  const attached = typeof currentAttachments === "function" ? currentAttachments() : [];
  if (!text && !attached.length) return;
  const body = { text };
  // `attachmentsForSay` (10-spells.js) keeps a chip's `aim` when it has one; the map
  // below dropped it, so an aim picked with the chip never reached the server (I3).
  if (attached.length) body.attachments = typeof attachmentsForSay === "function"
    ? attachmentsForSay() : attached.map(a => ({ kind: a.kind, id: a.id }));
  takeTurn(body, true);
};

// No `text` at all. The server knows what an empty continue means and writes the
// player's line itself, so nothing has to be typed and nothing invented on their behalf.
$("#carryon").onclick = () => takeTurn({carry_on: true}, false);

/* ---- The full character sheet -------------------------------------------------
   Section names are the Pathfinder Player Character Folio's own, so a player who
   knows the paper sheet knows which tab to reach for. Every number shows the terms
   that produced it — that itemisation is the whole point of the app, so the sheet is
   where it lives in full. */

let SHEET = null, SHEET_TAB = "defense";

