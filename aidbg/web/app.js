const main = document.getElementById('main')

/** Builds elements. Text always goes in as text, so recorded data cannot become HTML. */
function h(tag, props, ...children) {
  const [name, ...classes] = tag.split('.')
  const node = document.createElement(name)
  if (classes.length) node.className = classes.join(' ')
  for (const [key, value] of Object.entries(props ?? {})) {
    if (key.startsWith('on')) node.addEventListener(key.slice(2), value)
    else if (value === true) node.setAttribute(key, '')
    else if (value !== false && value != null) node.setAttribute(key, value)
  }
  node.append(...children.flat(9).filter(c => c != null && c !== false).map(c => c instanceof Node ? c : String(c)))
  return node
}

async function api(method, path, body) {
  let response
  try {
    response = await fetch('/api/v1' + path, { method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body && JSON.stringify(body) })
  } catch { throw Object.assign(new Error('The server does not answer. Start it with: aidbg up'), { status: 0 }) }
  const answer = response.status === 204 ? null : await response.json().catch(() => null)
  if (!response.ok) throw Object.assign(new Error(typeof answer?.detail === 'string' ? answer.detail : `Error ${response.status}`), { status: response.status })
  return answer
}

const ago = seconds => { const s = Date.now() / 1000 - seconds; return s < 60 ? 'just now' : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : `${Math.floor(s / 86400)} days ago` }
const moment = seconds => new Date(seconds * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'medium' })
const short = path => String(path).split('/').slice(-2).join('/')
const show = value => typeof value === 'string' ? JSON.stringify(value) : value === undefined ? 'undefined' : JSON.stringify(value)
/** `code` in a sentence */
const prose = text => String(text).split(/`([^`]+)`/).map((part, i) => i % 2 ? h('code', null, part) : part)
const tag = level => h(`span.tag.${level}`, null, level)

function bars(counts, small) {
  const most = Math.max(1, ...counts), now = Math.floor(Date.now() / 3600000) * 3600000
  const total = counts.reduce((a, b) => a + b, 0)
  return h(small ? 'div.bars.small' : 'div.bars', { role: 'img', 'aria-label': `${total} errors in the last 24 hours` }, counts.map((n, i) => {
    const bar = h('i', { title: `${n} at ${new Date(now - (23 - i) * 3600000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`, 'data-empty': !n })
    bar.style.height = n ? `${Math.max(8, n / most * 100)}%` : '100%'
    return bar
  }))
}

function code(text, kind) {
  return h('pre', { tabindex: 0 }, text.replace(/\n$/, '').split('\n').map(line => h(kind === 'diff' && /^\+(?!\+\+)/.test(line) ? 'span.add' : kind === 'diff' && /^-(?!--)/.test(line) ? 'span.del' : 'span', null, line || ' ')))
}
const context = frame => frame.context?.lines?.length ? h('pre', { tabindex: 0 }, frame.context.lines.map((line, i) => h(frame.context.first + i === frame.lineno ? 'span.hit' : 'span', null, h('span.n', null, frame.context.first + i), line || ' '))) : null

function copy(text) {
  const button = h('button', { onclick: async () => { try { await navigator.clipboard.writeText(text); button.textContent = 'Copied' } catch { button.textContent = 'Copying is not allowed here' } setTimeout(() => { button.textContent = 'Copy' }, 1500) } }, 'Copy')
  return button
}

/** Runs an action of a button and shows its error next to it. */
function action(label, job, kind = 'button') {
  const message = h('span.bad', { role: 'alert' })
  const button = h(kind, { onclick: async () => { button.disabled = true; message.textContent = ''; const text = button.textContent; try { await job(button) } catch (e) { message.textContent = e.message; button.textContent = text } button.disabled = false } }, label)
  return [button, message]
}

const filters = { status: 'open', severity: '', service: '', search: '' }
let overview = null

async function list(turn) {
  const query = new URLSearchParams(Object.entries(filters).filter(([, v]) => v))
  const rows = await api('GET', '/incidents?' + query)
  if (turn !== current) return
  document.title = `${overview.open} open · aidbg`
  let results = main.querySelector('#results')
  if (!results) {
    const select = (name, label, options) => h('label', null, label, h('select', { 'data-filter': name, onchange: e => { filters[name] = e.target.value; refresh() } }, options.map(([v, text]) => h('option', { value: v, selected: v === filters[name] }, text))))
    let timer
    main.replaceChildren(h('section.summary', { id: 'figures' }), h('section.card', null, h('div.row', null,
      h('label.grow', null, 'Search', h('input', { type: 'search', value: filters.search, placeholder: 'Error, message, file or ID', oninput: e => { filters.search = e.target.value; clearTimeout(timer); timer = setTimeout(refresh, 250) } })),
      select('status', 'State', [['open', 'Open'], ['resolved', 'Resolved'], ['ignored', 'Ignored'], ['', 'All']]),
      select('severity', 'Severity', [['', 'All'], ['critical', 'Critical'], ['high', 'High'], ['medium', 'Medium'], ['low', 'Low']]),
      select('service', 'Service', [['', 'All'], ...overview.services.map(s => [s, s])])), h('div', { id: 'results' })))
    results = main.querySelector('#results')
  }
  main.querySelector('#figures').replaceChildren(
    ...[['open', 'open'], ['critical', 'critical'], ['resolved', 'resolved']].map(([key, label]) => h('div.figure', null, h('strong', null, overview[key]), h('span', null, label))),
    h('div.hours', null, bars(overview.day), h('small', null, `${overview.day.reduce((a, b) => a + b, 0)} errors in the last 24 hours`)))
  const nothing = overview.open + overview.resolved + overview.ignored === 0
  results.replaceChildren(rows.length ? h('div.scroll', null, h('table', null, h('thead', null, h('tr', null, h('th', null, 'Problem'), h('th', null, 'Severity'), h('th.num', null, 'Count'), h('th.wide', null, 'Last 24 hours'), h('th', null, 'Last seen'))),
    h('tbody', null, rows.map(r => h('tr', null, h('td', null, h('a', { href: `/incidents/${r.id}` }, h('strong', null, r.error_type)), r.came_back > 0 && r.status === 'open' && h('small', null, ' came back'), h('p', null, prose(r.summary ?? r.error_message)), h('span.where', null, `${short(r.place)} · ${r.service}`)),
      h('td', null, tag(r.severity)), h('td.num', null, r.count.toLocaleString('en')), h('td.wide', null, bars(r.day, true)), h('td', null, ago(r.last_seen))))))
  ) : nothing ? h('div.stack', null, h('p', null, 'Nothing recorded yet. Run a program like this, and its errors appear here:'), code('aidbg run python app.py\naidbg run node server.js')) : h('p.soft', null, 'No problem fits this selection.'))
}

function opinion(incident) {
  const o = incident.opinion
  const ask = action(o ? 'Ask again' : 'Ask the AI model', async button => { button.textContent = 'Thinking'; await api('POST', `/incidents/${incident.id}/ask`); refresh(true) })
  if (!o && !overview.ai) return h('section.card', null, h('h2', null, 'AI opinion'), h('p.soft', null, 'No AI model is configured. The explanation above works without one. The README shows how to add it.'))
  return h('section.card', null, h('h2', null, 'AI opinion'), o ? [h('p', null, prose(o.summary)), h('p', null, prose(o.suggestion)), o.check?.length > 0 && h('ul.facts', null, o.check.map(c => h('li', null, prose(c)))), o.patch && code(o.patch, 'diff'),
    o.patch_dropped && h('p.soft', null, 'It also suggested a patch, but that did not fit the code and was thrown away.'), h('small', null, `${o.model}, certainty: ${o.certainty}. A model can be wrong: compare with the facts.`)] : h('p.soft', null, 'Sends the recorded error, without the hidden secrets, to the model you configured.'), h('div.row', null, ask))
}

const BASIS = { confirmed: 'the recorded values show it', likely: 'fits the code, but not proven', unknown: 'only the error itself is known' }

async function detail(turn, id) {
  const incident = await api('GET', `/incidents/${encodeURIComponent(id)}`)
  if (turn !== current) return
  const e = incident.explanation, event = incident.event ?? { frames: [] }
  document.title = `${incident.error_type} · aidbg`
  const change = values => async () => { await api('PATCH', `/incidents/${incident.id}`, values); refresh(true) }
  const open = new Set([...main.querySelectorAll('details[open]')].map(d => d.dataset.key))
  const note = h('textarea', { 'aria-label': 'Notes', maxlength: 5000 }, incident.note)
  const frames = event.frames.map((f, i) => ({ ...f, key: `f${i}` })).reverse()
  const own = frames.filter(f => f.own), frame = f => h('details', { 'data-key': f.key, open: open.size ? open.has(f.key) : f === own[0] }, h('summary', null, h('strong', null, f.function), ' ', h('span.where', null, `${short(f.filename)}:${f.lineno}`)), context(f),
    Object.keys(f.locals ?? {}).length > 0 && h('table.values', null, h('tbody', null, Object.entries(f.locals).map(([k, v]) => h('tr', null, h('td', null, k), h('td', null, show(v)))))))
  let sure = false
  main.replaceChildren(
    h('div.row.end', null, h('div', null, h('p', null, h('a', { href: '/' }, 'All problems')), h('h1', null, `${incident.error_type}: ${incident.error_message.slice(0, 300)}`),
      h('p.soft', null, `${incident.id} · ${incident.service} · seen ${incident.count.toLocaleString('en')} times, last ${ago(incident.last_seen)} `, tag(incident.severity), incident.status !== 'open' && ` · ${incident.status}`, incident.came_back > 0 && ` · came back ${incident.came_back} times`)),
      h('div.row', null, incident.status === 'open' ? [action('Resolved', change({ status: 'resolved' }), 'button.main'), action('Ignore', change({ status: 'ignored' }))] : action('Open again', change({ status: 'open' })))),
    h('div.two', null, h('div.stack', null,
      e ? h('section.card', null, h('h2', null, 'Cause'), h('p.cause', null, prose(e.summary)), h('p', null, h(`span.tag.${e.basis}`, null, `${e.basis}: ${BASIS[e.basis]}`)), h('h2', null, 'What to do'), h('p', null, prose(e.suggestion))) : h('section.card', null, h('p.soft', null, 'The explanation is being made.')),
      e?.patch && h('section.card', null, h('div.row.end', null, h('h2', null, 'Suggested patch'), copy(e.patch)), code(e.patch, 'diff'), h('p', null, h('strong', null, 'Check first: '), e.patch_note), h('p.soft', null, 'Apply it with ', h('code', null, `aidbg fix ${incident.id} --branch`))),
      e?.test && h('section.card', null, h('div.row.end', null, h('h2', null, 'Test that repeats the call'), copy(e.test)), code(e.test)),
      h('section.card', null, h('h2', null, 'Calls and values'), own.map(frame), frames.length > own.length && h('details', { 'data-key': 'lib', open: open.has('lib') }, h('summary', null, `${frames.length - own.length} calls in libraries`), frames.filter(f => !f.own).map(f => h('p.where', null, `${f.function} ${short(f.filename)}:${f.lineno}`))), !frames.length && h('p.soft', null, 'No calls were recorded.')),
      opinion(incident)),
    h('div.stack', null,
      e && h('section.card', null, h('h2', null, 'Course of events'), h('ol.steps', null, e.steps.map(s => h('li', null, s.text, s.line && h('small', null, ` line ${s.line}`), s.code && code(s.code))))),
      e && h('section.card', null, h('h2', null, 'Facts'), h('ul.facts', null, e.facts.map(f => h('li', null, f)))),
      event.breadcrumbs?.length > 0 && h('section.card', null, h('h2', null, 'Before the error'), h('ul.facts', null, event.breadcrumbs.slice(-15).map(b => h('li', null, b.message, ' ', h('small', null, `${b.category}, ${new Date(b.time * 1000).toLocaleTimeString()}`))))),
      h('section.card', null, h('h2', null, 'Occurrences'), h('ul.facts', null, incident.recent.slice(0, 8).map(r => h('li', null, moment(r.time), r.request?.path && ` · ${r.request.method} ${r.request.path}`))), h('small', null, `First seen ${moment(incident.first_seen)}. The latest 20 are kept in full.`)),
      h('section.card', null, h('h2', null, 'Notes'), note, h('div.row', null, action('Save', async button => { await api('PATCH', `/incidents/${incident.id}`, { note: note.value }); incident.note = note.value; button.textContent = 'Saved' }),
        action('Analyse again', async () => { await api('POST', `/incidents/${incident.id}/analyse`); refresh(true) }),
        action('Delete', async button => { if (!sure) { sure = true; button.textContent = 'Really delete?'; return } await api('DELETE', `/incidents/${incident.id}`); go('/') }))))))
  editing = () => note.value !== incident.note || main.contains(document.activeElement) && document.activeElement === note
}

function login() {
  main.replaceChildren(h('form.card.narrow', { onsubmit: e => { e.preventDefault(); document.cookie = `aidbg_token=${encodeURIComponent(new FormData(e.target).get('token'))}; path=/; SameSite=Strict${location.protocol === 'https:' ? '; Secure' : ''}`; refresh(); connect() } },
    h('h1', null, 'Token needed'), h('p', null, 'This server is protected with AIDBG_TOKEN.'), h('label', null, 'Token', h('input', { type: 'password', name: 'token', required: true, autocomplete: 'off' })), h('div', null, h('button.main', null, 'Open'))))
}

let current = 0, editing = () => false
async function refresh(force = true) {
  if (!force && editing()) return // do not take a half-written note away
  const turn = ++current, id = location.pathname.match(/^\/incidents\/(\w+)$/)?.[1]
  try {
    overview = await api('GET', '/overview')
    if (turn !== current) return
    document.getElementById('project').textContent = overview.project
    if (id) await detail(turn, id); else { editing = () => false; await list(turn) }
  } catch (e) {
    if (turn !== current) return
    if (e.status === 401) login(); else main.replaceChildren(h('section.card', null, h('p.bad', { role: 'alert' }, e.message), id && h('p', null, h('a', { href: '/' }, 'All problems'))))
  }
}
function go(path) { history.pushState(null, '', path); main.replaceChildren(h('p.soft', null, 'Loading')); editing = () => false; refresh(); scrollTo(0, 0) }
document.addEventListener('click', e => {
  const link = e.target.closest?.('a[href^="/"]')
  if (link && !e.ctrlKey && !e.metaKey && !e.shiftKey && e.button === 0) { e.preventDefault(); go(link.getAttribute('href')) }
})
addEventListener('popstate', () => { main.replaceChildren(); refresh() })

const online = document.getElementById('online')
let socket, wait = 1000
function connect() {
  socket?.close()
  const mine = socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`)
  mine.onopen = () => { online.textContent = 'live'; if (wait > 1000) refresh(false); wait = 1000 }
  mine.onmessage = () => refresh(false)
  mine.onclose = e => { if (mine !== socket) return; online.textContent = 'not connected'; if (e.code !== 1006 || overview) setTimeout(() => mine === socket && connect(), wait = Math.min(wait * 2, 15000)) }
}
refresh()
connect()
