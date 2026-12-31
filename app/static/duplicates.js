(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  function node(tag, text, cls) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }
  function button(text, fn, cls = '') {
    const b = node('button', text, 'btn ' + cls);
    b.type = 'button';
    b.onclick = fn;
    return b;
  }
  async function post(action, data) {
    const response = await fetch('/api/duplicates/' + action, {
      method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(data)
    });
    if (!response.headers.get('content-type')?.includes('json')) throw Error('Unexpected response. Check your session.');
    const result = await response.json();
    if (!response.ok) throw Error(result.detail || response.statusText);
    return result;
  }
  async function run(task) {
    if ($('workspace').inert) return;
    $('workspace').inert = true;
    $('notice').setAttribute('role', 'status');
    $('notice').className = '';
    $('notice').textContent = 'Working…';
    try {
      $('notice').textContent = await task() || '';
    } catch (error) {
      $('notice').className = 'error';
      $('notice').setAttribute('role', 'alert');
      $('notice').textContent = error.message;
      $('notice').scrollIntoView({block:'center'});
    } finally {
      $('workspace').inert = false;
    }
  }
  function discardPlan() {
    $('plan').close();
    $('plan').replaceChildren();
  }
  $('plan').oncancel = discardPlan;
  function confirmPlan(action, title, {token, summary, changes}, target = {}, legacy = false) {
    const dialog = $('plan');
    const heading = node('h2', title + ' preview');
    heading.id = 'plan-title';
    const list = node('ul');
    changes.forEach(change => list.append(node('li', change)));
    const controls = node('div', null, 'dup-row');
    const acknowledgement = node('input');
    acknowledgement.type = 'checkbox';
    const confirm = button('Confirm ' + title.toLowerCase(), () => {
      if (legacy && !acknowledgement.checked) return;
      if (legacy) target.confirm_legacy = true;
      discardPlan();
      run(async () => {
        reset();
        if (action === 'etag_resolve') {
          const result = await post(action, {...target, token, confirm:true});
          await scan();
          return result.summary || result.message;
        }
        if (action === 'release') return (await post(action, {...target, token, confirm:true})).summary;
        try {
          const result = await post(action, {token, confirm:true});
          return refreshAfter(result.message);
        } catch (error) {
          throw Error(await refreshAfter(error.message + ' Check history before retrying.'));
        }
      });
    }, 'danger filled');
    controls.append(button('Cancel', discardPlan), confirm);
    dialog.replaceChildren(heading, node('p', summary), list, controls);
    if (legacy) {
      const notice = node('label');
      notice.append(acknowledgement, ' I verified the same person and UID in both books. ' +
        'I also authorize releasing any older UID hold on this contact. If unsure, cancel.');
      controls.before(notice);
      confirm.disabled = true;
      acknowledgement.onchange = () => { confirm.disabled = !acknowledgement.checked; };
    }
    dialog.showModal();
  }

  async function loadHistory() {
    const data = await post('history', {});
    $('days').value = data.days;
    $('records').replaceChildren(...data.items.map(record));
    if (!data.items.length) $('records').append(node('p', 'No backups yet.'));
  }
  async function refreshAfter(message) {
    $('records').replaceChildren();
    try {
      await loadHistory();
    } catch (error) {
      throw Error(message + ' History unavailable: ' + error.message);
    }
    return message;
  }
  function update(action, data) {
    run(async () => refreshAfter((await post(action, data)).message));
  }
  $('refresh').onclick = () => run(loadHistory);
  $('retention').onsubmit = event => {
    event.preventDefault();
    update('retention', {days:$('days').valueAsNumber});
  };
  function record(item) {
    const {token, cards, pinned} = item;
    const box = node('article');
    const when = typeof item.created === 'number' ? new Date(item.created*1000).toLocaleString() : item.created;
    const title = `${when} · ${item.status} · ${cards.length} cards`;
    const row = node('div', null, 'dup-row');
    const link = node('a', 'Download backup', 'btn small');
    link.href = '/api/duplicates/download/' + encodeURIComponent(token);
    link.download = '';
    row.append(link, button(pinned ? 'Unpin' : 'Pin', () => update('pin', {token, pinned:!pinned}), 'small'));
    box.append(node('h3', title + (pinned ? ' · Pinned' : '')), row);
    if (item.can_resume) {
      if (item.resume_hint) box.append(node('p', item.resume_hint));
      row.append(button('Resume', () => confirmPlan('resume', 'Resume', {
        token, summary:title + '. Continue the unfinished operation? This may change or delete contacts.',
        changes:[item.resume_hint, ...cards.map(c => c.label)].filter(Boolean)
      }), 'small'));
    }
    const recovery = item.status === 'failed' && item.can_resume === true && item.can_restore_all === true;
    const legacy = item.status === 'paused' && item.can_restore_all === undefined &&
      cards.every(c => c.restorable === undefined);
    const regular = item.can_restore && (item.status === 'complete' || legacy);
    if (regular || recovery) {
      const restore = (label, ids) => button(label, () => run(async () => {
        const plan = await post('restore_preview', {token, ids});
        confirmPlan('restore', 'Restore', plan);
      }), 'small');
      const eligible = card => card.restorable !== false;
      const whole = recovery || (item.can_restore_all !== false && cards.every(eligible));
      if (whole) row.append(restore('Restore all', []));
      if (!regular || !cards.some(eligible)) return box;
      const details = node('details');
      details.append(node('summary', 'Select cards or groups'));
      details.ontoggle = () => {
        if (!details.open || details.childElementCount > 1) return;
        const byGroup = new Map();
        for (const card of cards) {
          if (!byGroup.has(card.group)) byGroup.set(card.group, []);
          byGroup.get(card.group).push(card);
        }
        for (const [group, members] of byGroup) {
          const field = node('fieldset');
          field.append(node('legend', 'Group ' + group));
          if (members.every(eligible) && (whole || members.length < cards.length)) {
            field.append(restore('Restore group', members.map(c => c.id)));
          }
          for (const card of members) {
            const line = node('p', null, 'dup-row');
            line.append(node('span', card.label + ' · ' + card.id));
            if (eligible(card)) line.append(restore('Restore card', [card.id]));
            field.append(line);
          }
          details.append(field);
        }
      };
      box.append(details);
    }
    return box;
  }
  run(loadHistory);

  const size = 12;
  let groups = [], page = 0;
  const scope = () => JSON.parse($('book').selectedOptions[0].dataset.scope);
  function reset() {
    discardPlan();
    groups = [];
    page = 0;
    $('results').hidden = true;
    $('etag-holds').hidden = true;
    $('etag-list').replaceChildren();
    $('held-links').hidden = true;
    $('links').replaceChildren();
    $('query').value = '';
    $('review').replaceChildren();
    $('groups').replaceChildren();
  }
  if ($('book')) {
    $('book').onchange = reset;
    $('scan').onclick = () => run(async () => {
      reset();
      await scan();
    });
  }
  function previewRelease(link) {
    run(async () => {
      const target = {...scope(), id:link.id};
      const plan = await post('release_preview', target);
      if (typeof plan.token !== 'string' || !/^[0-9a-f]{64}$/.test(plan.token) ||
          typeof plan.summary !== 'string' || !Array.isArray(plan.changes) ||
          !plan.changes.every(change => typeof change === 'string')) {
        throw Error('Invalid release preview. Scan again.');
      }
      plan.changes.unshift(`${link.label} · iCloud UID: ${link.icloud_uid} · Google UID: ${link.google_uid}`);
      confirmPlan('release', 'Release', plan, target);
    });
  }
  function heldLink(link) {
    const box = node('article');
    box.append(node('h3', link.label), node('div', 'iCloud UID: ' + link.icloud_uid),
      node('div', 'Google UID: ' + link.google_uid));
    if (link.details?.icloud && link.details.google) {
      const details = node('details');
      details.append(node('summary', 'Compare phones and photos (private)'),
        node('div', 'Photos: ' + link.details.photo_status));
      for (const [label, side] of [['iCloud', link.details.icloud], ['Google', link.details.google]]) {
        details.append(node('strong', `${label} · Photos: ${side.photo_count}`));
        if (!side.phones.length) details.append(node('div', 'No phone numbers'));
        for (const phone of side.phones) {
          const types = phone.types.join(', ') || 'No type specified';
          details.append(node('div', `${phone.number} · ${types} · PREF: ${phone.pref}`));
        }
      }
      box.append(details);
    }
    if (link.can_release !== true || link.differences.length) {
      box.append(node('p', 'Release blocked. Resolve any differences in the address books and scan again.'));
      for (const difference of link.differences) box.append(node('div', difference));
    } else {
      box.append(button('Preview release', () => previewRelease(link), 'small'));
    }
    return box;
  }
  function etagHold({label, book, uid, differences, id, winner, can_resolve, can_accept, legacy}) {
    const box = node('article');
    const provider = book === 'icloud' ? 'iCloud' : 'Google';
    box.append(node('h3', label), node('p', `${provider} · UID: ${uid}`),
               node('p', differences.join(' · ') || 'No current field differences.'));
    if ((can_resolve !== true && can_accept !== true) || typeof id !== 'string' || !/^[0-9a-f]{64}$/.test(id) ||
        !['icloud', 'google'].includes(winner)) return box;
    const source = winner === 'icloud' ? 'iCloud' : 'Google';
    const destination = winner === 'icloud' ? 'Google' : 'iCloud';
    const preview = (mode, title, warning) => run(async () => {
      const target = {...scope(), id, mode};
      const plan = await post('etag_preview', target);
      if (typeof plan.token !== 'string' || !plan.token.trim() || typeof plan.summary !== 'string' ||
          !Array.isArray(plan.changes) || !plan.changes.every(change => typeof change === 'string')) {
        throw Error('Invalid ETag preview. Scan again.');
      }
      plan.changes.unshift(`${label} · ${provider} UID: ${uid}`, warning);
      confirmPlan('etag_resolve', title, plan, target, legacy === true);
    });
    const actions = node('div', null, 'dup-row');
    if (can_resolve === true) {
      actions.append(button(`Preview ${source} priority`, () => preview('winner', 'Priority',
        differences.length ? `${source} will overwrite ${destination}. Values found only on ${destination} may be lost.`
          : 'No provider changes.'), 'small'));
    }
    if (can_accept === true) {
      actions.append(button('Preview local acceptance', () => preview('accept', 'Local acceptance',
        'Only accept provider-specific formatting if both cards already look identical. ' +
        'No data will be transferred. Real differences may remain unsynced.'), 'small'));
    }
    box.append(actions);
    return box;
  }
  async function scan(focus) {
    const data = await post('scan', scope());
    groups = data.groups;
    const holds = data.etag_holds || [];
    $('etag-list').replaceChildren(...holds.map(etagHold));
    $('etag-holds').hidden = !holds.length;
    const links = data.held_links || [];
    $('links').replaceChildren(...links.map(heldLink));
    $('held-links').hidden = !links.length;
    $('backups').textContent = data.backups.length ? 'Backup destinations: ' + data.backups.join(', ') : '';
    $('results').hidden = false;
    renderList(focus);
  }
  $('query').oninput = () => { page = 0; renderList(); };
  function renderList(focus) {
    const q = $('query').value.trim().toLowerCase();
    const matches = groups.filter(g => !q || [g.label, ...g.cards.flatMap(c =>
      [c.label, ...Object.values(c.fields).flat()])].join(' ').toLowerCase().includes(q));
    const index = matches.findIndex(g => g.id === focus);
    if (focus) page = index < 0 ? 0 : Math.floor(index / size);
    const start = page * size;
    $('groups').replaceChildren();
    $('groups').scrollTop = 0;
    $('review').replaceChildren();
    $('count').textContent = matches.length ? `${start+1}–${Math.min(start+size,matches.length)} of ${matches.length} groups` :
      (groups.length ? 'No matching groups.' : 'No duplicates found.');
    for (const group of matches.slice(start, start+size)) {
      const b = button(group.label, () => {
        for (const item of $('groups').children) item.setAttribute('aria-pressed', String(item === b));
        review(group);
      });
      $('groups').append(b);
    }
    const prev = button('Previous', () => { page--; renderList(); }, 'small');
    const next = button('Next', () => { page++; renderList(); }, 'small');
    prev.disabled = !page;
    next.disabled = start + size >= matches.length;
    $('pager').replaceChildren(...(matches.length > size ? [prev, next] : []));
    $('groups').children[index < 0 ? 0 : index - start]?.click();
  }
  function review(group) {
    const pane = $('review');
    pane.replaceChildren(node('h2', group.label), node('p', `${group.cards.length} cards · Confidence: ${group.confidence}`),
      node('p', 'Choose one main card per address book and resolve each conflict. Different UIDs require an explicit link for future syncs.'));
    const keepers = new Map(), choices = new Map();
    const books = new Set(group.cards.map(c => c.book));
    const conflicts = Object.entries(group.conflicts);
    const personal = group.cards.some(c => c.account_match);
    const consent = node('input');
    consent.type = 'checkbox';
    const link = node('input');
    link.type = 'checkbox';
    link.onchange = validate;
    const linkLabel = node('label', null, 'chk');
    const linkText = node('span');
    linkLabel.append(link, linkText);
    const reason = node('p');
    reason.setAttribute('role', 'status');
    pane.append(reason);
    if (personal) pane.append(node('p', 'An account email is only a clue. Verify the original and protect one personal main card in each book. A recommendation alone is not enough.'));
    const preview = button('Preview merge', () => run(async () => {
      const data = await post('preview', {...scope(), group:group.id, confirm_link:link.checked,
        ...(consent.checked ? {confirm_protected:true} : {}),
        keepers:Object.fromEntries(keepers), choices:Object.fromEntries(choices)});
      if (link.checked) data.changes.unshift(linkText.textContent);
      confirmPlan('apply', 'Merge', data);
    }), 'primary');
    function validate() {
      const selected = group.cards.filter(c => keepers.get(c.book) === c.id);
      const uids = new Set(selected.map(c => c.fields.UID?.[0]));
      const linked = selected.some(c => c.linked);
      const protectedCopy = group.cards.some(c => c.protected && !selected.includes(c));
      reason.textContent = group.blocked_reason || (group.indirect ? 'No email or phone is shared by all cards. Resolve indirect matches in the address books first.' :
        group.cards.some(c => c.unsupported) ? 'Only individual contacts can be merged.' :
        protectedCopy && linked ? 'A protected copy cannot replace a linked main card.' :
        protectedCopy ? 'Multiple protected cards in one book. Merge blocked.' :
        personal && selected.some(c => !c.protected) ? 'Still to protect: ' + selected.filter(c => !c.protected).map(c => c.book).join(', ') :
        keepers.size !== books.size ? 'Select one main card per book.' : '');
      const needsLink = !reason.textContent && uids.size > 1 && !linked;
      linkLabel.hidden = !needsLink;
      if (!needsLink) link.checked = false;
      linkText.textContent = needsLink ? 'Link ' + selected.map(c => `${c.book}: ${c.fields.UID[0]}`).join(' with ') : '';
      preview.disabled = !!reason.textContent || (needsLink && !link.checked) || choices.size !== conflicts.length;
    }
    let index = 0;
    function section(key, store) {
      const field = node('fieldset');
      const list = node('div', null, 'dup-options');
      field.append(node('legend', key), list);
      pane.append(field);
      const name = 'option-' + index++;
      return (container, text, value, checked=false) => {
        const label = node('label', null, 'chk');
        const radio = node('input');
        radio.type = 'radio';
        radio.name = name;
        radio.checked = checked;
        if (checked) store.set(key, value);
        radio.onchange = () => {
          if (store === keepers) link.checked = false;
          store.set(key, value);
          validate();
        };
        label.append(radio, text);
        container.append(label);
        list.append(container);
        return radio;
      };
    }
    for (const book of books) {
      const add = section(book, keepers);
      const cards = group.cards.filter(c => c.book === book);
      const fixed = cards.find(c => c.linked) || cards.find(c => c.protected);
      for (const card of cards) {
        const box = node('article');
        const radio = add(box, 'Keep ' + card.label, card.id, !group.blocked_reason &&
          (fixed ? fixed === card : cards.length === 1 || card.recommended));
        radio.disabled = !!fixed || !!group.blocked_reason;
        const action = card.protected ? 'Remove protection' : personal ? 'Protect as personal main card' : 'Protect';
        if (card.linked) box.append(node('strong', ' Linked main card '));
        if (card.locked) box.append(node('strong', ' Built-in protection cannot be removed.'));
        else if (!fixed || card.protected || card.linked) box.append(button(action, () => run(async () => {
          const result = await post('protect', {...scope(), id:card.id, protected:!card.protected});
          if (card.protected) {
            // Intrinsic safeguards may still apply. Never assume a card is writable.
            $('results').hidden = true;
            await scan(group.id);
            return result.message;
          }
          card.protected = true;
          review(group);
          return result.message;
        }), 'small'));
        if (card.protected) box.append(node('strong', ' Protected '));
        if (card.recommended && !fixed) box.append(node('small', 'Recommended'));
        for (const [key, values] of Object.entries(card.fields)) box.append(node('div', key + ': ' + values.join(' · ')));
      }
    }
    if (conflicts.length) pane.append(node('h3', 'Resolve conflicts'));
    for (const [key, values] of conflicts) {
      const add = section(key, choices);
      for (const value of values) add(node('div'), value || '(empty)', value);
    }
    if (group.cards.some(c => c.protected)) {
      const label = node('label', null, 'chk');
      label.append(consent, 'Allow adding missing fields to protected cards');
      pane.append(node('p', 'Protected originals must stay. Keep their existing values. Leave unchecked to require no changes.'), label);
    }
    pane.append(linkLabel, preview);
    for (const list of pane.querySelectorAll('.dup-options')) {
      const active = list.querySelector('input:checked');
      if (active) list.scrollTop = active.offsetTop - list.clientHeight / 2;
    }
    validate();
  }
})();